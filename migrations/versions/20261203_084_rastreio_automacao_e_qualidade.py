# ruff: noqa: E501
"""Rastreio de prescrições (automação/conciliação) e avaliações da Qualidade.

Versiona o DDL que o container padrão da API aplicou em produção fora do Git
(recuperação de 03/12/2026). Tudo é idempotente: em produção as colunas, os
índices e a tabela já existem; em ambientes novos são criados. O mesmo SQL
está em docs/oracle/rastreio_automacao_e_qualidade.sql.
"""

from alembic import op

revision = '20261203_084'
down_revision = '20261201_083'
branch_labels = None
depends_on = None

UPGRADE_SQL = """
ALTER TABLE api_prontocardio.agenda_medica_rastreio_prescricoes
    ALTER COLUMN cd_item_agendamento DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS cd_convenio INTEGER,
    ADD COLUMN IF NOT EXISTS cd_con_pla INTEGER,
    ADD COLUMN IF NOT EXISTS grupo_automatico VARCHAR(80),
    ADD COLUMN IF NOT EXISTS tentativas_automaticas INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS ultima_tentativa_em TIMESTAMP,
    ADD COLUMN IF NOT EXISTS erro_ultima_tentativa TEXT,
    ADD COLUMN IF NOT EXISTS notificacao_status VARCHAR(30),
    ADD COLUMN IF NOT EXISTS notificacao_mensagem TEXT,
    ADD COLUMN IF NOT EXISTS data_encerramento_prescricao TIMESTAMP,
    ADD COLUMN IF NOT EXISTS tipo_excecao VARCHAR(50),
    ADD COLUMN IF NOT EXISTS conciliacao_status VARCHAR(40),
    ADD COLUMN IF NOT EXISTS conciliacao_detalhe TEXT,
    ADD COLUMN IF NOT EXISTS conciliado_em TIMESTAMP,
    ADD COLUMN IF NOT EXISTS horario_agendado_original TIMESTAMP,
    ADD COLUMN IF NOT EXISTS cd_agenda_central_original INTEGER;
CREATE INDEX IF NOT EXISTS ix_rastreio_prescricao_conciliacao_status
    ON api_prontocardio.agenda_medica_rastreio_prescricoes (conciliacao_status);
CREATE INDEX IF NOT EXISTS ix_rastreio_prescricao_encerramento
    ON api_prontocardio.agenda_medica_rastreio_prescricoes (data_encerramento_prescricao);
CREATE INDEX IF NOT EXISTS ix_rastreio_prescricao_grupo_automatico
    ON api_prontocardio.agenda_medica_rastreio_prescricoes (grupo_automatico);
CREATE INDEX IF NOT EXISTS ix_rastreio_prescricao_tipo_excecao
    ON api_prontocardio.agenda_medica_rastreio_prescricoes (tipo_excecao);

CREATE TABLE IF NOT EXISTS api_prontocardio.qualidade_avaliacoes (
    id BIGSERIAL PRIMARY KEY,
    admission_id BIGINT NOT NULL,
    patient_name VARCHAR(255) NOT NULL,
    unit_name VARCHAR(120) NOT NULL,
    bed_code VARCHAR(50) NOT NULL,
    answers JSONB NOT NULL,
    findings JSONB NOT NULL DEFAULT '[]'::jsonb,
    observations TEXT,
    created_by VARCHAR(255),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE api_prontocardio.qualidade_avaliacoes
    ADD COLUMN IF NOT EXISTS findings JSONB NOT NULL DEFAULT '[]'::jsonb;
CREATE INDEX IF NOT EXISTS ix_qualidade_avaliacoes_admission
    ON api_prontocardio.qualidade_avaliacoes (admission_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_qualidade_avaliacoes_created_at
    ON api_prontocardio.qualidade_avaliacoes (created_at DESC);
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    raise RuntimeError(
        'Migração irreversível: preserva o histórico do rastreio e as '
        'avaliações da Qualidade.'
    )
