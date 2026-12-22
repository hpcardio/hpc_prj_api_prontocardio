# ruff: noqa: PLR2004, E501
"""Regras do Fluxo de Caixa, com dados fictícios."""

from datetime import date
from decimal import Decimal

import pytest

from app_prontocardio.services import fluxo_caixa as fc

HOJE = date(2026, 12, 16)
CNPJ_GRUPO = '11222333000144'
_ids = iter(range(1, 100000))


def _titulo(saldo, vencimento, **extra):
    codigo = next(_ids)
    return {
        'empresa': 1, 'cd_con_pag': codigo, 'cd_itcon_pag': codigo, 'documento': str(codigo),
        'cd_fornecedor': 10, 'fornecedor': 'FORNECEDOR ALFA', 'cnpj': '99', 'classificacao': None,
        'descricao': 'REF A NF', 'observacao': None, 'processo': 'Contas a Pagar de Diversos',
        'conta_contabil': 'FORNECEDORES DE SERVIÇOS', 'parcela': 1, 'vencimento': vencimento,
        'saldo': Decimal(saldo), **extra,
    }


def _pagamento(valor, data, **extra):
    titulo = _titulo('0', data, **extra)
    return {**titulo, 'cd_pagcon_pag': titulo['cd_itcon_pag'], 'data': data, 'valor': Decimal(valor),
            'cd_caixa': None, 'conta_corrente': 'CONTA A', 'transitoria': extra.get('transitoria', 0)}


def _conta(saldo, data=HOJE, empresa=1, codigo='1'):
    return {'id': codigo, 'empresa': empresa, 'banco': 'Banco', 'saldo': saldo, 'data': data,
            'desatualizada': saldo is not None and data < HOJE}


def _base(eventos, contas=(), **extra):
    return fc.Base(
        hoje=HOJE, capturado_em='2026-12-16T09:00:00-03:00', empresas={1: 'ALFA', 2: 'BETA'},
        eventos=list(eventos), estimativas=extra.pop('estimativas', []), contas=list(contas), **extra,
    )


@pytest.mark.parametrize(('campos', 'esperada'), [
    ({'fornecedor': 'BANCO EXEMPLO S A'}, fc.DIVIDAS),
    ({'fornecedor': 'BANCO EXEMPLO S A', 'descricao': 'TARIFA BANCARIA'}, fc.OPERACAO),
    ({'fornecedor': 'PESSOA X', 'observacao': 'CONTRATO DE MÚTUO'}, fc.DIVIDAS),
    ({'fornecedor': 'MINISTERIO DA FAZENDA', 'descricao': 'VLR REF. A VENC. 07/12'}, fc.TRIBUTOS),
    ({'fornecedor': 'MINISTERIO DA FAZENDA', 'descricao': 'VLR REF. A PARC 53-60'}, fc.IMPOSTOS_ANTIGOS),
    ({'conta_contabil': 'PARC REFIS LEI 12.996'}, fc.IMPOSTOS_ANTIGOS),
    ({'conta_contabil': 'FGTS A RECOLHER'}, fc.TRIBUTOS),
    ({'classificacao': 'ACORDO'}, fc.ACORDOS),
    ({'observacao': 'PARCELA DE ACORDO COMERCIAL'}, fc.ACORDOS),
    ({'conta_contabil': 'DECIMO TERCEIRO SALARIO A PAGAR'}, fc.DECIMO_TERCEIRO),
    ({'descricao': 'VLR REF. A ADTO FORN. OC 1'}, fc.ADIANTAMENTOS),
    ({'conta_contabil': 'ADIANTAMENTO A FORNECEDORES'}, fc.A_CLASSIFICAR),
    ({'processo': 'Contas a Pagar de Devolução'}, fc.DEVOLUCOES),
    ({'classificacao': 'INVESTIMENTOS'}, fc.INVESTIMENTOS),
    ({'observacao': 'ALUGUEL DO IMOVEL'}, fc.OPERACAO),
    ({'classificacao': 'MANUTENCAO'}, fc.OPERACAO),
])
def test_natureza(campos, esperada):
    assert fc.natureza_do_titulo(_titulo('1', HOJE, **campos))[0] == esperada


