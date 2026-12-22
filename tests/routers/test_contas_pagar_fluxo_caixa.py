# ruff: noqa: PLR2004, E501
"""Rotas do Fluxo de Caixa, com MV e PostgreSQL falsos."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app_prontocardio.app import app
from app_prontocardio.database import get_session_oracle, get_session_postgres
from app_prontocardio.permissions import TELAS_PADRAO, normalizar_telas
from app_prontocardio.routers import contas_pagar_fluxo_caixa as rota
from app_prontocardio.security import valida_token_usuario_atual

URL = '/app_glosas/financeiro/contas-a-pagar/fluxo-de-caixa'
HOJE = datetime.now(rota.FUSO_HOSPITAL).date()


def _titulo(codigo, saldo, vencimento, **extra):
    return {
        'empresa': 1, 'cd_con_pag': codigo, 'cd_itcon_pag': codigo, 'documento': f'D{codigo}',
        'cd_fornecedor': codigo, 'fornecedor': f'FORNECEDOR {codigo}', 'cnpj': None, 'classificacao': 'MANUTENCAO',
        'descricao': 'REF A NF', 'observacao': None, 'processo': 'Contas a Pagar de Diversos',
        'conta_contabil': None, 'parcela': 1,
        'vencimento': datetime.combine(vencimento, datetime.min.time()), 'saldo': Decimal(saldo), **extra,
    }


CONTAS = [
    {'cd_con_cor': 1, 'ds_con_cor': 'CONTA A', 'cd_banco': 1, 'cd_agencia': '1', 'nr_conta': '10',
     'cd_multi_empresa': 1, 'baixas_recentes': 5},
    {'cd_con_cor': 2, 'ds_con_cor': 'CONTA B', 'cd_banco': 237, 'cd_agencia': '2', 'nr_conta': '20',
     'cd_multi_empresa': 2, 'baixas_recentes': 3},
    {'cd_con_cor': 3, 'ds_con_cor': 'TRANSITORIA', 'cd_banco': 99, 'cd_agencia': None, 'nr_conta': None,
     'cd_multi_empresa': 1, 'baixas_recentes': 9},
    {'cd_con_cor': 4, 'ds_con_cor': 'SEM USO', 'cd_banco': 33, 'cd_agencia': '3', 'nr_conta': '30',
     'cd_multi_empresa': 1, 'baixas_recentes': 0},
]


def _extrato(**extra):
    return {'id': 7, 'nome_arquivo': 'a.pdf', 'banco': 1, 'agencia': '1', 'conta': '10', 'conta_dv': None,
            'cd_con_cor': 1, 'cd_multi_empresa': 1, 'periodo_fim': HOJE, 'saldo_final': Decimal('500.00'),
            'conferido': True, **extra}


@pytest.fixture
def fontes(monkeypatch):
    dados = {
        'empresas': [{'codigo': 1, 'nome': 'ALFA', 'cnpj': '11222333000144'}, {'codigo': 2, 'nome': 'BETA', 'cnpj': None}],
        'abertos': [
            _titulo(1, '100', HOJE + timedelta(5)), _titulo(2, '50', HOJE),
            _titulo(3, '70', HOJE + timedelta(5), processo=rota.PROCESSO_PROVISAO_OC),
        ],
        'pagamentos': [], 'recebimentos': [], 'extratos': [_extrato()], 'leituras': 0,
    }
    por_sql = {
        id(rota.SQL_EMPRESAS): 'empresas', id(rota.SQL_EM_ABERTO): 'abertos',
        id(rota.SQL_PAGAMENTOS): 'pagamentos', id(rota.SQL_RECEBIMENTOS): 'recebimentos',
    }

    def ler(_oracle, sql, _parametros):
        dados['leituras'] += 1
        if isinstance(dados['abertos'], Exception):
            raise dados['abertos']
        return dados[por_sql[id(sql)]]

    postgres = SimpleNamespace(execute=lambda *_: SimpleNamespace(
        mappings=lambda: SimpleNamespace(all=lambda: dados['extratos'])
    ))
    monkeypatch.setattr(rota, 'read_payables_rows', ler)
    monkeypatch.setattr(rota, 'contas_mv', lambda _: CONTAS)
    monkeypatch.setattr(rota, 'fluxo_montado', lambda *_: ([], []))
    monkeypatch.setattr(rota, '_cache_base', rota.SingleFlightTTLCache(ttl_seconds=300, stale_seconds=300, wait_seconds=1))
    app.dependency_overrides[get_session_oracle] = lambda: None
    app.dependency_overrides[get_session_postgres] = lambda: postgres
    yield dados
    app.dependency_overrides.clear()


def _cliente(perfil='usuario', telas=('fluxo_caixa',)):
    app.dependency_overrides[valida_token_usuario_atual] = lambda: SimpleNamespace(
        id=1, perfil=perfil, telas_permitidas=list(telas)
    )
    return TestClient(app)


def test_resumo(fontes):
    resposta = _cliente().get(URL)

    assert resposta.status_code == 200
    dados = resposta.json()
    assert dados['referencia'] == HOJE.isoformat()
    assert dados['indicadores']['saidas'] == 10000
    assert dados['indicadores']['saldo_inicial'] == 50000
    assert dados['indicadores']['saldo_final'] == 40000
    assert dados['indicadores']['saldo_parcial'] is True
    assert [(c['id'], c['saldo'], c['incluida']) for c in dados['contas']] == [('1', 50000, True), ('2', None, False)]
    pendencias = {p['codigo']: p for p in dados['pendencias']}
    assert pendencias['abertos']['valor'] == 5000
    assert pendencias['previsao_compra']['valor'] == 7000
    assert pendencias['sem_extrato']['qtd'] == 1


def test_filtros_usam_a_base_guardada(fontes):
    cliente = _cliente()
    cliente.get(URL)
    leituras = fontes['leituras']
    resposta = cliente.get(URL, params={'empresa': 2, 'horizonte': '30', 'agrupar': 'mes', 'contas_fora': '1'})
    assert resposta.json()['indicadores']['saldo_inicial'] is None
    assert fontes['leituras'] == leituras


def test_mensal(fontes):
    cliente = _cliente()
    dados = cliente.get(f'{URL}/mensal', params={'meses': 2}).json()
    assert len(dados['meses']) == 2
    assert dados['meses'][0]['corrente'] is True
    assert dados['totais']['saldo_inicial'] == 50000
    linhas = {linha['id']: linha for linha in dados['linhas']}
    assert sum(linhas['saida']['previsto']) == 10000
    assert (dados['abertos_valor'], dados['contas_com_saldo'], dados['contas']) == (5000, 1, 2)
    assert dados['saldo_parcial'] is True
    assert cliente.get(f'{URL}/mensal', params={'meses': 13}).status_code == 422
    assert cliente.get(f'{URL}/mensal', params={'meses': 12, 'estimativas': True}).status_code == 200
    assert cliente.get(f'{URL}/mensal').status_code == 422


def test_meses_define_o_horizonte_dos_lancamentos(fontes):
    longe = _titulo(9, '30', rota.regras.fim_dos_meses(HOJE, 6))
    fontes['abertos'] = [*fontes['abertos'], longe]
    cliente = _cliente()
    ids = lambda params: [i['id'] for i in cliente.get(f'{URL}/lancamentos', params=params).json()['itens']]  # noqa: E731
    assert 'CP-9' not in ids({})
    assert 'CP-9' not in ids({'meses': 5})
    assert 'CP-9' in ids({'meses': 6})
    mensal = cliente.get(f'{URL}/mensal', params={'meses': 6}).json()
    assert sum(mensal['linhas'][2]['previsto']) == 13000


def test_matriz_abre_por_nivel(fontes):
    caminhos = [['saida'], ['saida', 'Operação'], ['saida', 'Operação', '1', 'FORNECEDOR 1']]
    nos = _cliente().get(f'{URL}/matriz', params={'caminhos': json.dumps(caminhos)}).json()['nos']
    assert [n['filhos'][0]['rotulo'] for n in nos] == ['Operação', 'ALFA', 'Título 1 · doc. D1 · parcela 1']
    assert nos[2]['filhos'][0]['evento'] == 'CP-1'


@pytest.mark.parametrize('caminhos', ['x', '[]', '{}', '[[]]', '[[1]]', '[["a","b","c","d","e"]]'])
def test_matriz_recusa_caminho_invalido(fontes, caminhos):
    assert _cliente().get(f'{URL}/matriz', params={'caminhos': caminhos}).status_code == 422


def test_lancamentos_totalizam_todas_as_paginas(fontes):
    cliente = _cliente()
    pagina = cliente.get(f'{URL}/lancamentos', params={'page_size': 1}).json()
    assert (pagina['total'], pagina['total_pages'], len(pagina['itens'])) == (2, 2, 1)
    assert pagina['total_saidas'] == 15000
    tudo = cliente.get(f'{URL}/lancamentos', params={'page_size': 1, 'exportar': True}).json()
    assert len(tudo['itens']) == 2
    assert 'cd_fornecedor' not in tudo['itens'][0]


def test_detalhe(fontes):
    cliente = _cliente()
    assert cliente.get(f'{URL}/lancamentos/CP-1').json()['empresa_nome'] == 'ALFA'
    assert cliente.get(f'{URL}/lancamentos/CP-999').status_code == 404


@pytest.mark.parametrize('sufixo', ['', '/mensal?meses=3', '/matriz?caminhos=[["saida"]]', '/lancamentos', '/lancamentos/CP-1'])
def test_sem_permissao_todas_as_rotas_negam(fontes, sufixo):
    assert _cliente(telas=('contas_pagar_gestao',)).get(URL + sufixo).status_code == 403
    assert fontes['leituras'] == 0
    assert _cliente(perfil='ti', telas=()).get(URL + sufixo).status_code == 200


def test_tela_e_restrita():
    assert 'fluxo_caixa' not in TELAS_PADRAO
    assert normalizar_telas(['fluxo_caixa']) == ['fluxo_caixa']


def test_falha_da_fonte_e_erro_e_nao_saldo_zero(fontes):
    fontes['abertos'] = OperationalError('x', {}, Exception('sem MV'))
    assert _cliente().get(URL).status_code == 503


def test_extrato_mais_recente_da_conta_e_saldo_antigo():
    ontem = HOJE - timedelta(1)
    contas = rota.montar_contas(CONTAS, [
        _extrato(id=1, agencia='01', periodo_fim=ontem - timedelta(5), saldo_final=Decimal('1')),
        _extrato(id=2, periodo_fim=ontem, saldo_final=Decimal('2')),
        _extrato(id=3, conta='99', cd_con_cor=None, cd_multi_empresa=None, saldo_final=None),
    ], HOJE)
    por_id = {c['id']: c for c in contas}
    assert (por_id['1']['extrato_id'], por_id['1']['saldo'], por_id['1']['desatualizada']) == (2, 200, True)
    assert (por_id['x3']['empresa'], por_id['x3']['saldo']) == (0, None)
    assert isinstance(por_id['1']['data'], date)


def test_consultas_so_leem():
    for sql in (rota.SQL_EMPRESAS, rota.SQL_EM_ABERTO, rota.SQL_PAGAMENTOS, rota.SQL_RECEBIMENTOS, rota.SQL_ULTIMOS_EXTRATOS):
        assert sql.text.strip().upper().startswith('SELECT')


def test_pagamento_diferente_da_provisao(fontes):
    hoje = datetime.combine(HOJE, datetime.min.time())
    fontes['pagamentos'] = [
        {**_titulo(20, '0', HOJE), 'cd_pagcon_pag': 20, 'data': hoje, 'valor': Decimal('120'),
         'cd_caixa': None, 'conta_corrente': 'CONTA A', 'transitoria': 0,
         'valor_parcela': Decimal('100'), 'acrescimo': Decimal('20'), 'desconto': Decimal('0'),
         'lancamento': hoje - timedelta(30)},
        {**_titulo(21, '0', HOJE), 'cd_pagcon_pag': 21, 'data': hoje, 'valor': Decimal('50'),
         'cd_caixa': None, 'conta_corrente': 'CONTA A', 'transitoria': 0,
         'valor_parcela': Decimal('50'), 'acrescimo': Decimal('0'), 'desconto': Decimal('0'),
         'lancamento': hoje - timedelta(30)},
    ]
    cliente = _cliente()
    itens = cliente.get(f'{URL}/lancamentos', params={'tipo': 'divergente'}).json()['itens']
    assert [i['id'] for i in itens] == ['PG-20']
    assert itens[0]['divergencia']['tipos'] == ['valor']
    assert itens[0]['divergencia']['diferenca'] == 2000
    linhas = {linha['id']: linha for linha in cliente.get(f'{URL}/mensal', params={'meses': 1}).json()['linhas']}
    assert linhas['saida']['divergentes'] == [1]
