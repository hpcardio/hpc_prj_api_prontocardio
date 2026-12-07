from datetime import date, datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app_prontocardio.database import get_session_oracle
from app_prontocardio.models import Usuario
from app_prontocardio.security import valida_token_usuario_atual

router = APIRouter(prefix='/operacional/faltosos', tags=['operacional'])
Oracle = Annotated[Session, Depends(get_session_oracle)]
UsuarioAtual = Annotated[Usuario, Depends(valida_token_usuario_atual)]
FUSO_BRASIL = ZoneInfo('America/Sao_Paulo')
TELAS = {
    'agenda_medica_atendente',
    'agenda_medica_admin',
    'agenda_medica_responsavel',
}


CONSULTA_FALTOSOS = text(
    """
    SELECT iac.CD_IT_AGENDA_CENTRAL AS cd_it_agenda_central,
           iac.CD_AGENDA_CENTRAL AS cd_agenda_central,
           iac.CD_PACIENTE AS cd_paciente,
           p.NM_PACIENTE AS nm_paciente,
           iac.HR_AGENDA AS horario,
           iac.CD_ITEM_AGENDAMENTO AS cd_item_agendamento,
           ia.DS_ITEM_AGENDAMENTO AS ds_item_agendamento,
           pr.CD_PRESTADOR AS cd_prestador,
           pr.NM_PRESTADOR AS nm_prestador,
           ac.CD_UNIDADE_ATENDIMENTO AS cd_unidade_atendimento,
           ua.DS_UNIDADE_ATENDIMENTO AS ds_unidade_atendimento,
           CASE WHEN ac.CD_PRESTADOR IS NOT NULL THEN 'consulta'
                ELSE 'exame' END modalidade,
           CASE WHEN iac.TP_PRESENCA_FALTA = 'F'
                THEN 'FALTA_CONFIRMADA' ELSE 'POSSIVEL_FALTA' END classificacao
      FROM DBAMV.IT_AGENDA_CENTRAL iac
      JOIN DBAMV.AGENDA_CENTRAL ac
        ON ac.CD_AGENDA_CENTRAL = iac.CD_AGENDA_CENTRAL
      LEFT JOIN DBAMV.PACIENTE p ON p.CD_PACIENTE = iac.CD_PACIENTE
      LEFT JOIN DBAMV.ITEM_AGENDAMENTO ia
        ON ia.CD_ITEM_AGENDAMENTO = iac.CD_ITEM_AGENDAMENTO
      LEFT JOIN DBAMV.PRESTADOR pr ON pr.CD_PRESTADOR = ac.CD_PRESTADOR
      LEFT JOIN DBAMV.UNIDADE_ATENDIMENTO ua
        ON ua.CD_UNIDADE_ATENDIMENTO = ac.CD_UNIDADE_ATENDIMENTO
     WHERE iac.CD_PACIENTE IS NOT NULL
       AND NVL(iac.TP_SITUACAO, 'M') <> 'C'
       AND iac.CD_IT_AGENDA_PAI IS NULL
       AND iac.HR_AGENDA >= :data_referencia
       AND iac.HR_AGENDA < :data_referencia + 1
       AND NVL(iac.SN_ATENDIDO, 'N') <> 'S'
       AND NVL(iac.TP_PRESENCA_FALTA, 'N') <> 'P'
       AND (iac.TP_PRESENCA_FALTA = 'F' OR iac.TP_PRESENCA_FALTA IS NULL)
     ORDER BY classificacao, iac.HR_AGENDA, p.NM_PACIENTE
     FETCH FIRST :limite ROWS ONLY
    """
)


def resumir_faltosos(itens: list[dict]) -> dict:
    confirmadas = sum(
        item.get('classificacao') == 'FALTA_CONFIRMADA' for item in itens
    )
    possiveis = sum(
        item.get('classificacao') == 'POSSIVEL_FALTA' for item in itens
    )
    consultas = sum(item.get('modalidade') == 'consulta' for item in itens)
    exames = sum(item.get('modalidade') == 'exame' for item in itens)
    return {
        'total': len(itens),
        'faltas_confirmadas': confirmadas,
        'possiveis_faltas': possiveis,
        'consultas': consultas,
        'exames': exames,
    }


def _exigir_acesso(usuario: Usuario) -> None:
    if usuario.perfil not in {
        'ti',
        'administrador',
    } and not TELAS.intersection(usuario.telas_permitidas or []):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Usuário sem acesso à fila de faltosos.',
        )


@router.get('')
def listar_faltosos(  # noqa: PLR0913
    usuario: UsuarioAtual,
    session: Oracle,
    data_referencia: date | None = None,
    modalidade: Literal['consulta', 'exame'] | None = None,
    classificacao: Literal['FALTA_CONFIRMADA', 'POSSIVEL_FALTA'] | None = None,
    limite: int = Query(default=1000, ge=1, le=2000),
):
    _exigir_acesso(usuario)
    hoje = datetime.now(FUSO_BRASIL).date()
    ontem = hoje - timedelta(days=1)
    referencia = data_referencia or ontem
    if referencia > ontem:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='A fila aceita somente dias já encerrados.',
        )
    rows = (
        session
        .execute(
            CONSULTA_FALTOSOS,
            {'data_referencia': referencia, 'limite': limite},
        )
        .mappings()
        .all()
    )
    itens = [dict(row) for row in rows]
    if modalidade:
        itens = [item for item in itens if item['modalidade'] == modalidade]
    if classificacao:
        itens = [
            item for item in itens if item['classificacao'] == classificacao
        ]
    return {
        'data_referencia': referencia,
        'gerado_em': hoje,
        'resumo': resumir_faltosos(itens),
        'itens': itens,
    }
