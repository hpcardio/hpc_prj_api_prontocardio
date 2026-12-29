# ruff: noqa: PLR2004, PLR0913, E501
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app_prontocardio.routers import contas_pagar_nfse as rota


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None

    def scalars(self):
        return iter(self.rows)

    def scalar_one(self):
        return self.rows[0]

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.executions = []
        self.commits = 0

    def execute(self, statement, params=None):
        self.executions.append((str(statement), params))
        return FakeResult(self.responses.pop(0) if self.responses else [])

    def commit(self):
        self.commits += 1


def _usuario(perfil='usuario', telas=(), uid=7):
    return SimpleNamespace(id=uid, nome='Ana', perfil=perfil, telas_permitidas=list(telas))


HOSPITAL = {'cd_multi_empresa': 1, 'ds_multi_empresa': 'HOSPITAL', 'cnpj': '08711085000128'}
NOTA_TI = {
    'prestador_cnpj': '11111111000111', 'prestador_razao_social': 'Software SA',
    'numero_nfse': '0000123', 'codigo_verificacao_nfse': 'ABC',
    # timestamptz no Postgres: 02:30 UTC de 11/11 ainda é 10/11 no horário do hospital.
    'data_hora': datetime(2026, 11, 11, 2, 30, tzinfo=timezone.utc), 'competencia_nfse': '2026-11-01',
    'valor_servicos': '1500.50', 'valor_liquido_nfse': '1400.00',
    'tomador_cnpj': '08.711.085/0001-28', 'tomador_razao_social': 'Hospital',
    'discriminacao': 'Licença',
    'situacao_xml': None, 'situacao_portal': 'NORMAL', 'situacao_consultada_em': None,
}
NOTA_NOVA = {**NOTA_TI, 'prestador_cnpj': '22222222000122', 'numero_nfse': '9'}
NOTA_LANCADA = {**NOTA_TI, 'prestador_cnpj': '33333333000133', 'numero_nfse': '55'}
REGRAS = [
    {'cnpj': '11111111000111', 'cd_multi_empresa': 1, 'cd_fornecedor': 1, 'nm_fornecedor': 'Software SA',
     'cd_oficina': 2, 'ds_oficina': 'TECNOLOGIA DA INFORMACAO', 'status': 'definida', 'origem': 'historico',
     'qtd_entradas': 9, 'participacao': Decimal('1'), 'motivo': '9 de 9', 'usuario_id': 1, 'atualizado_em': None},
    {'cnpj': '33333333000133', 'cd_multi_empresa': 1, 'cd_fornecedor': 3, 'nm_fornecedor': 'Lançada',
     'cd_oficina': 2, 'ds_oficina': 'TECNOLOGIA DA INFORMACAO', 'status': 'definida', 'origem': 'historico',
     'qtd_entradas': 2, 'participacao': Decimal('1'), 'motivo': '2 de 2', 'usuario_id': 1, 'atualizado_em': None},
]
LANCADAS_MV = [
    {'cnpj': '33333333000133', 'nr_documento': '055', 'cd_ent_serv': 900, 'cd_con_pag': 901, 'origem': 'ENT_SERV'},
]


def _sessoes(permitidas=None):
    postgres = [[True], [NOTA_TI, NOTA_NOVA, NOTA_LANCADA], REGRAS]
    if permitidas is not None:
        postgres.append(permitidas)
    return FakeSession(postgres), FakeSession([LANCADAS_MV, [HOSPITAL]])


def test_acesso_fila_exige_tela_ou_gestao():
    with pytest.raises(HTTPException):
        rota.acesso_fila(_usuario())
    assert rota.acesso_fila(_usuario(telas=[rota.TELA_SETOR]))
    assert rota.acesso_fila(_usuario(perfil='ti'))


def test_acesso_regras_so_para_financeiro():
    with pytest.raises(HTTPException):
        rota.acesso_regras(_usuario(telas=[rota.TELA_SETOR]))
    assert rota.acesso_regras(_usuario(telas=[rota.TELA_REGRAS]))


def test_recebidas_sem_tabela_retorna_aviso():
    postgres = FakeSession([[False]])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, FakeSession([]))

    assert resposta['itens'] == []
    assert 'ainda não carregou' in resposta['aviso']


def test_gestor_ve_pendentes_a_classificar_e_lancadas():
    postgres, oracle = _sessoes()
    resposta = rota.listar_recebidas(
        _usuario(perfil='ti'), postgres, oracle, situacao='todas', desde=date(2026, 11, 1)
    )

    por_chave = {i['chave']: i for i in resposta['itens']}
    assert por_chave['11111111000111-0000123']['situacao'] == 'pendente'
    assert por_chave['11111111000111-0000123']['cd_oficina'] == 2
    assert por_chave['11111111000111-0000123']['cd_multi_empresa'] == 1
    assert por_chave['11111111000111-0000123']['valor_servicos'] == Decimal('1500.50')
    assert por_chave['11111111000111-0000123']['data_emissao'] == '2026-11-10'
    assert por_chave['22222222000122-9']['situacao'] == 'a_classificar'
    assert 'sem entradas' in por_chave['22222222000122-9']['motivo']
    # nr_documento '055' no MV casa com a NFS-e '55' (zeros à esquerda).
    assert por_chave['33333333000133-55']['situacao'] == 'lancada'
    assert por_chave['33333333000133-55']['mv']['cd_ent_serv'] == 900
    assert postgres.executions[1][1] == {'desde': '2026-11-01'}


