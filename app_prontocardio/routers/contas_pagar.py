# ruff: noqa: E501, PLR0913

import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from math import ceil
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app_prontocardio.database import get_session_oracle, get_session_postgres
from app_prontocardio.models import Usuario
from app_prontocardio.payables_priority import (
    age_level,
    build_matrix,
    classification,
)
from app_prontocardio.security import valida_token_usuario_atual
from app_prontocardio.services import financeiro_v2
from app_prontocardio.services import recorrencia as recorrencia_svc
from app_prontocardio.services.cache_mv import (
    cache_contas_pagar,
    chave_da_consulta,
    reserva_usada,
)
from app_prontocardio.services.payables_mv import read_payables_rows
from app_prontocardio.settings import Settings

router = APIRouter(
    prefix='/app_glosas/financeiro/contas-a-pagar', tags=['contas-a-pagar']
)
SessionPostgres = Annotated[Session, Depends(get_session_postgres)]
SessionOracle = Annotated[Session, Depends(get_session_oracle)]
UsuarioAtual = Annotated[Usuario, Depends(valida_token_usuario_atual)]
CENTAVOS = Decimal('0.01')
STATUS_VALIDOS = {'PENDENTE', 'CONTATO', 'NEGOCIACAO', 'ACORDADO'}
FUSO_HOSPITAL = ZoneInfo('America/Sao_Paulo')
TOTAL_QUADRANTES = 25
MAX_IDENTIFICADOR_SEM_CADASTRO = 2000


def _hoje_hospital() -> date:
    return datetime.now(FUSO_HOSPITAL).date()


def _horario_da_reserva() -> str | None:
    lida_em = reserva_usada.get()
    if lida_em is None:
        return None
    return datetime.fromtimestamp(lida_em, FUSO_HOSPITAL).isoformat(
        timespec='seconds'
    )


class TratamentoInput(BaseModel):
    critico: bool = False
    pagamento_imediato: Decimal = Field(default=Decimal('0'), ge=0)
    status: Literal['PENDENTE', 'CONTATO', 'NEGOCIACAO', 'ACORDADO'] = (
        'PENDENTE'
    )
    responsavel: str | None = Field(default=None, max_length=150)
    proxima_acao: str | None = Field(default=None, max_length=255)
    data_proxima_acao: date | None = None
    condicao_negociada: str | None = Field(default=None, max_length=4000)
    observacao: str | None = Field(default=None, max_length=4000)

    @field_validator(
        'responsavel', 'proxima_acao', 'condicao_negociada', 'observacao'
    )
    @classmethod
    def normalizar_texto(cls, value):
        return str(value).strip() or None if value is not None else None


class PagamentoTituloInput(BaseModel):
    data_pagamento: date
    valor_pago: Decimal = Field(gt=0, max_digits=15, decimal_places=2)
    banco: str = Field(min_length=1, max_length=150)
    agencia: str = Field(min_length=1, max_length=30)
    numero_conta: str = Field(min_length=1, max_length=50)
    observacao: str | None = Field(default=None, max_length=4000)

    @field_validator('banco', 'agencia', 'numero_conta')
    @classmethod
    def normalizar_origem_recurso(cls, value, info):
        value = str(value).strip()
        if not value:
            rotulos = {
                'banco': 'nome do banco',
                'agencia': 'agência',
                'numero_conta': 'número da conta',
            }
            raise ValueError(
                f'Informe {rotulos.get(info.field_name, info.field_name)} '
                'de origem do recurso.'
            )
        return value

    @field_validator('observacao')
    @classmethod
    def normalizar_observacao(cls, value):
        return str(value).strip() or None if value is not None else None


class CriticidadeFornecedorInput(BaseModel):
    critico: bool | None = None
    nivel_criticidade: int | None = Field(
        default=None, ge=1, le=5, strict=True
    )
    justificativa: str | None = Field(default=None, max_length=2000)

    @model_validator(mode='after')
    def validar_classificacao(self):
        if self.nivel_criticidade is None and self.critico is None:
            raise ValueError('Informe a classificação.')
        if self.nivel_criticidade is not None:
            if not self.justificativa or not self.justificativa.strip():
                raise ValueError('Informe a justificativa da classificação.')
            self.justificativa = self.justificativa.strip()
            self.critico = self.nivel_criticidade > 1
        return self


# NULL supplier codes are grouped by the MV payee name. Unnamed records
# remain separate by account (or parcel), never in one shared NULL bucket.
REFERENCIA_SEM_CADASTRO_SQL = """CASE WHEN v.codigo_do_fornecedor IS NULL THEN
    CASE WHEN TRIM(v.nome_fornecedor) IS NOT NULL
         THEN 'nome:' || v.nome_fornecedor
         WHEN v.codigo_do_contas_a_pagar IS NOT NULL
         THEN 'conta:' || TO_CHAR(v.codigo_do_contas_a_pagar)
         ELSE 'parcela:' || TO_CHAR(v.codigo_parcela_pk)
    END
END"""
SEM_CADASTRO_PREFIX = 'sem-cadastro-'
# MV account classification (CON_PAG.CD_CLASS_CONTA_FNFI); most are empty.
SEM_CLASSIFICACAO = 'SEM_CLASSIFICACAO'
# The filter takes one or more classifications separated by "|" (MV names
# have no "|"); a title matches when its classification is in the list.
SEPARADOR_CLASSIFICACAO = '|'
FILTRO_CLASSIFICACAO_SQL = (
    "(:classificacao IS NULL OR INSTR('|' || :classificacao || '|', "
    "'|' || NVL(p.classificacao, '" + SEM_CLASSIFICACAO + "') || '|') > 0)"
)


def _normalizar_classificacoes(valor: str | None) -> str | None:
    """Canonical "A|B" (sorted, no blanks or repeats) or None for all."""
    nomes = sorted({
        nome.strip()
        for nome in (valor or '').split(SEPARADOR_CLASSIFICACAO)
        if nome.strip()
    })
    return SEPARADOR_CLASSIFICACAO.join(nomes) or None


# Purchase-order provisions (MV "Previsao de Materiais": every one is tied to
# PREVISAO.CD_ORD_COM). Operacao hides them on request; document provisions
# ("Geradas pela Previsao") stay.
PROCESSO_PROVISAO_OC = 'Contas a Pagar de Previsão de Materiais'
# Um vínculo a CD_CON_PAG_PREVISAO não transforma a NF em previsão.
# Usar a mesma seleção na fila, no resumo e no Excel.
PREVISOES_SQL = """
SELECT i.cd_itcon_pag parcela, c.cd_con_pag titulo, i.nr_parcela numero,
       c.cd_multi_empresa empresa, c.cd_fornecedor codigo,
       NVL(f.nm_fornecedor, c.ds_fornecedor) fornecedor,
       c.nr_documento documento, c.ds_con_pag descricao,
       cl.ds_class_conta_fnfi classe, i.dt_vencimento vencimento,
       pv.cd_ord_com oc, i.tp_quitacao tipo,
       i.vl_duplicata - NVL(i.vl_soma_pago,0) - NVL(i.vl_devolucao,0) saldo
FROM dbamv.itcon_pag i
JOIN dbamv.con_pag c ON c.cd_con_pag=i.cd_con_pag
LEFT JOIN dbamv.fornecedor f ON f.cd_fornecedor=c.cd_fornecedor
LEFT JOIN dbamv.previsao pv ON pv.cd_previsao=c.cd_previsao
LEFT JOIN dbamv.classificacao_conta_fnfi cl ON cl.cd_class_conta_fnfi=c.cd_class_conta_fnfi
LEFT JOIN dbamv.tip_doc td ON td.cd_tip_doc=c.cd_tip_doc
WHERE i.sn_baixada='N'
AND i.vl_duplicata > NVL(i.vl_soma_pago,0)+NVL(i.vl_devolucao,0)
AND (i.tp_quitacao='V' OR (
    i.tp_quitacao IN ('C','P')
    AND c.cd_con_pag_previsao IS NULL
    AND (UPPER(td.ds_tip_doc) IN ('PREVISAO','PREVISÃO','PROVISAO','PROVISÃO')
         OR REGEXP_LIKE(UPPER(TRIM(c.ds_con_pag)),
             '^((CONTA DE|VLR REF[.]?) +)?(PREVIS|PROVIS)(ÃO|AO|ÕES|OES)( |$)'))
    AND NOT EXISTS (SELECT 1 FROM dbamv.ent_pro ep WHERE ep.cd_con_pag=c.cd_con_pag)
    AND NOT EXISTS (SELECT 1 FROM dbamv.ent_serv es WHERE es.cd_con_pag=c.cd_con_pag)
))
"""
FILTRO_PROVISAO_OC_SQL = f"""
(:excluir_provisoes_oc = 0 OR (
 NVL(p.processo_provisao, '-') <> :processo_provisao_oc
 AND p.codigo_parcela_pk NOT IN (SELECT parcela FROM ({PREVISOES_SQL}))
))
"""


def _previsoes(
    oracle,
    manuais,
    hoje,
    empresa,
    inicio,
    fim,
    classe,
    fornecedores,
    q,
    detalhar,
):
    itens = []
    totais = dict.fromkeys(
        ('anterior', 'futuro', 'sem_data', 'revisao', 'total'), Decimal('0')
    )
    classes = set(classe.split('|')) if classe else set()
    codigos = set(str(v) for v in (fornecedores or '').split(',') if v)
    vistos = set()
    for row in read_payables_rows(oracle, text(PREVISOES_SQL), {}):
        item = dict(row)
        k = int(item['parcela'])
        if k in vistos:
            raise HTTPException(503, 'Previsão repetida na origem.')
        vistos.add(k)
        venc = _normalizar_data(item['vencimento'])
        if empresa and item['empresa'] != empresa:
            continue
        if (inicio and (not venc or venc < inicio)) or (
            fim and (not venc or venc > fim)
        ):
            continue
        if classes and (item['classe'] or 'SEM_CLASSIFICACAO') not in classes:
            continue
        if codigos and str(item['codigo']) not in codigos:
            continue
        if (
            q
            and q.strip().casefold()
            not in str(item['fornecedor'] or '').casefold()
        ):
            continue
        saldo = _decimal(item['saldo']) - sum(
            pg['valor_pago']
            for pg in manuais.get(k, [])
            if pg.get('codigo_fornecedor') == item['codigo']
        )
        if saldo <= 0:
            continue
        faixa = (
            'sem_data' if not venc else 'anterior' if venc < hoje else 'futuro'
        )
        totais[faixa] += saldo
        totais['total'] += saldo
        if item['tipo'] != 'V':
            totais['revisao'] += saldo
        item.update(
            saldo=_serializar_decimal(saldo),
            faixa=faixa,
            vencimento=venc.isoformat() if venc else None,
        )
        itens.append(item)
    return {
        **{k: _serializar_decimal(v) for k, v in totais.items()},
        'quantidade': len(itens),
        'itens': itens if detalhar else [],
    }


def _identidade_fornecedor(row):
    if row['codigo_fornecedor'] is not None:
        return int(row['codigo_fornecedor'])
    referencia = row['referencia_sem_cadastro']
    return SEM_CADASTRO_PREFIX + urlsafe_b64encode(
        referencia.encode('utf-8')
    ).decode('ascii').rstrip('=')


def _numero_log(coluna: str) -> str:
    # LOG_FNFI guarda os valores como texto ('1360', '1220,5').
    return (
        f"CASE WHEN REGEXP_LIKE({coluna}, '^[0-9]+([.,][0-9]+)?$') "
        f"THEN TO_NUMBER(REPLACE({coluna}, ',', '.'), "
        "'999999999999990D999999', 'NLS_NUMERIC_CHARACTERS=''.,''') END"
    )


