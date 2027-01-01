import hashlib
from datetime import date, datetime
from decimal import Decimal
from http import HTTPStatus
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, insert, select
from sqlalchemy.dialects import oracle

from app_prontocardio.app import app
from app_prontocardio.models import (
    EmissaoNfse,
    EmissaoNfseArquivo,
    EmpresaEmissora,
    EmpresaEmissoraEvento,
    LoteEmissaoNfse,
    NfseXml,
    SolicitacaoNota,
    SolicitacaoNotaEvento,
    SolicitacaoNotaWorkflow,
    StatusEmissaoNfse,
    StatusWorkflowSolicitacao,
)
from app_prontocardio.routers import requisicoes
from app_prontocardio.schema import (
    AcompanhamentoParticularFilter,
    AtendimentoSolicitacaoNotaPublic,
    EmissaoNfseCreate,
    EmpresaEmissoraCreate,
    EmpresaEmissoraStatusUpdate,
    EmpresaEmissoraUpdate,
    ProcedimentoAtendimentoPublic,
    SolicitacaoNotaCreate,
    SolicitacaoNotaEmissaoFilter,
    SolicitacaoNotaEmpresaEmissoraInput,
    SolicitacaoNotaFilter,
    SolicitacaoNotaUpdate,
    SolicitacaoNotaWorkflowFilter,
    StatusAcompanhamentoParticular,
    ValidacaoSolicitacaoNotaInput,
)
from app_prontocardio.services.airflow_nfse import (
    AirflowDagRun,
    AirflowNfseIndisponivelError,
    AirflowNfseTriggerError,
)
from scripts import corrigir_convenios_solicitacoes_nfse

CODIGO_ATENDIMENTO = 123456
CODIGO_CONVENIO = 20
CODIGO_CONVENIO_PARTICULAR = 3
TOTAL_SOLICITACOES = 3
TOTAL_SOLICITACOES_RECUSAS = 2
QUANTIDADE_LOTE = 2
EMPRESA_CNPJ = '05613278000158'
EMPRESA_RAZAO_SOCIAL = 'PRONTOCARDIO PRONTOATENDIMENTO CARDIOLOGICO LTDA'
ATENDIMENTO_SEM_SOLICITACAO = 999999
TOTAL_ATENDIMENTOS_ACOMPANHAMENTO = 2
RECEBIMENTO_TESOURARIA = {
    'origem': 'TESOURARIA',
    'data': datetime(2026, 7, 29, 9, 40),
    'valor': Decimal('120.00'),
}


@pytest.fixture(autouse=True)
def _sem_recebimentos_mv(monkeypatch):
    monkeypatch.setattr(
        requisicoes,
        '_consultar_recebimentos_mv',
        lambda _session, _codigos: {},
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_nfses_nacionais',
        lambda _session, _cpfs: ([], None),
    )


def dados_atendimento():
    return AtendimentoSolicitacaoNotaPublic(
        codigo_atendimento=CODIGO_ATENDIMENTO,
        codigo_paciente=789,
        codigo_convenio=CODIGO_CONVENIO,
        nm_paciente='MARIA DA SILVA',
        convenio='CONVÊNIO TESTE',
        nr_cpf='12345678901',
        nr_cep='60000000',
        ds_endereco='RUA TESTE',
        nr_endereco='100',
        nm_bairro='CENTRO',
        ds_complemento='APTO 10',
        email='maria@example.com',
        nr_fone='85999999999',
        tipo_atendimento='Ambulatório',
        procedimentos_atendimento=[
            {
                'codigo': '40304361',
                'descricao': 'ECOCARDIOGRAMA TRANSTORÁCICO',
                'grupo': 'EXAMES CARDIOLÓGICOS',
                'codigo_convenio': CODIGO_CONVENIO_PARTICULAR,
                'convenio': 'PARTICULAR',
                'convenio_elegivel_nfse': True,
                'quantidade': Decimal('1'),
                'valor_total': Decimal('385.50'),
                'realizado_em': datetime(2026, 7, 23, 10, 30),
                'prestador': 'DR. TESTE',
            }
        ],
        valor_total_procedimentos=Decimal('385.50'),
        valor_total_procedimentos_elegiveis_nfse=Decimal('385.50'),
    )


def test_consulta_acompanhamento_inclui_os_tres_convenios():
    capturado = {}

    class ResultadoVazio:
        @staticmethod
        def all():
            return []

    class OracleSession:
        @staticmethod
        def execute(query):
            capturado['query'] = query
            return ResultadoVazio()

    requisicoes._consultar_atendimentos_particulares(
        OracleSession(),
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 7, 1),
            data_fim=date(2026, 7, 31),
        ),
    )

    compilada = capturado['query'].compile(dialect=oracle.dialect())
    convenios = [
        tuple(valor)
        for valor in compilada.params.values()
        if isinstance(valor, (list, tuple))
        and 'PARTICULAR' in valor
    ]

    assert ' IN (__[POSTCOMPILE_' in str(compilada)
    assert convenios == [
        (
            'PARTICULAR',
            'PRONTOCARDIO REDE',
            'PRONTOREDE',
            'PRONTO CHECK UP',
            'PRONTO CHECKUP',
            'PRONTOCHECKUP',
        )
    ]


def test_consulta_acompanhamento_filtra_convenio_selecionado():
    capturado = {}

    class ResultadoVazio:
        @staticmethod
        def all():
            return []

    class OracleSession:
        @staticmethod
        def execute(query):
            capturado['query'] = query
            return ResultadoVazio()

    requisicoes._consultar_atendimentos_particulares(
        OracleSession(),
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 7, 1),
            data_fim=date(2026, 7, 31),
            convenio='PRONTOREDE',
        ),
    )

    compilada = capturado['query'].compile(dialect=oracle.dialect())
    convenios = [
        tuple(valor)
        for valor in compilada.params.values()
        if isinstance(valor, (list, tuple))
    ]

    assert convenios == [('PRONTOCARDIO REDE', 'PRONTOREDE')]


def test_consulta_acompanhamento_normaliza_nome_prontorede():
    class ResultadoProntorede:
        @staticmethod
        def all():
            return [
                SimpleNamespace(
                    _mapping={
                        'codigo_atendimento': CODIGO_ATENDIMENTO,
                        'convenio': 'PRONTOCARDIO REDE',
                    }
                )
            ]

    class OracleSession:
        @staticmethod
        def execute(_query):
            return ResultadoProntorede()

    atendimentos = requisicoes._consultar_atendimentos_particulares(
        OracleSession(),
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 7, 1),
            data_fim=date(2026, 7, 31),
            convenio='PRONTOREDE',
        ),
    )

    assert atendimentos[0]['convenio'] == 'PRONTOREDE'


def test_consulta_atendimento_combina_conta_e_paciente():
    class ResultadoAtendimento:
        @staticmethod
        def first():
            return SimpleNamespace(
                cd_paciente=789,
                nm_paciente='MARIA DA SILVA',
                cd_convenio=CODIGO_CONVENIO,
                nm_convenio='CONVÊNIO TESTE',
                tp_atendimento='Ambulatório',
            )

    class ResultadoProcedimentos:
        @staticmethod
        def all():
            return [
                SimpleNamespace(
                    cd_atendimento=CODIGO_ATENDIMENTO,
                    cd_pro_fat='40304361',
                    descricao='ECOCARDIOGRAMA TRANSTORÁCICO',
                    ds_gru_fat='EXAMES CARDIOLÓGICOS',
                    cd_convenio=CODIGO_CONVENIO_PARTICULAR,
                    nm_convenio='PARTICULAR',
                    qt_lancamento=Decimal('1'),
                    vl_total_conta=Decimal('385.50'),
                    dt_lancamento=datetime(2026, 7, 23, 10, 30),
                    nm_prestador='DR. TESTE',
                )
            ]

    class OracleSession:
        consultas = 0

        @classmethod
        def execute(cls, _query):
            cls.consultas += 1
            if cls.consultas == 1:
                return ResultadoAtendimento()
            return ResultadoProcedimentos()

        @staticmethod
        def scalar(_query):
            return SimpleNamespace(
                paciente='MARIA DA SILVA',
                cpf='12345678901',
                cep='60000000',
                rua='RUA TESTE',
                numero_casa=100,
                bairro='CENTRO',
                complemento='APTO 10',
                email='maria@example.com',
                ddd='85',
                contato='999999999',
            )

    response = requisicoes._consultar_atendimento(
        CODIGO_ATENDIMENTO,
        OracleSession(),
    )

    assert response == dados_atendimento()
    assert response.valor_total_procedimentos == Decimal('385.50')
    assert (
        response.valor_total_procedimentos_elegiveis_nfse
        == Decimal('385.50')
    )
    assert response.procedimentos_atendimento[0].convenio == 'PARTICULAR'
    assert (
        response.procedimentos_atendimento[0].codigo_convenio
        == CODIGO_CONVENIO_PARTICULAR
    )
    assert (
        response.procedimentos_atendimento[0].convenio_elegivel_nfse
        is True
    )


