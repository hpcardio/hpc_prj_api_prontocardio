# ruff: noqa: PLR2004, E501
"""Juros pagos no MV: regras de soma e rota, com MV falso (dados fictícios)."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app_prontocardio.app import app
from app_prontocardio.database import get_session_oracle
from app_prontocardio.routers import contas_pagar_juros as rota
from app_prontocardio.security import valida_token_usuario_atual
from app_prontocardio.services import juros_mv

URL = '/app_glosas/financeiro/contas-a-pagar/juros'


def _linha(baixa, juros_1='0', juros_7='0', rateio='0', **extra):
    juros_rateio = Decimal(extra.pop('juros_rateio', '0'))
    j1, j7 = Decimal(juros_1), Decimal(juros_7)
    criterio = extra.pop(
        'criterio',
        'ACRESCIMO' if j1 or j7 else 'RATEIO E TEXTO' if juros_rateio else 'REVISAR TEXTO',
    )
    return {
        'cd_pagcon_pag': baixa, 'cd_itcon_pag': baixa + 1000, 'cd_con_pag': baixa + 2000,
        'nr_parcela': 1, 'cd_multi_empresa': extra.pop('empresa', 1),
        'cd_fornecedor': extra.pop('cd_fornecedor', 10), 'nr_documento': f'NF{baixa}',
        'fornecedor': extra.pop('fornecedor', 'FORNECEDOR TESTE'),
        'dt_pagamento': datetime(2026, 3, baixa % 28 + 1), 'dt_vencimento': datetime(2026, 2, 1),
        'cd_con_cor': 1, 'vl_pago': Decimal('1000'), 'vl_acrescimo': j1 + j7,
        'mencao': 1, 'multa': 0, 'excecao': 0,
        'juros_1': j1, 'juros_7': j7, 'rateio_bruto': Decimal(rateio), 'juros_rateio': juros_rateio,
        'juros_identificados': j1 + j7 + juros_rateio, 'criterio': criterio, **extra,
    }


LINHAS = [
    _linha(1, juros_1='10.50'),
    _linha(2, juros_7='4.25', cd_fornecedor=20, fornecedor='OUTRO LTDA'),
    _linha(3, rateio='56.20', juros_rateio='56.20', empresa=2),
    _linha(4, juros_1='3', rateio='3', criterio='REVISAR SOBREPOSICAO'),
    _linha(5),  # só o texto cita juros: pendência, sem valor
    _linha(6, rateio='9', multa=1, criterio='REVISAR MULTA'),
]


def _baixas():
    return [juros_mv.normalizar(linha) for linha in LINHAS]


def test_indicador_conta_so_baixas_com_juros_e_separa_pendencias():
    resumo = juros_mv.resumir(_baixas(), {1: 'HOSPITAL', 2: 'CLINICA'})

    assert resumo['total'] == Decimal('73.95')
    assert resumo['baixas_com_juros'] == 4
    assert resumo['codigo_1'] == {'valor': Decimal('13.50'), 'baixas': 2}
    assert resumo['codigo_7'] == {'valor': Decimal('4.25'), 'baixas': 1}
    assert resumo['rateio'] == {'valor': Decimal('56.20'), 'baixas': 1}
    assert resumo['sobreposicao'] == 1
    assert [p['cd_pagcon_pag'] for p in resumo['pendencias']] == [5, 6]
    assert [(e['empresa'], e['nome'], e['valor']) for e in resumo['por_empresa']] == [
        (1, 'HOSPITAL', Decimal('17.75')), (2, 'CLINICA', Decimal('56.20')),
    ]
    # Nunca soma o restante do pagamento nem o rateio de quem tem acréscimo.
    primeiro = resumo['fornecedores'][0]
    assert (primeiro['empresa'], primeiro['valor']) == (2, Decimal('56.20'))
    assert sum(f['valor'] for f in resumo['fornecedores']) == resumo['total']


def test_empresa_e_busca_recortam_antes_de_somar():
    baixas = _baixas()
    assert juros_mv.resumir(juros_mv.filtrar(baixas, 2, None), {})['total'] == Decimal('56.20')
    assert juros_mv.resumir(juros_mv.filtrar(baixas, None, 'outro'), {})['total'] == Decimal('4.25')
    # Código numérico: fornecedor, título, parcela ou baixa.
    assert [b['cd_pagcon_pag'] for b in juros_mv.filtrar(baixas, None, '20')] == [2]
    assert [b['cd_pagcon_pag'] for b in juros_mv.filtrar(baixas, None, '2001')] == [1]
    assert [b['cd_pagcon_pag'] for b in juros_mv.filtrar(baixas, None, 'NF3')] == [3]


def test_sql_do_pacote_tem_so_os_parametros_de_periodo():
    sql = juros_mv.SQL_JUROS
    assert set(sql.compile().params) == {'inicio', 'fim'}
    texto = sql.text
    assert "a.tp_desc_acres = 'A' AND a.cd_desc_acres IN (1, 7)" in texto
    assert 'r.cd_item_res IN (19, 37, 175)' in texto
    assert 'p.cd_pagcon_pag = 95082' in texto
    assert texto.count("REGEXP_LIKE(") == 5
    assert texto.count("'MULTA') > 0") == 5
    assert 'p.vl_acrescimo' in texto
    assert 'c.vl_acrescimo' not in texto


@pytest.fixture
def mv(monkeypatch):
    estado = {'leituras': 0, 'linhas': LINHAS, 'parametros': None}

    def ler(_oracle, sql, parametros):
        if sql is juros_mv.SQL_EMPRESAS:
            return [{'codigo': 1, 'nome': 'HOSPITAL'}, {'codigo': 2, 'nome': 'CLINICA'}]
        estado['leituras'] += 1
        estado['parametros'] = parametros
        if isinstance(estado['linhas'], Exception):
            raise estado['linhas']
        return estado['linhas']

    monkeypatch.setattr(rota, 'read_payables_rows', ler)
    monkeypatch.setattr(rota, '_cache', rota.SingleFlightTTLCache(ttl_seconds=300, stale_seconds=300, wait_seconds=1))
    app.dependency_overrides[get_session_oracle] = lambda: None
    yield estado
    app.dependency_overrides.clear()


def _cliente(perfil='usuario', telas=('contas_pagar_gestao',)):
    app.dependency_overrides[valida_token_usuario_atual] = lambda: SimpleNamespace(
        id=1, perfil=perfil, telas_permitidas=None if telas is None else list(telas)
    )
    return TestClient(app)


def test_rota_resume_e_reaproveita_a_consulta(mv):
    cliente = _cliente()
    dados = cliente.get(URL, params={'inicio': '2026-01-01', 'fim': '2026-03-31'}).json()

    assert mv['parametros'] == {'inicio': '2026-01-01', 'fim': '2026-03-31'}
    assert mv['leituras'] == 1
    assert dados['total'] == '73.95'
    assert dados['baixas_com_juros'] == 4
    assert dados['composicao']['rateio'] == {'valor': '56.20', 'baixas': 1}
    assert len(dados['pendencias']) == 2
    assert dados['pendencias'][0]['criterio_descricao'].startswith('Só o texto')
    baixa = dados['fornecedores'][0]['baixas'][0]
    assert (baixa['cd_pagcon_pag'], baixa['juros'], baixa['data_pagamento']) == (3, '56.20', '2026-03-04')

    filtrado = cliente.get(URL, params={'inicio': '2026-01-01', 'fim': '2026-03-31', 'empresa': 1}).json()
    assert filtrado['total'] == '17.75'
    assert mv['leituras'] == 1


def test_ano_lido_em_trimestres():
    periodos = list(rota._trimestres(date(2026, 1, 1), date(2026, 12, 18)))
    assert periodos == [
        (date(2026, 1, 1), date(2026, 3, 31)), (date(2026, 4, 1), date(2026, 6, 30)),
        (date(2026, 7, 1), date(2026, 9, 30)), (date(2026, 10, 1), date(2026, 12, 18)),
    ]
    assert list(rota._trimestres(date(2026, 11, 15), date(2027, 2, 2))) == [
        (date(2026, 11, 15), date(2027, 1, 31)), (date(2027, 2, 1), date(2027, 2, 2)),
    ]


def test_fim_limitado_a_hoje_e_periodo_maximo(mv):
    hoje = rota._hoje()
    cliente = _cliente()
    dados = cliente.get(URL, params={'inicio': hoje.isoformat(), 'fim': (hoje + timedelta(30)).isoformat()}).json()
    assert dados['data_corte'] == hoje.isoformat()
    assert cliente.get(URL, params={'inicio': (hoje - timedelta(400)).isoformat()}).status_code == 422
    assert cliente.get(URL, params={'inicio': (hoje + timedelta(1)).isoformat()}).status_code == 422
    assert cliente.get(URL).json()['inicio'] == f'{hoje.year}-01-01'


def test_permissao_e_falha_do_mv(mv):
    assert _cliente(telas=('contas_pagar_operacao',)).get(URL).status_code == 403
    assert _cliente(perfil='ti', telas=()).get(URL).status_code == 200
    assert _cliente(telas=None).get(URL).status_code == 200  # telas padrão
    mv['linhas'] = OperationalError('select', {}, Exception('fora do ar'))
    resposta = _cliente().get(URL, params={'inicio': '2025-01-01', 'fim': '2025-06-30'})
    assert resposta.status_code == 503
