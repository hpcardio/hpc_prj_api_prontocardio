"""Regressão das funcionalidades recuperadas do container padrão (03/12/2026).

O container padrão da API rodava código fora do Git: avaliações da Qualidade
no painel de leitos, perfil `qualidade` no painel médico, automação e
conciliação do rastreio de prescrições. Estes testes fixam esse contrato.
"""

from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from jwt import decode

from app_prontocardio import security
from app_prontocardio.agenda_medica_models import (
    AgendaMedicaRastreioPrescricao,
)
from app_prontocardio.routers import painel_leitos_soulmv as painel
from app_prontocardio.routers import rastreio_prescricoes as rastreio
from app_prontocardio.services import (
    rastreio_agendamento_automatico as automacao,
)
from app_prontocardio.settings import Settings

COLUNAS_AUTOMACAO = {
    'cd_convenio',
    'cd_con_pla',
    'grupo_automatico',
    'tentativas_automaticas',
    'ultima_tentativa_em',
    'erro_ultima_tentativa',
    'notificacao_status',
    'notificacao_mensagem',
    'data_encerramento_prescricao',
    'tipo_excecao',
    'conciliacao_status',
    'conciliacao_detalhe',
    'conciliado_em',
    'horario_agendado_original',
    'cd_agenda_central_original',
}


def test_agendamento_automatico_no_mv_fica_desligado_por_padrao():
    assert (
        Settings.model_fields[
            'RASTREIO_AGENDAMENTO_AUTOMATICO_HABILITADO'
        ].default
        is False
    )


def test_agendamento_real_exige_a_chave_e_nao_toca_nos_bancos(monkeypatch):
    monkeypatch.setattr(
        automacao.settings,
        'RASTREIO_AGENDAMENTO_AUTOMATICO_HABILITADO',
        False,
        raising=False,
    )
    with pytest.raises(RuntimeError, match='desativado'):
        automacao.processar_agendamentos_automaticos(
            oracle=None, postgres=None, simular=False
        )


def test_modelo_do_rastreio_tem_as_colunas_da_automacao():
    colunas = set(AgendaMedicaRastreioPrescricao.__table__.columns.keys())
    assert COLUNAS_AUTOMACAO <= colunas
    assert AgendaMedicaRastreioPrescricao.__table__.c[
        'cd_item_agendamento'
    ].nullable


def test_migration_versiona_o_ddl_aplicado_em_producao():
    raiz = Path(__file__).resolve().parent.parent
    sql = (
        raiz
        / 'migrations'
        / 'versions'
        / '20261203_084_rastreio_automacao_e_qualidade.py'
    ).read_text(encoding='utf-8')
    for coluna in COLUNAS_AUTOMACAO:
        assert f'ADD COLUMN IF NOT EXISTS {coluna} ' in sql
    assert 'ALTER COLUMN cd_item_agendamento DROP NOT NULL' in sql
    assert (
        'CREATE TABLE IF NOT EXISTS api_prontocardio.qualidade_avaliacoes'
        in sql
    )


def test_data_elegivel_e_resumo_do_rastreio():
    assert str(rastreio.data_elegivel(datetime(2026, 12, 1, 10))) == (
        '2026-12-13'
    )
    resumo = rastreio.resumir_contagens(
        {'AGUARDANDO_D12': 2, 'LIBERADA': 1, 'EXCECAO': 3, 'AGENDADA': 4}
    )
    assert resumo['rastreados'] == 10  # noqa: PLR2004
    assert resumo['em_processamento'] == 3  # noqa: PLR2004
    assert resumo['excecoes'] == 3  # noqa: PLR2004
    assert resumo['agendados'] == 4  # noqa: PLR2004


@pytest.mark.parametrize('perfil', ['qualidade', 'ti'])
def test_avaliacoes_da_qualidade_liberadas_para_qualidade_e_ti(perfil):
    usuario = SimpleNamespace(perfil=perfil)
    assert painel.valida_acesso_qualidade_externo(usuario) is usuario


def test_avaliacoes_da_qualidade_bloqueadas_para_leitura():
    with pytest.raises(HTTPException) as erro:
        painel.valida_acesso_qualidade_externo(SimpleNamespace(perfil='leitura'))
    assert erro.value.status_code == HTTPStatus.FORBIDDEN


def test_rotas_da_qualidade_registradas_no_painel():
    caminhos = {rota.path for rota in painel.router.routes}
    prefixo = painel.router.prefix
    for caminho in (
        '/qualidade/avaliacoes',
        '/qualidade/paciente/{admission_id}',
        '/qualidade/resumo',
    ):
        assert f'{prefixo}{caminho}' in caminhos or caminho in caminhos


def test_token_do_painel_medico_leva_o_perfil(monkeypatch):
    monkeypatch.setattr(
        security, '_versao_credencial', lambda _usuario: 'v1'
    )
    usuario = SimpleNamespace(
        email='qualidade@exemplo.com', perfil='qualidade'
    )

    token = security.criar_token_painel_medicos(usuario)
    claims = decode(
        token,
        security.settings.SECRET_KEY,
        algorithms=[security.settings.ALGORITHM],
        audience='painel_leitos_medicos',
    )

    assert claims['role'] == 'qualidade'
