from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from http import HTTPStatus
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects import oracle

from app_prontocardio.models import (
    EmpresaEmissora,
    ModelContaAtendimento,
    PrazoRecursoConvenio,
    RegistroGlosa,
    RegistroGlosaDemonstrativoIpm,
    TipoAtendimento,
)
from app_prontocardio.routers.app_glosas import (
    REGISTRO_GLOSA_PAYLOAD_EXCLUDE,
    ExclusaoTratativasLote,
    _aplicar_filtros_conta_atendimento,
    _executar_conta_atendimento_sem_duplicidade,
    _expandir_honorarios_medicos,
    _filtrar_linhas_por_guia,
    _resolver_filtro_guia,
    _resolver_filtro_processo,
    _tratativa_identica_existente,
    consultar_convenios,
    consultar_glosas_registradas,
    deletar_glosa,
    editar_glosa,
    excluir_tratativas_em_lote,
    gerar_pdf_recurso_triagem,
    registrar_glosa,
    registrar_recebimento_glosa,
    salvar_descricoes_agrupadas_glosa,
    salvar_prazos_recurso_convenio,
)
from app_prontocardio.routers.financeiro import _item_follow_up_glosa
from app_prontocardio.schema import (
    Atendimento,
    FilterSearch,
    PrazoRecursoConvenioInput,
    RegistroGlosaCreate,
    RegistroGlosaDescricaoAgrupadaUpdate,
    RegistroGlosaRecebimentoUpdate,
)


def test_conta_atendimento_exige_criterio(cliente, token_teste):
    response = cliente.get(
        '/app_glosas/',
        headers={'Authorization': f'Bearer {token_teste}'},
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def registro_glosa_payload(**overrides):
    payload = {
        'codigo_paciente': 1,
        'cd_remessa': 1234,
        'cd_atendimento': 271445,
        'conta': 333709,
        'cd_prestador': 10,
        'cd_convenio': 20,
        'tp_atendimento': 'Ambulatório',
        'procedimento': 'CONSULTA EM CONSULTORIO',
        'convenio': 'CASSI',
        'guia': '123456',
        'prestador': 'JOSE MARTINS CORDEIRO',
        'data_atendimento': '2025-11-22T00:00:00',
        'valor': '103.45',
        'processo_controle_fatura_gab': 'xptou xptou',
        'processo_recurso': 'ugkgkg',
        'data_glosa': '2026-06-10',
        'motivo_glosa': '1008 - ASSINATURA DIVERGENTE',
        'descricao_glosa': 'descricao da glosa',
        'qtd_registro': '2',
        'qtd_glosada': '1',
        'valor_glosado': '12.31',
        'dt_recurso': '2026-06-16',
        'dt_pagamento': '2026-06-11',
        'sn_glosado': 'true',
    }
    payload.update(overrides)
    return payload


def test_atendimento_aceita_identificadores_alfanumericos_da_view():
    atendimento = Atendimento(
        cd_reg=1,
        cd_lancamento=2,
        cd_pro_fat='U370796',
        nr_guia='GUIA-ABC',
        nr_carteira='CARTEIRA-123',
        cd_ati_med='AT-01',
        cnpj_convenio='39427632000171',
    )

    assert atendimento.cd_pro_fat == 'U370796'
    assert atendimento.nr_guia == 'GUIA-ABC'
    assert atendimento.nr_carteira == 'CARTEIRA-123'
    assert atendimento.cd_ati_med == 'AT-01'


def test_modelo_conta_atendimento_mapeia_nr_carteira_da_view():
    coluna = ModelContaAtendimento.__table__.c.nr_carteira

    assert str(coluna.type) == 'VARCHAR(25)'
    assert coluna.nullable is True


def test_conta_atendimento_remove_identidades_repetidas_da_view():
    session = Mock()
    resultado = session.execute.return_value
    resultado.unique.return_value.scalars.return_value.all.return_value = [
        'linha-unica'
    ]

    linhas = _executar_conta_atendimento_sem_duplicidade(
        session,
        'consulta',
    )

    session.execute.assert_called_once_with('consulta')
    resultado.unique.assert_called_once_with()
    assert linhas == ['linha-unica']


def test_triagem_segrega_honorarios_medicos_por_prestador():
    session = Mock()
    session.execute.return_value.mappings.return_value = [
        {
            'cd_reg': 24599,
            'cd_lancamento': 7,
            'cd_prestador': 15148,
            'nm_prestador': 'AURICELIO MAGALHAES PONTE',
            'cd_ati_med': '01',
            'ds_ati_med': 'CIRURGIAO',
            'vl_total_conta': Decimal('181.00'),
        },
        {
            'cd_reg': 24599,
            'cd_lancamento': 7,
            'cd_prestador': 5151,
            'nm_prestador': 'JOSE KLAUBER ROGER CAMEI',
            'cd_ati_med': '02',
            'ds_ati_med': '1 AUXILIAR',
            'vl_total_conta': Decimal('54.30'),
        },
    ]
    row = Atendimento(
        cd_reg=24599,
        cd_lancamento=7,
        ds_gru_fat='HONORÁRIOS MÉDICOS',
        tp_atendimento=TipoAtendimento.INTERNACAO,
        cd_prestador=15148,
        vl_total_conta=Decimal('235.30'),
    )

    atendimentos = _expandir_honorarios_medicos(session, [row])

    assert [item.cd_prestador for item in atendimentos] == [15148, 5151]
    assert [item.vl_total_conta for item in atendimentos] == [
        Decimal('181.00'),
        Decimal('54.30'),
    ]
    assert sum(item.vl_total_conta for item in atendimentos) == Decimal(
        '235.30'
    )


def test_triagem_preserva_honorario_quando_detalhes_nao_fecham_total():
    session = Mock()
    session.execute.return_value.mappings.return_value = [
        {
            'cd_reg': 24599,
            'cd_lancamento': 8,
            'cd_prestador': 15148,
            'nm_prestador': 'AURICELIO MAGALHAES PONTE',
            'cd_ati_med': '01',
            'ds_ati_med': 'CIRURGIAO',
            'vl_total_conta': Decimal('100.00'),
        },
        {
            'cd_reg': 24599,
            'cd_lancamento': 8,
            'cd_prestador': 5151,
            'nm_prestador': 'JOSE KLAUBER ROGER CAMEI',
            'cd_ati_med': '02',
            'ds_ati_med': '1 AUXILIAR',
            'vl_total_conta': Decimal('30.00'),
        },
    ]
    row = Atendimento(
        cd_reg=24599,
        cd_lancamento=8,
        ds_gru_fat='HONORARIOS MEDICOS',
        tp_atendimento=TipoAtendimento.INTERNACAO,
        cd_prestador=15148,
        vl_total_conta=Decimal('235.30'),
    )

    atendimentos = _expandir_honorarios_medicos(session, [row])

    assert atendimentos == [row]


def test_filtro_por_guia_aplica_busca_exata_na_view_oracle():
    query = _aplicar_filtros_conta_atendimento(
        select(ModelContaAtendimento.cd_paciente),
        {'nr_guia': 'GUIA-ABC'},
    )
    sql = str(
        query.compile(
            dialect=oracle.dialect(),
            compile_kwargs={'literal_binds': True},
        )
    ).upper()

    assert 'NR_GUIA' in sql
    assert "NR_GUIA = 'GUIA-ABC'" in sql


def test_filtro_guia_restringe_view_aos_atendimentos_da_tabela_guia():
    session = Mock()
    session.scalars.return_value = [313840, 313841]

    filtros = _resolver_filtro_guia(session, {'nr_guia': '363150'})

    assert filtros == {
        'guia_resolvida': '363150',
        'cd_atendimento': (313840, 313841),
    }
    consulta, parametros = session.scalars.call_args.args
    assert 'FROM dbamv.guia' in str(consulta)
    assert parametros == {'nr_guia': '363150'}

    query = _aplicar_filtros_conta_atendimento(
        select(ModelContaAtendimento.cd_paciente),
        filtros,
    )
    sql = str(
        query.compile(
            dialect=oracle.dialect(),
            compile_kwargs={'literal_binds': True},
        )
    ).upper()

    assert 'CD_ATENDIMENTO IN (313840, 313841)' in sql
    assert 'NR_GUIA =' not in sql


def test_filtro_guia_descarta_outras_guias_do_mesmo_atendimento():
    guia_correta = Mock(nr_guia='363150')
    outra_guia = Mock(nr_guia='999999')

    assert _filtrar_linhas_por_guia(
        [guia_correta, outra_guia],
        '363150',
    ) == [guia_correta]


def test_filtro_processo_resolve_tratativas_em_identidades_exatas():
    session = Mock()
    session.execute.return_value.all.return_value = [
        (18289, 313840, 23475, 51),
        (18289, 313840, 23475, 52),
    ]

    filtros = _resolver_filtro_processo(
        session,
        {'processo': ' P239088/2026 ', 'nm_convenio': 'IPM'},
    )

    assert filtros == {
        'nm_convenio': 'IPM',
        'identidades_processo': (
            (18289, 313840, 23475, 51),
            (18289, 313840, 23475, 52),
        ),
    }
    sql_postgres = str(session.execute.call_args.args[0]).lower()
    assert 'processo_controle_fatura_gab' in sql_postgres
    assert 'origem_registro' in sql_postgres
    assert 'dt_recurso is not null' in sql_postgres


def test_filtro_processo_aplica_itens_exatos_na_view_oracle():
    query = _aplicar_filtros_conta_atendimento(
        select(ModelContaAtendimento.cd_paciente),
        {
            'identidades_processo': (
                (18289, 313840, 23475, 51),
                (18289, 313840, 23475, 52),
            )
        },
    )
    sql = str(query.compile(
        dialect=oracle.dialect(),
        compile_kwargs={'literal_binds': True},
    )).upper()

    assert 'CD_REMESSA = 18289' in sql
    assert 'CD_ATENDIMENTO = 313840' in sql
    assert 'CD_REG = 23475' in sql
    assert 'CD_LANCAMENTO = 51' in sql
    assert 'CD_LANCAMENTO = 52' in sql
def test_criar_glosa_ignora_sn_ativo_do_payload(cliente, token_teste):
    payload = registro_glosa_payload(sn_ativo='not')

    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.CREATED
    assert response.json()['sn_ativo'] == 'true'

    response = cliente.get(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        params={'cd_reg': payload['conta']},
    )

    assert response.status_code == HTTPStatus.OK
    assert len(response.json()['glosas']) == 1
    assert response.json()['glosas'][0]['sn_ativo'] == 'true'


def test_registro_triagem_preserva_contrato_dos_indicadores(
    session,
    usuario_teste,
):
    registro = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload()),
        usuario_teste,
        session,
    )

    assert registro.origem_registro == 'triagem'
    assert registro.status_tratativa == 'recurso'
    assert registro.valor_indicador == Decimal('12.31')