def test_filtro_padrao_mostra_so_pendentes_agrupadas_por_oficina():
    postgres, oracle = _sessoes()
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='pendente')

    assert [i['chave'] for i in resposta['itens']] == ['11111111000111-0000123']
    # Sem a oficina no MV, o grupo usa o nome da oficina da regra.
    assert resposta['oficinas'] == [{
        'cd_setor': None, 'nm_setor': 'TECNOLOGIA DA INFORMACAO',
        'cd_oficina': 2, 'ds_oficina': 'TECNOLOGIA DA INFORMACAO',
        'oficinas': ['TECNOLOGIA DA INFORMACAO'],
        'cd_multi_empresa': 1, 'empresa': 'HOSPITAL',
        'quantidade': 1, 'valor': Decimal('1500.50'),
    }]
    assert resposta['itens'][0]['empresa'] == 'HOSPITAL'


def test_setor_ve_so_as_proprias_oficinas_e_nao_ve_a_classificar():
    postgres, oracle = _sessoes(permitidas=[5])
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='todas'
    )

    assert resposta['itens'] == []


def test_setor_da_oficina_ve_a_nota():
    postgres, oracle = _sessoes(permitidas=[2])
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='pendente'
    )

    assert [i['chave'] for i in resposta['itens']] == ['11111111000111-0000123']


def test_classificacao_manual_valida_empresa_da_oficina():
    oracle = FakeSession([[{'cd_oficina': 12, 'ds_oficina': 'CENTRAL', 'cd_setor': 68, 'cd_multi_empresa': 2}]])
    with pytest.raises(HTTPException) as erro:
        rota.classificar_fornecedor(
            1, '11.111.111/0001-11', rota.ClassificacaoInput(cd_oficina=12),
            _usuario(perfil='ti'), FakeSession([]), oracle,
        )
    assert 'outra empresa' in erro.value.detail


def test_classificacao_manual_grava_regra_manual():
    oracle = FakeSession([[{'cd_oficina': 2, 'ds_oficina': 'TI', 'cd_setor': 1, 'cd_multi_empresa': 1}]])
    postgres = FakeSession([[], REGRAS])
    regra = rota.classificar_fornecedor(
        1, '11.111.111/0001-11', rota.ClassificacaoInput(cd_oficina=2, observacao='contrato'),
        _usuario(perfil='ti'), postgres, oracle,
    )

    sql, params = postgres.executions[0]
    assert "'manual'" in sql
    assert 'ON CONFLICT (cnpj, cd_multi_empresa)' in sql
    assert params['cnpj'] == '11111111000111'
    assert params['cd_multi_empresa'] == 1
    assert params['ds_oficina'] == 'TI'
    assert 'contrato' in params['motivo']
    assert postgres.commits == 1
    assert regra['cd_oficina'] == 2


def test_recalcular_nao_sobrescreve_regras_manuais():
    historico = [{
        'cnpj': '11111111000111', 'cd_fornecedor': 1, 'nm_fornecedor': 'X', 'cd_multi_empresa': 1,
        'cd_oficina': 2, 'ds_oficina': 'TI', 'qtd': 4,
    }]
    postgres = FakeSession([])
    resultado = rota.recalcular_regras(_usuario(perfil='ti'), postgres, FakeSession([historico]))

    sql, params = postgres.executions[0]
    assert "WHERE api_prontocardio.contas_pagar_regras_oficina.origem <> 'manual'" in sql
    assert params['status'] == 'definida'
    assert resultado == {'fornecedores': 1, 'definida': 1, 'a_classificar': 0, 'meses_historico': 24}


def test_vinculo_usuario_mv_rejeita_login_ja_usado():
    oracle = FakeSession([[{'cd_usuario': 'RH000969', 'nm_usuario': 'WIARA', 'sn_ativo': 'S'}]])
    postgres = FakeSession([[99]])
    with pytest.raises(HTTPException) as erro:
        rota.vincular_usuario_mv(7, rota.UsuarioMvInput(cd_usuario_mv='rh000969'),
                                 _usuario(perfil='ti'), postgres, oracle)
    assert erro.value.status_code == 409


def test_vinculo_usuario_mv_grava_login_em_maiusculas():
    oracle = FakeSession([[{'cd_usuario': 'RH000969', 'nm_usuario': 'WIARA', 'sn_ativo': 'S'}]])
    vinculo = {'usuario_id': 7, 'cd_usuario_mv': 'RH000969', 'nm_usuario_mv': 'WIARA',
               'vinculado_por': 1, 'vinculado_em': None}
    postgres = FakeSession([[], [], [vinculo]])
    resultado = rota.vincular_usuario_mv(7, rota.UsuarioMvInput(cd_usuario_mv='rh000969'),
                                         _usuario(perfil='ti', uid=1), postgres, oracle)

    assert oracle.executions[0][1] == {'cd_usuario': 'RH000969'}
    assert postgres.executions[1][1]['cd'] == 'RH000969'
    assert resultado['cd_usuario_mv'] == 'RH000969'


