# ruff: noqa: PLR0913, PLR0917
"""Contas a Pagar · Decisões de pagamento da reunião diária da direção.

A direção financeira marca, título a título, o que deve ser pago em cada dia
("Pagar"); o operacional vê as decisões na mesma tela e acompanha, dia a dia,
o devido (títulos que vencem), o decidido e o realizado (baixas do MV).

- Leitura do MV: títulos, pagamentos e acordos lidos em partes
  (``_ler_titulos_todos``), guardados em cache curto. Só a alteração de
  vencimento grava no MV.
- Decisões: PostgreSQL oficial, só acréscimos. Desfazer ou trocar a data
  cancela a decisão anterior (com quem e quando) e nunca apaga a linha.
- Essencialidade: o nível de criticidade do fornecedor (Operação).
- Tipo: Acordo quando o título tem classificação ACORDO no MV e o
  vencimento já foi alterado (qualquer prorrogação em HISTORICO_PRORROGACAO);
  senão Recorrente (versão de recorrentes ativa ou, sem ativa, a última
  carregada) ou Normal. Regra só desta tela (decisão do financeiro, 23/12);
  as outras telas seguem a regra do financeiro v2.
- Histórico de vencimento por título: alterações registradas pelo Receita
  Certa (Postgres oficial, só acréscimos) e prorrogações do MV
  (HISTORICO_PRORROGACAO).
- Alterar vencimento: grava no MV como o "Prorrogar" da Central de
  Pagamento (``services.prorrogacao_mv``), com o login MV do operador, e
  registra no Receita Certa. Atrás de CP_PRORROGACAO_MV_HABILITADA.
"""

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from http import HTTPStatus
from threading import Lock
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from app_prontocardio.models import Usuario
from app_prontocardio.payables_priority import classification
from app_prontocardio.permissions import TELAS_PADRAO
from app_prontocardio.routers.contas_pagar import (
    FUSO_HOSPITAL,
    PROCESSO_PROVISAO_OC,
    SessionOracle,
    SessionPostgres,
    UsuarioAtual,
    _decimal,
    _identidade_fornecedor,
    _ler_titulos_todos,
    _normalizar_data,
    _pagamentos_manuais,
    _pagamentos_mv,
    _serializar_decimal,
    _tratamentos,
)
from app_prontocardio.routers.mv_identidade import (
    Config,
    _vinculo,
    configuracao,
)
from app_prontocardio.services import financeiro_v2, prorrogacao_mv
from app_prontocardio.services import mv_identidade as mv
from app_prontocardio.services import recorrencia as recorrencia_svc
from app_prontocardio.services.cache_mv import (
    cache_contas_pagar,
    chave_da_consulta,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix='/app_glosas/financeiro/contas-a-pagar/decisoes',
    tags=['contas-a-pagar-decisoes'],
)

SCHEMA = 'api_prontocardio'
TABELA = f'{SCHEMA}.contas_pagar_decisoes_pagamento'
PERFIS_GESTAO = {'ti', 'administrador'}
TELA_DIRECAO = 'contas_pagar_decisoes_direcao'
TELAS_LEITURA = (
    'contas_pagar_operacao',
    'contas_pagar_gestao',
    TELA_DIRECAO,
)
TABELA_VENCIMENTOS = f'{SCHEMA}.contas_pagar_vencimento_alteracoes'
# A tela só oferece a alteração quando a gravação no MV existir.
DIAS_MAXIMOS = 62
MAX_PARCELAS = 500
ZERO = Decimal('0')

DDL = (
    f"""CREATE TABLE IF NOT EXISTS {TABELA} (
        id bigserial PRIMARY KEY,
        codigo_parcela bigint NOT NULL,
        codigo_fornecedor varchar(200) NOT NULL,
        nome_fornecedor varchar(300) NOT NULL,
        data_pagamento date NOT NULL,
        valor numeric(14, 2) NOT NULL,
        tipo varchar(20) NOT NULL,
        nivel_criticidade smallint,
        observacao varchar(500),
        decidido_por integer NOT NULL,
        decidido_por_nome varchar(200) NOT NULL,
        decidido_em timestamp NOT NULL,
        cancelado_em timestamp,
        cancelado_por integer,
        cancelado_por_nome varchar(200)
    )""",
    # Uma decisão ativa por título; as canceladas ficam no histórico.
    f"""CREATE UNIQUE INDEX IF NOT EXISTS ux_cp_decisoes_parcela_ativa
        ON {TABELA} (codigo_parcela) WHERE cancelado_em IS NULL""",
    f"""CREATE INDEX IF NOT EXISTS ix_cp_decisoes_data
        ON {TABELA} (data_pagamento)""",
    # Alterações de vencimento pedidas no Receita Certa: só acréscimos.
    # codigo_historico_mv liga a linha à prorrogação gravada no MV.
    f"""CREATE TABLE IF NOT EXISTS {TABELA_VENCIMENTOS} (
        id bigserial PRIMARY KEY,
        codigo_parcela bigint NOT NULL,
        codigo_contas_pagar bigint,
        vencimento_anterior date NOT NULL,
        vencimento_novo date NOT NULL,
        codigo_motivo integer NOT NULL,
        motivo varchar(100),
        justificativa varchar(2000) NOT NULL,
        usuario_id integer NOT NULL,
        usuario_nome varchar(200) NOT NULL,
        login_mv varchar(30),
        alterado_em timestamp NOT NULL,
        situacao varchar(20) NOT NULL,
        detalhe varchar(500),
        codigo_historico_mv bigint
    )""",
    f"""CREATE INDEX IF NOT EXISTS ix_cp_venc_alteracoes_parcela
        ON {TABELA_VENCIMENTOS} (codigo_parcela)""",
)


_ddl_lock = Lock()
_ddl_aplicado = False