# Títulos em acordo: dívida que já estava vencida quando o vencimento foi
# alterado no MV (M_CENTRAL_PAGAMENTO, "Prorrogar"/"Parcelar"). A alteração
# fica em HISTORICO_PRORROGACAO; o vencimento original é o anterior da
# primeira alteração. "Parcelar" reduz o valor da parcela de origem (gravado
# pela TRG_LOG_ITCON_PAG em LOG_FNFI) e cria parcelas novas na mesma conta,
# sem histórico: elas herdam o vencimento original da parcela de origem.
# O MV não grava quando a parcela foi criada. CD_ITCON_PAG é sequencial: se
# um código igual ou maior já aparecia no log antes do dia do parcelamento, a
# parcela já existia e não é do acordo. Reduções de até R$ 1,00 são acertos de
# centavos entre parcelas, não parcelamento.
ACORDOS_CTE = f"""
historico_vencimento AS (
    SELECT h.cd_itcon_pag,
           MIN(h.dt_vencimento_ant) KEEP (
               DENSE_RANK FIRST ORDER BY h.dt_prorrogacao,
                                         h.cd_historico_prorrogacao
           ) AS vencimento_original,
           MIN(h.dt_prorrogacao) AS data_acordo
      FROM dbamv.historico_prorrogacao h
     WHERE h.tp_prorrogacao = 'PAG'
     GROUP BY h.cd_itcon_pag
),
acordos_proprios AS (
    SELECT i.cd_itcon_pag, i.cd_con_pag,
           hv.vencimento_original, hv.data_acordo
      FROM historico_vencimento hv
      JOIN dbamv.itcon_pag i ON i.cd_itcon_pag = hv.cd_itcon_pag
     WHERE hv.vencimento_original < TRUNC(hv.data_acordo)
),
reducoes_acordo AS (
    SELECT a.cd_con_pag, a.cd_itcon_pag, a.vencimento_original, a.data_acordo,
           TRUNC(l.dt_atualizacao) AS dia,
           {_numero_log('l.vl_anterior')}
               - {_numero_log('l.vl_atual')} AS valor_reduzido
      FROM acordos_proprios a
      JOIN dbamv.log_fnfi l
        ON l.cd_identificacao = 2
       AND l.cd_origem = a.cd_itcon_pag
       AND l.ds_coluna = 'VL_DUPLICATA'
     WHERE l.dt_atualizacao >= TRUNC(a.data_acordo)
       AND {_numero_log('l.vl_anterior')}
               - {_numero_log('l.vl_atual')} > 1
),
ultima_parcela_anterior AS (
    -- Maior código de parcela já movimentado antes de cada dia.
    SELECT dia,
           MAX(maior_codigo) OVER (
               ORDER BY dia ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
           ) AS cd_itcon_pag
      FROM (
           SELECT TRUNC(l.dt_atualizacao) AS dia,
                  MAX(l.cd_origem) AS maior_codigo
             FROM dbamv.log_fnfi l
            WHERE l.cd_identificacao = 2
            GROUP BY TRUNC(l.dt_atualizacao)
      )
),
acordos_parcelados AS (
    -- Origem: redução mais recente; no mesmo dia, a de valor igual ao da
    -- parcela nova; persistindo o empate, o vencimento mais antigo.
    SELECT i.cd_itcon_pag,
           MIN(r.vencimento_original) KEEP (
               DENSE_RANK FIRST ORDER BY r.dia DESC,
                   CASE WHEN r.valor_reduzido = i.vl_duplicata
                        THEN 0 ELSE 1 END,
                   r.vencimento_original, r.data_acordo
           ) AS vencimento_original,
           MIN(r.data_acordo) KEEP (
               DENSE_RANK FIRST ORDER BY r.dia DESC,
                   CASE WHEN r.valor_reduzido = i.vl_duplicata
                        THEN 0 ELSE 1 END,
                   r.vencimento_original, r.data_acordo
           ) AS data_acordo
      FROM reducoes_acordo r
      JOIN ultima_parcela_anterior u ON u.dia = r.dia
      JOIN dbamv.itcon_pag i
        ON i.cd_con_pag = r.cd_con_pag
       AND i.cd_itcon_pag > r.cd_itcon_pag
       AND i.cd_itcon_pag > u.cd_itcon_pag
     WHERE NOT EXISTS (
           SELECT 1 FROM historico_vencimento hv
            WHERE hv.cd_itcon_pag = i.cd_itcon_pag
     )
     GROUP BY i.cd_itcon_pag
),
acordos AS (
    -- Poucas centenas de linhas: calculadas uma vez e juntadas por hash.
    SELECT /*+ MATERIALIZE */ *
      FROM (
           SELECT cd_itcon_pag, vencimento_original, data_acordo,
                  0 AS parcela_nova
             FROM acordos_proprios
           UNION ALL
           SELECT cd_itcon_pag, vencimento_original, data_acordo,
                  1 AS parcela_nova
             FROM acordos_parcelados
      )
)"""


# Pagamentos do MV listados por parcela (ver LISTAGG em ORACLE_TITULOS_QUERY).
LIMITE_PAGAMENTOS_MV = 40

ORACLE_TITULOS_QUERY = text(f"""
WITH {ACORDOS_CTE},
pagamentos_distintos AS (
    SELECT v.codigo_parcela_pk,
           v.codigo_pagamento_pk,
           MAX(NVL(v.valor_pago, 0)) AS valor_pago,
           -- Data de cada pagamento. A DATA_DE_PAGAMENTO da view é
           -- NVL(ITCON_PAG.DT_QUITACAO, PAGCON_PAG.DT_PAGAMENTO): numa parcela
           -- quitada em vários dias, todos os pagamentos ficam com a data
           -- da quitação.
           MAX(pc.dt_pagamento) AS data_pagamento,
           -- Processo da baixa (relatório Pagamentos Realizados do MV); o do
           -- título é CON_PAG.CD_PROCESSO.
           MAX(pc.cd_processo) AS codigo_processo,
           MAX(prb.ds_processo) AS processo,
           ROW_NUMBER() OVER (
               PARTITION BY v.codigo_parcela_pk
               ORDER BY MAX(pc.dt_pagamento), v.codigo_pagamento_pk
           ) AS ordem
      FROM dbamv.HPC_V_CONTAS_A_PAGAR v
      LEFT JOIN dbamv.PAGCON_PAG pc ON pc.cd_pagcon_pag = v.codigo_pagamento_pk
      LEFT JOIN dbamv.PROCESSO prb ON prb.cd_processo = pc.cd_processo
     WHERE v.codigo_pagamento_pk IS NOT NULL
       AND v.data_de_estorno IS NULL
     GROUP BY v.codigo_parcela_pk, v.codigo_pagamento_pk
),
pagamentos AS (
    SELECT codigo_parcela_pk, SUM(valor_pago) AS valor_pago,
           -- "AAAA-MM-DD=valor=código=processo;..." em ordem de data. Limite
           -- por parcela e nome de até 60 bytes para caber nos 4000 bytes do
           -- LISTAGG (Oracle 12.1).
           LISTAGG(
               CASE WHEN ordem <= {LIMITE_PAGAMENTOS_MV}
                    THEN TO_CHAR(data_pagamento, 'YYYY-MM-DD') || '='
                         || TO_CHAR(valor_pago, 'FM999999999990.00') || '='
                         || codigo_processo || '='
                         || SUBSTRB(TRANSLATE(processo, ';=', ',-'), 1, 60)
               END, ';'
           ) WITHIN GROUP (ORDER BY ordem) AS pagamentos_mv
      FROM pagamentos_distintos
     GROUP BY codigo_parcela_pk
),
parcelas AS (
    SELECT v.codigo_do_fornecedor AS codigo_fornecedor,
           {REFERENCIA_SEM_CADASTRO_SQL} AS referencia_sem_cadastro,
           MAX(v.nome_fornecedor) AS nome_fornecedor,
           v.codigo_parcela_pk,
           MAX(v.codigo_do_contas_a_pagar) AS codigo_contas_pagar,
           MAX(v.numero_do_documento) AS numero_documento,
           MAX(v.descricao_da_conta) AS descricao_conta,
           MAX(v.observacao) AS observacao,
           MAX(v.valor_desconto) AS valor_desconto,
           MAX(v.valor_acrescimo) AS valor_acrescimo,
           MAX(v.numero_da_parcela) AS numero_parcela,
           MAX(v.data_de_lancamento) AS data_lancamento,
           MAX(v.data_de_emissao) AS data_emissao,
           MAX(v.valor_bruto) AS valor_nota_fiscal,
           MAX(NVL(v.valor_da_duplicata, 0)) AS valor_duplicata,
           MIN(TO_DATE(v.dt_vencimento, 'DD/MM/YYYY')) AS data_vencimento,
           MAX(v.tipo_de_quitacao) AS tipo_quitacao,
           MAX(v.classificacao) AS classificacao,
           MAX(v.descricao_do_processo_prov) AS processo_provisao,
           -- The view defines the payment date; it may exist without a
           -- registered payment row, so it is read from every row of the
           -- installment (reversed payments excluded).
           MAX(CASE WHEN v.data_de_estorno IS NULL
                    THEN v.data_de_pagamento END) AS data_pagamento_mv,
           MAX(a.vencimento_original) AS vencimento_original,
           MAX(a.data_acordo) AS data_acordo,
           MAX(a.parcela_nova) AS acordo_parcela_nova,
           MAX(ht.vencimento_original) AS vencimento_anterior,
           MAX(ht.data_acordo) AS data_alteracao_vencimento,
           MAX(cp.cd_multi_empresa) AS cd_multi_empresa,
           MAX(me.ds_multi_empresa) AS empresa,
           -- Processo e conta contábil do título, como na M_CONPAG_RES.
           MAX(cp.cd_processo) AS codigo_processo,
           MAX(pr.ds_processo) AS processo,
           MAX(cp.cd_reduzido) AS codigo_conta_contabil,
           MAX(plc.ds_conta) AS conta_contabil
     FROM dbamv.HPC_V_CONTAS_A_PAGAR v
     LEFT JOIN acordos a ON a.cd_itcon_pag = v.codigo_parcela_pk
     LEFT JOIN historico_vencimento ht
       ON ht.cd_itcon_pag = v.codigo_parcela_pk
     LEFT JOIN dbamv.CON_PAG cp ON cp.cd_con_pag = v.codigo_do_contas_a_pagar
     LEFT JOIN dbamv.MULTI_EMPRESAS me ON me.cd_multi_empresa = cp.cd_multi_empresa
     LEFT JOIN dbamv.PROCESSO pr ON pr.cd_processo = cp.cd_processo
                                AND pr.cd_multi_empresa = cp.cd_multi_empresa
     LEFT JOIN dbamv.PLANO_CONTAS plc ON plc.cd_reduzido = cp.cd_reduzido
     WHERE v.codigo_do_fornecedor IN :codigos_fornecedor
        OR ({REFERENCIA_SEM_CADASTRO_SQL}) IN :referencias_sem_cadastro
     GROUP BY v.codigo_do_fornecedor, v.codigo_parcela_pk,
              {REFERENCIA_SEM_CADASTRO_SQL}
)
SELECT p.codigo_fornecedor,
       p.referencia_sem_cadastro,
       p.nome_fornecedor,
       p.codigo_parcela_pk,
       p.codigo_contas_pagar,
       p.numero_documento,
       p.descricao_conta,
       p.observacao,
       p.valor_desconto,
       p.valor_acrescimo,
       p.numero_parcela,
       p.data_lancamento,
       p.data_emissao,
       p.valor_duplicata,
       p.valor_nota_fiscal,
       p.data_vencimento,
       p.tipo_quitacao,
       p.classificacao,
       NVL(pg.valor_pago, 0) AS valor_honrado_oracle,
       pg.pagamentos_mv,
       p.data_pagamento_mv,
       p.cd_multi_empresa,
       p.empresa,
       p.codigo_processo,
       p.processo,
       p.codigo_conta_contabil,
       p.conta_contabil,
       p.vencimento_original,
       p.data_acordo,
       p.acordo_parcela_nova,
       p.vencimento_anterior,
       p.data_alteracao_vencimento
  FROM parcelas p
  LEFT JOIN pagamentos pg ON pg.codigo_parcela_pk = p.codigo_parcela_pk
 WHERE (
       p.tipo_quitacao IN ('previsto', 'comprometido', 'parcialmente pago')
       -- Paid titles only on request (Contas Vencidas detail/export).
       OR (:incluir_pagos = 1 AND p.tipo_quitacao = 'quitado')
 )
   AND (:data_inicio IS NULL OR p.data_vencimento >= :data_inicio)
   AND (:data_fim IS NULL OR p.data_vencimento <= :data_fim)
   AND {FILTRO_CLASSIFICACAO_SQL}
   AND {FILTRO_PROVISAO_OC_SQL}
 ORDER BY p.codigo_fornecedor, p.data_vencimento, p.codigo_parcela_pk
""").bindparams(
    bindparam('codigos_fornecedor', expanding=True),
    bindparam('referencias_sem_cadastro', expanding=True),
)
# Oracle supports at most 1000 expressions per IN list.
LIMITE_LISTA_IN = 1000
_FILTRO_FORNECEDORES_TITULOS = (
    '     WHERE v.codigo_do_fornecedor IN :codigos_fornecedor\n'
)
_GROUP_BY_TITULOS = (
    '     GROUP BY v.codigo_do_fornecedor, v.codigo_parcela_pk,\n'
)


def _trocar(sql: str, trecho: str, novo: str = '') -> str:
    if sql.count(trecho) != 1:
        raise ValueError(f'Trecho ausente ou repetido na consulta: {trecho!r}')
    return sql.replace(trecho, novo)


def _titulos_sem_filtro_fornecedor(sql: str) -> str:
    """Só os títulos: sem fornecedor, pagamentos, acordos e ordenação."""
    inicio = sql.index(_FILTRO_FORNECEDORES_TITULOS)
    sql = sql[:inicio] + sql[sql.index(_GROUP_BY_TITULOS) :]
    sql = 'WITH ' + sql[sql.index('parcelas AS (\n') :]
    for trecho in (
        '           MAX(a.vencimento_original) AS vencimento_original,\n'
        '           MAX(a.data_acordo) AS data_acordo,\n'
        '           MAX(a.parcela_nova) AS acordo_parcela_nova,\n'
        '           MAX(ht.vencimento_original) AS vencimento_anterior,\n'
        '           MAX(ht.data_acordo) AS data_alteracao_vencimento,\n',
        '     LEFT JOIN acordos a ON a.cd_itcon_pag = v.codigo_parcela_pk\n'
        '     LEFT JOIN historico_vencimento ht\n'
        '       ON ht.cd_itcon_pag = v.codigo_parcela_pk\n',
        '       NVL(pg.valor_pago, 0) AS valor_honrado_oracle,\n'
        '       pg.pagamentos_mv,\n',
        ',\n       p.vencimento_original,\n       p.data_acordo,\n'
        '       p.acordo_parcela_nova,\n       p.vencimento_anterior,\n'
        '       p.data_alteracao_vencimento',
        '  LEFT JOIN pagamentos pg'
        ' ON pg.codigo_parcela_pk = p.codigo_parcela_pk\n',
        ' ORDER BY p.codigo_fornecedor, p.data_vencimento,'
        ' p.codigo_parcela_pk\n',
    ):
        sql = _trocar(sql, trecho)
    return sql


