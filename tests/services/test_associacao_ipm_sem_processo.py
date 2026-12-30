# ruff: noqa: PLR2004
from datetime import date
from decimal import Decimal
from http import HTTPStatus

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import financeiro
from app_prontocardio.services import associacao_ipm_sem_processo as servico

# Dados fictícios.
LINHA_PROTOCOLO = {
    'nr': '7000001',
    'competencia_producao': '08/2026',
    'quantidade_glosas': 9,
    'quantidade_guias': 1,
    'valor_glosado': Decimal('9.43'),
    'realizacao_inicio': date(2026, 8, 18),
    'realizacao_fim': date(2026, 8, 20),
    'valor_protocolo': Decimal('1500.00'),
    'associacao_id': None,
    'associacao_processo': None,
    'associacao_remessa': None,
    'associacao_em': None,
    'associacao_usuario': None,
    'total': 2,
    'total_associados': 1,
    'total_valor_glosado': Decimal('79.66'),
}
LINHA_ASSOCIADA = {
    **LINHA_PROTOCOLO,
    'nr': '7000002',
    'quantidade_glosas': 21,
    'quantidade_guias': 14,
    'valor_glosado': Decimal('70.23'),
    'valor_protocolo': Decimal('640.25'),
    'associacao_id': 5,
    'associacao_processo': 'P100001/2026',
    'associacao_remessa': 101,
    'associacao_usuario': 'Usuária Teste',
}
REMESSAS = [
    {
        'nr': '7000001',
        'competencia_producao': '08/2026',
        'cd_remessa': 202,
        'guias_encontradas': 1,
        'competencia': '08/2026',
        'valor_total': Decimal('900.00'),
    },
    {
        'nr': '7000001',
        'competencia_producao': '08/2026',
        'cd_remessa': 201,
        'guias_encontradas': 1,
        'competencia': '08/2026',
        'valor_total': Decimal('1500.00'),
    },
    {
        'nr': '7000002',
        'competencia_producao': '08/2026',
        'cd_remessa': 101,
        'guias_encontradas': 11,
        'competencia': '08/2026',
        'valor_total': Decimal('640.25'),
    },
]


class Resultado:
    def __init__(self, linhas):
        self.linhas = linhas

    def mappings(self):
        return self

    def all(self):
        return list(self.linhas)

    def first(self):
        return self.linhas[0] if self.linhas else None

    def __iter__(self):
        return iter(self.linhas)


class SessaoConsulta:
    def __init__(self, *resultados):
        self.resultados = iter(resultados)
        self.chamadas = []

    def execute(self, query, params=None):
        self.chamadas.append((str(query), params))
        return Resultado(next(self.resultados))


class SessaoValidacao:
    def __init__(self, *escalares, remessa=None):
        self.escalares = iter(escalares)
        self.remessa = remessa

    def scalar(self, _query, _params=None):
        return next(self.escalares)

    def execute(self, _query, _params=None):
        return Resultado([self.remessa] if self.remessa else [])


def test_lista_protocolos_com_remessa_sugerida_e_associacao():
    sessao = SessaoConsulta(
        [LINHA_PROTOCOLO, LINHA_ASSOCIADA],
        REMESSAS,
        [{'cd_remessa': 101, 'processo': 'P100001/2026'}],
    )

    resposta = servico.consultar_protocolos_sem_processo(
        sessao, nr=' 7000 ', competencia=None, limit=10, offset=0
    )

    assert resposta['total'] == 2
    assert resposta['resumo'] == {
        'protocolos': 2,
        'associados': 1,
        'valor_glosado': Decimal('79.66'),
    }
    pendente, associado = resposta['protocolos']
    assert pendente['associacao'] is None
    # Mesma quantidade de guias: a remessa com o valor do protocolo vem antes.
    assert [r['cd_remessa'] for r in pendente['remessas_sugeridas']] == [
        201,
        202,
    ]
    assert pendente['remessas_sugeridas'][0]['valor_igual_protocolo']
    assert not pendente['remessas_sugeridas'][1]['valor_igual_protocolo']
    assert associado['associacao'] == {
        'id': 5,
        'numero_processo': 'P100001/2026',
        'cd_remessa': 101,
        'usuario_nome': 'Usuária Teste',
        'data_criacao': None,
    }
    assert associado['remessas_sugeridas'][0]['processos'] == ['P100001/2026']
    _, params = sessao.chamadas[0]
    assert params['nr'] == '%7000%'
    assert params['competencia'] is None
    _, params_remessas = sessao.chamadas[1]
    assert params_remessas == {'nrs': ['7000001', '7000002']}
    _, params_processos = sessao.chamadas[2]
    assert params_processos == {'remessas': [101, 201, 202]}