def garantir_tabela(session) -> None:
    """Cria as tabelas e índices uma vez por processo.

    O ``CREATE INDEX IF NOT EXISTS`` trava a tabela até o fim da transação:
    repetido em toda requisição, enfileirava as consultas simultâneas da
    pauta (7 a 18 s de espera). O commit logo após o DDL libera a trava.
    """
    global _ddl_aplicado  # noqa: PLW0603 -- marca de processo
    if _ddl_aplicado:
        return
    with _ddl_lock:
        if _ddl_aplicado:
            return
        for ddl in DDL:
            session.execute(text(ddl))
        session.commit()
        _ddl_aplicado = True


def _telas(usuario: Usuario) -> tuple:
    telas = usuario.telas_permitidas
    return TELAS_PADRAO if telas is None else tuple(telas)


def pode_decidir(usuario: Usuario) -> bool:
    return usuario.perfil in PERFIS_GESTAO or TELA_DIRECAO in _telas(usuario)


def leitor(usuario: UsuarioAtual) -> Usuario:
    telas = _telas(usuario)
    if usuario.perfil in PERFIS_GESTAO or any(
        t in telas for t in TELAS_LEITURA
    ):
        return usuario
    raise HTTPException(
        HTTPStatus.FORBIDDEN, 'Sem acesso às decisões de pagamento.'
    )


def direcao(usuario: UsuarioAtual) -> Usuario:
    if pode_decidir(usuario):
        return usuario
    raise HTTPException(
        HTTPStatus.FORBIDDEN,
        'Só a direção financeira registra decisões de pagamento.',
    )


Leitor = Annotated[Usuario, Depends(leitor)]
Direcao = Annotated[Usuario, Depends(direcao)]


def prorrogacao_habilitada() -> bool:
    """Alterar vencimento no MV ligado (CP_PRORROGACAO_MV_HABILITADA)."""
    return bool(configuracao().CP_PRORROGACAO_MV_HABILITADA)


def _hoje() -> date:
    return datetime.now(FUSO_HOSPITAL).date()


def _agora() -> datetime:
    return datetime.now(FUSO_HOSPITAL).replace(tzinfo=None)


# ---------------------------------------------------------------- MV

FILTROS_MV = {
    'data_inicio': None,
    'data_fim': None,
    'classificacao': None,
    # Quitados entram: o devido e o realizado de dias passados dependem deles.
    'incluir_pagos': 1,
    # Provisões de ordem de compra não são contas a pagar (como na Operação).
    'excluir_provisoes_oc': 1,
    'processo_provisao_oc': PROCESSO_PROVISAO_OC,
}


def _linhas_mv(oracle) -> list[dict]:
    return cache_contas_pagar.linhas(
        chave_da_consulta('decisoes-titulos-financeiros-v2', FILTROS_MV),
        lambda: _ler_titulos_todos(
            oracle, dict(FILTROS_MV), para_decisoes=True
        ),
    )


# Centro de custo vem do rateio do título (um título pode ter vários).
SQL_CENTROS_CUSTO = text(
    """
    SELECT r.cd_con_pag AS codigo_contas_pagar,
           r.cd_setor AS codigo,
           MAX(s.nm_setor) AS nome
      FROM dbamv.RATCON_PAG r
      LEFT JOIN dbamv.SETOR s ON s.cd_setor = r.cd_setor
     WHERE r.cd_con_pag IN :codigos
       AND r.cd_setor IS NOT NULL
     GROUP BY r.cd_con_pag, r.cd_setor
    """
).bindparams(bindparam('codigos', expanding=True))
LOTE_CENTROS_CUSTO = 900


def _ler_centros_de_custo(oracle, codigos) -> list[dict]:
    linhas = []
    for inicio in range(0, len(codigos), LOTE_CENTROS_CUSTO):
        lote = list(codigos[inicio : inicio + LOTE_CENTROS_CUSTO])
        linhas.extend(
            dict(row)
            for row in oracle.execute(
                SQL_CENTROS_CUSTO, {'codigos': lote}
            ).mappings()
        )
    return linhas


def centros_de_custo(oracle, codigos_contas_pagar) -> dict[int, list[dict]]:
    """Centros de custo do rateio de cada título (CON_PAG), por código."""
    codigos = tuple(
        sorted({
            int(codigo)
            for codigo in codigos_contas_pagar
            if codigo is not None
        })
    )
    if not codigos:
        return {}
    linhas = cache_contas_pagar.linhas(
        ('decisoes-centros-custo', codigos),
        lambda: _ler_centros_de_custo(oracle, codigos),
    )
    por_titulo: dict[int, list[dict]] = {}
    for row in linhas:
        por_titulo.setdefault(int(row['codigo_contas_pagar']), []).append({
            'codigo': int(row['codigo']),
            'nome': row.get('nome') or f'Setor {row["codigo"]}',
        })
    for centros in por_titulo.values():
        centros.sort(key=lambda centro: (centro['nome'], centro['codigo']))
    return por_titulo


class _CacheRecorrentes:
    """Marcas de recorrentes: versão ativa ou, sem ativa, a última carregada.

    A tela só exibe o tipo; não liga o recurso de recorrentes.
    """

    def __init__(self, ttl: float = 300):
        self._ttl = ttl
        self._lock = Lock()
        self._valor = None
        self._ate = 0.0

    def limpar(self) -> None:
        with self._lock:
            self._valor, self._ate = None, 0.0

    def obter(self, session) -> recorrencia_svc.Marcas:
        with self._lock:
            if self._valor is not None and self._ate > monotonic():
                return self._valor
        valor = _ler_marcas(session)
        with self._lock:
            self._valor, self._ate = valor, monotonic() + self._ttl
        return valor


