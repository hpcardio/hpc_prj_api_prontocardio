from collections import defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from sqlalchemy import select

from app_prontocardio.models import (
    EmpresaEmissora,
    PrazoRecursoConvenio,
    ProcessoRecursoGlosa,
)

CENTAVOS = Decimal('0.01')
TAMANHO_COMPETENCIA = 7
FUNDO_CABECALHO = colors.HexColor('#ffff99')
CNPJ_PRESTADOR = '08.711.085/0001-28'
NOME_PRESTADOR = 'HOSPITAL PRONTOCARDIO'
FONE_FATURAMENTO = '(85) 3466. 3011'
CONTATO_FATURAMENTO = (
    f'Faturamento {FONE_FATURAMENTO} | faturamento.pronto@gmail.com'
)
TAMANHO_CNPJ = 14


def formatar_cnpj(valor) -> str:
    digitos = ''.join(c for c in str(valor or '') if c.isdigit())
    if len(digitos) != TAMANHO_CNPJ:
        return str(valor or '').strip()
    return (
        f'{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/'
        f'{digitos[8:12]}-{digitos[12:]}'
    )


def contato_recurso_usuario(usuario) -> str:
    """PESSOA / FONE / E-MAIL do cabeçalho: quem está logado gerando o PDF."""
    nome = str(getattr(usuario, 'nome', '') or '').strip()
    email = str(getattr(usuario, 'email', '') or '').strip()
    if not nome and not email:
        return CONTATO_FATURAMENTO
    partes = [f'{nome} {FONE_FATURAMENTO}'.strip()]
    if email:
        partes.append(email)
    return ' | '.join(partes)


def _chave_convenio(valor) -> str:
    return ' '.join(str(valor or '').split()).casefold()


def cnpj_recurso_convenio(session, cards: list[dict]) -> str:
    """CNPJ do cabeçalho conforme a Configuração por Convênio.

    Usa o convênio do primeiro item (o mesmo que define o layout do PDF),
    casando pelo código do convênio e, na falta dele, pelo nome. Sem empresa
    configurada, mantém o CNPJ padrão do hospital.
    """
    itens = [
        item
        for card in cards
        for paciente in card.get('pacientes') or []
        for item in paciente.get('itens') or []
    ]
    primeiro = itens[0] if itens else {}
    card = cards[0] if cards else {}
    cd_convenio = primeiro.get('cd_convenio') or card.get('cd_convenio')
    nome = primeiro.get('nm_convenio') or card.get('convenio')
    linhas = session.execute(
        select(
            PrazoRecursoConvenio.cd_convenio,
            PrazoRecursoConvenio.convenio,
            EmpresaEmissora.cnpj,
        ).join(
            EmpresaEmissora,
            EmpresaEmissora.id == PrazoRecursoConvenio.empresa_emissora_id,
        )
    ).all()
    por_codigo = {cd: cnpj for cd, _, cnpj in linhas}
    por_nome = {_chave_convenio(conv): cnpj for _, conv, cnpj in linhas}
    cnpj = None
    if cd_convenio is not None:
        try:
            cnpj = por_codigo.get(int(cd_convenio))
        except (TypeError, ValueError):
            cnpj = None
    if cnpj is None and nome:
        cnpj = por_nome.get(_chave_convenio(nome))
    return formatar_cnpj(cnpj) if cnpj else CNPJ_PRESTADOR


def preencher_processo_recurso_issec(session, cards: list[dict]) -> None:
    """Usa o cadastro da tela Recursos, inclusive para PDFs da Triagem."""
    cards_issec = [
        card
        for card in cards
        if 'ISSEC' in str(card.get('convenio') or '').upper()
    ]
    chaves = {
        str((card.get('processo') or {}).get('numero_processo') or '')
        .strip()
        .casefold()
        for card in cards_issec
    }
    if not chaves:
        return
    cadastros = {
        cadastro.processo_original_normalizado: cadastro.processo_recurso
        for cadastro in session.scalars(
            select(ProcessoRecursoGlosa).where(
                ProcessoRecursoGlosa.processo_original_normalizado.in_(chaves)
            )
        )
    }
    for card in cards_issec:
        chave = (
            str((card.get('processo') or {}).get('numero_processo') or '')
            .strip()
            .casefold()
        )
        card['processo_recurso'] = cadastros.get(chave) or ''


def _valor(objeto, campo: str, padrao=None):
    if isinstance(objeto, dict):
        return objeto.get(campo, padrao)
    return getattr(objeto, campo, padrao)


