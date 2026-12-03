from datetime import date, datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app_prontocardio.agenda_medica_models import (
    AgendaMedicaRastreioPrescricao,
)
from app_prontocardio.database import get_session_oracle, get_session_postgres
from app_prontocardio.models import Usuario
from app_prontocardio.security import valida_token_usuario_atual
from app_prontocardio.services.rastreio_agendamento_automatico import (
    processar_agendamentos_automaticos,
)

router = APIRouter(
    prefix='/operacional/rastreio-prescricoes', tags=['operacional']
)
Oracle = Annotated[Session, Depends(get_session_oracle)]
Postgres = Annotated[Session, Depends(get_session_postgres)]
UsuarioAtual = Annotated[Usuario, Depends(valida_token_usuario_atual)]
FUSO_BRASIL = ZoneInfo('America/Sao_Paulo')
TELAS = {'agenda_medica_atendente', 'agenda_medica_admin'}
DIAS_ESPERA = 12


class DescartarInput(BaseModel):
    motivo: str = Field(min_length=5, max_length=1000)


def data_elegivel(data_encerramento_prescricao: datetime) -> date:
    """Primeiro dia permitido: D+12 do encerramento da prescrição."""
    return data_encerramento_prescricao.date() + timedelta(days=DIAS_ESPERA)


def resumir_contagens(contagens_por_status: dict[str, int]) -> dict:
    total_real = sum(contagens_por_status.values())
    return {
        'rastreados': total_real,
        'em_processamento': sum(
            contagens_por_status.get(status_aberto, 0)
            for status_aberto in ('AGUARDANDO_D12', 'LIBERADA', 'AGENDANDO')
        ),
        'excecoes': contagens_por_status.get('EXCECAO', 0),
        'agendados': contagens_por_status.get('AGENDADA', 0),
        'por_status': contagens_por_status,
    }


def _exigir_acesso(usuario: Usuario) -> None:
    if usuario.perfil not in {
        'ti',
        'administrador',
    } and not TELAS.intersection(usuario.telas_permitidas or []):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Usuário sem acesso ao rastreio de prescrições.',
        )