def _ler_marcas(session) -> recorrencia_svc.Marcas:
    try:
        versao = session.execute(
            text(
                f"""SELECT versao FROM {recorrencia_svc.TABELA_VERSOES}
                ORDER BY ativa DESC, carregada_em DESC LIMIT 1"""
            )
        ).scalar()
        if versao is None:
            return recorrencia_svc.Marcas()
        return recorrencia_svc.ler_marcas_da_versao(session, versao)
    except SQLAlchemyError:
        session.rollback()
        return recorrencia_svc.Marcas()


marcas_recorrentes = _CacheRecorrentes()


CLASSIFICACAO_ACORDO = 'ACORDO'


def eh_acordo(row) -> bool:
    """Acordo nas Decisões: classificação ACORDO e vencimento alterado.

    Só a classificação exatamente ACORDO conta (CORRENTE EM ACORDO não), e a
    observação do título não entra. Alteração de vencimento = qualquer
    prorrogação do título no MV, vencido ou não na época.
    """
    classificacao = financeiro_v2.normalizar(row.get('classificacao')).strip()
    return (
        classificacao == CLASSIFICACAO_ACORDO
        and row.get('data_alteracao_vencimento') is not None
    )


def _tipo(row, marcas, acordo: bool) -> tuple[str, bool]:
    marca = recorrencia_svc.marca_do_titulo(
        marcas,
        row.get('cd_multi_empresa'),
        row.get('codigo_contas_pagar'),
        int(row['codigo_fornecedor'])
        if row.get('codigo_fornecedor') is not None
        else None,
    )
    recorrente = bool(marca['recorrente'])
    if acordo:
        return 'acordo', recorrente
    return ('recorrente' if recorrente else 'normal'), recorrente


def _codigo_opcional(valor):
    try:
        return int(valor) if valor is not None else None
    except (TypeError, ValueError):
        return None


def montar_titulos(linhas, pagamentos_manuais, tratamentos, marcas, hoje):
    """Títulos do MV com saldo, pagamentos por data, tipo e essencialidade."""
    titulos = []
    for row in linhas:
        if row.get('codigo_parcela_pk') is None:
            continue
        codigo = _identidade_fornecedor(row)
        parcela = int(row['codigo_parcela_pk'])
        valor = _decimal(row.get('valor_duplicata'))
        manual = sum(
            (
                item['valor_pago']
                for item in pagamentos_manuais.get(parcela, [])
                if item.get('codigo_fornecedor') == codigo
            ),
            ZERO,
        )
        honrado = min(
            valor, _decimal(row.get('valor_honrado_oracle')) + manual
        )
        quitado = row.get('tipo_quitacao') == 'quitado'
        saldo = ZERO if quitado else max(valor - honrado, ZERO)
        vencimento = _normalizar_data(row.get('data_vencimento'))
        original = _normalizar_data(row.get('vencimento_original'))
        tipo, recorrente = _tipo(row, marcas, eh_acordo(row))
        pagos = {}
        for pagamento in _pagamentos_mv(row.get('pagamentos_mv')):
            if not pagamento['data']:
                continue
            dia = date.fromisoformat(pagamento['data'])
            pagos[dia] = pagos.get(dia, ZERO) + _decimal(pagamento['valor'])
        criticidade = classification({
            **tratamentos.get(codigo, {}),
            'sem_cadastro': row.get('codigo_fornecedor') is None,
        })
        titulos.append({
            'codigo_parcela': parcela,
            'codigo_fornecedor': codigo,
            'nome_fornecedor': row.get('nome_fornecedor')
            or 'Fornecedor sem nome',
            'codigo_contas_pagar': row.get('codigo_contas_pagar'),
            'numero_documento': row.get('numero_documento'),
            'numero_parcela': row.get('numero_parcela'),
            'descricao_conta': row.get('descricao_conta'),
            'codigo_conta_contabil': _codigo_opcional(
                row.get('codigo_conta_contabil')
            ),
            'conta_contabil': row.get('conta_contabil'),
            # Processo do título no MV (CON_PAG.CD_PROCESSO).
            'codigo_processo': _codigo_opcional(row.get('codigo_processo')),
            'processo': row.get('processo'),
            'empresa': row.get('empresa'),
            'classificacao': row.get('classificacao'),
            'data_vencimento': vencimento,
            'data_vencimento_original': original,
            'valor': valor,
            'saldo': saldo,
            'quitado': quitado,
            'atrasado': bool(vencimento and vencimento < hoje and saldo > 0),
            'tipo': tipo,
            'recorrente': recorrente,
            'nivel_criticidade': criticidade['nivel_criticidade'],
            'criticidade_label': criticidade['criticidade_label'],
            'pagos': pagos,
        })
    return titulos


# ---------------------------------------------------------------- decisões


def _ler_decisoes(session, inicio: date, fim: date, parcelas) -> list[dict]:
    """Decisões ativas do período e as ativas dos títulos informados."""
    consulta = text(
        f"""SELECT id, codigo_parcela, codigo_fornecedor, nome_fornecedor,
               data_pagamento, valor, tipo, nivel_criticidade, observacao,
               decidido_por, decidido_por_nome, decidido_em
          FROM {TABELA}
         WHERE cancelado_em IS NULL
           AND (data_pagamento BETWEEN :inicio AND :fim
                OR codigo_parcela IN :parcelas)
         ORDER BY data_pagamento, id"""
    ).bindparams(bindparam('parcelas', expanding=True))
    linhas = session.execute(
        consulta,
        {'inicio': inicio, 'fim': fim, 'parcelas': list(parcelas) or [-1]},
    ).mappings()
    return [
        {
            **dict(linha),
            'codigo_parcela': int(linha['codigo_parcela']),
            'data_pagamento': _normalizar_data(linha['data_pagamento']),
            'valor': _decimal(linha['valor']),
        }
        for linha in linhas
    ]


