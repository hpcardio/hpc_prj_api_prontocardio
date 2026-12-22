# ruff: noqa: E501
"""Regras do Fluxo de Caixa (Contas a Pagar), sem acesso a banco.

Tudo em centavos inteiros. Cada evento de caixa entra uma vez:

- ``realizado``: pagamento/recebimento registrado no MV no mês vigente até hoje;
- ``projetado``: parcela em aberto que vence depois de hoje, ou remessa não
  recebida com pagamento previsto para depois de hoje;
- ``aberto``: parcela vencida ou que vence hoje, ainda não paga. Não é
  projetada, porque ninguém programou quando será paga;
- ``sem_programacao``: remessa não recebida sem data prevista futura;
- ``baixa_futura``: baixa já registrada no MV com data depois de hoje. Fica
  para conferência: não é dinheiro movimentado nem parcela em aberto.

O saldo do extrato já contém o realizado; só o projetado soma a partir dele.
"""

import re
import unicodedata
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median, pstdev
from zlib import crc32

ENTRADA, SAIDA = 'entrada', 'saida'
REALIZADO, PROJETADO, ABERTO = 'realizado', 'projetado', 'aberto'
SEM_PROGRAMACAO, BAIXA_FUTURA = 'sem_programacao', 'baixa_futura'
SABADO = 5
FASES = (REALIZADO, PROJETADO, ABERTO, SEM_PROGRAMACAO, BAIXA_FUTURA)

CONVENIOS, OUTRAS_ENTRADAS = 'Convênios', 'Outras entradas'
OPERACAO, TRIBUTOS = 'Operação', 'Tributos correntes'
ACORDOS, DIVIDAS = 'Acordos', 'Dívidas financeiras'
IMPOSTOS_ANTIGOS, DECIMO_TERCEIRO = 'Impostos antigos', '13º e encargos'
INVESTIMENTOS, ADIANTAMENTOS = 'Investimentos e outros', 'Adiantamentos'
DEVOLUCOES, A_CLASSIFICAR = 'Devoluções e outros', 'A classificar'
NATUREZAS = (
    CONVENIOS, OUTRAS_ENTRADAS, OPERACAO, TRIBUTOS, ACORDOS, DIVIDAS,
    IMPOSTOS_ANTIGOS, DECIMO_TERCEIRO, INVESTIMENTOS, ADIANTAMENTOS,
    DEVOLUCOES, A_CLASSIFICAR,
)
# Só estas naturezas recebem recorrência estimada: acordo e dívida têm
# parcelas próprias e não se renovam sozinhos.
NATUREZAS_ESTIMAVEIS = frozenset({OPERACAO, TRIBUTOS})
EMPRESA_A_IDENTIFICAR = 0
MESES_HISTORICO = 12
MESES_RECENTES = 4
MINIMO_MESES_RECENTES = 3
MESES_ROTULO = ('jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez')
MESES_NOME = (
    'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
    'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro',
)
MESES_VISAO_MENSAL = 12


def centavos(valor) -> int:
    return int((Decimal(str(valor or 0)) * 100).quantize(Decimal('1'), ROUND_HALF_UP))


def normalizar(*partes) -> str:
    texto = ' '.join(str(p) for p in partes if p).replace('º', 'O ').replace('°', 'O ')
    texto = unicodedata.normalize('NFKD', texto).encode('ascii', 'ignore').decode()
    return re.sub(r'\s+', ' ', texto).strip().upper()


def so_digitos(valor) -> str:
    return re.sub(r'\D', '', str(valor or ''))


# ---------------------------------------------------------------- natureza

_DECIMO_TERCEIRO = re.compile(r'DECIMO TERCEIRO|\b13O? ?SALARIO')
_BANCO = re.compile(r'^(CAIXA ECONOMICA|BANCO )')
_EMPRESTIMO = re.compile(r'EMPRESTIMO|FINANCIAMENTO|\bMUTUO\b|CAPITAL DE GIRO')
_TRIBUTO = re.compile(
    r'\b(FGTS|INSS|IRRF|IRPJ|CSLL|CSRF|PIS|COFINS|ISS|DARF|IPTU|IMPOSTOS?|TRIBUTOS?|RECEITA FEDERAL)\b'
    r'|MINISTERIO DA FAZENDA|FUNDO DE GARANTIA|SECRETARIA (MUNICIPAL|DA) (DAS )?FINANCAS|^MUNICIPIO DE '
)
_CONTA_PARCELAMENTO = re.compile(r'REFIS|\bPERT\b|PGFN|^PARC\b')
_PARCELA_DE = re.compile(r'\bP(ARC|RC)(ELA)?S?\b\.?\s*\d+\s*[-/]\s*\d+|PARCELAMENTO|REFIS|\bPERT\b|PGFN')
_ACORDO = re.compile(r'\bACORDOS?\b|REPARCEL|RENEGOCI')
_ADIANTAMENTO = re.compile(r'\bADTO\b|ADIANTAMENTO')
_CONSUMO = re.compile(r'ALUGUE(L|IS)|LOCACAO|ENERGIA ELETRICA|\bAGUA E ESGOTO\b')
_INVESTIMENTO = re.compile(r'MATERIA(L|IS) DE CONSTRUCAO|\bIMOVE(L|IS)\b|\bOBRAS?\b')


