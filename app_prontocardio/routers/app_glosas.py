import hashlib
import unicodedata
from datetime import datetime
from decimal import Decimal
from http import HTTPStatus
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import String, and_, cast, false, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app_prontocardio.database import get_session_oracle, get_session_postgres
from app_prontocardio.models import (
    ConciliacaoFaturamento,
    ConciliacaoFaturamentoRemessa,
    EmpresaEmissora,
    ModelContaAtendimento,
    ModelConvenio,
    ModelHpcPaciente,
    PrazoRecursoConvenio,
    RegistroGlosa,
    RegistroGlosaDemonstrativoIpm,
    TipoAtendimento,
    Tiss,
    Usuario,
)
from app_prontocardio.schema import (
    Atendimento,
    Atendimentos,
    ConvenioList,
    FilterSearch,
    Message,
    PrazoRecursoConvenioInput,
    PrazoRecursoConvenioList,
    RegistroGlosaCreate,
    RegistroGlosaDescricaoAgrupadaPublic,
    RegistroGlosaDescricaoAgrupadaUpdate,
    RegistroGlosaPublic,
    RegistroGlosaRecebimentoUpdate,
    RegistroGlosas,
    TissList,
)
from app_prontocardio.security import valida_token_usuario_atual
from app_prontocardio.services.pdf_recurso_glosa import (
    cnpj_recurso_convenio,
    contato_recurso_usuario,
    formatar_cnpj,
    gerar_pdf_recurso_glosa,
    preencher_processo_recurso_issec,
)
from app_prontocardio.services.processo_recurso import (
    sincronizar_processo_recurso_issec,
)

router = APIRouter(prefix='/app_glosas', tags=['app_glosas'])

ValidaUsuarioAtual = Annotated[Usuario, Depends(valida_token_usuario_atual)]
SessionPostgres = Annotated[Session, Depends(get_session_postgres)]
TEXT_FILTER_FIELDS = {'nm_paciente', 'nm_convenio', 'descricao'}
ORACLE_IN_MAX_VALUES = 1000
HONORARIOS_QUERY_CHUNK_SIZE = 250
HONORARIOS_MINIMO_DETALHES = 2
MAX_PROCESSOS_PDF_TRIAGEM = 100
HONORARIOS_TOLERANCIA = Decimal('0.02')
REGISTRO_GLOSA_PAYLOAD_EXCLUDE = {'demonstrativo_id_registro'}


def _is_oracle_connect_timeout(exc: SQLAlchemyError) -> bool:
    error_texts = [str(exc)]

    orig_error = getattr(exc, 'orig', None)
    if orig_error is not None:
        error_texts.append(str(orig_error))

    cause = exc.__cause__
    if cause is not None:
        error_texts.append(str(cause))

    return any('ORA-12170' in text for text in error_texts)


def _get_registro_glosa_or_404(
    glosa_id: int,
    session: Session,
) -> RegistroGlosa:
    registro_glosa = session.get(RegistroGlosa, glosa_id)
    if registro_glosa is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Registro de glosa nao encontrado.',
        )

    return registro_glosa


def _data_criacao_sao_paulo():
    return datetime.now(ZoneInfo('America/Sao_Paulo')).replace(tzinfo=None)


def _executar_conta_atendimento_sem_duplicidade(session: Session, query):
    return session.execute(query).unique().scalars().all()


def _valor_atendimento(row, field_name):
    if isinstance(row, dict):
        return row.get(field_name)
    return getattr(row, field_name, None)


def _texto_sem_acentos(value) -> str:
    return ''.join(
        character
        for character in unicodedata.normalize('NFKD', str(value or ''))
        if not unicodedata.combining(character)
    ).casefold()


def _eh_honorario_medico_internacao(row) -> bool:
    grupo = _texto_sem_acentos(_valor_atendimento(row, 'ds_gru_fat'))
    tipo = _valor_atendimento(row, 'tp_atendimento')
    if isinstance(tipo, TipoAtendimento):
        tipo = tipo.value
    return (
        'honorarios medicos' in grupo
        and _texto_sem_acentos(tipo) == 'internacao'
    )


def _consultar_honorarios_individualizados(
    session: Session,
    rows,
) -> dict[tuple[int, int], list[dict]]:
    chaves = sorted({
        (
            int(_valor_atendimento(row, 'cd_reg')),
            int(_valor_atendimento(row, 'cd_lancamento')),
        )
        for row in rows
        if _eh_honorario_medico_internacao(row)
        and _valor_atendimento(row, 'cd_reg') is not None
        and _valor_atendimento(row, 'cd_lancamento') is not None
    })
    detalhes_por_lancamento: dict[tuple[int, int], list[dict]] = {}
    for start in range(0, len(chaves), HONORARIOS_QUERY_CHUNK_SIZE):
        chunk = chaves[start : start + HONORARIOS_QUERY_CHUNK_SIZE]
        params = {}
        criterios = []
        for index, (cd_reg, cd_lancamento) in enumerate(chunk):
            params[f'cd_reg_{index}'] = cd_reg
            params[f'cd_lancamento_{index}'] = cd_lancamento
            criterios.append(
                '(im.cd_reg_fat = :cd_reg_{index} '
                'AND im.cd_lancamento = :cd_lancamento_{index})'.format(
                    index=index
                )
            )
        if not criterios:
            continue
        query = text(f"""
            SELECT
                im.cd_reg_fat AS cd_reg,
                im.cd_lancamento AS cd_lancamento,
                im.cd_prestador AS cd_prestador,
                p.nm_prestador AS nm_prestador,
                TO_CHAR(im.cd_ati_med) AS cd_ati_med,
                am.ds_ati_med AS ds_ati_med,
                im.vl_liquido AS vl_total_conta
            FROM dbamv.itlan_med im
            LEFT JOIN dbamv.prestador p
              ON p.cd_prestador = im.cd_prestador
            LEFT JOIN dbamv.ati_med am
              ON am.cd_ati_med = im.cd_ati_med
            WHERE ({' OR '.join(criterios)})
              AND NVL(im.tp_pagamento, 'P') <> 'C'
              AND NVL(im.vl_liquido, 0) > 0
            ORDER BY
                im.cd_reg_fat,
                im.cd_lancamento,
                im.cd_ati_med,
                im.cd_prestador
        """)
        for row in session.execute(query, params).mappings():
            detalhe = dict(row)
            chave = (
                int(detalhe['cd_reg']),
                int(detalhe['cd_lancamento']),
            )
            detalhes_por_lancamento.setdefault(chave, []).append(detalhe)
    return detalhes_por_lancamento


def _expandir_honorarios_medicos(
    session: Session,
    rows,
) -> list[Atendimento]:
    detalhes_por_lancamento = _consultar_honorarios_individualizados(
        session,
        rows,
    )
    atendimentos = []
    for row in rows:
        atendimento = Atendimento.model_validate(row, from_attributes=True)
        chave = (atendimento.cd_reg, atendimento.cd_lancamento)
        detalhes = detalhes_por_lancamento.get(chave, [])
        if (
            len(detalhes) < HONORARIOS_MINIMO_DETALHES
            or atendimento.vl_total_conta is None
        ):
            atendimentos.append(atendimento)
            continue
        total_individual = sum(
            (Decimal(str(item['vl_total_conta'])) for item in detalhes),
            start=Decimal('0.00'),
        )
        diferenca = abs(total_individual - atendimento.vl_total_conta)
        if diferenca > HONORARIOS_TOLERANCIA:
            atendimentos.append(atendimento)
            continue
        for detalhe in detalhes:
            valor = Decimal(str(detalhe['vl_total_conta']))
            atendimentos.append(
                atendimento.model_copy(
                    update={
                        'cd_prestador': detalhe.get('cd_prestador'),
                        'nm_prestador': detalhe.get('nm_prestador'),
                        'cd_ati_med': detalhe.get('cd_ati_med'),
                        'ds_ati_med': detalhe.get('ds_ati_med'),
                        'vl_unitario': valor,
                        'vl_total_conta': valor,
                        'vl_total_registro': valor,
                        'vl_honorario_unitario': valor,
                    }
                )
            )
    return atendimentos