CONSULTA_RASTREIO = text("""
WITH prescritos AS (
    SELECT a.CD_ATENDIMENTO cd_atendimento,
           a.CD_PACIENTE cd_paciente,
           a.DT_ATENDIMENTO data_atendimento,
           pm.CD_PRE_MED cd_pre_med,
           pm.HR_PRE_MED data_prescricao,
           doc.DH_FECHAMENTO data_encerramento_prescricao,
           pm.CD_PRESTADOR cd_prestador,
           a.CD_CONVENIO cd_convenio,
           a.CD_CON_PLA cd_con_pla,
           ipm.CD_ITPRE_MED cd_itpre_med,
           ipm.CD_TIP_PRESC cd_tip_presc,
           COALESCE(rx.EXA_RX_CD_PRO_FAT, lab.CD_PRO_FAT, tp.CD_PRO_FAT)
               codigo_tuss,
           tp.CD_EXA_RX,
           tp.CD_EXA_LAB
      FROM DBAMV.ATENDIME a
      JOIN DBAMV.PRE_MED pm ON pm.CD_ATENDIMENTO = a.CD_ATENDIMENTO
      JOIN DBAMV.PW_DOCUMENTO_CLINICO doc
        ON doc.CD_DOCUMENTO_CLINICO = pm.CD_DOCUMENTO_CLINICO
      JOIN DBAMV.ITPRE_MED ipm ON ipm.CD_PRE_MED = pm.CD_PRE_MED
      JOIN DBAMV.TIP_PRESC tp ON tp.CD_TIP_PRESC = ipm.CD_TIP_PRESC
      LEFT JOIN DBAMV.EXA_RX rx ON rx.CD_EXA_RX = tp.CD_EXA_RX
      LEFT JOIN DBAMV.EXA_LAB lab ON lab.CD_EXA_LAB = tp.CD_EXA_LAB
     WHERE a.TP_ATENDIMENTO = 'A'
       AND a.DT_ATENDIMENTO >= SYSDATE - 2
       AND doc.TP_STATUS = 'FECHADO'
       AND doc.DH_FECHAMENTO IS NOT NULL
       AND NVL(ipm.SN_CANCELADO, 'N') = 'N'
       AND (tp.SN_SOLICITACAO = 'S' OR tp.CD_EXA_RX IS NOT NULL
            OR tp.CD_EXA_LAB IS NOT NULL)
), mapeados AS (
    SELECT p.*, ia.CD_ITEM_AGENDAMENTO,
           CASE WHEN ia.CD_ITEM_AGENDAMENTO IS NOT NULL AND EXISTS (
               SELECT 1
                 FROM DBAMV.AGENDA_CENTRAL ac
                 JOIN DBAMV.AGENDA_CENTRAL_ITEM_AGENDA acia
                   ON acia.CD_AGENDA_CENTRAL = ac.CD_AGENDA_CENTRAL
                  AND acia.CD_ITEM_AGENDAMENTO = ia.CD_ITEM_AGENDAMENTO
                WHERE ac.DT_AGENDA >=
                      TRUNC(p.DATA_ENCERRAMENTO_PRESCRICAO) + :dias_espera
                  AND NVL(ac.SN_ATIVO, 'S') <> 'N'
           ) THEN 1 ELSE 0 END tem_agenda_futura,
           (
               SELECT MIN(iac.CD_IT_AGENDA_CENTRAL)
                 FROM DBAMV.IT_AGENDA_CENTRAL iac
                WHERE iac.CD_PACIENTE = p.CD_PACIENTE
                  AND iac.CD_ITEM_AGENDAMENTO = ia.CD_ITEM_AGENDAMENTO
                  AND iac.HR_AGENDA >= SYSDATE
                  AND NVL(iac.SN_BLOQUEADO, 'N') = 'N'
                  AND NVL(iac.TP_SITUACAO, 'M') <> 'C'
           ) cd_it_agenda_existente,
           ROW_NUMBER() OVER (
               PARTITION BY p.CD_ITPRE_MED
               ORDER BY CASE
                            WHEN ia.CD_ITEM_AGENDAMENTO IS NULL THEN 1 ELSE 0
                        END,
                        ia.CD_ITEM_AGENDAMENTO
           ) ordem
      FROM prescritos p
      LEFT JOIN DBAMV.ITEM_AGENDAMENTO ia
        ON NVL(ia.SN_ATIVO, 'S') = 'S'
       AND ((p.CD_EXA_RX IS NOT NULL AND ia.CD_EXA_RX = p.CD_EXA_RX)
         OR (p.CD_EXA_LAB IS NOT NULL AND ia.CD_EXA_LAB = p.CD_EXA_LAB)
         OR (p.CODIGO_TUSS IS NOT NULL AND ia.CD_PRO_FAT = p.CODIGO_TUSS))
)
SELECT * FROM mapeados WHERE ordem = 1
""")


def _classificar_excecao_sincronizacao(
    row,
) -> tuple[str, str | None, str | None]:
    if row['cd_item_agendamento'] is None:
        return (
            'EXCECAO',
            'SEM_CORRESPONDENCIA',
            'Exame prescrito sem correspondência com item de agendamento.',
        )
    if row['cd_convenio'] is None or row['cd_con_pla'] is None:
        return (
            'EXCECAO',
            'CONVENIO_PLANO_AUSENTE',
            'Convênio ou plano do atendimento não identificado.',
        )
    if row['cd_it_agenda_existente'] is not None:
        return (
            'AGENDADA',
            'JA_AGENDADO',
            'Paciente já possui agendamento futuro para este exame.',
        )
    if not row['tem_agenda_futura']:
        return (
            'EXCECAO',
            'SEM_AGENDA_FUTURA',
            'Não existe agenda futura configurada a partir de '
            f'D+{DIAS_ESPERA}.',
        )
    return 'LIBERADA', None, None