@pytest.mark.parametrize(
    ('convenio', 'elegivel'),
    [
        ('PARTICULAR', True),
        ('PRONTOREDE', True),
        ('PRONTOCARDIO REDE', True),
        ('ISSEC', False),
        (None, False),
    ],
)
def test_identifica_convenios_elegiveis_para_nfse(convenio, elegivel):
    assert requisicoes._convenio_elegivel_nfse(convenio) is elegivel


def test_total_nfse_considera_somente_convenios_elegiveis():
    procedimentos = [
        ProcedimentoAtendimentoPublic(
            descricao='PARTICULAR',
            convenio='PARTICULAR',
            convenio_elegivel_nfse=True,
            valor_total=Decimal('161.84'),
        ),
        ProcedimentoAtendimentoPublic(
            descricao='PRONTOREDE',
            convenio='PRONTOREDE',
            convenio_elegivel_nfse=True,
            valor_total=Decimal('30.00'),
        ),
        ProcedimentoAtendimentoPublic(
            descricao='ISSEC',
            convenio='ISSEC',
            convenio_elegivel_nfse=False,
            valor_total=Decimal('89.64'),
        ),
    ]

    assert requisicoes._somar_valores_procedimentos(
        procedimentos
    ) == Decimal('281.48')
    assert requisicoes._somar_valores_procedimentos_elegiveis_nfse(
        procedimentos
    ) == Decimal('191.84')


def test_convenio_da_solicitacao_considera_procedimentos_elegiveis():
    atendimento = dados_atendimento()

    codigo_convenio, convenio = (
        requisicoes._dados_convenio_procedimentos_elegiveis_nfse(
            atendimento.procedimentos_atendimento,
            atendimento.codigo_convenio,
            atendimento.convenio,
        )
    )

    assert codigo_convenio == CODIGO_CONVENIO_PARTICULAR
    assert convenio == 'PARTICULAR'


def test_correcao_existente_exige_procedimento_e_valor_elegiveis():
    atendimento = dados_atendimento()
    solicitacao = SimpleNamespace(
        procedimento='ECOCARDIOGRAMA TRANSTORÁCICO',
        valor_nota=Decimal('385.50'),
    )

    corresponde = (
        corrigir_convenios_solicitacoes_nfse
        ._corresponde_aos_itens_elegiveis(
            solicitacao,
            atendimento.procedimentos_atendimento,
        )
    )
    assert corresponde

    solicitacao.valor_nota = Decimal('385.49')
    corresponde = (
        corrigir_convenios_solicitacoes_nfse
        ._corresponde_aos_itens_elegiveis(
            solicitacao,
            atendimento.procedimentos_atendimento,
        )
    )
    assert not corresponde


@pytest.mark.parametrize(
    ('ddd', 'telefone', 'esperado'),
    [
        ('85', '981386322', '85981386322'),
        ('085', '981386322', '85981386322'),
        ('85', '(85) 9813-86322', '85981386322'),
        ('85', '3333-3333', '8533333333'),
        (None, '981386322', '981386322'),
        ('85', None, None),
    ],
)
def test_telefone_com_ddd(ddd, telefone, esperado):
    assert requisicoes._telefone_com_ddd(ddd, telefone) == esperado


def test_consulta_atendimento_inexistente_retorna_404():
    class ResultadoAtendimento:
        @staticmethod
        def first():
            return None

    class OracleSession:
        @staticmethod
        def execute(_query):
            return ResultadoAtendimento()

    with pytest.raises(HTTPException) as exc_info:
        requisicoes._consultar_atendimento(999999, OracleSession())

    assert exc_info.value.status_code == HTTPStatus.NOT_FOUND
    assert exc_info.value.detail == 'Código de atendimento não encontrado.'


def test_local_da_solicitacao_deve_ser_opcao_permitida():
    with pytest.raises(ValidationError):
        SolicitacaoNotaCreate(
            codigo_atendimento=CODIGO_ATENDIMENTO,
            local='Outro local',
            procedimento='Consulta',
            valor_nota=Decimal('60.75'),
        )


def test_valor_da_nota_deve_ser_informado_no_cadastro():
    with pytest.raises(ValidationError):
        SolicitacaoNotaCreate(
            codigo_atendimento=CODIGO_ATENDIMENTO,
            local='Clinica 1',
            procedimento='Consulta',
        )


def test_cadastro_busca_novamente_oracle_e_grava_snapshot(
    session,
    usuario_teste,
    monkeypatch,
):
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimento',
        lambda _codigo, _session: dados_atendimento(),
    )

    response = requisicoes.cadastrar_solicitacao_nota(
        SolicitacaoNotaCreate(
            codigo_atendimento=123456,
            local='Clinica 2',
            procedimento='  Exame cardiológico  ',
            valor_nota=Decimal('60.75'),
        ),
        usuario_teste,
        session,
        object(),
    )

    registro = session.get(SolicitacaoNota, response.id)
    assert registro is not None
    assert registro.codigo_atendimento == CODIGO_ATENDIMENTO
    assert registro.nm_paciente == 'MARIA DA SILVA'
    assert registro.codigo_convenio == CODIGO_CONVENIO_PARTICULAR
    assert registro.convenio == 'PARTICULAR'
    assert registro.nr_fone == '85999999999'
    assert registro.valor_nota == Decimal('60.75')
    assert registro.local == 'Clinica 2'
    assert registro.procedimento == 'Exame cardiológico'
    assert registro.tipo_atendimento == 'Ambulatório'
    assert registro.usuario_id == usuario_teste.id
    assert response.cadastrado_por == usuario_teste.nome
    workflow = session.scalar(
        select(SolicitacaoNotaWorkflow).where(
            SolicitacaoNotaWorkflow.solicitacao_nota_id == registro.id
        )
    )
    assert workflow.status == StatusWorkflowSolicitacao.PENDENTE_VALIDACAO
    evento = session.scalar(select(SolicitacaoNotaEvento))
    assert evento.usuario_id == usuario_teste.id
    assert evento.tipo_acao == 'CRIACAO'
    assert '60.75' in evento.observacao


def test_lista_solicitacoes_com_paginacao(
    session,
    usuario_teste,
    monkeypatch,
):
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimento',
        lambda _codigo, _session: dados_atendimento(),
    )
    ids = []
    for procedimento in ('Consulta', 'Exame', 'Retorno'):
        registro = requisicoes.cadastrar_solicitacao_nota(
            SolicitacaoNotaCreate(
                codigo_atendimento=CODIGO_ATENDIMENTO,
                local='Clinica 1',
                procedimento=procedimento,
                valor_nota=Decimal('60.75'),
            ),
            usuario_teste,
            session,
            object(),
        )
        ids.append(registro.id)

    response = requisicoes.listar_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaFilter(limit=1, offset=1),
    )

    assert response.total == TOTAL_SOLICITACOES
    assert response.limit == 1
    assert response.offset == 1
    assert len(response.solicitacoes) == 1
    assert response.solicitacoes[0].id == ids[-2]
    assert response.solicitacoes[0].valor_nota == Decimal('60.75')
    assert response.solicitacoes[0].cadastrado_por == usuario_teste.nome
    assert response.solicitacoes[0].status == (
        StatusWorkflowSolicitacao.PENDENTE_VALIDACAO
    )
    assert len(response.resumo_status) == 1
    assert response.resumo_status[0].status == 'PENDENTE_VALIDACAO'
    assert response.resumo_status[0].quantidade == TOTAL_SOLICITACOES
    assert response.resumo_status[0].valor_total == Decimal('182.25')


def _criar_solicitacao(
    session,
    usuario_teste,
    monkeypatch,
    procedimento='Consulta',
):
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimento',
        lambda _codigo, _session: dados_atendimento(),
    )
    solicitacao = requisicoes.cadastrar_solicitacao_nota(
        SolicitacaoNotaCreate(
            codigo_atendimento=CODIGO_ATENDIMENTO,
            local='Clinica 1',
            procedimento=procedimento,
            valor_nota=Decimal('60.75'),
        ),
        usuario_teste,
        session,
        object(),
    )
    registro = session.get(SolicitacaoNota, solicitacao.id)
    registro.cnpj_emissor = EMPRESA_CNPJ
    registro.razao_social_emissor = EMPRESA_RAZAO_SOCIAL
    session.commit()
    return solicitacao