def _vinculo_de_outro_lancamento_da_conta(
    session: Session,
    vinculo: RegistroGlosaDemonstrativoIpm,
    registro_destino: RegistroGlosa,
) -> bool:
    """A linha do demonstrativo está presa à glosa original de outro registro.

    O mesmo item glosado em dias diferentes (ex.: um medicamento por dia)
    vira um lançamento por dia no MV, mas a importação do demonstrativo pode
    ter ligado todas as linhas à glosa de um só lançamento. A linha pode
    passar para a tratativa em que a tela a mostra se a glosa atual é da
    mesma remessa, atendimento, conta e motivo e ainda não tem tratativa
    (recurso ou acato) própria. Vale também no mesmo lançamento: a linha
    presa à glosa original vai para o recurso que ele já tem (conta 24829).
    """
    atual = session.get(RegistroGlosa, vinculo.registro_glosa_id)
    if atual is None or atual.valor_recursado is not None:
        return False
    return (
        atual.cd_remessa == registro_destino.cd_remessa
        and atual.cd_atendimento == registro_destino.cd_atendimento
        and atual.conta == registro_destino.conta
        and atual.motivo_glosa == registro_destino.motivo_glosa
    )


def _vincular_tratativa_ao_demonstrativo(
    session: Session,
    registro_origem: RegistroGlosa,
    registro_tratativa: RegistroGlosa,
    id_registro: str | None,
) -> None:
    id_normalizado = str(id_registro or '').strip()
    if not id_normalizado:
        return
    vinculo = session.get(RegistroGlosaDemonstrativoIpm, id_normalizado)
    if vinculo is None or (
        vinculo.registro_glosa_id
        not in {registro_origem.id, registro_tratativa.id}
        and not _vinculo_de_outro_lancamento_da_conta(
            session, vinculo, registro_tratativa
        )
    ):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'A linha do demonstrativo nao pertence ao item de glosa '
                'selecionado.'
            ),
        )
    vinculo.registro_glosa_id = registro_tratativa.id


def _linha_compartilha_registro_demonstrativo(
    session: Session,
    registro_glosa_id: int,
    id_registro: str | None,
) -> bool:
    if not str(id_registro or '').strip():
        return False
    quantidade = session.scalar(
        select(func.count())
        .select_from(RegistroGlosaDemonstrativoIpm)
        .where(
            RegistroGlosaDemonstrativoIpm.registro_glosa_id
            == registro_glosa_id
        )
    )
    return int(quantidade or 0) > 1


def _registros_da_glosa_conciliada(
    registro_glosa: RegistroGlosa,
    session: Session,
) -> tuple[ConciliacaoFaturamentoRemessa, list[RegistroGlosa]] | None:
    if registro_glosa.conciliacao_remessa_id is None:
        return None
    conciliacao_remessa = session.get(
        ConciliacaoFaturamentoRemessa,
        registro_glosa.conciliacao_remessa_id,
    )
    if conciliacao_remessa is None:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='A origem da glosa na conciliacao nao foi encontrada.',
        )
    registros = session.scalars(
        select(RegistroGlosa).where(
            RegistroGlosa.conciliacao_remessa_id
            == registro_glosa.conciliacao_remessa_id
        )
    ).all()
    return conciliacao_remessa, registros


def _validar_alocacao_glosa_conciliada(
    registro_origem: RegistroGlosa,
    payload: RegistroGlosaCreate,
    session: Session,
    registro_substituido_id: int | None = None,
) -> tuple[list[RegistroGlosa], Decimal] | None:
    origem = _registros_da_glosa_conciliada(registro_origem, session)
    if origem is None:
        return None
    conciliacao_remessa, registros = origem
    if (
        payload.cd_remessa != registro_origem.cd_remessa
        or payload.conta != registro_origem.conta
        or payload.cd_lancamento != registro_origem.cd_lancamento
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'Remessa, conta e lancamento do item de origem nao podem '
                'ser alterados.'
            ),
        )

    valor_outros_itens = sum(
        (
            item.valor_recursado
            for item in registros
            if item.id != registro_substituido_id
            and item.sn_ativo == 'true'
            and item.valor_recursado is not None
        ),
        start=Decimal('0.00'),
    )
    valor_alocado = valor_outros_itens + (
        payload.valor_recursado or Decimal('0.00')
    )
    if valor_alocado > conciliacao_remessa.valor_glosado:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'A soma dos itens tratados nao pode exceder o valor glosado '
                'da remessa na conciliacao.'
            ),
        )
    return registros, valor_alocado


def _registros_do_mesmo_item(
    registro_origem: RegistroGlosa,
    session: Session,
    demonstrativo_id_registro: str | None = None,
) -> list[RegistroGlosa]:
    filtros = [
        RegistroGlosa.cd_remessa == registro_origem.cd_remessa,
        RegistroGlosa.cd_atendimento == registro_origem.cd_atendimento,
        RegistroGlosa.conta == registro_origem.conta,
        RegistroGlosa.cd_prestador == registro_origem.cd_prestador,
    ]
    if registro_origem.cd_lancamento is None:
        filtros.append(RegistroGlosa.cd_lancamento.is_(None))
    else:
        filtros.append(
            RegistroGlosa.cd_lancamento == registro_origem.cd_lancamento
        )
    if registro_origem.conciliacao_remessa_id is None:
        filtros.append(RegistroGlosa.conciliacao_remessa_id.is_(None))
    else:
        filtros.append(
            RegistroGlosa.conciliacao_remessa_id
            == registro_origem.conciliacao_remessa_id
        )
    if registro_origem.motivo_glosa is None:
        filtros.append(RegistroGlosa.motivo_glosa.is_(None))
    else:
        filtros.append(
            RegistroGlosa.motivo_glosa == registro_origem.motivo_glosa
        )
    registros = session.scalars(
        select(RegistroGlosa)
        .where(*filtros)
        .order_by(RegistroGlosa.id)
    ).all()
    id_demonstrativo = str(demonstrativo_id_registro or '').strip()
    if not id_demonstrativo:
        return registros

    registro_vinculado_id = session.scalar(
        select(RegistroGlosaDemonstrativoIpm.registro_glosa_id).where(
            RegistroGlosaDemonstrativoIpm.id_registro == id_demonstrativo
        )
    )
    if registro_vinculado_id is None:
        return registros

    ids_da_linha = {registro_origem.id, registro_vinculado_id}
    return [registro for registro in registros if registro.id in ids_da_linha]


def _resolver_registro_tratativa(
    registro_origem: RegistroGlosa,
    payload: RegistroGlosaCreate,
    registros_item: list[RegistroGlosa],
) -> RegistroGlosa | None:
    if (
        registro_origem.sn_glosado == payload.sn_glosado
        and registro_origem.sn_ativo == 'true'
    ):
        return registro_origem

    candidatos = [
        registro
        for registro in registros_item
        if registro.sn_glosado == payload.sn_glosado
        and registro.id != registro_origem.id
    ]
    if not candidatos:
        return None
    return next(
        (
            registro
            for registro in candidatos
            if registro.sn_ativo == 'true'
        ),
        candidatos[-1],
    )


