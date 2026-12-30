# ruff: noqa: PLR2004
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import contas_pagar_decisoes as dec
from app_prontocardio.services.recorrencia import Marcas

HOJE = date(2026, 12, 23)


def linha(parcela, fornecedor, valor, vencimento, **campos):
    return {
        'codigo_fornecedor': fornecedor,
        'referencia_sem_cadastro': None,
        'nome_fornecedor': f'Fornecedor {fornecedor}',
        'codigo_parcela_pk': parcela,
        'codigo_contas_pagar': parcela + 1000,
        'numero_documento': f'NF-{parcela}',
        'numero_parcela': 1,
        'descricao_conta': 'Teste',
        'cd_multi_empresa': 1,
        'empresa': 'Hospital',
        'valor_duplicata': Decimal(valor),
        'data_vencimento': vencimento,
        'tipo_quitacao': 'comprometido',
        'classificacao': None,
        'observacao': None,
        'valor_honrado_oracle': Decimal('0'),
        'pagamentos_mv': None,
        'vencimento_original': None,
        **campos,
    }


LINHAS = [
    # Atrasado, normal, essencialidade 5.
    linha(
        1,
        10,
        '100',
        date(2026, 12, 20),
        codigo_conta_contabil=Decimal('4101'),
        conta_contabil='SERVICOS DE LAVANDERIA',
        codigo_processo=Decimal('12'),
        processo='Fornecedores',
    ),
    # Acordo: classificação ACORDO no MV e vencimento já prorrogado.
    linha(
        2,
        20,
        '50',
        HOJE,
        classificacao='ACORDO',
        data_alteracao_vencimento=date(2026, 12, 1),
    ),
    # Recorrente pela versão de recorrentes, vence amanhã.
    linha(3, 30, '80', date(2026, 12, 24)),
    # Quitado ontem: devido e realizado de ontem.
    linha(
        4,
        10,
        '40',
        date(2026, 12, 22),
        tipo_quitacao='quitado',
        valor_honrado_oracle=Decimal('40'),
        pagamentos_mv='2026-12-22=40.00=28=Débito C/C',
    ),
    # Pago em parte hoje no MV (fica com saldo 30).
    linha(
        5,
        20,
        '60',
        date(2026, 12, 21),
        valor_honrado_oracle=Decimal('30'),
        pagamentos_mv='2026-12-23=30.00=28=Débito C/C',
    ),
]
MARCAS = Marcas(
    versao='rec-20261218-v1',
    titulos={
        (1, 1003): {
            'fornecedor': 30,
            'grupo': 'G1',
            'recorrente': 1,
            'cenario_47': 1,
            'motivo': 'Mensal',
        }
    },
)
TRATAMENTOS = {10: {'nivel_criticidade': 5, 'critico': True}}


CENTROS = [
    {'codigo_contas_pagar': 1001, 'codigo': 7, 'nome': 'UTI ADULTO'},
    {'codigo_contas_pagar': 1001, 'codigo': 3, 'nome': 'CENTRO CIRURGICO'},
    {'codigo_contas_pagar': 1002, 'codigo': 9, 'nome': None},
]


def titulos(manuais=None):
    return dec.montar_titulos(LINHAS, manuais or {}, TRATAMENTOS, MARCAS, HOJE)


def test_titulos_tem_tipo_saldo_pagamentos_e_essencialidade():
    por_parcela = {t['codigo_parcela']: t for t in titulos()}
    assert por_parcela[1]['tipo'] == 'normal'
    assert por_parcela[1]['atrasado'] is True
    assert por_parcela[1]['nivel_criticidade'] == 5
    assert por_parcela[1]['criticidade_label'] == 'Extrema'
    assert por_parcela[2]['tipo'] == 'acordo'
    assert por_parcela[3]['tipo'] == 'recorrente'
    assert por_parcela[3]['nivel_criticidade'] == 1
    assert por_parcela[4]['saldo'] == 0
    assert por_parcela[4]['pagos'] == {date(2026, 12, 22): Decimal('40.00')}
    assert por_parcela[5]['saldo'] == Decimal('30')


def test_acordo_exige_classificacao_acordo_e_vencimento_alterado():
    prorrogado = {'data_alteracao_vencimento': date(2026, 11, 5)}
    casos = {
        # Classificação ACORDO + qualquer prorrogação: acordo.
        1: ({'classificacao': 'ACORDO', **prorrogado}, 'acordo'),
        2: ({'classificacao': ' acordo ', **prorrogado}, 'acordo'),
        # Só a classificação, sem prorrogação: não é acordo.
        3: ({'classificacao': 'ACORDO'}, 'normal'),
        # CORRENTE EM ACORDO não conta, mesmo prorrogado.
        4: ({'classificacao': 'CORRENTE EM ACORDO', **prorrogado}, 'normal'),
        # Prorrogado sem a classificação (antes era acordo legado): não é.
        5: (
            {
                'vencimento_original': date(2026, 1, 5),
                'data_acordo': date(2026, 2, 1),
                **prorrogado,
            },
            'normal',
        ),
        # A observação não entra na regra desta tela.
        6: ({'observacao': 'ACORDO FIRMADO EM 10/11', **prorrogado}, 'normal'),
    }
    linhas = [
        linha(parcela, 10, '100', HOJE, **campos)
        for parcela, (campos, _) in casos.items()
    ]
    tipos = {
        t['codigo_parcela']: t['tipo']
        for t in dec.montar_titulos(linhas, {}, {}, Marcas(), HOJE)
    }
    assert tipos == {parcela: tipo for parcela, (_, tipo) in casos.items()}


def test_pagamento_manual_abate_o_saldo():
    linhas = [linha(9, 10, '100', HOJE)]
    manuais = {
        9: [{'codigo_fornecedor': 10, 'valor_pago': Decimal('25')}],
    }
    [titulo] = dec.montar_titulos(linhas, manuais, {}, Marcas(), HOJE)
    assert titulo['saldo'] == Decimal('75')


