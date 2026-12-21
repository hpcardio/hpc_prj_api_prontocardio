"""Contas a Pagar · Fornecedores recorrentes: carga, conferência e histórico.

- Versões (TI e administrador): carrega o pacote do financeiro no PostgreSQL
  oficial com chave (versão, empresa, título), sem duplicar ao repetir a
  mesma versão e recusando conteúdo diferente sob o mesmo nome; ativa uma
  versão por vez. Nada é gravado no MV.
- Conferência: compara a versão com os títulos do MV (empresa + título,
  fornecedor conferido), separando divergências, ausentes, sem parcelas e
  lançamentos dos mesmos fornecedores fora do pacote ou depois do corte.
- Histórico: mês de lançamento, pagos e em aberto, bruto uma vez por título e
  líquido (soma de VL_DUPLICATA) com os valores atuais do MV.
- Revisão (financeiro: tela Gestão, TI e administrador): títulos lançados
  depois do corte, sem classificação na versão ativa, com o grupo sugerido
  pelo histórico; a validação grava revisor, data, motivo e versão no
  PostgreSQL oficial, sem alterar o pacote nem o MV.

O atalho "Recorrentes" da Operação usa as marcas da versão ativa (ver
routers/contas_pagar.py) e liga com CP_RECORRENTES_HABILITADO.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app_prontocardio.models import Usuario
from app_prontocardio.panel_cache import CacheBusyError, SingleFlightTTLCache
from app_prontocardio.permissions import TELAS_PADRAO
from app_prontocardio.routers.contas_pagar import recorrencia_habilitada
from app_prontocardio.routers.contas_pagar_nfse import (
    FUSO_HOSPITAL,
    SessionOracle,
    SessionPostgres,
    UsuarioAtual,
)
from app_prontocardio.services import recorrencia as regras
from app_prontocardio.services.payables_mv import read_payables_rows

router = APIRouter(
    prefix='/app_glosas/financeiro/contas-a-pagar/recorrentes',
    tags=['contas-a-pagar-recorrentes'],
)

PERFIS_GESTAO = {'ti', 'administrador'}
TELA_OPERACAO = 'contas_pagar_operacao'
TELA_REVISAO = 'contas_pagar_gestao'
MAX_REVISOES = 500
DIAS_MAXIMOS = 366
LIMITE_LISTA = 500
CENARIOS_HISTORICO = ('recorrente', 'cenario_47', 'fora', 'todos')


def gestor(usuario: UsuarioAtual) -> Usuario:
    if usuario.perfil in PERFIS_GESTAO:
        return usuario
    raise HTTPException(
        HTTPStatus.FORBIDDEN, 'Só TI ou administrador gerenciam as versões.'
    )


def leitor(usuario: UsuarioAtual) -> Usuario:
    """Histórico: quem vê a Operação, com o recurso ligado; TI e
    administrador também com o recurso desligado (homologação)."""
    if usuario.perfil in PERFIS_GESTAO:
        return usuario
    telas = usuario.telas_permitidas
    if TELA_OPERACAO not in (TELAS_PADRAO if telas is None else telas):
        raise HTTPException(HTTPStatus.FORBIDDEN, 'Sem acesso à Operação.')
    if not recorrencia_habilitada():
        raise HTTPException(
            HTTPStatus.CONFLICT, 'O recurso de recorrentes está desligado.'
        )
    return usuario


def revisor(usuario: UsuarioAtual) -> Usuario:
    """Validação dos títulos novos: o financeiro (tela Gestão), TI e
    administrador."""
    telas = usuario.telas_permitidas
    if usuario.perfil in PERFIS_GESTAO or TELA_REVISAO in (
        TELAS_PADRAO if telas is None else telas
    ):
        return usuario
    raise HTTPException(
        HTTPStatus.FORBIDDEN, 'Só o financeiro (tela Gestão) revisa títulos.'
    )


Gestor = Annotated[Usuario, Depends(gestor)]
Leitor = Annotated[Usuario, Depends(leitor)]
Revisor = Annotated[Usuario, Depends(revisor)]


def _agora() -> datetime:
    return datetime.now(FUSO_HOSPITAL).replace(tzinfo=None)


def _hoje() -> date:
    return datetime.now(FUSO_HOSPITAL).date()


# ---------------------------------------------------------------- versões


class PacoteInput(BaseModel):
    versao: str = Field(max_length=40)
    grupos: list[dict] = Field(max_length=5000)
    titulos: list[dict] = Field(max_length=regras.MAX_TITULOS)
    controle: list[list] = Field(max_length=200)


class AtivacaoInput(BaseModel):
    observacao: str | None = Field(default=None, max_length=500)


def _versao_json(item: dict) -> dict:
    return {
        chave: valor.isoformat() if isinstance(valor, datetime) else valor
        for chave, valor in item.items()
    }


@router.get('/versoes')
def listar_versoes(_: Gestor, session: SessionPostgres):
    versoes = [_versao_json(v) for v in regras.listar_versoes(session)]
    session.commit()
    return {'habilitada': recorrencia_habilitada(), 'versoes': versoes}


@router.post('/versoes', status_code=HTTPStatus.CREATED)
def carregar_versao(
    payload: PacoteInput, usuario: Gestor, session: SessionPostgres
):
    try:
        resumo = regras.carregar(
            session,
            payload.versao,
            payload.grupos,
            payload.titulos,
            payload.controle,
            usuario.id,
            _agora(),
        )
    except regras.PacoteInvalido as exc:
        session.rollback()
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            {'mensagem': 'Pacote recusado.', 'erros': exc.erros},
        ) from exc
    except regras.VersaoConflitante as exc:
        session.rollback()
        raise HTTPException(HTTPStatus.CONFLICT, str(exc)) from exc
    session.commit()
    return resumo


@router.post('/versoes/{versao}/ativar')
def ativar_versao(
    versao: str,
    payload: AtivacaoInput,
    usuario: Gestor,
    session: SessionPostgres,
):
    try:
        regras.ativar(
            session, versao, usuario.id, _agora(), payload.observacao
        )
    except LookupError as exc:
        session.rollback()
        raise HTTPException(
            HTTPStatus.NOT_FOUND, 'Versão não encontrada.'
        ) from exc
    session.commit()
    return {'versao': versao, 'ativa': True}


@router.post('/versoes/desativar')
def desativar_versoes(usuario: Gestor, session: SessionPostgres):
    regras.desativar(session, usuario.id, _agora())
    session.commit()
    return {'ativa': None}


# ---------------------------------------------------------------- MV

# Mesma leitura do conferencia.sql do pacote, sem o filtro de empresa (o
# recorte é feito aqui) e com o líquido somado por título antes da junção.
SQL_TITULOS_LANCADOS = text("""
SELECT c.cd_multi_empresa AS empresa,
       c.cd_fornecedor AS fornecedor,
       MAX(NVL(f.nm_fornecedor, c.ds_fornecedor)) AS nome_fornecedor,
       c.cd_con_pag AS titulo,
       MAX(c.nr_documento) AS documento,
       MAX(TRUNC(c.dt_lancamento)) AS lancamento,
       MAX(ROUND(c.vl_bruto_conta * 100)) AS bruto_cent,
       MAX(p.liquido_cent) AS liquido_cent,
       MAX(NVL(p.parcelas, 0)) AS parcelas,
       MAX(cl.ds_class_conta_fnfi) AS classificacao
  FROM dbamv.con_pag c
  LEFT JOIN (
       SELECT i.cd_con_pag,
              ROUND(SUM(i.vl_duplicata) * 100) AS liquido_cent,
              COUNT(*) AS parcelas
         FROM dbamv.itcon_pag i
         JOIN dbamv.con_pag cc ON cc.cd_con_pag = i.cd_con_pag
        WHERE cc.dt_lancamento >= :inicio
          AND cc.dt_lancamento < :fim_exclusivo
        GROUP BY i.cd_con_pag
  ) p ON p.cd_con_pag = c.cd_con_pag
  LEFT JOIN dbamv.fornecedor f ON f.cd_fornecedor = c.cd_fornecedor
  LEFT JOIN dbamv.classificacao_conta_fnfi cl
         ON cl.cd_class_conta_fnfi = c.cd_class_conta_fnfi
 WHERE c.dt_lancamento >= :inicio
   AND c.dt_lancamento < :fim_exclusivo
 GROUP BY c.cd_multi_empresa, c.cd_fornecedor, c.cd_con_pag
