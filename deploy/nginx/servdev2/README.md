# nginx do servdev2

`default.conf.template` é o template do nginx que atende `apihpc.hospitalprontocardio.com.br`
(API ProntoCardio / Receita Certa) e `rede.hospitalprontocardio.com.br` (Django do rede-api).
Ele foi trazido **sem alteração** do template em produção (sha256 começando com `fff5e0790bf2bef2`),
que estava fora do Git em `/home/admpronto/hpc_projetos/api-rede/server/nginx.conf`.

A imagem oficial do nginx renderiza o template com `envsubst` ao iniciar. A única variável usada é
`$APP_HOST_PORT` (upstream `app`, hoje `db:80`). As demais `$...` são variáveis do próprio nginx.

## Rotas que dependem de release específico

| Rota | Upstream |
|---|---|
| `/app_glosas/financeiro/contas-a-pagar*`, `/app_glosas/financeiro/contas-a-receber*` | `api_prontocardio_payables` |
| `= /app_glosas/glosas` (registro das tratativas de glosa) | `api_prontocardio_payables` |
| `= /app_glosas/glosas/recurso.pdf` (PDF da Triagem) | `api_prontocardio_payables` |
| `= /app_glosas/prazos-recurso-convenio` (Configuração por Convênio) | `api_prontocardio_payables` |
| `= /app_glosas/financeiro/conciliacao-faturamento/glosas-pendentes/recurso.pdf` (PDF da Follow-Up) | `api_prontocardio_payables` |
| `^~ /biq/conferencia-nfs-medicos` | `api_prontocardio_conferencia_nfs` |
| `location /` do `apihpc` (rotas sem regra própria) | `api_prontocardio` (container padrão) |

O template também tem regras próprias já existentes (Open Finance, origem da rede, fornecedores públicos), mantidas como estavam.

Os testes em `tests/test_nginx_servdev2.py` garantem essas rotas.

## Validação local

```sh
# certificados de teste em $T/le/live/<dominio>/ e upstreams resolvendo para o localhost
docker run --rm -e APP_HOST_PORT=127.0.0.1:80 \
  --add-host api-prontocardio-payables-approved:127.0.0.1 \
  --add-host api-prontocardio-conferencia-nfs:127.0.0.1 \
  -v $PWD/deploy/nginx/servdev2/default.conf.template:/etc/nginx/templates/default.conf.template:ro \
  -v $T/le:/etc/letsencrypt:ro nginx:stable-alpine3.19-slim \
  sh -c '/docker-entrypoint.d/20-envsubst-on-templates.sh >/dev/null && nginx -t'
```

## Deploy (somente após merge, com o SHA aprovado)

1. Release imutável: `/home/admpronto/apps/api-prontocardio-releases/<SHA>`, clonado do repositório oficial,
   com HEAD igual ao SHA, `git status --porcelain` vazio e SHA contido em `origin/main`.
2. Backup do template atual e do `/etc/nginx/conf.d/default.conf` do container, mais o
   `docker inspect nginx`.
3. Validar o template novo **antes** de trocar: renderizar com `envsubst` usando o mesmo
   `APP_HOST_PORT` e rodar `nginx -t` dentro do container atual, apontando para o arquivo
   renderizado num caminho temporário.
4. Symlink canônico `/home/admpronto/apps/nginx-servdev2/current -> <release>`, atualizado só depois
   do container saudável.
5. Recriar só o serviço nginx com este compose:

   ```sh
   NGINX_RELEASE_DIR=/home/admpronto/apps/api-prontocardio-releases/<SHA> \
     docker compose -f $NGINX_RELEASE_DIR/deploy/nginx/servdev2/compose.yml up -d --no-deps nginx
   ```

   A recriação derruba as portas 80/443 por alguns segundos (os dois domínios).
6. Validação: `nginx -t`, `com.docker.compose.project.config_files` apontando para o release, mount do
   template vindo do release, respostas 401/200 esperadas nas rotas da tabela e no `rede`.

## Rollback

Recriar o nginx pelo compose anterior do `api-rede`:

```sh
cd /home/admpronto/hpc_projetos/api-rede && docker compose up -d --no-deps nginx
```

O template do checkout antigo permanece intacto (e com os backups) durante a homologação.
