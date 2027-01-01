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
    OrigemNfseAcompanhamento,
    OrigemRecebimentoMv,
    StatusAcompanhamentoParticular,
)

CONSULTAR_NFSES_NACIONAIS = requisicoes._consultar_nfses_nacionais


@pytest.fixture(autouse=True)
def _sem_nfse_nacional(monkeypatch):
    monkeypatch.setattr(
        requisicoes,
        '_consultar_nfses_nacionais',
        lambda _session, _cpfs: ([], None),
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


def _nota_nacional(chave, cpf, valor, data_hora):
    return SimpleNamespace(
        origem=OrigemNfseAcompanhamento.AMBIENTE_NACIONAL,
        row_hash=chave,
        chave_acesso=chave,
        numero_nfse='1234',
        codigo_verificacao_nfse=None,
        prestador_cnpj='00000000000191',
        prestador_razao_social='EMPRESA FICTICIA LTDA',
        tomador_cpf=cpf,
        tomador_cnpj=None,
        valor_servicos=Decimal(valor),
        valor_liquido_nfse=Decimal(valor),
        data_hora=data_hora,
    )


def _atendimento(codigo, cpf, valor, hora):
    return {
        'codigo_atendimento': codigo,
        'codigo_paciente': codigo,
        'codigo_convenio': 3,
        'nome_paciente': f'PACIENTE FICTICIO {codigo}',
        'nr_cpf': cpf,
        'convenio': 'PARTICULAR',
        'tipo_atendimento': 'Externo',
        'data_atendimento': datetime(2026, 12, 29, hora, 0),
        'data_alta': None,
        'valor_conta': Decimal(valor),
        'quantidade_lancamentos': 1,
    }


def test_nota_do_ambiente_nacional_tem_prioridade_e_iss_so_vale_antes(
    session,
    usuario_teste,
    monkeypatch,
):
    # ISS: uma nota antes do início da base nacional (vale) e outra
    # depois (ignorada: a mesma nota já está no Nacional).
    for row_hash, data_hora, cpf in (
        ('iss-antiga', datetime(2026, 11, 20, 10, 0), '22233344455'),
        ('iss-recente', datetime(2026, 12, 29, 11, 0), '33344455566'),
    ):
        session.execute(
            insert(NfseXml).values(
                row_hash=row_hash,
                data_hora=data_hora,
                numero_nfse='555',
                codigo_verificacao_nfse='ABC',
                prestador_cnpj='00000000000191',
                tomador_cpf=cpf,
                valor_servicos='90.00',
                valor_liquido_nfse='90.00',
                cancelamento_codigo=None,
            )
        )
    session.commit()
    chave = '2304400' + '9' * 41 + 'AB'
    monkeypatch.setattr(
        requisicoes,
        '_consultar_nfses_nacionais',
        lambda _session, _cpfs: (
            [
                _nota_nacional(
                    chave,
                    '11122233344',
                    '150.00',
                    datetime(2026, 12, 29, 12, 0),
                )
            ],
            datetime(2026, 12, 1, 0, 0),
        ),
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_recebimentos_mv',
        lambda _session, _codigos: {},
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimentos_particulares',
        lambda _session, _filtros: [
            _atendimento(701, '111.222.333-44', '150.00', 8),
            _atendimento(702, '222.333.444-55', '90.00', 9),
            _atendimento(703, '333.444.555-66', '90.00', 10),
        ],
    )

    response = requisicoes.acompanhar_atendimentos_particulares(
        usuario_teste,
        session,
        object(),
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 12, 29),
            data_fim=date(2026, 12, 29),
        ),
    )

    nacional, historico_iss, sem_nota = response.atendimentos
    assert nacional.status == (
        StatusAcompanhamentoParticular.EMITIDA_AMBIENTE_NACIONAL
    )
    assert nacional.nfse_origem == OrigemNfseAcompanhamento.AMBIENTE_NACIONAL
    assert nacional.chave_acesso_nfse == chave
    assert nacional.numero_nfse == '1234'
    assert nacional.nfse_externa_row_hash is None
    assert nacional.arquivo_disponivel is False
    assert historico_iss.status == (
        StatusAcompanhamentoParticular.EMITIDA_DIRETAMENTE_ISS
    )
    assert historico_iss.nfse_origem == OrigemNfseAcompanhamento.ISS_FORTALEZA
    assert historico_iss.nfse_externa_row_hash == 'iss-antiga'
    assert sem_nota.status == (
        StatusAcompanhamentoParticular.AGUARDANDO_RECEBIMENTO
    )
    assert response.resumo_diario[0].emitidas == 2


class _PostgresFalso:
    def __init__(self, existe, inicio, linhas):
        self.respostas = [existe, inicio]
        self.linhas = linhas
        self.consultas = []

    def execute(self, consulta, params=None):
        self.consultas.append((str(consulta), params))
        if params is not None:
            return _Resultado(self.linhas)
        return SimpleNamespace(scalar=lambda: self.respostas.pop(0))


def test_sem_tabela_nacional_segue_so_com_o_iss():
    postgres = _PostgresFalso(existe=False, inicio=None, linhas=[])

    assert CONSULTAR_NFSES_NACIONAIS(postgres, {'11122233344'}) == ([], None)
    assert len(postgres.consultas) == 1


def test_consulta_nacional_usa_so_notas_geradas_do_cpf():
    inicio = datetime(2026, 12, 1, 3, 0)
    postgres = _PostgresFalso(
        existe=True,
        inicio=inicio,
        linhas=[
            {
                'chave_acesso': 'C' * 50,
                'numero_nfse': '77',
                'prestador_cnpj': '00000000000191',
                'prestador_razao_social': 'EMPRESA FICTICIA LTDA',
                'tomador_cnpj': '11122233344',
                'valor_servicos': Decimal('150.00'),
                'valor_liquido_nfse': Decimal('150.00'),
                'data_hora': datetime(2026, 12, 29, 12, 0),
            }
        ],
    )

    notas, inicio_base = CONSULTAR_NFSES_NACIONAIS(postgres, {'11122233344'})

    assert inicio_base == inicio
    assert [(n.chave_acesso, n.tomador_cpf, n.origem) for n in notas] == [
        (
            'C' * 50,
            '11122233344',
            OrigemNfseAcompanhamento.AMBIENTE_NACIONAL,
        )
    ]
    sql, params = postgres.consultas[-1]
    assert "situacao_nfse = 'gerada'" in sql
    assert 'nfse_nacional_emitidas' in sql
    assert params == {'documentos': ['11122233344']}