def decisao(id_, parcela, data, valor, decidido_em=datetime(2026, 12, 23, 9)):
    return {
        'id': id_,
        'codigo_parcela': parcela,
        'data_pagamento': data,
        'valor': Decimal(valor),
        'decidido_em': decidido_em,
        'decidido_por_nome': 'Direção',
    }


def test_situacao_da_decisao():
    por_parcela = {t['codigo_parcela']: t for t in titulos()}
    situacao = dec.situacao_da_decisao
    assert situacao(decisao(1, 1, HOJE, '100'), por_parcela[1], HOJE) == (
        'aguardando',
        0,
    )
    assert situacao(
        decisao(1, 1, date(2026, 12, 22), '100', datetime(2026, 12, 22, 9)),
        por_parcela[1],
        HOJE,
    ) == ('nao_pago', 0)
    assert situacao(
        decisao(2, 5, HOJE, '60', datetime(2026, 12, 23, 8)),
        por_parcela[5],
        HOJE,
    ) == ('parcial', Decimal('30.00'))
    assert situacao(
        decisao(3, 4, date(2026, 12, 22), '40', datetime(2026, 12, 22, 8)),
        por_parcela[4],
        HOJE,
    ) == ('pago', Decimal('40'))
    # Pagamento anterior à decisão não conta para ela.
    assert situacao(
        decisao(4, 5, HOJE, '30', datetime(2026, 12, 24, 8)),
        por_parcela[5],
        HOJE,
    ) == ('aguardando', 0)


def test_painel_de_hoje_tem_pauta_calendario_e_resumo():
    decisoes = [
        decisao(7, 1, HOJE, '100'),
        decisao(8, 3, date(2026, 12, 24), '80'),
    ]
    calendario, itens, resumo = dec.montar_painel(
        titulos(), decisoes, HOJE, date(2026, 12, 21), date(2026, 12, 27), HOJE
    )
    # Pauta de hoje: o que vence hoje, o decidido para hoje (1, atrasado)
    # e o pago hoje.
    # Mais essencial primeiro; no mesmo fornecedor, o vencimento mais antigo.
    assert [i['codigo_parcela'] for i in itens] == [1, 5, 2]
    assert itens[0]['decisao']['id'] == 7
    # Valor do dia = devido + decidido + o pago dos títulos do dia.
    # 21: o parcial (5) vence nele: saldo devido + a baixa de hoje.
    assert faixas(calendario[date(2026, 12, 21)]) == ('60', '30', '0', '0')
    # 22: quitado no dia (4).
    assert faixas(calendario[date(2026, 12, 22)]) == ('40', '0', '0', '40')
    # Hoje: 2 vence (devido 50) e 1 decidido para hoje (100, atrasado).
    # A baixa de hoje do 5 (30, sem decisão) é realizado de hoje, mas
    # soma no valor do dia 21 (vencimento).
    assert faixas(calendario[HOJE]) == ('150', '50', '100', '30')
    # 24: o 3 foi decidido, sai do devido.
    assert faixas(calendario[date(2026, 12, 24)]) == ('80', '0', '80', '0')
    assert calendario[date(2026, 12, 24)]['decidido_pendente'] == Decimal('80')
    assert calendario[HOJE]['titulos'] == 3
    assert calendario[HOJE]['decisoes'] == 1
    assert faixas(resumo) == ('150', '50', '100', '30')
    assert 'em_atraso' not in resumo
    assert resumo['decidido_pago'] == 0
    assert resumo['decidido_pendente'] == Decimal('100')
    assert resumo['pago_sem_decisao'] == Decimal('30.00')
    assert resumo['decisoes'] == 1
    por_parcela = {i['codigo_parcela']: i for i in itens}
    assert por_parcela[1]['no_dia']['decidido'] == Decimal('100')
    assert por_parcela[5]['no_dia']['realizado'] == Decimal('30')
    assert por_parcela[2]['no_dia']['devido'] == Decimal('50')


def faixas(totais):
    return tuple(
        str(int(totais[f]))
        for f in ('valor', 'devido', 'decidido', 'realizado')
    )


def test_decidir_tira_do_devido_e_leva_para_o_dia_da_decisao():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    antes, _, _ = dec.montar_painel(titulos(), [], HOJE, *semana, HOJE)
    assert faixas(antes[date(2026, 12, 24)]) == ('80', '80', '0', '0')
    assert faixas(antes[HOJE]) == ('50', '50', '0', '30')
    # Antecipa o 3 (vence 24) para hoje e decide o 2 em parte.
    decisoes = [decisao(1, 3, HOJE, '80'), decisao(2, 2, HOJE, '20')]
    depois, itens, resumo = dec.montar_painel(
        titulos(), decisoes, HOJE, *semana, HOJE
    )
    # O 3 sai inteiro do dia 24 (vencimento) para o dia da decisão.
    assert faixas(depois[date(2026, 12, 24)]) == ('0', '0', '0', '0')
    assert faixas(depois[HOJE]) == ('130', '30', '100', '30')
    assert faixas(resumo) == ('130', '30', '100', '30')
    # O 3 continua na pauta do dia 24 (vence nele), mas sem somar.
    _, itens_24, resumo_24 = dec.montar_painel(
        titulos(), decisoes, date(2026, 12, 24), *semana, HOJE
    )
    assert [i['codigo_parcela'] for i in itens_24] == [3]
    assert faixas(itens_24[0]['no_dia']) == ('0', '0', '0', '0')
    assert faixas(resumo_24) == ('0', '0', '0', '0')


