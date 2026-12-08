"""Cache curto de consultas de leitura ao Oracle (MV) do Follow-Up.

A listagem do Follow-Up repete as mesmas consultas ao MV a cada recálculo:
toda gravação de tratativa invalida a listagem e cada combinação de filtros
é calculada à parte. Os dados do MV não mudam com essas gravações (que vão
para o Postgres), então a mesma consulta com os mesmos parâmetros pode ser
reaproveitada por alguns minutos — o próprio cache da listagem já serve
páginas com até FRESH_SECONDS de defasagem.

Somente SELECT/WITH são cacheados. O resultado é congelado (FrozenResult) e
cada uso recebe um Result novo, com as mesmas linhas. Limites de entradas e
de linhas evitam pressão de memória; resultados grandes não são guardados.
"""

import threading
import time
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Mapper
from sqlalchemy.orm.util import AliasedInsp
from sqlalchemy.sql import ClauseElement

from app_prontocardio.services import medicao

TTL_SECONDS = 300
MAX_ENTRADAS = 2000
MAX_LINHAS_POR_ENTRADA = 50_000
MAX_LINHAS_TOTAL = 400_000

_lock = threading.Lock()
# chave -> (expira_em, FrozenResult, linhas)
_entradas: OrderedDict = OrderedDict()
_linhas_total = 0


def _congelavel(valor):
    if isinstance(valor, dict):
        return tuple(sorted((k, _congelavel(v)) for k, v in valor.items()))
    if isinstance(valor, (list, tuple, set, frozenset)):
        itens = [_congelavel(v) for v in valor]
        return tuple(
            sorted(itens, key=repr)
            if isinstance(valor, (set, frozenset))
            else itens
        )
    if (
        isinstance(valor, (str, int, float, bool, Decimal, date, datetime))
        or valor is None
    ):
        return valor
    return repr(valor)


def _sql_de_leitura(sql: str) -> bool:
    inicio = sql.lstrip().lstrip('(').lstrip()[:6].upper()
    return inicio.startswith(('SELECT', 'WITH'))


def _retorna_entidades_orm(statement) -> bool:
    """Entidades ORM pertencem a uma sessão: nunca são compartilhadas."""
    for descricao in getattr(statement, 'column_descriptions', None) or ():
        alvo = sa_inspect(descricao.get('expr'), raiseerr=False)
        if isinstance(alvo, (Mapper, AliasedInsp)):
            return True
    return False


def chave_consulta(statement, params, dialect):
    if not isinstance(statement, ClauseElement):
        return None
    if _retorna_entidades_orm(statement):
        return None
    compilado = statement.compile(dialect=dialect)
    sql = str(compilado)
    if not _sql_de_leitura(sql):
        return None
    parametros = dict(compilado.params or {})
    if isinstance(params, dict):
        parametros.update(params)
    elif params is not None:
        return None  # executemany: nunca é leitura do Follow-Up
    return sql, _congelavel(parametros)


def _remover(chave):
    global _linhas_total  # noqa: PLW0603 - contador do processo
    _expira, _frozen, linhas = _entradas.pop(chave)
    _linhas_total -= linhas


def _obter(chave):
    with _lock:
        entrada = _entradas.get(chave)
        if entrada is None:
            return None
        if entrada[0] <= time.monotonic():
            _remover(chave)
            return None
        _entradas.move_to_end(chave)
        return entrada[1]


def _guardar(chave, frozen, linhas):
    global _linhas_total  # noqa: PLW0603 - contador do processo
    if linhas > MAX_LINHAS_POR_ENTRADA:
        return
    with _lock:
        if chave in _entradas:
            _remover(chave)
        _entradas[chave] = (time.monotonic() + TTL_SECONDS, frozen, linhas)
        _linhas_total += linhas
        while _entradas and (
            len(_entradas) > MAX_ENTRADAS or _linhas_total > MAX_LINHAS_TOTAL
        ):
            _remover(next(iter(_entradas)))


def limpar():
    global _linhas_total  # noqa: PLW0603 - contador do processo
    with _lock:
        _entradas.clear()
        _linhas_total = 0


def estatisticas() -> dict:
    with _lock:
        return {'entradas': len(_entradas), 'linhas': _linhas_total}


class SessaoOracleComCache:
    """Sessão Oracle que reaproveita leituras idênticas por TTL_SECONDS.

    Qualquer outro método é delegado à sessão real.
    """

    def __init__(self, session):
        self._session = session

    def __getattr__(self, nome):
        return getattr(self._session, nome)

    def execute(self, statement, params=None, *args, **kwargs):
        chave = None
        if not args and not kwargs:
            try:
                chave = chave_consulta(
                    statement, params, self._session.get_bind().dialect
                )
            except Exception:  # noqa: BLE001 - cache nunca derruba a consulta
                chave = None
        if chave is None:
            return self._session.execute(statement, params, *args, **kwargs)
        frozen = _obter(chave)
        if frozen is not None:
            medicao.registrar_cache_oracle(acerto=True)
            return frozen()
        medicao.registrar_cache_oracle(acerto=False)
        frozen = self._session.execute(statement, params).freeze()
        _guardar(chave, frozen, len(frozen.data))
        return frozen()

    def scalars(self, statement, params=None, *args, **kwargs):
        if args or kwargs:
            return self._session.scalars(statement, params, *args, **kwargs)
        return self.execute(statement, params).scalars()

    def scalar(self, statement, params=None, *args, **kwargs):
        if args or kwargs:
            return self._session.scalar(statement, params, *args, **kwargs)
        return self.execute(statement, params).scalar()


def com_cache(session_oracle):
    if session_oracle is None or isinstance(
        session_oracle, SessaoOracleComCache
    ):
        return session_oracle
    if not hasattr(session_oracle, 'execute') or not hasattr(
        session_oracle, 'get_bind'
    ):
        return session_oracle
    return SessaoOracleComCache(session_oracle)
