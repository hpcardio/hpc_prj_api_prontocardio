import re
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from zoneinfo import ZoneInfo

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from app_prontocardio.models import (
    DecisaoValidacaoSolicitacao,
    LocalSolicitacaoNota,
    StatusEmissaoNfse,
    StatusWorkflowSolicitacao,
    TipoAtendimento,
)
from app_prontocardio.permissions import normalizar_telas, telas_padrao


class UserSchema(BaseModel):
    nome: str
    email: EmailStr
    senha: str = Field(min_length=8, max_length=128)
    nome_usuario: str | None = Field(
        default=None, min_length=3, max_length=80, pattern=r'^[a-z0-9]+(?:[._-][a-z0-9]+)*$'
    )
    perfil: str = Field(default='usuario', pattern='^(usuario|ti)$')
    telas_permitidas: list[str] = Field(default_factory=telas_padrao)

    @field_validator('telas_permitidas')
    @classmethod
    def validate_telas_permitidas(cls, value):
        return normalizar_telas(value)


class UserPublic(BaseModel):
    id: int
    nome: str
    email: EmailStr
    nome_usuario: str | None = None
    perfil: str
    ativo: bool
    troca_senha_obrigatoria: bool = False
    telas_permitidas: list[str]
    model_config = ConfigDict(from_attributes=True)


class UserList(BaseModel):
    usuarios: list[UserPublic]


class UserStatusUpdate(BaseModel):
    ativo: bool


class UserPasswordUpdate(BaseModel):
    senha: str = Field(min_length=8, max_length=128)


class FirstAccessPasswordChange(BaseModel):
    usuario: str = Field(min_length=3, max_length=254)
    senha_temporaria: str = Field(min_length=8, max_length=128)
    nova_senha: str = Field(min_length=8, max_length=128)


class TemporaryPasswordPublic(BaseModel):
    usuario_id: int
    nome_usuario: str
    senha_temporaria: str


class UserPermissionsUpdate(BaseModel):
    telas_permitidas: list[str]

    @field_validator('telas_permitidas')
    @classmethod
    def validate_telas_permitidas(cls, value):
        return normalizar_telas(value)


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirm(BaseModel):
    token: str = Field(min_length=32, max_length=256)
    nova_senha: str = Field(min_length=8, max_length=128)


class FilterPage(BaseModel):
    offset: int = Field(ge=0, default=0)
    limit: int = Field(ge=0, default=10)


class FilterSearch(FilterPage):
    processo_recurso: str | None = None
    numero_protocolo: str | None = None
    numero_lote: str | None = None
    processo: str | None = None
    cd_remessa: int | None = None
    cd_atendimento: int | None = None
    cd_reg: int | None = None
    nr_guia: str | None = None
    cd_senha: str | None = None
    nm_paciente: str | None = None
    nm_convenio: str | None = None
    descricao: str | None = None


class Message(BaseModel):
    message: str


TAMANHO_CNPJ = 14
LIMITE_RESTO_DIGITO_CNPJ = 2


def _normalizar_cnpj(value) -> str:
    cnpj = ''.join(
        character for character in str(value or '') if character.isdigit()
    )
    if len(cnpj) != TAMANHO_CNPJ or len(set(cnpj)) == 1:
        raise ValueError('Informe um CNPJ válido.')
    numeros = [int(character) for character in cnpj]
    for tamanho in (12, 13):
        pesos = list(range(tamanho - 7, 1, -1)) + list(range(9, 1, -1))
        soma = sum(
            numero * peso
            for numero, peso in zip(numeros[:tamanho], pesos, strict=True)
        )
        digito = (
            0 if soma % 11 < LIMITE_RESTO_DIGITO_CNPJ else 11 - (soma % 11)
        )
        if numeros[tamanho] != digito:
            raise ValueError('Informe um CNPJ válido.')
    return cnpj


class EmpresaEmissoraCreate(BaseModel):
    cnpj: str
    razao_social: str = Field(min_length=1, max_length=200)

    @field_validator('cnpj', mode='before')
    @classmethod
    def normalize_cnpj(cls, value):
        return _normalizar_cnpj(value)

    @field_validator('razao_social', mode='before')
    @classmethod
    def normalize_razao_social(cls, value):
        razao_social = str(value or '').strip()
        if not razao_social:
            raise ValueError('Informe a razão social.')
        return razao_social


class EmpresaEmissoraUpdate(EmpresaEmissoraCreate):
    pass


class EmpresaEmissoraStatusUpdate(BaseModel):
    ativo: bool


class EmpresaEmissoraPublic(BaseModel):
    id: int
    cnpj: str
    razao_social: str
    ativo: bool
    usuario_criacao_id: int | None
    criado_por: str | None = None
    usuario_atualizacao_id: int | None
    atualizado_por: str | None = None
    data_criacao: datetime
    data_atualizacao: datetime

    model_config = ConfigDict(from_attributes=True)


class EmpresasEmissorasList(BaseModel):
    empresas: list[EmpresaEmissoraPublic]
    total: int


class SolicitacaoNotaEmpresaEmissoraInput(BaseModel):
    empresa_emissora_id: int = Field(gt=0)


class SolicitacaoNotaCreate(BaseModel):
    codigo_atendimento: int = Field(gt=0)
    local: LocalSolicitacaoNota
    procedimento: str = Field(min_length=1, max_length=10000)
    valor_nota: Decimal = Field(gt=0, max_digits=14, decimal_places=2)

    @field_validator('procedimento', mode='before')
    @classmethod
    def normalize_procedimento(cls, value):
        procedimento = str(value or '').strip()
        if not procedimento:
            raise ValueError('Informe o procedimento.')
        return procedimento


class SolicitacaoNotaUpdate(BaseModel):
    local: LocalSolicitacaoNota
    procedimento: str = Field(min_length=1, max_length=10000)
    valor_nota: Decimal = Field(gt=0, max_digits=14, decimal_places=2)

    @field_validator('procedimento', mode='before')
    @classmethod
    def normalize_procedimento(cls, value):
        procedimento = str(value or '').strip()
        if not procedimento:
            raise ValueError('Informe o procedimento.')
        return procedimento


class ProcedimentoAtendimentoPublic(BaseModel):
    codigo: str | None = None
    descricao: str
    grupo: str | None = None
    codigo_convenio: int | None = None
    convenio: str | None = None
    convenio_elegivel_nfse: bool = False
    quantidade: Decimal | None = None
    valor_total: Decimal | None = None
    realizado_em: datetime | None = None
    prestador: str | None = None


class SolicitacaoAtendimentoHistoricoPublic(BaseModel):
    id: int
    local: LocalSolicitacaoNota
    procedimento: str
    valor_nota: Decimal | None = None
    cadastrado_por: str | None = None
    motivo: str | None = None
    status: StatusWorkflowSolicitacao
    ativo: bool
    data_criacao: datetime
    validado_em: datetime | None = None
    emissao_id: int | None = None
    status_emissao: StatusEmissaoNfse | None = None
    numero_nfse: str | None = None
    arquivo_disponivel: bool = False


