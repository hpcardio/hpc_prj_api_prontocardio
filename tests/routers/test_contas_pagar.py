# ruff: noqa: PLR2004

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import contas_pagar


class FakeMappings:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return FakeMappings(self.rows)

    def scalar_one(self):
        return self.rows[0]

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.executions = []
        self.commits = 0

    def execute(self, statement, params=None):
        self.executions.append((str(statement), params))
        return FakeResult(next(self.responses, []))

    def commit(self):
        self.commits += 1


CAMPOS_DO_PAGAMENTO = ('valor_honrado_oracle', 'pagamentos_mv')
CAMPOS_DO_ACORDO = {
    'vencimento_original': 'vencimento_original',
    'data_acordo': 'data_acordo',
    'acordo_parcela_nova': 'parcela_nova',
    'vencimento_anterior': 'vencimento_anterior',
    'data_alteracao_vencimento': 'data_alteracao_vencimento',
}


def respostas_em_partes(titulos):
    """Respostas do MV à leitura dos fornecedores em partes.

    Títulos, pagamentos e acordos (ORACLE_*_TODOS_QUERY), montados a partir
    de linhas no formato de ORACLE_TITULOS_QUERY.
    """
    return [
        [
            {
                campo: valor
                for campo, valor in titulo.items()
                if campo not in CAMPOS_DO_PAGAMENTO
                and campo not in CAMPOS_DO_ACORDO
            }
            for titulo in titulos
        ],
        [
            {
                'codigo_parcela_pk': titulo['codigo_parcela_pk'],
                'valor_pago': titulo.get('valor_honrado_oracle') or 0,
                'pagamentos_mv': titulo.get('pagamentos_mv'),
            }
            for titulo in titulos
        ],
        [
            {
                'cd_itcon_pag': titulo['codigo_parcela_pk'],
                **{
                    coluna: titulo.get(campo)
                    for campo, coluna in CAMPOS_DO_ACORDO.items()
                },
            }
            for titulo in titulos
            if any(titulo.get(campo) for campo in CAMPOS_DO_ACORDO)
        ],
    ]


def titulo_mv(codigo, parcela, valor, vencimento, **campos):
    return {
        'codigo_fornecedor': codigo,
        'referencia_sem_cadastro': None,
        'nome_fornecedor': f'Fornecedor {codigo}',
        'codigo_parcela_pk': parcela,
        'codigo_contas_pagar': parcela + 1000,
        'numero_documento': f'NF-{parcela}',
        'descricao_conta': 'Teste',
        'numero_parcela': 1,
        'data_lancamento': date(2026, 1, 2),
        'data_emissao': date(2026, 1, 2),
        'valor_duplicata': Decimal(valor),
        'valor_nota_fiscal': Decimal(valor),
        'data_vencimento': vencimento,
        'tipo_quitacao': 'comprometido',
        'classificacao': None,
        'valor_honrado_oracle': Decimal('0'),
        **campos,
    }


def test_consulta_oracle_converte_saldos_e_atraso(monkeypatch):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 9, 17)
    )
    oracle = FakeSession([
        [
            {
                'codigo_fornecedor': 10,
                'nome_fornecedor': 'Fornecedor crítico',
                'codigo_parcela_pk': 99,
                'codigo_contas_pagar': 88,
                'numero_documento': 'NF-10',
                'descricao_conta': 'Medicamentos',
                'numero_parcela': 1,
                'data_lancamento': datetime(2026, 5, 20, 0, 0),
                'data_emissao': datetime(2026, 5, 18, 0, 0),
                'valor_duplicata': Decimal('500000'),
                'valor_nota_fiscal': Decimal('1000000'),
                'data_vencimento': datetime(2026, 6, 9, 0, 0),
                'tipo_quitacao': 'parcialmente pago',
                'valor_honrado_oracle': Decimal('100000'),
            }
        ]
    ])

    titulos = contas_pagar._consultar_titulos_oracle(oracle, [10])
    resultado = contas_pagar._agrupar_fornecedores(
        titulos,
        {
            99: [
                {
                    'valor_pago': Decimal('50000'),
                    'codigo_fornecedor': 10,
                }
            ]
        },
    )

    assert resultado[0]['dias_atraso'] == 100
    assert resultado[0]['vencimento_mais_antigo'] == date(2026, 6, 9)
    assert resultado[0]['titulos'][0]['data_lancamento'] == date(2026, 5, 20)
    assert resultado[0]['titulos'][0]['data_emissao'] == date(2026, 5, 18)
    assert resultado[0]['titulos'][0]['valor_nota_fiscal'] == Decimal(
        '1000000.00'
    )
    assert resultado[0]['valor_total'] == Decimal('500000.00')
    assert resultado[0]['valor_total_honrado'] == Decimal('150000.00')
    assert resultado[0]['valor_total_vencido'] == Decimal('350000.00')
    assert resultado[0]['saldo_a_pagar'] == Decimal('350000.00')
    assert resultado[0]['total_dias_vencidos'] == 100


def test_titulos_do_fornecedor_sao_ordenados_por_maior_atraso(monkeypatch):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 9, 17)
    )
    base = {
        'codigo_fornecedor': 10,
        'nome_fornecedor': 'Fornecedor crítico',
        'codigo_contas_pagar': 88,
        'numero_documento': 'NF-10',
        'descricao_conta': 'Medicamentos',
        'numero_parcela': 1,
        'valor_total': Decimal('100'),
        'tipo_quitacao': 'previsto',
        'valor_honrado_oracle': Decimal('0'),
    }
    titulos = [
        {**base, 'codigo_parcela': 1, 'data_vencimento': date(2026, 8, 1)},
        {**base, 'codigo_parcela': 2, 'data_vencimento': date(2026, 5, 1)},
        {**base, 'codigo_parcela': 3, 'data_vencimento': date(2026, 7, 1)},
    ]

    resultado = contas_pagar._agrupar_fornecedores(titulos, {})

    assert [
        titulo['codigo_parcela'] for titulo in resultado[0]['titulos']
    ] == [2, 3, 1]
    assert [
        titulo['dias_vencidos'] for titulo in resultado[0]['titulos']
    ] == sorted(
        [titulo['dias_vencidos'] for titulo in resultado[0]['titulos']],
        reverse=True,
    )