def test_acompanhamento_particular_cruza_atendimentos_com_solicitacoes(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    data_referencia = date(2026, 7, 29)
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimentos_particulares',
        lambda _session, _filtros: [
            {
                'codigo_atendimento': CODIGO_ATENDIMENTO,
                'codigo_paciente': 789,
                'codigo_convenio': 3,
                'nome_paciente': 'MARIA DA SILVA',
                'convenio': 'PARTICULAR',
                'tipo_atendimento': 'Ambulatório',
                'data_atendimento': datetime(
                    2026,
                    7,
                    29,
                    8,
                    30,
                    tzinfo=ZoneInfo('America/Sao_Paulo'),
                ),
                'data_alta': None,
                'valor_conta': Decimal('385.50'),
                'quantidade_lancamentos': 2,
            },
            {
                'codigo_atendimento': ATENDIMENTO_SEM_SOLICITACAO,
                'codigo_paciente': 456,
                'codigo_convenio': 3,
                'nome_paciente': 'JOÃO SEM SOLICITAÇÃO',
                'convenio': 'PARTICULAR',
                'tipo_atendimento': 'Externo',
                'data_atendimento': datetime(2026, 7, 29, 9, 15),
                'data_alta': None,
                'valor_conta': Decimal('120.00'),
                'quantidade_lancamentos': 1,
            },
        ],
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_recebimentos_mv',
        lambda _session, _codigos: {
            ATENDIMENTO_SEM_SOLICITACAO: RECEBIMENTO_TESOURARIA,
        },
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_procedimentos_atendimentos',
        lambda codigos, _session: (
            {codigo: [] for codigo in codigos},
            True,
        ),
    )

    response = requisicoes.acompanhar_atendimentos_particulares(
        usuario_teste,
        session,
        object(),
        AcompanhamentoParticularFilter(
            data_inicio=data_referencia,
            data_fim=data_referencia,
        ),
    )

    assert response.data_inicio == data_referencia
    assert response.data_fim == data_referencia
    assert response.total_periodo == TOTAL_ATENDIMENTOS_ACOMPANHAMENTO
    assert response.total == TOTAL_ATENDIMENTOS_ACOMPANHAMENTO
    assert response.valor_total_periodo == Decimal('505.50')
    assert len(response.resumo_diario) == 1
    assert response.resumo_diario[0].data == data_referencia
    assert (
        response.resumo_diario[0].total
        == TOTAL_ATENDIMENTOS_ACOMPANHAMENTO
    )
    assert response.resumo_diario[0].emitidas == 0
    assert response.resumo_diario[0].pendentes == 1
    assert response.resumo_diario[0].valor_total == Decimal('505.50')
    assert [
        paciente.inicial for paciente in response.resumo_diario[0].pacientes
    ] == ['M', 'J']
    assert response.resumo_diario[0].pacientes_restantes == 0
    assert response.atendimentos[0].solicitacao_id == solicitacao.id
    assert response.atendimentos[0].solicitacao is not None
    assert response.atendimentos[0].solicitacao.id == solicitacao.id
    assert response.atendimentos[0].status == (
        StatusAcompanhamentoParticular.AGUARDANDO_RECEBIMENTO
    )
    assert response.atendimentos[0].recebido_mv is False
    assert response.atendimentos[1].solicitacao_id is None
    assert response.atendimentos[1].status == (
        StatusAcompanhamentoParticular.PENDENTE_EMISSAO
    )
    assert response.atendimentos[1].recebido_mv is True
    assert response.atendimentos[1].recebimento_origem == 'TESOURARIA'
    assert response.atendimentos[1].recebimento_valor == Decimal('120.00')
    assert response.atendimentos[1].recebimento_data == datetime(
        2026, 7, 29, 9, 40
    )
    resumo = {
        item.status: item.quantidade for item in response.resumo_status
    }
    assert (
        resumo[StatusAcompanhamentoParticular.AGUARDANDO_RECEBIMENTO] == 1
    )
    assert resumo[StatusAcompanhamentoParticular.PENDENTE_EMISSAO] == 1
    assert resumo[StatusAcompanhamentoParticular.PENDENTE_VALIDACAO] == 0
    assert resumo[StatusAcompanhamentoParticular.SEM_SOLICITACAO] == 0


def test_acompanhamento_particular_filtra_status_apos_cruzamento(
    session,
    usuario_teste,
    monkeypatch,
):
    _criar_solicitacao(session, usuario_teste, monkeypatch)
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimentos_particulares',
        lambda _session, _filtros: [
            {
                'codigo_atendimento': CODIGO_ATENDIMENTO,
                'codigo_paciente': 789,
                'codigo_convenio': 3,
                'nome_paciente': 'MARIA DA SILVA',
                'convenio': 'PARTICULAR',
                'tipo_atendimento': 'Ambulatório',
                'data_atendimento': datetime(2026, 7, 29, 8, 30),
                'data_alta': None,
                'valor_conta': Decimal('385.50'),
                'quantidade_lancamentos': 2,
            },
            {
                'codigo_atendimento': ATENDIMENTO_SEM_SOLICITACAO,
                'codigo_paciente': 456,
                'codigo_convenio': 3,
                'nome_paciente': 'JOÃO SEM SOLICITAÇÃO',
                'convenio': 'PARTICULAR',
                'tipo_atendimento': 'Externo',
                'data_atendimento': datetime(2026, 7, 29, 9, 15),
                'data_alta': None,
                'valor_conta': Decimal('120.00'),
                'quantidade_lancamentos': 1,
            },
        ],
    )

    monkeypatch.setattr(
        requisicoes,
        '_consultar_recebimentos_mv',
        lambda _session, _codigos: {
            ATENDIMENTO_SEM_SOLICITACAO: RECEBIMENTO_TESOURARIA,
        },
    )

    response = requisicoes.acompanhar_atendimentos_particulares(
        usuario_teste,
        session,
        object(),
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 7, 29),
            data_fim=date(2026, 7, 29),
            status=StatusAcompanhamentoParticular.PENDENTE_EMISSAO,
            limit=1,
        ),
    )

    assert response.total_periodo == 1
    assert response.valor_total_periodo == Decimal('120.00')
    assert response.total == 1
    assert len(response.atendimentos) == 1
    assert (
        response.atendimentos[0].codigo_atendimento
        == ATENDIMENTO_SEM_SOLICITACAO
    )
    resumo = {
        item.status: item
        for item in response.resumo_status
    }
    assert (
        resumo[StatusAcompanhamentoParticular.PENDENTE_EMISSAO].quantidade
        == 1
    )
    assert (
        resumo[
            StatusAcompanhamentoParticular.AGUARDANDO_RECEBIMENTO
        ].quantidade
        == 0
    )
    assert len(response.resumo_diario) == 1
    assert response.resumo_diario[0].total == 1
    assert response.resumo_diario[0].valor_total == Decimal('120.00')
    assert [
        paciente.nome
        for paciente in response.resumo_diario[0].pacientes
    ] == ['JOÃO SEM SOLICITAÇÃO']


def test_acompanhamento_particular_expoe_detalhes_da_nfse_emitida(
    session,
    usuario_teste,
    monkeypatch,
):
    _solicitacao, emissao, _arquivo = _criar_emissao_emitida(
        session,
        usuario_teste,
        monkeypatch,
    )
    data_referencia = date(2026, 7, 29)
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimentos_particulares',
        lambda _session, _filtros: [
            {
                'codigo_atendimento': CODIGO_ATENDIMENTO,
                'codigo_paciente': 789,
                'codigo_convenio': 3,
                'nome_paciente': 'MARIA DA SILVA',
                'convenio': 'PARTICULAR',
                'tipo_atendimento': 'Ambulatório',
                'data_atendimento': datetime(2026, 7, 29, 8, 30),
                'data_alta': None,
                'valor_conta': Decimal('385.50'),
                'quantidade_lancamentos': 2,
            },
        ],
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_procedimentos_atendimentos',
        lambda codigos, _session: (
            {codigo: [] for codigo in codigos},
            True,
        ),
    )

    response = requisicoes.acompanhar_atendimentos_particulares(
        usuario_teste,
        session,
        object(),
        AcompanhamentoParticularFilter(
            data_inicio=data_referencia,
            data_fim=data_referencia,
        ),
    )

    item = response.atendimentos[0]
    assert item.status == StatusAcompanhamentoParticular.EMITIDA
    assert item.emissao_id == emissao.id
    assert item.lote_id == emissao.lote_id
    assert item.emissao_status == StatusEmissaoNfse.EMITIDA
    assert item.cnpj_emissor == EMPRESA_CNPJ
    assert item.razao_social_emissor == EMPRESA_RAZAO_SOCIAL
    assert item.numero_nfse == '98765'
    assert item.protocolo == 'PROTOCOLO-98765'
    assert item.emissao_atualizada_em == emissao.data_atualizacao
    assert item.arquivo_disponivel is True


