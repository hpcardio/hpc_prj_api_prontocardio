# ruff: noqa: E501
"""Conferência fiscal do extrato médico: vínculo médico (CRM) x CNPJ da PJ.

Tabela nova, aditiva; DDL idempotente; o mesmo SQL está em docs/oracle/biq_medico_pj.sql.
"""

from alembic import op

revision = '20261130_083'
down_revision = '20261126_082'
branch_labels = None
depends_on = None

UPGRADE_SQL = """
CREATE TABLE IF NOT EXISTS api_prontocardio.biq_medico_pj (
    id bigserial PRIMARY KEY,
    crm varchar(20) NOT NULL,
    cd_prestador integer,
    nm_medico varchar(200) NOT NULL,
    prestador_cnpj varchar(14) NOT NULL,
    prestador varchar(200),
    usuario_id integer,
    atualizado_em timestamp NOT NULL DEFAULT timezone('America/Sao_Paulo', now()),
    CONSTRAINT biq_medico_pj_crm_cnpj UNIQUE (crm, prestador_cnpj)
);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS api_prontocardio.biq_medico_pj;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
