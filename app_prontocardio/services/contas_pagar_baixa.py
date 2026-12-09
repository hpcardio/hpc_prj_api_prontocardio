# ruff: noqa: E501
"""Baixa de parcela no MV por débito em conta, como a tela O_PAG.

Só para títulos importados pelo Receita Certa e só débito em conta
(``TP_PAGAMENTO = '5'``); cheque e borderô continuam no Soul MV.

A gravação replica a O_PAG (captura de 16/11/2026, ver
``FINANCEIRO/telas_financeira_mv/O_PAG``) e as 1.559 baixas por débito em
conta de nov-dez/2026:

1. ``SEQ_PAGCON_PAG`` e ``INSERT PAGCON_PAG``. As triggers da tabela quitam a
   parcela (``ITCON_PAG``), copiam o rateio (``RAT_PAGCON_PAG``) e gravam o log
   (``LOG_CON_PAG_CON_REC``) com o usuário da sessão.
2. ``SEQ_MOV_CONCOR`` e ``INSERT MOV_CONCOR``, que é o débito na conta corrente.

Tudo roda na sessão MV do operador (``RC_PROXY[login]``), em uma transação. As
funções deste módulo não fazem commit nem rollback.
"""

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal

from app_prontocardio.services.contas_pagar_importacao import (
    SQL_ATRIBUI_EMPRESA,
    ImportacaoFalhou,
    linhas,
)

TP_PAGAMENTO_DEBITO = '5'
ESTRUTURAL_PAGAMENTO = '1.2.2.1.5'  # Pagamentos > Débito C/C
ESTRUTURAL_MOVIMENTO = '1.6.1.1.3.4'  # Movimentação bancária > Débito C/C
MOEDA_NACIONAL = 'R$'
PREFIXO_MOVIMENTO = 'PAGTO DEBITO EM C/C - '
TAMANHO_DS_MOVIMENTO_PADRAO = 50
TAMANHO_DS_PAGAMENTO = 300
TAMANHO_DOCUMENTO_MOVIMENTO = 20
DIAS_PAGAMENTO_ANTIGO = 30
CENTAVO = Decimal('0.01')


class BaixaFalhou(ImportacaoFalhou):
    """Erro na gravação da baixa; quem chamou desfaz a transação."""


SQL_PARCELA = """/* rc:baixa_parcela */
select i.cd_itcon_pag, i.cd_con_pag, i.nr_parcela, i.dt_vencimento, i.vl_duplicata,
       nvl(i.vl_soma_pago, 0) as vl_soma_pago, i.tp_quitacao, i.cd_status, i.cd_itcon_pag_estorno,
       c.cd_fornecedor, decode(c.cd_fornecedor, null, c.ds_fornecedor, f.nm_fornecedor) as nm_fornecedor,
       c.nr_documento, c.ds_con_pag, c.cd_tip_doc, t.ds_tip_doc, c.nr_ncf, c.cd_multi_empresa
  from dbamv.itcon_pag i
  join dbamv.con_pag c on c.cd_con_pag = i.cd_con_pag
  left join dbamv.fornecedor f on f.cd_fornecedor = c.cd_fornecedor
  left join dbamv.tip_doc t on t.cd_tip_doc = c.cd_tip_doc
 where i.cd_itcon_pag = :parcela"""
# Trava a parcela durante a gravação. Se outra pessoa estiver com ela aberta
# para pagamento no Soul MV, o Oracle devolve ORA-00054.
SQL_TRAVAR_PARCELA = """/* rc:baixa_travar */
select cd_itcon_pag from dbamv.itcon_pag where cd_itcon_pag = :parcela for update nowait"""
SQL_PAGAMENTOS = """/* rc:baixa_pagamentos */
select count(*) as qt from dbamv.pagcon_pag where cd_itcon_pag = :parcela"""
SQL_LOTES = """/* rc:baixa_lotes */
select 'lote de pagamento ' || l.cd_lote_pgto as motivo
  from dbamv.lote_pgto_itcon_pag l
 where l.cd_itcon_pag = :parcela and nvl(l.sn_rejeitada_rem, 'N') = 'N'
union all
select 'remessa bancária ' || r.cd_lote_remessa
  from dbamv.lote_rem_itcon_pag r
 where r.cd_itcon_pag = :parcela and nvl(r.sn_rejeitada, 'N') = 'N'"""
