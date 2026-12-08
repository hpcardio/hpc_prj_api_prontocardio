"""Medição de desempenho: requisições lentas e cálculos do Follow-Up.

- `registrar_requisicao` grava método, caminho (sem query string, que pode
  conter nomes de pacientes), status e duração das requisições lentas.
- `medir` acumula, para o bloco medido, quantidade e tempo das queries
  Oracle e Postgres (eventos do SQLAlchemy) e os acertos do cache de
  consultas Oracle, e grava uma linha ao final.

A acumulação usa uma ContextVar: cada thread/requisição mede só o próprio
trabalho, inclusive nos recálculos em segundo plano do Follow-Up.
"""

import logging
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event

LIMITE_REQUISICAO_LENTA_MS = 1000

logger = logging.getLogger('app_prontocardio.desempenho')
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(
        logging.Formatter('%(asctime)s %(levelname)s desempenho %(message)s')
    )
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

_acumulador: ContextVar[dict | None] = ContextVar(
    'medicao_acumulador', default=None
)
_INICIO_QUERY = '_medicao_inicio'
_engines_instrumentadas: set[int] = set()


def _novo_acumulador() -> dict:
    return {
        'oracle_queries': 0,
        'oracle_ms': 0.0,
        'postgres_queries': 0,
        'postgres_ms': 0.0,
        'cache_oracle_acertos': 0,
        'cache_oracle_faltas': 0,
    }


def acumulador_atual() -> dict | None:
    return _acumulador.get()


def registrar_cache_oracle(*, acerto: bool) -> None:
    acumulador = _acumulador.get()
    if acumulador is not None:
        chave = 'cache_oracle_acertos' if acerto else 'cache_oracle_faltas'
        acumulador[chave] += 1


def instrumentar_engine(engine, nome: str) -> None:
    """Soma quantidade e tempo das queries da engine no bloco medido."""
    if engine is None or id(engine) in _engines_instrumentadas:
        return
    _engines_instrumentadas.add(id(engine))

    @event.listens_for(engine, 'before_cursor_execute')
    def _antes(conn, cursor, statement, parameters, context, executemany):  # noqa: PLR0913, PLR0917 - assinatura do evento
        if _acumulador.get() is not None:
            conn.info.setdefault(_INICIO_QUERY, []).append(time.perf_counter())

    @event.listens_for(engine, 'after_cursor_execute')
    def _depois(conn, cursor, statement, parameters, context, executemany):  # noqa: PLR0913, PLR0917 - assinatura do evento
        acumulador = _acumulador.get()
        inicios = conn.info.get(_INICIO_QUERY)
        if acumulador is None or not inicios:
            return
        duracao_ms = (time.perf_counter() - inicios.pop()) * 1000
        acumulador[f'{nome}_queries'] += 1
        acumulador[f'{nome}_ms'] += duracao_ms


@contextmanager
def medir(rotulo: str, **contexto):
    """Mede o bloco e grava uma linha com tempo total e por banco.

    `contexto` deve conter somente dados não sensíveis (nomes de filtros,
    paginação), nunca valores digitados pelo usuário.
    """
    anterior = _acumulador.get()
    acumulador = _novo_acumulador()
    token = _acumulador.set(acumulador)
    inicio = time.perf_counter()
    status = 'ok'
    try:
        yield acumulador
    except Exception:
        status = 'erro'
        raise
    finally:
        _acumulador.reset(token)
        total_ms = (time.perf_counter() - inicio) * 1000
        if anterior is not None:
            for chave, valor in acumulador.items():
                anterior[chave] += valor
        extras = ' '.join(
            f'{chave}={valor}' for chave, valor in sorted(contexto.items())
        )
        logger.info(
            '%s status=%s total_ms=%.0f oracle=%d/%.0fms '
            'postgres=%d/%.0fms cache_oracle=%d/%d %s',
            rotulo,
            status,
            total_ms,
            acumulador['oracle_queries'],
            acumulador['oracle_ms'],
            acumulador['postgres_queries'],
            acumulador['postgres_ms'],
            acumulador['cache_oracle_acertos'],
            acumulador['cache_oracle_acertos']
            + acumulador['cache_oracle_faltas'],
            extras,
        )


def registrar_requisicao(
    metodo: str, caminho: str, status: int, duracao_ms: float
) -> None:
    if duracao_ms >= LIMITE_REQUISICAO_LENTA_MS:
        logger.info(
            'requisicao_lenta metodo=%s caminho=%s status=%s duracao_ms=%.0f',
            metodo,
            caminho,
            status,
            duracao_ms,
        )
