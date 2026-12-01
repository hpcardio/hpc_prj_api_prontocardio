# ruff: noqa: E501, PLR0913
"""Conferência fiscal do extrato médico: extratos do ProntoEscala x NFS-e tomadas.

O ProntoEscala envia as linhas por médico dos extratos de Plantões UTI/
Emergência, Admissões Eletivas e Altas; a API localiza as NFS-e tomadas
(ISS + manuais), rateia o líquido por coluna e traz pagamento/banco do MV.
Nada é gravado no MV; o único dado gravado é o vínculo médico x CNPJ da PJ.
"""

import re
from datetime import date, datetime
from decimal import Decimal
from http import HTTPStatus
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app_prontocardio.database import get_session_oracle, get_session_postgres
from app_prontocardio.routers.biq import ValidaUsuarioAtual
from app_prontocardio.routers.contas_pagar_nfse import (
    SQL_TABELA_NFSE,
    SQL_TABELA_SITUACAO,
    nfse_cancelada,
    status_nfse,
)
from app_prontocardio.services.conferencia_nfs_medicos import (
    COLUNAS,
    Medico,
    Nota,
    chave_documento,
    conciliar,
    dinheiro,
    janela_emissao,
    somente_digitos,
)
from app_prontocardio.services.nfse_manuais import FONTE_NFSE_RECEBIDAS
from app_prontocardio.services.payables_mv import read_payables_rows

router = APIRouter(prefix='/biq/conferencia-nfs-medicos', tags=['biq'])

SessionPostgres = Annotated[Session, Depends(get_session_postgres)]
SessionOracle = Annotated[Session, Depends(get_session_oracle)]

FUSO = ZoneInfo('America/Sao_Paulo')
LOTE_IN_ORACLE = 900
MESES_BUSCA_PAGAMENTO = 6
RETENCOES = ('valor_ir', 'valor_pis', 'valor_cofins', 'valor_csll', 'valor_inss', 'valor_iss_retido', 'outras_retencoes')

_SQL_NOTAS = """
SELECT n.prestador_cnpj, n.prestador_razao_social, n.numero_nfse, n.data_hora,
       n.valor_servicos, n.valor_liquido_nfse, n.tomador_cnpj, n.discriminacao, n.origem_nfse,
       {retencoes},
       CASE WHEN coalesce(n.cancelamento_data_hora, '') <> ''
              OR coalesce(n.motivo_cancelamento_nfse, '') <> ''
            THEN 'CANCELADA' END AS situacao_xml,
       {situacao_portal}
  FROM {fonte} n
  {join_situacao}
 WHERE n.data_hora IS NOT NULL
   AND (n.data_hora AT TIME ZONE 'America/Sao_Paulo')::date >= CAST(:desde AS date)
   AND (n.data_hora AT TIME ZONE 'America/Sao_Paulo')::date < CAST(:ate AS date)
"""
SQL_NOTAS = text(_SQL_NOTAS.format(
    retencoes=', '.join(f'n.{c}' for c in RETENCOES),
    fonte=FONTE_NFSE_RECEBIDAS,
    situacao_portal='s.situacao AS situacao_portal',
    join_situacao="""LEFT JOIN api_prontocardio.nfse_xml_tomador_situacao s
         ON s.prestador_cnpj = regexp_replace(n.prestador_cnpj, '\\D', '', 'g')
        AND s.numero_nfse = n.numero_nfse""",
))
SQL_NOTAS_SEM_SITUACAO = text(_SQL_NOTAS.format(
    retencoes=', '.join(f'n.{c}' for c in RETENCOES),
    fonte=FONTE_NFSE_RECEBIDAS,
    situacao_portal='NULL AS situacao_portal',
    join_situacao='',
))

