from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app_prontocardio.routers import operacional as op

G4FLEX = 'g4flex@hospitalprontocardio.com.br'
CONFIRMACOES = '/operacional/agendamentos/confirmacoes'
PERIODO = {'data_inicio': '2026-11-30', 'data_fim': '2026-11-30'}
AGENDA_FICTICIA = 900
PACIENTE_FICTICIO = 901


class SessaoConsultaVazia:
    def execute(self, statement, params):
        assert str(statement).lstrip().upper().startswith(('SELECT', 'WITH'))
        return self

    def mappings(self):
        return self

    def all(self):
        return []

    def one_or_none(self):
        return None

    def rollback(self):
        pass


def cliente_operacional(email=G4FLEX, perfil='integracao', telas=()):
    app = FastAPI()
    app.include_router(op.router)
    app.dependency_overrides[op.valida_token_usuario_atual] = lambda: (
        SimpleNamespace(
            email=email, perfil=perfil, telas_permitidas=telas, nome='Teste'
        )
    )
    app.dependency_overrides[op.get_session_oracle] = SessaoConsultaVazia
    app.dependency_overrides[op.get_session_postgres] = SessaoConsultaVazia
    return TestClient(app)


@pytest.mark.parametrize(
    ('email', 'perfil', 'telas', 'status'),
    [
        (G4FLEX, 'integracao', (), 200),
        ('outro@example.invalid', 'integracao', (), 403),
        (G4FLEX, 'usuario', (), 403),
        (
            'interno@example.invalid',
            'usuario',
            ('agenda_medica_responsavel',),
            200,
        ),
    ],
)
def test_acesso_a_listagem_de_confirmacoes(email, perfil, telas, status):
    with cliente_operacional(email, perfil, telas) as cliente:
        resposta = cliente.get(CONFIRMACOES, params=PERIODO)
    assert resposta.status_code == status
    if status == HTTPStatus.OK:
        assert resposta.json()['agendamentos'] == []


@pytest.mark.parametrize(
    'rota',
    [CONFIRMACOES + '/resumo', '/operacional/agendamentos/tratativas'],
)
def test_g4flex_sem_acesso_a_outras_consultas_operacionais(rota):
    with cliente_operacional() as cliente:
        resposta = cliente.get(rota, params=PERIODO)
    assert resposta.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize(
    ('email', 'perfil', 'status'),
    [
        (G4FLEX, 'integracao', HTTPStatus.NOT_FOUND),
        ('outro@example.invalid', 'integracao', HTTPStatus.FORBIDDEN),
        (G4FLEX, 'usuario', HTTPStatus.FORBIDDEN),
    ],
)
def test_acesso_ao_registro_de_confirmacao(email, perfil, status):
    with cliente_operacional(email, perfil) as cliente:
        resposta = cliente.put(
            '/operacional/agendamentos/1/confirmacao-contato',
            json={'status': 'confirmado', 'id_mensagem_externa': 'teste'},
        )
    assert resposta.status_code == status
    if status == HTTPStatus.NOT_FOUND:
        assert 'Agendamento não encontrado' in resposta.json()['detail']


@pytest.mark.parametrize(
    ('rota', 'payload'),
    [
        ('/operacional/agendamentos/tratativas/1', {'status': 'CONCLUIDA'}),
        (
            '/operacional/agendamentos/tratativas/1/responsavel',
            {'responsavel_id': 1, 'motivo': 'Teste isolado'},
        ),
    ],
)
def test_g4flex_nao_pode_alterar_tratativas(rota, payload):
    with cliente_operacional() as cliente:
        resposta = cliente.put(rota, json=payload)
    assert resposta.status_code == HTTPStatus.FORBIDDEN


class NenhumBanco:
    def __getattr__(self, name):
        raise AssertionError(f'Acesso inesperado: {name}')


class OracleSimulado:
    respostas = [
        {'cd_paciente': PACIENTE_FICTICIO, 'nm_paciente': 'PACIENTE FICTICIO'},
        None,
        None,
        902,
        'TESTE',
    ]

    def __init__(self):
        self.etapa = 0
        self.gravado = False
        self.commit_simulado = False

    def execute(self, statement, params=None):
        sql = str(statement).strip().upper()
        if self.etapa < len(self.respostas):
            assert sql.startswith('SELECT')
            self.resposta = self.respostas[self.etapa]
            self.etapa += 1
        else:
            assert not self.gravado
            assert sql.startswith('INSERT INTO DBAMV.REGISTRO_CONTATO')
            assert params['cd_it_agenda_central'] == AGENDA_FICTICIA
            assert params['cd_paciente'] == PACIENTE_FICTICIO
            assert params['ds_assunto'] == 'CONFIRMAÇÃO VIA WHATSAPP'
            assert '[ID_EXTERNO:teste-isolado]' in params['ds_contato']
            self.gravado = True
        return self

    def mappings(self):
        return self

    def one_or_none(self):
        return self.resposta

    def scalar_one(self):
        return self.resposta

    def commit(self):
        assert self.gravado
        self.commit_simulado = True


def test_g4flex_registra_confirmacao_somente_no_oracle_simulado():
    oracle = OracleSimulado()
    with cliente_operacional() as cliente:
        overrides = cliente.app.dependency_overrides
        overrides[op.get_session_oracle] = lambda: oracle
        overrides[op.get_session_postgres] = NenhumBanco
        resposta = cliente.put(
            f'/operacional/agendamentos/{AGENDA_FICTICIA}/confirmacao-contato',
            json={
                'status': 'confirmado',
                'id_mensagem_externa': 'teste-isolado',
            },
        )
    assert resposta.status_code == HTTPStatus.OK
    assert resposta.json()['criado'] is True
    assert resposta.json()['status_confirmacao'] == 'confirmado'
    assert oracle.commit_simulado
