# ruff: noqa: PLR2004
# Literal counts make the cache contract explicit.
from types import SimpleNamespace

import pytest
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    insert,
    select,
    text,
)
from sqlalchemy.orm import Session

from app_prontocardio.models import Usuario
from app_prontocardio.services import medicao, oracle_cache

metadata = MetaData()
itens = Table(
    'itens_cache_teste',
    metadata,
    Column('id', Integer, primary_key=True),
    Column('descricao', String(50)),
)


@pytest.fixture
def sessao():
    engine = create_engine('sqlite://')
    metadata.create_all(engine)
    medicao.instrumentar_engine(engine, 'oracle')
    with Session(engine) as session:
        session.execute(
            insert(itens),
            [{'id': 1, 'descricao': 'A'}, {'id': 2, 'descricao': 'B'}],
        )
        session.commit()
        oracle_cache.limpar()
        yield session
    oracle_cache.limpar()


def test_leitura_identica_reaproveita_resultado(sessao):
    cache = oracle_cache.com_cache(sessao)
    consulta = text(
        'SELECT id, descricao FROM itens_cache_teste '
        'WHERE id >= :minimo ORDER BY id'
    )
    with medicao.medir('teste') as acumulador:
        primeira = cache.execute(consulta, {'minimo': 1}).mappings().all()
        segunda = cache.execute(consulta, {'minimo': 1}).mappings().all()
        outra = cache.execute(consulta, {'minimo': 2}).mappings().all()
    assert [dict(linha) for linha in primeira] == [
        {'id': 1, 'descricao': 'A'},
        {'id': 2, 'descricao': 'B'},
    ]
    assert segunda == primeira
    assert [linha['id'] for linha in outra] == [2]
    assert acumulador['oracle_queries'] == 2  # a segunda veio do cache
    assert acumulador['cache_oracle_acertos'] == 1
    assert acumulador['cache_oracle_faltas'] == 2


def test_select_core_e_scalar_tambem_usam_cache(sessao):
    cache = oracle_cache.com_cache(sessao)
    consulta = select(itens.c.descricao).where(itens.c.id == 2)
    with medicao.medir('teste') as acumulador:
        assert cache.scalar(consulta) == 'B'
        assert cache.scalars(consulta).all() == ['B']
    assert acumulador['oracle_queries'] == 1


def test_resultado_expirado_volta_ao_banco(sessao, monkeypatch):
    monkeypatch.setattr(oracle_cache, 'TTL_SECONDS', -1)
    cache = oracle_cache.com_cache(sessao)
    with medicao.medir('teste') as acumulador:
        cache.execute(text('SELECT 1')).all()
        cache.execute(text('SELECT 1')).all()
    assert acumulador['oracle_queries'] == 2


def test_escrita_e_entidade_orm_nunca_sao_cacheadas(sessao):
    dialeto = sessao.get_bind().dialect
    assert (
        oracle_cache.chave_consulta(
            text("UPDATE itens_cache_teste SET descricao = 'X'"), None, dialeto
        )
        is None
    )
    assert oracle_cache.chave_consulta(select(Usuario), None, dialeto) is None
    assert (
        oracle_cache.chave_consulta(select(Usuario.id), None, dialeto)
        is not None
    )


def test_resultado_grande_nao_e_guardado(sessao, monkeypatch):
    monkeypatch.setattr(oracle_cache, 'MAX_LINHAS_POR_ENTRADA', 1)
    cache = oracle_cache.com_cache(sessao)
    cache.execute(text('SELECT id FROM itens_cache_teste')).all()
    assert oracle_cache.estatisticas() == {'entradas': 0, 'linhas': 0}


def test_limite_total_de_linhas_descarta_as_mais_antigas(sessao, monkeypatch):
    monkeypatch.setattr(oracle_cache, 'MAX_LINHAS_TOTAL', 2)
    cache = oracle_cache.com_cache(sessao)
    cache.execute(text('SELECT id FROM itens_cache_teste')).all()  # 2 linhas
    cache.execute(text('SELECT 1')).all()  # +1: descarta a anterior
    assert oracle_cache.estatisticas() == {'entradas': 1, 'linhas': 1}


def test_sessao_sem_bind_nao_e_envolvida():
    falsa = SimpleNamespace(execute=lambda *a, **k: None)
    assert oracle_cache.com_cache(falsa) is falsa
    assert oracle_cache.com_cache(None) is None


def test_falha_ao_montar_chave_consulta_direto(monkeypatch, sessao):
    def falhar(*_args):
        raise RuntimeError

    monkeypatch.setattr(oracle_cache, 'chave_consulta', falhar)
    cache = oracle_cache.com_cache(sessao)
    assert cache.execute(text('SELECT 7')).scalar() == 7