def tem_acordo(titulo) -> bool:
    """Classificação ACORDO ou menção explícita; prorrogação não basta."""
    return normalizar(titulo.get('classificacao')) == 'ACORDO' or bool(
        _ACORDO.search(normalizar(titulo.get('descricao'), titulo.get('observacao')))
    )


def natureza_do_titulo(titulo) -> tuple[str, str]:  # noqa: PLR0911
    """(natureza gerencial, critério). Não altera a classificação do MV."""
    nome = normalizar(titulo.get('fornecedor'))
    descricao = normalizar(titulo.get('descricao'))
    conta = normalizar(titulo.get('conta_contabil'))
    processo = normalizar(titulo.get('processo'))
    classe = normalizar(titulo.get('classificacao'))
    tudo = normalizar(nome, descricao, titulo.get('observacao'))

    if _DECIMO_TERCEIRO.search(f'{tudo} {conta}'):
        return DECIMO_TERCEIRO, '13º identificado no fornecedor, na descrição ou na conta contábil'
    if 'DEVOLU' in processo or re.search(r'DEVOLUCAO|RESTITUICAO', f'{nome} {descricao}'):
        return DEVOLUCOES, 'Devolução ou restituição identificada no processo ou na descrição'
    if (_BANCO.search(nome) and not re.search(r'TARIFA|FGTS', descricao)) or _EMPRESTIMO.search(tudo):
        return DIVIDAS, 'Banco credor, empréstimo, financiamento ou mútuo'
    parcelamento = _CONTA_PARCELAMENTO.search(conta)
    if parcelamento or _TRIBUTO.search(nome) or _TRIBUTO.search(conta) or 'S/ IMPOSTO' in descricao:
        if parcelamento or _PARCELA_DE.search(descricao):
            return IMPOSTOS_ANTIGOS, 'Tributo com parcelamento na descrição ou na conta contábil'
        return TRIBUTOS, 'Tributo ou encargo identificado no fornecedor ou na conta contábil'
    if tem_acordo(titulo):
        return ACORDOS, 'Classificação ACORDO no MV ou menção explícita a acordo'
    if _ADIANTAMENTO.search(f'{descricao} {processo}'):
        return ADIANTAMENTOS, 'Adiantamento identificado na descrição ou no processo'
    if 'ADIANTAMENTO' in conta:
        return A_CLASSIFICAR, 'Conta contábil de adiantamento sem descrição que confirme'
    if _CONSUMO.search(tudo):
        return OPERACAO, 'Aluguel, locação, água ou energia'
    if classe == 'INVESTIMENTOS' or _INVESTIMENTO.search(tudo):
        return INVESTIMENTOS, 'Classificação INVESTIMENTOS no MV, obra ou imóvel'
    if classe:
        return OPERACAO, f'Classificação do MV: {titulo["classificacao"]}'
    return OPERACAO, 'Operação presumida: título sem classificação no MV'


# ---------------------------------------------------------------- eventos


def _evento(**campos) -> dict:
    return {
        'recorrente': False, 'acordo': False, 'interno': False, 'estimado': False,
        'presumido': False, 'transitoria': False, 'recorrencia': None, 'descricao': None,
        'observacao': None, 'conta': None, 'vencimento': None, 'cd_fornecedor': None,
        'origem_recorrencia': None, 'grupo_recorrencia': None, 'divergencia': None,
        **campos,
    }


def _dados_do_titulo(linha, cnpjs_grupo) -> dict:
    natureza, criterio = natureza_do_titulo(linha)
    return {
        'direcao': SAIDA,
        'natureza': natureza,
        'criterio': criterio,
        'presumido': criterio.startswith('Operação presumida') or natureza == A_CLASSIFICAR,
        'acordo': tem_acordo(linha),
        'interno': so_digitos(linha.get('cnpj')) in cnpjs_grupo,
        'empresa': int(linha.get('empresa') or EMPRESA_A_IDENTIFICAR),
        'nome': (linha.get('fornecedor') or 'Fornecedor não identificado').strip(),
        'cd_fornecedor': linha.get('cd_fornecedor'),
        'documento': linha.get('documento'),
        'titulo': linha['cd_con_pag'],
        'parcela': linha.get('parcela'),
        'descricao': linha.get('descricao'),
        'observacao': linha.get('observacao'),
        'classificacao_mv': linha.get('classificacao'),
    }


def eventos_em_aberto(linhas, hoje: date, cnpjs_grupo=frozenset()) -> list[dict]:
    return [
        _evento(
            **_dados_do_titulo(linha, cnpjs_grupo),
            id=f'CP-{linha["cd_itcon_pag"]}',
            data=linha['vencimento'],
            vencimento=linha['vencimento'],
            valor=centavos(linha['saldo']),
            fase=PROJETADO if linha['vencimento'] and linha['vencimento'] > hoje else ABERTO,
            origem='Contas a pagar · MV',
        )
        for linha in linhas
    ]


def _dia_util(data: date) -> date:
    """Vencimento no sábado ou domingo vale para a segunda-feira seguinte."""
    while data.weekday() >= SABADO:
        data += timedelta(days=1)
    return data