def test_prorrogacao_sozinha_nao_e_acordo():
    assert not fc.tem_acordo(_titulo('1', HOJE, observacao='VENCIMENTO PRORROGADO'))
    assert fc.tem_acordo(_titulo('1', HOJE, observacao='REPARCELAMENTO'))


def test_vencido_e_vence_hoje_ficam_fora_da_projecao():
    eventos = fc.eventos_em_aberto([
        _titulo('100', date(2026, 12, 1)), _titulo('200', HOJE), _titulo('400', date(2026, 12, 17)),
    ], HOJE)
    assert [e['fase'] for e in eventos] == [fc.ABERTO, fc.ABERTO, fc.PROJETADO]

    indicadores = fc.Visao(_base(eventos)).indicadores()

    assert indicadores['saidas'] == 40000
    assert (indicadores['abertos_qtd'], indicadores['abertos_valor']) == (2, 30000)


def test_realizado_nao_soma_de_novo_ao_saldo_do_extrato():
    eventos = [
        *fc.eventos_de_pagamento([_pagamento('999', date(2026, 12, 10))]),
        *fc.eventos_em_aberto([_titulo('300', date(2026, 12, 20))], HOJE),
    ]
    visao = fc.Visao(_base(eventos, [_conta(100000)]))

    assert visao.indicadores()['saldo_final'] == 100000 - 30000
    matriz = visao.matriz()
    assert matriz['saldo'][0] == 100000
    assert matriz['liquido'][0] == -99900
    assert matriz['saldo'][-1] == 70000


def test_saldo_desconhecido_nao_vira_zero():
    eventos = fc.eventos_em_aberto([_titulo('300', date(2026, 12, 20))], HOJE)

    sem_saldo = fc.Visao(_base(eventos, [_conta(None)])).indicadores()
    assert sem_saldo['saldo_inicial'] is sem_saldo['saldo_final'] is sem_saldo['menor_saldo'] is None
    assert sem_saldo['liquido'] == -30000

    parcial = fc.Visao(_base(eventos, [_conta(50000), _conta(None, codigo='2')])).indicadores()
    assert (parcial['saldo_inicial'], parcial['saldo_parcial']) == (50000, True)

    zerado = fc.Visao(_base(eventos, [_conta(0)])).indicadores()
    assert (zerado['saldo_inicial'], zerado['saldo_parcial']) == (0, False)


def test_conta_retirada_na_tela_sai_do_saldo():
    visao = fc.Visao(_base([], [_conta(50000), _conta(7000, codigo='2')]), contas_fora={'2'})
    assert visao.saldo_inicial == 50000


def test_baixa_com_data_futura_nao_e_realizada_nem_projetada():
    movimentos = fc.eventos_de_pagamento([
        _pagamento('10', date(2026, 11, 30)), _pagamento('20', HOJE), _pagamento('40', date(2026, 12, 20)),
    ])
    eventos = fc.classificar_movimentos(movimentos, HOJE)
    assert [(e['valor'], e['fase']) for e in eventos] == [(2000, fc.REALIZADO), (4000, fc.BAIXA_FUTURA)]

    visao = fc.Visao(_base(eventos))
    assert visao.indicadores()['saidas'] == 0
    assert visao.matriz()['liquido'][0] == -2000
    assert next(p for p in visao.pendencias() if p['codigo'] == 'baixa_futura')['valor'] == 4000


