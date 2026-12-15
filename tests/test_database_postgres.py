"""Conexão ociosa derrubada pela rede não pode prender a tela."""

from unittest.mock import patch

import psycopg
import pytest

from app_prontocardio import database

# O frontend desiste em 60 s; o descarte da conexão morta cabe nesse tempo.
LIMITE_DESCARTE_MS = 15000


def test_engine_do_postgres_envia_os_limites_ao_driver():
    recebidos = {}

    def conectar(*_args, **kwargs):
        recebidos.update(kwargs)
        raise psycopg.OperationalError('sem banco no teste')

    with (
        patch.object(database.postgres_engine.dialect, 'connect', conectar),
        pytest.raises(Exception, match='sem banco no teste'),
    ):
        database.postgres_engine.raw_connection()

    for nome, valor in database.POSTGRES_CONNECT_ARGS.items():
        assert recebidos[nome] == valor
    assert 0 < recebidos['tcp_user_timeout'] <= LIMITE_DESCARTE_MS


def test_libpq_aceita_os_parametros():
    conninfo = psycopg.conninfo.make_conninfo(
        'postgresql://x:y@127.0.0.1:1/z', **database.POSTGRES_CONNECT_ARGS
    )
    assert 'tcp_user_timeout=10000' in conninfo