def divergencia_da_provisao(linha, data: date, valor: int) -> dict | None:
    """Compara o pagamento com a parcela provisionada no MV.

    - ``sem_provisao``: título lançado no MV no dia do pagamento ou depois;
      nunca apareceu na provisão. Nesse caso valor e data não se comparam;
    - ``valor``: valor pago diferente do valor da parcela (juros, multa,
      desconto ou pagamento parcial);
    - ``data``: pago em dia diferente do vencimento (vencimento no fim de
      semana vale para a segunda-feira seguinte).

    Sem divergência, ou sem os campos da parcela, devolve None.
    """
    parcela, vencimento, lancamento = (
        linha.get('valor_parcela'), linha.get('vencimento'), linha.get('lancamento')
    )
    base = {
        'valor_provisao': None if parcela is None else centavos(parcela),
        'vencimento': vencimento,
        'acrescimo': centavos(linha.get('acrescimo') or 0),
        'desconto': centavos(linha.get('desconto') or 0),
    }
    if lancamento is not None and lancamento >= data:
        return {**base, 'tipos': ['sem_provisao'], 'diferenca': valor, 'dias': 0}
    tipos = []
    diferenca = 0 if parcela is None else valor - base['valor_provisao']
    if diferenca:
        tipos.append('valor')
    dias = 0 if vencimento is None else (data - _dia_util(vencimento)).days
    if vencimento is not None and data != vencimento and dias:
        tipos.append('data')
    else:
        dias = 0
    if not tipos:
        return None
    return {**base, 'tipos': tipos, 'diferenca': diferenca, 'dias': dias}


def eventos_de_pagamento(linhas, cnpjs_grupo=frozenset()) -> list[dict]:
    """Pagamentos; a fase é definida em ``montar_base`` pela data."""
    return [
        _evento(
            **_dados_do_titulo(linha, cnpjs_grupo),
            id=f'PG-{linha["cd_pagcon_pag"]}',
            data=linha['data'],
            vencimento=linha.get('vencimento'),
            valor=centavos(linha['valor']),
            fase=REALIZADO,
            origem='Pagamento registrado no MV',
            conta=linha.get('conta_corrente') or ('Caixa' if linha.get('cd_caixa') else None),
            transitoria=bool(linha.get('transitoria')),
            divergencia=divergencia_da_provisao(linha, linha['data'], centavos(linha['valor'])),
        )
        for linha in linhas
    ]


def eventos_de_recebimento(linhas) -> list[dict]:
    return [
        _evento(
            direcao=ENTRADA,
            natureza=CONVENIOS if linha.get('tipo') == 'C' else OUTRAS_ENTRADAS,
            criterio='Recebimento registrado no MV; conciliação com o extrato não verificada',
            empresa=int(linha.get('empresa') or EMPRESA_A_IDENTIFICAR),
            nome=(linha.get('cliente') or 'Cliente não identificado').strip(),
            documento=linha.get('documento'),
            titulo=linha['cd_con_rec'],
            parcela=linha.get('parcela'),
            id=f'RC-{linha["cd_reccon_rec"]}',
            data=linha['data'],
            valor=centavos(linha['valor']),
            fase=REALIZADO,
            origem='Recebimento registrado no MV',
            descricao=linha.get('descricao'),
            conta=linha.get('conta_corrente') or ('Caixa' if linha.get('cd_caixa') else None),
        )
        for linha in linhas
    ]


def eventos_a_receber(itens, empresa_da_remessa, hoje: date, liquido, recebidas) -> list[dict]:
    """Remessas ainda não recebidas (Fluxo do recebimento), pelo líquido.

    Os títulos a receber do MV não entram: cobrem as mesmas remessas e
    contariam duas vezes.
    """
    eventos = []
    for item in itens:
        if item['situacao_fluxo'] in recebidas:
            continue
        valor = centavos(liquido(item))
        if valor <= 0:
            continue
        previsto = item.get('dt_prevista_pgto')
        nfse = item.get('nfse') or {}
        protocolo = item.get('protocolo') or {}
        eventos.append(_evento(
            direcao=ENTRADA,
            natureza=CONVENIOS,
            criterio=(
                'Data prevista de pagamento da remessa no MV; valor líquido da NF ou estimado pelas retenções do convênio'
                if previsto and previsto > hoje
                else 'Remessa não recebida sem data prevista futura no MV'
            ),
            empresa=int(empresa_da_remessa.get(item['cd_remessa']) or EMPRESA_A_IDENTIFICAR),
            nome=item['convenio'],
            documento=str(nfse.get('numero') or protocolo.get('numero') or '') or None,
            titulo=item['cd_remessa'],
            parcela=None,
            id=f'RM-{item["cd_remessa"]}',
            data=previsto,
            vencimento=previsto,
            valor=valor,
            fase=PROJETADO if previsto and previsto > hoje else SEM_PROGRAMACAO,
            origem='Fluxo do recebimento · Receita Certa',
            descricao=f'Remessa {item["cd_remessa"]}',
        ))
    return eventos


# ---------------------------------------------------------------- recorrência


def _mes(data: date) -> tuple[int, int]:
    return data.year, data.month


