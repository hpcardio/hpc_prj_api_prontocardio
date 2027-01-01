# ruff: noqa: PLR2004
import json
from datetime import date, datetime
from decimal import Decimal
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import insert, update
from sqlalchemy.dialects import oracle

from app_prontocardio.models import NfseXml
from app_prontocardio.routers import requisicoes
from app_prontocardio.schema import (
    AcompanhamentoParticularFilter,
    OrigemNfseAcompanhamento,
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


CHAVE_NACIONAL = '2304400' + '9' * 41 + 'AB'


def _inserir_nfse_xml(session, row_hash, cpf, valor, data_hora, **extra):
    session.execute(
        insert(NfseXml).values(
            row_hash=row_hash,
            data_hora=data_hora,
            numero_nfse=extra.pop('numero_nfse', '555'),
            prestador_cnpj='00000000000191',
            tomador_cpf=cpf,
            valor_servicos=valor,
            valor_liquido_nfse=valor,
            cancelamento_codigo=None,
            **extra,
        )
    )


def test_nota_do_ambiente_nacional_vem_da_mesma_nfse_xml_do_iss(
    session,
    usuario_teste,
    monkeypatch,
):
    _inserir_nfse_xml(
        session,
        'nacional-1',
        '11122233344',
        '150.00',
        datetime(2026, 12, 29, 12, 0),
        numero_nfse='1234',
        codigo_verificacao_nfse=None,
        arquivo_origem=f'emissor_nacional/{CHAVE_NACIONAL}',
        xml_campos=json.dumps({
            'origem': 'emissor_nacional',
            'chave_acesso': CHAVE_NACIONAL,
            'situacao_nfse': 'gerada',
            'abas': {},
        }),
    )
    _inserir_nfse_xml(
        session,
        'iss-1',
        '22233344455',
        '90.00',
        datetime(2026, 12, 29, 11, 0),
        codigo_verificacao_nfse='ABC',
        arquivo_origem='nfse_202612.xml',
    )
    session.commit()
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

    nacional, iss, sem_nota = response.atendimentos
    assert nacional.status == (
        StatusAcompanhamentoParticular.EMITIDA_AMBIENTE_NACIONAL
    )
    assert nacional.nfse_origem == OrigemNfseAcompanhamento.AMBIENTE_NACIONAL
    assert nacional.chave_acesso_nfse == CHAVE_NACIONAL
    assert nacional.numero_nfse == '1234'
    assert nacional.nfse_externa_row_hash == 'nacional-1'
    assert nacional.arquivo_disponivel is True
    assert iss.status == StatusAcompanhamentoParticular.EMITIDA_DIRETAMENTE_ISS
    assert iss.nfse_origem == OrigemNfseAcompanhamento.ISS_FORTALEZA
    assert iss.nfse_externa_row_hash == 'iss-1'
    assert iss.chave_acesso_nfse is None
    assert sem_nota.status == (
        StatusAcompanhamentoParticular.AGUARDANDO_RECEBIMENTO
    )
    assert response.resumo_diario[0].emitidas == 2


def test_pdf_da_nota_nacional_e_montado_com_os_dados_raspados(
    session,
    usuario_teste,
    monkeypatch,
):
    _inserir_nfse_xml(
        session,
        'nacional-pdf',
        '11122233344',
        '150.00',
        datetime(2026, 12, 29, 12, 0),
        numero_nfse='1234',
        arquivo_origem=f'emissor_nacional/{CHAVE_NACIONAL}',
        xml_campos=json.dumps({
            'situacao_nfse': 'gerada',
            'abas': {'nfse': {}},
        }),
    )
    session.commit()
    geradas = []
    monkeypatch.setattr(
        requisicoes,
        'gerar_pdf_nfse_nacional',
        lambda nota: geradas.append(nota) or b'%PDF-nacional',
    )
    monkeypatch.setattr(
        requisicoes,
        'baixar_pdf_nfse_publica',
        lambda *_a: pytest.fail('não deve ir ao ISS'),
    )

    response = requisicoes.consultar_pdf_nfse_externa(
        'nacional-pdf',
        usuario_teste,
        session,
        download=True,
    )

    assert response.body == b'%PDF-nacional'
    assert geradas == [
        {
            'abas': {'nfse': {}},
            'chave_acesso': CHAVE_NACIONAL,
            'numero_nfse': '1234',
            'situacao_nfse': 'gerada',
        }
    ]
    disposicao = response.headers['content-disposition']
    assert disposicao.startswith('attachment;')
    assert 'nfse-nacional-1234.pdf' in disposicao
    assert 'Emissor%20Nacional' in disposicao


def test_nota_nacional_cancelada_nao_gera_pdf(session, usuario_teste):
    _inserir_nfse_xml(
        session,
        'nacional-cancelada',
        '11122233344',
        '150.00',
        datetime(2026, 12, 29, 12, 0),
        arquivo_origem=f'emissor_nacional/{CHAVE_NACIONAL}',
        xml_campos='{}',
    )
    session.execute(
        update(NfseXml)
        .where(NfseXml.row_hash == 'nacional-cancelada')
        .values(cancelamento_codigo='CANCELADA')
    )
    session.commit()

    with pytest.raises(HTTPException) as erro:
        requisicoes.consultar_pdf_nfse_externa(
            'nacional-cancelada',
            usuario_teste,
            session,
            download=False,
        )

    assert erro.value.status_code == HTTPStatus.CONFLICT


def _inserir_nfse_iss(session, row_hash, **extra):
    session.execute(
        insert(NfseXml).values(
            row_hash=row_hash,
            numero_nfse='88',
            codigo_verificacao_nfse='5427534',
            cancelamento_codigo=None,
            **extra,
        )
    )
    session.commit()


def test_pdf_do_iss_usa_a_consulta_pela_inscricao_municipal(
    session,
    usuario_teste,
    monkeypatch,
):
    # A tela de validação por CNPJ recusa o código de 7 dígitos gravado na
    # nfse_xml; a consulta pela inscrição municipal aceita.
    _inserir_nfse_iss(
        session,
        'iss-inscricao',
        prestador_cnpj='00000000000191',
        prestador_inscricao_municipal='123.456',
    )
    chamadas = []
    monkeypatch.setattr(
        requisicoes,
        'baixar_pdf_oficial',
        lambda *args: chamadas.append(args) or b'%PDF-oficial',
    )
    monkeypatch.setattr(
        requisicoes,
        'baixar_pdf_nfse_publica',
        lambda *_a: pytest.fail('não deve usar a validação por CNPJ'),
    )

    response = requisicoes.consultar_pdf_nfse_externa(
        'iss-inscricao',
        usuario_teste,
        session,
        download=False,
    )

    assert response.body == b'%PDF-oficial'
    assert chamadas == [('88', '5427534', '123456')]
    assert 'ISS%20Fortaleza' in response.headers['content-disposition']


def test_pdf_do_iss_volta_para_a_validacao_por_cnpj_se_a_consulta_falhar(
    session,
    usuario_teste,
    monkeypatch,
):
    _inserir_nfse_iss(
        session,
        'iss-fallback',
        prestador_cnpj='00000000000191',
        prestador_inscricao_municipal='123456',
    )

    def falha(*_a):
        raise requisicoes.PdfIndisponivel('portal fora')

    monkeypatch.setattr(requisicoes, 'baixar_pdf_oficial', falha)
    monkeypatch.setattr(
        requisicoes,
        'baixar_pdf_nfse_publica',
        lambda *_a: b'%PDF-validacao',
    )

    response = requisicoes.consultar_pdf_nfse_externa(
        'iss-fallback',
        usuario_teste,
        session,
        download=False,
    )

    assert response.body == b'%PDF-validacao'


def test_pdf_do_iss_sem_cnpj_e_consulta_fora_devolve_503(
    session,
    usuario_teste,
    monkeypatch,
):
    _inserir_nfse_iss(
        session,
        'iss-sem-cnpj',
        prestador_cnpj=None,
        prestador_inscricao_municipal='123456',
    )

    def falha(*_a):
        raise requisicoes.PdfIndisponivel('portal fora')

    monkeypatch.setattr(requisicoes, 'baixar_pdf_oficial', falha)

    with pytest.raises(HTTPException) as erro:
        requisicoes.consultar_pdf_nfse_externa(
            'iss-sem-cnpj',
            usuario_teste,
            session,
            download=False,
        )

    assert erro.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE
