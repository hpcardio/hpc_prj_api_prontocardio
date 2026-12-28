# ruff: noqa: PLR2004, E501, PLR0913, PLR0917
"""Fornecedores recorrentes: pacote versionado e filtros da Operação.

Dados fictícios. A carga roda num SQLite com o schema api_prontocardio
anexado; a listagem usa linhas do MV montadas pelo próprio mapeamento.
"""

import re
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from app_prontocardio.routers import contas_pagar
from app_prontocardio.routers import contas_pagar_recorrentes as rota
from app_prontocardio.services import recorrencia as regras

AGORA = datetime(2026, 12, 21, 10, 0)


# ---------------------------------------------------------------- pacote


def _pacote():
    grupos = [
        {'grupo': 'G001', 'nome': 'FOLHA PJ', 'origem': 'Analice', 'tem_recorrencia': 1},
        {'grupo': 'G002', 'nome': 'LOCACAO', 'origem': 'Ampliação', 'tem_recorrencia': 1},
        {'grupo': 'F010', 'nome': 'AVULSOS', 'origem': 'Revisão', 'tem_recorrencia': 0},
    ]

    def t(empresa, titulo, fornecedor, grupo, mes, bruto, rec, c47, motivo='Operação mensal'):
        return {
            'empresa': empresa, 'fornecedor': fornecedor, 'titulo': titulo, 'grupo': grupo,
            'lancamento': f'2026-{mes:02d}-05', 'bruto_cent': bruto, 'liquido_cent': bruto - 100,
            'recorrente': rec, 'cenario_47': c47, 'motivo': motivo,
        }

    titulos = [
        t(1, 100, 10, 'G001', 1, 50000, 1, 1),
        t(1, 101, 10, 'G001', 2, 50000, 1, 1),
        t(1, 102, 10, 'F010', 2, 9000, 0, 0, 'Ajuste ou multa'),
        t(1, 103, 11, 'G002', 3, 30000, 0, 1, 'Só no cenário 47'),
        t(2, 100, 20, 'G002', 3, 70000, 1, 1),
    ]
    controle = []
    for mes in range(1, 13):
        for cenario in ('recorrente', 'cenario_47'):
            sel = [x for x in titulos if x[cenario] and int(x['lancamento'][5:7]) == mes]
            controle.append([mes, cenario, len(sel), sum(x['bruto_cent'] for x in sel), sum(x['liquido_cent'] for x in sel)])
    return grupos, titulos, controle


def test_pacote_valido_e_resumo():
    grupos, titulos, controle = _pacote()
    resumo = regras.validar_pacote('rec-20261218-v1', grupos, titulos, controle)
    assert resumo['titulos'] == 5
    assert resumo['ano'] == 2026
    assert resumo['cenarios']['recorrente'] == [3, 170000, 169700]
    assert resumo['cenarios']['cenario_47'] == [4, 200000, 199600]


@pytest.mark.parametrize(
    ('alterar', 'trecho'),
    [
        (lambda g, t, c: t.append(dict(t[0])), 'Título repetido'),
        (lambda g, t, c: t[0].update(recorrente=1, cenario_47=0), 'Marcas inválidas'),
        (lambda g, t, c: t[0].update(grupo='G999'), 'sem grupo cadastrado'),
        (lambda g, t, c: t[0].update(bruto_cent=1), 'controle mensal não confere'),
        (lambda g, t, c: g.append({'grupo': 'G009', 'nome': 'X', 'origem': 'Revisão', 'tem_recorrencia': 1}), 'Grupos sem títulos'),
        (lambda g, t, c: t[0].update(lancamento='2025-01-05'), 'mistura anos'),
        (lambda g, t, c: t[0].update(titulo='100'), 'campos inválidos'),
    ],
)
def test_pacote_invalido_e_recusado(alterar, trecho):
    grupos, titulos, controle = _pacote()
    alterar(grupos, titulos, controle)
    with pytest.raises(regras.PacoteInvalido) as erro:
        regras.validar_pacote('rec-v1', grupos, titulos, controle)
    assert any(trecho in e for e in erro.value.erros), erro.value.erros


def test_versao_com_nome_invalido():
    grupos, titulos, controle = _pacote()
    with pytest.raises(regras.PacoteInvalido):
        regras.validar_pacote('Versão 1', grupos, titulos, controle)


# ---------------------------------------------------------------- banco


