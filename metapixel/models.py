from django.db import models

from contas.models import ModeloDaOrganizacao


class EventoMetaCapi(ModeloDaOrganizacao):
    """
    Log de cada evento enviado (ou tentado) à API de Conversões do Meta —
    um evento "Schedule" por lead que agenda consulta, um "Purchase" por
    lead cuja paciente fecha um programa (ver metapixel.services). Uma
    linha por (lead, tipo de evento): o `UniqueConstraint` abaixo é o que
    garante "no máximo um Schedule e um Purchase por lead" mesmo que o
    gatilho dispare de novo depois (ex.: lead sai e volta de "Agendado").
    """

    class EventName(models.TextChoices):
        SCHEDULE = "Schedule", "Agendamento (Schedule)"
        PURCHASE = "Purchase", "Venda (Purchase)"

    class Status(models.TextChoices):
        ENVIADO = "ENVIADO", "Enviado com sucesso"
        ERRO = "ERRO", "Erro ao enviar"

    # FK normal (pode virar null se a lead for excluída depois) + o número
    # cru guardado à parte, porque o `event_id` mandado ao Meta já usa esse
    # número — precisa continuar existindo mesmo que a lead suma.
    lead = models.ForeignKey(
        "leads.Lead", on_delete=models.SET_NULL, null=True, blank=True, related_name="eventos_meta_capi",
    )
    lead_id_numero = models.PositiveIntegerField("ID do lead")
    lead_nome = models.CharField(max_length=150, blank=True)
    origem_nome = models.CharField("origem", max_length=80, blank=True)

    event_name = models.CharField(max_length=20, choices=EventName.choices)
    event_id = models.CharField(max_length=80)
    valor = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    dados_match_enviados = models.JSONField(
        default=list, blank=True,
        help_text="Quais chaves de user_data foram mandadas nessa tentativa (ex.: [\"ph\", \"em\", \"fbc\"]).",
    )
    status = models.CharField(max_length=20, choices=Status.choices)
    tentativas = models.PositiveSmallIntegerField(default=0)
    resposta_meta = models.JSONField(
        default=dict, blank=True, help_text="Corpo da resposta do Meta (ou do erro), nunca o token.",
    )

    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "evento enviado ao Meta"
        verbose_name_plural = "eventos enviados ao Meta"
        ordering = ["-atualizado_em"]
        constraints = [
            models.UniqueConstraint(
                fields=["lead_id_numero", "event_name"], name="um_evento_meta_por_lead_e_tipo",
            ),
        ]

    def __str__(self):
        return f"{self.get_event_name_display()} — lead {self.lead_id_numero} ({self.get_status_display()})"