def somar_meses(data: date, meses: int) -> date:
    """Primeiro dia do mês ``meses`` depois (ou antes) do mês de ``data``."""
    total = data.year * 12 + data.month - 1 + meses
    return date(total // 12, total % 12 + 1, 1)


def fim_dos_meses(hoje: date, meses: int) -> date:
    """Último dia do ``meses``-ésimo mês, contando o mês de ``hoje``."""
    proximo = somar_meses(hoje, meses)
    return proximo - timedelta(days=1)


def _chave(evento) -> tuple:
    return evento['empresa'], evento['cd_fornecedor'] or evento['nome'], evento['natureza']


def series_recorrentes(pagamentos, hoje: date) -> dict[tuple, dict]:
    """Séries presentes em 3 dos 4 últimos meses completos.

    Referência: mediana dos meses com pagamento nos 12 meses completos, que
    não se deixa levar por um mês fora do padrão.
    """
    inicio_mes = hoje.replace(day=1)
    meses = [_mes(somar_meses(inicio_mes, -i)) for i in range(MESES_HISTORICO, 0, -1)]
    recentes = set(meses[-MESES_RECENTES:])
    validos = set(meses)
    grupos: dict[tuple, dict] = {}
    for evento in pagamentos:
        mes = _mes(evento['data'])
        if mes not in validos:
            continue
        grupo = grupos.setdefault(_chave(evento), {
            'nome': evento['nome'], 'interno': evento['interno'],
            'meses': defaultdict(int), 'dias': [],
        })
        grupo['meses'][mes] += evento['valor']
        grupo['dias'].append(evento['data'].day)
    series = {}
    for chave, grupo in grupos.items():
        if len(recentes & set(grupo['meses'])) < MINIMO_MESES_RECENTES:
            continue
        valores = list(grupo['meses'].values())
        mediana = int(median(valores))
        series[chave] = {
            'nome': grupo['nome'],
            'interno': grupo['interno'],
            'mediana': mediana,
            'dia': int(median(grupo['dias'])),
            'meses_com_pagamento': len(valores),
            'meses_analisados': MESES_HISTORICO,
            'dispersao_pct': round(pstdev(valores) * 100 / mediana) if mediana else 0,
        }
    return series


def estimar_recorrencia(series, eventos, hoje: date, fim: date) -> list[dict]:
    """O que falta para a mediana em cada mês, descontado o já registrado."""
    cobertura: dict[tuple, int] = defaultdict(int)
    for evento in eventos:
        if evento['direcao'] == SAIDA and evento['data']:
            cobertura[_chave(evento), _mes(evento['data'])] += evento['valor']
    estimativas = []
    for chave, serie in sorted(series.items(), key=lambda s: (s[0][0], str(s[0][1]), s[0][2])):
        empresa, fornecedor, natureza = chave
        if natureza not in NATUREZAS_ESTIMAVEIS:
            continue
        mes = hoje.replace(day=1)
        while mes <= fim:
            falta = serie['mediana'] - cobertura[chave, _mes(mes)]
            ultimo = monthrange(mes.year, mes.month)[1]
            data = mes.replace(day=min(serie['dia'], ultimo))
            if data <= hoje:
                data = mes.replace(day=ultimo)
            if falta > 0 and data > hoje:
                estimativas.append(_evento(
                    direcao=SAIDA, natureza=natureza, empresa=empresa, nome=serie['nome'],
                    cd_fornecedor=fornecedor if fornecedor != serie['nome'] else None,
                    documento=None, titulo=None, parcela=None,
                    id=f'EST-{crc32(repr(chave).encode()):08x}-{mes:%Y%m}',
                    data=data, valor=falta, fase=PROJETADO, origem='Estimativa de recorrência',
                    recorrente=True, estimado=True, interno=serie['interno'], recorrencia=serie,
                    criterio='Mediana mensal menos o que já está registrado no mês; não comprova obrigação futura',
                ))
            mes = somar_meses(mes, 1)
    return estimativas


# ---------------------------------------------------------------- base e visão


@dataclass
class Base:
    hoje: date
    capturado_em: str
    empresas: dict[int, str]
    eventos: list[dict]
    estimativas: list[dict]
    contas: list[dict]
    series: dict = field(default_factory=dict)
    previsoes_compra: list[dict] = field(default_factory=list)
    recebidas_sem_credito: dict = field(default_factory=lambda: {'qtd': 0, 'valor': 0})
    versao_recorrencia: str | None = None


def classificar_movimentos(movimentos, hoje: date) -> list[dict]:
    """Só o mês vigente até hoje é realizado; depois de hoje, conferir."""
    inicio_mes = hoje.replace(day=1)
    resultado = []
    for evento in movimentos:
        if evento['data'] > hoje:
            resultado.append({**evento, 'fase': BAIXA_FUTURA})
        elif evento['data'] >= inicio_mes:
            resultado.append(evento)
    return resultado


def marcar_recorrentes(eventos, series) -> None:
    for evento in eventos:
        if evento['direcao'] == SAIDA and _chave(evento) in series:
            evento['recorrente'] = True
            evento['recorrencia'] = series[_chave(evento)]


# Origem da despesa pela classificação versionada de recorrentes (o mesmo
# atalho da Operação). Não se confunde com ``recorrente``, que é a série
# estimada pelos pagamentos. O acordo é separado primeiro: parcela de acordo
# com origem recorrente sai do subtotal de operação.
ORIGENS = ('recorrente', 'recorrente_acordo', 'fora', 'sem_vinculo')


def em_acordo(evento) -> bool:
    return evento['acordo'] or evento['natureza'] == ACORDOS


def marcar_origem(eventos, marca_do_titulo) -> None:
    """``marca_do_titulo(evento)``: marca da versão ativa (ou None para
    eventos que não são título do contas a pagar)."""
    for evento in eventos:
        if evento['direcao'] != SAIDA or evento['titulo'] is None or evento['estimado']:
            continue
        marca = marca_do_titulo(evento)
        if marca is None:
            continue
        if not marca['vinculo']:
            origem = 'sem_vinculo'
        elif marca['recorrente']:
            origem = 'recorrente_acordo' if em_acordo(evento) else 'recorrente'
        else:
            origem = 'fora'
        evento['origem_recorrencia'] = origem
        evento['grupo_recorrencia'] = marca['nome_grupo'] or marca['grupo']


def periodos(hoje: date, horizonte: int, agrupar: str) -> list[dict]:
    fim = hoje + timedelta(days=horizonte)
    inicio = hoje + timedelta(days=1)
    lista = []
    while inicio <= fim:
        if agrupar == 'dia':
            ate = inicio
        elif agrupar == 'mes':
            ate = inicio.replace(day=monthrange(inicio.year, inicio.month)[1])
        else:
            ate = inicio + timedelta(days=6)
        ate = min(ate, fim)
        if agrupar == 'dia':
            rotulo = f'{inicio:%d/%m}'
        elif agrupar == 'mes':
            rotulo = f'{MESES_ROTULO[inicio.month - 1]}/{inicio:%y}'
        else:
            rotulo = f'{inicio:%d/%m}–{ate:%d/%m}'
        lista.append({'inicio': inicio, 'fim': ate, 'rotulo': rotulo})
        inicio = ate + timedelta(days=1)
    return lista


class Visao:
    """A base com os filtros da tela aplicados. Os totais vêm sempre daqui."""

    def __init__(  # noqa: PLR0913
        self, base: Base, *, empresa: int | None = None, horizonte: int = 90,
        agrupar: str = 'semana', estimativas: bool = False, contas_fora=frozenset(),
    ):
        self.base = base
        self.empresa = empresa
        self.horizonte = horizonte
        self.agrupar = agrupar
        self.fim = base.hoje + timedelta(days=horizonte)
        todos = base.eventos + (base.estimativas if estimativas else [])
        self.eventos = [
            e for e in todos
            if (empresa is None or e['empresa'] == empresa)
            and not (e['fase'] == PROJETADO and e['data'] > self.fim)
        ]
        self.contas = [
            {**c, 'incluida': c['saldo'] is not None and c['id'] not in contas_fora}
            for c in base.contas if empresa is None or c['empresa'] == empresa
        ]
        self.colunas = periodos(base.hoje, horizonte, agrupar)

    def _no_caixa(self, evento) -> bool:
        """Transferência no grupo não é caixa externo do consolidado."""
        return not (self.empresa is None and evento['interno'])

    def da_fase(self, *fases) -> list[dict]:
        return [e for e in self.eventos if e['fase'] in fases and self._no_caixa(e)]

    @property
    def saldo_inicial(self) -> int | None:
        conhecidas = [c['saldo'] for c in self.contas if c['incluida']]
        return sum(conhecidas) if conhecidas else None

    @property
    def saldo_parcial(self) -> bool:
        return not self.contas or any(
            c['saldo'] is None or c['desatualizada'] for c in self.contas
        )

    def _coluna(self, evento, colunas) -> int | None:
        if evento['fase'] == REALIZADO:
            return 0
        for i, coluna in enumerate(colunas, start=1):
            if coluna['inicio'] <= evento['data'] <= coluna['fim']:
                return i
        return None

    def _somas(self, colunas) -> tuple[list[int], list[int]]:
        entradas, saidas = [0] * (len(colunas) + 1), [0] * (len(colunas) + 1)
        for evento in self.da_fase(REALIZADO, PROJETADO):
            coluna = self._coluna(evento, colunas)
            if coluna is not None:
                (entradas if evento['direcao'] == ENTRADA else saidas)[coluna] += evento['valor']
        return entradas, saidas

    def _saldos(self, entradas, saidas) -> list[int | None]:
        """Saldo do extrato hoje e, a partir dele, só o projetado."""
        saldo = self.saldo_inicial
        if saldo is None:
            return [None] * len(entradas)
        saldos = [saldo]
        for entrada, saida in zip(entradas[1:], saidas[1:], strict=True):
            saldo += entrada - saida
            saldos.append(saldo)
        return saldos

    def indicadores(self) -> dict:
        diario = periodos(self.base.hoje, self.horizonte, 'dia')
        entradas, saidas = self._somas(diario)
        saldos = self._saldos(entradas, saidas)
        abertos = self.da_fase(ABERTO)
        return {
            'saldo_inicial': saldos[0],
            'saldo_parcial': self.saldo_parcial,
            'entradas': sum(entradas[1:]),
            'saidas': sum(saidas[1:]),
            'liquido': sum(entradas[1:]) - sum(saidas[1:]),
            'saldo_final': saldos[-1],
            'menor_saldo': min(saldos) if saldos[0] is not None else None,
            'abertos_qtd': len(abertos),
            'abertos_valor': sum(e['valor'] for e in abertos),
            'series_recorrentes': sum(
                1 for chave in self.base.series if self.empresa in {None, chave[0]}
            ),
        }

    def origem_recorrencia(self) -> dict | None:
        """Saídas projetadas por origem (classificação de recorrentes)."""
        if self.base.versao_recorrencia is None:
            return None
        somas = {origem: {'qtd': 0, 'valor': 0} for origem in (*ORIGENS, 'nao_classificado')}
        for evento in self.da_fase(PROJETADO):
            if evento['direcao'] != SAIDA or evento['estimado']:
                continue
            soma = somas[evento['origem_recorrencia'] or 'nao_classificado']
            soma['qtd'] += 1
            soma['valor'] += evento['valor']
        return {'versao': self.base.versao_recorrencia, **somas}

    def rotulo_realizado(self) -> str:
        hoje = self.base.hoje
        return f'01–{hoje:%d/%m}' if hoje.day > 1 else f'{hoje:%d/%m}'

    def grafico(self) -> list[dict]:
        semanas = periodos(self.base.hoje, self.horizonte, 'semana')
        entradas, saidas = self._somas(semanas)
        saldos = self._saldos(entradas, saidas)
        rotulos = [self.rotulo_realizado(), *(s['rotulo'] for s in semanas)]
        return [
            {'rotulo': r, 'entradas': e, 'saidas': s, 'saldo': saldo, 'realizado': i == 0}
            for i, (r, e, s, saldo) in enumerate(zip(rotulos, entradas, saidas, saldos, strict=True))
        ]

    # Caminho de um nó: [direção, natureza, empresa, nome]; o título é a folha.
    @staticmethod
    def _partes(evento) -> list[str]:
        return [evento['direcao'], evento['natureza'], str(evento['empresa']), evento['nome'], evento['id']]

    def _rotulo(self, nivel, parte, evento) -> str:
        if nivel == 0:
            return 'Receitas' if parte == ENTRADA else 'Despesas'
        if nivel == 2:  # noqa: PLR2004 - nível da empresa
            return self.base.empresas.get(int(parte), 'Empresa a identificar')
        if nivel == 4:  # noqa: PLR2004 - folha
            if evento['estimado']:
                return f'Estimativa · {evento["data"]:%d/%m/%Y}'
            nome = 'Remessa' if evento['id'].startswith('RM-') else 'Título'
            rotulo = f'{nome} {evento["titulo"]}'
            if evento['documento']:
                rotulo += f' · doc. {evento["documento"]}'
            return rotulo + (f' · parcela {evento["parcela"]}' if evento['parcela'] else '')
        return parte

    def filhos(self, caminho: list[str]) -> list[dict]:
        """Nós logo abaixo de ``caminho``; o subtotal é a soma dos filhos."""
        nivel = len(caminho)
        tamanho = len(self.colunas) + 2
        nos: dict[str, dict] = {}
        netos: dict[str, set] = defaultdict(set)
        for evento in self.da_fase(REALIZADO, PROJETADO):
            partes = self._partes(evento)
            coluna = self._coluna(evento, self.colunas)
            if partes[:nivel] != caminho or coluna is None:
                continue
            parte = partes[nivel]
            no = nos.get(parte)
            if no is None:
                folha = nivel == len(partes) - 1
                no = nos[parte] = {
                    'caminho': partes[: nivel + 1],
                    'rotulo': self._rotulo(nivel, parte, evento),
                    'nivel': nivel,
                    'valores': [0] * tamanho,
                    'filhos': 0,
                    'evento': evento['id'] if folha else None,
                    'fase': evento['fase'] if folha else None,
                    'recorrente': folha and evento['recorrente'],
                    'estimado': folha and evento['estimado'],
                    '_data': evento['data'],
                }
            no['valores'][coluna] += evento['valor']
            if evento['fase'] == PROJETADO:
                no['valores'][-1] += evento['valor']
            if nivel + 1 < len(partes):
                netos[parte].add(partes[nivel + 1])
        for parte, no in nos.items():
            no['filhos'] = len(netos[parte])

        def ordem(par):
            parte, no = par
            if nivel == 0:
                return (parte != ENTRADA, '', '')
            if nivel == 1:
                return (NATUREZAS.index(parte), '', '')
            if no['evento']:
                return (0, no['_data'].isoformat(), no['rotulo'])
            return (0, normalizar(no['rotulo']), '')

        ordenados = [no for _, no in sorted(nos.items(), key=ordem)]
        for no in ordenados:
            no.pop('_data')
        return ordenados

    def matriz(self) -> dict:
        entradas, saidas = self._somas(self.colunas)
        raizes = {no['caminho'][0]: no for no in self.filhos([])}
        for direcao, rotulo, somas in ((ENTRADA, 'Receitas', entradas), (SAIDA, 'Despesas', saidas)):
            raizes.setdefault(direcao, {
                'caminho': [direcao], 'rotulo': rotulo, 'nivel': 0, 'filhos': 0, 'evento': None,
                'fase': None, 'recorrente': False, 'estimado': False,
                'valores': [*somas, sum(somas[1:])],
            })
        liquido = [e - s for e, s in zip(entradas, saidas, strict=True)]
        saldos = self._saldos(entradas, saidas)
        return {
            'realizado': self.rotulo_realizado(),
            'colunas': [c['rotulo'] for c in self.colunas],
            'raizes': [raizes[ENTRADA], raizes[SAIDA]],
            'liquido': [*liquido, sum(liquido[1:])],
            'saldo': [*saldos, saldos[-1]],
        }

    def mensal(self) -> dict:
        """Previsto × realizado por mês, do mês de hoje até ``self.fim``.

        Previsto é o que falta acontecer (parcelas, remessas e, se pedidas,
        estimativas); no mês de hoje, de amanhã até o fim do mês. Realizado é
        o registrado no MV do dia 1º até hoje, e só existe no mês de hoje. O
        saldo parte do extrato, que já contém o realizado: só o previsto soma.
        """
        meses = []
        mes = self.base.hoje.replace(day=1)
        while mes <= self.fim:
            meses.append(mes)
            mes = somar_meses(mes, 1)
        indice = {_mes(m): i for i, m in enumerate(meses)}
        total = len(meses)
        linhas: dict[tuple, dict] = {}
        for direcao in (ENTRADA, SAIDA):
            linhas[(direcao,)] = {
                'id': direcao, 'pai': None, 'nivel': 0, 'direcao': direcao, 'natureza': None,
                'rotulo': 'Receitas' if direcao == ENTRADA else 'Despesas',
                'previsto': [0] * total, 'realizado': [None] * total, 'qtd': 0,
                'divergentes': [None] * total, 'diferenca': [None] * total,
            }
        corrente = indice[_mes(self.base.hoje)]
        for linha in linhas.values():
            for campo in ('realizado', 'divergentes', 'diferenca'):
                linha[campo][corrente] = 0
        for evento in self.da_fase(REALIZADO, PROJETADO):
            i = indice.get(_mes(evento['data']))
            if i is None:
                continue
            campo = 'realizado' if evento['fase'] == REALIZADO else 'previsto'
            chave = (evento['direcao'], evento['natureza'])
            filho = linhas.get(chave)
            if filho is None:
                filho = linhas[chave] = {
                    'id': f'{evento["direcao"]}|{evento["natureza"]}', 'pai': evento['direcao'],
                    'nivel': 1, 'direcao': evento['direcao'], 'natureza': evento['natureza'],
                    'rotulo': evento['natureza'], 'previsto': [0] * total,
                    'realizado': [None] * total, 'qtd': 0,
                    'divergentes': [None] * total, 'diferenca': [None] * total,
                }
                for nome in ('realizado', 'divergentes', 'diferenca'):
                    filho[nome][corrente] = 0
            divergencia = evento['divergencia'] if campo == 'realizado' else None
            for linha in (linhas[(evento['direcao'],)], filho):
                linha[campo][i] += evento['valor']
                linha['qtd'] += 1
                if divergencia:
                    linha['divergentes'][i] += 1
                    linha['diferenca'][i] += divergencia['diferenca']
        entradas = linhas[(ENTRADA,)]['previsto']
        saidas = linhas[(SAIDA,)]['previsto']
        saldo = self.saldo_inicial
        iniciais, finais = [], []
        for entrada, saida in zip(entradas, saidas, strict=True):
            iniciais.append(saldo)
            saldo = None if saldo is None else saldo + entrada - saida
            finais.append(saldo)
        primeiro_negativo = next(
            (m for m, f in zip(meses, finais, strict=True) if f is not None and f < 0), None
        )

        def ordem(linha):
            natureza = linha['natureza']
            return (linha['direcao'] != ENTRADA, natureza is not None,
                    NATUREZAS.index(natureza) if natureza in NATUREZAS else len(NATUREZAS))

        return {
            'meses': [
                {'chave': f'{m:%Y-%m}', 'rotulo': f'{MESES_NOME[m.month - 1]} {m.year}',
                 'curto': f'{MESES_ROTULO[m.month - 1]}/{m:%y}', 'corrente': i == corrente}
                for i, m in enumerate(meses)
            ],
            'linhas': sorted(linhas.values(), key=ordem),
            'saldo_inicial': iniciais,
            'liquido': [e - s for e, s in zip(entradas, saidas, strict=True)],
            'saldo_final': finais,
            'totais': {
                'entradas': sum(entradas),
                'saidas': sum(saidas),
                'saldo_inicial': iniciais[0],
                'saldo_final': finais[-1],
                'menor_saldo': min(finais) if finais[0] is not None else None,
                'primeiro_negativo': f'{primeiro_negativo:%Y-%m}' if primeiro_negativo else None,
            },
        }

    def lancamentos(self, *, fase=None, tipo=None, natureza=None, busca=None, origem=None) -> list[dict]:
        """Todos os registros do filtro, inclusive repasses entre empresas."""
        termo = normalizar(busca)
        testes = {
            ENTRADA: lambda e: e['direcao'] == ENTRADA,
            SAIDA: lambda e: e['direcao'] == SAIDA,
            'acordo': lambda e: e['acordo'],
            'recorrente': lambda e: e['recorrente'],
            'interno': lambda e: e['interno'],
            'presumido': lambda e: e['presumido'],
            'transitoria': lambda e: e['transitoria'],
            'divergente': lambda e: bool(e['divergencia']),
        }
        resultado = [
            e for e in self.eventos
            if (not fase or e['fase'] == fase)
            and (not tipo or testes[tipo](e))
            and (not natureza or e['natureza'] == natureza)
            and (not origem or e['origem_recorrencia'] == origem)
            and (not termo or termo in normalizar(e['nome'], e['documento'], e['titulo'], e['id']))
        ]
        return sorted(resultado, key=lambda e: (e['data'] or date.max, e['id']))

    def pendencias(self) -> list[dict]:
        def total(eventos):
            return {'qtd': len(eventos), 'valor': sum(e['valor'] for e in eventos)}

        previsoes = [e for e in self.base.previsoes_compra if self.empresa in {None, e['empresa']}]
        sem_extrato = [c for c in self.contas if c['saldo'] is None]
        antigas = [c for c in self.contas if c['desatualizada']]
        decimo = [
            e for e in self.da_fase(PROJETADO, ABERTO) if e['natureza'] == DECIMO_TERCEIRO
        ]
        lista = [
            {'codigo': 'sem_extrato', 'grupo': 'Saldos', 'qtd': len(sem_extrato), 'valor': None,
             'titulo': 'Contas sem extrato enviado',
             'texto': 'O saldo destas contas é desconhecido e não é tratado como zero. Envie o extrato em Contas a Pagar · Extratos e baixa.'},
            {'codigo': 'extrato_antigo', 'grupo': 'Saldos', 'qtd': len(antigas), 'valor': None,
             'titulo': 'Extratos anteriores a hoje',
             'texto': 'O saldo é o da data do extrato. Os movimentos depois dele não foram somados.'},
            {'codigo': 'abertos', 'grupo': 'Compromissos', 'fase': ABERTO, **total(self.da_fase(ABERTO)),
             'titulo': 'Títulos vencidos ou que vencem hoje',
             'texto': 'Continuam em aberto no MV e ficam fora da projeção, porque não têm data de pagamento programada.'},
            {'codigo': 'baixa_futura', 'grupo': 'Compromissos', 'fase': BAIXA_FUTURA, **total(self.da_fase(BAIXA_FUTURA)),
             'titulo': 'Baixas registradas com data futura',
             'texto': 'O MV já mostra estes títulos como pagos, em data depois de hoje. Não entram no realizado nem na projeção: confira se o pagamento vai mesmo acontecer.'},
            {'codigo': 'divergente', 'grupo': 'Compromissos', 'fase': REALIZADO, 'tipo': 'divergente',
             **total([e for e in self.da_fase(REALIZADO) if e['divergencia']]),
             'titulo': 'Pagos diferente da provisão',
             'texto': 'Pagamentos do mês com valor diferente da parcela (juros, multa, desconto ou parcial), em data diferente do vencimento, ou de títulos lançados no MV no próprio dia do pagamento, que não estavam provisionados.'},
            {'codigo': 'previsao_compra', 'grupo': 'Compromissos', **total(previsoes),
             'titulo': 'Previsões de ordem de compra',
             'texto': 'Provisões de materiais ainda sem nota. Não são somadas, como na tela Operação, para não contar duas vezes com a nota da mesma compra.'},
            {'codigo': 'sem_programacao', 'grupo': 'Recebimentos', 'fase': SEM_PROGRAMACAO, **total(self.da_fase(SEM_PROGRAMACAO)),
             'titulo': 'Remessas não recebidas sem previsão válida',
             'texto': 'A data prevista no MV já passou ou não existe. Ficam fora da projeção.'},
            {'codigo': 'transitoria', 'grupo': 'Classificação', 'fase': REALIZADO, 'tipo': 'transitoria',
             **total([e for e in self.da_fase(REALIZADO) if e['transitoria']]),
             'titulo': 'Pagamentos por conta transitória',
             'texto': 'Estão no realizado, mas a conta transitória do MV não é conta bancária. Confira se houve saída de dinheiro.'},
            {'codigo': 'presumido', 'grupo': 'Classificação', 'fase': PROJETADO, 'tipo': 'presumido',
             **total([e for e in self.da_fase(PROJETADO) if e['presumido']]),
             'titulo': 'Natureza presumida',
             'texto': 'Títulos projetados sem classificação no MV nem indício na descrição. Aparecem em Operação ou em A classificar.'},
            {'codigo': 'decimo_terceiro', 'grupo': 'Classificação', **total(decimo), 'sempre': True,
             'titulo': '13º salário',
             'texto': 'Só o que já foi lançado no MV. Não há provisão calculada, então o valor pode estar incompleto.'},
        ]
        if self.empresa is None:
            lista.insert(6, {
                'codigo': 'recebidas_sem_credito', 'grupo': 'Recebimentos', **self.base.recebidas_sem_credito,
                'titulo': 'Pagas no portal sem crédito no extrato',
                'texto': 'O portal do convênio informa pagamento, mas nenhum crédito do extrato foi vinculado. Não entram como realizado nem como previsão.',
            })
        visiveis = [p for p in lista if p['qtd'] or p.get('sempre')]
        return [{k: v for k, v in p.items() if k != 'sempre'} for p in visiveis]
