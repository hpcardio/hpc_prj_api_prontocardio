import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app_prontocardio.database import (
    ensure_postgres_schema,
    run_postgres_migrations,
)
from app_prontocardio.routers import (
    agenda_medica,
    agendamentos,
    angio_tc,
    app_glosas,
    autenticacao,
    biq,
    biq_admissoes_eletivas,
    c3_prontoagenda,
    biq_conferencia_nfs,
    central_atendimento,
    contas_pagar,
    contas_pagar_baixas,
    contas_pagar_boletos,
    contas_pagar_extratos,
    contas_pagar_decisoes,
    contas_pagar_fluxo_caixa,
    contas_pagar_financeiro,
    contas_pagar_juros,
    contas_pagar_nfse,
    contas_pagar_nfse_manual,
    contas_pagar_recorrentes,
    contas_receber,
    contas_receber_vinculos,
    cuidados_paciente,
    ecg_worklist,
    evolucoes,
    faltosos,
    faltosos_integracao,
    farmacia,
    faturamento_rede,
    financeiro,
    institucional,
    livre,
    mv_identidade,
    operacional,
    origens_mv,
    paciente_auth,
    painel_hemodinamica,
    painel_leitos,
    painel_leitos_soulmv,
    painel_senhas_soulmv,
    painel_senhas_soulmv_clinica1,
    painel_senhas_soulmv_emergencia,
    petrobras,
    precos_rede,
    prescricoes,
    pronto_escala,
    prontolaudo,
    rastreio_prescricoes,
    reconciliacao_rede,
    repasse_medico,
    requisicoes,
    resultados,
    resultados_laboratoriais,
    supplier_bulk,
    supplier_payment_notices,
    supplier_updates,
    usuarios,
    whatsapp,
)
from app_prontocardio.security import (
    usuario_token_somente_leitura,
    valida_acesso_painel_leitos_medicos,
)
from app_prontocardio.services import followup_cache, medicao
from app_prontocardio.settings import Settings
from evolucao_sadt_backend.app import app as evolucao_sadt_app

settings = Settings()

CENTRAL_READ_ONLY_POST_PATHS = {
    '/central-atendimento/escopo-operador',
    '/central-atendimento/fila/permissoes-risco',
    '/central-atendimento/pacientes/pesquisar',
    '/central-atendimento/pacientes/revisar',
    '/central-atendimento/opcoes',
    '/central-atendimento/opcoes/preflight',
}


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    if settings.RUN_MIGRATIONS_ON_STARTUP:
        ensure_postgres_schema()
        run_postgres_migrations()
    # Contas a Receber: senhas das guias do MV (só no serviço payables).
    contas_receber.iniciar_carga_das_senhas()
    yield


app = FastAPI(title='API Hospital Prontocardio 💙', lifespan=lifespan)


@app.middleware('http')
async def bloquear_escrita_perfil_leitura(request: Request, call_next):
    if request.method in {'GET', 'HEAD', 'OPTIONS'}:
        return await call_next(request)
    if (
        request.method == 'POST'
        and request.url.path == '/ecg/worklist/search'
    ):
        return await call_next(request)
    if (
        request.method == 'POST'
        and request.url.path in CENTRAL_READ_ONLY_POST_PATHS
    ):
        return await call_next(request)

    authorization = request.headers.get('Authorization', '')
    scheme, _, token = authorization.partition(' ')
    if (
        scheme.casefold() == 'bearer'
        and token
        and await run_in_threadpool(usuario_token_somente_leitura, token)
    ):
        return JSONResponse(
            status_code=403,
            content={
                'detail': 'Perfil de leitura não permite alterações.'
            },
        )

    return await call_next(request)

@app.middleware('http')
async def invalidar_cache_follow_up(request: Request, call_next):
    response = await call_next(request)
    # A successful glosa write changes Follow-Up data: next listing recomputes.
    if followup_cache.invalidates(
        request.method, request.url.path, response.status_code
    ):
        followup_cache.bump_generation()
    return response


