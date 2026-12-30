# ruff: noqa: PLR2004
"""Decisões de pagamento · alterar vencimento no MV (dados fictícios)."""

from contextlib import contextmanager
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import contas_pagar_decisoes as dec
from app_prontocardio.services import prorrogacao_mv as pr

AGORA = datetime(2026, 12, 28, 16, 5)
GRAVADO = {
    'codigo_historico_mv': 4242,
    'codigo_contas_pagar': 800001,
    'numero_parcela': 2,
    'empresa': 1,
    'vencimento_anterior': date(2027, 1, 2),
    'vencimento_novo': date(2027, 1, 4),
    'motivo': 'ALTERAÇÃO DE VENCIMENTO',
}


class Sessao:
    def __init__(self, falha=False):
        self.executions = []
        self.commits = 0
        self.rollbacks = 0
        self.falha = falha

    def execute(self, statement, params=None):
        if self.falha:
            raise dec.SQLAlchemyError('falha local')
        self.executions.append((str(statement), params))

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class Conexao:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return 'cursor'

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def usuario():
    return SimpleNamespace(
        id=7,
        nome='Operador Fictício',
        perfil='usuario',
        telas_permitidas=['contas_pagar_operacao'],
    )


def entrada(**campos):
    return dec.ProrrogacaoInput(**{
        'vencimento_atual': date(2027, 1, 2),
        'vencimento_novo': date(2027, 1, 4),
        'codigo_motivo': 3,
        'justificativa': 'Fornecedor pediu nova data',
        **campos,
    })


@pytest.fixture
def ambiente(monkeypatch):
    estado = {
        'conexao': Conexao(),
        'chamadas': [],
        'vinculo': True,
        'efeito': None,
    }
    monkeypatch.setattr(dec, '_ddl_aplicado', True)
    monkeypatch.setattr(dec, '_agora', lambda: AGORA)
    monkeypatch.setattr(
        dec,
        '_vinculo',
        lambda s, u: {
            'cd_usuario_mv': 'OPERADOR1' if estado['vinculo'] else None,
            'pode_gravar_no_mv': estado['vinculo'],
        },
    )

    @contextmanager
    def sessao_mv(vinculo, usuario_, config):
        estado['sessao_login'] = vinculo['cd_usuario_mv']
        yield estado['conexao']

    def prorrogar(cursor, **campos):
        estado['chamadas'].append(campos)
        if estado['efeito']:
            raise estado['efeito']
        return dict(GRAVADO)

    monkeypatch.setattr(dec, '_sessao_mv', sessao_mv)
    monkeypatch.setattr(dec.prorrogacao_mv, 'prorrogar', prorrogar)
    estado['cache'] = []
    monkeypatch.setattr(
        dec,
        'refletir_no_cache',
        lambda parcela, novo, hoje: estado['cache'].append((
            parcela,
            novo,
            hoje,
        )),
    )
    return estado


def config(ligado=True):
    return SimpleNamespace(CP_PRORROGACAO_MV_HABILITADA=ligado)


def test_grava_no_mv_com_login_do_operador_e_registra(ambiente):
    sessao = Sessao()
    resposta = dec.alterar_vencimento(
        900001, entrada(), usuario(), sessao, config()
    )
    assert ambiente['sessao_login'] == 'OPERADOR1'
    [chamada] = ambiente['chamadas']
    assert chamada == {
        'parcela': 900001,
        'vencimento_atual': date(2027, 1, 2),
        'vencimento_novo': date(2027, 1, 4),
        'codigo_motivo': 3,
        'observacao': 'Fornecedor pediu nova data',
        'login_mv': 'OPERADOR1',
        'agora': AGORA,
    }
    assert ambiente['conexao'].commits == 1
    [(sql, params)] = sessao.executions
    assert 'contas_pagar_vencimento_alteracoes' in sql
    assert "'gravado_mv'" in sql
    assert params['codigo_historico_mv'] == 4242
    assert params['login'] == 'OPERADOR1'
    assert params['usuario_id'] == 7
    assert sessao.commits == 1
    assert resposta['vencimento_novo'] == '2027-01-04'
    assert '02/01/2027 → 04/01/2027' in resposta['detail']
    assert resposta['aviso'] is None
    # A pauta mostra a nova data na hora (cache atualizado).
    assert ambiente['cache'] == [(900001, date(2027, 1, 4), AGORA.date())]
    assert 'já mostra a nova data' in resposta['detail']


def test_desligado_e_sem_login_mv_nao_chamam_o_mv(ambiente):
    with pytest.raises(HTTPException) as erro:
        dec.alterar_vencimento(
            900001, entrada(), usuario(), Sessao(), config(ligado=False)
        )
    assert erro.value.status_code == 503
    ambiente['vinculo'] = False
    with pytest.raises(HTTPException) as erro:
        dec.alterar_vencimento(
            900001, entrada(), usuario(), Sessao(), config()
        )
    assert erro.value.status_code == 412
    assert ambiente['chamadas'] == []


