"""Prorrogação de vencimento de parcela do Contas a Pagar no MV.

Reproduz o "Prorrogar" da Central de Pagamento (M_TIPDOC), capturado em
28/12/2026 (QueryDetect, ``prorrogacao_vencimento_20261228``):

1. trava e lê a parcela (``ITCON_PAG``, ``FOR UPDATE NOWAIT``);
2. confere o motivo (``MOTIVO_PRORROGACAO`` ativo, ``tp_motivo = 'P'``);
3. ``dbamv.pack_financ.prc_valida_imposto(parcela, novo)``: recalcula o
   vencimento dos impostos da parcela; recusa (-20111) se algum imposto já
   foi exportado para a contabilidade;
4. ``UPDATE ITCON_PAG``: ``dt_vencimento`` e ``dt_prevista_pag`` = novo;
5. ``INSERT HISTORICO_PRORROGACAO`` (``tp_prorrogacao = 'PAG'``, usuário =
   login MV).

Tudo na mesma transação da sessão MV do operador (``RC_PROXY[login]``);
quem chama faz o commit ou o rollback. Os triggers do MV gravam LOG_FNFI e
LOG_CON_PAG_CON_REC. O MV não controla esta ação por usuário × processo
(não há operação de prorrogação em PROCESSO_OPERACAO); o acesso é o da tela.
"""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from http import HTTPStatus

SQL_PARCELA = """
SELECT i.cd_itcon_pag, i.cd_con_pag, i.nr_parcela, i.dt_vencimento,
       i.vl_duplicata, NVL(i.vl_soma_pago, 0) AS vl_soma_pago,
       c.cd_multi_empresa
  FROM dbamv.itcon_pag i
  JOIN dbamv.con_pag c ON c.cd_con_pag = i.cd_con_pag
 WHERE i.cd_itcon_pag = :parcela
   FOR UPDATE OF i.dt_vencimento NOWAIT
"""

SQL_MOTIVO = """
SELECT ds_motivo_prorrogacao
  FROM dbamv.motivo_prorrogacao
 WHERE cd_motivo_prorrogacao = :motivo
   AND sn_ativo = 'S'
   AND tp_motivo = 'P'
"""

SQL_VALIDA_IMPOSTO = (
    'BEGIN dbamv.pack_financ.prc_valida_imposto(:parcela, :novo); END;'
)

SQL_VENCIMENTO = """
UPDATE dbamv.itcon_pag
   SET dt_vencimento = :novo, dt_prevista_pag = :novo
 WHERE cd_itcon_pag = :parcela
"""

SQL_HISTORICO = """
INSERT INTO dbamv.historico_prorrogacao (
    cd_historico_prorrogacao, cd_itcon_pag, cd_motivo_prorrogacao,
    dt_prorrogacao, dt_vencimento_ant, dt_vencimento_nova, ds_observacao,
    cd_usuario, tp_prorrogacao
) VALUES (
    dbamv.seq_historico_prorrogacao.NEXTVAL, :parcela, :motivo, :agora,
    :anterior, :novo, :observacao, :login, 'PAG'
) RETURNING cd_historico_prorrogacao INTO :codigo
"""

# Proteção contra erro de digitação (ex.: ano 2028 no lugar de 2026).
DIAS_PARA_TRAS = 31
DIAS_PARA_FRENTE = 366
RE_ORA = re.compile(r'ORA-(\d{5}): ?([^\n]*)')


class ProrrogacaoRecusada(Exception):
    def __init__(self, mensagem: str, status: int = HTTPStatus.CONFLICT):
        super().__init__(mensagem)
        self.mensagem = mensagem
        self.status = status


def _data(valor) -> date | None:
    if isinstance(valor, datetime):
        return valor.date()
    return valor


def _meia_noite(dia: date) -> datetime:
    return datetime(dia.year, dia.month, dia.day)


def erro_oracle(exc: Exception) -> tuple[int | None, str]:
    """(código ORA, mensagem) do primeiro erro, sem o SQL nem os binds."""
    encontrado = RE_ORA.search(str(exc))
    if not encontrado:
        return None, type(exc).__name__
    return int(encontrado.group(1)), encontrado.group(2).strip()[:400]


