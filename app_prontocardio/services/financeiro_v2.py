"""Vencidos sem acordos e Acordos (financeiro v2).

Regra aprovada pelo financeiro (pacote "Vencidos e Acordos", 17/12/2026):

- Acordo: a classificação da conta no MV tem a palavra ACORDO/ACORDOS
  (ACORDO, CORRENTE EM ACORDO...) ou a observação cita ACORDO ou
  REPARCELAMENTO. Uma observação que nega ou encerra o acordo ("sem acordo",
  "acordo cancelado") não cria acordo e fica sinalizada para revisão.
- Vencidos sem acordos: saldo positivo, vencimento antes de hoje (data do
  hospital) e sem acordo.
- Acordos: saldo positivo e acordo, vencidos ou a vencer.
- Os demais (sem acordo, vencimento hoje ou futuro) e os sem vencimento ficam
  em grupos próprios. Os quatro grupos não se sobrepõem.
- Prorrogação de vencimento no MV, sozinha, não é acordo.

A mesma regra existe em Python (títulos) e em SQL (totais por fornecedor, na
consulta de fornecedores): ``ACORDO_CLASSE_SQL`` e ``ACORDO_OBSERVACAO_SQL``
devem dar o mesmo resultado que ``identificar_acordo``.
"""

import re
import unicodedata
from datetime import date
from decimal import Decimal

SCHEMA_VERSION = 'financeiro.vencidos_acordos.v2'
GRUPOS = (
    'vencidos_sem_acordo',
    'acordos',
    'demais_a_vencer',
    'sem_vencimento',
)

_CLASSE = re.compile(r'\bACORDOS?\b')
_OBSERVACAO = re.compile(r'\bACORDO\b|REPARCEL')
_CONFLITO = re.compile(
    r'(SEM|NAO|CANCEL|QUITA|EXCLUI).{0,20}ACORDO'
    r'|ACORDO.{0,15}(CANCEL|QUITAD|RESCIND)'
)


def normalizar(valor) -> str:
    return ''.join(
        c
        for c in unicodedata.normalize('NFKD', str(valor or '').upper())
        if not unicodedata.combining(c)
    )


def identificar_acordo(classificacao, observacao):
    """(é acordo, origem, pendência de validação)."""
    classe = bool(_CLASSE.search(normalizar(classificacao)))
    texto = normalizar(observacao)
    observacao_indica = bool(_OBSERVACAO.search(texto))
    conflito = observacao_indica and bool(_CONFLITO.search(texto))
    identificado = classe or (observacao_indica and not conflito)
    origem = (
        'classificacao_mv'
        if classe
        else 'observacao_mv'
        if identificado
        else None
    )
    pendencia = (
        'conflito_texto'
        if conflito
        else 'somente_observacao'
        if identificado and not classe
        else None
    )
    return identificado, origem, pendencia


def classificar_titulo(
    saldo: Decimal,
    vencimento: date | None,
    classificacao,
    observacao,
    hoje: date,
) -> dict:
    """Campos v2 de um título. Saldo zero ou negativo fica sem grupo."""
    faixa = (
        'sem_vencimento'
        if vencimento is None
        else 'vencido'
        if vencimento < hoje
        else 'a_vencer'
    )
    acordo, origem, pendencia = identificar_acordo(classificacao, observacao)
    grupo = None
    if saldo > 0:
        grupo = (
            'acordos'
            if acordo
            else 'vencidos_sem_acordo'
            if faixa == 'vencido'
            else 'demais_a_vencer'
            if faixa == 'a_vencer'
            else 'sem_vencimento'
        )
    return {
        'grupo_financeiro_v2': grupo,
        'acordo_identificado_v2': acordo,
        'origem_acordo_v2': origem,
        'pendencia_classificacao_v2': pendencia,
        'faixa_vencimento_v2': faixa,
    }