class SolicitacoesAtendimentoHistoricoList(BaseModel):
    solicitacoes: list[SolicitacaoAtendimentoHistoricoPublic]
    total: int = Field(ge=0)


class AtendimentoSolicitacaoNotaPublic(BaseModel):
    codigo_atendimento: int
    codigo_paciente: int
    codigo_convenio: int
    nm_paciente: str
    convenio: str
    nr_cpf: str | None = None
    nr_cep: str | None = None
    ds_endereco: str | None = None
    nr_endereco: str | None = None
    nm_bairro: str | None = None
    ds_complemento: str | None = None
    email: str | None = None
    nr_fone: str | None = None
    tipo_atendimento: str
    procedimentos_atendimento: list[ProcedimentoAtendimentoPublic] = Field(
        default_factory=list
    )
    procedimentos_atendimento_disponiveis: bool = True
    valor_total_procedimentos: Decimal = Decimal('0')
    valor_total_procedimentos_elegiveis_nfse: Decimal = Decimal('0')


class SolicitacaoNotaPublic(AtendimentoSolicitacaoNotaPublic):
    model_config = ConfigDict(from_attributes=True)

    id: int
    local: LocalSolicitacaoNota
    procedimento: str
    valor_nota: Decimal | None = Field(default=None, ge=0)
    empresa_emissora_id: int | None = None
    cnpj_emissor: str | None = None
    razao_social_emissor: str | None = None
    usuario_id: int
    cadastrado_por: str | None = None
    status: StatusWorkflowSolicitacao | None = None
    ativo: bool = True
    data_criacao: datetime


class SolicitacaoNotaWorkflowPublic(SolicitacaoNotaPublic):
    workflow_id: int
    status: StatusWorkflowSolicitacao
    validacao: DecisaoValidacaoSolicitacao | None = None
    motivo_recusa: str | None = None
    validado_por_id: int | None = None
    validado_por: str | None = None
    validado_em: datetime | None = None
    inativado_por_id: int | None = None
    inativado_por: str | None = None
    inativado_em: datetime | None = None
    workflow_atualizado_em: datetime
    solicitacoes_anteriores: list[SolicitacaoAtendimentoHistoricoPublic] = (
        Field(default_factory=list)
    )


class SolicitacaoNotaWorkflowList(BaseModel):
    solicitacoes: list[SolicitacaoNotaWorkflowPublic]
    total: int
    limit: int
    offset: int


