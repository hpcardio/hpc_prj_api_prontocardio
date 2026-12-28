"""Follow-Up: uma linha por linha do demonstrativo (dados fictícios)."""

from datetime import date
from decimal import Decimal
from unittest.mock import Mock

from app_prontocardio.routers import financeiro as f

DOSES = 4
GLOSA = Decimal('6.53')


def registro(ident, status='pendente', recursado=None):
    return Mock(
        id=ident,
        status_tratativa=status,
        sn_ativo='true',
        qtd_registro=Decimal(1),
        valor=Decimal('81.65'),
        valor_recursado=recursado,
        motivo_glosa='1702',
        codigo_paciente=10,
        nm_paciente='PACIENTE FICTICIO',
        cd_remessa=1,
        cd_atendimento=2,
        conta=3,
        cd_lancamento=27,
    )


def linha(n, glosa=GLOSA):
    return {
        'id_registro': f'linha-{n}',
        'data_realizacao': date(2026, 7, 28 + n),
        'quantidade_executada': Decimal(1),
        'codigo_glosa': '1702',
        'valor_processado': Decimal('81.65'),
        'valor_glosa': glosa,
        'valor_liberado': Decimal('81.65') - glosa,
    }


def origem(linhas, maida=False):
    return {
        'valor_processado': sum(
            (x['valor_processado'] for x in linhas), Decimal(0)
        ),
        'valor_glosa': sum((x['valor_glosa'] for x in linhas), Decimal(0)),
        'valor_liberado': sum(
            (x['valor_liberado'] for x in linhas), Decimal(0)
        ),
        'codigo_glosa': '1702',
        'criterios': set(),
        'origem_maida': maida,
        'linhas': linhas,
    }


def itens(registros, dados):
    pacientes = f._pacientes_follow_up_glosa(registros, dados, {})
    return [i for p in pacientes for i in p['itens']]


def test_quatro_doses_viram_quatro_linhas_com_o_recurso_repartido():
    pendente = registro(1)
    recurso = registro(2, 'recurso', Decimal('26.12'))
    dados = {1: origem([linha(n) for n in range(DOSES)])}
    linhas = itens([pendente, recurso], dados)
    assert len(linhas) == DOSES
    assert {x['demonstrativo_id_registro'] for x in linhas} == {
        f'linha-{n}' for n in range(DOSES)
    }
    for x in linhas:
        assert x['qt_lancamento'] == 1
        assert x['vl_total_conta'] == Decimal('81.65')
        assert x['valor_glosa'] == GLOSA
        assert x['valor_total_tratado'] == GLOSA
        assert x['valor_pendente'] == 0
        assert x['registro_recusa'] is recurso
    assert sum(x['valor_processado'] for x in linhas) == Decimal('326.60')
    assert sum(x['valor_total_tratado'] for x in linhas) == Decimal('26.12')


def test_tratativa_de_uma_linha_fica_so_nela():
    pendente = registro(1)
    recurso = registro(2, 'recurso', GLOSA)
    dados = {1: origem([linha(0), linha(1)]), 2: origem([linha(2)])}
    linhas = {
        x['demonstrativo_id_registro']: x
        for x in itens([pendente, recurso], dados)
    }
    assert linhas['linha-2']['valor_total_tratado'] == GLOSA
    assert linhas['linha-2']['registro_recusa'] is recurso
    for chave in ('linha-0', 'linha-1'):
        assert linhas[chave]['valor_total_tratado'] == 0
        assert linhas[chave]['valor_pendente'] == GLOSA
        assert linhas[chave]['registro_recusa'] is None


def test_linha_unica_e_maida_continuam_como_um_item():
    assert len(itens([registro(1)], {1: origem([linha(0)])})) == 1
    dados = {1: origem([linha(n) for n in range(DOSES)], maida=True)}
    assert len(itens([registro(1)], dados)) == 1


def test_repartir_fecha_o_total_em_centavos():
    partes = f._repartir(Decimal('10.00'), [Decimal(1)] * 3)
    assert partes == [Decimal('3.33'), Decimal('3.33'), Decimal('3.34')]
    assert f._repartir(Decimal('5.00'), []) == []
