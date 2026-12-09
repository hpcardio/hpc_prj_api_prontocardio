"""Busca de paciente por celular e várias imagens por item da Qualidade.

As duas mudanças rodavam em produção fora do Git desde 09/12/2026 e foram
recuperadas como estavam. Dados fictícios.
"""

from datetime import datetime
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response

from app_prontocardio.routers import agendamentos
from app_prontocardio.routers import painel_leitos_soulmv as painel

OPERADOR = SimpleNamespace(id=1, perfil='admin')
LIMITE_CELULAR = 2


class FakeResult:
    def __init__(self, linhas):
        self.linhas = linhas

    def mappings(self):
        return self

    def all(self):
        return self.linhas

    def one(self):
        return self.linhas[0]


class FakeSession:
    def __init__(self, linhas):
        self.linhas = linhas
        self.chamadas = []

    def execute(self, consulta, params):
        self.chamadas.append((consulta, params))
        return FakeResult(self.linhas)


def _paciente(codigo):
    return {
        'cd_paciente': codigo,
        'nm_paciente': f'PACIENTE TESTE {codigo}',
        'nr_cpf': '00000000191',
        'dt_nascimento': datetime(1990, 1, 1),
    }


def _buscar(session, **filtros):
    resposta = Response()
    resultado = agendamentos.consultar_pacientes(
        usuario_atual=OPERADOR,
        response=resposta,
        limite=10,
        session=session,
        **filtros,
    )
    return resultado, resposta


@pytest.mark.parametrize(
    ('celular', 'esperado'),
    [
        ('(85) 99999-0000', ('85', '999990000')),
        ('+55 85 99999-0000', ('85', '999990000')),
        ('5585999990000', ('85', '999990000')),
    ],
)
def test_celular_brasileiro_com_ou_sem_ddi(celular, esperado):
    assert agendamentos._separar_celular_brasileiro(celular) == esperado


@pytest.mark.parametrize(
    'celular', ['8532990000', '+1 85 99999-0000', '85 99999-000a', '999990000']
)
def test_celular_invalido_e_recusado(celular):
    with pytest.raises(HTTPException) as erro:
        agendamentos._separar_celular_brasileiro(celular)
    assert erro.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_busca_por_celular_usa_ddd_e_numero_sem_cache():
    session = FakeSession([_paciente(1)])

    resultado, resposta = _buscar(session, celular='(85) 99999-0000')

    consulta, params = session.chamadas[0]
    assert consulta is agendamentos.CONSULTA_PACIENTES_CELULAR
    assert params == {
        'ddd': '85', 'numero': '999990000', 'limite': LIMITE_CELULAR,
    }
    assert resposta.headers['Cache-Control'] == 'no-store'
    assert resultado['total'] == 1
    assert 'nr_cpf' not in resultado['pacientes'][0]


def test_celular_de_mais_de_um_cadastro_pede_o_cpf():
    session = FakeSession([_paciente(1), _paciente(2)])

    with pytest.raises(HTTPException) as erro:
        _buscar(session, celular='85999990000')

    assert erro.value.status_code == HTTPStatus.CONFLICT
    assert erro.value.detail['codigo'] == 'CELULAR_COMPARTILHADO'


@pytest.mark.parametrize(
    'filtros', [{}, {'termo': 'TESTE', 'celular': '85999990000'}]
)
def test_exige_um_unico_filtro(filtros):
    with pytest.raises(HTTPException) as erro:
        _buscar(FakeSession([]), **filtros)
    assert erro.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_busca_por_termo_continua_igual():
    session = FakeSession([])

    _buscar(session, termo='12345678909')

    consulta, params = session.chamadas[0]
    assert consulta is agendamentos.CONSULTA_PACIENTES
    assert params['cpf'] == '12345678909'
    assert params['limite'] == 10  # noqa: PLR2004


# ------------------------------------------------------------ Qualidade

IMAGEM = {'data': 'data:image/jpeg;base64,AAAA', 'name': 'teste.jpg'}


class FakeQualitySession(FakeSession):
    def __init__(self):
        super().__init__([{'id': 7, 'created_at': datetime(2026, 12, 9)}])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def commit(self):
        pass


@pytest.fixture
def qualidade(monkeypatch):
    session = FakeQualitySession()
    monkeypatch.setattr(painel, '_ensure_quality_table', lambda: None)
    monkeypatch.setattr(painel, '_quality_table', lambda: 'qualidade_teste')
    monkeypatch.setattr(painel, 'Session', lambda _engine: session)
    return session


def _avaliacao(findings):
    respostas = ['Sim'] * len(painel.QUALITY_QUESTIONS)
    respostas[0] = 'Não'
    return painel.QualityAssessmentPayload(
        admission_id=1, patient_name='PACIENTE TESTE', unit_name='UTI',
        bed_code='L01', answers=respostas, findings=findings,
    )


def test_item_aceita_ate_cinco_imagens(qualidade):
    imagens = [IMAGEM] * painel.QUALITY_MAX_ATTACHMENTS_PER_FINDING

    resultado = painel.criar_avaliacao_qualidade(
        _avaliacao([{'index': 0, 'attachments': imagens}]), usuario=OPERADOR
    )

    assert len(resultado['findings'][0]['attachments']) == len(imagens)


def test_item_com_mais_de_cinco_imagens_e_recusado(qualidade):
    imagens = [IMAGEM] * (painel.QUALITY_MAX_ATTACHMENTS_PER_FINDING + 1)

    with pytest.raises(HTTPException, match='no máximo 5 imagens'):
        painel.criar_avaliacao_qualidade(
            _avaliacao([{'index': 0, 'attachments': imagens}]),
            usuario=OPERADOR,
        )
    assert qualidade.chamadas == []


def test_anexo_unico_antigo_vira_lista(qualidade):
    resultado = painel.criar_avaliacao_qualidade(
        _avaliacao([{'index': 0, 'attachment': IMAGEM}]), usuario=OPERADOR
    )

    assert resultado['findings'][0] == {'index': 0, 'attachments': [IMAGEM]}