@app.middleware('http')
async def medir_requisicao(request: Request, call_next):
    inicio = time.perf_counter()
    response = await call_next(request)
    medicao.registrar_requisicao(
        request.method,
        request.url.path,
        response.status_code,
        (time.perf_counter() - inicio) * 1000,
    )
    return response


if settings.cors_allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_credentials='*' not in settings.cors_allowed_origins,
        allow_methods=['*'],
        allow_headers=['*'],
    )

app.include_router(autenticacao.router)
app.include_router(ecg_worklist.router)
app.include_router(livre.router)
app.include_router(paciente_auth.router)
app.include_router(prescricoes.router)
app.include_router(usuarios.router)
app.include_router(app_glosas.router)
app.include_router(petrobras.router)
app.include_router(financeiro.router)
app.include_router(contas_pagar.router)
app.include_router(supplier_updates.router)
app.include_router(supplier_payment_notices.router)
app.include_router(supplier_bulk.router)
app.include_router(contas_pagar_nfse.router)
app.include_router(contas_pagar_boletos.router)
app.include_router(contas_pagar_financeiro.router)
app.include_router(contas_pagar_nfse_manual.router)
app.include_router(contas_pagar_recorrentes.router)
app.include_router(contas_pagar_extratos.router)
app.include_router(contas_pagar_decisoes.router)
app.include_router(contas_pagar_fluxo_caixa.router)
app.include_router(contas_pagar_baixas.router)
app.include_router(contas_pagar_juros.router)
app.include_router(contas_receber.router)
app.include_router(contas_receber_vinculos.router)
app.include_router(reconciliacao_rede.router)
app.include_router(mv_identidade.router)
app.include_router(central_atendimento.router)
app.include_router(requisicoes.router)
app.include_router(agendamentos.router)
app.include_router(agenda_medica.router)
app.include_router(pronto_escala.router)
app.include_router(evolucoes.router)
app.include_router(operacional.router)
app.include_router(c3_prontoagenda.router)
app.include_router(faltosos.router)
app.include_router(faltosos_integracao.router)
app.include_router(rastreio_prescricoes.router)
app.include_router(cuidados_paciente.router)
app.include_router(cuidados_paciente.operational_router)
app.include_router(prontolaudo.router)
app.include_router(repasse_medico.router)
app.include_router(angio_tc.router)
app.include_router(origens_mv.router)
app.include_router(precos_rede.router)
app.include_router(painel_senhas_soulmv.router)
app.include_router(painel_senhas_soulmv_clinica1.router)
app.include_router(painel_senhas_soulmv_emergencia.router)
app.include_router(painel_leitos.router)
app.include_router(painel_leitos_soulmv.router)
app.include_router(
    painel_leitos_soulmv.router,
    prefix='/externo',
    dependencies=[Depends(valida_acesso_painel_leitos_medicos)],
)
app.include_router(painel_hemodinamica.router)
app.include_router(resultados.router)
app.include_router(resultados_laboratoriais.router)
app.include_router(faturamento_rede.router)
app.include_router(biq.router)
app.include_router(biq_admissoes_eletivas.router)
app.include_router(biq_conferencia_nfs.router)
app.include_router(farmacia.router)
app.include_router(whatsapp.router)
app.include_router(institucional.router)
app.mount('/evolucao-sadt', evolucao_sadt_app)

from app_prontocardio.routers import biq_hemodinamica_painel
app.include_router(biq_hemodinamica_painel.router)

from app_prontocardio.routers import biq_producao_painel
app.include_router(biq_producao_painel.router)

from app_prontocardio.routers import biq_fluxo_pa_analise
app.include_router(biq_fluxo_pa_analise.router)

from app_prontocardio.routers import biq_remessas_sus
app.include_router(biq_remessas_sus.router)
