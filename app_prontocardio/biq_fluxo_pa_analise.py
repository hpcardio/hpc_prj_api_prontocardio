"""Read-only PA drilldown, preserving the original atendimento/triagem grain."""
from datetime import date, datetime, timedelta, timezone
import math
import re

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


BASE_SQL = """
WITH eventos AS (
    SELECT stp.cd_atendimento, stp.cd_triagem_atendimento,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 1 THEN stp.dh_processo END) dh_totem,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 20 THEN stp.dh_processo END) dh_cha_atd_adm,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 21 THEN stp.dh_processo END) dh_cadastro_ini,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 22 THEN stp.dh_processo END) dh_cadastro_fim,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 30 THEN stp.dh_processo END) dh_cham_atd_med,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 31 THEN stp.dh_processo END) dh_consulta_ini,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 32 THEN stp.dh_processo END) dh_consulta_fim,
        MIN(CASE WHEN stp.cd_tipo_tempo_processo = 90 THEN stp.dh_processo END) dh_alta
    FROM dbamv.sacr_tempo_processo stp
    WHERE stp.dh_processo >= :data_inicio AND stp.dh_processo < :data_fim_exclusiva
      AND stp.cd_atendimento IS NOT NULL
    GROUP BY stp.cd_atendimento, stp.cd_triagem_atendimento
), base AS (
    SELECT e.cd_atendimento, e.cd_triagem_atendimento,
        NVL(ta.nm_paciente,p.nm_paciente) nm_paciente, ta.ds_senha,
        sc.ds_tipo_risco,
        NVL(TRIM(sc.ds_tipo_risco),'__SEM_CLASSIFICACAO__') risco_chave,
        NVL(TRIM(sc.ds_tipo_risco),'Sem classificação') risco_nome,
        COALESCE(e.dh_totem,e.dh_cha_atd_adm,e.dh_cham_atd_med) dh_entrada,
        TRUNC(COALESCE(e.dh_totem,e.dh_cha_atd_adm,e.dh_cham_atd_med)) -
            TRUNC(COALESCE(e.dh_totem,e.dh_cha_atd_adm,e.dh_cham_atd_med),'IW') + 1 dia_semana,
        CASE WHEN EXISTS (
            SELECT 1 FROM dbamv.ped_rx prx
            JOIN dbamv.itped_rx irx ON irx.cd_ped_rx = prx.cd_ped_rx
            JOIN dbamv.exa_rx erx ON erx.cd_exa_rx = irx.cd_exa_rx
            WHERE prx.cd_atendimento = e.cd_atendimento
              AND (irx.cd_exa_rx = 14375 OR UPPER(erx.ds_exa_rx) LIKE '%ANGIOTOMOGRAFIA CORONARIANA%')
        ) THEN 1 ELSE 0 END angiotc,
        ROUND((NVL(e.dh_cadastro_ini,e.dh_cha_atd_adm)-e.dh_totem)*1440,2) min_senha_ate_guiche,
        ROUND((NVL(e.dh_consulta_ini,e.dh_cham_atd_med)-NVL(e.dh_cadastro_fim,e.dh_cadastro_ini))*1440,2) min_guiche_ate_medico,
        ROUND((e.dh_alta-NVL(e.dh_consulta_fim,e.dh_consulta_ini))*1440,2) min_medico_ate_alta,
        ROUND((NVL(e.dh_alta,e.dh_consulta_fim)-e.dh_totem)*1440,2) min_total_pa
    FROM eventos e
    LEFT JOIN dbamv.triagem_atendimento ta ON ta.cd_triagem_atendimento = e.cd_triagem_atendimento
    LEFT JOIN dbamv.sacr_classificacao sc ON sc.cd_classificacao = ta.cd_classificacao
    LEFT JOIN dbamv.atendime a ON a.cd_atendimento = e.cd_atendimento
    LEFT JOIN dbamv.paciente p ON p.cd_paciente = a.cd_paciente
    LEFT JOIN dbamv.prestador pr ON pr.cd_prestador = a.cd_prestador
    WHERE (e.dh_totem IS NOT NULL OR e.dh_cha_atd_adm IS NOT NULL OR e.dh_cham_atd_med IS NOT NULL)
      AND (:cd_convenio IS NULL OR INSTR(','||:cd_convenio||',',','||TO_CHAR(a.cd_convenio)||',')>0)
)
"""