def situacao_da_decisao(decisao, titulo, hoje) -> tuple[str, Decimal]:
    """(situação, pago desde a decisão) de uma decisão "Pagar".

    Pago: título sem saldo ou baixas desde o dia da decisão que cobrem o
    valor decidido. Parcial: houve baixa, mas menor. Não pago: a data
    decidida passou sem baixa. Aguardando: a data ainda não passou.
    """
    desde = decisao['decidido_em']
    desde = desde.date() if isinstance(desde, datetime) else desde
    pago = ZERO
    if titulo is not None:
        pago = sum(
            (v for dia, v in titulo['pagos'].items() if dia >= desde), ZERO
        )
    if titulo is not None and (
        titulo['saldo'] <= 0 or pago >= decisao['valor']
    ):
        return 'pago', decisao['valor']
    if pago > 0:
        return 'parcial', pago
    if decisao['data_pagamento'] < hoje:
        return 'nao_pago', ZERO
    return 'aguardando', ZERO


def _dias(inicio: date, fim: date):
    dia = inicio
    while dia <= fim:
        yield dia
        dia += timedelta(days=1)


FAIXAS_DO_DIA = ('valor', 'devido', 'decidido', 'realizado')
# Título sem vencimento: a baixa não soma no valor de nenhum dia.
_SEM_VENCIMENTO = object()


def _faixas():
    return dict.fromkeys(FAIXAS_DO_DIA, ZERO)


def _parte_vazia():
    return {
        **_faixas(),
        'pago_decidido': ZERO,
        'realizado_no_vencimento': ZERO,
    }


def distribuir_nos_dias(titulo, decisao) -> dict[date, dict]:
    """Em que dia cada parte do título entra e em qual faixa.

    Devido, decidido e realizado não se sobrepõem. Realizado = baixas
    feitas no dia. Valor do dia = devido + decidido + o pago dos títulos
    do dia (a baixa, em qualquer data, de título que vence no dia ou que
    foi decidido para o dia):

    - Com decisão "Pagar": o título vai para o dia da decisão. O que o MV
      baixou desde a decisão é realizado; o que falta do valor decidido é
      decidido; o resto do saldo é devido. Baixas anteriores à decisão
      ficam como realizado no dia em que foram feitas e somam no valor do
      dia do vencimento.
    - Sem decisão: cada baixa entra como realizado no dia do pagamento e
      soma no valor do dia do vencimento; o saldo em aberto entra como
      devido no dia do vencimento.

    Cada parte leva a marca ``decidida`` (vem da decisão) para separar o
    "pago sem decisão". O realizado se divide em ``realizado_no_vencimento``
    (baixa no próprio dia do vencimento do título) e, por diferença, o de
    outros vencimentos (atrasados, antecipados, decididos para o dia).
    """
    dias: dict[date, dict] = {}

    def parte_do(dia):
        return dias.setdefault(dia, _parte_vazia())

    def somar(dia, faixa, valor, decidida=False, valor_em=None):
        if dia is None or valor <= ZERO:
            return
        parte = parte_do(dia)
        parte[faixa] += valor
        if decidida and faixa == 'realizado':
            parte['pago_decidido'] += valor
        if faixa == 'realizado' and dia == vencimento:
            parte['realizado_no_vencimento'] += valor
        valor_em = dia if valor_em is None else valor_em
        if valor_em is not _SEM_VENCIMENTO:
            parte_do(valor_em)['valor'] += valor

    pagos = titulo['pagos'] if titulo is not None else {}
    saldo = titulo['saldo'] if titulo is not None else None
    vencimento = _SEM_VENCIMENTO
    if titulo is not None and titulo['data_vencimento'] is not None:
        vencimento = titulo['data_vencimento']
    if decisao is None:
        for dia, valor in pagos.items():
            somar(dia, 'realizado', valor, valor_em=vencimento)
        if saldo is not None:
            somar(titulo['data_vencimento'], 'devido', saldo)
        return dias
    desde = decisao['decidido_em']
    desde = desde.date() if isinstance(desde, datetime) else desde
    for dia, valor in pagos.items():
        if dia < desde:
            somar(dia, 'realizado', valor, valor_em=vencimento)
    dia = decisao['data_pagamento']
    realizado = max(
        sum((v for d, v in pagos.items() if d >= desde), ZERO),
        decisao.get('pago') or ZERO,
    )
    decidido = max(decisao['valor'] - realizado, ZERO)
    if saldo is not None:
        decidido = min(decidido, max(saldo, ZERO))
    somar(dia, 'realizado', realizado, decidida=True)
    somar(dia, 'decidido', decidido, decidida=True)
    if saldo is not None:
        somar(dia, 'devido', saldo - decidido)
    return dias


