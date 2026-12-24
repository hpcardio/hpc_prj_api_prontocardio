"""Provisões (previsões em aberto) e pagamentos usados pelas Decisões."""

from datetime import date, datetime
from decimal import Decimal
from http import HTTPStatus

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import contas_pagar as cp
from app_prontocardio.routers import contas_pagar_decisoes as dec

HOJE = date(2026, 12, 23)
TRES = 3


def previsao(parcela, saldo, vencimento, **extra):
    return {
        'parcela': parcela,
        'titulo': 900 + parcela,
        'numero': 1,
        'empresa': 1,
        'codigo': 10,
        'fornecedor': 'FORNECEDOR FICTICIO',
        'documento': f'DOC-{parcela}',
        'descricao': 'PREVISAO DE TESTE',
        'classe': 'SERVICOS',
        'vencimento': vencimento,
        'oc': None,
        'tipo': 'V',
        'saldo': Decimal(saldo),
        **extra,
    }


def ler_com(monkeypatch, linhas):
    monkeypatch.setattr(cp, 'read_payables_rows', lambda *a, **k: linhas)


def previsoes(**kw):
    args = {
        'manuais': {},
        'hoje': HOJE,
        'empresa': None,
        'inicio': None,
        'fim': None,
        'classe': None,
        'fornecedores': None,
        'q': None,
        'detalhar': True,
    }
    args.update(kw)
    return cp._previsoes(
        None,
        args['manuais'],
        args['hoje'],
        args['empresa'],
        args['inicio'],
        args['fim'],
        args['classe'],
        args['fornecedores'],
        args['q'],
        args['detalhar'],
    )


def test_previsoes_somam_por_faixa_e_abatem_pagamento_manual(monkeypatch):
    ler_com(
        monkeypatch,
        [
            previsao(1, '100', date(2026, 12, 20)),
            previsao(2, '50', datetime(2026, 12, 30, 0, 0), tipo='C'),
            previsao(3, '20', None),
            # Pago à parte no Receita Certa: fica zerada e sai da lista.
            previsao(4, '10', date(2026, 12, 24)),
        ],
    )
    manuais = {
        2: [{'valor_pago': Decimal('5'), 'codigo_fornecedor': 10}],
        4: [{'valor_pago': Decimal('10'), 'codigo_fornecedor': 10}],
    }
    r = previsoes(manuais=manuais)
    assert r['anterior'] == '100.00'
    assert r['futuro'] == '45.00'
    assert r['sem_data'] == '20.00'
    assert r['total'] == '165.00'
    # Tipo de quitação diferente de V pede revisão.
    assert r['revisao'] == '45.00'
    assert r['quantidade'] == TRES
    assert [i['parcela'] for i in r['itens']] == [1, 2, 3]
    assert r['itens'][1]['vencimento'] == '2026-12-30'
    assert r['itens'][1]['faixa'] == 'futuro'


def test_previsoes_respeitam_filtros_e_resumo_sem_itens(monkeypatch):
    ler_com(
        monkeypatch,
        [
            previsao(1, '100', date(2026, 12, 20)),
            previsao(2, '50', date(2026, 12, 26), empresa=2),
            previsao(3, '30', date(2026, 12, 27), classe=None),
            previsao(4, '40', date(2026, 12, 28), fornecedor='OUTRO'),
        ],
    )
    r = previsoes(inicio=date(2026, 12, 21), detalhar=False)
    assert r['quantidade'] == TRES
    assert r['itens'] == []
    assert previsoes(empresa=2)['quantidade'] == 1
    assert previsoes(classe='SEM_CLASSIFICACAO')['quantidade'] == 1
    assert previsoes(fornecedores='99')['quantidade'] == 0
    assert previsoes(q='outro')['quantidade'] == 1


def test_previsao_repetida_na_origem_falha(monkeypatch):
    ler_com(
        monkeypatch,
        [
            previsao(1, '100', HOJE),
            previsao(1, '100', HOJE),
        ],
    )
    with pytest.raises(HTTPException) as erro:
        previsoes()
    assert erro.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE


def test_filtro_de_provisoes_exclui_previsoes_da_fila():
    sql = cp.FILTRO_PROVISAO_OC_SQL
    assert ':processo_provisao_oc' in sql
    assert 'NOT IN (SELECT parcela FROM' in sql
    assert 'cd_con_pag_previsao IS NULL' in cp.PREVISOES_SQL


def test_pagamentos_das_decisoes_nao_datam_prestacao_nem_devolucao():
    sql = cp.PAGAMENTOS_DECISOES_QUERY.text
    assert "pc.tp_pagamento = '6'" in sql
    assert "pc.tp_pagamento = '7' AND pc.cd_con_cor IS NULL" in sql
    assert 'MAX(pc.dt_pagamento) AS data_pagamento' not in sql
    # A consulta geral continua igual.
    assert (
        'MAX(pc.dt_pagamento) AS data_pagamento'
        in cp.ORACLE_PAGAMENTOS_TODOS_QUERY.text
    )


def test_decisoes_leem_titulos_com_pagamentos_das_decisoes(monkeypatch):
    chamadas = []
    monkeypatch.setattr(
        dec,
        '_ler_titulos_todos',
        lambda oracle, filtros, **kw: chamadas.append(kw) or [],
    )
    monkeypatch.setattr(
        dec.cache_contas_pagar, 'linhas', lambda chave, ler: ler()
    )
    assert dec._linhas_mv(object()) == []
    assert chamadas == [{'para_decisoes': True}]
