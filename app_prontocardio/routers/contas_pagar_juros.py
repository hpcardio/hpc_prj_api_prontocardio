"""Contas a Pagar · Juros pagos registrados nas baixas do MV.

Só leitura. As regras estão em ``services/juros_mv.py``. A consulta ao MV é
feita uma vez por período e guardada por alguns minutos; empresa e busca só
recortam esse resultado, antes de qualquer soma.
"""

from datetime import date, datetime, timedelta
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError

from app_prontocardio.models import Usuario
from app_prontocardio.panel_cache import CacheBusyError, SingleFlightTTLCache
from app_prontocardio.permissions import TELAS_PADRAO
from app_prontocardio.routers.contas_pagar_nfse import (
    FUSO_HOSPITAL,
    SessionOracle,
    UsuarioAtual,
)
from app_prontocardio.services import juros_mv
from app_prontocardio.services.payables_mv import read_payables_rows

router = APIRouter(
    prefix='/app_glosas/financeiro/contas-a-pagar/juros',
    tags=['contas-a-pagar-juros'],
)

TELA = 'contas_pagar_gestao'
PERFIS_GESTAO = {'ti', 'administrador'}
# Um ano de baixas por consulta: protege o MV (limite de 20 s por chamada).
DIAS_MAXIMOS = 366


def acesso_juros(usuario: UsuarioAtual) -> Usuario:
    telas = usuario.telas_permitidas
    if usuario.perfil in PERFIS_GESTAO or TELA in (
        TELAS_PADRAO if telas is None else telas
    ):
        return usuario
    raise HTTPException(HTTPStatus.FORBIDDEN, 'Sem acesso aos juros pagos.')


AcessoJuros = Annotated[Usuario, Depends(acesso_juros)]

_cache: SingleFlightTTLCache[tuple[date, date], tuple] = SingleFlightTTLCache(
    ttl_seconds=300, stale_seconds=900, wait_seconds=60
)


def _hoje() -> date:
    return datetime.now(FUSO_HOSPITAL).date()


def _trimestres(inicio: date, fim: date):
    """Períodos de até três meses: cada leitura fica abaixo dos 20 s."""
    atual = inicio
    while atual <= fim:
        mes = atual.month + 3
        proximo = date(atual.year + (mes - 1) // 12, (mes - 1) % 12 + 1, 1)
        yield atual, min(fim, proximo - timedelta(days=1))
        atual = proximo


def _ler(oracle, inicio: date, fim: date) -> tuple:
    linhas = [
        linha
        for de, ate in _trimestres(inicio, fim)
        for linha in read_payables_rows(
            oracle,
            juros_mv.SQL_JUROS,
            {'inicio': de.isoformat(), 'fim': ate.isoformat()},
        )
    ]
    empresas = read_payables_rows(oracle, juros_mv.SQL_EMPRESAS, {})
    return (
        [juros_mv.normalizar(linha) for linha in linhas],
        {int(e['codigo']): e['nome'] for e in empresas},
    )


def _baixa(b: dict) -> dict:
    return {
        **b,
        'data_pagamento': b['data_pagamento'].isoformat()
        if b['data_pagamento']
        else None,
        'vencimento': b['vencimento'].isoformat() if b['vencimento'] else None,
        'criterio_descricao': juros_mv.CRITERIOS.get(b['criterio']),
        **{
            campo: str(b[campo])
            for campo in (
                'valor_pago',
                'valor_acrescimo',
                'juros_1',
                'juros_7',
                'juros_rateio',
                'rateio_bruto',
                'juros',
            )
        },
    }


def _valores(item: dict) -> dict:
    return {
        chave: str(valor) if isinstance(valor, juros_mv.Decimal) else valor
        for chave, valor in item.items()
    }


@router.get('')
def listar_juros(
    _: AcessoJuros,
    oracle: SessionOracle,
    inicio: date | None = None,
    fim: date | None = None,
    empresa: Annotated[int | None, Query(ge=1)] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
):
    hoje = _hoje()
    inicio = inicio or date(hoje.year, 1, 1)
    # O fim fica limitado ao dia do servidor, como na consulta do pacote.
    corte = min(fim or hoje, hoje)
    if inicio > corte:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            'A data inicial não pode ser posterior à final (nem a hoje).',
        )
    if (corte - inicio).days >= DIAS_MAXIMOS:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            'Consulte no máximo um ano por vez.',
        )
    try:
        baixas, nomes = _cache.get_or_load(
            (inicio, corte), lambda: _ler(oracle, inicio, corte)
        )
    except CacheBusyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'Os juros ainda estão sendo consultados no MV. Tente de novo.',
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'Não foi possível consultar os juros no MV.',
        ) from exc
    resumo = juros_mv.resumir(juros_mv.filtrar(baixas, empresa, q), nomes)
    return {
        'inicio': inicio.isoformat(),
        'data_corte': corte.isoformat(),
        'filtros': {'empresa': empresa, 'q': q or None},
        'empresas': [
            {'codigo': codigo, 'nome': nome}
            for codigo, nome in sorted(nomes.items())
        ],
        'total': str(resumo['total']),
        'baixas_com_juros': resumo['baixas_com_juros'],
        'composicao': {
            parte: {
                'valor': str(resumo[parte]['valor']),
                'baixas': resumo[parte]['baixas'],
            }
            for parte in ('codigo_1', 'codigo_7', 'rateio')
        },
        'sobreposicao': resumo['sobreposicao'],
        'por_empresa': [_valores(item) for item in resumo['por_empresa']],
        'fornecedores': [
            {
                **_valores({k: v for k, v in f.items() if k != 'baixas'}),
                'baixas': [_baixa(b) for b in f['baixas']],
            }
            for f in resumo['fornecedores']
        ],
        'pendencias': [_baixa(b) for b in resumo['pendencias']],
    }
