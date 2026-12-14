# ruff: noqa: PLR2004, E501, PT018
import re
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import contas_pagar_baixas as rota
from app_prontocardio.routers import contas_pagar_financeiro as conferencia
from app_prontocardio.services.contas_pagar_baixa import (
    BaixaFalhou,
    assinatura,
    complemento,
    executar_baixa,
    simular_baixa,
)

HOJE = date(2026, 12, 9)
PARCELA = {
    'cd_itcon_pag': 500001, 'cd_con_pag': 400001, 'nr_parcela': 1, 'dt_vencimento': datetime(2026, 12, 8),
    'vl_duplicata': Decimal('1500.00'), 'vl_soma_pago': Decimal('0'), 'tp_quitacao': 'C', 'cd_status': None,
    'cd_itcon_pag_estorno': None, 'cd_fornecedor': 9001, 'nm_fornecedor': 'CLINICA EXEMPLO LTDA',
    'nr_documento': '123', 'ds_con_pag': 'NFS-E 123 CLINICA EXEMPLO LTDA SERVICOS DE IMAGEM NOVEMBRO',
    'cd_tip_doc': 10, 'ds_tip_doc': 'NOTA FISCAL', 'nr_ncf': None, 'cd_multi_empresa': 2,
}


def _respostas(**trocas):
    base = {
        'baixa_parcela': [PARCELA],
        'baixa_travar': [{'cd_itcon_pag': 500001}],
        'baixa_pagamentos': [{'qt': 0}],
        'baixa_lotes': [],
        'baixa_conta': [{'cd_con_cor': 20, 'ds_con_cor': '05 BB', 'cd_multi_empresa': 2, 'sn_ativo': 'S'}],
        'baixa_processo:1.2.2.1.5': [{'cd_processo': 1489, 'ds_complemento': 'PAGAMENTO DÉBITO C/C [NR#C/CORRENTE] [NM#BANCO] [NOME#FORN]  [DT#PAGAMENTO]'}],
        'baixa_processo:1.6.1.1.3.4': [{'cd_processo': 2016, 'ds_complemento': '[DS#MOVIMENTACAO#PADRAO]'}],
        'baixa_lancamento': [{'cd_lan_concor': 14, 'ds_lan_concor': 'PAGTO DEBITO C/C'}],
        'baixa_moeda': [{'cd_moeda': 'R$'}],
        'baixa_notas_credito': [{'qt': 0}],
        'baixa_prestacao': [{'qt': 0}],
        'baixa_quitacao': [{'tp_quitacao': 'Q', 'vl_soma_pago': Decimal('1500.00'), 'vl_duplicata': Decimal('1500.00')}],
        'baixa_movimento': [{'qt': 1}],
    }
    base.update(trocas)
    return base


class FakeCursor:
    """Responde SELECTs pela etiqueta /* rc:... */ e as sequences em ordem."""

    def __init__(self, respostas):
        self.respostas = respostas
        self.executados = []
        self.description, self._linhas = [], []
        self.sequencias = iter([97001, 178001])

    def execute(self, sql, binds=None):
        self.executados.append((sql, binds))
        etiqueta = re.search(r'/\* rc:(\w+) \*/', sql)
        if etiqueta:
            chave = etiqueta.group(1)
            if chave == 'baixa_processo':
                chave = f'baixa_processo:{binds["estrutural"]}'
            linhas = self.respostas.get(chave, [])
            colunas = list(linhas[0]) if linhas else ['x']
            self.description = [(c.upper(),) for c in colunas]
            self._linhas = [tuple(linha[c] for c in colunas) for linha in linhas]
        elif 'nextval' in sql:
            self._linhas = [(next(self.sequencias),)]

    def fetchall(self):
        return self._linhas

    def inserts(self):
        return [(re.match(r'insert into dbamv\.(\w+)', sql).group(1), binds)
                for sql, binds in self.executados if sql.startswith('insert')]


