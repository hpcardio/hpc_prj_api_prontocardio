"""Dependency-free source-contract regressions; never import application code."""
import ast
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
GUARD = HERE.parent / 'scripts' / 'check_prontogestao_routes.py'
MODULES = ('biq_hemodinamica_painel', 'biq_producao_painel', 'biq_fluxo_pa_analise',
           'biq_remessas_sus')
PREFIX = '/biq/indicadores-hospitalares'
LEAVES = ('/hemodinamica-painel', '/producao-painel', '/fluxo-pa-analise', '/remessas-sus')


class RouteContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(HERE / 'fixtures' / 'restored', self.root, dirs_exist_ok=True)
        self.app = self.root / 'app_prontocardio' / 'app.py'

    def run_guard(self):
        return subprocess.run([sys.executable, '-I', '-S', str(GUARD), '--root', str(self.root)],
                              capture_output=True, text=True, check=False)

    def rejected(self):
        result = self.run_guard()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('FAIL', result.stdout)
        self.assertNotIn('Traceback', result.stderr)

    def test_restored_real_sources_pass_without_site_packages(self):
        result = self.run_guard()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('PASS', result.stdout)
        for leaf in LEAVES:
            self.assertIn(PREFIX + leaf, result.stdout)

    def test_each_missing_router_and_helper_is_rejected(self):
        for module in MODULES:
            for folder in ('', 'routers'):
                with self.subTest(module=module, folder=folder):
                    path = self.root / 'app_prontocardio' / folder / (module + '.py')
                    source = path.read_bytes()
                    path.unlink()
                    self.rejected()
                    path.write_bytes(source)

    def test_each_registration_and_import_is_required(self):
        source = self.app.read_text()
        for module in MODULES:
            for statement in (f'app.include_router({module}.router)',
                              f'from app_prontocardio.routers import {module}'):
                with self.subTest(statement=statement):
                    self.app.write_text(source.replace(statement, '# ' + statement))
                    self.rejected()
        self.app.write_text(source)

    def test_strings_comments_and_unreachable_registration_rejected(self):
        source = self.app.read_text()
        statement = f'app.include_router({MODULES[0]}.router)'
        for fake in (repr(statement), '# ' + statement,
                     'def unused():\n    ' + statement,
                     'if False:\n    ' + statement,
                     'try:\n    ' + statement + '\nexcept Exception:\n    pass'):
            with self.subTest(fake=fake):
                self.app.write_text(source.replace(statement, fake))
                self.rejected()

    def test_wrong_app_order_and_rebindings_rejected(self):
        source = self.app.read_text()
        statement = f'app.include_router({MODULES[0]}.router)'
        mutations = (source.replace(statement, statement.replace('app.', 'other.')),
                     statement + '\n' + source.replace(statement, ''),
                     source + '\napp = FastAPI()\n',
                     source.replace(statement, MODULES[0] + ' = None\n' + statement),
                     source.replace('app = FastAPI()', 'app = object()'),
                     source.replace(statement, statement[:-1] + ", prefix='/wrong')"))
        for mutation in mutations:
            with self.subTest(mutation=mutations.index(mutation)):
                self.app.write_text(mutation)
                self.rejected()

    def test_alias_imports_supported(self):
        source = self.app.read_text()
        source = source.replace('import FastAPI', 'import FastAPI as API')
        source = source.replace('app = FastAPI()', 'app = API()')
        source = source.replace(f'import {MODULES[0]}', f'import {MODULES[0]} as hemo')
        source = source.replace(f'{MODULES[0]}.router)', 'hemo.router)')
        self.app.write_text(source)
        self.assertEqual(self.run_guard().returncode, 0)

    def test_invalid_syntax_safe_output(self):
        paths = [self.app] + list((self.root / 'app_prontocardio').rglob('biq_*.py'))
        for path in paths:
            with self.subTest(file=path.name):
                source = path.read_bytes()
                path.write_text('SECRET_MARKER = (\n')
                result = self.run_guard()
                self.assertEqual(result.returncode, 1)
                self.assertNotIn('SECRET_MARKER', result.stdout + result.stderr)
                self.assertNotIn(str(self.root), result.stdout + result.stderr)
                path.write_bytes(source)

    def test_helper_import_and_export_required(self):
        path = self.root / 'app_prontocardio' / 'routers' / (MODULES[0] + '.py')
        source = path.read_text()
        for mutation in (source.replace('from app_prontocardio.biq_hemodinamica_painel',
                                        'from app_prontocardio.wrong'),
                         source.replace('import consultar_painel, validar_filtros',
                                        'import missing_export, validar_filtros')):
            path.write_text(mutation)
            self.rejected()

    def test_router_prefix_method_and_top_level_handler_required(self):
        path = self.root / 'app_prontocardio' / 'routers' / (MODULES[0] + '.py')
        source = path.read_text()
        for mutation in (source.replace(PREFIX, '/wrong'),
                         source.replace('@router.get(', '@router.post('),
                         source.replace("@router.get('/hemodinamica-painel')", ''),
                         source.replace("router = APIRouter", "router = object"),
                         source + '\nrouter = APIRouter()\n',
                         'def unused():\n' + '\n'.join('    ' + line for line in source.splitlines())):
            with self.subTest(mutation=mutation[:40]):
                path.write_text(mutation)
                self.rejected()

    def test_missing_app_and_bad_encoding_rejected(self):
        self.app.unlink()
        self.rejected()
        self.app.write_bytes(b'\xff\xfe\xff')
        self.rejected()

    def test_remessas_exact_get_and_helper_exports_required(self):
        path = self.root / 'app_prontocardio' / 'routers' / 'biq_remessas_sus.py'
        source = path.read_text(encoding='utf-8')
        for mutation in (source.replace(PREFIX, '/wrong'),
                         source.replace('@router.get(', '@router.post('),
                         source.replace("'/remessas-sus'", "'/remessas-sus-extra'"),
                         source.replace('import consultar_remessas, validar_filtros',
                                        'import missing_export, validar_filtros')):
            with self.subTest(mutation=mutation[:40]):
                path.write_text(mutation, encoding='utf-8')
                self.rejected()

    def test_fixture_is_parseable_python(self):
        for path in self.root.rglob('*.py'):
            ast.parse(path.read_text(encoding='utf-8'), filename=path.name)


if __name__ == '__main__':
    unittest.main()
