"""Fornecedores recorrentes do Contas a Pagar: classificação versionada.

A classificação vem de um pacote do financeiro (grupos, títulos e controle
mensal), carregado no PostgreSQL oficial com chave (versão, empresa, título).
Só uma versão fica ativa. O vínculo com o MV é por empresa
(cd_multi_empresa) e título (cd_con_pag), conferindo o fornecedor; nunca por
nome ou valor. Valores e datas do pacote servem só para conferência: a tela
usa os valores atuais do MV.

Marca de um título: recorrente (1/0), cenario_47 (1/0), grupo e motivo. Sem
vínculo na versão ativa, o título fica "Em revisão" e continua em "Todas".
"""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from threading import Lock
from time import monotonic

from sqlalchemy import text

SCHEMA = 'api_prontocardio'
TABELA_VERSOES = f'{SCHEMA}.contas_pagar_recorrencia_versoes'
RE_VERSAO = re.compile(r'^[a-z0-9][a-z0-9._-]{2,39}$')
RE_DATA = re.compile(r'^\d{4}-\d{2}-\d{2}$')
CENARIOS = ('recorrente', 'cenario_47')
MAX_TITULOS = 200_000
MAX_GRUPO = 40
MAX_ERROS = 50

DDL = (
    f"""CREATE TABLE IF NOT EXISTS {SCHEMA}.contas_pagar_recorrencia_versoes (
        versao varchar(40) PRIMARY KEY,
        hash_conteudo varchar(64) NOT NULL,
        grupos integer NOT NULL,
        titulos integer NOT NULL,
        controle text NOT NULL,
        ativa boolean NOT NULL DEFAULT false,
        carregada_em timestamp NOT NULL,
        carregada_por integer NOT NULL,
        ativada_em timestamp,
        ativada_por integer,
        desativada_em timestamp,
        desativada_por integer,
        observacao varchar(500)
    )""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS ux_cp_recorrencia_uma_ativa
        ON {SCHEMA}.contas_pagar_recorrencia_versoes (ativa) WHERE ativa""",
    f"""CREATE TABLE IF NOT EXISTS {SCHEMA}.contas_pagar_recorrencia_grupos (
        versao varchar(40) NOT NULL,
        grupo varchar(40) NOT NULL,
        nome varchar(300) NOT NULL,
        origem varchar(60) NOT NULL,
        tem_recorrencia smallint NOT NULL,
        PRIMARY KEY (versao, grupo)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {SCHEMA}.contas_pagar_recorrencia_titulos (
        versao varchar(40) NOT NULL,
        empresa integer NOT NULL,
        titulo bigint NOT NULL,
        fornecedor bigint,
        grupo varchar(40) NOT NULL,
        lancamento date NOT NULL,
        bruto_cent bigint NOT NULL,
        liquido_cent bigint NOT NULL,
        recorrente smallint NOT NULL,
        cenario_47 smallint NOT NULL,
        motivo varchar(300),
        PRIMARY KEY (versao, empresa, titulo)
    )""",
)


def garantir_tabelas(session) -> None:
    for ddl in DDL:
        session.execute(text(ddl))


# ---------------------------------------------------------------- pacote


class PacoteInvalido(ValueError):
    def __init__(self, erros: list[str]):
        super().__init__('; '.join(erros))
        self.erros = erros


def _inteiro(valor) -> bool:
    return isinstance(valor, int) and not isinstance(valor, bool)


def _somas(titulos):
    return [
        len(titulos),
        sum(t['bruto_cent'] for t in titulos),
        sum(t['liquido_cent'] for t in titulos),
    ]