def _pagamentos_de_todos(sql: str) -> str:
    inicio = sql.index('pagamentos_distintos AS (\n')
    blocos = sql[inicio : sql.index('parcelas AS (\n')].rstrip().rstrip(',')
    return (
        f'WITH {blocos}\n'
        'SELECT codigo_parcela_pk, valor_pago, pagamentos_mv FROM pagamentos'
    )


# Exportação completa: mesmos títulos, sem o filtro de fornecedor. Uma consulta
# só levava de 14 a 38 s e estourava PAYABLES_MV_CALL_TIMEOUT_MS (20 s); as três
# partes, lidas em separado e juntadas em Python, levam poucos segundos cada.
ORACLE_TITULOS_TODOS_QUERY = text(
    _titulos_sem_filtro_fornecedor(ORACLE_TITULOS_QUERY.text)
)
ORACLE_PAGAMENTOS_TODOS_QUERY = text(
    _pagamentos_de_todos(ORACLE_TITULOS_QUERY.text)
)
# Decisões: conservar todo o valor honrado no saldo, mas datar no
# realizado apenas as baixas financeiras. A prestação de contas (6)
# compensa o adiantamento anterior. Devoluções (7) sem caixa ou banco
# também não representam novo desembolso.
PAGAMENTOS_DECISOES_QUERY = text(
    _trocar(
        ORACLE_PAGAMENTOS_TODOS_QUERY.text,
        'MAX(pc.dt_pagamento) AS data_pagamento',
        """MAX(CASE WHEN pc.tp_pagamento = '6'
                     OR (pc.tp_pagamento = '7' AND pc.cd_con_cor IS NULL
                         AND pc.cd_caixa IS NULL)
                  THEN NULL ELSE pc.dt_pagamento END) AS data_pagamento""",
    )
)
ORACLE_ACORDOS_TODOS_QUERY = text(f"""
WITH {ACORDOS_CTE}
SELECT NVL(a.cd_itcon_pag, ht.cd_itcon_pag) AS cd_itcon_pag,
       a.vencimento_original, a.data_acordo, a.parcela_nova,
       ht.vencimento_original AS vencimento_anterior,
       ht.data_acordo AS data_alteracao_vencimento
  FROM acordos a
  FULL OUTER JOIN historico_vencimento ht ON ht.cd_itcon_pag = a.cd_itcon_pag
""")


def _decimal(value) -> Decimal:
    try:
        return Decimal(str(value or 0)).quantize(CENTAVOS)
    except (InvalidOperation, ValueError):
        return Decimal('0.00')


def _inteiro_opcional(value) -> int | None:
    return None if value is None else int(value)


def _decimal_opcional(value) -> Decimal | None:
    return None if value is None else _decimal(value)


def _serializar_decimal(value: Decimal) -> str:
    return f'{value.quantize(CENTAVOS):.2f}'


def _normalizar_data(value):
    return value.date() if isinstance(value, datetime) else value


def _pagamentos_mv(valor: str | None) -> list[dict]:
    """Pagamentos do MV da parcela, cada um com o processo da baixa.

    [{'data': 'AAAA-MM-DD' ou None, 'valor': '0.00',
      'codigo_processo': 28 ou None, 'processo': 'Débito C/C' ou None}]
    """
    pagamentos = []
    for item in (valor or '').split(';'):
        data, separador, resto = item.partition('=')
        if not separador:
            continue
        quantia, codigo, processo = (resto.split('=', 2) + ['', ''])[:3]
        pagamentos.append({
            'data': data or None,
            'valor': _serializar_decimal(_decimal(quantia)),
            'codigo_processo': int(codigo) if codigo else None,
            'processo': processo.strip() or None,
        })
    return pagamentos


def _consultar_oracle(
    session: Session,
    data_inicio: date | None = None,
    data_fim: date | None = None,
    classificacao: str | None = None,
    incluir_pagos: bool = False,
    excluir_provisoes_oc: bool = False,
    usar_reserva: bool = False,
) -> list[dict]:
    parametros = {
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'hoje': _hoje_hospital(),
        'classificacao': classificacao,
        'incluir_pagos': 1 if incluir_pagos else 0,
        'excluir_provisoes_oc': 1 if excluir_provisoes_oc else 0,
        'processo_provisao_oc': PROCESSO_PROVISAO_OC,
    }
    chave = chave_da_consulta('fornecedores', parametros)

    def carregar():
        return _linhas_fornecedores_em_partes(session, parametros)

    try:
        # Filtros, limpeza e paginação repetem estes parâmetros: o resultado
        # da view fica em cache curto (services/cache_mv.py). Na Operação,
        # se o MV falhar, vale a última leitura boa (com o horário dela).
        rows = (
            cache_contas_pagar.linhas_com_reserva(
                chave, carregar, falhas=(SQLAlchemyError,)
            )
            if usar_reserva
            else cache_contas_pagar.linhas(chave, carregar)
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            detail='Não foi possível consultar a HPC_V_CONTAS_A_PAGAR.',
        ) from exc
    hoje = _hoje_hospital()
    resultado = []
    for row in rows:
        vencimento = _normalizar_data(row['vencimento_mais_antigo'])
        dias_atraso = max((hoje - vencimento).days, 0) if vencimento else 0
        resultado.append({
            'codigo_fornecedor': _identidade_fornecedor(row),
            'sem_cadastro': row['codigo_fornecedor'] is None,
            'nome_fornecedor': row['nome_fornecedor'] or 'Fornecedor sem nome',
            'valor_total': _decimal(row['valor_total']),
            'valor_total_vencido': _decimal(row['valor_total_vencido']),
            'valor_vencido_em_atraso': _decimal(
                row.get('valor_vencido_em_atraso', row['valor_total_vencido'])
            ),
            'valor_em_acordo': _decimal(row.get('valor_em_acordo')),
            'titulos_em_acordo': int(row.get('titulos_em_acordo') or 0),
            'valor_total_honrado': _decimal(row['valor_total_honrado']),
            'saldo_a_pagar': _decimal(row['saldo_a_pagar']),
            'valor_a_pagar_ate_hoje': _decimal(
                row.get('valor_a_pagar_ate_hoje')
            ),
            'valor_corrente': _decimal(row['valor_corrente']),
            'vencimento_mais_antigo': vencimento,
            'dias_atraso': dias_atraso,
            'total_dias_vencidos': dias_atraso,
            'novos_vencidos_7d': _decimal(row['novos_vencidos_7d']),
            'vencidos_dia_anterior': _decimal(
                row.get('vencidos_dia_anterior')
            ),
            'titulos_vencidos': int(row['titulos_vencidos'] or 0),
            'titulos_correntes': int(row['titulos_correntes'] or 0),
            **{
                campo: _decimal(row.get(campo))
                for campo in financeiro_v2.CAMPOS_FORNECEDOR
            },
            **{
                campo: int(row.get(campo) or 0)
                for campo in financeiro_v2.CONTAGENS_FORNECEDOR
            },
            'titulos': [],
        })
    return resultado


FILTROS_TITULOS = (
    'data_inicio',
    'data_fim',
    'classificacao',
    'incluir_pagos',
    'excluir_provisoes_oc',
    'processo_provisao_oc',
)


def _linhas_fornecedores_em_partes(session: Session, parametros: dict):
    """Totais por fornecedor, no formato da antiga consulta única.

    A consulta que agrupava a HPC_V_CONTAS_A_PAGAR inteira com acordos,
    pagamentos e observações passou a levar de 9 a 40 s e a estourar
    PAYABLES_MV_CALL_TIMEOUT_MS (20 s), derrubando a Operação. Títulos,
    pagamentos e acordos são lidos em separado (poucos segundos cada, como na
    exportação completa) e somados por _agrupar_fornecedores, a mesma regra
    dos fornecedores com pagamento manual. Como na consulta antiga:
    títulos quitados não entram em valor, honrado nem saldo, e fornecedor sem
    saldo só aparece com incluir_pagos.
    """
    filtros = {campo: parametros[campo] for campo in FILTROS_TITULOS}
    origem = {}
    titulos = []
    for row in _ler_titulos_todos(session, filtros):
        if row['codigo_parcela_pk'] is None:
            continue
        titulo = _titulo_da_linha(row)
        codigo, referencia, nome = origem.get(
            titulo['codigo_fornecedor'],
            (
                row['codigo_fornecedor'],
                row.get('referencia_sem_cadastro'),
                None,
            ),
        )
        if row['nome_fornecedor'] and (
            nome is None or row['nome_fornecedor'] > nome
        ):
            nome = row['nome_fornecedor']
        origem[titulo['codigo_fornecedor']] = (codigo, referencia, nome)
        titulos.append(titulo)
    linhas = []
    for fornecedor in _agrupar_fornecedores(titulos, {}):
        if (
            fornecedor['saldo_a_pagar'] <= 0
            and not parametros['incluir_pagos']
        ):
            continue
        abertos = [
            titulo
            for titulo in fornecedor.pop('titulos')
            if titulo.get('tipo_quitacao') != 'quitado'
        ]
        codigo, referencia, nome = origem[fornecedor['codigo_fornecedor']]
        for campo in ('sem_cadastro', 'dias_atraso', 'total_dias_vencidos'):
            fornecedor.pop(campo)
        fornecedor.update({
            'codigo_fornecedor': codigo,
            'referencia_sem_cadastro': referencia,
            'nome_fornecedor': nome,
            'valor_total': sum(
                (titulo['valor_total'] for titulo in abertos), Decimal('0')
            ),
            'valor_total_honrado': sum(
                (titulo['valor_total_honrado'] for titulo in abertos),
                Decimal('0'),
            ),
        })
        linhas.append(fornecedor)
    return linhas


def _ler_titulos_todos(
    session: Session, filtros: dict, *, para_decisoes: bool = False
) -> list[dict]:
    """Linhas de ORACLE_TITULOS_QUERY para todos os fornecedores."""

    def ler(consulta, parametros):
        return read_payables_rows(
            session,
            consulta.execution_options(prontoglosa_fetch_rows=1000),
            parametros,
        )

    titulos = ler(ORACLE_TITULOS_TODOS_QUERY, filtros)
    consulta_pg = (
        PAGAMENTOS_DECISOES_QUERY
        if para_decisoes
        else ORACLE_PAGAMENTOS_TODOS_QUERY
    )
    pagamentos = {
        row['codigo_parcela_pk']: row for row in ler(consulta_pg, {})
    }
    acordos = {
        row['cd_itcon_pag']: row for row in ler(ORACLE_ACORDOS_TODOS_QUERY, {})
    }
    linhas = []
    for titulo in titulos:
        pagamento = pagamentos.get(titulo['codigo_parcela_pk'], {})
        acordo = acordos.get(titulo['codigo_parcela_pk'], {})
        linhas.append({
            **titulo,
            'valor_honrado_oracle': pagamento.get('valor_pago') or 0,
            'pagamentos_mv': pagamento.get('pagamentos_mv'),
            'vencimento_original': acordo.get('vencimento_original'),
            'data_acordo': acordo.get('data_acordo'),
            'acordo_parcela_nova': acordo.get('parcela_nova'),
            'vencimento_anterior': acordo.get('vencimento_anterior'),
            'data_alteracao_vencimento': acordo.get(
                'data_alteracao_vencimento'
            ),
        })
    return linhas


def _consultar_titulos_oracle(
    session: Session,
    codigos_fornecedor: list[int | str],
    data_inicio: date | None = None,
    data_fim: date | None = None,
    classificacao: str | None = None,
    incluir_pagos: bool = False,
    excluir_provisoes_oc: bool = False,
    usar_reserva: bool = False,
) -> list[dict]:
    if not codigos_fornecedor:
        return []
    filtros = {
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'classificacao': classificacao,
        'incluir_pagos': 1 if incluir_pagos else 0,
        'excluir_provisoes_oc': 1 if excluir_provisoes_oc else 0,
        'processo_provisao_oc': PROCESSO_PROVISAO_OC,
    }
    try:
        if len(codigos_fornecedor) > LIMITE_LISTA_IN:
            solicitados = set(codigos_fornecedor)
            rows = [
                row
                for row in _ler_titulos_todos(session, filtros)
                if row['codigo_parcela_pk'] is not None
                and _identidade_fornecedor(row) in solicitados
            ]
        else:
            codigos = [
                codigo
                for codigo in codigos_fornecedor
                if isinstance(codigo, int)
            ]
            referencias = [
                urlsafe_b64decode(
                    codigo.removeprefix(SEM_CADASTRO_PREFIX) + '==='
                ).decode('utf-8')
                for codigo in codigos_fornecedor
                if isinstance(codigo, str)
                and codigo.startswith(SEM_CADASTRO_PREFIX)
            ]
            parametros = {
                'codigos_fornecedor': codigos,
                'referencias_sem_cadastro': referencias,
                **filtros,
            }
            chave = chave_da_consulta('titulos', parametros)

            def carregar():
                return read_payables_rows(
                    session,
                    ORACLE_TITULOS_QUERY.execution_options(
                        prontoglosa_fetch_rows=1000
                    ),
                    parametros,
                )

            rows = (
                cache_contas_pagar.linhas_com_reserva(
                    chave, carregar, falhas=(SQLAlchemyError,)
                )
                if usar_reserva
                else cache_contas_pagar.linhas(chave, carregar)
            )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            detail='Não foi possível consultar a HPC_V_CONTAS_A_PAGAR.',
        ) from exc
    return [
        _titulo_da_linha(row)
        for row in rows
        if row['codigo_parcela_pk'] is not None
    ]