def _travar_item_glosa(session: Session, registro: RegistroGlosa) -> None:
    """Serializa, na transação, gravações de tratativa do mesmo item.

    Dois envios quase simultâneos do mesmo item (duplo clique, lote reenviado)
    não enxergavam um ao outro e gravavam a mesma tratativa duas vezes.
    """
    bind = session.get_bind()
    if bind is None or bind.dialect.name != 'postgresql':
        return
    chave = '|'.join(
        str(valor if valor is not None else '')
        for valor in (
            registro.cd_remessa,
            registro.cd_atendimento,
            registro.conta,
            registro.cd_lancamento,
            registro.cd_prestador,
        )
    )
    # bigint com sinal a partir do hash da chave do item
    trava = int.from_bytes(
        hashlib.sha256(chave.encode()).digest()[:8], 'big', signed=True
    )
    session.execute(
        text('SELECT pg_advisory_xact_lock(:trava)'), {'trava': trava}
    )


def _tratativa_identica_existente(
    session: Session,
    registro: RegistroGlosa,
    payload: RegistroGlosaCreate,
) -> RegistroGlosa | None:
    """Tratativa ativa idêntica do mesmo item (mesma linha, tipo, qtd e valor).

    Busca pela chave exata da linha, sem a restrição do vínculo com o
    demonstrativo; assim um reenvio reaproveita a tratativa já gravada mesmo
    quando já existem cópias. Linhas legadas sem lançamento ficam de fora.
    """
    if not registro.cd_lancamento or payload.valor_recursado is None:
        return None
    candidatos = session.scalars(
        select(RegistroGlosa)
        .where(
            RegistroGlosa.cd_remessa == registro.cd_remessa,
            RegistroGlosa.cd_atendimento == registro.cd_atendimento,
            RegistroGlosa.conta == registro.conta,
            RegistroGlosa.cd_lancamento == registro.cd_lancamento,
            RegistroGlosa.cd_prestador == registro.cd_prestador,
            RegistroGlosa.sn_ativo == 'true',
            RegistroGlosa.sn_glosado == payload.sn_glosado,
            RegistroGlosa.qtd_recursado == payload.qtd_recursado,
            RegistroGlosa.valor_recursado == payload.valor_recursado,
        )
        .order_by(RegistroGlosa.id.desc())
    ).all()
    return next(
        (
            candidato
            for candidato in candidatos
            if candidato.status_tratativa != 'pendente'
        ),
        None,
    )


def _validar_limites_tratativas_item(
    registro_destino: RegistroGlosa | None,
    payload: RegistroGlosaCreate,
    registros_item: list[RegistroGlosa],
) -> None:
    destino_id = registro_destino.id if registro_destino is not None else None
    registros_ativos = [
        registro
        for registro in registros_item
        if registro.id != destino_id
        and registro.sn_ativo == 'true'
        and registro.status_tratativa != 'pendente'
    ]
    quantidade_total = sum(
        (
            registro.qtd_recursado or Decimal('0.00')
            for registro in registros_ativos
        ),
        start=payload.qtd_recursado or Decimal('0.00'),
    )
    valor_total = sum(
        (
            registro.valor_recursado or Decimal('0.00')
            for registro in registros_ativos
        ),
        start=payload.valor_recursado or Decimal('0.00'),
    )
    if quantidade_total > payload.qtd_registro:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'A soma das quantidades recursada e acatada nao pode '
                'ultrapassar a quantidade do item.'
            ),
        )
    if valor_total > payload.valor:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'A soma dos valores recursado e acatado nao pode '
                'ultrapassar o valor do item.'
            ),
        )


def _sincronizar_itens_pendentes_glosa(
    registros: list[RegistroGlosa],
    valor_alocado: Decimal,
    valor_glosado: Decimal,
) -> None:
    tratativa_concluida = valor_alocado == valor_glosado
    for registro in registros:
        if (
            registro.valor_recursado is None
            and registro.processo_recurso is None
            and registro.dt_recurso is None
        ):
            registro.sn_ativo = 'not' if tratativa_concluida else 'true'


def _desfazer_tratativa_glosa_conciliada(
    registro_glosa: RegistroGlosa,
    conciliacao_remessa: ConciliacaoFaturamentoRemessa,
    session: Session,
) -> None:
    if any(
        value is not None
        for value in (
            registro_glosa.dt_recebimento,
            registro_glosa.valor_recebido,
            registro_glosa.qtd_recebida,
            registro_glosa.observacao_recebimento,
        )
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'Nao e possivel desfazer uma glosa com recebimento '
                'registrado.'
            ),
        )

    conciliacao = session.get(
        ConciliacaoFaturamento,
        conciliacao_remessa.conciliacao_id,
    )
    descricao_item = str(
        registro_glosa.descricao_item
        or registro_glosa.procedimento
        or 'Item da remessa'
    ).strip()

    tipo_tratativa = registro_glosa.status_tratativa
    registro_glosa.processo_recurso = None
    registro_glosa.qtd_recursado = None
    registro_glosa.valor_recursado = None
    registro_glosa.dt_recurso = None
    registro_glosa.descricao_glosa_agrupada = None
    if tipo_tratativa == 'recurso':
        registro_glosa.descricao_recurso_agrupada = None
    elif tipo_tratativa == 'acato':
        registro_glosa.descricao_acato_agrupada = None
    registro_glosa.dt_pagamento = (
        conciliacao.data_recebimento if conciliacao is not None else None
    )
    registro_glosa.descricao_glosa = (
        f'{descricao_item}. Pendente de tratativa da NFS-e '
        f'{conciliacao.numero_nfse if conciliacao is not None else "-"}.'
    )
    registro_glosa.sn_glosado = 'true'
    registro_glosa.sn_ativo = 'true'


def _desfazer_tratativa_glosa_independente(
    registro_glosa: RegistroGlosa,
    session: Session,
) -> None:
    """Desfaz só o acato/recurso; o item glosado continua tratável.

    O item permanece ativo como pendente no processo original. Ele só é
    inativado quando já está pendente (exclusão do lançamento) ou quando
    outro registro ativo do mesmo item continua representando a glosa.
    """
    if any(
        value is not None
        for value in (
            registro_glosa.dt_recebimento,
            registro_glosa.valor_recebido,
            registro_glosa.qtd_recebida,
            registro_glosa.observacao_recebimento,
        )
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'Nao e possivel desfazer uma glosa com recebimento '
                'registrado.'
            ),
        )
    tipo_tratativa = registro_glosa.status_tratativa
    outro_registro_ativo = any(
        item.id != registro_glosa.id and item.sn_ativo == 'true'
        for item in _registros_do_mesmo_item(registro_glosa, session)
    )
    if tipo_tratativa == 'pendente' or outro_registro_ativo:
        registro_glosa.sn_ativo = 'not'
        return

    descricao_item = str(
        registro_glosa.descricao_item
        or registro_glosa.procedimento
        or 'Item glosado'
    ).strip()
    registro_glosa.processo_recurso = None
    registro_glosa.qtd_recursado = None
    registro_glosa.valor_recursado = None
    registro_glosa.dt_recurso = None
    registro_glosa.descricao_glosa_agrupada = None
    if tipo_tratativa == 'recurso':
        registro_glosa.descricao_recurso_agrupada = None
    else:
        registro_glosa.descricao_acato_agrupada = None
    registro_glosa.descricao_glosa = (
        f'{descricao_item}. Pendente de tratativa.'
    )
    registro_glosa.sn_glosado = 'true'
    registro_glosa.sn_ativo = 'true'


