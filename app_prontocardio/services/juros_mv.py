# ruff: noqa: E501 - SQL do pacote do analista
"""Juros registrados nas baixas do MV (Contas a Pagar · Juros pagos).

Só leitura. Uma linha por baixa (PAGCON_PAG) com juros identificados pelo
acréscimo da baixa (códigos 1 e 7 em PAG_DESC_ACRES) ou, sem acréscimo, pelo
rateio de juros (itens 19, 37 e 175 de RAT_PAGCON_PAG) quando o texto do
título ou da baixa cita juros e não cita multa. Baixas que só citam juros no
texto voltam com valor zero, para revisão: nunca contam no indicador.

O juro já compõe o valor pago: não somar ao contas a pagar em aberto nem
deduzir de novo do caixa. A confirmação bancária é separada (extratos).
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import text

ZERO = Decimal('0')
CENTAVOS = Decimal('0.01')

# Consulta do pacote do analista (18/12/2026), sem alterações de regra.
# A exceção da baixa 95082 é da auditoria e fica restrita ao caso.
_REGEX_JUROS = (
    "'JURO|JUR0|(^|[^[:alnum:]_])JRS([^[:alnum:]_]|$)|(^|[^[:alnum:]_])JUR[.]'"
)
_CAMPOS_TEXTO = (
    'c.ds_observacao',
    'c.ds_con_pag',
    'p.ds_pagcon_pag',
    'p.ds_nominal',
    'cl.ds_class_conta_fnfi',
)


def _cita_juros() -> str:
    """Texto cita juros em algum campo. O INSTR descarta antes do
    REGEXP_LIKE os textos sem JUR/JRS (todo padrão contém um dos dois), o
    que reduz o custo sem mudar o resultado."""
    return '\n            OR '.join(
        f"""CASE WHEN INSTR(UPPER({campo}), 'JUR') > 0
                   OR INSTR(UPPER({campo}), 'JRS') > 0
              THEN CASE WHEN REGEXP_LIKE({campo}, {_REGEX_JUROS}, 'i')
                        THEN 1 END END = 1"""
        for campo in _CAMPOS_TEXTO
    )


def _cita_multa() -> str:
    # Igual a REGEXP_LIKE(campo, 'MULTA', 'i').
    return '\n            OR '.join(
        f"INSTR(UPPER({campo}), 'MULTA') > 0" for campo in _CAMPOS_TEXTO
    )


SQL_JUROS = text(f"""
WITH base AS (
 SELECT p.cd_pagcon_pag, p.cd_itcon_pag, i.cd_con_pag, i.nr_parcela,
        c.cd_multi_empresa, c.cd_fornecedor, c.nr_documento,
        NVL(f.nm_fornecedor, c.ds_fornecedor) fornecedor,
        p.dt_pagamento, i.dt_vencimento, p.cd_con_cor, p.vl_pago, p.vl_acrescimo,
        CASE WHEN {_cita_juros()}
             THEN 1 ELSE 0 END mencao,
        CASE WHEN {_cita_multa()}
             THEN 1 ELSE 0 END multa,
        -- Exceção da auditoria de 18/12/2026. Não generalizar JR.
        CASE WHEN p.cd_pagcon_pag = 95082 AND c.cd_multi_empresa = 1
              AND i.cd_con_pag = 104173 AND i.cd_itcon_pag = 216000
              AND TRUNC(p.dt_pagamento) = DATE '2026-09-10'
              AND TRIM(UPPER(c.ds_observacao)) = 'JR NF 291854/296799'
             THEN 1 ELSE 0 END excecao
 FROM dbamv.pagcon_pag p
 JOIN dbamv.itcon_pag i ON i.cd_itcon_pag = p.cd_itcon_pag
 JOIN dbamv.con_pag c ON c.cd_con_pag = i.cd_con_pag
 LEFT JOIN dbamv.fornecedor f ON f.cd_fornecedor = c.cd_fornecedor
 LEFT JOIN dbamv.classificacao_conta_fnfi cl
        ON cl.cd_class_conta_fnfi = c.cd_class_conta_fnfi
 WHERE p.dt_pagamento >= TO_DATE(:inicio, 'FXYYYY-MM-DD')
   AND p.dt_pagamento < LEAST(TO_DATE(:fim, 'FXYYYY-MM-DD'), TRUNC(SYSDATE)) + 1
   AND p.dt_estorno IS NULL AND NVL(p.sn_estorno, 'N') <> 'S'
   AND NVL(p.vl_estorno, 0) = 0
), acres AS (
 SELECT a.cd_pagcon_pag,
        SUM(CASE WHEN a.cd_desc_acres = 1 THEN a.vl_desc_acres ELSE 0 END) j1,
        SUM(CASE WHEN a.cd_desc_acres = 7 THEN a.vl_desc_acres ELSE 0 END) j7
 FROM dbamv.pag_desc_acres a
 WHERE a.tp_desc_acres = 'A' AND a.cd_desc_acres IN (1, 7)
 GROUP BY a.cd_pagcon_pag
), rateio AS (
 SELECT r.cd_pagcon_pag, SUM(r.vl_rat_pagcon_pag) vr
 FROM dbamv.rat_pagcon_pag r
 WHERE r.cd_item_res IN (19, 37, 175)
 GROUP BY r.cd_pagcon_pag
), dados AS (
 SELECT b.*, NVL(a.j1, 0) juros_1, NVL(a.j7, 0) juros_7,
        NVL(r.vr, 0) rateio_bruto
 FROM base b
 LEFT JOIN acres a ON a.cd_pagcon_pag = b.cd_pagcon_pag
 LEFT JOIN rateio r ON r.cd_pagcon_pag = b.cd_pagcon_pag
 WHERE NVL(a.j1, 0) <> 0 OR NVL(a.j7, 0) <> 0 OR NVL(r.vr, 0) <> 0
    OR b.mencao = 1
), regras AS (
 SELECT d.*,
   CASE WHEN juros_1 = 0 AND juros_7 = 0 AND multa = 0
         AND (mencao = 1 OR (excecao = 1 AND rateio_bruto = 56.20))
         AND rateio_bruto > 0 AND rateio_bruto <= vl_pago
        THEN rateio_bruto ELSE 0 END juros_rateio
 FROM dados d
)
SELECT r.*, ROUND(juros_1 + juros_7 + juros_rateio, 2) juros_identificados,
 CASE WHEN (juros_1 <> 0 OR juros_7 <> 0) AND rateio_bruto <> 0
           THEN 'REVISAR SOBREPOSICAO'
      WHEN juros_rateio > 0 AND excecao = 1 THEN 'RATEIO COM EXCECAO'
      WHEN juros_rateio > 0 THEN 'RATEIO E TEXTO'
      WHEN juros_1 <> 0 OR juros_7 <> 0 THEN 'ACRESCIMO'
      WHEN multa = 1 THEN 'REVISAR MULTA'
      WHEN rateio_bruto <> 0 THEN 'REVISAR RATEIO'
      ELSE 'REVISAR TEXTO' END criterio