def montar_painel(
    titulos, decisoes, data: date, inicio: date, fim: date, hoje
):
    por_parcela = {t['codigo_parcela']: t for t in titulos}
    decisao_da_parcela = {d['codigo_parcela']: d for d in decisoes}
    for decisao in decisoes:
        situacao, pago = situacao_da_decisao(
            decisao, por_parcela.get(decisao['codigo_parcela']), hoje
        )
        decisao['situacao'] = situacao
        decisao['pago'] = pago

    calendario = {
        dia: {
            **_faixas(),
            'decidido_pago': ZERO,
            'decidido_pendente': ZERO,
            'realizado_no_vencimento': ZERO,
            'realizado_outros_vencimentos': ZERO,
            'titulos': 0,
            'decisoes': 0,
        }
        for dia in _dias(inicio, fim)
    }
    no_dia_da_parcela = {}
    distribuicoes = [
        (
            t['codigo_parcela'],
            distribuir_nos_dias(
                t, decisao_da_parcela.get(t['codigo_parcela'])
            ),
        )
        for t in titulos
    ] + [
        # Decisão de título que saiu do MV: conta só o que foi decidido.
        (d['codigo_parcela'], distribuir_nos_dias(None, d))
        for d in decisoes
        if d['codigo_parcela'] not in por_parcela
    ]
    for parcela, dias in distribuicoes:
        for dia, parte in dias.items():
            if dia == data:
                no_dia_da_parcela[parcela] = parte
            cel = calendario.get(dia)
            if cel is None:
                continue
            for faixa in FAIXAS_DO_DIA:
                cel[faixa] += parte[faixa]
            cel['decidido_pago'] += parte['pago_decidido']
            cel['decidido_pendente'] += parte['decidido']
            cel['realizado_no_vencimento'] += parte['realizado_no_vencimento']
            cel['realizado_outros_vencimentos'] += (
                parte['realizado'] - parte['realizado_no_vencimento']
            )
            cel['titulos'] += 1
    for decisao in decisoes:
        cel = calendario.get(decisao['data_pagamento'])
        if cel is not None:
            cel['decisoes'] += 1

    itens = []
    for titulo in titulos:
        decisao = decisao_da_parcela.get(titulo['codigo_parcela'])
        decidido_no_dia = (
            decisao is not None and decisao['data_pagamento'] == data
        )
        pago_no_dia = titulo['pagos'].get(data, ZERO)
        no_dia = no_dia_da_parcela.get(titulo['codigo_parcela'])
        if not (
            decidido_no_dia
            or titulo['data_vencimento'] == data
            or pago_no_dia > 0
            or no_dia is not None
        ):
            # Cada dia só com os vencimentos do dia (e o que foi decidido ou
            # pago nele); atrasados não entram na pauta de hoje.
            continue
        itens.append({
            **titulo,
            'pago_no_dia': pago_no_dia,
            'decisao': decisao,
            # Quanto o título soma em cada faixa do dia (zero quando foi
            # para outro dia).
            'no_dia': no_dia or _parte_vazia(),
        })
    itens.sort(
        key=lambda t: (
            -(t['nivel_criticidade'] or 0),
            t['nome_fornecedor'].casefold(),
            t['data_vencimento'] or date.max,
            t['codigo_parcela'],
        )
    )
    decisoes_do_dia = [d for d in decisoes if d['data_pagamento'] == data]
    partes = list(no_dia_da_parcela.values())
    resumo = {
        faixa: sum((p[faixa] for p in partes), ZERO) for faixa in FAIXAS_DO_DIA
    }
    resumo['decidido_pago'] = sum((p['pago_decidido'] for p in partes), ZERO)
    resumo['decidido_pendente'] = resumo['decidido']
    resumo['pago_sem_decisao'] = resumo['realizado'] - resumo['decidido_pago']
    resumo['realizado_no_vencimento'] = sum(
        (p['realizado_no_vencimento'] for p in partes), ZERO
    )
    resumo['realizado_outros_vencimentos'] = (
        resumo['realizado'] - resumo['realizado_no_vencimento']
    )
    resumo['decisoes'] = len(decisoes_do_dia)
    return calendario, itens, resumo


def vencidos_a_decidir(titulos, decisoes, hoje) -> list[dict]:
    """Vencidos em aberto sem decisão vigente (só na pauta de hoje).

    Ficam fora dos dias da pauta (cada dia só com os seus vencimentos) e
    dos totais do dia. Decisão para hoje ou depois tira o título daqui; uma
    decisão para um dia que já passou (não paga) devolve o título. Título
    com pagamento hoje fica só na pauta do dia (não aparece duas vezes).
    """
    decisao_da_parcela = {d['codigo_parcela']: d for d in decisoes}
    vencidos = []
    for titulo in titulos:
        decisao = decisao_da_parcela.get(titulo['codigo_parcela'])
        if (
            titulo['saldo'] > 0
            and titulo['data_vencimento'] is not None
            and titulo['data_vencimento'] < hoje
            and (decisao is None or decisao['data_pagamento'] < hoje)
            # Pago em parte hoje já está na pauta do dia.
            and titulo['pagos'].get(hoje, ZERO) <= 0
        ):
            vencidos.append({
                **titulo,
                'pago_no_dia': ZERO,
                'decisao': decisao,
                'vencido_a_decidir': True,
            })
    vencidos.sort(
        key=lambda t: (
            -(t['nivel_criticidade'] or 0),
            t['nome_fornecedor'].casefold(),
            t['data_vencimento'],
            t['codigo_parcela'],
        )
    )
    return vencidos


# ---------------------------------------------------------------- saída


def _texto(valor):
    if isinstance(valor, Decimal):
        return _serializar_decimal(valor)
    if isinstance(valor, datetime):
        return valor.isoformat(timespec='seconds')
    if isinstance(valor, date):
        return valor.isoformat()
    return valor


def _serializar_decisao(decisao):
    if decisao is None:
        return None
    return {chave: _texto(valor) for chave, valor in decisao.items()}


def _serializar_item(item):
    return {
        **{
            chave: _texto(valor)
            for chave, valor in item.items()
            if chave not in {'pagos', 'decisao', 'no_dia'}
        },
        'decisao': _serializar_decisao(item['decisao']),
        **(
            {
                'no_dia': {
                    chave: _texto(valor)
                    for chave, valor in item['no_dia'].items()
                }
            }
            if 'no_dia' in item
            else {}
        ),
    }


def _periodo(data, inicio, fim):
    if inicio is None or fim is None:
        # Semana de segunda a domingo do dia escolhido.
        inicio = data - timedelta(days=data.weekday())
        fim = inicio + timedelta(days=6)
    if inicio > fim:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            'A data inicial não pode ser posterior à final.',
        )
    if (fim - inicio).days >= DIAS_MAXIMOS:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            f'O calendário aceita até {DIAS_MAXIMOS} dias.',
        )
    return inicio, fim


