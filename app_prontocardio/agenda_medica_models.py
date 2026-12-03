"""Tabelas da Agenda Médica (PostgreSQL da API).

Guardam ofertas de grade, pedidos dos médicos e decisões. Nada aqui é gravado
no SoulMV: o MV só recebe a agenda quando um pedido de interesse é aprovado e a
gravação está habilitada (AGENDA_MEDICA_MV_GRAVACAO_HABILITADA).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Date, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app_prontocardio.models import table_registry
from app_prontocardio.settings import Settings

settings = Settings()


@table_registry.mapped_as_dataclass
class AgendaMedicaVinculo:
    """Liga um usuário da API ao prestador do SoulMV que ele representa."""

    __tablename__ = 'agenda_medica_vinculos'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    usuario_id: Mapped[int] = mapped_column(Integer, unique=True)
    cd_prestador: Mapped[int] = mapped_column(Integer, index=True)
    criado_por: Mapped[str] = mapped_column(String(200))
    # 'senior' faz a triagem de pacientes; 'pleno' é o padrão.
    nivel: Mapped[str] = mapped_column(
        String(10), default='pleno', server_default='pleno'
    )
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaOferta:
    """Grade oferecida aos médicos, baseada numa escala-modelo do SoulMV."""

    __tablename__ = 'agenda_medica_ofertas'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    cd_escala_modelo: Mapped[int] = mapped_column(Integer, index=True)
    data_agenda: Mapped[date] = mapped_column(Date, index=True)
    especialidade: Mapped[str] = mapped_column(String(120))
    hr_inicio: Mapped[str] = mapped_column(String(5))
    hr_fim: Mapped[str] = mapped_column(String(5))
    cd_unidade_atendimento: Mapped[int] = mapped_column(Integer)
    criado_por_id: Mapped[int] = mapped_column(Integer)
    criado_por_nome: Mapped[str] = mapped_column(String(200))
    ds_unidade_atendimento: Mapped[str | None] = mapped_column(
        String(120), default=None
    )
    observacao: Mapped[str | None] = mapped_column(Text, default=None)
    prazo_interesse: Mapped[datetime | None] = mapped_column(
        DateTime, default=None, index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), default='ABERTA', index=True
    )
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaSolicitacao:
    """Pedido de um médico: interesse numa oferta ou cancelamento de agenda."""

    __tablename__ = 'agenda_medica_solicitacoes'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    tipo: Mapped[str] = mapped_column(String(20), index=True)
    cd_prestador: Mapped[int] = mapped_column(Integer, index=True)
    criado_por_id: Mapped[int] = mapped_column(Integer)
    criado_por_nome: Mapped[str] = mapped_column(String(200))
    oferta_id: Mapped[int | None] = mapped_column(
        Integer, default=None, index=True
    )
    cd_agenda_central: Mapped[int | None] = mapped_column(
        Integer, default=None
    )
    motivo: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[str] = mapped_column(
        String(20), default='PENDENTE', index=True
    )
    decisao_por_id: Mapped[int | None] = mapped_column(Integer, default=None)
    decisao_por_nome: Mapped[str | None] = mapped_column(
        String(200), default=None
    )
    decisao_em: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    resultado_mv: Mapped[dict | None] = mapped_column(JSON, default=None)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaEvento:
    """Trilha de auditoria: quem fez, o quê, quando e por quê."""

    __tablename__ = 'agenda_medica_eventos'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    acao: Mapped[str] = mapped_column(String(60), index=True)
    usuario_id: Mapped[int] = mapped_column(Integer)
    usuario_nome: Mapped[str] = mapped_column(String(200))
    oferta_id: Mapped[int | None] = mapped_column(Integer, default=None)
    solicitacao_id: Mapped[int | None] = mapped_column(
        Integer, default=None, index=True
    )
    detalhe: Mapped[str | None] = mapped_column(Text, default=None)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaTriagem:
    """Decisão de um médico sênior sobre um paciente agendado.

    'senior': o sênior fica com o paciente; 'demais': segue para os demais
    prestadores. Uma decisão por agendamento (IT_AGENDA_CENTRAL). Não altera
    o SoulMV: a consulta continua na agenda original.
    """

    __tablename__ = 'agenda_medica_triagem'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    cd_it_agenda_central: Mapped[int] = mapped_column(Integer, unique=True)
    cd_paciente: Mapped[int] = mapped_column(Integer, index=True)
    decisao: Mapped[str] = mapped_column(String(10))
    cd_prestador_senior: Mapped[int] = mapped_column(Integer, index=True)
    usuario_id: Mapped[int] = mapped_column(Integer)
    usuario_nome: Mapped[str] = mapped_column(String(200))
    decidido_em: Mapped[datetime] = mapped_column(
        DateTime,
        init=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaContraproposta:
    """Novo horário sugerido pela gestão e respondido pelo médico."""

    __tablename__ = 'agenda_medica_contrapropostas'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    solicitacao_id: Mapped[int] = mapped_column(Integer, index=True)
    data_agenda: Mapped[date] = mapped_column(Date, index=True)
    hr_inicio: Mapped[str] = mapped_column(String(5))
    hr_fim: Mapped[str] = mapped_column(String(5))
    motivo: Mapped[str] = mapped_column(Text)
    criado_por_id: Mapped[int] = mapped_column(Integer)
    criado_por_nome: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(
        String(30), default='AGUARDANDO_MEDICO', index=True
    )
    respondido_por_id: Mapped[int | None] = mapped_column(
        Integer, default=None
    )
    respondido_por_nome: Mapped[str | None] = mapped_column(
        String(200), default=None
    )
    resposta_motivo: Mapped[str | None] = mapped_column(Text, default=None)
    respondido_em: Mapped[datetime | None] = mapped_column(
        DateTime, default=None
    )
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaTratativaPaciente:
    """Fila operacional de confirmação, cancelamento e remanejamento.

    Não guarda nome, telefone ou prontuário. O identificador do horário é a
    referência mínima necessária para reconciliar o processo com o SoulMV.
    """

    __tablename__ = 'agenda_medica_tratativas_paciente'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    cd_it_agenda_central: Mapped[int] = mapped_column(Integer, index=True)
    tipo: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(String(30), index=True)
    criado_por_id: Mapped[int] = mapped_column(Integer)
    criado_por_nome: Mapped[str] = mapped_column(String(200))
    cd_agenda_central: Mapped[int | None] = mapped_column(
        Integer, default=None, index=True
    )
    solicitacao_id: Mapped[int | None] = mapped_column(
        Integer, default=None, index=True
    )
    cd_it_agenda_destino: Mapped[int | None] = mapped_column(
        Integer, default=None
    )
    valor_anterior: Mapped[str | None] = mapped_column(
        String(40), default=None
    )
    valor_novo: Mapped[str | None] = mapped_column(String(40), default=None)
    motivo: Mapped[str | None] = mapped_column(Text, default=None)
    assumido_por_id: Mapped[int | None] = mapped_column(
        Integer, default=None
    )
    assumido_por_nome: Mapped[str | None] = mapped_column(
        String(200), default=None
    )
    assumido_em: Mapped[datetime | None] = mapped_column(
        DateTime, default=None
    )
    concluido_por_id: Mapped[int | None] = mapped_column(
        Integer, default=None
    )
    concluido_por_nome: Mapped[str | None] = mapped_column(
        String(200), default=None
    )
    concluido_em: Mapped[datetime | None] = mapped_column(
        DateTime, default=None
    )
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )
    atualizado_em: Mapped[datetime] = mapped_column(
        DateTime,
        init=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaTratativaHistorico:
    """Linha do tempo imutável das decisões sobre uma tratativa."""

    __tablename__ = 'agenda_medica_tratativas_historico'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    tratativa_id: Mapped[int] = mapped_column(Integer, index=True)
    evento: Mapped[str] = mapped_column(String(40), index=True)
    usuario_id: Mapped[int] = mapped_column(Integer)
    usuario_nome: Mapped[str] = mapped_column(String(200))
    status_anterior: Mapped[str | None] = mapped_column(String(30), default=None)
    status_novo: Mapped[str | None] = mapped_column(String(30), default=None)
    responsavel_anterior_id: Mapped[int | None] = mapped_column(Integer, default=None)
    responsavel_anterior_nome: Mapped[str | None] = mapped_column(String(200), default=None)
    responsavel_novo_id: Mapped[int | None] = mapped_column(Integer, default=None)
    responsavel_novo_nome: Mapped[str | None] = mapped_column(String(200), default=None)
    motivo: Mapped[str | None] = mapped_column(Text, default=None)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )


@table_registry.mapped_as_dataclass
class AgendaMedicaRastreioPrescricao:
    """Exame prescrito no ambulatório encaminhado à Central de Marcações."""

    __tablename__ = 'agenda_medica_rastreio_prescricoes'
    __table_args__ = {'schema': settings.POSTGRES_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    cd_itpre_med: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    cd_pre_med: Mapped[int] = mapped_column(Integer, index=True)
    cd_atendimento: Mapped[int] = mapped_column(Integer, index=True)
    cd_paciente: Mapped[int] = mapped_column(Integer, index=True)
    cd_tip_presc: Mapped[int] = mapped_column(Integer)
    cd_item_agendamento: Mapped[int | None] = mapped_column(Integer, index=True)
    data_atendimento: Mapped[datetime] = mapped_column(DateTime)
    data_prescricao: Mapped[datetime] = mapped_column(DateTime)
    elegivel_em: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(30), index=True)
    data_encerramento_prescricao: Mapped[datetime | None] = mapped_column(
        DateTime, default=None
    )
    tipo_excecao: Mapped[str | None] = mapped_column(
        String(50), index=True, default=None
    )
    codigo_tuss: Mapped[str | None] = mapped_column(String(30), default=None)
    cd_prestador: Mapped[int | None] = mapped_column(Integer, default=None)
    cd_convenio: Mapped[int | None] = mapped_column(Integer, default=None)
    cd_con_pla: Mapped[int | None] = mapped_column(Integer, default=None)
    cd_it_agenda_central: Mapped[int | None] = mapped_column(Integer, default=None)
    protocolo_mv: Mapped[int | None] = mapped_column(Integer, default=None)
    grupo_automatico: Mapped[str | None] = mapped_column(String(80), default=None)
    tentativas_automaticas: Mapped[int] = mapped_column(Integer, default=0)
    ultima_tentativa_em: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    erro_ultima_tentativa: Mapped[str | None] = mapped_column(Text, default=None)
    notificacao_status: Mapped[str | None] = mapped_column(String(30), default=None)
    notificacao_mensagem: Mapped[str | None] = mapped_column(Text, default=None)
    conciliacao_status: Mapped[str | None] = mapped_column(
        String(40), index=True, default=None
    )
    conciliacao_detalhe: Mapped[str | None] = mapped_column(Text, default=None)
    conciliado_em: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    horario_agendado_original: Mapped[datetime | None] = mapped_column(
        DateTime, default=None
    )
    cd_agenda_central_original: Mapped[int | None] = mapped_column(
        Integer, default=None
    )
    motivo_descarte: Mapped[str | None] = mapped_column(Text, default=None)
    atualizado_por_id: Mapped[int | None] = mapped_column(Integer, default=None)
    atualizado_por_nome: Mapped[str | None] = mapped_column(
        String(200), default=None
    )
    criado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now()
    )
    atualizado_em: Mapped[datetime] = mapped_column(
        DateTime, init=False, server_default=func.now(), onupdate=func.now()
    )