SQL_CONTA = """/* rc:baixa_conta */
select cd_con_cor, ds_con_cor, cd_multi_empresa, nvl(sn_ativo, 'S') as sn_ativo
  from dbamv.con_cor where cd_con_cor = :conta"""
SQL_PROCESSO = """/* rc:baixa_processo */
select cd_processo, ds_complemento from dbamv.processo
 where cd_multi_empresa = :empresa and cd_estrutural = :estrutural"""
SQL_LANCAMENTO = """/* rc:baixa_lancamento */
select l.cd_lan_concor, l.ds_lan_concor
  from dbamv.lan_concor l, dbamv.config_financ cf
 where l.cd_lan_concor = cf.cd_lanc_debito_conta and cf.cd_multi_empresa = :empresa"""
SQL_MOEDA = """/* rc:baixa_moeda */
select cd_moeda from dbamv.multi_empresas where cd_multi_empresa = :empresa"""
SQL_NOTAS_CREDITO = """/* rc:baixa_notas_credito */
select count(*) as qt from dbamv.nota_credito_debito_fnfi n
 where n.cd_fornecedor_cliente = :fornecedor and n.cd_con_pag_operacao is not null"""
# O_PAG 03 [04]: adiantamento do fornecedor ainda sem prestação de contas.
SQL_PRESTACAO_PENDENTE = """/* rc:baixa_prestacao */
select count(*) as qt
  from dbamv.itcon_pag i, dbamv.con_pag c, dbamv.pagcon_pag p,
       (select cd_con_pag, sum(vl_prestacao) vl_prestacao from dbamv.prestacao_de_contas group by cd_con_pag) pc
 where c.tp_adiantamento is not null and nvl(c.sn_prestacao_realizada, 'N') = 'N'
   and c.cd_fornecedor = :fornecedor and c.cd_con_pag = i.cd_con_pag and i.cd_itcon_pag = p.cd_itcon_pag
   and c.cd_con_pag = pc.cd_con_pag(+) and c.vl_bruto_conta > nvl(pc.vl_prestacao, 0)
   and c.cd_multi_empresa in (select * from table(dbamv.pack_financ.func_get_empresas_processo(:processo)))"""
SQL_QUITACAO = """/* rc:baixa_quitacao */
select tp_quitacao, nvl(vl_soma_pago, 0) as vl_soma_pago, vl_duplicata
  from dbamv.itcon_pag where cd_itcon_pag = :parcela"""
SQL_MOVIMENTO_GRAVADO = """/* rc:baixa_movimento */
select count(*) as qt from dbamv.mov_concor where cd_pagcon_pag = :pagamento"""

INSERT_PAGCON_PAG = (
    'cd_pagcon_pag', 'dt_pagamento', 'dt_baixa', 'vl_pago', 'tp_pagamento', 'cd_con_cor', 'cd_itcon_pag',
    'vl_acrescimo', 'vl_desconto', 'vl_moeda_desc', 'vl_moeda_acres', 'vl_moeda', 'cd_moeda', 'ds_pagcon_pag',
    'cd_processo', 'cd_multi_empresa', 'sn_contabiliza_origem', 'vl_cambio', 'sn_cambio_sugerido',
)
INSERT_MOV_CONCOR = (
    'cd_mov_concor', 'ds_movimentacao', 'vl_movimentacao', 'dt_movimentacao', 'nr_documento_identificacao',
    'cd_con_cor', 'cd_lan_concor', 'cd_pagcon_pag', 'sn_conciliado', 'cd_moeda', 'vl_moeda',
    'ds_movimentacao_padrao', 'ds_movimentacao_processo', 'cd_multi_empresa', 'cd_processo', 'vl_cambio',
    'sn_cambio_sugerido',
)
CAMPOS_SEQUENCIA = {'cd_pagcon_pag', 'cd_mov_concor'}


