# ruff: noqa: PLR2004, E501
"""Importação de entrada já lançada no MV (sem título). Dados fictícios."""

from datetime import date, datetime
from decimal import Decimal

import pytest

from app_prontocardio.routers import contas_pagar_boletos as rota
from app_prontocardio.services.contas_pagar_importacao import ImportacaoFalhou
from app_prontocardio.services.contas_pagar_importacao_entrada import (
    MODO,
    executar_importacao_entrada,
    simular_importacao_entrada,
)
from tests.test_contas_pagar_importacao import FakeCursor

AGORA = datetime(2026, 12, 18, 10, 0)
NOTA = {
    'prestador_cnpj': '12345678000190',
    'prestador_razao_social': 'FORNECEDOR FICTICIO',
    'numero_nfse': '777',
    'valor_servicos': '1000.00',
    'valor_liquido_nfse': '1000.00',
    'data_emissao': date(2026, 12, 10),
    'cd_multi_empresa': 1,
    'cd_oficina': 5,
}
BOLETO = {
    'id': 10,
    'valor': Decimal('1000.00'),
    'vencimento': date(2027, 1, 10),
    'divergencias': [],
}
ENTRADA = {
    'cd_ent_serv': 500,
    'cd_fornecedor': 70,
    'nr_documento': '0777',
    'nr_serie': 'U',
    'cd_oficina': 5,
    'vl_total': Decimal('1000.00'),
    'sn_importada_fnfi': 'N',
    'cd_con_pag': None,
    'cd_usuario': 'SETOR01',
    'dt_entrada': datetime(2026, 12, 11),
    'cd_multi_empresa': 1,
    'cnpj': '12345678000190',
    'qt_conclusao': 1,
}


def _respostas(**trocas):
    base = {
        'config': [
            {'empresa': 1, 'tp_compartilhamento': '4', 'usuario': 'FIN01'}
        ],
        'entrada_existente': [ENTRADA],
        'entrada_titulos': [],
        'entrada_documento': [
            {
                'vl_total': Decimal('1000.00'),
                'vl_saldo_documento': Decimal('0'),
                'sn_importada_fnfi': 'N',
                'sn_importado_financeiro': 'N',
                'observacao': None,
            }
        ],
        'entrada_duplicatas': [
            {
                'cd_parcela': 1,
                'dt_vencimento': datetime(2026, 12, 20),
                'vl_parcela': Decimal('1000.00'),
            }
        ],
        'entrada_retencoes': [],
        'entrada_travar': [{'sn_importada_fnfi': 'N', 'cd_con_pag': None}],
        'titulo': [{'cd_con_pag': 90001}],
        'indicadores': [{'sn_importada_fnfi': 'S', 'cd_con_pag': 90001}],
        'parcelas_titulo': [
            {'qt_parcelas': 1, 'vl_parcelas': Decimal('1000.00')}
        ],
        'titulos_imposto': [],
    }
    base.update(trocas)
    return base


class CursorComDelete(FakeCursor):
    """Como o FakeCursor, com o número de linhas apagadas configurável."""

    def __init__(self, respostas, apagadas=1, **kw):
        super().__init__(respostas, **kw)
        self.apagadas = apagadas

    def execute(self, sql, binds=None):
        super().execute(sql, binds)
        if sql.startswith('delete'):
            self.rowcount = self.apagadas


def _simular(nota=NOTA, boletos=(BOLETO,), **trocas):
    return simular_importacao_entrada(
        FakeCursor(_respostas(**trocas)),
        nota=dict(nota),
        boletos=list(boletos),
        agora=AGORA,
    )


def _codigos(resultado):
    return [p['codigo'] for p in resultado['pendencias']]


