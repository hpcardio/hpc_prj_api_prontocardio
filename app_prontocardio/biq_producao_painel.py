"""Distinct encounters with account items, following the production PBIX."""
import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo


# Product/cost LEFT JOINs in the PBIX cannot change DISTINCTCOUNT(COD_ATEND).
# Preserve every mandatory join and do not filter package/closed/zero-value items.
HOSPITAL_ITEM = """
EXISTS (SELECT 1 FROM dbamv.itreg_fat i
        JOIN dbamv.pro_fat pf ON pf.cd_pro_fat = i.cd_pro_fat
        JOIN dbamv.setor s ON s.cd_setor = i.cd_setor
        WHERE i.cd_reg_fat = rf.cd_reg_fat)
"""
def _production_query(filter_insurer=True):
    fat_filter = "AND INSTR(','||:cd_convenio||',', ','||TO_CHAR(rf.cd_convenio)||',') > 0" if filter_insurer else ''
    amb_filter = "AND INSTR(','||:cd_convenio||',', ','||TO_CHAR(rb.cd_convenio)||',') > 0" if filter_insurer else ''
    return f"""
SELECT DISTINCT a.cd_atendimento, TRUNC(a.dt_atendimento) AS data,
       rf.cd_convenio, c.nm_convenio
FROM dbamv.atendime a
JOIN dbamv.paciente p ON p.cd_paciente = a.cd_paciente
JOIN dbamv.reg_fat rf ON rf.cd_atendimento = a.cd_atendimento
JOIN dbamv.convenio c ON c.cd_convenio = rf.cd_convenio
WHERE a.dt_atendimento >= :data_inicio AND a.dt_atendimento < :data_fim_exclusiva
  AND CASE WHEN a.tp_atendimento IN ('A', 'E', 'U') THEN 'AMBULATORIO' ELSE 'INTERNACAO' END = :grupo
  {fat_filter}
  AND {HOSPITAL_ITEM}
UNION
SELECT DISTINCT a.cd_atendimento, TRUNC(a.dt_atendimento) AS data,
       rb.cd_convenio, c.nm_convenio
FROM dbamv.atendime a
JOIN dbamv.paciente p ON p.cd_paciente = a.cd_paciente
JOIN dbamv.itreg_amb i ON i.cd_atendimento = a.cd_atendimento
JOIN dbamv.reg_amb rb ON rb.cd_reg_amb = i.cd_reg_amb
JOIN dbamv.convenio c ON c.cd_convenio = rb.cd_convenio
JOIN dbamv.pro_fat pf ON pf.cd_pro_fat = i.cd_pro_fat
JOIN dbamv.setor s ON s.cd_setor = i.cd_setor
WHERE a.dt_atendimento >= :data_inicio AND a.dt_atendimento < :data_fim_exclusiva
  AND CASE WHEN a.tp_atendimento IN ('A', 'E', 'U') THEN 'AMBULATORIO' ELSE 'INTERNACAO' END = :grupo
  {amb_filter}
"""


def _aggregation_query(source):
    return f"""
WITH base AS ({source})
SELECT CASE WHEN GROUPING(data) = 0 THEN 'DIA'
            WHEN GROUPING(TO_CHAR(data, 'YYYY-MM')) = 0 THEN 'MES'
            WHEN GROUPING(nm_convenio) = 0 THEN 'CONVENIO'
            ELSE 'TOTAL' END AS nivel,
       data, TO_CHAR(data, 'YYYY-MM') AS mes,
       MIN(cd_convenio) AS cd_convenio, nm_convenio,
       COUNT(DISTINCT cd_atendimento) AS quantidade, MAX(data) AS ultima_data
FROM base
GROUP BY GROUPING SETS ((), (data), (TO_CHAR(data, 'YYYY-MM')), (nm_convenio))
"""


CONSULTA_PRODUCAO = _production_query()
CONSULTA_PRODUCAO_TODOS = _production_query(filter_insurer=False)
CONSULTA_AGREGADA = _aggregation_query(CONSULTA_PRODUCAO)
CONSULTA_AGREGADA_TODOS = _aggregation_query(CONSULTA_PRODUCAO_TODOS)

# CalendarDAX is shared by all insurers/groups in the source model. Its last
# date must not become the selected insurer's last event when projecting.
def _calendar_query(recent=False):
    bound = 'a.dt_atendimento >= :cal_inicio AND ' if recent else ''
    return f"""
SELECT data FROM (
  SELECT TRUNC(a.dt_atendimento) AS data
  FROM dbamv.atendime a
  JOIN dbamv.paciente p ON p.cd_paciente = a.cd_paciente
  WHERE {bound}(EXISTS (
    SELECT 1 FROM dbamv.reg_fat rf
    JOIN dbamv.convenio c ON c.cd_convenio = rf.cd_convenio
    WHERE rf.cd_atendimento = a.cd_atendimento AND {HOSPITAL_ITEM}
  ) OR EXISTS (
    SELECT 1 FROM dbamv.itreg_amb i
    JOIN dbamv.reg_amb rb ON rb.cd_reg_amb = i.cd_reg_amb
    JOIN dbamv.convenio c ON c.cd_convenio = rb.cd_convenio
    JOIN dbamv.pro_fat pf ON pf.cd_pro_fat = i.cd_pro_fat
    JOIN dbamv.setor s ON s.cd_setor = i.cd_setor
    WHERE i.cd_atendimento = a.cd_atendimento
  ))
  ORDER BY a.dt_atendimento DESC
) WHERE ROWNUM = 1
"""


