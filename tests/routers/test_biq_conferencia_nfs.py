# ruff: noqa: PLR2004, PLR0913, E501
"""Conferência fiscal do extrato médico (dados fictícios; valores no formato da planilha OUT/26)."""

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from app_prontocardio.routers import biq_conferencia_nfs as rota
from app_prontocardio.services.conferencia_nfs_medicos import (
    Medico,
    Nota,
    conciliar,
    janela_emissao,
    meses_citados,
    nome_bate,
    parece_servico_medico,
    ratear_liquido,
)

OUT26 = date(2026, 10, 1)
D = Decimal


def medico(nome, crm=None, **valores):
    return Medico(nome=nome, crm=crm, cd_prestador=None, valores={k: D(str(v)) for k, v in valores.items()})


def nota(cnpj, numero, bruto, liquido, disc, emissao=date(2026, 11, 26), prestador='PJ SERVICOS MEDICOS LTDA'):
    return Nota(
        prestador_cnpj=cnpj, prestador=prestador, numero_nfse=numero, data_emissao=emissao,
        valor_servicos=D(str(bruto)), valor_liquido=D(str(liquido)), discriminacao=disc,
    )


def linha(resultado, nome):
    return next(m for m in resultado['medicos'] if m['nome'] == nome)


# ---------------------------------------------------------------- regras puras


def test_rateio_proporcional_fecha_no_liquido_da_nota():
    valores = {'uti_2': D('8460.00'), 'emergencia': D('26340.48'), 'altas': D('1260.00')}
    rateio = ratear_liquido(valores, D('36060.48'), D('32760.95'))
    # Planilha manual: 7.685,91 / 23.930,32 / 1.144,72 — mesmo total, até 1 centavo por coluna.
    planilha = {'uti_2': D('7685.91'), 'emergencia': D('23930.32'), 'altas': D('1144.72')}
    assert all(abs(rateio[c] - v) <= D('0.01') for c, v in planilha.items())
    assert sum(rateio.values()) == D('32760.95')


def test_rateio_pelo_maior_resto_reproduz_a_planilha():
    valores = {'uti_1': D('14355.12'), 'uti_3': D('3386.28'), 'altas': D('140.00')}
    rateio = ratear_liquido(valores, D('17881.40'), D('17521.98'))
    assert sum(rateio.values()) == D('17521.98')
    assert rateio['uti_1'] == D('14066.58')
    assert rateio['uti_3'] == D('3318.21')
    assert rateio['altas'] == D('137.19')


def test_rateio_com_valor_divergente_arredonda_cada_coluna():
    rateio = ratear_liquido({'uti_1': D('1000')}, D('1100'), D('1078'))
    assert rateio['uti_1'] == D('980.00')


def test_meses_citados_reconhece_formatos_da_discriminacao():
    assert (2026, 10) in meses_citados('PLANTÃO UTI em OUT/26 Banco 748')
    assert (2026, 10) in meses_citados('Referente aos plantões médico em Outubro 2026.')
    assert (2026, 10) in meses_citados('competência 10/2026')
    assert meses_citados('serviços médicos prestados') == set()


def test_janela_emissao_vai_ate_o_fim_do_segundo_mes_seguinte():
    assert janela_emissao(OUT26) == (date(2026, 10, 1), date(2027, 1, 1))


def test_nome_tolera_sobrenome_omitido_na_nota():
    assert nome_bate('MARIANA LUCIA PRADO DE MELO', 'SERVICOS PRESTADOS PELO(A) DR.(A) Mariana Lúcia Prado. PLANTÃO')
    assert not nome_bate('MARIANA LUCIA PRADO DE MELO', 'Dra Mariana Souza')
    assert not nome_bate('MARIANA LUCIA PRADO DE MELO', 'Lucia Prado Melo')  # sem o primeiro nome


# ---------------------------------------------------------------- conciliação


