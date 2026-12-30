# ruff: noqa: PLR2004
"""Encargos lançados no MV (valor bruto alterado) na pauta de decisões."""

from datetime import date, datetime
from decimal import Decimal

from app_prontocardio.routers import contas_pagar_decisoes as dec
from tests.routers.test_contas_pagar_decisoes import (
    HOJE,
    MARCAS,
    TRATAMENTOS,
    Sessao,
    decisao,
    linha,
    mv,  # noqa: F401
    usuario,
)


def log(conta, em, tipo, bruto, login='RH0001'):
    return {
        'codigo_contas_pagar': conta,
        'em': em,
        'tipo': tipo,
        'login_mv': login,
        'usuario_nome': 'OPERADOR FICTICIO',
        'bruto': bruto,
    }


def test_encargos_ignoram_a_montagem_do_dia_do_lancamento():
    linhas = [
        # Título montado em várias gravações no dia do lançamento.
        log(1, datetime(2026, 11, 2, 10, 0), 'I', '50'),
        log(1, datetime(2026, 11, 2, 10, 0), 'U', '80'),
        # Encargos em dias seguintes.
        log(1, datetime(2026, 12, 23, 14, 28), 'U', '95,50'),
        log(1, datetime(2026, 12, 24, 9, 0), 'U', '100'),
        # Sem alteração depois do lançamento.
        log(2, datetime(2026, 11, 2, 10, 0), 'I', '30'),
        # Redução não é encargo.
        log(3, datetime(2026, 11, 2, 10, 0), 'I', '30'),
        log(3, datetime(2026, 12, 23, 10, 0), 'U', '20'),
        # Valor ilegível é ignorado.
        log(4, datetime(2026, 12, 23, 10, 0), 'U', None),
    ]
    encargos = dec.encargos_do_log(linhas)
    assert set(encargos) == {1}
    assert encargos[1]['valor_lancado'] == Decimal('80')
    assert encargos[1]['valor_atual'] == Decimal('100')
    assert encargos[1]['valor'] == Decimal('20')
    assert [(a['de'], a['para']) for a in encargos[1]['alteracoes']] == [
        (Decimal('80'), Decimal('95.50')),
        (Decimal('95.50'), Decimal('100')),
    ]
    assert encargos[1]['alteracoes'][0]['login_mv'] == 'RH0001'


def _titulos():
    # Decidido por 100; o MV acrescentou 20 de encargos (valor 120).
    linhas = [linha(10, 40, '120', HOJE)]
    return dec.montar_titulos(linhas, {}, TRATAMENTOS, MARCAS, HOJE)


def _encargos(em):
    return dec.encargos_do_log([
        log(1010, datetime(2026, 11, 2, 10, 0), 'I', '100'),
        log(1010, em, 'U', '120'),
    ])


def test_decisao_cobre_os_encargos_lancados_depois_dela():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    decisoes = [decisao(1, 10, HOJE, '100', datetime(2026, 12, 23, 9))]
    _, itens, resumo = dec.montar_painel(
        _titulos(),
        decisoes,
        HOJE,
        *semana,
        HOJE,
        _encargos(datetime(2026, 12, 23, 14, 28)),
    )
    # A diferença não volta ao Devido: o título já está decidido.
    assert resumo['devido'] == 0
    assert resumo['decidido'] == Decimal('120')
    assert itens[0]['no_dia']['decidido'] == Decimal('120')
    assert decisoes[0]['valor'] == Decimal('100')
    assert decisoes[0]['valor_atual'] == Decimal('120')
    assert decisoes[0]['acrescimo_apos_decisao'] == Decimal('20')


def test_encargo_anterior_a_decisao_nao_e_coberto():
    # Encargo lançado antes da decisão: ela já foi tomada com o valor novo;
    # uma decisão menor (antiga) deixa a diferença no Devido.
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    decisoes = [decisao(1, 10, HOJE, '100', datetime(2026, 12, 23, 9))]
    _, _, resumo = dec.montar_painel(
        _titulos(),
        decisoes,
        HOJE,
        *semana,
        HOJE,
        _encargos(datetime(2026, 12, 22, 16, 0)),
    )
    assert resumo['devido'] == Decimal('20')
    assert resumo['decidido'] == Decimal('100')
    assert decisoes[0]['acrescimo_apos_decisao'] == 0


def test_sem_log_a_decisao_fica_como_gravada():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    decisoes = [decisao(1, 10, HOJE, '100')]
    _, _, resumo = dec.montar_painel(_titulos(), decisoes, HOJE, *semana, HOJE)
    assert resumo['devido'] == Decimal('20')
    assert 'valor_atual' not in decisoes[0]


def test_painel_traz_os_encargos_e_cobre_o_decidido(mv, monkeypatch):  # noqa: F811
    # Título 2 (conta 1002, vence hoje, valor 50): decidido por 40 às 9h;
    # às 14h28 o MV acrescentou 10 de encargos.
    lidos = []

    def ler(oracle, codigos):
        lidos.append(codigos)
        return [
            log(1002, datetime(2026, 11, 2, 10, 0), 'I', '40'),
            log(1002, datetime(2026, 12, 23, 14, 28), 'U', '50'),
        ]

    monkeypatch.setattr(dec, '_ler_valor_bruto_log', ler)
    monkeypatch.setattr(
        dec,
        '_ler_decisoes',
        lambda s, i, f, p: [
            decisao(9, 2, HOJE, '40', datetime(2026, 12, 23, 9))
        ],
    )
    resposta = dec.painel(
        usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    assert resposta['encargos_indisponiveis'] is False
    por_parcela = {i['codigo_parcela']: i for i in resposta['itens']}
    assert por_parcela[2]['no_dia']['devido'] == '0.00'
    assert por_parcela[2]['no_dia']['decidido'] == '50.00'
    assert por_parcela[2]['decisao']['valor'] == '40.00'
    assert por_parcela[2]['decisao']['valor_atual'] == '50.00'
    assert por_parcela[2]['decisao']['acrescimo_apos_decisao'] == '10.00'
    assert por_parcela[2]['encargos'] == {
        'valor_lancado': '40.00',
        'valor_atual': '50.00',
        'valor': '10.00',
        'alteracoes': [
            {
                'em': '2026-12-23T14:28:00',
                'login_mv': 'RH0001',
                'usuario_nome': 'OPERADOR FICTICIO',
                'de': '40.00',
                'para': '50.00',
            }
        ],
    }
    assert por_parcela[5]['encargos'] is None
    assert all(v['encargos'] is None for v in resposta['vencidos_a_decidir'])
    # Lê só os decididos e, depois, os títulos da pauta (com cache).
    assert lidos[0] == (1002,)


def test_painel_abre_sem_encargos_quando_o_log_falha(mv, monkeypatch):  # noqa: F811
    def falha(oracle, codigos):
        raise dec.SQLAlchemyError('ORA-03113')

    monkeypatch.setattr(dec, '_ler_valor_bruto_log', falha)
    monkeypatch.setattr(
        dec, '_ler_decisoes', lambda s, i, f, p: [decisao(9, 2, HOJE, '40')]
    )
    resposta = dec.painel(
        usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    assert resposta['encargos_indisponiveis'] is True
    assert all(item['encargos'] is None for item in resposta['itens'])
    por_parcela = {i['codigo_parcela']: i for i in resposta['itens']}
    assert por_parcela[2]['no_dia']['devido'] == '10.00'
