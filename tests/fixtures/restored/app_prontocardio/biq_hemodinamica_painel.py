"""Patient-day measures from HPC DIRETORIA - HEMODINAMICA, without PII output."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone


# Keep the PBIX descriptions exact; changing accents changes membership.
ANGIOPLASTIAS = (
    'ANGIOPLASTIA TRANSLUMINAL PERCUTANEA DE BIFURCACAO E DE TRONCO COM IMPLANTE DE STENT',
    'ANGIOPLASTIA TRANSLUMINAL PERCUTANEA DE MULTIPLOS VASOS, COM IMPLANTE DE STENT',
    'ANGIOPLASTIA TRANSLUMINAL PERCUTANEA POR BALAO (1 VASO)',
    'IMPLANTE DE STENT CORONARIO DE VASO ÚNICO',
    'RECANALIZACAO ARTERIAL NO IAM - ANGIOPLAST PRIMA - C/ OU S/ SUPORTE CIRCULATORIO (BALAO INTRAORTICO)',
    'RECANALIZACAO MECANICA DO IAM (ANGIOPLASTIA PRIMARIA COM BALAO)',
    'ANGIOPLASTIA CORONARIANA COM IMPLANTE DE STENT',
    'ANGIOPLASTIA CORONARIANA C/ IMPLANTE DE DOIS STENTS',
)
CATETERISMOS = (
    'CATETERISMO CARDIACO D E/OU E C/ ESTUDO CINEANGIOGRAFICO E DE REVASC. CIRURGICA DO MIOCARDIO',
    'CATETERISMO CARDIACO E E/OU D COM CINEANGIOCORONARIOGRAFIA E VENTRICULOGRAFIA',
    'CATETERISMO CARDIACO D E/OU E COM  OU  SEM  CINECORONARIOGRAFIA / CINEANGIOGRAFIA C/ AVAL. DE REAT.',
)


def _literals(values):
    return ', '.join("'" + value.replace("'", "''") + "'" for value in values)


CONSULTA_PAINEL = f"""
SELECT DISTINCT TRUNC(ac.dt_aviso_cirurgia) AS data, ac.cd_paciente,
       ca.cd_convenio, co.nm_convenio, pr.cd_prestador, pr.nm_prestador,
       ca.cd_cirurgia, c.ds_cirurgia,
       CASE WHEN c.ds_cirurgia IN ({_literals(ANGIOPLASTIAS)})
            THEN 'ANGIOPLASTIA' ELSE 'CATETERISMO' END AS tipo
FROM dbamv.prestador_aviso pa
JOIN dbamv.aviso_cirurgia ac ON ac.cd_aviso_cirurgia = pa.cd_aviso_cirurgia
JOIN dbamv.cirurgia_aviso ca ON ca.cd_cirurgia_aviso = pa.cd_cirurgia_aviso
JOIN dbamv.cirurgia c ON c.cd_cirurgia = ca.cd_cirurgia
LEFT JOIN dbamv.convenio co ON co.cd_convenio = ca.cd_convenio
LEFT JOIN dbamv.prestador pr ON pr.cd_prestador = pa.cd_prestador
WHERE pa.sn_principal = 'S' AND ac.tp_situacao = 'R'
  AND ac.cd_cen_cir IN (1, 2)
  AND ac.dt_aviso_cirurgia >= :data_inicio
  AND ac.dt_aviso_cirurgia < :data_fim_exclusiva
  AND c.ds_cirurgia IN ({_literals(ANGIOPLASTIAS + CATETERISMOS)})
  AND (:cd_convenio IS NULL OR INSTR(','||:cd_convenio||',', ','||TO_CHAR(ca.cd_convenio)||',') > 0)
  AND (:procedimento IS NULL OR c.ds_cirurgia = :procedimento)
  AND (:subplanos IS NULL OR EXISTS (
      SELECT 1 FROM dbamv.atendime a
      JOIN dbamv.sub_plano s ON s.cd_convenio = co.cd_convenio AND s.cd_sub_plano = a.cd_sub_plano
      WHERE a.cd_paciente = ac.cd_paciente
        AND INSTR(','||:subplanos||',', ','||TO_CHAR(s.cd_sub_plano)||',') > 0
  ))