def _simular(cursor=None, **kwargs):
    cursor = cursor or FakeCursor(_respostas())
    parametros = {'cd_itcon_pag': 500001, 'cd_con_pag_esperado': 400001, 'cd_con_cor': 20,
                  'dt_pagamento': date(2026, 12, 8), 'vl_acrescimo': Decimal('0'), 'vl_desconto': Decimal('0'), 'hoje': HOJE}
    parametros.update(kwargs)
    return simular_baixa(cursor, **parametros), cursor


# ------------------------------------------------------------- simulação


def test_simulacao_replica_a_o_pag_sem_gravar():
    resultado, cursor = _simular()
    assert resultado['apta'] is True, resultado['pendencias']
    pagamento = resultado['gravacoes']['PAGCON_PAG']
    assert pagamento['ds_pagcon_pag'] == 'PAGAMENTO DÉBITO C/C 20 05 BB CLINICA EXEMPLO LTDA  08/12/2026'
    assert pagamento['tp_pagamento'] == '5' and pagamento['cd_processo'] == 1489
    assert pagamento['vl_pago'] == pagamento['vl_moeda'] == Decimal('1500.00')
    assert pagamento['dt_pagamento'] == pagamento['dt_baixa'] == date(2026, 12, 8)
    assert pagamento['vl_acrescimo'] is None and pagamento['vl_moeda_desc'] is None
    assert (pagamento['vl_cambio'], pagamento['sn_cambio_sugerido'], pagamento['sn_contabiliza_origem']) == (1, 'N', 'N')
    movimento = resultado['gravacoes']['MOV_CONCOR']
    assert movimento['ds_movimentacao'] == 'PAGTO DEBITO EM C/C - NFS-E 123 CLINICA EXEMPLO LT'
    assert len(movimento['ds_movimentacao_padrao']) == 50
    assert movimento['ds_movimentacao_processo'] == movimento['ds_movimentacao_padrao']
    assert movimento['nr_documento_identificacao'] == 'DEB C/C- 500001'
    assert (movimento['cd_lan_concor'], movimento['cd_processo'], movimento['sn_conciliado']) == (14, 2016, 'S')
    assert cursor.executados[1][1] == {'empresa': 2}  # ATRIBUI_EMPRESA na sessão do operador
    assert not any(sql.startswith(('insert', 'update', 'delete')) or 'for update' in sql for sql, _ in cursor.executados)


def test_acrescimo_e_desconto_entram_no_valor_pago():
    resultado, _ = _simular(vl_acrescimo=Decimal('12.30'), vl_desconto=Decimal('2.30'))
    pagamento = resultado['gravacoes']['PAGCON_PAG']
    assert pagamento['vl_pago'] == Decimal('1510.00')
    assert pagamento['vl_moeda_acres'] == pagamento['vl_acrescimo'] == Decimal('12.30')
    assert pagamento['vl_moeda_desc'] == pagamento['vl_desconto'] == Decimal('2.30')
    assert resultado['gravacoes']['MOV_CONCOR']['vl_movimentacao'] == Decimal('1510.00')


def test_assinatura_muda_com_o_que_sera_gravado():
    a, _ = _simular()
    b, _ = _simular(vl_acrescimo=Decimal('1'))
    c, _ = _simular()
    assert a['assinatura'] == c['assinatura'] != b['assinatura']
    assert assinatura(a['gravacoes']) == a['assinatura']