@pytest.fixture
def banco(monkeypatch):
    engine = create_engine('sqlite://')

    @event.listens_for(engine, 'connect')
    def _anexar(conexao, _):
        conexao.execute("ATTACH DATABASE ':memory:' AS api_prontocardio")

    # Os índices mudam só de sintaxe no SQLite (schema no nome do índice).
    ddl = tuple(
        re.sub(
            r'INDEX IF NOT EXISTS (\w+)\s+ON api_prontocardio\.',
            r'INDEX IF NOT EXISTS api_prontocardio.\1 ON ',
            comando,
        ).replace('bigserial PRIMARY KEY', 'integer PRIMARY KEY')
        for comando in regras.DDL
    )
    monkeypatch.setattr(regras, 'DDL', ddl)
    regras.marcas.limpar()
    with engine.connect() as conexao, Session(bind=conexao) as session:
        yield session
    regras.marcas.limpar()


def test_carga_idempotente_e_conteudo_diferente_recusado(banco):
    grupos, titulos, controle = _pacote()
    primeira = regras.carregar(banco, 'rec-v1', grupos, titulos, controle, 7, AGORA)
    banco.commit()
    assert primeira['ja_carregada'] is False
    repetida = regras.carregar(banco, 'rec-v1', deepcopy(grupos), list(reversed(titulos)), controle, 7, AGORA)
    assert repetida['ja_carregada'] is True
    assert banco.execute(text('SELECT COUNT(*) FROM api_prontocardio.contas_pagar_recorrencia_titulos')).scalar() == 5
    titulos[0]['motivo'] = 'Outro motivo'
    with pytest.raises(regras.VersaoConflitante):
        regras.carregar(banco, 'rec-v1', grupos, titulos, controle, 7, AGORA)


def test_uma_versao_ativa_por_vez_e_marcas(banco):
    grupos, titulos, controle = _pacote()
    regras.carregar(banco, 'rec-v1', grupos, titulos, controle, 7, AGORA)
    titulos2 = deepcopy(titulos)
    titulos2[2]['motivo'] = 'Revisado'
    regras.carregar(banco, 'rec-v2', grupos, titulos2, controle, 7, AGORA)
    assert regras.ler_marcas(banco).versao is None
    regras.ativar(banco, 'rec-v1', 7, AGORA, 'aceite')
    regras.ativar(banco, 'rec-v2', 8, AGORA, None)
    ativas = banco.execute(text('SELECT versao FROM api_prontocardio.contas_pagar_recorrencia_versoes WHERE ativa')).scalars().all()
    assert ativas == ['rec-v2']
    marcas = regras.ler_marcas(banco)
    assert marcas.titulos[(1, 102)]['motivo'] == 'Revisado'
    assert marcas.grupos['G001']['nome'] == 'FOLHA PJ'
    versoes = {v['versao']: v for v in regras.listar_versoes(banco)}
    assert versoes['rec-v1']['desativada_por'] == 8
    regras.desativar(banco, 9, AGORA)
    assert regras.ler_marcas(banco).versao is None
    with pytest.raises(LookupError):
        regras.ativar(banco, 'nao-existe', 7, AGORA, None)


def test_conferencia_le_titulos_da_versao(banco):
    grupos, titulos, controle = _pacote()
    regras.carregar(banco, 'rec-v1', grupos, titulos, controle, 7, AGORA)
    lidos = {(t['empresa'], t['titulo']): t for t in regras.titulos_da_versao(banco, 'rec-v1')}
    assert lidos[(2, 100)]['lancamento'] == date(2026, 3, 5)
    assert lidos[(1, 103)]['cenario_47'] == 1


# ---------------------------------------------------------------- marcas


def _marcas():
    grupos, titulos, _ = _pacote()
    return regras.Marcas(
        versao='rec-v1',
        titulos={
            (t['empresa'], t['titulo']): {k: t[k] for k in ('fornecedor', 'grupo', 'recorrente', 'cenario_47', 'motivo')}
            for t in titulos
        },
        grupos={g['grupo']: g for g in grupos},
    )


def test_marca_por_empresa_e_titulo_conferindo_fornecedor():
    marcas = _marcas()
    assert regras.marca_do_titulo(marcas, 1, 100, 10)['nome_grupo'] == 'FOLHA PJ'
    # Mesmo número de título em outra empresa é outro título.
    assert regras.marca_do_titulo(marcas, 2, 100, 20)['grupo'] == 'G002'
    divergente = regras.marca_do_titulo(marcas, 1, 100, 99)
    assert (divergente['vinculo'], divergente['recorrente']) == (False, 0)
    assert regras.marca_do_titulo(marcas, 1, 555, 10)['motivo'] == 'Sem classificação na versão ativa'