def test_transferencia_no_grupo_sai_so_do_consolidado():
    eventos = fc.eventos_em_aberto([
        _titulo('100', date(2026, 12, 20), cnpj='11.222.333/0001-44'),
        _titulo('50', date(2026, 12, 20)),
    ], HOJE, frozenset({CNPJ_GRUPO}))
    base = _base(eventos)

    assert fc.Visao(base).indicadores()['saidas'] == 5000
    assert fc.Visao(base, empresa=1).indicadores()['saidas'] == 15000
    assert len(fc.Visao(base).lancamentos(tipo='interno')) == 1


def _arvore_confere(visao, no):
    if len(no['caminho']) == 5:
        return 1
    filhos = visao.filhos(no['caminho'])
    assert len(filhos) == no['filhos']
    assert [sum(v) for v in zip(*(f['valores'] for f in filhos), strict=True)] == no['valores']
    return sum(_arvore_confere(visao, f) for f in filhos)


@pytest.mark.parametrize('agrupar', ['dia', 'semana', 'mes'])
def test_subtotais_da_matriz_sao_a_soma_dos_filhos(agrupar):
    eventos = fc.eventos_em_aberto([
        _titulo('100.10', date(2026, 12, 17)), _titulo('0.01', date(2027, 1, 31), classificacao='ACORDO'),
        _titulo('33.33', date(2027, 2, 1), empresa=2, fornecedor='FORNECEDOR BETA'),
        _titulo('900', date(2027, 12, 1)),  # depois do horizonte
    ], HOJE)
    eventos += fc.eventos_de_pagamento([_pagamento('12.34', HOJE)])
    visao = fc.Visao(_base(eventos, [_conta(10000)]), agrupar=agrupar)

    receitas, despesas = visao.matriz()['raizes']

    assert receitas['valores'] == [0] * len(despesas['valores'])
    assert _arvore_confere(visao, despesas) == 4
    assert despesas['valores'][-1] == 10010 + 1 + 3333
    assert visao.indicadores()['saidas'] == 13344


def test_periodos_cobrem_o_horizonte_sem_falha_nem_sobreposicao():
    for agrupar in ('dia', 'semana', 'mes'):
        lista = fc.periodos(HOJE, 60, agrupar)
        assert lista[0]['inicio'] == date(2026, 12, 17)
        assert lista[-1]['fim'] == date(2027, 2, 14)
        for anterior, seguinte in zip(lista, lista[1:], strict=False):
            assert (seguinte['inicio'] - anterior['fim']).days == 1


def _remessa(cd, previsto, situacao='aguardando_recebimento', valor='100'):
    return {'cd_remessa': cd, 'convenio': 'CONVENIO X', 'situacao_fluxo': situacao,
            'dt_prevista_pgto': previsto, 'valor': Decimal(valor), 'nfse': None, 'protocolo': None}


def test_recebiveis_por_remessa():
    eventos = fc.eventos_a_receber(
        [
            _remessa(1, date(2027, 1, 5)), _remessa(2, date(2026, 12, 1)), _remessa(3, None),
            _remessa(4, date(2027, 1, 5), situacao='recebido_sem_conciliacao'),
            _remessa(5, date(2027, 1, 5), valor='0'),
        ],
        {1: 1}, HOJE, lambda item: item['valor'], {'recebido', 'recebido_sem_conciliacao'},
    )
    assert [(e['titulo'], e['fase'], e['empresa']) for e in eventos] == [
        (1, fc.PROJETADO, 1), (2, fc.SEM_PROGRAMACAO, 0), (3, fc.SEM_PROGRAMACAO, 0),
    ]


def test_recorrencia_exige_tres_dos_quatro_ultimos_meses_e_usa_mediana():
    regular = [_pagamento(v, date(2026, m, 10)) for m, v in ((8, '100'), (9, '110'), (10, '5000'), (11, '120'))]
    pontual = [_pagamento('900', date(2026, m, 5), cd_fornecedor=20, fornecedor='PONTUAL') for m in (3, 10, 11)]
    vigente = [_pagamento('777', date(2026, 12, 2))]

    series = fc.series_recorrentes(fc.eventos_de_pagamento(regular + pontual + vigente), HOJE)

    assert list(series) == [(1, 10, fc.OPERACAO)]
    serie = series[1, 10, fc.OPERACAO]
    assert (serie['mediana'], serie['dia'], serie['meses_com_pagamento']) == (11500, 10, 4)