@pytest.mark.parametrize(('trocas', 'kwargs', 'trecho'), [
    ({'baixa_parcela': [{**PARCELA, 'tp_quitacao': 'Q'}]}, {}, 'já está quitada'),
    ({'baixa_parcela': [{**PARCELA, 'cd_itcon_pag_estorno': 1}]}, {}, 'estornada'),
    ({'baixa_parcela': [{**PARCELA, 'vl_soma_pago': Decimal('100')}]}, {}, 'pagamento parcial'),
    ({'baixa_pagamentos': [{'qt': 1}]}, {}, 'pagamento parcial'),
    ({'baixa_lotes': [{'motivo': 'lote de pagamento 77'}]}, {}, 'lote de pagamento 77'),
    ({'baixa_lotes': [{'motivo': 'remessa bancária 8'}]}, {}, 'remessa bancária 8'),
    ({'baixa_conta': [{'cd_con_cor': 1, 'ds_con_cor': '08-BB', 'cd_multi_empresa': 1, 'sn_ativo': 'S'}]}, {'cd_con_cor': 1}, 'outra empresa'),
    ({'baixa_conta': [{'cd_con_cor': 20, 'ds_con_cor': '05 BB', 'cd_multi_empresa': 2, 'sn_ativo': 'N'}]}, {}, 'inativa'),
    ({'baixa_conta': []}, {}, 'Conta corrente não encontrada'),
    ({'baixa_moeda': [{'cd_moeda': 'US$'}]}, {}, 'moeda'),
    ({'baixa_lancamento': []}, {}, 'CONFIG_FINANC'),
    ({}, {'dt_pagamento': date(2026, 12, 10)}, 'futura'),
    ({}, {'vl_desconto': Decimal('1500')}, 'desconto não pode'),
    ({}, {'cd_con_pag_esperado': 1}, 'não pertence ao título'),
    ({'baixa_parcela': []}, {}, 'não existe mais'),
])
def test_pendencias_impedem_a_baixa(trocas, kwargs, trecho):
    resultado, _ = _simular(FakeCursor(_respostas(**trocas)), **kwargs)
    assert resultado['apta'] is False and resultado['gravacoes'] is None
    assert any(trecho in p for p in resultado['pendencias']), resultado['pendencias']


def test_avisos_nao_impedem():
    resultado, _ = _simular(FakeCursor(_respostas(baixa_notas_credito=[{'qt': 2}], baixa_prestacao=[{'qt': 1}])),
                            dt_pagamento=date(2026, 12, 9))
    assert resultado['apta'] is True
    assert any('notas de crédito' in a for a in resultado['avisos'])
    assert any('prestação de contas' in a for a in resultado['avisos'])
    assert any('depois do vencimento' in a for a in resultado['avisos'])


def test_complemento_troca_as_variaveis_da_o_pag():
    assert complemento('REF. PGTO [NR#C/CORRENTE] [NOME#FORN] [NR#TIPO#DOC]',
                       {'NR#C/CORRENTE': 1, 'NOME#FORN': 'CLINICA EXEMPLO LTDA', 'NR#TIPO#DOC': 10}) == 'REF. PGTO 1 CLINICA EXEMPLO LTDA 10'
    assert complemento(None, {'X': 1}) == ''


# ------------------------------------------------------------- gravação


def test_grava_pagamento_e_movimento_na_ordem_da_o_pag():
    simulacao, _ = _simular()
    cursor = FakeCursor(_respostas())
    ids = executar_baixa(cursor, simulacao)
    assert ids == {'cd_pagcon_pag': 97001, 'cd_mov_concor': 178001}
    (tabela_1, pagamento), (tabela_2, movimento) = cursor.inserts()
    assert (tabela_1, tabela_2) == ('pagcon_pag', 'mov_concor')
    assert pagamento['cd_pagcon_pag'] == 97001 and 'vl_acrescimo' not in pagamento  # nulos ficam de fora
    assert movimento['cd_pagcon_pag'] == 97001 and movimento['cd_mov_concor'] == 178001
    ordem = [sql for sql, _ in cursor.executados]
    assert ordem.index(next(s for s in ordem if 'seq_mov_concor' in s)) > ordem.index(next(s for s in ordem if s.startswith('insert into dbamv.pagcon_pag')))


@pytest.mark.parametrize(('trocas', 'trecho'), [
    ({'baixa_quitacao': [{'tp_quitacao': 'P', 'vl_soma_pago': Decimal('1500'), 'vl_duplicata': Decimal('1500')}]}, 'não ficou quitada'),
    ({'baixa_quitacao': [{'tp_quitacao': 'Q', 'vl_soma_pago': Decimal('1400'), 'vl_duplicata': Decimal('1500')}]}, r'registrou R\$ 1400'),
    ({'baixa_movimento': [{'qt': 0}]}, 'débito na conta corrente'),
])
def test_conferencia_depois_de_gravar(trocas, trecho):
    simulacao, _ = _simular()
    with pytest.raises(BaixaFalhou, match=trecho):
        executar_baixa(FakeCursor(_respostas(**trocas)), simulacao)


