"""Desativa tratativas de glosa duplicadas (reversível).

Uso (dentro do container da API, com o release do SHA aprovado):

    S=scripts/desativar_tratativas_duplicadas.py
    python $S --saida plano.json             # dry-run
    python $S --saida plano.json --aplicar   # grava
    python $S --reverter plano.json          # desfaz

Sem ``--aplicar`` só gera o plano (dry-run). O JSON guarda apenas ids e chaves
técnicas do item (remessa, atendimento, conta, lançamento), sem dados de
paciente, e serve de backup para ``--reverter``.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app_prontocardio.database import postgres_engine
from app_prontocardio.services.tratativas_duplicadas import (
    CHAVE_ITEM,
    aplicar_desativacao,
    planejar_desativacao,
    reverter_desativacao,
)

CAMPOS_SEM_MOTIVO = [c for c in CHAVE_ITEM if c != 'motivo_glosa']


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--saida', type=Path)
    parser.add_argument('--aplicar', action='store_true')
    parser.add_argument('--cd-remessa', type=int, action='append')
    parser.add_argument('--reverter', type=Path)
    args = parser.parse_args()

    with Session(postgres_engine) as session:
        if args.reverter:
            plano = json.loads(args.reverter.read_text())
            ids = [i for g in plano['grupos'] for i in g['desativar_ids']]
            revertidos = reverter_desativacao(session, ids)
            print(f'revertidos={revertidos} de {len(ids)}')
            return 0

        if not args.saida:
            parser.error('--saida é obrigatório')
        plano = planejar_desativacao(
            session, set(args.cd_remessa) if args.cd_remessa else None
        )
        conteudo = {
            'gerado_em': datetime.now(timezone.utc).isoformat(),
            'aplicado': False,
            'grupos': [
                {
                    **{
                        campo: (str(valor) if valor is not None else None)
                        for campo, valor in zip(CHAVE_ITEM, g.chave)
                        if campo in CAMPOS_SEM_MOTIVO
                    },
                    'manter_id': g.manter_id,
                    'desativar_ids': g.desativar_ids,
                }
                for g in plano.grupos
            ],
        }
        print(
            f'grupos={len(plano.grupos)} '
            f'registros_a_desativar={len(plano.ids_desativar)} '
            f'remessas={len({g.chave[0] for g in plano.grupos})} '
            f'valor_excedente={plano.valor_excedente}'
        )
        if args.aplicar:
            args.saida.write_text(json.dumps(conteudo, indent=1))
            alterados = aplicar_desativacao(session, plano)
            conteudo['aplicado'] = True
            conteudo['alterados'] = alterados
            print(f'desativados={alterados}')
        args.saida.write_text(json.dumps(conteudo, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