def test_titulo_sem_saldo_mostra_dias_sem_alterar_prioridade(monkeypatch):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 9, 20)
    )
    base = {
        'codigo_fornecedor': 10,
        'nome_fornecedor': 'Fornecedor',
        'tipo_quitacao': 'previsto',
        'valor_honrado_oracle': Decimal('0'),
    }
    titulos = [
        {
            **base,
            'codigo_parcela': 1,
            'data_vencimento': date(2022, 9, 10),
            'valor_total': Decimal('0'),
        },
        {
            **base,
            'codigo_parcela': 2,
            'data_vencimento': date(2026, 9, 3),
            'valor_total': Decimal('100'),
        },
    ]

    fornecedor = contas_pagar._agrupar_fornecedores(titulos, {})[0]

    assert fornecedor['titulos'][0]['codigo_parcela'] == 1
    assert (
        fornecedor['titulos'][0]['dias_vencidos']
        == (date(2026, 9, 20) - date(2022, 9, 10)).days
    )
    assert fornecedor['titulos'][1]['dias_vencidos'] == 17
    assert fornecedor['dias_atraso'] == 17
    assert fornecedor['total_dias_vencidos'] == 17
    assert fornecedor['titulos_vencidos'] == 1
    assert fornecedor['valor_total_vencido'] == Decimal('100')


def test_hoje_hospital_nao_adianta_data_quando_utc_virou_o_dia(monkeypatch):
    class DataHoraFixa:
        @staticmethod
        def now(fuso):
            horario_utc = datetime(2026, 9, 21, 2, 30, tzinfo=timezone.utc)
            return horario_utc.astimezone(fuso)

    monkeypatch.setattr(contas_pagar, 'datetime', DataHoraFixa)

    assert contas_pagar._hoje_hospital() == date(2026, 9, 20)


def test_divida_inicial_usa_primeiro_snapshot_do_acompanhamento():
    session = FakeSession([[Decimal('9727809.96')]])

    valor = contas_pagar._valor_vencido_inicio_acompanhamento(session)

    sql, _ = session.executions[0]
    assert 'ORDER BY data_referencia ASC' in sql
    assert 'LIMIT 1' in sql
    assert valor == Decimal('9727809.96')


def test_divida_inicial_inexistente_retorna_none():
    session = FakeSession([[]])

    assert contas_pagar._valor_vencido_inicio_acompanhamento(session) is None


def test_pagamento_titulo_pode_ser_incluido_atualizado_e_excluido():
    usuario = SimpleNamespace(id=7)
    payload = contas_pagar.PagamentoTituloInput(
        data_pagamento='2026-09-17',
        valor_pago='1250.50',
        banco='Banco Pronto',
        agencia='0001',
        numero_conta='12345-6',
        observacao='Pagamento parcial',
    )
    inclusao = FakeSession([[31]])

    resposta = contas_pagar.registrar_pagamento_titulo(
        10, 99, payload, usuario, inclusao, FakeSession([[1]])
    )

    assert resposta['id'] == 31
    assert inclusao.executions[0][1]['parcela'] == 99
    assert inclusao.executions[0][1]['banco'] == 'Banco Pronto'
    assert inclusao.executions[0][1]['agencia'] == '0001'
    assert inclusao.executions[0][1]['numero_conta'] == '12345-6'
    assert inclusao.commits == 1

    atualizacao = FakeSession([[31]])
    resposta = contas_pagar.atualizar_pagamento_titulo(
        10, 99, 31, payload, usuario, atualizacao, FakeSession([[1]])
    )
    assert resposta['detail'] == 'Pagamento atualizado com sucesso.'
    assert atualizacao.commits == 1

    exclusao = FakeSession([[31]])
    resposta = contas_pagar.excluir_pagamento_titulo(
        10, 99, 31, usuario, exclusao
    )
    assert resposta.status_code == 204
    assert exclusao.commits == 1


def test_criticidade_e_atualizada_sem_sobrescrever_tratamento():
    session = FakeSession([[]])

    resposta = contas_pagar.atualizar_criticidade_fornecedor(
        10,
        contas_pagar.CriticidadeFornecedorInput(critico=True),
        SimpleNamespace(id=7),
        session,
    )

    sql, params = session.executions[0]
    assert 'critico = EXCLUDED.critico' in sql
    assert 'pagamento_imediato = EXCLUDED' not in sql
    assert params == {'codigo': 10, 'critico': True, 'usuario_id': 7}
    assert resposta['detail'] == 'Fornecedor marcado como crítico.'


def test_prioridade_ordena_criticos_e_depois_maior_atraso():
    fornecedores = [
        {
            'codigo': 1,
            'critico': False,
            'dias_atraso': 500,
            'valor_total_vencido': Decimal('1'),
        },
        {
            'codigo': 2,
            'critico': True,
            'dias_atraso': 30,
            'valor_total_vencido': Decimal('1'),
        },
        {
            'codigo': 3,
            'critico': True,
            'dias_atraso': 90,
            'valor_total_vencido': Decimal('1'),
        },
        {
            'codigo': 4,
            'critico': False,
            'dias_atraso': 100,
            'valor_total_vencido': Decimal('1'),
        },
    ]

    fornecedores.sort(key=contas_pagar._chave_prioridade_fornecedor)

    assert [item['codigo'] for item in fornecedores] == [3, 2, 1, 4]


def test_salvar_tratamento_faz_upsert_com_usuario():
    session = FakeSession([[]])
    payload = contas_pagar.TratamentoInput(
        critico=True,
        pagamento_imediato='100000',
        status='NEGOCIACAO',
        responsavel='Ana',
    )

    resposta = contas_pagar.salvar_tratamento(
        10, payload, SimpleNamespace(id=7), session
    )

    assert resposta['detail'] == 'Tratamento salvo com sucesso.'
    assert session.executions[0][1]['codigo'] == 10
    assert session.executions[0][1]['usuario'] == 7
    assert session.commits == 1


def test_excluir_remove_apenas_tratamento_operacional():
    session = FakeSession([[]])

    resposta = contas_pagar.excluir_tratamento(
        10, SimpleNamespace(id=7), session
    )

    sql, params = session.executions[0]
    assert 'contas_pagar_tratamentos' in sql
    assert 'HPC_V_CONTAS_A_PAGAR' not in sql
    assert params == {'codigo': 10}
    assert resposta.status_code == 204