def test_baixa_depois_da_decisao_vira_realizado_no_dia_da_decisao():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    # 5: decidido em 22/12 para pagar 60 em 22/12; o MV baixou 30 em 23/12.
    decisoes = [
        decisao(1, 5, date(2026, 12, 22), '60', datetime(2026, 12, 22, 8))
    ]
    calendario, _, resumo = dec.montar_painel(
        titulos(), decisoes, date(2026, 12, 22), *semana, HOJE
    )
    # Dia 22: o 4 (pago, vence nele) + o 5 decidido (30 pagos + 30).
    assert faixas(calendario[date(2026, 12, 22)]) == ('100', '0', '30', '70')
    assert calendario[date(2026, 12, 22)]['decidido_pago'] == Decimal('30')
    # Não aparece de novo no dia 21 (vencimento) nem hoje (baixa).
    assert faixas(calendario[date(2026, 12, 21)]) == ('0', '0', '0', '0')
    assert faixas(calendario[HOJE]) == ('50', '50', '0', '0')
    assert resumo['pago_sem_decisao'] == Decimal('40.00')
    # Baixa anterior à decisão fica no dia em que foi feita.
    decisoes = [decisao(1, 5, HOJE, '30', datetime(2026, 12, 24, 8))]
    calendario, _, _ = dec.montar_painel(
        titulos(), decisoes, HOJE, *semana, HOJE
    )
    # A baixa de 23/12 (antes da decisão) é realizado de hoje e soma no
    # valor do dia 21 (vencimento); o decidido soma hoje.
    assert faixas(calendario[HOJE]) == ('80', '50', '30', '30')
    assert faixas(calendario[date(2026, 12, 21)]) == ('30', '0', '0', '0')


def test_valor_do_dia_soma_o_pago_do_vencimento_e_realizado_pela_baixa():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    # Vencido em 17/12 e baixado hoje sem decisão.
    atrasado = linha(
        9,
        40,
        '70',
        date(2026, 12, 17),
        tipo_quitacao='quitado',
        valor_honrado_oracle=Decimal('70'),
        pagamentos_mv='2026-12-23=70.00=28=Débito C/C',
    )
    # Vence em 26/12 e foi antecipado hoje.
    antecipado = linha(
        10,
        40,
        '20',
        date(2026, 12, 26),
        tipo_quitacao='quitado',
        valor_honrado_oracle=Decimal('20'),
        pagamentos_mv='2026-12-23=20.00=28=Débito C/C',
    )
    lista = dec.montar_titulos(
        [*LINHAS, atrasado, antecipado], {}, TRATAMENTOS, MARCAS, HOJE
    )
    calendario, itens, resumo = dec.montar_painel(
        lista, [], HOJE, *semana, HOJE
    )
    # Realizado de hoje = todas as baixas de hoje (30 + 70 + 20); o valor
    # do dia só leva o que vence hoje (o 2, em aberto).
    assert faixas(calendario[HOJE]) == ('50', '50', '0', '120')
    assert faixas(resumo) == ('50', '50', '0', '120')
    assert resumo['pago_sem_decisao'] == Decimal('120.00')
    # O antecipado soma no valor do dia 26 (vencimento).
    assert faixas(calendario[date(2026, 12, 26)]) == ('20', '0', '0', '0')
    no_dia = {i['codigo_parcela']: i['no_dia'] for i in itens}
    assert faixas(no_dia[9]) == ('0', '0', '0', '70')
    assert faixas(no_dia[10]) == ('0', '0', '0', '20')
    assert faixas(no_dia[2]) == ('50', '50', '0', '0')
    # Na pauta do dia 26 o antecipado aparece só no valor.
    _, itens_26, resumo_26 = dec.montar_painel(
        lista, [], date(2026, 12, 26), *semana, HOJE
    )
    assert [i['codigo_parcela'] for i in itens_26] == [10]
    assert faixas(resumo_26) == ('20', '0', '0', '0')


def test_pago_de_titulo_decidido_continua_no_valor_do_dia_da_decisao():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    # 1 (vence 20/12) decidido ontem para hoje e baixado hoje.
    pago = [
        {
            **LINHAS[0],
            'tipo_quitacao': 'quitado',
            'valor_honrado_oracle': Decimal('100'),
            'pagamentos_mv': '2026-12-23=100.00=28=Débito C/C',
        },
        *LINHAS[1:],
    ]
    lista = dec.montar_titulos(pago, {}, TRATAMENTOS, MARCAS, HOJE)
    decisoes = [decisao(1, 1, HOJE, '100', datetime(2026, 12, 22, 8))]
    antes, _, _ = dec.montar_painel(titulos(), decisoes, HOJE, *semana, HOJE)
    depois, _, resumo = dec.montar_painel(lista, decisoes, HOJE, *semana, HOJE)
    # A baixa passa de decidido para realizado; o valor do dia não cai.
    assert faixas(antes[HOJE]) == ('150', '50', '100', '30')
    assert faixas(depois[HOJE]) == ('150', '50', '0', '130')
    assert resumo['decidido_pago'] == Decimal('100.00')
    assert resumo['pago_sem_decisao'] == Decimal('30.00')


def test_realizado_dividido_entre_vencimento_do_dia_e_outros():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    # 1 (vence 20/12) decidido para hoje e baixado hoje.
    decidido_pago = {
        **LINHAS[0],
        'tipo_quitacao': 'quitado',
        'valor_honrado_oracle': Decimal('100'),
        'pagamentos_mv': '2026-12-23=100.00=28=Débito C/C',
    }
    # 11 vence hoje e foi baixado hoje, sem decisão.
    no_vencimento = linha(
        11,
        40,
        '40',
        HOJE,
        tipo_quitacao='quitado',
        valor_honrado_oracle=Decimal('40'),
        pagamentos_mv='2026-12-23=40.00=28=Débito C/C',
    )
    lista = dec.montar_titulos(
        [decidido_pago, *LINHAS[1:], no_vencimento],
        {},
        TRATAMENTOS,
        MARCAS,
        HOJE,
    )
    decisoes = [decisao(1, 1, HOJE, '100', datetime(2026, 12, 22, 8))]
    calendario, itens, resumo = dec.montar_painel(
        lista, decisoes, HOJE, *semana, HOJE
    )
    # Realizado de hoje: 100 (decidido, vence 20) + 30 (5, vence 21) +
    # 40 (11, vence hoje).
    assert resumo['realizado'] == Decimal('170.00')
    assert resumo['realizado_no_vencimento'] == Decimal('40.00')
    assert resumo['realizado_outros_vencimentos'] == Decimal('130.00')
    assert calendario[HOJE]['realizado_no_vencimento'] == Decimal('40.00')
    assert calendario[HOJE]['realizado_outros_vencimentos'] == Decimal(
        '130.00'
    )
    # Dia 22: o 4 foi baixado no próprio vencimento.
    dia_22 = calendario[date(2026, 12, 22)]
    assert dia_22['realizado_no_vencimento'] == Decimal('40.00')
    assert dia_22['realizado_outros_vencimentos'] == 0
    no_dia = {i['codigo_parcela']: i['no_dia'] for i in itens}
    assert no_dia[11]['realizado_no_vencimento'] == Decimal('40.00')
    assert no_dia[1]['realizado_no_vencimento'] == 0
    assert no_dia[5]['realizado_no_vencimento'] == 0