@router.get('')
def painel(
    usuario: Leitor,
    session: SessionPostgres,
    oracle: SessionOracle,
    data: date | None = None,
    inicio: date | None = None,
    fim: date | None = None,
):
    hoje = _hoje()
    data = data or hoje
    inicio, fim = _periodo(data, inicio, fim)
    try:
        linhas = _linhas_mv(oracle)
    except SQLAlchemyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'Não foi possível consultar os títulos no MV. Tente novamente.',
        ) from exc
    garantir_tabela(session)
    titulos = montar_titulos(
        linhas,
        _pagamentos_manuais(session),
        _tratamentos(session),
        marcas_recorrentes.obter(session),
        hoje,
    )
    parcelas_em_aberto = [
        t['codigo_parcela'] for t in titulos if t['saldo'] > 0
    ]
    decisoes = _ler_decisoes(session, inicio, fim, parcelas_em_aberto)
    calendario, itens, resumo = montar_painel(
        titulos, decisoes, data, inicio, fim, hoje
    )
    vencidos = (
        vencidos_a_decidir(titulos, decisoes, hoje) if data == hoje else []
    )
    resumo['vencidos_a_decidir'] = sum((t['saldo'] for t in vencidos), ZERO)
    resumo['vencidos_a_decidir_titulos'] = len(vencidos)
    centros_indisponiveis = False
    try:
        centros = centros_de_custo(
            oracle,
            [item.get('codigo_contas_pagar') for item in [*itens, *vencidos]],
        )
    except SQLAlchemyError:
        # A pauta abre sem o centro de custo; a tela avisa.
        centros, centros_indisponiveis = {}, True
    for item in [*itens, *vencidos]:
        codigo = _codigo_opcional(item.get('codigo_contas_pagar'))
        item['centros_custo'] = centros.get(codigo, [])
    return {
        'centros_custo_indisponiveis': centros_indisponiveis,
        'data': data.isoformat(),
        'hoje': hoje.isoformat(),
        'inicio': inicio.isoformat(),
        'fim': fim.isoformat(),
        'pode_decidir': pode_decidir(usuario),
        'pode_alterar_vencimento': prorrogacao_habilitada(),
        'resumo': {chave: _texto(valor) for chave, valor in resumo.items()},
        'calendario': [
            {
                'data': dia.isoformat(),
                **{chave: _texto(valor) for chave, valor in totais.items()},
            }
            for dia, totais in calendario.items()
        ],
        'totais_periodo': {
            chave: _texto(
                sum((dia[chave] for dia in calendario.values()), ZERO)
                if isinstance(next(iter(calendario.values()))[chave], Decimal)
                else sum(dia[chave] for dia in calendario.values())
            )
            for chave in next(iter(calendario.values()))
        },
        'itens': [_serializar_item(item) for item in itens],
        'vencidos_a_decidir': [_serializar_item(item) for item in vencidos],
    }


# ------------------------------------------------- histórico de vencimento

SQL_HISTORICO_MV = text("""
SELECT h.cd_historico_prorrogacao AS codigo_historico_mv,
       h.dt_prorrogacao AS alterado_em,
       h.dt_vencimento_ant AS vencimento_anterior,
       h.dt_vencimento_nova AS vencimento_novo,
       h.cd_motivo_prorrogacao AS codigo_motivo,
       m.ds_motivo_prorrogacao AS motivo,
       h.ds_observacao AS justificativa,
       h.cd_usuario AS login_mv,
       u.nm_usuario AS usuario_nome
  FROM dbamv.historico_prorrogacao h
  LEFT JOIN dbamv.motivo_prorrogacao m
    ON m.cd_motivo_prorrogacao = h.cd_motivo_prorrogacao
  LEFT JOIN dbasgu.usuarios u ON u.cd_usuario = h.cd_usuario
 WHERE h.cd_itcon_pag = :parcela
   AND h.tp_prorrogacao = 'PAG'
""")

SQL_MOTIVOS_MV = text("""
SELECT cd_motivo_prorrogacao AS codigo, ds_motivo_prorrogacao AS nome
  FROM dbamv.motivo_prorrogacao
 WHERE tp_motivo = 'P' AND sn_ativo = 'S'
 ORDER BY cd_motivo_prorrogacao
""")


def _ler_historico_mv(oracle, parcela: int) -> list[dict]:
    resultado = oracle.execute(SQL_HISTORICO_MV, {'parcela': parcela})
    return [dict(row) for row in resultado.mappings()]


def _ler_motivos_mv(oracle) -> list[dict]:
    return [dict(row) for row in oracle.execute(SQL_MOTIVOS_MV).mappings()]


def _ler_alteracoes(session, parcela: int) -> list[dict]:
    resultado = session.execute(
        text(f"""
        SELECT id, alterado_em, vencimento_anterior, vencimento_novo,
               codigo_motivo, motivo, justificativa, login_mv, usuario_nome,
               situacao, detalhe, codigo_historico_mv
          FROM {TABELA_VENCIMENTOS}
         WHERE codigo_parcela = :parcela
        """),
        {'parcela': parcela},
    )
    return [dict(row) for row in resultado.mappings()]


def _data_hora(valor):
    if isinstance(valor, datetime):
        return valor
    if isinstance(valor, date):
        return datetime(valor.year, valor.month, valor.day)
    return datetime.min


def juntar_historico(alteracoes, prorrogacoes_mv) -> list[dict]:
    """Alterações do Receita Certa e prorrogações do MV, mais recentes antes.

    Uma alteração do Receita Certa já gravada no MV aparece uma vez só (a do
    Receita Certa, que tem a justificativa completa e o usuário do sistema).
    """
    gravadas = {
        a['codigo_historico_mv']
        for a in alteracoes
        if a.get('codigo_historico_mv') is not None
    }
    linhas = [{**a, 'origem': 'receita_certa'} for a in alteracoes] + [
        {**p, 'origem': 'mv', 'situacao': 'gravado_mv'}
        for p in prorrogacoes_mv
        if p.get('codigo_historico_mv') not in gravadas
    ]
    linhas.sort(key=lambda h: _data_hora(h.get('alterado_em')), reverse=True)
    campos = (
        'origem',
        'alterado_em',
        'vencimento_anterior',
        'vencimento_novo',
        'codigo_motivo',
        'motivo',
        'justificativa',
        'login_mv',
        'usuario_nome',
        'situacao',
        'detalhe',
    )
    return [{c: _texto(h.get(c)) for c in campos} for h in linhas]