def test_crm_na_discriminacao_confere_e_rateia():
    m = medico('CARLOS EDUARDO TESTE NETO', '99.001', uti_2='8460', emergencia='26340.48', altas='1260')
    n = nota('11111111000111', '13698', '36060.48', '32760.95', 'PLANTÃO UTI OUT/26 CRM: 99.001')
    r = conciliar(OUT26, [m], [n])
    lin = r['medicos'][0]
    assert lin['status'] == 'conferido'
    assert lin['criterio'] == 'crm'
    assert lin['nf'] == '13698'
    assert lin['total_geral'] == 36060.48
    assert lin['valor_liquido'] == 32760.95
    assert round(sum(lin['liquidos'].values()), 2) == 32760.95
    assert r['totais']['valor_liquido'] == 32760.95


def test_nome_confere_quando_nao_ha_crm():
    m = medico('MARIANA LUCIA PRADO DE MELO', '99002', uti_1='5715.60', uti_2='8199.60', uti_3='6244.56',
               emergencia='1980', eletivos='420', altas='840')
    n = nota('22222222000122', '1', '23399.76', '22697.77',
             'SERVICOS PRESTADOS PELO(A) DR.(A) MARIANA LUCIA PRADO. PLANTÃO UTI em OUT/26')
    lin = conciliar(OUT26, [m], [n])['medicos'][0]
    assert (lin['criterio'], lin['status']) == ('nome', 'conferido')
    assert round(sum(lin['liquidos'].values()), 2) == 22697.77


def test_vinculo_confirmado_vale_mais_e_tira_o_cnpj_dos_outros():
    a = medico('PEDRO ALVES TESTE', '99003', uti_1='1000')
    b = medico('JOAO ALVES TESTE', '99004', uti_1='500')
    # A discriminação cita os dois nomes, mas o CNPJ é do Pedro.
    n = nota('33333333000133', '7', '1000', '980', 'PEDRO ALVES TESTE e JOAO ALVES TESTE OUT/26')
    r = conciliar(OUT26, [a, b], [n], vinculos={'99003': {'33333333000133'}})
    assert linha(r, 'PEDRO ALVES TESTE')['criterio'] == 'vinculo'
    assert linha(r, 'PEDRO ALVES TESTE')['status'] == 'conferido'
    assert linha(r, 'JOAO ALVES TESTE')['status'] == 'sem_nf'


def test_nota_sem_nome_e_sugerida_pelo_valor_exato():
    m = medico('WALTER FIGUEIRA TESTE', '99005', emergencia='5400')
    n = nota('44444444000144', '518', '5400', '5238', 'Referente aos plantões médico em Outubro 2026.',
             prestador='W F SERVICOS MEDICOS LTDA')
    lin = conciliar(OUT26, [m], [n])['medicos'][0]
    assert (lin['criterio'], lin['status']) == ('valor', 'vinculo_sugerido')
    assert lin['liquidos']['emergencia'] == 5238.0


def test_divergencia_de_valor_e_sinalizada():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    n = nota('55555555000155', '9', '1100', '1078', 'CRM 99006 plantão OUT/26')
    lin = conciliar(OUT26, [m], [n])['medicos'][0]
    assert lin['status'] == 'divergente'
    assert lin['diferenca'] == 100.0


def test_nota_de_outro_mes_nao_entra_e_sem_mes_entra_se_emitida_no_mes_seguinte():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    setembro = nota('55555555000155', '8', '1000', '980', 'CRM 99006 plantão SET/26')
    sem_mes = nota('55555555000155', '9', '1000', '980', 'CRM 99006 plantão', emissao=date(2026, 11, 3))
    sem_mes_tarde = nota('55555555000155', '10', '1000', '980', 'CRM 99006 plantão', emissao=date(2026, 12, 3))
    lin = conciliar(OUT26, [m], [setembro, sem_mes, sem_mes_tarde])['medicos'][0]
    assert lin['nf'] == '9'