"""
# The historical-patient EXISTS above intentionally reproduces the PBIX join.
# It is NOT necessarily the subplan of the procedure's own admission.


def validar_filtros(subplanos=None, tipos=None):
    sub = set(filter(None, (subplanos or '').split(',')))
    kind = set(filter(None, (tipos or '').split(',')))
    if not sub <= {'200', '300'} or not kind <= {'ANGIOPLASTIA', 'CATETERISMO'}:
        raise ValueError('Subplano ou tipo invalido.')
    return ','.join(sorted(sub)) or None, ','.join(sorted(kind)) or None


def _counts(keys):
    cate = sum(key[2] == 'CATETERISMO' for key in keys)
    angio = sum(key[2] == 'ANGIOPLASTIA' for key in keys)
    return dict(cateterismos=cate, angioplastias=angio, total=cate + angio,
                taxa=angio / cate if cate else None)


def agregar_painel(rows, data_inicio, data_fim):
    total = set()
    mensal, diario = defaultdict(set), defaultdict(set)
    grouped = {name: defaultdict(set) for name in ('convenios', 'prestadores', 'procedimentos')}
    labels = {name: {} for name in grouped}
    codes = {name: {} for name in grouped}
    for row in rows:
        day = str(row['data'])[:10]
        if not data_inicio.isoformat() <= day <= data_fim.isoformat():
            continue
        kind = row['tipo']
        if kind not in ('CATETERISMO', 'ANGIOPLASTIA'):
            continue
        key = (row['cd_paciente'], day, kind)
        total.add(key)
        mensal[day[:7]].add(key)
        diario[day].add(key)
        for name, code, label in (
            ('convenios', 'cd_convenio', 'nm_convenio'),
            ('prestadores', 'cd_prestador', 'nm_prestador'),
            ('procedimentos', 'cd_cirurgia', 'ds_cirurgia'),
        ):
            identifier = row.get(label) if name == 'prestadores' else row.get(code)
            grouped[name][identifier].add(key)
            labels[name][identifier] = row.get(label) or 'Nao informado'
            codes[name].setdefault(identifier, row.get(code))
    latest = max(diario, default=None)
    day = data_inicio
    while day <= data_fim:
        diario[day.isoformat()]
        mensal[day.isoformat()[:7]]
        day += timedelta(days=1)
    result = dict(
        periodo=dict(data_inicio=data_inicio.isoformat(), data_fim=data_fim.isoformat()),
        atualizado_em=datetime.now(timezone.utc).isoformat(),
        ultima_data_procedimento=latest, totais=_counts(total),
        mensal=[dict(mes=key, **_counts(values)) for key, values in sorted(mensal.items())],
        diario=[dict(data=key, **_counts(values)) for key, values in sorted(diario.items())],
    )
    for name, groups in grouped.items():
        result[name] = sorted(
            [dict(codigo=codes[name][code], nome=labels[name][code], **_counts(keys)) for code, keys in groups.items()],
            key=lambda item: (-item['total'], item['nome']),
        )
    return result


def consultar_painel(session, data_inicio, data_fim, cd_convenio=None, procedimento=None, subplanos=None, tipos=None):
    from sqlalchemy import text
    subplanos, tipos = validar_filtros(subplanos, tipos)
    rows = session.execute(text(CONSULTA_PAINEL), dict(
        data_inicio=data_inicio, data_fim_exclusiva=data_fim + timedelta(days=1),
        cd_convenio=cd_convenio or None, procedimento=procedimento or None, subplanos=subplanos,
    )).mappings().all()
    if tipos:
        allowed = set(tipos.split(','))
        rows = [row for row in rows if row['tipo'] in allowed]
    return agregar_painel(rows, data_inicio, data_fim)