def test_lote_opcional_e_persistido_no_registro(session, usuario_teste):
    registro = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(numero_lote='  LOTE-MAIDA-42  ')
        ),
        usuario_teste,
        session,
    )

    assert registro.numero_lote == 'LOTE-MAIDA-42'
    assert RegistroGlosaCreate(
        **registro_glosa_payload(numero_lote='  ')
    ).numero_lote is None


def test_pdf_da_triagem_usa_mesmo_gerador_e_inclui_lote(
    session,
    usuario_teste,
    monkeypatch,
):
    registro = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                convenio='ISSEC',
                numero_lote='LOTE-MAIDA-42',
                processo_controle_fatura_gab='PROC-TRIAGEM/2026',
            )
        ),
        usuario_teste,
        session,
    )
    cards_recebidos = []

    cabecalho = {}

    def gerar_pdf_fake(cards, **kwargs):
        cards_recebidos.extend(cards)
        cabecalho.update(kwargs)
        return b'%PDF-1.7\ntriagem'

    monkeypatch.setattr(
        'app_prontocardio.routers.app_glosas.gerar_pdf_recurso_glosa',
        gerar_pdf_fake,
    )

    response = gerar_pdf_recurso_triagem(
        usuario_atual=usuario_teste,
        session=session,
        processo_original=' proc-triagem/2026 ',
        download=False,
    )

    item = cards_recebidos[0]['pacientes'][0]['itens'][0]
    assert cards_recebidos[0]['convenio'] == 'ISSEC'
    assert item['nm_convenio'] == 'ISSEC'
    assert item['conta'] == registro.conta
    assert item['registro_recusa'].id == registro.id
    assert item['numero_lote'] == 'LOTE-MAIDA-42'
    assert cabecalho['cnpj_prestador'] == '08.711.085/0001-28'
    assert cabecalho['contato'].startswith(usuario_teste.nome)
    assert usuario_teste.email in cabecalho['contato']
    assert 'Maria' not in cabecalho['contato']
    assert response.body == b'%PDF-1.7\ntriagem'
    assert response.headers['content-disposition'] == (
        'inline; filename="recurso-glosa-proc-triagem-2026.pdf"'
    )


def test_pdf_da_triagem_consolida_processos_do_mesmo_paciente(
    session,
    usuario_teste,
    monkeypatch,
):
    for conta, processo, codigo_paciente in (
        (101, 'PROC-1/2026', 77),
        (102, 'PROC-2/2026', 77),
        (103, 'PROC-2/2026', 88),
    ):
        registrar_glosa(
            RegistroGlosaCreate(
                **registro_glosa_payload(
                    codigo_paciente=codigo_paciente,
                    conta=conta,
                    cd_lancamento=conta,
                    processo_controle_fatura_gab=processo,
                )
            ),
            usuario_teste,
            session,
        )

    cards_recebidos = []

    def gerar_pdf_fake(cards, **kwargs):
        cards_recebidos.extend(cards)
        return b'%PDF-1.7\npaciente'

    monkeypatch.setattr(
        'app_prontocardio.routers.app_glosas.gerar_pdf_recurso_glosa',
        gerar_pdf_fake,
    )

    response = gerar_pdf_recurso_triagem(
        usuario_atual=usuario_teste,
        session=session,
        processos_originais=['PROC-1/2026', 'PROC-2/2026'],
        codigo_paciente=77,
        download=False,
    )

    processos = [
        card['processo']['numero_processo']
        for card in cards_recebidos
    ]
    itens = [
        item
        for card in cards_recebidos
        for paciente in card['pacientes']
        for item in paciente['itens']
    ]
    assert processos == ['PROC-1/2026', 'PROC-2/2026']
    assert {item['conta'] for item in itens} == {101, 102}
    assert response.body == b'%PDF-1.7\npaciente'
    assert response.headers['content-disposition'] == (
        'inline; filename="recurso-glosa-paciente-77.pdf"'
    )