def test_selo_antes_do_filtro():
    marcas = _marcas()

    def m(titulo, forn=10):
        return regras.marca_do_titulo(marcas, 1, titulo, forn)

    assert regras.selo([m(100), m(101)]) == 'Recorrente'
    assert regras.selo([m(100), m(102)]) == 'Misto'
    assert regras.selo([m(100), m(999)]) == 'Misto'
    assert regras.selo([m(102)]) == 'Fora'
    assert regras.selo([m(999)]) == 'Em revisão'
    assert regras.selo([m(103, 11)]) == 'Fora'
    assert regras.selo([m(103, 11)], 'cenario_47') == 'Recorrente'


# ---------------------------------------------------------------- Operação


class _Resultado:
    def __init__(self, linhas):
        self.linhas = linhas

    def mappings(self):
        return self

    def all(self):
        return self.linhas


class _Oracle:
    def __init__(self, linhas):
        self.linhas = linhas

    def execute(self, _sql, _params=None):
        return _Resultado(self.linhas)


def _linha(fornecedor, empresa, titulo, valor, vencimento=date(2026, 12, 1), classificacao=None):
    return {
        'codigo_fornecedor': fornecedor, 'referencia_sem_cadastro': None, 'nome_fornecedor': f'FORNECEDOR {fornecedor}',
        'codigo_parcela_pk': titulo * 10 + empresa, 'codigo_contas_pagar': titulo, 'numero_documento': f'NF{titulo}',
        'descricao_conta': 'Serviço', 'numero_parcela': 1, 'data_lancamento': datetime(2026, 11, 5),
        'data_emissao': datetime(2026, 11, 1), 'valor_duplicata': Decimal(valor),
        'data_vencimento': datetime.combine(vencimento, datetime.min.time()), 'tipo_quitacao': 'comprometido',
        'valor_honrado_oracle': Decimal('0'), 'cd_multi_empresa': empresa, 'classificacao': classificacao,
    }


LINHAS_MV = [
    _linha(10, 1, 100, '500'),
    _linha(10, 1, 101, '500'),
    _linha(10, 1, 102, '90', classificacao='ACORDO'),
    _linha(10, 1, 777, '40'),  # sem vínculo na versão
    _linha(11, 1, 103, '300'),
    _linha(20, 2, 100, '700'),
]


def _fornecedor(codigo, saldo):
    item = {
        'codigo_fornecedor': codigo, 'nome_fornecedor': f'FORNECEDOR {codigo}', 'dias_atraso': 20,
        'vencimento_mais_antigo': date(2026, 12, 1), 'titulos_vencidos': 1, 'titulos_correntes': 0,
    }
    for campo in contas_pagar.CAMPOS_CALCULADOS:
        item.setdefault(campo, Decimal(saldo) if not campo.startswith('titulos') else 0)
    item['dias_atraso'] = 20
    item['vencimento_mais_antigo'] = date(2026, 12, 1)
    return item


@pytest.fixture
def operacao(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: date(2026, 12, 21))
    monkeypatch.setattr(contas_pagar.cache_contas_pagar, 'ttl_segundos', 0)
    titulos = contas_pagar._consultar_titulos_oracle(_Oracle(LINHAS_MV), [10, 11, 20])
    leituras = []

    def base(_oracle, codigos, **filtros):
        leituras.append(filtros)
        return deepcopy(titulos)

    monkeypatch.setattr(contas_pagar, '_consultar_titulos_oracle', base)
    monkeypatch.setattr(
        contas_pagar, '_consultar_oracle',
        lambda *a, **k: [_fornecedor(10, '1130'), _fornecedor(11, '300'), _fornecedor(20, '700')],
    )
    for nome, valor in (
        ('_pagamentos_manuais', {}), ('_tratamentos', {}), ('_historico', []),
        ('_valor_vencido_inicio_acompanhamento', None),
    ):
        monkeypatch.setattr(contas_pagar, nome, lambda s, valor=valor: valor)
    monkeypatch.setattr(contas_pagar, '_registrar_snapshot', lambda *a: leituras.append('snapshot'))
    monkeypatch.setattr(contas_pagar, 'recorrencia_habilitada', lambda: True)
    monkeypatch.setattr(regras.marcas, 'obter', lambda s: _marcas())
    return leituras


