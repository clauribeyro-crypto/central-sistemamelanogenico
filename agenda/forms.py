from django import forms

from financeiro.models import Pagamento
from leads.models import Origem
from pacientes.models import Paciente
from profissionais.models import Profissional

from .models import Consulta, HorarioBloqueado, TipoConsulta


class ConsultaRapidaForm(forms.Form):
    """
    Formulário do modal de criação rápida, clicando num horário vazio da
    agenda. Aceita uma paciente já cadastrada (campo `paciente`) OU os dados
    básicos para cadastrar uma paciente nova na hora (`nova_paciente_nome` +
    `nova_paciente_telefone`) — exatamente um dos dois precisa vir preenchido.

    Pra paciente nova, pede também a origem do lead: agendar direto aqui
    (sem passar pelo CRM primeiro) não pode significar perder de vista de
    onde esse lead veio nem deixar de contar a comissão de quem agendou —
    então a origem é obrigatória nesse caso, e um Lead é criado por trás
    das cenas (ver agenda.views.criar_consulta_rapida).
    """

    paciente = forms.ModelChoiceField(queryset=Paciente.objects.none(), required=False)
    nova_paciente_nome = forms.CharField(max_length=150, required=False)
    nova_paciente_telefone = forms.CharField(max_length=20, required=False)
    origem = forms.ModelChoiceField(
        queryset=Origem.objects.none(), required=False,
        label="Origem do lead",
        help_text="De onde essa pessoa veio — obrigatório pra paciente nova, pra não perder a origem do lead nem a comissão de quem agendou.",
    )

    profissional = forms.ModelChoiceField(queryset=Profissional.objects.none())
    tipo_consulta = forms.ModelChoiceField(queryset=TipoConsulta.objects.none())
    data = forms.DateField()
    hora = forms.TimeField()
    duracao_minutos = forms.IntegerField(min_value=5, initial=30)
    valor = forms.DecimalField(
        max_digits=10, decimal_places=2, min_value=0, required=False,
        help_text="Preenchido automaticamente pelo tipo de consulta — pode ser personalizado.",
    )
    # Sinal pago na hora de reservar o horário (ex.: R$100 de uma consulta de
    # R$200) — sem isso, quem agenda só tinha como registrar esse valor
    # colocando ele como "valor" da consulta inteira, e corrigir pro valor
    # cheio depois (ver agenda.signals.sincronizar_receita_prevista). Deixar
    # pra registrar aqui, na hora do agendamento, evita esse vai-e-vem.
    valor_recebido_agora = forms.DecimalField(
        label="Já recebeu algum valor agora? (sinal)", max_digits=10, decimal_places=2,
        required=False, min_value=0,
        help_text="Deixe em branco se ainda não recebeu nada — dá pra registrar depois, na própria tela da consulta.",
    )
    forma_recebimento = forms.ChoiceField(
        label="Forma do valor já recebido",
        choices=[("", "---------")] + list(Pagamento.FormaPagamento.choices), required=False,
    )
    parcelas_cartao = forms.TypedChoiceField(
        label="Parcelas (se cartão de crédito)", choices=[(n, f"{n}x" if n > 1 else "À vista/1x") for n in range(1, 13)],
        coerce=int, initial=1, required=False,
    )
    observacoes = forms.CharField(required=False, widget=forms.Textarea)

    def __init__(self, *args, organizacao=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["paciente"].queryset = Paciente.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("nome")
        self.fields["origem"].queryset = Origem.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("nome")
        self.fields["profissional"].queryset = Profissional.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("nome")
        self.fields["tipo_consulta"].queryset = TipoConsulta.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("ordem", "nome")

    def clean(self):
        cleaned = super().clean()
        paciente = cleaned.get("paciente")
        nome_nova = (cleaned.get("nova_paciente_nome") or "").strip()
        if not paciente and not nome_nova:
            raise forms.ValidationError(
                "Selecione uma paciente existente ou informe o nome da nova paciente."
            )
        if nome_nova and not paciente and not cleaned.get("origem"):
            self.add_error("origem", "Obrigatório pra paciente nova.")
        if cleaned.get("valor_recebido_agora") and not cleaned.get("forma_recebimento"):
            self.add_error("forma_recebimento", "Informe a forma do valor já recebido.")
        return cleaned


class ConsultaEditarForm(forms.ModelForm):
    """
    Corrige dados da consulta já agendada — ex.: profissional errado (Fábio
    x Cláudia) ou data errada. paciente e status ficam de fora: trocar de
    paciente é uma operação bem maior, e status já tem os botões próprios
    (marcar realizada/cancelar) na tela da consulta.
    """

    data_hora = forms.DateTimeField(
        label="Data e hora", widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")
    )

    class Meta:
        model = Consulta
        fields = ["profissional", "tipo_consulta", "data_hora", "duracao_minutos", "valor", "motivo", "observacoes"]
        widgets = {
            "motivo": forms.TextInput(),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, organizacao=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["data_hora"].input_formats = ["%Y-%m-%dT%H:%M"]
        organizacao = organizacao or (self.instance.organizacao if self.instance and self.instance.pk else None)
        self.fields["profissional"].queryset = Profissional.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("nome")
        self.fields["tipo_consulta"].queryset = TipoConsulta.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("ordem", "nome")


class BloqueioRapidoForm(forms.Form):
    """
    Formulário do modal de bloqueio rápido de horário, aberto ao clicar num
    horário vazio da agenda e escolher "Bloquear horário" em vez de agendar
    uma consulta — sem precisar informar nenhuma paciente.
    """

    profissional = forms.ModelChoiceField(queryset=Profissional.objects.none())
    motivo = forms.ChoiceField(choices=HorarioBloqueado.Motivo.choices)
    data = forms.DateField()
    hora = forms.TimeField()
    duracao_minutos = forms.IntegerField(min_value=5, initial=30)
    observacoes = forms.CharField(required=False, widget=forms.Textarea)

    def __init__(self, *args, organizacao=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["profissional"].queryset = Profissional.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("nome")