def test_boletos_substituem_as_duplicatas_e_importa_a_entrada_existente():
    resultado = _simular()

    assert resultado['apta'], resultado['pendencias']
    assert resultado['escolhas']['modo'] == MODO
    assert resultado['escolhas']['entrada']['cd_ent_serv'] == 500
    assert resultado['escolhas']['duplicatas_antigas'][0][
        'vl_parcela'
    ] == Decimal('1000.00')
    operacoes = [(g['tabela'], g['operacao']) for g in resultado['gravacoes']]
    assert operacoes == [('DUPLICATA', 'DELETE'), ('DUPLICATA', 'INSERT')]
    assert 'ENT_SERV' not in {g['tabela'] for g in resultado['gravacoes']}
    nova = resultado['gravacoes'][1]['campos']
    assert nova['dt_vencimento']['valor'] == date(2027, 1, 10)
    assert nova['nr_serie']['valor'] == 'U'
    # O documento da entrada (com o zero à esquerda) é o que vai para a função do MV.
    assert resultado['importacao']['parametros'] == {
        'p_cd_fornecedor': 70,
        'p_nr_documento': '0777',
        'p_nr_serie': 'U',
        'p_cd_multi_empresa': 1,
    }
    assert resultado['assinatura']


def test_retencao_da_entrada_vai_na_parcela_1_pelo_valor_bruto():
    nota = {**NOTA, 'valor_liquido_nfse': '950.00'}
    boletos = [
        {**BOLETO, 'valor': Decimal('500.00')},
        {
            **BOLETO,
            'id': 11,
            'valor': Decimal('450.00'),
            'vencimento': date(2027, 2, 10),
        },
    ]
    resultado = _simular(
        nota=nota,
        boletos=boletos,
        entrada_retencoes=[
            {
                'cd_detalhamento': 2,
                'ds_detalhamento': 'IRRF',
                'valor': Decimal('50.00'),
            }
        ],
    )

    assert resultado['apta'], resultado['pendencias']
    valores = [
        g['campos']['vl_parcela']['valor']
        for g in resultado['gravacoes']
        if g['operacao'] == 'INSERT'
    ]
    assert valores == [Decimal('550.00'), Decimal('450.00')]
    assert (
        resultado['importacao']['titulo_previsto']['impostos'][0][
            'cd_detalhamento'
        ]
        == 2
    )


def test_boletos_que_nao_fecham_com_as_duplicatas_bloqueiam():
    # NFS-e com outro valor bruto que a entrada do MV: não dá para saber o que corrigir.
    nota = {
        **NOTA,
        'valor_servicos': '1200.00',
        'valor_liquido_nfse': '900.00',
    }
    resultado = _simular(
        nota=nota, boletos=[{**BOLETO, 'valor': Decimal('900.00')}]
    )

    assert not resultado['apta']
    assert 'não fecham com o valor das duplicatas' in ' '.join(
        p['mensagem'] for p in resultado['pendencias']
    )
    assert resultado['gravacoes'] == []


@pytest.mark.parametrize(
    ('entradas', 'trecho'),
    [
        (
            [{**ENTRADA, 'cd_con_pag': 123, 'sn_importada_fnfi': 'S'}],
            'já tem título',
        ),
        ([ENTRADA, {**ENTRADA, 'cd_ent_serv': 501}], 'Há 2 entradas'),
        ([{**ENTRADA, 'cd_multi_empresa': 9}], 'Não há entrada'),
        ([], 'Não há entrada'),
    ],
)
def test_entrada_ambigua_ou_ja_importada_bloqueia(entradas, trecho):
    resultado = _simular(entrada_existente=entradas)

    assert not resultado['apta']
    assert trecho in resultado['pendencias'][0]['mensagem']


def test_entrada_do_proprio_cnpj_vale_mais_que_a_da_matriz():
    matriz = {**ENTRADA, 'cd_ent_serv': 499, 'cnpj': '12345678000109'}
    resultado = _simular(entrada_existente=[matriz, ENTRADA])

    assert resultado['apta'], resultado['pendencias']
    assert resultado['escolhas']['entrada']['cd_ent_serv'] == 500


def test_entrada_nao_concluida_ou_com_titulo_do_documento_bloqueia():
    resultado = _simular(
        entrada_existente=[{**ENTRADA, 'qt_conclusao': 0}],
        entrada_titulos=[{'cd_con_pag': 7}],
    )

    assert {'entrada', '-20001'} <= set(_codigos(resultado))