def _money(valor) -> Decimal:
    if valor in (None, ''):
        return Decimal('0.00')
    try:
        return Decimal(str(valor)).quantize(CENTAVOS, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal('0.00')


def _data(valor) -> date | None:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    if valor:
        try:
            return date.fromisoformat(str(valor)[:10])
        except ValueError:
            return None
    return None


def _formatar_data(valor) -> str:
    data = _data(valor)
    return data.strftime('%d/%m/%Y') if data else '-'


def _formatar_competencia(valor) -> str:
    data = _data(valor)
    if data:
        return data.strftime('%m/%Y')
    texto = str(valor or '').strip()
    if (
        len(texto) == TAMANHO_COMPETENCIA
        and texto[2] == '/'
        and texto.replace('/', '').isdigit()
    ):
        return texto
    return '-'


def _formatar_decimal(valor) -> str:
    numero = Decimal(str(valor or 0))
    if numero == numero.to_integral():
        return str(int(numero))
    return f'{numero:.2f}'.replace('.', ',')


def _formatar_reais(valor) -> str:
    numero = _money(valor)
    formatado = f'{numero:,.2f}'.replace(',', '_').replace('.', ',')
    return f'R$ {formatado.replace("_", ".")}'


def _ratear_valores_recurso(
    itens: list[dict],
) -> list[tuple[dict, object, Decimal]]:
    grupos: dict[object, list[tuple[dict, object]]] = defaultdict(list)
    for item in itens:
        registro = item.get('registro_recusa')
        if not registro or _valor(registro, 'sn_ativo', 'true') != 'true':
            continue
        registro_id = _valor(registro, 'id')
        chave = (
            ('registro', registro_id)
            if registro_id
            else ('objeto', id(registro))
        )
        grupos[chave].append((item, registro))

    resultado = []
    for grupo in grupos.values():
        total_glosado = sum(
            (_money(item.get('valor_glosa')) for item, _ in grupo),
            Decimal('0.00'),
        )
        total_recurso = min(
            _money(_valor(grupo[0][1], 'valor_recursado')),
            total_glosado,
        )
        restante = total_recurso
        for indice, (item, registro) in enumerate(grupo):
            valor_glosa = _money(item.get('valor_glosa'))
            if total_glosado <= 0:
                valor_recurso = Decimal('0.00')
            elif indice == len(grupo) - 1:
                valor_recurso = min(valor_glosa, restante)
            else:
                valor_recurso = min(
                    valor_glosa,
                    _money(total_recurso * valor_glosa / total_glosado),
                )
            restante -= valor_recurso
            if valor_recurso > 0:
                resultado.append((item, registro, valor_recurso))
    return resultado


def montar_linhas_recurso_glosa(card: dict) -> list[dict]:
    itens = [
        item
        for paciente in card.get('pacientes') or []
        for item in paciente.get('itens') or []
    ]
    linhas = []
    processo = _valor(card.get('processo') or {}, 'numero_processo', '-')
    protocolo_card = card.get('numero_protocolo')
    for item, registro, valor_recurso in _ratear_valores_recurso(itens):
        linhas.append(
            {
                'processo_inicial': processo or '-',
                'numero_fatura': (
                    item.get('numero_fatura')
                    or item.get('nr_fatura')
                    or item.get('conta')
                    or item.get('cd_reg')
                    or '-'
                ),
                'convenio': (
                    item.get('nm_convenio')
                    or card.get('convenio')
                    or 'IPM'
                ),
                'remessa': (
                    item.get('numero_protocolo')
                    or protocolo_card
                    or card.get('cd_remessa')
                    or '-'
                ),
                'lote': (
                    str(_valor(registro, 'numero_lote', '') or '').strip()
                    or str(item.get('numero_lote') or '').strip()
                    or '-'
                ),
                'paciente': item.get('nm_paciente') or '-',
                'periodo_producao': _formatar_competencia(
                    item.get('dt_competencia')
                    or card.get('data_competencia')
                    or item.get('dt_atendimento')
                    or item.get('dt_alta')
                ),
                'atend_alta': _formatar_data(
                    item.get('dt_alta') or item.get('dt_atendimento')
                ),
                'item_glosado': item.get('descricao') or '-',
                'qtde_apre': _formatar_decimal(item.get('qt_lancamento') or 0),
                'qtde_glosada': _formatar_decimal(
                    item.get('qtd_glosada') or item.get('qt_lancamento') or 0
                ),
                'valor_apres': _money(item.get('valor_processado')),
                'valor_pago': _money(item.get('valor_liberado')),
                'valor_glosado': _money(item.get('valor_glosa')),
                'motivo_glosa': item.get('motivo_glosa_descricao') or '-',
                'valor_recurso': valor_recurso,
                'justificativa': (
                    str(_valor(registro, 'descricao_glosa', '') or '').strip()
                    or str(
                        _valor(
                            registro,
                            'descricao_recurso_agrupada',
                            '',
                        )
                        or ''
                    ).strip()
                    or str(
                        _valor(registro, 'descricao_glosa_agrupada', '') or ''
                    ).strip()
                    or '-'
                ),
                'data_recurso': _data(_valor(registro, 'dt_recurso')),
                'data_pagamento': _data(_valor(registro, 'dt_pagamento')),
            }
        )
    return linhas


def _paragrafo(valor, estilo: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(valor or '-')).replace('\n', '<br/>'), estilo)