def test_nao_grava_simulacao_com_pendencia():
    simulacao, _ = _simular(dt_pagamento=date(2027, 1, 1))
    with pytest.raises(BaixaFalhou):
        executar_baixa(FakeCursor(_respostas()), simulacao)


def test_gravacao_trava_a_parcela():
    resultado, cursor = _simular(travar=True)
    assert resultado['apta'] is True
    assert any('for update nowait' in sql for sql, _ in cursor.executados)


# ------------------------------------------------------------- rotas


def _usuario():
    return SimpleNamespace(id=7, perfil='ti', telas_permitidas=[])


NOTA = {'importacao_id': 3, 'prestador_cnpj': '11222333000181', 'numero_nfse': '123', 'cd_con_pag': 400001, 'cd_multi_empresa': 2}
CONFIG = SimpleNamespace(CP_BAIXA_MV_HABILITADA=True)


def test_bloqueio_da_parcela():
    base = {'cd_lote_pgto': None, 'cd_lote_remessa': None, 'vl_soma_pago': 0, 'cd_status': None}
    assert rota.bloqueio_da_parcela(base) is None
    assert 'lote de pagamento 5' in rota.bloqueio_da_parcela({**base, 'cd_lote_pgto': 5})
    assert 'remessa' in rota.bloqueio_da_parcela({**base, 'cd_lote_remessa': 9})
    assert 'parcial' in rota.bloqueio_da_parcela({**base, 'vl_soma_pago': Decimal('1')})


def test_situacao_dos_titulos_conta_quitadas(monkeypatch):
    monkeypatch.setattr(rota, 'parcelas_dos_titulos', lambda o, t: [
        {'cd_con_pag': 1, 'tp_quitacao': 'Q', 'cd_itcon_pag_estorno': None, 'ultimo_pagamento': datetime(2026, 12, 1)},
        {'cd_con_pag': 1, 'tp_quitacao': 'Q', 'cd_itcon_pag_estorno': None, 'ultimo_pagamento': datetime(2026, 12, 5)},
        {'cd_con_pag': 2, 'tp_quitacao': 'C', 'cd_itcon_pag_estorno': None, 'ultimo_pagamento': None},
        {'cd_con_pag': 2, 'tp_quitacao': 'C', 'cd_itcon_pag_estorno': 9, 'ultimo_pagamento': None},
    ])
    assert rota.situacao_dos_titulos(None, [1, 2]) == {
        1: {'parcelas': 2, 'quitadas': 2, 'ultimo_pagamento': date(2026, 12, 5)},
        2: {'parcelas': 1, 'quitadas': 0, 'ultimo_pagamento': None},
    }
    assert rota.situacao_dos_titulos(None, []) == {}


class OracleFake:
    """Responde read_payables_rows pelo tipo de consulta e guarda o SQL e os binds."""

    def __init__(self, resumo, ids, linhas):
        self.resumo, self.ids, self.linhas, self.consultas = resumo, ids, linhas, []

    def __call__(self, oracle, sql, binds):
        texto = str(sql)
        self.consultas.append((texto, binds))
        if 'COUNT(*)' in texto:
            return [self.resumo]
        if texto.startswith('SELECT i.cd_itcon_pag AS cd_itcon_pag FROM') or texto.lstrip().startswith('SELECT i.cd_itcon_pag AS cd_itcon_pag\nFROM'):
            return [{'cd_itcon_pag': i} for i in self.ids]
        return self.linhas