def test_exportacao_completa_preserva_filtros_e_nao_registra_snapshot(
    monkeypatch,
):

    suppliers = []
    for codigo in range(1, 206):
        item = dict(
            codigo_fornecedor=codigo,
            nome_fornecedor='Fornecedor',
            dias_atraso=codigo,
            vencimento_mais_antigo=date(2026, 1, 1),
            titulos=[],
            titulos_vencidos=1,
            titulos_correntes=0,
        )
        for campo in (
            'valor_total',
            'valor_total_vencido',
            'valor_total_honrado',
            'saldo_a_pagar',
            'valor_a_pagar_ate_hoje',
            'valor_corrente',
            'novos_vencidos_7d',
        ):
            item[campo] = Decimal('10')
        suppliers.append(item)
    consulta = Mock(side_effect=lambda *a, **k: deepcopy(suppliers))
    detalhes = Mock(return_value=[])
    snapshot = Mock()
    monkeypatch.setattr(contas_pagar, '_consultar_oracle', consulta)
    monkeypatch.setattr(contas_pagar, '_consultar_titulos_oracle', detalhes)
    monkeypatch.setattr(contas_pagar, '_pagamentos_manuais', lambda s: {})
    monkeypatch.setattr(
        contas_pagar,
        '_tratamentos',
        lambda s: {
            i: {'critico': True, 'status': 'NEGOCIACAO'} for i in range(1, 151)
        },
    )
    monkeypatch.setattr(contas_pagar, '_registrar_snapshot', snapshot)
    monkeypatch.setattr(contas_pagar, '_historico', lambda s: [])
    monkeypatch.setattr(
        contas_pagar, '_valor_vencido_inicio_acompanhamento', lambda s: None
    )
    args = dict(
        _=None,
        session=None,
        oracle=None,
        q='Fornecedor',
        criticidade='criticos',
        status='NEGOCIACAO',
        page=9,
        page_size=20,
    )
    result = contas_pagar.listar_contas_pagar(**args, exportar=True)
    assert result['resumo']['valor_a_pagar_ate_hoje'] == '2050.00'
    assert result['total'] == 150
    assert len(result['fornecedores']) == 150
    assert result['total_pages'] == 1
    assert result['page'] == 1
    assert result['fornecedores'][0]['codigo_fornecedor'] == 150
    assert result['fornecedores'][-1]['codigo_fornecedor'] == 1
    consulta.assert_called_once()
    detalhes.assert_called_once()
    assert len(detalhes.call_args.args[1]) == 150
    snapshot.assert_not_called()
    args['page'] = 1
    paged = contas_pagar.listar_contas_pagar(**args)
    assert len(paged['fornecedores']) == 20
    assert paged['total_pages'] == 8
    assert paged['resumo']['valor_a_pagar_ate_hoje'] == '2050.00'
    snapshot.assert_called_once()


def _linha_titulo(codigo_fornecedor, parcela, referencia=None):
    return {
        'codigo_fornecedor': codigo_fornecedor,
        'referencia_sem_cadastro': referencia,
        'nome_fornecedor': 'Fornecedor',
        'codigo_parcela_pk': parcela,
        'codigo_contas_pagar': parcela,
        'numero_documento': f'NF-{parcela}',
        'descricao_conta': 'Medicamentos',
        'numero_parcela': 1,
        'data_lancamento': datetime(2026, 5, 20, 0, 0),
        'data_emissao': datetime(2026, 5, 18, 0, 0),
        'valor_duplicata': Decimal('500'),
        'data_vencimento': datetime(2026, 6, 9, 0, 0),
        'tipo_quitacao': 'quitado',
        'valor_honrado_oracle': Decimal('500'),
    }


def test_titulos_exportacao_respeita_limite_oracle():
    oracle = FakeSession([[]])
    assert (
        contas_pagar._consultar_titulos_oracle(oracle, list(range(1000))) == []
    )
    # Up to 1000 suppliers: one filtered statement, IN list within the limit.
    assert len(oracle.executions) == 1
    _, params = oracle.executions[0]
    assert len(params['codigos_fornecedor']) == 1000

    oracle = FakeSession([[], [], []])
    assert (
        contas_pagar._consultar_titulos_oracle(oracle, list(range(1001))) == []
    )
    # More than 1000: titles, payments and agreements, one scan each and
    # without any IN list (no block rescans).
    assert len(oracle.executions) == 3
    for sql, params in oracle.executions:
        assert 'codigos_fornecedor' not in params
        assert 'referencias_sem_cadastro' not in params
        assert ':codigos_fornecedor' not in sql
        assert ':referencias_sem_cadastro' not in sql


def test_exportacao_ampla_filtra_fornecedores_em_python_com_sem_cadastro():
    sem_cadastro = contas_pagar._identidade_fornecedor({
        'codigo_fornecedor': None, 'referencia_sem_cadastro': 'nome:ACME',
    })
    solicitados = [*range(1, 1001), sem_cadastro]
    oracle = FakeSession([[
        _linha_titulo(5, 50),
        _linha_titulo(5000, 51),  # not requested
        _linha_titulo(None, 52, referencia='nome:ACME'),
        _linha_titulo(None, 53, referencia='nome:OUTRO'),  # not requested
        _linha_titulo(7, None),  # no installment key: skipped
    ], [
        {'codigo_parcela_pk': 50, 'valor_pago': Decimal('300'),
         'pagamentos_mv': '2026-06-09=300.00=28=Débito C/C'},
        {'codigo_parcela_pk': 51, 'valor_pago': Decimal('1'),
         'pagamentos_mv': None},
    ], [
        {'cd_itcon_pag': 52, 'vencimento_original': datetime(2026, 4, 10),
         'data_acordo': datetime(2026, 11, 12, 9, 30), 'parcela_nova': 1},
    ]])

    titulos = contas_pagar._consultar_titulos_oracle(
        oracle, solicitados, incluir_pagos=True, excluir_provisoes_oc=True,
        classificacao='Medicamentos', data_inicio=date(2026, 1, 1),
    )

    assert [t['codigo_parcela'] for t in titulos] == [50, 52]
    assert titulos[1]['codigo_fornecedor'] == sem_cadastro
    assert titulos[1]['sem_cadastro'] is True
    # Pagamentos e acordos, lidos à parte, entram na parcela certa.
    assert titulos[0]['valor_honrado_oracle'] == Decimal('300.00')
    assert titulos[0]['pagamentos_mv'] == [
        {'data': '2026-06-09', 'valor': '300.00',
         'codigo_processo': 28, 'processo': 'Débito C/C'}
    ]
    assert titulos[0]['data_vencimento_original'] is None
    assert titulos[0]['acordo_parcela_nova'] is False
    assert titulos[1]['valor_honrado_oracle'] == Decimal('0.00')
    assert titulos[1]['pagamentos_mv'] == []
    assert titulos[1]['data_vencimento_original'] == date(2026, 4, 10)
    assert titulos[1]['data_acordo'] == date(2026, 11, 12)
    assert titulos[1]['acordo_parcela_nova'] is True
    _, params = oracle.executions[0]
    assert params == {
        'data_inicio': date(2026, 1, 1),
        'data_fim': None,
        'classificacao': 'Medicamentos',
        'incluir_pagos': 1,
        'excluir_provisoes_oc': 1,
        'processo_provisao_oc': contas_pagar.PROCESSO_PROVISAO_OC,
    }


