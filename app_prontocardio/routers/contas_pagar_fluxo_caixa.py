# ruff: noqa: E501, PLR0913, PLR0917
"""Contas a Pagar · Fluxo de Caixa: realizado do mês e projeção de 30 a 90 dias.

Só leitura: nada é gravado no MV nem no PostgreSQL. As regras estão em
``services/fluxo_caixa.py``. A base (MV, extratos e fluxo do recebimento) é
montada uma vez e guardada por poucos minutos; os filtros da tela só a
recortam, e todos os totais são calculados aqui, nunca na página exibida.

Fontes: títulos e pagamentos do MV; remessas do Fluxo do recebimento; saldo
do último extrato enviado em Extratos e baixa. Conta sem extrato tem saldo
desconhecido (``None``), não zero.

Com CP_RECORRENTES_HABILITADO e uma versão ativa, cada título do contas a
pagar recebe a origem da classificação de recorrentes (filtro ``origem``).
"""

import json
from datetime import date, datetime
from http import HTTPStatus
from math import ceil
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app_prontocardio.database import FETCH_ROWS_OPTION
from app_prontocardio.models import Usuario
from app_prontocardio.panel_cache import CacheBusyError, SingleFlightTTLCache
from app_prontocardio.routers.contas_pagar import (
    PROCESSO_PROVISAO_OC,
    recorrencia_habilitada,
)
from app_prontocardio.routers.contas_pagar_extratos import contas_mv
from app_prontocardio.routers.contas_pagar_nfse import (
    SessionOracle,
    SessionPostgres,
    UsuarioAtual,
)
from app_prontocardio.routers.contas_receber import fluxo_montado
from app_prontocardio.services import fluxo_caixa as regras
from app_prontocardio.services import recorrencia as recorrencia_svc
from app_prontocardio.services.contas_receber_fluxo import (
    SITUACOES_RECEBIDAS,
    liquido_do_item,
)
from app_prontocardio.services.extratos_bancarios import NOMES_BANCO
from app_prontocardio.services.payables_mv import read_payables_rows

router = APIRouter(
    prefix='/app_glosas/financeiro/contas-a-pagar/fluxo-de-caixa',
    tags=['contas-a-pagar-fluxo-de-caixa'],
)

FUSO_HOSPITAL = ZoneInfo('America/Sao_Paulo')
TELA = 'fluxo_caixa'
PERFIS_GESTAO = {'ti', 'administrador'}
HORIZONTE_MAXIMO = 90
MAX_CAMINHOS = 60
PROFUNDIDADE_MAXIMA = 4
# No MV, bancos 99 e 999 são as contas transitórias, sem banco por trás.
BANCOS_TRANSITORIOS = (99, 999)


def acesso_fluxo_caixa(usuario: UsuarioAtual) -> Usuario:
    if usuario.perfil in PERFIS_GESTAO or TELA in (
        usuario.telas_permitidas or []
    ):
        return usuario
    raise HTTPException(HTTPStatus.FORBIDDEN, 'Sem acesso ao Fluxo de Caixa.')


AcessoFluxoCaixa = Annotated[Usuario, Depends(acesso_fluxo_caixa)]


# ---------------------------------------------------------------- MV

SQL_EMPRESAS = text("""
SELECT cd_multi_empresa AS codigo, ds_multi_empresa AS nome, cd_cgc AS cnpj
  FROM dbamv.multi_empresas
 ORDER BY cd_multi_empresa
""")

_CAMPOS_TITULO = """
       c.cd_multi_empresa AS empresa, c.cd_con_pag AS cd_con_pag, c.nr_documento AS documento,
       c.cd_fornecedor AS cd_fornecedor, NVL(f.nm_fornecedor, c.ds_fornecedor) AS fornecedor,
       f.nr_cgc_cpf AS cnpj, cl.ds_class_conta_fnfi AS classificacao,
       c.ds_con_pag AS descricao, c.ds_observacao AS observacao,
       pr.ds_processo AS processo, pl.ds_conta AS conta_contabil,
       i.cd_itcon_pag AS cd_itcon_pag, i.nr_parcela AS parcela, i.dt_vencimento AS vencimento"""
_JUNCOES_TITULO = """
  LEFT JOIN dbamv.fornecedor f ON f.cd_fornecedor = c.cd_fornecedor
  LEFT JOIN dbamv.classificacao_conta_fnfi cl ON cl.cd_class_conta_fnfi = c.cd_class_conta_fnfi
  LEFT JOIN dbamv.processo pr ON pr.cd_processo = c.cd_processo
  LEFT JOIN dbamv.plano_contas pl ON pl.cd_reduzido = c.cd_reduzido"""