def test_pendentes_lista_todo_o_mv_paginado_no_oracle(monkeypatch):
    monkeypatch.setattr(rota, 'titulos_importados', lambda s: {400001: NOTA})
    monkeypatch.setattr(rota.boletos_rota, '_agora_local', lambda: datetime(2026, 12, 9, 10))
    linha = {**PARCELA, 'cd_lote_pgto': None, 'cd_lote_remessa': None, 'ultimo_pagamento': None, 'cnpj_fornecedor': '11222333000181'}
    linhas = [linha, {**linha, 'cd_itcon_pag': 600001, 'cd_con_pag': 700001, 'nr_parcela': 2, 'dt_vencimento': datetime(2027, 1, 8),
                      'cd_lote_pgto': 31, 'nm_fornecedor': 'LABORATORIO EXEMPLO SA'}]
    fake = OracleFake({'quantidade': 40, 'valor': Decimal('60000'), 'vencidas': 3, 'valor_vencido': Decimal('4500'), 'bloqueadas': 5},
                      [500001, 600001], linhas)
    monkeypatch.setattr(rota, 'read_payables_rows', fake)
    resposta = rota.listar_pendentes(_usuario(), None, None, pagina=2, por_pagina=20)
    assert [i['cd_itcon_pag'] for i in resposta['itens']] == [500001, 600001]
    rc, mv = resposta['itens']
    assert rc['origem'] == 'receita_certa' and rc['numero_nfse'] == '123' and rc['dias_para_vencer'] == -1
    assert mv['origem'] == 'mv' and mv['numero_nfse'] is None and 'lote de pagamento 31' in mv['bloqueio'] and not mv['pode_baixar']
    assert resposta['resumo'] == {'quantidade': 40, 'valor': Decimal('60000.00'), 'vencidas': 3,
                                  'valor_vencido': Decimal('4500.00'), 'bloqueadas': 5}
    sql_pagina, binds_pagina = fake.consultas[1]
    assert 'OFFSET :inicio ROWS FETCH NEXT :limite ROWS ONLY' in sql_pagina and binds_pagina['inicio'] == 20
    assert 'i.cd_itcon_pag IN (500001, 600001)' in fake.consultas[2][0]

    fake.consultas.clear()
    rota.listar_pendentes(_usuario(), None, None, cd_multi_empresa=2, vencimento_ate=date(2026, 12, 31),
                          fornecedor='clinica 50%', documento='123', origem='mv')
    sql, binds = fake.consultas[0]
    assert binds['empresa'] == 2 and binds['vencimento_ate'] == date(2027, 1, 1)
    assert binds['fornecedor'] == '%CLINICA 50%' and 'fornecedor_cnpj' not in binds  # curinga digitado é removido
    assert binds['documento'] == '%123%' and binds['documento_titulo'] == 123
    assert 'c.cd_con_pag IN (400001)' in sql  # NFS-e 123 do Receita Certa também é encontrada
    assert '(c.cd_con_pag NOT IN (400001))' in sql  # origem: só lançados direto no MV

    fake.consultas.clear()
    assert rota.listar_pendentes(_usuario(), None, None, fornecedor='11.222.333')['itens']  # CNPJ
    assert fake.consultas[0][1]['fornecedor_cnpj'] == '%11222333%'


def test_pendentes_origem_receita_certa_sem_importacoes(monkeypatch):
    monkeypatch.setattr(rota, 'titulos_importados', lambda s: {})
    monkeypatch.setattr(rota.boletos_rota, '_agora_local', lambda: datetime(2026, 12, 9, 10))
    monkeypatch.setattr(rota, 'read_payables_rows', lambda *a: pytest.fail('não deveria consultar o MV'))
    assert rota.listar_pendentes(_usuario(), None, None, origem='receita_certa')['resumo']['quantidade'] == 0


def test_lista_de_inteiros_em_blocos():
    assert rota._lista_inteiros('x', [3, 1, 2]) == '(x IN (1, 2, 3))'
    grande = rota._lista_inteiros('x', range(1000), negar=True)
    assert grande.count('NOT IN') == 2 and ' AND ' in grande