def test_vencimento_anterior_a_alteracao_no_mv_aparece_sem_acordo():
    # Prorrogada no dia do vencimento (não é acordo) e de novo já vencida:
    # o vencimento de antes da primeira alteração vem do histórico.
    alterada = {
        **_linha_titulo(5, 60), 'data_vencimento': datetime(2026, 12, 15),
        'vencimento_anterior': datetime(2026, 11, 17),
        'data_alteracao_vencimento': datetime(2026, 11, 17, 11, 34),
    }
    voltou = {
        **_linha_titulo(5, 61), 'vencimento_anterior': datetime(2026, 6, 9),
        'data_alteracao_vencimento': datetime(2026, 6, 1),
    }
    oracle = FakeSession([[alterada, voltou, _linha_titulo(5, 62)]])

    titulos = contas_pagar._consultar_titulos_oracle(oracle, [5])

    assert titulos[0]['data_vencimento_original'] is None
    assert titulos[0]['data_vencimento_anterior'] == date(2026, 11, 17)
    assert titulos[0]['data_alteracao_vencimento'] == date(2026, 11, 17)
    # Voltou à data de antes ou nunca foi alterada: nada a mostrar.
    for titulo in titulos[1:]:
        assert titulo['data_vencimento_anterior'] is None
        assert titulo['data_alteracao_vencimento'] is None


def test_vencimento_anterior_na_exportacao_completa():
    oracle = FakeSession([
        [_linha_titulo(5, 70), _linha_titulo(5, 71)],
        [],
        [
            {'cd_itcon_pag': 70, 'vencimento_original': None,
             'data_acordo': None, 'parcela_nova': None,
             'vencimento_anterior': datetime(2026, 5, 30),
             'data_alteracao_vencimento': datetime(2026, 5, 29)},
        ],
    ])

    titulos = contas_pagar._consultar_titulos_oracle(
        oracle, list(range(1, 1002))
    )

    assert titulos[0]['data_vencimento_anterior'] == date(2026, 5, 30)
    assert titulos[0]['data_alteracao_vencimento'] == date(2026, 5, 29)
    assert titulos[0]['data_vencimento_original'] is None
    assert titulos[1]['data_vencimento_anterior'] is None
    acordos = contas_pagar.ORACLE_ACORDOS_TODOS_QUERY.text
    assert 'FULL OUTER JOIN historico_vencimento ht' in acordos
    todos = contas_pagar.ORACLE_TITULOS_TODOS_QUERY.text
    assert 'historico_vencimento' not in todos
    filtrada = contas_pagar.ORACLE_TITULOS_QUERY.text
    assert 'LEFT JOIN historico_vencimento ht' in filtrada
    assert 'p.vencimento_anterior,\n       p.data_alteracao_vencimento' in (
        filtrada
    )


def test_exportacao_completa_divide_a_consulta_de_titulos_em_tres():
    filtrada = contas_pagar.ORACLE_TITULOS_QUERY.text
    todos = contas_pagar.ORACLE_TITULOS_TODOS_QUERY.text
    inicio = filtrada.index(contas_pagar._FILTRO_FORNECEDORES_TITULOS)
    fim = filtrada.index(contas_pagar._GROUP_BY_TITULOS)
    # Exactly the supplier condition (codes and unregistered references).
    assert filtrada[inicio:fim] == (
        '     WHERE v.codigo_do_fornecedor IN :codigos_fornecedor\n'
        f'        OR ({contas_pagar.REFERENCIA_SEM_CADASTRO_SQL})'
        ' IN :referencias_sem_cadastro\n'
    )
    for trecho in (
        ':incluir_pagos', ':data_inicio', ':data_fim', ':classificacao',
        ':excluir_provisoes_oc',
    ):
        assert trecho in todos
    # Pagamentos e acordos saem da consulta pesada (limite de 20 s no MV).
    for trecho in (
        'pagamentos_distintos', 'pg.', 'acordos', 'a.vencimento_original',
        'historico_prorrogacao', 'ORDER BY p.codigo_fornecedor',
    ):
        assert trecho not in todos
    # As outras duas leem os mesmos blocos da consulta filtrada.
    pagamentos = contas_pagar.ORACLE_PAGAMENTOS_TODOS_QUERY.text
    blocos = filtrada[
        filtrada.index('pagamentos_distintos AS ('):
        filtrada.index('parcelas AS (\n')
    ].rstrip().rstrip(',')
    assert blocos in pagamentos
    assert contas_pagar.ACORDOS_CTE in (
        contas_pagar.ORACLE_ACORDOS_TODOS_QUERY.text
    )


def test_total_ate_hoje_inclui_hoje_exclui_futuro_e_desconta_pagamentos(
    monkeypatch,
):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 10, 22)
    )
    titulos = [
        dict(
            codigo_fornecedor=1,
            nome_fornecedor='Teste',
            codigo_parcela=n,
            valor_total=Decimal('100'),
            valor_honrado_oracle=Decimal('20'),
            data_vencimento=day,
        )
        for n, day in enumerate(
            (date(2026, 10, 21), date(2026, 10, 22), date(2026, 10, 23), None),
            1,
        )
    ]
    result = contas_pagar._agrupar_fornecedores(
        titulos, {2: [{'valor_pago': Decimal('30'), 'codigo_fornecedor': 1}]}
    )[0]
    assert result['valor_a_pagar_ate_hoje'] == Decimal('130')
    assert result['valor_total_vencido'] == Decimal('80')
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 10, 23)
    )
    assert contas_pagar._agrupar_fornecedores(titulos, {})[0][
        'valor_a_pagar_ate_hoje'
    ] == Decimal('240')


