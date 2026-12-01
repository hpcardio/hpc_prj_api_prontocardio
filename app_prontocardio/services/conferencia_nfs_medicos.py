# ruff: noqa: E501, PLR0913
"""Conferência dos extratos médicos (plantões, eletivos e altas) com as NFS-e tomadas.

Substitui a planilha manual do financeiro: para cada médico, soma o que os
extratos do ProntoEscala apuraram (UTI 1-4, Emergência, Eletivos, Altas),
localiza a(s) NFS-e que a PJ do médico emitiu contra o hospital e distribui o
valor líquido da nota entre as colunas na proporção do bruto (é assim que a
planilha calcula ``LIQ. UTI``, ``LIQ. PA``...).

Lógica pura: sem banco. O router busca notas, vínculos e pagamentos e chama
``conciliar``.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from itertools import combinations

COLUNAS = ('uti_1', 'uti_2', 'uti_3', 'uti_4', 'emergencia', 'eletivos', 'altas')
CENTAVO = Decimal('0.01')
ZERO = Decimal('0.00')
TOLERANCIA = Decimal('0.01')
MIN_PARTES_NOME = 2
ANO_DOIS_DIGITOS = 2
MAX_NOTAS_COMBINACAO = 8
PROXIMIDADE_SEM_MES = Decimal('0.10')

CRITERIO_VINCULO = 'vinculo'
CRITERIO_CRM = 'crm'
CRITERIO_NOME = 'nome'
CRITERIO_VALOR = 'valor'

STATUS_CONFERIDO = 'conferido'
STATUS_DIVERGENTE = 'divergente'
STATUS_SEM_NF = 'sem_nf'
STATUS_SUGERIDO = 'vinculo_sugerido'
STATUS_NF_COMPARTILHADA = 'nf_compartilhada'

PARTICULAS = {'DE', 'DA', 'DO', 'DAS', 'DOS', 'E', 'DI', 'DU', 'DEL'}
MESES = {
    1: ('JAN', 'JANEIRO'), 2: ('FEV', 'FEVEREIRO'), 3: ('MAR', 'MARCO'), 4: ('ABR', 'ABRIL'),
    5: ('MAI', 'MAIO'), 6: ('JUN', 'JUNHO'), 7: ('JUL', 'JULHO'), 8: ('AGO', 'AGOSTO'),
    9: ('SET', 'SETEMBRO'), 10: ('OUT', 'OUTUBRO'), 11: ('NOV', 'NOVEMBRO'), 12: ('DEZ', 'DEZEMBRO'),
}
# Notas sem médico listadas na tela: só as que parecem de serviço médico (o resto
# da janela são NFS-e tomadas de outros fornecedores do hospital).
RE_SERVICO_MEDICO = re.compile(r'\b(PLANTA\w*|PLANTO\w*|SERVICOS? MEDIC\w*|CRM|DRA?|MEDICO PLANTONISTA|INCENTIVO EMERGENCIA)\b')
RE_NAO_MEDICO = re.compile(r'\b(LOCACAO|EQUIPAMENTOS?|MANUTENC\w*|GERADOR|CONTRATO N\w*|ASSISTENCIA MEDICA S A)\b')
RE_CRM = re.compile(r'CRM\W{0,6}(?:CE\W{0,3})?(\d[\d.\s]{2,9}\d)')


def normalizar(valor) -> str:
    """Maiúsculas, sem acento e com espaços simples."""
    texto = unicodedata.normalize('NFD', str(valor or ''))
    texto = ''.join(c for c in texto if unicodedata.category(c) != 'Mn').upper()
    return ' '.join(re.sub(r'[^A-Z0-9]+', ' ', texto).split())


def somente_digitos(valor) -> str:
    return re.sub(r'\D', '', str(valor or ''))


def dinheiro(valor) -> Decimal:
    if valor in (None, ''):
        return ZERO
    return Decimal(str(valor)).quantize(CENTAVO, rounding=ROUND_HALF_UP)


def janela_emissao(competencia: date) -> tuple[date, date]:
    """Notas de uma competência são emitidas do 1º dia dela até o fim do 2º mês seguinte."""
    inicio = competencia.replace(day=1)
    ano, mes = divmod(inicio.month - 1 + 3, 12)
    return inicio, date(inicio.year + ano, mes + 1, 1)


def meses_citados(discriminacao: str) -> set[tuple[int, int]]:
    """(ano, mês) que a discriminação cita: 'OUT/26', 'Outubro 2026', '10/2026'."""
    texto = normalizar(discriminacao)
    citados = set()
    for mes, (abrev, extenso) in MESES.items():
        padrao = rf'\b(?:{extenso}|{abrev})\b(?:\s+DE)?\s*(\d{{4}}|\d{{2}})\b'
        for ano in re.findall(padrao, texto):
            citados.add((int(ano) + (2000 if len(ano) == ANO_DOIS_DIGITOS else 0), mes))
    for mes, ano in re.findall(r'\b(0?[1-9]|1[0-2])\s(20\d{2})\b', texto):
        citados.add((int(ano), int(mes)))
    return citados


def parece_servico_medico(nota: 'Nota') -> bool:
    texto = normalizar(f'{nota.discriminacao} {nota.prestador}')
    return bool(RE_SERVICO_MEDICO.search(texto)) and not RE_NAO_MEDICO.search(texto)


def crms_citados(discriminacao: str) -> set[str]:
    texto = str(discriminacao or '').upper()
    return {somente_digitos(m).lstrip('0') for m in RE_CRM.findall(texto)}


def tokens_nome(nome: str) -> list[str]:
    return [t for t in normalizar(nome).split() if t not in PARTICULAS and len(t) > 1]


def nome_bate(nome_medico: str, texto: str) -> bool:
    """O primeiro nome e ao menos 3 partes (ou todas, se houver menos) aparecem no texto."""
    tokens = tokens_nome(nome_medico)
    if len(tokens) < MIN_PARTES_NOME:
        return False
    palavras = set(normalizar(texto).split())
    if tokens[0] not in palavras:
        return False
    presentes = sum(1 for t in tokens if t in palavras)
    return presentes >= min(3, len(tokens))


@dataclass
class Nota:
    prestador_cnpj: str
    prestador: str
    numero_nfse: str
    data_emissao: date | None
    valor_servicos: Decimal
    valor_liquido: Decimal
    discriminacao: str = ''
    tomador_cnpj: str = ''
    retencoes: dict = field(default_factory=dict)
    origem: str = 'iss'

    @property
    def chave(self) -> str:
        return f'{self.prestador_cnpj}-{self.numero_nfse}'


@dataclass
class Medico:
    nome: str
    crm: str | None
    cd_prestador: int | None
    valores: dict[str, Decimal]

    @property
    def crm_digitos(self) -> str:
        return somente_digitos(self.crm).lstrip('0')

    @property
    def total(self) -> Decimal:
        return sum((self.valores.get(c, ZERO) for c in COLUNAS), ZERO)


def nota_da_competencia(nota: Nota, competencia: date) -> bool:
    """Descarta nota que cita só outros meses; sem mês citado, aceita a do mês seguinte."""
    citados = meses_citados(nota.discriminacao)
    alvo = (competencia.year, competencia.month)
    if citados:
        return alvo in citados
    if nota.data_emissao is None:
        return False
    seguinte = (competencia.year + competencia.month // 12, competencia.month % 12 + 1)
    return (nota.data_emissao.year, nota.data_emissao.month) in {alvo, seguinte}


def ratear_liquido(valores: dict[str, Decimal], bruto: Decimal, liquido: Decimal) -> dict[str, Decimal]:
    """Líquido por coluna = bruto da coluna x (líquido/bruto da nota).

    Centavos pelo maior resto: trunca cada coluna e dá os centavos que faltam
    às de maior fração, para a soma fechar no líquido da nota.
    """
    if bruto <= ZERO:
        return dict.fromkeys(COLUNAS, ZERO)
    fator = liquido / bruto
    exatos = {c: valores.get(c, ZERO) * fator for c in COLUNAS}
    total_colunas = sum((valores.get(c, ZERO) for c in COLUNAS), ZERO)
    if abs(total_colunas - bruto) > TOLERANCIA or total_colunas <= ZERO:
        return {c: v.quantize(CENTAVO, rounding=ROUND_HALF_UP) for c, v in exatos.items()}
    rateio = {c: v.quantize(CENTAVO, rounding=ROUND_DOWN) for c, v in exatos.items()}
    faltam = int((liquido - sum(rateio.values(), ZERO)) / CENTAVO)
    por_fracao = sorted(COLUNAS, key=lambda c: exatos[c] - rateio[c], reverse=True)
    for coluna in por_fracao[:max(faltam, 0)]:
        rateio[coluna] += CENTAVO
    return rateio


def _candidatas(medico: Medico, notas: list[Nota], vinculos: dict[str, set[str]]) -> tuple[list[Nota], str | None]:
    """Notas do médico pelo critério mais forte que encontrar alguma."""
    cnpjs = vinculos.get(medico.crm_digitos) or set()
    if cnpjs:
        achadas = [n for n in notas if n.prestador_cnpj in cnpjs]
        if achadas:
            return achadas, CRITERIO_VINCULO
    if medico.crm_digitos:
        achadas = [n for n in notas if medico.crm_digitos in crms_citados(n.discriminacao)]
        if achadas:
            return achadas, CRITERIO_CRM
    achadas = [n for n in notas if nome_bate(medico.nome, f'{n.discriminacao} {n.prestador}')]
    if achadas:
        return achadas, CRITERIO_NOME
    return [], None


def conciliar(
    competencia: date,
    medicos: list[Medico],
    notas: list[Nota],
    vinculos: dict[str, set[str]] | None = None,
    pagamentos: dict[tuple[str, str], dict] | None = None,
) -> dict:
    """Monta a planilha de conferência (uma linha por médico) e as notas sem médico."""
    vinculos = vinculos or {}
    pagamentos = pagamentos or {}
    notas = [n for n in notas if nota_da_competencia(n, competencia)]
    # Um CNPJ vinculado a um médico não é de outro: tira essas notas da busca por texto dos demais.
    dono_cnpj = {cnpj: crm for crm, cnpjs in vinculos.items() for cnpj in cnpjs}

    achados: dict[int, tuple[list[Nota], str | None]] = {}
    for i, medico in enumerate(medicos):
        disponiveis = [
            n for n in notas
            if dono_cnpj.get(n.prestador_cnpj) in (None, medico.crm_digitos)
        ]
        achados[i] = _candidatas(medico, disponiveis, vinculos)

    # Sem nada por vínculo/CRM/nome: sugere a nota livre cujo bruto é exatamente o total do médico.
    usadas = {n.chave for lista, _ in achados.values() for n in lista}
    for i, medico in enumerate(medicos):
        if achados[i][0] or medico.total <= ZERO:
            continue
        mesmo_valor = [
            n for n in notas
            if n.chave not in usadas and n.prestador_cnpj not in dono_cnpj
            and abs(n.valor_servicos - medico.total) <= TOLERANCIA
        ]
        if len(mesmo_valor) == 1:
            achados[i] = (mesmo_valor, CRITERIO_VALOR)
            usadas.add(mesmo_valor[0].chave)

    medicos_por_nota: dict[str, list[int]] = {}
    for i, (lista, _) in achados.items():
        for nota in lista:
            medicos_por_nota.setdefault(nota.chave, []).append(i)

    linhas = []
    for i, medico in enumerate(medicos):
        lista, criterio = achados[i]
        linhas.append(_linha(medico, lista, criterio, medicos_por_nota, medicos, pagamentos, competencia))

    usadas = set(medicos_por_nota)
    sem_medico = [_nota_json(n, pagamentos) for n in notas if n.chave not in usadas and parece_servico_medico(n)]
    return {
        'competencia': competencia.strftime('%Y-%m'),
        'colunas': list(COLUNAS),
        'medicos': linhas,
        'totais': _totais(linhas),
        'notas_sem_medico': sem_medico,
    }


def _soma(notas) -> Decimal:
    return sum((n.valor_servicos for n in notas), ZERO)


def separar_notas_do_extrato(lista: list[Nota], total: Decimal, competencia: date | None = None) -> tuple[list[Nota], list[Nota]]:
    """Notas da PJ que são do extrato; as demais voltam em ``outras_notas`` (não somadas).

    1. A soma de todas fecha no total: todas.
    2. Um subconjunto fecha (ex.: plantões + uma nota de incentivo): o subconjunto.
    3. Nada fecha: só as que citam a competência. Sem nenhuma que cite, todas
       contam (divergência) apenas se a soma estiver perto do extrato
       (``PROXIMIDADE_SEM_MES``); senão são de outro serviço da PJ (ex.: repasse
       de produção emitido no mesmo mês) e o médico fica sem NF.
    """
    if not lista or abs(_soma(lista) - total) <= TOLERANCIA:
        return lista, []
    if 1 < len(lista) <= MAX_NOTAS_COMBINACAO:
        for tamanho in range(len(lista) - 1, 0, -1):
            for grupo in combinations(lista, tamanho):
                if abs(_soma(grupo) - total) <= TOLERANCIA:
                    chaves = {n.chave for n in grupo}
                    return list(grupo), [n for n in lista if n.chave not in chaves]
    if competencia is not None:
        alvo = (competencia.year, competencia.month)
        citam = [n for n in lista if alvo in meses_citados(n.discriminacao)]
        if citam:
            chaves = {n.chave for n in citam}
            return citam, [n for n in lista if n.chave not in chaves]
    if total > ZERO and abs(_soma(lista) - total) <= total * PROXIMIDADE_SEM_MES:
        return lista, []
    return [], lista


def _linha(medico, lista, criterio, medicos_por_nota, medicos, pagamentos, competencia=None) -> dict:
    total = medico.total
    lista, outras = separar_notas_do_extrato(lista, total, competencia)
    if not lista:
        criterio = None
    compartilhadas = [n for n in lista if len(medicos_por_nota.get(n.chave, [])) > 1]
    bruto_nf = sum((n.valor_servicos for n in lista), ZERO)
    liquido_nf = sum((n.valor_liquido for n in lista), ZERO)

    if compartilhadas:
        # Nota de uma PJ com vários médicos: rateia pelo bruto de cada um se a soma fechar.
        nota = compartilhadas[0]
        donos = [medicos[j] for j in medicos_por_nota[nota.chave]]
        soma_donos = sum((m.total for m in donos), ZERO)
        if abs(soma_donos - nota.valor_servicos) <= TOLERANCIA and soma_donos > ZERO:
            bruto_nf = total
            liquido_nf = (nota.valor_liquido * total / soma_donos).quantize(CENTAVO, rounding=ROUND_HALF_UP)
            status = STATUS_NF_COMPARTILHADA
        else:
            status = STATUS_DIVERGENTE
    elif not lista:
        status = STATUS_SEM_NF
    elif criterio == CRITERIO_VALOR:
        status = STATUS_SUGERIDO
    elif abs(bruto_nf - total) <= TOLERANCIA:
        status = STATUS_CONFERIDO
    else:
        status = STATUS_DIVERGENTE

    liquidos = ratear_liquido(medico.valores, bruto_nf, liquido_nf) if lista else dict.fromkeys(COLUNAS, ZERO)
    notas_json = [_nota_json(n, pagamentos) for n in lista]
    pagas = [p for p in (nj['pagamento'] for nj in notas_json) if p and p.get('dt_pagamento')]
    return {
        'nome': medico.nome,
        'crm': medico.crm,
        'cd_prestador': medico.cd_prestador,
        'valores': {c: float(medico.valores.get(c, ZERO)) for c in COLUNAS},
        'total_geral': float(total),
        'liquidos': {c: float(v) for c, v in liquidos.items()},
        'valor_liquido': float(liquido_nf) if lista else None,
        'valor_nf': float(bruto_nf) if lista else None,
        'diferenca': float(bruto_nf - total) if lista else None,
        'nf': ', '.join(n.numero_nfse for n in lista) or None,
        'dt_pagamento': max(p['dt_pagamento'] for p in pagas) if pagas else None,
        'banco': pagas[-1].get('banco') if pagas else None,
        'criterio': criterio,
        'status': status,
        'notas': notas_json,
        'outras_notas': [_nota_json(n, pagamentos) for n in outras],
    }


def chave_documento(valor) -> str:
    """Mesmo critério do Contas a Pagar para casar NFS-e com NR_DOCUMENTO do MV."""
    return somente_digitos(valor).lstrip('0')


TOLERANCIA_LANCAMENTO_DIAS = 3


def escolher_titulo(nota: Nota, titulos) -> dict | None:
    """Título do MV desta NFS-e entre os do mesmo fornecedor + número.

    A PJ pode repetir o número (outra série/município): vale o título com o
    mesmo bruto; sem bruto igual, o lançado a partir da emissão da nota
    (tolerância de 3 dias). Título anterior à nota nunca é dela.
    """
    if not titulos:
        return None
    if isinstance(titulos, dict):
        titulos = [titulos]
    mesmo_valor = [
        t for t in titulos
        if t.get('vl_bruto_conta') is not None
        and abs(dinheiro(t['vl_bruto_conta']) - nota.valor_servicos) <= TOLERANCIA
    ]
    if mesmo_valor:
        return mesmo_valor[-1]
    if nota.data_emissao is None:
        return None
    limite = date.fromordinal(nota.data_emissao.toordinal() - TOLERANCIA_LANCAMENTO_DIAS)
    depois = [
        t for t in titulos
        if t.get('dt_lancamento') and date.fromisoformat(str(t['dt_lancamento'])[:10]) >= limite
    ]
    return depois[0] if len(depois) == 1 else None


def _nota_json(nota: Nota, pagamentos: dict) -> dict:
    titulo = escolher_titulo(nota, pagamentos.get((nota.prestador_cnpj, chave_documento(nota.numero_nfse))))
    pagamento = (
        {k: titulo.get(k) for k in ('cd_con_pag', 'dt_pagamento', 'vl_pago', 'banco')} if titulo else None
    )
    return {
        'chave': nota.chave,
        'prestador_cnpj': nota.prestador_cnpj,
        'prestador': nota.prestador,
        'numero_nfse': nota.numero_nfse,
        'data_emissao': nota.data_emissao.isoformat() if nota.data_emissao else None,
        'valor_servicos': float(nota.valor_servicos),
        'valor_liquido': float(nota.valor_liquido),
        'retencoes': {k: float(v) for k, v in nota.retencoes.items() if v},
        'tomador_cnpj': nota.tomador_cnpj,
        'discriminacao': nota.discriminacao[:300],
        'origem': nota.origem,
        'pagamento': pagamento,
    }


def _totais(linhas: list[dict]) -> dict:
    def soma(chave, coluna=None):
        valores = [(linha[chave][coluna] if coluna else linha[chave]) for linha in linhas]
        return float(sum((Decimal(str(v)) for v in valores if v is not None), ZERO))

    return {
        'valores': {c: soma('valores', c) for c in COLUNAS},
        'total_geral': soma('total_geral'),
        'liquidos': {c: soma('liquidos', c) for c in COLUNAS},
        'valor_liquido': soma('valor_liquido'),
        'por_status': {
            s: sum(1 for linha in linhas if linha['status'] == s)
            for s in (STATUS_CONFERIDO, STATUS_DIVERGENTE, STATUS_SEM_NF, STATUS_SUGERIDO, STATUS_NF_COMPARTILHADA)
        },
    }
