from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app_prontocardio.app import app
from app_prontocardio.routers import c3_prontoagenda as rota
from app_prontocardio.services import c3_prontoagenda as c3

PEDIDO = {
    'id': 1,
    'pedido_em': '2026-12-10T09:00:00-03:00',
    'paciente': {'cd_paciente': 999001},
    'medico_indicado': {'cd_prestador': 10},
}


@pytest.fixture(autouse=True)
def _cache_limpo():
    c3.limpar_cache_para_testes()
    yield
    c3.limpar_cache_para_testes()


def _config(chave='chave-ficticia', url='https://c3.exemplo.test'):
    return SimpleNamespace(
        C3_URL=url,
        C3_PRONTOAGENDA_CHAVE=SecretStr(chave) if chave else None,
    )


def _responder(monkeypatch, status, corpo=None):
    chamadas = []

    def get(url, **kwargs):
        chamadas.append(url)
        return httpx.Response(status, json=corpo or {})

    monkeypatch.setattr(c3.httpx, 'get', get)
    return chamadas


class Oracle:
    def __init__(self, linhas):
        self.linhas = linhas

    def execute(self, _sql, _params):
        return self

    def mappings(self):
        return self

    def all(self):
        return self.linhas


def test_rotas_registradas():
    caminhos = app.openapi()['paths']
    assert 'get' in caminhos['/operacional/c3/pedidos']
    assert 'post' in caminhos['/operacional/c3/pedidos/{pedido_id}/motivo']
    assert 'get' in caminhos['/operacional/c3/pedidos/{pedido_id}/situacao-mv']


def test_sem_chave_nao_chama_o_c3(monkeypatch):
    chamadas = _responder(monkeypatch, 200)
    resultado = c3.consultar_pedidos(_config(chave=None))
    assert resultado['situacao_integracao'] == 'NAO_CONFIGURADA'
    assert chamadas == []


def test_consulta_ordena_criticos_e_usa_cache(monkeypatch):
    chamadas = _responder(
        monkeypatch, 200, {'pedidos': [PEDIDO, {'id': 2, 'critica': True}]}
    )
    resultado = c3.consultar_pedidos(_config())
    c3.consultar_pedidos(_config())
    assert [p['id'] for p in resultado['pedidos']] == [2, 1]
    assert resultado['situacao_integracao'] == 'ATIVA'
    assert len(chamadas) == 1


@pytest.mark.parametrize(
    ('status', 'situacao'),
    [
        (401, 'CHAVE_INVALIDA'),
        (404, 'DESLIGADA'),
        (429, 'AGUARDANDO'),
        (503, 'INDISPONIVEL'),
    ],
)
def test_falha_do_c3_vira_situacao(monkeypatch, status, situacao):
    _responder(monkeypatch, status)
    resultado = c3.consultar_pedidos(_config())
    assert resultado['situacao_integracao'] == situacao


def test_recusa_http_publico():
    with pytest.raises(c3.C3Erro):
        c3.consultar_pedidos(_config(url='http://c3.exemplo.test'))


@pytest.mark.parametrize(('prestador', 'marcada'), [(10, True), (20, False)])
def test_concilia_so_com_o_medico_indicado(prestador, marcada):
    linha = {
        'cd_it_agenda_central': 5,
        'cd_paciente': 999001,
        'consulta_em': datetime(2026, 12, 20, 8),
        'marcada_em': datetime(2026, 12, 10, 10),
        'usuario_mv': 'TESTE',
        'cd_prestador': prestador,
        'nm_prestador': 'MEDICO FICTICIO',
        'origem': 'MV',
    }
    resultado = c3.conciliar_marcacoes_mv(Oracle([linha]), [PEDIDO])
    assert resultado[0]['ja_marcada'] is marcada


def test_acesso_exige_tela_da_agenda():
    with pytest.raises(HTTPException):
        rota._exigir_acesso(
            SimpleNamespace(perfil='usuario', telas_permitidas=[])
        )
    rota._exigir_acesso(
        SimpleNamespace(
            perfil='usuario', telas_permitidas=['agenda_medica_atendente']
        )
    )
