"""Tratativas de glosa duplicadas (mesma linha, tipo, quantidade e valor).

Envios simultâneos e reenvios gravaram a mesma tratativa mais de uma vez para
o mesmo item. As cópias somam em dobro nos totais da Follow-Up (o recurso
passa do glosado e o acato some). Este módulo identifica as cópias inválidas e
as desativa (``sn_ativo = 'not'``) de forma reversível.

Só entram grupos em que a soma das quantidades das cópias passa da quantidade
do item, ou seja, que não podem ser tratativas parciais legítimas.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app_prontocardio.models import (
    RegistroGlosa,
    RegistroGlosaDemonstrativoIpm,
)

CHAVE_ITEM = (
    'cd_remessa',
    'cd_atendimento',
    'conta',
    'cd_prestador',
    'cd_lancamento',
    'motivo_glosa',
    'sn_glosado',
    'valor_recursado',
    'qtd_recursado',
)


@dataclass
class GrupoDuplicado:
    chave: tuple
    manter_id: int
    desativar_ids: list[int]
    valor_recursado: Decimal
    qtd_registro: Decimal | None


@dataclass
class PlanoDesativacao:
    grupos: list[GrupoDuplicado] = field(default_factory=list)

    @property
    def ids_desativar(self) -> list[int]:
        return sorted(i for g in self.grupos for i in g.desativar_ids)

    @property
    def valor_excedente(self) -> Decimal:
        return sum(
            (g.valor_recursado * len(g.desativar_ids) for g in self.grupos),
            Decimal('0.00'),
        )


def planejar_desativacao(
    session: Session,
    cd_remessas: set[int] | None = None,
) -> PlanoDesativacao:
    filtros = [
        RegistroGlosa.sn_ativo == 'true',
        RegistroGlosa.cd_lancamento > 0,
        RegistroGlosa.valor_recursado > 0,
        RegistroGlosa.qtd_recursado > 0,
    ]
    if cd_remessas:
        filtros.append(RegistroGlosa.cd_remessa.in_(cd_remessas))
    registros = session.scalars(
        select(RegistroGlosa).where(*filtros).order_by(RegistroGlosa.id)
    ).all()

    grupos: dict[tuple, list[RegistroGlosa]] = defaultdict(list)
    for registro in registros:
        chave = tuple(getattr(registro, c) for c in CHAVE_ITEM)
        grupos[chave].append(registro)
    grupos = {k: v for k, v in grupos.items() if len(v) > 1}
    if not grupos:
        return PlanoDesativacao()

    ids = [r.id for regs in grupos.values() for r in regs]
    vinculados = set(
        session.scalars(
            select(RegistroGlosaDemonstrativoIpm.registro_glosa_id).where(
                RegistroGlosaDemonstrativoIpm.registro_glosa_id.in_(ids)
            )
        )
    )

    plano = PlanoDesativacao()
    for chave, regs in grupos.items():
        qtd_item = _qtd_do_item(session, regs[0])
        qtd_total = sum((r.qtd_recursado for r in regs), Decimal('0.00'))
        if qtd_item is None or qtd_total <= qtd_item:
            continue  # pode ser tratativa parcial legítima
        com_vinculo = [r for r in regs if r.id in vinculados]
        manter = (com_vinculo or regs)[-1]
        desativar = [
            r.id for r in regs if r.id != manter.id and r.id not in vinculados
        ]
        # A soma das que ficam não pode continuar passando do item.
        restantes = [r for r in regs if r.id not in desativar]
        if not desativar or sum(
            (r.qtd_recursado for r in restantes), Decimal('0.00')
        ) > qtd_item:
            continue
        plano.grupos.append(
            GrupoDuplicado(
                chave=chave,
                manter_id=manter.id,
                desativar_ids=desativar,
                valor_recursado=manter.valor_recursado,
                qtd_registro=qtd_item,
            )
        )
    return plano


def _qtd_do_item(session: Session, registro: RegistroGlosa) -> Decimal | None:
    return session.scalar(
        select(func.max(RegistroGlosa.qtd_registro)).where(
            RegistroGlosa.cd_remessa == registro.cd_remessa,
            RegistroGlosa.cd_atendimento == registro.cd_atendimento,
            RegistroGlosa.conta == registro.conta,
            RegistroGlosa.cd_lancamento == registro.cd_lancamento,
        )
    )


def aplicar_desativacao(session: Session, plano: PlanoDesativacao) -> int:
    ids = plano.ids_desativar
    if not ids:
        return 0
    resultado = session.execute(
        update(RegistroGlosa)
        .where(RegistroGlosa.id.in_(ids), RegistroGlosa.sn_ativo == 'true')
        .values(sn_ativo='not')
    )
    if resultado.rowcount != len(ids):
        session.rollback()
        raise RuntimeError(
            f'Esperava desativar {len(ids)} registros e o banco alterou '
            f'{resultado.rowcount}; nada foi gravado.'
        )
    session.commit()
    return resultado.rowcount


def reverter_desativacao(session: Session, ids: list[int]) -> int:
    if not ids:
        return 0
    resultado = session.execute(
        update(RegistroGlosa)
        .where(RegistroGlosa.id.in_(ids), RegistroGlosa.sn_ativo == 'not')
        .values(sn_ativo='true')
    )
    session.commit()
    return resultado.rowcount