@pytest.mark.parametrize('sn_glosado', ['true', 'not'])
def test_desfazer_tratativa_independente_volta_item_para_pendente(
    session,
    usuario_teste,
    sn_glosado,
):
    registro = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                sn_glosado=sn_glosado,
                descricao_item='CLORIDRATO DE DEXMEDETOMIDINA',
            )
        ),
        usuario_teste,
        session,
    )
    registro.descricao_recurso_agrupada = 'justificativa recurso'
    registro.descricao_acato_agrupada = 'justificativa acato'
    registro.descricao_glosa_agrupada = 'justificativa'
    session.commit()

    response = deletar_glosa(registro.id, usuario_teste, session)
    session.refresh(registro)

    assert response == {'message': 'Registro de glosa desfeito!'}
    assert registro.sn_ativo == 'true'
    assert registro.sn_glosado == 'true'
    assert registro.status_tratativa == 'pendente'
    assert registro.processo_recurso is None
    assert registro.qtd_recursado is None
    assert registro.valor_recursado is None
    assert registro.dt_recurso is None
    assert registro.descricao_glosa_agrupada is None
    assert registro.descricao_glosa == (
        'CLORIDRATO DE DEXMEDETOMIDINA. Pendente de tratativa.'
    )
    # Identificação do item e do processo original permanecem.
    assert registro.processo_controle_fatura_gab == 'xptou xptou'
    assert registro.motivo_glosa == '1008'
    assert registro.valor == Decimal('103.45')
    # No Follow-Up o item volta a aparecer com o valor integralmente pendente.
    item = _item_follow_up_glosa([registro], {}, {})
    assert item['valor_total_tratado'] == Decimal('0.00')
    assert item['valor_pendente'] == Decimal('103.45')
    if sn_glosado == 'true':
        assert registro.descricao_recurso_agrupada is None
        assert registro.descricao_acato_agrupada == 'justificativa acato'
    else:
        assert registro.descricao_acato_agrupada is None
        assert registro.descricao_recurso_agrupada == 'justificativa recurso'


def test_item_desfeito_pode_ser_recursado_novamente_no_mesmo_registro(
    session,
    usuario_teste,
):
    registro = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload()),
        usuario_teste,
        session,
    )
    deletar_glosa(registro.id, usuario_teste, session)

    novo = editar_glosa(
        registro.id,
        RegistroGlosaCreate(
            **registro_glosa_payload(processo_recurso='2600044786')
        ),
        usuario_teste,
        session,
    )

    assert novo.id == registro.id
    assert novo.sn_ativo == 'true'
    assert novo.status_tratativa == 'recurso'
    assert novo.processo_recurso == '2600044786'


def test_desfazer_item_ja_pendente_mantem_exclusao_logica(
    session,
    usuario_teste,
):
    registro = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload()),
        usuario_teste,
        session,
    )
    deletar_glosa(registro.id, usuario_teste, session)

    deletar_glosa(registro.id, usuario_teste, session)
    session.refresh(registro)

    assert registro.sn_ativo == 'not'


def test_desfazer_com_outra_tratativa_ativa_do_item_inativa_registro(
    session,
    usuario_teste,
):
    recurso = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(qtd_glosada='1', valor_glosado='60.00')
        ),
        usuario_teste,
        session,
    )
    acato = editar_glosa(
        recurso.id,
        RegistroGlosaCreate(
            **registro_glosa_payload(
                sn_glosado='not',
                processo_recurso=None,
                qtd_glosada='1',
                valor_glosado='43.45',
            )
        ),
        usuario_teste,
        session,
    )

    deletar_glosa(acato.id, usuario_teste, session)
    session.refresh(acato)
    session.refresh(recurso)

    assert acato.sn_ativo == 'not'
    assert recurso.sn_ativo == 'true'
    assert recurso.status_tratativa == 'recurso'


def test_desfazer_tratativa_independente_com_recebimento_e_bloqueado(
    session,
    usuario_teste,
):
    registro = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload()),
        usuario_teste,
        session,
    )
    registro.valor_recebido = Decimal('10.00')
    session.commit()

    with pytest.raises(HTTPException, match='recebimento registrado'):
        deletar_glosa(registro.id, usuario_teste, session)
    session.refresh(registro)

    assert registro.sn_ativo == 'true'
    assert registro.status_tratativa == 'recurso'


def _tratativa(session, usuario_teste, conta, sn_glosado='true'):
    return registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                conta=conta,
                sn_glosado=sn_glosado,
                processo_recurso='P-1' if sn_glosado == 'true' else None,
            )
        ),
        usuario_teste,
        session,
    )


def test_excluir_todos_os_recursos_do_atendimento(session, usuario_teste):
    recursos = [
        _tratativa(session, usuario_teste, conta) for conta in (501, 502)
    ]
    acato = _tratativa(session, usuario_teste, 503, sn_glosado='not')

    resposta = excluir_tratativas_em_lote(
        ExclusaoTratativasLote(
            ids=[r.id for r in recursos] + [recursos[0].id], tipo='recurso'
        ),
        usuario_teste,
        session,
    )

    assert resposta == {'tipo': 'recurso', 'excluidos': 2}
    for registro in [*recursos, acato]:
        session.refresh(registro)
    # Mesma regra da exclusão individual: o item volta a pendente.
    assert {r.status_tratativa for r in recursos} == {'pendente'}
    assert {r.sn_ativo for r in recursos} == {'true'}
    assert acato.status_tratativa == 'acato'


def test_excluir_em_lote_recusa_outro_tipo_e_nao_altera_nada(
    session, usuario_teste
):
    recurso = _tratativa(session, usuario_teste, 601)
    acato = _tratativa(session, usuario_teste, 602, sn_glosado='not')

    with pytest.raises(HTTPException) as erro:
        excluir_tratativas_em_lote(
            ExclusaoTratativasLote(ids=[recurso.id, acato.id], tipo='recurso'),
            usuario_teste,
            session,
        )
    assert erro.value.status_code == HTTPStatus.CONFLICT
    with pytest.raises(HTTPException) as erro:
        excluir_tratativas_em_lote(
            ExclusaoTratativasLote(ids=[recurso.id, 999999], tipo='recurso'),
            usuario_teste,
            session,
        )
    assert erro.value.status_code == HTTPStatus.NOT_FOUND
    session.refresh(recurso)
    assert recurso.status_tratativa == 'recurso'


