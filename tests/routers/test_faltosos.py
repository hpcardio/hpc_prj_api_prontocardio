from datetime import datetime, timedelta
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import faltosos

TOTAL_ITENS_FICTICIOS = 3


def _usuario(perfil='usuario', telas=()):
    return SimpleNamespace(perfil=perfil, telas_permitidas=list(telas))


def _item(classificacao, modalidade):
    return {
        'cd_paciente': 900001,
        'nm_paciente': 'PACIENTE TESTE',
        'classificacao': classificacao,
        'modalidade': modalidade,
    }


class SessaoFake:
    def __init__(self, linhas):
        self.linhas = linhas
        self.parametros = None

    def execute(self, _consulta, parametros):
        self.parametros = parametros
        return self

    def mappings(self):
        return self

    def all(self):
        return self.linhas


def test_resumo_conta_classificacoes_e_modalidades():
    itens = [
        _item('FALTA_CONFIRMADA', 'consulta'),
        _item('POSSIVEL_FALTA', 'exame'),
        _item('POSSIVEL_FALTA', 'consulta'),
    ]

    assert faltosos.resumir_faltosos(itens) == {
        'total': 3,
        'faltas_confirmadas': 1,
        'possiveis_faltas': 2,
        'consultas': 2,
        'exames': 1,
    }


def test_exige_tela_da_agenda_medica_ou_perfil_administrativo():
    with pytest.raises(HTTPException) as erro:
        faltosos._exigir_acesso(_usuario())
    assert erro.value.status_code == HTTPStatus.FORBIDDEN

    faltosos._exigir_acesso(_usuario(telas=['agenda_medica_atendente']))
    faltosos._exigir_acesso(_usuario(perfil='ti'))


def test_lista_ontem_por_padrao_e_aplica_filtros():
    sessao = SessaoFake([
        _item('FALTA_CONFIRMADA', 'consulta'),
        _item('POSSIVEL_FALTA', 'exame'),
        _item('POSSIVEL_FALTA', 'consulta'),
    ])
    ontem = datetime.now(faltosos.FUSO_BRASIL).date() - timedelta(days=1)

    resposta = faltosos.listar_faltosos(
        _usuario(perfil='administrador'),
        sessao,
        modalidade='consulta',
        classificacao=None,
        limite=50,
    )

    assert sessao.parametros == {'data_referencia': ontem, 'limite': 50}
    assert resposta['data_referencia'] == ontem
    assert resposta['resumo']['total'] == len(resposta['itens'])
    assert {item['modalidade'] for item in resposta['itens']} == {'consulta'}
    assert len(sessao.linhas) == TOTAL_ITENS_FICTICIOS


def test_recusa_dia_ainda_nao_encerrado():
    hoje = datetime.now(faltosos.FUSO_BRASIL).date()

    with pytest.raises(HTTPException) as erro:
        faltosos.listar_faltosos(
            _usuario(perfil='ti'),
            SessaoFake([]),
            data_referencia=hoje,
            modalidade=None,
            classificacao=None,
            limite=10,
        )

    assert erro.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
