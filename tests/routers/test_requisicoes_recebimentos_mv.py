# ruff: noqa: PLR2004
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import insert
from sqlalchemy.dialects import oracle

from app_prontocardio.models import NfseXml
from app_prontocardio.routers import requisicoes
from app_prontocardio.schema import (
    AcompanhamentoParticularFilter,
    OrigemRecebimentoMv,
    StatusAcompanhamentoParticular,
)


class _Resultado:
    def __init__(self, linhas):
        self._linhas = linhas

    def mappings(self):
        return self._linhas


class _OracleFalso:
    def __init__(self, tesouraria, adiantamento):
        self.tesouraria = tesouraria
        self.adiantamento = adiantamento
        self.chamadas = []

    def execute(self, consulta, params):
        adiantamento = 'contrato_adiantamento' in str(consulta)
        self.chamadas.append((
            'adiantamento' if adiantamento else 'tesouraria',
            params,
        ))
        linhas = self.adiantamento if adiantamento else self.tesouraria
        return _Resultado([
            linha
            for linha in linhas
            if linha['codigo_atendimento'] in params['codigos']
        ])


def test_recebimento_da_tesouraria_tem_prioridade_sobre_adiantamento():
    oracle_falso = _OracleFalso(
        tesouraria=[
            {
                'codigo_atendimento': 10,
                'recebido_em': datetime(2026, 7, 2, 10, 0),
                'valor_recebido': Decimal('150.00'),
            }
        ],
        adiantamento=[
            {
                'codigo_atendimento': 10,
                'recebido_em': datetime(2026, 7, 1, 8, 0),
                'valor_recebido': Decimal('90.00'),
            },
            {
                'codigo_atendimento': 20,
                'recebido_em': datetime(2026, 7, 1, 9, 0),
                'valor_recebido': None,
            },
        ],
    )

    recebimentos = requisicoes._consultar_recebimentos_mv(
        oracle_falso, {10, 20, 30}
    )

    assert recebimentos == {
        10: {
            'origem': OrigemRecebimentoMv.TESOURARIA,
            'data': datetime(2026, 7, 2, 10, 0),
            'valor': Decimal('150.00'),
        },
        20: {
            'origem': OrigemRecebimentoMv.ADIANTAMENTO,
            'data': datetime(2026, 7, 1, 9, 0),
            'valor': None,
        },
    }


def test_recebimentos_consultados_em_lotes_de_900():
    oracle_falso = _OracleFalso(tesouraria=[], adiantamento=[])

    requisicoes._consultar_recebimentos_mv(oracle_falso, set(range(1, 902)))

    tamanhos = [
        (origem, len(params['codigos']))
        for origem, params in oracle_falso.chamadas
    ]
    assert tamanhos == [
        ('adiantamento', 900),
        ('adiantamento', 1),
        ('tesouraria', 900),
        ('tesouraria', 1),
    ]


def test_sem_atendimentos_nao_consulta_o_mv():
    oracle_falso = _OracleFalso(tesouraria=[], adiantamento=[])

    assert requisicoes._consultar_recebimentos_mv(oracle_falso, set()) == {}
    assert oracle_falso.chamadas == []


def test_recebimento_considera_so_titulo_do_proprio_atendimento():
    sql = str(
        requisicoes.SQL_RECEBIMENTOS_TESOURARIA_MV.compile(
            dialect=oracle.dialect()
        )
    )

    assert 'c.cd_atendimento IN' in sql
    assert 'r.dt_estorno IS NULL' in sql
    assert 'i.dt_cancelamento IS NULL' in sql
    assert 'cd_remessa' not in sql


@pytest.mark.parametrize(
    ('status_solicitacao', 'nota', 'recebimento', 'esperado'),
    [
        (
            StatusAcompanhamentoParticular.EMITIDA,
            None,
            None,
            StatusAcompanhamentoParticular.EMITIDA,
        ),
        (
            StatusAcompanhamentoParticular.SEM_SOLICITACAO,
            object(),
            None,
            StatusAcompanhamentoParticular.EMITIDA_DIRETAMENTE_ISS,
        ),
        (
            StatusAcompanhamentoParticular.PENDENTE_VALIDACAO,
            None,
            {'origem': OrigemRecebimentoMv.TESOURARIA},
            StatusAcompanhamentoParticular.PENDENTE_EMISSAO,
        ),
        (
            StatusAcompanhamentoParticular.ERRO_EMISSAO,
            None,
            None,
            StatusAcompanhamentoParticular.AGUARDANDO_RECEBIMENTO,
        ),
    ],
)
def test_status_de_pendencia_de_emissao(
    status_solicitacao, nota, recebimento, esperado
):
    assert (
        requisicoes._status_pendencia_emissao(
            status_solicitacao, nota, recebimento
        )
        == esperado
    )


