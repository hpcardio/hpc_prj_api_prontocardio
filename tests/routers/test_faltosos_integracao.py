import re
import sqlite3
from datetime import datetime, timedelta
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app_prontocardio.app import app
from app_prontocardio.routers import faltosos, faltosos_integracao

ROTA = '/operacional/faltosos/integracao'
G4 = 'g4flex@hospitalprontocardio.com.br'


class SessaoFicticia:
    def execute(self, _, params):
        linhas = [
            dict(
                cd_it_agenda_central=101,
                cd_item_agendamento=201,
                modalidade='consulta',
                celular='+5585998765432',
                nm_paciente='Paciente fictício A',
                nm_prestador='Médica fictícia A',
                ds_item_agendamento='Consulta fictícia',
                nr_cpf='NÃO EXIBIR',
            ),
            dict(
                cd_it_agenda_central=102,
                cd_item_agendamento=202,
                modalidade='exame',
                celular='+5585987654321',
                nm_paciente='Paciente fictício B',
                nm_prestador=None,
                ds_item_agendamento='Exame fictício',
            ),
        ]
        self.rows = [
            row
            for row in linhas
            if row['cd_it_agenda_central'] > params['apos']
        ][: params['busca']]
        return self

    def mappings(self):
        return self

    def all(self):
        return self.rows


def _cliente(monkeypatch, *, email=G4, perfil='integracao'):
    monkeypatch.setitem(
        app.dependency_overrides,
        faltosos.valida_token_usuario_atual,
        lambda: SimpleNamespace(
            email=email,
            perfil=perfil,
            telas_permitidas=[],
        ),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        faltosos_integracao.get_oracle_faltosos,
        SessaoFicticia,
    )
    return TestClient(app)


def test_g4_recebe_apenas_campos_da_integracao_e_navega_paginas(monkeypatch):
    cliente = _cliente(monkeypatch)
    resposta = cliente.get(ROTA, params={'limite': 1})
    assert resposta.status_code == HTTPStatus.OK
    assert resposta.headers['cache-control'] == 'no-store'
    primeira = resposta.json()
    assert primeira['itens'] == [
        {
            'cd_it_agenda_central': 101,
            'cd_item_agendamento': 201,
            'modalidade': 'consulta',
            'celular': '+5585998765432',
            'nm_paciente': 'Paciente fictício A',
            'nm_prestador': 'Médica fictícia A',
            'ds_item_agendamento': 'Consulta fictícia',
        }
    ]
    segunda = cliente.get(
        ROTA,
        params={
            'limite': 1,
            'data_referencia': primeira['data_referencia'],
            'apos': primeira['proximo_apos'],
        },
    ).json()
    assert [item['modalidade'] for item in segunda['itens']] == ['exame']
    exame = segunda['itens'][0]
    assert exame['nm_paciente'] == 'Paciente fictício B'
    assert exame['nm_prestador'] is None
    assert exame['ds_item_agendamento'] == 'Exame fictício'
    assert segunda['proximo_apos'] is None


@pytest.mark.parametrize(
    ('email', 'perfil'),
    [
        ('outro@example.invalid', 'integracao'),
        (G4, 'administrador'),
    ],
)
def test_outras_credenciais_nao_consultam_faltosos(monkeypatch, email, perfil):
    cliente = _cliente(monkeypatch, email=email, perfil=perfil)
    resposta = cliente.get(ROTA)
    assert resposta.status_code == HTTPStatus.FORBIDDEN


def test_sem_token_nao_consulta_faltosos():
    assert TestClient(app).get(ROTA).status_code == HTTPStatus.UNAUTHORIZED


def test_rota_nao_aceita_outro_dia_ou_cursor_sem_data(monkeypatch):
    cliente = _cliente(monkeypatch)
    hoje = datetime.now(faltosos.FUSO_BRASIL).date()
    anteontem = hoje - timedelta(days=2)
    for params in (
        {'data_referencia': hoje},
        {'data_referencia': anteontem},
        {'apos': 100},
    ):
        assert cliente.get(ROTA, params=params).status_code == (
            HTTPStatus.UNPROCESSABLE_ENTITY
        )


