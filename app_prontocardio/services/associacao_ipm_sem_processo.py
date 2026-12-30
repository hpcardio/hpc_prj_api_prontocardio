"""Protocolos do demonstrativo IPM sem processo na Associação Manual.

O demonstrativo do IPM traz o protocolo (NR/TRUE), mas não o processo.
O processo vem da cogestão lida no SPU; quando ela não foi lida (PDF não
reconhecido ou processo ainda tramitando), as glosas do protocolo ficam
em ``glossas_nao_vinculadas_ipm`` com motivo ``sem_processo`` e não
chegam ao Follow-Up. Aqui o usuário informa o processo e escolhe a
remessa; a materialização do Airflow usa a associação manual como
contexto do protocolo.
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
from http import HTTPStatus

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

MOTIVO_SEM_PROCESSO = 'sem_processo'
RE_PROCESSO = re.compile(r'^P\d{3,7}/\d{4}$')

SQL_PROTOCOLOS = """
WITH glosas AS (
    SELECT UPPER(BTRIM(numero_protocolo)) AS nr,
           TO_CHAR(data_realizacao, 'MM/YYYY') AS competencia_producao,
           COUNT(*) AS quantidade_glosas,
           COUNT(DISTINCT NULLIF(UPPER(BTRIM(numero_guia_senha)), ''))
               AS quantidade_guias,
           SUM(COALESCE(valor_glosa, 0)) AS valor_glosado,
           MIN(data_realizacao) AS realizacao_inicio,
           MAX(data_realizacao) AS realizacao_fim
      FROM api_prontocardio.glossas_nao_vinculadas_ipm
     WHERE motivo = 'sem_processo'
       AND NULLIF(BTRIM(numero_protocolo), '') IS NOT NULL
       AND data_realizacao IS NOT NULL
     GROUP BY 1, 2
), filtradas AS (
    SELECT *
      FROM glosas
     WHERE (CAST(:nr AS TEXT) IS NULL OR nr LIKE :nr)
       AND (
           CAST(:competencia AS TEXT) IS NULL
           OR competencia_producao = :competencia
       )
), protocolos AS (
    SELECT UPPER(BTRIM(numero_protocolo)) AS nr,
           MAX(valor_protocolo) AS valor_protocolo
      FROM api_prontocardio.demonstrativo_processos_ipm
     WHERE UPPER(BTRIM(numero_protocolo)) IN (SELECT nr FROM filtradas)
     GROUP BY 1
)
SELECT f.*,
       p.valor_protocolo,
       assoc.id AS associacao_id,
       assoc.numero_processo AS associacao_processo,
       assoc.cd_remessa AS associacao_remessa,
       assoc.data_criacao AS associacao_em,
       usuario.nome AS associacao_usuario,
       COUNT(*) OVER () AS total,
       COUNT(assoc.id) OVER () AS total_associados,
       SUM(f.valor_glosado) OVER () AS total_valor_glosado
  FROM filtradas AS f
  LEFT JOIN protocolos AS p ON p.nr = f.nr
  LEFT JOIN api_prontocardio.associacoes_remessas_ipm_manuais AS assoc
    ON UPPER(BTRIM(assoc.nr)) = f.nr
   AND assoc.competencia_producao = f.competencia_producao
  LEFT JOIN api_prontocardio.usuarios_api AS usuario
    ON usuario.id = assoc.usuario_id
 ORDER BY RIGHT(f.competencia_producao, 4) DESC,
          LEFT(f.competencia_producao, 2) DESC,
          f.nr
 LIMIT :limit OFFSET :offset
"""

# Remessas do MV que contêm guias das glosas do protocolo. A guia do
# demonstrativo é a mesma guia lançada no MV; a remessa com mais guias em
# comum é a sugestão.
SQL_REMESSAS_SUGERIDAS = """
WITH guias AS (
    SELECT DISTINCT
           UPPER(BTRIM(numero_protocolo)) AS nr,
           TO_CHAR(data_realizacao, 'MM/YYYY') AS competencia_producao,
           UPPER(BTRIM(numero_guia_senha)) AS guia
      FROM api_prontocardio.glossas_nao_vinculadas_ipm
     WHERE motivo = 'sem_processo'
       AND UPPER(BTRIM(numero_protocolo)) = ANY(:nrs)
       AND NULLIF(BTRIM(numero_guia_senha), '') IS NOT NULL
), itens AS (
    SELECT DISTINCT item.cd_remessa, UPPER(BTRIM(item.nr_guia)) AS guia
      FROM api_prontocardio_staging.ipm_itens_oracle AS item
     WHERE UPPER(BTRIM(COALESCE(item.nr_guia, '')))
           IN (SELECT guia FROM guias)
)
SELECT guias.nr,
       guias.competencia_producao,
       itens.cd_remessa,
       COUNT(DISTINCT guias.guia) AS guias_encontradas,
       remessa.competencia,
       remessa.valor_total
  FROM guias
  JOIN itens ON itens.guia = guias.guia
  LEFT JOIN api_prontocardio_staging.ipm_remessas_oracle AS remessa
    ON remessa.cd_remessa = itens.cd_remessa
 GROUP BY guias.nr, guias.competencia_producao, itens.cd_remessa,
          remessa.competencia, remessa.valor_total
