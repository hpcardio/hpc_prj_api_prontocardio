from decimal import Decimal

import pytest

from app_prontocardio.services import pdf_recurso_glosa
from app_prontocardio.services.pdf_recurso_glosa import (
    gerar_pdf_recurso_glosa,
    montar_linhas_recurso_glosa,
)

QUANTIDADE_LINHAS_ESPERADA = 2
QUANTIDADE_LINHAS_DUAS_REMESSAS = 4
TAMANHO_MINIMO_PDF = 1000
QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO = 12


def _card_recurso():
    registro = {
        'id': 23261,
        'sn_ativo': 'true',
        'valor_recursado': '520.14',
        'dt_recurso': '2026-08-20',
        'numero_lote': 'LOTE-MAIDA-42',
        'descricao_glosa': 'Solicito análise da glosa.',
    }
    itens = [
        {
            'conta': '22040',
            'nm_paciente': 'Paciente Um',
            'numero_protocolo': '5519206',
            'dt_alta': '2026-04-18T10:00:00',
            'descricao': 'Procedimento individual',
            'qt_lancamento': '1',
            'valor_processado': '520.14',
            'valor_liberado': '400.11',
            'valor_glosa': '120.03',
            'motivo_glosa_descricao': 'Valor acima da tabela',
            'registro_recusa': registro,
        },
        {
            'conta': '22040',
            'nm_paciente': 'Paciente Um',
            'numero_protocolo': '5519206',
            'dt_alta': '2026-04-18T10:00:00',
            'descricao': 'Procedimento individual',
            'qt_lancamento': '1',
            'valor_processado': '1733.82',
            'valor_liberado': '1333.71',
            'valor_glosa': '400.11',
            'motivo_glosa_descricao': 'Valor acima da tabela',
            'registro_recusa': registro,
        },
    ]
    return {
        'cd_remessa': 17971,
        'numero_protocolo': '5519206',
        'processo': {'numero_processo': 'P193251/2026'},
        'pacientes': [{'itens': itens}],
    }


def test_pdf_rateia_recurso_sem_duplicar_itens_desmembrados():
    linhas = montar_linhas_recurso_glosa(_card_recurso())

    assert len(linhas) == QUANTIDADE_LINHAS_ESPERADA
    assert [linha['valor_recurso'] for linha in linhas] == [
        Decimal('120.03'),
        Decimal('400.11'),
    ]
    assert sum(
        linha['valor_recurso'] for linha in linhas
    ) == Decimal('520.14')
    assert {linha['lote'] for linha in linhas} == {'LOTE-MAIDA-42'}
    assert {linha['periodo_producao'] for linha in linhas} == {'04/2026'}


def test_gera_pdf_com_layout_de_recurso():
    conteudo = gerar_pdf_recurso_glosa(_card_recurso())

    assert conteudo.startswith(b'%PDF-')
    assert len(conteudo) > TAMANHO_MINIMO_PDF


def test_pdf_exibe_total_ao_final_da_coluna_valor_recurso(monkeypatch):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)

    gerar_pdf_recurso_glosa(_card_recurso())

    linha_total = tabelas[-1][-1]
    assert linha_total[10].getPlainText() == 'TOTAL'
    assert linha_total[11].getPlainText() == 'R$ 520,14'


def test_pdf_ipm_exibe_layout_com_remessa_sem_lote(monkeypatch):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    card = _card_recurso()
    gerar_pdf_recurso_glosa(card)

    tabela_itens = tabelas[-1]
    assert [celula.getPlainText() for celula in tabela_itens[0]][:4] == [
        'PROCESSOINICIAL', 'REMESSA', 'PACIENTE', 'ATEND.ALTA'
    ]
    assert tabela_itens[1][1].getPlainText() == '5519206'
    assert all(
        celula.getPlainText() != 'LOTE'
        for celula in tabela_itens[0]
    )