def _dec(valor) -> Decimal:
    return Decimal(str(valor or '0')).quantize(CENTAVO)


def _dia(valor) -> date | None:
    if isinstance(valor, datetime):
        return valor.date()
    return valor


def _uma(cursor, sql: str, **binds) -> dict | None:
    resultado = linhas(cursor, sql, **binds)
    return resultado[0] if resultado else None


def complemento(modelo: str | None, campos: dict) -> str:
    """Monta o histórico a partir de ``PROCESSO.DS_COMPLEMENTO``, como ``PKG_FNCP_O_PAG.F_GET_COMPLEMENTO``.

    Para o débito em conta (1.2.2.1.5) a O_PAG troca as variáveis abaixo. Nas
    baixas reais, 1.525 de 1.559 históricos saíram exatamente assim; os
    demais foram editados à mão.
    """
    texto = modelo or ''
    for chave, valor in campos.items():
        texto = texto.replace(f'[{chave}]', '' if valor is None else str(valor))
    return texto


def campos_do_complemento(parcela: dict, conta: dict, dt_pagamento: date) -> dict:
    return {
        'NR#C/CORRENTE': conta['cd_con_cor'],
        'NM#BANCO': conta['ds_con_cor'],
        'NOME#FORN': parcela['nm_fornecedor'],
        'DT#VENCIMENTO': f'{_dia(parcela["dt_vencimento"]):%d/%m/%Y}' if parcela['dt_vencimento'] else None,
        'DT#PAGAMENTO': f'{dt_pagamento:%d/%m/%Y}',
        'CD#PROVISAO#PAG': parcela['cd_con_pag'],
        'DS#PROVISAO#PAG': parcela['ds_con_pag'],
        'NR#DOC#PROVISAO': parcela['nr_documento'],
        'NR#PARC#PAG': parcela['nr_parcela'],
        'NR#TIPO#DOC': parcela['cd_tip_doc'],
        'DS#TIPO#DOC': parcela['ds_tip_doc'],
        'NR#NCF': parcela.get('nr_ncf'),
    }