def test_lista_vazia_nao_consulta_remessas():
    sessao = SessaoConsulta([])

    resposta = servico.consultar_protocolos_sem_processo(
        sessao, nr=None, competencia='08/2026', limit=10, offset=0
    )

    assert resposta['protocolos'] == []
    assert resposta['total'] == 0
    assert len(sessao.chamadas) == 1


def test_remessa_com_mais_guias_vem_primeiro():
    sugestoes = servico.montar_remessas_sugeridas(
        [
            {**REMESSAS[0], 'guias_encontradas': 3},
            REMESSAS[1],
        ],
        {},
        {('7000001', '08/2026'): Decimal('1500.00')},
    )

    assert [r['cd_remessa'] for r in sugestoes['7000001', '08/2026']] == [
        202,
        201,
    ]


def test_validacao_ignora_protocolo_que_nao_esta_sem_processo():
    assert not servico.validar_origem_sem_processo(
        SessaoValidacao(False),
        processo='P100001/2026',
        competencia='08/2026',
        nr='7000001',
        cd_remessa=201,
    )


@pytest.mark.parametrize('processo', ['P999999/2026', '389864/2026'])
def test_validacao_recusa_processo_desconhecido(processo):
    with pytest.raises(HTTPException) as erro:
        servico.validar_origem_sem_processo(
            SessaoValidacao(True, False),
            processo=processo,
            competencia='08/2026',
            nr='7000001',
            cd_remessa=201,
        )

    assert erro.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert 'não encontrado entre os processos IPM' in erro.value.detail


def test_validacao_recusa_remessa_sem_guia_do_protocolo():
    with pytest.raises(HTTPException) as erro:
        servico.validar_origem_sem_processo(
            SessaoValidacao(True, True, False),
            processo='P100001/2026',
            competencia='08/2026',
            nr='7000001',
            cd_remessa=999,
        )

    assert erro.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert 'remessa 999 não tem nenhuma guia' in erro.value.detail


def test_associacao_manual_aceita_protocolo_sem_processo(monkeypatch):
    monkeypatch.setattr(financeiro, '_tabela_ipm_existe', lambda *_args: False)
    monkeypatch.setattr(
        financeiro, '_tabela_schema_existe', lambda *_args: False
    )
    sessao = SessaoValidacao(
        False,  # não está entre as pendências com processo
        True,  # está entre os protocolos sem processo
        True,  # o processo existe no SPU
        True,  # a remessa tem guia do protocolo
        None,  # a remessa não tem outra associação
        remessa={
            'cd_remessa': 201,
            'competencia': '08/2026',
            'nm_convenio': 'IPM',
            'valor_total': Decimal('1500.00'),
        },
    )

    chave = financeiro._validar_remessa_associacao_manual(
        sessao,
        numero_processo=' p100001/2026 ',
        competencia_producao='08/2026',
        nr='7000001',
        cd_remessa=201,
    )

    assert chave == ('P100001/2026', '08/2026', '7000001')


def test_associacao_manual_recusa_protocolo_desconhecido(monkeypatch):
    monkeypatch.setattr(financeiro, '_tabela_ipm_existe', lambda *_args: False)

    with pytest.raises(HTTPException) as erro:
        financeiro._validar_remessa_associacao_manual(
            SessaoValidacao(False, False),
            numero_processo='P100001/2026',
            competencia_producao='08/2026',
            nr='7000009',
            cd_remessa=201,
        )

    assert erro.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert erro.value.detail == (
        'O processo informado não está pendente de associação.'
    )


def test_rota_sem_tabelas_responde_lista_vazia(
    cliente, token_teste, monkeypatch
):
    monkeypatch.setattr(financeiro, '_tabela_ipm_existe', lambda *_args: False)

    resposta = cliente.get(
        '/app_glosas/financeiro/associacoes-remessas-ipm/sem-processo',
        headers={'Authorization': f'Bearer {token_teste}'},
    )

    assert resposta.status_code == HTTPStatus.OK
    assert resposta.json()['protocolos'] == []
    assert resposta.json()['resumo']['protocolos'] == 0
