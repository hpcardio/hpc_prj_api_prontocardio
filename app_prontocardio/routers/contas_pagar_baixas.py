# ruff: noqa: E501, PLR0913
"""Contas a Pagar, Lançamento de Serviços: baixa de títulos do MV.

Mostra todo o Contas a Pagar do MV: títulos importados pelo Receita Certa
(``contas_pagar_importacoes``) e lançados direto no MV. A baixa pelo Receita
Certa é só por débito em conta; cheque, borderô e parcelas em lote continuam no
Soul MV. Listas paginadas no Oracle.

- GET  /financeiro/baixas/pendentes: parcelas em aberto no MV.
- GET  /financeiro/baixas/parcelas/{cd_itcon_pag}/opcoes: contas correntes da
  empresa e linhas de extrato com o mesmo valor (sugestão).
- POST /financeiro/baixas/simulacao: o que seria gravado e o que impede. Não grava.
- POST /financeiro/baixas: grava a baixa com o login MV do operador (O_PAG).
- GET  /financeiro/baixas: pesquisa todas as baixas do MV no período, feitas
  pelo Receita Certa ou pelo Soul MV.
"""

import json
import logging
from datetime import date, timedelta
from decimal import Decimal
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError

from app_prontocardio.routers import contas_pagar_boletos as boletos_rota
from app_prontocardio.routers.contas_pagar_extratos import (
    DIAS_ANTES_VENCIMENTO,
    DIAS_DEPOIS_VENCIMENTO,
    contas_mv,
)
from app_prontocardio.routers.contas_pagar_nfse import (
    AcessoFila,
    SessionOracle,
    SessionPostgres,
    _gestor,
)
from app_prontocardio.routers.mv_identidade import Config, _vinculo
from app_prontocardio.services.contas_pagar_baixa import (
    BaixaFalhou,
    executar_baixa,
    simular_baixa,
)
from app_prontocardio.services.payables_mv import read_payables_rows
from app_prontocardio.services.payables_oficinas import somente_digitos

router = APIRouter(
    prefix='/app_glosas/financeiro/contas-a-pagar/nfse/financeiro/baixas',
    tags=['contas-a-pagar-baixas'],
)
logger = logging.getLogger(__name__)

LOTE_ORACLE = 900  # limite do IN do Oracle é 1000
MAX_DIAS_PESQUISA = 366
DIAS_PESQUISA_PADRAO = 30
POR_PAGINA = 20
MAX_POR_PAGINA = 100
MIN_DIGITOS_CNPJ = 5

DDL_BAIXAS = (
    """CREATE TABLE IF NOT EXISTS api_prontocardio.contas_pagar_baixas (
        id bigserial PRIMARY KEY,
        importacao_id bigint,
        prestador_cnpj varchar(14),
        numero_nfse varchar(30),
        cd_multi_empresa integer,
        cd_con_pag bigint NOT NULL,
        cd_itcon_pag bigint NOT NULL,
        nr_parcela integer,
        cd_con_cor integer NOT NULL,
        dt_pagamento date NOT NULL,
        vl_saldo numeric(15, 2),
        vl_acrescimo numeric(15, 2) NOT NULL DEFAULT 0,
        vl_desconto numeric(15, 2) NOT NULL DEFAULT 0,
        vl_pago numeric(15, 2),
        extrato_linha_id bigint,
        status varchar(20) NOT NULL,
        usuario_id integer NOT NULL,
        cd_usuario_mv varchar(30),
        assinatura varchar(64),
        cd_pagcon_pag bigint,
        cd_mov_concor bigint,
        plano jsonb,
        erro text,
        iniciado_em timestamptz NOT NULL DEFAULT now(),
        concluido_em timestamptz
    )""",
    # No máximo uma baixa em andamento ou registrada por parcela.
    """CREATE UNIQUE INDEX IF NOT EXISTS contas_pagar_baixas_parcela_ativa
        ON api_prontocardio.contas_pagar_baixas (cd_itcon_pag)
     WHERE status IN ('em_andamento', 'registrada')""",
    # Uma linha do extrato paga uma parcela só.
    """CREATE UNIQUE INDEX IF NOT EXISTS contas_pagar_baixas_linha_extrato
        ON api_prontocardio.contas_pagar_baixas (extrato_linha_id)
     WHERE status IN ('em_andamento', 'registrada') AND extrato_linha_id IS NOT NULL""",
)

SQL_TABELA_BAIXAS = text("SELECT to_regclass('api_prontocardio.contas_pagar_baixas') IS NOT NULL")

SQL_TITULOS_IMPORTADOS = text("""
SELECT DISTINCT ON (r.cd_con_pag) r.id AS importacao_id, r.prestador_cnpj, r.numero_nfse, r.cd_con_pag,
       r.cd_multi_empresa, r.concluido_em AS importada_em
  FROM api_prontocardio.contas_pagar_importacoes r
 WHERE r.status = 'importada' AND r.cd_con_pag IS NOT NULL
 ORDER BY r.cd_con_pag, r.id DESC
""")

SQL_BAIXAS_REGISTRADAS = text("""
SELECT b.id, b.cd_itcon_pag, b.cd_pagcon_pag, b.cd_usuario_mv, b.extrato_linha_id, b.concluido_em,
       u.nome AS registrada_por_nome
  FROM api_prontocardio.contas_pagar_baixas b
  LEFT JOIN api_prontocardio.usuarios_api u ON u.id = b.usuario_id
 WHERE b.status = 'registrada'
""")