def _titulo_da_linha(row) -> dict:
    """Título de uma linha de ORACLE_TITULOS_QUERY (ou da leitura em partes)."""
    return {
        'codigo_fornecedor': _identidade_fornecedor(row),
        'sem_cadastro': row['codigo_fornecedor'] is None,
        'nome_fornecedor': row['nome_fornecedor'] or 'Fornecedor sem nome',
        'codigo_parcela': int(row['codigo_parcela_pk']),
        'codigo_contas_pagar': int(row['codigo_contas_pagar'])
        if row['codigo_contas_pagar'] is not None
        else None,
        'numero_documento': row['numero_documento'],
        'descricao_conta': row['descricao_conta'],
        'observacao': row.get('observacao'),
        'valor_desconto': _decimal_opcional(row.get('valor_desconto')),
        'valor_acrescimo': _decimal_opcional(row.get('valor_acrescimo')),
        'data_pagamento_mv': _normalizar_data(row.get('data_pagamento_mv')),
        'numero_parcela': row['numero_parcela'],
        'data_lancamento': _normalizar_data(row['data_lancamento']),
        'data_emissao': _normalizar_data(row['data_emissao']),
        'valor_total': _decimal(row['valor_duplicata']),
        'valor_nota_fiscal': _decimal(row['valor_nota_fiscal'])
        if row.get('valor_nota_fiscal') is not None
        else None,
        'data_vencimento': _normalizar_data(row['data_vencimento']),
        'tipo_quitacao': row['tipo_quitacao'],
        'classificacao': row.get('classificacao'),
        'valor_honrado_oracle': _decimal(row['valor_honrado_oracle']),
        'pagamentos_mv': _pagamentos_mv(row.get('pagamentos_mv')),
        'cd_multi_empresa': int(row['cd_multi_empresa'])
        if row.get('cd_multi_empresa') is not None
        else None,
        'empresa': row.get('empresa'),
        'codigo_processo': _inteiro_opcional(row.get('codigo_processo')),
        'processo': row.get('processo'),
        'codigo_conta_contabil': _inteiro_opcional(
            row.get('codigo_conta_contabil')
        ),
        'conta_contabil': row.get('conta_contabil'),
        # Acordo: vencimento original (já vencido) e data em que o
        # vencimento foi alterado no MV.
        'data_vencimento_original': _normalizar_data(
            row.get('vencimento_original')
        ),
        'data_acordo': _normalizar_data(row.get('data_acordo')),
        'acordo_parcela_nova': bool(row.get('acordo_parcela_nova')),
        **_vencimento_anterior(row),
        # Qualquer prorrogação no MV, mesmo com o vencimento de volta à data
        # anterior: é a regra de acordo das Decisões (filtro Tipo).
        'data_prorrogacao_mv': _normalizar_data(
            row.get('data_alteracao_vencimento')
        ),
    }


def _vencimento_anterior(row) -> dict:
    """Vencimento antes da primeira alteração no MV (qualquer prorrogação).

    Só informativo: o acordo legado continua em data_vencimento_original.
    Vazio quando o vencimento voltou à data de antes.
    """
    anterior = _normalizar_data(row.get('vencimento_anterior'))
    if anterior == _normalizar_data(row.get('data_vencimento')):
        anterior = None
    return {
        'data_vencimento_anterior': anterior,
        'data_alteracao_vencimento': _normalizar_data(
            row.get('data_alteracao_vencimento')
        )
        if anterior
        else None,
    }


def _em_acordo_a_vencer(titulo: dict, hoje: date) -> bool:
    """Dívida vencida renegociada cujo novo vencimento ainda não chegou."""
    vencimento = titulo['data_vencimento']
    return bool(titulo.get('data_vencimento_original')) and (
        vencimento is None or vencimento >= hoje
    )


def _opcoes_classificacao(session: Session) -> list[dict]:
    """MV account classifications, plus the empty case used by most titles."""
    try:
        nomes = session.execute(
            text("""
            SELECT ds_class_conta_fnfi
              FROM dbamv.classificacao_conta_fnfi
             ORDER BY ds_class_conta_fnfi
        """)
        ).scalars()
        opcoes = [{'valor': nome, 'nome': nome} for nome in nomes if nome]
    except SQLAlchemyError:
        opcoes = []
    return [
        {'valor': SEM_CLASSIFICACAO, 'nome': 'Sem classificação'},
        *opcoes,
    ]


def _pagamentos_manuais(session: Session) -> dict[int, list[dict]]:
    rows = session.execute(
        text("""
        SELECT p.*, u.nome AS usuario_nome
          FROM api_prontocardio.contas_pagar_pagamentos p
          JOIN api_prontocardio.usuarios_api u ON u.id = p.usuario_id
         ORDER BY p.data_pagamento DESC, p.id DESC
    """)
    ).mappings()
    pagamentos = {}
    for row in rows:
        item = dict(row)
        item['valor_pago'] = _decimal(item['valor_pago'])
        pagamentos.setdefault(int(item['codigo_parcela']), []).append(item)
    return pagamentos


def _agrupar_fornecedores(
    titulos: list[dict], pagamentos_por_titulo: dict[int, list[dict]]
) -> list[dict]:
    hoje = _hoje_hospital()
    fornecedores = {}
    for titulo_oracle in titulos:
        titulo = dict(titulo_oracle)
        pagamentos = [
            item
            for item in pagamentos_por_titulo.get(titulo['codigo_parcela'], [])
            if item.get('codigo_fornecedor') == titulo['codigo_fornecedor']
        ]
        valor_manual = sum(
            (item['valor_pago'] for item in pagamentos), Decimal('0')
        )
        valor_honrado = min(
            titulo['valor_total'],
            titulo['valor_honrado_oracle'] + valor_manual,
        )
        saldo = max(titulo['valor_total'] - valor_honrado, Decimal('0'))
        vencimento = titulo['data_vencimento']
        dias_vencidos = max((hoje - vencimento).days, 0) if vencimento else 0
        if titulo.get('tipo_quitacao') == 'quitado':
            # Settled in MV (discounts may leave paid < face value): no
            # balance and no delay, so it never enters overdue totals.
            saldo, dias_vencidos = Decimal('0'), 0
        titulo.update({
            'valor_honrado_manual': valor_manual,
            'valor_total_honrado': valor_honrado,
            'saldo_a_pagar': saldo,
            'dias_vencidos': dias_vencidos,
            'pagamentos': pagamentos,
        })
        codigo = titulo['codigo_fornecedor']
        fornecedor = fornecedores.setdefault(
            codigo,
            {
                'codigo_fornecedor': codigo,
                'sem_cadastro': titulo.get('sem_cadastro', False),
                'nome_fornecedor': titulo['nome_fornecedor'],
                'valor_total': Decimal('0'),
                'valor_total_vencido': Decimal('0'),
                'valor_vencido_em_atraso': Decimal('0'),
                'valor_em_acordo': Decimal('0'),
                'titulos_em_acordo': 0,
                'valor_total_honrado': Decimal('0'),
                'valor_corrente': Decimal('0'),
                'novos_vencidos_7d': Decimal('0'),
                'vencidos_dia_anterior': Decimal('0'),
                'total_dias_vencidos': 0,
                'dias_atraso': 0,
                'vencimento_mais_antigo': None,
                'titulos_vencidos': 0,
                'titulos_correntes': 0,
                'saldo_a_pagar': Decimal('0'),
                'valor_a_pagar_ate_hoje': Decimal('0'),
                **financeiro_v2.totais_vazios(),
                'titulos': [],
            },
        )
        fornecedor['titulos'].append(titulo)
        fornecedor['valor_total'] += titulo['valor_total']
        fornecedor['valor_total_honrado'] += valor_honrado
        fornecedor['saldo_a_pagar'] += saldo
        if vencimento and vencimento <= hoje:
            fornecedor['valor_a_pagar_ate_hoje'] += saldo
        if saldo > 0:
            fornecedor['total_dias_vencidos'] += dias_vencidos
            fornecedor['dias_atraso'] = max(
                fornecedor['dias_atraso'], dias_vencidos
            )
        titulo.update(
            financeiro_v2.classificar_titulo(
                saldo,
                vencimento,
                titulo.get('classificacao'),
                titulo.get('observacao'),
                hoje,
            )
        )
        financeiro_v2.somar_titulo(fornecedor, titulo, saldo)
        em_acordo = _em_acordo_a_vencer(titulo, hoje)
        titulo['situacao_acordo'] = (
            None
            if not titulo.get('data_vencimento_original')
            else 'a_vencer'
            if em_acordo
            else 'em_atraso'
        )
        if em_acordo and saldo > 0:
            # Dívida vencida renegociada: soma na dívida vencida, em faixa
            # própria, e não entra no "a vencer".
            fornecedor['valor_total_vencido'] += saldo
            fornecedor['valor_em_acordo'] += saldo
            fornecedor['titulos_em_acordo'] += 1
        elif vencimento and vencimento < hoje and saldo > 0:
            fornecedor['valor_total_vencido'] += saldo
            fornecedor['valor_vencido_em_atraso'] += saldo
            fornecedor['titulos_vencidos'] += 1
            antigo = fornecedor['vencimento_mais_antigo']
            if antigo is None or vencimento < antigo:
                fornecedor['vencimento_mais_antigo'] = vencimento
            if vencimento >= hoje - timedelta(days=6):
                fornecedor['novos_vencidos_7d'] += saldo
            if vencimento == hoje - timedelta(days=1):
                fornecedor['vencidos_dia_anterior'] += saldo
        elif saldo > 0:
            fornecedor['valor_corrente'] += saldo
            fornecedor['titulos_correntes'] += 1
    resultado = list(fornecedores.values())
    for fornecedor in resultado:
        fornecedor['titulos'].sort(
            key=lambda titulo: (
                # Paid titles come after the open ones.
                titulo.get('tipo_quitacao') == 'quitado',
                -titulo['dias_vencidos'],
                titulo['data_vencimento'] or date.max,
                titulo['codigo_parcela'],
            )
        )
    return resultado


def _fornecedor_compoe(item, componente, vencidos_dia_anterior):
    """Whether the supplier contributes to the selected summary card."""
    if (
        vencidos_dia_anterior
        and item.get('vencidos_dia_anterior', Decimal('0')) <= 0
    ):
        return False
    campo = {
        'a_pagar': 'valor_a_pagar_ate_hoje',
        'a_vencer': 'valor_corrente',
        'vencida': 'valor_vencido',
        'em_acordo': 'valor_em_acordo',
        'novos_7d': 'novos_vencidos_7d',
        'pagar_agora': 'pagamento_imediato',
        'saldo_negociar': 'saldo_negociar',
        'vencidos_sem_acordo': 'valor_vencidos_sem_acordo_v2',
        'acordos': 'valor_acordos_v2',
        'acordos_vencidos': 'valor_acordos_vencidos_v2',
        'acordos_a_vencer': 'valor_acordos_a_vencer_v2',
        'demais_a_vencer': 'valor_demais_a_vencer_v2',
    }.get(componente)
    return campo is None or item[campo] > 0


def _titulos_do_componente(titulos, componente, vencidos_dia_anterior):
    """Open titles that make up the selected card (same date rules)."""
    if not componente and not vencidos_dia_anterior:
        return titulos
    hoje = _hoje_hospital()

    def vencido(titulo):
        v = titulo['data_vencimento']
        return v is not None and v < hoje

    def acordo(titulo):
        return _em_acordo_a_vencer(titulo, hoje)

    regras = {
        'a_pagar': lambda t: (
            t['data_vencimento'] is not None and t['data_vencimento'] <= hoje
        ),
        'a_vencer': lambda t: not vencido(t) and not acordo(t),
        # Dívida vencida inclui a faixa em acordo.
        'vencida': lambda t: vencido(t) or acordo(t),
        'em_acordo': acordo,
        'novos_7d': lambda t: (
            vencido(t) and t['data_vencimento'] >= hoje - timedelta(days=6)
        ),
        'saldo_negociar': vencido,
        'acordos_vencidos': lambda t: (
            t.get('grupo_financeiro_v2') == 'acordos'
            and t.get('faixa_vencimento_v2') == 'vencido'
        ),
        'acordos_a_vencer': lambda t: (
            t.get('grupo_financeiro_v2') == 'acordos'
            and t.get('faixa_vencimento_v2') == 'a_vencer'
        ),
        # Financeiro v2: o grupo vem do próprio título.
        **{
            grupo: lambda t, grupo=grupo: t.get('grupo_financeiro_v2') == grupo
            for grupo in ('vencidos_sem_acordo', 'acordos', 'demais_a_vencer')
        },
    }
    # 'pagar_agora' is a supplier amount: every open title stays visible.
    regra = regras.get(componente, lambda t: True)
    return [
        titulo
        for titulo in titulos
        if titulo['saldo_a_pagar'] > 0
        and regra(titulo)
        and (
            not vencidos_dia_anterior
            or titulo['data_vencimento'] == hoje - timedelta(days=1)
        )
    ]


def _chave_prioridade_fornecedor(item: dict):
    return (
        # Suppliers with nothing left to pay (paid titles only) come last.
        item.get('saldo_a_pagar', 1) <= 0,
        -(item.get('nivel_criticidade') or (5 if item['critico'] else 1)),
        -item['dias_atraso'],
        -item['valor_total_vencido'],
    )


