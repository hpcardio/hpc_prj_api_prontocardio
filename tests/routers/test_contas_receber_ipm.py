# ruff: noqa: PLR2004
"""Fluxo do recebimento do IPM pelos documentos do SPU (dados fictícios)."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from app_prontocardio.routers import contas_receber as rota
from app_prontocardio.services.contas_receber_ipm import (
    FluxoIpm,
    empenho_da_discriminacao,
    processo_da_remessa,
    situacao_dos_processos,
)

HOJE = date(2030, 12, 16)
IPM = rota.CD_CONVENIO_IPM


def remessa(cd, valor='100.00', convenio=IPM):
    return {
        'cd_remessa': cd,
        'cd_convenio': convenio,
        'convenio': 'IPM',
        'competencia': date(2030, 8, 1),
        'dt_fechamento': date(2030, 9, 1),
        'valor': Decimal(valor),
        'qt_contas': 1,
    }


def relatorio(cd, numero='P1/2030', status='TRAMITANDO', abertura=None):
    return {
        'cd_remessa': cd,
        'numero_processo': numero,
        'status_processo': status,
        'data_abertura': abertura or date(2030, 9, 10),
    }


def documento(tipo, numero='P1/2030', **campos):
    return dict.fromkeys((
        'exercicio', 'numero_empenho', 'data_empenho', 'numero_nfse',
        'data_pagamento', 'ordem_bancaria', 'valor', 'valor_liquido',
    )) | {'tipo_documento': tipo, 'numero_processo': numero} | campos


def empenho(numero='P1/2030', **campos):
    return documento('NOTA_EMPENHO', numero, **({
        'exercicio': 2030,
        'numero_empenho': '1234',
        'data_empenho': date(2030, 11, 13),
        'valor': Decimal('90.00'),
    } | campos))


def comprovante(numero='P1/2030', **campos):
    return documento('COMPROVANTE_PAGAMENTO', numero, **({
        'data_pagamento': date(2030, 11, 17),
        'valor': Decimal('90.00'),
    } | campos))


def nota(numero='55501', texto='EMPENHO 1234', valor='90.00', **campos):
    return {
        'numero': numero,
        'prestador_cnpj': '00000000000191',
        'data_emissao': date(2030, 11, 14),
        'valor': Decimal(valor),
        'valor_liquido': Decimal(valor) - 4,
        'discriminacao': texto,
    } | campos


def montar(remessas, ipm, vinculos=None, notas_portal=None):
    itens = rota.montar_fluxo(
        remessas, {}, vinculos or {}, HOJE, notas_portal=notas_portal, ipm=ipm
    )
    return {i['cd_remessa']: i for i in itens}


@pytest.mark.parametrize(
    ('documentos', 'notas', 'etapa'),
    [
        ([], [], 'nao_autorizada'),
        ([empenho()], [], 'nfs_autorizada'),
        ([empenho()], [nota()], 'aguardando_recebimento'),
        (
            [empenho(), documento('NFS_E', numero_nfse='9')],
            [],
            'aguardando_recebimento',
        ),
        (
            [empenho(), comprovante()],
            [nota()],
            'recebido_sem_conciliacao',
        ),
        ([comprovante(data_pagamento=None)], [], 'recebido_sem_conciliacao'),
    ],
)
def test_etapa_pelos_documentos_do_spu(documentos, notas, etapa):
    ipm = FluxoIpm(IPM, [relatorio(1)], documentos, notas)
    item = montar([remessa(1)], ipm)[1]
    assert item['situacao_fluxo'] == etapa
    assert item['protocolo']['numero'] == 'P1/2030'
    assert item['protocolo']['criterio'] == 'spu'


def test_remessa_sem_processo_no_spu_aguarda_protocolo():
    ipm = FluxoIpm(IPM, [relatorio(1)])
    assert montar([remessa(2)], ipm)[2]['situacao_fluxo'] == 'protocolo'


def test_item_mostra_empenho_nota_e_pagamento():
    ipm = FluxoIpm(IPM, [relatorio(1)], [empenho(), comprovante()], [nota()])
    item = montar([remessa(1)], ipm)[1]
    assert item['protocolo']['empenho']['numero'] == '1234'
    assert item['protocolo']['comprovante']['data_pagamento'] == date(
        2030, 11, 17
    )
    assert item['nfse']['numero'] == '55501'
    assert item['nfse']['origem'] == 'empenho'
    assert 'discriminacao' not in item['nfse']
    assert item['nota_portal']['pago_desde'] == '2030-11-17'


def test_valor_empenhado_e_rateado_entre_as_remessas_do_processo():
    ipm = FluxoIpm(IPM, [relatorio(1), relatorio(2)], [empenho()], [nota()])
    itens = montar([remessa(1, '60.00'), remessa(2, '40.00')], ipm)
    # 90,00 empenhados de 100,00 cobrados.
    assert itens[1]['nf_rateio']['valor'] == Decimal('54.00')
    assert itens[2]['nf_rateio']['valor'] == Decimal('36.00')


def test_sem_rateio_quando_falta_remessa_do_processo():
    ipm = FluxoIpm(IPM, [relatorio(1), relatorio(2)], [empenho()])
    item = montar([remessa(1, '60.00')], ipm)[1]
    assert item['protocolo']['valor_cobrado'] is None
    assert item['protocolo']['valor_liberado'] is None


def test_vinculo_gravado_vale_mais_que_o_spu():
    vinculos = {1: {
        'protocolo': {
            'id': 7, 'numero': 'P1/2030', 'origem': 'planilha',
            'valor_cobrado': None, 'valor_liberado': None,
            'data_protocolo': None, 'situacao_portal': None,
        },
        'nfse': {
            'numero': '44', 'prestador_cnpj': 'x', 'origem': 'manual',
            'data_emissao': date(2030, 11, 1), 'valor': Decimal('90'),
            'valor_liquido': None,
        },
        'recebimentos': [],
    }}
    ipm = FluxoIpm(IPM, [relatorio(1, 'P2/2030'), relatorio(9)], [empenho()])
    item = montar([remessa(1)], ipm, vinculos)[1]
    assert item['protocolo']['numero'] == 'P1/2030'
    assert item['nfse']['numero'] == '44'
    assert item['protocolo']['data_protocolo'] == date(2030, 9, 10)
    assert item['situacao_fluxo'] == 'aguardando_recebimento'


def test_rateio_conta_a_remessa_que_so_esta_no_vinculo():
    vinculos = {2: {
        'protocolo': {'id': 7, 'numero': 'P1/2030', 'origem': 'planilha'},
        'nfse': None,
        'recebimentos': [],
    }}
    ipm = FluxoIpm(IPM, [relatorio(1)], [empenho()])
    itens = montar([remessa(1, '60.00'), remessa(2, '40.00')], ipm, vinculos)
    for item in itens.values():
        assert item['protocolo']['valor_cobrado'] == Decimal('100.00')
        assert item['protocolo']['valor_liberado'] == Decimal('90.00')


def test_processo_refeito_usa_o_que_tem_empenho():
    antigo = relatorio(1, 'P1/2030', 'FINALIZADO', date(2030, 3, 26))
    novo = relatorio(1, 'P2/2030', 'FINALIZADO', date(2030, 4, 6))
    assert processo_da_remessa([novo, antigo], {})[1] is novo
    situacoes = situacao_dos_processos([empenho('P1/2030')], [])
    assert processo_da_remessa([novo, antigo], situacoes)[1] is antigo
    tramitando = relatorio(1, 'P0/2030', 'TRAMITANDO', date(2030, 1, 1))
    assert processo_da_remessa([antigo, tramitando], {})[1] is tramitando


def test_nota_anexada_vale_mais_que_empenho_digitado_errado():
    docs = [
        empenho('P1/2030', numero_empenho='8128'),
        documento('NFS_E', 'P1/2030', numero_nfse='10'),
        empenho('P2/2030', numero_empenho='8182', valor=Decimal('50')),
    ]
    situacoes = situacao_dos_processos(
        docs, [nota('10', 'EMPENHO 8182', '90.00')]
    )
    assert situacoes['P1/2030']['nota']['numero'] == '10'
    # A nota cita o empenho do P2 por engano: o valor não confere.
    assert situacoes['P2/2030']['nota'] is None


def test_empenho_de_outro_ano_nao_casa():
    antiga = nota(data_emissao=date(2029, 11, 14))
    assert situacao_dos_processos([empenho()], [antiga])['P1/2030'][
        'nota'
    ] is None


@pytest.mark.parametrize(
    ('texto', 'numero'),
    [('EMPENHO 8889', '8889'), ('EMPENHO Nº 205', '205'),
     ('EMEPENHO 3606', '3606'), ('Serviços', None), (None, None)],
)
def test_empenho_da_discriminacao(texto, numero):
    assert empenho_da_discriminacao(texto) == numero


def test_outros_convenios_nao_mudam():
    ipm = FluxoIpm(IPM, [relatorio(1)], [empenho()], [nota()])
    item = montar([remessa(1, convenio=46)], ipm)[1]
    assert item['protocolo'] is None
    assert item['situacao_fluxo'] == 'protocolo'


class Sessao:
    def __init__(self, tabelas):
        self.tabelas = tabelas
        self.consultas = []

    def execute(self, sql, _params=None):
        self.consultas.append(sql)
        linhas = [self.tabelas] if sql is rota.SQL_TABELAS_IPM else []
        mapas = SimpleNamespace(
            first=lambda: linhas[0] if linhas else None, all=lambda: linhas
        )
        return SimpleNamespace(mappings=lambda: mapas, one=lambda: ('x',))


def test_sem_as_tabelas_do_spu_o_fluxo_segue_como_antes():
    sessao = Sessao({'relatorios': False, 'documentos': False})
    ipm = rota.fluxo_ipm(sessao)
    assert rota.SQL_RELATORIOS_IPM not in sessao.consultas
    assert rota.SQL_DOCUMENTOS_IPM not in sessao.consultas
    assert montar([remessa(1)], ipm)[1]['situacao_fluxo'] == 'protocolo'


def test_nova_leitura_do_spu_renova_o_cache():
    antes = rota.versao_dos_dados(Sessao({'leituras': False}))
    depois = rota.versao_dos_dados(Sessao({'leituras': True}))
    assert len(depois) == len(antes) + 1


class SessaoTravada(Sessao):
    desfeito = False

    def execute(self, sql, params=None):
        if sql is rota.SQL_RELATORIOS_IPM:
            raise OperationalError('', {}, Exception('lock timeout'))
        return super().execute(sql, params)

    def rollback(self):
        self.desfeito = True


def test_tabela_travada_usa_a_ultima_leitura(monkeypatch):
    monkeypatch.setattr(rota, '_ultimo_ipm', {})
    sessao = SessaoTravada({'relatorios': True})
    vazio = rota.fluxo_ipm(sessao)
    assert sessao.desfeito
    assert "lock_timeout = '2s'" in str(sessao.consultas[0])
    assert montar([remessa(1)], vazio)[1]['situacao_fluxo'] == 'protocolo'

    boa = rota.fluxo_ipm(Sessao({'relatorios': False}))
    assert rota.fluxo_ipm(SessaoTravada({'relatorios': True})) is boa


def vinculo_com_nota(origem='planilha', recebimentos=()):
    return {1: {
        'protocolo': {'id': 7, 'numero': 'P1/2030', 'origem': 'planilha'},
        'nfse': {
            'numero': '44', 'prestador_cnpj': None, 'origem': origem,
            'data_emissao': date(2030, 11, 1), 'valor': None,
            'valor_liquido': None,
        },
        'recebimentos': list(recebimentos),
    }}


def test_nota_so_da_planilha_nao_vale_sem_documento_no_spu():
    ipm = FluxoIpm(IPM, [relatorio(1)], lidos=['P1/2030'])
    item = montar([remessa(1)], ipm, vinculo_com_nota())[1]
    assert item['situacao_fluxo'] == 'nao_autorizada'
    assert item['nfse'] is None
    assert item['protocolo']['nfse_planilha']['numero'] == '44'
    assert rota._bate_busca(item, '44')


@pytest.mark.parametrize(
    ('origem', 'lidos', 'documentos', 'etapa'),
    [
        # Processo que a DAG não leu: não há como contestar a planilha.
        ('planilha', [], [], 'aguardando_recebimento'),
        ('manual', ['P1/2030'], [], 'aguardando_recebimento'),
        ('planilha', ['P1/2030'], [empenho()], 'aguardando_recebimento'),
        (
            'planilha', ['P1/2030'], [comprovante()],
            'recebido_sem_conciliacao',
        ),
    ],
)
def test_nota_do_vinculo_continua_valendo(origem, lidos, documentos, etapa):
    ipm = FluxoIpm(IPM, [relatorio(1)], documentos, lidos=lidos)
    item = montar([remessa(1)], ipm, vinculo_com_nota(origem))[1]
    assert item['nfse']['numero'] == '44'
    assert item['situacao_fluxo'] == etapa
    assert 'nfse_planilha' not in item['protocolo']


def test_nota_da_planilha_com_recebimento_continua_valendo():
    recebimento = {
        'id': 1, 'data': date(2030, 12, 1), 'valor': Decimal('90.00'),
        'valor_alocado': None, 'historico': 'CREDITO', 'origem': 'planilha',
    }
    ipm = FluxoIpm(IPM, [relatorio(1)], lidos=['P1/2030'])
    item = montar(
        [remessa(1)], ipm, vinculo_com_nota(recebimentos=[recebimento])
    )[1]
    assert item['situacao_fluxo'] == 'recebido'