def test_consulta_oracle_traz_campos_da_planilha_do_mv():
    base = {
        'codigo_fornecedor': 10,
        'nome_fornecedor': 'Fornecedor',
        'codigo_parcela_pk': 99,
        'codigo_contas_pagar': 88,
        'numero_documento': 'NF-10',
        'descricao_conta': 'Medicamentos',
        'numero_parcela': 1,
        'data_lancamento': datetime(2026, 5, 20, 0, 0),
        'data_emissao': datetime(2026, 5, 18, 0, 0),
        'valor_duplicata': Decimal('500'),
        'data_vencimento': datetime(2026, 6, 9, 0, 0),
        'tipo_quitacao': 'parcialmente pago',
        'valor_honrado_oracle': Decimal('100'),
    }
    oracle = FakeSession([
        [
            {
                **base,
                'observacao': 'Pagar com boleto',
                'valor_desconto': Decimal('12.346'),
                'valor_acrescimo': Decimal('1'),
                'data_pagamento_mv': datetime(2026, 6, 10, 0, 0),
            },
            {**base, 'codigo_parcela_pk': 100},
        ]
    ])

    com, sem = contas_pagar._consultar_titulos_oracle(oracle, [10])

    assert com['observacao'] == 'Pagar com boleto'
    assert com['valor_desconto'] == Decimal('12.35')
    assert com['valor_acrescimo'] == Decimal('1.00')
    assert com['data_pagamento_mv'] == date(2026, 6, 10)
    assert sem['observacao'] is None
    assert sem['valor_desconto'] is None
    assert sem['valor_acrescimo'] is None
    assert sem['data_pagamento_mv'] is None
    assert sem['pagamentos_mv'] == []
    assert sem['empresa'] is None
    assert sem['cd_multi_empresa'] is None
    assert sem['codigo_processo'] is None
    assert sem['conta_contabil'] is None


def test_titulo_traz_cada_pagamento_do_mv_e_a_empresa():
    # Parcela quitada em dois dias: a view repete a data da quitação, os
    # pagamentos vêm com a data de cada um (PAGCON_PAG.DT_PAGAMENTO).
    oracle = FakeSession([[{
        'codigo_fornecedor': 10, 'nome_fornecedor': 'Fornecedor',
        'codigo_parcela_pk': 99, 'codigo_contas_pagar': 88,
        'numero_documento': '1/2026', 'descricao_conta': 'Folha',
        'numero_parcela': 1, 'data_lancamento': None,
        'data_emissao': None, 'valor_duplicata': Decimal('1000'),
        'data_vencimento': datetime(2026, 12, 1),
        'tipo_quitacao': 'quitado',
        'valor_honrado_oracle': Decimal('1000'),
        'data_pagamento_mv': datetime(2026, 12, 2),
        'pagamentos_mv': (
            '2026-12-01=937.50=28=Débito C/C;'
            '2026-12-02=62.5=1491=Desconto Total no Valor Devido  ;=0=='
        ),
        'cd_multi_empresa': 2, 'empresa': 'PRONTO ATENDIMENTO',
        'codigo_processo': Decimal('1413'),
        'processo': 'Contas a Pagar de Diversos',
        'codigo_conta_contabil': Decimal('243'),
        'conta_contabil': 'FORNECEDORES',
    }]])

    (titulo,) = contas_pagar._consultar_titulos_oracle(oracle, [10])

    assert titulo['pagamentos_mv'] == [
        {'data': '2026-12-01', 'valor': '937.50',
         'codigo_processo': 28, 'processo': 'Débito C/C'},
        {'data': '2026-12-02', 'valor': '62.50', 'codigo_processo': 1491,
         'processo': 'Desconto Total no Valor Devido'},
        {'data': None, 'valor': '0.00',
         'codigo_processo': None, 'processo': None},
    ]
    assert titulo['cd_multi_empresa'] == 2
    assert titulo['empresa'] == 'PRONTO ATENDIMENTO'
    assert titulo['codigo_processo'] == 1413
    assert titulo['processo'] == 'Contas a Pagar de Diversos'
    assert titulo['codigo_conta_contabil'] == 243
    assert titulo['conta_contabil'] == 'FORNECEDORES'


def test_consulta_de_titulos_le_a_data_de_cada_pagamento():
    sql = contas_pagar.ORACLE_TITULOS_QUERY.text
    assert 'MAX(pc.dt_pagamento) AS data_pagamento' in sql
    assert (
        'LEFT JOIN dbamv.PAGCON_PAG pc '
        'ON pc.cd_pagcon_pag = v.codigo_pagamento_pk'
    ) in sql
    assert 'AS pagamentos_mv' in sql
    assert 'MAX(me.ds_multi_empresa) AS empresa' in sql
    # Exportação completa (sem filtro de fornecedor): mesmos campos.
    todos = contas_pagar.ORACLE_TITULOS_TODOS_QUERY.text
    assert 'AS pagamentos_mv' in (
        contas_pagar.ORACLE_PAGAMENTOS_TODOS_QUERY.text
    )
    assert 'LEFT JOIN dbamv.CON_PAG cp' in todos
    # Processo da baixa: o do pagamento, não o do título.
    for trecho in ('MAX(pc.cd_processo) AS codigo_processo',
                   'ON prb.cd_processo = pc.cd_processo'):
        assert trecho in sql, trecho
        assert trecho in contas_pagar.ORACLE_PAGAMENTOS_TODOS_QUERY.text
    # Processo (por empresa) e conta contábil do título, como na M_CONPAG_RES.
    for trecho in ('MAX(pr.ds_processo) AS processo',
                   'pr.cd_multi_empresa = cp.cd_multi_empresa',
                   'plc.cd_reduzido = cp.cd_reduzido',
                   'p.codigo_conta_contabil'):
        assert trecho in sql, trecho
        assert trecho in todos, trecho


def test_titulo_quitado_vem_sem_saldo_e_depois_dos_abertos(monkeypatch):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 11, 11)
    )
    base = {
        'codigo_fornecedor': 10,
        'nome_fornecedor': 'Fornecedor',
        'valor_total': Decimal('100'),
    }
    titulos = [
        {
            **base,
            'codigo_parcela': 1,
            'tipo_quitacao': 'quitado',
            'data_vencimento': date(2026, 1, 10),
            # Paid with a discount: the paid value is below face value.
            'valor_honrado_oracle': Decimal('90'),
        },
        {
            **base,
            'codigo_parcela': 2,
            'tipo_quitacao': 'previsto',
            'data_vencimento': date(2026, 11, 1),
            'valor_honrado_oracle': Decimal('0'),
        },
    ]

    fornecedor = contas_pagar._agrupar_fornecedores(titulos, {})[0]

    assert [t['codigo_parcela'] for t in fornecedor['titulos']] == [2, 1]
    pago = fornecedor['titulos'][1]
    assert pago['saldo_a_pagar'] == Decimal('0')
    assert pago['dias_vencidos'] == 0
    assert pago['valor_total_honrado'] == Decimal('90')
    assert fornecedor['valor_total_vencido'] == Decimal('100')
    assert fornecedor['saldo_a_pagar'] == Decimal('100')
    assert fornecedor['titulos_vencidos'] == 1
    assert fornecedor['dias_atraso'] == 10