def _tratamentos(session: Session) -> dict[int | str, dict]:
    rows = session.execute(
        text("""
        SELECT t.*, u.nome AS usuario_nome, uc.nome AS classificado_por
          FROM api_prontocardio.contas_pagar_tratamentos t
          JOIN api_prontocardio.usuarios_api u ON u.id = t.usuario_id
          LEFT JOIN api_prontocardio.usuarios_api uc ON uc.id = t.usuario_criticidade_id
    """)
    ).mappings()
    tratamentos = {int(row['codigo_fornecedor']): dict(row) for row in rows}
    classificacoes = session.execute(
        text("""
        SELECT DISTINCT ON (c.identificador)
               c.identificador, c.nivel_criticidade,
               c.nivel_criticidade > 1 AS critico,
               c.justificativa AS justificativa_criticidade,
               c.data_classificacao, u.nome AS classificado_por,
               u.nome AS usuario_nome
          FROM api_prontocardio.contas_pagar_classificacoes_sem_cadastro c
          JOIN api_prontocardio.usuarios_api u ON u.id = c.usuario_id
         ORDER BY c.identificador, c.id DESC
    """)
    ).mappings()
    tratamentos.update({
        row['identificador']: dict(row) for row in classificacoes
    })
    return tratamentos


def _registrar_snapshot(session: Session, fornecedores: list[dict]) -> None:
    hoje = _hoje_hospital()
    # A série histórica segue só o atraso real (a mesma base dos dias já
    # gravados); a faixa em acordo não entra para não criar um salto.
    total_vencido = sum(
        (item['valor_vencido_em_atraso'] for item in fornecedores),
        Decimal('0'),
    )
    novos = sum(
        (item['novos_vencidos_7d'] for item in fornecedores), Decimal('0')
    )
    corrente = sum(
        (item['valor_corrente'] for item in fornecedores), Decimal('0')
    )
    quantidade = sum(
        1 for item in fornecedores if item['valor_vencido_em_atraso'] > 0
    )
    session.execute(
        text("""
        INSERT INTO api_prontocardio.contas_pagar_snapshots
            (data_referencia, valor_vencido, novos_vencidos, valor_corrente, fornecedores_vencidos)
        VALUES (:data, :vencido, :novos, :corrente, :quantidade)
        ON CONFLICT (data_referencia) DO UPDATE SET
            valor_vencido = EXCLUDED.valor_vencido,
            novos_vencidos = EXCLUDED.novos_vencidos,
            valor_corrente = EXCLUDED.valor_corrente,
            fornecedores_vencidos = EXCLUDED.fornecedores_vencidos,
            data_registro = timezone('America/Sao_Paulo', now())
    """),
        {
            'data': hoje,
            'vencido': total_vencido,
            'novos': novos,
            'corrente': corrente,
            'quantidade': quantidade,
        },
    )
    session.commit()


def _historico(session: Session) -> list[dict]:
    rows = (
        session
        .execute(
            text("""
        SELECT data_referencia, valor_vencido, novos_vencidos, valor_corrente, fornecedores_vencidos
          FROM api_prontocardio.contas_pagar_snapshots
         ORDER BY data_referencia DESC
         LIMIT 13
    """)
        )
        .mappings()
        .all()
    )
    return [
        {
            'data_referencia': row['data_referencia'].isoformat(),
            'valor_vencido': _serializar_decimal(
                _decimal(row['valor_vencido'])
            ),
            'novos_vencidos': _serializar_decimal(
                _decimal(row['novos_vencidos'])
            ),
            'valor_corrente': _serializar_decimal(
                _decimal(row['valor_corrente'])
            ),
            'fornecedores_vencidos': int(row['fornecedores_vencidos']),
        }
        for row in reversed(rows)
    ]


def _valor_vencido_inicio_acompanhamento(
    session: Session,
) -> Decimal | None:
    valor = session.execute(
        text("""
        SELECT valor_vencido
          FROM api_prontocardio.contas_pagar_snapshots
         ORDER BY data_referencia ASC
         LIMIT 1
    """)
    ).scalar_one_or_none()
    return _decimal(valor) if valor is not None else None


def _filtrar_prioridade(
    filtrados,
    somente_vencidos,
    nivel_criticidade,
    faixa_atraso,
    oracle,
    pagamentos_por_titulo,
    data_inicio,
    data_fim,
    classificacao=None,
    excluir_provisoes_oc=False,
):
    if somente_vencidos:
        filtrados = [
            item for item in filtrados if item['valor_total_vencido'] > 0
        ]
    if nivel_criticidade == 'pendente':
        filtrados = [
            item for item in filtrados if item['criticidade_pendente']
        ]
    elif nivel_criticidade != 'todos':
        filtrados = [
            item
            for item in filtrados
            if item['nivel_criticidade'] == int(nivel_criticidade)
        ]
    detalhes_filtrados = None
    if faixa_atraso != 'todos':
        titulos_faixa = _consultar_titulos_oracle(
            oracle,
            [item['codigo_fornecedor'] for item in filtrados],
            data_inicio=data_inicio,
            data_fim=data_fim,
            classificacao=classificacao,
            excluir_provisoes_oc=excluir_provisoes_oc,
        )
        detalhes_filtrados = {
            item['codigo_fornecedor']: [
                titulo
                for titulo in item['titulos']
                if titulo['saldo_a_pagar'] > 0
                and age_level(titulo['dias_vencidos']) == int(faixa_atraso)
            ]
            for item in _agrupar_fornecedores(
                titulos_faixa, pagamentos_por_titulo
            )
        }
        filtrados = [
            item
            for item in filtrados
            if detalhes_filtrados.get(item['codigo_fornecedor'])
        ]
    filtrados.sort(key=_chave_prioridade_fornecedor)
    return filtrados, detalhes_filtrados


def _enriquecer_fornecedores(itens, tratamentos):
    for item in itens:
        item.setdefault('valor_vencido_em_atraso', item['valor_total_vencido'])
        item.setdefault('valor_em_acordo', Decimal('0'))
        item.setdefault('titulos_em_acordo', 0)
        tratamento = tratamentos.get(item['codigo_fornecedor'], {})
        item.update({
            'critico': bool(tratamento.get('critico', False)),
            'pagamento_imediato': _decimal(
                tratamento.get('pagamento_imediato')
            ),
            'status': tratamento.get('status') or 'PENDENTE',
            'responsavel': tratamento.get('responsavel'),
            'proxima_acao': tratamento.get('proxima_acao'),
            'data_proxima_acao': tratamento.get('data_proxima_acao'),
            'condicao_negociada': tratamento.get('condicao_negociada'),
            'observacao': tratamento.get('observacao'),
            'usuario_atualizacao': tratamento.get('usuario_nome'),
            'data_atualizacao': tratamento.get('data_atualizacao'),
        })
        item.update(
            classification({
                **tratamento,
                'sem_cadastro': item.get('sem_cadastro', False),
            })
        )
        item['faixa_atraso'] = age_level(item['dias_atraso'])
        # O que está em acordo já foi negociado: só o atraso real entra.
        item['saldo_negociar'] = max(
            item['valor_vencido_em_atraso'] - item['pagamento_imediato'],
            Decimal('0'),
        )
        item['valor_vencido'] = item['valor_total_vencido']


def _selecionar_codigos(valor):
    codigos = {
        parte.strip() for parte in (valor or '').split(',') if parte.strip()
    }
    if any(
        not re.fullmatch(r'(?:[0-9]+|sem-cadastro-[A-Za-z0-9_-]+)', codigo)
        for codigo in codigos
    ):
        raise HTTPException(422, 'Selecao de fornecedores invalida.')
    return codigos