SQL_INICIAR_BAIXA = text("""
INSERT INTO api_prontocardio.contas_pagar_baixas
    (importacao_id, prestador_cnpj, numero_nfse, cd_multi_empresa, cd_con_pag, cd_itcon_pag, cd_con_cor,
     dt_pagamento, vl_acrescimo, vl_desconto, extrato_linha_id, status, usuario_id, cd_usuario_mv, assinatura)
VALUES (:importacao_id, :cnpj, :numero, :empresa, :cd_con_pag, :cd_itcon_pag, :cd_con_cor,
        :dt_pagamento, :vl_acrescimo, :vl_desconto, :extrato_linha_id, 'em_andamento', :usuario_id, :login, :assinatura)
RETURNING id
""")

SQL_CONCLUIR_BAIXA = text("""
UPDATE api_prontocardio.contas_pagar_baixas
   SET status = :status, nr_parcela = :nr_parcela, vl_saldo = :vl_saldo, vl_pago = :vl_pago,
       cd_pagcon_pag = :cd_pagcon_pag, cd_mov_concor = :cd_mov_concor,
       plano = CAST(:plano AS jsonb), erro = :erro, concluido_em = now()
 WHERE id = :id
""")

SQL_DESCARTAR_BAIXA = text('DELETE FROM api_prontocardio.contas_pagar_baixas WHERE id = :id')

SQL_LINHA_EXTRATO = text("""
SELECT l.id, l.data, l.historico, l.documento, l.valor, l.repetida, l.extrato_id,
       e.cd_con_cor, e.cd_multi_empresa, e.nome_arquivo
  FROM api_prontocardio.contas_pagar_extrato_linhas l
  JOIN api_prontocardio.contas_pagar_extratos e ON e.id = l.extrato_id
 WHERE l.id = :id
""")

SQL_LINHAS_SUGERIDAS = text("""
SELECT l.id, l.data, l.historico, l.documento, l.valor, l.extrato_id, e.cd_con_cor, e.nome_arquivo
  FROM api_prontocardio.contas_pagar_extrato_linhas l
  JOIN api_prontocardio.contas_pagar_extratos e ON e.id = l.extrato_id
 WHERE e.cd_con_cor = ANY(:contas)
   AND l.valor = :valor
   AND NOT l.repetida
   AND l.data BETWEEN :inicio AND :fim
 ORDER BY l.data, l.id
""")

SQL_LINHAS_USADAS = text("""
SELECT extrato_linha_id FROM api_prontocardio.contas_pagar_baixas
 WHERE status IN ('em_andamento', 'registrada') AND extrato_linha_id = ANY(:ids)
""")

FROM_PARCELAS = """
  FROM dbamv.itcon_pag i
  JOIN dbamv.con_pag c ON c.cd_con_pag = i.cd_con_pag
  LEFT JOIN dbamv.fornecedor f ON f.cd_fornecedor = c.cd_fornecedor
"""

SELECT_PARCELAS = """
SELECT i.cd_itcon_pag AS cd_itcon_pag, i.cd_con_pag AS cd_con_pag, i.nr_parcela AS nr_parcela,
       i.dt_vencimento AS dt_vencimento, i.vl_duplicata AS vl_duplicata,
       NVL(i.vl_soma_pago, 0) AS vl_soma_pago, i.tp_quitacao AS tp_quitacao,
       i.cd_itcon_pag_estorno AS cd_itcon_pag_estorno, i.cd_status AS cd_status,
       c.cd_fornecedor AS cd_fornecedor,
       DECODE(c.cd_fornecedor, NULL, c.ds_fornecedor, f.nm_fornecedor) AS nm_fornecedor,
       f.nr_cgc_cpf AS cnpj_fornecedor, c.nr_documento AS nr_documento, c.ds_con_pag AS ds_con_pag,
       c.cd_tip_doc AS cd_tip_doc, c.cd_multi_empresa AS cd_multi_empresa,
       (SELECT MAX(l.cd_lote_pgto) FROM dbamv.lote_pgto_itcon_pag l
         WHERE l.cd_itcon_pag = i.cd_itcon_pag AND NVL(l.sn_rejeitada_rem, 'N') = 'N') AS cd_lote_pgto,
       (SELECT MAX(r.cd_lote_remessa) FROM dbamv.lote_rem_itcon_pag r
         WHERE r.cd_itcon_pag = i.cd_itcon_pag AND NVL(r.sn_rejeitada, 'N') = 'N') AS cd_lote_remessa,
       (SELECT MAX(p.dt_pagamento) FROM dbamv.pagcon_pag p WHERE p.cd_itcon_pag = i.cd_itcon_pag) AS ultimo_pagamento
""" + FROM_PARCELAS

SQL_PARCELAS_DOS_TITULOS = text(SELECT_PARCELAS + ' WHERE i.cd_con_pag IN :titulos').bindparams(
    bindparam('titulos', expanding=True))
SQL_PARCELA = text(SELECT_PARCELAS + ' WHERE i.cd_itcon_pag = :parcela')

