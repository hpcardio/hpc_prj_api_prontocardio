import logging

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app_prontocardio.routers import financeiro
from app_prontocardio.services import medicao

TAMANHO_DIGITAL = 10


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


def _engine_sqlite():
    engine = create_engine('sqlite://')
    medicao.instrumentar_engine(engine, 'postgres')
    return engine


def test_query_lenta_registra_comando_sem_valores(caplog, monkeypatch):
    monkeypatch.setattr(medicao, 'LIMITE_QUERY_LENTA_MS', 0)
    engine = _engine_sqlite()
    medicao.logger.propagate = True
    try:
        with (
            caplog.at_level(logging.INFO, logger=medicao.logger.name),
            engine.connect() as conexao,
            medicao.medir('followup_resumo'),
        ):
            conexao.execute(
                text('SELECT   :nome   AS nome'), {'nome': 'PACIENTE TESTE'}
            ).all()
    finally:
        medicao.logger.propagate = False
    linhas = [
        r.getMessage()
        for r in caplog.records
        if 'query_lenta' in r.getMessage()
    ]
    assert len(linhas) == 1
    assert 'engine=postgres' in linhas[0]
    assert 'rotulo=followup_resumo' in linhas[0]
    assert 'sql=SELECT ? AS nome' in linhas[0]
    assert 'PACIENTE' not in linhas[0]


def test_query_rapida_nao_e_registrada_e_erro_libera_marcador(
    caplog, monkeypatch
):
    engine = _engine_sqlite()
    medicao.logger.propagate = True
    try:
        with (
            caplog.at_level(logging.INFO, logger=medicao.logger.name),
            engine.connect() as conexao,
        ):
            with pytest.raises(OperationalError):
                conexao.execute(text('SELECT * FROM tabela_inexistente'))
            assert not conexao.info.get('_medicao_inicio')
            conexao.execute(text('SELECT 1')).all()
    finally:
        medicao.logger.propagate = False
    assert not [r for r in caplog.records if 'query_lenta' in r.getMessage()]


def test_sql_longo_e_truncado_com_digital_estavel():
    sql = 'SELECT ' + ', '.join(f'c{i}' for i in range(500)) + ' FROM t'
    compacto, digital = medicao.resumir_sql(sql)
    assert compacto.endswith('...')
    assert len(compacto) == medicao.MAX_SQL_LOG + 3
    assert (
        medicao.resumir_sql('SELECT  1\n')[1]
        == medicao.resumir_sql('SELECT 1')[1]
    )
    assert len(digital) == TAMANHO_DIGITAL
