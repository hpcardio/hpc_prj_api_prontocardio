# ruff: noqa: E501
"""DANFSe (v2.0) da NFS-e recebida, montado com os dados do Emissor Nacional.

No Emissor Nacional o download do DANFSe/XML exige captcha (o portal responde
erro sem ele). A DAG ``extracao_nfse_nacional_recebidas`` lê a tela
"Visualizar" de cada nota e grava tudo em ``nfse_nacional_recebidas.abas``
(aba -> painel -> rótulo -> valor). Este módulo desenha, com esses dados, o
PDF do botão "PDF" da fila no leiaute do DANFSe v2.0 (Documento Auxiliar da
NFS-e): cabeçalho, chave e QR Code de consulta, prestador, tomador, serviço,
tributação municipal, federal e IBS/CBS, totais, informações complementares e
o quadro de cientificação.

As abas seguem dois layouts da tela do portal: o atual (desde 09/12/2026:
cabeçalho "Informações da NFS-e/DPS", abas Pessoas, Serviço e Valores) e o
anterior ("Identificação da NFS-e/DPS", abas NFS-e, Pessoas, Serviço e Outros
Tributos). Cada campo é procurado primeiro no atual.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any
from xml.sax.saxutils import escape

from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

URL_CONSULTA = 'https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave={chave}'

LOCAIS = {
    'nfse': (('cabecalho', 'Informações da NFS-e'), ('cabecalho', 'Identificação da NFS-e')),
    'dps': (('cabecalho', 'Informações da DPS'), ('cabecalho', 'Identificação do DPS')),
    'prestador': (('pessoas', 'Prestador/Fornecedor'), ('pessoas', 'Prestador'), ('nfse', 'Emitente')),
    'tomador': (('pessoas', 'Tomador/Adquirente'), ('pessoas', 'Tomador')),
    'servico': (('servicos', 'Serviço Prestado'),),
    'complementares': (('servicos', 'Informações Complementares'),),
    'issqn': (('valores', 'ISSQN'), ('nfse', 'Tributação Municipal')),
    'federal': (('valores', 'Outros Tributos'), ('tributacao', 'Tributação Federal')),
    'ibscbs': (('valores', 'IBS/CBS'),),
    'totais': (('valores', 'Valores totais da NFS-e'),),
    'aproximados': (('valores', 'Total dos tributos'), ('tributacao', 'Total dos tributos')),
}

_LARGURA, _ALTURA = A4
_MARGEM = 8 * mm
_BORDA = 6 * mm
_UTIL = _LARGURA - 2 * _MARGEM
_COL = _UTIL / 4
_RODAPE = 22 * mm  # quadro de cientificação

_CINZA = colors.HexColor('#ececec')
_LINHA = colors.black

_ROTULO = ParagraphStyle('rotulo', fontName='Helvetica-Bold', fontSize=6.3, leading=7.4)
_VALOR = ParagraphStyle('valor', fontName='Helvetica', fontSize=7.3, leading=8.7)
_SECAO = ParagraphStyle('secao', fontName='Helvetica-Bold', fontSize=6.9, leading=8.4)
_CENTRO = ParagraphStyle('centro', fontName='Helvetica', fontSize=7.4, leading=8.6, alignment=1)
_QR_TEXTO = ParagraphStyle('qr', fontName='Helvetica', fontSize=6.3, leading=7.4)

_PADRAO_TABELA = [
    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
    ('LEFTPADDING', (0, 0), (-1, -1), 2), ('RIGHTPADDING', (0, 0), (-1, -1), 2),
    ('TOPPADDING', (0, 0), (-1, -1), 1.2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.2),
    ('LINEABOVE', (0, 0), (-1, 0), 0.8, _LINHA),
]


# ---------------------------------------------------------------- dados


def _vazio(valor: Any) -> bool:
    return valor is None or str(valor).strip() in ('', '-', 'Não informado')


def _campo(abas: dict, grupo: str, *rotulos: str) -> str | None:
    for secao, painel in LOCAIS[grupo]:
        campos = (abas.get(secao) or {}).get(painel) or {}
        for rotulo in rotulos:
            valor = campos.get(rotulo)
            if not _vazio(valor):
                return str(valor).strip()
    return None


def _sem_codigo(valor: str | None) -> str | None:
    """'1 - Prestador' -> 'Prestador'; '100 - NFS-e Gerada' -> 'NFS-e Gerada'."""
    if not valor:
        return valor
    codigo, separador, descricao = valor.partition(' - ')
    return descricao.strip() if separador and codigo.strip().isdigit() else valor


def _codigo(valor: str | None) -> str | None:
    return valor.split(' - ', 1)[0].strip() if valor else None


def _descricao(valor: str | None) -> str | None:
    return valor.split(' - ', 1)[1].strip() if valor and ' - ' in valor else None


def _dinheiro(valor: str | None) -> Decimal | None:
    if not valor:
        return None
    texto = re.sub(r'[^\d,.-]', '', valor).replace('.', '').replace(',', '.')
    try:
        return Decimal(texto)
    except InvalidOperation:
        return None


def _reais(valor: Decimal | None) -> str:
    if valor is None:
        return '-'
    texto = f'{valor:,.2f}'.replace(',', '_').replace('.', ',').replace('_', '.')
    return f'R$ {texto}'


def _data_hora(valor: str | None, *, com_hora: bool = True) -> str | None:
    """'09/12/2026 às 07:43:57-00:00' -> '09/12/2026 07:43:57'."""
    if not valor:
        return None
    achado = re.match(r'(\d{2}/\d{2}/\d{4})(?:\s+às\s+(\d{2}:\d{2}:\d{2}))?', valor)
    if not achado:
        return valor
    return f'{achado.group(1)} {achado.group(2)}' if com_hora and achado.group(2) else achado.group(1)


def _data(valor: Any) -> str | None:
    if isinstance(valor, datetime | date):
        return f'{valor:%d/%m/%Y}'
    if isinstance(valor, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}.*', valor):
        return f'{valor[8:10]}/{valor[5:7]}/{valor[:4]}'
    return valor or None


def _mes(valor: Any) -> str | None:
    texto = _data(valor)
    return texto[3:] if texto and re.fullmatch(r'\d{2}/\d{2}/\d{4}', texto) else texto


def _documento(valor: str | None) -> str | None:
    digitos = re.sub(r'\D', '', valor or '')
    if len(digitos) == 14:  # noqa: PLR2004
        return f'{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}'
    if len(digitos) == 11:  # noqa: PLR2004
        return f'{digitos[:3]}.{digitos[3:6]}.{digitos[6:9]}-{digitos[9:]}'
    return valor


def _endereco(valor: str | None) -> dict[str, str | None]:
    """'RUA X , 186 /LOJA B , Bairro CENTRO , CEP 60421070 , Fortaleza/CE'."""
    partes = [p.strip() for p in (valor or '').split(' , ') if p.strip()]
    resultado: dict[str, str | None] = {'endereco': None, 'municipio': None, 'cep': None}
    if not partes:
        return resultado
    if re.fullmatch(r'.+/[A-Z]{2}', partes[-1]):
        resultado['municipio'] = partes.pop().replace('/', ' / ')
    cep = next((p for p in partes if p.upper().startswith('CEP ')), None)
    if cep:
        partes.remove(cep)
        digitos = re.sub(r'\D', '', cep)
        resultado['cep'] = f'{digitos[:5]}-{digitos[5:]}' if len(digitos) == 8 else digitos  # noqa: PLR2004
    partes = [re.sub(r'\s*/\s*-*\s*$', '', re.sub(r'^Bairro\s+', '', p)) for p in partes]
    resultado['endereco'] = ', '.join(p for p in partes if p) or None
    return resultado


def _juntar(*partes: str | None, separador: str = ' / ') -> str | None:
    return separador.join(p for p in partes if p) or None


# ---------------------------------------------------------------- desenho


def _p(texto: Any, estilo: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(texto)).replace('\n', '<br/>'), estilo)


def _cel(rotulo: str, valor: Any) -> list:
    return [_p(rotulo, _ROTULO), _p('-' if _vazio(valor) else valor, _VALOR)]


def _bloco(titulo: str | None, linhas: list[list], *, destaque: tuple[int, int] | None = None) -> Table:
    """Seção de 4 colunas. Cada item da linha é uma célula ou ``(célula, colunas)``.

    O título ocupa a primeira célula da primeira linha, com fundo cinza, como
    no DANFSe.
    """
    dados, estilos = [], []
    for indice, linha in enumerate(linhas):
        celulas, coluna = [], 0
        for item in linha:
            celula, largura = item if isinstance(item, tuple) else (item, 1)
            celulas += [celula] + [''] * (largura - 1)
            if largura > 1:
                estilos.append(('SPAN', (coluna, indice), (coluna + largura - 1, indice)))
            coluna += largura
        dados.append(celulas + [''] * (4 - len(celulas)))
    if titulo is not None:
        dados[0][0] = _p(titulo, _SECAO)
        estilos.append(('BACKGROUND', (0, 0), (0, 0), _CINZA))
    if destaque:
        estilos.append(('BACKGROUND', destaque, destaque, _CINZA))
    tabela = Table(dados, colWidths=[_COL] * 4)
    tabela.setStyle(TableStyle([*_PADRAO_TABELA, *estilos]))
    return tabela


def _faixa(texto: str) -> Table:
    tabela = Table([[_p(texto, _CENTRO)]], colWidths=[_UTIL])
    tabela.setStyle(TableStyle([
        ('LINEABOVE', (0, 0), (-1, 0), 0.8, _LINHA),
        ('TOPPADDING', (0, 0), (-1, -1), 0.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
    ]))
    return tabela


def _qr(chave: str, tamanho: float) -> Drawing:
    widget = QrCodeWidget(URL_CONSULTA.format(chave=chave))
    x0, y0, x1, y1 = widget.getBounds()
    desenho = Drawing(tamanho, tamanho, transform=[tamanho / (x1 - x0), 0, 0, tamanho / (y1 - y0), 0, 0])
    desenho.add(widget)
    return desenho


def _situacao(nota: dict, abas: dict) -> str:
    situacao = str(nota.get('situacao_nfse') or '')
    if situacao == 'cancelada':
        return 'NFS-e Cancelada'
    if situacao == 'substituida':
        return 'NFS-e Substituída'
    return _sem_codigo(_campo(abas, 'nfse', 'Situação')) or 'NFS-e Gerada'


def _identificacao(nota: dict, abas: dict, chave: str) -> Table:
    def c(grupo: str, *rotulos: str) -> str | None:
        return _campo(abas, grupo, *rotulos)

    # A tela atual não mostra a competência; a lista do portal só traz MM/AAAA.
    competencia = _data_hora(c('dps', 'Competência'), com_hora=False) or _mes(nota.get('competencia_nfse'))
    qr = [_qr(chave, 23 * mm), Spacer(1, 1), _p(
        'A autenticidade desta NFS-e pode ser verificada pela leitura deste código QR '
        'ou pela consulta da chave de acesso no portal nacional da NFS-e', _QR_TEXTO)] if chave else ''
    dados = [
        [_cel('CHAVE DE ACESSO DA NFS-e', chave or '-'), '', '', qr],
        [_cel('NÚMERO DA NFS-e', c('nfse', 'Número') or nota.get('numero_nfse')),
         _cel('COMPETÊNCIA DA NFS-e', competencia),
         _cel('DATA E HORA DA EMISSÃO DA NFS-e', _data_hora(c('nfse', 'Data de geração'))), ''],
        [_cel('NÚMERO DA DPS', c('dps', 'Número')),
         _cel('SÉRIE DA DPS', c('dps', 'Série')),
         _cel('DATA E HORA DA EMISSÃO DA DPS', _data_hora(c('dps', 'Data de emissão'))), ''],
        [_cel('EMITENTE DA NFS-e', _sem_codigo(c('nfse', 'Emitente'))),
         _cel('SITUAÇÃO DA NFS-e', _situacao(nota, abas)),
         _cel('FINALIDADE', _sem_codigo(c('nfse', 'Finalidade')) or 'NFS-e regular'), ''],
    ]
    tabela = Table(dados, colWidths=[_COL] * 4)
    tabela.setStyle(TableStyle([
        *_PADRAO_TABELA,
        ('SPAN', (0, 0), (2, 0)), ('SPAN', (3, 0), (3, -1)), ('ALIGN', (3, 0), (3, 0), 'CENTER'),
        ('BACKGROUND', (0, 3), (0, 3), _CINZA),
    ]))
    return tabela


def _pessoa(titulo: str, abas: dict, grupo: str, codigo_ibge: str | None, *, prestador: bool) -> Table:
    def c(*rotulos: str) -> str | None:
        return _campo(abas, grupo, *rotulos)

    end = _endereco(c('Endereço do Estabelecimento/Domicílio'))
    linhas = [
        [None, _cel('CNPJ / CPF / NIF', _documento(c('CNPJ', 'CPF', 'NIF'))),
         _cel('Indicador Municipal (Inscrição)', c('Inscrição Municipal')),
         _cel('Telefone', c('Telefone'))],
        [(_cel('Nome / Nome Empresarial', c('Razão Social', 'Nome/Razão Social', 'Nome')), 2),
         _cel('Município / Sigla UF', end['municipio']),
         _cel('Código IBGE / CEP', _juntar(codigo_ibge, end['cep']))],
        [(_cel('Endereço', end['endereco']), 2), (_cel('E-mail', c('Email', 'E-mail')), 2)],
    ]
    if prestador:
        linhas.append([_cel('Simples Nacional na Data de Competência', c('Situação Perante o Simples Nacional')),
                       _cel('Regime de Apuração Tributária pelo SN', c('Regime de Apuração Tributária pelo SN'))])
    return _bloco(titulo, linhas)


def _servico(abas: dict) -> Table:
    def c(*rotulos: str) -> str | None:
        return _campo(abas, 'servico', *rotulos)

    nacional, municipal = c('Código de Tributação Nacional'), c('Código de Tributação Municipal')
    linhas = [
        [None, _cel('Código de Tributação Nacional/Municipal', _juntar(_codigo(nacional), _codigo(municipal))),
         _cel('Código da NBS', _codigo(c('Item da NBS correspondente ao serviço prestado'))),
         _cel('Local da Prestação / Sigla UF / País', _juntar((c('Município') or '').replace('/', ' / '), c('País')))],
    ]
    if _descricao(nacional):
        linhas.append([(_p(_descricao(nacional), _VALOR), 4)])
    linhas.append([(_cel('Descrição do Serviço', c('Descrição do serviço')), 4)])
    return _bloco('SERVIÇO PRESTADO', linhas)


def _municipal(abas: dict) -> Table:
    def c(*rotulos: str) -> str | None:
        return _campo(abas, 'issqn', *rotulos)

    incidencia = _juntar((c('Município de Incidência') or '').replace('/', ' / '), c('País Resultado da Prestação de Serviço'))
    linhas = [[None, _cel('Tipo de Tributação do ISSQN', _sem_codigo(c('Tributação do ISSQN'))),
               (_cel('Município / Sigla UF / País de Incidência do ISSQN', incidencia), 2)]]
    extras = [
        ('Regime Especial de Tributação do ISSQN', _campo(abas, 'prestador', 'Regime Especial de Tributação')),
        ('Tipo de Imunidade do ISSQN', c('Tipo de Imunidade')),
        ('Suspensão da Exigibilidade do ISSQN', c('Suspensão do ISSQN')),
        ('Número Processo Suspensão', c('Número processo suspensão')),
        ('Benefício Municipal', c('Benefício Municipal - BM')),
        ('Total Deduções / Reduções', c('Total Deduções/Reduções', 'Total Ajustes BC ISSQN')),
        ('Desconto Incondicionado', c('Desconto incondicionado')),
        ('Desconto Condicionado', c('Desconto condicionado')),
    ]
    presentes = [(r, v) for r, v in extras if not _vazio(v) and v not in ('Nenhum', 'R$ 0,00')]
    linhas += [[_cel(r, v) for r, v in presentes[i:i + 4]] for i in range(0, len(presentes), 4)]
    linhas.append([
        _cel('BC ISSQN', c('Base de Cálculo')),
        _cel('Alíquota Aplicada', c('Alíquota')),
        _cel('Retenção do ISSQN', _sem_codigo(c('Retenção'))),
        _cel('ISSQN Apurado', c('Valor do ISSQN')),
    ])
    return _bloco('TRIBUTAÇÃO MUNICIPAL (ISSQN)', linhas)


def _federal(abas: dict) -> Table:
    def c(*rotulos: str) -> str | None:
        return _campo(abas, 'federal', *rotulos)

    return _bloco('TRIBUTAÇÃO FEDERAL (EXCETO CBS)', [
        [None, _cel('IRRF', c('IRRF')),
         _cel('Contribuição Previdenciária - Retida', c('Contribuição Previdenciária - Retida')),
         _cel('Contribuições Sociais - Retidas', c('Contribuições Sociais - Retidas'))],
        [_cel('PIS - Débito Apuração Própria', c('PIS - Débito Apuração Própria')),
         _cel('COFINS - Débito Apuração Própria', c('COFINS - Débito Apuração Própria')),
         (_cel('Descrição Contrib. Sociais - Retidas', _sem_codigo(c('Descrição Contribuições Sociais - Retidas'))), 2)],
    ])


def _ibs_cbs(abas: dict) -> Table | None:
    if not any((abas.get(s) or {}).get(p) for s, p in LOCAIS['ibscbs']):
        return None

    def c(*rotulos: str) -> str | None:
        return _campo(abas, 'ibscbs', *rotulos)

    def tres(*valores: str | None) -> str | None:
        return ' / '.join(v or '-' for v in valores) if any(valores) else None

    return _bloco('TRIBUTAÇÃO IBS/CBS', [
        [None, _cel('CST / cClassTrib', tres(_codigo(c('Código de Situação Tributária')), _codigo(c('Código de Classificação Tributária')))),
         (_cel('Indicador de Operação', c('Código indicador da operação')), 2)],
        [_cel('Ajustes da Base de Cálculo', c('Valores de Ajuste BC IBS/CBS')),
         _cel('Base de Cálculo IBS/CBS', c('Base de cálculo para IBS/CBS')),
         _cel('Red. Alíquota IBS UF / IBS Mun / CBS', tres(
             c('Redução Alíquota IBS Estadual'), c('Redução Alíquota IBS Municipal'), c('Redução Alíquota CBS'))),
         _cel('Alíquota - IBS UF / IBS Mun', tres(c('Alíquota IBS Estadual'), c('Alíquota IBS Municipal')))],
        [_cel('Aliq. Efetiva Municipal - IBS', c('Alíquota Efetiva IBS Municipal')),
         _cel('Valor Apurado Municipal - IBS', c('Valor IBS Municipal')),
         _cel('Aliq. Efetiva Estadual - IBS', c('Alíquota Efetiva IBS Estadual')),
         _cel('Valor Apurado Estadual - IBS', c('Valor IBS Estadual'))],
        [_cel('Valor Total Apurado - IBS', c('Valor IBS Total')),
         _cel('Alíquota - CBS', c('Alíquota CBS')),
         _cel('Alíquota Efetiva - CBS', c('Alíquota Efetiva CBS')),
         _cel('Valor Total Apurado - CBS', c('Valor CBS Total'))],
    ])


def _totais(abas: dict) -> Table:
    def iss(*rotulos: str) -> str | None:
        return _campo(abas, 'issqn', *rotulos)

    def fed(rotulo: str) -> Decimal:
        return _dinheiro(_campo(abas, 'federal', rotulo)) or Decimal('0')

    servico = _dinheiro(iss('Valor do Serviço'))
    retido = _codigo(iss('Retenção')) in ('2', '3')  # tomador / intermediário
    iss_retido = (_dinheiro(iss('Valor do ISSQN')) or Decimal('0')) if retido else Decimal('0')
    retencoes = iss_retido + fed('IRRF') + fed('Contribuições Sociais - Retidas') + fed('Contribuição Previdenciária - Retida')
    liquido = _dinheiro(_campo(abas, 'totais', 'Valor Líquido'))
    if liquido is None and servico is not None:
        liquido = servico - (_dinheiro(iss('Desconto incondicionado')) or Decimal('0')) - retencoes
    ibs = _dinheiro(_campo(abas, 'ibscbs', 'Valor IBS Total'))
    cbs = _dinheiro(_campo(abas, 'ibscbs', 'Valor CBS Total'))
    total_ibs_cbs = None if ibs is None and cbs is None else (ibs or Decimal('0')) + (cbs or Decimal('0'))
    total_nota = _dinheiro(_campo(abas, 'totais', 'Valor total NFS-e')) or liquido
    return _bloco('VALOR TOTAL DA NFS-e', [
        [None, _cel('VALOR DA OPERAÇÃO / SERVIÇO', _reais(servico)),
         _cel('Desconto Incondicionado', iss('Desconto incondicionado')),
         _cel('Desconto Condicionado', iss('Desconto condicionado'))],
        [_cel('Total das Retenções (ISSQN / Federais)', _reais(retencoes)),
         _cel('VALOR LÍQUIDO DA NFS-e', _reais(liquido)),
         _cel('Total do IBS/CBS', _reais(total_ibs_cbs)),
         _cel('VALOR LÍQUIDO DA NFS-e + IBS/CBS', _reais(total_nota))],
    ], destaque=(3, 1))


def _complementares(abas: dict) -> Table:
    textos = [_campo(abas, 'complementares', 'Informações complementares')]
    aproximados = {r: _campo(abas, 'aproximados', r) for r in ('Federal', 'Estadual', 'Municipal')}
    if any(aproximados.values()):
        textos.append(
            'Totais aproximados dos Tributos cfe. Lei nº 12.741/2012: '
            f"Federais: {aproximados['Federal'] or 'R$ 0,00'}; "
            f"Estaduais: {aproximados['Estadual'] or 'R$ 0,00'}; "
            f"Municipais: {aproximados['Municipal'] or 'R$ 0,00'}"
        )
    for rotulo in ('Documento de referência',
                   'Número do Pedido, Ordem de Compra, Ordem de Serviço ou Projeto que autorize a prestação do serviço em operações B2B'):
        valor = _campo(abas, 'complementares', rotulo)
        if valor:
            textos.append(f'{rotulo}: {valor}')
    corpo = '\n'.join(t for t in textos if t) or '-'
    return _bloco('INFORMAÇÕES COMPLEMENTARES', [[None], [(_p(corpo, _VALOR), 4)]])


ORIGEM_NFSE_XML_NACIONAL = 'emissor_nacional/'


def nota_nacional_da_nfse_xml(
    arquivo_origem: str | None, xml_campos: str | None, numero_nfse: str | None = None,
) -> dict[str, Any] | None:
    """Linha de ``nfse_xml`` gravada pela DAG do Emissor Nacional -> ``nota``
    de :func:`gerar_pdf_nfse_nacional`. ``None`` para as notas do ISS."""
    origem = str(arquivo_origem or '')
    if not origem.startswith(ORIGEM_NFSE_XML_NACIONAL):
        return None
    try:
        campos = json.loads(xml_campos or '{}')
    except (TypeError, ValueError):
        campos = {}
    if not isinstance(campos, dict):
        campos = {}
    return {
        'abas': campos.get('abas') or {},
        'chave_acesso': campos.get('chave_acesso') or origem[len(ORIGEM_NFSE_XML_NACIONAL):],
        'numero_nfse': numero_nfse,
        'situacao_nfse': campos.get('situacao_nfse') or 'gerada',
    }


def gerar_pdf_nfse_nacional(nota: dict[str, Any], *, gerado_em: datetime | None = None) -> bytes:  # noqa: ARG001, PLR0915
    """``nota``: linha de ``nfse_nacional_recebidas`` (precisa de ``abas``)."""
    abas = nota.get('abas') or {}
    chave = str(nota.get('chave_acesso') or _campo(abas, 'nfse', 'Chave de acesso') or '')
    numero = _campo(abas, 'nfse', 'Número') or str(nota.get('numero_nfse') or '')
    situacao = str(nota.get('situacao_nfse') or '')
    emitente_prestador = _codigo(_campo(abas, 'nfse', 'Emitente')) in (None, '1')
    municipio = _campo(abas, 'nfse', 'Município Emissor')
    ambiente_gerador = _codigo(_campo(abas, 'nfse', 'Ambiente Gerador'))
    tipo_ambiente = chave[7] if len(chave) == 50 else None  # noqa: PLR2004

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=_MARGEM, rightMargin=_MARGEM,
        topMargin=_MARGEM + 13 * mm, bottomMargin=_MARGEM + _RODAPE,
        title=f'DANFSe {numero}', author='Receita Certa',
        subject='DANFSe v2.0 - Documento Auxiliar da NFS-e (dados do Emissor Nacional)',
    )
    historia: list = [
        _identificacao(nota, abas, chave),
        _pessoa('PRESTADOR / FORNECEDOR', abas, 'prestador',
                chave[:7] if emitente_prestador and chave else None, prestador=True),
        _pessoa('TOMADOR / ADQUIRENTE', abas, 'tomador', None, prestador=False),
        _faixa('DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e'),
        _faixa('INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e'),
        _servico(abas),
        _municipal(abas),
        _federal(abas),
    ]
    ibs_cbs = _ibs_cbs(abas)
    if ibs_cbs is not None:
        historia.append(ibs_cbs)
    historia += [_totais(abas), _complementares(abas)]

    def _pagina(canvas, documento):
        canvas.saveState()
        canvas.setLineWidth(0.8)
        canvas.rect(_BORDA, _BORDA, _LARGURA - 2 * _BORDA, _ALTURA - 2 * _BORDA)
        topo = _ALTURA - _MARGEM
        # Logotipo "NFS-e" (texto) e título.
        canvas.setFont('Helvetica-Bold', 22)
        canvas.setFillColor(colors.HexColor('#2e8b57'))
        canvas.drawString(_MARGEM + 2, topo - 9 * mm, 'NFS')
        largura = canvas.stringWidth('NFS', 'Helvetica-Bold', 22)
        canvas.setFillColor(colors.HexColor('#1f5fa8'))
        canvas.drawString(_MARGEM + 2 + largura, topo - 9 * mm, 'e')
        x_texto = _MARGEM + 4 + largura + canvas.stringWidth('e', 'Helvetica-Bold', 22)
        canvas.setFillColor(colors.HexColor('#7a7a7a'))
        canvas.setFont('Helvetica', 7.5)
        canvas.drawString(x_texto, topo - 5.2 * mm, 'Nota Fiscal de')
        canvas.drawString(x_texto, topo - 8.4 * mm, 'Serviço eletrônica')
        canvas.setFillColor(colors.black)
        canvas.setFont('Helvetica-Bold', 10.5)
        canvas.drawCentredString(_LARGURA / 2, topo - 5 * mm, 'DANFSe v2.0')
        canvas.drawCentredString(_LARGURA / 2, topo - 9.2 * mm, 'Documento Auxiliar da NFS-e')
        x = _MARGEM + 3 * _COL
        canvas.setFont('Helvetica', 8.5)
        canvas.drawString(x, topo - 4 * mm, f'Município: {(municipio or "-").replace("/", " - ")}')
        canvas.setFont('Helvetica', 6.5)
        canvas.drawString(x, topo - 7.2 * mm, f'Ambiente Gerador: {ambiente_gerador or "-"}')
        canvas.drawString(x, topo - 10 * mm, f'Tipo de Ambiente: {tipo_ambiente or "-"}')
        # Quadro de cientificação.
        base = _MARGEM + 6 * mm
        canvas.rect(_MARGEM, base, _UTIL, 9 * mm)
        for coluna in (1, 2):
            canvas.line(_MARGEM + coluna * _COL, base, _MARGEM + coluna * _COL, base + 9 * mm)
        canvas.setFont('Helvetica-Bold', 6.3)
        canvas.drawString(_MARGEM + 2, base + 6.5 * mm, 'DATA CIENTIFICAÇÃO:')
        canvas.drawString(_MARGEM + _COL + 2, base + 6.5 * mm, 'IDENTIFICAÇÃO E ASSINATURA')
        canvas.drawString(_MARGEM + 2 * _COL + 2, base + 6.5 * mm, 'Nº NFS-e / CHAVE NFS-e')
        canvas.setFont('Helvetica', 7.4)
        canvas.drawString(_MARGEM + 2 * _COL + 2, base + 3.2 * mm, f'{numero} / {chave}')
        # Origem dos dados, fora do quadro do DANFSe.
        canvas.setFont('Helvetica', 5.8)
        canvas.setFillColor(colors.HexColor('#666666'))
        canvas.drawString(_MARGEM, _BORDA + 1.6 * mm,
                          'Gerado pelo Receita Certa com os dados do Emissor Nacional (tela Visualizar). '
                          'Confira a autenticidade pelo QR Code ou pela chave de acesso.')
        canvas.drawRightString(_LARGURA - _MARGEM, _BORDA + 1.6 * mm, f'Página {documento.page}')
        if situacao in ('cancelada', 'substituida'):
            canvas.setFillColor(colors.Color(0.8, 0, 0, alpha=0.18))
            canvas.setFont('Helvetica-Bold', 62)
            canvas.translate(_LARGURA / 2, _ALTURA / 2)
            canvas.rotate(35)
            canvas.drawCentredString(0, 0, 'CANCELADA' if situacao == 'cancelada' else 'SUBSTITUÍDA')
        canvas.restoreState()

    doc.build(historia, onFirstPage=_pagina, onLaterPages=_pagina)
    return buffer.getvalue()
