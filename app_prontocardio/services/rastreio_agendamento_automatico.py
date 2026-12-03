"""Agenda automaticamente, em lote, exames prescritos no ambulatório."""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app_prontocardio.agenda_medica_models import (
    AgendaMedicaRastreioPrescricao,
)
from app_prontocardio.routers.agendamentos import (
    _consulta_horarios_mv,
    _enviar_confirmacao_whatsapp_agendamento,
    persistir_convenio_plano_agendamento,
    sincronizar_contatos_agendamento,
)
from app_prontocardio.settings import Settings

FUSO_BRASIL = ZoneInfo('America/Sao_Paulo')
STATUS_ABERTOS = {'AGUARDANDO_D12', 'LIBERADA'}
JANELA_BUSCA_DIAS = 180
settings = Settings()


class FalhaPlanejamento(RuntimeError):
    def __init__(self, tipo: str, mensagem: str):
        super().__init__(mensagem)
        self.tipo = tipo


def _data_horario(row: dict) -> date:
    valor = row.get('data_agenda') or row['horario']
    return valor.date() if isinstance(valor, datetime) else valor


def _normalizar(texto: str | None) -> str:
    sem_acentos = ''.join(
        caractere
        for caractere in unicodedata.normalize('NFD', texto or '')
        if unicodedata.category(caractere) != 'Mn'
    )
    return ' '.join(sem_acentos.upper().split())


def _classificar_exame(descricao: str | None) -> str:
    nome = _normalizar(descricao)
    if 'ABDOM' in nome and ('USG' in nome or 'ULTRA' in nome):
        return 'USG_ABDOME'
    if 'ERGOMET' in nome or 'TESTE DE ESFORCO' in nome:
        return 'ERGOMETRICO'
    palavras = set(nome.replace('-', ' ').split())
    if 'MAPA' in palavras or 'HOLTER' in palavras:
        return 'DISPOSITIVO'
    if (
        'ULTRA' in nome
        or 'USG' in palavras
        or 'ECOCARD' in nome
        or ('ECO' in palavras and 'CAROTID' in nome)
        or ('DOPPLER' in nome and 'CAROTID' in nome)
    ):
        return 'PRIMEIRO_HORARIO'
    return 'PADRAO'


def _prioridade_categoria(categoria: str) -> int:
    return {
        'USG_ABDOME': 0,
        'PRIMEIRO_HORARIO': 1,
        'PADRAO': 2,
        'ERGOMETRICO': 2,
        'DISPOSITIVO': 3,
    }[categoria]


def _categorias_compativeis(
    categoria: str,
    categorias_no_dia: set[str],
) -> bool:
    if categoria == 'ERGOMETRICO':
        return not categorias_no_dia.intersection(
            {'USG_ABDOME', 'DISPOSITIVO'}
        )
    if categoria in {'USG_ABDOME', 'DISPOSITIVO'}:
        return 'ERGOMETRICO' not in categorias_no_dia
    return True


def _carregar_descricoes(
    oracle: Session,
    itens: list[AgendaMedicaRastreioPrescricao],
) -> dict[int, str]:
    codigos = sorted({int(item.cd_item_agendamento) for item in itens})
    if not codigos:
        return {}
    binds = ','.join(f':item{i}' for i in range(len(codigos)))
    parametros = {f'item{i}': codigo for i, codigo in enumerate(codigos)}
    rows = oracle.execute(
        text(f"""
        SELECT CD_ITEM_AGENDAMENTO codigo,
               DS_ITEM_AGENDAMENTO descricao
          FROM DBAMV.ITEM_AGENDAMENTO
         WHERE CD_ITEM_AGENDAMENTO IN ({binds})
        """),
        parametros,
    ).mappings().all()
    return {int(row['codigo']): str(row['descricao'] or '') for row in rows}


def _ordenar_slots(rows: list[dict], categoria: str) -> list[dict]:
    def chave(row: dict):
        horario = row['horario']
        segundos = horario.hour * 3600 + horario.minute * 60 + horario.second
        ordem_horario = -segundos if categoria == 'DISPOSITIVO' else segundos
        return (_data_horario(row), ordem_horario)

    return sorted(rows, key=chave)