def test_excluir_em_lote_e_tudo_ou_nada(session, usuario_teste):
    livre = _tratativa(session, usuario_teste, 701)
    recebido = _tratativa(session, usuario_teste, 702)
    recebido.valor_recebido = Decimal('10.00')
    session.commit()

    with pytest.raises(HTTPException, match='recebimento registrado'):
        excluir_tratativas_em_lote(
            ExclusaoTratativasLote(
                ids=[livre.id, recebido.id], tipo='recurso'
            ),
            usuario_teste,
            session,
        )
    session.rollback()
    session.refresh(livre)
    assert livre.status_tratativa == 'recurso'


def test_filtra_glosas_de_convenio_desabilitado(session):
    payload = RegistroGlosaCreate(**registro_glosa_payload())
    registro = RegistroGlosa(
        **payload.model_dump(exclude={'demonstrativo_id_registro'}),
        sn_ativo='true',
    )
    prazo = PrazoRecursoConvenio(
        cd_convenio=20,
        convenio='CASSI',
        dias_para_recurso=10,
        habilitado=False,
    )
    registro.data_criacao = datetime.now()
    prazo.data_atualizacao = datetime.now()
    session.add_all([registro, prazo])
    session.commit()

    response = consultar_glosas_registradas(
        usuario_atual=None,
        campos_pesquisados=FilterSearch(cd_reg=333709),
        session=session,
        tp_atendimento=None,
        incluir_inativos=False,
    )
    assert response['glosas'] == []


def test_filtra_glosas_registradas_por_guia_exata(session, usuario_teste):
    registro_encontrado = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(guia='GUIA-ABC-123')
        ),
        usuario_teste,
        session,
    )
    registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                conta=333710,
                guia='OUTRA-GUIA',
            )
        ),
        usuario_teste,
        session,
    )

    response = consultar_glosas_registradas(
        usuario_atual=None,
        campos_pesquisados=FilterSearch(nr_guia='GUIA-ABC-123'),
        session=session,
        tp_atendimento=None,
        incluir_inativos=False,
    )

    assert [registro.id for registro in response['glosas']] == [
        registro_encontrado.id
    ]


def test_convenio_habilitado_por_padrao(session):
    prazo = PrazoRecursoConvenio(
        cd_convenio=20,
        convenio='CASSI',
        dias_para_recurso=5,
    )
    prazo.data_atualizacao = datetime.now()
    session.add(prazo)
    session.commit()

    response = salvar_prazos_recurso_convenio(
        payload=[
            PrazoRecursoConvenioInput(
                cd_convenio=20,
                convenio='CASSI',
                dias_para_recurso=10,
            )
        ],
        usuario_atual=None,
        session=session,
    )

    assert response['convenios'][0]['habilitado'] is True


def test_endpoint_convenios_retorna_apenas_habilitados(session):
    prazo = PrazoRecursoConvenio(
        cd_convenio=20,
        convenio='CASSI',
        dias_para_recurso=10,
        habilitado=False,
    )
    prazo.data_atualizacao = datetime.now()
    session.add(prazo)
    session.commit()

    class OracleResult:
        @staticmethod
        def all():
            return [(20, 'CASSI'), (21, 'UNIMED')]

    class OracleSession:
        @staticmethod
        def execute(_query):
            return OracleResult()

    response = consultar_convenios(
        usuario_atual=None,
        session_postgres=session,
        session_oracle=OracleSession(),
    )

    assert response == {
        'convenios': [{'cd_convenio': 21, 'nm_convenio': 'UNIMED'}]
    }


def test_rejeita_glosa_sem_dados_obrigatorios(cliente, token_teste):
    payload = registro_glosa_payload(
        processo_controle_fatura_gab='',
        processo_recurso='',
        motivo_glosa='',
        dt_pagamento=None,
        dt_recurso=None,
        qtd_glosada=None,
        valor_glosado=None,
    )

    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=payload,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_acato_aceita_campos_exclusivos_do_recurso_vazios(
    session,
    usuario_teste,
):
    payload = registro_glosa_payload(
        sn_glosado='not',
        processo_recurso=None,
        qtd_glosada=None,
        valor_glosado=None,
    )

    registro = registrar_glosa(
        RegistroGlosaCreate(**payload),
        usuario_teste,
        session,
    )

    assert registro.status_tratativa == 'acato'
    assert registro.processo_recurso is None
    assert registro.qtd_recursado is None
    assert registro.valor_recursado is None


def test_recurso_aceita_processo_vazio(session, usuario_teste):
    payload = registro_glosa_payload(
        processo_recurso=None,
    )

    registro = registrar_glosa(
        RegistroGlosaCreate(**payload),
        usuario_teste,
        session,
    )

    assert registro.processo_recurso is None
    assert registro.status_tratativa == 'recurso'


@pytest.mark.parametrize('campo', ['qtd_glosada', 'valor_glosado'])
def test_recurso_continua_exigindo_quantidade_e_valor(campo):
    payload = registro_glosa_payload(
        processo_recurso=None,
        **{campo: None},
    )

    with pytest.raises(ValueError, match='Informe quantidade e valor'):
        RegistroGlosaCreate(**payload)


def test_recurso_e_acato_coexistem_respeitando_limites_do_item(
    session,
    usuario_teste,
):
    recurso = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                qtd_glosada='1',
                valor_glosado='60.00',
            )
        ),
        usuario_teste,
        session,
    )
    payload_acato = RegistroGlosaCreate(
        **registro_glosa_payload(
            sn_glosado='not',
            processo_recurso=None,
            qtd_glosada='1',
            valor_glosado='43.45',
        )
    )

    acato = editar_glosa(
        recurso.id,
        payload_acato,
        usuario_teste,
        session,
    )
    session.refresh(recurso)

    assert acato.id != recurso.id
    assert recurso.status_tratativa == 'recurso'
    assert recurso.valor_recursado == Decimal('60.00')
    assert acato.status_tratativa == 'acato'
    assert acato.valor_recursado == Decimal('43.45')

    with pytest.raises(HTTPException, match='soma das quantidades'):
        editar_glosa(
            acato.id,
            RegistroGlosaCreate(
                **registro_glosa_payload(
                    sn_glosado='not',
                    processo_recurso=None,
                    qtd_glosada='2',
                    valor_glosado='43.45',
                )
            ),
            usuario_teste,
            session,
        )

    with pytest.raises(HTTPException, match='soma dos valores'):
        editar_glosa(
            acato.id,
            RegistroGlosaCreate(
                **registro_glosa_payload(
                    sn_glosado='not',
                    processo_recurso=None,
                    qtd_glosada='1',
                    valor_glosado='43.46',
                )
            ),
            usuario_teste,
            session,
        )