def _listar(**extra):
    args = dict(
        _=None, session=None, oracle=None, q=None, criticidade='todos', status=None, data_inicio=None,
        data_fim=None, page=1, page_size=20, nivel_criticidade='todos', faixa_atraso='todos',
        somente_vencidos=False, fornecedores_ids=None, quadrante=None, ordenar='prioridade',
        incluir_opcoes=False, incluir_titulos=True, classificacao=None, incluir_pagos=False,
        componente=None, vencidos_dia_anterior=False, excluir_provisoes_oc=False, exportar=False,
    )
    return contas_pagar.listar_contas_pagar(**{**args, **extra})


def _por_codigo(resultado):
    return {f['codigo_fornecedor']: f for f in resultado['fornecedores']}


def test_todas_mantem_valores_e_marca_os_titulos(operacao):
    resultado = _por_codigo(_listar())
    assert resultado[10]['saldo_a_pagar'] == '1130.00'
    assert resultado[10]['recorrencia']['selo'] == 'Misto'
    assert resultado[20]['recorrencia']['selo'] == 'Recorrente'
    assert resultado[11]['recorrencia']['selo'] == 'Fora'
    marcas = {t['codigo_contas_pagar']: t['recorrencia'] for t in resultado[10]['titulos']}
    assert marcas[777]['vinculo'] is False
    assert marcas[102]['motivo'] == 'Ajuste ou multa'
    assert 'snapshot' in operacao
    # Só a leitura normal dos títulos da página, sem a base inteira.
    assert len([x for x in operacao if isinstance(x, dict)]) == 1


def test_recorrentes_recalcula_os_totais_so_com_a_mensalidade(operacao):
    resultado = _listar(recorrencia='recorrentes')
    fornecedores = _por_codigo(resultado)
    assert set(fornecedores) == {10, 20}
    assert fornecedores[10]['saldo_a_pagar'] == '1000.00'
    assert {t['codigo_contas_pagar'] for t in fornecedores[10]['titulos']} == {100, 101}
    # O selo é calculado antes do filtro: continua Misto.
    assert fornecedores[10]['recorrencia']['selo'] == 'Misto'
    assert resultado['recorrencia'] == {'habilitada': True, 'versao': 'rec-v1', 'filtro': 'recorrentes', 'empresa': None}
    assert 'snapshot' not in operacao


def test_filtro_le_so_titulos_em_aberto_mesmo_com_pagos(operacao):
    _listar(recorrencia='recorrentes', incluir_pagos=True)
    leituras = [x for x in operacao if isinstance(x, dict)]
    assert leituras[0]['incluir_pagos'] is False


def test_lista_sem_titulos_traz_o_selo_so_com_filtro(operacao):
    com_filtro = _por_codigo(_listar(recorrencia='recorrentes', incluir_titulos=False))
    assert com_filtro[10]['recorrencia']['selo'] == 'Misto'
    assert com_filtro[10]['titulos'] == []
    assert 'recorrencia' not in _por_codigo(_listar(incluir_titulos=False))[10]


def test_mistos_fora_sem_vinculo_e_cenario_47(operacao):
    assert set(_por_codigo(_listar(recorrencia='mistos'))) == {10}
    fora = _por_codigo(_listar(recorrencia='fora'))
    assert {t['codigo_contas_pagar'] for f in fora.values() for t in f['titulos']} == {102, 103}
    revisao = _por_codigo(_listar(recorrencia='sem_vinculo'))
    assert {t['codigo_contas_pagar'] for f in revisao.values() for t in f['titulos']} == {777}
    c47 = _por_codigo(_listar(recorrencia='cenario_47'))
    assert c47[11]['saldo_a_pagar'] == '300.00'
    assert c47[11]['recorrencia']['selo'] == 'Recorrente'


def test_empresa_filtra_antes_dos_indicadores(operacao):
    resultado = _por_codigo(_listar(empresa=2))
    assert set(resultado) == {20}
    assert resultado[20]['saldo_a_pagar'] == '700.00'
    assert _listar(empresa=2)['financeiro_v2']['parcelas_total'] == 1