# DDL sob demanda (como as NFS-e manuais): sem migração Alembic, para não
# deixar o banco compartilhado numa revisão que outras imagens da API não conhecem.
DDL_VINCULOS = (
    """CREATE TABLE IF NOT EXISTS api_prontocardio.biq_medico_pj (
        id bigserial PRIMARY KEY,
        crm varchar(20) NOT NULL,
        cd_prestador integer,
        nm_medico varchar(200) NOT NULL,
        prestador_cnpj varchar(14) NOT NULL,
        prestador varchar(200),
        usuario_id integer,
        atualizado_em timestamp NOT NULL DEFAULT timezone('America/Sao_Paulo', now()),
        CONSTRAINT biq_medico_pj_crm_cnpj UNIQUE (crm, prestador_cnpj)
    )""",
)

SQL_TABELA_VINCULOS = text(
    "SELECT to_regclass('api_prontocardio.biq_medico_pj') IS NOT NULL AS existe"
)
SQL_VINCULOS = text("""
SELECT id, crm, cd_prestador, nm_medico, prestador_cnpj, prestador, usuario_id, atualizado_em
  FROM api_prontocardio.biq_medico_pj
 ORDER BY nm_medico, prestador_cnpj
""")
SQL_UPSERT_VINCULO = text("""
INSERT INTO api_prontocardio.biq_medico_pj
    (crm, cd_prestador, nm_medico, prestador_cnpj, prestador, usuario_id, atualizado_em)
VALUES (:crm, :cd_prestador, :nm_medico, :prestador_cnpj, :prestador, :usuario_id,
        timezone('America/Sao_Paulo', now()))
ON CONFLICT (crm, prestador_cnpj) DO UPDATE SET
    cd_prestador = EXCLUDED.cd_prestador,
    nm_medico = EXCLUDED.nm_medico,
    prestador = EXCLUDED.prestador,
    usuario_id = EXCLUDED.usuario_id,
    atualizado_em = EXCLUDED.atualizado_em
RETURNING id
""")
SQL_EXCLUI_VINCULO = text('DELETE FROM api_prontocardio.biq_medico_pj WHERE id = :id RETURNING id')

# Títulos do MV por fornecedor + documento, com a última baixa e a conta usada.
# A PJ pode repetir o número da nota (série/município); o serviço escolhe o título
# pelo valor bruto e pela data de lançamento (escolher_titulo).
SQL_PAGAMENTOS_MV = text("""
SELECT REGEXP_REPLACE(f.nr_cgc_cpf, '[^0-9]', '') AS cnpj,
       c.nr_documento AS nr_documento,
       c.cd_con_pag AS cd_con_pag,
       MAX(c.vl_bruto_conta) AS vl_bruto_conta,
       MAX(c.dt_lancamento) AS dt_lancamento,
       MAX(p.dt_pagamento) AS dt_pagamento,
       SUM(p.vl_pago) AS vl_pago,
       MAX(cc.ds_con_cor) KEEP (DENSE_RANK LAST ORDER BY p.dt_pagamento NULLS FIRST) AS ds_con_cor,
       MAX(b.nm_banco) KEEP (DENSE_RANK LAST ORDER BY p.dt_pagamento NULLS FIRST) AS nm_banco
  FROM dbamv.con_pag c
  JOIN dbamv.fornecedor f ON f.cd_fornecedor = c.cd_fornecedor
  LEFT JOIN dbamv.itcon_pag i ON i.cd_con_pag = c.cd_con_pag
  LEFT JOIN dbamv.pagcon_pag p ON p.cd_itcon_pag = i.cd_itcon_pag
  LEFT JOIN dbamv.con_cor cc ON cc.cd_con_cor = p.cd_con_cor
  LEFT JOIN dbamv.banco b ON b.cd_banco = cc.cd_banco
 WHERE c.dt_lancamento >= ADD_MONTHS(TRUNC(SYSDATE), -:meses)
   AND REGEXP_REPLACE(f.nr_cgc_cpf, '[^0-9]', '') IN :cnpjs
 GROUP BY REGEXP_REPLACE(f.nr_cgc_cpf, '[^0-9]', ''), c.nr_documento, c.cd_con_pag
""").bindparams(bindparam('cnpjs', expanding=True))