def validar_pacote(  # noqa: C901, PLR0912, PLR0915 - uma checagem por regra
    versao: str, grupos: list, titulos: list, controle: list
) -> dict:
    """Mesmas checagens do validar.py do pacote, sem números fixos.

    Chaves únicas, grupos vinculados, marcas 0 <= recorrente <= cenario_47
    <= 1, datas válidas de um único ano e controle mensal igual às somas dos
    títulos. Levanta PacoteInvalido com todos os erros encontrados.
    """
    erros = []
    if not isinstance(versao, str) or not RE_VERSAO.match(versao):
        erros.append(
            'Versão inválida: use de 3 a 40 letras minúsculas, números, ponto,'
            ' hífen ou sublinhado (ex.: rec-20261218-v1).'
        )
    if not isinstance(grupos, list) or not isinstance(titulos, list):
        raise PacoteInvalido(['grupos e títulos devem ser listas.'])
    if not isinstance(controle, list):
        raise PacoteInvalido(['controle deve ser uma lista.'])
    if not titulos or len(titulos) > MAX_TITULOS:
        raise PacoteInvalido([
            f'Quantidade de títulos inválida: {len(titulos)}.'
        ])

    nomes_grupo = set()
    for g in grupos:
        if not (
            isinstance(g, dict)
            and isinstance(g.get('grupo'), str)
            and g['grupo'].strip()
            and len(g['grupo']) <= MAX_GRUPO
            and isinstance(g.get('nome'), str)
            and isinstance(g.get('origem'), str)
            and g.get('tem_recorrencia') in (0, 1)
        ):
            erros.append(f'Grupo inválido: {str(g)[:120]}')
            continue
        if g['grupo'] in nomes_grupo:
            erros.append(f'Grupo repetido: {g["grupo"]}')
        nomes_grupo.add(g['grupo'])

    chaves = set()
    anos = set()
    usados = set()
    for t in titulos:
        if not isinstance(t, dict):
            erros.append('Título inválido.')
            continue
        chave = (t.get('empresa'), t.get('titulo'))
        if not (
            _inteiro(t.get('empresa'))
            and _inteiro(t.get('titulo'))
            and (t.get('fornecedor') is None or _inteiro(t.get('fornecedor')))
            and _inteiro(t.get('bruto_cent'))
            and _inteiro(t.get('liquido_cent'))
            and isinstance(t.get('lancamento'), str)
            and RE_DATA.match(t['lancamento'])
        ):
            erros.append(f'Título com campos inválidos: {chave}')
            continue
        if chave in chaves:
            erros.append(
                f'Título repetido: empresa {chave[0]}, título {chave[1]}'
            )
        chaves.add(chave)
        rec, c47 = t.get('recorrente'), t.get('cenario_47')
        if not (rec in (0, 1) and c47 in (0, 1) and rec <= c47):
            erros.append(f'Marcas inválidas no título {chave}: {rec}/{c47}')
        try:
            anos.add(date.fromisoformat(t['lancamento']).year)
        except ValueError:
            erros.append(f'Data inválida no título {chave}')
        if t.get('grupo') not in nomes_grupo:
            erros.append(
                f'Título {chave} sem grupo cadastrado: {t.get("grupo")}'
            )
        usados.add(t.get('grupo'))
        if len(erros) > MAX_ERROS:
            break
    if nomes_grupo - usados:
        erros.append(
            'Grupos sem títulos: '
            + ', '.join(sorted(nomes_grupo - usados)[:10])
        )
    if len(anos) > 1:
        erros.append(f'O pacote mistura anos de lançamento: {sorted(anos)}.')
    if erros:
        raise PacoteInvalido(erros[:MAX_ERROS])

    calculado = []
    meses = sorted({int(t['lancamento'][5:7]) for t in titulos})
    for mes in range(1, 13):
        for cenario in CENARIOS:
            selecao = [
                t
                for t in titulos
                if t[cenario] and int(t['lancamento'][5:7]) == mes
            ]
            calculado.append([mes, cenario, *_somas(selecao)])
    esperado = [list(linha) for linha in controle]
    if esperado != calculado:
        diferentes = [
            f'mês {c[0]} {c[1]}'
            for c, e in zip(calculado, esperado + [None] * len(calculado))
            if c != e
        ]
        raise PacoteInvalido([
            'O controle mensal não confere com os títulos: '
            + ', '.join(diferentes[:12])
        ])
    return {
        'grupos': len(grupos),
        'titulos': len(titulos),
        'ano': anos.pop(),
        'meses': meses,
        'cenarios': {
            cenario: _somas([t for t in titulos if t[cenario]])
            for cenario in CENARIOS
        },
    }


