# ruff: noqa: PLR2004, E501
"""Financeiro v2: Vencidos sem acordos e Acordos (dados fictícios)."""

import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest

from app_prontocardio.routers import contas_pagar
from app_prontocardio.services import financeiro_v2
from tests.routers.test_contas_pagar import (
    FakeSession,
    respostas_em_partes,
    titulo_mv,
)

HOJE = date(2026, 12, 17)
BASE = {
    'codigo_fornecedor': 10,
    'nome_fornecedor': 'Fornecedor Fictício',
    'codigo_contas_pagar': 1,
    'numero_documento': '1',
    'descricao_conta': 'Serviços',
    'numero_parcela': 1,
    'tipo_quitacao': 'comprometido',
    'valor_honrado_oracle': Decimal('0'),
    'valor_total': Decimal('100'),
}


def titulo(codigo, vencimento=date(2026, 12, 16), **extra):
    return {
        **BASE,
        'codigo_parcela': codigo,
        'data_vencimento': vencimento,
        **extra,
    }


@pytest.mark.parametrize(
    ('classificacao', 'observacao', 'esperado'),
    [
        ('ACORDO', None, (True, 'classificacao_mv', None)),
        ('CORRENTE EM ACORDO', None, (True, 'classificacao_mv', None)),
        ('ACORDOS FISCAIS', None, (True, 'classificacao_mv', None)),
        ('ACORDOSX', None, (False, None, None)),
        (
            None,
            'Reparcelamento do saldo',
            (True, 'observacao_mv', 'somente_observacao'),
        ),
        (
            None,
            'conforme acordo de 10/11',
            (True, 'observacao_mv', 'somente_observacao'),
        ),
        (None, 'SEM ACORDO', (False, None, 'conflito_texto')),
        (None, 'Não há acordo', (False, None, 'conflito_texto')),
        (None, 'acordo cancelado', (False, None, 'conflito_texto')),
        (
            'ACORDO',
            'acordo cancelado',
            (True, 'classificacao_mv', 'conflito_texto'),
        ),
        ('ACORDO', 'ACORDO vigente', (True, 'classificacao_mv', None)),
        ('DESP. COM PESSOAL', 'pagamento normal', (False, None, None)),
        (None, 'DESACORDO na entrega', (False, None, None)),
    ],
)
def test_identificar_acordo(classificacao, observacao, esperado):
    assert (
        financeiro_v2.identificar_acordo(classificacao, observacao) == esperado
    )


def _grupos(titulos):
    fornecedor = contas_pagar._agrupar_fornecedores(titulos, {})[0]
    return fornecedor, {
        t['codigo_parcela']: t['grupo_financeiro_v2']
        for t in fornecedor['titulos']
    }