def _resolver_quadrante(nivel, faixa, quadrante):
    if quadrante is None:
        return nivel, faixa, True
    if not 1 <= quadrante <= TOTAL_QUADRANTES:
        raise HTTPException(422, 'Quadrante deve estar entre 1 e 25.')
    nivel_quadrante = str(5 - (quadrante - 1) // 5)
    faixa_quadrante = str(5 - (quadrante - 1) % 5)
    compativel = nivel in ('todos', nivel_quadrante) and faixa in (
        'todos',
        faixa_quadrante,
    )
    return nivel_quadrante, faixa_quadrante, compativel


def _filtrar_fornecedores(
    vencidos,
    q,
    criticidade,
    status,
    codigos_selecionados,
    quadrante_compativel,
    componente=None,
    vencidos_dia_anterior=False,
):
    termo = (q or '').strip().casefold()
    filtrados = vencidos if quadrante_compativel else []
    if componente or vencidos_dia_anterior:
        # Summary card / day-before toggle: only suppliers (and their
        # titles) that make up that amount.
        filtrados = [
            item
            for item in filtrados
            if _fornecedor_compoe(item, componente, vencidos_dia_anterior)
        ]
    if codigos_selecionados:
        filtrados = [
            item
            for item in filtrados
            if str(item['codigo_fornecedor']) in codigos_selecionados
        ]
    if termo:
        filtrados = [
            item
            for item in filtrados
            if termo in item['nome_fornecedor'].casefold()
            or termo in str(item['codigo_fornecedor'])
        ]
    if criticidade == 'criticos':
        filtrados = [item for item in filtrados if item['critico']]
    elif criticidade == 'nao_criticos':
        filtrados = [
            item
            for item in filtrados
            if not item['critico'] and not item['criticidade_pendente']
        ]
    if status and status.upper() in STATUS_VALIDOS:
        filtrados = [
            item for item in filtrados if item['status'] == status.upper()
        ]
    return filtrados


CAMPOS_CALCULADOS = (
    'valor_total',
    'valor_total_vencido',
    'valor_vencido_em_atraso',
    'valor_em_acordo',
    'titulos_em_acordo',
    'valor_total_honrado',
    'valor_corrente',
    'novos_vencidos_7d',
    'vencidos_dia_anterior',
    'total_dias_vencidos',
    'dias_atraso',
    'vencimento_mais_antigo',
    'titulos_vencidos',
    'titulos_correntes',
    'saldo_a_pagar',
    'valor_a_pagar_ate_hoje',
    *financeiro_v2.CAMPOS_FORNECEDOR,
    *financeiro_v2.CONTAGENS_FORNECEDOR,
)
RECORRENCIAS = (
    'todas',
    'recorrentes',
    'cenario_47',
    'fora',
    'mistos',
    'sem_vinculo',
)

SQL_EMPRESAS = text("""
SELECT cd_multi_empresa AS codigo, ds_multi_empresa AS nome
  FROM dbamv.multi_empresas
 ORDER BY cd_multi_empresa
""")


def recorrencia_habilitada() -> bool:
    """Atalho Recorrentes da Operação (CP_RECORRENTES_HABILITADO)."""
    return bool(Settings().CP_RECORRENTES_HABILITADO)


def _opcoes_empresa(oracle) -> list[dict]:
    try:
        linhas = cache_contas_pagar.linhas(
            ('empresas',), lambda: read_payables_rows(oracle, SQL_EMPRESAS, {})
        )
    except SQLAlchemyError:
        return []
    return [
        {'codigo': int(linha['codigo']), 'nome': linha['nome']}
        for linha in linhas
    ]


def _titulos_da_base(oracle, codigos, filtros: dict) -> list[dict]:
    """Todos os títulos da seleção (uma leitura, guardada por 2 minutos).

    Base dos filtros por título (empresa e recorrência): os totais dos
    fornecedores são recalculados só com os títulos que passam no filtro.
    """
    return cache_contas_pagar.linhas(
        chave_da_consulta('titulos-base', filtros),
        lambda: _consultar_titulos_oracle(oracle, codigos, **filtros),
    )


def _marcar_recorrencia(titulos, marcas) -> None:
    for titulo in titulos:
        titulo['recorrencia'] = recorrencia_svc.marca_do_titulo(
            marcas,
            titulo.get('cd_multi_empresa'),
            titulo.get('codigo_contas_pagar'),
            titulo['codigo_fornecedor'],
        )


def _resumo_recorrencia(titulos, selo) -> dict:
    """Subtotais do fornecedor: a mensalidade recorrente separada do acordo
    (que sai do subtotal de operação) e dos demais itens."""
    operacao = acordo = demais = Decimal('0')
    contagem = {'recorrentes': 0, 'fora': 0, 'sem_vinculo': 0}
    grupos = set()
    for titulo in titulos:
        marca = titulo['recorrencia']
        saldo = titulo['saldo_a_pagar']
        if marca['grupo'] and marca['vinculo']:
            grupos.add(marca['nome_grupo'] or marca['grupo'])
        if not marca['vinculo']:
            contagem['sem_vinculo'] += 1
            demais += saldo
        elif marca['recorrente']:
            contagem['recorrentes'] += 1
            if titulo.get('grupo_financeiro_v2') == 'acordos':
                acordo += saldo
            else:
                operacao += saldo
        else:
            contagem['fora'] += 1
            demais += saldo
    return {
        'selo': selo,
        'grupos': sorted(grupos),
        'titulos': contagem,
        'saldo_recorrente_operacao': operacao,
        'saldo_recorrente_acordo': acordo,
        'saldo_demais': demais,
    }


def _titulo_combina(titulo, termo: str) -> bool:
    """Busca do filtro de recorrência: fornecedor (nome ou código), grupo
    (código ou nome), título ou documento."""
    if not termo:
        return True
    marca = titulo.get('recorrencia') or {}
    if termo.isdigit() and int(termo) in {
        titulo['codigo_fornecedor'],
        titulo.get('codigo_contas_pagar'),
    }:
        return True
    return (
        termo in str(titulo.get('nome_fornecedor') or '').casefold()
        or termo
        == str(titulo.get('numero_documento') or '').strip().casefold()
        or termo == str(marca.get('grupo') or '').casefold()
        or termo in str(marca.get('nome_grupo') or '').casefold()
    )


def _selecionar_por_titulo(  # noqa: PLR0913, PLR0917
    oracle,
    fornecedores,
    pagamentos_por_titulo,
    marcas,
    recorrencia,
    empresa,
    filtros_titulos,
    busca=None,
    regra_tipo=None,
):
    """Empresa, recorrência e tipo valem por título: os totais dos fornecedores
    são recalculados só com os títulos em aberto que passam, antes de
    indicadores, paginação e exportação. O selo sai da base antes do
    filtro. Títulos pagos ficam fora (visão Em aberto); o histórico de
    lançamentos, pagos inclusive, está em /recorrentes/historico."""
    base = [
        titulo
        for titulo in _titulos_da_base(
            oracle,
            [
                item['codigo_fornecedor']
                for item in fornecedores
                if item['saldo_a_pagar'] > 0
            ],
            filtros_titulos,
        )
        if empresa is None or titulo.get('cd_multi_empresa') == empresa
    ]
    selos = {}
    if marcas is not None:
        _marcar_recorrencia(base, marcas)
        selos = recorrencia_svc.selos_por_fornecedor(
            base, 'cenario_47' if recorrencia == 'cenario_47' else 'recorrente'
        )
    regra = recorrencia_svc.FILTROS.get(recorrencia)
    selecionados = [
        titulo
        for titulo in base
        if (regra is None or regra(titulo['recorrencia']))
        and (
            recorrencia != 'mistos'
            or selos.get(titulo['codigo_fornecedor']) == 'Misto'
        )
        and _titulo_combina(titulo, (busca or '').strip().casefold())
        and (regra_tipo is None or regra_tipo(titulo))
    ]
    agregados = {
        item['codigo_fornecedor']: item
        for item in _agrupar_fornecedores(selecionados, pagamentos_por_titulo)
    }
    restantes = [
        item for item in fornecedores if item['codigo_fornecedor'] in agregados
    ]
    for fornecedor in restantes:
        fornecedor.update({
            campo: agregados[fornecedor['codigo_fornecedor']][campo]
            for campo in CAMPOS_CALCULADOS
        })
    return restantes, {
        'titulos': {
            codigo: item['titulos'] for codigo, item in agregados.items()
        },
        'parcelas': {titulo['codigo_parcela'] for titulo in selecionados},
        'selos': selos,
    }


TIPOS_TITULO = ('todos', 'acordo', 'recorrente')


def _regra_tipo(session, tipo):
    """Filtro Tipo da Operação, com a regra das Decisões de pagamento.

    Acordo: classificação ACORDO e vencimento já prorrogado no MV.
    Recorrente: título marcado na versão de recorrentes (a ativa ou, sem
    ativa, a última carregada), sem ser acordo. Não depende da flag
    CP_RECORRENTES_HABILITADO, como nas Decisões.
    """
    if tipo == 'todos':
        return None
    # Import local: contas_pagar_decisoes importa este módulo.
    from app_prontocardio.routers import (  # noqa: PLC0415
        contas_pagar_decisoes as decisoes,
    )

    marcas = decisoes.marcas_recorrentes.obter(session)

    def tipo_do_titulo(titulo):
        acordo = decisoes.eh_acordo({
            'classificacao': titulo.get('classificacao'),
            'data_alteracao_vencimento': titulo.get('data_prorrogacao_mv'),
        })
        if acordo:
            return 'acordo'
        marca = recorrencia_svc.marca_do_titulo(
            marcas,
            titulo.get('cd_multi_empresa'),
            titulo.get('codigo_contas_pagar'),
            titulo['codigo_fornecedor'],
        )
        return 'recorrente' if marca['recorrente'] else 'normal'

    return lambda titulo: tipo_do_titulo(titulo) == tipo


def _marcas_da_requisicao(session, recorrencia):
    """(recurso ligado, marcas da versão ativa ou None)."""
    habilitada = recorrencia_habilitada()
    if recorrencia != 'todas' and not habilitada:
        raise HTTPException(
            HTTPStatus.CONFLICT,
            'O filtro de recorrentes está desligado (CP_RECORRENTES_HABILITADO).',
        )
    marcas = recorrencia_svc.marcas.obter(session) if habilitada else None
    if recorrencia != 'todas' and marcas.versao is None:
        raise HTTPException(
            HTTPStatus.CONFLICT, 'Nenhuma versão de recorrentes está ativa.'
        )
    return habilitada, marcas


def _restringir_a_selecao(filtrados, detalhes, parcelas):
    """A faixa de atraso relê os títulos: vale só o que está na seleção."""
    detalhes = {
        codigo: [t for t in titulos if t['codigo_parcela'] in parcelas]
        for codigo, titulos in detalhes.items()
    }
    return [
        item for item in filtrados if detalhes.get(item['codigo_fornecedor'])
    ], detalhes


def _anotar_recorrencia(item, titulos_fornecedor, marcas, selecao) -> None:
    """Marca os títulos da página e resume o fornecedor (selo e subtotais).

    Com filtro, o selo vem da seleção (também na lista sem títulos); na
    visão Todas, dos títulos do fornecedor, quando lidos.
    """
    if marcas is None:
        return
    if titulos_fornecedor and (
        selecao is None or 'recorrencia' not in titulos_fornecedor[0]
    ):
        _marcar_recorrencia(titulos_fornecedor, marcas)
    if selecao is not None and selecao['selos']:
        selo = selecao['selos'].get(item['codigo_fornecedor'])
    elif titulos_fornecedor:
        selo = recorrencia_svc.selo([
            t['recorrencia'] for t in titulos_fornecedor
        ])
    else:
        return
    item['recorrencia'] = _resumo_recorrencia(titulos_fornecedor, selo)


@router.get('')
def listar_contas_pagar(  # noqa: PLR0912, PLR0915 - já estava no limite
    _: UsuarioAtual,
    session: SessionPostgres,
    oracle: SessionOracle,
    q: str | None = None,
    criticidade: Literal['todos', 'criticos', 'nao_criticos'] = 'todos',
    status: str | None = None,
    data_inicio: date | None = None,
    data_fim: date | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    exportar: bool = False,
    nivel_criticidade: Literal[
        'todos', 'pendente', '1', '2', '3', '4', '5'
    ] = 'todos',
    faixa_atraso: Literal['todos', '1', '2', '3', '4', '5'] = 'todos',
    somente_vencidos: bool = False,
    fornecedores_ids: Annotated[str | None, Query(max_length=50000)] = None,
    quadrante: Annotated[int | None, Query(ge=1, le=25)] = None,
    ordenar: Literal['prioridade', 'maior_valor_vencido'] = 'prioridade',
    incluir_opcoes: bool = False,
    incluir_titulos: bool = True,
    classificacao: Annotated[str | None, Query(max_length=2000)] = None,
    incluir_pagos: bool = False,
    componente: Literal[
        'a_pagar',
        'a_vencer',
        'vencida',
        'em_acordo',
        'novos_7d',
        'pagar_agora',
        'saldo_negociar',
        'vencidos_sem_acordo',
        'acordos',
        'acordos_vencidos',
        'acordos_a_vencer',
        'demais_a_vencer',
    ]
    | None = None,
    vencidos_dia_anterior: bool = False,
    excluir_provisoes_oc: bool = False,
    empresa: Annotated[int | None, Query(ge=1)] = None,
    painel_previsoes: Literal['resumo', 'lista'] | None = None,
    recorrencia: Literal[RECORRENCIAS] = 'todas',
    tipo: Literal[TIPOS_TITULO] = 'todos',
):
    classificacao = _normalizar_classificacoes(classificacao)
    habilitada, marcas = _marcas_da_requisicao(session, recorrencia)
    regra_tipo = _regra_tipo(session, tipo)
    filtro_por_titulo = (
        recorrencia != 'todas' or empresa is not None or regra_tipo is not None
    )
    # No filtro de recorrência a busca vale por título (grupo, número).
    busca_por_titulo = recorrencia != 'todas' and bool((q or '').strip())
    if data_inicio and data_fim and data_inicio > data_fim:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='A data inicial não pode ser posterior à data final.',
        )
    codigos_selecionados = _selecionar_codigos(fornecedores_ids)
    nivel_criticidade, faixa_atraso, quadrante_compativel = (
        _resolver_quadrante(nivel_criticidade, faixa_atraso, quadrante)
    )
    pagamentos_por_titulo = _pagamentos_manuais(session)
    # Se o MV falhar, a Operação mostra a última leitura boa com o horário
    # dela (dados_mv_em) em vez de ficar sem dados.
    provisoes = None
    if painel_previsoes:
        provisoes = _previsoes(
            oracle,
            pagamentos_por_titulo,
            _hoje_hospital(),
            empresa,
            data_inicio,
            data_fim,
            classificacao,
            fornecedores_ids,
            q,
            painel_previsoes == 'lista',
        )
        if painel_previsoes == 'lista':
            return {
                'provisoes': provisoes,
                'gerado_em': _hoje_hospital().isoformat(),
            }
    reserva_usada.set(None)
    fornecedores = _consultar_oracle(
        oracle,
        data_inicio=data_inicio,
        data_fim=data_fim,
        classificacao=classificacao,
        incluir_pagos=incluir_pagos,
        excluir_provisoes_oc=excluir_provisoes_oc,
        usar_reserva=True,
    )
    opcoes = []
    if incluir_opcoes:
        base_opcoes = (
            _consultar_oracle(
                oracle,
                incluir_pagos=incluir_pagos,
                excluir_provisoes_oc=excluir_provisoes_oc,
                usar_reserva=True,
            )
            if data_inicio or data_fim or classificacao
            else fornecedores
        )
        opcoes = sorted(
            [
                {
                    'codigo': str(item['codigo_fornecedor']),
                    'nome': item['nome_fornecedor'],
                    'sem_cadastro': item.get('sem_cadastro', False),
                }
                for item in base_opcoes
            ],
            key=lambda item: (item['nome'].casefold(), item['codigo']),
        )
    codigos_com_pagamento_manual = sorted({
        int(pagamento['codigo_fornecedor'])
        for pagamentos in pagamentos_por_titulo.values()
        for pagamento in pagamentos
    })
    if codigos_com_pagamento_manual:
        titulos_manuais = _consultar_titulos_oracle(
            oracle,
            codigos_com_pagamento_manual,
            data_inicio=data_inicio,
            data_fim=data_fim,
            classificacao=classificacao,
            excluir_provisoes_oc=excluir_provisoes_oc,
            usar_reserva=True,
        )
        fornecedores_manuais = {
            item['codigo_fornecedor']: item
            for item in _agrupar_fornecedores(
                titulos_manuais, pagamentos_por_titulo
            )
        }
        for fornecedor in fornecedores:
            calculado = fornecedores_manuais.get(
                fornecedor['codigo_fornecedor']
            )
            if calculado:
                fornecedor.update({
                    campo: calculado[campo] for campo in CAMPOS_CALCULADOS
                })
    selecao = None
    if filtro_por_titulo:
        fornecedores, selecao = _selecionar_por_titulo(
            oracle,
            fornecedores,
            pagamentos_por_titulo,
            marcas,
            recorrencia,
            empresa,
            {
                'data_inicio': data_inicio,
                'data_fim': data_fim,
                'classificacao': classificacao,
                # Visão Em aberto: com pagos, a leitura completa passava de
                # 16 s (limite de 20 s por chamada ao MV).
                'incluir_pagos': False,
                'excluir_provisoes_oc': excluir_provisoes_oc,
            },
            q if busca_por_titulo else None,
            regra_tipo,
        )
    tratamentos = _tratamentos(session)

    _enriquecer_fornecedores(fornecedores, tratamentos)

    vencidos = [item for item in fornecedores if item['saldo_a_pagar'] > 0]
    # The daily snapshot only records the whole base, read from MV now.
    if (
        not exportar
        and reserva_usada.get() is None
        and not data_inicio
        and not data_fim
        and not classificacao
        and not filtro_por_titulo
    ):
        _registrar_snapshot(session, fornecedores)
    resumo = {
        'valor_a_pagar_ate_hoje': sum(
            (
                item.get('valor_a_pagar_ate_hoje', Decimal('0'))
                for item in fornecedores
            ),
            Decimal('0'),
        ),
        # Dívida vencida = em atraso + em acordo.
        'valor_vencido_atual': sum(
            (item['valor_vencido'] for item in vencidos), Decimal('0')
        ),
        'valor_vencido_em_atraso': sum(
            (item['valor_vencido_em_atraso'] for item in vencidos),
            Decimal('0'),
        ),
        'valor_em_acordo': sum(
            (item['valor_em_acordo'] for item in vencidos), Decimal('0')
        ),
        'fornecedores_em_acordo': sum(
            1 for item in vencidos if item['valor_em_acordo'] > 0
        ),
        'valor_corrente': sum(
            (item['valor_corrente'] for item in fornecedores), Decimal('0')
        ),
        'novos_vencidos_7d': sum(
            (item['novos_vencidos_7d'] for item in vencidos), Decimal('0')
        ),
        'vencidos_dia_anterior': sum(
            (
                item.get('vencidos_dia_anterior', Decimal('0'))
                for item in vencidos
            ),
            Decimal('0'),
        ),
        'pagamento_imediato': sum(
            (item['pagamento_imediato'] for item in vencidos), Decimal('0')
        ),
        'saldo_negociar': sum(
            (item['saldo_negociar'] for item in vencidos), Decimal('0')
        ),
        'fornecedores_vencidos': len(vencidos),
        'fornecedores_criticos': sum(
            1 for item in vencidos if item['critico']
        ),
    }
    historico = _historico(session)
    valor_vencido_inicial = _valor_vencido_inicio_acompanhamento(session)
    resumo['valor_vencido_inicial'] = (
        valor_vencido_inicial
        if valor_vencido_inicial is not None
        else resumo['valor_vencido_em_atraso']
    )
    # Mesma base do histórico (atraso real), para a variação ser comparável.
    resumo['variacao_desde_inicio'] = (
        resumo['valor_vencido_em_atraso'] - resumo['valor_vencido_inicial']
    )

    filtrados = _filtrar_fornecedores(
        # With incluir_pagos, suppliers whose titles are all paid are listed
        # too (after the open ones); the summary above stays on open titles.
        fornecedores if incluir_pagos else vencidos,
        None if busca_por_titulo else q,
        criticidade,
        status,
        codigos_selecionados,
        quadrante_compativel,
        componente=componente,
        vencidos_dia_anterior=vencidos_dia_anterior,
    )
    filtrados, detalhes_filtrados = _filtrar_prioridade(
        filtrados,
        somente_vencidos,
        nivel_criticidade,
        faixa_atraso,
        oracle,
        pagamentos_por_titulo,
        data_inicio,
        data_fim,
        classificacao,
        excluir_provisoes_oc,
    )
    if selecao is not None and detalhes_filtrados is not None:
        filtrados, detalhes_filtrados = _restringir_a_selecao(
            filtrados, detalhes_filtrados, selecao['parcelas']
        )
    if ordenar == 'maior_valor_vencido':
        filtrados.sort(
            key=lambda item: (
                -item['valor_total_vencido'],
                _chave_prioridade_fornecedor(item),
                str(item['codigo_fornecedor']),
            )
        )
    total = len(filtrados)
    inicio = (page - 1) * page_size
    pagina = filtrados if exportar else filtrados[inicio : inicio + page_size]
    codigos_pagina = [item['codigo_fornecedor'] for item in pagina]
    if not incluir_titulos and not exportar:
        detalhes_pagina = {}
    elif detalhes_filtrados is not None:
        detalhes_pagina = detalhes_filtrados
    elif selecao is not None:
        detalhes_pagina = selecao['titulos']
    else:
        titulos_pagina = _consultar_titulos_oracle(
            oracle,
            codigos_pagina,
            data_inicio=data_inicio,
            data_fim=data_fim,
            classificacao=classificacao,
            # Lists paid titles beside the open ones; supplier totals and
            # the priority filters above stay on open titles only.
            incluir_pagos=incluir_pagos,
            excluir_provisoes_oc=excluir_provisoes_oc,
        )
        detalhes_pagina = {
            item['codigo_fornecedor']: item['titulos']
            for item in _agrupar_fornecedores(
                titulos_pagina, pagamentos_por_titulo
            )
        }
    for item in pagina:
        titulos_fornecedor = detalhes_pagina.get(item['codigo_fornecedor'], [])
        _anotar_recorrencia(item, titulos_fornecedor, marcas, selecao)
        item['titulos'] = _titulos_do_componente(
            titulos_fornecedor,
            componente,
            vencidos_dia_anterior,
        )
        item['classificacoes'] = sorted({
            titulo.get('classificacao') or 'Sem classificação'
            for titulo in item['titulos']
        })

    def serializar(item):
        titulos_serializados = []
        for titulo in item['titulos']:
            pagamentos = [
                {
                    **pagamento,
                    'data_pagamento': pagamento['data_pagamento'].isoformat(),
                    'valor_pago': _serializar_decimal(pagamento['valor_pago']),
                    'data_criacao': pagamento['data_criacao'].isoformat(),
                    'data_atualizacao': pagamento[
                        'data_atualizacao'
                    ].isoformat(),
                }
                for pagamento in titulo['pagamentos']
            ]
            titulos_serializados.append({
                **titulo,
                'data_vencimento': titulo['data_vencimento'].isoformat()
                if titulo['data_vencimento']
                else None,
                'data_lancamento': titulo['data_lancamento'].isoformat()
                if titulo['data_lancamento']
                else None,
                'data_emissao': titulo['data_emissao'].isoformat()
                if titulo['data_emissao']
                else None,
                'data_pagamento_mv': titulo['data_pagamento_mv'].isoformat()
                if titulo.get('data_pagamento_mv')
                else None,
                'data_vencimento_original': titulo[
                    'data_vencimento_original'
                ].isoformat()
                if titulo.get('data_vencimento_original')
                else None,
                'data_acordo': titulo['data_acordo'].isoformat()
                if titulo.get('data_acordo')
                else None,
                **{
                    campo: titulo[campo].isoformat()
                    if titulo.get(campo)
                    else None
                    for campo in (
                        'data_vencimento_anterior',
                        'data_alteracao_vencimento',
                    )
                },
                'valor_desconto': _serializar_decimal(titulo['valor_desconto'])
                if titulo.get('valor_desconto') is not None
                else None,
                'valor_acrescimo': _serializar_decimal(
                    titulo['valor_acrescimo']
                )
                if titulo.get('valor_acrescimo') is not None
                else None,
                'valor_total': _serializar_decimal(titulo['valor_total']),
                'valor_nota_fiscal': _serializar_decimal(
                    titulo['valor_nota_fiscal']
                )
                if titulo.get('valor_nota_fiscal') is not None
                else None,
                'valor_honrado_oracle': _serializar_decimal(
                    titulo['valor_honrado_oracle']
                ),
                'valor_honrado_manual': _serializar_decimal(
                    titulo['valor_honrado_manual']
                ),
                'valor_total_honrado': _serializar_decimal(
                    titulo['valor_total_honrado']
                ),
                'saldo_a_pagar': _serializar_decimal(titulo['saldo_a_pagar']),
                'pagamentos': pagamentos,
            })
        resumo_recorrencia = item.get('recorrencia')
        return {
            **item,
            **(
                {
                    'recorrencia': {
                        **resumo_recorrencia,
                        **{
                            campo: _serializar_decimal(
                                resumo_recorrencia[campo]
                            )
                            for campo in (
                                'saldo_recorrente_operacao',
                                'saldo_recorrente_acordo',
                                'saldo_demais',
                            )
                        },
                    }
                }
                if resumo_recorrencia
                else {}
            ),
            'valor_total': _serializar_decimal(item['valor_total']),
            'valor_total_vencido': _serializar_decimal(
                item['valor_total_vencido']
            ),
            'valor_vencido_em_atraso': _serializar_decimal(
                item['valor_vencido_em_atraso']
            ),
            'valor_em_acordo': _serializar_decimal(item['valor_em_acordo']),
            'valor_total_honrado': _serializar_decimal(
                item['valor_total_honrado']
            ),
            'saldo_a_pagar': _serializar_decimal(item['saldo_a_pagar']),
            'valor_vencido': _serializar_decimal(item['valor_vencido']),
            'valor_corrente': _serializar_decimal(item['valor_corrente']),
            'novos_vencidos_7d': _serializar_decimal(
                item['novos_vencidos_7d']
            ),
            'vencidos_dia_anterior': _serializar_decimal(
                item.get('vencidos_dia_anterior', Decimal('0'))
            ),
            'pagamento_imediato': _serializar_decimal(
                item['pagamento_imediato']
            ),
            'saldo_negociar': _serializar_decimal(item['saldo_negociar']),
            **{
                campo: _serializar_decimal(item.get(campo) or Decimal('0'))
                for campo in financeiro_v2.CAMPOS_FORNECEDOR
            },
            'titulos': titulos_serializados,
        }

    return {
        'fornecedores': [serializar(item) for item in pagina],
        **(
            {
                'opcoes_fornecedores': opcoes,
                'opcoes_classificacao': _opcoes_classificacao(oracle),
                'opcoes_empresa': _opcoes_empresa(oracle),
            }
            if incluir_opcoes
            else {}
        ),
        'total': total,
        'page': 1 if exportar else page,
        'total_pages': 1 if exportar else max(ceil(total / page_size), 1),
        'resumo': {
            key: _serializar_decimal(value)
            if isinstance(value, Decimal)
            else value
            for key, value in resumo.items()
        },
        'historico': historico,
        # Vencidos sem acordos / Acordos: mesma base do resumo acima.
        'provisoes': provisoes,
        'financeiro_v2': financeiro_v2.resumo(vencidos, _hoje_hospital()),
        'gerado_em': _hoje_hospital().isoformat(),
        # Preenchido só quando o MV falhou e a listagem veio da última
        # leitura boa: horário dessa leitura (fuso do hospital).
        'dados_mv_em': _horario_da_reserva(),
        'recorrencia': {
            'habilitada': habilitada,
            'versao': marcas.versao if marcas is not None else None,
            'filtro': recorrencia,
            'empresa': empresa,
        },
    }