def test_pdf_issec_exibe_data_lote_maida_e_data_pagamento(monkeypatch):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    card = _card_recurso()
    card['convenio'] = 'ISSEC'
    registro = card['pacientes'][0]['itens'][0]['registro_recusa']
    registro['dt_pagamento'] = '2026-08-25'
    gerar_pdf_recurso_glosa(card)

    assert 'ISSEC' in tabelas[0][0][0].getPlainText()
    assert tabelas[1][0][2].getPlainText() == 'DATA DO PAGAMENTO'
    assert tabelas[1][1][2].getPlainText() == '25/08/2026'
    tabela_itens = tabelas[-1]
    assert [celula.getPlainText() for celula in tabela_itens[0]][:4] == [
        'PROCESSO', 'PACIENTE', 'DATA', 'LOTE MAIDA'
    ]
    assert tabela_itens[1][3].getPlainText() == 'LOTE-MAIDA-42'


def test_pdf_cafaz_exibe_layout_especifico_sem_remessa_ou_lote(monkeypatch):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    card = _card_recurso()
    card['convenio'] = 'CAFAZ SAÚDE'
    gerar_pdf_recurso_glosa(card)

    assert tabelas[0][0][0].getPlainText() == 'RECURSO DE GLOSA CAFAZ 2026'
    assert len(tabelas[1][0]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabelas[1][0][0].getPlainText() == 'CNPJ'
    assert tabelas[1][0][2].getPlainText() == 'PRESTADOR'
    assert tabelas[1][2][0].getPlainText() == 'PESSOA / FONE / E-MAIL'
    assert tabelas[1][2][6].getPlainText() == 'DATA DO RECURSO'
    assert tabelas[1][2][9].getPlainText() == 'VALOR TOTAL DO RECURSO'
    tabela_itens = tabelas[-1]
    assert [celula.getPlainText() for celula in tabela_itens[0]] == [
        'PROCESSO', 'PACIENTE', 'DATA', 'ITEM GLOSADO',
        'QTDE APRE', 'QTDE GLOSADA', 'VALOR APRES', 'VALOR PAGO',
        'VALOR GLOSADO', 'MOTIVO DA GLOSA', 'VALOR DO RECURSO',
        'JUSTIFICATIVA',
    ]
    assert len(tabela_itens[1]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabela_itens[1][0].getPlainText() == 'P193251/2026'
    assert tabela_itens[1][1].getPlainText() == 'Paciente Um'
    assert tabela_itens[1][2].getPlainText() == '18/04/2026'
    assert tabela_itens[-1][9].getPlainText() == 'TOTAL'
    assert tabela_itens[-1][10].getPlainText() == 'R$ 520,14'


def test_pdf_fusex_exibe_layout_com_numero_da_fatura(monkeypatch):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    card = _card_recurso()
    card['convenio'] = 'FUSEX'
    gerar_pdf_recurso_glosa(card)

    assert tabelas[0][0][0].getPlainText() == 'RECURSO DE GLOSA FUSEX 2026'
    assert len(tabelas[1][0]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabelas[1][0][0].getPlainText() == 'CNPJ'
    assert tabelas[1][0][2].getPlainText() == 'PRESTADOR'
    assert tabelas[1][2][0].getPlainText() == 'PESSOA / FONE / E-MAIL'
    assert tabelas[1][2][6].getPlainText() == 'DATA DO RECURSO'
    assert tabelas[1][2][9].getPlainText() == 'VALOR TOTAL DO RECURSO'
    tabela_itens = tabelas[-1]
    assert [celula.getPlainText() for celula in tabela_itens[0]] == [
        'Nº DA FATURA', 'PACIENTE', 'DATA', 'ITEM GLOSADO',
        'QTDE APRE', 'QTDE GLOSADA', 'VALOR APRES', 'VALOR PAGO',
        'VALOR GLOSADO', 'MOTIVO DA GLOSA', 'VALOR DO RECURSO',
        'JUSTIFICATIVA',
    ]
    assert len(tabela_itens[1]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabela_itens[1][0].getPlainText() == '22040'
    assert tabela_itens[1][1].getPlainText() == 'Paciente Um'
    assert tabela_itens[1][2].getPlainText() == '18/04/2026'
    assert tabela_itens[-1][9].getPlainText() == 'TOTAL'
    assert tabela_itens[-1][10].getPlainText() == 'R$ 520,14'


def test_pdf_fusma_exibe_layout_com_numero_de_controle(monkeypatch):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    card = _card_recurso()
    card['convenio'] = 'FUSMA'
    gerar_pdf_recurso_glosa(card)

    assert tabelas[0][0][0].getPlainText() == 'RECURSO DE GLOSA FUSMA 2026'
    assert len(tabelas[1][0]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabelas[1][0][0].getPlainText() == 'CNPJ'
    assert tabelas[1][0][2].getPlainText() == 'PRESTADOR'
    assert tabelas[1][2][0].getPlainText() == 'PESSOA / FONE / E-MAIL'
    assert tabelas[1][2][6].getPlainText() == 'DATA DO RECURSO'
    assert tabelas[1][2][9].getPlainText() == 'VALOR TOTAL DO RECURSO'
    tabela_itens = tabelas[-1]
    assert [celula.getPlainText() for celula in tabela_itens[0]] == [
        'Nº CONTROLE', 'PACIENTE', 'ATEND. ALTA', 'ITEM GLOSADO',
        'QTDE APRE', 'QTDE GLOSADA', 'VALOR APRES', 'VALOR PAGO',
        'VALOR GLOSADO', 'MOTIVO DA GLOSA', 'VALOR DO RECURSO',
        'JUSTIFICATIVA',
    ]
    assert len(tabela_itens[1]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabela_itens[1][0].getPlainText() == 'P193251/2026'
    assert tabela_itens[1][1].getPlainText() == 'Paciente Um'
    assert tabela_itens[1][2].getPlainText() == '18/04/2026'
    assert tabela_itens[-1][9].getPlainText() == 'TOTAL'
    assert tabela_itens[-1][10].getPlainText() == 'R$ 520,14'


def test_pdf_funsa_exibe_layout_independente_com_periodo_producao(monkeypatch):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    card = _card_recurso()
    card['convenio'] = 'FUNSA'
    card['data_competencia'] = '2026-03-01'
    gerar_pdf_recurso_glosa(card)

    assert tabelas[0][0][0].getPlainText() == 'GLOSAS FUNSA 2026'
    assert len(tabelas[1][0]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabelas[1][0][0].getPlainText() == 'CNPJ'
    assert tabelas[1][0][2].getPlainText() == 'PRESTADOR'
    assert tabelas[1][2][0].getPlainText() == 'PESSOA / FONE / E-MAIL'
    assert tabelas[1][2][6].getPlainText() == 'DATA DO RECURSO'
    assert tabelas[1][2][9].getPlainText() == 'VALOR TOTAL DO RECURSO'
    tabela_itens = tabelas[-1]
    assert [celula.getPlainText() for celula in tabela_itens[0]] == [
        'Nº GAB', 'PACIENTE', 'PERIODO PRODUÇÃO', 'ITEM GLOSADO',
        'QTDE APRE', 'QTDE GLOSADA', 'VALOR APRES', 'VALOR PAGO',
        'VALOR GLOSADO', 'MOTIVO DA GLOSA', 'VALOR RECURSO',
        'JUSTIFICATIVA',
    ]
    assert len(tabela_itens[1]) == QUANTIDADE_COLUNAS_LAYOUT_ESPECIFICO
    assert tabela_itens[1][0].getPlainText() == 'P193251/2026'
    assert tabela_itens[1][1].getPlainText() == 'Paciente Um'
    assert tabela_itens[1][2].getPlainText() == '03/2026'
    assert tabela_itens[-1][9].getPlainText() == 'TOTAL'
    assert tabela_itens[-1][10].getPlainText() == 'R$ 520,14'


@pytest.mark.parametrize('numero_recurso', ['', '2600099999', 'XPTO & 123'])
def test_titulo_issec_usa_processo_recurso_e_preserva_processo_original(
    monkeypatch, numero_recurso
):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kwargs):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kwargs)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    card = _card_recurso()
    card['convenio'] = 'ISSEC'
    card['processo_recurso'] = numero_recurso
    gerar_pdf_recurso_glosa(card)

    assert (
        tabelas[0][0][0].getPlainText().rstrip()
        == (
            'RECURSO DE GLOSA ISSEC 2026/ '
            f'PROCESSO DE RECURSO: {numero_recurso}'
        ).rstrip()
    )
    assert tabelas[-1][1][0].getPlainText() == 'P193251/2026'


def test_lote_continua_opcional_na_montagem_das_linhas():
    card = _card_recurso()

    card['pacientes'][0]['itens'][0]['registro_recusa']['numero_lote'] = None
    linhas = montar_linhas_recurso_glosa(card)
    assert linhas[0]['lote'] == '-'


def test_gera_pdf_consolidando_remessas_do_processo():
    primeira_remessa = _card_recurso()
    segunda_remessa = _card_recurso()
    segunda_remessa['cd_remessa'] = 17972
    segunda_remessa['numero_protocolo'] = '5519207'
    for item in segunda_remessa['pacientes'][0]['itens']:
        item['numero_protocolo'] = '5519207'
        item['registro_recusa'] = {
            **item['registro_recusa'],
            'id': 23262,
        }

    linhas = [
        linha
        for card in (primeira_remessa, segunda_remessa)
        for linha in montar_linhas_recurso_glosa(card)
    ]
    conteudo = gerar_pdf_recurso_glosa(
        [primeira_remessa, segunda_remessa]
    )

    assert len(linhas) == QUANTIDADE_LINHAS_DUAS_REMESSAS
    assert sum(
        linha['valor_recurso'] for linha in linhas
    ) == Decimal('1040.28')
    assert conteudo.startswith(b'%PDF-')


def test_pdf_exige_ao_menos_um_recurso_registrado():
    card = _card_recurso()
    for item in card['pacientes'][0]['itens']:
        item['registro_recusa'] = None

    with pytest.raises(
        ValueError,
        match='processo não possui recursos registrados',
    ):
        gerar_pdf_recurso_glosa(card)


def _cabecalho_pdf(monkeypatch, card, **kwargs):
    tabelas = []
    tabela_original = pdf_recurso_glosa.Table

    def registrar_tabela(dados, *args, **kw):
        tabelas.append(dados)
        return tabela_original(dados, *args, **kw)

    monkeypatch.setattr(pdf_recurso_glosa, 'Table', registrar_tabela)
    gerar_pdf_recurso_glosa(card, **kwargs)
    titulo = tabelas[0][0][0].getPlainText()
    cabecalho = [
        [celula.getPlainText() for celula in linha] for linha in tabelas[1]
    ]
    return titulo, cabecalho


def test_titulo_usa_o_convenio_do_registro_e_nao_ipm_fixo(monkeypatch):
    card = _card_recurso()
    for item in card['pacientes'][0]['itens']:
        item['nm_convenio'] = 'CAMED'

    titulo, _ = _cabecalho_pdf(monkeypatch, card)

    assert titulo.startswith('RECURSO DE GLOSA CAMED ')
    assert 'IPM' not in titulo


def test_cabecalho_usa_cnpj_e_contato_informados(monkeypatch):
    _, cabecalho = _cabecalho_pdf(
        monkeypatch,
        _card_recurso(),
        cnpj_prestador='05.613.278/0001-58',
        contato='Fulana (85) 3466. 3011 | fulana@exemplo.com',
    )

    assert cabecalho[1][0] == '05.613.278/0001-58'
    assert cabecalho[3][0] == 'Fulana (85) 3466. 3011 | fulana@exemplo.com'


def test_contato_do_cabecalho_vem_do_usuario_logado():
    class Usuario:
        nome = 'Beatriz Alves'
        email = 'beatriz@exemplo.com'

    assert pdf_recurso_glosa.contato_recurso_usuario(Usuario()) == (
        'Beatriz Alves (85) 3466. 3011 | beatriz@exemplo.com'
    )
    assert 'Maria' not in pdf_recurso_glosa.contato_recurso_usuario(None)


def test_formata_cnpj_da_empresa():
    assert pdf_recurso_glosa.formatar_cnpj('08711085000128') == (
        '08.711.085/0001-28'
    )