@router.get('/vencimentos/{codigo_parcela}')
def historico_de_vencimento(
    codigo_parcela: int,
    usuario: Leitor,
    session: SessionPostgres,
    oracle: SessionOracle,
):
    garantir_tabela(session)
    alteracoes = _ler_alteracoes(session, codigo_parcela)
    mv_indisponivel = False
    try:
        prorrogacoes = _ler_historico_mv(oracle, codigo_parcela)
        motivos = _ler_motivos_mv(oracle)
    except SQLAlchemyError:
        # O histórico do Receita Certa abre mesmo sem o MV; a tela avisa.
        prorrogacoes, motivos, mv_indisponivel = [], [], True
    return {
        'codigo_parcela': codigo_parcela,
        'historico': juntar_historico(alteracoes, prorrogacoes),
        'historico_mv_indisponivel': mv_indisponivel,
        'motivos': [
            {'codigo': int(m['codigo']), 'nome': m['nome']} for m in motivos
        ],
        # Como no MV: quem tem acesso à tela altera, com o próprio login MV
        # (a direção não precisa aprovar).
        'pode_alterar_vencimento': prorrogacao_habilitada(),
        'login_mv': _login_mv(session, usuario),
    }


def _login_mv(session, usuario) -> dict:
    vinculo = _vinculo(session, usuario.id)
    return {
        'pode_gravar': bool(vinculo['pode_gravar_no_mv']),
        'login': vinculo.get('cd_usuario_mv'),
    }


def refletir_no_cache(parcela: int, novo: date, hoje: date) -> int:
    """Leva o vencimento gravado no MV às linhas em cache, na hora.

    Sem isso a pauta (cache de 5 min) mostraria a data antiga. A alteração
    também conta como prorrogação para a regra de Acordo, como no MV.
    """

    def alterar(linha):
        codigo = linha.get('codigo_parcela_pk')
        if codigo is None or 'data_vencimento' not in linha:
            return None
        try:
            if int(codigo) != parcela:
                return None
        except (TypeError, ValueError):
            return None
        linha['data_vencimento'] = novo
        if 'data_alteracao_vencimento' in linha:
            linha['data_alteracao_vencimento'] = (
                linha['data_alteracao_vencimento'] or hoje
            )
        return linha

    return cache_contas_pagar.atualizar_linhas(alterar)


class ProrrogacaoInput(BaseModel):
    vencimento_atual: date | None = None
    vencimento_novo: date
    codigo_motivo: int = Field(gt=0)
    justificativa: str = Field(min_length=10, max_length=2000)


def _sessao_mv(vinculo: dict, usuario, config):
    return mv.sessao_mv(
        vinculo['cd_usuario_mv'],
        proxy_user=config.MV_PROXY_USER,
        proxy_password=config.MV_PROXY_PASSWORD,
        dsn=mv.dsn_do_oracle(config.ORACLE_DATABASE_URL),
        usuario_id=usuario.id,
    )


SQL_REGISTRAR_ALTERACAO = text(f"""
INSERT INTO {TABELA_VENCIMENTOS} (
    codigo_parcela, codigo_contas_pagar, vencimento_anterior,
    vencimento_novo, codigo_motivo, motivo, justificativa, usuario_id,
    usuario_nome, login_mv, alterado_em, situacao, detalhe,
    codigo_historico_mv
) VALUES (
    :parcela, :contas_pagar, :anterior, :novo, :codigo_motivo, :motivo,
    :justificativa, :usuario_id, :usuario_nome, :login, :agora,
    'gravado_mv', NULL, :codigo_historico_mv
)
""")


@router.post('/vencimentos/{codigo_parcela}')
def alterar_vencimento(
    codigo_parcela: int,
    payload: ProrrogacaoInput,
    usuario: Leitor,
    session: SessionPostgres,
    config: Config,
):
    """Altera o vencimento no MV (Prorrogar) com o login MV do operador.

    Uma transação no MV: trava a parcela, confere motivo e impostos, muda o
    vencimento e grava HISTORICO_PRORROGACAO. Qualquer erro desfaz tudo.
    """
    if not config.CP_PRORROGACAO_MV_HABILITADA:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'A alteração de vencimento no MV está desligada.',
        )
    vinculo = _vinculo(session, usuario.id)
    if not vinculo['pode_gravar_no_mv']:
        raise HTTPException(
            HTTPStatus.PRECONDITION_FAILED, 'Entre com o seu login MV antes.'
        )
    garantir_tabela(session)
    justificativa = payload.justificativa.strip()
    agora = _agora()
    with _sessao_mv(vinculo, usuario, config) as conexao:
        try:
            gravado = prorrogacao_mv.prorrogar(
                conexao.cursor(),
                parcela=codigo_parcela,
                vencimento_atual=payload.vencimento_atual,
                vencimento_novo=payload.vencimento_novo,
                codigo_motivo=payload.codigo_motivo,
                observacao=justificativa,
                login_mv=vinculo['cd_usuario_mv'],
                agora=agora,
            )
            conexao.commit()
        except prorrogacao_mv.ProrrogacaoRecusada as exc:
            conexao.rollback()
            raise HTTPException(exc.status, exc.mensagem) from exc
        except Exception as exc:
            conexao.rollback()
            _, mensagem = prorrogacao_mv.erro_oracle(exc)
            logger.warning(
                'Prorrogação da parcela %s desfeita: %s',
                codigo_parcela,
                mensagem,
            )
            raise HTTPException(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                f'O MV recusou a alteração; nada foi gravado. {mensagem}',
            ) from exc

    refletir_no_cache(codigo_parcela, gravado['vencimento_novo'], agora.date())
    aviso = None
    try:
        session.execute(
            SQL_REGISTRAR_ALTERACAO,
            {
                'parcela': codigo_parcela,
                'contas_pagar': gravado['codigo_contas_pagar'],
                'anterior': gravado['vencimento_anterior'],
                'novo': gravado['vencimento_novo'],
                'codigo_motivo': payload.codigo_motivo,
                'motivo': (gravado['motivo'] or '')[:100] or None,
                'justificativa': justificativa,
                'usuario_id': usuario.id,
                'usuario_nome': usuario.nome[:200],
                'login': vinculo['cd_usuario_mv'],
                'agora': agora,
                'codigo_historico_mv': gravado['codigo_historico_mv'],
            },
        )
        session.commit()
    except SQLAlchemyError:
        # O MV já gravou (vale o histórico do MV); só o registro local falhou.
        session.rollback()
        logger.exception(
            'Prorrogação %s gravada no MV sem registro no Receita Certa',
            gravado['codigo_historico_mv'],
        )
        aviso = (
            'Gravado no MV, mas o registro no Receita Certa falhou; '
            'o histórico mostra a prorrogação do MV.'
        )
    anterior = gravado['vencimento_anterior']
    return {
        'detail': 'Vencimento alterado no MV: '
        f'{anterior.strftime("%d/%m/%Y") if anterior else "-"} → '
        f'{gravado["vencimento_novo"].strftime("%d/%m/%Y")}. '
        'A pauta já mostra a nova data.',
        'aviso': aviso,
        'codigo_parcela': codigo_parcela,
        'codigo_historico_mv': gravado['codigo_historico_mv'],
        'vencimento_anterior': _texto(anterior),
        'vencimento_novo': _texto(gravado['vencimento_novo']),
        'login_mv': vinculo['cd_usuario_mv'],
    }