class LinhaMedico(BaseModel):
    nome: str = Field(min_length=2, max_length=200)
    crm: str | None = Field(default=None, max_length=20)
    cd_prestador: int | None = None
    valores: dict[str, Decimal] = Field(default_factory=dict)

    @field_validator('valores')
    @classmethod
    def colunas_conhecidas(cls, valores: dict[str, Decimal]) -> dict[str, Decimal]:
        desconhecidas = sorted(set(valores) - set(COLUNAS))
        if desconhecidas:
            raise ValueError(f'Colunas desconhecidas: {", ".join(desconhecidas)}')
        return valores


class PedidoConferencia(BaseModel):
    competencia: str = Field(pattern=r'^\d{4}-(0[1-9]|1[0-2])$')
    medicos: list[LinhaMedico] = Field(max_length=500)


class Vinculo(BaseModel):
    crm: str = Field(min_length=3, max_length=20)
    prestador_cnpj: str = Field(min_length=11, max_length=18)
    nm_medico: str = Field(min_length=2, max_length=200)
    cd_prestador: int | None = None
    prestador: str | None = Field(default=None, max_length=200)


def _competencia(valor: str) -> date:
    ano, mes = valor.split('-')
    return date(int(ano), int(mes), 1)


def _data_emissao(valor) -> date | None:
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return (valor.astimezone(FUSO) if valor.tzinfo else valor).date()
    return valor if isinstance(valor, date) else None


def _notas(session: Session, competencia: date) -> list[Nota]:
    if not session.execute(SQL_TABELA_NFSE).scalar_one():
        return []
    sql = SQL_NOTAS if session.execute(SQL_TABELA_SITUACAO).scalar_one() else SQL_NOTAS_SEM_SITUACAO
    desde, ate = janela_emissao(competencia)
    linhas = session.execute(sql, {'desde': desde.isoformat(), 'ate': ate.isoformat()}).mappings().all()
    notas = []
    for linha in linhas:
        if nfse_cancelada(status_nfse(linha['situacao_xml'], linha['situacao_portal'])):
            continue
        notas.append(Nota(
            prestador_cnpj=somente_digitos(linha['prestador_cnpj']),
            prestador=linha['prestador_razao_social'] or '',
            numero_nfse=str(linha['numero_nfse'] or '').strip(),
            data_emissao=_data_emissao(linha['data_hora']),
            valor_servicos=dinheiro(linha['valor_servicos']),
            valor_liquido=dinheiro(linha['valor_liquido_nfse']),
            discriminacao=re.sub(r'\s+', ' ', linha['discriminacao'] or '').strip(),
            tomador_cnpj=somente_digitos(linha['tomador_cnpj']),
            retencoes={c: dinheiro(linha[c]) for c in RETENCOES},
            origem=linha['origem_nfse'] or 'iss',
        ))
    return notas


def _vinculos(session: Session) -> list[dict]:
    if not session.execute(SQL_TABELA_VINCULOS).scalar_one():
        return []
    return [dict(v) for v in session.execute(SQL_VINCULOS).mappings().all()]


def _iso(valor) -> str | None:
    if isinstance(valor, datetime):
        return valor.date().isoformat()
    return valor.isoformat() if valor else None


def _pagamentos(oracle: Session, cnpjs: list[str]) -> dict[tuple[str, str], list[dict]]:
    """Todos os títulos de cada fornecedor + documento (pode haver mais de um)."""
    pagamentos: dict[tuple[str, str], list[dict]] = {}
    unicos = sorted({c for c in cnpjs if c})
    for inicio in range(0, len(unicos), LOTE_IN_ORACLE):
        lote = unicos[inicio:inicio + LOTE_IN_ORACLE]
        for linha in read_payables_rows(oracle, SQL_PAGAMENTOS_MV, {'cnpjs': lote, 'meses': MESES_BUSCA_PAGAMENTO}):
            banco = ' - '.join(p for p in (linha['nm_banco'], linha['ds_con_cor']) if p) or None
            pagamentos.setdefault((linha['cnpj'], chave_documento(linha['nr_documento'])), []).append({
                'cd_con_pag': int(linha['cd_con_pag']),
                'vl_bruto_conta': float(linha['vl_bruto_conta']) if linha.get('vl_bruto_conta') is not None else None,
                'dt_lancamento': _iso(linha.get('dt_lancamento')),
                'dt_pagamento': _iso(linha['dt_pagamento']),
                'vl_pago': float(linha['vl_pago']) if linha['vl_pago'] is not None else None,
                'banco': banco,
            })
    return pagamentos