def test_consulta_titulos_so_traz_quitados_quando_pedido():
    oracle = FakeSession([[], []])
    contas_pagar._consultar_titulos_oracle(oracle, [10])
    contas_pagar._consultar_titulos_oracle(oracle, [10], incluir_pagos=True)

    sql = oracle.executions[0][0]
    assert ":incluir_pagos = 1 AND p.tipo_quitacao = 'quitado'" in sql
    assert [params['incluir_pagos'] for _, params in oracle.executions] == [
        0,
        1,
    ]


def test_listagem_repassa_incluir_pagos_so_aos_titulos(monkeypatch):
    fornecedor = dict(
        codigo_fornecedor=1,
        nome_fornecedor='Fornecedor',
        dias_atraso=5,
        vencimento_mais_antigo=date(2026, 1, 1),
        titulos=[],
        titulos_vencidos=1,
        titulos_correntes=0,
        **{
            campo: Decimal('10')
            for campo in (
                'valor_total',
                'valor_total_vencido',
                'valor_total_honrado',
                'saldo_a_pagar',
                'valor_a_pagar_ate_hoje',
                'valor_corrente',
                'novos_vencidos_7d',
            )
        },
    )
    consulta = Mock(side_effect=lambda *a, **k: [deepcopy(fornecedor)])
    detalhes = Mock(return_value=[])
    monkeypatch.setattr(contas_pagar, '_consultar_oracle', consulta)
    monkeypatch.setattr(contas_pagar, '_consultar_titulos_oracle', detalhes)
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

    padrao = contas_pagar.listar_contas_pagar(**args)
    assert detalhes.call_args.kwargs['incluir_pagos'] is False
    com_pagos = contas_pagar.listar_contas_pagar(**args, incluir_pagos=True)
    assert detalhes.call_args.kwargs['incluir_pagos'] is True
    assert com_pagos['resumo'] == padrao['resumo']
    assert consulta.call_count == 2


def test_consulta_fornecedores_so_lista_quitados_quando_pedido(monkeypatch):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 9, 17)
    )
    titulos = [
        titulo_mv(
            1,
            11,
            '100',
            date(2026, 9, 1),
            tipo_quitacao='quitado',
            valor_honrado_oracle=Decimal('100'),
        ),
        titulo_mv(
            2,
            21,
            '300',
            date(2026, 9, 1),
            tipo_quitacao='quitado',
            valor_honrado_oracle=Decimal('290'),
            classificacao='ACORDO',
        ),
        titulo_mv(
            2, 22, '50', date(2026, 9, 1), valor_honrado_oracle=Decimal('20')
        ),
    ]
    abertos = [t for t in titulos if t['tipo_quitacao'] != 'quitado']
    oracle = FakeSession([
        *respostas_em_partes(abertos),
        *respostas_em_partes(titulos),
    ])

    padrao = contas_pagar._consultar_oracle(oracle)
    com_pagos = contas_pagar._consultar_oracle(oracle, incluir_pagos=True)

    # A consulta de títulos só traz quitados com incluir_pagos.
    sql_titulos = oracle.executions[0][0]
    assert ":incluir_pagos = 1 AND p.tipo_quitacao = 'quitado'" in sql_titulos
    assert [p['incluir_pagos'] for _, p in oracle.executions[::3]] == [0, 1]
    assert [f['codigo_fornecedor'] for f in padrao] == [2]
    # Fornecedor só com pagos aparece só com incluir_pagos, sem saldo.
    assert sorted(f['codigo_fornecedor'] for f in com_pagos) == [1, 2]
    so_pagos = next(f for f in com_pagos if f['codigo_fornecedor'] == 1)
    assert so_pagos['saldo_a_pagar'] == 0
    assert so_pagos['valor_total'] == 0
    assert so_pagos['valor_total_honrado'] == 0
    # Quitados não somam em valor, honrado, saldo nem nas regras v2.
    for fornecedor in (padrao[0], com_pagos[1]):
        assert fornecedor['codigo_fornecedor'] == 2
        assert fornecedor['valor_total'] == Decimal('50')
        assert fornecedor['valor_total_honrado'] == Decimal('20')
        assert fornecedor['saldo_a_pagar'] == Decimal('30')
        assert fornecedor['valor_acordos_v2'] == 0
        assert fornecedor['valor_vencidos_sem_acordo_v2'] == Decimal('30')


def test_fornecedor_so_com_pagos_aparece_por_ultimo_sem_alterar_resumo(
    monkeypatch,
):
    def fornecedor(codigo, valor):
        return dict(
            codigo_fornecedor=codigo,
            nome_fornecedor=f'Fornecedor {codigo}',
            dias_atraso=10 if valor else 0,
            vencimento_mais_antigo=date(2026, 1, 1) if valor else None,
            titulos=[],
            titulos_vencidos=1 if valor else 0,
            titulos_correntes=0,
            **{
                campo: Decimal(valor)
                for campo in (
                    'valor_total',
                    'valor_total_vencido',
                    'saldo_a_pagar',
                    'valor_a_pagar_ate_hoje',
                    'novos_vencidos_7d',
                )
            },
            valor_total_honrado=Decimal('0'),
            valor_corrente=Decimal('0'),
        )

    def consulta(*args, incluir_pagos=False, **kwargs):
        itens = [fornecedor(1, '10')]
        if incluir_pagos:
            itens.insert(0, fornecedor(239, '0'))
        return itens

    monkeypatch.setattr(contas_pagar, '_consultar_oracle', consulta)
    monkeypatch.setattr(
        contas_pagar, '_consultar_titulos_oracle', Mock(return_value=[])
    )
    monkeypatch.setattr(contas_pagar, '_pagamentos_manuais', lambda s: {})
    # The paid-only supplier is critical: it must still come last.
    monkeypatch.setattr(
        contas_pagar,
        '_tratamentos',
        lambda s: {239: {'critico': True, 'status': 'PENDENTE'}},
    )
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

    padrao = contas_pagar.listar_contas_pagar(**args)
    com_pagos = contas_pagar.listar_contas_pagar(**args, incluir_pagos=True)
    vencidos = contas_pagar.listar_contas_pagar(
        **args, incluir_pagos=True, somente_vencidos=True
    )

    assert [f['codigo_fornecedor'] for f in padrao['fornecedores']] == [1]
    assert [f['codigo_fornecedor'] for f in com_pagos['fornecedores']] == [
        1,
        239,
    ]
    assert [f['codigo_fornecedor'] for f in vencidos['fornecedores']] == [1]
    assert com_pagos['resumo'] == padrao['resumo']