def test_desligado_ou_sem_versao(operacao, monkeypatch):
    monkeypatch.setattr(contas_pagar, 'recorrencia_habilitada', lambda: False)
    with pytest.raises(HTTPException) as erro:
        _listar(recorrencia='recorrentes')
    assert erro.value.status_code == 409
    sem_marca = _por_codigo(_listar())
    assert 'recorrencia' not in sem_marca[10]
    assert 'recorrencia' not in sem_marca[10]['titulos'][0]
    monkeypatch.setattr(contas_pagar, 'recorrencia_habilitada', lambda: True)
    monkeypatch.setattr(regras.marcas, 'obter', lambda s: regras.Marcas())
    with pytest.raises(HTTPException) as erro:
        _listar(recorrencia='recorrentes')
    assert erro.value.status_code == 409


# ---------------------------------------------------------------- rotas


def test_rotas_de_versao_so_para_gestao():
    with pytest.raises(HTTPException) as erro:
        rota.gestor(SimpleNamespace(perfil='usuario'))
    assert erro.value.status_code == 403
    assert rota.gestor(SimpleNamespace(perfil='ti')).perfil == 'ti'


def test_historico_exige_operacao_e_recurso_ligado(monkeypatch):
    monkeypatch.setattr(rota, 'recorrencia_habilitada', lambda: False)
    with pytest.raises(HTTPException) as erro:
        rota.leitor(SimpleNamespace(perfil='usuario', telas_permitidas=['contas_pagar_operacao']))
    assert erro.value.status_code == 409
    assert rota.leitor(SimpleNamespace(perfil='administrador', telas_permitidas=[])).perfil == 'administrador'
    monkeypatch.setattr(rota, 'recorrencia_habilitada', lambda: True)
    with pytest.raises(HTTPException):
        rota.leitor(SimpleNamespace(perfil='usuario', telas_permitidas=['contas_pagar_gestao']))


def test_historico_por_mes_de_lancamento(monkeypatch):
    mv = [
        {'empresa': 1, 'fornecedor': 10, 'nome_fornecedor': 'FORNECEDOR 10', 'titulo': 100, 'documento': 'A',
         'lancamento': date(2026, 1, 5), 'bruto_cent': 50000, 'liquido_cent': 49900, 'parcelas': 1},
        {'empresa': 1, 'fornecedor': 10, 'nome_fornecedor': 'FORNECEDOR 10', 'titulo': 102, 'documento': 'B',
         'lancamento': date(2026, 2, 5), 'bruto_cent': 9000, 'liquido_cent': 8900, 'parcelas': 1},
        {'empresa': 1, 'fornecedor': 10, 'nome_fornecedor': 'FORNECEDOR 10', 'titulo': 888, 'documento': 'C',
         'lancamento': date(2026, 12, 19), 'bruto_cent': 7000, 'liquido_cent': 7000, 'parcelas': 1},
        {'empresa': 1, 'fornecedor': 99, 'nome_fornecedor': 'NAO RECORRENTE', 'titulo': 5, 'documento': 'D',
         'lancamento': date(2026, 1, 9), 'bruto_cent': 1, 'liquido_cent': 1, 'parcelas': 1},
    ]
    monkeypatch.setattr(rota, '_titulos_mv', lambda *a: mv)
    monkeypatch.setattr(rota, '_hoje', lambda: date(2026, 12, 21))
    monkeypatch.setattr(regras.marcas, 'obter', lambda s: _marcas())
    session = SimpleNamespace(commit=lambda: None)
    dados = rota.historico(None, session, None, inicio=None, fim=None, empresa=None, cenario='recorrente', q=None)
    assert dados['total'] == [1, 50000, 49900]
    (linha,) = dados['fornecedores']
    assert (linha['selo'], linha['meses']) == ('Misto', {'2026-01': [1, 50000, 49900]})
    todos = rota.historico(None, session, None, inicio=None, fim=None, empresa=None, cenario='todos', q=None)
    assert todos['total'] == [3, 66000, 65800]  # fornecedor fora do pacote não entra
    grupo = rota.historico(None, session, None, inicio=None, fim=None, empresa=None, cenario='todos', q='folha')
    assert grupo['total'] == [1, 50000, 49900]
    titulos = rota.historico_titulos(None, session, None, empresa=1, fornecedor=10, inicio=None, fim=None)
    assert [t['titulo'] for t in titulos['titulos']] == [100, 102, 888]
    assert titulos['titulos'][2]['recorrencia']['vinculo'] is False


