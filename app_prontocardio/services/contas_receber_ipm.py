"""Fluxo do Contas a Receber no IPM, a partir dos documentos do SPU.

Regras puras (pedido de 16/12/2026), usadas pela rota ``contas_receber``:

- o protocolo da remessa é o processo do SPU em que o relatório dela foi
  anexado (``processos_relatorios_ipm``). O vínculo gravado no Receita Certa
  continua valendo mais;
- nota de empenho = o convênio pediu a NFS ("NFS autorizadas");
- NFS emitida para o empenho = "Aguardando recebimento". A nota anexada ao
  processo decide; sem ela, vale o empenho citado na discriminação;
- comprovante de pagamento = "Recebidas s/ conciliação bancária";
- a NFS que só está na planilha não vale quando o processo foi lido no SPU e
  não tem nenhum desses documentos: fica "a conferir" (``nfse_planilha``).
"""

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from app_prontocardio.services.contas_receber_fluxo import (
    ProcessoPortal,
    dinheiro,
)

NOTA_EMPENHO = 'NOTA_EMPENHO'
NFS_E = 'NFS_E'
COMPROVANTE_PAGAMENTO = 'COMPROVANTE_PAGAMENTO'

# "EMPENHO 8889", "EMPENHO Nº 205" e erros de digitação ("EMEPENHO 3606").
_EMPENHO = re.compile(r'\bEM\w{0,3}PENHO\D{0,6}(\d{1,6})\b', re.IGNORECASE)


def empenho_da_discriminacao(texto: str | None) -> str | None:
    achado = _EMPENHO.search(texto or '')
    return (achado.group(1).lstrip('0') or None) if achado else None


def _nota_publica(nota):
    return {k: v for k, v in nota.items() if k != 'discriminacao'}


def nota_do_processo(documentos, por_numero, por_empenho):
    """NFS do processo: a anexada ou a que cita o empenho no mesmo ano."""
    anexadas = [
        por_numero[d['numero_nfse']]
        for d in documentos
        if d['tipo_documento'] == NFS_E and d['numero_nfse'] in por_numero
    ]
    if anexadas:
        return max(anexadas, key=lambda n: n['data_emissao'] or date.min)
    for empenho in documentos:
        if empenho['tipo_documento'] != NOTA_EMPENHO:
            continue
        citadas = por_empenho.get(
            (empenho['exercicio'], empenho['numero_empenho']), []
        )
        if empenho['valor'] is not None:
            # O número é digitado na nota: o valor confirma que é a certa.
            citadas = [
                n for n in citadas
                if dinheiro(n['valor']) == dinheiro(empenho['valor'])
            ]
        if citadas:
            return max(citadas, key=lambda n: n['data_emissao'] or date.min)
    return None


def situacao_dos_processos(documentos, notas):
    """{processo: {'empenho', 'nota', 'comprovante'}} pelos documentos."""
    por_processo = defaultdict(list)
    for documento in documentos:
        por_processo[documento['numero_processo']].append(documento)
    por_numero, por_empenho = {}, defaultdict(list)
    for nota in notas:
        por_numero[str(nota['numero'])] = nota
        numero = empenho_da_discriminacao(nota.get('discriminacao'))
        if numero and nota['data_emissao']:
            por_empenho[nota['data_emissao'].year, numero].append(nota)
    resultado = {}
    for numero, lista in por_processo.items():
        empenhos = [d for d in lista if d['tipo_documento'] == NOTA_EMPENHO]
        pagos = [
            d for d in lista if d['tipo_documento'] == COMPROVANTE_PAGAMENTO
        ]
        nota = nota_do_processo(lista, por_numero, por_empenho)
        valores = [d['valor'] for d in empenhos]
        ultimo = max(
            empenhos, key=lambda d: d['data_empenho'] or date.min, default=None
        )
        pago = max(
            pagos, key=lambda d: d['data_pagamento'] or date.min, default=None
        )
        resultado[numero] = {
            'empenho': ultimo and {
                'numero': ultimo['numero_empenho'],
                'exercicio': ultimo['exercicio'],
                'data': ultimo['data_empenho'],
                'valor': (
                    sum((dinheiro(v) for v in valores), Decimal('0.00'))
                    if None not in valores
                    else None
                ),
            },
            'nota_anexada': any(d['tipo_documento'] == NFS_E for d in lista),
            'nota': _nota_publica(nota) if nota else None,
            'comprovante': pago and {
                'data_pagamento': pago['data_pagamento'],
                'ordem_bancaria': pago['ordem_bancaria'],
                'valor': pago['valor'],
                'valor_liquido': pago['valor_liquido'],
            },
        }
    return resultado


def processo_da_remessa(relatorios, situacoes):
    """{cd_remessa: processo} — um por remessa.

    O processo arquivado por erro de documentação é refeito com outro número e
    os dois ficam com o relatório da remessa: vale o que tem empenho; depois o
    que ainda tramita; depois o mais novo.
    """

    def peso(r):
        situacao = situacoes.get(r['numero_processo']) or {}
        return (
            bool(situacao.get('empenho') or situacao.get('comprovante')),
            r['status_processo'] != 'FINALIZADO',
            r['data_abertura'] or date.min,
            r['numero_processo'],
        )

    escolhidos = {}
    for relatorio in relatorios:
        cd = int(relatorio['cd_remessa'])
        if cd not in escolhidos or peso(relatorio) > peso(escolhidos[cd]):
            escolhidos[cd] = relatorio
    return escolhidos


