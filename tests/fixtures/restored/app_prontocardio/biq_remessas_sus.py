"""Exclusive SUS remessa groups. Financial amounts are MV/PBIX AIH values."""
import calendar
import math
import re
from datetime import date, datetime, timezone
from decimal import Decimal

ANGIO = ('0406030014','0406030022','0406030030','0406030049','0406030065','0406030073')
RM = ('0406010927','0406010935','0406010943','0406010951')
GRUPOS = {
    'CATE_MUNICIPIO':'CATE SUS Município',
    'ANGIO_MUNICIPIO':'Angio Município',
    'ANGIO_CATE_MUNICIPIO':'Angio + CATE Município',
    'PATE':'PATE', 'RM':'RM — Revascularização do miocárdio',
    'ANGIO_ESTADO':'Angio Estado',
    'PENDENTE':'Subplano pendente', 'OUTROS':'Outras contas SUS',
}


def validar_filtros(competencia, remessa=None, situacao='todos', grupo=None, pagina=1, tamanho_pagina=100):
    if not re.fullmatch(r'\d{4}-\d{2}', competencia or ''):
        raise ValueError('Competência deve ser AAAA-MM.')
    year, month = map(int, competencia.split('-'))
    if not 2000 <= year <= 2100 or not 1 <= month <= 12:
        raise ValueError('Competência inválida.')
    if situacao not in ('todos','abertas','fechadas') or (grupo is not None and grupo not in GRUPOS):
        raise ValueError('Grupo ou situação inválidos.')
    if remessa is not None and (not isinstance(remessa,int) or remessa <= 0):
        raise ValueError('Remessa inválida.')
    if pagina < 1 or not 1 <= tamanho_pagina <= 500:
        raise ValueError('Paginação inválida.')
    return date(year,month,1), date(year+1,1,1) if month==12 else date(year,month+1,1)


def classificar(row):
    if re.search(r'(?<![A-Z])PATE(?![A-Z])', (row.get('ds_remessa') or '').upper()):
        return 'PATE'
    if row.get('rm'):
        return 'RM'
    sub = str(row.get('cd_sub_plano') or '')
    cate, angio = row.get('cate'), row.get('angio')
    if (cate or angio) and sub not in ('200','300'):
        return 'PENDENTE'
    if sub=='200':
        if cate and angio:return 'ANGIO_CATE_MUNICIPIO'
        if cate:return 'CATE_MUNICIPIO'
        if angio:return 'ANGIO_MUNICIPIO'
    if sub=='300' and angio:return 'ANGIO_ESTADO'
    return 'OUTROS'


def metricas(rows):
    known=sum((Decimal(str(r['valor'])) for r in rows if r.get('valor') is not None),Decimal(0))
    missing=sum(r.get('valor') is None for r in rows)
    return dict(contas=len(rows),valor=None if missing else float(known.quantize(Decimal('.01'))),
                valor_conhecido=float(known.quantize(Decimal('.01'))),contas_sem_valor=missing)


def montar_resposta(rows, competencia, remessa=None, situacao='todos', grupo=None, pagina=1,tamanho_pagina=100):
    validar_filtros(competencia,remessa,situacao,grupo,pagina,tamanho_pagina)
    if len({r['cd_reg_fat'] for r in rows})!=len(rows):
        raise ValueError('Consulta retornou contas duplicadas; total não publicado.')
    base=[]
    for row in rows:
        r=dict(row);r['grupo']=classificar(r);r['nome_grupo']=GRUPOS[r['grupo']]
        if situacao=='abertas' and r['sn_fechada']!='N':continue
        if situacao=='fechadas' and r['sn_fechada']!='S':continue
        base.append(r)
    remessas=[]
    for id in sorted({r['cd_remessa'] for r in base}):
        selected=[r for r in base if r['cd_remessa']==id]
        remessas.append(dict(cd_remessa=id,ds_remessa=selected[0]['ds_remessa'],
                            sn_fechada=selected[0]['sn_fechada'],**metricas(selected)))
    selected=[r for r in base if remessa is None or r['cd_remessa']==remessa]
    groups=[dict(chave=key,nome=name,**metricas([r for r in selected if r['grupo']==key]))
            for key,name in GRUPOS.items()]
    selected=[r for r in selected if grupo is None or r['grupo']==grupo]
    selected.sort(key=lambda r:(r['cd_remessa'],r['cd_reg_fat']))
    details=[]
    for row in selected[(pagina-1)*tamanho_pagina:pagina*tamanho_pagina]:
        r={k:v for k,v in row.items() if k not in ('cate','angio','rm')}
        r['valor']=float(Decimal(str(r['valor'])).quantize(Decimal('.01'))) if r.get('valor') is not None else None
        details.append(r)
    return dict(competencia=competencia,atualizado_em=datetime.now(timezone.utc).isoformat(),
        resumo=dict(**metricas(selected),contas_pendentes=sum(r['grupo']=='PENDENTE' for r in selected)),
        grupos=groups,remessas=remessas,registros=details,pagina=pagina,tamanho_pagina=tamanho_pagina,
        total_paginas=math.ceil(len(selected)/tamanho_pagina),total_registros=len(selected),
        criterios=dict(unidade='Contas hospitalares distintas',valor='Valor SUS integral da conta na remessa (não é valor unitário do procedimento nem pagamento recebido).',
            competencia='FATURA.DT_COMPETENCIA',fonte='MV: V_FFIS_VALOR_PRESTADOR_AIH.VL_LINHA',
            prioridade='PATE > RM > Angio+CATE Município > CATE Município > Angio Município > Angio Estado > pendentes/outros',
            situacao='Aberta/fechada refere-se à remessa; não representa aprovação ou pagamento.'))


