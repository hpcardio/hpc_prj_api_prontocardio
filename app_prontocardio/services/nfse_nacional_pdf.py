# ruff: noqa: E501
"""PDF da NFS-e recebida, montado com os dados do Emissor Nacional (nfse.gov.br).

No Emissor Nacional o download do DANFSe/XML exige captcha. A DAG
``extracao_nfse_nacional_recebidas`` lê a tela "Visualizar" de cada nota e
grava tudo em ``nfse_nacional_recebidas.abas`` (aba -> painel -> rótulo ->
valor). Este módulo gera o PDF do botão "PDF" da fila com esses dados, na
mesma ordem da tela do portal: identificação, NFS-e, Pessoas, Serviço, Outros
Tributos e eventos (cancelamento/substituição).
"""

from __future__ import annotations

from datetime import datetime
from io import BytesIO
from typing import Any
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

FUSO = ZoneInfo('America/Fortaleza')

SECOES = (
    ('nfse', 'NFS-e'),
    ('pessoas', 'Pessoas'),
    ('servicos', 'Serviço'),
    ('tributacao', 'Outros Tributos'),
)
# Acima disso o campo ocupa a linha inteira da grade.
VALOR_LONGO = 60
ROTULO_LONGO = 55

SITUACOES = {'gerada': 'NFS-e Gerada', 'cancelada': 'NFS-e CANCELADA', 'substituida': 'NFS-e SUBSTITUÍDA'}

_AZUL = colors.HexColor('#1f3b5a')
_CINZA = colors.HexColor('#f1f4f7')
_BORDA = colors.HexColor('#c8d0d8')

_TITULO = ParagraphStyle('titulo', fontName='Helvetica-Bold', fontSize=14, leading=17, textColor=_AZUL)
_SUB = ParagraphStyle('sub', fontName='Helvetica', fontSize=8, leading=10, textColor=colors.HexColor('#555555'))
_SECAO = ParagraphStyle('secao', fontName='Helvetica-Bold', fontSize=10.5, leading=13, textColor=colors.white)
_PAINEL = ParagraphStyle('painel', fontName='Helvetica-Bold', fontSize=9, leading=11, textColor=_AZUL)
_ROTULO = ParagraphStyle('rotulo', fontName='Helvetica', fontSize=7, leading=8.5, textColor=colors.HexColor('#5b6670'))
_VALOR = ParagraphStyle('valor', fontName='Helvetica', fontSize=8.5, leading=10.5)
_ALERTA = ParagraphStyle('alerta', fontName='Helvetica-Bold', fontSize=12, leading=15, textColor=colors.HexColor('#b00020'))


def _p(texto: Any, estilo: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(texto)).replace('\n', '<br/>'), estilo)


def _vazio(valor: Any) -> bool:
    return valor is None or str(valor).strip() in ('', '-')


def _celula(rotulo: str, valor: str) -> list:
    return [_p(rotulo, _ROTULO), _p(valor, _VALOR)]


def _grade(campos: list[tuple[str, str]], largura: float) -> Table:
    """Campos em duas colunas; textos longos ocupam a linha inteira."""
    linhas, estilos, pendente = [], [], None
    for rotulo, valor in campos:
        longo = len(valor) > VALOR_LONGO or len(rotulo) > ROTULO_LONGO
        if longo:
            if pendente:
                linhas.append([pendente, ''])
                pendente = None
            linhas.append([_celula(rotulo, valor), ''])
            estilos.append(('SPAN', (0, len(linhas) - 1), (1, len(linhas) - 1)))
        elif pendente is None:
            pendente = _celula(rotulo, valor)
        else:
            linhas.append([pendente, _celula(rotulo, valor)])
            pendente = None
    if pendente:
        linhas.append([pendente, ''])
    tabela = Table(linhas, colWidths=[largura / 2, largura / 2])
    tabela.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LINEBELOW', (0, 0), (-1, -1), 0.25, _BORDA),
        ('LEFTPADDING', (0, 0), (-1, -1), 4), ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        *estilos,
    ]))
    return tabela