CONSULTA_FIM_CALENDARIO = _calendar_query()
CONSULTA_FIM_CALENDARIO_RECENTE = _calendar_query(recent=True)
CONSULTA_ULTIMO_ATENDIMENTO = 'SELECT MAX(mx.dt_atendimento) FROM dbamv.atendime mx'


def _pbix_month_days(month):
    return 29 if month == 2 else 30 if month in (4, 6, 9, 11) else 31


def agregar_producao(rows, data_inicio, data_fim, grupo, referencia, ultima_data_global):
    total = set()
    daily, monthly, insurers = defaultdict(set), defaultdict(set), defaultdict(set)
    codes = {}
    for row in rows:
        day = str(row['data'])[:10]
        if not data_inicio.isoformat() <= day <= data_fim.isoformat():
            continue
        identifier = row['cd_atendimento']
        total.add(identifier)
        daily[day].add(identifier)
        monthly[day[:7]].add(identifier)
        # The visual groups on CONVENIO (name), even if codes are duplicated.
        name = row['nm_convenio']
        insurers[name].add(identifier)
        codes.setdefault(name, row['cd_convenio'])
    latest = max(daily, default=None)
    return _formatar_producao(len(total), {k: len(v) for k, v in daily.items()},
                             {k: len(v) for k, v in monthly.items()},
                             [dict(codigo=codes[n], nome=n, quantidade=len(v)) for n, v in insurers.items()],
                             latest, data_inicio, data_fim, grupo, referencia, ultima_data_global)


def _formatar_producao(total, daily, monthly, insurers, latest, data_inicio, data_fim, grupo, referencia, ultima_data_global):
    day = data_inicio
    while day <= data_fim:
        daily.setdefault(day.isoformat(), None)
        monthly.setdefault(day.isoformat()[:7], None)
        day += timedelta(days=1)
    calendar_end = date.fromisoformat(str(ultima_data_global)[:10]) if ultima_data_global else None
    months = []
    for month, quantity in sorted(monthly.items()):
        year, number = map(int, month.split('-'))
        days = _pbix_month_days(number)
        denominator = days
        if (year, number) == (referencia.year, referencia.month):
            end = min(data_fim, calendar_end) if calendar_end else None
            if end and (end.year, end.month) > (year, number):
                denominator = calendar.monthrange(year, number)[1]
            elif end and (end.year, end.month) == (year, number):
                denominator = end.day
            else:
                denominator = None
        months.append(dict(mes=month, quantidade=quantity,
                           projecao=quantity * days / denominator if denominator and quantity is not None else None,
                           referencia=230))
    return dict(
        periodo=dict(data_inicio=data_inicio.isoformat(), data_fim=data_fim.isoformat()),
        grupo=grupo, atualizado_em=datetime.now(timezone.utc).isoformat(),
        ultima_data_atendimento=latest, referencia_projecao=referencia.isoformat(),
        fim_calendario_fonte=calendar_end.isoformat() if calendar_end else None,
        total_atendimentos=total, mensal=months,
        diario=[dict(data=key, quantidade=value, referencia=9) for key, value in sorted(daily.items())],
        convenios=sorted(insurers, key=lambda item: (-item['quantidade'], item['nome'])),
    )


def consultar_producao(session, data_inicio, data_fim, grupo, cd_convenio=None, referencia=None):
    from sqlalchemy import text
    if grupo not in ('INTERNACAO', 'AMBULATORIO'):
        raise ValueError('Grupo invalido.')
    referencia = referencia or datetime.now(ZoneInfo('America/Sao_Paulo')).date()
    query = CONSULTA_AGREGADA if cd_convenio else CONSULTA_AGREGADA_TODOS
    rows = session.execute(text(query), dict(
        data_inicio=data_inicio, data_fim_exclusiva=data_fim + timedelta(days=1),
        grupo=grupo, cd_convenio=cd_convenio or None,
    )).mappings().all()
    # An explicit date bind lets Oracle use the attendance-date index instead of
    # estimating a range from a scalar subquery. The calendar remains global.
    anchor = session.execute(text(CONSULTA_ULTIMO_ATENDIMENTO)).scalar()
    end = None
    if anchor is not None:
        day = anchor.date() if isinstance(anchor, datetime) else anchor
        end = session.execute(text(CONSULTA_FIM_CALENDARIO_RECENTE), {'cal_inicio': day}).scalar()
        if end is None:
            end = session.execute(text(CONSULTA_FIM_CALENDARIO)).scalar()
    total, latest = 0, None
    daily, monthly, insurers = {}, {}, []
    for row in rows:
        quantity = int(row['quantidade'])
        if row['nivel'] == 'TOTAL':
            total = quantity
            latest = str(row['ultima_data'])[:10] if row['ultima_data'] else None
        elif row['nivel'] == 'DIA':
            daily[str(row['data'])[:10]] = quantity
        elif row['nivel'] == 'MES':
            monthly[row['mes']] = quantity
        elif row['nivel'] == 'CONVENIO':
            insurers.append(dict(codigo=row['cd_convenio'], nome=row['nm_convenio'], quantidade=quantity))
    return _formatar_producao(total, daily, monthly, insurers, latest,
                             data_inicio, data_fim, grupo, referencia, end)