def test_vinculo_usuario_mv_inexistente():
    with pytest.raises(HTTPException) as erro:
        rota.vincular_usuario_mv(7, rota.UsuarioMvInput(cd_usuario_mv='XX1'),
                                 _usuario(perfil='ti'), FakeSession([]), FakeSession([[]]))
    assert 'não existe' in erro.value.detail


def test_data_emissao_aceita_timestamptz_texto_e_nulo():
    assert rota._data_emissao(datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)) == '2026-11-17'
    assert rota._data_emissao('2026-11-05T10:00:00') == '2026-11-05'
    assert rota._data_emissao(None) is None


def test_filtro_por_data_usa_timestamp():
    assert "AT TIME ZONE 'America/Sao_Paulo')::date >= CAST(:desde AS date)" in str(rota.SQL_NFSE_RECEBIDAS)
    assert 'left(coalesce(data_hora' not in str(rota.SQL_NFSE_RECEBIDAS)


def test_nota_lancada_sem_regra_nao_entra_no_grupo_a_classificar():
    sem_regra_lancada = {**NOTA_TI, 'prestador_cnpj': '44444444000144', 'numero_nfse': '7'}
    lancadas = LANCADAS_MV + [{'cnpj': '44444444000144', 'nr_documento': '7', 'cd_ent_serv': 1,
                               'cd_con_pag': 2, 'origem': 'ENT_SERV'}]
    postgres = FakeSession([[True], [NOTA_NOVA, sem_regra_lancada], REGRAS])
    oracle = FakeSession([lancadas, [HOSPITAL]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    grupos = {g['ds_oficina']: g['quantidade'] for g in resposta['oficinas']}
    assert grupos == {rota.GRUPO_A_CLASSIFICAR: 1, rota.GRUPO_SEM_SETOR_LANCADA: 1}


def test_oficinas_homonimas_de_empresas_diferentes_ficam_separadas():
    pa = {'cd_multi_empresa': 2, 'ds_multi_empresa': 'PRONTO ATENDIMENTO', 'cnpj': '05613278000158'}
    nota_pa = {**NOTA_TI, 'prestador_cnpj': '55555555000155', 'numero_nfse': '8',
               'tomador_cnpj': '05613278000158'}
    nota_hosp = {**NOTA_TI, 'prestador_cnpj': '66666666000166', 'numero_nfse': '9'}
    regra = {**REGRAS[0], 'ds_oficina': 'CENTRAL DE RECEBIMENTO FISCAL'}
    regras = [
        {**regra, 'cnpj': '55555555000155', 'cd_multi_empresa': 2, 'cd_oficina': 12},
        {**regra, 'cnpj': '66666666000166', 'cd_multi_empresa': 1, 'cd_oficina': 5},
    ]
    postgres = FakeSession([[True], [nota_pa, nota_hosp], regras])
    oracle = FakeSession([[], [HOSPITAL, pa]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    assert [(g['ds_oficina'], g['empresa']) for g in resposta['oficinas']] == [
        ('CENTRAL DE RECEBIMENTO FISCAL', 'HOSPITAL'),
        ('CENTRAL DE RECEBIMENTO FISCAL', 'PRONTO ATENDIMENTO'),
    ]


# ------------------------------------------------------------ setor do MV

OFICINAS_MV = [
    {'cd_oficina': 1, 'ds_oficina': 'MANUTENÇÃO E INFRAESTRUTURA', 'cd_setor': 43, 'nm_setor': 'MANUTENCAO PREDIAL', 'cd_multi_empresa': 1},
    {'cd_oficina': 4, 'ds_oficina': 'OBRAS', 'cd_setor': 43, 'nm_setor': 'MANUTENCAO PREDIAL', 'cd_multi_empresa': 1},
    {'cd_oficina': 5, 'ds_oficina': 'CENTRAL DE RECEBIMENTO FISCAL', 'cd_setor': 7, 'nm_setor': 'CONTABILIDADE', 'cd_multi_empresa': 1},
    {'cd_oficina': 12, 'ds_oficina': 'CENTRAL DE RECEBIMENTO FISCAL', 'cd_setor': 68, 'nm_setor': 'CONTABILIDADE', 'cd_multi_empresa': 2},
]
PA = {'cd_multi_empresa': 2, 'ds_multi_empresa': 'PRONTO ATENDIMENTO', 'cnpj': '05613278000158'}


def _cenario_setores():
    notas = [
        {**NOTA_TI, 'prestador_cnpj': '41000000000141', 'numero_nfse': '1', 'valor_servicos': '100'},
        {**NOTA_TI, 'prestador_cnpj': '44000000000144', 'numero_nfse': '2', 'valor_servicos': '50'},
        {**NOTA_TI, 'prestador_cnpj': '55000000000155', 'numero_nfse': '3', 'valor_servicos': '10'},
        {**NOTA_TI, 'prestador_cnpj': '12000000000112', 'numero_nfse': '4', 'valor_servicos': '5',
         'tomador_cnpj': '05613278000158'},
    ]
    regras = [
        {**REGRAS[0], 'cnpj': '41000000000141', 'cd_oficina': 1, 'ds_oficina': 'MANUTENÇÃO E INFRAESTRUTURA'},
        {**REGRAS[0], 'cnpj': '44000000000144', 'cd_oficina': 4, 'ds_oficina': 'OBRAS'},
        {**REGRAS[0], 'cnpj': '55000000000155', 'cd_oficina': 5, 'ds_oficina': 'CENTRAL DE RECEBIMENTO FISCAL'},
        {**REGRAS[0], 'cnpj': '12000000000112', 'cd_multi_empresa': 2, 'cd_oficina': 12,
         'ds_oficina': 'CENTRAL DE RECEBIMENTO FISCAL'},
    ]
    return (FakeSession([[True], notas, regras]),
            FakeSession([[], [HOSPITAL, PA], OFICINAS_MV]))


def test_nota_mostra_o_setor_do_mv_da_oficina():
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), *_cenario_setores(), situacao='todas')

    por_numero = {i['numero_nfse']: i for i in resposta['itens']}
    assert (por_numero['1']['cd_setor'], por_numero['1']['nm_setor']) == (43, 'MANUTENCAO PREDIAL')
    assert (por_numero['2']['cd_setor'], por_numero['2']['nm_setor']) == (43, 'MANUTENCAO PREDIAL')
    assert por_numero['3']['nm_setor'] == 'CONTABILIDADE'
    # A oficina continua na nota: é ela que vai para a entrada de serviço no MV.
    assert (por_numero['2']['cd_oficina'], por_numero['2']['ds_oficina']) == (4, 'OBRAS')


def test_oficinas_do_mesmo_setor_ficam_no_mesmo_grupo_e_empresas_separadas():
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), *_cenario_setores(), situacao='todas')

    grupos = [(g['cd_setor'], g['nm_setor'], g['empresa'], g['quantidade'], g['valor'], g['oficinas'])
              for g in resposta['oficinas']]
    assert grupos == [
        (7, 'CONTABILIDADE', 'HOSPITAL', 1, Decimal('10'), ['CENTRAL DE RECEBIMENTO FISCAL']),
        (68, 'CONTABILIDADE', 'PRONTO ATENDIMENTO', 1, Decimal('5'), ['CENTRAL DE RECEBIMENTO FISCAL']),
        (43, 'MANUTENCAO PREDIAL', 'HOSPITAL', 2, Decimal('150'), ['MANUTENÇÃO E INFRAESTRUTURA', 'OBRAS']),
    ]


