"""Medição de desempenho: requisições lentas e cálculos do Follow-Up.

- `registrar_requisicao` grava método, caminho (sem query string, que pode
  conter nomes de pacientes), status e duração das requisições lentas.
- Queries com LIMITE_QUERY_LENTA_MS ou mais (qualquer engine instrumentada)
  são gravadas com o texto do SQL — só o comando, com os marcadores dos
  parâmetros; os valores nunca vão para o log — e uma impressão digital
  curta para agrupar execuções do mesmo comando.
- `medir` acumula, para o bloco medido, quantidade e tempo das queries
  Oracle e Postgres (eventos do SQLAlchemy) e os acertos do cache de
  consultas Oracle, e grava uma linha ao final.

A acumulação usa uma ContextVar: cada thread/requisição mede só o próprio
trabalho, inclusive nos recálculos em segundo plano do Follow-Up.
"""

import hashlib
import logging
import re
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event

LIMITE_REQUISICAO_LENTA_MS = 1000
LIMITE_QUERY_LENTA_MS = 300
MAX_SQL_LOG = 600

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


def _novo_acumulador(rotulo: str = '-') -> dict:
    return {
        'rotulo': rotulo,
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
        conn.info.setdefault(_INICIO_QUERY, []).append(time.perf_counter())

    @event.listens_for(engine, 'after_cursor_execute')
    def _depois(conn, cursor, statement, parameters, context, executemany):  # noqa: PLR0913, PLR0917 - assinatura do evento
        inicios = conn.info.get(_INICIO_QUERY)
        if not inicios:
            return
        duracao_ms = (time.perf_counter() - inicios.pop()) * 1000
        acumulador = _acumulador.get()
        if acumulador is not None:
            acumulador[f'{nome}_queries'] += 1
            acumulador[f'{nome}_ms'] += duracao_ms
        if duracao_ms >= LIMITE_QUERY_LENTA_MS:
            registrar_query_lenta(nome, statement, duracao_ms, acumulador)

    @event.listens_for(engine, 'handle_error')
    def _erro(contexto_erro):
        conexao = contexto_erro.connection
        inicios = (
            conexao.info.get(_INICIO_QUERY) if conexao is not None else None
        )
        if inicios:
            inicios.pop()


def resumir_sql(statement: str) -> tuple[str, str]:
    """Texto compacto do comando e impressão digital para agrupamento."""
    compacto = re.sub(r'\s+', ' ', str(statement or '')).strip()
    digital = hashlib.sha1(
        compacto.encode(), usedforsecurity=False
    ).hexdigest()[:10]
    if len(compacto) > MAX_SQL_LOG:
        compacto = compacto[:MAX_SQL_LOG] + '...'
    return compacto, digital


def registrar_query_lenta(
    engine: str, statement: str, duracao_ms: float, acumulador: dict | None
) -> None:
    compacto, digital = resumir_sql(statement)
    logger.info(
        'query_lenta engine=%s duracao_ms=%.0f digital=%s rotulo=%s sql=%s',
        engine,
        duracao_ms,
        digital,
        acumulador['rotulo'] if acumulador is not None else '-',
        compacto,
    )


@contextmanager
def medir(rotulo: str, **contexto):
    """Mede o bloco e grava uma linha com tempo total e por banco.

    `contexto` deve conter somente dados não sensíveis (nomes de filtros,
    paginação), nunca valores digitados pelo usuário.
    """
    anterior = _acumulador.get()
    acumulador = _novo_acumulador(rotulo)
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
                if chave != 'rotulo':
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