def hash_pacote(grupos: list, titulos: list, controle: list) -> str:
    conteudo = json.dumps(
        {
            'grupos': sorted(grupos, key=lambda g: g['grupo']),
            'titulos': sorted(
                titulos, key=lambda t: (t['empresa'], t['titulo'])
            ),
            'controle': controle,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(',', ':'),
    )
    return hashlib.sha256(conteudo.encode('utf-8')).hexdigest()


class VersaoConflitante(ValueError):
    pass


def carregar(  # noqa: PLR0913, PLR0917
    session, versao, grupos, titulos, controle, usuario_id, agora: datetime
) -> dict:
    """Grava a versão (inativa). A mesma versão com o mesmo conteúdo é
    aceita sem duplicar; com conteúdo diferente, é recusada."""
    resumo = validar_pacote(versao, grupos, titulos, controle)
    garantir_tabelas(session)
    assinatura = hash_pacote(grupos, titulos, controle)
    existente = session.execute(
        text(
            f'SELECT hash_conteudo FROM {TABELA_VERSOES}'
            ' WHERE versao = :versao'
        ),
        {'versao': versao},
    ).scalar()
    if existente is not None:
        if existente != assinatura:
            raise VersaoConflitante(
                f'A versão {versao} já foi carregada com outro conteúdo.'
                ' Use um novo nome de versão.'
            )
        return {**resumo, 'versao': versao, 'ja_carregada': True}
    session.execute(
        text(
            f"""INSERT INTO {SCHEMA}.contas_pagar_recorrencia_versoes
            (versao, hash_conteudo, grupos, titulos, controle, ativa,
             carregada_em, carregada_por)
            VALUES (:versao, :hash, :grupos, :titulos, :controle, false,
                    :agora, :usuario)"""
        ),
        {
            'versao': versao,
            'hash': assinatura,
            'grupos': len(grupos),
            'titulos': len(titulos),
            'controle': json.dumps(controle),
            'agora': agora,
            'usuario': usuario_id,
        },
    )
    session.execute(
        text(
            f"""INSERT INTO {SCHEMA}.contas_pagar_recorrencia_grupos
            (versao, grupo, nome, origem, tem_recorrencia)
            VALUES (:versao, :grupo, :nome, :origem, :tem_recorrencia)"""
        ),
        [
            {
                'versao': versao,
                'grupo': g['grupo'],
                'nome': g['nome'][:300],
                'origem': g['origem'][:60],
                'tem_recorrencia': g['tem_recorrencia'],
            }
            for g in grupos
        ],
    )
    session.execute(
        text(
            f"""INSERT INTO {SCHEMA}.contas_pagar_recorrencia_titulos
            (versao, empresa, titulo, fornecedor, grupo, lancamento,
             bruto_cent, liquido_cent, recorrente, cenario_47, motivo)
            VALUES (:versao, :empresa, :titulo, :fornecedor, :grupo,
                    :lancamento, :bruto_cent, :liquido_cent, :recorrente,
                    :cenario_47, :motivo)"""
        ),
        [
            {
                'versao': versao,
                **{
                    campo: t[campo]
                    for campo in (
                        'empresa',
                        'titulo',
                        'grupo',
                        'bruto_cent',
                        'liquido_cent',
                        'recorrente',
                        'cenario_47',
                    )
                },
                'fornecedor': t.get('fornecedor'),
                'lancamento': date.fromisoformat(t['lancamento']),
                'motivo': (t.get('motivo') or '')[:300] or None,
            }
            for t in titulos
        ],
    )
    return {**resumo, 'versao': versao, 'ja_carregada': False}


def ativar(session, versao: str, usuario_id: int, agora: datetime, observacao):
    garantir_tabelas(session)
    tabela = f'{SCHEMA}.contas_pagar_recorrencia_versoes'
    if (
        session.execute(
            text(f'SELECT 1 FROM {tabela} WHERE versao = :versao'),
            {'versao': versao},
        ).scalar()
        is None
    ):
        raise LookupError(versao)
    desativar(session, usuario_id, agora)
    session.execute(
        text(
            f"""UPDATE {tabela} SET ativa = true, ativada_em = :agora,
            ativada_por = :usuario, desativada_em = NULL,
            desativada_por = NULL, observacao = :observacao
            WHERE versao = :versao"""
        ),
        {
            'versao': versao,
            'agora': agora,
            'usuario': usuario_id,
            'observacao': (observacao or '')[:500] or None,
        },
    )
    marcas.limpar()


def desativar(session, usuario_id: int, agora: datetime) -> None:
    garantir_tabelas(session)
    session.execute(
        text(
            f"""UPDATE {SCHEMA}.contas_pagar_recorrencia_versoes
            SET ativa = false, desativada_em = :agora,
                desativada_por = :usuario
            WHERE ativa"""
        ),
        {'agora': agora, 'usuario': usuario_id},
    )
    marcas.limpar()


def listar_versoes(session) -> list[dict]:
    garantir_tabelas(session)
    linhas = session.execute(
        text(
            f"""SELECT versao, grupos, titulos, ativa, carregada_em,
            carregada_por, ativada_em, ativada_por, desativada_em,
            desativada_por, observacao
            FROM {SCHEMA}.contas_pagar_recorrencia_versoes
            ORDER BY carregada_em DESC, versao"""
        )
    ).mappings()
    return [dict(linha) for linha in linhas]


# ---------------------------------------------------------------- marcas


@dataclass
class Marcas:
    versao: str | None = None
    titulos: dict = field(default_factory=dict)  # (empresa, titulo) -> marca
    grupos: dict = field(default_factory=dict)


class _CacheMarcas:
    """Marcas da versão ativa, relidas a cada minuto ou ao ativar."""

    def __init__(self, ttl: float = 60):
        self._ttl = ttl
        self._lock = Lock()
        self._valor: Marcas | None = None
        self._ate = 0.0

    def limpar(self) -> None:
        with self._lock:
            self._valor, self._ate = None, 0.0

    def obter(self, session) -> Marcas:
        with self._lock:
            if self._valor is not None and self._ate > monotonic():
                return self._valor
        valor = ler_marcas(session)
        with self._lock:
            self._valor, self._ate = valor, monotonic() + self._ttl
        return valor


def ler_marcas(session) -> Marcas:
    garantir_tabelas(session)
    versao = session.execute(
        text(
            f'SELECT versao FROM {SCHEMA}.contas_pagar_recorrencia_versoes'
            ' WHERE ativa'
        )
    ).scalar()
    if versao is None:
        return Marcas()
    return ler_marcas_da_versao(session, versao)


def titulos_da_versao(session, versao: str) -> list[dict]:
    """Títulos do pacote, com os valores de conferência."""
    linhas = session.execute(
        text(
            f"""SELECT empresa, titulo, fornecedor, grupo, lancamento,
            bruto_cent, liquido_cent, recorrente, cenario_47, motivo
            FROM {SCHEMA}.contas_pagar_recorrencia_titulos
            WHERE versao = :versao"""
        ),
        {'versao': versao},
    ).mappings()
    resultado = []
    for linha in linhas:
        item = dict(linha)
        lancamento = item['lancamento']
        if isinstance(lancamento, datetime):
            lancamento = lancamento.date()
        elif isinstance(lancamento, str):
            lancamento = date.fromisoformat(lancamento[:10])
        item.update({
            'empresa': int(item['empresa']),
            'titulo': int(item['titulo']),
            'fornecedor': int(item['fornecedor'])
            if item['fornecedor'] is not None
            else None,
            'lancamento': lancamento,
            'bruto_cent': int(item['bruto_cent']),
            'liquido_cent': int(item['liquido_cent']),
            'recorrente': int(item['recorrente']),
            'cenario_47': int(item['cenario_47']),
        })
        resultado.append(item)
    return resultado


def ler_marcas_da_versao(session, versao: str) -> Marcas:
    grupos = {
        linha['grupo']: dict(linha)
        for linha in session.execute(
            text(
                f"""SELECT grupo, nome, origem, tem_recorrencia
                FROM {SCHEMA}.contas_pagar_recorrencia_grupos
                WHERE versao = :versao"""
            ),
            {'versao': versao},
        ).mappings()
    }
    titulos = {
        (int(linha['empresa']), int(linha['titulo'])): {
            'fornecedor': int(linha['fornecedor'])
            if linha['fornecedor'] is not None
            else None,
            'grupo': linha['grupo'],
            'recorrente': int(linha['recorrente']),
            'cenario_47': int(linha['cenario_47']),
            'motivo': linha['motivo'],
        }
        for linha in session.execute(
            text(
                f"""SELECT empresa, titulo, fornecedor, grupo, recorrente,
                cenario_47, motivo
                FROM {SCHEMA}.contas_pagar_recorrencia_titulos
                WHERE versao = :versao"""
            ),
            {'versao': versao},
        ).mappings()
    }
    return Marcas(versao=versao, titulos=titulos, grupos=grupos)


marcas = _CacheMarcas()


def marca_do_titulo(
    marcas_ativas: Marcas, empresa, titulo, fornecedor
) -> dict:
    """Marca de um título do MV. Sem vínculo (ou fornecedor diferente do
    pacote) o título fica em revisão, sem entrar em nenhum cenário."""
    marca = (
        marcas_ativas.titulos.get((int(empresa), int(titulo)))
        if empresa is not None and titulo is not None
        else None
    )
    if marca is None:
        return {
            'vinculo': False,
            'recorrente': 0,
            'cenario_47': 0,
            'grupo': None,
            'nome_grupo': None,
            'origem_grupo': None,
            'motivo': 'Sem classificação na versão ativa',
        }
    if marca['fornecedor'] is not None and fornecedor != marca['fornecedor']:
        return {
            'vinculo': False,
            'recorrente': 0,
            'cenario_47': 0,
            'grupo': marca['grupo'],
            'nome_grupo': None,
            'origem_grupo': None,
            'motivo': 'Fornecedor do MV diferente do pacote: revisar',
        }
    grupo = marcas_ativas.grupos.get(marca['grupo'], {})
    return {
        'vinculo': True,
        'recorrente': marca['recorrente'],
        'cenario_47': marca['cenario_47'],
        'grupo': marca['grupo'],
        'nome_grupo': grupo.get('nome'),
        'origem_grupo': grupo.get('origem'),
        'motivo': marca['motivo'],
    }


def selo(marcas_titulos: list[dict], cenario: str = 'recorrente') -> str:
    """Recorrente, Misto, Fora ou Em revisão, antes de filtrar recorrência."""
    dentro = sum(1 for m in marcas_titulos if m[cenario])
    sem_vinculo = sum(1 for m in marcas_titulos if not m['vinculo'])
    if dentro and dentro == len(marcas_titulos):
        return 'Recorrente'
    if dentro:
        return 'Misto'
    if sem_vinculo:
        return 'Em revisão'
    return 'Fora'


FILTROS = {
    'recorrentes': lambda m: m['recorrente'] == 1,
    'cenario_47': lambda m: m['cenario_47'] == 1,
    'fora': lambda m: m['vinculo'] and m['recorrente'] == 0,
    'sem_vinculo': lambda m: not m['vinculo'],
}


def selos_por_fornecedor(titulos, cenario='recorrente') -> dict:
    por_fornecedor = defaultdict(list)
    for titulo in titulos:
        por_fornecedor[titulo['codigo_fornecedor']].append(
            titulo['recorrencia']
        )
    return {
        codigo: selo(lista, cenario)
        for codigo, lista in por_fornecedor.items()
    }
