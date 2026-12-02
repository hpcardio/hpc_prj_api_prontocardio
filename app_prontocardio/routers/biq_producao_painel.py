from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app_prontocardio.biq_producao_painel import consultar_producao
from app_prontocardio.database import get_session_oracle
from app_prontocardio.models import Usuario
from app_prontocardio.security import valida_token_usuario_atual

router = APIRouter(prefix='/biq/indicadores-hospitalares', tags=['biq'])


@router.get('/producao-painel')
def painel_producao(
    usuario_atual: Annotated[Usuario, Depends(valida_token_usuario_atual)],
    data_inicio: date,
    data_fim: date,
    grupo: Literal['INTERNACAO', 'AMBULATORIO'],
    cd_convenio: str | None = Query(default=None, max_length=2000, pattern=r'^\d+(,\d+)*$'),
    referencia: date | None = None,
    session: Session = Depends(get_session_oracle),
):
    del usuario_atual
    if data_fim < data_inicio or data_fim == date.max or (data_fim - data_inicio).days > 1827:
        raise HTTPException(status_code=422, detail='Periodo invalido ou superior a cinco anos.')
    return consultar_producao(session, data_inicio, data_fim, grupo, cd_convenio, referencia)