def _classificar_conciliacao(item, atual: dict | None) -> tuple[str, str]:
    if atual is None:
        return 'NAO_LOCALIZADO', 'Agendamento não localizado no SoulMV.'
    if str(atual.get('tp_situacao') or '').upper() == 'C':
        return 'CANCELADO_SOULMV', 'Agendamento cancelado no SoulMV.'
    if (
        int(atual.get('cd_paciente') or 0) != item.cd_paciente
        or int(atual.get('cd_item_agendamento') or 0)
        != item.cd_item_agendamento
    ):
        return (
            'INCONSISTENTE',
            'Paciente ou procedimento difere do registro rastreado.',
        )
    if int(atual.get('duplicados') or 0) > 1:
        return 'DUPLICADO', 'Mais de um agendamento futuro equivalente.'
    if item.horario_agendado_original is not None and (
        atual.get('horario') != item.horario_agendado_original
        or int(atual.get('cd_agenda_central') or 0)
        != int(item.cd_agenda_central_original or 0)
    ):
        return (
            'ALTERADO_SOULMV',
            'Data, horário ou agenda alterados no SoulMV.',
        )
    return 'CONCILIADO', 'Plataforma e SoulMV estão consistentes.'


def sincronizar_prescricoes(oracle: Session, postgres: Session) -> dict:
    """Importa novas prescrições; compartilhado pela API e pelo agendador."""
    rows = (
        oracle
        .execute(CONSULTA_RASTREIO, {'dias_espera': DIAS_ESPERA})
        .mappings()
        .all()
    )
    novos = 0
    for row in rows:
        status_inicial, tipo_excecao, motivo_excecao = (
            _classificar_excecao_sincronizacao(row)
        )
        existente = postgres.scalar(
            select(AgendaMedicaRastreioPrescricao).where(
                AgendaMedicaRastreioPrescricao.cd_itpre_med
                == row['cd_itpre_med']
            )
        )
        if existente is not None:
            encerramento = row['data_encerramento_prescricao']
            existente.data_encerramento_prescricao = encerramento
            existente.elegivel_em = data_elegivel(encerramento)
            if tipo_excecao == 'JA_AGENDADO':
                existente.status = 'AGENDADA'
                existente.tipo_excecao = tipo_excecao
                existente.erro_ultima_tentativa = motivo_excecao
                existente.cd_it_agenda_central = int(
                    row['cd_it_agenda_existente']
                )
            elif existente.status not in {'AGENDADA', 'DESCARTADA'}:
                existente.status = status_inicial
                existente.tipo_excecao = tipo_excecao
                existente.erro_ultima_tentativa = motivo_excecao
                existente.cd_item_agendamento = (
                    int(row['cd_item_agendamento'])
                    if row['cd_item_agendamento'] is not None else None
                )
            if existente.cd_convenio is None and row['cd_convenio']:
                existente.cd_convenio = int(row['cd_convenio'])
            if existente.cd_con_pla is None and row['cd_con_pla']:
                existente.cd_con_pla = int(row['cd_con_pla'])
            continue
        prescricao = row['data_prescricao'] or row['data_atendimento']
        encerramento = row['data_encerramento_prescricao']
        elegivel = data_elegivel(encerramento)
        postgres.add(
            AgendaMedicaRastreioPrescricao(
                cd_itpre_med=int(row['cd_itpre_med']),
                cd_pre_med=int(row['cd_pre_med']),
                cd_atendimento=int(row['cd_atendimento']),
                cd_paciente=int(row['cd_paciente']),
                cd_tip_presc=int(row['cd_tip_presc']),
                cd_item_agendamento=(
                    int(row['cd_item_agendamento'])
                    if row['cd_item_agendamento'] is not None else None
                ),
                data_atendimento=row['data_atendimento'],
                data_prescricao=prescricao,
                data_encerramento_prescricao=encerramento,
                elegivel_em=elegivel,
                status=status_inicial,
                tipo_excecao=tipo_excecao,
                erro_ultima_tentativa=motivo_excecao,
                cd_it_agenda_central=(
                    int(row['cd_it_agenda_existente'])
                    if row['cd_it_agenda_existente'] is not None else None
                ),
                codigo_tuss=(
                    str(row['codigo_tuss']) if row['codigo_tuss'] else None
                ),
                cd_prestador=(
                    int(row['cd_prestador']) if row['cd_prestador'] else None
                ),
                cd_convenio=(
                    int(row['cd_convenio']) if row['cd_convenio'] else None
                ),
                cd_con_pla=(
                    int(row['cd_con_pla']) if row['cd_con_pla'] else None
                ),
            )
        )
        novos += 1
    postgres.commit()
    return {'lidos': len(rows), 'novos': novos, 'dias_espera': DIAS_ESPERA}