def test_recusa_do_mv_desfaz_e_nao_registra(ambiente):
    ambiente['efeito'] = pr.ProrrogacaoRecusada(
        'A parcela já está quitada no MV.'
    )
    sessao = Sessao()
    with pytest.raises(HTTPException) as erro:
        dec.alterar_vencimento(900001, entrada(), usuario(), sessao, config())
    assert erro.value.status_code == 409
    assert erro.value.detail == 'A parcela já está quitada no MV.'
    assert ambiente['conexao'].rollbacks == 1
    assert ambiente['conexao'].commits == 0
    assert sessao.executions == []
    assert ambiente['cache'] == []


def test_erro_oracle_desfaz_com_mensagem_sem_sql(ambiente):
    ambiente['efeito'] = Exception(
        'ORA-01400: cannot insert NULL\n[SQL: INSERT INTO dbamv.x VALUES (:1)]'
    )
    with pytest.raises(HTTPException) as erro:
        dec.alterar_vencimento(
            900001, entrada(), usuario(), Sessao(), config()
        )
    assert erro.value.status_code == 422
    assert 'nada foi gravado' in erro.value.detail
    assert 'cannot insert NULL' in erro.value.detail
    assert 'INSERT' not in erro.value.detail
    assert ambiente['conexao'].rollbacks == 1


def test_registro_local_falha_depois_do_mv_gravar(ambiente):
    sessao = Sessao(falha=True)
    resposta = dec.alterar_vencimento(
        900001, entrada(), usuario(), sessao, config()
    )
    assert ambiente['conexao'].commits == 1
    assert sessao.rollbacks == 1
    assert 'Gravado no MV' in resposta['aviso']


def test_justificativa_obrigatoria_no_receita_certa():
    with pytest.raises(ValueError, match='justificativa'):
        entrada(justificativa='curta')


def test_historico_informa_login_mv_e_flag(monkeypatch):
    monkeypatch.setattr(dec, 'garantir_tabela', lambda s: None)
    monkeypatch.setattr(dec, '_ler_alteracoes', lambda s, p: [])
    monkeypatch.setattr(dec, '_ler_historico_mv', lambda o, p: [])
    monkeypatch.setattr(dec, '_ler_linhagem_mv', lambda o, p: (None, []))
    monkeypatch.setattr(dec, '_ler_linhagem_rc', lambda s, p, c: ([], [], []))
    monkeypatch.setattr(
        dec,
        '_ler_motivos_mv',
        lambda o: [{'codigo': 3, 'nome': 'ALTERAÇÃO DE VENCIMENTO'}],
    )
    monkeypatch.setattr(
        dec,
        '_vinculo',
        lambda s, u: {'cd_usuario_mv': 'OPERADOR1', 'pode_gravar_no_mv': True},
    )
    monkeypatch.setattr(dec, 'prorrogacao_habilitada', lambda: True)
    resposta = dec.historico_de_vencimento(900001, usuario(), Sessao(), None)
    # Basta o acesso à tela (como no MV); a direção não precisa aprovar.
    assert resposta['pode_alterar_vencimento'] is True
    assert resposta['login_mv'] == {'pode_gravar': True, 'login': 'OPERADOR1'}


def test_refletir_no_cache_muda_so_a_parcela_gravada(monkeypatch):
    cache = dec.cache_contas_pagar
    cache.limpar()
    chave = ('teste-prorrogacao', ())
    linhas = [
        {
            'codigo_parcela_pk': 900001,
            'data_vencimento': date(2027, 1, 1),
            'data_alteracao_vencimento': None,
        },
        {
            'codigo_parcela_pk': 900002,
            'data_vencimento': date(2027, 1, 1),
            'data_alteracao_vencimento': None,
        },
        {'outra_consulta': 1},
    ]
    cache.linhas(chave, lambda: linhas)
    mudadas = dec.refletir_no_cache(
        900001, date(2028, 1, 4), date(2026, 12, 29)
    )
    assert mudadas == 1
    lidas = cache.linhas(chave, lambda: pytest.fail('não deve reler o MV'))
    assert lidas[0]['data_vencimento'] == date(2028, 1, 4)
    # Conta como prorrogação para a regra de Acordo, como no MV.
    assert lidas[0]['data_alteracao_vencimento'] == date(2026, 12, 29)
    assert lidas[1]['data_vencimento'] == date(2027, 1, 1)
    assert lidas[2] == {'outra_consulta': 1}
    cache.limpar()