# Totais da lista de pendentes; "bloqueadas" segue bloqueio_da_parcela (baixa só pelo Soul MV).
SQL_RESUMO_PENDENTES = """
SELECT COUNT(*) AS quantidade,
       SUM(i.vl_duplicata - NVL(i.vl_soma_pago, 0)) AS valor,
       SUM(CASE WHEN i.dt_vencimento < :hoje THEN 1 ELSE 0 END) AS vencidas,
       SUM(CASE WHEN i.dt_vencimento < :hoje THEN i.vl_duplicata - NVL(i.vl_soma_pago, 0) ELSE 0 END) AS valor_vencido,
       SUM(CASE WHEN NVL(i.vl_soma_pago, 0) > 0 OR i.cd_status IS NOT NULL
                  OR EXISTS (SELECT 1 FROM dbamv.lote_pgto_itcon_pag l
                              WHERE l.cd_itcon_pag = i.cd_itcon_pag AND NVL(l.sn_rejeitada_rem, 'N') = 'N')
                  OR EXISTS (SELECT 1 FROM dbamv.lote_rem_itcon_pag r
                              WHERE r.cd_itcon_pag = i.cd_itcon_pag AND NVL(r.sn_rejeitada, 'N') = 'N')
                THEN 1 ELSE 0 END) AS bloqueadas"""

FROM_PAGAMENTOS = """
  FROM dbamv.pagcon_pag p
  JOIN dbamv.itcon_pag i ON i.cd_itcon_pag = p.cd_itcon_pag
  JOIN dbamv.con_pag c ON c.cd_con_pag = i.cd_con_pag
  LEFT JOIN dbamv.fornecedor f ON f.cd_fornecedor = c.cd_fornecedor
  LEFT JOIN dbamv.con_cor cc ON cc.cd_con_cor = p.cd_con_cor
  LEFT JOIN dbamv.processo pr ON pr.cd_processo = p.cd_processo AND pr.cd_multi_empresa = p.cd_multi_empresa
"""

SELECT_PAGAMENTOS = """
SELECT p.cd_pagcon_pag AS cd_pagcon_pag, p.cd_itcon_pag AS cd_itcon_pag, p.dt_pagamento AS dt_pagamento,
       p.vl_pago AS vl_pago, NVL(p.vl_acrescimo, 0) AS vl_acrescimo, NVL(p.vl_desconto, 0) AS vl_desconto,
       p.tp_pagamento AS tp_pagamento, pr.ds_processo AS forma, p.cd_con_cor AS cd_con_cor, cc.ds_con_cor AS ds_con_cor,
       p.ds_pagcon_pag AS ds_pagcon_pag, i.cd_con_pag AS cd_con_pag, i.nr_parcela AS nr_parcela,
       i.dt_vencimento AS dt_vencimento, c.cd_fornecedor AS cd_fornecedor,
       DECODE(c.cd_fornecedor, NULL, c.ds_fornecedor, f.nm_fornecedor) AS nm_fornecedor,
       c.nr_documento AS nr_documento, c.cd_multi_empresa AS cd_multi_empresa,
       (SELECT MIN(m.cd_mov_concor) FROM dbamv.mov_concor m WHERE m.cd_pagcon_pag = p.cd_pagcon_pag) AS cd_mov_concor"""




class BaixaInput(BaseModel):
    cd_itcon_pag: int = Field(gt=0)
    cd_con_cor: int = Field(gt=0)
    dt_pagamento: date
    vl_acrescimo: Decimal = Field(default=Decimal('0'), ge=0, max_digits=15, decimal_places=2)
    vl_desconto: Decimal = Field(default=Decimal('0'), ge=0, max_digits=15, decimal_places=2)
    extrato_linha_id: int | None = Field(default=None, gt=0)


class RegistrarBaixaInput(BaixaInput):
    assinatura: str = Field(min_length=8, max_length=64)


def _acesso_financeiro(usuario) -> None:
    if not _gestor(usuario):
        raise HTTPException(HTTPStatus.FORBIDDEN, 'Só o financeiro registra baixas.')


def _dia(valor) -> date | None:
    return valor.date() if hasattr(valor, 'date') and callable(valor.date) else valor


def _dec(valor) -> Decimal:
    return Decimal(str(valor or '0')).quantize(Decimal('0.01'))


def titulos_importados(session) -> dict[int, dict]:
    """Títulos que o Receita Certa importou e não desfez, por CD_CON_PAG."""
    if not session.execute(boletos_rota.SQL_TABELA_IMPORTACOES).scalar_one():
        return {}
    return {int(r['cd_con_pag']): dict(r) for r in session.execute(SQL_TITULOS_IMPORTADOS).mappings().all()}


def _em_lotes(titulos: list[int]):
    for inicio in range(0, len(titulos), LOTE_ORACLE):
        yield titulos[inicio:inicio + LOTE_ORACLE]


def parcelas_dos_titulos(oracle, titulos: list[int]) -> list[dict]:
    resultado = []
    for lote in _em_lotes(sorted(set(titulos))):
        resultado += [dict(p) for p in read_payables_rows(oracle, SQL_PARCELAS_DOS_TITULOS, {'titulos': lote})]
    return resultado