METRICS = ('min_senha_ate_guiche', 'min_guiche_ate_medico', 'min_medico_ate_alta', 'min_total_pa')
AVG_SQL = ',\n'.join(f'AVG(CASE WHEN b.{key} > 0 THEN b.{key} END) {key}, COUNT(CASE WHEN b.{key} > 0 THEN 1 END) n_{key}' for key in METRICS)
ANGIO_FILTER = "(:angiotc = 'todos' OR (:angiotc = 'sim' AND b.angiotc = 1) OR (:angiotc = 'nao' AND b.angiotc = 0))"
AGGREGATE_SQL = BASE_SQL + """
SELECT l.nivel,
    CASE WHEN l.nivel = 'RISCO' THEN b.risco_chave END risco_chave,
    CASE WHEN l.nivel = 'RISCO' THEN b.risco_nome END nome,
    CASE WHEN l.nivel = 'DIA' THEN b.dia_semana END dia_semana,
    COUNT(*) total, COUNT(DISTINCT b.cd_atendimento) atendimentos_distintos,
    SUM(b.min_total_pa) minutos_acumulados,
    SUM(CASE WHEN b.min_senha_ate_guiche < 0 OR b.min_guiche_ate_medico < 0
        OR b.min_medico_ate_alta < 0 OR b.min_total_pa < 0 THEN 1 ELSE 0 END) intervalos_negativos,
""" + AVG_SQL + """
FROM base b CROSS JOIN (
    SELECT 'TOTAL' nivel FROM dual UNION ALL SELECT 'RISCO' FROM dual UNION ALL SELECT 'DIA' FROM dual
) l
WHERE """ + ANGIO_FILTER + """
    AND (l.nivel = 'RISCO' OR :risco IS NULL OR b.risco_chave = :risco)
    AND (l.nivel = 'DIA' OR :dia_semana IS NULL OR b.dia_semana = :dia_semana)
GROUP BY l.nivel,
    CASE WHEN l.nivel = 'RISCO' THEN b.risco_chave END,
    CASE WHEN l.nivel = 'RISCO' THEN b.risco_nome END,
    CASE WHEN l.nivel = 'DIA' THEN b.dia_semana END
"""
DETAIL_SQL = BASE_SQL + """
SELECT * FROM (
    SELECT b.*, ROW_NUMBER() OVER (ORDER BY b.dh_entrada DESC,b.cd_atendimento DESC,b.cd_triagem_atendimento DESC NULLS LAST) ordem
    FROM base b WHERE """ + ANGIO_FILTER + """
        AND (:risco IS NULL OR b.risco_chave = :risco)
        AND (:dia_semana IS NULL OR b.dia_semana = :dia_semana)
) WHERE ordem > :offset_linhas AND ordem <= :fim_linhas ORDER BY ordem
"""
WEEKDAYS = ('Segunda-feira','Terça-feira','Quarta-feira','Quinta-feira','Sexta-feira','Sábado','Domingo')


def metricas(row):
    row = row or {}
    result = {key: float(row[key]) if row.get(key) is not None else None for key in METRICS}
    for key in ('total','atendimentos_distintos','intervalos_negativos',*(f'n_{k}' for k in METRICS)):
        result[key] = int(row.get(key) or 0)
    result['minutos_acumulados'] = float(row['minutos_acumulados']) if row.get('minutos_acumulados') is not None else None
    return result


def montar_resposta(aggregate, details, data_inicio, data_fim, risco, angiotc, dia_semana, pagina, tamanho_pagina):
    summary = next((r for r in aggregate if r['nivel']=='TOTAL'), {})
    days = {int(r['dia_semana']): r for r in aggregate if r['nivel']=='DIA'}
    risks = [dict(chave=r['risco_chave'],nome=r['nome'],**metricas(r)) for r in aggregate if r['nivel']=='RISCO']
    risks.sort(key=lambda r: (-(r['minutos_acumulados'] or 0),r['nome']))
    records=[]
    for row in details:
        record={key: value.isoformat() if isinstance(value,(date,datetime)) else value for key,value in row.items() if key!='ordem'}
        record['angiotc']=bool(row.get('angiotc'))
        records.append(record)
    return dict(periodo=dict(data_inicio=data_inicio.isoformat(),data_fim=data_fim.isoformat()),
        atualizado_em=datetime.now(timezone.utc).isoformat(),
        filtros=dict(risco=risco,angiotc=angiotc,dia_semana=dia_semana),resumo=metricas(summary),
        riscos=risks,dias_semana=[dict(dia_semana=i,nome=name,**metricas(days.get(i))) for i,name in enumerate(WEEKDAYS,1)],
        registros=records,pagina=pagina,tamanho_pagina=tamanho_pagina,
        total_paginas=math.ceil(int(summary.get('total') or 0)/tamanho_pagina))


def consultar_fluxo(session, data_inicio: date, data_fim: date, cd_convenio=None, risco=None, angiotc='todos', dia_semana=None, pagina=1, tamanho_pagina=50):
    if data_fim < data_inicio or data_fim == date.max or (data_fim-data_inicio).days > 1827:
        raise ValueError('Periodo invalido ou superior a cinco anos.')
    if angiotc not in ('todos','sim','nao') or dia_semana is not None and dia_semana not in range(1,8):
        raise ValueError('Filtro invalido.')
    if pagina < 1 or not 1 <= tamanho_pagina <= 200 or pagina > 1000000:
        raise ValueError('Pagina invalida.')
    if cd_convenio is not None and (len(cd_convenio)>2000 or not re.fullmatch(r'\d+(,\d+)*',cd_convenio)):
        raise ValueError('Convenio invalido.')
    if risco is not None and (not risco.strip() or len(risco)>200):
        raise ValueError('Classificacao invalida.')
    params=dict(data_inicio=data_inicio,data_fim_exclusiva=data_fim+timedelta(days=1),cd_convenio=cd_convenio,
        risco=risco,angiotc=angiotc,dia_semana=dia_semana,offset_linhas=(pagina-1)*tamanho_pagina,fim_linhas=pagina*tamanho_pagina)
    try:
        aggregate=[dict(r) for r in session.execute(text(AGGREGATE_SQL),params).mappings().all()]
        details=[dict(r) for r in session.execute(text(DETAIL_SQL),params).mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503,detail='Nao foi possivel consultar a analise do fluxo PA no MV.') from exc
    return montar_resposta(aggregate,details,data_inicio,data_fim,risco,angiotc,dia_semana,pagina,tamanho_pagina)