def _planejar_lote(
    oracle: Session,
    itens: list[AgendaMedicaRastreioPrescricao],
) -> list[tuple[AgendaMedicaRastreioPrescricao, dict]] | None:
    """Monta o plano mais próximo, permitindo dividir exames em vários dias."""
    descricoes = _carregar_descricoes(oracle, itens)
    classificados = []
    for item in itens:
        descricao = descricoes.get(
            int(item.cd_item_agendamento),
            getattr(item, 'descricao', ''),
        )
        categoria = _classificar_exame(descricao)
        inicio = item.elegivel_em
        rows = _consulta_horarios_mv(
            session=oracle,
            cd_item_agendamento=item.cd_item_agendamento,
            data_inicio=inicio,
            data_fim=inicio + timedelta(days=JANELA_BUSCA_DIAS),
            limite=1500,
            cd_paciente=item.cd_paciente,
            cd_convenio=item.cd_convenio,
            cd_con_pla=item.cd_con_pla,
        )
        if not rows:
            sem_regra_convenio = _consulta_horarios_mv(
                session=oracle,
                cd_item_agendamento=item.cd_item_agendamento,
                data_inicio=inicio,
                data_fim=inicio + timedelta(days=JANELA_BUSCA_DIAS),
                limite=1,
                cd_paciente=item.cd_paciente,
                cd_convenio=None,
                cd_con_pla=None,
            )
            if sem_regra_convenio:
                raise FalhaPlanejamento(
                    'CONVENIO_INCOMPATIVEL',
                    f'O convênio/plano não é aceito para {descricao}.',
                )
            raise FalhaPlanejamento(
                'SEM_VAGA_DISPONIVEL',
                f'Não há vaga disponível para {descricao} nos próximos '
                f'{JANELA_BUSCA_DIAS} dias.',
            )
        classificados.append((item, descricao, categoria, rows))

    classificados.sort(
        key=lambda registro: (
            _prioridade_categoria(registro[2]),
            registro[0].elegivel_em,
            registro[0].id,
        )
    )
    categorias_por_dia: dict[date, set[str]] = defaultdict(set)
    usados: set[int] = set()
    lote: list[tuple[AgendaMedicaRastreioPrescricao, dict]] = []
    for item, descricao, categoria, rows in classificados:
        slot = next(
            (
                row
                for row in _ordenar_slots(rows, categoria)
                if int(row['cd_it_agenda_central']) not in usados
                and _categorias_compativeis(
                    categoria, categorias_por_dia[_data_horario(row)]
                )
            ),
            None,
        )
        if slot is None:
            raise FalhaPlanejamento(
                'CONFLITO_REGRAS',
                f'Não foi possível combinar {descricao} sem violar as regras.',
            )
        usados.add(int(slot['cd_it_agenda_central']))
        slot = dict(slot)
        slot['descricao_exame'] = descricao
        slot['categoria_regra'] = categoria
        categorias_por_dia[_data_horario(slot)].add(categoria)
        lote.append((item, slot))
    return lote


def _selecionar_lote_no_mesmo_dia(
    oracle: Session,
    itens: list[AgendaMedicaRastreioPrescricao],
) -> list[tuple[AgendaMedicaRastreioPrescricao, dict]] | None:
    """Compatibilidade temporária para consumidores anteriores."""
    return _planejar_lote(oracle, itens)