def situacao_dos_titulos(oracle, titulos: list[int]) -> dict[int, dict]:
    """Quantas parcelas de cada título estão quitadas no MV (etapa "Paga" da Conferência)."""
    situacao: dict[int, dict] = {}
    for p in parcelas_dos_titulos(oracle, titulos) if titulos else []:
        if p['cd_itcon_pag_estorno'] is not None:
            continue
        item = situacao.setdefault(int(p['cd_con_pag']), {'parcelas': 0, 'quitadas': 0, 'ultimo_pagamento': None})
        item['parcelas'] += 1
        if (p['tp_quitacao'] or '') == 'Q':
            item['quitadas'] += 1
        pagamento = _dia(p['ultimo_pagamento'])
        if pagamento and (item['ultimo_pagamento'] is None or pagamento > item['ultimo_pagamento']):
            item['ultimo_pagamento'] = pagamento
    return situacao


def bloqueio_da_parcela(parcela: dict) -> str | None:
    """Motivo para a parcela não ser baixada pelo Receita Certa (a tela mostra e desabilita)."""
    if parcela['cd_lote_pgto'] is not None:
        return f'Em lote de pagamento {parcela["cd_lote_pgto"]}: baixe pelo lote no Soul MV.'
    if parcela['cd_lote_remessa'] is not None:
        return f'Em remessa bancária {parcela["cd_lote_remessa"]}: baixe pelo retorno no Soul MV.'
    if _dec(parcela['vl_soma_pago']) > 0:
        return 'Com pagamento parcial no MV: termine pelo Soul MV.'
    if parcela['cd_status'] is not None:
        return f'Status {parcela["cd_status"]} no MV: baixe pelo Soul MV.'
    return None


def _contem(texto, busca: str | None) -> bool:
    return not busca or busca.casefold() in str(texto or '').casefold()


def _lista_inteiros(coluna: str, valores, *, negar: bool = False) -> str:
    """``coluna IN (1, 2, ...)`` em blocos de até 900; os valores são inteiros nossos (convertidos com int)."""
    blocos = [', '.join(str(int(v)) for v in lote) for lote in _em_lotes(sorted({int(v) for v in valores}))]
    if negar:
        return '(' + ' AND '.join(f'{coluna} NOT IN ({b})' for b in blocos) + ')'
    return '(' + ' OR '.join(f'{coluna} IN ({b})' for b in blocos) + ')'


def _busca(texto: str | None) -> str | None:
    """Texto de busca para LIKE, sem curingas digitados pelo usuário."""
    limpo = ' '.join((texto or '').replace('%', ' ').replace('_', ' ').split()).upper()
    return f'%{limpo}%' if limpo else None


def _filtro_fornecedor_documento(where: list[str], binds: dict, fornecedor: str | None, documento: str | None,
                                 titulos: dict[int, dict]) -> None:
    if _busca(fornecedor):
        condicoes = ['UPPER(DECODE(c.cd_fornecedor, NULL, c.ds_fornecedor, f.nm_fornecedor)) LIKE :fornecedor']
        binds['fornecedor'] = _busca(fornecedor)
        digitos = somente_digitos(fornecedor or '')
        if len(digitos) >= MIN_DIGITOS_CNPJ:
            condicoes.append("REGEXP_REPLACE(f.nr_cgc_cpf, '[^0-9]', '') LIKE :fornecedor_cnpj")
            binds['fornecedor_cnpj'] = f'%{digitos}%'
        where.append('(' + ' OR '.join(condicoes) + ')')
    if _busca(documento):
        condicoes = ['UPPER(c.nr_documento) LIKE :documento']
        binds['documento'] = _busca(documento)
        if documento.strip().isdigit():
            condicoes.append('c.cd_con_pag = :documento_titulo')
            binds['documento_titulo'] = int(documento.strip())
        nfse = [cd for cd, nota in titulos.items() if documento.strip() in str(nota['numero_nfse'])]
        if nfse:
            condicoes.append(_lista_inteiros('c.cd_con_pag', nfse))
        where.append('(' + ' OR '.join(condicoes) + ')')


def _filtro_origem(where: list[str], coluna: str, origem: str, ids_receita_certa) -> bool:
    """Restringe à origem pedida. Falso quando não pode haver resultado."""
    if origem == 'receita_certa':
        if not ids_receita_certa:
            return False
        where.append(_lista_inteiros(coluna, ids_receita_certa))
    elif origem == 'mv' and ids_receita_certa:
        where.append(_lista_inteiros(coluna, ids_receita_certa, negar=True))
    return True


def _nota(titulos: dict[int, dict], cd_con_pag) -> dict:
    nota = titulos.get(int(cd_con_pag)) or {}
    return {'prestador_cnpj': nota.get('prestador_cnpj'), 'numero_nfse': nota.get('numero_nfse'),
            'origem': 'receita_certa' if nota else 'mv'}


