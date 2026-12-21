"""Fornecedores recorrentes do Contas a Pagar: classificação versionada.

A classificação vem de um pacote do financeiro (grupos, títulos e controle
mensal), carregado no PostgreSQL oficial com chave (versão, empresa, título).
Só uma versão fica ativa. O vínculo com o MV é por empresa
(cd_multi_empresa) e título (cd_con_pag), conferindo o fornecedor; nunca por
nome ou valor. Valores e datas do pacote servem só para conferência: a tela
usa os valores atuais do MV.

Marca de um título: recorrente (1/0), cenario_47 (1/0), grupo e motivo. Sem
vínculo na versão ativa, o título fica "Em revisão" e continua em "Todas".

Títulos novos (lançados depois do corte do pacote) recebem uma
sugestão de grupo pelo histórico da empresa, do fornecedor e da natureza, e
só entram depois da validação do financeiro: a revisão é gravada à parte,
com revisor, data, motivo e versão, sem alterar o pacote nem apagar
revisões anteriores (a mais recente vale).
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
TABELA_REVISOES = f'{SCHEMA}.contas_pagar_recorrencia_revisoes'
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
    # Só acréscimos: cada validação é uma linha; a mais recente vale.
    f"""CREATE TABLE IF NOT EXISTS {SCHEMA}.contas_pagar_recorrencia_revisoes (
        id bigserial PRIMARY KEY,
        versao varchar(40) NOT NULL,
        empresa integer NOT NULL,
        titulo bigint NOT NULL,
        fornecedor bigint NOT NULL,
        grupo varchar(40) NOT NULL,
        recorrente smallint NOT NULL,
        cenario_47 smallint NOT NULL,
        motivo varchar(300) NOT NULL,
        grupo_sugerido varchar(40),
        revisado_por integer NOT NULL,
        revisor varchar(200) NOT NULL,
        revisado_em timestamp NOT NULL
    )""",
    f"""CREATE INDEX IF NOT EXISTS ix_cp_recorrencia_revisoes_titulo
        ON {SCHEMA}.contas_pagar_recorrencia_revisoes
        (versao, empresa, titulo)""",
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
    inicio: date | None = None  # primeiro e último lançamento do pacote
    corte: date | None = None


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
    for chave, revisao in revisoes_vigentes(session, versao).items():
        # O pacote não muda: revisão só vale para título fora dele.
        titulos.setdefault(chave, revisao)
    inicio, corte = session.execute(
        text(
            f"""SELECT MIN(lancamento), MAX(lancamento)
            FROM {SCHEMA}.contas_pagar_recorrencia_titulos
            WHERE versao = :versao"""
        ),
        {'versao': versao},
    ).one()
    return Marcas(
        versao=versao,
        titulos=titulos,
        grupos=grupos,
        inicio=_como_data(inicio),
        corte=_como_data(corte),
    )


def _como_data(valor) -> date | None:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, str):
        return date.fromisoformat(valor[:10])
    return valor


# ---------------------------------------------------------------- revisões


def listar_revisoes(session, versao: str) -> list[dict]:
    """Todas as validações da versão, a mais recente primeiro."""
    garantir_tabelas(session)
    linhas = session.execute(
        text(
            f"""SELECT id, versao, empresa, titulo, fornecedor, grupo,
            recorrente, cenario_47, motivo, grupo_sugerido, revisado_por,
            revisor, revisado_em
            FROM {TABELA_REVISOES}
            WHERE versao = :versao
            ORDER BY revisado_em DESC, id DESC"""
        ),
        {'versao': versao},
    ).mappings()
    return [
        {
            **dict(linha),
            'empresa': int(linha['empresa']),
            'titulo': int(linha['titulo']),
            'fornecedor': int(linha['fornecedor']),
            'recorrente': int(linha['recorrente']),
            'cenario_47': int(linha['cenario_47']),
        }
        for linha in linhas
    ]


def revisoes_vigentes(session, versao: str) -> dict:
    """(empresa, titulo) -> marca da revisão mais recente."""
    vigentes = {}
    for linha in reversed(listar_revisoes(session, versao)):
        revisado_em = linha['revisado_em']
        vigentes[linha['empresa'], linha['titulo']] = {
            'fornecedor': linha['fornecedor'],
            'grupo': linha['grupo'],
            'recorrente': linha['recorrente'],
            'cenario_47': linha['cenario_47'],
            'motivo': linha['motivo'],
            'revisao': {
                'revisor': linha['revisor'],
                'revisado_em': revisado_em.isoformat()
                if isinstance(revisado_em, datetime)
                else str(revisado_em),
            },
        }
    return vigentes


class RevisaoInvalida(ValueError):
    def __init__(self, erros: list[str]):
        super().__init__('; '.join(erros))
        self.erros = erros


def registrar_revisoes(  # noqa: PLR0913, PLR0917
    session, marcas_ativas: Marcas, itens, fornecedores, usuario, agora
) -> int:
    """Grava a validação do financeiro (uma linha por título).

    ``fornecedores``: (empresa, titulo) -> (fornecedor do MV, grupo
    sugerido), só para títulos da fila de revisão ou já revisados. Título
    do pacote é recusado: correção do pacote vai numa nova versão.
    """
    garantir_tabelas(session)
    erros = []
    linhas = []
    for item in itens:
        chave = (item['empresa'], item['titulo'])
        rotulo = f'Empresa {chave[0]}, título {chave[1]}'
        atual = marcas_ativas.titulos.get(chave)
        if atual is not None and 'revisao' not in atual:
            erros.append(
                f'{rotulo}: já classificado no pacote;'
                ' corrija numa nova versão.'
            )
            continue
        if chave not in fornecedores:
            erros.append(f'{rotulo}: não está na fila de revisão.')
            continue
        if item['grupo'] not in marcas_ativas.grupos:
            erros.append(
                f'{rotulo}: grupo {item["grupo"]} não existe na versão.'
            )
            continue
        if not 0 <= item['recorrente'] <= item['cenario_47'] <= 1:
            erros.append(f'{rotulo}: recorrente exige o cenário 47.')
            continue
        motivo = (item.get('motivo') or '').strip()
        if len(motivo) < 3:  # noqa: PLR2004
            erros.append(f'{rotulo}: informe o motivo.')
            continue
        fornecedor, sugerido = fornecedores[chave]
        linhas.append({
            'versao': marcas_ativas.versao,
            'empresa': chave[0],
            'titulo': chave[1],
            'fornecedor': fornecedor,
            'grupo': item['grupo'],
            'recorrente': item['recorrente'],
            'cenario_47': item['cenario_47'],
            'motivo': motivo[:300],
            'grupo_sugerido': sugerido,
            'revisado_por': usuario.id,
            'revisor': (usuario.nome or '')[:200] or f'usuário {usuario.id}',
            'revisado_em': agora,
        })
    if erros:
        raise RevisaoInvalida(erros[:MAX_ERROS])
    session.execute(
        text(
            f"""INSERT INTO {TABELA_REVISOES}
            (versao, empresa, titulo, fornecedor, grupo, recorrente,
             cenario_47, motivo, grupo_sugerido, revisado_por, revisor,
             revisado_em)
            VALUES (:versao, :empresa, :titulo, :fornecedor, :grupo,
                    :recorrente, :cenario_47, :motivo, :grupo_sugerido,
                    :revisado_por, :revisor, :revisado_em)"""
        ),
        linhas,
    )
    marcas.limpar()
    return len(linhas)


# Do mais específico ao mais amplo; a natureza é a classificação do MV.
NIVEIS_SUGESTAO = (
    (('empresa', 'fornecedor', 'natureza'), 'empresa, fornecedor e natureza'),
    (('empresa', 'fornecedor'), 'empresa e fornecedor'),
    (('fornecedor',), 'fornecedor em outra empresa'),
)


def indice_de_sugestao(historico) -> list[dict]:
    """``historico``: títulos classificados (empresa, fornecedor, natureza,
    lancamento e marca). Um índice por nível de NIVEIS_SUGESTAO."""
    indices = []
    for campos, _ in NIVEIS_SUGESTAO:
        indice = defaultdict(list)
        for t in historico:
            indice[tuple(t[c] for c in campos)].append(t)
        indices.append(indice)
    return indices


def sugerir(titulo, indices, grupos) -> dict | None:
    """Grupo mais frequente no nível mais específico com histórico (empate:
    o lançamento mais recente); recorrente e cenário pela maioria dos
    títulos do grupo nesse nível. Só sugestão: o financeiro valida."""
    for (campos, base), indice in zip(NIVEIS_SUGESTAO, indices, strict=True):
        candidatos = indice.get(tuple(titulo[c] for c in campos))
        if not candidatos:
            continue
        por_grupo = defaultdict(list)
        for t in candidatos:
            por_grupo[t['marca']['grupo']].append(t)
        grupo, lista = max(
            por_grupo.items(),
            key=lambda par: (
                len(par[1]),
                max(t['lancamento'] for t in par[1]),
            ),
        )

        def maioria(campo, lista=lista):
            return int(sum(t['marca'][campo] for t in lista) * 2 > len(lista))

        motivos = defaultdict(int)
        for t in lista:
            motivos[t['marca']['motivo'] or ''] += 1
        recorrente = maioria('recorrente')
        return {
            'grupo': grupo,
            'nome_grupo': grupos.get(grupo, {}).get('nome'),
            'recorrente': recorrente,
            'cenario_47': max(recorrente, maioria('cenario_47')),
            'motivo': max(motivos, key=lambda m: (motivos[m], m)) or None,
            'base': base,
            'titulos_base': len(lista),
            'participacao_pct': round(len(lista) * 100 / len(candidatos)),
        }
    return None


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
            'revisao': None,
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
            'revisao': None,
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
        # Validação do financeiro (revisor e data) quando não veio do pacote.
        'revisao': marca.get('revisao'),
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