""")

_cache_mv: SingleFlightTTLCache[tuple[date, date], list] = (
    SingleFlightTTLCache(ttl_seconds=300, stale_seconds=900, wait_seconds=60)
)


def _trimestres(inicio: date, fim_exclusivo: date):
    """Períodos de até três meses (fim exclusivo). Um ano de lançamentos
    (~23 mil títulos) levava 12 s numa leitura; cada trimestre leva ~3 s,
    longe do limite de 20 s por chamada ao MV."""
    atual = inicio
    while atual < fim_exclusivo:
        mes = atual.month + 3
        proximo = date(atual.year + (mes - 1) // 12, (mes - 1) % 12 + 1, 1)
        yield atual, min(proximo, fim_exclusivo)
        atual = proximo


def _titulos_mv(oracle, inicio: date, fim_exclusivo: date) -> list[dict]:
    def carregar():
        return [
            {
                'empresa': int(linha['empresa']),
                'fornecedor': int(linha['fornecedor'])
                if linha['fornecedor'] is not None
                else None,
                'nome_fornecedor': linha['nome_fornecedor'],
                'titulo': int(linha['titulo']),
                'documento': linha['documento'],
                'lancamento': linha['lancamento'].date()
                if isinstance(linha['lancamento'], datetime)
                else linha['lancamento'],
                'bruto_cent': int(linha['bruto_cent'] or 0),
                'liquido_cent': int(linha['liquido_cent'])
                if linha['liquido_cent'] is not None
                else None,
                'parcelas': int(linha['parcelas'] or 0),
                'natureza': (linha.get('classificacao') or '').strip()
                or 'Sem classificação',
            }
            for de, ate in _trimestres(inicio, fim_exclusivo)
            for linha in read_payables_rows(
                oracle,
                SQL_TITULOS_LANCADOS,
                {'inicio': de, 'fim_exclusivo': ate},
            )
        ]

    try:
        return _cache_mv.get_or_load((inicio, fim_exclusivo), carregar)
    except CacheBusyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'A consulta ao MV ainda está em andamento. Tente de novo.',
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE,
            'Não foi possível consultar os títulos no MV.',
        ) from exc


def _marcas_da_versao(session, versao: str) -> regras.Marcas:
    regras.garantir_tabelas(session)
    if (
        session.execute(
            text(
                f'SELECT 1 FROM {regras.TABELA_VERSOES} WHERE versao = :versao'
            ),
            {'versao': versao},
        ).scalar()
        is None
    ):
        raise HTTPException(HTTPStatus.NOT_FOUND, 'Versão não encontrada.')
    return regras.ler_marcas_da_versao(session, versao)


def _somar(titulos) -> list[int]:
    return [
        len(titulos),
        sum(t['bruto_cent'] for t in titulos),
        sum(t['liquido_cent'] or 0 for t in titulos),
    ]


@router.get('/versoes/{versao}/conferencia')
def conferir_versao(  # noqa: PLR0914 - um bloco por situação do guia
    versao: str,
    _: Gestor,
    session: SessionPostgres,
    oracle: SessionOracle,
):
    marcas = _marcas_da_versao(session, versao)
    session.commit()
    pacote = regras.titulos_da_versao(session, versao)
    session.commit()
    if not pacote:
        raise HTTPException(HTTPStatus.NOT_FOUND, 'Versão sem títulos.')
    inicio = date(min(t['lancamento'] for t in pacote).year, 1, 1)
    corte = max(t['lancamento'] for t in pacote)
    fim_exclusivo = corte + timedelta(days=1)
    hoje = _hoje()
    mv = {
        (t['empresa'], t['titulo']): t
        for t in _titulos_mv(oracle, inicio, fim_exclusivo)
    }
    posteriores_mv = (
        _titulos_mv(oracle, fim_exclusivo, hoje + timedelta(days=1))
        if hoje >= fim_exclusivo
        else []
    )
    situacoes = defaultdict(list)
    conferidos = []
    for t in pacote:
        atual = mv.get((t['empresa'], t['titulo']))
        item = {
            'empresa': t['empresa'],
            'titulo': t['titulo'],
            'fornecedor': t['fornecedor'],
            'grupo': t['grupo'],
            'lancamento': t['lancamento'].isoformat(),
            'bruto_cent_pacote': t['bruto_cent'],
            'liquido_cent_pacote': t['liquido_cent'],
        }
        if atual is None:
            situacoes['ausentes'].append(item)
            continue
        item.update({
            'fornecedor_mv': atual['fornecedor'],
            'nome_fornecedor': atual['nome_fornecedor'],
            'bruto_cent_mv': atual['bruto_cent'],
            'liquido_cent_mv': atual['liquido_cent'],
            'parcelas': atual['parcelas'],
        })
        if (
            t['fornecedor'] is not None
            and atual['fornecedor'] != t['fornecedor']
        ):
            situacoes['fornecedor_divergente'].append(item)
        elif not atual['parcelas']:
            situacoes['sem_parcelas'].append(item)
        elif (
            atual['bruto_cent'] != t['bruto_cent']
            or atual['liquido_cent'] != t['liquido_cent']
        ):
            situacoes['valor_divergente'].append(item)
            conferidos.append((t, atual))
        else:
            conferidos.append((t, atual))
    pares = {(t['empresa'], t['fornecedor']) for t in pacote}
    chaves = {(t['empresa'], t['titulo']) for t in pacote}
    fora = [
        t
        for chave, t in mv.items()
        if chave not in chaves and (t['empresa'], t['fornecedor']) in pares
    ]
    posteriores = [
        t for t in posteriores_mv if (t['empresa'], t['fornecedor']) in pares
    ]

    def cenario(campo):
        selecao = [(t, a) for t, a in conferidos if t[campo]]
        return {
            'pacote': _somar([t for t, _ in selecao]),
            'mv': _somar([a for _, a in selecao]),
        }

    def mv_json(lista):
        return [
            {**t, 'lancamento': t['lancamento'].isoformat()}
            for t in sorted(lista, key=lambda t: (t['empresa'], t['titulo']))[
                :LIMITE_LISTA
            ]
        ]

    return {
        'versao': versao,
        'inicio': inicio.isoformat(),
        'corte': corte.isoformat(),
        'titulos_pacote': len(pacote),
        'conferem': len(conferidos) - len(situacoes['valor_divergente']),
        'quantidades': {
            nome: len(situacoes[nome])
            for nome in (
                'valor_divergente',
                'fornecedor_divergente',
                'sem_parcelas',
                'ausentes',
            )
        },
        'situacoes': {
            nome: lista[:LIMITE_LISTA] for nome, lista in situacoes.items()
        },
        'cenarios': {campo: cenario(campo) for campo in regras.CENARIOS},
        'fora_do_pacote': {
            'quantidade': len(fora),
            'soma': _somar(fora),
            'titulos': mv_json(fora),
        },
        'posteriores_ao_corte': {
            'quantidade': len(posteriores),
            'soma': _somar(posteriores),
            'titulos': mv_json(posteriores),
        },
        'grupos': len(marcas.grupos),
    }


# ---------------------------------------------------------------- histórico


def _periodo(inicio: date | None, fim: date | None) -> tuple[date, date]:
    hoje = _hoje()
    inicio = inicio or date(hoje.year, 1, 1)
    fim = min(fim or hoje, hoje)
    if inicio > fim:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            'A data inicial não pode ser posterior à final (nem a hoje).',
        )
    if (fim - inicio).days >= DIAS_MAXIMOS:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            'Consulte no máximo um ano por vez.',
        )
    return inicio, fim


def _historico_base(session, oracle, inicio, fim, empresa):
    marcas = regras.marcas.obter(session)
    session.commit()
    if marcas.versao is None:
        raise HTTPException(
            HTTPStatus.CONFLICT, 'Nenhuma versão de recorrentes está ativa.'
        )
    pares = {
        (empresa_marca, marca['fornecedor'])
        for (empresa_marca, _), marca in marcas.titulos.items()
    }
    titulos = []
    for t in _titulos_mv(oracle, inicio, fim + timedelta(days=1)):
        if empresa is not None and t['empresa'] != empresa:
            continue
        marca = regras.marca_do_titulo(
            marcas, t['empresa'], t['titulo'], t['fornecedor']
        )
        # Só fornecedores do pacote: os demais não têm classificação.
        if marca['vinculo'] or (t['empresa'], t['fornecedor']) in pares:
            titulos.append({**t, 'recorrencia': marca})
    return marcas, titulos


REGRAS_HISTORICO = {
    'recorrente': lambda m: m['recorrente'] == 1,
    'cenario_47': lambda m: m['cenario_47'] == 1,
    'fora': lambda m: m['recorrente'] == 0,
    'todos': lambda m: True,
}


def _combina(t: dict, busca: str) -> bool:
    termo = busca.strip().upper()
    if not termo:
        return True
    if termo.isdigit():
        return (
            int(termo) in {t['fornecedor'], t['titulo']}
            or termo == str(t['documento'] or '').strip()
        )
    return (
        termo in (t['nome_fornecedor'] or '').upper()
        or termo in (t['recorrencia']['nome_grupo'] or '').upper()
        or termo == (t['recorrencia']['grupo'] or '').upper()
    )


@router.get('/historico')
def historico(  # noqa: PLR0913, PLR0917
    _: Leitor,
    session: SessionPostgres,
    oracle: SessionOracle,
    inicio: date | None = None,
    fim: date | None = None,
    empresa: Annotated[int | None, Query(ge=1)] = None,
    cenario: Literal[CENARIOS_HISTORICO] = 'recorrente',
    q: Annotated[str | None, Query(max_length=120)] = None,
    somente_mistos: bool = False,
):
    inicio, fim = _periodo(inicio, fim)
    marcas, titulos = _historico_base(session, oracle, inicio, fim, empresa)
    campo_selo = 'cenario_47' if cenario == 'cenario_47' else 'recorrente'
    por_par = defaultdict(list)
    for t in titulos:
        por_par[(t['empresa'], t['fornecedor'])].append(t)
    selos = {
        par: regras.selo([t['recorrencia'] for t in lista], campo_selo)
        for par, lista in por_par.items()
    }
    regra = REGRAS_HISTORICO[cenario]
    linhas = defaultdict(
        lambda: {'meses': defaultdict(lambda: [0, 0, 0]), 'grupos': set()}
    )
    totais_mes = defaultdict(lambda: [0, 0, 0])
    for t in titulos:
        par = (t['empresa'], t['fornecedor'])
        if somente_mistos and selos[par] != 'Misto':
            continue
        if not regra(t['recorrencia']) or not _combina(t, q or ''):
            continue
        linha = linhas[par]
        linha['nome'] = t['nome_fornecedor']
        if t['recorrencia']['grupo']:
            linha['grupos'].add(
                t['recorrencia']['nome_grupo'] or t['recorrencia']['grupo']
            )
        mes = t['lancamento'].strftime('%Y-%m')
        for alvo in (linha['meses'][mes], totais_mes[mes]):
            alvo[0] += 1
            alvo[1] += t['bruto_cent']
            alvo[2] += t['liquido_cent'] or 0
    fornecedores = []
    for (emp, fornecedor), linha in linhas.items():
        total = [sum(v[i] for v in linha['meses'].values()) for i in range(3)]
        fornecedores.append({
            'empresa': emp,
            'fornecedor': fornecedor,
            'nome': linha['nome'],
            'selo': selos[(emp, fornecedor)],
            'grupos': sorted(linha['grupos']),
            'meses': dict(sorted(linha['meses'].items())),
            'total': total,
        })
    fornecedores.sort(key=lambda f: (-f['total'][1], f['nome'] or ''))
    return {
        'versao': marcas.versao,
        'inicio': inicio.isoformat(),
        'fim': fim.isoformat(),
        'cenario': cenario,
        'meses': sorted(totais_mes),
        'totais_mes': dict(sorted(totais_mes.items())),
        'total': [sum(v[i] for v in totais_mes.values()) for i in range(3)],
        'fornecedores': fornecedores,
    }


@router.get('/historico/titulos')
def historico_titulos(  # noqa: PLR0913, PLR0917
    _: Leitor,
    session: SessionPostgres,
    oracle: SessionOracle,
    empresa: Annotated[int, Query(ge=1)],
    fornecedor: int,
    inicio: date | None = None,
    fim: date | None = None,
):
    """Títulos de um fornecedor no período, recorrentes e demais itens."""
    inicio, fim = _periodo(inicio, fim)
    _, titulos = _historico_base(session, oracle, inicio, fim, empresa)
    lista = sorted(
        (t for t in titulos if t['fornecedor'] == fornecedor),
        key=lambda t: (t['lancamento'], t['titulo']),
    )
    return {
        'empresa': empresa,
        'fornecedor': fornecedor,
        'titulos': [
            {**t, 'lancamento': t['lancamento'].isoformat()} for t in lista
        ],
    }


# ---------------------------------------------------------------- revisão


def _marcas_ativas(session) -> regras.Marcas:
    marcas = regras.marcas.obter(session)
    session.commit()
    if marcas.versao is None:
        raise HTTPException(
            HTTPStatus.CONFLICT, 'Nenhuma versão de recorrentes está ativa.'
        )
    return marcas


def _fila_de_revisao(oracle, marcas: regras.Marcas):
    """(fila, revisados): títulos lançados depois do corte sem marca na
    versão ativa, com a sugestão; e os já revisados, que podem ser revistos.

    Os títulos do período do pacote que ficaram fora dele não entram: a
    seleção foi do financeiro, e eles seguem "Em revisão" na visão Todas.
    A sugestão usa os títulos já classificados (pacote e revisões), com a
    natureza (classificação) atual do MV.
    """
    fim_pacote = marcas.corte + timedelta(days=1)
    hoje = _hoje()
    periodo = _titulos_mv(oracle, marcas.inicio, fim_pacote)
    posteriores = (
        _titulos_mv(oracle, fim_pacote, hoje + timedelta(days=1))
        if hoje >= fim_pacote
        else []
    )
    historico, fila, revisados = [], [], {}
    for t in periodo:
        marca = marcas.titulos.get((t['empresa'], t['titulo']))
        if marca is not None and marca['fornecedor'] in {
            None,
            t['fornecedor'],
        }:
            historico.append({**t, 'marca': marca})
    for t in posteriores:
        marca = marcas.titulos.get((t['empresa'], t['titulo']))
        if marca is None:
            fila.append(t)
        elif 'revisao' in marca:
            revisados[t['empresa'], t['titulo']] = t
            historico.append({**t, 'marca': marca})
    indices = regras.indice_de_sugestao(historico)
    for t in [*fila, *revisados.values()]:
        t['sugestao'] = regras.sugerir(t, indices, marcas.grupos)
    return fila, revisados


def _titulo_json(t: dict) -> dict:
    return {
        **{k: v for k, v in t.items() if k != 'marca'},
        'lancamento': t['lancamento'].isoformat(),
    }


@router.get('/revisao')
def fila_de_revisao(  # noqa: PLR0913, PLR0917
    _: Revisor,
    session: SessionPostgres,
    oracle: SessionOracle,
    empresa: Annotated[int | None, Query(ge=1)] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    sem_historico: bool = False,
):
    """Títulos à espera da validação do financeiro.

    Por padrão, só os que têm sugestão (fornecedor com histórico); com
    ``sem_historico``, também os demais, para classificar à mão.
    """
    marcas = _marcas_ativas(session)
    fila, revisados = _fila_de_revisao(oracle, marcas)
    termo = (q or '').strip().upper()

    def combina(t):
        if empresa is not None and t['empresa'] != empresa:
            return False
        if not termo:
            return True
        if termo.isdigit():
            return int(termo) in {t['fornecedor'], t['titulo']} or (
                termo == str(t['documento'] or '').strip()
            )
        return termo in (t['nome_fornecedor'] or '').upper()

    selecionados = [t for t in fila if combina(t)]
    com_sugestao = [t for t in selecionados if t['sugestao']]
    lista = selecionados if sem_historico else com_sugestao
    lista.sort(key=lambda t: (t['lancamento'], t['titulo']), reverse=True)
    return {
        'versao': marcas.versao,
        'inicio': marcas.inicio.isoformat(),
        'corte': marcas.corte.isoformat(),
        'quantidades': {
            'fila': len(selecionados),
            'com_sugestao': len(com_sugestao),
            'sem_historico': len(selecionados) - len(com_sugestao),
            'revisados': len(revisados),
        },
        'grupos': [
            {**g, 'tem_recorrencia': int(g['tem_recorrencia'])}
            for g in sorted(marcas.grupos.values(), key=lambda g: g['grupo'])
        ],
        'titulos': [_titulo_json(t) for t in lista[:LIMITE_LISTA]],
        'limitado': len(lista) > LIMITE_LISTA,
    }


class ItemRevisao(BaseModel):
    empresa: int = Field(ge=1)
    titulo: int = Field(ge=1)
    grupo: str = Field(max_length=regras.MAX_GRUPO)
    recorrente: int = Field(ge=0, le=1)
    cenario_47: int = Field(ge=0, le=1)
    motivo: str = Field(max_length=300)


class RevisaoInput(BaseModel):
    itens: list[ItemRevisao] = Field(min_length=1, max_length=MAX_REVISOES)


@router.post('/revisao', status_code=HTTPStatus.CREATED)
def validar_revisao(
    payload: RevisaoInput,
    usuario: Revisor,
    session: SessionPostgres,
    oracle: SessionOracle,
):
    """Grava a validação. O fornecedor vem do MV, nunca do formulário."""
    marcas = _marcas_ativas(session)
    fila, revisados = _fila_de_revisao(oracle, marcas)
    fornecedores = {
        (t['empresa'], t['titulo']): (
            t['fornecedor'],
            (t['sugestao'] or {}).get('grupo'),
        )
        for t in [*fila, *revisados.values()]
        if t['fornecedor'] is not None
    }
    try:
        gravados = regras.registrar_revisoes(
            session,
            marcas,
            [item.model_dump() for item in payload.itens],
            fornecedores,
            usuario,
            _agora(),
        )
    except regras.RevisaoInvalida as exc:
        session.rollback()
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            {'mensagem': 'Revisão recusada.', 'erros': exc.erros},
        ) from exc
    session.commit()
    return {'versao': marcas.versao, 'gravados': gravados}


@router.get('/revisoes')
def historico_de_revisoes(_: Revisor, session: SessionPostgres):
    """Todas as validações da versão ativa (inclusive as substituídas)."""
    marcas = _marcas_ativas(session)
    linhas = regras.listar_revisoes(session, marcas.versao)
    session.commit()
    vigentes = set()
    resultado = []
    for linha in linhas:
        chave = (linha['empresa'], linha['titulo'])
        resultado.append({
            **_versao_json(linha),
            'vigente': chave not in vigentes,
        })
        vigentes.add(chave)
    return {'versao': marcas.versao, 'revisoes': resultado[: LIMITE_LISTA * 4]}