def test_lancamentos_lidos_por_trimestre():
    assert list(rota._trimestres(date(2026, 1, 1), date(2026, 12, 19))) == [
        (date(2026, 1, 1), date(2026, 4, 1)), (date(2026, 4, 1), date(2026, 7, 1)),
        (date(2026, 7, 1), date(2026, 10, 1)), (date(2026, 10, 1), date(2026, 12, 19)),
    ]
    assert list(rota._trimestres(date(2026, 12, 19), date(2026, 12, 22))) == [
        (date(2026, 12, 19), date(2026, 12, 22)),
    ]
    assert list(rota._trimestres(date(2026, 12, 22), date(2026, 12, 22))) == []


# ---------------------------------------------------------------- revisão


REVISOR = SimpleNamespace(id=9, nome='Revisora Fictícia')


def _ativa(banco):
    grupos, titulos, controle = _pacote()
    regras.carregar(banco, 'rec-v1', grupos, titulos, controle, 7, AGORA)
    regras.ativar(banco, 'rec-v1', 7, AGORA, 'aceite')
    banco.commit()
    return regras.ler_marcas(banco)


def _item(titulo=777, grupo='G001', rec=1, c47=1, motivo='Mensalidade nova', empresa=1):
    return {'empresa': empresa, 'titulo': titulo, 'grupo': grupo, 'recorrente': rec, 'cenario_47': c47, 'motivo': motivo}


def test_revisao_grava_a_parte_e_a_mais_recente_vale(banco):
    marcas = _ativa(banco)
    assert (marcas.inicio, marcas.corte) == (date(2026, 1, 5), date(2026, 3, 5))
    fila = {(1, 777): (10, 'G001')}
    assert regras.registrar_revisoes(banco, marcas, [_item()], fila, REVISOR, AGORA) == 1
    banco.commit()
    marcas = regras.ler_marcas(banco)
    marca = regras.marca_do_titulo(marcas, 1, 777, 10)
    assert (marca['vinculo'], marca['recorrente'], marca['nome_grupo']) == (True, 1, 'FOLHA PJ')
    assert marca['revisao']['revisor'] == 'Revisora Fictícia'
    assert regras.marca_do_titulo(marcas, 1, 100, 10)['revisao'] is None
    # Rever: nova linha, sem apagar a anterior.
    regras.registrar_revisoes(
        banco, marcas, [_item(grupo='F010', rec=0, c47=0, motivo='Multa avulsa')], fila, REVISOR,
        datetime(2026, 12, 21, 11, 0),
    )
    banco.commit()
    linhas = regras.listar_revisoes(banco, 'rec-v1')
    assert [(r['grupo'], r['grupo_sugerido']) for r in linhas] == [('F010', 'G001'), ('G001', 'G001')]
    assert regras.marca_do_titulo(regras.ler_marcas(banco), 1, 777, 10)['recorrente'] == 0
    assert banco.execute(text('SELECT COUNT(*) FROM api_prontocardio.contas_pagar_recorrencia_titulos')).scalar() == 5


@pytest.mark.parametrize(('item', 'trecho'), [
    (_item(titulo=100), 'já classificado no pacote'),
    (_item(titulo=555), 'não está na fila'),
    (_item(grupo='G999'), 'não existe na versão'),
    (_item(rec=1, c47=0), 'exige o cenário 47'),
    (_item(motivo=' '), 'informe o motivo'),
])
def test_revisao_invalida_e_recusada(banco, item, trecho):
    marcas = _ativa(banco)
    with pytest.raises(regras.RevisaoInvalida) as erro:
        regras.registrar_revisoes(banco, marcas, [item], {(1, 777): (10, None), (1, 100): (10, None)}, REVISOR, AGORA)
    assert trecho in erro.value.erros[0]


def _historico_sugestao():
    def h(empresa, fornecedor, natureza, grupo, rec, c47, mes, motivo='Operação mensal'):
        return {'empresa': empresa, 'fornecedor': fornecedor, 'natureza': natureza, 'lancamento': date(2026, mes, 1),
                'marca': {'grupo': grupo, 'recorrente': rec, 'cenario_47': c47, 'motivo': motivo}}

    return [
        h(1, 10, 'SERVICOS', 'G001', 1, 1, 1), h(1, 10, 'SERVICOS', 'G001', 1, 1, 2),
        h(1, 10, 'MULTAS', 'F010', 0, 0, 3, 'Ajuste ou multa'),
        h(2, 10, 'SERVICOS', 'G002', 1, 1, 4),
    ]