def validar_datas(novo: date, hoje: date) -> None:
    if novo < hoje - timedelta(days=DIAS_PARA_TRAS):
        raise ProrrogacaoRecusada(
            f'O novo vencimento não pode ser mais de {DIAS_PARA_TRAS} dias '
            'antes de hoje.',
            HTTPStatus.UNPROCESSABLE_ENTITY,
        )
    if novo > hoje + timedelta(days=DIAS_PARA_FRENTE):
        raise ProrrogacaoRecusada(
            'O novo vencimento passa de um ano. Confira a data '
            '(para prazos maiores, use o MV).',
            HTTPStatus.UNPROCESSABLE_ENTITY,
        )


def _executar(cursor, sql, binds):
    try:
        cursor.execute(sql, binds)
    except Exception as exc:
        codigo, mensagem = erro_oracle(exc)
        if codigo == 54:  # noqa: PLR2004 - ORA-00054: linha travada
            raise ProrrogacaoRecusada(
                'A parcela está aberta para edição no MV agora. '
                'Tente de novo em instantes.'
            ) from exc
        if codigo == 20111:  # noqa: PLR2004 - prc_valida_imposto
            raise ProrrogacaoRecusada(
                'O MV não permite: há imposto desta parcela já exportado '
                f'para a contabilidade. {mensagem}'
            ) from exc
        raise


def prorrogar(  # noqa: PLR0913 - um argumento por campo da tela
    cursor,
    *,
    parcela: int,
    vencimento_atual: date | None,
    vencimento_novo: date,
    codigo_motivo: int,
    observacao: str | None,
    login_mv: str,
    agora: datetime,
) -> dict:
    """Grava a prorrogação de uma parcela (sem commit)."""
    validar_datas(vencimento_novo, agora.date())
    _executar(cursor, SQL_PARCELA, {'parcela': parcela})
    linha = cursor.fetchone()
    if linha is None:
        raise ProrrogacaoRecusada(
            f'Parcela {parcela} não encontrada no MV.', HTTPStatus.NOT_FOUND
        )
    _, cd_con_pag, nr_parcela, vencimento, valor, pago, empresa = linha
    anterior = _data(vencimento)
    if Decimal(str(valor or 0)) - Decimal(str(pago or 0)) <= 0:
        raise ProrrogacaoRecusada('A parcela já está quitada no MV.')
    if vencimento_atual is not None and anterior != vencimento_atual:
        raise ProrrogacaoRecusada(
            'O vencimento mudou no MV para '
            f'{anterior.strftime("%d/%m/%Y") if anterior else "-"}. '
            'Abra o histórico de novo e confira antes de alterar.'
        )
    if anterior == vencimento_novo:
        raise ProrrogacaoRecusada(
            'O novo vencimento é igual ao atual.',
            HTTPStatus.UNPROCESSABLE_ENTITY,
        )

    _executar(cursor, SQL_MOTIVO, {'motivo': codigo_motivo})
    motivo = cursor.fetchone()
    if motivo is None:
        raise ProrrogacaoRecusada(
            'Motivo de prorrogação inativo ou inexistente no MV.',
            HTTPStatus.UNPROCESSABLE_ENTITY,
        )

    novo = _meia_noite(vencimento_novo)
    _executar(cursor, SQL_VALIDA_IMPOSTO, {'parcela': parcela, 'novo': novo})
    _executar(cursor, SQL_VENCIMENTO, {'parcela': parcela, 'novo': novo})
    if cursor.rowcount != 1:
        raise ProrrogacaoRecusada('O MV não atualizou a parcela.')
    codigo = cursor.var(int)
    _executar(
        cursor,
        SQL_HISTORICO,
        {
            'parcela': parcela,
            'motivo': codigo_motivo,
            'agora': agora.replace(microsecond=0),
            'anterior': _meia_noite(anterior) if anterior else None,
            'novo': novo,
            'observacao': (observacao or '').strip()[:2000] or None,
            'login': login_mv,
            'codigo': codigo,
        },
    )
    valor_codigo = codigo.getvalue()
    if isinstance(valor_codigo, list):
        valor_codigo = valor_codigo[0] if valor_codigo else None
    return {
        'codigo_historico_mv': int(valor_codigo)
        if valor_codigo is not None
        else None,
        'codigo_contas_pagar': int(cd_con_pag) if cd_con_pag else None,
        'numero_parcela': nr_parcela,
        'empresa': empresa,
        'vencimento_anterior': anterior,
        'vencimento_novo': vencimento_novo,
        'motivo': motivo[0],
    }