class SolicitacaoNotaWorkflowFilter(BaseModel):
    status: StatusWorkflowSolicitacao = (
        StatusWorkflowSolicitacao.PENDENTE_VALIDACAO
    )
    incluir_inativas: bool = False
    codigo_atendimento: int | None = Field(default=None, gt=0)
    nome_paciente: str | None = Field(default=None, max_length=200)
    cpf: str | None = Field(default=None, max_length=20)
    convenio: str | None = Field(default=None, max_length=100)
    tipo_atendimento: str | None = Field(default=None, max_length=50)
    local: str | None = Field(default=None, max_length=20)
    data_inicio: date | None = None
    data_fim: date | None = None
    limit: int = Field(default=10, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    @model_validator(mode='after')
    def validate_periodo(self):
        if (
            self.data_inicio is not None
            and self.data_fim is not None
            and self.data_fim < self.data_inicio
        ):
            raise ValueError(
                'A data final deve ser igual ou posterior à data inicial.'
            )
        return self


class SolicitacaoNotaFilter(BaseModel):
    codigo_atendimento: int | None = Field(default=None, gt=0)
    nome_paciente: str | None = Field(default=None, max_length=200)
    convenio: str | None = Field(default=None, max_length=100)
    local: LocalSolicitacaoNota | None = None
    status: StatusWorkflowSolicitacao | None = None
    limit: int = Field(default=10, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class StatusAcompanhamentoParticular(str, Enum):
    SEM_SOLICITACAO = 'SEM_SOLICITACAO'
    PENDENTE_VALIDACAO = 'PENDENTE_VALIDACAO'
    RECUSADA = 'RECUSADA'
    VALIDADA = 'VALIDADA'
    PENDENTE_EMISSAO = 'PENDENTE_EMISSAO'
    PROCESSANDO = 'PROCESSANDO'
    EMITIDA = 'EMITIDA'
    EMITIDA_DIRETAMENTE_ISS = 'EMITIDA_DIRETAMENTE_ISS'
    ERRO_EMISSAO = 'ERRO_EMISSAO'
    INATIVA = 'INATIVA'
    AGUARDANDO_RECEBIMENTO = 'AGUARDANDO_RECEBIMENTO'
    EMITIDA_AMBIENTE_NACIONAL = 'EMITIDA_AMBIENTE_NACIONAL'


class OrigemNfseAcompanhamento(str, Enum):
    AMBIENTE_NACIONAL = 'AMBIENTE_NACIONAL'
    ISS_FORTALEZA = 'ISS_FORTALEZA'


class OrigemRecebimentoMv(str, Enum):
    TESOURARIA = 'TESOURARIA'
    ADIANTAMENTO = 'ADIANTAMENTO'


class ConvenioAcompanhamentoParticular(str, Enum):
    PARTICULAR = 'PARTICULAR'
    PRONTOREDE = 'PRONTOREDE'
    PRONTO_CHECKUP = 'PRONTO_CHECKUP'


class AcompanhamentoParticularFilter(BaseModel):
    data_inicio: date = Field(
        default_factory=lambda: datetime.now(
            ZoneInfo('America/Sao_Paulo')
        ).date()
    )
    data_fim: date = Field(
        default_factory=lambda: datetime.now(
            ZoneInfo('America/Sao_Paulo')
        ).date()
    )
    codigo_atendimento: int | None = Field(default=None, gt=0)
    nome_paciente: str | None = Field(default=None, max_length=200)
    tipo_atendimento: TipoAtendimento | None = None
    convenio: ConvenioAcompanhamentoParticular | None = None
    status: StatusAcompanhamentoParticular | None = None
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    @model_validator(mode='after')
    def validate_periodo(self):
        if self.data_fim < self.data_inicio:
            raise ValueError(
                'A data final deve ser igual ou posterior à data inicial.'
            )
        return self


class AcompanhamentoParticularItem(BaseModel):
    codigo_atendimento: int
    codigo_paciente: int
    codigo_convenio: int
    nome_paciente: str
    nr_cpf: str | None = None
    convenio: str
    tipo_atendimento: str | None = None
    data_atendimento: datetime
    data_alta: datetime | None = None
    valor_conta: Decimal = Decimal('0')
    quantidade_lancamentos: int = Field(default=0, ge=0)
    status: StatusAcompanhamentoParticular
    solicitacao_id: int | None = None
    workflow_status: StatusWorkflowSolicitacao | None = None
    emissao_id: int | None = None
    lote_id: int | None = None
    emissao_status: StatusEmissaoNfse | None = None
    cnpj_emissor: str | None = None
    razao_social_emissor: str | None = None
    numero_nfse: str | None = None
    codigo_verificacao_nfse: str | None = None
    valor_nfse: Decimal | None = None
    nfse_externa_row_hash: str | None = None
    nfse_origem: OrigemNfseAcompanhamento | None = None
    chave_acesso_nfse: str | None = None
    protocolo: str | None = None
    erro_emissao: str | None = None
    emissao_atualizada_em: datetime | None = None
    arquivo_disponivel: bool = False
    solicitada_em: datetime | None = None
    atualizada_em: datetime | None = None
    recebido_mv: bool = False
    recebimento_origem: OrigemRecebimentoMv | None = None
    recebimento_data: datetime | None = None
    recebimento_valor: Decimal | None = None
    solicitacao: SolicitacaoNotaWorkflowPublic | None = None


class AcompanhamentoParticularResumoStatus(BaseModel):
    status: StatusAcompanhamentoParticular
    quantidade: int = Field(default=0, ge=0)
    valor_total: Decimal = Field(default=Decimal('0'), ge=0)


class AcompanhamentoParticularPacienteDia(BaseModel):
    nome: str
    inicial: str
    status: StatusAcompanhamentoParticular


class AcompanhamentoParticularResumoDia(BaseModel):
    data: date
    total: int = Field(default=0, ge=0)
    emitidas: int = Field(default=0, ge=0)
    pendentes: int = Field(default=0, ge=0)
    valor_total: Decimal = Field(default=Decimal('0'), ge=0)
    resumo_status: list[AcompanhamentoParticularResumoStatus]
    pacientes: list[AcompanhamentoParticularPacienteDia]
    pacientes_restantes: int = Field(default=0, ge=0)


class AcompanhamentoParticularList(BaseModel):
    atendimentos: list[AcompanhamentoParticularItem]
    resumo_status: list[AcompanhamentoParticularResumoStatus]
    resumo_diario: list[AcompanhamentoParticularResumoDia]
    data_inicio: date
    data_fim: date
    total_periodo: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)
    valor_total_periodo: Decimal = Field(default=Decimal('0'), ge=0)
    limit: int
    offset: int


class SolicitacaoNotaEmissaoFilter(BaseModel):
    nome_paciente: str | None = Field(default=None, max_length=200)
    cpf: str | None = Field(default=None, max_length=20)
    tipo_atendimento: str | None = Field(default=None, max_length=50)
    local: str | None = Field(default=None, max_length=20)
    cnpj_emissor: str | None = Field(default=None, max_length=20)
    limit: int = Field(default=10, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    @field_validator('cnpj_emissor', mode='before')
    @classmethod
    def normalize_optional_cnpj(cls, value):
        if value is None or not str(value).strip():
            return None
        return _normalizar_cnpj(value)


class ValidacaoSolicitacaoNotaInput(BaseModel):
    decisao: DecisaoValidacaoSolicitacao
    motivo_recusa: str | None = Field(default=None, max_length=500)

    @field_validator('motivo_recusa', mode='before')
    @classmethod
    def normalize_motivo_recusa(cls, value):
        motivo = str(value or '').strip()
        return motivo or None

    @model_validator(mode='after')
    def validate_motivo_recusa(self):
        if (
            self.decisao == DecisaoValidacaoSolicitacao.RECUSADA
            and not self.motivo_recusa
        ):
            raise ValueError('Informe o motivo da recusa.')
        if self.decisao == DecisaoValidacaoSolicitacao.VALIDADA:
            self.motivo_recusa = None
        return self


class EmissaoNfseCreate(BaseModel):
    solicitacao_ids: list[int] = Field(min_length=1, max_length=100)

    @field_validator('solicitacao_ids')
    @classmethod
    def validate_solicitacoes_unicas(cls, value):
        if any(solicitacao_id <= 0 for solicitacao_id in value):
            raise ValueError('Solicitação inválida.')
        if len(value) != len(set(value)):
            raise ValueError('Não repita solicitações no lote.')
        return value


class EmissaoNfsePublic(BaseModel):
    id: int
    solicitacao_nota_id: int
    lote_id: int
    usuario_id: int
    status: str
    empresa_emissora_id: int | None = None
    cnpj_emissor: str | None = None
    razao_social_emissor: str | None = None
    numero_nfse: str | None = None
    protocolo: str | None = None
    erro: str | None = None
    data_criacao: datetime
    data_atualizacao: datetime

    model_config = ConfigDict(from_attributes=True)


class SolicitacaoNotaEmissaoPublic(SolicitacaoNotaWorkflowPublic):
    emissao_id: int | None = None
    lote_id: int | None = None
    status_emissao: StatusEmissaoNfse | None = None
    numero_nfse: str | None = None
    protocolo: str | None = None
    erro_emissao: str | None = None
    emissao_criada_em: datetime | None = None
    emissao_atualizada_em: datetime | None = None
    arquivo_disponivel: bool = False


class SolicitacaoNotaResumoStatus(BaseModel):
    status: StatusWorkflowSolicitacao
    quantidade: int = Field(ge=0)
    valor_total: Decimal = Field(default=Decimal('0'), ge=0)


class SolicitacaoNotaList(BaseModel):
    solicitacoes: list[SolicitacaoNotaEmissaoPublic]
    resumo_status: list[SolicitacaoNotaResumoStatus]
    total: int
    limit: int
    offset: int


class SolicitacaoNotaEmissaoList(BaseModel):
    solicitacoes: list[SolicitacaoNotaEmissaoPublic]
    total: int
    limit: int
    offset: int


class LoteEmissaoNfsePublic(BaseModel):
    lote_id: int
    tipo: str
    status: str
    quantidade: int
    dag_run_id: str | None = None
    airflow_disparado_em: datetime | None = None
    erro_disparo: str | None = None
    data_criacao: datetime
    emissoes: list[EmissaoNfsePublic]
    message: str | None = None


class RegistroGlosaCreate(BaseModel):
    codigo_paciente: int
    nm_paciente: str | None = None
    cd_remessa: int
    cd_atendimento: int
    conta: int
    cd_lancamento: int | None = None
    demonstrativo_id_registro: str | None = Field(
        default=None,
        max_length=255,
    )
    cd_prestador: int
    cd_convenio: int
    tp_atendimento: TipoAtendimento
    procedimento: str
    cd_tuss: str | None = None
    convenio: str
    guia: str
    prestador: str
    data_atendimento: datetime
    valor: Decimal
    processo_controle_fatura_gab: str
    processo_recurso: str | None = None
    numero_lote: str | None = Field(default=None, max_length=255)
    data_glosa: date
    motivo_glosa: str
    descricao_glosa: str
    qtd_registro: Decimal = Field(gt=0)
    descricao_item: str | None = None
    data_alta: datetime | None = None
    data_lancamento: datetime | None = None
    cd_gru_pro: int | None = None
    ds_gru_pro: str | None = None
    cd_gru_fat: int | None = None
    ds_gru_fat: str | None = None
    qtd_recursado: Decimal | None = Field(
        default=None,
        gt=0,
        validation_alias=AliasChoices(
            'qtd_recursado',
            'qtd_recursada',
            'qtd_glosada',
            'qtd_glosado',
        ),
    )
    valor_recursado: Decimal | None = Field(
        default=None,
        gt=0,
        validation_alias=AliasChoices('valor_recursado', 'valor_glosado'),
    )
    dt_recurso: date
    dt_pagamento: date | None = None
    dt_recebimento: date | None = None
    valor_recebido: Decimal | None = None
    qtd_recebida: Decimal | None = None
    observacao_recebimento: str | None = None
    sn_glosado: str = 'true'

    @field_validator('processo_controle_fatura_gab', mode='before')
    @classmethod
    def validate_required_text(cls, value):
        text = str(value or '').strip()
        if not text:
            raise ValueError('campo obrigatorio')
        return text

    @field_validator('motivo_glosa', mode='before')
    @classmethod
    def normalize_motivo_glosa(cls, value):
        text = str(value or '').strip()
        match = re.match(r'^(\d+)', text)
        if match is None:
            raise ValueError('informe somente o codigo numerico da glosa')
        return match.group(1)

    @field_validator('processo_recurso', mode='before')
    @classmethod
    def normalize_optional_processo_recurso(cls, value):
        text = str(value or '').strip()
        return text or None

    @field_validator('numero_lote', mode='before')
    @classmethod
    def normalize_optional_numero_lote(cls, value):
        text = str(value or '').strip()
        return text or None

    @model_validator(mode='after')
    def validate_glosa_business_rules(self):
        today = datetime.now(ZoneInfo('America/Sao_Paulo')).date()
        if self.data_glosa > today:
            raise ValueError(
                'A data da glosa nao pode ser maior que a data atual.'
            )
        if self.dt_pagamento is not None and self.dt_pagamento > today:
            raise ValueError(
                'A data do pagamento nao pode ser maior que a data atual.'
            )
        if self.dt_recurso > today:
            raise ValueError(
                'A data do recurso nao pode ser maior que a data atual.'
            )
        if (
            self.dt_pagamento is not None
            and self.data_glosa > self.dt_pagamento
        ):
            raise ValueError(
                'A data da glosa deve ser igual ou anterior '
                'a data do pagamento.'
            )
        if (
            self.dt_recurso < self.data_glosa
            or (
                self.dt_pagamento is not None
                and self.dt_recurso < self.dt_pagamento
            )
        ):
            raise ValueError(
                'A data do recurso nao pode ser anterior as datas '
                'da glosa ou do pagamento.'
            )
        if self.sn_glosado == 'true' and (
            self.qtd_recursado is None or self.valor_recursado is None
        ):
            raise ValueError(
                'Informe quantidade e valor para registrar recurso.'
            )
        if (
            self.qtd_recursado is not None
            and self.qtd_recursado > self.qtd_registro
        ):
            raise ValueError(
                'A quantidade glosada/acatada nao pode exceder '
                'a quantidade do registro.'
            )
        if (
            self.valor_recursado is not None
            and self.valor_recursado > self.valor
        ):
            raise ValueError(
                'O valor glosado/acatado nao pode exceder o valor do registro.'
            )
        if self.sn_glosado == 'not' and (
            self.dt_recebimento is not None
            or self.valor_recebido is not None
            or self.qtd_recebida is not None
            or self.observacao_recebimento
        ):
            raise ValueError('Acatos nao podem possuir dados de recebimento.')
        return self

    @field_validator('sn_glosado', mode='before')
    @classmethod
    def normalize_sn_glosado(cls, value):
        if value in (False, 'false', 'False', 'not', 'NOT'):
            return 'not'
        return 'true'


class RegistroGlosaPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    codigo_paciente: int
    nm_paciente: str | None = None
    cd_remessa: int
    cd_atendimento: int
    conta: int
    cd_lancamento: int | None = None
    cd_prestador: int
    cd_convenio: int
    tp_atendimento: TipoAtendimento
    procedimento: str
    cd_tuss: str | None = None
    convenio: str
    guia: str
    prestador: str
    data_atendimento: datetime
    valor: Decimal
    processo_controle_fatura_gab: str
    processo_recurso: str | None = None
    numero_lote: str | None = None
    data_glosa: date
    motivo_glosa: str | None
    descricao_glosa: str
    descricao_glosa_agrupada: str | None = None
    descricao_recurso_agrupada: str | None = None
    descricao_acato_agrupada: str | None = None
    qtd_registro: Decimal | None = None
    descricao_item: str | None = None
    data_alta: datetime | None = None
    data_lancamento: datetime | None = None
    cd_gru_pro: int | None = None
    ds_gru_pro: str | None = None
    cd_gru_fat: int | None = None
    ds_gru_fat: str | None = None
    qtd_recursado: Decimal | None = None
    valor_recursado: Decimal | None = None
    dt_recurso: date | None = None
    dt_pagamento: date | None = None
    dt_recebimento: date | None = None
    valor_recebido: Decimal | None = None
    qtd_recebida: Decimal | None = None
    observacao_recebimento: str | None = None
    sn_glosado: str
    sn_ativo: str
    origem_registro: str
    data_criacao: datetime
    conciliacao_remessa_id: int | None = None
    valor_glosa_origem: Decimal | None = None
    valor_glosa_pendente: Decimal | None = None
    status_tratativa: str
    valor_indicador: Decimal


class RegistroGlosaDescricaoAgrupadaUpdate(BaseModel):
    recursos_ids: list[int] = Field(default_factory=list)
    descricao_recurso: str | None = Field(default=None, max_length=4000)
    acatos_ids: list[int] = Field(default_factory=list)
    descricao_acato: str | None = Field(default=None, max_length=4000)

    @field_validator('recursos_ids', 'acatos_ids', mode='before')
    @classmethod
    def normalize_ids_descricao_agrupada(cls, value):
        return list(dict.fromkeys(value or []))

    @field_validator('descricao_recurso', 'descricao_acato', mode='before')
    @classmethod
    def normalize_descricao_agrupada(cls, value):
        text = str(value or '').strip()
        return text or None

    @model_validator(mode='after')
    def validate_descricao_agrupada(self):
        if not self.recursos_ids and not self.acatos_ids:
            raise ValueError('Selecione ao menos um recurso ou acato.')
        if self.recursos_ids and not self.descricao_recurso:
            raise ValueError('Informe a descricao dos recursos selecionados.')
        if self.acatos_ids and not self.descricao_acato:
            raise ValueError('Informe a descricao dos acatos selecionados.')
        if self.recursos_ids and self.acatos_ids:
            raise ValueError(
                'Selecione registros de um unico tipo: recurso ou acato.'
            )
        return self


class RegistroGlosaDescricaoAgrupadaPublic(BaseModel):
    recursos_atualizados: list[int]
    acatos_atualizados: list[int]


class RegistroGlosas(BaseModel):
    glosas: list[RegistroGlosaPublic]


class RegistroGlosaRecebimentoUpdate(BaseModel):
    dt_recebimento: date
    valor_recebido: Decimal = Field(gt=0)
    qtd_recebida: Decimal = Field(gt=0)
    observacao_recebimento: str | None = None


class PrazoRecursoConvenioInput(BaseModel):
    cd_convenio: int
    convenio: str
    dias_para_recurso: int = Field(ge=0, le=365)
    habilitado: bool = True
    # Empresa cujo CNPJ vai no cabeçalho do PDF de recurso. Campo ausente no
    # payload mantém o valor salvo; null volta ao CNPJ padrão do hospital.
    empresa_emissora_id: int | None = None


class PrazoRecursoConvenioPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    cd_convenio: int
    convenio: str
    dias_para_recurso: int | None = None
    configurado: bool = False
    habilitado: bool = True
    empresa_emissora_id: int | None = None


class EmpresaRecursoOpcao(BaseModel):
    id: int
    cnpj: str
    razao_social: str


class PrazoRecursoConvenioList(BaseModel):
    convenios: list[PrazoRecursoConvenioPublic]
    empresas: list[EmpresaRecursoOpcao] = []


class ConvenioPublic(BaseModel):
    cd_convenio: int
    nm_convenio: str


class ConvenioList(BaseModel):
    convenios: list[ConvenioPublic]


class TissPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    codigo_termo: str
    termo: str
    dt_inicio_vigencia: date | None = None
    dt_fim_vigencia: date | None = None
    dt_fim_implantacao: date | None = None


class TissList(BaseModel):
    itens: list[TissPublic]


class Token(BaseModel):
    access_token: str
    token_type: str


class VersaoOracle(BaseModel):
    banner: str


class Atendimento(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    cd_reg: int
    cd_lancamento: int
    cd_atendimento: int | None = None
    cd_paciente: int | None = None
    nm_paciente: str | None = None
    cd_remessa: int | None = None
    cd_regra: int | None = None
    ds_regra: str | None = None
    cd_convenio: int | None = None
    cnpj_convenio: str | None = None
    nm_convenio: str | None = None
    cd_gru_fat: int | None = None
    ds_gru_fat: str | None = None
    cd_pro_fat: str | None = None
    descricao: str | None = None
    nr_guia: str | None = None
    cd_senha: str | None = None
    nr_carteira: str | None = None
    dt_atendimento: datetime | None = None
    dt_alta: datetime | None = None
    dt_remessa: datetime | None = None
    dt_competencia: date | None = None
    dt_fechamento: datetime | None = None
    dt_lancamento: datetime | None = None
    hr_lancamento: datetime | None = None
    cd_prestador: int | None = None
    nm_prestador: str | None = None
    sn_fechada: str | None = None
    sn_pertence_pacote: str | None = None
    qt_lancamento: Decimal | None = None
    vl_unitario: Decimal | None = None
    vl_total_conta: Decimal | None = None
    vl_total_registro: Decimal | None = None
    vl_honorario_unitario: Decimal | None = None
    vl_acrescimo: Decimal | None = None
    vl_desconto: Decimal | None = None
    cd_ati_med: str | None = None
    ds_ati_med: str | None = None
    cd_usuario: str | None = None
    nm_usuario: str | None = None
    tp_atendimento: TipoAtendimento | None = None
    dt_ordenacao: datetime | None = None


class Atendimentos(BaseModel):
    atendimentos: list[Atendimento]
    total: int
    limit: int | None = None
    offset: int


class NfsePendenteConciliacao(BaseModel):
    row_hash: str
    numero_nfse: str
    data_emissao: datetime | None = None
    convenio: str
    cnpj_convenio: str
    impostos: Decimal
    valor_nfse: Decimal


class NfsesPendentesConciliacao(BaseModel):
    notas: list[NfsePendenteConciliacao]
    total: int
    valor_total_nfse: Decimal
    limit: int
    offset: int


class RemessaConciliacaoPublic(BaseModel):
    cd_remessa: int
    cd_convenio: int | None = None
    convenio: str
    cnpj_convenio: str
    valor_total: Decimal
    possui_recurso_aberto: bool = False
    valor_recursado: Decimal = Decimal('0.00')
    tp_conciliacao: str = 'faturamento'
    valor_remessa_original: Decimal | None = None
    valor_recebimento_pendente: Decimal = Decimal('0.00')
    valor_total_acatado: Decimal = Decimal('0.00')
    saldo_cobravel: Decimal = Decimal('0.00')
    valor_elegivel_conciliacao: Decimal = Decimal('0.00')
    situacao_financeira: str = 'aberta'


class RestricaoRemessaConciliacaoPublic(BaseModel):
    cd_remessa: int
    motivo: str
    message: str
    valor_total_acatado: Decimal = Decimal('0.00')
    saldo_cobravel: Decimal | None = None
    remessa_recebida_integralmente: bool = False
    remessa_encerrada_financeiramente: bool = False


class RemessasConciliacaoList(BaseModel):
    remessas: list[RemessaConciliacaoPublic]
    message: str | None = None
    restricao: RestricaoRemessaConciliacaoPublic | None = None


class HistoricoNfseRemessaPublic(BaseModel):
    id: int
    numero_nfse: str
    data_emissao: datetime | None = None
    valor_nfse: Decimal
    valor_alocado: Decimal
    valor_impostos: Decimal
    valor_glosado: Decimal
    tipo_conciliacao: str
    data_previsao_recebimento: date
    data_recebimento: date | None = None
    conta_bancaria_id: int | None = None
    data_conciliacao: datetime


class RemessaFaturamentoCardPublic(BaseModel):
    cd_remessa: int
    data_competencia: date | None = None
    convenio: str
    cnpj_convenio: str
    valor_remessa: Decimal
    valor_conciliado: Decimal
    valor_impostos: Decimal
    valor_acatado: Decimal
    valor_nao_conciliado: Decimal
    valor_recurso_disponivel: Decimal
    valor_disponivel_conciliacao: Decimal
    processo_recebimento: str | None = None
    historico: list[HistoricoNfseRemessaPublic]


class RemessasFaturamentoList(BaseModel):
    remessas: list[RemessaFaturamentoCardPublic]
    total: int
    valor_total_conciliado: Decimal
    valor_total_nao_conciliado: Decimal
    limit: int
    offset: int


class NfseSaldoRemessaPublic(BaseModel):
    row_hash: str
    numero_nfse: str
    data_emissao: datetime | None = None
    convenio: str
    cnpj_convenio: str
    valor_bruto_nfse: Decimal
    valor_nfse: Decimal
    valor_utilizado: Decimal
    saldo_nfse: Decimal
    impostos: Decimal
    impostos_utilizados: Decimal
    saldo_impostos: Decimal
    valor_sugerido: Decimal


class NfsesSaldoRemessaList(BaseModel):
    notas: list[NfseSaldoRemessaPublic]
    message: str | None = None
    valor_disponivel_remessa: Decimal


class NfseConciliacaoRemessaInput(BaseModel):
    nfse_row_hash: str = Field(min_length=1, max_length=256)
    valor_alocado: Decimal = Field(gt=0)
    valor_impostos: Decimal = Field(default=Decimal('0.00'), ge=0)
    sn_glosado: bool = False
    valor_glosado: Decimal = Field(default=Decimal('0.00'), ge=0)
    data_previsao_recebimento: date
    data_recebimento: date | None = None
    conta_bancaria_id: int | None = Field(default=None, gt=0)
    conta_plano_contas: str | None = Field(default=None, max_length=255)
    conta_centro_custo: str | None = Field(default=None, max_length=255)
    lancamento_extrato_id: int | None = Field(default=None, gt=0)

    @field_validator('nfse_row_hash', mode='before')
    @classmethod
    def validate_nfse_row_hash(cls, value):
        normalized = str(value or '').strip()
        if not normalized:
            raise ValueError('campo obrigatorio')
        return normalized

    @field_validator('conta_plano_contas', 'conta_centro_custo')
    @classmethod
    def normalize_optional_text(cls, value):
        normalized = str(value or '').strip()
        return normalized or None

    @model_validator(mode='after')
    def validate_glosa_e_recebimento(self):
        self.sn_glosado = self.valor_glosado > 0
        if (
            self.data_recebimento is not None
            and self.conta_bancaria_id is None
        ):
            raise ValueError(
                'Selecione a conta bancaria quando a data de recebimento '
                'for informada.'
            )
        if self.data_recebimento is None and (
            self.conta_bancaria_id is not None
            or self.lancamento_extrato_id is not None
        ):
            raise ValueError(
                'Informe a data de recebimento para vincular conta bancaria '
                'ou lancamento do extrato.'
            )
        today = datetime.now(ZoneInfo('America/Sao_Paulo')).date()
        if self.data_recebimento is not None and self.data_recebimento > today:
            raise ValueError(
                'A data do recebimento nao pode ser maior que a data atual.'
            )
        return self


class ConciliacaoRemessaCreate(BaseModel):
    processo_recebimento: str = Field(min_length=1, max_length=255)
    notas: list[NfseConciliacaoRemessaInput] = Field(min_length=1)

    @field_validator('processo_recebimento', mode='before')
    @classmethod
    def validate_processo_recebimento(cls, value):
        normalized = str(value or '').strip()
        if not normalized:
            raise ValueError('campo obrigatorio')
        return normalized

    @model_validator(mode='after')
    def validate_notas_unicas(self):
        hashes = [nota.nfse_row_hash for nota in self.notas]
        if len(hashes) != len(set(hashes)):
            raise ValueError(
                'Uma mesma NFS-e nao pode ser adicionada mais de uma vez.'
            )
        return self


class ConciliacaoRemessaPublic(BaseModel):
    processo_remessa_id: int
    cd_remessa: int
    processo_recebimento: str
    quantidade_notas: int
    valor_alocado: Decimal
    valor_impostos: Decimal
    valor_glosado: Decimal
    valor_nao_conciliado: Decimal
    remessa: RemessaFaturamentoCardPublic
    message: str


class ValorConciliacaoRemessaUpdate(BaseModel):
    cd_remessa: int = Field(gt=0)
    valor_glosado: Decimal = Field(ge=0)
    valor_recebido: Decimal = Field(gt=0)
    valor_impostos: Decimal = Field(default=Decimal('0.00'), ge=0)


class ConciliacaoFaturamentoUpdate(BaseModel):
    processo_recebimento: str | None = Field(default=None, max_length=255)
    data_previsao_recebimento: date | None = None
    remessas: list[ValorConciliacaoRemessaUpdate] | None = None

    @field_validator('processo_recebimento', mode='before')
    @classmethod
    def normalize_processo_recebimento(cls, value):
        if value is None:
            return None
        normalized = str(value).strip()
        if not normalized:
            raise ValueError('campo obrigatorio')
        return normalized

    @model_validator(mode='after')
    def validate_campos_informados(self):
        if (
            self.processo_recebimento is None
            and self.data_previsao_recebimento is None
            and not self.remessas
        ):
            raise ValueError('Informe ao menos um campo para atualizar.')
        if self.remessas:
            codigos = [item.cd_remessa for item in self.remessas]
            if len(codigos) != len(set(codigos)):
                raise ValueError(
                    'Uma remessa nao pode ser informada mais de uma vez.'
                )
        return self


class UsuarioOperacaoFinanceiraPublic(BaseModel):
    id: int
    nome: str
    email: str


class AuditoriaConciliacaoPublic(BaseModel):
    id: int
    conciliacao_origem_id: int
    numero_nfse: str
    acao: str
    usuario: UsuarioOperacaoFinanceiraPublic
    dados_anteriores: dict | None = None
    dados_novos: dict | None = None
    data_operacao: datetime


class RecebimentoConciliacaoPublic(BaseModel):
    id: int
    cd_remessa: int
    data_recebimento: date
    valor_recebido: Decimal
    conta_bancaria_id: int
    conta_plano_contas: str | None = None
    conta_centro_custo: str | None = None
    lancamento_extrato_id: int | None = None
    data_registro: datetime
    usuario: UsuarioOperacaoFinanceiraPublic


class NotaFiscalConciliacaoHistoricoPublic(BaseModel):
    id: int
    numero_nfse: str
    tipo_conciliacao: str
    valor_nfse: Decimal
    valor_vinculado_remessa: Decimal
    valor_alocado_nfse: Decimal
    valor_impostos: Decimal
    valor_glosado: Decimal
    data_previsao_recebimento: date
    data_recebimento: date | None = None
    data_criacao: datetime
    data_atualizacao: datetime | None = None
    data_inativacao: datetime | None = None
    valor_nfse: Decimal
    ativo: bool
    situacao_recebimento: str
    usuario_criacao: UsuarioOperacaoFinanceiraPublic
    usuario_atualizacao: UsuarioOperacaoFinanceiraPublic | None = None
    usuario_inativacao: UsuarioOperacaoFinanceiraPublic | None = None
    recebimentos: list[RecebimentoConciliacaoPublic]


class ConciliacaoGerenciamentoPublic(BaseModel):
    cd_remessa: int
    convenio: str
    cnpj_convenio: str
    processo_recebimento: str
    data_competencia: date | None = None
    valor_remessa: Decimal
    valor_alocado_nfse: Decimal
    valor_impostos: Decimal
    valor_glosado: Decimal
    ativo: bool
    situacao_recebimento: str
    notas: list[NotaFiscalConciliacaoHistoricoPublic]
    auditoria: list[AuditoriaConciliacaoPublic]


class ConciliacoesGerenciamentoList(BaseModel):
    conciliacoes: list[ConciliacaoGerenciamentoPublic]
    total: int
    total_ativas: int
    total_inativas: int
    total_recebidas: int
    total_sem_recebimento: int
    limit: int
    offset: int


class ConciliacaoAlteracaoPublic(BaseModel):
    id: int
    ativo: bool
    processo_recebimento: str
    data_previsao_recebimento: date
    usuario_operacao_id: int
    data_operacao: datetime
    message: str


class ContaBancariaRecebimentoPublic(BaseModel):
    id: int
    banco: str
    agencia: str
    digito_agencia: str | None = None
    conta: str
    digito: str | None = None
    descricao: str | None = None


class ContasBancariasRecebimentoList(BaseModel):
    contas: list[ContaBancariaRecebimentoPublic]


class LancamentoExtratoBancarioPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    conta_bancaria_id: int
    data_lancamento: date
    valor: Decimal
    descricao: str | None = None
    documento: str | None = None


class LancamentosExtratoBancarioList(BaseModel):
    lancamentos: list[LancamentoExtratoBancarioPublic]


class RemessaConciliacaoInput(BaseModel):
    cd_remessa: int = Field(gt=0)
    sn_glosado: bool = False
    valor_glosado: Decimal = Field(default=Decimal('0.00'), ge=0)
    valor_impostos: Decimal = Field(default=Decimal('0.00'), ge=0)

    @model_validator(mode='after')
    def validate_valor_glosado(self):
        self.sn_glosado = self.valor_glosado > 0
        return self


class ConciliacaoFaturamentoCreate(BaseModel):
    nfse_row_hash: str = Field(min_length=1, max_length=256)
    processo_recebimento: str = Field(min_length=1, max_length=255)
    data_previsao_recebimento: date
    data_recebimento: date | None = None
    conta_bancaria_id: int | None = Field(default=None, gt=0)
    conta_plano_contas: str | None = Field(default=None, max_length=255)
    conta_centro_custo: str | None = Field(default=None, max_length=255)
    lancamento_extrato_id: int | None = Field(default=None, gt=0)
    remessas: list[RemessaConciliacaoInput] = Field(min_length=1)

    @field_validator(
        'nfse_row_hash',
        'processo_recebimento',
        mode='before',
    )
    @classmethod
    def validate_required_text(cls, value):
        normalized = str(value or '').strip()
        if not normalized:
            raise ValueError('campo obrigatorio')
        return normalized

    @field_validator('conta_plano_contas', 'conta_centro_custo')
    @classmethod
    def normalize_optional_text(cls, value):
        normalized = str(value or '').strip()
        return normalized or None

    @model_validator(mode='after')
    def validate_recebimento(self):
        if (
            self.data_recebimento is not None
            and self.conta_bancaria_id is None
        ):
            raise ValueError(
                'Selecione a conta bancaria quando a data de recebimento '
                'for informada.'
            )
        if self.data_recebimento is None and (
            self.conta_bancaria_id is not None
            or self.lancamento_extrato_id is not None
        ):
            raise ValueError(
                'Informe a data de recebimento para vincular conta bancaria '
                'ou lancamento do extrato.'
            )
        today = datetime.now(ZoneInfo('America/Sao_Paulo')).date()
        if self.data_recebimento is not None and self.data_recebimento > today:
            raise ValueError(
                'A data do recebimento nao pode ser maior que a data atual.'
            )
        return self


class ConciliacaoFaturamentoPublic(BaseModel):
    id: int
    nfse_row_hash: str
    numero_nfse: str
    processo_recebimento: str
    valor_nfse: Decimal
    total_remessas: Decimal
    total_glosas: Decimal
    message: str


class RecebimentoRemessaCreate(BaseModel):
    conciliacao_id: int | None = Field(default=None, gt=0)
    cd_remessa: int = Field(gt=0)
    numero_nfse: str = Field(min_length=1, max_length=255)
    data_recebimento: date
    valor_recebido: Decimal = Field(gt=0)
    conta_bancaria_id: int = Field(gt=0)
    conta_plano_contas: str | None = Field(default=None, max_length=255)
    conta_centro_custo: str | None = Field(default=None, max_length=255)
    lancamento_extrato_id: int | None = Field(default=None, gt=0)

    @field_validator('numero_nfse', mode='before')
    @classmethod
    def validate_numero_nfse(cls, value):
        normalized = str(value or '').strip()
        if not normalized:
            raise ValueError('campo obrigatorio')
        return normalized

    @field_validator('conta_plano_contas', 'conta_centro_custo')
    @classmethod
    def normalize_optional_text(cls, value):
        normalized = str(value or '').strip()
        return normalized or None

    @model_validator(mode='after')
    def validate_data_recebimento(self):
        today = datetime.now(ZoneInfo('America/Sao_Paulo')).date()
        if self.data_recebimento > today:
            raise ValueError(
                'A data do recebimento nao pode ser maior que a data atual.'
            )
        return self


class RecebimentoRemessaUpdate(BaseModel):
    data_recebimento: date
    valor_recebido: Decimal = Field(gt=0)
    conta_bancaria_id: int = Field(gt=0)
    conta_plano_contas: str | None = Field(default=None, max_length=255)
    conta_centro_custo: str | None = Field(default=None, max_length=255)
    lancamento_extrato_id: int | None = Field(default=None, gt=0)

    @field_validator('conta_plano_contas', 'conta_centro_custo')
    @classmethod
    def normalize_optional_text(cls, value):
        normalized = str(value or '').strip()
        return normalized or None

    @model_validator(mode='after')
    def validate_data_recebimento(self):
        today = datetime.now(ZoneInfo('America/Sao_Paulo')).date()
        if self.data_recebimento > today:
            raise ValueError(
                'A data do recebimento nao pode ser maior que a data atual.'
            )
        return self


class RecebimentoRemessaPublic(BaseModel):
    id: int
    cd_remessa: int
    conciliacao_id: int
    numero_nfse: str
    data_recebimento: date
    valor_recebido: Decimal
    usuario_id: int
    conta_bancaria_id: int
    conta_plano_contas: str | None
    conta_centro_custo: str | None
    lancamento_extrato_id: int | None
    data_registro: datetime
    recebimento_integral: bool
    remessa_recebida_integralmente: bool
    remessa_encerrada_financeiramente: bool
    valor_total_remessa: Decimal
    valor_total_recebido: Decimal
    valor_total_acatado: Decimal
    saldo_em_aberto: Decimal


class RecebimentosRemessaList(BaseModel):
    recebimentos: list[RecebimentoRemessaPublic]
    total: int
    limit: int
    offset: int


class RecebimentoAnteriorNfsePublic(BaseModel):
    id: int
    data_recebimento: date
    valor_recebido: Decimal
    saldo_financeiro: Decimal
    conta_bancaria_id: int
    conta_plano_contas: str | None = None
    conta_centro_custo: str | None = None
    lancamento_extrato_id: int | None = None
    lancamento_extrato: LancamentoExtratoBancarioPublic | None = None
    data_registro: datetime


class NfseSemRecebimentoPublic(BaseModel):
    id: int
    numero_nfse: str
    tp_conciliacao: str
    data_previsao_recebimento: date
    data_criacao: datetime
    valor_nfse: Decimal
    valor_vinculado_remessa: Decimal
    valor_alocado_nfse: Decimal
    valor_impostos: Decimal
    valor_glosado: Decimal
    valor_recebido: Decimal
    valor_pendente: Decimal
    situacao: str
    em_atraso: bool
    dias_em_atraso: int
    recebimentos: list[RecebimentoAnteriorNfsePublic]


class RemessaSemRecebimentoPublic(BaseModel):
    cd_remessa: int
    convenio: str
    cnpj_convenio: str
    processo_recebimento: str
    data_competencia: date | None = None
    valor_remessa: Decimal
    quantidade_nfses_sem_recebimento: int
    valor_total_glosas: Decimal
    valor_total_impostos: Decimal
    valor_liquido: Decimal
    valor_recebido: Decimal
    valor_pendente: Decimal
    situacao: str
    em_atraso: bool
    dias_em_atraso: int
    notas: list[NfseSemRecebimentoPublic]


class ConciliacoesSemRecebimentoList(BaseModel):
    conciliacoes: list[RemessaSemRecebimentoPublic]
    total: int
    total_remessas_sem_recebimento: int
    valor_total_recebido: Decimal
    valor_total_pendente: Decimal
    limit: int
    offset: int


class ItemFollowUpGlosaPublic(BaseModel):
    demonstrativo_id_registro: str | None = None
    cd_paciente: int
    nm_paciente: str | None = None
    cd_remessa: int
    cd_atendimento: int
    cd_reg: int
    cd_lancamento: int | None = None
    cd_prestador: int
    nm_prestador: str
    cd_convenio: int
    nm_convenio: str
    tp_atendimento: TipoAtendimento
    cd_pro_fat: str
    cd_tuss: str | None = None
    codigo_servico: str
    numero_protocolo: str | None = None
    numero_lote: str | None = None
    codigo_beneficiario: str | None = None
    referencia: date | None = None
    valor_protocolo: Decimal | None = None
    valor_glosa_protocolo: Decimal | None = None
    cd_gru_pro: int | None = None
    ds_gru_pro: str | None = None
    cd_gru_fat: int | None = None
    ds_gru_fat: str | None = None
    descricao: str | None = None
    nr_guia: str
    dt_atendimento: datetime
    dt_alta: datetime | None = None
    dt_lancamento: datetime | None = None
    qt_lancamento: Decimal
    qtd_glosada: Decimal | None = None
    vl_total_conta: Decimal
    valor_processado: Decimal
    valor_glosa: Decimal
    valor_liberado: Decimal
    valor_total_tratado: Decimal
    valor_pendente: Decimal
    motivo_glosa_codigo: str | None = None
    motivo_glosa_descricao: str
    criterios_correspondencia: list[str] = Field(default_factory=list)
    data_glosa: date | None = None
    dt_pagamento: date | None = None
    valor_limite_tratativa: Decimal | None = None
    tratativa_disponivel: bool = True
    registro_glosa: RegistroGlosaPublic | None = None
    registro_recusa: RegistroGlosaPublic | None = None
    registro_acato: RegistroGlosaPublic | None = None


class PacienteFollowUpGlosaPublic(BaseModel):
    codigo_paciente: int
    nm_paciente: str
    valor_itens: Decimal
    valor_glosado: Decimal
    valor_total_tratado: Decimal
    itens: list[ItemFollowUpGlosaPublic]


class ProcessoFollowUpGlosaPublic(BaseModel):
    numero_processo: str
    data_abertura: date | None = None
    status_processo: str | None = None
    motivo_finalizacao: str | None = None


class RecebimentoFollowUpGlosaPublic(BaseModel):
    banco: str | None = None
    conta: str | None = None
    codigo_agencia: str | None = None
    empenho: str | None = None


class FiscalFollowUpGlosaPublic(BaseModel):
    numero_nfse: str
    valor_servicos: Decimal
    impostos: Decimal
    valor_liquido_nfse: Decimal
    data_emissao: date | None = None


class CardFollowUpGlosaPublic(BaseModel):
    conciliacao_remessa_id: int | None = None
    cd_remessa: int
    numero_protocolo: str | None = None
    convenio: str
    data_competencia: date | None = None
    data_entrega: date | None = None
    numero_nfse: str
    valor_remessa: Decimal
    valor_itens: Decimal
    valor_glosado: Decimal
    valor_glosa_pendente: Decimal
    valor_total_tratado: Decimal
    # Recurso/acato da remessa na base dos totais do resumo. Sem valor
    # quando não dá para separar a remessa (conciliação legada).
    valor_total_recursado: Decimal | None = None
    valor_total_acatado: Decimal | None = None
    possui_recurso: bool = False
    possui_pendencia_associacao_manual: bool = False
    processo: ProcessoFollowUpGlosaPublic
    recebimentos: list[RecebimentoFollowUpGlosaPublic] = Field(
        default_factory=list
    )
    fiscal: FiscalFollowUpGlosaPublic
    pacientes: list[PacienteFollowUpGlosaPublic]


class FollowUpGlosasList(BaseModel):
    cards: list[CardFollowUpGlosaPublic]
    total: int
    quantidade_glosas: int
    valor_total_glosado: Decimal
    valor_total_pendente: Decimal
    valor_total_tratado: Decimal
    valor_total_recursado: Decimal
    valor_total_acatado: Decimal
    limit: int
    offset: int


class ProcessoRecursosPublic(BaseModel):
    processo_original: str
    processo_recurso: str | None = None
    cards: list[CardFollowUpGlosaPublic]
    detalhes_carregados: bool


class ProcessosRecursosList(BaseModel):
    processos: list[ProcessoRecursosPublic]
    total: int
    quantidade_com_processo_recurso: int
    quantidade_sem_processo_recurso: int
    limit: int
    offset: int


class ProcessoRecursoGlosaInput(BaseModel):
    processo_original: str = Field(min_length=1, max_length=100)
    processo_recurso: str = Field(min_length=1, max_length=100)


class ProcessoRecursoGlosaPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    processo_original: str
    processo_recurso: str
    data_atualizacao: datetime


class AssociacaoRemessaIpmManualCreate(BaseModel):
    numero_processo: str = Field(min_length=1, max_length=100)
    competencia_producao: str = Field(
        pattern=r'^(0[1-9]|1[0-2])/\d{4}$'
    )
    nr: str = Field(min_length=1, max_length=100)
    cd_remessa: int = Field(ge=1)


class AssociacaoRemessaIpmManualUpdate(BaseModel):
    cd_remessa: int = Field(ge=1)


class AssociacaoItemIpmManualCreate(BaseModel):
    glosa_id_registro: str = Field(min_length=1, max_length=255)
    cd_remessa: int = Field(ge=1)
    conta: int = Field(ge=1)
    cd_lancamento: int = Field(ge=1)


class AssociacaoItemMaidaCreate(BaseModel):
    glosa_id_registro: str = Field(min_length=1, max_length=255)
    cd_atendimento: int = Field(ge=1)
    cd_remessa: int = Field(ge=1)
    conta: int = Field(ge=1)
    cd_lancamento: int = Field(ge=1)


class AssociacaoItemIpmManualUpdate(BaseModel):
    cd_remessa: int = Field(ge=1)
    conta: int = Field(ge=1)
    cd_lancamento: int = Field(ge=1)