def test_acompanhamento_particular_identifica_nfse_emitida_direto_no_iss(
    session,
    usuario_teste,
    monkeypatch,
):
    session.execute(
        insert(NfseXml).values(
            row_hash='nfse-externa-iss',
            data_hora=datetime(2026, 7, 29, 10, 15),
            numero_nfse='54321',
            codigo_verificacao_nfse='123456789',
            prestador_cnpj='59932105000121',
            prestador_razao_social='CLINICA PRONTOCARDIO LTDA',
            tomador_cpf='12345678901',
            tomador_cnpj=None,
            tomador_razao_social='MARIA DA SILVA',
            valor_servicos='385.50',
            valor_liquido_nfse='385.50',
            cancelamento_codigo=None,
        )
    )
    session.commit()
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimentos_particulares',
        lambda _session, _filtros: [
            {
                'codigo_atendimento': CODIGO_ATENDIMENTO,
                'codigo_paciente': 789,
                'codigo_convenio': 3,
                'nome_paciente': 'MARIA DA SILVA',
                'nr_cpf': '123.456.789-01',
                'convenio': 'PARTICULAR',
                'tipo_atendimento': 'Ambulatório',
                'data_atendimento': datetime(
                    2026,
                    7,
                    29,
                    8,
                    30,
                    tzinfo=ZoneInfo('America/Sao_Paulo'),
                ),
                'data_alta': None,
                'valor_conta': Decimal('385.50'),
                'quantidade_lancamentos': 2,
            },
        ],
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

    item = response.atendimentos[0]
    assert item.status == (
        StatusAcompanhamentoParticular.EMITIDA_DIRETAMENTE_ISS
    )
    assert item.solicitacao_id is None
    assert item.numero_nfse == '54321'
    assert item.codigo_verificacao_nfse == '123456789'
    assert item.valor_nfse == Decimal('385.50')
    assert item.nfse_externa_row_hash == 'nfse-externa-iss'
    assert item.arquivo_disponivel is True
    assert response.resumo_diario[0].emitidas == 1
    assert response.resumo_diario[0].pendentes == 0
    resumo = {
        resumo.status: resumo.quantidade
        for resumo in response.resumo_status
    }
    assert (
        resumo[
            StatusAcompanhamentoParticular.EMITIDA_DIRETAMENTE_ISS
        ]
        == 1
    )


def test_pdf_nfse_externa_e_obtido_pela_validacao_publica_do_iss(
    session,
    usuario_teste,
    monkeypatch,
):
    session.execute(
        insert(NfseXml).values(
            row_hash='nfse-externa-pdf',
            numero_nfse='54321',
            codigo_verificacao_nfse='123456789',
            prestador_cnpj='59932105000121',
            cancelamento_codigo=None,
        )
    )
    session.commit()
    chamadas = []
    monkeypatch.setattr(
        requisicoes,
        'baixar_pdf_nfse_publica',
        lambda numero, codigo, cnpj: (
            chamadas.append((numero, codigo, cnpj))
            or b'%PDF-1.7\nnota externa'
        ),
    )

    response = requisicoes.consultar_pdf_nfse_externa(
        'nfse-externa-pdf',
        usuario_teste,
        session,
        download=False,
    )

    assert response.media_type == 'application/pdf'
    assert response.body == b'%PDF-1.7\nnota externa'
    assert chamadas == [('54321', '123456789', '59932105000121')]
    assert response.headers['content-disposition'].startswith('inline;')


def test_acompanhamento_particular_limita_previa_diaria_a_quatro_bolinhas(
    session,
    usuario_teste,
    monkeypatch,
):
    data_referencia = date(2026, 7, 29)
    nomes = ['ALICE', 'BRUNO', 'CARLA', 'DANIEL', 'ELISA']
    monkeypatch.setattr(
        requisicoes,
        '_consultar_atendimentos_particulares',
        lambda _session, _filtros: [
            {
                'codigo_atendimento': 900000 + indice,
                'codigo_paciente': 800000 + indice,
                'codigo_convenio': 3,
                'nome_paciente': nome,
                'convenio': 'PARTICULAR',
                'tipo_atendimento': 'Externo',
                'data_atendimento': datetime(2026, 7, 29, 8, indice),
                'data_alta': None,
                'valor_conta': Decimal('10.00'),
                'quantidade_lancamentos': 1,
            }
            for indice, nome in enumerate(nomes, start=1)
        ],
    )

    response = requisicoes.acompanhar_atendimentos_particulares(
        usuario_teste,
        session,
        object(),
        AcompanhamentoParticularFilter(
            data_inicio=data_referencia,
            data_fim=data_referencia,
        ),
    )

    resumo_dia = response.resumo_diario[0]
    assert [paciente.inicial for paciente in resumo_dia.pacientes] == [
        'A',
        'B',
        'C',
    ]
    assert resumo_dia.pacientes_restantes == 2


def test_acompanhamento_particular_exige_periodo_em_ordem_cronologica():
    with pytest.raises(
        ValidationError,
        match='data final deve ser igual ou posterior',
    ):
        AcompanhamentoParticularFilter(
            data_inicio=date(2026, 7, 29),
            data_fim=date(2026, 7, 1),
        )


@pytest.mark.parametrize(
    ('workflow_status', 'emissao_status', 'status_esperado'),
    [
        ('VALIDADA', None, StatusAcompanhamentoParticular.VALIDADA),
        (
            'EMISSAO_SOLICITADA',
            'PENDENTE',
            StatusAcompanhamentoParticular.PENDENTE_EMISSAO,
        ),
        (
            'EMISSAO_SOLICITADA',
            'PROCESSANDO',
            StatusAcompanhamentoParticular.PROCESSANDO,
        ),
        ('EMITIDA', 'EMITIDA', StatusAcompanhamentoParticular.EMITIDA),
        (
            'ERRO_EMISSAO',
            'ERRO',
            StatusAcompanhamentoParticular.ERRO_EMISSAO,
        ),
    ],
)
def test_status_acompanhamento_particular_reflete_emissao(
    workflow_status,
    emissao_status,
    status_esperado,
):
    solicitacao = SimpleNamespace(ativo=True)
    workflow = SimpleNamespace(status=workflow_status)
    emissao = (
        SimpleNamespace(status=emissao_status)
        if emissao_status is not None
        else None
    )

    assert requisicoes._status_acompanhamento_particular(
        solicitacao,
        workflow,
        emissao,
    ) == status_esperado


def test_empresas_emissoras_rastreiam_criacao_edicao_e_inativacao(
    session,
    usuario_teste,
):
    criada = requisicoes.cadastrar_empresa_emissora(
        EmpresaEmissoraCreate(
            cnpj=EMPRESA_CNPJ,
            razao_social=EMPRESA_RAZAO_SOCIAL,
        ),
        usuario_teste,
        session,
    )
    atualizada = requisicoes.atualizar_empresa_emissora(
        criada.id,
        EmpresaEmissoraUpdate(
            cnpj=EMPRESA_CNPJ,
            razao_social=f'{EMPRESA_RAZAO_SOCIAL} - MATRIZ',
        ),
        usuario_teste,
        session,
    )
    inativada = requisicoes.atualizar_status_empresa_emissora(
        criada.id,
        EmpresaEmissoraStatusUpdate(ativo=False),
        usuario_teste,
        session,
    )
    listagem = requisicoes.listar_empresas_emissoras(
        usuario_teste,
        session,
        incluir_inativas=True,
    )

    assert atualizada.atualizado_por == usuario_teste.nome
    assert inativada.ativo is False
    assert listagem.total == 1
    assert listagem.empresas[0].usuario_atualizacao_id == usuario_teste.id
    eventos = session.scalars(
        select(EmpresaEmissoraEvento).order_by(EmpresaEmissoraEvento.id)
    ).all()
    assert [evento.tipo_acao for evento in eventos] == [
        'CRIACAO',
        'ATUALIZACAO',
        'INATIVACAO',
    ]
    assert {evento.usuario_id for evento in eventos} == {usuario_teste.id}


def test_selecao_empresa_emissora_grava_snapshot_na_solicitacao(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    empresa = EmpresaEmissora(
        cnpj='08711085000128',
        razao_social='PRONTOCARDIO SERVICOS MEDICOS HOSPITALARES LTDA',
        usuario_criacao_id=usuario_teste.id,
        usuario_atualizacao_id=usuario_teste.id,
    )
    session.add(empresa)
    session.commit()
    session.refresh(empresa)

    response = requisicoes.selecionar_empresa_emissora_solicitacao(
        solicitacao.id,
        SolicitacaoNotaEmpresaEmissoraInput(empresa_emissora_id=empresa.id),
        usuario_teste,
        session,
    )

    assert response.empresa_emissora_id == empresa.id
    assert response.cnpj_emissor == empresa.cnpj
    assert response.razao_social_emissor == empresa.razao_social
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'EMPRESA_EMISSORA_SELECIONADA'
        )
    )
    assert evento.usuario_id == usuario_teste.id


