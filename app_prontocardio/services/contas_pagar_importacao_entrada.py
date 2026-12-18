# ruff: noqa: E501
"""Importação para o financeiro de uma entrada de serviço que já está no MV.

Nota lançada no MV (ENT_SERV concluída) e ainda sem título: o setor anexa os
boletos no Receita Certa e o financeiro importa a entrada que existe, sem
criar outra. Os boletos substituem as duplicatas da entrada (a parcela 1 vai
pelo valor bruto, como na importação de nota nova: a função do MV desconta
as retenções) e a importação chama DBAMV.FNC_IMPORTA_MGES_FNFI_SERV, a mesma
da tela O_IMP_MGES_FNFI.

O plano tem a mesma forma do de ``contas_pagar_importacao`` (pendências,
gravações, assinatura), para a tela do financeiro conferir antes do clique.
As duplicatas antigas entram na assinatura e no registro da importação.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from app_prontocardio.services.contas_pagar_importacao import (
    SQL_ATRIBUI_EMPRESA,
    SQL_CONFIG,
    SQL_IMPORTAR,
    SQL_INDICADORES,
    SQL_TITULO,
    TOLERANCIA,
    ImportacaoFalhou,
    Simulacao,
    _campo,
    _conferir_boletos,
    _conferir_titulo,
    _dec,
    _insert,
    linhas,
    observacao_de_atraso,
)

MODO = 'entrada_existente'

SQL_ENTRADAS = """/* rc:entrada_existente */
select es.cd_ent_serv, es.cd_fornecedor, es.nr_documento, es.nr_serie, es.cd_oficina, es.vl_total,
       es.sn_importada_fnfi, es.cd_con_pag, es.cd_usuario, es.dt_entrada, o.cd_multi_empresa,
       regexp_replace(f.nr_cgc_cpf, '[^0-9]') as cnpj,
       (select count(*) from dbamv.ent_serv_conclusao c where c.cd_ent_serv = es.cd_ent_serv) as qt_conclusao
  from dbamv.ent_serv es
  join dbamv.fornecedor f on f.cd_fornecedor = es.cd_fornecedor
  join dbamv.oficina o on o.cd_oficina = es.cd_oficina
 where substr(regexp_replace(f.nr_cgc_cpf, '[^0-9]'), 1, 8) = :raiz
   and ltrim(regexp_replace(es.nr_documento, '[^0-9]'), '0') = :documento
 order by es.cd_ent_serv"""

SQL_DOCUMENTO = """/* rc:entrada_documento */
select vl_total, vl_saldo_documento, sn_importada_fnfi, sn_importado_financeiro, observacao
  from dbamv.documento_entrada
 where cd_fornecedor = :fornecedor and nr_documento = :documento
   and nr_serie = :serie and cd_multi_empresa = :empresa"""

SQL_DUPLICATAS = """/* rc:entrada_duplicatas */
select cd_parcela, dt_vencimento, vl_parcela
  from dbamv.duplicata
 where cd_fornecedor = :fornecedor and nr_documento = :documento and nr_serie = :serie
 order by cd_parcela"""

SQL_RETENCOES = """/* rc:entrada_retencoes */
select i.cd_detalhamento, td.ds_detalhamento, sum(i.vl_total_imposto) as valor
  from dbamv.itent_serv it
  join dbamv.itent_serv_imposto i on i.cd_itent_serv = it.cd_itent_serv
  left join dbamv.tip_detalhe td on td.cd_detalhamento = i.cd_detalhamento
 where it.cd_ent_serv = :ent_serv and i.sn_retem = 'S'
 group by i.cd_detalhamento, td.ds_detalhamento
 order by i.cd_detalhamento"""

SQL_TITULOS_DO_DOCUMENTO = """/* rc:entrada_titulos */
select cd_con_pag from dbamv.con_pag
 where cd_fornecedor = :fornecedor and nr_documento = :documento and cd_multi_empresa = :empresa"""

SQL_TRAVAR_ENTRADA = """/* rc:entrada_travar */
select sn_importada_fnfi, cd_con_pag from dbamv.ent_serv where cd_ent_serv = :ent_serv for update wait 10"""


def _chave(valor) -> str:
    return ''.join(c for c in str(valor or '') if c.isdigit()).lstrip('0')


def _iso(valor) -> str | None:
    if isinstance(valor, datetime):
        return valor.date().isoformat()
    return valor.isoformat() if isinstance(valor, date) else valor


def _escolher_entrada(
    candidatas: list[dict], cnpj: str, empresa: int, sim: Simulacao
) -> dict | None:
    """A entrada da nota: no CNPJ dela (ou da mesma raiz), na empresa do tomador, sem título."""
    na_empresa = [
        e
        for e in candidatas
        if e['cd_multi_empresa'] is not None
        and int(e['cd_multi_empresa']) == int(empresa)
    ]
    abertas = [
        e
        for e in na_empresa
        if not e['cd_con_pag'] and (e['sn_importada_fnfi'] or 'N') == 'N'
    ]
    if not abertas:
        if any(e['cd_con_pag'] for e in na_empresa):
            sim.pendencia(
                '-20001',
                'A entrada desta nota já foi importada para o financeiro (já tem título).',
            )
        else:
            sim.pendencia(
                'entrada',
                'Não há entrada desta NFS-e no MV para a empresa do tomador.',
            )
        return None
    exatas = [e for e in abertas if e['cnpj'] == cnpj]
    escolhidas = exatas or abertas
    if len(escolhidas) > 1:
        lista = ', '.join(str(e['cd_ent_serv']) for e in escolhidas)
        sim.pendencia(
            'entrada',
            f'Há {len(escolhidas)} entradas sem título para esta NFS-e no MV ({lista}). Acerte no MV antes de importar.',
        )
        return None
    return escolhidas[0]


def _divergencia_de_valores(
    nota: dict,
    entrada: dict,
    ordenados: list[dict],
    bruto: Decimal,
    total_retido: Decimal,
) -> str | None:
    """Por que boletos + retenções da entrada não fecham com as duplicatas (None = fecham)."""
    soma_boletos = sum((_dec(b['valor']) for b in ordenados), Decimal('0'))
    if abs(soma_boletos + total_retido - bruto) <= TOLERANCIA:
        return None
    retido_nfse = _dec(nota.get('valor_servicos')) - _dec(
        nota.get('valor_liquido_nfse')
    )
    if (
        abs(_dec(nota.get('valor_servicos')) - bruto) <= TOLERANCIA
        and abs(retido_nfse - total_retido) > TOLERANCIA
    ):
        return (
            f'As retenções lançadas na entrada {entrada["cd_ent_serv"]} do MV (R$ {total_retido:.2f}) '
            f'diferem das da NFS-e (R$ {retido_nfse:.2f}). Corrija os impostos da entrada no MV antes de importar.'
        )
    return (
        f'Boletos (R$ {soma_boletos:.2f}) + retenções da entrada (R$ {total_retido:.2f}) '
        f'não fecham com o valor das duplicatas do MV (R$ {bruto:.2f}).'
    )


def _montar_plano(  # noqa: PLR0913 -- dados já lidos do MV
    sim: Simulacao,
    *,
    entrada: dict,
    chave: dict,
    doc: dict,
    antigas: list[dict],
    retencoes: list[dict],
    ordenados: list[dict],
    bruto: Decimal,
    total_retido: Decimal,
    usuario: str,
) -> None:
    """Gravações (troca das duplicatas) e a chamada da importação."""
    empresa = chave['empresa']
    origem_antigas = (
        'duplicatas lançadas no MV: '
        + '; '.join(
            f'{d["cd_parcela"]}ª {_iso(d["dt_vencimento"])} R$ {_dec(d["vl_parcela"]):.2f}'
            for d in antigas
        )
        if antigas
        else 'sem duplicatas'
    )
    gravacoes = [
        {
            'tabela': 'DUPLICATA',
            'operacao': 'DELETE',
            'campos': {
                'cd_fornecedor': _campo(
                    chave['fornecedor'], f'entrada {entrada["cd_ent_serv"]}'
                ),
                'nr_documento': _campo(
                    chave['documento'], f'entrada {entrada["cd_ent_serv"]}'
                ),
                'nr_serie': _campo(
                    chave['serie'], f'entrada {entrada["cd_ent_serv"]}'
                ),
                'qt_parcelas': _campo(len(antigas), origem_antigas),
                'vl_parcelas': _campo(
                    bruto - _dec(doc['vl_saldo_documento']), origem_antigas
                ),
            },
            'observacao': 'Os boletos substituem as duplicatas digitadas no MV.',
        }
    ]
    duplicatas = [_dec(b['valor']) for b in ordenados]
    # A parcela 1 leva as retenções e o centavo de arredondamento: as
    # duplicatas somam exatamente o que o documento do MV espera.
    duplicatas[0] = bruto - sum(duplicatas[1:], Decimal('0'))
    for parcela, (b, valor) in enumerate(
        zip(ordenados, duplicatas, strict=True), start=1
    ):
        origem_valor = (
            f'boleto {b["id"]} + R$ {total_retido:.2f} de impostos retidos (valor bruto)'
            if parcela == 1 and total_retido
            else f'boleto {b["id"]}'
        )
        gravacoes.append({
            'tabela': 'DUPLICATA',
            'operacao': 'INSERT',
            'campos': {
                'cd_fornecedor': _campo(
                    chave['fornecedor'], f'entrada {entrada["cd_ent_serv"]}'
                ),
                'nr_documento': _campo(
                    chave['documento'], f'entrada {entrada["cd_ent_serv"]}'
                ),
                'nr_serie': _campo(
                    chave['serie'], f'entrada {entrada["cd_ent_serv"]}'
                ),
                'cd_parcela': _campo(parcela, 'ordem dos vencimentos'),
                'dt_vencimento': _campo(b['vencimento'], f'boleto {b["id"]}'),
                'vl_parcela': _campo(valor, origem_valor),
            },
        })
    observacao = observacao_de_atraso(ordenados)
    if observacao and not doc['observacao']:
        gravacoes.append({
            'tabela': 'DOCUMENTO_ENTRADA',
            'operacao': 'UPDATE',
            'campos': {
                'observacao': _campo(
                    observacao,
                    'justificativa do atraso (vai para a observação do título)',
                )
            },
        })
    elif observacao:
        sim.avisos.append(
            'O documento de entrada já tem observação no MV; a justificativa do atraso não foi gravada nele.'
        )
    sim.gravacoes = [
        {'ordem': ordem, **g} for ordem, g in enumerate(gravacoes, start=1)
    ]
    sim.importacao = {
        'chamada': 'DBAMV.FNC_IMPORTA_MGES_FNFI_SERV',
        'parametros': {
            'p_cd_fornecedor': chave['fornecedor'],
            'p_nr_documento': chave['documento'],
            'p_nr_serie': chave['serie'],
            'p_cd_multi_empresa': empresa,
        },
        'titulo_previsto': {
            'tabela': 'CON_PAG (+ RATCON_PAG e ITCON_PAG)',
            'tp_con_pag': 'ES',
            'vl_bruto_conta': bruto,
            'cd_ent_serv': entrada['cd_ent_serv'],
            'parcelas': [
                {
                    'nr_parcela': i,
                    'dt_vencimento': b['vencimento'],
                    'vl_duplicata': _dec(b['valor']),
                }
                for i, b in enumerate(ordenados, start=1)
            ],
            'primeiro_vencimento': ordenados[0]['vencimento'],
            'cd_usuario_ins': usuario,
            'vl_liquido': bruto - total_retido,
            'impostos': [
                {
                    'cd_detalhamento': r['cd_detalhamento'],
                    'ds_detalhamento': r['ds_detalhamento'],
                    'valor': _dec(r['valor']),
                }
                for r in retencoes
            ],
        },
    }


def simular_importacao_entrada(
    cursor, *, nota: dict, boletos: list[dict], agora: datetime
) -> dict:
    """Plano para importar a entrada que já existe no MV. Não grava nada."""
    sim = Simulacao()
    sim.escolhas['modo'] = MODO
    empresa = nota.get('cd_multi_empresa')
    if empresa is None:
        sim.pendencia(
            'empresa', 'O CNPJ do tomador não corresponde a uma empresa do MV.'
        )
        return sim.as_dict()

    cursor.execute(SQL_ATRIBUI_EMPRESA, {'empresa': empresa})
    config = linhas(cursor, SQL_CONFIG)[0]
    sim.escolhas.update({'empresa': empresa, 'usuario_mv': config['usuario']})

    cnpj = nota['prestador_cnpj']
    candidatas = linhas(
        cursor,
        SQL_ENTRADAS,
        raiz=cnpj[:8],
        documento=_chave(nota['numero_nfse']),
    )
    entrada = _escolher_entrada(candidatas, cnpj, empresa, sim)
    if entrada is None:
        return sim.as_dict()
    chave = {
        'fornecedor': entrada['cd_fornecedor'],
        'documento': entrada['nr_documento'],
        'serie': entrada['nr_serie'],
        'empresa': empresa,
    }
    sim.escolhas['entrada'] = {
        'cd_ent_serv': entrada['cd_ent_serv'],
        'cd_fornecedor': entrada['cd_fornecedor'],
        'nr_documento': entrada['nr_documento'],
        'nr_serie': entrada['nr_serie'],
        'cd_oficina': entrada['cd_oficina'],
        'cd_usuario': entrada['cd_usuario'],
        'dt_entrada': _iso(entrada['dt_entrada']),
        'vl_total': entrada['vl_total'],
    }
    if not entrada['qt_conclusao']:
        sim.pendencia(
            'entrada',
            f'A entrada {entrada["cd_ent_serv"]} ainda não foi concluída no MV.',
        )

    for titulo in linhas(
        cursor,
        SQL_TITULOS_DO_DOCUMENTO,
        fornecedor=chave['fornecedor'],
        documento=chave['documento'],
        empresa=empresa,
    ):
        sim.pendencia(
            '-20001',
            f'Já existe o título {titulo["cd_con_pag"]} para este fornecedor e documento.',
        )

    documentos = linhas(cursor, SQL_DOCUMENTO, **chave)
    if len(documentos) != 1:
        sim.pendencia(
            'documento',
            f'Esperado 1 documento de entrada para a entrada {entrada["cd_ent_serv"]}; encontrados {len(documentos)}.',
        )
        return sim.as_dict()
    doc = documentos[0]
    if (doc['sn_importada_fnfi'] or 'N') != 'N' or (
        doc['sn_importado_financeiro'] or 'N'
    ) != 'N':
        sim.pendencia(
            '-20001',
            'O documento de entrada já está marcado como importado para o financeiro.',
        )

    antigas = linhas(
        cursor,
        SQL_DUPLICATAS,
        fornecedor=chave['fornecedor'],
        documento=chave['documento'],
        serie=chave['serie'],
    )
    sim.escolhas['duplicatas_antigas'] = [
        {
            'cd_parcela': d['cd_parcela'],
            'dt_vencimento': _iso(d['dt_vencimento']),
            'vl_parcela': d['vl_parcela'],
        }
        for d in antigas
    ]
    retencoes = linhas(cursor, SQL_RETENCOES, ent_serv=entrada['cd_ent_serv'])
    total_retido = sum((_dec(r['valor']) for r in retencoes), Decimal('0'))

    _conferir_boletos(sim, nota, boletos, agora.date())
    if not boletos:
        return sim.as_dict()

    # As duplicatas novas precisam somar o mesmo que o MV espera do documento
    # (as atuais + o saldo ainda sem duplicata): o saldo do documento não muda.
    bruto = sum((_dec(d['vl_parcela']) for d in antigas), Decimal('0')) + _dec(
        doc['vl_saldo_documento']
    )
    ordenados = sorted(boletos, key=lambda b: (b['vencimento'], b['id']))
    divergencia = _divergencia_de_valores(
        nota, entrada, ordenados, bruto, total_retido
    )
    if divergencia:
        sim.pendencia('boleto', divergencia)
        return sim.as_dict()
    _montar_plano(
        sim,
        entrada=entrada,
        chave=chave,
        doc=doc,
        antigas=antigas,
        retencoes=retencoes,
        ordenados=ordenados,
        bruto=bruto,
        total_retido=total_retido,
        usuario=config['usuario'],
    )
    return sim.as_dict()


def executar_importacao_entrada(cursor, resultado: dict) -> dict:  # noqa: PLR0912 -- uma conferência por passo gravado
    """Troca as duplicatas e chama FNC_IMPORTA_MGES_FNFI_SERV. Sem commit nem rollback."""
    if not resultado.get('apta'):
        raise ImportacaoFalhou('A nota não está apta para importar.')
    if (resultado.get('escolhas') or {}).get('modo') != MODO:
        raise ImportacaoFalhou(
            'O plano não é de importação de entrada existente.'
        )
    entrada = resultado['escolhas']['entrada']
    parametros = resultado['importacao']['parametros']
    chave = {
        'fornecedor': parametros['p_cd_fornecedor'],
        'documento': parametros['p_nr_documento'],
        'serie': parametros['p_nr_serie'],
        'empresa': parametros['p_cd_multi_empresa'],
    }
    travada = linhas(
        cursor, SQL_TRAVAR_ENTRADA, ent_serv=entrada['cd_ent_serv']
    )
    if (
        len(travada) != 1
        or travada[0]['cd_con_pag']
        or (travada[0]['sn_importada_fnfi'] or 'N') != 'N'
    ):
        raise ImportacaoFalhou(
            f'A entrada {entrada["cd_ent_serv"]} mudou no MV desde a simulação.'
        )
    for g in sorted(resultado['gravacoes'], key=lambda g: g['ordem']):
        if g['tabela'] == 'DUPLICATA' and g['operacao'] == 'DELETE':
            cursor.execute(
                'delete from dbamv.duplicata where cd_fornecedor = :fornecedor'
                ' and nr_documento = :documento and nr_serie = :serie',
                {k: chave[k] for k in ('fornecedor', 'documento', 'serie')},
            )
            if cursor.rowcount != g['campos']['qt_parcelas']['valor']:
                raise ImportacaoFalhou(
                    f'Esperadas {g["campos"]["qt_parcelas"]["valor"]} duplicatas no MV; '
                    f'encontradas {cursor.rowcount}.'
                )
        elif g['tabela'] == 'DUPLICATA' and g['operacao'] == 'INSERT':
            _insert(
                cursor,
                'DUPLICATA',
                g['campos'],
                {'ent_serv': entrada['cd_ent_serv'], 'itent_serv': None},
            )
        elif g['tabela'] == 'DOCUMENTO_ENTRADA' and g['operacao'] == 'UPDATE':
            cursor.execute(
                'update dbamv.documento_entrada set observacao = :observacao'
                ' where cd_fornecedor = :fornecedor and nr_documento = :documento'
                ' and nr_serie = :serie and cd_multi_empresa = :empresa',
                {'observacao': g['campos']['observacao']['valor'], **chave},
            )
            if cursor.rowcount != 1:
                raise ImportacaoFalhou(
                    f'O documento de entrada não foi encontrado para atualizar ({cursor.rowcount} linhas).'
                )
        else:
            raise ImportacaoFalhou(
                f'Operação fora do escopo: {g["operacao"]} {g["tabela"]}'
            )

    retorno = cursor.var(int)
    cursor.execute(SQL_IMPORTAR, {**chave, 'resultado': retorno})
    if retorno.getvalue() != 1:
        raise ImportacaoFalhou('FNC_IMPORTA_MGES_FNFI_SERV retornou falso.')
    titulos = linhas(cursor, SQL_TITULO, **chave)
    if len(titulos) != 1:
        raise ImportacaoFalhou(
            f'Esperado 1 título no Contas a Pagar, encontrados {len(titulos)}.'
        )
    indicadores = linhas(
        cursor, SQL_INDICADORES, ent_serv=entrada['cd_ent_serv']
    )
    if not indicadores or indicadores[0]['sn_importada_fnfi'] != 'S':
        raise ImportacaoFalhou('A entrada não ficou marcada como importada.')
    cd_con_pag = int(titulos[0]['cd_con_pag'])
    _conferir_titulo(cursor, resultado, cd_con_pag)
    return {
        'ent_serv': entrada['cd_ent_serv'],
        'itent_serv': None,
        'cd_con_pag': cd_con_pag,
    }