# Mesma definição de "em aberto" da tela Extratos e baixa.
SQL_EM_ABERTO = text(f"""
SELECT {_CAMPOS_TITULO},
       i.vl_duplicata - NVL(i.vl_soma_pago, 0) AS saldo
  FROM dbamv.itcon_pag i
  JOIN dbamv.con_pag c ON c.cd_con_pag = i.cd_con_pag{_JUNCOES_TITULO}
 WHERE NVL(i.tp_quitacao, 'X') <> 'Q'
   AND i.cd_itcon_pag_estorno IS NULL
   AND i.vl_duplicata - NVL(i.vl_soma_pago, 0) > 0
""").execution_options(**{FETCH_ROWS_OPTION: 1000})

# Baixa técnica (desconto total, prestação de contas, devolução de nota) não
# tem conta corrente nem caixa, e não movimenta dinheiro. Estorno parcial
# entra pelo valor líquido.
SQL_PAGAMENTOS = text(f"""
SELECT {_CAMPOS_TITULO},
       p.cd_pagcon_pag AS cd_pagcon_pag, p.dt_pagamento AS data,
       p.vl_pago - NVL(p.vl_estorno, 0) AS valor, p.cd_caixa AS cd_caixa,
       i.vl_duplicata AS valor_parcela, NVL(p.vl_acrescimo, 0) AS acrescimo,
       NVL(p.vl_desconto, 0) AS desconto, TRUNC(c.dt_lancamento) AS lancamento,
       cc.ds_con_cor AS conta_corrente,
       CASE WHEN cc.cd_banco IN ({', '.join(map(str, BANCOS_TRANSITORIOS))}) THEN 1 ELSE 0 END AS transitoria
  FROM dbamv.pagcon_pag p
  JOIN dbamv.itcon_pag i ON i.cd_itcon_pag = p.cd_itcon_pag
  JOIN dbamv.con_pag c ON c.cd_con_pag = i.cd_con_pag{_JUNCOES_TITULO}
  LEFT JOIN dbamv.con_cor cc ON cc.cd_con_cor = p.cd_con_cor
 WHERE p.dt_pagamento >= :inicio
   AND (p.dt_estorno IS NULL OR NVL(p.vl_estorno, 0) > 0)
   AND p.vl_pago - NVL(p.vl_estorno, 0) > 0
   AND NVL(p.tp_pagamento, '-') NOT IN ('6', 'Q')
   AND (p.cd_con_cor IS NOT NULL OR p.cd_caixa IS NOT NULL)
""").execution_options(**{FETCH_ROWS_OPTION: 1000})

SQL_RECEBIMENTOS = text("""
SELECT c.cd_multi_empresa AS empresa, c.cd_con_rec AS cd_con_rec, c.nr_documento AS documento,
       NVL(f.nm_fornecedor, c.nm_cliente) AS cliente, c.tp_con_rec AS tipo, c.ds_con_rec AS descricao,
       i.nr_parcela AS parcela, g.cd_reccon_rec AS cd_reccon_rec, g.dt_recebimento AS data,
       g.vl_recebido - NVL(g.vl_estorno, 0) AS valor, g.cd_caixa AS cd_caixa,
       cc.ds_con_cor AS conta_corrente
  FROM dbamv.reccon_rec g
  JOIN dbamv.itcon_rec i ON i.cd_itcon_rec = g.cd_itcon_rec
  JOIN dbamv.con_rec c ON c.cd_con_rec = i.cd_con_rec
  LEFT JOIN dbamv.fornecedor f ON f.cd_fornecedor = c.cd_fornecedor
  LEFT JOIN dbamv.con_cor cc ON cc.cd_con_cor = g.cd_con_cor
 WHERE g.dt_recebimento >= :inicio
   AND (g.dt_estorno IS NULL OR NVL(g.vl_estorno, 0) > 0)
   AND g.vl_recebido - NVL(g.vl_estorno, 0) > 0
   AND NVL(g.sn_glosa, 'N') = 'N'
   AND g.cd_pagcon_pag IS NULL
   AND (g.cd_con_cor IS NOT NULL OR g.cd_caixa IS NOT NULL)
""").execution_options(**{FETCH_ROWS_OPTION: 1000})

# ---------------------------------------------------------------- PostgreSQL

