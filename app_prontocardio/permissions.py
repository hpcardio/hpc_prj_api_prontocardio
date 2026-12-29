import json

TELA_ANGIO_TC_ATENDIMENTOS = 'angio_tc_atendimentos_concluidos'

TELAS_SISTEMA = (
    'spu_automacao',
    'indicadores',
    'follow_up_glosas',
    'recursos_processos',
    'triagem',
    'acompanhamento',
    'conciliacao_manual',
    'conciliacao_financeira',
    'consultar_conciliacoes',
    'follow_up_solicitacoes',
    'emissao_nfse',
    'acompanhamento_particular',
    'contas_pagar_operacao',
    'contas_pagar_acompanhamento',
    'contas_pagar_gestao',
    'contas_pagar_decisoes_direcao',
    'contas_pagar_nfse_setor',
    'contas_pagar_nfse_regras',
    'fluxo_caixa',
    'contas_receber_fluxo',
    'solicitar_nota',
    'solicitacoes_cadastradas',
    'solicitacoes_recusas',
    'fornecedores_criticos',
    'configuracao_convenio',
    'empresas_nfse',
    'financeiro_mv',
    'ecg_worklist',
    TELA_ANGIO_TC_ATENDIMENTOS,
    'agenda_medica_medico',
    'agenda_medica_atendente',
    'agenda_medica_admin',
    'agenda_medica_responsavel',
    'agenda_medica_evolucoes',
    'pronto_escala_medico',
    'pronto_escala_validador',
    'central_atendimento',
)
# Telas concedidas só por atribuição explícita (fora do padrão).
TELAS_RESTRITAS = {
    'spu_automacao',
    'ecg_worklist',
    TELA_ANGIO_TC_ATENDIMENTOS,
    'financeiro_mv',
    'agenda_medica_medico',
    'agenda_medica_atendente',
    'agenda_medica_admin',
    'agenda_medica_responsavel',
    'agenda_medica_evolucoes',
    'pronto_escala_medico',
    'pronto_escala_validador',
    'contas_pagar_nfse_setor',
    'contas_pagar_nfse_regras',
    'central_atendimento',
    'contas_receber_fluxo',
    'fluxo_caixa',
    # Decidir pagamentos: só a direção financeira.
    'contas_pagar_decisoes_direcao',
}
TELAS_PADRAO = tuple(
    tela for tela in TELAS_SISTEMA if tela not in TELAS_RESTRITAS
)
TELAS_PADRAO_JSON = json.dumps(list(TELAS_PADRAO))


def telas_padrao() -> list[str]:
    return list(TELAS_PADRAO)


def normalizar_telas(telas: list[str]) -> list[str]:
    telas_informadas = set(telas)
    invalidas = telas_informadas.difference(TELAS_SISTEMA)
    if invalidas:
        raise ValueError('Telas inválidas: ' + ', '.join(sorted(invalidas)))
    return [tela for tela in TELAS_SISTEMA if tela in telas_informadas]