def test_decisao_de_titulo_fora_do_mv_conta_como_decidido():
    semana = (date(2026, 12, 21), date(2026, 12, 27))
    calendario, _, _ = dec.montar_painel(
        titulos(), [decisao(1, 99, HOJE, '15')], HOJE, *semana, HOJE
    )
    assert faixas(calendario[HOJE]) == ('65', '50', '15', '30')


def test_hoje_so_com_os_vencimentos_do_dia_sem_atrasados():
    _, itens, _ = dec.montar_painel(
        titulos(), [], HOJE, date(2026, 12, 21), date(2026, 12, 27), HOJE
    )
    # 1 está atrasado e sem decisão para hoje: não entra. 5 venceu antes,
    # mas foi pago hoje; 2 vence hoje.
    assert [i['codigo_parcela'] for i in itens] == [5, 2]


def test_dia_passado_nao_traz_a_pauta_de_atrasados():
    _, itens, resumo = dec.montar_painel(
        titulos(),
        [],
        date(2026, 12, 22),
        date(2026, 12, 21),
        date(2026, 12, 27),
        HOJE,
    )
    assert [i['codigo_parcela'] for i in itens] == [4]
    assert resumo['realizado'] == Decimal('40.00')


def test_dia_futuro_traz_so_os_titulos_daquele_dia():
    decisoes = [decisao(8, 1, date(2026, 12, 24), '100')]
    _, itens, resumo = dec.montar_painel(
        titulos(),
        decisoes,
        date(2026, 12, 24),
        date(2026, 12, 21),
        date(2026, 12, 27),
        HOJE,
    )
    # Vence amanhã (3) e decidido para amanhã (1).
    assert sorted(i['codigo_parcela'] for i in itens) == [1, 3]
    _, itens, _ = dec.montar_painel(
        titulos(),
        [],
        date(2026, 12, 26),
        date(2026, 12, 21),
        date(2026, 12, 27),
        HOJE,
    )
    assert itens == []


def usuario(perfil='usuario', telas=None, id_=7):
    return SimpleNamespace(
        id=id_, nome='Diretora', perfil=perfil, telas_permitidas=telas
    )


def test_permissoes():
    assert dec.leitor(usuario(telas=['contas_pagar_operacao']))
    assert dec.leitor(usuario(telas=['contas_pagar_gestao']))
    with pytest.raises(HTTPException) as erro:
        dec.leitor(usuario(telas=['follow_up_glosas']))
    assert erro.value.status_code == 403
    with pytest.raises(HTTPException):
        dec.direcao(usuario(telas=['contas_pagar_operacao']))
    assert dec.direcao(usuario(telas=[dec.TELA_DIRECAO]))
    assert dec.direcao(usuario(perfil='administrador', telas=[]))
    # Permissão padrão (None) vê, mas não decide: a tela é restrita.
    assert dec.leitor(usuario(telas=None))
    assert not dec.pode_decidir(usuario(telas=None))


class Sessao:
    def __init__(self, rowcount=0):
        self.executions = []
        self.commits = 0
        self.rowcount = rowcount

    def execute(self, statement, params=None):
        self.executions.append((str(statement), params))
        return SimpleNamespace(rowcount=self.rowcount)

    def commit(self):
        self.commits += 1


@pytest.fixture(autouse=True)
def sem_login_mv(monkeypatch):
    # Vínculo MV e flag fora do banco: sem login MV, gravação desligada.
    monkeypatch.setattr(
        dec,
        '_vinculo',
        lambda s, u: {'cd_usuario_mv': None, 'pode_gravar_no_mv': False},
    )
    monkeypatch.setattr(dec, 'prorrogacao_habilitada', lambda: False)


@pytest.fixture
def mv(monkeypatch):
    # Tabelas já criadas: as rotas não repetem o DDL.
    monkeypatch.setattr(dec, '_ddl_aplicado', True)
    monkeypatch.setattr(dec, '_hoje', lambda: HOJE)
    monkeypatch.setattr(dec, '_agora', lambda: datetime(2026, 12, 23, 9, 30))
    monkeypatch.setattr(dec, '_linhas_mv', lambda oracle: LINHAS)
    monkeypatch.setattr(dec, '_pagamentos_manuais', lambda s: {})
    monkeypatch.setattr(dec, '_tratamentos', lambda s: TRATAMENTOS)
    monkeypatch.setattr(dec, 'garantir_tabela', lambda s: None)
    monkeypatch.setattr(dec.marcas_recorrentes, 'obter', lambda s: MARCAS)
    monkeypatch.setattr(dec, '_ler_centros_de_custo', lambda o, c: CENTROS)
    monkeypatch.setattr(dec, '_ler_valor_bruto_log', lambda o, c: [])
    dec.cache_contas_pagar.limpar()
    yield
    dec.cache_contas_pagar.limpar()


