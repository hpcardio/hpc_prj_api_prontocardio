# ruff: noqa: E501, PLR2004
"""PDF e fonte das NFS-e recebidas pelo Emissor Nacional (dados fictícios)."""

from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pypdf import PdfReader

from app_prontocardio.routers import contas_pagar_boletos as rota
from app_prontocardio.services.nfse_manuais import FONTE_NFSE_RECEBIDAS
from app_prontocardio.services.nfse_nacional_pdf import gerar_pdf_nfse_nacional

CHAVE = '23044002211222333000181000000000004226121234567890'

ABAS = {
    'cabecalho': {
        'Identificação da NFS-e': {'Chave de acesso': CHAVE, 'Data de geração': '08/12/2026 às 11:11:04-03:00'},
        'Identificação do DPS': {'Número': '12', 'Série': '70000'},
    },
    'nfse': {
        'Emitente': {'Razão Social': 'EMPRESA TESTE LTDA', 'CNPJ': '11.222.333/0001-81', 'Inscrição Municipal': '-'},
        'Tributação Municipal': {'Valor do Serviço': 'R$ 1.000,00', 'Alíquota': '5,00 %', 'Retenção': '2 - Retido pelo Tomador'},
    },
    'pessoas': {'Tomador': {'CNPJ': '11.444.777/0001-61', 'Nome/Razão Social': 'HOSPITAL TESTE LTDA'}},
    'servicos': {'Serviço Prestado': {'Descrição do serviço': 'Plantões médicos de teste ' * 6, 'Município': 'Fortaleza/CE'}},
    'tributacao': {'Tributação Federal': {'IRRF': 'R$ 15,00', 'Contribuições Sociais - Retidas': 'R$ 46,50'}},
    'eventos': [],
}
NACIONAL = {
    'chave_acesso': CHAVE, 'numero_nfse': '42', 'situacao_nfse': 'gerada',
    'prestador_cnpj': '11222333000181', 'prestador_razao_social': 'EMPRESA TESTE LTDA',
    'tomador_cnpj': '11444777000161', 'tomador_razao_social': 'HOSPITAL TESTE LTDA',
    'abas': ABAS, 'extraido_em': datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc),
}


def _texto(pdf: bytes) -> str:
    return ' '.join(p.extract_text() for p in PdfReader(BytesIO(pdf)).pages)


def test_pdf_traz_as_abas_do_emissor_nacional():
    pdf = gerar_pdf_nfse_nacional(NACIONAL, gerado_em=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc))
    texto = _texto(pdf)

    assert pdf.startswith(b'%PDF')
    for trecho in ('NFS-e recebida - Emissor Nacional', CHAVE, 'EMPRESA TESTE LTDA', 'HOSPITAL TESTE LTDA',
                   'NFS-e', 'Pessoas', 'Serviço', 'Outros Tributos', 'R$ 1.000,00', '2 - Retido pelo Tomador',
                   'Plantões médicos de teste', 'R$ 46,50', 'Não substitui o DANFSe oficial'):
        assert trecho in texto, trecho
    assert 'Inscrição Municipal' not in texto  # campos vazios ("-") ficam de fora
    assert 'NFS-e CANCELADA' not in texto


def test_pdf_destaca_nota_cancelada_e_mostra_o_evento():
    abas = {**ABAS, 'eventos': [{'evento': 'Evento de Cancelamento de NFS-e',
                                 'campos': {'Justificativa': 'Erro na emissão', 'Data do Evento': '16/11/2026 às 18:23:24-03:00'}}]}
    texto = _texto(gerar_pdf_nfse_nacional({**NACIONAL, 'situacao_nfse': 'cancelada', 'abas': abas}))

    assert 'NFS-e CANCELADA' in texto
    assert 'Eventos' in texto
    assert 'Erro na emissão' in texto


def test_pdf_sem_abas_nao_quebra():
    assert gerar_pdf_nfse_nacional({'numero_nfse': '1', 'abas': None}).startswith(b'%PDF')


# ------------------------------------------------------------------ endpoint


class FakeResult:
    def __init__(self, linha):
        self.linha = linha

    def mappings(self):
        return self

    def first(self):
        return self.linha

    def scalar_one(self):
        return self.linha


class FakeSession:
    def __init__(self, nacional=None, manual=None):
        self.nacional, self.manual, self.executados = nacional, manual, []

    def execute(self, sql, params=None):
        texto = str(sql)
        self.executados.append((texto, params))
        if 'FROM api_prontocardio.nfse_nacional_recebidas' in texto and 'abas' in texto:
            return FakeResult(self.nacional)
        if 'contas_pagar_nfse_manuais WHERE id' in texto:
            return FakeResult(self.manual)
        return FakeResult(None)

    def commit(self):
        pass


def _usuario():
    return SimpleNamespace(id=7, perfil='usuario', telas_permitidas=[])


def test_botao_pdf_gera_com_os_dados_do_emissor_nacional_sem_ir_ao_iss(monkeypatch):
    monkeypatch.setattr(rota, '_nfse_completa', lambda *a: {'origem_nfse': 'nacional', 'nfse_manual_id': None})

    def iss(*a):
        raise AssertionError('nota do Emissor Nacional não deve ir ao ISS Fortaleza')
    monkeypatch.setattr(rota, 'baixar_pdf_oficial', iss)
    session = FakeSession(nacional=NACIONAL)

    resposta = rota.baixar_pdf_nfse('11.222.333/0001-81', '42', _usuario(), session, None)

    assert resposta.body.startswith(b'%PDF')
    assert resposta.headers['x-nfse-origem'] == 'nacional'
    assert 'inline; filename="nfse-11222333000181-42.pdf"' in resposta.headers['content-disposition']
    assert session.executados[0][1] == {'cnpj': '11222333000181', 'numero': '42'}
    assert not any('contas_pagar_nfse_pdf' in s for s, _ in session.executados)  # nada de cópia do ISS