def test_acordo_vencido_nunca_soma_em_vencidos_sem_acordo(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    fornecedor, grupos = _grupos([
        titulo(1),
        titulo(2, classificacao='ACORDO'),
        titulo(3, date(2027, 1, 20), classificacao='CORRENTE EM ACORDO'),
        # Vence hoje: a vencer, não vencido.
        titulo(4, HOJE),
        titulo(5, None),
        titulo(6, None, classificacao='ACORDO'),
        titulo(7, observacao='REPARCELAMENTO'),
    ])

    assert grupos == {
        1: 'vencidos_sem_acordo',
        2: 'acordos',
        3: 'acordos',
        4: 'demais_a_vencer',
        5: 'sem_vencimento',
        6: 'acordos',
        7: 'acordos',
    }
    assert fornecedor['valor_vencidos_sem_acordo_v2'] == Decimal('100')
    assert fornecedor['valor_acordos_v2'] == Decimal('400')
    assert fornecedor['valor_acordos_vencidos_v2'] == Decimal('200')
    assert fornecedor['valor_acordos_a_vencer_v2'] == Decimal('100')
    assert fornecedor['valor_acordos_sem_venc_v2'] == Decimal('100')
    assert fornecedor['valor_acordos_so_observacao_v2'] == Decimal('100')
    assert fornecedor['valor_demais_a_vencer_v2'] == Decimal('100')
    assert fornecedor['valor_sem_vencimento_v2'] == Decimal('100')
    assert fornecedor['titulos_acordos_v2'] == 4


def test_prorrogacao_isolada_nao_e_acordo(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    fornecedor, grupos = _grupos([
        titulo(
            1,
            date(2027, 1, 10),
            data_vencimento_original=date(2026, 9, 1),
            data_acordo=date(2026, 11, 1),
        ),
    ])

    assert grupos == {1: 'demais_a_vencer'}
    assert fornecedor['valor_acordos_v2'] == 0
    # O histórico continua disponível para consulta.
    assert fornecedor['titulos'][0]['situacao_acordo'] == 'a_vencer'


def test_saldo_ja_liquido_e_quitado_ficam_fora(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    fornecedor, grupos = _grupos([
        titulo(1, valor_honrado_oracle=Decimal('74.99')),
        titulo(2, valor_honrado_oracle=Decimal('100')),
        titulo(3, tipo_quitacao='quitado', classificacao='ACORDO'),
    ])

    assert grupos == {1: 'vencidos_sem_acordo', 2: None, 3: None}
    assert fornecedor['valor_vencidos_sem_acordo_v2'] == Decimal('25.01')
    assert fornecedor['valor_acordos_v2'] == 0


def test_pagamento_manual_reduz_o_grupo(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    pagamentos = {
        2: [{'codigo_fornecedor': 10, 'valor_pago': Decimal('40')}],
    }
    fornecedor = contas_pagar._agrupar_fornecedores(
        [titulo(2, classificacao='ACORDO')], pagamentos
    )[0]

    assert fornecedor['valor_acordos_v2'] == Decimal('60')


def test_cards_v2_listam_so_os_titulos_do_grupo(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    fornecedor, _ = _grupos([
        titulo(1),
        titulo(2, classificacao='ACORDO'),
        titulo(3, date(2027, 1, 20), classificacao='ACORDO'),
        titulo(4, date(2027, 1, 20)),
        titulo(5, valor_honrado_oracle=Decimal('100')),
    ])

    def codigos(componente):
        return sorted(
            t['codigo_parcela']
            for t in contas_pagar._titulos_do_componente(
                fornecedor['titulos'], componente, False
            )
        )

    assert codigos('vencidos_sem_acordo') == [1]
    assert codigos('acordos') == [2, 3]
    assert codigos('demais_a_vencer') == [4]


def test_resumo_soma_grupos_sem_sobreposicao(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    fornecedor, _ = _grupos([
        titulo(1),
        titulo(2, classificacao='ACORDO'),
        titulo(3, date(2027, 1, 20), classificacao='ACORDO'),
        titulo(4, HOJE),
        titulo(5, observacao='acordo verbal'),
    ])

    resumo = financeiro_v2.resumo([fornecedor], HOJE)

    assert resumo['schema_version'] == 'financeiro.vencidos_acordos.v2'
    assert resumo['data_base'] == '2026-12-17'
    assert resumo['valores'] == {
        'vencidos_sem_acordo': '100.00',
        'acordos': '300.00',
        'demais_a_vencer': '100.00',
        'sem_vencimento': '0.00',
        'acordos_vencidos': '200.00',
        'acordos_a_vencer': '100.00',
        'acordos_sem_vencimento': '0.00',
        'acordos_so_observacao': '100.00',
        'pendencia_classificacao': '100.00',
        'total_dois_grupos': '400.00',
        'total_carteira': '500.00',
        'vencido_calendario': '300.00',
        'acordos_classificados_mv': '200.00',
    }
    assert resumo['parcelas_por_grupo'] == {
        'vencidos_sem_acordo': 1,
        'acordos': 3,
        'demais_a_vencer': 1,
        'sem_vencimento': 0,
    }
    assert resumo['parcelas_total'] == 5
    assert resumo['fornecedores'] == {'vencidos_sem_acordo': 1, 'acordos': 1}


def _fornecedor(codigo, vencidos, acordos, demais=0):
    total = Decimal(vencidos + acordos + demais)
    item = dict(
        codigo_fornecedor=codigo,
        nome_fornecedor=f'Fornecedor {codigo}',
        dias_atraso=5 if vencidos else 0,
        vencimento_mais_antigo=date(2026, 11, 1) if vencidos else None,
        titulos=[],
        titulos_vencidos=1 if vencidos else 0,
        titulos_correntes=0,
        valor_total=total,
        valor_total_vencido=Decimal(vencidos + acordos),
        valor_total_honrado=Decimal('0'),
        saldo_a_pagar=total,
        valor_a_pagar_ate_hoje=Decimal(vencidos + acordos),
        valor_corrente=Decimal(demais),
        novos_vencidos_7d=Decimal('0'),
        vencidos_dia_anterior=Decimal('0'),
        **financeiro_v2.totais_vazios(),
    )
    item.update(
        valor_vencidos_sem_acordo_v2=Decimal(vencidos),
        valor_acordos_v2=Decimal(acordos),
        valor_acordos_vencidos_v2=Decimal(acordos),
        valor_demais_a_vencer_v2=Decimal(demais),
        titulos_vencidos_sem_acordo_v2=1 if vencidos else 0,
        titulos_acordos_v2=1 if acordos else 0,
        titulos_demais_a_vencer_v2=1 if demais else 0,
    )
    return item


def test_listagem_filtra_pelos_cards_v2_sem_alterar_resumo(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    monkeypatch.setattr(
        contas_pagar,
        '_consultar_oracle',
        Mock(
            side_effect=lambda *a, **k: [
                _fornecedor(1, 30, 0),
                _fornecedor(2, 0, 50),
                _fornecedor(3, 10, 20, 5),
                _fornecedor(4, 0, 0, 40),
            ]
        ),
    )
    monkeypatch.setattr(
        contas_pagar, '_consultar_titulos_oracle', Mock(return_value=[])
    )
    monkeypatch.setattr(contas_pagar, '_pagamentos_manuais', lambda s: {})
    monkeypatch.setattr(contas_pagar, '_tratamentos', lambda s: {})
    monkeypatch.setattr(contas_pagar, '_registrar_snapshot', Mock())
    monkeypatch.setattr(contas_pagar, '_historico', lambda s: [])
    monkeypatch.setattr(
        contas_pagar, '_valor_vencido_inicio_acompanhamento', lambda s: None
    )
    args = dict(
        _=None,
        session=None,
        oracle=None,
        q=None,
        criticidade='todos',
        status=None,
        page=1,
        page_size=20,
        exportar=True,
    )

    def codigos(**kwargs):
        resultado = contas_pagar.listar_contas_pagar(**args, **kwargs)
        return sorted(
            f['codigo_fornecedor'] for f in resultado['fornecedores']
        )

    padrao = contas_pagar.listar_contas_pagar(**args)
    assert codigos(componente='vencidos_sem_acordo') == [1, 3]
    assert codigos(componente='acordos') == [2, 3]
    assert codigos(componente='demais_a_vencer') == [3, 4]
    filtrado = contas_pagar.listar_contas_pagar(**args, componente='acordos')
    assert filtrado['financeiro_v2'] == padrao['financeiro_v2']
    assert filtrado['resumo'] == padrao['resumo']
    valores = padrao['financeiro_v2']['valores']
    assert valores['vencidos_sem_acordo'] == '40.00'
    assert valores['acordos'] == '70.00'
    assert valores['total_dois_grupos'] == '110.00'
    assert valores['demais_a_vencer'] == '45.00'
    # Totais do fornecedor saem na resposta.
    fornecedor = next(
        f for f in filtrado['fornecedores'] if f['codigo_fornecedor'] == 3
    )
    assert fornecedor['valor_acordos_v2'] == '20.00'
    assert fornecedor['valor_vencidos_sem_acordo_v2'] == '10.00'


def test_fornecedor_sem_campos_v2_continua_valido(monkeypatch):
    """Linha antiga (sem as colunas v2) vira zero, sem erro."""
    linha = {
        'codigo_fornecedor': 1,
        'nome_fornecedor': 'X',
        'valor_total': 1,
        'valor_total_vencido': 1,
        'valor_total_honrado': 0,
        'saldo_a_pagar': 1,
        'valor_corrente': 0,
        'vencimento_mais_antigo': None,
        'novos_vencidos_7d': 0,
        'titulos_vencidos': 1,
        'titulos_correntes': 0,
    }
    monkeypatch.setattr(
        contas_pagar.cache_contas_pagar,
        'linhas',
        lambda chave, carregar: [linha],
    )
    item = contas_pagar._consultar_oracle(None)[0]
    assert item['valor_acordos_v2'] == 0
    assert item['titulos_acordos_v2'] == 0


def test_fornecedores_em_partes_somam_os_grupos_v2(monkeypatch):
    monkeypatch.setattr(contas_pagar, '_hoje_hospital', lambda: HOJE)
    vencido = HOJE - timedelta(days=5)
    a_vencer = HOJE + timedelta(days=5)
    titulos = [
        titulo_mv(1, 11, '30', vencido),
        titulo_mv(1, 12, '50', vencido, classificacao='ACORDO'),
        titulo_mv(1, 13, '20', a_vencer, observacao='Reparcelamento'),
        titulo_mv(1, 14, '40', a_vencer),
        # Quitada: não passa pelas regras, mesmo classificada como acordo.
        titulo_mv(
            1,
            15,
            '70',
            vencido,
            classificacao='ACORDO',
            tipo_quitacao='quitado',
            valor_honrado_oracle=Decimal('70'),
        ),
    ]
    item = contas_pagar._consultar_oracle(
        FakeSession(respostas_em_partes(titulos)), incluir_pagos=True
    )[0]
    assert item['valor_vencidos_sem_acordo_v2'] == Decimal('30')
    assert item['valor_acordos_v2'] == Decimal('70')
    assert item['valor_acordos_vencidos_v2'] == Decimal('50')
    assert item['valor_acordos_a_vencer_v2'] == Decimal('20')
    assert item['valor_acordos_so_observacao_v2'] == Decimal('20')
    assert item['valor_pendencia_classif_v2'] == Decimal('20')
    assert item['valor_demais_a_vencer_v2'] == Decimal('40')
    assert item['titulos_acordos_v2'] == 2
    assert item['titulos_vencidos_sem_acordo_v2'] == 1
    assert item['titulos_demais_a_vencer_v2'] == 1
    assert item['valor_total'] == Decimal('140')
    assert item['saldo_a_pagar'] == Decimal('140')


TEXTOS = [
    None,
    '',
    'ACORDO',
    'acordo',
    'CORRENTE EM ACORDO',
    'ACORDOS',
    'ACORDOSX',
    'DESACORDO',
    'acordo-2026',
    'Reparcelamento',
    'REPARCELADO EM 3X',
    'sem acordo',
    'NÃO HÁ ACORDO',
    'acordo cancelado',
    'ACORDO QUITADO EM 10/11',
    'acordo rescindido',
    'exclui do acordo',
    'Acordo firmado em reunião',
    'ação de cobrança',
    'NF 123 - ACORDO_2026',
    'linha 1\nsem\nacordo',
]


def _sqlite_com_funcoes_oracle():
    conexao = sqlite3.connect(':memory:')
    conexao.create_function(
        'REGEXP_LIKE',
        2,
        lambda texto, padrao: (
            1
            if texto is not None and re.search(padrao, texto)
            else 0
            if texto is not None
            else None
        ),
    )
    conexao.create_function(
        'UPPER', 1, lambda texto: None if texto is None else texto.upper()
    )

    def translate(texto, de, para):
        if texto is None:
            return None
        return texto.translate(str.maketrans(de, para))

    conexao.create_function('TRANSLATE', 3, translate)
    return conexao


@pytest.mark.parametrize('classificacao', TEXTOS)
@pytest.mark.parametrize('observacao', TEXTOS)
def test_regra_sql_e_python_concordam(classificacao, observacao):
    conexao = _sqlite_com_funcoes_oracle()
    # As mesmas expressões da consulta de fornecedores.
    classe, acordo, pendencia = conexao.execute(
        'SELECT acordo_classe, acordo_v2, CASE WHEN conflito_v2 = 1 OR '
        '(acordo_v2 = 1 AND acordo_classe = 0) THEN 1 ELSE 0 END FROM ('
        f'SELECT s.*, {financeiro_v2.ACORDO_V2_SQL} AS acordo_v2, '
        f'{financeiro_v2.CONFLITO_V2_SQL} AS conflito_v2 FROM ('
        f'SELECT {financeiro_v2.colunas_sql("c", "o")} '
        'FROM (SELECT ? AS c, ? AS o)) s)',
        (classificacao, observacao),
    ).fetchone()

    identificado, origem, pendencia_py = financeiro_v2.identificar_acordo(
        classificacao, observacao
    )
    assert bool(acordo) == identificado
    assert bool(classe) == (origem == 'classificacao_mv')
    assert bool(pendencia) == (pendencia_py is not None)


def test_nomes_das_colunas_cabem_no_oracle_12_1():
    for campo in (
        *financeiro_v2.CAMPOS_FORNECEDOR,
        *financeiro_v2.CONTAGENS_FORNECEDOR,
    ):
        assert len(campo) <= 30, campo