def test_decidir_grava_e_substitui_a_decisao_anterior(mv):
    sessao = Sessao()
    resposta = dec.decidir(
        dec.DecisaoInput(data=HOJE, parcelas=[1, 2, 1], observacao=' ok '),
        usuario(telas=[dec.TELA_DIRECAO]),
        sessao,
        None,
    )
    assert resposta['quantidade'] == 2
    assert resposta['valor'] == '150.00'
    assert sessao.commits == 1
    update, *inserts = sessao.executions
    assert 'SET cancelado_em' in update[0]
    assert update[1]['parcelas'] == [1, 2]
    assert [p['parcela'] for _, p in inserts] == [1, 2]
    assert inserts[0][1]['valor'] == Decimal('100')
    assert inserts[0][1]['nivel'] == 5
    assert inserts[1][1]['tipo'] == 'acordo'
    assert inserts[0][1]['observacao'] == 'ok'
    assert inserts[0][1]['fornecedor'] == '10'


def test_decidir_recusa_data_passada_e_titulo_sem_saldo(mv):
    with pytest.raises(HTTPException) as erro:
        dec.decidir(
            dec.DecisaoInput(data=date(2026, 12, 22), parcelas=[1]),
            usuario(),
            Sessao(),
            None,
        )
    assert erro.value.status_code == 422
    sessao = Sessao()
    with pytest.raises(HTTPException) as erro:
        dec.decidir(
            dec.DecisaoInput(data=HOJE, parcelas=[1, 4, 99]),
            usuario(),
            sessao,
            None,
        )
    assert '4, 99' in erro.value.detail
    assert sessao.executions == []


def test_cancelar_desfaz_sem_apagar(mv):
    sessao = Sessao(rowcount=2)
    resposta = dec.cancelar(
        dec.CancelamentoInput(ids=[7, 8, 7]), usuario(), sessao
    )
    assert resposta['quantidade'] == 2
    sql, params = sessao.executions[0]
    assert sql.lstrip().startswith('UPDATE')
    assert 'DELETE' not in sql
    assert params['ids'] == [7, 8]
    assert sessao.commits == 1