FROM regras r
""")

SQL_EMPRESAS = text("""
SELECT cd_multi_empresa AS codigo, ds_multi_empresa AS nome
  FROM dbamv.multi_empresas
 ORDER BY cd_multi_empresa
""")

CRITERIOS = {
    'ACRESCIMO': 'Acréscimo de juros na baixa',
    'RATEIO E TEXTO': 'Rateio de juros com texto que cita juros',
    'RATEIO COM EXCECAO': 'Rateio de juros (exceção da auditoria)',
    'REVISAR SOBREPOSICAO': 'Acréscimo e rateio na mesma baixa: revisar',
    'REVISAR MULTA': 'Cita juros e multa: sem valor atribuído',
    'REVISAR RATEIO': 'Rateio sem texto compatível: sem valor atribuído',
    'REVISAR TEXTO': 'Só o texto cita juros: sem valor atribuído',
}


def _dec(valor) -> Decimal:
    return Decimal(str(valor or 0)).quantize(CENTAVOS)


def _data(valor):
    if valor is None:
        return None
    return valor.date() if hasattr(valor, 'date') else valor


def normalizar(row) -> dict:
    """Linha do MV em tipos estáveis (Decimal com centavos e date)."""
    return {
        'cd_pagcon_pag': int(row['cd_pagcon_pag']),
        'cd_itcon_pag': int(row['cd_itcon_pag']),
        'cd_con_pag': int(row['cd_con_pag']),
        'parcela': row['nr_parcela'],
        'empresa': int(row['cd_multi_empresa'])
        if row['cd_multi_empresa'] is not None
        else None,
        'cd_fornecedor': int(row['cd_fornecedor'])
        if row['cd_fornecedor'] is not None
        else None,
        'fornecedor': row['fornecedor'] or 'Fornecedor sem nome',
        'documento': row['nr_documento'],
        'data_pagamento': _data(row['dt_pagamento']),
        'vencimento': _data(row['dt_vencimento']),
        'cd_con_cor': row['cd_con_cor'],
        'valor_pago': _dec(row['vl_pago']),
        'valor_acrescimo': _dec(row['vl_acrescimo']),
        'juros_1': _dec(row['juros_1']),
        'juros_7': _dec(row['juros_7']),
        'juros_rateio': _dec(row['juros_rateio']),
        'rateio_bruto': _dec(row['rateio_bruto']),
        'juros': _dec(row['juros_identificados']),
        'mencao': bool(row['mencao']),
        'multa': bool(row['multa']),
        'excecao': bool(row['excecao']),
        'criterio': row['criterio'],
    }


def _combina(baixa: dict, busca: str) -> bool:
    termo = busca.strip().upper()
    if not termo:
        return True
    if termo.isdigit():
        numero = int(termo)
        return (
            numero
            in {
                baixa['cd_fornecedor'],
                baixa['cd_con_pag'],
                baixa['cd_itcon_pag'],
                baixa['cd_pagcon_pag'],
            }
            or termo == str(baixa['documento'] or '').strip()
        )
    return (
        termo in baixa['fornecedor'].upper()
        or termo == str(baixa['documento'] or '').strip().upper()
    )


def filtrar(baixas, empresa: int | None, busca: str | None) -> list[dict]:
    """Escopo de empresa e busca aplicados antes de qualquer soma."""
    return [
        baixa
        for baixa in baixas
        if (empresa is None or baixa['empresa'] == empresa)
        and _combina(baixa, busca or '')
    ]


def _parte(baixas, campo: str) -> dict:
    com_valor = [b for b in baixas if b[campo] != ZERO]
    return {
        'valor': sum((b[campo] for b in com_valor), ZERO),
        'baixas': len(com_valor),
    }


def resumir(baixas, nomes_empresa: dict[int, str]) -> dict:
    """Indicador, composição, fornecedores e pendências de revisão."""
    com_juros = [b for b in baixas if b['juros'] > ZERO]
    pendencias = [b for b in baixas if b['juros'] <= ZERO]
    por_empresa = defaultdict(lambda: {'valor': ZERO, 'baixas': 0})
    fornecedores = {}
    for baixa in com_juros:
        empresa = por_empresa[baixa['empresa']]
        empresa['valor'] += baixa['juros']
        empresa['baixas'] += 1
        chave = (baixa['empresa'], baixa['cd_fornecedor'], baixa['fornecedor'])
        item = fornecedores.setdefault(
            chave,
            {
                'empresa': baixa['empresa'],
                'cd_fornecedor': baixa['cd_fornecedor'],
                'fornecedor': baixa['fornecedor'],
                'valor': ZERO,
                'juros_1': ZERO,
                'juros_7': ZERO,
                'juros_rateio': ZERO,
                'baixas': [],
                'revisar': 0,
            },
        )
        item['valor'] += baixa['juros']
        for campo in ('juros_1', 'juros_7', 'juros_rateio'):
            item[campo] += baixa[campo]
        item['baixas'].append(baixa)
        item['revisar'] += baixa['criterio'].startswith('REVISAR')
    lista = sorted(
        fornecedores.values(),
        key=lambda f: (-f['valor'], f['fornecedor'], f['empresa'] or 0),
    )
    for item in lista:
        item['baixas'].sort(
            key=lambda b: (b['data_pagamento'] or date.min, b['cd_pagcon_pag'])
        )
    return {
        'total': sum((b['juros'] for b in com_juros), ZERO),
        'baixas_com_juros': len(com_juros),
        'codigo_1': _parte(com_juros, 'juros_1'),
        'codigo_7': _parte(com_juros, 'juros_7'),
        'rateio': _parte(com_juros, 'juros_rateio'),
        'sobreposicao': sum(
            1 for b in com_juros if b['criterio'] == 'REVISAR SOBREPOSICAO'
        ),
        'por_empresa': [
            {
                'empresa': codigo,
                'nome': nomes_empresa.get(codigo),
                **valores,
            }
            for codigo, valores in sorted(
                por_empresa.items(), key=lambda kv: kv[0] or 0
            )
        ],
        'fornecedores': lista,
        'pendencias': sorted(
            pendencias,
            key=lambda b: (
                b['data_pagamento'] or date.min,
                b['cd_pagcon_pag'],
            ),
        ),
    }