def test_estimativa_desconta_o_que_ja_esta_registrado():
    historico = fc.eventos_de_pagamento([_pagamento('100', date(2026, m, 10)) for m in (9, 10, 11)])
    series = fc.series_recorrentes(historico, HOJE)
    eventos = [
        *fc.eventos_em_aberto([_titulo('60', date(2027, 1, 20)), _titulo('150', date(2027, 2, 20))], HOJE),
        *fc.eventos_de_pagamento([_pagamento('30', date(2026, 12, 3))]),
    ]
    estimativas = fc.estimar_recorrencia(series, eventos, HOJE, date(2027, 3, 16))

    assert [(e['data'], e['valor']) for e in estimativas] == [
        (date(2026, 12, 31), 7000),  # o dia usual já passou: fim do mês
        (date(2027, 1, 10), 4000),
        (date(2027, 3, 10), 10000),  # fevereiro já está coberto
    ]
    base = _base(eventos, estimativas=estimativas)
    assert fc.Visao(base).indicadores()['saidas'] == 21000
    assert fc.Visao(base, estimativas=True).indicadores()['saidas'] == 42000


def test_acordo_recorrente_nao_e_renovado():
    historico = fc.eventos_de_pagamento(
        [_pagamento('100', date(2026, m, 10), classificacao='ACORDO') for m in (9, 10, 11)]
    )
    series = fc.series_recorrentes(historico, HOJE)
    assert len(series) == 1
    assert fc.estimar_recorrencia(series, [], HOJE, date(2027, 3, 16)) == []


def test_busca_ignora_acento_e_caixa():
    eventos = fc.eventos_em_aberto([_titulo('1', date(2026, 12, 20), fornecedor='CLÍNICA ÔMEGA')], HOJE)
    visao = fc.Visao(_base(eventos))
    assert len(visao.lancamentos(busca='clinica omega')) == 1
    assert visao.lancamentos(busca='inexistente') == []


def test_previsao_de_compra_aparece_so_como_pendencia():
    previsao = fc.eventos_em_aberto([_titulo('70', date(2026, 12, 20))], HOJE)
    visao = fc.Visao(_base([], previsoes_compra=previsao))
    assert visao.indicadores()['saidas'] == 0
    assert next(p for p in visao.pendencias() if p['codigo'] == 'previsao_compra')['valor'] == 7000


def _marca(vinculo=True, recorrente=1, grupo='G001'):
    return {'vinculo': vinculo, 'recorrente': recorrente, 'grupo': grupo, 'nome_grupo': f'GRUPO {grupo}'}


def test_origem_pela_classificacao_separa_o_acordo_primeiro():
    eventos = fc.eventos_em_aberto([
        _titulo('100', date(2026, 12, 20)),
        _titulo('40', date(2026, 12, 21), classificacao='ACORDO'),
        _titulo('7', date(2026, 12, 22)),
        _titulo('3', date(2026, 12, 23)),
        _titulo('9', date(2026, 12, 10)),  # vencido: fica fora da projeção
    ], HOJE)
    marcas = {
        eventos[0]['titulo']: _marca(),
        eventos[1]['titulo']: _marca(),
        eventos[2]['titulo']: _marca(recorrente=0, grupo='F010'),
        eventos[3]['titulo']: _marca(vinculo=False, grupo=None),
        eventos[4]['titulo']: _marca(),
    }
    fc.marcar_origem(eventos, lambda e: marcas.get(e['titulo']))
    assert [e['origem_recorrencia'] for e in eventos] == [
        'recorrente', 'recorrente_acordo', 'fora', 'sem_vinculo', 'recorrente',
    ]
    visao = fc.Visao(_base(eventos, versao_recorrencia='rec-v1'))
    origem = visao.origem_recorrencia()
    assert origem['recorrente'] == {'qtd': 1, 'valor': 10000}
    assert origem['recorrente_acordo'] == {'qtd': 1, 'valor': 4000}
    assert (origem['fora']['valor'], origem['sem_vinculo']['valor']) == (700, 300)
    assert [e['valor'] for e in visao.lancamentos(origem='recorrente')] == [900, 10000]
    assert fc.Visao(_base(eventos)).origem_recorrencia() is None