@router.get('/pendentes')
def listar_pendentes(
    usuario: AcessoFila,
    session: SessionPostgres,
    oracle: SessionOracle,
    cd_multi_empresa: int | None = None,
    vencimento_de: Annotated[date | None, Query()] = None,
    vencimento_ate: Annotated[date | None, Query()] = None,
    fornecedor: Annotated[str | None, Query(max_length=120)] = None,
    documento: Annotated[str | None, Query(max_length=60)] = None,
    origem: Literal['todas', 'receita_certa', 'mv'] = 'todas',
    pagina: Annotated[int, Query(ge=1)] = 1,
    por_pagina: Annotated[int, Query(ge=1, le=MAX_POR_PAGINA)] = POR_PAGINA,
):
    """Parcelas em aberto no Contas a Pagar do MV (todas, lançadas pelo Receita Certa ou direto no MV)."""
    _acesso_financeiro(usuario)
    titulos = titulos_importados(session)
    hoje = boletos_rota._agora_local().date()
    where = ["NVL(i.tp_quitacao, 'X') <> 'Q'", 'i.cd_itcon_pag_estorno IS NULL',
             'i.vl_duplicata - NVL(i.vl_soma_pago, 0) > 0']
    binds: dict = {'hoje': hoje}
    if cd_multi_empresa is not None:
        where.append('c.cd_multi_empresa = :empresa')
        binds['empresa'] = cd_multi_empresa
    if vencimento_de:
        where.append('i.dt_vencimento >= :vencimento_de')
        binds['vencimento_de'] = vencimento_de
    if vencimento_ate:
        where.append('i.dt_vencimento < :vencimento_ate')
        binds['vencimento_ate'] = vencimento_ate + timedelta(days=1)
    _filtro_fornecedor_documento(where, binds, fornecedor, documento, titulos)
    vazio = {'hoje': hoje, 'pagina': pagina, 'por_pagina': por_pagina, 'itens': [],
             'resumo': {'quantidade': 0, 'valor': Decimal('0'), 'vencidas': 0, 'valor_vencido': Decimal('0'), 'bloqueadas': 0}}
    if not _filtro_origem(where, 'c.cd_con_pag', origem, titulos):
        return vazio
    condicao = ' WHERE ' + ' AND '.join(where)
    resumo = dict(next(iter(read_payables_rows(oracle, text(SQL_RESUMO_PENDENTES + FROM_PARCELAS + condicao), binds))))
    ids = [int(r['cd_itcon_pag']) for r in read_payables_rows(oracle, text(
        'SELECT i.cd_itcon_pag AS cd_itcon_pag' + FROM_PARCELAS + condicao
        + ' ORDER BY i.dt_vencimento, i.cd_itcon_pag OFFSET :inicio ROWS FETCH NEXT :limite ROWS ONLY'),
        {**binds, 'inicio': (pagina - 1) * por_pagina, 'limite': por_pagina})]
    parcelas = {int(p['cd_itcon_pag']): dict(p) for p in read_payables_rows(
        oracle, text(SELECT_PARCELAS + ' WHERE ' + _lista_inteiros('i.cd_itcon_pag', ids)), {})} if ids else {}
    itens = []
    for cd in ids:
        p = parcelas.get(cd)
        if p is None:
            continue
        vencimento = _dia(p['dt_vencimento'])
        bloqueio = bloqueio_da_parcela(p)
        itens.append({
            'cd_itcon_pag': cd,
            'cd_con_pag': int(p['cd_con_pag']),
            'nr_parcela': p['nr_parcela'],
            'dt_vencimento': vencimento,
            'dias_para_vencer': (vencimento - hoje).days if vencimento else None,
            'vl_duplicata': _dec(p['vl_duplicata']),
            'saldo': _dec(p['vl_duplicata']) - _dec(p['vl_soma_pago']),
            'cd_fornecedor': p['cd_fornecedor'],
            'nm_fornecedor': p['nm_fornecedor'],
            'cnpj_fornecedor': p.get('cnpj_fornecedor'),
            'nr_documento': p['nr_documento'],
            'ds_con_pag': p.get('ds_con_pag'),
            'cd_tip_doc': p.get('cd_tip_doc'),
            'cd_multi_empresa': p['cd_multi_empresa'],
            **_nota(titulos, p['cd_con_pag']),
            'bloqueio': bloqueio,
            'pode_baixar': bloqueio is None,
        })
    return {
        **vazio,
        'resumo': {
            'quantidade': int(resumo['quantidade'] or 0),
            'valor': _dec(resumo['valor']),
            'vencidas': int(resumo['vencidas'] or 0),
            'valor_vencido': _dec(resumo['valor_vencido']),
            'bloqueadas': int(resumo['bloqueadas'] or 0),
        },
        'itens': itens,
    }


def _parcela(session, oracle, cd_itcon_pag: int) -> tuple[dict, dict | None]:
    """A parcela no MV e, se o título foi importado pelo Receita Certa, o registro da importação."""
    parcela = next(iter(read_payables_rows(oracle, SQL_PARCELA, {'parcela': cd_itcon_pag})), None)
    if parcela is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, 'Parcela não encontrada no MV.')
    return dict(parcela), titulos_importados(session).get(int(parcela['cd_con_pag']))


def _linhas_usadas(session, ids: list[int]) -> set[int]:
    if not ids or not session.execute(SQL_TABELA_BAIXAS).scalar_one():
        return set()
    return {int(r[0]) for r in session.execute(SQL_LINHAS_USADAS, {'ids': ids}).all()}