@router.post('/sincronizar')
def sincronizar(
    usuario: UsuarioAtual,
    oracle: Oracle,
    postgres: Postgres,
):
    _exigir_acesso(usuario)
    return sincronizar_prescricoes(oracle, postgres)


@router.get('')
def listar(
    usuario: UsuarioAtual,
    oracle: Oracle,
    postgres: Postgres,
    status: Literal[
        'AGUARDANDO_D12', 'LIBERADA', 'AGENDANDO', 'AGENDADA',
        'EXCECAO', 'DESCARTADA'
    ]
    | None = None,
    limite: int = Query(default=200, ge=1, le=500),
):
    _exigir_acesso(usuario)
    hoje = datetime.now(FUSO_BRASIL).date()
    vencidas = postgres.scalars(
        select(AgendaMedicaRastreioPrescricao).where(
            AgendaMedicaRastreioPrescricao.status == 'AGUARDANDO_D12',
            AgendaMedicaRastreioPrescricao.elegivel_em <= hoje,
        )
    ).all()
    for item in vencidas:
        item.status = 'LIBERADA'
    if vencidas:
        postgres.commit()
    consulta = select(AgendaMedicaRastreioPrescricao).order_by(
        AgendaMedicaRastreioPrescricao.data_prescricao.desc()
    )
    if status:
        consulta = consulta.where(
            AgendaMedicaRastreioPrescricao.status == status
        )
    itens = postgres.scalars(consulta.limit(limite)).all()
    contagens_por_status = {
        linha.status: int(linha.quantidade)
        for linha in postgres.execute(
            select(
                AgendaMedicaRastreioPrescricao.status.label('status'),
                func.count(AgendaMedicaRastreioPrescricao.id).label(
                    'quantidade'
                ),
            ).group_by(AgendaMedicaRastreioPrescricao.status)
        ).all()
    }
    resumo = resumir_contagens(contagens_por_status)
    resumo_conciliacao = {
        str(linha.status): int(linha.quantidade)
        for linha in postgres.execute(
            select(
                AgendaMedicaRastreioPrescricao.conciliacao_status.label(
                    'status'
                ),
                func.count(AgendaMedicaRastreioPrescricao.id).label(
                    'quantidade'
                ),
            )
            .where(
                AgendaMedicaRastreioPrescricao.conciliacao_status.is_not(None)
            )
            .group_by(AgendaMedicaRastreioPrescricao.conciliacao_status)
        ).all()
    }
    detalhes = {}
    agendas = {}
    if itens:
        binds = ','.join(f':id{i}' for i in range(len(itens)))
        params = {f'id{i}': item.cd_itpre_med for i, item in enumerate(itens)}
        rows = (
            oracle
            .execute(
                text(f"""
            SELECT ipm.CD_ITPRE_MED cd_itpre_med,
                   p.NM_PACIENTE nm_paciente,
                   tp.DS_TIP_PRESC descricao_prescrita,
                   ia.DS_ITEM_AGENDAMENTO ds_item_agendamento,
                   prest.NM_PRESTADOR medico_solicitante
              FROM DBAMV.ITPRE_MED ipm
              JOIN DBAMV.PRE_MED pm ON pm.CD_PRE_MED = ipm.CD_PRE_MED
              JOIN DBAMV.ATENDIME a ON a.CD_ATENDIMENTO = pm.CD_ATENDIMENTO
              JOIN DBAMV.PACIENTE p ON p.CD_PACIENTE = a.CD_PACIENTE
              JOIN DBAMV.TIP_PRESC tp ON tp.CD_TIP_PRESC = ipm.CD_TIP_PRESC
              LEFT JOIN DBAMV.ITEM_AGENDAMENTO ia
                ON ia.CD_ITEM_AGENDAMENTO = :item_dummy
              LEFT JOIN DBAMV.PRESTADOR prest
                ON prest.CD_PRESTADOR = pm.CD_PRESTADOR
             WHERE ipm.CD_ITPRE_MED IN ({binds})
        """),
                {**params, 'item_dummy': -1},
            )
            .mappings()
            .all()
        )
        detalhes = {int(row['cd_itpre_med']): dict(row) for row in rows}
        itens_agendados = [
            item for item in itens if item.cd_it_agenda_central is not None
        ]
        if itens_agendados:
            agenda_binds = ','.join(
                f':agenda{i}' for i in range(len(itens_agendados))
            )
            agenda_params = {
                f'agenda{i}': item.cd_it_agenda_central
                for i, item in enumerate(itens_agendados)
            }
            agenda_rows = oracle.execute(
                text(f"""
                SELECT i.CD_IT_AGENDA_CENTRAL cd_it_agenda_central,
                       i.CD_AGENDA_CENTRAL cd_agenda_central,
                       i.HR_AGENDA horario_agendado,
                       ua.DS_UNIDADE_ATENDIMENTO unidade_agendada
                  FROM DBAMV.IT_AGENDA_CENTRAL i
                  JOIN DBAMV.AGENDA_CENTRAL ac
                    ON ac.CD_AGENDA_CENTRAL = i.CD_AGENDA_CENTRAL
                  LEFT JOIN DBAMV.UNIDADE_ATENDIMENTO ua
                    ON ua.CD_UNIDADE_ATENDIMENTO =
                       ac.CD_UNIDADE_ATENDIMENTO
                 WHERE i.CD_IT_AGENDA_CENTRAL IN ({agenda_binds})
                """),
                agenda_params,
            ).mappings().all()
            agendas = {
                int(row['cd_it_agenda_central']): dict(row)
                for row in agenda_rows
            }
    resultado = []
    for item in itens:
        detalhe = detalhes.get(item.cd_itpre_med, {})
        agenda = agendas.get(item.cd_it_agenda_central, {})
        resultado.append({
            'id': item.id,
            'cd_itpre_med': item.cd_itpre_med,
            'cd_atendimento': item.cd_atendimento,
            'cd_paciente': item.cd_paciente,
            'cd_item_agendamento': item.cd_item_agendamento,
            'paciente': detalhe.get('nm_paciente'),
            'exame': detalhe.get('descricao_prescrita'),
            'medico_solicitante': detalhe.get('medico_solicitante'),
            'data_prescricao': item.data_prescricao.isoformat(),
            'data_encerramento_prescricao': (
                item.data_encerramento_prescricao.isoformat()
                if item.data_encerramento_prescricao else None
            ),
            'elegivel_em': item.elegivel_em.isoformat(),
            'status': item.status,
            'tipo_excecao': item.tipo_excecao,
            'cd_it_agenda_central': item.cd_it_agenda_central,
            'protocolo_mv': item.protocolo_mv,
            'cd_agenda_central': agenda.get('cd_agenda_central'),
            'horario_agendado': (
                agenda['horario_agendado'].isoformat()
                if agenda.get('horario_agendado') else None
            ),
            'unidade_agendada': agenda.get('unidade_agendada'),
            'grupo_automatico': item.grupo_automatico,
            'tentativas_automaticas': item.tentativas_automaticas,
            'ultima_tentativa_em': (
                item.ultima_tentativa_em.isoformat()
                if item.ultima_tentativa_em else None
            ),
            'erro_ultima_tentativa': item.erro_ultima_tentativa,
            'notificacao_status': item.notificacao_status,
            'notificacao_mensagem': item.notificacao_mensagem,
            'conciliacao_status': item.conciliacao_status,
            'conciliacao_detalhe': item.conciliacao_detalhe,
            'conciliado_em': (
                item.conciliado_em.isoformat() if item.conciliado_em else None
            ),
        })
    return {
        'itens': resultado,
        'total': resumo['rastreados'],
        'exibidos': len(resultado),
        'resumo': resumo,
        'resumo_conciliacao': resumo_conciliacao,
        'dias_espera': DIAS_ESPERA,
    }


