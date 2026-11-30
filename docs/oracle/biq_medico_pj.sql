-- Conferência fiscal do extrato médico: vínculo médico (CRM) x PJ que emite a
-- NFS-e (CNPJ). Postgres (schema api_prontocardio). DDL idempotente; o mesmo
-- SQL é aplicado sob demanda (DDL_VINCULOS em
-- routers/biq_conferencia_nfs.py) no primeiro vínculo salvo, sem migration.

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