def test_lista_solicitacoes_aplica_filtros_e_resume_por_status(
    session,
    usuario_teste,
    monkeypatch,
):
    pendente = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Consulta',
    )
    validada = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Exame',
    )
    registro = session.get(SolicitacaoNota, validada.id)
    registro.codigo_atendimento = 987654
    registro.nm_paciente = 'JOANA CARDOSO'
    registro.convenio = 'CONVÊNIO PREMIUM'
    registro.local = 'Clinica 2'
    registro.valor_nota = Decimal('125.50')
    workflow = session.scalar(
        select(SolicitacaoNotaWorkflow).where(
            SolicitacaoNotaWorkflow.solicitacao_nota_id == validada.id
        )
    )
    workflow.status = StatusWorkflowSolicitacao.VALIDADA.value
    workflow.validacao = StatusWorkflowSolicitacao.VALIDADA.value
    session.commit()

    response = requisicoes.listar_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaFilter(
            codigo_atendimento=987654,
            nome_paciente='joana',
            convenio='premium',
            local='Clinica 2',
            status='VALIDADA',
        ),
    )

    assert response.total == 1
    assert [item.id for item in response.solicitacoes] == [validada.id]
    assert response.solicitacoes[0].emissao_id is None
    assert response.resumo_status[0].status == 'VALIDADA'
    assert response.resumo_status[0].quantidade == 1
    assert response.resumo_status[0].valor_total == Decimal('125.50')

    por_status = requisicoes.listar_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaFilter(status='VALIDADA'),
    )
    resumo = {
        item.status: (item.quantidade, item.valor_total)
        for item in por_status.resumo_status
    }
    assert por_status.total == 1
    assert set(resumo) == {'PENDENTE_VALIDACAO', 'VALIDADA'}
    assert resumo['PENDENTE_VALIDACAO'] == (1, Decimal('60.75'))
    assert resumo['VALIDADA'] == (1, Decimal('125.50'))
    assert pendente.id != validada.id


def test_edicao_reinicia_validacao_e_inativacao_preserva_historico(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(
            decisao='RECUSADA',
            motivo_recusa='Valor divergente.',
        ),
        usuario_teste,
        session,
    )

    atualizada = requisicoes.atualizar_solicitacao_nota(
        solicitacao.id,
        SolicitacaoNotaUpdate(
            local='Emergencia',
            procedimento='Procedimento corrigido',
            valor_nota=Decimal('99.90'),
        ),
        usuario_teste,
        session,
    )

    assert atualizada.local == 'Emergencia'
    assert atualizada.procedimento == 'Procedimento corrigido'
    assert atualizada.valor_nota == Decimal('99.90')
    assert atualizada.status == 'PENDENTE_VALIDACAO'
    assert atualizada.validacao is None
    assert atualizada.validado_por_id is None
    evento_edicao = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'EDICAO'
        )
    )
    assert evento_edicao.usuario_id == usuario_teste.id

    response = requisicoes.inativar_solicitacao_nota(
        solicitacao.id,
        usuario_teste,
        session,
    )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert session.get(SolicitacaoNota, solicitacao.id).ativo is False
    evento_inativacao = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'INATIVACAO'
        )
    )
    assert evento_inativacao.usuario_id == usuario_teste.id
    lista = requisicoes.listar_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaFilter(),
    )
    assert lista.total == 0
    assert lista.solicitacoes == []
    assert lista.resumo_status == []


def test_fila_de_recusas_reune_recusadas_ativas_e_inativadas(
    session,
    usuario_teste,
    monkeypatch,
):
    recusada = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Solicitação recusada',
    )
    requisicoes.validar_solicitacao_nota(
        recusada.id,
        ValidacaoSolicitacaoNotaInput(
            decisao='RECUSADA',
            motivo_recusa='Dados divergentes.',
        ),
        usuario_teste,
        session,
    )
    inativada = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Solicitação inativada',
    )
    requisicoes.inativar_solicitacao_nota(
        inativada.id,
        usuario_teste,
        session,
    )

    fila = requisicoes.listar_workflow_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaWorkflowFilter(
            status='RECUSADA',
            incluir_inativas=True,
        ),
        object(),
    )

    solicitacoes_por_id = {
        solicitacao.id: solicitacao for solicitacao in fila.solicitacoes
    }
    assert fila.total == TOTAL_SOLICITACOES_RECUSAS
    assert solicitacoes_por_id[recusada.id].ativo is True
    assert solicitacoes_por_id[recusada.id].status == 'RECUSADA'
    assert solicitacoes_por_id[inativada.id].ativo is False
    assert solicitacoes_por_id[inativada.id].status == ('PENDENTE_VALIDACAO')
    assert solicitacoes_por_id[inativada.id].inativado_por_id == (
        usuario_teste.id
    )
    assert solicitacoes_por_id[inativada.id].inativado_por == (
        usuario_teste.nome
    )
    assert solicitacoes_por_id[inativada.id].inativado_em is not None


def test_workflow_pendente_inclui_procedimentos_do_atendimento(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )

    class ResultadoOracle:
        @staticmethod
        def all():
            return [
                SimpleNamespace(
                    cd_atendimento=CODIGO_ATENDIMENTO,
                    cd_pro_fat='40304361',
                    descricao='ECOCARDIOGRAMA TRANSTORÁCICO',
                    ds_gru_fat='EXAMES CARDIOLÓGICOS',
                    nm_convenio='PARTICULAR',
                    qt_lancamento=Decimal('1'),
                    vl_total_conta=Decimal('385.50'),
                    dt_lancamento=datetime(2026, 7, 23, 10, 30),
                    nm_prestador='DR. TESTE',
                ),
                SimpleNamespace(
                    cd_atendimento=CODIGO_ATENDIMENTO,
                    cd_pro_fat='10101012',
                    descricao='CONSULTA EM CARDIOLOGIA',
                    ds_gru_fat='PROCEDIMENTOS',
                    nm_convenio='ISSEC',
                    qt_lancamento=Decimal('1'),
                    vl_total_conta=Decimal('210.00'),
                    dt_lancamento=datetime(2026, 7, 23, 9, 45),
                    nm_prestador=None,
                ),
            ]

    class OracleSession:
        @staticmethod
        def execute(_query):
            return ResultadoOracle()

    fila = requisicoes.listar_workflow_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaWorkflowFilter(),
        OracleSession(),
    )

    assert fila.total == 1
    assert fila.solicitacoes[0].id == solicitacao.id
    assert fila.solicitacoes[0].procedimentos_atendimento_disponiveis is True
    procedimentos = fila.solicitacoes[0].procedimentos_atendimento
    assert [item.codigo for item in procedimentos] == [
        '40304361',
        '10101012',
    ]
    assert procedimentos[0].descricao == 'ECOCARDIOGRAMA TRANSTORÁCICO'
    assert procedimentos[0].grupo == 'EXAMES CARDIOLÓGICOS'
    assert procedimentos[0].convenio == 'PARTICULAR'
    assert procedimentos[0].convenio_elegivel_nfse is True
    assert procedimentos[1].convenio == 'ISSEC'
    assert procedimentos[1].convenio_elegivel_nfse is False
    assert procedimentos[0].quantidade == Decimal('1')
    assert procedimentos[0].valor_total == Decimal('385.50')
    assert fila.solicitacoes[0].valor_total_procedimentos == Decimal('595.50')
    assert (
        fila.solicitacoes[0].valor_total_procedimentos_elegiveis_nfse
        == Decimal('385.50')
    )
    assert procedimentos[0].realizado_em == datetime(
        2026,
        7,
        23,
        10,
        30,
    )
    assert procedimentos[0].prestador == 'DR. TESTE'


def test_workflow_filtra_pelos_campos_da_tela(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    registro_solicitacao = session.get(SolicitacaoNota, solicitacao.id)
    registro_solicitacao.data_criacao = datetime(2026, 7, 23, 10, 30)
    session.commit()
    assert session.scalar(
        select(SolicitacaoNota.data_criacao).where(
            SolicitacaoNota.id == solicitacao.id
        )
    ) == datetime(2026, 7, 23, 10, 30)
    monkeypatch.setattr(
        requisicoes,
        '_consultar_procedimentos_atendimentos',
        lambda codigos, _session: (
            {codigo: [] for codigo in codigos},
            True,
        ),
    )

    fila = requisicoes.listar_workflow_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaWorkflowFilter(
            codigo_atendimento=CODIGO_ATENDIMENTO,
            nome_paciente='MARIA',
            cpf='456789',
            convenio='PARTICULAR',
            tipo_atendimento='Ambulatório',
            local='Clinica 1',
            data_inicio=date(2026, 7, 23),
            data_fim=date(2026, 7, 23),
        ),
        object(),
    )

    assert fila.total == 1
    assert [item.id for item in fila.solicitacoes] == [solicitacao.id]

    fila_sem_correspondencia = requisicoes.listar_workflow_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaWorkflowFilter(
            codigo_atendimento=CODIGO_ATENDIMENTO + 1,
            convenio='CONVÊNIO TESTE',
        ),
        object(),
    )

    assert fila_sem_correspondencia.total == 0
    assert fila_sem_correspondencia.solicitacoes == []

    fila_fora_do_periodo = requisicoes.listar_workflow_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaWorkflowFilter(
            data_inicio=date(2026, 7, 24),
            data_fim=date(2026, 7, 31),
        ),
        object(),
    )

    assert fila_fora_do_periodo.total == 0
    assert fila_fora_do_periodo.solicitacoes == []