def test_origem_nao_marca_entrada_nem_estimativa():
    entrada = fc.eventos_de_recebimento([{
        'empresa': 1, 'cd_con_rec': 5, 'cd_reccon_rec': 5, 'data': HOJE, 'valor': Decimal('10'),
    }])
    chamadas = []
    fc.marcar_origem(entrada, lambda e: chamadas.append(e) or _marca())
    assert chamadas == []
    assert entrada[0]['origem_recorrencia'] is None


def test_fim_dos_meses():
    assert fc.fim_dos_meses(HOJE, 1) == date(2026, 12, 31)
    assert fc.fim_dos_meses(HOJE, 3) == date(2027, 2, 28)
    assert fc.fim_dos_meses(HOJE, 12) == date(2027, 11, 30)


def test_visao_mensal_separa_previsto_e_realizado_e_encadeia_o_saldo():
    eventos = [
        *fc.eventos_de_pagamento([_pagamento('999', date(2026, 12, 10))]),
        *fc.eventos_em_aberto([
            _titulo('300', date(2026, 12, 20)),
            _titulo('200', date(2027, 1, 5), classificacao='ACORDO'),
            _titulo('50', date(2026, 12, 1)),  # vencido: fora do previsto
            _titulo('70', date(2027, 3, 1)),  # depois do último mês pedido
        ], HOJE),
    ]
    a_receber = fc.eventos_a_receber(
        [{'cd_remessa': 7, 'situacao_fluxo': 'pendente', 'dt_prevista_pgto': date(2027, 1, 20),
          'convenio': 'CONVENIO X', 'nfse': {}, 'protocolo': {}}],
        {7: 1}, HOJE, lambda _item: Decimal('400'), set(),
    )
    fim = fc.fim_dos_meses(HOJE, 2)
    visao = fc.Visao(_base([*eventos, *a_receber], [_conta(100000)]),
                     horizonte=(fim - HOJE).days, agrupar='mes')
    mensal = visao.mensal()

    assert [m['chave'] for m in mensal['meses']] == ['2026-12', '2027-01']
    assert [m['corrente'] for m in mensal['meses']] == [True, False]
    linhas = {linha['id']: linha for linha in mensal['linhas']}
    assert list(linhas)[:2] == ['entrada', 'entrada|Convênios']
    assert linhas['saida']['previsto'] == [30000, 20000]
    # Realizado só no mês de hoje; nos meses seguintes não há informação.
    assert linhas['saida']['realizado'] == [99900, None]
    assert linhas['saida|Acordos']['previsto'] == [0, 20000]
    assert linhas['entrada|Convênios']['previsto'] == [0, 40000]
    # O extrato já contém o realizado: só o previsto muda o saldo.
    assert mensal['saldo_inicial'] == [100000, 70000]
    assert mensal['saldo_final'] == [70000, 90000]
    assert mensal['liquido'] == [-30000, 20000]
    assert mensal['totais'] == {
        'entradas': 40000, 'saidas': 50000, 'saldo_inicial': 100000,
        'saldo_final': 90000, 'menor_saldo': 70000, 'primeiro_negativo': None,
    }