# Totais v2 de cada fornecedor (mesmos nomes no SQL e no Python).
CAMPOS_FORNECEDOR = (
    'valor_vencidos_sem_acordo_v2',
    'valor_acordos_v2',
    'valor_acordos_vencidos_v2',
    'valor_acordos_a_vencer_v2',
    'valor_acordos_sem_venc_v2',
    'valor_acordos_so_observacao_v2',
    'valor_pendencia_classif_v2',
    'valor_demais_a_vencer_v2',
    'valor_sem_vencimento_v2',
)
CONTAGENS_FORNECEDOR = (
    'titulos_vencidos_sem_acordo_v2',
    'titulos_acordos_v2',
    'titulos_demais_a_vencer_v2',
    'titulos_sem_vencimento_v2',
)


def totais_vazios() -> dict:
    return {
        **{campo: Decimal('0') for campo in CAMPOS_FORNECEDOR},
        **{campo: 0 for campo in CONTAGENS_FORNECEDOR},
    }


def somar_titulo(totais: dict, titulo: dict, saldo: Decimal) -> None:
    grupo = titulo['grupo_financeiro_v2']
    if grupo is None:
        return
    if titulo['pendencia_classificacao_v2']:
        totais['valor_pendencia_classif_v2'] += saldo
    contagem = {
        'vencidos_sem_acordo': 'titulos_vencidos_sem_acordo_v2',
        'acordos': 'titulos_acordos_v2',
        'demais_a_vencer': 'titulos_demais_a_vencer_v2',
        'sem_vencimento': 'titulos_sem_vencimento_v2',
    }[grupo]
    totais[contagem] += 1
    if grupo == 'acordos':
        totais['valor_acordos_v2'] += saldo
        faixa = {
            'vencido': 'valor_acordos_vencidos_v2',
            'a_vencer': 'valor_acordos_a_vencer_v2',
            'sem_vencimento': 'valor_acordos_sem_venc_v2',
        }[titulo['faixa_vencimento_v2']]
        totais[faixa] += saldo
        if titulo['origem_acordo_v2'] == 'observacao_mv':
            totais['valor_acordos_so_observacao_v2'] += saldo
    else:
        totais[f'valor_{grupo}_v2'] += saldo


def resumo(fornecedores: list[dict], hoje: date) -> dict:
    """Bloco ``financeiro_v2`` da resposta: soma dos fornecedores."""

    def soma(campo):
        return sum(
            (item.get(campo) or Decimal('0') for item in fornecedores),
            Decimal('0'),
        )

    def contagem(campo):
        return sum(int(item.get(campo) or 0) for item in fornecedores)

    valores = {
        'vencidos_sem_acordo': soma('valor_vencidos_sem_acordo_v2'),
        'acordos': soma('valor_acordos_v2'),
        'demais_a_vencer': soma('valor_demais_a_vencer_v2'),
        'sem_vencimento': soma('valor_sem_vencimento_v2'),
        'acordos_vencidos': soma('valor_acordos_vencidos_v2'),
        'acordos_a_vencer': soma('valor_acordos_a_vencer_v2'),
        'acordos_sem_vencimento': soma('valor_acordos_sem_venc_v2'),
        'acordos_so_observacao': soma('valor_acordos_so_observacao_v2'),
        'pendencia_classificacao': soma('valor_pendencia_classif_v2'),
    }
    valores['total_dois_grupos'] = (
        valores['vencidos_sem_acordo'] + valores['acordos']
    )
    valores['total_carteira'] = sum(
        (valores[grupo] for grupo in GRUPOS), Decimal('0')
    )
    valores['vencido_calendario'] = (
        valores['vencidos_sem_acordo'] + valores['acordos_vencidos']
    )
    valores['acordos_classificados_mv'] = (
        valores['acordos'] - valores['acordos_so_observacao']
    )
    parcelas = {
        'vencidos_sem_acordo': contagem('titulos_vencidos_sem_acordo_v2'),
        'acordos': contagem('titulos_acordos_v2'),
        'demais_a_vencer': contagem('titulos_demais_a_vencer_v2'),
        'sem_vencimento': contagem('titulos_sem_vencimento_v2'),
    }
    return {
        'schema_version': SCHEMA_VERSION,
        'data_base': hoje.isoformat(),
        'valores': {
            chave: format(valor.quantize(Decimal('0.01')), 'f')
            for chave, valor in valores.items()
        },
        'parcelas_por_grupo': parcelas,
        'parcelas_total': sum(parcelas.values()),
        'fornecedores': {
            'vencidos_sem_acordo': sum(
                1
                for item in fornecedores
                if (item.get('valor_vencidos_sem_acordo_v2') or 0) > 0
            ),
            'acordos': sum(
                1
                for item in fornecedores
                if (item.get('valor_acordos_v2') or 0) > 0
            ),
        },
    }