def _aplicar_filtros_conta_atendimento(query, filtros: dict):
    for chave, valor in filtros.items():
        if chave == 'escopo_lote':
            if not valor:
                query = query.where(false())
                continue
            query = query.where(or_(*(
                and_(
                    ModelContaAtendimento.cd_remessa == remessa,
                    ModelContaAtendimento.cd_atendimento == atendimento,
                    ModelContaAtendimento.cd_reg == conta,
                    func.trim(ModelContaAtendimento.nr_guia) == guia,
                )
                for remessa, atendimento, conta, guia in valor
            )))
            continue
        if chave == 'identidades_processo':
            if not valor:
                query = query.where(false())
                continue
            query = query.where(or_(*(
                and_(
                    ModelContaAtendimento.cd_remessa == cd_remessa,
                    ModelContaAtendimento.cd_atendimento == cd_atendimento,
                    ModelContaAtendimento.cd_reg == conta,
                    (
                        ModelContaAtendimento.cd_lancamento.is_(None)
                        if cd_lancamento is None
                        else ModelContaAtendimento.cd_lancamento
                        == cd_lancamento
                    ),
                )
                for cd_remessa, cd_atendimento, conta, cd_lancamento in valor
            )))
            continue
        if hasattr(ModelContaAtendimento, chave):
            coluna = getattr(ModelContaAtendimento, chave)
            if chave == 'tp_atendimento':
                if isinstance(valor, TipoAtendimento):
                    query = query.where(coluna == valor.value)
                continue

            if chave in {'cd_paciente', 'cd_atendimento'} and isinstance(
                valor,
                tuple,
            ):
                if not valor:
                    query = query.where(false())
                    continue

                grupos = (
                    valor[indice : indice + ORACLE_IN_MAX_VALUES]
                    for indice in range(0, len(valor), ORACLE_IN_MAX_VALUES)
                )
                query = query.where(
                    or_(*(coluna.in_(grupo) for grupo in grupos))
                )
                continue

            if chave in TEXT_FILTER_FIELDS and isinstance(valor, str):
                query = query.where(coluna.ilike(f'%{valor}%'))
            else:
                query = query.where(coluna == valor)

    return query


def _resolver_filtro_processo(
    session: Session,
    filtros: dict,
) -> dict:
    filtros_resolvidos = dict(filtros)
    processo = str(filtros_resolvidos.pop('processo', '') or '').strip()
    recurso = str(filtros_resolvidos.pop('processo_recurso', '') or '').strip()
    protocolo = str(filtros_resolvidos.pop('numero_protocolo', '') or '').strip()
    if not any((processo, recurso, protocolo)):
        return filtros_resolvidos
    query = select(
        RegistroGlosa.cd_remessa, RegistroGlosa.cd_atendimento,
        RegistroGlosa.conta, RegistroGlosa.cd_lancamento,
    ).where(RegistroGlosa.sn_ativo == 'true')
    if processo or recurso:
        query = query.where(
            RegistroGlosa.origem_registro == 'triagem',
            RegistroGlosa.dt_recurso.is_not(None),
        )
    if processo:
        query = query.where(func.lower(func.trim(
            RegistroGlosa.processo_controle_fatura_gab
        )) == processo.casefold())
    if recurso:
        query = query.where(func.lower(func.trim(
            RegistroGlosa.processo_recurso
        )) == recurso.casefold())
    if protocolo:
        ids = session.execute(text("""
            SELECT DISTINCT t.registro_glosa_id
              FROM api_prontocardio.registros_glosa_demonstrativo_ipm t
              JOIN api_prontocardio.demonstrativo_conta_ipm d
                ON d.id_registro = t.id_registro
             WHERE LOWER(BTRIM(d.numero_protocolo)) = :protocolo
        """), {'protocolo': protocolo.casefold()}).scalars().all()
        query = query.where(RegistroGlosa.id.in_(ids))
    identidades = tuple(session.execute(query.distinct()).all())
    filtros_resolvidos['identidades_processo'] = identidades
    return filtros_resolvidos


def _resolver_filtro_nome_paciente(
    session: Session,
    filtros: dict,
) -> dict:
    filtros_resolvidos = dict(filtros)
    nome_paciente = filtros_resolvidos.pop('nm_paciente', None)
    if not isinstance(nome_paciente, str):
        return filtros_resolvidos

    codigos_paciente = tuple(
        session.scalars(
            select(ModelHpcPaciente.cd_paciente).where(
                ModelHpcPaciente.paciente.ilike(f'%{nome_paciente}%')
            )
        )
    )
    filtros_resolvidos['cd_paciente'] = codigos_paciente
    return filtros_resolvidos


def _resolver_filtro_guia(session: Session, filtros: dict) -> dict:
    filtros_resolvidos = dict(filtros)
    numero_guia = str(filtros_resolvidos.pop('nr_guia', '') or '').strip()
    if not numero_guia:
        return filtros_resolvidos
    filtros_resolvidos['guia_resolvida'] = numero_guia
    if filtros_resolvidos.get('cd_atendimento') is not None:
        return filtros_resolvidos

    atendimentos = tuple(session.scalars(
        text(
            'SELECT DISTINCT cd_atendimento '
            'FROM dbamv.guia '
            'WHERE nr_guia = :nr_guia '
            'AND cd_atendimento IS NOT NULL'
        ),
        {'nr_guia': numero_guia},
    ))
    filtros_resolvidos['cd_atendimento'] = atendimentos
    return filtros_resolvidos


def _filtrar_linhas_por_guia(rows, numero_guia: str | None):
    if not numero_guia:
        return rows
    return [
        row
        for row in rows
        if str(row.nr_guia or '').strip() == numero_guia
    ]


def _excluir_convenios_desabilitados(query, codigos_desabilitados):
    if codigos_desabilitados:
        return query.where(
            ModelContaAtendimento.cd_convenio.not_in(codigos_desabilitados)
        )
    return query


def _consultar_convenios_ativos_oracle(session_oracle: Session):
    return session_oracle.execute(
        select(
            ModelConvenio.cd_convenio,
            ModelConvenio.nm_convenio,
        )
        .where(ModelConvenio.sn_ativo == 'S')
        .where(ModelConvenio.nm_convenio.is_not(None))
        .order_by(ModelConvenio.nm_convenio)
    ).all()


@router.get(
    '/',
    status_code=HTTPStatus.OK,
    response_model=Atendimentos,
)
def conta_atendimento(
    usuario_atual: ValidaUsuarioAtual,
    campos_pesquisados: Annotated[FilterSearch, Depends()],
    session_postgres: SessionPostgres,
    tp_atendimento: TipoAtendimento = Query(
        default=None,
    ),
    session: Session = Depends(get_session_oracle),
):

    try:
        filtros = campos_pesquisados.model_dump(
            exclude_unset=True,
            exclude_none=True,
        )

        offset = filtros.pop('offset', campos_pesquisados.offset)
        limit = filtros.pop('limit', campos_pesquisados.limit)
        if tp_atendimento is not None:
            filtros['tp_atendimento'] = tp_atendimento
        if not filtros:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail=(
                    'Informe pelo menos um criterio para realizar a pesquisa.'
                ),
            )

        lote = str(filtros.pop('numero_lote', '') or '').strip()
        if lote:
            from app_prontocardio.services.filtros_guia_lote import (
                registros_no_escopo,
            )

            escopo = registros_no_escopo(session_postgres, lote=lote)
            filtros['escopo_lote'] = sorted({
                (r['cd_remessa'], r['cd_atendimento'], r['conta'], r['guia'])
                for r in escopo if r['cd_atendimento'] and r['guia']
            })
        filtros = _resolver_filtro_processo(session_postgres, filtros)
        filtros = _resolver_filtro_guia(session, filtros)
        filtros = _resolver_filtro_nome_paciente(session, filtros)
        guia_resolvida = filtros.pop('guia_resolvida', None)
        if guia_resolvida:
            # Apply the exact guide to counts and pagination as well.
            filtros['nr_guia'] = guia_resolvida

        codigos_desabilitados = tuple(
            session_postgres.scalars(
                select(PrazoRecursoConvenio.cd_convenio).where(
                    PrazoRecursoConvenio.habilitado.is_(False)
                )
            )
        )
        pacientes_filtrados = _excluir_convenios_desabilitados(
            _aplicar_filtros_conta_atendimento(
                select(ModelContaAtendimento.cd_paciente).group_by(
                    ModelContaAtendimento.cd_paciente
                ),
                filtros,
            ),
            codigos_desabilitados,
        ).subquery()
        total = (
            session.scalar(
                select(func.count()).select_from(pacientes_filtrados)
            )
            or 0
        )

        pacientes_query = _excluir_convenios_desabilitados(
            _aplicar_filtros_conta_atendimento(
                select(ModelContaAtendimento.cd_paciente)
                .group_by(ModelContaAtendimento.cd_paciente)
                .order_by(
                    func.min(ModelContaAtendimento.nm_paciente),
                    ModelContaAtendimento.cd_paciente,
                ),
                filtros,
            ),
            codigos_desabilitados,
        ).offset(offset)
        if limit is not None:
            pacientes_query = pacientes_query.limit(limit)

        pacientes_paginados = pacientes_query.subquery()

        query = _excluir_convenios_desabilitados(
            _aplicar_filtros_conta_atendimento(
                select(ModelContaAtendimento),
                filtros,
            ),
            codigos_desabilitados,
        ).where(
            ModelContaAtendimento.cd_paciente.in_(
                select(pacientes_paginados.c.cd_paciente)
            )
        )
        query = query.order_by(
            ModelContaAtendimento.nm_paciente,
            ModelContaAtendimento.cd_remessa,
            ModelContaAtendimento.cd_atendimento,
            ModelContaAtendimento.cd_reg,
            ModelContaAtendimento.cd_lancamento,
        )

        rows = _executar_conta_atendimento_sem_duplicidade(session, query)
        rows = _filtrar_linhas_por_guia(rows, guia_resolvida)

    except SQLAlchemyError as exc:
        if _is_oracle_connect_timeout(exc):
            raise HTTPException(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                detail='Banco Oracle indisponivel no momento.',
            ) from exc

        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail='Erro na consultar.',
        ) from exc

    if not rows:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Nenhum registro encontrado para os filtros informados.',
        )

    atendimentos_list = _expandir_honorarios_medicos(session, rows)

    return {
        'atendimentos': atendimentos_list,
        'total': total,
        'limit': limit,
        'offset': offset,
    }