def assinatura(gravacoes: dict) -> str:
    """Resumo do que será gravado; o operador confirma exatamente o que viu."""
    conteudo = {
        tabela: sorted((c, str(v)) for c, v in campos.items() if c not in CAMPOS_SEQUENCIA)
        for tabela, campos in gravacoes.items()
    }
    return hashlib.sha256(json.dumps(conteudo, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def _parcela_publica(parcela: dict) -> dict:
    return {
        'cd_itcon_pag': int(parcela['cd_itcon_pag']),
        'cd_con_pag': int(parcela['cd_con_pag']),
        'nr_parcela': parcela['nr_parcela'],
        'dt_vencimento': _dia(parcela['dt_vencimento']),
        'vl_duplicata': _dec(parcela['vl_duplicata']),
        'vl_soma_pago': _dec(parcela['vl_soma_pago']),
        'saldo': _dec(parcela['vl_duplicata']) - _dec(parcela['vl_soma_pago']),
        'cd_fornecedor': parcela['cd_fornecedor'],
        'nm_fornecedor': parcela['nm_fornecedor'],
        'nr_documento': parcela['nr_documento'],
        'ds_con_pag': parcela['ds_con_pag'],
        'cd_multi_empresa': parcela['cd_multi_empresa'],
    }


def simular_baixa(  # noqa: PLR0912, PLR0913, PLR0915 -- uma validação por regra da O_PAG
    cursor,
    *,
    cd_itcon_pag: int,
    cd_con_pag_esperado: int,
    cd_con_cor: int,
    dt_pagamento: date,
    vl_acrescimo: Decimal,
    vl_desconto: Decimal,
    hoje: date,
    travar: bool = False,
) -> dict:
    """Confere a baixa e monta o que seria gravado. Não grava nada.

    ``cd_con_pag_esperado`` é o título registrado na importação do Receita
    Certa. Só parcelas desse título podem ser baixadas por aqui.
    """
    pendencias: list[str] = []
    avisos: list[str] = []
    resultado = {'apta': False, 'pendencias': pendencias, 'avisos': avisos, 'parcela': None,
                 'gravacoes': None, 'assinatura': None, 'efeitos_no_mv': []}

    parcela = _uma(cursor, SQL_PARCELA, parcela=cd_itcon_pag)
    if parcela is None:
        pendencias.append('A parcela não existe mais no MV.')
        return resultado
    if travar:
        linhas(cursor, SQL_TRAVAR_PARCELA, parcela=cd_itcon_pag)
    resultado['parcela'] = _parcela_publica(parcela)
    empresa = int(parcela['cd_multi_empresa'])
    cursor.execute(SQL_ATRIBUI_EMPRESA, {'empresa': empresa})

    if int(parcela['cd_con_pag']) != int(cd_con_pag_esperado):
        pendencias.append('A parcela não é do título importado pelo Receita Certa.')
    if (parcela['tp_quitacao'] or '') == 'Q':
        pendencias.append('A parcela já está quitada no MV.')
    if parcela['cd_itcon_pag_estorno'] is not None:
        pendencias.append('A parcela foi estornada no MV.')
    if parcela['cd_status'] is not None:
        pendencias.append(f'A parcela está com status {parcela["cd_status"]} no MV; baixe pelo Soul MV.')
    pagamentos = int((_uma(cursor, SQL_PAGAMENTOS, parcela=cd_itcon_pag) or {}).get('qt') or 0)
    if pagamentos or _dec(parcela['vl_soma_pago']) > 0:
        pendencias.append('A parcela já tem pagamento parcial no MV; termine a baixa pelo Soul MV.')
    for lote in linhas(cursor, SQL_LOTES, parcela=cd_itcon_pag):
        pendencias.append(f'A parcela está em {lote["motivo"]}; a baixa sai pelo lote no Soul MV.')

    conta = _uma(cursor, SQL_CONTA, conta=cd_con_cor)
    if conta is None:
        pendencias.append('Conta corrente não encontrada no MV.')
    else:
        if conta['sn_ativo'] != 'S':
            pendencias.append(f'A conta corrente {conta["ds_con_cor"]} está inativa no MV.')
        if int(conta['cd_multi_empresa']) != empresa:
            pendencias.append('A conta corrente é de outra empresa que não a do título.')

    if dt_pagamento > hoje:
        pendencias.append('A data do pagamento não pode ser futura.')
    elif (hoje - dt_pagamento).days > DIAS_PAGAMENTO_ANTIGO:
        avisos.append(f'O pagamento é de {(hoje - dt_pagamento).days} dias atrás; confira se o período não está fechado.')
    if vl_acrescimo < 0 or vl_desconto < 0:
        pendencias.append('Acréscimo e desconto não podem ser negativos.')
    saldo = _dec(parcela['vl_duplicata']) - _dec(parcela['vl_soma_pago'])
    vl_pago = (saldo + vl_acrescimo - vl_desconto).quantize(CENTAVO)
    if vl_pago <= 0:
        pendencias.append('O desconto não pode ser maior ou igual ao saldo da parcela.')

    processo_pag = _uma(cursor, SQL_PROCESSO, empresa=empresa, estrutural=ESTRUTURAL_PAGAMENTO)
    processo_mov = _uma(cursor, SQL_PROCESSO, empresa=empresa, estrutural=ESTRUTURAL_MOVIMENTO)
    lancamento = _uma(cursor, SQL_LANCAMENTO, empresa=empresa)
    moeda = (_uma(cursor, SQL_MOEDA, empresa=empresa) or {}).get('cd_moeda')
    if processo_pag is None:
        pendencias.append(f'A empresa {empresa} não tem o processo {ESTRUTURAL_PAGAMENTO} (Débito C/C).')
    if processo_mov is None:
        pendencias.append(f'A empresa {empresa} não tem o processo {ESTRUTURAL_MOVIMENTO} (movimento Débito C/C).')
    if lancamento is None:
        pendencias.append('A empresa não tem lançamento de débito em conta (CONFIG_FINANC).')
    if moeda != MOEDA_NACIONAL:
        pendencias.append(f'A moeda da empresa é {moeda}; só baixas em {MOEDA_NACIONAL} são feitas por aqui.')

    fornecedor = parcela['cd_fornecedor']
    if fornecedor is not None:
        if int((_uma(cursor, SQL_NOTAS_CREDITO, fornecedor=fornecedor) or {}).get('qt') or 0):
            avisos.append('O fornecedor tem notas de crédito/débito no MV (a O_PAG oferece abatimento).')
        if processo_pag is not None and int((_uma(
                cursor, SQL_PRESTACAO_PENDENTE, fornecedor=fornecedor,
                processo=processo_pag['cd_processo']) or {}).get('qt') or 0):
            avisos.append('O fornecedor tem adiantamento sem prestação de contas no MV.')
    vencimento = _dia(parcela['dt_vencimento'])
    if vencimento and dt_pagamento > vencimento and not vl_acrescimo:
        avisos.append(f'Pagamento depois do vencimento ({vencimento:%d/%m/%Y}) sem acréscimo; confira juros e multa.')

    if pendencias:
        return resultado

    historico = complemento(processo_pag['ds_complemento'], campos_do_complemento(parcela, conta, dt_pagamento))
    if not historico.strip():
        historico = f'REF. PGTO {conta["cd_con_cor"]} {parcela["nm_fornecedor"] or ""} {parcela["cd_tip_doc"] or ""}'
    descricao_mov = f'{PREFIXO_MOVIMENTO}{parcela["ds_con_pag"] or ""}'[:TAMANHO_DS_MOVIMENTO_PADRAO]
    descricao_processo_mov = complemento(processo_mov['ds_complemento'], {'DS#MOVIMENTACAO#PADRAO': descricao_mov}) or descricao_mov
    acrescimo = vl_acrescimo or None
    desconto = vl_desconto or None
    gravacoes = {
        'PAGCON_PAG': {
            'cd_pagcon_pag': 'SEQ_PAGCON_PAG.NEXTVAL',
            'dt_pagamento': dt_pagamento,
            'dt_baixa': dt_pagamento,
            'vl_pago': vl_pago,
            'tp_pagamento': TP_PAGAMENTO_DEBITO,
            'cd_con_cor': int(conta['cd_con_cor']),
            'cd_itcon_pag': cd_itcon_pag,
            'vl_acrescimo': acrescimo,
            'vl_desconto': desconto,
            'vl_moeda_desc': desconto,
            'vl_moeda_acres': acrescimo,
            'vl_moeda': vl_pago,
            'cd_moeda': moeda,
            'ds_pagcon_pag': historico[:TAMANHO_DS_PAGAMENTO],
            'cd_processo': int(processo_pag['cd_processo']),
            'cd_multi_empresa': empresa,
            'sn_contabiliza_origem': 'N',
            'vl_cambio': 1,
            'sn_cambio_sugerido': 'N',
        },
        'MOV_CONCOR': {
            'cd_mov_concor': 'SEQ_MOV_CONCOR.NEXTVAL',
            'ds_movimentacao': descricao_mov,
            'vl_movimentacao': vl_pago,
            'dt_movimentacao': dt_pagamento,
            'nr_documento_identificacao': f'DEB C/C- {cd_itcon_pag}'[:TAMANHO_DOCUMENTO_MOVIMENTO],
            'cd_con_cor': int(conta['cd_con_cor']),
            'cd_lan_concor': int(lancamento['cd_lan_concor']),
            'cd_pagcon_pag': 'PAGCON_PAG.CD_PAGCON_PAG',
            'sn_conciliado': 'S',
            'cd_moeda': moeda,
            'vl_moeda': vl_pago,
            'ds_movimentacao_padrao': descricao_mov,
            'ds_movimentacao_processo': descricao_processo_mov,
            'cd_multi_empresa': empresa,
            'cd_processo': int(processo_mov['cd_processo']),
            'vl_cambio': 1,
            'sn_cambio_sugerido': 'N',
        },
    }
    resultado.update({
        'apta': True,
        'gravacoes': gravacoes,
        'assinatura': assinatura(gravacoes),
        'conta': {'cd_con_cor': int(conta['cd_con_cor']), 'ds_con_cor': conta['ds_con_cor']},
        'lancamento': lancamento,
        'valores': {'saldo': saldo, 'vl_acrescimo': vl_acrescimo, 'vl_desconto': vl_desconto, 'vl_pago': vl_pago},
        'efeitos_no_mv': [
            'TRG_PAGCON_PAG quita a parcela (ITCON_PAG: VL_SOMA_PAGO, TP_QUITACAO=Q, SN_BAIXADA=S, DT_QUITACAO).',
            'TRG_PAGCON_PAG grava o rateio do pagamento (RAT_PAGCON_PAG, cópia do RATCON_PAG).',
            'TRG_PAGCON_PAG_GRAVA_LOG registra o pagamento em LOG_CON_PAG_CON_REC com o seu login MV.',
            f'MOV_CONCOR debita R$ {vl_pago:.2f} na conta {conta["ds_con_cor"]}, já conciliado.',
        ],
    })
    return resultado


def _nextval(cursor, sequence: str) -> int:
    cursor.execute(f'select dbamv.{sequence}.nextval from dual')
    return int(cursor.fetchall()[0][0])


def _insert(cursor, tabela: str, colunas: tuple[str, ...], campos: dict) -> None:
    usadas = [c for c in colunas if campos.get(c) is not None]
    cursor.execute(
        f'insert into dbamv.{tabela} ({", ".join(usadas)}) values ({", ".join(":" + c for c in usadas)})',
        {c: campos[c] for c in usadas},
    )


def executar_baixa(cursor, simulacao: dict) -> dict:
    """Grava o pagamento e o débito na conta e confere a quitação.

    Não faz commit nem rollback: a transação é de quem chamou.
    """
    if not simulacao.get('apta'):
        raise BaixaFalhou('A parcela não está apta para baixa.')
    pagamento = dict(simulacao['gravacoes']['PAGCON_PAG'])
    movimento = dict(simulacao['gravacoes']['MOV_CONCOR'])
    pagamento['cd_pagcon_pag'] = _nextval(cursor, 'seq_pagcon_pag')
    _insert(cursor, 'pagcon_pag', INSERT_PAGCON_PAG, pagamento)
    movimento['cd_mov_concor'] = _nextval(cursor, 'seq_mov_concor')
    movimento['cd_pagcon_pag'] = pagamento['cd_pagcon_pag']
    _insert(cursor, 'mov_concor', INSERT_MOV_CONCOR, movimento)

    parcela = _uma(cursor, SQL_QUITACAO, parcela=pagamento['cd_itcon_pag'])
    if parcela is None or parcela['tp_quitacao'] != 'Q':
        raise BaixaFalhou(f'A parcela não ficou quitada no MV (TP_QUITACAO={parcela and parcela["tp_quitacao"]}).')
    if _dec(parcela['vl_soma_pago']) != _dec(parcela['vl_duplicata']):
        raise BaixaFalhou(
            f'O MV registrou R$ {_dec(parcela["vl_soma_pago"]):.2f} pagos para uma parcela de R$ {_dec(parcela["vl_duplicata"]):.2f}.')
    if int((_uma(cursor, SQL_MOVIMENTO_GRAVADO, pagamento=pagamento['cd_pagcon_pag']) or {}).get('qt') or 0) != 1:
        raise BaixaFalhou('O débito na conta corrente não foi gravado.')
    return {'cd_pagcon_pag': pagamento['cd_pagcon_pag'], 'cd_mov_concor': movimento['cd_mov_concor']}