def test_nota_de_pj_com_dois_medicos_rateia_quando_a_soma_fecha():
    a = medico('LUCAS PEREIRA TESTE', '99007', uti_1='600')
    b = medico('RAFAEL PEREIRA TESTE', '99008', uti_1='400')
    n = nota('66666666000166', '20', '1000', '900', 'CRM 99007 e CRM 99008 plantão OUT/26')
    r = conciliar(OUT26, [a, b], [n])
    assert linha(r, 'LUCAS PEREIRA TESTE')['status'] == 'nf_compartilhada'
    assert linha(r, 'LUCAS PEREIRA TESTE')['valor_liquido'] == 540.0
    assert linha(r, 'RAFAEL PEREIRA TESTE')['valor_liquido'] == 360.0


def test_sem_nota_e_notas_sem_medico():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    solta = nota('77777777000177', '3', '250', '250', 'PLANTÃO UTI OUT/26 sem nome', prestador='CLINICA X LTDA')
    material = nota('88888888000188', '4', '900', '900', 'fornecimento de material de escritório OUT/26', prestador='PAPELARIA LTDA')
    r = conciliar(OUT26, [m], [solta, material])
    assert r['medicos'][0]['status'] == 'sem_nf'
    # Nota de fornecedor não médico não polui a lista.
    assert [n['numero_nfse'] for n in r['notas_sem_medico']] == ['3']
    assert r['totais']['por_status']['sem_nf'] == 1


def test_pagamento_do_mv_preenche_data_e_banco():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    n = nota('55555555000155', '009', '1000', '980', 'CRM 99006 plantão OUT/26')
    pagamentos = {('55555555000155', '9'): [{'cd_con_pag': 1, 'vl_bruto_conta': 1000.0, 'dt_lancamento': '2026-12-01', 'dt_pagamento': '2026-12-10', 'banco': 'BANCO X - C/C 1'}]}
    lin = conciliar(OUT26, [m], [n], pagamentos=pagamentos)['medicos'][0]
    assert lin['dt_pagamento'] == '2026-12-10'
    assert lin['banco'] == 'BANCO X - C/C 1'


# ---------------------------------------------------------------- router


class _Res:
    def __init__(self, valor=None, linhas=()):
        self.valor = valor
        self.linhas = list(linhas)

    def scalar_one(self):
        return self.valor

    def scalar_one_or_none(self):
        return self.valor

    def mappings(self):
        return self

    def all(self):
        return self.linhas


class _Postgres:
    def __init__(self, notas, vinculos=()):
        self.notas = notas
        self.vinculos = list(vinculos)
        self.params = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.params.append(params)
        if 'to_regclass' in sql:
            return _Res(True)
        if 'biq_medico_pj' in sql:
            return _Res(linhas=self.vinculos)
        return _Res(linhas=self.notas)


class _Oracle:
    def __init__(self, linhas=(), erro=None):
        self.linhas = list(linhas)
        self.erro = erro

    def execute(self, stmt, params=None):
        if self.erro:
            raise self.erro
        return _Res(linhas=self.linhas)


def _nota_pg(**extra):
    base = {
        'prestador_cnpj': '55.555.555/0001-55', 'prestador_razao_social': 'PJ TESTE LTDA', 'numero_nfse': '9',
        'data_hora': datetime(2026, 11, 26, 10, tzinfo=ZoneInfo('America/Sao_Paulo')),
        'valor_servicos': '1000.00', 'valor_liquido_nfse': '980.00', 'tomador_cnpj': '00000000000100',
        'discriminacao': 'CRM 99006 plantão OUT/26', 'origem_nfse': 'iss', 'situacao_xml': None,
        'situacao_portal': 'NORMAL',
    }
    base.update({c: None for c in rota.RETENCOES})
    base['valor_ir'] = '15.00'
    base.update(extra)
    return base


def _pedido():
    return rota.PedidoConferencia(competencia='2026-10', medicos=[
        rota.LinhaMedico(nome='ANA BEATRIZ TESTE', crm='99006', valores={'uti_1': '1000'}),
    ])