def test_filtro_por_setor_traz_todas_as_oficinas_do_setor():
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), *_cenario_setores(), situacao='todas', cd_setor=43)

    assert sorted(i['numero_nfse'] for i in resposta['itens']) == ['1', '2']


def test_filtro_por_oficina_continua_valendo():
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), *_cenario_setores(), situacao='todas', cd_oficina=4)

    assert [i['numero_nfse'] for i in resposta['itens']] == ['2']


def test_consulta_de_oficinas_traz_o_nome_do_setor():
    sql = str(rota.SQL_OFICINAS)
    assert 's.nm_setor AS nm_setor' in sql
    assert 'LEFT JOIN dbamv.setor s ON s.cd_setor = o.cd_setor' in sql


# ------------------------------------------------------------ situação no ISS


def test_status_nfse_prioriza_cancelamento_do_xml():
    assert rota.status_nfse('CANCELADA', 'NORMAL') == 'CANCELADA'
    assert rota.status_nfse(None, ' cancelada ') == 'CANCELADA'
    assert rota.status_nfse(None, None) is None
    assert rota.nfse_cancelada('SUBSTITUIDA') is True
    assert rota.nfse_cancelada('NORMAL') is False
    assert rota.nfse_cancelada(None) is False


def test_nota_cancelada_no_portal_sai_de_a_lancar_e_aparece_em_canceladas():
    cancelada = {**NOTA_TI, 'numero_nfse': '388581', 'situacao_portal': 'CANCELADA'}

    def sessoes():
        return (FakeSession([[True], [NOTA_TI, cancelada], REGRAS]),
                FakeSession([[], [HOSPITAL]]))

    pendentes = rota.listar_recebidas(_usuario(perfil='ti'), *sessoes(), desde=date(2026, 11, 1))
    assert [i['numero_nfse'] for i in pendentes['itens']] == ['0000123']
    assert pendentes['itens'][0]['status_nfse'] == 'NORMAL'

    canceladas = rota.listar_recebidas(_usuario(perfil='ti'), *sessoes(), situacao='cancelada',
                                       desde=date(2026, 11, 1))
    assert [(i['numero_nfse'], i['situacao'], i['status_nfse']) for i in canceladas['itens']] == [
        ('388581', 'cancelada', 'CANCELADA')]


def test_nota_lancada_continua_lancada_mesmo_cancelada_e_mostra_status():
    lancada_cancelada = {**NOTA_LANCADA, 'situacao_portal': 'CANCELADA'}
    postgres = FakeSession([[True], [lancada_cancelada], REGRAS])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, FakeSession([LANCADAS_MV, [HOSPITAL]]),
                                     situacao='todas')

    assert resposta['itens'][0]['situacao'] == 'lancada'
    assert resposta['itens'][0]['status_nfse'] == 'CANCELADA'


def test_nota_sem_situacao_lida_fica_pendente():
    postgres = FakeSession([[True], [{**NOTA_TI, 'situacao_portal': None}], REGRAS])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, FakeSession([[], [HOSPITAL]]))

    assert resposta['itens'][0]['status_nfse'] is None
    assert resposta['itens'][0]['situacao'] == 'pendente'