def test_workflow_rejeita_periodo_de_solicitacao_invertido():
    with pytest.raises(
        ValidationError,
        match='A data final deve ser igual ou posterior à data inicial',
    ):
        SolicitacaoNotaWorkflowFilter(
            data_inicio=date(2026, 7, 31),
            data_fim=date(2026, 7, 1),
        )


@pytest.mark.parametrize(
    'status',
    [
        StatusWorkflowSolicitacao.VALIDADA,
        StatusWorkflowSolicitacao.EMISSAO_SOLICITADA,
        StatusWorkflowSolicitacao.ERRO_EMISSAO,
        StatusWorkflowSolicitacao.EMITIDA,
    ],
)
def test_edicao_e_inativacao_bloqueiam_solicitacoes_ja_validadas(
    status,
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    workflow = session.scalar(
        select(SolicitacaoNotaWorkflow).where(
            SolicitacaoNotaWorkflow.solicitacao_nota_id == solicitacao.id
        )
    )
    workflow.status = status.value
    workflow.validacao = StatusWorkflowSolicitacao.VALIDADA.value
    session.commit()

    with pytest.raises(HTTPException) as edicao:
        requisicoes.atualizar_solicitacao_nota(
            solicitacao.id,
            SolicitacaoNotaUpdate(
                local='Clinica 2',
                procedimento='Alteração indevida',
                valor_nota=Decimal('80.00'),
            ),
            usuario_teste,
            session,
        )
    assert edicao.value.status_code == HTTPStatus.CONFLICT

    with pytest.raises(HTTPException) as inativacao:
        requisicoes.inativar_solicitacao_nota(
            solicitacao.id,
            usuario_teste,
            session,
        )
    assert inativacao.value.status_code == HTTPStatus.CONFLICT
    assert session.get(SolicitacaoNota, solicitacao.id).ativo is True


def test_validacao_move_solicitacao_para_fila_de_emissao(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )

    response = requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
        usuario_teste,
        session,
    )

    assert response.status == StatusWorkflowSolicitacao.VALIDADA
    assert response.cadastrado_por == usuario_teste.nome
    assert response.validado_por_id == usuario_teste.id
    assert response.validado_por == usuario_teste.nome
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'VALIDADA'
        )
    )
    assert evento.usuario_id == usuario_teste.id


def test_historico_do_atendimento_exibe_status_atual_da_solicitacao(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        '40304361 - ECOCARDIOGRAMA TRANSTORÁCICO',
    )
    requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
        usuario_teste,
        session,
    )

    historico = requisicoes._consultar_solicitacoes_atendimento(
        CODIGO_ATENDIMENTO,
        session,
    )

    assert historico.total == 1
    assert historico.solicitacoes[0].id == solicitacao.id
    assert historico.solicitacoes[0].cadastrado_por == usuario_teste.nome
    assert historico.solicitacoes[0].status == 'VALIDADA'
    assert historico.solicitacoes[0].validado_em is not None
    assert historico.solicitacoes[0].emissao_id is None
    assert historico.solicitacoes[0].arquivo_disponivel is False


def test_follow_up_inclui_outras_solicitacoes_do_mesmo_atendimento(
    session,
    usuario_teste,
    monkeypatch,
):
    anterior = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Solicitação anterior',
    )
    requisicoes.validar_solicitacao_nota(
        anterior.id,
        ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
        usuario_teste,
        session,
    )
    atual = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Solicitação atual',
    )
    monkeypatch.setattr(
        requisicoes,
        '_consultar_procedimentos_atendimentos',
        lambda codigos, _session: (
            {codigo: [] for codigo in codigos},
            True,
        ),
    )

    fila = requisicoes.listar_workflow_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaWorkflowFilter(),
        object(),
    )

    assert fila.total == 1
    assert fila.solicitacoes[0].id == atual.id
    anteriores = fila.solicitacoes[0].solicitacoes_anteriores
    assert [item.id for item in anteriores] == [anterior.id]
    assert anteriores[0].cadastrado_por == usuario_teste.nome
    assert anteriores[0].status == 'VALIDADA'


def test_historico_exibe_motivo_de_recusa_e_inativacao(
    session,
    usuario_teste,
    monkeypatch,
):
    recusada = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Procedimento recusado',
    )
    requisicoes.validar_solicitacao_nota(
        recusada.id,
        ValidacaoSolicitacaoNotaInput(
            decisao='RECUSADA',
            motivo_recusa='CPF divergente.',
        ),
        usuario_teste,
        session,
    )
    inativa = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        'Procedimento inativado',
    )
    requisicoes.inativar_solicitacao_nota(
        inativa.id,
        usuario_teste,
        session,
    )

    historico = requisicoes._consultar_solicitacoes_atendimento(
        CODIGO_ATENDIMENTO,
        session,
    )
    por_id = {item.id: item for item in historico.solicitacoes}

    assert por_id[recusada.id].motivo == 'CPF divergente.'
    assert por_id[inativa.id].ativo is False
    assert por_id[inativa.id].motivo == (
        'Solicitação inativada no status PENDENTE_VALIDACAO.'
    )


def test_solicitacao_validada_pode_ser_revertida_para_recusa(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
        usuario_teste,
        session,
    )

    response = requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(
            decisao='RECUSADA',
            motivo_recusa='Convênio divergente.',
        ),
        usuario_teste,
        session,
    )

    assert response.status == StatusWorkflowSolicitacao.RECUSADA
    assert response.validacao == 'RECUSADA'
    assert response.motivo_recusa == 'Convênio divergente.'
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'REVERSAO_RECUSA'
        )
    )
    assert evento is not None
    assert evento.usuario_id == usuario_teste.id
    assert evento.observacao == 'Convênio divergente.'


def test_recusa_exige_motivo_e_fica_na_fila_de_recusadas(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )

    response = requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(
            decisao='RECUSADA',
            motivo_recusa='CPF divergente.',
        ),
        usuario_teste,
        session,
    )

    assert response.status == StatusWorkflowSolicitacao.RECUSADA
    assert response.motivo_recusa == 'CPF divergente.'
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'RECUSADA'
        )
    )
    assert evento.usuario_id == usuario_teste.id


def test_validacao_bloqueia_registro_legado_sem_valor(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    registro = session.get(SolicitacaoNota, solicitacao.id)
    registro.valor_nota = None
    session.commit()

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.validar_solicitacao_nota(
            solicitacao.id,
            ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert exc_info.value.detail == (
        'Informe o valor da nota antes de validar a solicitação.'
    )


def test_emissao_em_lote_dispara_airflow_e_marca_itens(
    session,
    usuario_teste,
    monkeypatch,
):
    disparo = {}
    solicitacoes = [
        _criar_solicitacao(
            session,
            usuario_teste,
            monkeypatch,
            procedimento,
        )
        for procedimento in ('Consulta', 'Exame')
    ]
    for solicitacao in solicitacoes:
        requisicoes.validar_solicitacao_nota(
            solicitacao.id,
            ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
            usuario_teste,
            session,
        )
    monkeypatch.setattr(
        requisicoes,
        'airflow_nfse_configurado',
        lambda: True,
    )

    def disparar(lote_id, ids, cnpjs):
        disparo.update({
            'lote_id': lote_id,
            'ids': ids,
            'cnpjs': cnpjs,
        })
        return AirflowDagRun(
            dag_run_id=f'dag-lote-{lote_id}',
            state='queued',
        )

    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        disparar,
    )

    response = requisicoes.solicitar_emissao_nfse(
        EmissaoNfseCreate(
            solicitacao_ids=[solicitacao.id for solicitacao in solicitacoes]
        ),
        usuario_teste,
        session,
    )

    assert response.tipo == 'LOTE'
    assert response.quantidade == QUANTIDADE_LOTE
    assert response.dag_run_id == f'dag-lote-{response.lote_id}'
    assert disparo == {
        'lote_id': response.lote_id,
        'ids': [solicitacao.id for solicitacao in solicitacoes],
        'cnpjs': {
            solicitacao.id: EMPRESA_CNPJ for solicitacao in solicitacoes
        },
    }
    assert (
        session.scalar(select(func.count()).select_from(EmissaoNfse))
        == QUANTIDADE_LOTE
    )
    assert session.get(LoteEmissaoNfse, response.lote_id).status == (
        'PROCESSANDO'
    )
    statuses = session.scalars(select(SolicitacaoNotaWorkflow.status)).all()
    assert set(statuses) == {'EMISSAO_SOLICITADA'}
    eventos_emissao = session.scalars(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'EMISSAO_SOLICITADA'
        )
    ).all()
    assert len(eventos_emissao) == QUANTIDADE_LOTE
    assert {evento.usuario_id for evento in eventos_emissao} == {
        usuario_teste.id
    }