def _agendar_lote_mv(
    oracle: Session,
    lote: list[tuple[AgendaMedicaRastreioPrescricao, dict]],
    grupo: str,
) -> list[dict]:
    connection = oracle.connection().connection
    cursor = connection.cursor()
    resultados = []
    try:
        for item, slot in lote:
            retorno = cursor.var(int)
            slot_id = int(slot['cd_it_agenda_central'])
            agenda_id = int(slot['cd_agenda_central'])
            cursor.callproc(
                'DBAMV.PKG_AGENDAMENTO_WEB.PRC_CONCLUI_AGENDAMENTO_WEB',
                [
                    item.cd_paciente,
                    item.cd_item_agendamento,
                    'A',
                    agenda_id,
                    slot_id,
                    slot_id,
                    None,
                    slot.get('cd_tip_mar'),
                    retorno,
                ],
            )
            if retorno.getvalue() != 1:
                raise RuntimeError(
                    f'MV recusou o item {item.cd_item_agendamento} '
                    f'(retorno {retorno.getvalue()}).'
                )
            sincronizar_contatos_agendamento(
                cursor,
                cd_paciente=item.cd_paciente,
                cd_it_agenda_inicio=slot_id,
                cd_it_agenda_fim=slot_id,
            )
            persistir_convenio_plano_agendamento(
                cursor,
                cd_it_agenda_inicio=slot_id,
                cd_it_agenda_fim=slot_id,
                cd_agenda_central=agenda_id,
                cd_paciente=item.cd_paciente,
                cd_convenio=item.cd_convenio,
                cd_con_pla=item.cd_con_pla,
            )
            profissional = None
            if item.cd_prestador is not None:
                profissional_row = cursor.execute(
                    """
                    SELECT NM_PRESTADOR
                      FROM DBAMV.PRESTADOR
                     WHERE CD_PRESTADOR = :cd_prestador
                    """,
                    {'cd_prestador': item.cd_prestador},
                ).fetchone()
                profissional = (
                    profissional_row[0] if profissional_row else None
                )
            origem_profissional = (
                f'MEDICO SOLICITANTE: {profissional} '
                f'(CODIGO: {item.cd_prestador})'
                if profissional
                else (
                    'PRESTADOR SOLICITANTE: '
                    f'{item.cd_prestador or "NAO INFORMADO"}'
                )
            )
            observacao = (
                'ORIGEM: PRESCRICAO AMBULATORIAL AUTOMATICA | '
                f'{origem_profissional} | GRUPO: {grupo} | '
                f'RASTREIO_ID: {item.id}'
            )
            cursor.execute(
                """
                UPDATE DBAMV.IT_AGENDA_CENTRAL
                   SET DS_OBSERVACAO = SUBSTR(
                         NVL(DS_OBSERVACAO || ' | ', '') || :observacao,
                         1, 4000),
                       DS_OBSERVACAO_GERAL = SUBSTR(
                         NVL(DS_OBSERVACAO_GERAL || ' | ', '') || :observacao,
                         1, 4000)
                 WHERE CD_IT_AGENDA_CENTRAL = :slot
                """,
                {'observacao': observacao, 'slot': slot_id},
            )
            protocolo = cursor.execute(
                """
                SELECT MAX(CD_MOVIMENTO_AGENDA_CENTRAL)
                  FROM DBAMV.IT_MOVIMENTO_AGENDA_CENTRAL
                 WHERE CD_IT_AGENDA_CENTRAL = :slot
                   AND TP_STATUS NOT IN ('E', 'C', 'P', 'T')
                """,
                {'slot': slot_id},
            ).fetchone()[0]
            if protocolo is None:
                raise RuntimeError('MV não retornou protocolo do agendamento.')
            resultados.append({
                'item': item,
                'slot': slot_id,
                'protocolo': int(protocolo),
            })
        connection.commit()
        return resultados
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def processar_agendamentos_automaticos(  # noqa: PLR0912, PLR0915
    oracle: Session,
    postgres: Session,
    *,
    simular: bool = True,
    cd_paciente: int | None = None,
) -> dict:
    """Processa um grupo por paciente; nunca confirma apenas parte do grupo."""
    habilitado = getattr(
        settings,
        'RASTREIO_AGENDAMENTO_AUTOMATICO_HABILITADO',
        False,
    )
    if not simular and not habilitado:
        raise RuntimeError(
            'Agendamento automático do rastreio está desativado. '
            'Use simulação ou habilite explicitamente a funcionalidade.'
        )
    hoje = datetime.now(FUSO_BRASIL).date()
    consulta = select(AgendaMedicaRastreioPrescricao).where(
        AgendaMedicaRastreioPrescricao.status.in_(STATUS_ABERTOS),
    )
    if cd_paciente is not None:
        consulta = consulta.where(
            AgendaMedicaRastreioPrescricao.cd_paciente == cd_paciente
        )
    itens = postgres.scalars(
        consulta
        .order_by(
            AgendaMedicaRastreioPrescricao.cd_paciente,
            AgendaMedicaRastreioPrescricao.elegivel_em,
        )
    ).all()
    grupos = defaultdict(list)
    for item in itens:
        grupos[(item.cd_paciente, item.cd_convenio, item.cd_con_pla)].append(
            item
        )

    resumo = {
        'grupos': len(grupos),
        'agendados': 0,
        'sem_combinacao_valida': 0,
        'excecoes': 0,
        'simulacoes': [],
    }
    for (_, convenio, plano), grupo_itens in grupos.items():
        agora = datetime.now(FUSO_BRASIL).replace(tzinfo=None)
        grupo_id = f'AUTO-{hoje:%Y%m%d}-{uuid4().hex[:10].upper()}'
        if convenio is None or plano is None:
            if simular:
                resumo['simulacoes'].append({
                    'cd_paciente': grupo_itens[0].cd_paciente,
                    'status': 'SEM_CONVENIO_PLANO',
                    'exames': [],
                })
                continue
            erro = 'Convênio ou plano do atendimento não identificado.'
            for item in grupo_itens:
                item.status = 'EXCECAO'
                item.erro_ultima_tentativa = erro
            resumo['excecoes'] += 1
            postgres.commit()
            continue
        try:
            lote = _planejar_lote(oracle, grupo_itens)
            if lote is None:
                if simular:
                    resumo['sem_combinacao_valida'] += 1
                    resumo['simulacoes'].append({
                        'cd_paciente': grupo_itens[0].cd_paciente,
                        'status': 'SEM_COMBINACAO_VALIDA',
                        'exames': [],
                    })
                    continue
                for item in grupo_itens:
                    item.status = 'EXCECAO'
                    item.erro_ultima_tentativa = (
                        'Não foi encontrada combinação válida para os exames '
                        f'nos próximos {JANELA_BUSCA_DIAS} dias.'
                    )
                resumo['sem_combinacao_valida'] += 1
                postgres.commit()
                continue
            if simular:
                resumo['simulacoes'].append({
                    'cd_paciente': grupo_itens[0].cd_paciente,
                    'status': 'PLANEJADA',
                    'exames': [
                        {
                            'rastreio_id': item.id,
                            'cd_item_agendamento': item.cd_item_agendamento,
                            'descricao': slot['descricao_exame'],
                            'categoria': slot['categoria_regra'],
                            'data_hora': slot['horario'].isoformat(),
                            'cd_agenda_central': slot.get(
                                'cd_agenda_central'
                            ),
                            'unidade': slot.get(
                                'ds_unidade_atendimento'
                            ),
                            'cd_it_agenda_central': int(
                                slot['cd_it_agenda_central']
                            ),
                        }
                        for item, slot in lote
                    ],
                })
                continue
            for item in grupo_itens:
                item.tentativas_automaticas += 1
                item.ultima_tentativa_em = agora
                item.grupo_automatico = grupo_id
                item.erro_ultima_tentativa = None
            for item in grupo_itens:
                item.status = 'AGENDANDO'
            postgres.commit()
            resultados = _agendar_lote_mv(oracle, lote, grupo_id)
            for resultado in resultados:
                item = resultado['item']
                item.status = 'AGENDADA'
                item.cd_it_agenda_central = resultado['slot']
                item.protocolo_mv = resultado['protocolo']
                slot_resultado = next(
                    slot for item_lote, slot in lote if item_lote.id == item.id
                )
                item.horario_agendado_original = slot_resultado['horario']
                item.cd_agenda_central_original = slot_resultado.get(
                    'cd_agenda_central'
                )
                item.conciliacao_status = 'PENDENTE'
                item.erro_ultima_tentativa = None
                whatsapp_status, whatsapp_mensagem = (
                    _enviar_confirmacao_whatsapp_agendamento(
                        session=oracle,
                        payload=SimpleNamespace(
                            enviar_confirmacao_whatsapp=True,
                            cd_paciente=item.cd_paciente,
                            cd_item_agendamento=item.cd_item_agendamento,
                            cd_it_agenda_central=resultado['slot'],
                            nr_ddd_celular=None,
                            nr_celular=None,
                            valor_exame=None,
                        ),
                        protocolo=resultado['protocolo'],
                    )
                )
                item.notificacao_status = whatsapp_status
                item.notificacao_mensagem = whatsapp_mensagem
            postgres.commit()
            resumo['agendados'] += len(resultados)
        except FalhaPlanejamento as exc:
            if simular:
                resumo['sem_combinacao_valida'] += 1
                resumo['simulacoes'].append({
                    'cd_paciente': grupo_itens[0].cd_paciente,
                    'status': 'SEM_COMBINACAO_VALIDA',
                    'tipo_excecao': exc.tipo,
                    'motivo': str(exc),
                    'exames': [],
                })
                continue
            postgres.rollback()
            ids = [item.id for item in grupo_itens]
            atuais = postgres.scalars(
                select(AgendaMedicaRastreioPrescricao).where(
                    AgendaMedicaRastreioPrescricao.id.in_(ids)
                )
            ).all()
            for item in atuais:
                item.status = 'EXCECAO'
                item.tipo_excecao = exc.tipo
                item.erro_ultima_tentativa = str(exc)[:1000]
            postgres.commit()
            resumo['excecoes'] += 1
        except Exception as exc:
            if simular:
                resumo['simulacoes'].append({
                    'cd_paciente': grupo_itens[0].cd_paciente,
                    'status': 'ERRO_SIMULACAO',
                    'tipo_excecao': 'ERRO_NAO_CLASSIFICADO',
                    'motivo': str(exc)[:1000],
                    'exames': [],
                })
                resumo['excecoes'] += 1
                continue
            postgres.rollback()
            ids = [item.id for item in grupo_itens]
            atuais = postgres.scalars(
                select(AgendaMedicaRastreioPrescricao).where(
                    AgendaMedicaRastreioPrescricao.id.in_(ids)
                )
            ).all()
            for item in atuais:
                item.status = 'EXCECAO'
                item.grupo_automatico = grupo_id
                item.tentativas_automaticas += 1
                item.ultima_tentativa_em = agora
                item.erro_ultima_tentativa = str(exc)[:1000]
            postgres.commit()
            resumo['excecoes'] += 1
    return resumo
