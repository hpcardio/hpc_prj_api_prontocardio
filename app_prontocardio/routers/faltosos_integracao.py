from datetime import date, datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app_prontocardio.database import oracle_readonly_engine
from app_prontocardio.routers.faltosos import FUSO_BRASIL, UsuarioAtual

router = APIRouter(prefix='/operacional/faltosos', tags=['operacional'])
G4FLEX = 'g4flex@hospitalprontocardio.com.br'

CRITERIO_FALTA = """
(
    i.TP_PRESENCA_FALTA = 'F'
    OR (
        i.TP_PRESENCA_FALTA IS NULL
        AND i.CD_ATENDIMENTO IS NULL
        AND i.CD_ATENDIMENTO_PAI IS NULL
        AND NOT EXISTS (
            SELECT 1
              FROM DBAMV.IT_AGENDA_CENTRAL filho
              JOIN DBAMV.ATENDIME af
                ON af.CD_ATENDIMENTO = filho.CD_ATENDIMENTO
             WHERE filho.CD_IT_AGENDA_PAI = i.CD_IT_AGENDA_CENTRAL
               AND af.CD_PACIENTE = i.CD_PACIENTE
        )
        AND NOT EXISTS (
            SELECT 1
              FROM DBAMV.ATENDIME a
             WHERE a.CD_PACIENTE = i.CD_PACIENTE
               AND a.DT_ATENDIMENTO >= :inicio
               AND a.DT_ATENDIMENTO < :fim
        )
    )
)
"""

CONSULTA = text(f"""
WITH elegiveis AS (
    SELECT i.CD_IT_AGENDA_CENTRAL AS cd_it_agenda_central,
           i.CD_ITEM_AGENDAMENTO AS cd_item_agendamento,
           CASE WHEN ia.TP_ITEM = 'A' THEN 'consulta'
                ELSE 'exame' END AS modalidade,
           TRIM(p.NM_PACIENTE) AS nm_paciente,
           TRIM(pr.NM_PRESTADOR) AS nm_prestador,
           TRIM(ia.DS_ITEM_AGENDAMENTO) AS ds_item_agendamento,
           NVL(TRIM(TO_CHAR(p.NR_DDI_CELULAR)), '55') AS ddi,
           TRIM(TO_CHAR(p.NR_DDD_CELULAR)) AS ddd,
           TRIM(TO_CHAR(p.NR_CELULAR)) AS numero
      FROM DBAMV.IT_AGENDA_CENTRAL i
      JOIN DBAMV.AGENDA_CENTRAL ac
        ON ac.CD_AGENDA_CENTRAL = i.CD_AGENDA_CENTRAL
      JOIN DBAMV.ITEM_AGENDAMENTO ia
        ON ia.CD_ITEM_AGENDAMENTO = i.CD_ITEM_AGENDAMENTO
      JOIN DBAMV.PACIENTE p ON p.CD_PACIENTE = i.CD_PACIENTE
      LEFT JOIN DBAMV.PRESTADOR pr
        ON ia.TP_ITEM = 'A' AND pr.CD_PRESTADOR = ac.CD_PRESTADOR
     WHERE i.HR_AGENDA >= :inicio AND i.HR_AGENDA < :fim
       AND i.CD_IT_AGENDA_CENTRAL > :apos
       AND i.CD_IT_AGENDA_PAI IS NULL
       AND {CRITERIO_FALTA}
       AND NVL(i.SN_ATENDIDO, 'N') <> 'S'
       AND NVL(i.TP_SITUACAO, 'M') <> 'C'
       AND NVL(ac.SN_FALTA, 'N') <> 'S'
       AND NVL(ac.SN_ATIVO, 'S') <> 'N'
       AND NVL(p.SN_ATIVO, 'S') <> 'N'
       AND p.DT_INATIVO IS NULL
       AND ia.TP_ITEM IN ('A', 'I', 'L')
       AND NOT EXISTS (
           SELECT 1
             FROM DBAMV.IT_AGENDA_CENTRAL novo
             JOIN DBAMV.AGENDA_CENTRAL nova
               ON nova.CD_AGENDA_CENTRAL = novo.CD_AGENDA_CENTRAL
            WHERE novo.CD_PACIENTE = i.CD_PACIENTE
              AND novo.CD_ITEM_AGENDAMENTO = i.CD_ITEM_AGENDAMENTO
              AND novo.HR_AGENDA >= :agora
              AND NVL(novo.TP_SITUACAO, 'M') <> 'C'
              AND NVL(novo.TP_PRESENCA_FALTA, 'N') <> 'F'
              AND NVL(novo.SN_ATENDIDO, 'N') <> 'S'
              AND NVL(nova.SN_ATIVO, 'S') <> 'N'
              AND NVL(nova.SN_FALTA, 'N') <> 'S'
       )
)
SELECT cd_it_agenda_central, cd_item_agendamento, modalidade,
       '+55' || ddd || numero AS celular,
       nm_paciente, nm_prestador, ds_item_agendamento
  FROM elegiveis
 WHERE ddi = '55'
   AND REGEXP_LIKE(ddd, '^[1-9][1-9]$')
   AND REGEXP_LIKE(numero, '^9[0-9]{{8}}$')
 ORDER BY cd_it_agenda_central
 FETCH FIRST :busca ROWS ONLY
""")


class FaltaConfirmada(BaseModel):
    cd_it_agenda_central: int
    cd_item_agendamento: int
    modalidade: Literal['consulta', 'exame']
    celular: str
    nm_paciente: str | None = None
    nm_prestador: str | None = None
    ds_item_agendamento: str | None = None


class PaginaFaltasConfirmadas(BaseModel):
    data_referencia: date
    itens: list[FaltaConfirmada]
    proximo_apos: int | None


def get_oracle_faltosos():
    with Session(oracle_readonly_engine) as session:
        yield session


OracleFaltosos = Annotated[Session, Depends(get_oracle_faltosos)]


@router.get('/integracao', response_model=PaginaFaltasConfirmadas)
def listar_faltas_confirmadas(  # noqa: PLR0913
    usuario: UsuarioAtual,
    session: OracleFaltosos,
    response: Response,
    data_referencia: date | None = None,
    apos: int | None = Query(default=None, gt=0),
    limite: int = Query(default=100, ge=1, le=200),
):
    """Fila de ontem para G4Flex; a G4 aplica os bloqueios de contato."""
    if usuario.perfil != 'integracao' or usuario.email != G4FLEX:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Usuário sem acesso à integração de faltas confirmadas.',
        )
    agora = datetime.now(FUSO_BRASIL)
    hoje = agora.date()
    ontem = hoje - timedelta(days=1)
    if (data_referencia is not None and data_referencia != ontem) or (
        apos is not None and data_referencia is None
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail='Use a data de ontem e repita-a nas páginas seguintes.',
        )
    response.headers['Cache-Control'] = 'no-store'
    rows = (
        session
        .execute(
            CONSULTA,
            {
                'inicio': ontem,
                'fim': hoje,
                'agora': agora.replace(tzinfo=None),
                'apos': apos or 0,
                'busca': limite + 1,
            },
        )
        .mappings()
        .all()
    )
    itens = [
        FaltaConfirmada.model_validate(dict(row)) for row in rows[:limite]
    ]
    return PaginaFaltasConfirmadas(
        data_referencia=ontem,
        itens=itens,
        proximo_apos=itens[-1].cd_it_agenda_central
        if len(rows) > limite
        else None,
    )