def test_fila_le_a_situacao_da_propria_fonte():
    sql = str(rota.SQL_NFSE_RECEBIDAS)
    assert 'LEFT JOIN api_prontocardio.nfse_xml_tomador_situacao' not in sql
    assert 'api_prontocardio.nfse_nacional_recebidas' in sql
    assert 'n.situacao_portal, n.situacao_consultada_em' in sql
    assert "to_regclass('api_prontocardio.nfse_nacional_recebidas')" in str(rota.SQL_TABELA_NFSE)


# ------------------------------------------------ usuário com oficina na regra do MV

def _sessoes_setor(oficinas_mv=(2,), regra=(), historico=(), perfil_gestor=False):
    """Fila de um usuário com login MV RH000938 e oficinas da regra do MV."""
    postgres = [[True], [NOTA_TI, NOTA_NOVA, NOTA_LANCADA], REGRAS]
    if not perfil_gestor:
        postgres.append([])                      # oficinas concedidas no Receita Certa
    postgres.append(['RH000938'])                # login MV vinculado
    oracle = [
        [{'cd_oficina': o} for o in oficinas_mv],                               # regra do usuário
        [{'cd_usuario': 'RH000938', 'cd_oficina': o} for o in oficinas_mv]
        + [{'cd_usuario': c, 'cd_oficina': o} for c, o in regra] if oficinas_mv else None,  # regra de todos
        LANCADAS_MV, [HOSPITAL],
        [{'cd_oficina': 2, 'ds_oficina': 'TECNOLOGIA DA INFORMACAO', 'cd_setor': 20,
          'nm_setor': 'SETOR TI', 'cd_multi_empresa': 1},
         {'cd_oficina': 9, 'ds_oficina': 'CENTRAL DE RECEBIMENTO FISCAL', 'cd_setor': 30,
          'nm_setor': 'FISCAL', 'cd_multi_empresa': 1}],                          # oficinas do MV
        list(historico),                                                        # ENT_SERV 24 meses
    ]
    return FakeSession(postgres), FakeSession([r for r in oracle if r is not None])


def _ent_serv(cnpj, numero, quem, nome, quando, valor='300.00'):
    return {'cnpj': cnpj, 'nm_fornecedor': f'Fornecedor {cnpj[:3]}', 'cd_ent_serv': 1, 'cd_con_pag': 2,
            'nr_documento': numero, 'dt_emissao': quando, 'dt_entrada': quando, 'vl_total': valor,
            'cd_usuario': quem, 'nm_usuario': nome, 'cd_multi_empresa': 1}


def test_setor_ve_pendentes_da_oficina_com_o_nome_da_oficina():
    postgres, oracle = _sessoes_setor(oficinas_mv=(2,))
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='pendente'
    )

    assert [i['chave'] for i in resposta['itens']] == ['11111111000111-0000123']
    assert resposta['itens'][0]['nm_setor'] == 'TECNOLOGIA DA INFORMACAO'  # oficina, não o setor do MV
    assert oracle.executions[0][1] == {'cd_usuario': 'RH000938'}
    assert "tp_funcao <> 'SS'" in oracle.executions[0][0]


def test_gestor_com_oficina_na_regra_ve_so_a_oficina_dele():
    postgres, oracle = _sessoes_setor(oficinas_mv=(9,), perfil_gestor=True)
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    assert resposta['itens'] == []


def test_gestor_com_oficina_na_regra_ve_todas_sem_setor_no_filtro():
    postgres, oracle = _sessoes_setor(oficinas_mv=(9,), perfil_gestor=True)
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='a_classificar')

    assert [i['chave'] for i in resposta['itens']] == ['22222222000122-9']
    item = resposta['itens'][0]
    assert item['situacao'] == 'a_classificar'
    assert item['cd_oficina'] is None
    assert 'sem entradas' in item['motivo']


def test_gestor_com_oficina_na_regra_nao_recebe_sem_setor_nas_outras_filas():
    postgres, oracle = _sessoes_setor(oficinas_mv=(9,), perfil_gestor=True)
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='pendente')

    assert resposta['itens'] == []


def test_setor_sem_tela_de_regras_nao_ve_sem_setor_de_outras_oficinas():
    postgres, oracle = _sessoes_setor(oficinas_mv=(9,))
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='a_classificar'
    )

    assert resposta['itens'] == []


def test_gestor_sem_oficina_na_regra_ve_tudo():
    assert rota.escopo_da_fila(FakeSession([[None]]), FakeSession([]), _usuario(perfil='ti')) is None


def test_oficina_sem_usuarios_na_regra_passa_para_a_oficina_de_quem_lancou():
    # Regra do fornecedor 111... aponta para a oficina 2, que hoje não tem
    # ninguém na regra; o último lançador está hoje na oficina 9 (a do usuário).
    historico = [_ent_serv('11111111000111', '77', 'RH000777', 'COLEGA', datetime(2026, 3, 1))]
    postgres, oracle = _sessoes_setor(oficinas_mv=(9,), regra=[('RH000777', 9)], historico=historico)
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='pendente'
    )

    assert [i['chave'] for i in resposta['itens']] == ['11111111000111-0000123']
    assert resposta['itens'][0]['cd_oficina'] == 9
    assert resposta['itens'][0]['nm_setor'] == 'CENTRAL DE RECEBIMENTO FISCAL'