def test_sugestao_do_mais_especifico_ao_mais_amplo():
    grupos = {'G001': {'nome': 'FOLHA PJ'}, 'F010': {'nome': 'AVULSOS'}, 'G002': {'nome': 'LOCACAO'}}
    indices = regras.indice_de_sugestao(_historico_sugestao())

    def sugestao(empresa, fornecedor, natureza):
        return regras.sugerir({'empresa': empresa, 'fornecedor': fornecedor, 'natureza': natureza}, indices, grupos)

    servico = sugestao(1, 10, 'SERVICOS')
    assert (servico['grupo'], servico['recorrente'], servico['base']) == ('G001', 1, 'empresa, fornecedor e natureza')
    multa = sugestao(1, 10, 'MULTAS')
    assert (multa['grupo'], multa['recorrente'], multa['motivo']) == ('F010', 0, 'Ajuste ou multa')
    nova_natureza = sugestao(1, 10, 'OUTRA')
    assert (nova_natureza['grupo'], nova_natureza['base'], nova_natureza['participacao_pct']) == ('G001', 'empresa e fornecedor', 67)
    outra_empresa = sugestao(3, 10, 'SERVICOS')
    assert outra_empresa['base'] == 'fornecedor em outra empresa'
    assert sugestao(1, 99, 'SERVICOS') is None


def _mv(empresa, fornecedor, titulo, dia, natureza='SERVICOS'):
    return {'empresa': empresa, 'fornecedor': fornecedor, 'nome_fornecedor': f'FORNECEDOR {fornecedor}', 'titulo': titulo,
            'documento': f'D{titulo}', 'lancamento': dia, 'bruto_cent': 1000, 'liquido_cent': 1000, 'parcelas': 1,
            'natureza': natureza}


def test_fila_de_revisao_e_validacao(banco, monkeypatch):
    _ativa(banco)
    periodo = [
        _mv(1, 10, 100, date(2026, 1, 5)), _mv(1, 10, 101, date(2026, 2, 5)),
        _mv(1, 10, 102, date(2026, 2, 5), 'MULTAS'),
        _mv(1, 10, 150, date(2026, 2, 20)),  # fora do pacote no período: segue em Todas
    ]
    posteriores = [
        _mv(1, 10, 300, date(2026, 3, 9)), _mv(1, 10, 302, date(2026, 3, 9), 'MULTAS'),
        _mv(1, 55, 301, date(2026, 3, 8)),
    ]
    lidos = []

    def titulos_mv(_oracle, inicio, fim):
        lidos.append((inicio, fim))
        return periodo if inicio == date(2026, 1, 5) else posteriores

    monkeypatch.setattr(rota, '_titulos_mv', titulos_mv)
    monkeypatch.setattr(rota, '_hoje', lambda: date(2026, 3, 10))
    fila = rota.fila_de_revisao(None, banco, None, empresa=None, q=None, sem_historico=False)
    assert lidos == [(date(2026, 1, 5), date(2026, 3, 6)), (date(2026, 3, 6), date(2026, 3, 11))]
    assert [(t['titulo'], t['sugestao']['grupo'], t['sugestao']['recorrente']) for t in fila['titulos']] == [
        (302, 'F010', 0), (300, 'G001', 1),
    ]
    assert fila['quantidades'] == {'fila': 3, 'com_sugestao': 2, 'sem_historico': 1, 'revisados': 0}
    completa = rota.fila_de_revisao(None, banco, None, empresa=None, q='301', sem_historico=True)
    assert [(t['titulo'], t['sugestao']) for t in completa['titulos']] == [(301, None)]
    payload = rota.RevisaoInput(itens=[rota.ItemRevisao(**_item(titulo=300))])
    assert rota.validar_revisao(payload, REVISOR, banco, None)['gravados'] == 1
    depois = rota.fila_de_revisao(None, banco, None, empresa=None, q=None, sem_historico=False)
    assert [t['titulo'] for t in depois['titulos']] == [302]
    assert depois['quantidades']['revisados'] == 1
    # Já revisado: pode ser revisto; título do pacote e fora do pacote no período, não.
    rota.validar_revisao(rota.RevisaoInput(itens=[rota.ItemRevisao(**_item(titulo=300, rec=0))]), REVISOR, banco, None)
    for titulo in (101, 150):
        with pytest.raises(HTTPException) as erro:
            rota.validar_revisao(rota.RevisaoInput(itens=[rota.ItemRevisao(**_item(titulo=titulo))]), REVISOR, banco, None)
        assert erro.value.status_code == 422
    revisoes = rota.historico_de_revisoes(None, banco)['revisoes']
    assert [(r['titulo'], r['recorrente'], r['vigente']) for r in revisoes] == [(300, 0, True), (300, 1, False)]