# --- Mesma regra em SQL (Oracle) -------------------------------------------
# Oracle não tem \b: a palavra é cercada por início/fim ou por caractere que
# não é letra, dígito ou "_". Acentos saem com TRANSLATE depois do UPPER.
_SEM_ACENTO = (
    'TRANSLATE(UPPER({coluna}), '
    "'ÁÀÂÃÄÅÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇÑÝ', "
    "'AAAAAAEEEEIIIIOOOOOUUUUCNY')"
)
_FORA = '[^A-Z0-9_]'
_PALAVRA_ACORDOS = f'(^|{_FORA})ACORDOS?({_FORA}|$)'
_PALAVRA_OU_REPARCEL = f'(^|{_FORA})ACORDO({_FORA}|$)|REPARCEL'


def _normalizado_sql(coluna: str) -> str:
    return _SEM_ACENTO.format(coluna=coluna)


def _regex(coluna: str, padrao: str) -> str:
    return f"REGEXP_LIKE({_normalizado_sql(coluna)}, '{padrao}')"


def _contem(coluna: str, trecho: str) -> str:
    return f"INSTR({_normalizado_sql(coluna)}, '{trecho}') > 0"


def colunas_sql(
    classificacao: str, observacao: str, ignorar: str = '1 = 0'
) -> str:
    """Três indicadores 0/1 por parcela, cada regex avaliada uma vez.

    ``ignorar``: condição em que a parcela nem passa pelas regras (fica 0),
    como as quitadas, de saldo zero. O INSTR antes da regex é só atalho: sem
    "ACORDO"/"REPARCEL" no texto nenhuma das regex casa.
    """
    return f"""CASE WHEN {ignorar} THEN 0
                WHEN NOT ({_contem(classificacao, 'ACORDO')}) THEN 0
                WHEN {_regex(classificacao, _PALAVRA_ACORDOS)}
                THEN 1 ELSE 0 END AS acordo_classe,
           CASE WHEN {ignorar} THEN 0
                WHEN NOT ({_contem(observacao, 'ACORDO')}
                          OR {_contem(observacao, 'REPARCEL')}) THEN 0
                WHEN {_regex(observacao, _PALAVRA_OU_REPARCEL)}
                THEN 1 ELSE 0 END AS obs_indica,
           CASE WHEN {ignorar} THEN 0
                WHEN NOT ({_contem(observacao, 'ACORDO')}) THEN 0
                WHEN {_regex(observacao, _CONFLITO.pattern)}
                THEN 1 ELSE 0 END AS obs_conflito"""


# Sobre as colunas de ``colunas_sql``.
ACORDO_V2_SQL = (
    'CASE WHEN acordo_classe = 1 OR (obs_indica = 1 AND obs_conflito = 0) '
    'THEN 1 ELSE 0 END'
)
CONFLITO_V2_SQL = (
    'CASE WHEN obs_indica = 1 AND obs_conflito = 1 THEN 1 ELSE 0 END'
)
