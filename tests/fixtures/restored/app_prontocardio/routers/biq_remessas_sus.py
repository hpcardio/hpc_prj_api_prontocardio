from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from app_prontocardio.database import get_session_oracle
from app_prontocardio.models import Usuario
from app_prontocardio.security import valida_token_usuario_atual
from app_prontocardio.biq_remessas_sus import consultar_remessas, validar_filtros

router=APIRouter(prefix='/biq/indicadores-hospitalares',tags=['biq'])


@router.get('/remessas-sus')
def remessas_sus(
    usuario_atual: Annotated[Usuario,Depends(valida_token_usuario_atual)],
    competencia: str=Query(pattern=r'^\d{4}-\d{2}$'),
    remessa: int|None=Query(default=None,gt=0),
    situacao: str=Query(default='todos',max_length=10),
    grupo: str|None=Query(default=None,max_length=40),
    pagina: int=Query(default=1,ge=1),
    tamanho_pagina: int=Query(default=100,ge=1,le=500),
    session: Session=Depends(get_session_oracle),
):
    del usuario_atual
    try:validar_filtros(competencia,remessa,situacao,grupo,pagina,tamanho_pagina)
    except ValueError as exc:raise HTTPException(status_code=422,detail=str(exc)) from exc
    return consultar_remessas(session,competencia,remessa,situacao,grupo,pagina,tamanho_pagina)