@router.put('/fornecedores/{codigo_fornecedor}')
def salvar_tratamento(
    codigo_fornecedor: int,
    payload: TratamentoInput,
    usuario: UsuarioAtual,
    session: SessionPostgres,
):
    session.execute(
        text("""
        INSERT INTO api_prontocardio.contas_pagar_tratamentos
            (codigo_fornecedor, critico, pagamento_imediato, status, responsavel,
             proxima_acao, data_proxima_acao, condicao_negociada, observacao, usuario_id)
        VALUES (:codigo, :critico, :pagamento, :status, :responsavel,
                :proxima_acao, :data_proxima_acao, :condicao, :observacao, :usuario)
        ON CONFLICT (codigo_fornecedor) DO UPDATE SET
            critico = CASE WHEN contas_pagar_tratamentos.nivel_criticidade IS NOT NULL
                THEN contas_pagar_tratamentos.nivel_criticidade > 1 ELSE EXCLUDED.critico END,
            pagamento_imediato = EXCLUDED.pagamento_imediato,
            status = EXCLUDED.status,
            responsavel = EXCLUDED.responsavel,
            proxima_acao = EXCLUDED.proxima_acao,
            data_proxima_acao = EXCLUDED.data_proxima_acao,
            condicao_negociada = EXCLUDED.condicao_negociada,
            observacao = EXCLUDED.observacao,
            usuario_id = EXCLUDED.usuario_id,
            data_atualizacao = timezone('America/Sao_Paulo', now())
    """),
        {
            'codigo': codigo_fornecedor,
            'critico': payload.critico,
            'pagamento': payload.pagamento_imediato,
            'status': payload.status,
            'responsavel': payload.responsavel,
            'proxima_acao': payload.proxima_acao,
            'data_proxima_acao': payload.data_proxima_acao,
            'condicao': payload.condicao_negociada,
            'observacao': payload.observacao,
            'usuario': usuario.id,
        },
    )
    session.commit()
    return {'detail': 'Tratamento salvo com sucesso.'}


@router.delete(
    '/fornecedores/{codigo_fornecedor}', status_code=HTTPStatus.NO_CONTENT
)
def excluir_tratamento(
    codigo_fornecedor: int,
    _: UsuarioAtual,
    session: SessionPostgres,
):
    session.execute(
        text("""
        DELETE FROM api_prontocardio.contas_pagar_tratamentos
         WHERE codigo_fornecedor = :codigo
    """),
        {'codigo': codigo_fornecedor},
    )
    session.commit()
    return Response(status_code=HTTPStatus.NO_CONTENT)