def _paineis(paineis: dict[str, dict[str, str]], largura: float) -> list:
    blocos = []
    for painel, valores in (paineis or {}).items():
        campos = [(r, str(v)) for r, v in (valores or {}).items() if not _vazio(v)]
        if not campos:
            continue
        blocos.append(KeepTogether([_p(painel, _PAINEL), Spacer(1, 1.5 * mm), _grade(campos, largura), Spacer(1, 3 * mm)]))
    return blocos


def _faixa(texto: str, largura: float) -> Table:
    faixa = Table([[_p(texto, _SECAO)]], colWidths=[largura])
    faixa.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), _AZUL),
                               ('TOPPADDING', (0, 0), (-1, -1), 3), ('BOTTOMPADDING', (0, 0), (-1, -1), 4)]))
    return faixa


def gerar_pdf_nfse_nacional(nota: dict[str, Any], *, gerado_em: datetime | None = None) -> bytes:
    """``nota``: linha de ``nfse_nacional_recebidas`` (precisa de ``abas``)."""
    abas = nota.get('abas') or {}
    buffer = BytesIO()
    margem = 12 * mm
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=margem, rightMargin=margem, topMargin=margem, bottomMargin=14 * mm,
        title=f"NFS-e {nota.get('numero_nfse') or ''}", author='Receita Certa',
        subject='NFS-e recebida - dados do Emissor Nacional',
    )
    largura = A4[0] - 2 * margem
    gerado_em = (gerado_em or datetime.now(FUSO)).astimezone(FUSO)

    resumo = [
        ('Número da NFS-e', nota.get('numero_nfse')),
        ('Situação', SITUACOES.get(str(nota.get('situacao_nfse') or ''), nota.get('situacao_nfse'))),
        ('Prestador', ' - '.join(str(x) for x in (nota.get('prestador_cnpj'), nota.get('prestador_razao_social')) if x)),
        ('Tomador', ' - '.join(str(x) for x in (nota.get('tomador_cnpj'), nota.get('tomador_razao_social')) if x)),
    ]
    historia = [
        _p('NFS-e recebida - Emissor Nacional', _TITULO),
        _p('Dados da tela "Visualizar" do Emissor Nacional (www.nfse.gov.br), lidos pelo Receita Certa. '
           'Não substitui o DANFSe oficial; confira a autenticidade pela chave de acesso no portal.', _SUB),
        Spacer(1, 3 * mm),
    ]
    if str(nota.get('situacao_nfse') or '') in ('cancelada', 'substituida'):
        historia += [_p(SITUACOES[nota['situacao_nfse']], _ALERTA), Spacer(1, 2 * mm)]
    historia += [
        _grade([(r, str(v)) for r, v in resumo if not _vazio(v)], largura),
        Spacer(1, 2 * mm),
        _grade([('Chave de acesso', str(nota.get('chave_acesso') or ''))], largura),
        Spacer(1, 4 * mm),
    ]
    historia += _paineis(abas.get('cabecalho') or {}, largura)
    for chave, titulo in SECOES:
        blocos = _paineis(abas.get(chave) or {}, largura)
        if blocos:
            historia += [_faixa(titulo, largura), Spacer(1, 2.5 * mm), *blocos]
    eventos = [e for e in abas.get('eventos') or [] if isinstance(e, dict)]
    if eventos:
        historia += [_faixa('Eventos', largura), Spacer(1, 2.5 * mm)]
        historia += _paineis({str(e.get('evento') or 'Evento'): e.get('campos') or {} for e in eventos}, largura)

    extraido = nota.get('extraido_em')
    rodape = f"Gerado pelo Receita Certa em {gerado_em:%d/%m/%Y %H:%M}"
    if isinstance(extraido, datetime):
        rodape += f" · dados lidos do portal em {extraido.astimezone(FUSO):%d/%m/%Y %H:%M}"

    def _rodape(canvas, documento):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(colors.HexColor('#666666'))
        canvas.drawString(margem, 7 * mm, rodape)
        canvas.drawRightString(A4[0] - margem, 7 * mm, f"Página {documento.page}")
        canvas.restoreState()

    doc.build(historia, onFirstPage=_rodape, onLaterPages=_rodape)
    return buffer.getvalue()