def _titulo_card(codigo, vencimento, saldo='10'):
    return {
        'codigo_parcela': codigo,
        'data_vencimento': vencimento,
        'saldo_a_pagar': Decimal(saldo),
    }


def test_titulos_do_componente_seguem_regras_dos_cards(monkeypatch):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 11, 11)
    )
    titulos = [
        _titulo_card(1, date(2026, 11, 10)),  # ontem
        _titulo_card(2, date(2026, 11, 5)),  # 7 dias
        _titulo_card(3, date(2026, 11, 4)),  # vencido antigo
        _titulo_card(4, date(2026, 11, 11)),  # hoje
        _titulo_card(5, date(2026, 12, 1)),  # futuro
        _titulo_card(6, date(2026, 11, 10), saldo='0'),  # ontem, pago
    ]

    def codigos(componente=None, ontem=False):
        return [
            t['codigo_parcela']
            for t in contas_pagar._titulos_do_componente(
                titulos, componente, ontem
            )
        ]

    assert codigos() == [1, 2, 3, 4, 5, 6]
    assert codigos('a_pagar') == [1, 2, 3, 4]
    assert codigos('a_vencer') == [4, 5]
    assert codigos('vencida') == [1, 2, 3]
    assert codigos('saldo_negociar') == [1, 2, 3]
    assert codigos('novos_7d') == [1, 2]
    assert codigos('pagar_agora') == [1, 2, 3, 4, 5]
    assert codigos(ontem=True) == [1]
    assert codigos('a_vencer', ontem=True) == []


def test_agrupar_soma_vencidos_dia_anterior(monkeypatch):
    monkeypatch.setattr(
        contas_pagar, '_hoje_hospital', lambda: date(2026, 11, 11)
    )
    base = {
        'codigo_fornecedor': 7,
        'nome_fornecedor': 'F',
        'valor_total': Decimal('10'),
        'valor_honrado_oracle': Decimal('0'),
        'tipo_quitacao': 'previsto',
    }
    titulos = [
        {**base, 'codigo_parcela': 1, 'data_vencimento': date(2026, 11, 10)},
        {**base, 'codigo_parcela': 2, 'data_vencimento': date(2026, 11, 9)},
        {
            **base,
            'codigo_parcela': 3,
            'data_vencimento': date(2026, 11, 10),
            'tipo_quitacao': 'quitado',
        },
    ]
    (fornecedor,) = contas_pagar._agrupar_fornecedores(titulos, {})
    assert fornecedor['vencidos_dia_anterior'] == Decimal('10')
    assert fornecedor['novos_vencidos_7d'] == Decimal('20')


def test_listagem_filtra_fornecedores_pelo_card_sem_alterar_resumo(
    monkeypatch,
):
    def fornecedor(codigo, vencido, corrente, ontem, novos):
        return dict(
            codigo_fornecedor=codigo,
            nome_fornecedor=f'Fornecedor {codigo}',
            dias_atraso=5 if vencido else 0,
            vencimento_mais_antigo=date(2026, 11, 1) if vencido else None,
            titulos=[],
            titulos_vencidos=1 if vencido else 0,
            titulos_correntes=1 if corrente else 0,
            valor_total=Decimal(vencido + corrente),
            valor_total_vencido=Decimal(vencido),
            valor_total_honrado=Decimal('0'),
            saldo_a_pagar=Decimal(vencido + corrente),
            valor_a_pagar_ate_hoje=Decimal(vencido),
            valor_corrente=Decimal(corrente),
            novos_vencidos_7d=Decimal(novos),
            vencidos_dia_anterior=Decimal(ontem),
        )

    consulta = Mock(
        side_effect=lambda *a, **k: [
            fornecedor(1, 30, 0, 10, 10),  # venceu ontem
            fornecedor(2, 50, 0, 0, 0),  # vencido antigo
            fornecedor(3, 0, 20, 0, 0),  # só a vencer
        ]
    )
    monkeypatch.setattr(contas_pagar, '_consultar_oracle', consulta)
    monkeypatch.setattr(
        contas_pagar, '_consultar_titulos_oracle', Mock(return_value=[])
    )
    monkeypatch.setattr(contas_pagar, '_pagamentos_manuais', lambda s: {})
    monkeypatch.setattr(
        contas_pagar,
        '_tratamentos',
        lambda s: {2: {'pagamento_imediato': Decimal('50')}},
    )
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
    assert codigos() == [1, 2, 3]
    assert codigos(componente='a_pagar') == [1, 2]
    assert codigos(componente='a_vencer') == [3]
    assert codigos(componente='vencida') == [1, 2]
    assert codigos(componente='novos_7d') == [1]
    assert codigos(componente='pagar_agora') == [2]
    assert codigos(componente='saldo_negociar') == [1]
    assert codigos(vencidos_dia_anterior=True) == [1]
    assert codigos(componente='a_vencer', vencidos_dia_anterior=True) == []
    filtrado = contas_pagar.listar_contas_pagar(
        **args, componente='vencida', vencidos_dia_anterior=True
    )
    assert filtrado['resumo'] == padrao['resumo']
    assert padrao['resumo']['vencidos_dia_anterior'] == '10.00'


def test_consultas_so_excluem_provisoes_de_oc_quando_pedido():
    oracle = FakeSession([])
    contas_pagar._consultar_oracle(oracle)
    contas_pagar._consultar_oracle(oracle, excluir_provisoes_oc=True)
    contas_pagar._consultar_titulos_oracle(oracle, [1])
    contas_pagar._consultar_titulos_oracle(
        oracle, [1], excluir_provisoes_oc=True
    )

    # Fornecedores: títulos, pagamentos e acordos; o filtro vai nos títulos.
    oracle.executions = [
        *oracle.executions[0:6:3],
        *oracle.executions[6:],
    ]
    for sql, _ in oracle.executions:
        assert 'MAX(v.descricao_do_processo_prov) AS processo_provisao' in sql
        assert contas_pagar.FILTRO_PROVISAO_OC_SQL in sql
    assert [p['excluir_provisoes_oc'] for _, p in oracle.executions] == [
        0,
        1,
        0,
        1,
    ]
    # Only purchase-order provisions; document provisions stay listed.
    assert {p['processo_provisao_oc'] for _, p in oracle.executions} == {
        'Contas a Pagar de Previsão de Materiais'
    }