def test_filtro_pronto_checkup_consulta_nomes_do_mv():
    capturado = {}

    class OracleSession:
        @staticmethod
        def execute(query):
            capturado['query'] = query
            return SimpleNamespace(all=list)

    requisicoes._consultar_atendimentos_particulares(
        OracleSession(),
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 7, 1),
            data_fim=date(2026, 7, 31),
            convenio='PRONTO_CHECKUP',
        ),
    )

    compilada = capturado['query'].compile(dialect=oracle.dialect())
    convenios = [
        tuple(valor)
        for valor in compilada.params.values()
        if isinstance(valor, (list, tuple))
    ]
    assert convenios == [
        ('PRONTO CHECK UP', 'PRONTO CHECKUP', 'PRONTOCHECKUP')
    ]


def test_nota_localizada_pelo_valor_recebido_no_mv(
    session,
    usuario_teste,
    monkeypatch,
):
    session.execute(
        insert(NfseXml).values(
            row_hash='nfse-valor-recebido',
            data_hora=datetime(2026, 7, 29, 11, 0),
            numero_nfse='777',
            codigo_verificacao_nfse='ABC123',
            prestador_cnpj='00000000000191',
            prestador_razao_social='EMPRESA FICTICIA LTDA',
            tomador_cpf='11122233344',
            tomador_cnpj=None,
            tomador_razao_social='PACIENTE FICTICIO',
            valor_servicos='120.00',
            valor_liquido_nfse='120.00',
            cancelamento_codigo=None,
        )
    )
    session.commit()
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimentos_particulares',
        lambda _session, _filtros: [
            {
                'codigo_atendimento': 555,
                'codigo_paciente': 444,
                'codigo_convenio': 59,
                'nome_paciente': 'PACIENTE FICTICIO',
                'nr_cpf': '111.222.333-44',
                'convenio': 'PRONTO_CHECKUP',
                'tipo_atendimento': 'Externo',
                'data_atendimento': datetime(2026, 7, 29, 8, 0),
                'data_alta': None,
                'valor_conta': Decimal('150.00'),
                'quantidade_lancamentos': 1,
            },
            {
                'codigo_atendimento': 556,
                'codigo_paciente': 445,
                'codigo_convenio': 59,
                'nome_paciente': 'OUTRO PACIENTE FICTICIO',
                'nr_cpf': None,
                'convenio': 'PRONTO_CHECKUP',
                'tipo_atendimento': 'Externo',
                'data_atendimento': datetime(2026, 7, 29, 9, 0),
                'data_alta': None,
                'valor_conta': Decimal('80.00'),
                'quantidade_lancamentos': 1,
            },
        ],
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_recebimentos_mv',
        lambda _session, _codigos: {
            555: {
                'origem': OrigemRecebimentoMv.TESOURARIA,
                'data': datetime(2026, 7, 29, 8, 30),
                'valor': Decimal('120.00'),
            },
            556: {
                'origem': OrigemRecebimentoMv.ADIANTAMENTO,
                'data': datetime(2026, 7, 29, 9, 10),
                'valor': Decimal('80.00'),
            },
        },
    )

    response = requisicoes.acompanhar_atendimentos_particulares(
        usuario_teste,
        session,
        object(),
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 7, 29),
            data_fim=date(2026, 7, 29),
        ),
    )

    localizado, pendente = response.atendimentos
    assert localizado.status == (
        StatusAcompanhamentoParticular.EMITIDA_DIRETAMENTE_ISS
    )
    assert localizado.numero_nfse == '777'
    assert localizado.recebido_mv is True
    assert pendente.status == StatusAcompanhamentoParticular.PENDENTE_EMISSAO
    assert pendente.recebimento_origem == OrigemRecebimentoMv.ADIANTAMENTO
    assert response.resumo_diario[0].emitidas == 1
    assert response.resumo_diario[0].pendentes == 1