@router.get(
    '/glosas',
    status_code=HTTPStatus.OK,
    response_model=RegistroGlosas,
)
def consultar_glosas_registradas(
    usuario_atual: ValidaUsuarioAtual,
    campos_pesquisados: Annotated[FilterSearch, Depends()],
    session: SessionPostgres,
    tp_atendimento: TipoAtendimento = Query(
        default=None,
    ),
    incluir_inativos: bool = Query(default=False),
):
    filtros = campos_pesquisados.model_dump(
        exclude_unset=True,
        exclude_none=True,
    )

    offset = filtros.pop('offset', campos_pesquisados.offset)
    limit = filtros.pop('limit', campos_pesquisados.limit)
    if tp_atendimento is not None:
        filtros['tp_atendimento'] = tp_atendimento

    query = select(RegistroGlosa).options(
        selectinload(RegistroGlosa.conciliacao_remessa).selectinload(
            ConciliacaoFaturamentoRemessa.registros_glosa
        )
    )
    if not incluir_inativos:
        query = query.where(RegistroGlosa.sn_ativo == 'true')
    query = query.where(
        ~select(PrazoRecursoConvenio.id)
        .where(
            PrazoRecursoConvenio.cd_convenio == RegistroGlosa.cd_convenio,
            PrazoRecursoConvenio.habilitado.is_(False),
        )
        .exists()
    )

    field_mapping = {
        'processo': RegistroGlosa.processo_controle_fatura_gab,
        'cd_remessa': RegistroGlosa.cd_remessa,
        'cd_atendimento': RegistroGlosa.cd_atendimento,
        'cd_reg': RegistroGlosa.conta,
        'nr_guia': RegistroGlosa.guia,
        'nm_convenio': RegistroGlosa.convenio,
        'nm_paciente': RegistroGlosa.nm_paciente,
        'descricao': RegistroGlosa.descricao_glosa,
        'tp_atendimento': RegistroGlosa.tp_atendimento,
    }
    text_fields = {
        'nm_convenio',
        'nm_paciente',
        'descricao',
        'tp_atendimento',
    }

    for chave, valor in filtros.items():
        coluna = field_mapping.get(chave)
        if coluna is not None:
            if chave == 'processo' and isinstance(valor, str):
                query = query.where(
                    func.lower(func.trim(coluna)) == valor.strip().casefold()
                )
                continue
            if chave == 'tp_atendimento':
                if isinstance(valor, TipoAtendimento):
                    query = query.where(coluna == valor.value)
                continue

            if chave in text_fields and isinstance(valor, str):
                query = query.where(coluna.ilike(f'%{valor}%'))
            else:
                query = query.where(coluna == valor)
            continue

        if chave == 'nm_paciente' and isinstance(valor, str):
            query = query.where(
                cast(RegistroGlosa.codigo_paciente, String).ilike(f'%{valor}%')
            )

    rows = (
        session
        .execute(
            query.order_by(RegistroGlosa.id.desc()).offset(offset).limit(limit)
        )
        .scalars()
        .all()
    )

    return {'glosas': rows}


def _cards_recursos_triagem(
    registros: list[RegistroGlosa],
    descricoes_tiss: dict[str, str],
) -> list[dict]:
    cards_por_remessa: dict[tuple[int, str], dict] = {}
    for registro in registros:
        processo_original = str(
            registro.processo_controle_fatura_gab or ''
        ).strip()
        chave_card = (registro.cd_remessa, processo_original.casefold())
        card = cards_por_remessa.setdefault(
            chave_card,
            {
                'cd_remessa': registro.cd_remessa,
                'cd_convenio': registro.cd_convenio,
                'convenio': registro.convenio,
                'processo': {
                    'numero_processo': processo_original
                },
                'pacientes': [],
            },
        )
        paciente = next(
            (
                item
                for item in card['pacientes']
                if item['codigo_paciente'] == registro.codigo_paciente
            ),
            None,
        )
        if paciente is None:
            paciente = {
                'codigo_paciente': registro.codigo_paciente,
                'itens': [],
            }
            card['pacientes'].append(paciente)
        paciente['itens'].append(
            {
                'nm_paciente': registro.nm_paciente,
                'cd_convenio': registro.cd_convenio,
                'nm_convenio': registro.convenio,
                'conta': registro.conta,
                'numero_lote': registro.numero_lote,
                'dt_alta': registro.data_alta,
                'dt_atendimento': registro.data_atendimento,
                'descricao': (
                    registro.descricao_item or registro.procedimento
                ),
                'qt_lancamento': registro.qtd_registro,
                'qtd_glosada': registro.qtd_registro,
                'valor_processado': registro.valor,
                'valor_liberado': Decimal('0.00'),
                'valor_glosa': registro.valor,
                'motivo_glosa_descricao': (
                    descricoes_tiss.get(str(registro.motivo_glosa or ''))
                    or registro.motivo_glosa
                    or '-'
                ),
                'registro_recusa': registro,
            }
        )
    return list(cards_por_remessa.values())


