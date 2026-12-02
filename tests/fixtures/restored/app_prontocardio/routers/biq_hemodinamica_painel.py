from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app_prontocardio.biq_hemodinamica_painel import consultar_painel, validar_filtros
from app_prontocardio.database import get_session_oracle
from app_prontocardio.models import Usuario
from app_prontocardio.security import valida_token_usuario_atual

router = APIRouter(prefix='/biq/indicadores-hospitalares', tags=['biq'])


@router.get('/hemodinamica-painel')
def painel_hemodinamica(
    usuario_atual: Annotated[Usuario, Depends(valida_token_usuario_atual)],
    data_inicio: date,
    data_fim: date,
    cd_convenio: str | None = Query(default=None, max_length=2000, pattern=r'^\d+(,\d+)*$'),
    procedimento: str | None = Query(default=None, max_length=300),
    subplanos: str | None = Query(default=None, max_length=20),
    tipos: str | None = Query(default=None, max_length=60),
    session: Session = Depends(get_session_oracle),
):
    del usuario_atual
    if data_fim < data_inicio or data_fim == date.max or (data_fim - data_inicio).days > 1827:
        raise HTTPException(status_code=422, detail='Periodo invalido ou superior a cinco anos.')
    try:
        validar_filtros(subplanos, tipos)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return consultar_painel(session, data_inicio, data_fim, cd_convenio, procedimento, subplanos, tipos)