def gerar_pdf_recurso_glosa(
    cards: dict | list[dict],
    *,
    cnpj_prestador: str | None = None,
    contato: str | None = None,
) -> bytes:
    cards_processo = cards if isinstance(cards, list) else [cards]
    linhas = [
        linha
        for card in cards_processo
        for linha in montar_linhas_recurso_glosa(card)
    ]
    if not linhas:
        raise ValueError('O processo não possui recursos registrados.')

    datas_recurso = [
        linha['data_recurso']
        for linha in linhas
        if linha['data_recurso']
    ]
    data_recurso = max(datas_recurso) if datas_recurso else date.today()
    convenio = str(linhas[0].get('convenio') or 'IPM').strip().upper()
    is_issec, is_cafaz, is_fusex, is_fusma, is_funsa = (
        nome_convenio in convenio
        for nome_convenio in (
            'ISSEC', 'CAFAZ', 'FUSEX', 'FUSMA', 'FUNSA'
        )
    )
    is_layout_12_colunas = is_cafaz or is_fusex or is_fusma or is_funsa
    processo_recurso = str(
        cards_processo[0].get('processo_recurso') or ''
    ).strip()
    datas_pagamento = [
        linha['data_pagamento']
        for linha in linhas
        if linha['data_pagamento']
    ]
    data_pagamento = max(datas_pagamento) if datas_pagamento else None
    total_recurso = sum(
        (linha['valor_recurso'] for linha in linhas),
        Decimal('0.00'),
    )

    buffer = BytesIO()
    pagina = landscape(A4)
    largura_util = pagina[0] - 10 * mm
    documento = SimpleDocTemplate(
        buffer,
        pagesize=pagina,
        leftMargin=5 * mm,
        rightMargin=5 * mm,
        topMargin=5 * mm,
        bottomMargin=5 * mm,
        title=(
            'Recurso de Glosa ISSEC'
            if is_issec
            else 'Glosas FUNSA'
            if is_funsa
            else 'Recurso de Glosa FUSMA'
            if is_fusma
            else 'Recurso de Glosa FUSEX'
            if is_fusex
            else 'Recurso de Glosa CAFAZ'
            if is_cafaz
            else f'Recurso de Glosa {convenio}'
        ),
        author=NOME_PRESTADOR,
    )
    estilo = ParagraphStyle(
        'celula',
        fontName='Helvetica',
        fontSize=6.2,
        leading=7.2,
        alignment=TA_CENTER,
        textColor=colors.black,
        splitLongWords=True,
    )
    estilo_negrito = ParagraphStyle(
        'celula-negrito',
        parent=estilo,
        fontName='Helvetica-Bold',
    )
    estilo_titulo = ParagraphStyle(
        'titulo',
        parent=estilo_negrito,
        fontSize=8,
        leading=9,
    )
    tabela_titulo = Table(
        [[
            _paragrafo(
                (
                    f'RECURSO DE GLOSA ISSEC {data_recurso.year}/ '
                    f'PROCESSO DE RECURSO: {processo_recurso}'
                    if is_issec
                    else f'GLOSAS FUNSA {data_recurso.year}'
                    if is_funsa
                    else f'RECURSO DE GLOSA FUSMA {data_recurso.year}'
                    if is_fusma
                    else f'RECURSO DE GLOSA FUSEX {data_recurso.year}'
                    if is_fusex
                    else f'RECURSO DE GLOSA CAFAZ {data_recurso.year}'
                    if is_cafaz
                    else f'RECURSO DE GLOSA {convenio} {data_recurso.year}'
                ),
                estilo_titulo,
            )
        ]],
        colWidths=[largura_util],
    )
    tabela_titulo.setStyle(
        TableStyle(
            [
                ('GRID', (0, 0), (-1, -1), 0.7, colors.black),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ]
        )
    )
    if is_layout_12_colunas:
        vazio = _paragrafo('', estilo)
        cabecalho = Table(
            [
                [
                    _paragrafo('CNPJ', estilo_negrito), vazio,
                    _paragrafo('PRESTADOR', estilo_negrito),
                    vazio, vazio, vazio, vazio, vazio, vazio,
                    vazio, vazio, vazio,
                ],
                [
                    _paragrafo(cnpj_prestador or CNPJ_PRESTADOR, estilo),
                    vazio,
                    _paragrafo(NOME_PRESTADOR, estilo),
                    vazio, vazio, vazio, vazio, vazio, vazio,
                    vazio, vazio, vazio,
                ],
                [
                    _paragrafo('PESSOA / FONE / E-MAIL', estilo_negrito),
                    vazio, vazio, vazio, vazio, vazio,
                    _paragrafo('DATA DO RECURSO', estilo_negrito),
                    vazio, vazio,
                    _paragrafo(
                        'VALOR TOTAL DO RECURSO',
                        estilo_negrito,
                    ),
                    vazio, vazio,
                ],
                [
                    _paragrafo(contato or CONTATO_FATURAMENTO, estilo),
                    vazio, vazio, vazio, vazio, vazio,
                    _paragrafo(_formatar_data(data_recurso), estilo),
                    vazio, vazio,
                    _paragrafo(
                        _formatar_reais(total_recurso),
                        estilo_negrito,
                    ),
                    vazio, vazio,
                ],
            ],
            colWidths=[largura_util / 12] * 12,
        )
        spans_cabecalho = [
            ('SPAN', (0, 0), (1, 0)),
            ('SPAN', (2, 0), (8, 0)),
            ('SPAN', (9, 0), (11, 0)),
            ('SPAN', (0, 1), (1, 1)),
            ('SPAN', (2, 1), (8, 1)),
            ('SPAN', (9, 1), (11, 1)),
            ('SPAN', (0, 2), (5, 2)),
            ('SPAN', (6, 2), (8, 2)),
            ('SPAN', (9, 2), (11, 2)),
            ('SPAN', (0, 3), (5, 3)),
            ('SPAN', (6, 3), (8, 3)),
            ('SPAN', (9, 3), (11, 3)),
        ]
    else:
        cabecalho = Table(
            [
                [
                    _paragrafo('CNPJ', estilo_negrito),
                    _paragrafo('PRESTADOR', estilo_negrito),
                    _paragrafo(
                        'DATA DO PAGAMENTO' if is_issec else '',
                        estilo_negrito,
                    ),
                ],
                [
                    _paragrafo(cnpj_prestador or CNPJ_PRESTADOR, estilo),
                    _paragrafo(NOME_PRESTADOR, estilo),
                    _paragrafo(
                        _formatar_data(data_pagamento) if is_issec else '',
                        estilo,
                    ),
                ],
                [
                    _paragrafo('PESSOA / FONE / E-MAIL', estilo_negrito),
                    _paragrafo('DATA DO RECURSO', estilo_negrito),
                    _paragrafo(
                        'VALOR TOTAL DO RECURSO',
                        estilo_negrito,
                    ),
                ],
                [
                    _paragrafo(contato or CONTATO_FATURAMENTO, estilo),
                    _paragrafo(_formatar_data(data_recurso), estilo),
                    _paragrafo(
                        _formatar_reais(total_recurso),
                        estilo_negrito,
                    ),
                ],
            ],
            colWidths=[
                largura_util * 0.52,
                largura_util * 0.24,
                largura_util * 0.24,
            ],
        )
        spans_cabecalho = []
    cabecalho.setStyle(
        TableStyle(
            [
                ('GRID', (0, 0), (-1, -1), 0.7, colors.black),
                ('BACKGROUND', (0, 0), (-1, 0), FUNDO_CABECALHO),
                ('BACKGROUND', (0, 2), (-1, 2), FUNDO_CABECALHO),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                *spans_cabecalho,
            ]
        )
    )

    if is_issec:
        titulos = (
            'PROCESSO', 'PACIENTE', 'DATA', 'LOTE MAIDA',
            'ITEM GLOSADO', 'QTDE APRE', 'QTDE GLOSADA',
            'VALOR APRES', 'VALOR PAGO', 'VALOR GLOSADO',
            'MOTIVO DA GLOSA', 'VALOR DO RECURSO', 'JUSTIFICATIVA',
        )
    elif is_layout_12_colunas:
        titulos = (
            (
                'Nº GAB'
                if is_funsa
                else 'Nº CONTROLE'
                if is_fusma
                else 'Nº DA FATURA'
                if is_fusex
                else 'PROCESSO'
            ),
            'PACIENTE',
            (
                'PERIODO PRODUÇÃO'
                if is_funsa
                else 'ATEND. ALTA' if is_fusma else 'DATA'
            ),
            'ITEM GLOSADO',
            'QTDE APRE', 'QTDE GLOSADA', 'VALOR APRES',
            'VALOR PAGO', 'VALOR GLOSADO', 'MOTIVO DA GLOSA',
            'VALOR RECURSO' if is_funsa else 'VALOR DO RECURSO',
            'JUSTIFICATIVA',
        )
    else:
        titulos = (
            'PROCESSO<br/>INICIAL', 'REMESSA', 'PACIENTE',
            'ATEND.<br/>ALTA', 'ITEM GLOSADO', 'QTDE<br/>APRE',
            'QTDE<br/>GLOSADA', 'VALOR<br/>APRES', 'VALOR<br/>PAGO',
            'VALOR<br/>GLOSADO', 'MOTIVO DA GLOSA',
            'VALOR DO<br/>RECURSO', 'JUSTIFICATIVA',
        )
    dados = [[Paragraph(titulo, estilo_negrito) for titulo in titulos]]
    for linha in linhas:
        if is_issec:
            identificacao = [
                _paragrafo(linha['processo_inicial'], estilo),
                _paragrafo(linha['paciente'], estilo),
                _paragrafo(linha['atend_alta'], estilo),
                _paragrafo(linha['lote'], estilo),
            ]
        elif is_layout_12_colunas:
            identificacao = [
                _paragrafo(
                    linha['numero_fatura']
                    if is_fusex
                    else linha['processo_inicial'],
                    estilo,
                ),
                _paragrafo(linha['paciente'], estilo),
                _paragrafo(
                    linha['periodo_producao']
                    if is_funsa
                    else linha['atend_alta'],
                    estilo,
                ),
            ]
        else:
            identificacao = [
                _paragrafo(linha['processo_inicial'], estilo),
                _paragrafo(linha['remessa'], estilo),
                _paragrafo(linha['paciente'], estilo),
                _paragrafo(linha['atend_alta'], estilo),
            ]
        dados.append(
            [
                *identificacao,
                _paragrafo(linha['item_glosado'], estilo),
                _paragrafo(linha['qtde_apre'], estilo),
                _paragrafo(linha['qtde_glosada'], estilo),
                _paragrafo(_formatar_reais(linha['valor_apres']), estilo),
                _paragrafo(_formatar_reais(linha['valor_pago']), estilo),
                _paragrafo(_formatar_reais(linha['valor_glosado']), estilo),
                _paragrafo(linha['motivo_glosa'], estilo),
                _paragrafo(_formatar_reais(linha['valor_recurso']), estilo),
                _paragrafo(linha['justificativa'], estilo),
            ]
        )
    indice_motivo = 9 if is_layout_12_colunas else 10
    dados.append([
        *([''] * indice_motivo),
        _paragrafo('TOTAL', estilo_negrito),
        _paragrafo(_formatar_reais(total_recurso), estilo_negrito),
        '',
    ])
    larguras = [
        largura_util * proporcao
        for proporcao in (
            (
                0.07, 0.09, 0.065, 0.07, 0.15, 0.05, 0.055,
                0.065, 0.06, 0.065, 0.09, 0.065, 0.105,
            )
            if is_issec
            else (
                0.075, 0.095, 0.065, 0.16, 0.05, 0.06,
                0.07, 0.065, 0.07, 0.105, 0.075, 0.11,
            )
            if is_layout_12_colunas
            else (
                0.07, 0.065, 0.095, 0.065, 0.14, 0.045, 0.055,
                0.065, 0.06, 0.065, 0.105, 0.065, 0.10,
            )
        )
    ]
    tabela_itens = Table(dados, colWidths=larguras, repeatRows=1)
    tabela_itens.setStyle(
        TableStyle(
            [
                ('GRID', (0, 0), (-1, -1), 0.7, colors.black),
                ('BACKGROUND', (0, 0), (-1, 0), FUNDO_CABECALHO),
                (
                    'BACKGROUND',
                    (indice_motivo, -1),
                    (indice_motivo + 1, -1),
                    FUNDO_CABECALHO,
                ),
                ('SPAN', (0, -1), (indice_motivo - 1, -1)),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]
        )
    )
    documento.build(
        [tabela_titulo, cabecalho, Spacer(1, 1.5 * mm), tabela_itens]
    )
    return buffer.getvalue()