def test_rota_concilia_com_pagamento_do_mv():
    pg = _Postgres([_nota_pg(), _nota_pg(numero_nfse='10', situacao_portal='CANCELADA')])
    ora = _Oracle([{'cnpj': '55555555000155', 'nr_documento': '9', 'cd_con_pag': 42,
                    'vl_bruto_conta': D('1000'), 'dt_lancamento': datetime(2026, 12, 1),
                    'dt_pagamento': datetime(2026, 12, 10), 'vl_pago': D('980'),
                    'ds_con_cor': 'C/C 1', 'nm_banco': 'BANCO X'}])
    r = rota.conferir(_pedido(), SimpleNamespace(id=1), pg, ora)
    lin = r['medicos'][0]
    assert lin['status'] == 'conferido'
    assert lin['nf'] == '9'  # a cancelada ficou de fora
    assert lin['dt_pagamento'] == '2026-12-10'
    assert lin['banco'] == 'BANCO X - C/C 1'
    assert lin['notas'][0]['retencoes'] == {'valor_ir': 15.0}
    assert r['aviso_mv'] is None
    assert {'desde': '2026-10-01', 'ate': '2027-01-01'} in pg.params


def test_rota_sem_mv_nao_falha():
    r = rota.conferir(_pedido(), SimpleNamespace(id=1), _Postgres([_nota_pg()]), _Oracle(erro=RuntimeError('mv')))
    assert r['medicos'][0]['status'] == 'conferido'
    assert r['medicos'][0]['dt_pagamento'] is None
    assert 'MV' in r['aviso_mv']


def test_rota_usa_vinculo_salvo():
    pg = _Postgres(
        [_nota_pg(discriminacao='plantões OUT/26')],
        vinculos=[{'id': 1, 'crm': '99006', 'cd_prestador': None, 'nm_medico': 'ANA',
                   'prestador_cnpj': '55555555000155', 'prestador': None, 'usuario_id': 1, 'atualizado_em': None}],
    )
    r = rota.conferir(_pedido(), SimpleNamespace(id=1), pg, _Oracle())
    assert r['medicos'][0]['criterio'] == 'vinculo'


def test_pedido_rejeita_coluna_desconhecida_e_competencia_invalida():
    with pytest.raises(ValidationError):
        rota.LinhaMedico(nome='X Y', valores={'uti_9': '1'})
    with pytest.raises(ValidationError):
        rota.PedidoConferencia(competencia='2026-13', medicos=[])


def test_rota_registrada_no_app():
    from app_prontocardio.app import app  # noqa: PLC0415

    caminhos = {r.path for r in app.routes}
    assert '/biq/conferencia-nfs-medicos' in caminhos
    assert '/biq/conferencia-nfs-medicos/vinculos' in caminhos
    # rotas existentes dos extratos preservadas
    assert '/biq/altas-hospitalares' in caminhos
    assert '/biq/admissoes-eletivas' in caminhos


def test_nota_fora_do_extrato_vai_para_outras_notas():
    # A PJ emitiu a nota dos plantões e outra de incentivo; só a primeira fecha no extrato.
    m = medico('CARLOS EDUARDO TESTE NETO', '99001', uti_2='8460', emergencia='26340.48', altas='1260')
    plantoes = nota('11111111000111', '13698', '36060.48', '32760.95', 'PLANTÃO UTI OUT/26 POR: CARLOS EDUARDO TESTE NETO')
    incentivo = nota('11111111000111', '13692', '1500', '1362.75', 'INCENTIVO EMERGÊNCIA OUT/26 POR: CARLOS EDUARDO TESTE NETO')
    r = conciliar(OUT26, [m], [plantoes, incentivo])
    lin = r['medicos'][0]
    assert (lin['status'], lin['nf'], lin['valor_liquido']) == ('conferido', '13698', 32760.95)
    assert [n['numero_nfse'] for n in lin['outras_notas']] == ['13692']
    assert r['notas_sem_medico'] == []


