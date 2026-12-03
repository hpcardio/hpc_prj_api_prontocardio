"""Regressão do nginx do servdev2 versionado em deploy/nginx/servdev2."""

import re
from pathlib import Path

import pytest

TEMPLATE = (
    Path(__file__).resolve().parent.parent
    / 'deploy' / 'nginx' / 'servdev2' / 'default.conf.template'
)
COMPOSE = TEMPLATE.parent / 'compose.yml'


def _blocos_server(texto: str) -> list[str]:
    blocos = []
    for inicio in (m.start() for m in re.finditer(r'(?m)^server\s*\{', texto)):
        profundidade = 0
        for pos in range(inicio, len(texto)):
            if texto[pos] == '{':
                profundidade += 1
            elif texto[pos] == '}':
                profundidade -= 1
                if profundidade == 0:
                    blocos.append(texto[inicio:pos + 1])
                    break
    return blocos


def _locations(bloco: str) -> dict[str, str]:
    """Mapeia 'modificador caminho' -> destino do proxy_pass (ou 'return')."""
    rotas = {}
    padrao = re.compile(r'location\s+([^{]+?)\s*\{(.*?)\n    \}', re.S)
    for m in padrao.finditer(bloco):
        corpo = m.group(2)
        destino = re.search(r'proxy_pass\s+([^;]+);', corpo)
        rotas[m.group(1).strip()] = (
            destino.group(1).strip() if destino else 'sem-proxy'
        )
    return rotas


@pytest.fixture(scope='module')
def texto():
    return TEMPLATE.read_text(encoding='utf-8')


@pytest.fixture(scope='module')
def rotas_apihpc(texto):
    blocos = [
        b for b in _blocos_server(texto)
        if 'server_name apihpc.hospitalprontocardio.com.br;' in b
    ]
    assert len(blocos) == 1
    return _locations(blocos[0])


def test_chaves_balanceadas_e_sem_segredos(texto):
    sem_comentarios = re.sub(r'#.*', '', texto)
    assert sem_comentarios.count('{') == sem_comentarios.count('}')
    assert not re.search(
        r'(?i)(password|secret|token|api_key|auth_basic_user_file)', texto
    )


def test_unica_variavel_de_ambiente_e_app_host_port(texto):
    # A imagem oficial do nginx só substitui variáveis de ambiente definidas;
    # o template depende apenas de APP_HOST_PORT.
    assert 'server $APP_HOST_PORT fail_timeout=2;' in texto


def test_upstreams_dos_releases_aprovados(texto):
    assert (
        'upstream api_prontocardio_payables {\n'
        '    server api-prontocardio-payables-approved:8000 fail_timeout=2;'
    ) in texto
    assert (
        'upstream api_prontocardio_conferencia_nfs {\n'
        '    server api-prontocardio-conferencia-nfs:8000 fail_timeout=2;'
    ) in texto


@pytest.mark.parametrize(
    ('rota', 'upstream'),
    [
        (
            '/app_glosas/financeiro/contas-a-pagar',
            'http://api_prontocardio_payables',
        ),
        (
            '/app_glosas/financeiro/contas-a-receber',
            'http://api_prontocardio_payables',
        ),
        (
            '^~ /biq/conferencia-nfs-medicos',
            'http://api_prontocardio_conferencia_nfs',
        ),
    ],
)
def test_rotas_do_receita_certa_apontam_para_o_release_aprovado(
    rotas_apihpc, rota, upstream
):
    assert rotas_apihpc.get(rota) == upstream


def test_demais_rotas_seguem_no_container_padrao(rotas_apihpc):
    assert rotas_apihpc['/'] == 'http://$api_prontocardio_backend:8000'


def test_compose_le_o_template_do_release_e_preserva_o_container():
    compose = COMPOSE.read_text(encoding='utf-8')
    assert 'name: api-rede' in compose
    assert 'container_name: nginx' in compose
    assert 'image: nginx:stable-alpine3.19-slim' in compose
    assert (
        '${NGINX_RELEASE_DIR:?defina NGINX_RELEASE_DIR com o release do SHA '
        'aprovado}/deploy/nginx/servdev2/default.conf.template:'
        '/etc/nginx/templates/default.conf.template:ro'
    ) in compose
    assert '- APP_HOST_PORT=db:80' in compose
    assert 'name: api-rede_default\n    external: true' in compose
    assert '"80:80"' in compose
    assert '"443:443"' in compose
    # O template nunca vem do checkout legado do api-rede.
    assert 'api-rede}/server/nginx.conf' not in compose


@pytest.mark.parametrize(
    'rota',
    [
        '= /app_glosas/glosas',
        '= /app_glosas/glosas/recurso.pdf',
        '= /app_glosas/prazos-recurso-convenio',
        '= /app_glosas/financeiro/conciliacao-faturamento/'
        'glosas-pendentes/recurso.pdf',
    ],
)
def test_glosas_ficam_no_container_padrao_versionado(rotas_apihpc, rota):
    # Gravação e leitura da Follow-Up no mesmo processo: o cache da
    # listagem só é invalidado por gravações recebidas pelo próprio container.
    assert rota not in rotas_apihpc