@router.get('/glosas/recurso.pdf', status_code=HTTPStatus.OK)
def gerar_pdf_recurso_triagem(  # noqa: PLR0913
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
    processo_original: Annotated[
        str | None,
        Query(min_length=1, max_length=100),
    ] = None,
    download: bool = True,
    processos_originais: Annotated[
        list[str] | None,
        Query(),
    ] = None,
    codigo_paciente: Annotated[int | None, Query(gt=0)] = None,
):
    processos_informados = processos_originais or []
    if processo_original:
        processos_informados.append(processo_original)
    processos_normalizados = list(dict.fromkeys(
        processo.strip().casefold()
        for processo in processos_informados
        if processo and processo.strip()
    ))
    if not processos_normalizados:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Informe ao menos um processo original para gerar o PDF.',
        )
    if len(processos_normalizados) > MAX_PROCESSOS_PDF_TRIAGEM:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Informe no máximo 100 processos por PDF.',
        )

    filtros = [
        func.lower(
            func.trim(RegistroGlosa.processo_controle_fatura_gab)
        ).in_(processos_normalizados),
        RegistroGlosa.origem_registro == 'triagem',
        RegistroGlosa.sn_glosado == 'true',
        RegistroGlosa.sn_ativo == 'true',
        RegistroGlosa.valor_recursado.is_not(None),
        RegistroGlosa.valor_recursado > 0,
    ]
    if codigo_paciente is not None:
        filtros.append(RegistroGlosa.codigo_paciente == codigo_paciente)
    registros = session.scalars(
        select(RegistroGlosa)
        .where(*filtros)
        .order_by(
            RegistroGlosa.cd_remessa,
            RegistroGlosa.processo_controle_fatura_gab,
            RegistroGlosa.id,
        )
    ).all()
    if not registros:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=(
                'O paciente não possui recursos registrados nos processos '
                'informados.'
                if codigo_paciente is not None
                else 'O processo da Triagem não possui recursos registrados.'
            ),
        )
    codigos_tiss = {
        str(registro.motivo_glosa or '')
        for registro in registros
        if registro.motivo_glosa
    }
    descricoes_tiss = {
        item.codigo_termo: item.termo
        for item in session.scalars(
            select(Tiss).where(Tiss.codigo_termo.in_(codigos_tiss))
        )
    } if codigos_tiss else {}
    cards = _cards_recursos_triagem(registros, descricoes_tiss)
    preencher_processo_recurso_issec(session, cards)
    conteudo = gerar_pdf_recurso_glosa(
        cards,
        cnpj_prestador=cnpj_recurso_convenio(session, cards),
        contato=contato_recurso_usuario(usuario_atual),
    )
    identificador_arquivo = (
        f'paciente-{codigo_paciente}'
        if codigo_paciente is not None
        else processos_normalizados[0]
    )
    processo_arquivo = ''.join(
        caractere if caractere.isalnum() else '-'
        for caractere in identificador_arquivo
    ).strip('-')
    disposicao = 'attachment' if download else 'inline'
    return Response(
        content=conteudo,
        media_type='application/pdf',
        headers={
            'Content-Disposition': (
                f'{disposicao}; filename="recurso-glosa-'
                f'{processo_arquivo}.pdf"'
            ),
            'X-Content-Type-Options': 'nosniff',
        },
    )


@router.get(
    '/convenios',
    status_code=HTTPStatus.OK,
    response_model=ConvenioList,
)
def consultar_convenios(
    usuario_atual: ValidaUsuarioAtual,
    session_postgres: SessionPostgres,
    session_oracle: Session = Depends(get_session_oracle),
):
    try:
        convenios = _consultar_convenios_ativos_oracle(session_oracle)
    except SQLAlchemyError as exc:
        if _is_oracle_connect_timeout(exc):
            raise HTTPException(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                detail='Banco Oracle indisponivel no momento.',
            ) from exc
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail='Erro ao consultar convenios.',
        ) from exc

    codigos_desabilitados = set(
        session_postgres.scalars(
            select(PrazoRecursoConvenio.cd_convenio).where(
                PrazoRecursoConvenio.habilitado.is_(False)
            )
        )
    )
    return {
        'convenios': [
            {
                'cd_convenio': cd_convenio,
                'nm_convenio': nm_convenio,
            }
            for cd_convenio, nm_convenio in convenios
            if cd_convenio not in codigos_desabilitados
        ]
    }


def _empresas_recurso(session: Session, prazos) -> list[dict]:
    """Empresas do CNPJ do PDF: ativas e as já escolhidas por convênios."""
    escolhidas = {
        prazo.empresa_emissora_id
        for prazo in prazos
        if prazo.empresa_emissora_id is not None
    }
    filtro = EmpresaEmissora.ativo.is_(True)
    if escolhidas:
        filtro = or_(filtro, EmpresaEmissora.id.in_(escolhidas))
    return [
        {
            'id': empresa.id,
            'cnpj': formatar_cnpj(empresa.cnpj),
            'razao_social': (
                empresa.razao_social
                if empresa.ativo
                else f'{empresa.razao_social} (inativa)'
            ),
        }
        for empresa in session.scalars(
            select(EmpresaEmissora)
            .where(filtro)
            .order_by(EmpresaEmissora.razao_social)
        )
    ]


@router.get(
    '/prazos-recurso-convenio',
    status_code=HTTPStatus.OK,
    response_model=PrazoRecursoConvenioList,
)
def consultar_prazos_recurso_convenio(
    usuario_atual: ValidaUsuarioAtual,
    session_postgres: SessionPostgres,
    session_oracle: Session = Depends(get_session_oracle),
):
    convenios = []

    try:
        convenios = _consultar_convenios_ativos_oracle(session_oracle)
    except SQLAlchemyError as exc:
        if not _is_oracle_connect_timeout(exc):
            raise HTTPException(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                detail='Erro ao consultar convenios.',
            ) from exc

    prazos = {
        prazo.cd_convenio: prazo
        for prazo in session_postgres.execute(
            select(PrazoRecursoConvenio)
        ).scalars()
    }

    rows = []
    usados = set()
    for cd_convenio, nm_convenio in convenios:
        prazo = prazos.get(cd_convenio)
        usados.add(cd_convenio)
        rows.append({
            'cd_convenio': cd_convenio,
            'convenio': nm_convenio,
            'dias_para_recurso': (
                prazo.dias_para_recurso if prazo is not None else None
            ),
            'configurado': prazo is not None,
            'habilitado': prazo.habilitado if prazo is not None else True,
            'empresa_emissora_id': (
                prazo.empresa_emissora_id if prazo is not None else None
            ),
        })

    for prazo in sorted(
        (item for key, item in prazos.items() if key not in usados),
        key=lambda item: item.convenio,
    ):
        rows.append({
            'cd_convenio': prazo.cd_convenio,
            'convenio': prazo.convenio,
            'dias_para_recurso': prazo.dias_para_recurso,
            'configurado': True,
            'habilitado': prazo.habilitado,
            'empresa_emissora_id': prazo.empresa_emissora_id,
        })

    return {
        'convenios': rows,
        'empresas': _empresas_recurso(session_postgres, prazos.values()),
    }


@router.get(
    '/tiss',
    status_code=HTTPStatus.OK,
    response_model=TissList,
)
def consultar_tiss(
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
    q: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=600),
):
    query = select(Tiss)

    if q:
        termo = f'%{q.strip()}%'
        query = query.where(
            Tiss.codigo_termo.ilike(termo) | Tiss.termo.ilike(termo)
        )

    rows = (
        session
        .execute(query.order_by(Tiss.codigo_termo).limit(limit))
        .scalars()
        .all()
    )

    return {'itens': rows}