def test_setor_nao_acessa(monkeypatch):
    monkeypatch.setattr(rota, '_gestor', lambda u: False)
    with pytest.raises(HTTPException) as erro:
        rota.listar_pendentes(_usuario(), None, None)
    assert erro.value.status_code == 403


class Sessao:
    def __init__(self):
        self.executados, self.commits = [], 0

    def execute(self, sql, params=None):
        self.executados.append((str(sql), params))
        return SimpleNamespace(scalar_one=lambda: 55, mappings=lambda: SimpleNamespace(first=lambda: None, all=list), all=list)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


@pytest.fixture
def mv(monkeypatch):
    estado = {'eventos': [], 'respostas': {}}

    class Conexao:
        def cursor(self):
            return FakeCursor(_respostas(**estado['respostas']))

        def commit(self):
            estado['eventos'].append('commit')

        def rollback(self):
            estado['eventos'].append('rollback')

    @contextmanager
    def sessao(vinculo, usuario, config):
        estado['eventos'].append(vinculo['cd_usuario_mv'])
        yield Conexao()

    monkeypatch.setattr(rota, '_gestor', lambda u: True)
    monkeypatch.setattr(rota, '_parcela', lambda s, o, p: (dict(PARCELA), NOTA))
    monkeypatch.setattr(rota, '_vinculo', lambda s, u: {'cd_usuario_mv': 'RH000001', 'pode_gravar_no_mv': True})
    monkeypatch.setattr(rota.boletos_rota, '_sessao', sessao)
    monkeypatch.setattr(rota.boletos_rota, '_agora_local', lambda: datetime(2026, 12, 9, 10))
    return estado


def _dados(**trocas):
    base = {'cd_itcon_pag': 500001, 'cd_con_cor': 20, 'dt_pagamento': date(2026, 12, 8)}
    base.update(trocas)
    return base


def test_simulacao_pela_rota_nunca_grava(mv):
    resposta = rota.simular(rota.BaixaInput(**_dados()), _usuario(), Sessao(), None, CONFIG)
    assert resposta['apta'] is True and resposta['usuario_mv'] == 'RH000001'
    assert mv['eventos'] == ['RH000001', 'rollback']


def test_registra_baixa_com_a_assinatura_conferida(mv):
    previa = rota.simular(rota.BaixaInput(**_dados()), _usuario(), Sessao(), None, CONFIG)
    sessao = Sessao()
    resposta = rota.registrar(rota.RegistrarBaixaInput(**_dados(), assinatura=previa['assinatura']),
                              _usuario(), sessao, None, CONFIG)
    assert resposta['registrada'] is True and resposta['cd_pagcon_pag'] == 97001
    assert mv['eventos'][-2:] == ['RH000001', 'commit']
    final = sessao.executados[-1][1]
    assert final['status'] == 'registrada' and final['cd_mov_concor'] == 178001 and final['vl_pago'] == Decimal('1500.00')


def test_assinatura_diferente_nao_grava(mv):
    sessao = Sessao()
    with pytest.raises(HTTPException) as erro:
        rota.registrar(rota.RegistrarBaixaInput(**_dados(), assinatura='x' * 20), _usuario(), sessao, None, CONFIG)
    assert erro.value.status_code == 409 and 'Simule de novo' in erro.value.detail
    assert mv['eventos'] == ['RH000001', 'rollback']
    assert 'DELETE FROM api_prontocardio.contas_pagar_baixas' in sessao.executados[-1][0]


def test_recusa_do_oracle_registra_erro(mv):
    mv['respostas'] = {'baixa_quitacao': [{'tp_quitacao': 'P', 'vl_soma_pago': 0, 'vl_duplicata': 1}]}
    previa = rota.simular(rota.BaixaInput(**_dados()), _usuario(), Sessao(), None, CONFIG)
    sessao = Sessao()
    with pytest.raises(HTTPException) as erro:
        rota.registrar(rota.RegistrarBaixaInput(**_dados(), assinatura=previa['assinatura']), _usuario(), sessao, None, CONFIG)
    assert erro.value.status_code == 422 and 'nada foi gravado' in erro.value.detail
    assert mv['eventos'][-1] == 'rollback'
    assert sessao.executados[-1][1]['status'] == 'erro'


