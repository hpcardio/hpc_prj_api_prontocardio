"""Prorrogação de vencimento no MV, com cursor falso e dados fictícios."""

from datetime import date, datetime
from decimal import Decimal

import pytest

from app_prontocardio.services import prorrogacao_mv as pr

AGORA = datetime(2026, 12, 28, 16, 5, 30, 123)
PARCELA = (
    900001,
    800001,
    2,
    datetime(2027, 1, 2),
    Decimal('150.00'),
    Decimal('0'),
    1,
)


class Var:
    def __init__(self, valor):
        self.valor = valor

    def getvalue(self):
        return self.valor


class Cursor:
    """Responde às consultas do fluxo; erros por trecho do SQL."""

    def __init__(
        self,
        parcela=PARCELA,
        motivo=('ALTERAÇÃO DE VENCIMENTO',),
        erros=None,
        rowcount=1,
    ):
        self.parcela = parcela
        self.motivo = motivo
        self.erros = erros or {}
        self.rowcount_update = rowcount
        self.rowcount = 0
        self.executados = []
        self._proximo = None

    def execute(self, sql, binds):
        for trecho, erro in self.erros.items():
            if trecho in sql:
                raise erro
        self.executados.append((sql, binds))
        self.rowcount = 0
        if 'FOR UPDATE' in sql:
            self._proximo = self.parcela
        elif 'historico_prorrogacao' in sql:
            binds['codigo'].valor = [4242]
        elif 'motivo_prorrogacao' in sql:
            self._proximo = self.motivo
        elif 'UPDATE dbamv.itcon_pag' in sql:
            self.rowcount = self.rowcount_update

    def fetchone(self):
        linha, self._proximo = self._proximo, None
        return linha

    def var(self, tipo):
        return Var(None)


def prorrogar(cursor, **campos):
    dados = {
        'parcela': 900001,
        'vencimento_atual': date(2027, 1, 2),
        'vencimento_novo': date(2027, 1, 4),
        'codigo_motivo': 3,
        'observacao': '  Fornecedor pediu nova data  ',
        'login_mv': 'OPERADOR1',
        'agora': AGORA,
        **campos,
    }
    return pr.prorrogar(cursor, **dados)


def test_grava_na_ordem_do_mv_e_devolve_o_historico():
    cursor = Cursor()
    resultado = prorrogar(cursor)
    sqls = [sql for sql, _ in cursor.executados]
    assert 'FOR UPDATE OF i.dt_vencimento NOWAIT' in sqls[0]
    assert "tp_motivo = 'P'" in sqls[1]
    assert sqls[2] == pr.SQL_VALIDA_IMPOSTO
    assert 'dt_prevista_pag = :novo' in sqls[3]
    assert "'PAG'" in sqls[4]
    assert 'seq_historico_prorrogacao.NEXTVAL' in sqls[4]
    historico = cursor.executados[4][1]
    assert historico['anterior'] == datetime(2027, 1, 2)
    assert historico['novo'] == datetime(2027, 1, 4)
    assert historico['agora'] == AGORA.replace(microsecond=0)
    assert historico['observacao'] == 'Fornecedor pediu nova data'
    assert historico['login'] == 'OPERADOR1'
    assert cursor.executados[2][1] == {
        'parcela': 900001,
        'novo': datetime(2027, 1, 4),
    }
    assert resultado == {
        'codigo_historico_mv': 4242,
        'codigo_contas_pagar': 800001,
        'numero_parcela': 2,
        'empresa': 1,
        'vencimento_anterior': date(2027, 1, 2),
        'vencimento_novo': date(2027, 1, 4),
        'motivo': 'ALTERAÇÃO DE VENCIMENTO',
    }


def test_vencimento_pode_voltar_e_observacao_e_opcional():
    cursor = Cursor()
    prorrogar(cursor, vencimento_novo=date(2026, 12, 30), observacao=None)
    assert cursor.executados[4][1]['observacao'] is None


def test_sem_limite_para_frente():
    # Como no MV: qualquer data futura (ex.: o ano seguinte).
    cursor = Cursor()
    resultado = prorrogar(cursor, vencimento_novo=date(2028, 1, 4))
    assert resultado['vencimento_novo'] == date(2028, 1, 4)


@pytest.mark.parametrize(
    ('cursor', 'campos', 'status', 'trecho'),
    [
        (Cursor(parcela=None), {}, 404, 'não encontrada'),
        (
            Cursor(parcela=PARCELA[:5] + (Decimal('150.00'), 1)),
            {},
            409,
            'quitada',
        ),
        (
            Cursor(),
            {'vencimento_atual': date(2027, 1, 1)},
            409,
            'mudou no MV para 02/01/2027',
        ),
        (
            Cursor(),
            {'vencimento_novo': date(2027, 1, 2)},
            422,
            'igual ao atual',
        ),
        (Cursor(motivo=None), {}, 422, 'Motivo'),
        (Cursor(), {'vencimento_novo': date(2026, 11, 1)}, 422, '31 dias'),
        (Cursor(rowcount=0), {}, 409, 'não atualizou'),
    ],
)
def test_recusas(cursor, campos, status, trecho):
    with pytest.raises(pr.ProrrogacaoRecusada) as erro:
        prorrogar(cursor, **campos)
    assert erro.value.status == status
    assert trecho in erro.value.mensagem
    # Nada de histórico quando recusa.
    assert not any(
        'historico_prorrogacao' in sql for sql, _ in cursor.executados
    )


def test_imposto_na_contabilidade_e_parcela_travada():
    erro = Exception(
        'ORA-20111: Existe conta de imposto 123 na contabilidade. Lote: 9'
        '\nORA-06512: at line 1'
    )
    with pytest.raises(pr.ProrrogacaoRecusada) as recusa:
        prorrogar(Cursor(erros={'prc_valida_imposto': erro}))
    assert 'exportado para a contabilidade' in recusa.value.mensagem
    assert 'Lote: 9' in recusa.value.mensagem
    travada = Exception(
        'ORA-00054: resource busy and acquire with NOWAIT specified'
    )
    with pytest.raises(pr.ProrrogacaoRecusada) as recusa:
        prorrogar(Cursor(erros={'FOR UPDATE': travada}))
    assert 'aberta para edição no MV' in recusa.value.mensagem


def test_outro_erro_do_mv_sobe_sem_o_sql():
    erro = Exception(
        'ORA-01400: cannot insert NULL into ("DBAMV"."X"."Y")'
        '\n[SQL: INSERT ...]'
    )
    with pytest.raises(Exception, match='ORA-01400'):
        prorrogar(Cursor(erros={'historico_prorrogacao': erro}))
    assert pr.erro_oracle(erro) == (
        1400,
        'cannot insert NULL into ("DBAMV"."X"."Y")',
    )
    assert pr.erro_oracle(ValueError('sem código')) == (None, 'ValueError')