def test_executar_troca_duplicatas_e_chama_a_funcao_do_mv():
    resultado = _simular()
    cursor = CursorComDelete(_respostas())

    ids = executar_importacao_entrada(cursor, resultado)

    assert ids == {'ent_serv': 500, 'itent_serv': None, 'cd_con_pag': 90001}
    sqls = [s for s, _ in cursor.executados]
    apagou = next(
        i
        for i, s in enumerate(sqls)
        if s.startswith('delete from dbamv.duplicata')
    )
    gravou = next(
        i
        for i, s in enumerate(sqls)
        if s.startswith('insert into dbamv.duplicata')
    )
    funcao = next(
        i for i, s in enumerate(sqls) if 'fnc_importa_mges_fnfi_serv' in s
    )
    assert apagou < gravou < funcao
    assert 'nr_serie = :serie' in sqls[apagou]
    assert not any(s.startswith('insert into dbamv.ent_serv') for s in sqls)


def test_executar_recusa_se_o_numero_de_duplicatas_mudou():
    resultado = _simular()

    with pytest.raises(ImportacaoFalhou, match='Esperadas 1 duplicatas'):
        executar_importacao_entrada(
            CursorComDelete(_respostas(), apagadas=2), resultado
        )


def test_executar_recusa_se_a_entrada_foi_importada_depois_da_simulacao():
    resultado = _simular()
    cursor = CursorComDelete(
        _respostas(
            entrada_travar=[{'sn_importada_fnfi': 'S', 'cd_con_pag': 5}]
        )
    )

    with pytest.raises(ImportacaoFalhou, match='mudou no MV'):
        executar_importacao_entrada(cursor, resultado)
    assert not any(s.startswith('delete') for s, _ in cursor.executados)


def test_rota_escolhe_o_importador_pela_situacao_no_mv(monkeypatch):
    monkeypatch.setattr(
        rota,
        '_lancadas_mv',
        lambda *a: {
            ('12345678000190', '777'): {'cd_ent_serv': 500, 'cd_con_pag': None}
        },
    )
    assert (
        rota._importador(None, '12345678000190', '777')[0]
        is simular_importacao_entrada
    )
    monkeypatch.setattr(rota, '_lancadas_mv', lambda *a: {})
    assert (
        rota._importador(None, '12345678000190', '777')[0]
        is rota.simular_importacao
    )


def test_parcela_1_absorve_o_centavo_e_o_documento_continua_fechado():
    nota = {**NOTA, 'valor_servicos': '816.13', 'valor_liquido_nfse': '765.93'}
    resultado = _simular(
        nota=nota,
        boletos=[{**BOLETO, 'valor': Decimal('765.93')}],
        entrada_documento=[
            {
                'vl_total': Decimal('816.13'),
                'vl_saldo_documento': Decimal('0'),
                'sn_importada_fnfi': 'N',
                'sn_importado_financeiro': 'N',
                'observacao': None,
            }
        ],
        entrada_duplicatas=[
            {
                'cd_parcela': 1,
                'dt_vencimento': datetime(2027, 1, 4),
                'vl_parcela': Decimal('816.13'),
            }
        ],
        entrada_retencoes=[
            {
                'cd_detalhamento': 2,
                'ds_detalhamento': 'IRRF',
                'valor': Decimal('12.24'),
            },
            {
                'cd_detalhamento': 11,
                'ds_detalhamento': 'CSRF',
                'valor': Decimal('37.95'),
            },
        ],
    )

    assert resultado['apta'], resultado['pendencias']
    novas = [
        g['campos']['vl_parcela']['valor']
        for g in resultado['gravacoes']
        if g['operacao'] == 'INSERT'
    ]
    assert novas == [Decimal('816.13')]


def test_retencao_da_entrada_diferente_da_nfse_pede_correcao_no_mv():
    nota = {
        **NOTA,
        'valor_servicos': '1000.00',
        'valor_liquido_nfse': '1000.00',
    }
    resultado = _simular(
        nota=nota,
        entrada_retencoes=[
            {
                'cd_detalhamento': 3,
                'ds_detalhamento': 'ISS',
                'valor': Decimal('10.00'),
            }
        ],
    )

    assert not resultado['apta']
    mensagem = resultado['pendencias'][0]['mensagem']
    assert 'R$ 10.00' in mensagem
    assert 'R$ 0.00' in mensagem
    assert 'Corrija os impostos da entrada no MV' in mensagem