def test_gravacao_desligada(mv):
    with pytest.raises(HTTPException) as erro:
        rota.registrar(rota.RegistrarBaixaInput(**_dados(), assinatura='x' * 20), _usuario(), Sessao(), None,
                       SimpleNamespace(CP_BAIXA_MV_HABILITADA=False))
    assert erro.value.status_code == 503
    assert mv['eventos'] == []


def test_sem_login_mv(mv, monkeypatch):
    monkeypatch.setattr(rota, '_vinculo', lambda s, u: {'cd_usuario_mv': None, 'pode_gravar_no_mv': False})
    with pytest.raises(HTTPException) as erro:
        rota.simular(rota.BaixaInput(**_dados()), _usuario(), Sessao(), None, CONFIG)
    assert erro.value.status_code == 412


def test_linha_do_extrato_precisa_ser_o_proprio_debito(monkeypatch):
    linha = {'id': 8, 'data': date(2026, 12, 7), 'valor': Decimal('-1499.00'), 'repetida': False, 'cd_con_cor': 1}

    class S:
        def execute(self, sql, params=None):
            texto = str(sql)
            if 'to_regclass' in texto:
                return SimpleNamespace(scalar_one=lambda: True)
            if 'extrato_linha_id FROM' in texto:
                return SimpleNamespace(all=lambda: [(8,)])
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: linha))

    problemas = rota._conferir_linha_extrato(S(), rota.BaixaInput(**_dados(extrato_linha_id=8)), Decimal('1500.00'))
    texto = ' '.join(problemas)
    assert 'outra conta' in texto and '07/12/2026' in texto and 'R$ 1499.00' in texto and 'já foi usada' in texto
    assert rota._conferir_linha_extrato(S(), rota.BaixaInput(**_dados()), Decimal('1')) == []


def test_pesquisa_todas_as_baixas_do_mv(monkeypatch):
    monkeypatch.setattr(rota, 'titulos_importados', lambda s: {400001: NOTA})
    monkeypatch.setattr(rota.boletos_rota, '_agora_local', lambda: datetime(2026, 12, 9, 10))
    pagamento = {'cd_pagcon_pag': 97001, 'cd_itcon_pag': 500001, 'cd_con_pag': 400001, 'nr_parcela': 1, 'cd_con_cor': 20,
                 'ds_con_cor': '05 BB', 'ds_pagcon_pag': 'X', 'cd_fornecedor': 9001, 'nm_fornecedor': 'CLINICA EXEMPLO LTDA',
                 'nr_documento': '123', 'cd_multi_empresa': 2, 'cd_mov_concor': 178001, 'dt_pagamento': datetime(2026, 12, 8),
                 'dt_vencimento': datetime(2026, 12, 8), 'vl_pago': Decimal('1500'), 'vl_acrescimo': 0, 'vl_desconto': 0,
                 'tp_pagamento': '5', 'forma': 'Débito C/C'}
    outra = {**pagamento, 'cd_pagcon_pag': 97002, 'cd_con_pag': 700001, 'tp_pagamento': 'Q', 'forma': 'Desconto Total no Valor Devido  '}
    fake = OracleFake({'quantidade': 3826, 'valor': Decimal('900000'), 'receita_certa': 1}, [], [pagamento, outra])
    monkeypatch.setattr(rota, 'read_payables_rows', fake)

    class S:
        def execute(self, sql, params=None):
            if 'to_regclass' in str(sql):
                return SimpleNamespace(scalar_one=lambda: True)
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [
                {'cd_pagcon_pag': 97001, 'cd_usuario_mv': 'RH000001', 'registrada_por_nome': 'Financeiro Teste', 'extrato_linha_id': None}]))

    resposta = rota.pesquisar(_usuario(), S(), None)
    assert resposta['desde'] == date(2026, 11, 9)
    assert resposta['resumo'] == {'quantidade': 3826, 'valor': Decimal('900000.00'), 'receita_certa': 1, 'soul_mv': 3825}
    rc, mv = resposta['itens']
    assert rc['origem'] == 'receita_certa' and rc['cd_usuario_mv'] == 'RH000001' and rc['forma'] == 'Débito C/C'
    assert rc['numero_nfse'] == '123' and rc['titulo_receita_certa'] is True
    assert mv['origem'] == 'soul_mv' and mv['forma'] == 'Desconto Total no Valor Devido' and mv['titulo_receita_certa'] is False
    assert 'i.cd_con_pag IN' not in fake.consultas[0][0]  # não se limita mais aos títulos do Receita Certa

    fake.consultas.clear()
    rota.pesquisar(_usuario(), S(), None, origem='soul_mv', cd_con_cor=20, pagina=3, por_pagina=50)
    sql, binds = fake.consultas[1]
    assert '(p.cd_pagcon_pag NOT IN (97001))' in sql and binds['conta'] == 20 and binds['inicio'] == 100
    with pytest.raises(HTTPException):
        rota.pesquisar(_usuario(), S(), None, desde=date(2025, 1, 1), ate=date(2026, 12, 9))


