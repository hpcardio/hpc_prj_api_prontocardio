"""Static source-contract guard (standard library only)."""
import argparse
import ast
from pathlib import Path
import tokenize


CONTRACTS = (
    ('biq_hemodinamica_painel', '/hemodinamica-painel'),
    ('biq_producao_painel', '/producao-painel'),
    ('biq_fluxo_pa_analise', '/fluxo-pa-analise'),
    ('biq_remessas_sus', '/remessas-sus'),
)
PREFIX = '/biq/indicadores-hospitalares'


def resolve(node, bindings):
    if isinstance(node, ast.Name):
        return bindings.get(node.id, '')
    if isinstance(node, ast.Attribute):
        base = resolve(node.value, bindings)
        return base + '.' + node.attr if base else ''
    return ''


def literal(node):
    return node.value if isinstance(node, ast.Constant) else None


def keyword(call, name, default=None):
    for item in call.keywords:
        if item.arg == name:
            return literal(item.value)
    return default


def assigned_names(node):
    """Names a statement can replace, excluding function/class local scopes."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {item.asname or item.name.split('.')[0] for item in node.names}
    names = set()
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        names.add(node.id)
    for child in ast.iter_child_nodes(node):
        names.update(assigned_names(child))
    return names


def scan(tree):
    """Recognize only direct, ordered module-level wiring; never execute source."""
    bindings, instances, includes, routes, helper_imports = {}, {}, [], [], []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for item in node.names:
                bindings[item.asname or item.name] = node.module + '.' + item.name
                helper_imports.append((node.module, item.name))
            continue
        if isinstance(node, ast.Import):
            for item in node.names:
                bindings[item.asname or item.name.split('.')[0]] = (
                    item.name if item.asname else item.name.split('.')[0])
            continue
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            constructor = resolve(node.value.func, bindings)
            if constructor in ('fastapi.FastAPI', 'fastapi.APIRouter'):
                token = '@' + constructor + ':' + str(node.lineno)
                instances[token] = (constructor, keyword(node.value, 'prefix', ''))
                for target in node.targets:
                    for name in assigned_names(target):
                        bindings[name] = token
                continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Attribute) and call.func.attr == 'include_router':
                router = call.args[0] if len(call.args) == 1 else next(
                    (item.value for item in call.keywords if item.arg == 'router'), None)
                # A changed prefix or dynamic kwargs cannot prove the exact contract.
                if router is not None and all(item.arg is not None for item in call.keywords):
                    if keyword(call, 'prefix', '') == '':
                        includes.append((resolve(call.func.value, bindings), resolve(router, bindings)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                if (isinstance(decorator, ast.Call)
                        and isinstance(decorator.func, ast.Attribute)
                        and decorator.func.attr == 'get'):
                    path = (literal(decorator.args[0]) if len(decorator.args) == 1 else
                            keyword(decorator, 'path'))
                    routes.append((resolve(decorator.func.value, bindings), path))
        # Conditional imports/assignments cannot establish a required binding.
        for name in assigned_names(node):
            bindings.pop(name, None)
    return bindings, instances, includes, routes, helper_imports


def parse(root, relative, errors):
    try:
        with tokenize.open(root / relative) as source:
            return ast.parse(source.read())
    except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError):
        # Never echo exception text, source lines, absolute roots, or environment.
        errors.append(relative + ': missing, unreadable, or invalid Python')
        return None


def check(root):
    errors = []
    app_tree = parse(root, 'app_prontocardio/app.py', errors)
    app = scan(app_tree) if app_tree is not None else None
    for module, leaf in CONTRACTS:
        label = PREFIX + leaf
        router_tree = parse(root, 'app_prontocardio/routers/' + module + '.py', errors)
        helper_tree = parse(root, 'app_prontocardio/' + module + '.py', errors)
        if app is not None:
            bindings, instances, includes, _, _ = app
            app_token = bindings.get('app', '')
            if (instances.get(app_token, ('',))[0] != 'fastapi.FastAPI'
                    or (app_token, 'app_prontocardio.routers.' + module + '.router') not in includes):
                errors.append(label + ': missing direct top-level app import/include')
        if router_tree is None:
            continue
        bindings, instances, _, routes, imports = scan(router_tree)
        token = bindings.get('router', '')
        if (instances.get(token) != ('fastapi.APIRouter', PREFIX)
                or (token, leaf) not in routes):
            errors.append(label + ': missing top-level GET decorator/router prefix')
        imported = [name for origin, name in imports if origin == 'app_prontocardio.' + module]
        if not imported or '*' in imported:
            errors.append(label + ': missing explicit helper import')
        elif helper_tree is not None:
            exports = {node.name for node in helper_tree.body
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            if any(name not in exports for name in imported):
                errors.append(label + ': helper import has missing top-level definition')
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    args = parser.parse_args()
    errors = check(Path(args.root))
    if errors:
        for error in errors:
            print('FAIL ' + error)
        return 1
    for _, leaf in CONTRACTS:
        print('PASS GET ' + PREFIX + leaf)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
