import importlib.util
from pathlib import Path
import unittest
from decimal import Decimal


path = Path(__file__).resolve().parents[1] / 'app_prontocardio' / 'biq_remessas_sus.py'
spec = importlib.util.spec_from_file_location('remessas', path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def row(id=1, **overrides):
    result = dict(cd_reg_fat=id, cd_atendimento=id, cd_remessa=10, ds_remessa='ALTA',
                  sn_fechada='S', cd_sub_plano='200', nm_paciente='SINTETICO',
                  cate=0, angio=0, rm=0, valor=Decimal('10.01'), procedimentos=[])
    result.update(overrides)
    return result


class RemessasTests(unittest.TestCase):
    def test_pate_priority_over_combo(self):
        r = row(ds_remessa='FATURAMENTO PATE NOVEMBRO', cate=1, angio=1)
        self.assertEqual(m.classificar(r), 'PATE')
        r['ds_remessa'] = 'EMPATE'
        self.assertNotEqual(m.classificar(r), 'PATE')

    def test_groups_exclusive(self):
        for flags, expected in [({'cate': 1}, 'CATE_MUNICIPIO'),
                                ({'angio': 1}, 'ANGIO_MUNICIPIO'),
                                ({'cate': 1, 'angio': 1}, 'ANGIO_CATE_MUNICIPIO'),
                                ({'rm': 1, 'cate': 1}, 'RM'),
                                ({'angio': 1, 'cd_sub_plano': '300'}, 'ANGIO_ESTADO'),
                                ({'angio': 1, 'cd_sub_plano': None}, 'PENDENTE')]:
            with self.subTest(expected=expected):
                self.assertEqual(m.classificar(row(**flags)), expected)

    def test_missing_not_zero_and_complete_total(self):
        result = m.montar_resposta([row(1), row(2, valor=None)], '2026-11')
        self.assertIsNone(result['resumo']['valor'])
        self.assertEqual(result['resumo']['valor_conhecido'], 10.01)
        self.assertEqual(result['resumo']['contas_sem_valor'], 1)

    def test_exact_decimal_and_filters(self):
        rows = [row(1, cate=1), row(2, angio=1)]
        result = m.montar_resposta(rows, '2026-11')
        self.assertEqual(result['resumo']['valor'], 20.02)
        self.assertEqual(sum(g['contas'] for g in result['grupos']), 2)
        self.assertEqual(m.montar_resposta(rows, '2026-11', grupo='CATE_MUNICIPIO')['resumo']['contas'], 1)
        self.assertEqual(m.montar_resposta(rows, '2026-11', situacao='abertas')['resumo']['contas'], 0)

    def test_duplicate_account_rejected(self):
        with self.assertRaises(ValueError):
            m.montar_resposta([row(), row()], '2026-11')

    def test_month_and_pagination(self):
        self.assertEqual(str(m.validar_filtros('2026-12')[1]), '2027-01-01')
        for value in ['2026-13', '26-11', '2026-11-01', '2026-00']:
            with self.assertRaises(ValueError):
                m.validar_filtros(value)
        with self.assertRaises(ValueError):
            m.validar_filtros('2026-11', grupo='UNKNOWN')
        result = m.montar_resposta([row(i) for i in range(3)], '2026-11', pagina=2, tamanho_pagina=2)
        self.assertEqual(len(result['registros']), 1)
        self.assertEqual(result['resumo']['contas'], 3)
        self.assertEqual(result['total_paginas'], 2)


if __name__ == '__main__':
    unittest.main()