@router.get('/parcelas/{cd_itcon_pag}/opcoes')
def opcoes_da_baixa(cd_itcon_pag: int, usuario: AcessoFila, session: SessionPostgres, oracle: SessionOracle):
    """Contas correntes da empresa (a mais usada primeiro) e débitos do extrato com o valor da parcela."""
    _acesso_financeiro(usuario)
    parcela, nota = _parcela(session, oracle, cd_itcon_pag)
    empresa = int(parcela['cd_multi_empresa'])
    contas = sorted((c for c in contas_mv(oracle) if int(c['cd_multi_empresa']) == empresa),
                    key=lambda c: (-int(c['baixas_recentes'] or 0), int(c['cd_con_cor'])))
    saldo = _dec(parcela['vl_duplicata']) - _dec(parcela['vl_soma_pago'])
    vencimento = _dia(parcela['dt_vencimento'])
    sugeridas = []
    if contas and vencimento:
        linhas = [dict(linha) for linha in session.execute(SQL_LINHAS_SUGERIDAS, {
            'contas': [int(c['cd_con_cor']) for c in contas], 'valor': -saldo,
            'inicio': vencimento - timedelta(days=DIAS_ANTES_VENCIMENTO),
            'fim': vencimento + timedelta(days=DIAS_DEPOIS_VENCIMENTO),
        }).mappings().all()]
        usadas = _linhas_usadas(session, [int(linha['id']) for linha in linhas])
        nomes = {int(c['cd_con_cor']): c['ds_con_cor'] for c in contas}
        sugeridas = [{**linha, 'valor': -_dec(linha['valor']), 'ds_con_cor': nomes.get(int(linha['cd_con_cor'])),
                      'dias': (_dia(linha['data']) - vencimento).days}
                     for linha in linhas if int(linha['id']) not in usadas]
        sugeridas.sort(key=lambda linha: (abs(linha['dias']), linha['id']))
    return {
        'parcela': {
            'cd_itcon_pag': cd_itcon_pag, 'cd_con_pag': int(parcela['cd_con_pag']), 'nr_parcela': parcela['nr_parcela'],
            'dt_vencimento': vencimento, 'saldo': saldo, 'nm_fornecedor': parcela['nm_fornecedor'],
            'nr_documento': parcela['nr_documento'], 'cd_multi_empresa': empresa,
            'prestador_cnpj': (nota or {}).get('prestador_cnpj'), 'numero_nfse': (nota or {}).get('numero_nfse'),
            'origem': 'receita_certa' if nota else 'mv',
            'bloqueio': bloqueio_da_parcela(parcela),
        },
        'contas': [{k: c[k] for k in ('cd_con_cor', 'ds_con_cor', 'cd_banco', 'cd_agencia', 'nr_conta', 'baixas_recentes')}
                   for c in contas],
        'linhas_extrato': sugeridas,
        'hoje': boletos_rota._agora_local().date(),
    }


def _conferir_linha_extrato(session, dados: BaixaInput, vl_pago: Decimal | None) -> list[str]:
    """A linha do extrato precisa ser o próprio débito: mesma conta, data e valor."""
    if dados.extrato_linha_id is None:
        return []
    linha = session.execute(SQL_LINHA_EXTRATO, {'id': dados.extrato_linha_id}).mappings().first()
    if linha is None:
        return ['A linha do extrato não existe mais.']
    problemas = []
    if linha['repetida']:
        problemas.append('Esta linha do extrato repete outra; use a linha original.')
    if linha['cd_con_cor'] is None or int(linha['cd_con_cor']) != dados.cd_con_cor:
        problemas.append('A linha do extrato é de outra conta corrente.')
    if _dia(linha['data']) != dados.dt_pagamento:
        problemas.append(f'O débito do extrato é de {_dia(linha["data"]):%d/%m/%Y}; use a mesma data no pagamento.')
    if vl_pago is not None and -_dec(linha['valor']) != vl_pago:
        problemas.append(f'O débito do extrato é de R$ {-_dec(linha["valor"]):.2f}; o pagamento é de R$ {vl_pago:.2f}.')
    if _linhas_usadas(session, [dados.extrato_linha_id]):
        problemas.append('Esta linha do extrato já foi usada em outra baixa.')
    return problemas


def _simular(cursor, session, dados: BaixaInput, parcela: dict, *, travar: bool = False) -> dict:
    resultado = simular_baixa(
        cursor, cd_itcon_pag=dados.cd_itcon_pag, cd_con_pag_esperado=int(parcela['cd_con_pag']),
        cd_con_cor=dados.cd_con_cor, dt_pagamento=dados.dt_pagamento, vl_acrescimo=dados.vl_acrescimo,
        vl_desconto=dados.vl_desconto, hoje=boletos_rota._agora_local().date(), travar=travar,
    )
    problemas = _conferir_linha_extrato(session, dados, (resultado.get('valores') or {}).get('vl_pago'))
    if problemas:
        resultado['pendencias'] += problemas
        resultado['apta'] = False
    return resultado


def _preparar(dados: BaixaInput, usuario, session, oracle) -> tuple[dict, dict | None, dict]:
    _acesso_financeiro(usuario)
    parcela, nota = _parcela(session, oracle, dados.cd_itcon_pag)
    vinculo = _vinculo(session, usuario.id)
    if not vinculo['pode_gravar_no_mv']:
        raise HTTPException(HTTPStatus.PRECONDITION_FAILED, 'Entre com o seu login MV antes.')
    return parcela, nota, vinculo