def test_vinculo_da_linha_do_demonstrativo_migra_de_forma_idempotente(
    session,
    usuario_teste,
):
    origem = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload(cd_lancamento=51)),
        usuario_teste,
        session,
    )
    origem.processo_recurso = None
    origem.qtd_recursado = None
    origem.valor_recursado = None
    origem.dt_recurso = None
    vinculo = RegistroGlosaDemonstrativoIpm(
        id_registro='linha-demonstrativo-30348',
        registro_glosa_id=origem.id,
        criterio_correspondencia='teste',
    )
    vinculo.data_importacao = datetime(2026, 6, 10, 10, 0)
    outro_vinculo = RegistroGlosaDemonstrativoIpm(
        id_registro='linha-demonstrativo-91-04',
        registro_glosa_id=origem.id,
        criterio_correspondencia='teste',
    )
    outro_vinculo.data_importacao = datetime(2026, 6, 10, 10, 0)
    session.add_all([vinculo, outro_vinculo])
    session.commit()

    payload = RegistroGlosaCreate(
        **registro_glosa_payload(
            cd_lancamento=51,
            demonstrativo_id_registro=vinculo.id_registro,
        )
    )
    tratativa = editar_glosa(
        origem.id,
        payload,
        usuario_teste,
        session,
    )
    mesma_tratativa = editar_glosa(
        tratativa.id,
        payload,
        usuario_teste,
        session,
    )
    session.refresh(vinculo)
    session.refresh(outro_vinculo)

    assert tratativa.id != origem.id
    assert mesma_tratativa.id == tratativa.id
    assert vinculo.registro_glosa_id == tratativa.id
    assert outro_vinculo.registro_glosa_id == origem.id


def _glosa_sem_tratativa(session, usuario, cd_lancamento):
    registro = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(cd_lancamento=cd_lancamento)
        ),
        usuario,
        session,
    )
    registro.processo_recurso = None
    registro.qtd_recursado = None
    registro.valor_recursado = None
    registro.dt_recurso = None
    return registro


def _linha_do_demonstrativo(session, id_registro, registro):
    linha = RegistroGlosaDemonstrativoIpm(
        id_registro=id_registro,
        registro_glosa_id=registro.id,
        criterio_correspondencia='teste',
    )
    linha.data_importacao = datetime(2026, 6, 10, 10, 0)
    session.add(linha)
    session.commit()
    return linha


def test_linha_presa_a_glosa_de_outro_lancamento_da_conta_migra(
    session,
    usuario_teste,
):
    # Mesmo item glosado em dois dias: um lançamento por dia no MV, mas a
    # importação ligou a linha do 2º dia à glosa do 1º lançamento.
    dia_1 = _glosa_sem_tratativa(session, usuario_teste, 51)
    dia_2 = _glosa_sem_tratativa(session, usuario_teste, 52)
    linha = _linha_do_demonstrativo(session, 'linha-dia-2', dia_1)

    recurso = editar_glosa(
        dia_2.id,
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=52,
                demonstrativo_id_registro=linha.id_registro,
            )
        ),
        usuario_teste,
        session,
    )

    session.refresh(linha)
    assert recurso.cd_lancamento == dia_2.cd_lancamento
    assert linha.registro_glosa_id == recurso.id
    assert dia_1.valor_recursado is None


def test_post_de_linha_presa_a_outro_lancamento_migra_o_vinculo(
    session,
    usuario_teste,
):
    dia_1 = _glosa_sem_tratativa(session, usuario_teste, 51)
    linha = _linha_do_demonstrativo(session, 'linha-dia-3', dia_1)

    recurso = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=53,
                demonstrativo_id_registro=linha.id_registro,
            )
        ),
        usuario_teste,
        session,
    )

    session.refresh(linha)
    assert linha.registro_glosa_id == recurso.id


def test_linha_presa_a_glosa_original_do_mesmo_lancamento_vai_ao_recurso(
    session,
    usuario_teste,
):
    # Conta 24829 (IPM): as linhas dos vários dias do medicamento ficaram na
    # glosa original de um lançamento que já tem recurso. Registrar o recurso
    # numa dessas linhas reaproveita o recurso do lançamento e leva a linha.
    original = _glosa_sem_tratativa(session, usuario_teste, 51)
    linha = _linha_do_demonstrativo(
        session, 'linha-mesmo-lancamento', original
    )
    outra = _linha_do_demonstrativo(session, 'linha-outro-dia', original)
    recurso = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload(cd_lancamento=51)),
        usuario_teste,
        session,
    )
    assert recurso.id != original.id

    gravado = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                demonstrativo_id_registro=linha.id_registro,
            )
        ),
        usuario_teste,
        session,
    )

    session.refresh(linha)
    session.refresh(outra)
    assert gravado.id == recurso.id
    assert linha.registro_glosa_id == recurso.id
    assert outra.registro_glosa_id == original.id
    assert original.valor_recursado is None


def test_linha_de_glosa_ja_tratada_em_outro_lancamento_nao_migra(
    session,
    usuario_teste,
):
    tratada = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload(cd_lancamento=51)),
        usuario_teste,
        session,
    )
    dia_2 = _glosa_sem_tratativa(session, usuario_teste, 52)
    linha = _linha_do_demonstrativo(session, 'linha-tratada', tratada)

    with pytest.raises(HTTPException, match='nao pertence ao item'):
        editar_glosa(
            dia_2.id,
            RegistroGlosaCreate(
                **registro_glosa_payload(
                    cd_lancamento=52,
                    demonstrativo_id_registro=linha.id_registro,
                )
            ),
            usuario_teste,
            session,
        )
    session.rollback()
    session.refresh(linha)
    assert linha.registro_glosa_id == tratada.id


def test_linha_de_outra_conta_continua_recusada(session, usuario_teste):
    outra_conta = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(cd_lancamento=51, conta=999)
        ),
        usuario_teste,
        session,
    )
    outra_conta.valor_recursado = None
    dia_2 = _glosa_sem_tratativa(session, usuario_teste, 52)
    linha = _linha_do_demonstrativo(session, 'linha-outra-conta', outra_conta)

    with pytest.raises(HTTPException, match='nao pertence ao item'):
        editar_glosa(
            dia_2.id,
            RegistroGlosaCreate(
                **registro_glosa_payload(
                    cd_lancamento=52,
                    demonstrativo_id_registro=linha.id_registro,
                )
            ),
            usuario_teste,
            session,
        )


def test_tratativas_de_linhas_duplicadas_nao_somam_quantidades(
    session,
    usuario_teste,
):
    origem = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                valor='394.52',
            )
        ),
        usuario_teste,
        session,
    )
    origem.processo_recurso = None
    origem.qtd_recursado = None
    origem.valor_recursado = None
    origem.dt_recurso = None
    linha_303 = RegistroGlosaDemonstrativoIpm(
        id_registro='linha-demonstrativo-30348',
        registro_glosa_id=origem.id,
        criterio_correspondencia='teste',
    )
    linha_303.data_importacao = datetime(2026, 6, 10, 10, 0)
    linha_91 = RegistroGlosaDemonstrativoIpm(
        id_registro='linha-demonstrativo-91-04',
        registro_glosa_id=origem.id,
        criterio_correspondencia='teste',
    )
    linha_91.data_importacao = datetime(2026, 6, 10, 10, 0)
    session.add_all([linha_303, linha_91])
    session.commit()

    tratativa_303 = editar_glosa(
        origem.id,
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                qtd_glosada='1',
                valor='394.52',
                valor_glosado='303.48',
                demonstrativo_id_registro=linha_303.id_registro,
            )
        ),
        usuario_teste,
        session,
    )
    tratativa_91 = editar_glosa(
        origem.id,
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                qtd_glosada='1',
                valor='394.52',
                valor_glosado='91.04',
                demonstrativo_id_registro=linha_91.id_registro,
            )
        ),
        usuario_teste,
        session,
    )

    assert tratativa_303.id != tratativa_91.id
    assert tratativa_303.valor_recursado == Decimal('303.48')
    assert tratativa_91.valor_recursado == Decimal('91.04')
    assert linha_303.registro_glosa_id == tratativa_303.id
    assert linha_91.registro_glosa_id == tratativa_91.id


