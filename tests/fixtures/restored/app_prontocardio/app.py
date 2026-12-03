from fastapi import FastAPI
from app_prontocardio.routers import biq_hemodinamica_painel
from app_prontocardio.routers import biq_producao_painel
from app_prontocardio.routers import biq_fluxo_pa_analise

app = FastAPI()
app.include_router(biq_hemodinamica_painel.router)
app.include_router(biq_producao_painel.router)
app.include_router(biq_fluxo_pa_analise.router)

from app_prontocardio.routers import biq_remessas_sus
app.include_router(biq_remessas_sus.router)