def test_notas_que_nao_fecham_continuam_divergentes():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    a = nota('55555555000155', '1', '700', '690', 'CRM 99006 OUT/26')
    b = nota('55555555000155', '2', '200', '196', 'CRM 99006 OUT/26')
    lin = conciliar(OUT26, [m], [a, b])['medicos'][0]
    assert (lin['status'], lin['nf'], lin['diferenca']) == ('divergente', '1, 2', -100.0)
    assert lin['outras_notas'] == []


class _PostgresGravacao:
    def __init__(self):
        self.sqls = []
        self.commits = 0

    def execute(self, stmt, params=None):
        self.sqls.append(str(stmt))
        return _Res(42)

    def commit(self):
        self.commits += 1


def test_salvar_vinculo_cria_tabela_sob_demanda_antes_do_upsert():
    pg = _PostgresGravacao()
    vinculo = rota.Vinculo(crm='99.006', prestador_cnpj='55.555.555/0001-55', nm_medico='ANA BEATRIZ TESTE')
    r = rota.salvar_vinculo(vinculo, SimpleNamespace(id=7), pg)
    assert r == {'id': 42, 'crm': '99006', 'prestador_cnpj': '55555555000155'}
    assert 'CREATE TABLE IF NOT EXISTS api_prontocardio.biq_medico_pj' in pg.sqls[0]
    assert 'INSERT INTO api_prontocardio.biq_medico_pj' in pg.sqls[1]
    assert pg.commits == 1


def test_conferencia_nao_adiciona_migracao_alembic():
    from pathlib import Path  # noqa: PLC0415

    versoes = Path(__file__).resolve().parents[2] / 'migrations' / 'versions'
    assert not [p.name for p in versoes.glob('*.py') if 'biq_medico_pj' in p.name]


def test_numero_repetido_pela_pj_nao_pega_titulo_antigo():
    # A PJ repetiu o número 1: o título de outubro (outro valor, pago antes da emissão) não é desta nota.
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='23399.76')
    n = nota('55555555000155', '1', '23399.76', '22697.77', 'CRM 99006 plantão OUT/26', emissao=date(2026, 11, 26))
    antigo = {'cd_con_pag': 107305, 'vl_bruto_conta': 7056.0, 'dt_lancamento': '2026-10-20', 'dt_pagamento': '2026-10-20', 'banco': 'BANCO X'}
    lin = conciliar(OUT26, [m], [n], pagamentos={('55555555000155', '1'): [antigo]})['medicos'][0]
    assert lin['status'] == 'conferido'
    assert (lin['dt_pagamento'], lin['banco']) == (None, None)
    assert lin['notas'][0]['pagamento'] is None


def test_escolhe_o_titulo_do_mesmo_valor_entre_numeros_repetidos():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='23399.76')
    n = nota('55555555000155', '1', '23399.76', '22697.77', 'CRM 99006 plantão OUT/26', emissao=date(2026, 11, 26))
    antigo = {'cd_con_pag': 1, 'vl_bruto_conta': 7056.0, 'dt_lancamento': '2026-10-20', 'dt_pagamento': '2026-10-20', 'banco': 'BANCO X'}
    atual = {'cd_con_pag': 2, 'vl_bruto_conta': 23399.76, 'dt_lancamento': '2026-12-02', 'dt_pagamento': '2026-12-15', 'banco': 'BANCO Y'}
    lin = conciliar(OUT26, [m], [n], pagamentos={('55555555000155', '1'): [antigo, atual]})['medicos'][0]
    assert (lin['dt_pagamento'], lin['banco']) == ('2026-12-15', 'BANCO Y')
    assert lin['notas'][0]['pagamento']['cd_con_pag'] == 2