class DecisaoInput(BaseModel):
    data: date
    parcelas: list[int] = Field(min_length=1, max_length=MAX_PARCELAS)
    observacao: str | None = Field(default=None, max_length=500)


class CancelamentoInput(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=MAX_PARCELAS)


@router.post('')
def decidir(
    payload: DecisaoInput,
    usuario: Direcao,
    session: SessionPostgres,
    oracle: SessionOracle,
):
    hoje = _hoje()
    if payload.data < hoje:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            'A decisão de pagar vale para hoje ou para um dia futuro.',
        )
    try:
        linhas = _linhas_mv(oracle)
    except SQLAlchemyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'Não foi possível conferir os títulos no MV. Tente novamente.',
        ) from exc
    garantir_tabela(session)
    titulos = {
        t['codigo_parcela']: t
        for t in montar_titulos(
            linhas,
            _pagamentos_manuais(session),
            _tratamentos(session),
            marcas_recorrentes.obter(session),
            hoje,
        )
    }
    parcelas = list(dict.fromkeys(payload.parcelas))
    invalidas = [
        p for p in parcelas if p not in titulos or titulos[p]['saldo'] <= 0
    ]
    if invalidas:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            'Títulos sem saldo em aberto no MV: '
            + ', '.join(str(p) for p in invalidas[:20]),
        )
    agora = _agora()
    observacao = (payload.observacao or '').strip() or None
    # Nova decisão do mesmo título substitui a anterior (fica no histórico).
    session.execute(
        text(
            f"""UPDATE {TABELA}
               SET cancelado_em = :agora, cancelado_por = :usuario,
                   cancelado_por_nome = :nome
             WHERE cancelado_em IS NULL AND codigo_parcela IN :parcelas"""
        ).bindparams(bindparam('parcelas', expanding=True)),
        {
            'agora': agora,
            'usuario': usuario.id,
            'nome': usuario.nome,
            'parcelas': parcelas,
        },
    )
    for parcela in parcelas:
        titulo = titulos[parcela]
        session.execute(
            text(
                f"""INSERT INTO {TABELA} (
                    codigo_parcela, codigo_fornecedor, nome_fornecedor,
                    data_pagamento, valor, tipo, nivel_criticidade,
                    observacao, decidido_por, decidido_por_nome, decidido_em
                ) VALUES (
                    :parcela, :fornecedor, :nome_fornecedor, :data, :valor,
                    :tipo, :nivel, :observacao, :usuario, :nome, :agora
                )"""
            ),
            {
                'parcela': parcela,
                'fornecedor': str(titulo['codigo_fornecedor']),
                'nome_fornecedor': titulo['nome_fornecedor'][:300],
                'data': payload.data,
                'valor': titulo['saldo'],
                'tipo': titulo['tipo'],
                'nivel': titulo['nivel_criticidade'],
                'observacao': observacao,
                'usuario': usuario.id,
                'nome': usuario.nome,
                'agora': agora,
            },
        )
    session.commit()
    total = sum((titulos[p]['saldo'] for p in parcelas), ZERO)
    return {
        'detail': f'{len(parcelas)} título(s) marcado(s) para pagar em '
        f'{payload.data.strftime("%d/%m/%Y")}.',
        'quantidade': len(parcelas),
        'valor': _serializar_decimal(total),
    }


@router.post('/cancelar')
def cancelar(
    payload: CancelamentoInput,
    usuario: Direcao,
    session: SessionPostgres,
):
    garantir_tabela(session)
    canceladas = session.execute(
        text(
            f"""UPDATE {TABELA}
               SET cancelado_em = :agora, cancelado_por = :usuario,
                   cancelado_por_nome = :nome
             WHERE cancelado_em IS NULL AND id IN :ids"""
        ).bindparams(bindparam('ids', expanding=True)),
        {
            'agora': _agora(),
            'usuario': usuario.id,
            'nome': usuario.nome,
            'ids': list(dict.fromkeys(payload.ids)),
        },
    ).rowcount
    session.commit()
    return {
        'detail': f'{canceladas} decisão(ões) desfeita(s).',
        'quantidade': canceladas,
    }
