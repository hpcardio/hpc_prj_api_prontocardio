-- Configuração por Convênio: empresa (CNPJ) que aparece no cabeçalho do PDF de recurso.
-- Idempotente. Mesmo SQL da migration 20261201_083.
ALTER TABLE api_prontocardio.prazos_recurso_convenio
    ADD COLUMN IF NOT EXISTS empresa_emissora_id integer
    REFERENCES api_prontocardio.empresas_emissoras(id) ON DELETE SET NULL;

-- Rollback:
-- ALTER TABLE api_prontocardio.prazos_recurso_convenio DROP COLUMN IF EXISTS empresa_emissora_id;