def _sql_codes(codes):return ','.join("'"+c+"'" for c in codes)

CONTAS_SQL=f"""
WITH itens AS (
 SELECT cd_reg_fat,SUM(vl_linha) valor,
    MAX(CASE WHEN cd_procedimento='0211020010' THEN 1 ELSE 0 END) cate,
    MAX(CASE WHEN cd_procedimento IN ({_sql_codes(ANGIO)}) THEN 1 ELSE 0 END) angio,
    MAX(CASE WHEN cd_procedimento IN ({_sql_codes(RM)}) THEN 1 ELSE 0 END) rm
 FROM dbamv.v_ffis_valor_prestador_aih
 WHERE dt_competencia>=:inicio AND dt_competencia<:fim GROUP BY cd_reg_fat
)
SELECT rf.cd_reg_fat,rf.cd_atendimento,rf.cd_remessa,re.ds_remessa,re.sn_fechada,
       a.cd_sub_plano,p.nm_paciente,i.valor,i.cate,i.angio,i.rm
FROM dbamv.reg_fat rf
JOIN dbamv.remessa_fatura re ON re.cd_remessa=rf.cd_remessa
JOIN dbamv.fatura f ON f.cd_fatura=re.cd_fatura
LEFT JOIN dbamv.atendime a ON a.cd_atendimento=rf.cd_atendimento
LEFT JOIN dbamv.paciente p ON p.cd_paciente=a.cd_paciente
LEFT JOIN itens i ON i.cd_reg_fat=rf.cd_reg_fat
WHERE f.cd_convenio=1 AND f.dt_competencia>=:inicio AND f.dt_competencia<:fim
"""
PROCEDIMENTOS_SQL="""
SELECT DISTINCT v.cd_reg_fat,v.cd_procedimento codigo,p.ds_procedimento descricao
FROM dbamv.v_ffis_valor_prestador_aih v
LEFT JOIN dbamv.procedimento_sus p ON p.cd_procedimento=v.cd_procedimento
WHERE v.dt_competencia>=:inicio AND v.dt_competencia<:fim
ORDER BY v.cd_reg_fat,v.cd_procedimento
"""


def consultar_remessas(session,competencia,remessa=None,situacao='todos',grupo=None,pagina=1,tamanho_pagina=100):
    from sqlalchemy import text
    inicio,fim=validar_filtros(competencia,remessa,situacao,grupo,pagina,tamanho_pagina)
    params=dict(inicio=inicio,fim=fim)
    # Both queries use one Oracle read-consistent transaction; no stored procedures or writes.
    session.execute(text('SET TRANSACTION READ ONLY'))
    try:
        rows=[dict(r) for r in session.execute(text(CONTAS_SQL),params).mappings()]
        procedures={}
        for r in session.execute(text(PROCEDIMENTOS_SQL),params).mappings():
            procedures.setdefault(r['cd_reg_fat'],[]).append(dict(codigo=r['codigo'],descricao=r['descricao']))
        for row in rows:row['procedimentos']=procedures.get(row['cd_reg_fat'],[])
        return montar_resposta(rows,competencia,remessa,situacao,grupo,pagina,tamanho_pagina)
    finally:
        session.rollback()
