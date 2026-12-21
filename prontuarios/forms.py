import io

from django import forms
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from PIL import Image

from agenda.models import Consulta
from profissionais.models import Profissional

from .models import (
    SATISFACOES, SECOES_ANAMNESE, SECOES_ANAMNESE_EVOLUCAO, SECOES_CHECKIN, Anamnese, AnamneseEvolucao,
    Atendimento, Documento, GravacaoConsulta, RegistroEvolucao,
)


class DecimalVirgulaField(forms.DecimalField):
    """
    Aceita "68,5" além de "68.5" — vírgula é o separador decimal usado no
    Brasil, mas um <input type="number"> só aceita ponto, então quem digita
    vírgula no celular vê o campo rejeitar o valor (ou o navegador barrar o
    envio) sem nenhum aviso claro do que está errado.
    """

    def to_python(self, value):
        if isinstance(value, str):
            value = value.replace(",", ".")
        return super().to_python(value)

CAMPOS_TEXTO_LONGO = (
    "queixa_principal", "historico_atual", "exame_fisico",
    "diagnostico", "conduta", "prescricao", "observacoes",
)

# Ordem completa dos campos da anamnese, achatando as 15 seções — usada pelo
# form e, junto com SECOES_ANAMNESE, pelos templates (público e interno).
CAMPOS_ANAMNESE = [
    campo
    for secao in SECOES_ANAMNESE
    for campo in secao["campos"] + ([secao["satisfacao"]] if secao["satisfacao"] else [])
]


# Mesma lógica de CAMPOS_ANAMNESE, achatando campos + os dois campos abertos
# (quando existirem) + satisfação de cada seção da anamnese de evolução.
CAMPOS_ANAMNESE_EVOLUCAO = [
    campo
    for secao in SECOES_ANAMNESE_EVOLUCAO
    for campo in (
        secao["campos"]
        + [c for c in secao["aberto"] if c]
        + ([secao["satisfacao"]] if secao["satisfacao"] else [])
    )
]
_CAMPOS_TEXTAREA_EVOLUCAO = (
    "intestino_o_que_melhorou", "intestino_o_que_falta_melhorar",
    "pele_o_que_melhorou", "pele_o_que_falta_melhorar",
    "figado_o_que_melhorou", "figado_o_que_falta_melhorar",
    "tireoide_o_que_melhorou", "tireoide_o_que_falta_melhorar",
    "sono_o_que_melhorou", "sono_o_que_falta_melhorar",
    "saude_mental_o_que_melhorou", "saude_mental_o_que_falta_melhorar",
    "hormonal_o_que_melhorou", "hormonal_o_que_falta_melhorar",
    "alimentacao_atual", "como_esta_se_sentindo",
)
_CAMPOS_SATISFACAO_EVOLUCAO = (
    "satisfacao_intestino_evolucao", "satisfacao_pele_evolucao", "satisfacao_figado_evolucao",
    "satisfacao_tireoide_evolucao", "satisfacao_sono_evolucao", "satisfacao_emocional_evolucao",
    "satisfacao_hormonal_evolucao", "satisfacao_geral_evolucao",
)

_CAMPOS_TEXTAREA = (
    "tratamentos_anteriores", "rotina_matinal", "cirurgias_previas",
    "tratamento_medico_atual", "outras_doencas", "outros_sintomas_doencas",
    "orgaos_mais_atencao", "sinais_alarme_intestino",
)
_CAMPOS_SATISFACAO = [campo for campo, _ in SATISFACOES]

