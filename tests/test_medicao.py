import logging

import pytest

from app_prontocardio.routers import financeiro
from app_prontocardio.services import medicao


def test_requisicao_rapida_nao_e_registrada(caplog):
    medicao.logger.propagate = True
    try:
        with caplog.at_level(logging.INFO, logger=medicao.logger.name):
            medicao.registrar_requisicao('GET', '/rapida', 200, 10)
            medicao.registrar_requisicao('GET', '/lenta', 200, 2500)
    finally:
        medicao.logger.propagate = False
    mensagens = [r.getMessage() for r in caplog.records]
    assert len(mensagens) == 1
    assert 'caminho=/lenta' in mensagens[0]
    assert 'duracao_ms=2500' in mensagens[0]


def test_medicao_registra_erro_e_repassa_excecao(caplog):
    medicao.logger.propagate = True
    try:
        with caplog.at_level(logging.INFO, logger=medicao.logger.name):
            with (
                pytest.raises(ValueError, match='falha simulada'),
                medicao.medir('bloco', filtros='x'),
            ):
                raise ValueError('falha simulada')
    finally:
        medicao.logger.propagate = False
    assert 'bloco status=erro' in caplog.records[0].getMessage()
    assert medicao.acumulador_atual() is None


def test_contexto_do_follow_up_nao_expoe_valores_digitados():
    contexto = financeiro._contexto_medicao_follow_up({
        'paciente': 'PACIENTE TESTE',
        'cd_remessa': 19001,
        'convenio': '',
        'incluir_detalhes': False,
        'agrupar_por_processo': True,
        'limit': 10,
        'offset': 0,
        'session': object(),
    })
    assert contexto == {
        'filtros': 'cd_remessa,paciente',
        'limit': 10,
        'offset': 0,
    }
    assert 'PACIENTE' not in str(contexto)