@router.post(
    '/glosas',
    status_code=HTTPStatus.CREATED,
    response_model=RegistroGlosaPublic,
)
def registrar_glosa(
    payload: RegistroGlosaCreate,
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
):
    id_demonstrativo = str(
        payload.demonstrativo_id_registro or ''
    ).strip()
    if id_demonstrativo:
        vinculo_existente = session.get(
            RegistroGlosaDemonstrativoIpm,
            id_demonstrativo,
        )
        registro_existente = (
            session.get(RegistroGlosa, vinculo_existente.registro_glosa_id)
            if vinculo_existente is not None
            else None
        )
        if (
            registro_existente is not None
            and registro_existente.sn_ativo == 'true'
            and registro_existente.status_tratativa != 'pendente'
            and registro_existente.sn_glosado == payload.sn_glosado
        ):
            return editar_glosa(
                registro_existente.id,
                payload,
                usuario_atual,
                session,
            )

    registro_glosa = RegistroGlosa(
        **payload.model_dump(exclude=REGISTRO_GLOSA_PAYLOAD_EXCLUDE),
        sn_ativo='true',
    )
    _travar_item_glosa(session, registro_glosa)
    tratativa_identica = _tratativa_identica_existente(
        session, registro_glosa, payload
    )
    if tratativa_identica is not None:
        return editar_glosa(
            tratativa_identica.id,
            payload,
            usuario_atual,
            session,
        )
    registros_item = _registros_do_mesmo_item(
        registro_glosa,
        session,
        payload.demonstrativo_id_registro,
    )
    candidatos_idempotentes = [
        registro
        for registro in registros_item
        if registro.sn_ativo == 'true'
        and registro.status_tratativa != 'pendente'
        and registro.sn_glosado == payload.sn_glosado
        and registro.qtd_recursado == payload.qtd_recursado
        and registro.valor_recursado == payload.valor_recursado
    ]
    if len(candidatos_idempotentes) == 1:
        return editar_glosa(
            candidatos_idempotentes[0].id,
            payload,
            usuario_atual,
            session,
        )
    _validar_limites_tratativas_item(
        None,
        payload,
        registros_item,
    )
    registro_glosa.data_criacao = _data_criacao_sao_paulo()

    session.add(registro_glosa)
    session.flush()
    if payload.demonstrativo_id_registro:
        vinculo = session.get(
            RegistroGlosaDemonstrativoIpm,
            payload.demonstrativo_id_registro,
        )
        registro_origem = next(
            (
                registro
                for registro in registros_item
                if vinculo is not None
                and registro.id == vinculo.registro_glosa_id
            ),
            None,
        )
        if registro_origem is not None:
            _vincular_tratativa_ao_demonstrativo(
                session,
                registro_origem,
                registro_glosa,
                payload.demonstrativo_id_registro,
            )
        elif vinculo is not None and _vinculo_de_outro_lancamento_da_conta(
            session, vinculo, registro_glosa
        ):
            vinculo.registro_glosa_id = registro_glosa.id
    sincronizar_processo_recurso_issec(session, payload, usuario_atual.id)
    session.commit()
    session.refresh(registro_glosa)

    return registro_glosa


@router.put(
    '/prazos-recurso-convenio',
    status_code=HTTPStatus.OK,
    response_model=PrazoRecursoConvenioList,
)
def salvar_prazos_recurso_convenio(
    payload: list[PrazoRecursoConvenioInput],
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
):
    codigos = {item.cd_convenio for item in payload}
    empresas_informadas = {
        item.empresa_emissora_id
        for item in payload
        if item.empresa_emissora_id is not None
    }
    if empresas_informadas:
        existentes = set(
            session.scalars(
                select(EmpresaEmissora.id).where(
                    EmpresaEmissora.id.in_(empresas_informadas)
                )
            )
        )
        if faltantes := empresas_informadas - existentes:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail=(
                    'Empresa emissora não encontrada: '
                    + ', '.join(str(i) for i in sorted(faltantes))
                ),
            )
    prazos = {
        prazo.cd_convenio: prazo
        for prazo in session.scalars(
            select(PrazoRecursoConvenio).where(
                PrazoRecursoConvenio.cd_convenio.in_(codigos)
            )
        )
    }
    data_atualizacao = _data_criacao_sao_paulo()

    for item in payload:
        prazo = prazos.get(item.cd_convenio)
        if prazo is None:
            prazo = PrazoRecursoConvenio(**item.model_dump())
            session.add(prazo)
            prazos[item.cd_convenio] = prazo
        else:
            prazo.convenio = item.convenio
            prazo.dias_para_recurso = item.dias_para_recurso
            prazo.habilitado = item.habilitado
            if 'empresa_emissora_id' in item.model_fields_set:
                prazo.empresa_emissora_id = item.empresa_emissora_id
            prazo.data_atualizacao = data_atualizacao

    session.commit()

    rows = (
        session
        .execute(
            select(PrazoRecursoConvenio).order_by(
                PrazoRecursoConvenio.convenio
            )
        )
        .scalars()
        .all()
    )
    return {
        'convenios': [
            {
                'cd_convenio': row.cd_convenio,
                'convenio': row.convenio,
                'dias_para_recurso': row.dias_para_recurso,
                'configurado': True,
                'habilitado': row.habilitado,
                'empresa_emissora_id': row.empresa_emissora_id,
            }
            for row in rows
        ],
        'empresas': _empresas_recurso(session, rows),
    }


@router.put(
    '/glosas/{glosa_id}',
    status_code=HTTPStatus.OK,
    response_model=RegistroGlosaPublic,
)
def editar_glosa(
    glosa_id: int,
    payload: RegistroGlosaCreate,
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
):
    registro_origem = _get_registro_glosa_or_404(glosa_id, session)
    registros_item = _registros_do_mesmo_item(
        registro_origem,
        session,
        payload.demonstrativo_id_registro,
    )
    registro_glosa = _resolver_registro_tratativa(
        registro_origem,
        payload,
        registros_item,
    )
    if (
        registro_glosa is registro_origem
        and _linha_compartilha_registro_demonstrativo(
            session,
            registro_origem.id,
            payload.demonstrativo_id_registro,
        )
    ):
        registro_glosa = None
    _validar_limites_tratativas_item(
        registro_glosa,
        payload,
        registros_item,
    )
    alocacao = _validar_alocacao_glosa_conciliada(
        registro_origem,
        payload,
        session,
        registro_glosa.id if registro_glosa is not None else None,
    )

    if registro_glosa is None:
        registro_glosa = RegistroGlosa(
            **payload.model_dump(exclude=REGISTRO_GLOSA_PAYLOAD_EXCLUDE),
            conciliacao_remessa_id=registro_origem.conciliacao_remessa_id,
            origem_registro=registro_origem.origem_registro,
            sn_ativo='true',
        )
        session.add(registro_glosa)
        if alocacao is not None:
            alocacao[0].append(registro_glosa)
    else:
        for field_name, value in payload.model_dump(
            exclude=REGISTRO_GLOSA_PAYLOAD_EXCLUDE
        ).items():
            setattr(registro_glosa, field_name, value)
    campo_descricao_agrupada = (
        'descricao_acato_agrupada'
        if payload.sn_glosado == 'not'
        else 'descricao_recurso_agrupada'
    )
    descricao_agrupada = next(
        (
            getattr(item, campo_descricao_agrupada)
            for item in [registro_glosa, registro_origem, *registros_item]
            if getattr(item, campo_descricao_agrupada, None)
        ),
        None,
    )
    if descricao_agrupada:
        setattr(registro_glosa, campo_descricao_agrupada, descricao_agrupada)
        registro_glosa.descricao_glosa_agrupada = descricao_agrupada
    registro_glosa.sn_ativo = 'true'
    registro_glosa.data_criacao = _data_criacao_sao_paulo()
    session.flush()
    _vincular_tratativa_ao_demonstrativo(
        session,
        registro_origem,
        registro_glosa,
        payload.demonstrativo_id_registro,
    )
    if alocacao is not None:
        registros, valor_alocado = alocacao
        conciliacao_remessa = registro_origem.conciliacao_remessa
        if conciliacao_remessa is None:
            conciliacao_remessa = session.get(
                ConciliacaoFaturamentoRemessa,
                registro_origem.conciliacao_remessa_id,
            )
        _sincronizar_itens_pendentes_glosa(
            registros,
            valor_alocado,
            conciliacao_remessa.valor_glosado,
        )

    sincronizar_processo_recurso_issec(session, payload, usuario_atual.id)
    session.commit()
    session.refresh(registro_glosa)

    return registro_glosa