"""

# Processos que já citam a remessa (relatório do SPU ou planilha de
# conciliação), só como pista para o usuário.
SQL_PROCESSOS_DAS_REMESSAS = """
SELECT DISTINCT cd_remessa, UPPER(BTRIM(numero_processo)) AS processo
  FROM api_prontocardio.processos_relatorios_ipm
 WHERE cd_remessa = ANY(:remessas)
   AND NULLIF(BTRIM(numero_processo), '') IS NOT NULL
UNION
SELECT DISTINCT vinculo.cd_remessa,
       UPPER(BTRIM(conciliacao.processo_recebimento))
  FROM api_prontocardio.conciliacoes_faturamento_remessas AS vinculo
  JOIN api_prontocardio.conciliacoes_faturamento AS conciliacao
    ON conciliacao.id = vinculo.conciliacao_id
 WHERE vinculo.cd_remessa = ANY(:remessas)
   AND NULLIF(BTRIM(conciliacao.processo_recebimento), '') IS NOT NULL
"""

SQL_ORIGEM_SEM_PROCESSO = """
SELECT EXISTS (
    SELECT 1
      FROM api_prontocardio.glossas_nao_vinculadas_ipm
     WHERE motivo = 'sem_processo'
       AND UPPER(BTRIM(numero_protocolo)) = :nr
       AND TO_CHAR(data_realizacao, 'MM/YYYY') = :competencia
)
"""

SQL_PROCESSO_EXISTE = """
SELECT EXISTS (
    SELECT 1
      FROM api_prontocardio.processos_ipm
     WHERE UPPER(BTRIM(numero_processo)) = :processo
)
"""

SQL_REMESSA_TEM_GUIA_DO_PROTOCOLO = """
SELECT EXISTS (
    SELECT 1
      FROM api_prontocardio_staging.ipm_itens_oracle AS item
     WHERE item.cd_remessa = :cd_remessa
       AND UPPER(BTRIM(COALESCE(item.nr_guia, ''))) IN (
           SELECT UPPER(BTRIM(glosa.numero_guia_senha))
             FROM api_prontocardio.glossas_nao_vinculadas_ipm AS glosa
            WHERE glosa.motivo = 'sem_processo'
              AND UPPER(BTRIM(glosa.numero_protocolo)) = :nr
              AND TO_CHAR(glosa.data_realizacao, 'MM/YYYY') = :competencia
              AND NULLIF(BTRIM(glosa.numero_guia_senha), '') IS NOT NULL
       )
)
"""


def _dinheiro(valor) -> Decimal:
    return Decimal(str(valor or 0)).quantize(Decimal('0.01'))


def montar_remessas_sugeridas(
    linhas: Iterable[Mapping],
    processos_por_remessa: Mapping[int, list[str]],
    valores_protocolo: Mapping[tuple[str, str], Decimal | None],
) -> dict[tuple[str, str], list[dict]]:
    """Remessas candidatas de cada protocolo, da mais provável à menos."""
    sugestoes: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for linha in linhas:
        chave = (linha['nr'], linha['competencia_producao'])
        valor_total = (
            _dinheiro(linha['valor_total'])
            if linha.get('valor_total') is not None
            else None
        )
        valor_protocolo = valores_protocolo.get(chave)
        sugestoes[chave].append({
            'cd_remessa': int(linha['cd_remessa']),
            'competencia': linha.get('competencia'),
            'valor_total': valor_total,
            'guias_encontradas': int(linha['guias_encontradas']),
            'valor_igual_protocolo': (
                valor_total is not None
                and valor_protocolo is not None
                and valor_total == _dinheiro(valor_protocolo)
            ),
            'processos': sorted(
                processos_por_remessa.get(int(linha['cd_remessa']), [])
            ),
        })
    for lista in sugestoes.values():
        lista.sort(
            key=lambda item: (
                -item['guias_encontradas'],
                not item['valor_igual_protocolo'],
                item['cd_remessa'],
            )
        )
    return dict(sugestoes)


def montar_protocolo(linha: Mapping, remessas_sugeridas: list[dict]) -> dict:
    associacao = None
    if linha.get('associacao_id') is not None:
        associacao = {
            'id': int(linha['associacao_id']),
            'numero_processo': linha['associacao_processo'],
            'cd_remessa': int(linha['associacao_remessa']),
            'usuario_nome': linha.get('associacao_usuario'),
            'data_criacao': linha.get('associacao_em'),
        }
    return {
        'nr': linha['nr'],
        'competencia_producao': linha['competencia_producao'],
        'quantidade_glosas': int(linha['quantidade_glosas']),
        'quantidade_guias': int(linha['quantidade_guias']),
        'valor_glosado': _dinheiro(linha['valor_glosado']),
        'valor_protocolo': (
            _dinheiro(linha['valor_protocolo'])
            if linha.get('valor_protocolo') is not None
            else None
        ),
        'realizacao_inicio': linha.get('realizacao_inicio'),
        'realizacao_fim': linha.get('realizacao_fim'),
        'associacao': associacao,
        'remessas_sugeridas': remessas_sugeridas,
    }


def consultar_protocolos_sem_processo(
    session: Session,
    *,
    nr: str | None,
    competencia: str | None,
    limit: int,
    offset: int,
) -> dict:
    termo_nr = str(nr or '').strip().upper()
    linhas = (
        session
        .execute(
            text(SQL_PROTOCOLOS),
            {
                'nr': f'%{termo_nr}%' if termo_nr else None,
                'competencia': str(competencia or '').strip() or None,
                'limit': limit,
                'offset': offset,
            },
        )
        .mappings()
        .all()
    )
    sugestoes: dict[tuple[str, str], list[dict]] = {}
    if linhas:
        remessas = (
            session
            .execute(
                text(SQL_REMESSAS_SUGERIDAS),
                {'nrs': sorted({linha['nr'] for linha in linhas})},
            )
            .mappings()
            .all()
        )
        processos_por_remessa: dict[int, list[str]] = defaultdict(list)
        codigos = sorted({int(linha['cd_remessa']) for linha in remessas})
        if codigos:
            for linha in session.execute(
                text(SQL_PROCESSOS_DAS_REMESSAS), {'remessas': codigos}
            ).mappings():
                processos_por_remessa[int(linha['cd_remessa'])].append(
                    linha['processo']
                )
        sugestoes = montar_remessas_sugeridas(
            remessas,
            processos_por_remessa,
            {
                (linha['nr'], linha['competencia_producao']): (
                    linha['valor_protocolo']
                )
                for linha in linhas
            },
        )
    primeira = linhas[0] if linhas else {}
    return {
        'protocolos': [
            montar_protocolo(
                linha,
                sugestoes.get(
                    (linha['nr'], linha['competencia_producao']), []
                ),
            )
            for linha in linhas
        ],
        'total': int(primeira.get('total') or 0),
        'limit': limit,
        'offset': offset,
        'resumo': {
            'protocolos': int(primeira.get('total') or 0),
            'associados': int(primeira.get('total_associados') or 0),
            'valor_glosado': _dinheiro(primeira.get('total_valor_glosado')),
        },
    }


def validar_origem_sem_processo(
    session: Session,
    *,
    processo: str,
    competencia: str,
    nr: str,
    cd_remessa: int,
) -> bool:
    """Valida a associação de um protocolo sem processo.

    Retorna False quando o protocolo não está entre os sem processo (a
    validação comum segue). Recusa processo que não foi lido do SPU e
    remessa sem nenhuma guia do protocolo.
    """
    parametros = {'nr': nr, 'competencia': competencia}
    if not session.scalar(text(SQL_ORIGEM_SEM_PROCESSO), parametros):
        return False
    if not RE_PROCESSO.fullmatch(processo) or not session.scalar(
        text(SQL_PROCESSO_EXISTE), {'processo': processo}
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                f'Processo {processo} não encontrado entre os processos '
                'IPM lidos do SPU. Confira o número (ex.: P389864/2026).'
            ),
        )
    if not session.scalar(
        text(SQL_REMESSA_TEM_GUIA_DO_PROTOCOLO),
        {**parametros, 'cd_remessa': cd_remessa},
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=(
                f'A remessa {cd_remessa} não tem nenhuma guia das glosas '
                f'do protocolo {nr}.'
            ),
        )
    return True
