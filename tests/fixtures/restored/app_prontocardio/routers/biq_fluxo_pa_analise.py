from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app_prontocardio.biq_fluxo_pa_analise import consultar_fluxo
from app_prontocardio.database import get_session_oracle
from app_prontocardio.models import Usuario
from app_prontocardio.security import valida_token_usuario_atual

router=APIRouter(prefix='/biq/indicadores-hospitalares',tags=['biq'])


@router.get('/fluxo-pa-analise')
def analise_fluxo_pa(
    usuario_atual: Annotated[Usuario,Depends(valida_token_usuario_atual)],
    data_inicio: date, data_fim: date,
    cd_convenio: str | None=Query(default=None,max_length=2000,pattern=r'^\d+(,\d+)*$'),
    risco: str | None=Query(default=None,min_length=1,max_length=200),
    angiotc: Literal['todos','sim','nao']='todos',
    dia_semana: int | None=Query(default=None,ge=1,le=7),
    pagina: int=Query(default=1,ge=1,le=1000000),
    tamanho_pagina: int=Query(default=50,ge=1,le=200),
    session: Session=Depends(get_session_oracle),
):
    del usuario_atual
    try:
        return consultar_fluxo(session,data_inicio,data_fim,cd_convenio,risco,angiotc,dia_semana,pagina,tamanho_pagina)
    except ValueError as exc:
        raise HTTPException(status_code=422,detail=str(exc)) from exc
