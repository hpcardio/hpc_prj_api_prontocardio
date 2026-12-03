from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app_prontocardio.models import RegistroGlosa
from app_prontocardio.routers.app_glosas import REGISTRO_GLOSA_PAYLOAD_EXCLUDE
from app_prontocardio.schema import RegistroGlosaCreate
from app_prontocardio.services.tratativas_duplicadas import (
    aplicar_desativacao,
    planejar_desativacao,
    reverter_desativacao,
)
from tests.routers.test_app_glosas import registro_glosa_payload


def _gravar(session, **overrides):
    registro = RegistroGlosa(
        **RegistroGlosaCreate(**registro_glosa_payload(**overrides)).model_dump(
            exclude=REGISTRO_GLOSA_PAYLOAD_EXCLUDE
        ),
        sn_ativo='true',
    )
    registro.data_criacao = datetime.now()
    session.add(registro)
    session.flush()
    return registro


def _ativos(session, cd_lancamento):
    return session.scalars(
        select(RegistroGlosa.id).where(
            RegistroGlosa.cd_lancamento == cd_lancamento,
            RegistroGlosa.sn_ativo == 'true',
        )
    ).all()


def test_desativa_copias_que_passam_da_quantidade_do_item(session):
    # Item com 2 unidades recursado 3 vezes por inteiro (caso P335842/2026).
    copias = [
        _gravar(
            session,
            cd_lancamento=42,
            qtd_registro='2',
            qtd_recursado='2',
            valor_recursado='0.94',
        )
        for _ in range(3)
    ]
    session.commit()

    plano = planejar_desativacao(session)

    assert len(plano.grupos) == 1
    assert plano.grupos[0].manter_id == copias[-1].id
    assert plano.ids_desativar == sorted(c.id for c in copias[:2])
    assert plano.valor_excedente == Decimal('1.88')

    assert aplicar_desativacao(session, plano) == 2  # noqa: PLR2004
    assert _ativos(session, 42) == [copias[-1].id]

    assert reverter_desativacao(session, plano.ids_desativar) == 2  # noqa: PLR2004
    assert len(_ativos(session, 42)) == 3  # noqa: PLR2004


def test_tratativas_parciais_que_cabem_no_item_nao_entram(session):
    # 2 recursos de 1 unidade num item de 2 unidades: legítimo.
    for _ in range(2):
        _gravar(
            session,
            cd_lancamento=70,
            qtd_registro='2',
            qtd_recursado='1',
            valor_recursado='0.47',
        )
    session.commit()

    assert planejar_desativacao(session).grupos == []


def test_tipos_diferentes_nao_sao_duplicata(session):
    for sn_glosado in ('true', 'not'):
        _gravar(
            session,
            cd_lancamento=94,
            qtd_registro='1',
            qtd_recursado='1',
            valor_recursado='0.23',
            sn_glosado=sn_glosado,
        )
    session.commit()

    assert planejar_desativacao(session).grupos == []


def test_filtro_por_remessa(session):
    for cd_remessa in (19253, 19254):
        for _ in range(2):
            _gravar(
                session,
                cd_remessa=cd_remessa,
                cd_lancamento=44,
                qtd_registro='1',
                qtd_recursado='1',
                valor_recursado='0.23',
                sn_glosado='not',
            )
    session.commit()

    plano = planejar_desativacao(session, {19253})

    assert [g.chave[0] for g in plano.grupos] == [19253]