# O extrato mais recente de cada conta, pelo fim do período.
SQL_ULTIMOS_EXTRATOS = text("""
SELECT DISTINCT ON (banco, agencia, conta)
       id, nome_arquivo, banco, agencia, conta, conta_dv, cd_con_cor, cd_multi_empresa,
       periodo_fim, saldo_final, conferido
  FROM api_prontocardio.contas_pagar_extratos
 ORDER BY banco, agencia, conta, periodo_fim DESC NULLS LAST, criado_em DESC, id DESC
""")


def _data(valor) -> date | None:
    return valor.date() if isinstance(valor, datetime) else valor


def _ler(oracle, sql, parametros=None) -> list[dict]:
    linhas = []
    for linha in read_payables_rows(oracle, sql, parametros or {}):
        dados = dict(linha)
        for campo in ('vencimento', 'data', 'lancamento'):
            if campo in dados:
                dados[campo] = _data(dados[campo])
        linhas.append(dados)
    return linhas


def montar_contas(contas_do_mv, extratos, hoje: date) -> list[dict]:
    """Contas movimentadas nos últimos 90 dias, ou com extrato enviado."""
    contas_por_codigo = {int(c['cd_con_cor']): c for c in contas_do_mv}
    por_conta: dict[int, dict] = {}
    avulsos = []
    for extrato in extratos:
        codigo = extrato['cd_con_cor']
        if codigo is None:
            avulsos.append(extrato)
            continue
        atual = por_conta.get(codigo)
        if atual is None or (extrato['periodo_fim'] or date.min) > (atual['periodo_fim'] or date.min):
            por_conta[codigo] = extrato

    def conta(codigo, dados, extrato):
        saldo = extrato['saldo_final'] if extrato else None
        posicao = extrato['periodo_fim'] if extrato else None
        numero = dados.get('nr_conta') or (extrato or {}).get('conta')
        return {
            'id': str(codigo),
            'empresa': int(dados.get('cd_multi_empresa') or (extrato or {}).get('cd_multi_empresa') or 0),
            'banco': NOMES_BANCO.get(int(dados.get('cd_banco') or 0), dados.get('ds_con_cor') or 'Banco não identificado'),
            'descricao': dados.get('ds_con_cor') or 'Conta não cadastrada no MV',
            'agencia': str(dados.get('cd_agencia') or (extrato or {}).get('agencia') or ''),
            'conta': str(numero or ''),
            'saldo': regras.centavos(saldo) if saldo is not None else None,
            'data': posicao,
            'desatualizada': saldo is not None and (posicao is None or posicao < hoje),
            'conferido': bool(extrato and extrato['conferido']),
            'extrato_id': extrato['id'] if extrato else None,
            'arquivo': extrato['nome_arquivo'] if extrato else None,
        }

    contas = [
        conta(codigo, dados, por_conta.get(codigo))
        for codigo, dados in contas_por_codigo.items()
        if codigo in por_conta or (
            int(dados['baixas_recentes'] or 0) > 0
            and int(dados['cd_banco'] or 0) not in BANCOS_TRANSITORIOS
        )
    ]
    contas += [
        conta(f'x{e["id"]}', {'cd_banco': e['banco']}, e) for e in avulsos
    ]
    # Conta inativada no MV depois do envio: o extrato continua visível.
    contas += [
        conta(codigo, {'cd_banco': e['banco']}, e)
        for codigo, e in por_conta.items() if codigo not in contas_por_codigo
    ]
    return sorted(contas, key=lambda c: (c['empresa'], c['banco'], c['conta']))