def test_painel_serializa_e_informa_permissao(mv, monkeypatch):
    monkeypatch.setattr(
        dec, '_ler_decisoes', lambda s, i, f, p: [decisao(7, 1, HOJE, '100')]
    )
    resposta = dec.painel(
        usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    assert resposta['data'] == '2026-12-23'
    assert resposta['inicio'] == '2026-12-21'
    assert resposta['fim'] == '2026-12-27'
    assert resposta['pode_decidir'] is False
    assert resposta['pode_alterar_vencimento'] is False
    assert len(resposta['calendario']) == 7
    assert resposta['resumo']['decidido'] == '100.00'
    # Saldo em aberto no período: 30 (parcial) + 50 + 80; o quitado não soma.
    assert resposta['totais_periodo']['devido'] == '160.00'
    # Valor na semana: 60 (21) + 40 (22) + 150 (hoje) + 80 (24).
    assert resposta['totais_periodo']['valor'] == '330.00'
    assert resposta['resumo']['valor'] == '150.00'
    assert resposta['itens'][0]['no_dia'] == {
        'valor': '100.00',
        'devido': '0.00',
        'decidido': '100.00',
        'realizado': '0.00',
        'pago_decidido': '0.00',
        'realizado_no_vencimento': '0.00',
    }
    assert resposta['itens'][0]['decisao']['situacao'] == 'aguardando'
    assert resposta['itens'][0]['data_vencimento'] == '2026-12-20'
    assert resposta['centros_custo_indisponiveis'] is False
    por_parcela = {i['codigo_parcela']: i for i in resposta['itens']}
    assert por_parcela[1]['centros_custo'] == [
        {'codigo': 3, 'nome': 'CENTRO CIRURGICO'},
        {'codigo': 7, 'nome': 'UTI ADULTO'},
    ]
    assert por_parcela[2]['centros_custo'] == [
        {'codigo': 9, 'nome': 'Setor 9'}
    ]
    assert por_parcela[5]['centros_custo'] == []
    assert por_parcela[1]['codigo_conta_contabil'] == 4101
    assert por_parcela[1]['conta_contabil'] == 'SERVICOS DE LAVANDERIA'
    assert por_parcela[1]['codigo_processo'] == 12
    assert por_parcela[1]['processo'] == 'Fornecedores'
    assert por_parcela[5]['codigo_processo'] is None
    assert por_parcela[5]['processo'] is None


def test_painel_abre_sem_centro_de_custo_quando_o_mv_falha(mv, monkeypatch):
    def falha(oracle, codigos):
        raise dec.SQLAlchemyError('ORA-03113')

    monkeypatch.setattr(dec, '_ler_centros_de_custo', falha)
    monkeypatch.setattr(dec, '_ler_decisoes', lambda s, i, f, p: [])
    resposta = dec.painel(
        usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    assert resposta['centros_custo_indisponiveis'] is True
    assert resposta['itens']
    assert all(item['centros_custo'] == [] for item in resposta['itens'])


def test_centros_de_custo_consulta_em_lotes():
    class Oracle:
        def __init__(self):
            self.lotes = []

        def execute(self, sql, params):
            self.lotes.append(params['codigos'])
            linhas = [
                {'codigo_contas_pagar': c, 'codigo': 1, 'nome': 'ADM'}
                for c in params['codigos']
            ]
            return SimpleNamespace(mappings=lambda: linhas)

    oracle = Oracle()
    codigos = list(range(1, 1902)) + [None, 5]
    linhas = dec._ler_centros_de_custo(oracle, tuple(range(1, 1902)))
    assert [len(lote) for lote in oracle.lotes] == [900, 900, 101]
    assert len(linhas) == 1901
    dec.cache_contas_pagar.limpar()
    try:
        por_titulo = dec.centros_de_custo(Oracle(), codigos)
    finally:
        dec.cache_contas_pagar.limpar()
    assert por_titulo[5] == [{'codigo': 1, 'nome': 'ADM'}]
    assert dec.centros_de_custo(Oracle(), [None]) == {}


def test_periodo_limitado():
    with pytest.raises(HTTPException):
        dec._periodo(HOJE, date(2026, 12, 1), date(2027, 3, 1))
    with pytest.raises(HTTPException):
        dec._periodo(HOJE, date(2026, 12, 2), date(2026, 12, 1))


# ------------------------------------------------- histórico de vencimento

ALTERACAO_RC = {
    'id': 1,
    'alterado_em': datetime(2026, 12, 23, 10, 15),
    'vencimento_anterior': date(2026, 12, 20),
    'vencimento_novo': date(2026, 12, 30),
    'codigo_motivo': 3,
    'motivo': 'ALTERAÇÃO DE VENCIMENTO',
    'justificativa': 'Fornecedor aceitou pagar no fim do mês',
    'login_mv': 'RH000001',
    'usuario_nome': 'Diretora',
    'situacao': 'gravado_mv',
    'detalhe': None,
    'codigo_historico_mv': 900,
}
PRORROGACOES_MV = [
    {
        'codigo_historico_mv': 900,  # a mesma alteração, gravada no MV
        'alterado_em': datetime(2026, 12, 23, 10, 15),
        'vencimento_anterior': date(2026, 12, 20),
        'vencimento_novo': date(2026, 12, 30),
        'codigo_motivo': 3,
        'motivo': 'ALTERAÇÃO DE VENCIMENTO',
        'justificativa': 'Fornecedor aceitou',
        'login_mv': 'RH000001',
        'usuario_nome': 'USUARIO FICTICIO',
    },
    {
        'codigo_historico_mv': 800,
        'alterado_em': datetime(2026, 11, 5),
        'vencimento_anterior': date(2026, 11, 10),
        'vencimento_novo': date(2026, 12, 20),
        'codigo_motivo': 1,
        'motivo': 'FERIADO',
        'justificativa': None,
        'login_mv': 'RH000002',
        'usuario_nome': 'OPERADOR FICTICIO',
    },
]
MOTIVOS = [
    {'codigo': Decimal('1'), 'nome': 'FERIADO'},
    {'codigo': Decimal('3'), 'nome': 'ALTERAÇÃO DE VENCIMENTO'},
]


def test_juntar_historico_sem_duplicar_o_que_ja_esta_no_mv():
    historico = dec.juntar_historico([ALTERACAO_RC], PRORROGACOES_MV)
    assert [h['origem'] for h in historico] == ['receita_certa', 'mv']
    recente, antiga = historico
    assert recente['alterado_em'] == '2026-12-23T10:15:00'
    assert recente['justificativa'].startswith('Fornecedor aceitou pagar')
    assert recente['usuario_nome'] == 'Diretora'
    assert antiga == {
        'origem': 'mv',
        'alterado_em': '2026-11-05T00:00:00',
        'vencimento_anterior': '2026-11-10',
        'vencimento_novo': '2026-12-20',
        'codigo_motivo': 1,
        'motivo': 'FERIADO',
        'justificativa': None,
        'login_mv': 'RH000002',
        'usuario_nome': 'OPERADOR FICTICIO',
        'situacao': 'gravado_mv',
        'detalhe': None,
    }


def test_historico_de_vencimento_junta_receita_certa_e_mv(monkeypatch):
    monkeypatch.setattr(dec, 'garantir_tabela', lambda s: None)
    monkeypatch.setattr(dec, '_ler_alteracoes', lambda s, p: [ALTERACAO_RC])
    lidos = []

    def historico_mv(oracle, parcela):
        lidos.append(parcela)
        return PRORROGACOES_MV

    monkeypatch.setattr(dec, '_ler_historico_mv', historico_mv)
    monkeypatch.setattr(dec, '_ler_motivos_mv', lambda o: MOTIVOS)
    monkeypatch.setattr(dec, '_ler_linhagem_mv', lambda o, p: (None, []))
    monkeypatch.setattr(dec, '_ler_linhagem_rc', lambda s, p, c: ([], [], []))
    resposta = dec.historico_de_vencimento(
        1, usuario(telas=[dec.TELA_DIRECAO]), Sessao(), None
    )
    assert lidos == [1]
    assert len(resposta['historico']) == 2
    assert resposta['historico_mv_indisponivel'] is False
    assert resposta['motivos'] == [
        {'codigo': 1, 'nome': 'FERIADO'},
        {'codigo': 3, 'nome': 'ALTERAÇÃO DE VENCIMENTO'},
    ]
    # Sem gravação no MV, a tela não oferece a alteração.
    assert resposta['pode_alterar_vencimento'] is False
    assert resposta['login_mv'] == {'pode_gravar': False, 'login': None}


def test_historico_abre_sem_o_mv(monkeypatch):
    def falha(*args):
        raise dec.SQLAlchemyError('ORA-03113')

    monkeypatch.setattr(dec, 'garantir_tabela', lambda s: None)
    monkeypatch.setattr(dec, '_ler_alteracoes', lambda s, p: [ALTERACAO_RC])
    monkeypatch.setattr(dec, '_ler_historico_mv', falha)
    monkeypatch.setattr(dec, '_ler_linhagem_mv', falha)
    monkeypatch.setattr(dec, '_ler_linhagem_rc', lambda s, p, c: ([], [], []))
    resposta = dec.historico_de_vencimento(
        1, usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    assert resposta['historico_mv_indisponivel'] is True
    assert [h['origem'] for h in resposta['historico']] == ['receita_certa']
    assert resposta['motivos'] == []
    assert resposta['linhagem_mv_indisponivel'] is True
    assert [e['tipo'] for e in resposta['linhagem']] == ['prorrogacao']


def test_historico_le_so_a_parcela_e_so_prorrogacoes_de_pagar():
    sql = str(dec.SQL_HISTORICO_MV)
    assert 'h.cd_itcon_pag = :parcela' in sql
    assert "h.tp_prorrogacao = 'PAG'" in sql
    assert 'dbasgu.usuarios' in sql
    assert 'contas_pagar_vencimento_alteracoes' in ' '.join(dec.DDL)
    assert not any('DELETE' in ddl.upper() for ddl in dec.DDL)


def test_ddl_roda_uma_vez_por_processo_e_libera_a_trava(monkeypatch):
    monkeypatch.setattr(dec, '_ddl_aplicado', False)
    sessao = Sessao()
    dec.garantir_tabela(sessao)
    assert [sql for sql, _ in sessao.executions] == list(dec.DDL)
    assert sessao.commits == 1
    outra = Sessao()
    dec.garantir_tabela(outra)
    assert outra.executions == []
    assert outra.commits == 0


def test_ddl_com_erro_tenta_de_novo_na_proxima(monkeypatch):
    monkeypatch.setattr(dec, '_ddl_aplicado', False)

    class Falha(Sessao):
        def execute(self, *a, **k):
            raise RuntimeError('banco indisponível')

    with pytest.raises(RuntimeError):
        dec.garantir_tabela(Falha())
    assert dec._ddl_aplicado is False


def test_vencidos_a_decidir_sem_decisao_vigente():
    # 1 (venc. 20/12, saldo 100) está vencido e sem decisão. O 5 (venc.
    # 21/12) foi pago em parte hoje: já está na pauta do dia.
    vencidos = dec.vencidos_a_decidir(titulos(), [], HOJE)
    assert [t['codigo_parcela'] for t in vencidos] == [1]
    assert vencidos[0]['vencido_a_decidir'] is True
    assert vencidos[0]['pago_no_dia'] == 0
    # Sem o pagamento de hoje, o 5 também vai para os vencidos.
    lista = titulos()
    del next(t for t in lista if t['codigo_parcela'] == 5)['pagos'][HOJE]
    assert [
        t['codigo_parcela'] for t in dec.vencidos_a_decidir(lista, [], HOJE)
    ] == [1, 5]
    # Decidido para hoje ou depois: sai dos vencidos.
    assert (
        dec.vencidos_a_decidir(titulos(), [decisao(7, 1, HOJE, '100')], HOJE)
        == []
    )
    # Decisão para um dia que já passou (não paga): volta a decidir.
    passada = dec.vencidos_a_decidir(
        titulos(), [decisao(8, 1, date(2026, 12, 22), '100')], HOJE
    )
    assert [t['codigo_parcela'] for t in passada] == [1]
    assert passada[0]['decisao']['id'] == 8


def test_painel_traz_vencidos_a_decidir_so_hoje(mv, monkeypatch):
    monkeypatch.setattr(dec, '_ler_decisoes', lambda s, i, f, p: [])
    resposta = dec.painel(
        usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    [vencido] = resposta['vencidos_a_decidir']
    assert vencido['codigo_parcela'] == 1
    assert vencido['vencido_a_decidir'] is True
    assert vencido['centros_custo'] == [
        {'codigo': 3, 'nome': 'CENTRO CIRURGICO'},
        {'codigo': 7, 'nome': 'UTI ADULTO'},
    ]
    assert resposta['resumo']['vencidos_a_decidir'] == '100.00'
    assert resposta['resumo']['vencidos_a_decidir_titulos'] == 1
    # Não entram na pauta nem nos totais do dia.
    assert 1 not in {i['codigo_parcela'] for i in resposta['itens']}
    assert resposta['resumo']['devido'] == '50.00'
    outro_dia = dec.painel(
        usuario(telas=['contas_pagar_operacao']),
        Sessao(),
        None,
        data=date(2026, 12, 24),
    )
    assert outro_dia['vencidos_a_decidir'] == []
    assert outro_dia['resumo']['vencidos_a_decidir'] == '0.00'


# ----------------------------------------------- pagamentos e linhagem


def test_titulo_traz_a_data_de_cada_pagamento():
    por_parcela = {t['codigo_parcela']: t for t in titulos()}
    assert por_parcela[5]['pagamentos'] == [
        {'data': '2026-12-23', 'valor': '30.00', 'processo': 'Débito C/C'}
    ]
    assert por_parcela[2]['pagamentos'] == []


TITULO_MV = {
    'codigo_contas_pagar': 4827,
    'numero_parcela': 22,
    'lancado_em': datetime(2022, 9, 6),
    'login_mv': 'RH000001',
    'usuario_nome': 'OPERADOR LANCAMENTO',
    'importado_em': None,
}


def log(em, login, campos):
    return {
        'em': em,
        'tipo': 'I',
        'login_mv': login,
        'usuario_nome': f'NOME {login}',
        'campos': campos,
    }


LOG_MV = [
    log(
        datetime(2022, 9, 6, 14, 36, 59),
        'RH000001',
        'Conta inserida. Campos: Documento: PARC 22/30; Data Lançamento: '
        '06/09/2022; ',
    ),
    log(
        datetime(2026, 11, 24, 19, 40, 21),
        'RH000002',
        'Conta alterada. Campos: Observação: ACORDO; Classificação: 1; ',
    ),
    # Outra parcela do mesmo título: fica de fora.
    log(
        datetime(2026, 11, 27, 11, 6, 54),
        'RH000003',
        'Pagamento 97418 da parcela 21. Campos: Dt. Pagamento: 26/11/26; '
        'Vl. Pago: 50000; ',
    ),
    log(
        datetime(2026, 12, 29, 9, 3, 36),
        'RH000004',
        'Pagamento 99393 da parcela 22. Campos: Dt. Pagamento: 28/12/26; '
        'Vl. Pago: 50000; Vl. Acréscimo: ; Vl. Desconto: 150,5; ',
    ),
    log(
        datetime(2026, 12, 29, 10, 0, 0),
        'RH000004',
        'Cancelamento do pagamento 99393 da parcela 22.',
    ),
]


def test_linhagem_junta_mv_vencimentos_e_receita_certa():
    vencimentos = dec.juntar_historico([ALTERACAO_RC], [])
    decisoes = [
        {
            'decidido_em': datetime(2026, 12, 28, 16, 36),
            'decidido_por_nome': 'Direção',
            'data_pagamento': date(2026, 12, 28),
            'valor': Decimal('50000'),
            'observacao': None,
            'cancelado_em': None,
            'cancelado_por_nome': None,
        }
    ]
    baixas_rc = [{'cd_pagcon_pag': 99393, 'usuario_nome': 'Analista RC'}]
    linhagem = dec.montar_linhagem(
        TITULO_MV, LOG_MV, vencimentos, [], baixas_rc, decisoes
    )
    tipos = [e['tipo'] for e in linhagem]
    assert tipos[0] == 'lancamento'
    assert tipos.count('baixa') == 1  # o da parcela 21 ficou de fora
    assert {'estorno', 'alteracao', 'prorrogacao', 'decisao'} <= set(tipos)
    # Do mais antigo para o mais recente.
    assert [e['em'] for e in linhagem] == sorted(
        (e['em'] for e in linhagem), key=lambda v: v[:19]
    )
    lancamento = linhagem[0]
    assert lancamento['em'] == '2022-09-06T14:36:59'
    assert lancamento['login_mv'] == 'RH000001'
    assert lancamento['usuario_nome'] == 'NOME RH000001'
    assert lancamento['documento'] == 'PARC 22/30'
    alteracao = next(e for e in linhagem if e['tipo'] == 'alteracao')
    assert alteracao['descricao'] == 'Observação: ACORDO; Classificação: 1'
    baixa = next(e for e in linhagem if e['tipo'] == 'baixa')
    assert baixa['em'] == '2026-12-29T09:03:36'
    assert baixa['data_pagamento'] == '2026-12-28'
    assert baixa['valor'] == '50000.00'
    assert baixa['desconto'] == '150.50'
    assert baixa['acrescimo'] is None
    assert baixa['login_mv'] == 'RH000004'
    # A baixa feita pelo Receita Certa leva o usuário do sistema.
    assert baixa['origem'] == 'receita_certa'
    assert baixa['usuario_rc'] == 'Analista RC'
    decisao_ = next(e for e in linhagem if e['tipo'] == 'decisao')
    assert decisao_['usuario_rc'] == 'Direção'
    assert (
        decisao_['descricao'] == 'Decisão "Pagar" em 28/12/2026 · R$ 50.000,00'
    )


def test_linhagem_importacao_pela_entrada_e_pelo_receita_certa():
    importado = {**TITULO_MV, 'importado_em': datetime(2026, 11, 20)}
    linhagem = dec.montar_linhagem(importado, LOG_MV[:1], [], [], [], [])
    assert linhagem[0]['tipo'] == 'importacao'
    assert linhagem[0]['descricao'] == 'Título importado da entrada no MV'
    rc = [{'desfeita_em': None, 'usuario_nome': 'Operador RC'}]
    linhagem = dec.montar_linhagem(TITULO_MV, LOG_MV[:1], [], rc, [], [])
    assert linhagem[0]['origem'] == 'receita_certa'
    assert linhagem[0]['usuario_rc'] == 'Operador RC'
    assert linhagem[0]['login_mv'] == 'RH000001'


def test_linhagem_de_titulo_anterior_ao_log_usa_o_lancamento():
    linhagem = dec.montar_linhagem(TITULO_MV, [], [], [], [], [])
    assert len(linhagem) == 1
    assert linhagem[0]['tipo'] == 'lancamento'
    assert linhagem[0]['sem_hora'] is True
    assert linhagem[0]['login_mv'] == 'RH000001'
    assert linhagem[0]['usuario_nome'] == 'OPERADOR LANCAMENTO'


def test_decisao_desfeita_entra_na_linhagem():
    decisoes = [
        {
            'decidido_em': datetime(2026, 12, 20, 9),
            'decidido_por_nome': 'Direção',
            'data_pagamento': date(2026, 12, 22),
            'valor': Decimal('10'),
            'observacao': None,
            'cancelado_em': datetime(2026, 12, 21, 9),
            'cancelado_por_nome': 'Diretora 2',
        }
    ]
    linhagem = dec.montar_linhagem(None, [], [], [], [], decisoes)
    assert [e['tipo'] for e in linhagem] == ['decisao', 'decisao_cancelada']
    assert linhagem[1]['usuario_rc'] == 'Diretora 2'


def test_linhagem_le_o_log_da_conta_a_pagar_com_usuario():
    sql = str(dec.SQL_LOG_MV)
    assert 'dbamv.log_con_pag_con_rec' in sql
    assert 'l.cd_conta = :conta' in sql
    assert "l.tp_conta = 'P'" in sql
    assert 'dbasgu.usuarios' in sql
    assert 'cd_usuario_ins' in str(dec.SQL_TITULO_MV)


def test_historico_traz_a_linhagem_e_isola_falha_do_log(monkeypatch):
    def falha(*args):
        raise dec.SQLAlchemyError('ORA-00942')

    monkeypatch.setattr(dec, 'garantir_tabela', lambda s: None)
    monkeypatch.setattr(dec, '_ler_alteracoes', lambda s, p: [])
    monkeypatch.setattr(dec, '_ler_historico_mv', lambda o, p: [])
    monkeypatch.setattr(dec, '_ler_motivos_mv', lambda o: MOTIVOS)
    contas = []

    def rc(session, parcela, conta):
        contas.append(conta)
        return [], [], []

    monkeypatch.setattr(dec, '_ler_linhagem_rc', rc)
    monkeypatch.setattr(
        dec, '_ler_linhagem_mv', lambda o, p: (TITULO_MV, LOG_MV[:2])
    )
    resposta = dec.historico_de_vencimento(
        227704, usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    assert contas == [4827]
    assert [e['tipo'] for e in resposta['linhagem']] == [
        'lancamento',
        'alteracao',
    ]
    assert resposta['linhagem_mv_indisponivel'] is False
    # Falha só no log: as prorrogações e os motivos continuam.
    monkeypatch.setattr(dec, '_ler_linhagem_mv', falha)
    resposta = dec.historico_de_vencimento(
        227704, usuario(telas=['contas_pagar_operacao']), Sessao(), None
    )
    assert resposta['linhagem_mv_indisponivel'] is True
    assert resposta['historico_mv_indisponivel'] is False
    assert resposta['motivos'] != []
    assert contas[-1] is None