@router.post('/conciliar')
def conciliar_agendamentos(
    usuario: UsuarioAtual,
    oracle: Oracle,
    postgres: Postgres,
):
    """Compara com o SoulMV sem realizar qualquer alteração no MV."""
    _exigir_acesso(usuario)
    itens = postgres.scalars(
        select(AgendaMedicaRastreioPrescricao).where(
            AgendaMedicaRastreioPrescricao.status == 'AGENDADA',
            AgendaMedicaRastreioPrescricao.cd_it_agenda_central.is_not(None),
        )
    ).all()
    atuais = {}
    if itens:
        binds = ','.join(f':slot{i}' for i in range(len(itens)))
        params = {
            f'slot{i}': item.cd_it_agenda_central
            for i, item in enumerate(itens)
        }
        rows = oracle.execute(
            text(f"""
            SELECT i.CD_IT_AGENDA_CENTRAL cd_it_agenda_central,
                   i.CD_AGENDA_CENTRAL cd_agenda_central,
                   i.CD_PACIENTE cd_paciente,
                   i.CD_ITEM_AGENDAMENTO cd_item_agendamento,
                   i.HR_AGENDA horario,
                   i.TP_SITUACAO tp_situacao,
                   (
                       SELECT COUNT(*)
                         FROM DBAMV.IT_AGENDA_CENTRAL d
                        WHERE d.CD_PACIENTE = i.CD_PACIENTE
                          AND d.CD_ITEM_AGENDAMENTO = i.CD_ITEM_AGENDAMENTO
                          AND d.HR_AGENDA >= SYSDATE
                          AND NVL(d.TP_SITUACAO, 'M') <> 'C'
                   ) duplicados
              FROM DBAMV.IT_AGENDA_CENTRAL i
             WHERE i.CD_IT_AGENDA_CENTRAL IN ({binds})
            """),
            params,
        ).mappings().all()
        atuais = {
            int(row['cd_it_agenda_central']): dict(row) for row in rows
        }
    agora = datetime.now(FUSO_BRASIL).replace(tzinfo=None)
    contagens: dict[str, int] = {}
    for item in itens:
        atual = atuais.get(int(item.cd_it_agenda_central))
        status, detalhe = _classificar_conciliacao(item, atual)
        item.conciliacao_status = status
        item.conciliacao_detalhe = detalhe
        item.conciliado_em = agora
        if atual is not None and item.horario_agendado_original is None:
            item.horario_agendado_original = atual.get('horario')
            item.cd_agenda_central_original = atual.get('cd_agenda_central')
        contagens[status] = contagens.get(status, 0) + 1
    postgres.commit()
    return {
        'modo': 'SOMENTE_LEITURA_SOULMV',
        'verificados': len(itens),
        'por_status': contagens,
        'executado_em': agora.isoformat(),
    }