# Ordem completa dos campos do check-in, achatando as 4 seções (campos
# específicos + melhora + observação) — mesma lógica de CAMPOS_ANAMNESE,
# usada pelo form e pelos templates (público e manual).
CAMPOS_CHECKIN = [
    campo
    for secao in SECOES_CHECKIN
    for campo in secao["campos"] + [secao["melhora"], secao["observacao"]]
]
_CAMPOS_ESCALA_CHECKIN = (
    "distensao_abdominal", "plenitude_pos_comer", "dor_desconforto",
    "energia_acordar", "energia_apos_almoco", "energia_fim_dia", "qualidade_sono",
    "estado_pele", "equilibrio_emocional", "equilibrio_hormonal", "disposicao_geral",
    "melhora_intestino", "melhora_digestao", "melhora_energia", "melhora_sono",
    "melhora_pele", "melhora_emocional", "melhora_hormonal", "melhora_disposicao",
)
_CAMPOS_OBSERVACAO_CHECKIN = (
    "observacao_intestino", "observacao_digestao", "observacao_energia", "observacao_sono",
    "observacao_pele", "observacao_emocional", "observacao_hormonal", "observacao_disposicao",
)
# Lista de seleção em vez de campo numérico — em alguns celulares o teclado
# numérico do input type="number" trava ou não abre; escolher de uma lista
# de 0 a 10 funciona em qualquer aparelho, sem precisar digitar nada.
_ESCALA_CHOICES = [("", "—")] + [(i, str(i)) for i in range(11)]


class AtendimentoForm(forms.ModelForm):
    class Meta:
        model = Atendimento
        fields = [
            "profissional", "consulta", "data_hora",
            "queixa_principal", "historico_atual", "exame_fisico",
            "diagnostico", "conduta", "prescricao", "observacoes",
        ]
        labels = {
            "historico_atual": "História da doença atual",
            "conduta": "Conduta/procedimentos realizados",
        }
        widgets = {
            "data_hora": forms.DateTimeInput(
                attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            ),
            **{campo: forms.Textarea(attrs={"rows": 3}) for campo in CAMPOS_TEXTO_LONGO},
        }

    def __init__(self, *args, organizacao=None, paciente=None, **kwargs):
        super().__init__(*args, **kwargs)
        # datetime-local não usa nenhum dos formatos padrão do Django (que
        # são separados por espaço, não por "T") — sem isso o form recusa
        # qualquer valor vindo do próprio widget.
        self.fields["data_hora"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["profissional"].queryset = Profissional.objects.filter(
            organizacao=organizacao, ativo=True
        ).order_by("nome")
        self.fields["consulta"].queryset = Consulta.objects.filter(
            organizacao=organizacao, paciente=paciente
        ).order_by("-data_hora")
        self.fields["consulta"].required = False
        self.fields["consulta"].help_text = "Opcional — vincule à consulta agendada que originou este atendimento."


def _converter_para_jpeg_se_necessario(foto):
    """
    iPhone manda foto em HEIC por padrão quando a pessoa escolhe da galeria
    (em vez de tirar na hora pela câmera) — o Pillow já consegue abrir esse
    formato (ver ProntuariosConfig.ready), mas a maioria dos navegadores não
    exibe HEIC direto. Sem converter aqui, o envio passa a funcionar só pra
    travar de novo depois, na hora de ver a foto na ficha da paciente.
    Usada por qualquer campo de foto do app (anamnese inicial e de evolução).
    """
    if not isinstance(foto, UploadedFile):
        return foto  # nada novo enviado agora — mantém o que já estava
    try:
        imagem = Image.open(foto)
        formato = imagem.format
    except Exception:
        return foto  # não é uma imagem válida — o ImageField cuida do erro
    if formato in ("JPEG", "PNG", "WEBP"):
        foto.seek(0)
        return foto
    imagem = imagem.convert("RGB")
    buffer = io.BytesIO()
    imagem.save(buffer, format="JPEG", quality=90)
    nome = (foto.name or "foto").rsplit(".", 1)[0] + ".jpg"
    return ContentFile(buffer.getvalue(), name=nome)


class AnamneseForm(forms.ModelForm):
    peso = DecimalVirgulaField(
        label="peso (kg)", max_digits=5, decimal_places=1, required=False,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "Ex.: 68,5"}),
    )
    altura = DecimalVirgulaField(
        label="altura (cm)", max_digits=5, decimal_places=1, required=False,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "Ex.: 165"}),
    )

    class Meta:
        model = Anamnese
        fields = CAMPOS_ANAMNESE
        widgets = {
            "tipo_fezes_bristol": forms.RadioSelect,
            **{campo: forms.Textarea(attrs={"rows": 3}) for campo in _CAMPOS_TEXTAREA},
            **{
                campo: forms.NumberInput(attrs={"min": 0, "max": 10})
                for campo in _CAMPOS_SATISFACAO
            },
            "data_nascimento": forms.DateInput(attrs={"type": "date"}),
        }

    def clean_foto_rosto(self):
        return _converter_para_jpeg_se_necessario(self.cleaned_data.get("foto_rosto"))


