from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app_prontocardio.routers.angio_tc import (
    FUSO_HOSPITAL,
    listar_atendimentos_concluidos,
)


def test_lista_atendimentos_do_dia_anterior_por_padrao():
    session = Mock()
    session.execute.return_value.mappings.return_value.all.return_value = [
        {'cd_atendimento': 42, 'cd_paciente': 8},
    ]
    hoje = datetime.now(FUSO_HOSPITAL).date()

    resultado = listar_atendimentos_concluidos(
        SimpleNamespace(perfil='ti'), session
    )

    assert resultado['data_referencia'] == hoje - timedelta(days=1)
    assert resultado['total'] == 1
    assert session.execute.call_args.args[1] == {
        'inicio': resultado['data_referencia'],
        'fim': hoje,
        'empresa': 1,
    }


@pytest.mark.parametrize('perfil, status', [('usuario', 403), ('ti', 422)])
def test_rejeita_usuario_sem_acesso_ou_data_nao_encerrada(perfil, status):
    session = Mock()
    with pytest.raises(HTTPException) as erro:
        listar_atendimentos_concluidos(
            SimpleNamespace(perfil=perfil),
            session,
            data_referencia=datetime.now(FUSO_HOSPITAL).date(),
        )
    assert erro.value.status_code == status
    session.execute.assert_not_called()