def test_nova_tratativa_isola_e_migra_linha_do_demonstrativo(
    session,
    usuario_teste,
):
    origem = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                valor='394.52',
            )
        ),
        usuario_teste,
        session,
    )
    origem.processo_recurso = None
    origem.qtd_recursado = None
    origem.valor_recursado = None
    origem.dt_recurso = None
    outra_tratativa = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                qtd_glosada='1',
                valor='394.52',
                valor_glosado='303.48',
            )
        ),
        usuario_teste,
        session,
    )
    linha = RegistroGlosaDemonstrativoIpm(
        id_registro='linha-pendente-91-04',
        registro_glosa_id=origem.id,
        criterio_correspondencia='teste',
    )
    linha.data_importacao = datetime(2026, 6, 10, 10, 0)
    session.add(linha)
    session.commit()

    tratativa = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                qtd_glosada='1',
                valor='394.52',
                valor_glosado='91.04',
                demonstrativo_id_registro=linha.id_registro,
            )
        ),
        usuario_teste,
        session,
    )

    session.refresh(linha)
    assert outra_tratativa.valor_recursado == Decimal('303.48')
    assert tratativa.valor_recursado == Decimal('91.04')
    assert linha.registro_glosa_id == tratativa.id


def test_post_repetido_da_mesma_linha_atualiza_sem_somar_quantidade(
    session,
    usuario_teste,
):
    existente = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                qtd_glosada='1',
                valor='303.48',
                valor_glosado='303.48',
            )
        ),
        usuario_teste,
        session,
    )
    linha = RegistroGlosaDemonstrativoIpm(
        id_registro='linha-ja-tratada-303-48',
        registro_glosa_id=existente.id,
        criterio_correspondencia='teste',
    )
    linha.data_importacao = datetime(2026, 6, 10, 10, 0)
    session.add(linha)
    session.commit()

    atualizado = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_lancamento=51,
                qtd_registro='1',
                qtd_glosada='1',
                valor='303.48',
                valor_glosado='303.48',
                descricao_glosa='descricao atualizada',
                demonstrativo_id_registro=linha.id_registro,
            )
        ),
        usuario_teste,
        session,
    )

    assert atualizado.id == existente.id
    assert atualizado.descricao_glosa == 'descricao atualizada'


def test_salva_descricoes_agrupadas_separadas_por_tipo(
    session,
    usuario_teste,
):
    recurso_um = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(conta=101, cd_lancamento=1)
        ),
        usuario_teste,
        session,
    )
    recurso_dois = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(conta=102, cd_lancamento=2)
        ),
        usuario_teste,
        session,
    )
    acato = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                conta=103,
                cd_lancamento=3,
                sn_glosado='not',
            )
        ),
        usuario_teste,
        session,
    )

    response_recursos = salvar_descricoes_agrupadas_glosa(
        RegistroGlosaDescricaoAgrupadaUpdate(
            recursos_ids=[recurso_um.id, recurso_dois.id],
            descricao_recurso='Fundamentação única dos recursos',
        ),
        usuario_teste,
        session,
    )
    response_acato = salvar_descricoes_agrupadas_glosa(
        RegistroGlosaDescricaoAgrupadaUpdate(
            acatos_ids=[acato.id],
            descricao_acato='Fundamentação específica do acato',
        ),
        usuario_teste,
        session,
    )
    session.refresh(recurso_um)
    session.refresh(recurso_dois)
    session.refresh(acato)

    assert response_recursos == {
        'recursos_atualizados': [recurso_um.id, recurso_dois.id],
        'acatos_atualizados': [],
    }
    assert response_acato == {
        'recursos_atualizados': [],
        'acatos_atualizados': [acato.id],
    }
    assert recurso_um.descricao_glosa_agrupada == (
        'Fundamentação única dos recursos'
    )
    assert recurso_um.descricao_recurso_agrupada == (
        'Fundamentação única dos recursos'
    )
    assert recurso_dois.descricao_glosa_agrupada == (
        'Fundamentação única dos recursos'
    )
    assert recurso_dois.descricao_recurso_agrupada == (
        'Fundamentação única dos recursos'
    )
    assert acato.descricao_glosa_agrupada == (
        'Fundamentação específica do acato'
    )
    assert acato.descricao_acato_agrupada == (
        'Fundamentação específica do acato'
    )
    assert recurso_um.descricao_glosa == 'descricao da glosa'


def test_rejeita_item_sem_tratativa_na_descricao_agrupada(
    session,
    usuario_teste,
):
    registro = registrar_glosa(
        RegistroGlosaCreate(**registro_glosa_payload()),
        usuario_teste,
        session,
    )
    registro.dt_recurso = None
    registro.qtd_recursado = None
    registro.valor_recursado = None
    registro.descricao_glosa_agrupada = None
    session.commit()

    with pytest.raises(HTTPException, match='mesmo tipo'):
        salvar_descricoes_agrupadas_glosa(
            RegistroGlosaDescricaoAgrupadaUpdate(
                recursos_ids=[registro.id],
                descricao_recurso='Descrição futura do recurso',
            ),
            usuario_teste,
            session,
        )


def test_descricao_agrupada_exige_texto_do_tipo_selecionado():
    with pytest.raises(ValueError, match='descricao dos recursos'):
        RegistroGlosaDescricaoAgrupadaUpdate(
            recursos_ids=[1, 2],
            descricao_recurso=' ',
        )


def test_descricao_agrupada_rejeita_tipos_mistos():
    with pytest.raises(ValueError, match='unico tipo'):
        RegistroGlosaDescricaoAgrupadaUpdate(
            recursos_ids=[1],
            descricao_recurso='Descrição dos recursos',
            acatos_ids=[2],
            descricao_acato='Descrição dos acatos',
        )