@router.post('/simular/{cd_paciente}')
def simular_planejamento(
    cd_paciente: int,
    usuario: UsuarioAtual,
    oracle: Oracle,
    postgres: Postgres,
):
    """Planeja horários sem reservar ou gravar qualquer dado no SoulMV."""
    _exigir_acesso(usuario)
    resultado = processar_agendamentos_automaticos(
        oracle,
        postgres,
        simular=True,
        cd_paciente=cd_paciente,
    )
    return {
        'modo': 'SIMULACAO',
        'gravado_no_soulmv': False,
        'gerado_em': datetime.now(FUSO_BRASIL).isoformat(),
        **resultado,
    }


@router.patch('/{rastreio_id}/descartar')
def descartar(
    rastreio_id: int,
    payload: DescartarInput,
    usuario: UsuarioAtual,
    postgres: Postgres,
):
    _exigir_acesso(usuario)
    item = postgres.get(AgendaMedicaRastreioPrescricao, rastreio_id)
    if item is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='Item não encontrado.'
        )
    if item.status == 'AGENDADA':
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail='Exame já agendado.'
        )
    item.status = 'DESCARTADA'
    item.motivo_descarte = payload.motivo.strip()
    item.atualizado_por_id = usuario.id
    item.atualizado_por_nome = usuario.nome
    postgres.commit()
    return {'id': item.id, 'status': item.status}
