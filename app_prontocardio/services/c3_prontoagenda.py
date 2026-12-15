from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from ipaddress import ip_address
from threading import Lock
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app_prontocardio.settings import Settings

FUSO_BRASIL = ZoneInfo('America/Sao_Paulo')
INTERVALO_CONSULTA = timedelta(minutes=2)
ESPERA_429 = timedelta(seconds=60)
TIMEOUT_SEGUNDOS = 15.0


class C3Erro(RuntimeError):
    def __init__(self, status_code: int, mensagem: str):
        super().__init__(mensagem)
        self.status_code = status_code
        self.mensagem = mensagem


@dataclass
class EstadoCache:
    pedidos: list[dict[str, Any]]
    gerado_em: str | None = None
    consultado_em: datetime | None = None
    proxima_tentativa_em: datetime | None = None
    situacao: str = 'NAO_CONFIGURADA'
    aviso: str | None = None


_estado = EstadoCache(pedidos=[])
_lock = Lock()


def _agora() -> datetime:
    return datetime.now(FUSO_BRASIL)


def _configuracao(settings: Settings) -> tuple[str, str] | None:
    chave = settings.C3_PRONTOAGENDA_CHAVE
    if chave is None or not chave.get_secret_value().strip():
        return None
    url = settings.C3_URL.rstrip('/')
    parsed = urlparse(url)
    privado = False
    try:
        privado = bool(parsed.hostname and ip_address(parsed.hostname).is_private)
    except ValueError:
        privado = False
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and privado):
        raise C3Erro(
            503,
            'A integração C3 exige HTTPS ou endereço HTTP de rede privada.',
        )
    return url, chave.get_secret_value()


def _ordenar(pedidos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        pedidos,
        key=lambda item: (
            not bool(item.get('critica')),
            not bool(item.get('atrasado')),
            str(item.get('prazo') or '9999-12-31'),
            int(item.get('id') or 0),
        ),
    )


CONSULTA_MARCACOES_C3 = text(
    """
    SELECT i.CD_IT_AGENDA_CENTRAL AS cd_it_agenda_central,
           i.CD_PACIENTE AS cd_paciente,
           i.HR_AGENDA AS consulta_em,
           i.DT_GRAVACAO AS marcada_em,
           i.CD_USUARIO AS usuario_mv,
           ac.CD_PRESTADOR AS cd_prestador,
           p.NM_PRESTADOR AS nm_prestador,
           CASE
             WHEN UPPER(COALESCE(i.DS_OBSERVACAO, i.DS_OBSERVACAO_GERAL, ' '))
                    LIKE '%AGENDA MEDICA%'
               OR UPPER(COALESCE(i.DS_OBSERVACAO, i.DS_OBSERVACAO_GERAL, ' '))
                    LIKE '%PRONTOAGENDA%'
             THEN 'PRONTOAGENDA'
             ELSE 'MV'
           END AS origem
      FROM DBAMV.IT_AGENDA_CENTRAL i
      JOIN DBAMV.AGENDA_CENTRAL ac
        ON ac.CD_AGENDA_CENTRAL = i.CD_AGENDA_CENTRAL
      LEFT JOIN DBAMV.PRESTADOR p
        ON p.CD_PRESTADOR = ac.CD_PRESTADOR
     WHERE i.CD_PACIENTE IN :pacientes
       AND ac.TP_AGENDA = 'A'
       AND i.DT_GRAVACAO >= :gravada_desde
       AND i.HR_AGENDA >= ADD_MONTHS(TRUNC(SYSDATE), -1)
       AND i.HR_AGENDA < ADD_MONTHS(TRUNC(SYSDATE), 6) + 1
     ORDER BY i.DT_GRAVACAO, i.CD_IT_AGENDA_CENTRAL
    """
).bindparams(bindparam('pacientes', expanding=True))