@router.post('')
def conferir(
    pedido: PedidoConferencia,
    usuario_atual: ValidaUsuarioAtual,
    session: SessionPostgres,
    oracle: SessionOracle,
):
    """Planilha de conferência fiscal da competência (uma linha por médico)."""
    del usuario_atual
    competencia = _competencia(pedido.competencia)
    medicos = [
        Medico(
            nome=m.nome.strip(),
            crm=m.crm,
            cd_prestador=m.cd_prestador,
            valores={c: dinheiro(m.valores.get(c)) for c in COLUNAS},
        )
        for m in pedido.medicos
    ]
    notas = _notas(session, competencia)
    vinculos: dict[str, set[str]] = {}
    for v in _vinculos(session):
        vinculos.setdefault(somente_digitos(v['crm']).lstrip('0'), set()).add(v['prestador_cnpj'])
    try:
        pagamentos = _pagamentos(oracle, [n.prestador_cnpj for n in notas])
        aviso_mv = None
    except Exception:  # noqa: BLE001 -- sem MV a conferência sai sem pagamento, não falha
        pagamentos = {}
        aviso_mv = 'Não foi possível consultar os pagamentos no MV; DT. PGTO e banco ficaram em branco.'
    resultado = conciliar(competencia, medicos, notas, vinculos, pagamentos)
    resultado['aviso_mv'] = aviso_mv
    if not notas:
        resultado['aviso'] = 'Nenhuma NFS-e tomada encontrada na janela de emissão da competência.'
    return resultado


@router.get('/vinculos')
def listar_vinculos(usuario_atual: ValidaUsuarioAtual, session: SessionPostgres):
    del usuario_atual
    return {'vinculos': [
        {**v, 'atualizado_em': v['atualizado_em'].isoformat() if v.get('atualizado_em') else None}
        for v in _vinculos(session)
    ]}


@router.put('/vinculos')
def salvar_vinculo(vinculo: Vinculo, usuario_atual: ValidaUsuarioAtual, session: SessionPostgres):
    """Confirma que a PJ (CNPJ) emite as notas do médico (CRM)."""
    crm = somente_digitos(vinculo.crm).lstrip('0')
    cnpj = somente_digitos(vinculo.prestador_cnpj)
    if not crm:
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, 'CRM inválido.')
    if len(cnpj) not in (11, 14):
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, 'CNPJ/CPF do prestador inválido.')
    for ddl in DDL_VINCULOS:
        session.execute(text(ddl))
    novo_id = session.execute(SQL_UPSERT_VINCULO, {
        'crm': crm,
        'cd_prestador': vinculo.cd_prestador,
        'nm_medico': vinculo.nm_medico.strip(),
        'prestador_cnpj': cnpj,
        'prestador': (vinculo.prestador or '').strip() or None,
        'usuario_id': usuario_atual.id,
    }).scalar_one()
    session.commit()
    return {'id': novo_id, 'crm': crm, 'prestador_cnpj': cnpj}


@router.delete('/vinculos/{vinculo_id}')
def excluir_vinculo(vinculo_id: int, usuario_atual: ValidaUsuarioAtual, session: SessionPostgres):
    del usuario_atual
    excluido = session.execute(SQL_EXCLUI_VINCULO, {'id': vinculo_id}).scalar_one_or_none()
    if excluido is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, 'Vínculo não encontrado.')
    session.commit()
    return {'id': excluido}
