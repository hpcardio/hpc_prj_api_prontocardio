import threading
from datetime import date

import pytest

from app_prontocardio.services.cache_mv import CacheCurto, chave_da_consulta


class Relogio:
    def __init__(self):
        self.agora = 0.0

    def __call__(self):
        return self.agora


def test_reaproveita_ate_vencer():
    relogio = Relogio()
    cache = CacheCurto(ttl_segundos=120, relogio=relogio)
    consultas = []

    def carregar():
        consultas.append(1)
        return [{'codigo_fornecedor': 1, 'valor': len(consultas)}]

    assert cache.linhas('k', carregar) == [
        {'codigo_fornecedor': 1, 'valor': 1}
    ]
    relogio.agora = 119
    assert cache.linhas('k', carregar) == [
        {'codigo_fornecedor': 1, 'valor': 1}
    ]
    relogio.agora = 120
    assert cache.linhas('k', carregar) == [
        {'codigo_fornecedor': 1, 'valor': 2}
    ]
    assert consultas == [1, 1]


def test_quem_altera_as_linhas_nao_altera_o_cache():
    cache = CacheCurto(ttl_segundos=120)
    primeira = cache.linhas('k', lambda: [{'titulos': 'original'}])
    primeira[0]['titulos'] = 'alterado'

    assert cache.linhas('k', lambda: []) == [{'titulos': 'original'}]


def test_ttl_zero_desliga_o_cache():
    cache = CacheCurto(ttl_segundos=0)
    consultas = []
    for _ in range(2):
        cache.linhas('k', lambda: consultas.append(1) or [])
    assert consultas == [1, 1]


def test_erro_nao_fica_em_cache():
    cache = CacheCurto(ttl_segundos=120)

    def falha():
        raise RuntimeError('MV fora')

    with pytest.raises(RuntimeError):
        cache.linhas('k', falha)
    assert cache.linhas('k', lambda: [{'ok': 1}]) == [{'ok': 1}]


def test_limita_a_quantidade_de_chaves():
    cache = CacheCurto(ttl_segundos=120, max_chaves=2)
    consultas = []

    def carregar(n):
        return lambda: consultas.append(n) or [{'n': n}]

    for n in (1, 2, 3):
        cache.linhas(n, carregar(n))
    cache.linhas(1, carregar(1))  # a mais antiga saiu
    cache.linhas(3, carregar(3))  # a mais recente ficou
    assert consultas == [1, 2, 3, 1]


def test_requisicoes_simultaneas_consultam_o_mv_uma_vez():
    cache = CacheCurto(ttl_segundos=120)
    liberar = threading.Event()
    consultas = []

    def carregar():
        consultas.append(1)
        liberar.wait(5)
        return [{'ok': 1}]

    resultados = []
    threads = [
        threading.Thread(
            target=lambda: resultados.append(cache.linhas('k', carregar))
        )
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    liberar.set()
    for t in threads:
        t.join(5)
    assert len(consultas) == 1
    assert resultados == [[{'ok': 1}]] * 3


def test_chave_considera_todos_os_parametros():
    base = {'data_inicio': date(2026, 12, 1), 'codigos_fornecedor': [1, 2]}
    invertida = dict(reversed(base.items()))
    menos_codigos = {**base, 'codigos_fornecedor': [1]}
    chave = chave_da_consulta('t', base)
    assert chave == chave_da_consulta('t', invertida)
    assert chave != chave_da_consulta('t', menos_codigos)
    assert chave != chave_da_consulta('f', base)