def test_sql_exclui_desfechos_inaptos_e_distingue_exame_com_prestador():
    with sqlite3.connect(':memory:') as db:
        db.create_function(
            'NVL',
            2,
            lambda value, default: default if value is None else value,
        )
        db.create_function(
            'TO_CHAR', 1, lambda v: None if v is None else str(v)
        )
        db.create_function(
            'REGEXP_LIKE',
            2,
            lambda v, pattern: int(
                v is not None and bool(re.fullmatch(pattern, v))
            ),
        )
        db.executescript("""
            ATTACH DATABASE ':memory:' AS DBAMV;
            CREATE TABLE DBAMV.IT_AGENDA_CENTRAL (
              CD_IT_AGENDA_CENTRAL, CD_ITEM_AGENDAMENTO, CD_AGENDA_CENTRAL,
              CD_PACIENTE, HR_AGENDA, CD_IT_AGENDA_PAI, TP_PRESENCA_FALTA,
              SN_ATENDIDO, TP_SITUACAO, CD_ATENDIMENTO, CD_ATENDIMENTO_PAI);
            CREATE TABLE DBAMV.ATENDIME (
              CD_ATENDIMENTO, CD_PACIENTE, DT_ATENDIMENTO);
            CREATE TABLE DBAMV.AGENDA_CENTRAL (
              CD_AGENDA_CENTRAL, CD_PRESTADOR, SN_FALTA, SN_ATIVO);
            CREATE TABLE DBAMV.ITEM_AGENDAMENTO (
              CD_ITEM_AGENDAMENTO, TP_ITEM, DS_ITEM_AGENDAMENTO);
            CREATE TABLE DBAMV.PRESTADOR (CD_PRESTADOR, NM_PRESTADOR);
            CREATE TABLE DBAMV.PACIENTE (
              CD_PACIENTE, NR_DDI_CELULAR, NR_DDD_CELULAR, NR_CELULAR,
              SN_ATIVO, DT_INATIVO, NM_PACIENTE);
            INSERT INTO DBAMV.AGENDA_CENTRAL VALUES
              (1,7,'N','S'),(2,8,'S','S'),(3,9,'N','N'),(4,NULL,'N','S');
            INSERT INTO DBAMV.PRESTADOR VALUES (7,'Médica fictícia A');
            INSERT INTO DBAMV.ITEM_AGENDAMENTO VALUES
              (1,'A','Consulta fictícia'),
              (2,'I','Exame fictício'),
              (3,'L',NULL);
            INSERT INTO DBAMV.PACIENTE VALUES
              (1,55,85,998765432,'S',NULL,'Paciente fictício A'),
              (2,55,85,12345678,'S',NULL,'Paciente fictício B'),
              (3,55,85,998765432,'S',NULL,'Paciente fictício C'),
              (4,55,85,998765432,'S',NULL,'Paciente fictício D');
            INSERT INTO DBAMV.ATENDIME VALUES
              (201,4,'2026-12-08 12:00'),
              (202,1,'2026-12-10 09:00');
            INSERT INTO DBAMV.IT_AGENDA_CENTRAL VALUES
              (1,1,1,1,'2026-12-08 08:00',NULL,'F','N','M',NULL,NULL),
              (2,2,1,1,'2026-12-08 08:00',NULL,'F','N','M',NULL,NULL),
              (3,3,1,1,'2026-12-08 08:00',NULL,'F','N','M',NULL,NULL),
              (4,1,1,1,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (5,1,1,1,'2026-12-08 08:00',NULL,NULL,'S','M',NULL,NULL),
              (6,1,1,1,'2026-12-08 08:00',NULL,NULL,'N','C',NULL,NULL),
              (7,1,2,1,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (8,1,3,1,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (9,1,1,2,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (10,1,1,3,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (11,1,1,3,'2026-12-10 08:00',NULL,NULL,'N','M',NULL,NULL),
              (12,1,1,1,'2026-12-08 08:00',1,'F','N','M',NULL,NULL),
              (13,1,1,1,'2026-12-09 08:00',NULL,'F','N','M',NULL,NULL),
              (14,2,1,4,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (15,1,1,1,'2026-12-08 08:00',NULL,NULL,'N','M',202,NULL),
              (16,1,1,1,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,202),
              (17,1,1,1,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (18,1,1,1,'2026-12-08 08:00',17,NULL,'N','M',202,NULL),
              (19,1,1,1,'2026-12-08 08:00',NULL,'P','N','M',NULL,NULL),
              (20,2,1,1,'2026-12-08 08:00',NULL,NULL,'N','M',NULL,NULL),
              (21,1,4,1,'2026-12-08 08:00',NULL,'F','N','M',NULL,NULL);
        """)
        consulta = str(faltosos_integracao.CONSULTA).replace(
            'FETCH FIRST :busca ROWS ONLY', 'LIMIT :busca'
        )
        rows = db.execute(
            consulta,
            {
                'inicio': '2026-12-08',
                'fim': '2026-12-09',
                'agora': '2026-12-09 12:00',
                'apos': 0,
                'busca': 100,
            },
        ).fetchall()
        assert [row[:4] for row in rows] == [
            (1, 1, 'consulta', '+5585998765432'),
            (2, 2, 'exame', '+5585998765432'),
            (3, 3, 'exame', '+5585998765432'),
            (4, 1, 'consulta', '+5585998765432'),
            (20, 2, 'exame', '+5585998765432'),
            (21, 1, 'consulta', '+5585998765432'),
        ]
        assert rows[0][4:] == (
            'Paciente fictício A', 'Médica fictícia A', 'Consulta fictícia'
        )
        assert rows[1][4:] == ('Paciente fictício A', None, 'Exame fictício')
        assert rows[2][4:] == ('Paciente fictício A', None, None)
        assert rows[-1][4:] == (
            'Paciente fictício A', None, 'Consulta fictícia'
        )