def test_revisao_so_para_o_financeiro():
    with pytest.raises(HTTPException) as erro:
        rota.revisor(SimpleNamespace(perfil='usuario', telas_permitidas=['contas_pagar_operacao']))
    assert erro.value.status_code == 403
    assert rota.revisor(SimpleNamespace(perfil='usuario', telas_permitidas=['contas_pagar_gestao']))
    assert rota.revisor(SimpleNamespace(perfil='ti', telas_permitidas=[]))


def test_busca_por_grupo_titulo_e_documento_no_filtro(operacao):
    grupo = _por_codigo(_listar(recorrencia='recorrentes', q='folha'))
    assert list(grupo) == [10]
    assert [t['codigo_contas_pagar'] for t in grupo[10]['titulos']] == [100, 101]
    assert grupo[10]['recorrencia']['selo'] == 'Misto'  # selo antes da busca
    assert list(_por_codigo(_listar(recorrencia='cenario_47', q='103'))) == [11]
    assert [t['codigo_contas_pagar'] for t in _por_codigo(_listar(recorrencia='recorrentes', q='nf101'))[10]['titulos']] == [101]
    assert list(_por_codigo(_listar(recorrencia='recorrentes', q='g002'))) == [20]
    # Na visão Todas a busca segue por fornecedor.
    assert _listar(q='folha')['fornecedores'] == []


# ------------------------------------------------------- filtro Tipo (Operação)


@pytest.fixture
def tipo(operacao, monkeypatch):
    """Tipo das Decisões: vale com o recurso de recorrentes desligado."""
    from app_prontocardio.routers import contas_pagar_decisoes as decisoes

    linhas = deepcopy(LINHAS_MV)
    # 102: ACORDO prorrogado (acordo); 103: ACORDO sem prorrogação (não é).
    linhas[2]['data_alteracao_vencimento'] = datetime(2026, 11, 20)
    linhas[4]['classificacao'] = 'ACORDO'
    # 100 da empresa 2 voltou ao vencimento anterior: ainda conta como
    # prorrogado, mas é CORRENTE EM ACORDO (não é acordo; segue recorrente).
    linhas[5].update(
        classificacao='CORRENTE EM ACORDO',
        data_alteracao_vencimento=datetime(2026, 11, 20),
        vencimento_anterior=linhas[5]['data_vencimento'],
    )
    titulos = contas_pagar._titulo_da_linha
    base = [titulos(linha) for linha in linhas]
    monkeypatch.setattr(contas_pagar, '_consultar_titulos_oracle', lambda *_a, **_k: deepcopy(base))
    monkeypatch.setattr(contas_pagar, 'recorrencia_habilitada', lambda: False)
    monkeypatch.setattr(decisoes.marcas_recorrentes, 'obter', lambda s: _marcas())
    return operacao


def test_tipo_acordo_so_com_classificacao_acordo_e_prorrogacao(tipo):
    resultado = _por_codigo(_listar(tipo='acordo'))
    assert set(resultado) == {10}
    assert [t['codigo_contas_pagar'] for t in resultado[10]['titulos']] == [102]
    assert resultado[10]['saldo_a_pagar'] == '90.00'
    assert 'snapshot' not in tipo


def test_tipo_recorrente_exclui_acordo_e_nao_depende_da_flag(tipo):
    resultado = _por_codigo(_listar(tipo='recorrente'))
    assert set(resultado) == {10, 20}
    assert {t['codigo_contas_pagar'] for t in resultado[10]['titulos']} == {100, 101}
    assert resultado[10]['saldo_a_pagar'] == '1000.00'
    assert resultado[20]['saldo_a_pagar'] == '700.00'


def test_tipo_todos_nao_le_a_base_inteira(tipo):
    resultado = _por_codigo(_listar(tipo='todos'))
    assert resultado[10]['saldo_a_pagar'] == '1130.00'
    assert 'snapshot' in tipo


def test_tipo_combina_com_empresa(tipo):
    assert set(_por_codigo(_listar(tipo='recorrente', empresa=2))) == {20}
    assert _listar(tipo='acordo', empresa=2)['fornecedores'] == []
