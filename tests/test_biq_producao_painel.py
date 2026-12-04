import sys
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app_prontocardio.biq_producao_painel import agregar_producao, consultar_producao


def row(att=1, day='2026-09-01', insurer=46, name='ISSEC'):
    return dict(cd_atendimento=att, data=day, cd_convenio=insurer, nm_convenio=name)


class ProductionTests(unittest.TestCase):
    def calendar_session(self, scalar_values):
        class Result:
            def __init__(self, value=None): self.value=value
            def mappings(self): return self
            def all(self): return [dict(nivel='TOTAL',quantidade=0,ultima_data=None)]
            def scalar(self): return self.value
        class Session:
            def __init__(self):self.calls=[];self.values=iter(scalar_values)
            def execute(self, statement, params=None):
                self.calls.append((str(statement),params))
                return Result() if len(self.calls)==1 else Result(next(self.values))
        return Session()

    def test_calendar_uses_explicit_global_day_bind(self):
        session=self.calendar_session([datetime(2026,12,4,19,42),date(2026,12,4)])
        result=consultar_producao(session,date(2026,9,1),date(2026,9,21),'AMBULATORIO','3,46',date(2026,9,21))
        self.assertEqual(result['fim_calendario_fonte'],'2026-12-04')
        self.assertEqual(len(session.calls),3)
        self.assertIn('MAX(mx.dt_atendimento)',session.calls[1][0])
        sql,params=session.calls[2]
        self.assertIn(':cal_inicio',sql)
        self.assertNotIn('MAX(mx.dt_atendimento)',sql)
        self.assertEqual(params,{'cal_inicio':date(2026,12,4)})
        self.assertNotIn(':cd_convenio',sql)

    def test_no_qualified_item_on_latest_day_uses_unchanged_global_fallback(self):
        session=self.calendar_session([datetime(2026,12,4,19,42),None,date(2026,11,29)])
        result=consultar_producao(session,date(2026,12,1),date(2026,12,4),'INTERNACAO')
        self.assertEqual(result['fim_calendario_fonte'],'2026-11-29')
        self.assertEqual(len(session.calls),4)
        self.assertNotIn(':cal_inicio',session.calls[3][0])

    def test_empty_calendar_does_not_invent_today(self):
        session=self.calendar_session([None])
        result=consultar_producao(session,date(2026,12,1),date(2026,12,4),'INTERNACAO')
        self.assertIsNone(result['fim_calendario_fonte'])
        self.assertEqual(len(session.calls),2)

    def test_distinct_encounters_not_items_or_accounts_or_insurer_sum(self):
        result = agregar_producao([row(), row(), row(insurer=3, name='PARTICULAR'), row(att=2)],
                                 date(2026, 9, 1), date(2026, 9, 21), 'INTERNACAO', date(2026, 9, 21), date(2026, 9, 21))
        self.assertEqual(result['total_atendimentos'], 2)
        self.assertEqual(sum(c['quantidade'] for c in result['convenios']), 3)
        self.assertEqual(result['mensal'][0]['projecao'], 2 * 30 / 21)
        self.assertEqual(result['diario'][0]['quantidade'], 2)
        self.assertNotIn('cd_atendimento', str(result))

    def test_projection_matches_fixed_february29_and_historical_months(self):
        result = agregar_producao([row(day='2026-02-01')], date(2026, 2, 1), date(2026, 2, 21), 'AMBULATORIO', date(2026, 2, 21), date(2026, 2, 21))
        self.assertEqual(result['mensal'][0]['projecao'], 29 / 21)
        past = agregar_producao([row()], date(2026, 9, 1), date(2026, 9, 21), 'INTERNACAO', date(2026, 11, 30), date(2026, 11, 30))
        self.assertEqual(past['mensal'][0]['projecao'], 1)
        future_calendar = agregar_producao([row(day='2026-02-01')], date(2026, 2, 1), date(2026, 3, 1), 'AMBULATORIO', date(2026, 2, 21), date(2026, 3, 1))
        self.assertEqual(future_calendar['mensal'][0]['projecao'], 29 / 28)

    def test_projection_calendar_is_not_the_selected_insurers_last_event(self):
        result = agregar_producao([row()], date(2026, 9, 1), date(2026, 9, 30), 'INTERNACAO', date(2026, 9, 21), date(2026, 9, 21))
        self.assertEqual(result['mensal'][0]['projecao'], 30 / 21)
        self.assertEqual(result['ultima_data_atendimento'], '2026-09-01')

    def test_empty_and_missing_days_are_explicit(self):
        result = agregar_producao([], date(2026, 9, 1), date(2026, 10, 1), 'AMBULATORIO', date(2026, 9, 21), None)
        self.assertEqual(result['total_atendimentos'], 0)
        self.assertIsNone(result['ultima_data_atendimento'])
        self.assertIsNone(result['mensal'][0]['projecao'])
        self.assertEqual(len(result['diario']), 31)
        self.assertEqual(len(result['mensal']), 2)
        self.assertEqual(result['diario'][0]['referencia'], 9)
        self.assertIsNone(result['diario'][0]['quantidade'])
        self.assertEqual(result['mensal'][0]['referencia'], 230)

    def test_query_contract_and_group_validation(self):
        class Result:
            def mappings(self): return self
            def all(self): return [dict(nivel='TOTAL', quantidade=1, ultima_data=date(2026,9,1)), dict(nivel='MES', mes='2026-09', quantidade=1), dict(nivel='DIA', data=date(2026,9,1), quantidade=1)]
            def scalar(self): return date(2026, 11, 30)
        class Session:
            def __init__(self): self.calls = []
            def execute(self, statement, params=None):
                self.calls.append((str(statement), params))
                return Result()
        session = Session()
        result = consultar_producao(session, date(2026, 9, 1), date(2026, 9, 21), 'AMBULATORIO', '3,46', date(2026, 9, 21))
        self.assertEqual(result['total_atendimentos'], 1)
        self.assertEqual(session.calls[0][1]['data_fim_exclusiva'], date(2026, 9, 22))
        self.assertEqual(session.calls[0][1]['cd_convenio'], '3,46')
        self.assertEqual(session.calls[0][1]['grupo'], 'AMBULATORIO')
        self.assertIn("'A', 'E', 'U'", session.calls[0][0])
        self.assertIn('GROUPING SETS', session.calls[0][0])
        self.assertIn('MAX(mx.dt_atendimento)', session.calls[1][0])
        unrestricted = Session()
        consultar_producao(unrestricted, date(2026,9,1), date(2026,9,21), 'AMBULATORIO', referencia=date(2026,9,21))
        self.assertNotIn(':cd_convenio', unrestricted.calls[0][0])
        with self.assertRaises(ValueError):
            consultar_producao(session, date(2026, 9, 1), date(2026, 9, 21), 'OTHER')


if __name__ == '__main__':
    unittest.main()