def test_rejeita_datas_quantidade_e_valor_invalidos(cliente, token_teste):
    casos = (
        {'data_glosa': '2026-06-12', 'dt_pagamento': '2026-06-11'},
        {'dt_recurso': '2026-06-09'},
        {'data_glosa': '2999-01-01'},
        {'dt_pagamento': '2999-01-01'},
        {'dt_recurso': '2999-01-01'},
        {'qtd_glosada': '3'},
        {'valor_glosado': '103.46'},
    )

    for override in casos:
        response = cliente.post(
            '/app_glosas/glosas',
            headers={'Authorization': f'Bearer {token_teste}'},
            json=registro_glosa_payload(**override),
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_registra_recebimento_com_qtd_recebida(cliente, token_teste):
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=registro_glosa_payload(qtd_glosada='2', valor_glosado='12.31'),
    )
    assert response.status_code == HTTPStatus.CREATED

    response = cliente.patch(
        f'/app_glosas/glosas/{response.json()["id"]}/recebimento',
        headers={'Authorization': f'Bearer {token_teste}'},
        json={
            'dt_recebimento': '2026-06-20',
            'valor_recebido': '12.31',
            'qtd_recebida': '2',
            'observacao_recebimento': 'Recebido integralmente',
        },
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['dt_recebimento'] == '2026-06-20'
    assert response.json()['valor_recebido'] == '12.31'
    assert response.json()['qtd_recebida'] == '2.00'


def test_permite_registrar_recebimento_parcial(session, usuario_teste):
    registro = registrar_glosa(
        payload=RegistroGlosaCreate(
            **registro_glosa_payload(
                qtd_glosada='2',
                valor_glosado='12.31',
            )
        ),
        usuario_atual=usuario_teste,
        session=session,
    )
    registro = registrar_recebimento_glosa(
        glosa_id=registro.id,
        payload=RegistroGlosaRecebimentoUpdate(
            dt_recebimento=date(2026, 6, 20),
            valor_recebido=Decimal('5.00'),
            qtd_recebida=Decimal('1.00'),
            observacao_recebimento='Recebimento parcial',
        ),
        usuario_atual=usuario_teste,
        session=session,
    )

    assert registro.valor_recebido == Decimal('5.00')
    assert registro.qtd_recebida == Decimal('1.00')

    registro = registrar_recebimento_glosa(
        glosa_id=registro.id,
        payload=RegistroGlosaRecebimentoUpdate(
            dt_recebimento=date(2026, 6, 21),
            valor_recebido=Decimal('12.31'),
            qtd_recebida=Decimal('2.00'),
            observacao_recebimento='Recebimento integral acumulado',
        ),
        usuario_atual=usuario_teste,
        session=session,
    )

    assert registro.valor_recebido == Decimal('12.31')
    assert registro.qtd_recebida == Decimal('2.00')


def test_rejeita_reducao_do_recebimento_acumulado(session, usuario_teste):
    registro = registrar_glosa(
        payload=RegistroGlosaCreate(
            **registro_glosa_payload(
                qtd_glosada='2',
                valor_glosado='12.31',
            )
        ),
        usuario_atual=usuario_teste,
        session=session,
    )
    registrar_recebimento_glosa(
        glosa_id=registro.id,
        payload=RegistroGlosaRecebimentoUpdate(
            dt_recebimento=date(2026, 6, 20),
            valor_recebido=Decimal('5.00'),
            qtd_recebida=Decimal('1.00'),
        ),
        usuario_atual=usuario_teste,
        session=session,
    )

    with pytest.raises(HTTPException) as exc_info:
        registrar_recebimento_glosa(
            glosa_id=registro.id,
            payload=RegistroGlosaRecebimentoUpdate(
                dt_recebimento=date(2026, 6, 20),
                valor_recebido=Decimal('4.00'),
                qtd_recebida=Decimal('1.00'),
            ),
            usuario_atual=usuario_teste,
            session=session,
        )

    assert exc_info.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert 'acumulado' in exc_info.value.detail


@pytest.mark.parametrize(
    ('dt_recebimento', 'mensagem'),
    [
        ('2099-01-01', 'maior que a data atual'),
        ('2026-06-15', 'anterior ao recurso'),
    ],
)
def test_rejeita_data_invalida_no_recebimento(
    session,
    usuario_teste,
    dt_recebimento,
    mensagem,
):
    registro = registrar_glosa(
        payload=RegistroGlosaCreate(**registro_glosa_payload()),
        usuario_atual=usuario_teste,
        session=session,
    )

    with pytest.raises(HTTPException) as exc_info:
        registrar_recebimento_glosa(
            glosa_id=registro.id,
            payload=RegistroGlosaRecebimentoUpdate(
                dt_recebimento=date.fromisoformat(dt_recebimento),
                valor_recebido=Decimal('5.00'),
                qtd_recebida=Decimal('1.00'),
            ),
            usuario_atual=usuario_teste,
            session=session,
        )

    assert exc_info.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert mensagem in exc_info.value.detail


def test_rejeita_recebimento_em_acato(cliente, token_teste):
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=registro_glosa_payload(sn_glosado='not'),
    )
    assert response.status_code == HTTPStatus.CREATED

    response = cliente.patch(
        f'/app_glosas/glosas/{response.json()["id"]}/recebimento',
        headers={'Authorization': f'Bearer {token_teste}'},
        json={
            'dt_recebimento': '2026-06-20',
            'valor_recebido': '10.00',
            'qtd_recebida': '1',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_rejeita_valor_recebido_zero(cliente, token_teste):
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=registro_glosa_payload(),
    )
    assert response.status_code == HTTPStatus.CREATED

    response = cliente.patch(
        f'/app_glosas/glosas/{response.json()["id"]}/recebimento',
        headers={'Authorization': f'Bearer {token_teste}'},
        json={
            'dt_recebimento': '2026-06-20',
            'valor_recebido': '0',
            'qtd_recebida': '1',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_rejeita_qtd_recebida_zero(cliente, token_teste):
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=registro_glosa_payload(),
    )
    assert response.status_code == HTTPStatus.CREATED

    response = cliente.patch(
        f'/app_glosas/glosas/{response.json()["id"]}/recebimento',
        headers={'Authorization': f'Bearer {token_teste}'},
        json={
            'dt_recebimento': '2026-06-20',
            'valor_recebido': '10.00',
            'qtd_recebida': '0',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_rejeita_recebimento_maior_que_qtd_recursada(cliente, token_teste):
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=registro_glosa_payload(qtd_glosada='1'),
    )
    assert response.status_code == HTTPStatus.CREATED

    response = cliente.patch(
        f'/app_glosas/glosas/{response.json()["id"]}/recebimento',
        headers={'Authorization': f'Bearer {token_teste}'},
        json={
            'dt_recebimento': '2026-06-20',
            'valor_recebido': '10.00',
            'qtd_recebida': '2',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert 'quantidade recursada' in response.json()['detail'].lower()


def test_rejeita_recebimento_maior_que_valor_recursado(cliente, token_teste):
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=registro_glosa_payload(valor_glosado='12.31'),
    )
    assert response.status_code == HTTPStatus.CREATED

    response = cliente.patch(
        f'/app_glosas/glosas/{response.json()["id"]}/recebimento',
        headers={'Authorization': f'Bearer {token_teste}'},
        json={
            'dt_recebimento': '2026-06-20',
            'valor_recebido': '12.32',
            'qtd_recebida': '1',
        },
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert 'valor recursado' in response.json()['detail'].lower()


def test_rejeita_acato_criado_com_recebimento(cliente, token_teste):
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=registro_glosa_payload(
            sn_glosado='not',
            dt_recebimento='2026-06-20',
            valor_recebido='10.00',
            qtd_recebida='1',
        ),
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_atualizar_glosa_reativa_estado_sujo_do_payload(cliente, token_teste):
    payload = registro_glosa_payload()
    response = cliente.post(
        '/app_glosas/glosas',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=payload,
    )
    glosa_id = response.json()['id']

    update_payload = deepcopy(payload)
    update_payload['descricao_glosa'] = 'descricao atualizada'
    update_payload['sn_ativo'] = 'not'
    response = cliente.put(
        f'/app_glosas/glosas/{glosa_id}',
        headers={'Authorization': f'Bearer {token_teste}'},
        json=update_payload,
    )

    assert response.status_code == HTTPStatus.OK
    assert response.json()['descricao_glosa'] == 'descricao atualizada'
    assert response.json()['sn_ativo'] == 'true'


def test_prazos_por_convenio_guardam_empresa_do_pdf_de_recurso(
    session,
    usuario_teste,
):
    empresa = EmpresaEmissora(
        cnpj='05613278000158',
        razao_social='PRONTOCARDIO PRONTOATENDIMENTO CARDIOLOGICO LTDA',
        usuario_criacao_id=usuario_teste.id,
        usuario_atualizacao_id=usuario_teste.id,
    )
    session.add(empresa)
    prazo_existente = PrazoRecursoConvenio(
        cd_convenio=11, convenio='CAMED', dias_para_recurso=10
    )
    prazo_existente.data_atualizacao = datetime.now()
    session.add(prazo_existente)
    session.commit()

    resposta = salvar_prazos_recurso_convenio(
        [
            PrazoRecursoConvenioInput(
                cd_convenio=11,
                convenio='CAMED',
                dias_para_recurso=10,
                empresa_emissora_id=empresa.id,
            )
        ],
        usuario_teste,
        session,
    )
    assert resposta['convenios'][0]['empresa_emissora_id'] == empresa.id
    assert resposta['empresas'] == [
        {
            'id': empresa.id,
            'cnpj': '05.613.278/0001-58',
            'razao_social': 'PRONTOCARDIO PRONTOATENDIMENTO CARDIOLOGICO LTDA',
        }
    ]

    # Payload sem o campo (tela antiga) não apaga a empresa escolhida.
    salvar_prazos_recurso_convenio(
        [
            PrazoRecursoConvenioInput(
                cd_convenio=11, convenio='CAMED', dias_para_recurso=15
            )
        ],
        usuario_teste,
        session,
    )
    prazo = session.scalar(
        select(PrazoRecursoConvenio).where(
            PrazoRecursoConvenio.cd_convenio == 11  # noqa: PLR2004
        )
    )
    assert prazo.empresa_emissora_id == empresa.id

    with pytest.raises(HTTPException) as erro:
        salvar_prazos_recurso_convenio(
            [
                PrazoRecursoConvenioInput(
                    cd_convenio=11,
                    convenio='CAMED',
                    dias_para_recurso=15,
                    empresa_emissora_id=999999,
                )
            ],
            usuario_teste,
            session,
        )
    assert erro.value.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_pdf_da_triagem_usa_cnpj_configurado_para_o_convenio(
    session,
    usuario_teste,
    monkeypatch,
):
    empresa = EmpresaEmissora(
        cnpj='05613278000158',
        razao_social='PRONTOCARDIO PRONTOATENDIMENTO CARDIOLOGICO LTDA',
        usuario_criacao_id=usuario_teste.id,
        usuario_atualizacao_id=usuario_teste.id,
    )
    session.add(empresa)
    session.commit()
    prazo = PrazoRecursoConvenio(
        cd_convenio=11,
        convenio='CAMED',
        dias_para_recurso=10,
        empresa_emissora_id=empresa.id,
    )
    prazo.data_atualizacao = datetime.now()
    session.add(prazo)
    session.commit()
    registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(
                cd_convenio=11,
                convenio='CAMED',
                processo_controle_fatura_gab='19798588',
            )
        ),
        usuario_teste,
        session,
    )
    cabecalho = {}

    def gerar_pdf_fake(cards, **kwargs):
        cabecalho.update(kwargs)
        return b'%PDF-1.7\ncamed'

    monkeypatch.setattr(
        'app_prontocardio.routers.app_glosas.gerar_pdf_recurso_glosa',
        gerar_pdf_fake,
    )

    gerar_pdf_recurso_triagem(
        usuario_atual=usuario_teste,
        session=session,
        processo_original='19798588',
        download=False,
    )

    assert cabecalho['cnpj_prestador'] == '05.613.278/0001-58'


def _tratativas_ativas_do_item(session, cd_lancamento):
    return session.scalars(
        select(RegistroGlosa).where(
            RegistroGlosa.cd_lancamento == cd_lancamento,
            RegistroGlosa.sn_ativo == 'true',
        )
    ).all()


@pytest.mark.parametrize('sn_glosado', ['true', 'not'])
def test_reenvio_identico_nao_duplica_tratativa_do_item(
    session, usuario_teste, sn_glosado
):
    dados = registro_glosa_payload(
        cd_lancamento=42,
        sn_glosado=sn_glosado,
        qtd_recursado='1',
        valor_recursado='0.94',
    )
    primeiro = registrar_glosa(
        RegistroGlosaCreate(**dados), usuario_teste, session
    )
    segundo = registrar_glosa(
        RegistroGlosaCreate(**dados), usuario_teste, session
    )

    assert segundo.id == primeiro.id
    assert len(_tratativas_ativas_do_item(session, 42)) == 1


def test_reenvio_nao_cria_terceira_copia_quando_ja_ha_duplicata(
    session, usuario_teste
):
    # Cenário de produção: duas cópias gravadas por envios simultâneos;
    # antes, um novo envio idêntico ignorava as duas e gravava a terceira.
    dados = registro_glosa_payload(
        cd_lancamento=70,
        sn_glosado='not',
        qtd_registro='4',
        qtd_recursado='1',
        valor_recursado='0.23',
    )
    copias = []
    for _ in range(2):
        copia = RegistroGlosa(
            **RegistroGlosaCreate(**dados).model_dump(
                exclude=REGISTRO_GLOSA_PAYLOAD_EXCLUDE
            ),
            sn_ativo='true',
        )
        copia.data_criacao = datetime.now()
        session.add(copia)
        session.flush()
        copias.append(copia)
    session.commit()

    resultado = registrar_glosa(
        RegistroGlosaCreate(**dados), usuario_teste, session
    )

    assert resultado.id == copias[-1].id
    assert len(_tratativas_ativas_do_item(session, 70)) == 2  # noqa: PLR2004


def test_recurso_e_acato_parciais_do_mesmo_item_continuam_permitidos(
    session, usuario_teste
):
    base = {
        'cd_lancamento': 94,
        'qtd_registro': '2',
        'qtd_recursado': '1',
        'valor_recursado': '0.47',
    }
    recurso = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(**base, sn_glosado='true')
        ),
        usuario_teste,
        session,
    )
    acato = registrar_glosa(
        RegistroGlosaCreate(
            **registro_glosa_payload(**base, sn_glosado='not')
        ),
        usuario_teste,
        session,
    )

    assert recurso.id != acato.id
    assert len(_tratativas_ativas_do_item(session, 94)) == 2  # noqa: PLR2004


def test_item_legado_sem_lancamento_mantem_comportamento(session):
    dados = registro_glosa_payload(valor_recursado='1.00')
    registro = RegistroGlosa(
        **RegistroGlosaCreate(**dados).model_dump(
            exclude=REGISTRO_GLOSA_PAYLOAD_EXCLUDE
        ),
        sn_ativo='true',
    )

    assert registro.cd_lancamento is None
    assert (
        _tratativa_identica_existente(
            session, registro, RegistroGlosaCreate(**dados)
        )
        is None
    )