def test_falha_no_airflow_devolve_itens_para_emissao(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
    )
    requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
        usuario_teste,
        session,
    )
    monkeypatch.setattr(
        requisicoes,
        'airflow_nfse_configurado',
        lambda: True,
    )

    def falhar_disparo(_lote_id, _ids, _cnpjs):
        raise AirflowNfseTriggerError('Airflow indisponível.')

    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        falhar_disparo,
    )

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.solicitar_emissao_nfse(
            EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.BAD_GATEWAY
    workflow = session.scalar(select(SolicitacaoNotaWorkflow))
    assert workflow.status == StatusWorkflowSolicitacao.VALIDADA
    lote = session.scalar(select(LoteEmissaoNfse))
    emissao = session.scalar(select(EmissaoNfse))
    assert lote.status == 'ERRO'
    assert emissao.status == 'ERRO'
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'ERRO_DISPARO_EMISSAO'
        )
    )
    assert evento.usuario_id == usuario_teste.id


def _preparar_emissao(
    session,
    usuario_teste,
    monkeypatch,
    procedimento='Consulta',
):
    solicitacao = _criar_solicitacao(
        session,
        usuario_teste,
        monkeypatch,
        procedimento,
    )
    requisicoes.validar_solicitacao_nota(
        solicitacao.id,
        ValidacaoSolicitacaoNotaInput(decisao='VALIDADA'),
        usuario_teste,
        session,
    )
    monkeypatch.setattr(
        requisicoes,
        'airflow_nfse_configurado',
        lambda: True,
    )
    return solicitacao


def test_emissao_individual_persiste_dados_do_disparo(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        lambda lote_id, _ids, _cnpjs: AirflowDagRun(
            dag_run_id=f'run-{lote_id}',
            state='queued',
        ),
    )

    response = requisicoes.solicitar_emissao_nfse(
        EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
        usuario_teste,
        session,
    )

    assert response.tipo == 'INDIVIDUAL'
    assert response.status == 'PROCESSANDO'
    assert response.airflow_disparado_em is not None
    assert response.dag_run_id == f'run-{response.lote_id}'
    assert response.emissoes[0].status == 'PENDENTE'
    assert response.emissoes[0].usuario_id == usuario_teste.id
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.tipo_acao == 'AIRFLOW_DISPARADO'
        )
    )
    assert response.dag_run_id in evento.observacao


def test_erro_de_emissao_pode_criar_nova_tentativa(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        lambda lote_id, _ids, _cnpjs: AirflowDagRun(
            dag_run_id=f'run-{lote_id}',
            state='queued',
        ),
    )
    primeira = requisicoes.solicitar_emissao_nfse(
        EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
        usuario_teste,
        session,
    )
    emissao_anterior = session.scalar(
        select(EmissaoNfse).where(
            EmissaoNfse.lote_id == primeira.lote_id
        )
    )
    lote_anterior = session.get(LoteEmissaoNfse, primeira.lote_id)
    workflow = session.scalar(select(SolicitacaoNotaWorkflow))
    emissao_anterior.status = 'ERRO'
    emissao_anterior.erro = 'Telefone inválido.'
    lote_anterior.status = 'ERRO'
    workflow.status = StatusWorkflowSolicitacao.ERRO_EMISSAO.value
    session.commit()

    nova = requisicoes.solicitar_emissao_nfse(
        EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
        usuario_teste,
        session,
    )

    assert nova.lote_id != primeira.lote_id
    assert nova.status == StatusEmissaoNfse.PROCESSANDO
    assert nova.dag_run_id == f'run-{nova.lote_id}'
    assert session.scalar(
        select(func.count()).select_from(EmissaoNfse)
    ) == 2
    assert session.get(EmissaoNfse, emissao_anterior.id).status == 'ERRO'