@router.patch(
    '/glosas/descricoes-agrupadas',
    status_code=HTTPStatus.OK,
    response_model=RegistroGlosaDescricaoAgrupadaPublic,
)
def salvar_descricoes_agrupadas_glosa(
    payload: RegistroGlosaDescricaoAgrupadaUpdate,
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
):
    ids_solicitados = payload.recursos_ids + payload.acatos_ids
    registros = {
        registro.id: registro
        for registro in session.scalars(
            select(RegistroGlosa).where(RegistroGlosa.id.in_(ids_solicitados))
        )
    }
    ids_ausentes = [
        registro_id
        for registro_id in ids_solicitados
        if registro_id not in registros
    ]
    if ids_ausentes:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=(
                'Tratamentos de glosa nao encontrados: '
                + ', '.join(map(str, ids_ausentes))
                + '.'
            ),
        )

    registros_solicitados = [registros[item_id] for item_id in ids_solicitados]
    if any(item.sn_ativo != 'true' for item in registros_solicitados):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='Selecione apenas tratamentos ativos.',
        )

    contextos = {
        (
            item.codigo_paciente,
            item.cd_atendimento,
            item.cd_remessa,
            item.conciliacao_remessa_id,
        )
        for item in registros_solicitados
    }
    if len(contextos) != 1:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='Selecione tratamentos do mesmo paciente e atendimento.',
        )

    recursos_invalidos = [
        item_id
        for item_id in payload.recursos_ids
        if registros[item_id].status_tratativa != 'recurso'
    ]
    acatos_invalidos = [
        item_id
        for item_id in payload.acatos_ids
        if registros[item_id].status_tratativa != 'acato'
    ]
    if recursos_invalidos or acatos_invalidos:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'Todos os registros selecionados devem possuir uma '
                'tratativa preenchida do mesmo tipo.'
            ),
        )

    for item_id in payload.recursos_ids:
        registros[item_id].descricao_recurso_agrupada = (
            payload.descricao_recurso
        )
        if registros[item_id].status_tratativa == 'recurso':
            registros[item_id].descricao_glosa_agrupada = (
                payload.descricao_recurso
            )
    for item_id in payload.acatos_ids:
        registros[item_id].descricao_acato_agrupada = payload.descricao_acato
        if registros[item_id].status_tratativa == 'acato':
            registros[item_id].descricao_glosa_agrupada = (
                payload.descricao_acato
            )
    session.commit()

    return {
        'recursos_atualizados': payload.recursos_ids,
        'acatos_atualizados': payload.acatos_ids,
    }


@router.patch(
    '/glosas/{glosa_id}/recebimento',
    status_code=HTTPStatus.OK,
    response_model=RegistroGlosaPublic,
)
def registrar_recebimento_glosa(
    glosa_id: int,
    payload: RegistroGlosaRecebimentoUpdate,
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
):
    registro_glosa = _get_registro_glosa_or_404(glosa_id, session)
    if registro_glosa.sn_glosado != 'true':
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='Recebimento permitido apenas para recursos de glosa.',
        )
    today = datetime.now(ZoneInfo('America/Sao_Paulo')).date()
    if payload.dt_recebimento > today:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'A data do recebimento nao pode ser maior que a data atual.'
            ),
        )
    if (
        registro_glosa.dt_recurso is not None
        and payload.dt_recebimento < registro_glosa.dt_recurso
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='A data do recebimento nao pode ser anterior ao recurso.',
        )
    if (
        registro_glosa.dt_recebimento is not None
        and payload.dt_recebimento < registro_glosa.dt_recebimento
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'A data do recebimento acumulado nao pode ser anterior '
                'a data ja registrada.'
            ),
        )
    valor_recursado = registro_glosa.valor_recursado or registro_glosa.valor
    qtd_recursada = registro_glosa.qtd_recursado or 1
    if (
        registro_glosa.valor_recebido is not None
        and payload.valor_recebido < registro_glosa.valor_recebido
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'O valor recebido acumulado nao pode ser menor que o valor '
                'ja registrado.'
            ),
        )
    if (
        registro_glosa.qtd_recebida is not None
        and payload.qtd_recebida < registro_glosa.qtd_recebida
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'A quantidade recebida acumulada nao pode ser menor que a '
                'quantidade ja registrada.'
            ),
        )
    if payload.valor_recebido > valor_recursado:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='O valor recebido nao pode exceder o valor recursado.',
        )
    if payload.qtd_recebida > qtd_recursada:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                'A quantidade recebida nao pode exceder a quantidade '
                'recursada.'
            ),
        )

    for field_name, value in payload.model_dump().items():
        setattr(registro_glosa, field_name, value)
    registro_glosa.data_criacao = _data_criacao_sao_paulo()

    session.commit()
    session.refresh(registro_glosa)

    return registro_glosa


@router.delete(
    '/glosas/{glosa_id}',
    status_code=HTTPStatus.OK,
    response_model=Message,
)
def deletar_glosa(
    glosa_id: int,
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
):
    registro_glosa = _get_registro_glosa_or_404(glosa_id, session)
    _desfazer_registro_glosa(registro_glosa, session)
    session.commit()

    return {'message': 'Registro de glosa desfeito!'}


class ExclusaoTratativasLote(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)
    tipo: Literal['recurso', 'acato']


@router.post(
    '/glosas/excluir-em-lote',
    status_code=HTTPStatus.OK,
)
def excluir_tratativas_em_lote(
    payload: ExclusaoTratativasLote,
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
):
    """Desfaz todos os recursos (ou acatos) informados, com a mesma regra da
    exclusão individual, numa única transação: se um falhar, nenhum é
    desfeito. Todos precisam ser do tipo informado."""
    ids = list(dict.fromkeys(payload.ids))
    registros = {
        registro.id: registro
        for registro in session.scalars(
            select(RegistroGlosa).where(RegistroGlosa.id.in_(ids))
        ).all()
    }
    ausentes = [i for i in ids if i not in registros]
    if ausentes:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f'Registros nao encontrados: {ausentes[:20]}.',
        )
    outro_tipo = [
        i for i in ids if registros[i].status_tratativa != payload.tipo
    ]
    if outro_tipo:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                f'Registros que nao sao {payload.tipo}: {outro_tipo[:20]}. '
                'Atualize a tela e tente de novo.'
            ),
        )
    for glosa_id in ids:
        _desfazer_registro_glosa(registros[glosa_id], session)
        session.flush()
    session.commit()
    return {'tipo': payload.tipo, 'excluidos': len(ids)}


def _desfazer_registro_glosa(
    registro_glosa: RegistroGlosa, session: Session
) -> None:
    """Regra da exclusão (desfazer) de um recurso ou acato; não confirma."""
    origem = _registros_da_glosa_conciliada(registro_glosa, session)
    if origem is not None:
        conciliacao_remessa, registros = origem
        possui_outra_tratativa = any(
            item.id != registro_glosa.id
            and item.sn_ativo == 'true'
            and item.conta == registro_glosa.conta
            and item.cd_lancamento == registro_glosa.cd_lancamento
            for item in registros
        )
        if registro_glosa.sn_glosado == 'not' and possui_outra_tratativa:
            registro_glosa.sn_ativo = 'not'
        else:
            _desfazer_tratativa_glosa_conciliada(
                registro_glosa,
                conciliacao_remessa,
                session,
            )
        valor_alocado = sum(
            (
                item.valor_recursado
                for item in registros
                if item.id != registro_glosa.id
                and item.sn_ativo == 'true'
                and item.valor_recursado is not None
            ),
            start=Decimal('0.00'),
        )
        _sincronizar_itens_pendentes_glosa(
            registros,
            valor_alocado,
            conciliacao_remessa.valor_glosado,
        )
    else:
        _desfazer_tratativa_glosa_independente(registro_glosa, session)
    registro_glosa.data_criacao = _data_criacao_sao_paulo()