@router.post('/simulacao')
def simular(dados: BaixaInput, usuario: AcessoFila, session: SessionPostgres, oracle: SessionOracle, config: Config):
    """O que a baixa gravaria no MV e o que a impede. Não grava nada."""
    parcela, nota, vinculo = _preparar(dados, usuario, session, oracle)
    with boletos_rota._sessao(vinculo, usuario, config) as conexao:
        try:
            resultado = _simular(conexao.cursor(), session, dados, parcela)
        finally:
            conexao.rollback()  # a simulação nunca grava
    return {'simulacao': True, 'gravacao_habilitada': bool(config.CP_BAIXA_MV_HABILITADA),
            'usuario_mv': vinculo['cd_usuario_mv'], 'nfse': {k: nota[k] for k in ('prestador_cnpj', 'numero_nfse')} if nota else None,
            **resultado}


@router.post('')
def registrar(dados: RegistrarBaixaInput, usuario: AcessoFila, session: SessionPostgres,
              oracle: SessionOracle, config: Config):
    """Grava a baixa no MV (PAGCON_PAG + MOV_CONCOR) com o login MV do operador.

    Refaz a simulação na mesma transação, com a parcela travada. Só grava se
    nada mudou desde o que o operador conferiu (assinatura). Qualquer erro
    desfaz tudo no MV.
    """
    if not config.CP_BAIXA_MV_HABILITADA:
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, 'A baixa no MV está desligada (CP_BAIXA_MV_HABILITADA).')
    parcela, nota, vinculo = _preparar(dados, usuario, session, oracle)
    for ddl in DDL_BAIXAS:
        session.execute(text(ddl))
    try:
        registro = session.execute(SQL_INICIAR_BAIXA, {
            'importacao_id': (nota or {}).get('importacao_id'), 'cnpj': (nota or {}).get('prestador_cnpj'),
            'numero': (nota or {}).get('numero_nfse'),
            'empresa': parcela['cd_multi_empresa'], 'cd_con_pag': int(parcela['cd_con_pag']),
            'cd_itcon_pag': dados.cd_itcon_pag, 'cd_con_cor': dados.cd_con_cor, 'dt_pagamento': dados.dt_pagamento,
            'vl_acrescimo': dados.vl_acrescimo, 'vl_desconto': dados.vl_desconto,
            'extrato_linha_id': dados.extrato_linha_id, 'usuario_id': usuario.id,
            'login': vinculo['cd_usuario_mv'], 'assinatura': dados.assinatura,
        }).scalar_one()
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(HTTPStatus.CONFLICT, 'Esta parcela (ou esta linha do extrato) já foi baixada ou está sendo baixada agora.') from exc

    resultado = None
    with boletos_rota._sessao(vinculo, usuario, config) as conexao:
        try:
            cursor = conexao.cursor()
            resultado = _simular(cursor, session, dados, parcela, travar=True)
            if not resultado['apta']:
                raise HTTPException(HTTPStatus.CONFLICT, 'A parcela deixou de estar apta: ' + ' '.join(resultado['pendencias']))
            if resultado['assinatura'] != dados.assinatura:
                raise HTTPException(HTTPStatus.CONFLICT, 'Os dados mudaram desde a simulação. Simule de novo e confira antes de baixar.')
            ids = executar_baixa(cursor, resultado)
            conexao.commit()
        except HTTPException:
            conexao.rollback()
            session.execute(SQL_DESCARTAR_BAIXA, {'id': registro})
            session.commit()
            raise
        except Exception as exc:
            conexao.rollback()
            erro = str(exc) if isinstance(exc, BaixaFalhou) else boletos_rota.mensagem_oracle(exc)
            logger.warning('Baixa MV da parcela %s desfeita: %s', dados.cd_itcon_pag, erro)
            session.execute(SQL_CONCLUIR_BAIXA, {
                'id': registro, 'status': 'erro', 'nr_parcela': parcela['nr_parcela'], 'vl_saldo': None, 'vl_pago': None,
                'cd_pagcon_pag': None, 'cd_mov_concor': None,
                'plano': json.dumps(jsonable_encoder(resultado)) if resultado else None, 'erro': erro})
            session.commit()
            raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, f'O MV recusou a baixa; nada foi gravado. {erro}') from exc

    valores = resultado['valores']
    session.execute(SQL_CONCLUIR_BAIXA, {
        'id': registro, 'status': 'registrada', 'nr_parcela': parcela['nr_parcela'], 'vl_saldo': valores['saldo'],
        'vl_pago': valores['vl_pago'], 'cd_pagcon_pag': ids['cd_pagcon_pag'], 'cd_mov_concor': ids['cd_mov_concor'],
        'plano': json.dumps(jsonable_encoder(resultado)), 'erro': None})
    session.commit()
    return {'registrada': True, 'cd_usuario_mv': vinculo['cd_usuario_mv'], 'cd_itcon_pag': dados.cd_itcon_pag,
            'cd_pagcon_pag': ids['cd_pagcon_pag'], 'cd_mov_concor': ids['cd_mov_concor'], 'vl_pago': valores['vl_pago'],
            'nfse': {k: nota[k] for k in ('prestador_cnpj', 'numero_nfse')} if nota else None}