def test_oficina_com_usuarios_na_regra_nao_perde_fornecedor_para_colega():
    # Oficina 2 tem gente na regra (RH000222): o fornecedor fica com ela.
    historico = [_ent_serv('11111111000111', '77', 'RH000777', 'COLEGA', datetime(2026, 3, 1))]
    postgres, oracle = _sessoes_setor(
        oficinas_mv=(9,), regra=[('RH000777', 9), ('RH000222', 2)], historico=historico
    )
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='pendente'
    )

    assert resposta['itens'] == []


def test_lancadas_mostram_quem_lancou_e_historico_de_periodos_anteriores():
    historico = [
        _ent_serv('33333333000133', '055', 'RH000111', 'OUTRA PESSOA', datetime(2026, 11, 3)),
        _ent_serv('11111111000111', '42', 'RH000111', 'OUTRA PESSOA', datetime(2025, 6, 10)),
        _ent_serv('99999999000199', '8', 'RH000555', 'DE FORA', datetime(2025, 7, 1)),
    ]
    postgres, oracle = _sessoes_setor(oficinas_mv=(2,), historico=historico)
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='lancada'
    )

    por_chave = {i['chave']: i for i in resposta['itens']}
    # Lançada da base de NFS-e: qualquer pessoa da oficina, com o nome de quem lançou.
    assert por_chave['33333333000133-55']['mv']['lancado_por_nome'] == 'OUTRA PESSOA'
    # Período anterior, só no MV: entra com a oficina do usuário.
    antiga = por_chave['11111111000111-42']
    assert antiga['origem_nfse'] == 'mv'
    assert antiga['nm_setor'] == 'TECNOLOGIA DA INFORMACAO'
    assert antiga['mv']['lancado_por_nome'] == 'OUTRA PESSOA'
    assert antiga['valor_servicos'] == Decimal('300.00')
    # Fornecedor de outra oficina não aparece.
    assert '99999999000199-8' not in por_chave
    assert list(por_chave) == ['33333333000133-55', '11111111000111-42']


def test_historico_respeita_emitidas_desde_e_nao_aparece_em_a_lancar():
    historico = [_ent_serv('11111111000111', '42', 'RH000111', 'X', datetime(2025, 6, 10))]
    postgres, oracle = _sessoes_setor(oficinas_mv=(2,), historico=historico)
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='todas', desde=date(2025, 7, 1)
    )
    assert all(i['origem_nfse'] != 'mv' for i in resposta['itens'])

    postgres, oracle = _sessoes_setor(oficinas_mv=(2,), historico=historico)
    resposta = rota.listar_recebidas(
        _usuario(telas=[rota.TELA_SETOR]), postgres, oracle, situacao='pendente'
    )
    assert all(i['origem_nfse'] != 'mv' for i in resposta['itens'])


def test_lancada_marca_se_foi_pelo_receita_certa():
    postgres, oracle = _sessoes()
    # login MV, boletos, tabela de importações, importadas
    postgres.responses.extend([[], [], [True], [{'prestador_cnpj': '33333333000133', 'numero_nfse': '55', 'status': 'importada'}]])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    por_chave = {i['chave']: i for i in resposta['itens']}
    assert por_chave['33333333000133-55']['lancada_pelo_receita_certa'] is True
    assert por_chave['11111111000111-0000123']['lancada_pelo_receita_certa'] is False


def test_falta_boleto_vem_primeiro_e_depois_por_data():
    itens = [
        {'situacao': 'lancada', 'data_emissao': '2026-11-25', 'boletos': None, 'pronta': False},
        {'situacao': 'pendente', 'data_emissao': '2026-11-01', 'boletos': None, 'pronta': False},
        {'situacao': 'pendente', 'data_emissao': '2026-11-20', 'boletos': {'com_divergencia': False}, 'pronta': True},
        {'situacao': 'pendente', 'data_emissao': '2026-11-10', 'boletos': None, 'pronta': False},
        {'situacao': 'pendente', 'data_emissao': '2026-11-24', 'boletos': {'com_divergencia': True}, 'pronta': False},
        {'situacao': 'cancelada', 'data_emissao': '2026-11-26', 'boletos': None, 'pronta': False},
    ]
    itens.sort(key=lambda i: i['data_emissao'], reverse=True)
    itens.sort(key=rota.prioridade_na_fila)

    assert [(i['situacao'], i['data_emissao']) for i in itens] == [
        ('pendente', '2026-11-10'), ('pendente', '2026-11-01'),   # falta boleto, mais recente primeiro
        ('pendente', '2026-11-24'),                                # boleto divergente
        ('pendente', '2026-11-20'),                                # pronta para o financeiro
        ('cancelada', '2026-11-26'),
        ('lancada', '2026-11-25'),
    ]


def test_gestor_ve_falta_boleto_antes_das_lancadas():
    postgres, oracle = _sessoes()
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    assert [i['situacao'] for i in resposta['itens']][0] == 'pendente'
    assert [i['situacao'] for i in resposta['itens']][-1] == 'lancada'


# ------------------------------------------------ importação desfeita pelo financeiro

