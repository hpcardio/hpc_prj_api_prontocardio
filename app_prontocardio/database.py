import os

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from app_prontocardio.services import medicao
from app_prontocardio.services.payables_mv import bound_connect_timeout
from app_prontocardio.settings import Settings

settings = Settings()

oracle_thick_mode = (
    {'lib_dir': settings.ORACLE_CLIENT_LIB_DIR}
    if settings.ORACLE_CLIENT_LIB_DIR
    else settings.ORACLE_THICK_MODE
)

oracle_engine = create_engine(
    settings.ORACLE_DATABASE_URL,
    thick_mode=oracle_thick_mode,
    pool_pre_ping=True,
    pool_recycle=300,
    pool_timeout=5,
    pool_use_lifo=True,
)

@event.listens_for(oracle_engine, 'do_connect')
def configure_payables_mv_connect(dialect, connection_record, args, params):
    bound_connect_timeout(params)


@event.listens_for(oracle_engine, 'connect')
def configure_payables_mv_timeout(dbapi_connection, connection_record):
    timeout_ms = int(os.getenv('PAYABLES_MV_CALL_TIMEOUT_MS', '0'))
    if timeout_ms > 0:
        # Applied only in the dedicated service's Compose configuration. This
        # bounds a database round trip, including subsequent pool pre-pings.
        dbapi_connection.call_timeout = timeout_ms


# Larger Oracle fetch batch only for statements that opt in (accounts payable
# titles); every other query keeps the driver default.
FETCH_ROWS_OPTION = 'prontoglosa_fetch_rows'


@event.listens_for(oracle_engine, 'before_cursor_execute')
def configurar_lote_prontoglosa(  # noqa: PLR0913, PLR0917 - SQLAlchemy event signature
    conn, cursor, statement, parameters, context, executemany
):
    if context.execution_options.get(FETCH_ROWS_OPTION) == 1000:  # noqa: PLR2004 - tested batch size
        cursor.arraysize = 1000


oracle_readonly_engine = create_engine(
    settings.ORACLE_READONLY_DATABASE_URL or settings.ORACLE_DATABASE_URL,
    thick_mode=oracle_thick_mode,
    pool_pre_ping=True,
    pool_recycle=300,
    pool_timeout=5,
    pool_use_lifo=True,
    pool_size=settings.ORACLE_READONLY_POOL_SIZE,
    max_overflow=settings.ORACLE_READONLY_MAX_OVERFLOW,
)

# A rede derruba, sem avisar, conexões ociosas com o PostgreSQL. Sem estes
# limites, o pre-ping de uma conexão morta espera o TCP desistir (cerca de
# 15 minutos) e a tela estoura o tempo limite. O keepalive mantém a conexão
# viva; o tcp_user_timeout descarta a morta em segundos e o pool abre outra.
# Não limitam a duração das consultas, só o tempo sem resposta da rede.
POSTGRES_CONNECT_ARGS = {
    'connect_timeout': 10,
    'keepalives': 1,
    'keepalives_idle': 60,
    'keepalives_interval': 10,
    'keepalives_count': 3,
    'tcp_user_timeout': 10000,
}

postgres_engine = (
    create_engine(
        settings.DATABASE_URL,
        pool_pre_ping=True,
        connect_args=POSTGRES_CONNECT_ARGS,
    )
    if settings.DATABASE_URL
    else None
)


medicao.instrumentar_engine(oracle_engine, 'oracle')
medicao.instrumentar_engine(oracle_readonly_engine, 'oracle')
medicao.instrumentar_engine(postgres_engine, 'postgres')


def ensure_postgres_schema() -> None:
    if postgres_engine is None:
        return

    with postgres_engine.begin() as conn:
        conn.execute(
            text(f'CREATE SCHEMA IF NOT EXISTS "{settings.POSTGRES_SCHEMA}"')
        )


def run_postgres_migrations() -> None:
    if postgres_engine is None:
        return

    alembic_cfg = Config('alembic.ini')
    command.upgrade(alembic_cfg, 'head')


def get_session_oracle():
    with Session(oracle_engine) as session_oracle:
        yield session_oracle


def get_session_postgres():
    if postgres_engine is None:
        raise RuntimeError('DATABASE_URL não configurada.')

    with Session(postgres_engine) as session_postgres:
        yield session_postgres