@pytest.mark.parametrize(
    'campo',
    [
        'nr_cpf',
        'nm_paciente',
        'procedimento',
        'tipo_atendimento',
    ],
)
def test_emissao_exige_dados_fiscais_obrigatorios(
    campo,
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    setattr(session.get(SolicitacaoNota, solicitacao.id), campo, ' ')
    session.commit()

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.solicitar_emissao_nfse(
            EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.CONFLICT
    assert session.scalar(select(func.count()).select_from(EmissaoNfse)) == 0


def test_emissao_exige_validacao_e_status_validado(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    workflow = session.scalar(select(SolicitacaoNotaWorkflow))
    workflow.validacao = None
    session.commit()

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.solicitar_emissao_nfse(
            EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.CONFLICT


def test_emissao_exige_valor_positivo(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    session.get(SolicitacaoNota, solicitacao.id).valor_nota = None
    session.commit()

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.solicitar_emissao_nfse(
            EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.CONFLICT


def test_emissao_ativa_nao_cria_outro_lote(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    disparos = 0

    def disparar(lote_id, _ids, _cnpjs):
        nonlocal disparos
        disparos += 1
        return AirflowDagRun(dag_run_id=f'run-{lote_id}')

    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        disparar,
    )
    requisicoes.solicitar_emissao_nfse(
        EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
        usuario_teste,
        session,
    )
    workflow = session.scalar(select(SolicitacaoNotaWorkflow))
    workflow.status = StatusWorkflowSolicitacao.VALIDADA.value
    session.commit()

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.solicitar_emissao_nfse(
            EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.CONFLICT
    assert (
        session.scalar(select(func.count()).select_from(LoteEmissaoNfse)) == 1
    )
    assert disparos == 1


def test_timeout_airflow_retorna_503_e_restaura_workflow(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )

    def timeout(_lote_id, _ids, _cnpjs):
        raise AirflowNfseIndisponivelError('Tempo limite excedido.')

    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        timeout,
    )

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.solicitar_emissao_nfse(
            EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    workflow = session.scalar(select(SolicitacaoNotaWorkflow))
    assert workflow.status == StatusWorkflowSolicitacao.VALIDADA


def test_consulta_andamento_do_lote(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        lambda lote_id, _ids, _cnpjs: AirflowDagRun(
            dag_run_id=f'run-{lote_id}'
        ),
    )
    criado = requisicoes.solicitar_emissao_nfse(
        EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
        usuario_teste,
        session,
    )
    emissao = session.scalar(select(EmissaoNfse))
    emissao.status = 'EMITIDA'
    emissao.numero_nfse = '1234'
    emissao.protocolo = 'PROTOCOLO-1'
    session.commit()

    response = requisicoes.consultar_emissao_nfse(
        criado.lote_id,
        usuario_teste,
        session,
    )

    assert response.lote_id == criado.lote_id
    assert response.dag_run_id == f'run-{criado.lote_id}'
    assert response.quantidade == 1
    assert response.emissoes[0].numero_nfse == '1234'
    assert response.emissoes[0].protocolo == 'PROTOCOLO-1'
    assert response.emissoes[0].data_atualizacao is not None


def test_consulta_lote_inexistente_retorna_404(
    session,
    usuario_teste,
):
    with pytest.raises(HTTPException) as exc_info:
        requisicoes.consultar_emissao_nfse(
            999,
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize(
    'solicitacao_ids',
    [
        [],
        [1, 1],
        [0],
    ],
)
def test_payload_emissao_rejeita_lista_invalida(solicitacao_ids):
    with pytest.raises(ValidationError):
        EmissaoNfseCreate(solicitacao_ids=solicitacao_ids)


def _solicitar_emissao_teste(
    session,
    usuario_teste,
    monkeypatch,
    solicitacao,
):
    monkeypatch.setattr(
        requisicoes,
        'disparar_dag_emissao_nfse',
        lambda lote_id, _ids, _cnpjs: AirflowDagRun(
            dag_run_id=f'run-{lote_id}'
        ),
    )
    return requisicoes.solicitar_emissao_nfse(
        EmissaoNfseCreate(solicitacao_ids=[solicitacao.id]),
        usuario_teste,
        session,
    )


def _criar_emissao_emitida(
    session,
    usuario_teste,
    monkeypatch,
    *,
    com_arquivo=True,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    lote_public = _solicitar_emissao_teste(
        session,
        usuario_teste,
        monkeypatch,
        solicitacao,
    )
    emissao = session.scalar(
        select(EmissaoNfse).where(EmissaoNfse.lote_id == lote_public.lote_id)
    )
    workflow = session.scalar(
        select(SolicitacaoNotaWorkflow).where(
            SolicitacaoNotaWorkflow.solicitacao_nota_id == solicitacao.id
        )
    )
    lote = session.get(LoteEmissaoNfse, lote_public.lote_id)
    emissao.status = 'EMITIDA'
    emissao.numero_nfse = '98765'
    emissao.protocolo = 'PROTOCOLO-98765'
    workflow.status = 'EMITIDA'
    lote.status = 'EMITIDA'
    arquivo = None
    if com_arquivo:
        conteudo = b'%PDF-1.7\nconteudo de teste'
        arquivo = EmissaoNfseArquivo(
            emissao_nfse_id=emissao.id,
            nome_arquivo='98765 - MARIA DA SILVA.pdf',
            tipo_mime='application/pdf',
            conteudo=conteudo,
            tamanho_bytes=len(conteudo),
            sha256=hashlib.sha256(conteudo).hexdigest(),
        )
        session.add(arquivo)
    session.commit()
    session.refresh(emissao)
    if arquivo:
        session.refresh(arquivo)
    return solicitacao, emissao, arquivo


def test_fila_emissao_mantem_item_solicitado_e_usa_tentativa_mais_recente(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    lote_anterior = LoteEmissaoNfse(
        tipo='INDIVIDUAL',
        usuario_id=usuario_teste.id,
        status='ERRO',
    )
    session.add(lote_anterior)
    session.flush()
    tentativa_anterior = EmissaoNfse(
        solicitacao_nota_id=solicitacao.id,
        lote_id=lote_anterior.id,
        usuario_id=usuario_teste.id,
        status='ERRO',
        erro='Falha anterior.',
    )
    session.add(tentativa_anterior)
    session.commit()

    lote_atual = _solicitar_emissao_teste(
        session,
        usuario_teste,
        monkeypatch,
        solicitacao,
    )
    emissao_atual = session.scalar(
        select(EmissaoNfse).where(EmissaoNfse.lote_id == lote_atual.lote_id)
    )

    response = requisicoes.listar_emissoes_nfse(
        usuario_teste,
        session,
        SolicitacaoNotaEmissaoFilter(),
    )

    assert response.total == 1
    assert len(response.solicitacoes) == 1
    item = response.solicitacoes[0]
    assert item.id == solicitacao.id
    assert item.status == 'EMISSAO_SOLICITADA'
    assert item.emissao_id == emissao_atual.id
    assert item.status_emissao == 'PENDENTE'
    assert item.erro_emissao is None
    assert item.arquivo_disponivel is False


def test_fila_emissao_exibe_numero_e_pdf_da_nfse_emitida(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao, emissao, _arquivo = _criar_emissao_emitida(
        session,
        usuario_teste,
        monkeypatch,
    )

    response = requisicoes.listar_emissoes_nfse(
        usuario_teste,
        session,
        SolicitacaoNotaEmissaoFilter(
            nome_paciente='maria',
            cpf='456789',
            tipo_atendimento='Ambulatório',
            local='Clinica 1',
        ),
    )

    assert response.total == 1
    item = response.solicitacoes[0]
    assert item.id == solicitacao.id
    assert item.status == 'EMITIDA'
    assert item.emissao_id == emissao.id
    assert item.numero_nfse == '98765'
    assert item.protocolo == 'PROTOCOLO-98765'
    assert item.arquivo_disponivel is True

    cadastradas = requisicoes.listar_solicitacoes_nota(
        usuario_teste,
        session,
        SolicitacaoNotaFilter(status='EMITIDA'),
    )
    assert cadastradas.total == 1
    cadastro = cadastradas.solicitacoes[0]
    assert cadastro.id == solicitacao.id
    assert cadastro.emissao_id == emissao.id
    assert cadastro.numero_nfse == '98765'
    assert cadastro.protocolo == 'PROTOCOLO-98765'
    assert cadastro.arquivo_disponivel is True

    sem_resultado = requisicoes.listar_emissoes_nfse(
        usuario_teste,
        session,
        SolicitacaoNotaEmissaoFilter(nome_paciente='OUTRA PESSOA'),
    )
    assert sem_resultado.total == 0
    assert sem_resultado.solicitacoes == []


def test_fila_emissao_pagina_solicitacoes_validadas_sem_emissao(
    session,
    usuario_teste,
    monkeypatch,
):
    for procedimento in ('Consulta', 'Exame'):
        _preparar_emissao(
            session,
            usuario_teste,
            monkeypatch,
            procedimento,
        )

    response = requisicoes.listar_emissoes_nfse(
        usuario_teste,
        session,
        SolicitacaoNotaEmissaoFilter(limit=1, offset=1),
    )

    assert response.total == QUANTIDADE_LOTE
    assert response.limit == 1
    assert response.offset == 1
    assert len(response.solicitacoes) == 1
    assert response.solicitacoes[0].status == 'VALIDADA'
    assert response.solicitacoes[0].emissao_id is None


@pytest.mark.parametrize(
    'cenario',
    [
        (False, 'inline', 'VISUALIZACAO_NFSE'),
        (True, 'attachment', 'DOWNLOAD_NFSE'),
    ],
)
def test_pdf_emitido_pode_ser_visualizado_ou_baixado_com_auditoria(
    cenario,
    session,
    usuario_teste,
    monkeypatch,
):
    download, disposicao, tipo_acao = cenario
    solicitacao, emissao, arquivo = _criar_emissao_emitida(
        session,
        usuario_teste,
        monkeypatch,
    )

    response = requisicoes.consultar_pdf_emissao_nfse(
        emissao.id,
        usuario_teste,
        session,
        download=download,
    )

    assert response.status_code == HTTPStatus.OK
    assert response.media_type == 'application/pdf'
    assert response.body == arquivo.conteudo
    assert response.headers['content-disposition'].startswith(disposicao)
    assert (
        "filename*=UTF-8''98765%20-%20MARIA%20DA%20SILVA.pdf"
        in (response.headers['content-disposition'])
    )
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.solicitacao_nota_id == solicitacao.id,
            SolicitacaoNotaEvento.tipo_acao == tipo_acao,
        )
    )
    assert evento is not None
    assert evento.usuario_id == usuario_teste.id
    assert 'NFS-e 98765' in evento.observacao


def test_pdf_exige_emissao_concluida(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao = _preparar_emissao(
        session,
        usuario_teste,
        monkeypatch,
    )
    lote = _solicitar_emissao_teste(
        session,
        usuario_teste,
        monkeypatch,
        solicitacao,
    )
    emissao = session.scalar(
        select(EmissaoNfse).where(EmissaoNfse.lote_id == lote.lote_id)
    )

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.consultar_pdf_emissao_nfse(
            emissao.id,
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.CONFLICT


def test_pdf_emitido_sem_arquivo_retorna_404(
    session,
    usuario_teste,
    monkeypatch,
):
    _solicitacao, emissao, _arquivo = _criar_emissao_emitida(
        session,
        usuario_teste,
        monkeypatch,
        com_arquivo=False,
    )

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.consultar_pdf_emissao_nfse(
            emissao.id,
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.NOT_FOUND


def test_pdf_corrompido_nao_e_entregue_nem_auditado(
    session,
    usuario_teste,
    monkeypatch,
):
    solicitacao, emissao, arquivo = _criar_emissao_emitida(
        session,
        usuario_teste,
        monkeypatch,
    )
    arquivo.conteudo = b'<html>arquivo invalido</html>'
    arquivo.tamanho_bytes = len(arquivo.conteudo)
    arquivo.sha256 = hashlib.sha256(arquivo.conteudo).hexdigest()
    session.commit()

    with pytest.raises(HTTPException) as exc_info:
        requisicoes.consultar_pdf_emissao_nfse(
            emissao.id,
            usuario_teste,
            session,
        )

    assert exc_info.value.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    evento = session.scalar(
        select(SolicitacaoNotaEvento).where(
            SolicitacaoNotaEvento.solicitacao_nota_id == solicitacao.id,
            SolicitacaoNotaEvento.tipo_acao == 'VISUALIZACAO_NFSE',
        )
    )
    assert evento is None
    assert (
        exc_info.value.detail
        == 'O arquivo PDF da NFS-e está inválido ou corrompido.'
    )


def test_endpoint_pdf_exige_autenticacao():
    rota = next(
        rota
        for rota in app.routes
        if rota.path
        == '/app_glosas/requisicoes/emissoes-nfse/itens/{emissao_id}/pdf'
    )

    dependencias = {
        dependencia.call for dependencia in rota.dependant.dependencies
    }
    assert requisicoes.valida_token_usuario_atual in dependencias