def test_listagem_repassa_exclusao_de_provisoes_oc_a_todas_consultas(
    monkeypatch,
):
    fornecedor = dict(
        codigo_fornecedor=1,
        nome_fornecedor='Fornecedor',
        dias_atraso=5,
        vencimento_mais_antigo=date(2026, 1, 1),
        titulos=[],
        titulos_vencidos=1,
        titulos_correntes=0,
        **{
            campo: Decimal('10')
            for campo in (
                'valor_total',
                'valor_total_vencido',
                'valor_total_honrado',
                'saldo_a_pagar',
                'valor_a_pagar_ate_hoje',
                'valor_corrente',
                'novos_vencidos_7d',
            )
        },
    )
    consulta = Mock(side_effect=lambda *a, **k: [deepcopy(fornecedor)])
    detalhes = Mock(return_value=[])
    monkeypatch.setattr(contas_pagar, '_consultar_oracle', consulta)
    monkeypatch.setattr(contas_pagar, '_consultar_titulos_oracle', detalhes)
    monkeypatch.setattr(
        contas_pagar,
        '_pagamentos_manuais',
        lambda s: {99: [{'codigo_fornecedor': 1}]},
    )
    monkeypatch.setattr(contas_pagar, '_opcoes_classificacao', lambda s: [])
    monkeypatch.setattr(contas_pagar, '_opcoes_empresa', lambda s: [])
    monkeypatch.setattr(contas_pagar, '_tratamentos', lambda s: {})
    monkeypatch.setattr(contas_pagar, '_registrar_snapshot', Mock())
    monkeypatch.setattr(contas_pagar, '_historico', lambda s: [])
    monkeypatch.setattr(
        contas_pagar, '_valor_vencido_inicio_acompanhamento', lambda s: None
    )

    contas_pagar.listar_contas_pagar(
        _=None,
        session=None,
        oracle=None,
        q=None,
        criticidade='todos',
        status=None,
        page=1,
        page_size=20,
        exportar=True,
        incluir_opcoes=True,
        data_inicio=date(2026, 1, 1),
        faixa_atraso='5',
        excluir_provisoes_oc=True,
    )

    # Main query, picker options, manual payments, age band and titles.
    assert consulta.call_count == 2
    assert detalhes.call_count == 2
    for chamada in consulta.call_args_list + detalhes.call_args_list:
        assert chamada.kwargs['excluir_provisoes_oc'] is True


def test_filtrar_ou_limpar_com_o_mesmo_periodo_nao_consulta_a_view_de_novo():
    titulos = [titulo_mv(10, 1, '100', date(2099, 1, 10))]
    oracle = FakeSession([
        *respostas_em_partes(titulos),
        *respostas_em_partes(titulos),
    ])

    primeira = contas_pagar._consultar_oracle(oracle)
    primeira[0]['titulos'].append('alterado pela rota')
    segunda = contas_pagar._consultar_oracle(oracle)
    contas_pagar._consultar_oracle(oracle, incluir_pagos=True)

    # A 2ª chamada igual veio do cache; com incluir_pagos consulta de novo
    # (títulos, pagamentos e acordos).
    assert len(oracle.executions) == 6
    assert [p['incluir_pagos'] for _, p in oracle.executions[::3]] == [0, 1]
    assert segunda[0]['titulos'] == []
    assert segunda[0]['codigo_fornecedor'] == 10
    assert segunda[0]['valor_corrente'] == Decimal('100')


class FalhaMV(contas_pagar.SQLAlchemyError):
    pass


class SessaoQueFalha:
    def execute(self, *_args, **_kwargs):
        raise FalhaMV('DPY-4024: call timeout of 20000 ms exceeded')


def test_operacao_usa_a_ultima_leitura_boa_quando_o_mv_falha(monkeypatch):
    cache = contas_pagar.cache_contas_pagar
    agora = [1_798_027_200.0]  # 23/12/2026 09:00 em Brasília
    monkeypatch.setattr(cache, '_agora', lambda: agora[0])
    monkeypatch.setattr(cache, 'ttl_segundos', 120)
    titulos = [titulo_mv(10, 1, '100', date(2099, 1, 10))]
    boa = contas_pagar._consultar_oracle(
        FakeSession(respostas_em_partes(titulos)), usar_reserva=True
    )
    assert contas_pagar._horario_da_reserva() is None

    cache._itens.clear()  # cache curto vencido
    agora[0] += 3 * 3600
    contas_pagar.reserva_usada.set(None)
    reserva = contas_pagar._consultar_oracle(
        SessaoQueFalha(), usar_reserva=True
    )
    assert reserva == boa
    assert contas_pagar._horario_da_reserva() == '2026-12-23T09:00:00-03:00'

    # Fora da Operação (sem reserva) a falha continua sendo 503.
    cache._itens.clear()
    with pytest.raises(HTTPException) as erro:
        contas_pagar._consultar_oracle(SessaoQueFalha())
    assert erro.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE

    # Reserva com mais de um dia não vale.
    agora[0] += 25 * 3600
    with pytest.raises(HTTPException):
        contas_pagar._consultar_oracle(SessaoQueFalha(), usar_reserva=True)


def test_listagem_da_reserva_avisa_o_horario_e_nao_grava_snapshot(
    monkeypatch,
):
    contas_pagar.reserva_usada.set(None)
    lida_em = 1_798_027_200.0

    def consulta(*_args, **_kwargs):
        contas_pagar.reserva_usada.set(lida_em)
        return []

    snapshot = Mock()
    monkeypatch.setattr(contas_pagar, '_consultar_oracle', consulta)
    monkeypatch.setattr(contas_pagar, '_registrar_snapshot', snapshot)
    monkeypatch.setattr(contas_pagar, '_pagamentos_manuais', lambda s: {})
    monkeypatch.setattr(contas_pagar, '_tratamentos', lambda s: {})
    monkeypatch.setattr(contas_pagar, '_historico', lambda s: [])
    monkeypatch.setattr(
        contas_pagar, '_valor_vencido_inicio_acompanhamento', lambda s: None
    )
    resultado = contas_pagar.listar_contas_pagar(
        _=None,
        session=None,
        oracle=None,
        q=None,
        criticidade='todos',
        status=None,
        page=1,
        page_size=20,
    )
    assert resultado['dados_mv_em'] == '2026-12-23T09:00:00-03:00'
    snapshot.assert_not_called()


def test_lista_de_pagamentos_cabe_no_limite_do_listagg():
    # data(10) + valor(15) + código(5) + nome(60) + separadores(4)
    assert contas_pagar.LIMITE_PAGAMENTOS_MV * (10 + 15 + 5 + 60 + 4) <= 4000