@router.get('')
def pesquisar(
    usuario: AcessoFila,
    session: SessionPostgres,
    oracle: SessionOracle,
    desde: Annotated[date | None, Query()] = None,
    ate: Annotated[date | None, Query()] = None,
    fornecedor: Annotated[str | None, Query(max_length=120)] = None,
    documento: Annotated[str | None, Query(max_length=60)] = None,
    cd_con_cor: int | None = None,
    cd_multi_empresa: int | None = None,
    origem: Literal['todas', 'receita_certa', 'soul_mv'] = 'todas',
    pagina: Annotated[int, Query(ge=1)] = 1,
    por_pagina: Annotated[int, Query(ge=1, le=MAX_POR_PAGINA)] = POR_PAGINA,
):
    """Todas as baixas do Contas a Pagar do MV no período, feitas pelo Receita Certa ou pelo Soul MV."""
    _acesso_financeiro(usuario)
    ate = ate or boletos_rota._agora_local().date()
    desde = desde or ate - timedelta(days=DIAS_PESQUISA_PADRAO)
    if ate < desde or (ate - desde).days > MAX_DIAS_PESQUISA:
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, f'Informe um período de até {MAX_DIAS_PESQUISA} dias.')
    titulos = titulos_importados(session)
    registradas = {}
    if session.execute(SQL_TABELA_BAIXAS).scalar_one():
        registradas = {int(r['cd_pagcon_pag']): dict(r) for r in session.execute(SQL_BAIXAS_REGISTRADAS).mappings().all()
                       if r['cd_pagcon_pag'] is not None}
    where = ['p.dt_pagamento >= :desde', 'p.dt_pagamento < :ate']
    binds: dict = {'desde': desde, 'ate': ate + timedelta(days=1)}
    if cd_con_cor is not None:
        where.append('p.cd_con_cor = :conta')
        binds['conta'] = cd_con_cor
    if cd_multi_empresa is not None:
        where.append('c.cd_multi_empresa = :empresa')
        binds['empresa'] = cd_multi_empresa
    _filtro_fornecedor_documento(where, binds, fornecedor, documento, titulos)
    vazio = {'desde': desde, 'ate': ate, 'pagina': pagina, 'por_pagina': por_pagina, 'itens': [],
             'resumo': {'quantidade': 0, 'valor': Decimal('0'), 'receita_certa': 0, 'soul_mv': 0}}
    if not _filtro_origem(where, 'p.cd_pagcon_pag', 'mv' if origem == 'soul_mv' else origem, registradas):
        return vazio
    condicao = ' WHERE ' + ' AND '.join(where)
    pelo_rc = (f'SUM(CASE WHEN {_lista_inteiros("p.cd_pagcon_pag", registradas)} THEN 1 ELSE 0 END)'
               if registradas else '0')
    resumo = dict(next(iter(read_payables_rows(oracle, text(
        f'SELECT COUNT(*) AS quantidade, SUM(p.vl_pago) AS valor, {pelo_rc} AS receita_certa'
        + FROM_PAGAMENTOS + condicao), binds))))
    linhas = read_payables_rows(oracle, text(
        SELECT_PAGAMENTOS + FROM_PAGAMENTOS + condicao
        + ' ORDER BY p.dt_pagamento DESC, p.cd_pagcon_pag DESC OFFSET :inicio ROWS FETCH NEXT :limite ROWS ONLY'),
        {**binds, 'inicio': (pagina - 1) * por_pagina, 'limite': por_pagina})
    itens = []
    for linha in linhas:
        p = dict(linha)
        receita_certa = registradas.get(int(p['cd_pagcon_pag']))
        itens.append({
            **{k: p[k] for k in ('cd_pagcon_pag', 'cd_itcon_pag', 'cd_con_pag', 'nr_parcela', 'cd_con_cor', 'ds_con_cor',
                                 'ds_pagcon_pag', 'cd_fornecedor', 'nm_fornecedor', 'nr_documento', 'cd_multi_empresa',
                                 'cd_mov_concor', 'tp_pagamento')},
            'dt_pagamento': _dia(p['dt_pagamento']),
            'dt_vencimento': _dia(p['dt_vencimento']),
            'vl_pago': _dec(p['vl_pago']),
            'vl_acrescimo': _dec(p['vl_acrescimo']),
            'vl_desconto': _dec(p['vl_desconto']),
            'forma': (p['forma'] or '').strip() or f'Tipo {p["tp_pagamento"]}',
            **{k: v for k, v in _nota(titulos, p['cd_con_pag']).items() if k != 'origem'},
            'titulo_receita_certa': int(p['cd_con_pag']) in titulos,
            'origem': 'receita_certa' if receita_certa else 'soul_mv',
            'cd_usuario_mv': receita_certa['cd_usuario_mv'] if receita_certa else None,
            'registrada_por_nome': receita_certa['registrada_por_nome'] if receita_certa else None,
            'extrato_linha_id': receita_certa['extrato_linha_id'] if receita_certa else None,
        })
    quantidade = int(resumo['quantidade'] or 0)
    pelo_receita_certa = int(resumo['receita_certa'] or 0)
    return {
        **vazio,
        'resumo': {'quantidade': quantidade, 'valor': _dec(resumo['valor']),
                   'receita_certa': pelo_receita_certa, 'soul_mv': quantidade - pelo_receita_certa},
        'itens': itens,
    }