def test_conferencia_mostra_etapa_paga(monkeypatch):
    itens = [{'chave': 'A-1', 'prestador_cnpj': 'A', 'prestador': 'Clínica Exemplo', 'numero_nfse': '1', 'situacao': 'lancada',
              'pronta': False, 'valor_servicos': Decimal('10'), 'valor_liquido': Decimal('10'), 'status_nfse': 'NORMAL',
              'data_emissao': date(2026, 11, 1), 'mv': {}},
             {'chave': 'B-2', 'prestador_cnpj': 'B', 'prestador': 'Laboratório Exemplo', 'numero_nfse': '2', 'situacao': 'lancada',
              'pronta': False, 'valor_servicos': Decimal('20'), 'valor_liquido': Decimal('20'), 'status_nfse': 'NORMAL',
              'data_emissao': date(2026, 11, 2), 'mv': {}}]
    monkeypatch.setattr(conferencia, '_gestor', lambda u: True)
    monkeypatch.setattr(conferencia, 'listar_recebidas', lambda *a, **k: {'desde': date(2026, 10, 1), 'itens': itens})
    monkeypatch.setattr(conferencia.boletos_rota, '_agora_local', lambda: datetime(2026, 12, 9, 10))
    consultados = []

    def situacao(oracle, titulos):
        consultados.append(titulos)
        return {11: {'parcelas': 1, 'quitadas': 1, 'ultimo_pagamento': date(2026, 12, 8)},
                22: {'parcelas': 2, 'quitadas': 1, 'ultimo_pagamento': date(2026, 12, 8)}}

    monkeypatch.setattr(conferencia, 'situacao_dos_titulos', situacao)

    class S:
        def execute(self, sql, params=None):
            texto = str(sql)
            if 'contas_pagar_boletos' in texto:
                return SimpleNamespace(mappings=lambda: iter([]))
            if 'to_regclass' in texto:
                return SimpleNamespace(scalar_one=lambda: True)
            return SimpleNamespace(mappings=lambda: iter([
                {'prestador_cnpj': 'A', 'numero_nfse': '1', 'status': 'importada', 'cd_con_pag': 11, 'cd_ent_serv': 1},
                {'prestador_cnpj': 'B', 'numero_nfse': '2', 'status': 'importada', 'cd_con_pag': 22, 'cd_ent_serv': 2}]))

    resposta = conferencia.conferencia_financeiro(_usuario(), S(), None)
    por_nota = {i['numero_nfse']: i for i in resposta['itens']}
    assert consultados == [[11, 22]]
    assert por_nota['1']['etapa'] == 'paga' and por_nota['1']['pode_desfazer'] is False
    assert por_nota['2']['etapa'] == 'importada' and por_nota['2']['pode_desfazer'] is False  # já tem parcela quitada
    assert resposta['resumo']['paga'] == {'quantidade': 1, 'valor_liquido': Decimal('10')}
