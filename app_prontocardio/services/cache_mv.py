"""Cache curto, em memória do processo, para leituras pesadas do MV.

A listagem de Contas a Pagar lê a view ``HPC_V_CONTAS_A_PAGAR`` (de 5 s a 20 s
por consulta) a cada filtro, limpeza ou página, embora esses filtros sejam
aplicados em Python sobre o mesmo resultado. Guardar o resultado por poucos
minutos evita repetir a consulta; ``CP_CACHE_MV_SEGUNDOS=0`` desliga o cache.

Requisições simultâneas com a mesma chave esperam a primeira em vez de
consultar o MV ao mesmo tempo. Cada leitura devolve cópias das linhas, para
quem chama poder alterá-las sem mexer no que está guardado.
"""

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping

TTL_PADRAO_SEGUNDOS = 120
MAX_CHAVES = 32


def _congelar(valor):
    if isinstance(valor, list | tuple | set | frozenset):
        return tuple(_congelar(item) for item in valor)
    return valor


def chave_da_consulta(nome: str, parametros: Mapping) -> tuple:
    itens = sorted((k, _congelar(v)) for k, v in parametros.items())
    return (nome, tuple(itens))


class CacheCurto:
    def __init__(
        self,
        ttl_segundos: float,
        max_chaves: int = MAX_CHAVES,
        relogio: Callable[[], float] = time.monotonic,
    ):
        self.ttl_segundos = ttl_segundos
        self._max_chaves = max_chaves
        self._relogio = relogio
        self._itens: OrderedDict = OrderedDict()
        self._travas: dict = {}
        self._lock = threading.Lock()

    def _valido(self, chave):
        item = self._itens.get(chave)
        if item is None:
            return None
        expira_em, linhas = item
        if self._relogio() >= expira_em:
            del self._itens[chave]
            return None
        return linhas

    def linhas(
        self, chave, carregar: Callable[[], Iterable[Mapping]]
    ) -> list[dict]:
        """Linhas guardadas em ``chave``; se vencidas, as de ``carregar()``."""
        if self.ttl_segundos <= 0:
            return [dict(linha) for linha in carregar()]
        with self._lock:
            guardadas = self._valido(chave)
            trava = self._travas.setdefault(chave, threading.Lock())
        if guardadas is None:
            with trava:  # a 2ª requisição igual espera a 1ª consultar o MV
                guardadas = self._carregar(chave, carregar)
        return [dict(linha) for linha in guardadas]

    def _carregar(self, chave, carregar) -> tuple[dict, ...]:
        with self._lock:
            guardadas = self._valido(chave)
        if guardadas is not None:
            return guardadas
        guardadas = tuple(dict(linha) for linha in carregar())
        with self._lock:
            expira_em = self._relogio() + self.ttl_segundos
            self._itens[chave] = (expira_em, guardadas)
            self._itens.move_to_end(chave)
            while len(self._itens) > self._max_chaves:
                antiga, _ = self._itens.popitem(last=False)
                self._travas.pop(antiga, None)
        return guardadas

    def limpar(self) -> None:
        with self._lock:
            self._itens.clear()
            self._travas.clear()


cache_contas_pagar = CacheCurto(
    ttl_segundos=float(
        os.getenv('CP_CACHE_MV_SEGUNDOS', str(TTL_PADRAO_SEGUNDOS))
    )
)