def test_sem_valor_igual_aceita_unico_titulo_lancado_apos_a_emissao():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    n = nota('55555555000155', '9', '1000', '980', 'CRM 99006 plantão OUT/26', emissao=date(2026, 11, 26))
    # valor no MV lançado líquido (980), mas depois da emissão: é da nota.
    titulo = {'cd_con_pag': 3, 'vl_bruto_conta': 980.0, 'dt_lancamento': '2026-11-25', 'dt_pagamento': None, 'banco': None}
    lin = conciliar(OUT26, [m], [n], pagamentos={('55555555000155', '9'): [titulo]})['medicos'][0]
    assert lin['notas'][0]['pagamento']['cd_con_pag'] == 3
    assert lin['dt_pagamento'] is None


@pytest.mark.parametrize(('disc', 'prestador', 'esperado'), [
    ('SERVIÇOS MÉDICOS PRESTADOS - PLANTÃO UTI OUT/26', 'PJ LTDA', True),
    ('Referente aos plantões médico em Outubro 2026.', 'W F SERVICOS MEDICOS LTDA', True),
    ('Serviços médicos prestados Dr Carlos', 'EXCELLENCE SERVICOS MEDICOS', True),
    ('SERVICO REFERENTE LOCACAO DE 2 LUMIFY SYSTEM', 'TECNOLIFE EQUIPAMENTOS MEDICOS LTDA', False),
    ('ESTE PAGAMENTO REFERE-SE AO CONTRATO N0H7YV FIRMADO COM A EMPRESA', 'HAPVIDA ASSISTENCIA MEDICA S.A.', False),
    ('Serviço manutenção preventiva e corretiva no grupo gerador', 'SOLUTER SERVICE ELETRICIDADE LTDA', False),
    ('fornecimento de material de escritório', 'PAPELARIA LTDA', False),
])
def test_parece_servico_medico(disc, prestador, esperado):
    assert parece_servico_medico(nota('1', '1', '1', '1', disc, prestador=prestador)) is esperado


def test_notas_sem_mes_que_nao_fecham_nao_viram_nf_do_extrato():
    # PJ emitiu em novembro notas de outro serviço (repasse) sem citar mês: o médico fica sem NF.
    m = medico('PAULO TESTE PONTE', '99010', uti_3='15228', emergencia='14377.92')
    disc = 'Serviços MÉDICOS prestados no Hospital. DR PAULO TESTE PONTE CRM: 99.010'
    notas = [
        nota('60000000000100', '46', '113134.83', '102783.01', disc, emissao=date(2026, 11, 12)),
        nota('60000000000100', '47', '1500', '1362.75', disc, emissao=date(2026, 11, 12)),
        nota('60000000000100', '48', '30557.20', '27761.23', disc, emissao=date(2026, 11, 16)),
    ]
    r = conciliar(OUT26, [m], notas)
    lin = r['medicos'][0]
    assert (lin['status'], lin['nf'], lin['valor_liquido'], lin['criterio']) == ('sem_nf', None, None, None)
    assert [n['numero_nfse'] for n in lin['outras_notas']] == ['46', '47', '48']
    assert r['totais']['valor_liquido'] == 0.0
    assert r['notas_sem_medico'] == []


def test_nota_sem_mes_proxima_do_extrato_continua_divergente():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    n = nota('55555555000155', '9', '1050', '1029', 'CRM 99006 plantão', emissao=date(2026, 11, 5))
    lin = conciliar(OUT26, [m], [n])['medicos'][0]
    assert (lin['status'], lin['nf'], lin['diferenca']) == ('divergente', '9', 50.0)


def test_nota_que_cita_a_competencia_conta_mesmo_sem_fechar():
    m = medico('ANA BEATRIZ TESTE', '99006', uti_1='1000')
    cita = nota('55555555000155', '9', '1500', '1470', 'CRM 99006 plantão OUT/26', emissao=date(2026, 11, 5))
    sem_mes = nota('55555555000155', '10', '9000', '8800', 'CRM 99006 serviços', emissao=date(2026, 11, 5))
    lin = conciliar(OUT26, [m], [cita, sem_mes])['medicos'][0]
    assert (lin['status'], lin['nf']) == ('divergente', '9')
    assert [n['numero_nfse'] for n in lin['outras_notas']] == ['10']