# Campos que viram obrigatórios só no preenchimento público (ver
# AnamnesePublicaForm) — a edição interna (profissional na Ficha da Paciente)
# continua livre pra salvar incompleto, igual sempre foi.
_CAMPOS_OBRIGATORIOS_PUBLICO = ("telefone", "endereco", "cep", "foto_rosto")


class AnamnesePublicaForm(AnamneseForm):
    """
    Mesmo formulário da anamnese, usado só no link público que a paciente
    preenche sem login. Telefone, endereço completo, CEP e a foto do rosto
    passam a ser obrigatórios aqui — sem eles a clínica não consegue enviar
    os produtos da paciente nem confirmar quem preencheu.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for campo in _CAMPOS_OBRIGATORIOS_PUBLICO:
            self.fields[campo].required = True
        # No celular, "capture" abre a câmera direto (traseira, por ser a
        # câmera principal) em vez da galeria de fotos — ajuda a padronizar
        # como a foto é tirada, sem travar o navegador numa câmera específica.
        self.fields["foto_rosto"].widget.attrs["capture"] = "environment"
        self.fields["foto_rosto"].widget.attrs["accept"] = "image/*"


class AnamneseEvolucaoForm(forms.ModelForm):
    """
    Segunda anamnese — preenchida pela paciente depois da modulação, tanto
    pelo link público quanto por um profissional na Ficha da Paciente. Sem
    campo obrigatório (igual a AnamneseForm): a paciente pode deixar em
    branco o que não quiser responder.
    """

    class Meta:
        model = AnamneseEvolucao
        fields = CAMPOS_ANAMNESE_EVOLUCAO
        widgets = {
            "tipo_fezes_bristol": forms.RadioSelect,
            **{campo: forms.Textarea(attrs={"rows": 3}) for campo in _CAMPOS_TEXTAREA_EVOLUCAO},
            **{
                campo: forms.NumberInput(attrs={"min": 0, "max": 10})
                for campo in _CAMPOS_SATISFACAO_EVOLUCAO
            },
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Sem "capture": de propósito, ao contrário da foto da anamnese
        # inicial — aqui a paciente pode enviar uma foto que já tenha, não
        # precisa tirar na hora.
        self.fields["foto_depois"].widget.attrs["accept"] = "image/*"

    def clean_foto_depois(self):
        return _converter_para_jpeg_se_necessario(self.cleaned_data.get("foto_depois"))


class RegistroEvolucaoForm(forms.ModelForm):
    class Meta:
        model = RegistroEvolucao
        fields = CAMPOS_CHECKIN
        widgets = {
            **{
                campo: forms.Select(choices=_ESCALA_CHOICES)
                for campo in _CAMPOS_ESCALA_CHECKIN
            },
            **{
                campo: forms.Textarea(attrs={"rows": 2})
                for campo in _CAMPOS_OBSERVACAO_CHECKIN
            },
            "vezes_acordou_noite": forms.NumberInput(attrs={"min": 0}),
        }


class DocumentoForm(forms.ModelForm):
    class Meta:
        model = Documento
        fields = ["nome", "tipo", "arquivo", "observacoes"]
        widgets = {"observacoes": forms.Textarea(attrs={"rows": 2})}


class GravacaoConsultaForm(forms.ModelForm):
    class Meta:
        model = GravacaoConsulta
        fields = ["data", "consulta", "link_drive", "arquivo_audio"]
        widgets = {"data": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, paciente=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["consulta"].required = False
        self.fields["consulta"].queryset = (
            Consulta.objects.filter(paciente=paciente).order_by("-data_hora")
            if paciente else Consulta.objects.none()
        )