class FluxoIpm:
    """Protocolos, notas e pagamentos do IPM para montar o fluxo."""

    def __init__(  # noqa: PLR0913, PLR0917
        self, cd_convenio, relatorios=(), documentos=(), notas=(), lidos=()
    ):
        self.cd_convenio = cd_convenio
        # Processos que a DAG conseguiu abrir no SPU (com ou sem documentos).
        self.lidos = frozenset(lidos)
        self.situacoes = situacao_dos_processos(documentos, notas)
        self.processos = processo_da_remessa(relatorios, self.situacoes)
        self.dados = {r['numero_processo']: r for r in relatorios}
        self.notas = {
            numero: s['nota']
            for numero, s in self.situacoes.items()
            if s['nota']
        }

    def _valores(self, remessas, vinculos):
        """{processo: (cobrado, liberado)} pelas remessas de cada processo.

        Liberado = valor empenhado. Se faltar no fluxo alguma remessa do
        relatório do SPU (competência antiga), a proporção não seria confiável.
        """
        do_processo = defaultdict(list)
        for remessa in remessas:
            cd = remessa['cd_remessa']
            if cd in vinculos:
                numero = vinculos[cd]['protocolo']['numero']
            elif cd in self.processos:
                numero = self.processos[cd]['numero_processo']
            else:
                continue
            do_processo[numero].append(dinheiro(remessa['valor']))
        conhecidas = {r['cd_remessa'] for r in remessas}
        incompletos = {
            r['numero_processo']
            for cd, r in self.processos.items()
            if cd not in conhecidas
        }
        resultado = {}
        for numero, partes in do_processo.items():
            empenho = (self.situacoes.get(numero) or {}).get('empenho') or {}
            liberado = empenho.get('valor')
            cobrado = sum(partes, Decimal('0.00'))
            if (
                liberado is not None
                and numero not in incompletos
                and 0 < liberado <= cobrado
            ):
                resultado[numero] = (cobrado, liberado)
        return resultado

    def _conferir_nota_da_planilha(self, vinculo):
        nfse = vinculo.get('nfse')
        numero = vinculo['protocolo']['numero']
        if (
            nfse
            and nfse.get('origem') == 'planilha'
            and not vinculo.get('recebimentos')
            and numero in self.lidos
            and numero not in self.situacoes
        ):
            vinculo['nfse'] = None
            vinculo['protocolo']['nfse_planilha'] = nfse

    def preparar(self, remessas, vinculos, sugestoes):
        """Completa o protocolo gravado e sugere o das demais remessas."""
        remessas = [
            r for r in remessas if r['cd_convenio'] == self.cd_convenio
        ]
        valores = self._valores(remessas, vinculos)
        for remessa in remessas:
            cd = remessa['cd_remessa']
            vinculo = vinculos.get(cd)
            if vinculo:
                self._conferir_nota_da_planilha(vinculo)
                protocolo = vinculo['protocolo']
                dados = self.dados.get(protocolo['numero'])
                if dados is None:
                    continue
                cobrado, liberado = valores.get(
                    protocolo['numero'], (None, None)
                )
                if (
                    protocolo.get('valor_cobrado') is None
                    and protocolo.get('valor_liberado') is None
                ):
                    protocolo['valor_cobrado'] = cobrado
                    protocolo['valor_liberado'] = liberado
                protocolo['data_protocolo'] = (
                    protocolo.get('data_protocolo') or dados['data_abertura']
                )
                protocolo['situacao_portal'] = dados['status_processo']
            elif cd in self.processos:
                dados = self.processos[cd]
                cobrado, liberado = valores.get(
                    dados['numero_processo'], (None, None)
                )
                sugestoes[cd] = {
                    'situacao': 'automatico',
                    'criterio': 'spu',
                    'candidatos': [ProcessoPortal(
                        numero=dados['numero_processo'],
                        competencia=remessa['competencia'],
                        valor_cobrado=cobrado,
                        valor_liberado=liberado,
                        data_entrada=dados['data_abertura'],
                        situacao=dados['status_processo'],
                    )],
                }

    def concluir(self, itens, notas_portal):
        """Marca nos itens o pedido de NFS e, em ``notas_portal``, os pagos."""
        notas_portal = dict(notas_portal or {})
        for item in itens:
            protocolo = item.get('protocolo')
            if item['cd_convenio'] != self.cd_convenio or not protocolo:
                continue
            numero = protocolo['numero']
            situacao = self.situacoes.get(numero)
            if situacao is None:
                continue
            protocolo['empenho'] = situacao['empenho']
            protocolo['comprovante'] = situacao['comprovante']
            if situacao['empenho']:
                item['solicitacao_nota'] = True
            pago = situacao['comprovante']
            if pago:
                notas_portal[numero] = {
                    'situacao': 'paga',
                    'nf_a_enviar': False,
                    'origem': 'spu',
                    'valor': None,
                    'nup': None,
                    'pago_desde': (
                        pago['data_pagamento'].isoformat()
                        if pago['data_pagamento']
                        else None
                    ),
                }
            elif situacao['nota_anexada'] and not item.get('nfse'):
                # Nota já no processo, mas ainda fora da base do ISS.
                notas_portal[numero] = {
                    'situacao': 'pendente',
                    'nf_a_enviar': False,
                    'origem': 'spu',
                    'valor': None,
                    'nup': None,
                    'pago_desde': None,
                }
        return notas_portal