def montar_base(oracle, postgres, agora: datetime) -> regras.Base:
    hoje = agora.date()
    inicio_mes = hoje.replace(day=1)
    empresas = _ler(oracle, SQL_EMPRESAS)
    cnpjs = frozenset(
        regras.so_digitos(e['cnpj']) for e in empresas if regras.so_digitos(e['cnpj'])
    )
    pagamentos = regras.eventos_de_pagamento(
        _ler(oracle, SQL_PAGAMENTOS, {'inicio': regras.somar_meses(inicio_mes, -regras.MESES_HISTORICO)}),
        cnpjs,
    )
    recebimentos = regras.eventos_de_recebimento(
        _ler(oracle, SQL_RECEBIMENTOS, {'inicio': inicio_mes})
    )
    titulos, previsoes = [], []
    for titulo in _ler(oracle, SQL_EM_ABERTO):
        (previsoes if titulo['processo'] == PROCESSO_PROVISAO_OC else titulos).append(titulo)
    abertos = regras.eventos_em_aberto(titulos, hoje, cnpjs)
    contas = montar_contas(
        contas_mv(oracle),
        [dict(e) for e in postgres.execute(SQL_ULTIMOS_EXTRATOS).mappings().all()],
        hoje,
    )
    remessas, itens = fluxo_montado(oracle, postgres)
    a_receber = regras.eventos_a_receber(
        itens,
        {r['cd_remessa']: r['cd_multi_empresa'] for r in remessas},
        hoje,
        liquido_do_item,
        SITUACOES_RECEBIDAS,
    )
    sem_credito = [i for i in itens if i['situacao_fluxo'] == 'recebido_sem_conciliacao']

    eventos = [
        *regras.classificar_movimentos([*pagamentos, *recebimentos], hoje),
        *abertos,
        *a_receber,
    ]
    series = regras.series_recorrentes(pagamentos, hoje)
    regras.marcar_recorrentes(eventos, series)
    versao_recorrencia = _marcar_origem(postgres, eventos)
    return regras.Base(
        hoje=hoje,
        capturado_em=agora.isoformat(timespec='seconds'),
        empresas={int(e['codigo']): e['nome'] for e in empresas},
        eventos=eventos,
        estimativas=regras.estimar_recorrencia(
            series, eventos, hoje,
            max(date.fromordinal(hoje.toordinal() + HORIZONTE_MAXIMO),
                regras.fim_dos_meses(hoje, regras.MESES_VISAO_MENSAL)),
        ),
        contas=contas,
        series=series,
        previsoes_compra=regras.eventos_em_aberto(previsoes, hoje, cnpjs),
        recebidas_sem_credito={
            'qtd': len(sem_credito),
            'valor': sum(regras.centavos(liquido_do_item(i)) for i in sem_credito),
        },
        versao_recorrencia=versao_recorrencia,
    )


def _marcar_origem(postgres, eventos) -> str | None:
    """Origem pela versão ativa de recorrentes; sem ela (ou com o recurso
    desligado), a tela segue como antes."""
    if not recorrencia_habilitada():
        return None
    try:
        marcas = recorrencia_svc.marcas.obter(postgres)
    except SQLAlchemyError:
        postgres.rollback()
        return None
    if marcas.versao is None:
        return None

    def marca(evento):
        if not evento['id'].startswith(('CP-', 'PG-')):
            return None
        fornecedor = evento['cd_fornecedor']
        return recorrencia_svc.marca_do_titulo(
            marcas,
            evento['empresa'],
            evento['titulo'],
            int(fornecedor) if fornecedor is not None else None,
        )

    regras.marcar_origem(eventos, marca)
    return marcas.versao


_cache_base: SingleFlightTTLCache[date, regras.Base] = SingleFlightTTLCache(
    ttl_seconds=300, stale_seconds=1800, wait_seconds=45
)


def obter_base(oracle, postgres) -> regras.Base:
    agora = datetime.now(FUSO_HOSPITAL)
    try:
        return _cache_base.get_or_load(
            agora.date(), lambda: montar_base(oracle, postgres, agora)
        )
    except CacheBusyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'O fluxo de caixa ainda está carregando. Tente em instantes.',
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'Não foi possível consultar as fontes do fluxo de caixa.',
        ) from exc


def visao_da_tela(
    _: AcessoFluxoCaixa,
    oracle: SessionOracle,
    postgres: SessionPostgres,
    empresa: Annotated[int | None, Query(ge=0)] = None,
    horizonte: Literal['30', '60', '90'] = '90',
    agrupar: Literal['dia', 'semana', 'mes'] = 'semana',
    estimativas: bool = False,
    contas_fora: Annotated[str, Query(max_length=500)] = '',
    meses: Annotated[int | None, Query(ge=1, le=regras.MESES_VISAO_MENSAL)] = None,
) -> regras.Visao:
    """``meses`` (layout anual) substitui o horizonte em dias: vai até o fim do
    último mês pedido, para lançamentos e pendências seguirem a visão mensal."""
    base = obter_base(oracle, postgres)
    if meses is not None:
        horizonte = str((regras.fim_dos_meses(base.hoje, meses) - base.hoje).days)
    return regras.Visao(
        base,
        empresa=empresa,
        horizonte=int(horizonte),
        agrupar=agrupar,
        estimativas=estimativas,
        contas_fora=frozenset(c for c in contas_fora.split(',') if c),
    )


VisaoDaTela = Annotated[regras.Visao, Depends(visao_da_tela)]


# ---------------------------------------------------------------- rotas