def _validar_identificador_sem_cadastro(identificador):
    if len(identificador) > MAX_IDENTIFICADOR_SEM_CADASTRO or not re.fullmatch(
        r'sem-cadastro-[A-Za-z0-9_-]+', identificador
    ):
        raise HTTPException(422, 'Identificador sem cadastro inválido.')
    try:
        referencia = urlsafe_b64decode(
            identificador.removeprefix(SEM_CADASTRO_PREFIX) + '==='
        ).decode('utf-8')
    except (Base64Error, UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(
            422, 'Identificador sem cadastro inválido.'
        ) from exc
    if not referencia.startswith(('nome:', 'conta:', 'parcela:')) or (
        _identidade_fornecedor({
            'codigo_fornecedor': None,
            'referencia_sem_cadastro': referencia,
        })
        != identificador
    ):
        raise HTTPException(422, 'Identificador sem cadastro inválido.')


@router.patch('/sem-cadastro/{identificador}/criticidade')
def classificar_sem_cadastro(
    identificador: str,
    payload: CriticidadeFornecedorInput,
    usuario: UsuarioAtual,
    session: SessionPostgres,
    oracle: SessionOracle,
):
    _validar_identificador_sem_cadastro(identificador)
    if payload.nivel_criticidade is None:
        raise HTTPException(
            422, 'Informe o nível de criticidade e a justificativa.'
        )
    fornecedor = next(
        (
            item
            for item in _consultar_oracle(oracle)
            if item['codigo_fornecedor'] == identificador
            and item.get('sem_cadastro')
        ),
        None,
    )
    if fornecedor is None:
        raise HTTPException(
            404,
            'Registro sem cadastro não encontrado na consulta atual do MV.',
        )
    # Each change appends an audit event; the latest id is the active classification.
    session.execute(
        text("""
        INSERT INTO api_prontocardio.contas_pagar_classificacoes_sem_cadastro
            (identificador, nome_fornecedor, nivel_criticidade, justificativa, usuario_id)
        VALUES (:identificador, :nome, :nivel, :justificativa, :usuario)
    """),
        {
            'identificador': identificador,
            'nome': fornecedor['nome_fornecedor'],
            'nivel': payload.nivel_criticidade,
            'justificativa': payload.justificativa,
            'usuario': usuario.id,
        },
    )
    session.commit()
    return {'detail': 'Classificação atualizada com sucesso.'}


@router.patch('/fornecedores/{codigo_fornecedor}/criticidade')
def atualizar_criticidade_fornecedor(
    codigo_fornecedor: int,
    payload: CriticidadeFornecedorInput,
    usuario: UsuarioAtual,
    session: SessionPostgres,
):
    if payload.nivel_criticidade is None:
        session.execute(
            text("""
            INSERT INTO api_prontocardio.contas_pagar_tratamentos
                (codigo_fornecedor, critico, usuario_id)
            VALUES (:codigo, :critico, :usuario_id)
            ON CONFLICT (codigo_fornecedor) DO UPDATE SET
                critico = EXCLUDED.critico,
                nivel_criticidade = CASE WHEN NOT EXCLUDED.critico THEN 1
                    WHEN contas_pagar_tratamentos.nivel_criticidade > 1
                    THEN contas_pagar_tratamentos.nivel_criticidade ELSE NULL END,
                justificativa_criticidade = CASE
                    WHEN contas_pagar_tratamentos.critico = EXCLUDED.critico
                    THEN contas_pagar_tratamentos.justificativa_criticidade ELSE NULL END,
                usuario_criticidade_id = :usuario_id,
                data_classificacao = timezone('America/Sao_Paulo', now()),
                usuario_id = EXCLUDED.usuario_id,
                data_atualizacao = timezone('America/Sao_Paulo', now())
        """),
            {
                'codigo': codigo_fornecedor,
                'critico': payload.critico,
                'usuario_id': usuario.id,
            },
        )
        session.commit()
        return {
            'detail': 'Fornecedor marcado como crítico.'
            if payload.critico
            else 'Criticidade removida do fornecedor.'
        }
    session.execute(
        text("""
        INSERT INTO api_prontocardio.contas_pagar_tratamentos
            (codigo_fornecedor, critico, usuario_id, nivel_criticidade,
             justificativa_criticidade, usuario_criticidade_id, data_classificacao)
        VALUES (:codigo, :critico, :usuario_id, :nivel, :justificativa, :usuario_id,
                timezone('America/Sao_Paulo', now()))
        ON CONFLICT (codigo_fornecedor) DO UPDATE SET
            critico = EXCLUDED.critico,
            nivel_criticidade = EXCLUDED.nivel_criticidade,
            justificativa_criticidade = EXCLUDED.justificativa_criticidade,
            usuario_criticidade_id = EXCLUDED.usuario_criticidade_id,
            data_classificacao = EXCLUDED.data_classificacao,
            usuario_id = EXCLUDED.usuario_id,
            data_atualizacao = timezone('America/Sao_Paulo', now())
    """),
        {
            'codigo': codigo_fornecedor,
            'critico': payload.critico,
            'usuario_id': usuario.id,
            'nivel': payload.nivel_criticidade,
            'justificativa': payload.justificativa,
        },
    )
    session.commit()
    return {'detail': 'Classificação atualizada com sucesso.'}


def _validar_fornecedor_titulo(
    oracle_session: Session, fornecedor: int, parcela: int
):
    # Historical payment edits must remain valid, regardless of settlement.
    try:
        existe = oracle_session.execute(
            text("""
            SELECT 1 FROM dbamv.HPC_V_CONTAS_A_PAGAR
             WHERE codigo_do_fornecedor = :fornecedor
               AND codigo_parcela_pk = :parcela AND ROWNUM = 1
        """),
            {'fornecedor': fornecedor, 'parcela': parcela},
        ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        raise HTTPException(
            503, 'Não foi possível validar o título no MV. Tente novamente.'
        ) from exc
    if existe is None:
        raise HTTPException(404, 'Título não encontrado para este fornecedor.')


@router.post(
    '/fornecedores/{codigo_fornecedor}/titulos/{codigo_parcela}/pagamentos',
    status_code=HTTPStatus.CREATED,
)
def registrar_pagamento_titulo(
    codigo_fornecedor: int,
    codigo_parcela: int,
    payload: PagamentoTituloInput,
    usuario: UsuarioAtual,
    session: SessionPostgres,
    oracle_session: SessionOracle,
):
    _validar_fornecedor_titulo(
        oracle_session, codigo_fornecedor, codigo_parcela
    )
    pagamento_id = session.execute(
        text("""
        INSERT INTO api_prontocardio.contas_pagar_pagamentos
            (codigo_fornecedor, codigo_parcela, data_pagamento, valor_pago,
             banco, agencia, numero_conta, observacao, usuario_id)
        VALUES (:fornecedor, :parcela, :data_pagamento, :valor_pago,
                :banco, :agencia, :numero_conta, :observacao, :usuario_id)
        RETURNING id
    """),
        {
            'fornecedor': codigo_fornecedor,
            'parcela': codigo_parcela,
            'data_pagamento': payload.data_pagamento,
            'valor_pago': payload.valor_pago,
            'banco': payload.banco,
            'agencia': payload.agencia,
            'numero_conta': payload.numero_conta,
            'observacao': payload.observacao,
            'usuario_id': usuario.id,
        },
    ).scalar_one()
    session.commit()
    return {
        'id': pagamento_id,
        'detail': 'Pagamento informado com sucesso.',
    }


@router.put(
    '/fornecedores/{codigo_fornecedor}/titulos/{codigo_parcela}'
    '/pagamentos/{pagamento_id}'
)
def atualizar_pagamento_titulo(
    codigo_fornecedor: int,
    codigo_parcela: int,
    pagamento_id: int,
    payload: PagamentoTituloInput,
    usuario: UsuarioAtual,
    session: SessionPostgres,
    oracle_session: SessionOracle,
):
    _validar_fornecedor_titulo(
        oracle_session, codigo_fornecedor, codigo_parcela
    )
    atualizado = session.execute(
        text("""
        UPDATE api_prontocardio.contas_pagar_pagamentos
           SET data_pagamento = :data_pagamento,
               valor_pago = :valor_pago,
               banco = :banco,
               agencia = :agencia,
               numero_conta = :numero_conta,
               observacao = :observacao,
               usuario_id = :usuario_id,
               data_atualizacao = timezone('America/Sao_Paulo', now())
         WHERE id = :pagamento_id
           AND codigo_fornecedor = :fornecedor
           AND codigo_parcela = :parcela
     RETURNING id
    """),
        {
            'pagamento_id': pagamento_id,
            'fornecedor': codigo_fornecedor,
            'parcela': codigo_parcela,
            'data_pagamento': payload.data_pagamento,
            'valor_pago': payload.valor_pago,
            'banco': payload.banco,
            'agencia': payload.agencia,
            'numero_conta': payload.numero_conta,
            'observacao': payload.observacao,
            'usuario_id': usuario.id,
        },
    ).scalar_one_or_none()
    if atualizado is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Pagamento não encontrado para este título.',
        )
    session.commit()
    return {'detail': 'Pagamento atualizado com sucesso.'}


@router.delete(
    '/fornecedores/{codigo_fornecedor}/titulos/{codigo_parcela}'
    '/pagamentos/{pagamento_id}',
    status_code=HTTPStatus.NO_CONTENT,
)
def excluir_pagamento_titulo(
    codigo_fornecedor: int,
    codigo_parcela: int,
    pagamento_id: int,
    _: UsuarioAtual,
    session: SessionPostgres,
):
    excluido = session.execute(
        text("""
        DELETE FROM api_prontocardio.contas_pagar_pagamentos
         WHERE id = :pagamento_id
           AND codigo_fornecedor = :fornecedor
           AND codigo_parcela = :parcela
     RETURNING id
    """),
        {
            'pagamento_id': pagamento_id,
            'fornecedor': codigo_fornecedor,
            'parcela': codigo_parcela,
        },
    ).scalar_one_or_none()
    if excluido is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Pagamento não encontrado para este título.',
        )
    session.commit()
    return Response(status_code=HTTPStatus.NO_CONTENT)


class OrcamentoInput(BaseModel):
    valor: Decimal = Field(ge=0, max_digits=15, decimal_places=2)


@router.put('/orcamento/{competencia}')
def salvar_orcamento(
    competencia: date,
    payload: OrcamentoInput,
    usuario: UsuarioAtual,
    session: SessionPostgres,
):
    if competencia.day != 1:
        raise HTTPException(422, 'Informe o primeiro dia da competência.')
    session.execute(
        text("""
        INSERT INTO api_prontocardio.contas_pagar_orcamentos (competencia, valor, usuario_id)
        VALUES (:competencia, :valor, :usuario)
        ON CONFLICT (competencia) DO UPDATE SET valor = EXCLUDED.valor,
            usuario_id = EXCLUDED.usuario_id,
            data_atualizacao = timezone('America/Sao_Paulo', now())
    """),
        {
            'competencia': competencia,
            'valor': payload.valor,
            'usuario': usuario.id,
        },
    )
    session.commit()
    return {
        'detail': 'Orçamento mensal salvo. Nenhum pagamento foi executado.'
    }


@router.get('/matriz')
def consultar_matriz(
    _: UsuarioAtual,
    session: SessionPostgres,
    oracle: SessionOracle,
    competencia: date | None = None,
    q: str | None = None,
    status: str | None = None,
    data_inicio: date | None = None,
    data_fim: date | None = None,
    criticidade: Literal['todos', 'criticos', 'nao_criticos'] = 'todos',
    nivel_criticidade: Literal[
        'todos', 'pendente', '1', '2', '3', '4', '5'
    ] = 'todos',
    faixa_atraso: Literal['todos', '1', '2', '3', '4', '5'] = 'todos',
    fornecedores_ids: Annotated[str | None, Query(max_length=50000)] = None,
    quadrante: Annotated[int | None, Query(ge=1, le=25)] = None,
    classificacao: Annotated[str | None, Query(max_length=2000)] = None,
):
    classificacao = _normalizar_classificacoes(classificacao)
    competencia = (competencia or _hoje_hospital()).replace(day=1)
    if data_inicio and data_fim and data_inicio > data_fim:
        raise HTTPException(
            422, 'A data inicial não pode ser posterior à data final.'
        )
    codigos_selecionados = _selecionar_codigos(fornecedores_ids)
    nivel_criticidade, faixa_atraso, quadrante_compativel = (
        _resolver_quadrante(nivel_criticidade, faixa_atraso, quadrante)
    )
    tratamentos = _tratamentos(session)
    fornecedores = _consultar_oracle(
        oracle,
        data_inicio=data_inicio,
        data_fim=data_fim,
        classificacao=classificacao,
    )
    termo = (q or '').strip().casefold()
    selecionados = []
    for item in fornecedores:
        if not quadrante_compativel:
            continue
        if (
            codigos_selecionados
            and str(item['codigo_fornecedor']) not in codigos_selecionados
        ):
            continue
        tratamento = tratamentos.get(item['codigo_fornecedor'], {})
        if (
            termo
            and termo not in item['nome_fornecedor'].casefold()
            and termo not in str(item['codigo_fornecedor'])
        ):
            continue
        if status and tratamento.get('status', 'PENDENTE') != status.upper():
            continue
        if criticidade == 'criticos' and not tratamento.get('critico', False):
            continue
        if criticidade == 'nao_criticos' and (
            tratamento.get('critico', False)
            or (
                item.get('sem_cadastro')
                and tratamento.get('nivel_criticidade') is None
            )
        ):
            continue
        selecionados.append(item['codigo_fornecedor'])
    titulos = _consultar_titulos_oracle(
        oracle,
        selecionados,
        data_inicio=data_inicio,
        data_fim=data_fim,
        classificacao=classificacao,
    )
    grupos = _agrupar_fornecedores(titulos, _pagamentos_manuais(session))
    for item in grupos:
        item.update(
            classification({
                **tratamentos.get(item['codigo_fornecedor'], {}),
                'sem_cadastro': item.get('sem_cadastro', False),
            })
        )
    if nivel_criticidade != 'todos':
        grupos = [
            item
            for item in grupos
            if (
                item['nivel_criticidade'] is None
                if nivel_criticidade == 'pendente'
                else item['nivel_criticidade'] == int(nivel_criticidade)
            )
        ]
    if faixa_atraso != 'todos':
        for item in grupos:
            item['titulos'] = [
                titulo
                for titulo in item['titulos']
                if age_level(titulo['dias_vencidos']) == int(faixa_atraso)
            ]
    orcamento = (
        session
        .execute(
            text("""
        SELECT o.valor, o.data_atualizacao, u.nome AS usuario_nome
          FROM api_prontocardio.contas_pagar_orcamentos o
          LEFT JOIN api_prontocardio.usuarios_api u ON u.id = o.usuario_id
         WHERE o.competencia = :competencia
    """),
            {'competencia': competencia},
        )
        .mappings()
        .all()
    )
    registro = dict(orcamento[0]) if orcamento else {}
    matriz = build_matrix(grupos, registro.get('valor', Decimal('0')))
    return jsonable_encoder(
        {
            **matriz,
            'competencia': competencia,
            'orcamento_cadastrado': bool(orcamento),
            'atualizado_por': registro.get('usuario_nome'),
            'data_atualizacao': registro.get('data_atualizacao'),
            'gerado_em': _hoje_hospital(),
        },
        custom_encoder={Decimal: _serializar_decimal},
    )