def test_nota_que_so_existe_no_iss_continua_com_o_pdf_do_iss(monkeypatch):
    monkeypatch.setattr(rota, '_nfse_completa', lambda *a: {'origem_nfse': 'iss', 'codigo_verificacao_nfse': 'ABC',
                                                           'prestador_inscricao_municipal': '123'})
    monkeypatch.setattr(rota, 'baixar_pdf_oficial', lambda *a: b'%PDF-iss')
    resposta = rota.baixar_pdf_nfse('11222333000181', '42', _usuario(), FakeSession(), None)
    assert resposta.body == b'%PDF-iss'
    assert resposta.headers['x-nfse-origem'] == 'iss'


def test_botao_pdf_da_nota_cadastrada_por_pdf_continua_entregando_o_arquivo(monkeypatch):
    monkeypatch.setattr(rota, '_nfse_completa', lambda *a: {'origem_nfse': 'pdf', 'nfse_manual_id': 41})
    resposta = rota.baixar_pdf_nfse('11222333000181', '42', _usuario(), FakeSession(manual=memoryview(b'%PDF-enviado')), None)

    assert resposta.body == b'%PDF-enviado'
    assert resposta.headers['x-nfse-origem'] == 'cadastro'


def test_botao_pdf_sem_dados_nacionais_responde_404(monkeypatch):
    monkeypatch.setattr(rota, '_nfse_completa', lambda *a: {'origem_nfse': 'nacional', 'nfse_manual_id': None})
    with pytest.raises(HTTPException) as erro:
        rota.baixar_pdf_nfse('11222333000181', '42', _usuario(), FakeSession(), None)
    assert erro.value.status_code == 404


def test_xml_do_emissor_nacional_indisponivel_orienta_o_pdf(monkeypatch):
    monkeypatch.setattr(rota, '_nfse_completa', lambda *a: {'origem_nfse': 'nacional', 'xml_documento': None})
    with pytest.raises(HTTPException) as erro:
        rota.baixar_xml_nfse('11222333000181', '42', _usuario(), FakeSession(), None)
    assert erro.value.status_code == 404
    assert 'captcha' in erro.value.detail
    assert 'PDF' in erro.value.detail


def test_espelho_usa_a_chave_de_acesso_do_emissor_nacional(monkeypatch):
    monkeypatch.setattr(rota, '_nfse_completa', lambda *a: {
        'origem_nfse': 'nacional', 'nfse_manual_id': None, 'data_hora': datetime(2026, 12, 8, 14, 11, tzinfo=timezone.utc),
        'xml_campos': '{"nfse_infnfse_chaveacesso": "%s", "nfse_infnfse_identificacaorps_numero": "12"}' % CHAVE,
        'xml_documento': None, 'chave_acesso': CHAVE,
    })
    monkeypatch.setattr(rota, 'status_da_nota', lambda *a: 'NORMAL')
    nota = rota.ver_nfse('11222333000181', '42', _usuario(), FakeSession(), None)
    assert nota['chave_acesso'] == CHAVE
    assert nota['rps_numero'] == '12'
    assert nota['origem_nfse'] == 'nacional'
    assert nota['status_nfse'] == 'NORMAL'


# --------------------------------------------------------------------- fonte


def test_fonte_converte_formatos_do_emissor_nacional_para_os_da_fila():
    assert '(aliquota / 100)::text AS aliquota' in FONTE_NFSE_RECEBIDAS
    assert "NULLIF(ltrim(left(codigo_item_lista_servico, 4), '0'), '') AS codigo_item_lista_servico" in FONTE_NFSE_RECEBIDAS
    assert "WHEN 'cancelada' THEN 'CANCELADA'" in FONTE_NFSE_RECEBIDAS
    assert "WHEN 'substituida' THEN 'SUBSTITUIDA'" in FONTE_NFSE_RECEBIDAS
    assert 'extraido_em AS situacao_consultada_em' in FONTE_NFSE_RECEBIDAS


def test_iss_fortaleza_so_complementa_o_que_nao_esta_no_emissor_nacional():
    nacional = FONTE_NFSE_RECEBIDAS.index('FROM api_prontocardio.nfse_nacional_recebidas UNION ALL')
    iss = FONTE_NFSE_RECEBIDAS.index('FROM api_prontocardio.nfse_xml_tomador t WHERE NOT EXISTS')
    assert nacional < iss
    assert "x.prestador_cnpj = regexp_replace(t.prestador_cnpj, '\\D', '', 'g') AND x.numero_nfse = t.numero_nfse" in FONTE_NFSE_RECEBIDAS
    assert "'iss'::text AS origem_nfse" in FONTE_NFSE_RECEBIDAS
    assert 'nfse_xml_tomador_situacao s' in FONTE_NFSE_RECEBIDAS  # situação do ISS para a nota só do ISS


def test_nota_cadastrada_por_pdf_que_chegou_pelo_emissor_nacional_aparece_uma_vez():
    assert 'AND NOT EXISTS (SELECT 1 FROM api_prontocardio.nfse_nacional_recebidas x' in FONTE_NFSE_RECEBIDAS
    assert 'x.prestador_cnpj = m.prestador_cnpj AND x.numero_nfse = m.numero_nfse' in FONTE_NFSE_RECEBIDAS
    assert 'OR x.chave_acesso = m.chave_acesso' in FONTE_NFSE_RECEBIDAS