def _data_iso(valor: Any) -> datetime | None:
    if not valor:
        return None
    try:
        data = datetime.fromisoformat(str(valor).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return data if data.tzinfo else data.replace(tzinfo=FUSO_BRASIL)


def conciliar_marcacoes_mv(
    session: Session, pedidos: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Marca pedidos já atendidos no MV sem persistir dados de pacientes."""
    validos = [
        item for item in pedidos
        if (item.get('paciente') or {}).get('cd_paciente')
        and _data_iso(item.get('pedido_em'))
    ]
    if not validos:
        return [
            {
                **item,
                'ja_marcada': False,
                'marcacao_prontoagenda': None,
                'exige_motivo': False,
            }
            for item in pedidos
        ]
    pacientes = sorted({int(item['paciente']['cd_paciente']) for item in validos})
    inicio = min(_data_iso(item['pedido_em']) for item in validos)
    linhas = session.execute(
        CONSULTA_MARCACOES_C3,
        {'pacientes': pacientes, 'gravada_desde': inicio.replace(tzinfo=None)},
    ).mappings().all()
    por_paciente: dict[int, list[dict[str, Any]]] = {}
    for linha in linhas:
        por_paciente.setdefault(int(linha['cd_paciente']), []).append(dict(linha))
    resultado = []
    for original in pedidos:
        item = dict(original)
        paciente = (item.get('paciente') or {}).get('cd_paciente')
        pedido_em = _data_iso(item.get('pedido_em'))
        indicado = (item.get('medico_indicado') or {}).get('cd_prestador')
        medicos_de_outros_pedidos = {
            int(codigo)
            for outro in pedidos
            if int(outro.get('id') or 0) != int(item.get('id') or 0)
            and int((outro.get('paciente') or {}).get('cd_paciente') or 0)
            == int(paciente or 0)
            and (
                codigo := (outro.get('medico_indicado') or {}).get(
                    'cd_prestador'
                )
            )
        }
        encontrada = None
        for linha in por_paciente.get(int(paciente), []) if paciente else []:
            gravada = linha.get('marcada_em')
            medico_marcado = int(linha.get('cd_prestador') or 0)
            medico_compativel = (
                int(indicado) == medico_marcado
                if indicado
                else medico_marcado not in medicos_de_outros_pedidos
            )
            if (
                medico_compativel
                and gravada
                and pedido_em
                and gravada.replace(tzinfo=FUSO_BRASIL)
                > pedido_em.astimezone(FUSO_BRASIL)
            ):
                encontrada = linha
                break
        if encontrada:
            item['ja_marcada'] = True
            item['marcacao_prontoagenda'] = {
                'cd_it_agenda_central': encontrada['cd_it_agenda_central'],
                'consulta_em': encontrada['consulta_em'].isoformat(),
                'marcada_em': encontrada['marcada_em'].isoformat(),
                'medico': {
                    'cd_prestador': encontrada['cd_prestador'],
                    'nome': encontrada['nm_prestador'],
                },
                'origem': encontrada['origem'],
                'usuario_mv': encontrada['usuario_mv'],
            }
            item['exige_motivo'] = False
        else:
            item['ja_marcada'] = False
            item['marcacao_prontoagenda'] = None
            item['exige_motivo'] = False
        resultado.append(item)
    return resultado


def consultar_pedidos(settings: Settings, *, forcar: bool = False) -> dict:
    configuracao = _configuracao(settings)
    if configuracao is None:
        return {
            'situacao_integracao': 'NAO_CONFIGURADA',
            'aviso': 'Integração aguardando a chave de acesso do C3.',
            'gerado_em': None,
            'consultado_em': None,
            'pedidos': [],
        }
    url, chave = configuracao
    agora = _agora()
    with _lock:
        if (
            not forcar
            and _estado.proxima_tentativa_em
            and agora < _estado.proxima_tentativa_em
        ):
            return _serializar_estado()
        if (
            not forcar
            and _estado.consultado_em
            and agora - _estado.consultado_em < INTERVALO_CONSULTA
        ):
            return _serializar_estado()
        try:
            resposta = httpx.get(
                f'{url}/api/externo/call-center/pedidos',
                headers={'Authorization': f'Bearer {chave}'},
                timeout=TIMEOUT_SEGUNDOS,
            )
        except (httpx.TimeoutException, httpx.NetworkError):
            _estado.situacao = 'INDISPONIVEL'
            _estado.aviso = 'C3 indisponível; exibindo a última lista recebida.'
            _estado.consultado_em = agora
            _estado.proxima_tentativa_em = agora + INTERVALO_CONSULTA
            return _serializar_estado()
        _estado.consultado_em = agora
        if resposta.status_code == 401:
            _estado.situacao = 'CHAVE_INVALIDA'
            _estado.aviso = 'A chave do C3 foi recusada. Avise o administrador.'
            _estado.proxima_tentativa_em = agora + timedelta(hours=1)
            return _serializar_estado()
        if resposta.status_code == 404:
            _estado.situacao = 'DESLIGADA'
            _estado.aviso = 'Integração ainda não liberada pelo C3.'
            _estado.proxima_tentativa_em = agora + INTERVALO_CONSULTA
            return _serializar_estado()
        if resposta.status_code == 429:
            _estado.situacao = 'AGUARDANDO'
            _estado.aviso = 'C3 solicitou intervalo entre consultas.'
            _estado.proxima_tentativa_em = agora + ESPERA_429
            return _serializar_estado()
        if resposta.status_code >= 500:
            _estado.situacao = 'INDISPONIVEL'
            _estado.aviso = 'C3 indisponível; exibindo a última lista recebida.'
            _estado.proxima_tentativa_em = agora + INTERVALO_CONSULTA
            return _serializar_estado()
        if resposta.status_code != 200:
            raise C3Erro(resposta.status_code, 'O C3 recusou a consulta de pedidos.')
        try:
            dados = resposta.json()
        except ValueError as exc:
            raise C3Erro(502, 'O C3 respondeu em formato inválido.') from exc
        pedidos = dados.get('pedidos')
        if not isinstance(pedidos, list):
            raise C3Erro(502, 'A lista de pedidos do C3 é inválida.')
        _estado.pedidos = _ordenar(pedidos)
        _estado.gerado_em = dados.get('gerado_em')
        _estado.situacao = 'ATIVA'
        _estado.aviso = None
        _estado.proxima_tentativa_em = agora + INTERVALO_CONSULTA
        return _serializar_estado()


def enviar_motivo(
    settings: Settings,
    *,
    pedido_id: int,
    cd_it_agenda_central: int,
    motivo: str,
    usuario: str,
) -> tuple[int, dict]:
    configuracao = _configuracao(settings)
    if configuracao is None:
        raise C3Erro(503, 'Integração aguardando a chave de acesso do C3.')
    url, chave = configuracao
    try:
        resposta = httpx.post(
            f'{url}/api/externo/call-center/pedidos/{pedido_id}/motivo',
            headers={'Authorization': f'Bearer {chave}'},
            json={
                'cd_it_agenda_central': cd_it_agenda_central,
                'motivo': motivo,
                'usuario': usuario,
            },
            timeout=TIMEOUT_SEGUNDOS,
        )
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise C3Erro(503, 'Não foi possível comunicar o motivo ao C3.') from exc
    try:
        dados = resposta.json()
    except ValueError:
        dados = {}
    if resposta.status_code not in {200, 202}:
        mensagem = dados.get('erro') or 'O C3 recusou o motivo informado.'
        raise C3Erro(resposta.status_code, mensagem)
    with _lock:
        _estado.proxima_tentativa_em = None
    return resposta.status_code, dados


def _serializar_estado() -> dict:
    return {
        'situacao_integracao': _estado.situacao,
        'aviso': _estado.aviso,
        'gerado_em': _estado.gerado_em,
        'consultado_em': (
            _estado.consultado_em.isoformat() if _estado.consultado_em else None
        ),
        'pedidos': list(_estado.pedidos),
    }


def limpar_cache_para_testes() -> None:
    global _estado
    with _lock:
        _estado = EstadoCache(pedidos=[])