def _desfeita(cnpj='11111111000111', numero='0000123', motivo='Boleto anexado errado; fornecedor vai reenviar', quando='2026-12-10T12:00:00'):
    return {'prestador_cnpj': cnpj, 'numero_nfse': numero, 'status': 'desfeita', 'desfeita_em': quando,
            'motivo_desfazer': motivo, 'cd_usuario_mv_desfazer': 'RH000001', 'desfeito_por_nome': 'Financeiro Teste'}


def _boleto_ok(cnpj='11111111000111', numero='0000123'):
    return {'prestador_cnpj': cnpj, 'numero_nfse': numero, 'quantidade': 1, 'soma': Decimal('1400.00'),
            'primeiro_vencimento': date(2026, 12, 20), 'com_divergencia': False, 'fora_do_prazo': False,
            'ids': [1], 'enviado_por': ['Ana']}


def _com_importacoes(importacoes, boletos=()):
    postgres, oracle = _sessoes()
    # login MV, boletos, tabela de importações, importações
    postgres.responses.extend([[], list(boletos), [True], importacoes])
    return postgres, oracle


def test_importacao_desfeita_volta_para_a_lancar_do_setor_sinalizada():
    postgres, oracle = _com_importacoes([_desfeita()], boletos=[_boleto_ok()])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='pendente')

    # Tinha boleto (estaria "Pronta"), mas foi devolvida: volta para "A lançar", em primeiro.
    item = resposta['itens'][0]
    assert item['chave'] == '11111111000111-0000123'
    assert item['devolvida'] is True
    assert item['pronta'] is False
    assert item['importacao_desfeita'] == {
        'desfeita_em': '2026-12-10T12:00:00', 'desfeita_por': 'Financeiro Teste', 'cd_usuario_mv': 'RH000001',
        'motivo': 'Boleto anexado errado; fornecedor vai reenviar',
    }
    assert 'notificacoes' not in resposta
    assert 'motivo_desfazer' in postgres.executions[-1][0]


def test_devolvida_nao_aparece_em_prontas():
    postgres, oracle = _com_importacoes([_desfeita()], boletos=[_boleto_ok()])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='pronta')

    assert resposta['itens'] == []


def test_boleto_enviado_depois_do_desfazer_devolve_ao_financeiro():
    novo = {**_boleto_ok(), 'ultimo_envio': datetime(2026, 12, 10, 13, 0)}
    postgres, oracle = _com_importacoes([_desfeita()], boletos=[novo])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='pronta')

    item = resposta['itens'][0]
    assert item['pronta'] is True
    assert item['devolvida'] is False
    assert item['importacao_desfeita']['motivo']  # o histórico segue no card


def test_boleto_antigo_continua_devolvida():
    antigo = {**_boleto_ok(), 'ultimo_envio': datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)}
    assert rota.devolvida_ao_setor(_desfeita_info(), antigo) is True
    assert rota.devolvida_ao_setor(_desfeita_info(), None) is True
    assert rota.devolvida_ao_setor(None, antigo) is False


def _desfeita_info():
    return {'desfeita_em': datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc), 'motivo': 'x'}


def test_importada_de_novo_apaga_a_devolucao():
    reimportada = {'prestador_cnpj': '11111111000111', 'numero_nfse': '0000123', 'status': 'importada'}
    postgres, oracle = _com_importacoes([_desfeita(), reimportada])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    assert all(i['importacao_desfeita'] is None and i['devolvida'] is False for i in resposta['itens'])


def test_nota_lancada_no_mv_nao_fica_devolvida():
    postgres, oracle = _com_importacoes([_desfeita(cnpj='33333333000133', numero='55')])
    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    lancada = {i['chave']: i for i in resposta['itens']}['33333333000133-55']
    assert lancada['devolvida'] is False


def test_devolvida_vem_antes_de_falta_boleto():
    itens = [
        {'situacao': 'pendente', 'data_emissao': '2026-11-10', 'boletos': None, 'pronta': False},
        {'situacao': 'pendente', 'data_emissao': '2026-11-01', 'boletos': {'com_divergencia': False},
         'pronta': False, 'devolvida': True},
    ]
    itens.sort(key=rota.prioridade_na_fila)
    assert itens[0]['devolvida'] is True