@router.get('')
def resumo(visao: VisaoDaTela):
    base = visao.base
    empresas = [{'codigo': c, 'nome': n} for c, n in sorted(base.empresas.items())]
    if any(e['empresa'] == regras.EMPRESA_A_IDENTIFICAR for e in base.eventos):
        empresas.append({'codigo': 0, 'nome': 'Empresa a identificar'})
    return {
        'referencia': base.hoje,
        'capturado_em': base.capturado_em,
        'empresas': empresas,
        'naturezas': regras.NATUREZAS,
        'indicadores': visao.indicadores(),
        'grafico': visao.grafico(),
        'matriz': visao.matriz(),
        'contas': visao.contas,
        'pendencias': visao.pendencias(),
        'origem_recorrencia': visao.origem_recorrencia(),
    }


@router.get('/mensal')
def mensal(
    visao: VisaoDaTela,
    meses: Annotated[int, Query(ge=1, le=regras.MESES_VISAO_MENSAL)],
):
    """Previsto × realizado por mês e natureza (layout anual do Fluxo de caixa)."""
    indicadores = visao.indicadores()
    return {
        'referencia': visao.base.hoje,
        'capturado_em': visao.base.capturado_em,
        **visao.mensal(),
        'saldo_parcial': indicadores['saldo_parcial'],
        'contas_com_saldo': sum(1 for c in visao.contas if c['incluida']),
        'contas': len(visao.contas),
        'abertos_qtd': indicadores['abertos_qtd'],
        'abertos_valor': indicadores['abertos_valor'],
        'series_recorrentes': indicadores['series_recorrentes'],
        'origem_recorrencia': visao.origem_recorrencia(),
        'meses_pedidos': meses,
    }


@router.get('/matriz')
def filhos_da_matriz(
    visao: VisaoDaTela,
    caminhos: Annotated[str, Query(max_length=12000)],
):
    """Os nós logo abaixo de cada caminho aberto na tela."""
    try:
        lista = json.loads(caminhos)
        validos = isinstance(lista, list) and 0 < len(lista) <= MAX_CAMINHOS and all(
            isinstance(c, list) and 0 < len(c) <= PROFUNDIDADE_MAXIMA
            and all(isinstance(parte, str) for parte in c)
            for c in lista
        )
    except ValueError:
        validos = False
    if not validos:
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, 'Caminho da matriz inválido.')
    return {'nos': [{'caminho': c, 'filhos': visao.filhos(c)} for c in lista]}


_CAMPOS_INTERNOS = {'cd_fornecedor'}


def _publico(evento, empresas) -> dict:
    return {
        **{k: v for k, v in evento.items() if k not in _CAMPOS_INTERNOS},
        'empresa_nome': empresas.get(evento['empresa'], 'Empresa a identificar'),
    }


@router.get('/lancamentos')
def lancamentos(
    visao: VisaoDaTela,
    fase: Literal['realizado', 'projetado', 'aberto', 'sem_programacao', 'baixa_futura'] | None = None,
    tipo: Literal['entrada', 'saida', 'acordo', 'recorrente', 'interno', 'presumido', 'transitoria', 'divergente'] | None = None,
    natureza: Annotated[str | None, Query(max_length=40)] = None,
    origem: Literal[regras.ORIGENS] | None = None,
    q: Annotated[str | None, Query(max_length=80)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
    exportar: bool = False,
):
    """Registros do filtro. Os totais consideram todas as páginas."""
    eventos = visao.lancamentos(fase=fase, tipo=tipo, natureza=natureza, busca=q, origem=origem)
    inicio = (page - 1) * page_size
    pagina = eventos if exportar else eventos[inicio:inicio + page_size]
    return {
        'total': len(eventos),
        'total_entradas': sum(e['valor'] for e in eventos if e['direcao'] == regras.ENTRADA),
        'total_saidas': sum(e['valor'] for e in eventos if e['direcao'] == regras.SAIDA),
        'page': page,
        'total_pages': max(ceil(len(eventos) / page_size), 1),
        'itens': [_publico(e, visao.base.empresas) for e in pagina],
    }


@router.get('/lancamentos/{evento_id}')
def lancamento(evento_id: str, _: AcessoFluxoCaixa, oracle: SessionOracle, postgres: SessionPostgres):
    base = obter_base(oracle, postgres)
    evento = next((e for e in [*base.eventos, *base.estimativas] if e['id'] == evento_id), None)
    if evento is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, 'Lançamento não encontrado.')
    return _publico(evento, base.empresas)
