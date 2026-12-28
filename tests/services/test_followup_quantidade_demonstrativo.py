"""Quantidade do item da Follow-Up quando o demonstrativo tem várias linhas."""

from decimal import Decimal
from unittest.mock import Mock

import pytest

from app_prontocardio.routers import financeiro as f

DOSES = 4
QTD_REGISTRO = 2


def registro(quantidade):
    return Mock(
        id=1,
        status_tratativa='pendente',
        qtd_registro=Decimal(quantidade),
        valor=Decimal('81.65'),
        sn_ativo='true',
        motivo_glosa='1',
    )


def test_varias_linhas_do_demonstrativo_somam_a_quantidade(monkeypatch):
    # Um lançamento do MV recebeu 4 linhas do demonstrativo (uma por dose).
    monkeypatch.setattr(f, '_tabela_ipm_existe', lambda *a: True)
    session = Mock()
    session.execute.return_value.mappings.return_value = [
        {
            'registro_glosa_id': 1,
            'criterio_correspondencia': 'spu',
            'codigo_glosa': '1',
            'origem_maida': None,
            'referencia': None,
            'id_registro': f'linha-{n}',
            'quantidade_executada': Decimal(1),
            'valor_processado': Decimal('81.65'),
            'valor_glosa': Decimal('6.53'),
            'valor_liberado': Decimal('75.12'),
        }
        for n in range(DOSES)
    ]
    origem = f._dados_demonstrativo_registros_follow_up(session, {1})
    original = registro(1)
    item = f._item_follow_up_glosa([original], origem, {})
    assert item['qt_lancamento'] == DOSES
    assert item['qtd_glosada'] == DOSES
    assert item['valor_processado'] == Decimal('326.60')
    assert item['valor_glosa'] == Decimal('26.12')
    assert original.qtd_registro == 1


@pytest.mark.parametrize(
    ('linhas', 'completa', 'soma'),
    [(1, True, 5), (3, False, 5), (3, True, 1)],
)
def test_linha_unica_incompleta_ou_menor_mantem_o_registro(
    linhas, completa, soma
):
    origem = {
        1: {
            'origem_maida': False,
            'linhas_demonstrativo': linhas,
            'quantidade_demonstrativo_completa': completa,
            'quantidade_demonstrativo': Decimal(soma),
        }
    }
    item = f._item_follow_up_glosa([registro(QTD_REGISTRO)], origem, {})
    assert item['qt_lancamento'] == QTD_REGISTRO