def test_nota_da_filial_lancada_no_cadastro_da_matriz_conta_como_lancada():
    # Laboratório com um CNPJ por unidade: a NFS-e vem da filial e o MV lança na matriz.
    nota_filial = {**NOTA_TI, 'prestador_cnpj': '77777777000577', 'numero_nfse': '358886'}
    lancadas = [{'cnpj': '77777777000177', 'nr_documento': '358886', 'cd_ent_serv': 41,
                 'cd_con_pag': 42, 'cd_usuario': 'rh000001', 'origem': 'ENT_SERV'}]
    postgres = FakeSession([[True], [nota_filial], REGRAS])
    oracle = FakeSession([lancadas, [HOSPITAL]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    item = resposta['itens'][0]
    assert item['situacao'] == 'lancada'
    assert item['mv']['cd_ent_serv'] == 41
    assert item['mv']['lancado_por'] == ['RH000001']
    sql, params = oracle.executions[0]
    assert 'SUBSTR(cnpj, 1, 8) IN' in sql
    # CNPJ calculado uma vez por fornecedor (CTE), não para cada valor do IN.
    assert '/*+ MATERIALIZE */' in sql
    assert params['raizes'] == ['77777777']


def test_nota_da_filial_sem_lancamento_herda_o_setor_da_matriz():
    nota_filial = {**NOTA_TI, 'prestador_cnpj': '11111111000999', 'numero_nfse': '15602'}
    postgres = FakeSession([[True], [nota_filial], REGRAS])
    oracle = FakeSession([[], [HOSPITAL]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='todas')

    item = resposta['itens'][0]
    assert item['situacao'] == 'pendente'
    assert item['cd_oficina'] == 2
    assert item['ds_oficina'] == 'TECNOLOGIA DA INFORMACAO'


def test_lancamento_exato_vale_mais_que_o_do_grupo():
    lancadas = [
        {'cnpj': '77777777000177', 'nr_documento': '10', 'cd_ent_serv': 1, 'cd_con_pag': None, 'cd_usuario': 'A', 'origem': 'ENT_SERV'},
        {'cnpj': '77777777000577', 'nr_documento': '10', 'cd_ent_serv': 2, 'cd_con_pag': None, 'cd_usuario': 'B', 'origem': 'ENT_SERV'},
    ]
    resultado = rota._lancadas_mv(FakeSession([lancadas]), ['77777777000577', '77777777000177'])

    assert resultado[('77777777000577', '10')]['cd_ent_serv'] == 2
    assert resultado[('77777777000177', '10')]['cd_ent_serv'] == 1


def test_cpf_nao_casa_por_raiz():
    lancadas = [{'cnpj': '12345678000199', 'nr_documento': '5', 'cd_ent_serv': 1, 'cd_con_pag': None, 'cd_usuario': 'A', 'origem': 'ENT_SERV'}]
    oracle = FakeSession([lancadas])

    resultado = rota._lancadas_mv(oracle, ['12345678901'])

    assert resultado == {}
    assert oracle.executions[0][1]['raizes'] == ['-']


def test_entrada_no_mv_sem_titulo_segue_o_ciclo_das_pendentes():
    """Entrada lançada pelo setor no MV e ainda não importada pelo financeiro."""
    sem_titulo = [{'cnpj': '33333333000133', 'nr_documento': '055', 'cd_ent_serv': 900,
                   'cd_con_pag': None, 'origem': 'ENT_SERV'}]
    postgres = FakeSession([[True], [NOTA_LANCADA], REGRAS])
    oracle = FakeSession([sem_titulo, [HOSPITAL]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='entrada_mv')

    item = resposta['itens'][0]
    assert item['situacao'] == 'pendente'
    assert item['entrada_mv'] is True
    assert item['mv']['cd_ent_serv'] == 900


@pytest.mark.parametrize(('situacao', 'aparece'), [
    ('pendente', False), ('entrada_mv', True), ('todas', True), ('lancada', False),
])
def test_entrada_no_mv_sai_de_a_lancar(situacao, aparece):
    """O setor já lançou no MV: não fica em "A lançar", e sim em "Lançadas no MV · sem título"."""
    sem_titulo = [{'cnpj': '33333333000133', 'nr_documento': '055', 'cd_ent_serv': 900,
                   'cd_con_pag': None, 'origem': 'ENT_SERV'}]
    postgres = FakeSession([[True], [NOTA_LANCADA], REGRAS])
    oracle = FakeSession([sem_titulo, [HOSPITAL]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao=situacao)

    assert bool(resposta['itens']) is aparece


def test_filtro_entrada_mv_nao_traz_nota_sem_lancamento():
    postgres = FakeSession([[True], [NOTA_LANCADA], REGRAS])
    oracle = FakeSession([[], [HOSPITAL]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='entrada_mv')

    assert resposta['itens'] == []
    # Sem lançamento no MV continua em "A lançar".
    postgres = FakeSession([[True], [NOTA_LANCADA], REGRAS])
    oracle = FakeSession([[], [HOSPITAL]])
    assert rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='pendente')['itens']


def test_prioridade_da_entrada_no_mv_vem_depois_do_falta_boleto():
    falta = {'situacao': 'pendente', 'boletos': None}
    entrada = {'situacao': 'pendente', 'boletos': None, 'entrada_mv': True}
    assert rota.prioridade_na_fila(falta) < rota.prioridade_na_fila(entrada)


def test_entrada_sem_titulo_nao_aparece_em_lancadas():
    sem_titulo = [{'cnpj': '33333333000133', 'nr_documento': '055', 'cd_ent_serv': 900,
                   'cd_con_pag': None, 'origem': 'ENT_SERV'}]
    postgres = FakeSession([[True], [NOTA_LANCADA], REGRAS])
    oracle = FakeSession([sem_titulo, [HOSPITAL]])

    resposta = rota.listar_recebidas(_usuario(perfil='ti'), postgres, oracle, situacao='lancada')

    assert resposta['itens'] == []


def test_entrada_sem_titulo_helper():
    assert rota.entrada_sem_titulo({'cd_ent_serv': 1, 'cd_con_pag': None})
    assert not rota.entrada_sem_titulo({'cd_ent_serv': 1, 'cd_con_pag': 2})
    assert not rota.entrada_sem_titulo({'cd_ent_serv': None, 'cd_con_pag': 2})
    assert not rota.entrada_sem_titulo(None)
