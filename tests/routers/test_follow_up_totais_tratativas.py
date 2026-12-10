"""Follow-Up: total recursado + acatado na mesma base do valor tratado."""
from decimal import Decimal
from types import SimpleNamespace

from app_prontocardio.routers import financeiro as rota

D = Decimal
ZERO = D('0.00')


def _item(tratado, recurso=None, acato=None):
    recusa = None
    if recurso is not None:
        recusa = SimpleNamespace(valor_recursado=D(recurso))
    return {
        'valor_total_tratado': D(tratado),
        'registro_recusa': recusa,
        'registro_acato': (
            {'valor_recursado': acato} if acato is not None else None
        ),
    }


def _divide(*args, **kwargs):
    return rota._tratado_por_tipo_item(_item(*args, **kwargs))


def test_item_divide_o_tratado_entre_recurso_e_acato():
    assert _divide('0.27', recurso='0.27') == (D('0.27'), ZERO)
    assert _divide('0.15', acato='0.15') == (ZERO, D('0.15'))
    assert _divide('1.00', recurso='0.60', acato='0.40') == (
        D('0.60'), D('0.40'),
    )
    # Registro maior que o tratado distribuído ao item: limita ao tratado.
    assert _divide('0.50', recurso='3.00', acato='1.00') == (
        D('0.50'), ZERO,
    )
    # Tratado distribuído sem valor no registro: vai para o tipo do item.
    assert _divide('0.94', acato='0') == (ZERO, D('0.94'))
    assert _divide('0.94') == (D('0.94'), ZERO)
    assert _divide('0') == (ZERO, ZERO)


def test_card_filtrado_por_paciente_soma_so_os_itens_exibidos(monkeypatch):
    # A remessa tem recursos de outros pacientes; o total por
    # processo/remessa chegaria ao glosado. O filtrado bate com o tratado.
    chamadas = []

    def por_escopo(session, escopos):
        chamadas.append(list(escopos))
        return ZERO, ZERO

    monkeypatch.setattr(rota, '_totais_tratativas_follow_up', por_escopo)
    itens = [
        _item('2.00', recurso='2.00'),
        _item('0.98', recurso='0.98'),
        _item('0.65', acato='0.65'),
        _item('0'),
    ]
    card = {
        'processo': {'numero_processo': 'P000001/2026'},
        'cd_remessa': 19001,
        'valor_glosado': D('8.91'),
        'valor_total_tratado': D('3.63'),
        'pacientes': [{'itens': itens}],
    }
    recursado, acatado = rota._totais_tratativas_cards_follow_up(
        None, [card], [],
    )
    assert (recursado, acatado) == (D('2.98'), D('0.65'))
    assert recursado + acatado == card['valor_total_tratado']
    assert chamadas == [[]]  # card com itens não usa o total da remessa


def test_card_sem_itens_e_legado_usam_processo_remessa(monkeypatch):
    recebidos = []

    def por_escopo(session, escopos):
        recebidos.extend(escopos)
        return D('5.00'), D('1.00')

    monkeypatch.setattr(rota, '_totais_tratativas_follow_up', por_escopo)
    card = {
        'processo': {'numero_processo': 'P2'},
        'cd_remessa': 2,
        'valor_glosado': D('9'),
        'pacientes': [],
    }
    legado = [('P1', 1, D('4.00'))]
    assert rota._totais_tratativas_cards_follow_up(
        None, [card], legado,
    ) == (D('5.00'), D('1.00'))
    assert recebidos == [('P1', 1, D('4.00')), ('P2', 2, D('9.00'))]