def test_visao_mensal_sem_saldo_e_primeiro_mes_negativo():
    eventos = fc.eventos_em_aberto([_titulo('300', date(2027, 1, 20))], HOJE)
    fim = fc.fim_dos_meses(HOJE, 2)

    sem_saldo = fc.Visao(_base(eventos, [_conta(None)]), horizonte=(fim - HOJE).days).mensal()
    assert sem_saldo['saldo_final'] == [None, None]
    assert sem_saldo['totais']['menor_saldo'] is None

    negativo = fc.Visao(_base(eventos, [_conta(10000)]), horizonte=(fim - HOJE).days).mensal()
    assert negativo['saldo_final'] == [10000, -20000]
    assert negativo['totais']['primeiro_negativo'] == '2027-01'


@pytest.mark.parametrize(('campos', 'data', 'valor', 'esperado'), [
    # Pago no vencimento pelo valor da parcela: igual à provisão.
    ({'valor_parcela': Decimal('100'), 'vencimento': date(2026, 12, 10)}, date(2026, 12, 10), 10000, None),
    # Vencimento no sábado, pago na segunda-feira: igual à provisão.
    ({'valor_parcela': Decimal('100'), 'vencimento': date(2026, 12, 12)}, date(2026, 12, 14), 10000, None),
    ({'valor_parcela': Decimal('100'), 'vencimento': date(2026, 12, 10), 'acrescimo': Decimal('2.5')},
     date(2026, 12, 10), 10250, {'tipos': ['valor'], 'diferenca': 250, 'dias': 0, 'acrescimo': 250}),
    ({'valor_parcela': Decimal('100'), 'vencimento': date(2026, 12, 10)},
     date(2026, 12, 15), 10000, {'tipos': ['data'], 'diferenca': 0, 'dias': 5}),
    ({'valor_parcela': Decimal('100'), 'vencimento': date(2026, 12, 10), 'desconto': Decimal('10')},
     date(2026, 12, 8), 9000, {'tipos': ['valor', 'data'], 'diferenca': -1000, 'dias': -2, 'desconto': 1000}),
    # Título lançado no dia do pagamento: nunca esteve na provisão.
    ({'valor_parcela': Decimal('80'), 'vencimento': date(2026, 12, 20), 'lancamento': date(2026, 12, 11)},
     date(2026, 12, 11), 8000, {'tipos': ['sem_provisao'], 'diferenca': 8000, 'dias': 0}),
    # Sem os dados da parcela, não há com o que comparar.
    ({}, date(2026, 12, 11), 8000, None),
])
def test_divergencia_da_provisao(campos, data, valor, esperado):
    resultado = fc.divergencia_da_provisao(campos, data, valor)
    if esperado is None:
        assert resultado is None
    else:
        assert {k: resultado[k] for k in esperado} == esperado


def test_visao_mensal_conta_pagamentos_diferentes_da_provisao():
    eventos = fc.eventos_de_pagamento([
        _pagamento('100', date(2026, 12, 10), valor_parcela=Decimal('100')),
        _pagamento('105', date(2026, 12, 10), valor_parcela=Decimal('100'), acrescimo=Decimal('5')),
        _pagamento('40', date(2026, 12, 11), valor_parcela=Decimal('40'), lancamento=date(2026, 12, 11)),
    ])
    eventos += fc.eventos_em_aberto([_titulo('300', date(2027, 1, 5))], HOJE)
    fim = fc.fim_dos_meses(HOJE, 2)
    visao = fc.Visao(_base(eventos, [_conta(100000)]), horizonte=(fim - HOJE).days)
    linhas = {linha['id']: linha for linha in visao.mensal()['linhas']}

    assert linhas['saida']['divergentes'] == [2, None]
    assert linhas['saida']['diferenca'] == [500 + 4000, None]
    assert linhas['entrada']['divergentes'] == [0, None]
    assert [e['valor'] for e in visao.lancamentos(tipo='divergente')] == [10500, 4000]
    pendencia = next(p for p in visao.pendencias() if p['codigo'] == 'divergente')
    assert (pendencia['qtd'], pendencia['valor'], pendencia['tipo']) == (2, 14500, 'divergente')
