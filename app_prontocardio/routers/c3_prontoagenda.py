from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app_prontocardio.database import get_session_oracle
from app_prontocardio.models import Usuario
from app_prontocardio.security import valida_token_usuario_atual
from app_prontocardio.services.c3_prontoagenda import (
    C3Erro,
    conciliar_marcacoes_mv,
    consultar_pedidos,
    enviar_motivo,
)
from app_prontocardio.settings import Settings

router = APIRouter(prefix='/operacional/c3', tags=['operacional'])
UsuarioAtual = Annotated[Usuario, Depends(valida_token_usuario_atual)]
TELAS = {'agenda_medica_atendente', 'agenda_medica_admin'}


class MotivoTrocaInput(BaseModel):
    cd_it_agenda_central: int = Field(gt=0)
    motivo: str = Field(min_length=10, max_length=500)


def _exigir_acesso(usuario: Usuario) -> None:
    if usuario.perfil not in {'ti', 'administrador'} and not TELAS.intersection(
        usuario.telas_permitidas or []
    ):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Usuário sem acesso aos pedidos do C3.',
        )


@router.get('/pedidos')
def listar_pedidos(
    usuario: UsuarioAtual,
    atualizar: bool = False,
    session_oracle: Session = Depends(get_session_oracle),
):
    _exigir_acesso(usuario)
    try:
        resultado = consultar_pedidos(Settings(), forcar=atualizar)
        resultado['pedidos'] = conciliar_marcacoes_mv(
            session_oracle, resultado['pedidos']
        )
        return resultado
    except C3Erro as exc:
        raise HTTPException(exc.status_code, exc.mensagem) from exc


@router.post('/pedidos/{pedido_id}/motivo')
def registrar_motivo(
    pedido_id: int,
    entrada: MotivoTrocaInput,
    usuario: UsuarioAtual,
):
    _exigir_acesso(usuario)
    identificacao = usuario.nome_usuario or usuario.email.split('@', 1)[0]
    try:
        status_code, dados = enviar_motivo(
            Settings(),
            pedido_id=pedido_id,
            cd_it_agenda_central=entrada.cd_it_agenda_central,
            motivo=entrada.motivo,
            usuario=identificacao,
        )
    except C3Erro as exc:
        raise HTTPException(exc.status_code, exc.mensagem) from exc
    return {'status_code_c3': status_code, **dados}


@router.get('/pedidos/{pedido_id}/situacao-mv')
def consultar_situacao_mv(
    pedido_id: int,
    usuario: UsuarioAtual,
    session_oracle: Session = Depends(get_session_oracle),
):
    """Revalida no MV imediatamente antes de reservar, evitando corrida."""
    _exigir_acesso(usuario)
    try:
        pedidos = consultar_pedidos(Settings())['pedidos']
    except C3Erro as exc:
        raise HTTPException(exc.status_code, exc.mensagem) from exc
    pedido = next((item for item in pedidos if int(item.get('id') or 0) == pedido_id), None)
    if pedido is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, 'Pedido não está mais aberto no C3.')
    return conciliar_marcacoes_mv(session_oracle, [pedido])[0]
