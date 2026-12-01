# ruff: noqa: E501
"""Configuração por Convênio: empresa (CNPJ) do cabeçalho do PDF de recurso.

DDL idempotente; o mesmo SQL está em docs/oracle/prazos_recurso_empresa_emissora.sql.
"""

from alembic import op

revision = '20261201_083'
down_revision = '20261126_082'
branch_labels = None
depends_on = None

UPGRADE_SQL = """
ALTER TABLE api_prontocardio.prazos_recurso_convenio
    ADD COLUMN IF NOT EXISTS empresa_emissora_id integer
    REFERENCES api_prontocardio.empresas_emissoras(id) ON DELETE SET NULL;
"""

DOWNGRADE_SQL = """
ALTER TABLE api_prontocardio.prazos_recurso_convenio
    DROP COLUMN IF EXISTS empresa_emissora_id;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
