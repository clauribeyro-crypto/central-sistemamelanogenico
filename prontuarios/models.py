import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from agenda.models import Consulta
from contas.models import ModeloDaOrganizacao
from pacientes.models import Paciente
from profissionais.models import Profissional


def _storage_documento():
    """
    Exames/documentos podem ser PDF, não só imagem — usa o backend "raw" do
    Cloudinary quando configurado (variáveis CLOUDINARY_*), senão cai pro
    disco local (dev sem Cloudinary configurado).
    """
    if settings.CLOUDINARY_STORAGE.get("CLOUD_NAME"):
        from cloudinary_storage.storage import RawMediaCloudinaryStorage

        return RawMediaCloudinaryStorage()
    from django.core.files.storage import default_storage

    return default_storage


class Atendimento(ModeloDaOrganizacao):
    """Registro de prontuário de um atendimento realizado a um paciente."""

    paciente = models.ForeignKey(
        Paciente, on_delete=models.PROTECT, related_name="atendimentos"
    )
    profissional = models.ForeignKey(
        Profissional, on_delete=models.PROTECT, related_name="atendimentos"
    )
    consulta = models.OneToOneField(
        Consulta,
        on_delete=models.SET_NULL,
        related_name="atendimento",
        blank=True,
        null=True,
        help_text="Consulta agendada que originou este atendimento (opcional).",
    )
    data_hora = models.DateTimeField("data e hora do atendimento")

    queixa_principal = models.TextField(blank=True)
    historico_atual = models.TextField("história da doença atual", blank=True)
    exame_fisico = models.TextField(blank=True)
    diagnostico = models.TextField(blank=True)
    conduta = models.TextField(
        "conduta/procedimentos realizados", blank=True
    )
    prescricao = models.TextField(blank=True)
    observacoes = models.TextField(blank=True)

    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "atendimento"
        verbose_name_plural = "atendimentos (prontuário)"
        ordering = ["-data_hora"]
        indexes = [
            models.Index(fields=["paciente", "data_hora"]),
        ]

    def __str__(self):
        return f"Atendimento de {self.paciente} em {self.data_hora:%d/%m/%Y %H:%M}"


def _campo(label, max_length=150):
    return models.CharField(label, max_length=max_length, blank=True)


def _campo_texto(label):
    return models.TextField(label, blank=True)


def _campo_satisfacao(tema):
    return models.PositiveSmallIntegerField(
        f"de 0 a 10, o quanto você está satisfeita com {tema}?",
        null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(10)],
    )


# Escala de Bristol (os 7 tipos de fezes) — texto baseado no material que a
# clínica já usa com as pacientes presencialmente (ver aula "Tipos de
# fezes"). Tipo 1-2 = prisão de ventre; 3-4 = normais (4 é o ideal);
# 5-7 = trânsito rápido/diarreia. Usada tanto na Anamnese quanto na
# AnamneseEvolucao.
OPCOES_BRISTOL = [
    ("1", "Tipo 1 — Bolinhas duras e separadas, como \"cocô de cabritinho\""),
    ("2", "Tipo 2 — Forma de salsicha, mas cheia de grumos duros, como um cacho de uvas"),
    ("3", "Tipo 3 — Forma de salsicha, com rachaduras na superfície"),
    ("4", "Tipo 4 — Forma de salsicha ou cobra, lisa e macia (o ideal)"),
    ("5", "Tipo 5 — Pedaços moles, com bordas bem definidas, saem com facilidade"),
    ("6", "Tipo 6 — Pedaços pastosos, esfarrapados, com bordas irregulares"),
    ("7", "Tipo 7 — Líquida, sem pedaços sólidos"),
]


# Estrutura única (usada pelo form e pelos templates) que organiza os ~140
# campos da anamnese nas 15 seções da entrevista — cada seção some do form se
# não tiver nenhum campo preenchido ainda, e a leitura na Ficha da Paciente
# segue a mesma ordem. "satisfacao" é o nome do campo de nota 0-10 da seção,
# quando ela tiver uma (nem todas têm).
SECOES_ANAMNESE = [
    {
        "titulo": "Dados pessoais",
        "campos": ["idade", "data_nascimento", "telefone", "endereco", "cep", "profissao", "email", "peso", "altura"],
        "satisfacao": None,
    },
    {
        "titulo": "Histórico estético",
        "campos": ["tratamentos_anteriores", "tempo_desde_ultimo_tratamento", "tempo_melasma_estabilizado"],
        "satisfacao": "satisfacao_tratamentos_anteriores",
    },
    {
        "titulo": "Skincare e hábitos de pele",
        "campos": ["sabonete", "hidratante", "protetor_solar", "maquiagem", "rotina_matinal", "exposicao_solar"],
        "satisfacao": "satisfacao_pele",
    },
    {
        "titulo": "Intestino / Digestão",
        "campos": [
            "tipo_fezes_bristol",
            "frequencia_intestinal", "esforco_evacuatorio", "fezes_endurecidas_amolecidas",
            "eliminacao_incompleta", "diarreia", "alergia_alimentar", "distensao_abdominal",
            "gases", "arrotos", "azia_refluxo", "candidiase_repeticao",
            "infeccao_urinaria_repeticao", "apetite",
            "dor_abdominal", "intestino_alternado", "fezes_boiam_grudam", "residuos_muco_fezes",
            "uso_laxante_cha", "consumo_fibra", "remedio_prende_intestino",
            "cirurgia_vesicula_intestino", "alimento_piora_intestino", "micose_unha_pele",
            "tontura_jejum", "historico_antibioticos", "uso_omeprazol", "segura_xixi",
            "sinais_alarme_intestino",
        ],
        "satisfacao": "satisfacao_intestino",
    },
    {
        "titulo": "Fígado",
        "campos": [
            "acorda_enjoada", "saburra_amarelada", "desperta_madrugada", "mau_cheiro_suor_forte",
            "sede_excessiva", "gosto_metalico", "dor_de_cabeca", "fadiga",
            "multiplas_alergias", "zumbido_vertigem",
        ],
        "satisfacao": "satisfacao_figado",
    },
    {
        "titulo": "Tireoide / Energia",
        "campos": [
            "extremidades_frias", "pouco_suor_pos_treino", "marcas_dente_lingua", "unhas_fracas",
            "queda_de_cabelo", "calcanhar_rachado", "falta_de_energia", "inchaco_retencao", "pele_ressecada",
        ],
        "satisfacao": "satisfacao_energia",
    },
    {
        "titulo": "Língua",
        "campos": [
            "cor_lingua", "saburra_lingual", "cor_saburra", "textura_lingua", "feridas_lingua",
            "umidade_boca", "sensibilidade_lingua", "mau_halito_caseos", "raspagem_lingua",
        ],
        "satisfacao": None,
    },
    {
        "titulo": "Sono",
        "campos": [
            "qualidade_sono", "horas_dormidas", "horario_dormir", "horario_acordar", "insonia",
            "despertares_noturnos", "sono_agitado_superficial", "acorda_cansada",
        ],
        "satisfacao": "satisfacao_sono",
    },
    {
        "titulo": "Saúde mental",
        "campos": [
            "ansiedade", "estresse", "irritabilidade", "mau_humor_raiva", "depressao_tristeza",
            "foco_concentracao", "memoria", "descontrole_alimentar", "vicio_em_doce",
            "baixa_libido_saude_mental", "uso_medicamentos_controlados",
        ],
        "satisfacao": "satisfacao_emocional",
    },
    {
        "titulo": "Hormônios e metabolismo",
        "campos": [
            "tpm", "fluxo_menstrual", "baixa_libido_hormonal", "sobrepeso_obesidade",
            "gordura_localizada", "celulite", "dificuldade_ganhar_peso", "massa_muscular",
            "doencas_metabolicas", "anticoncepcional", "uso_espermicida_diafragma", "gestacoes",
            "menstruacao_atual", "gestante", "sop",
        ],
        "satisfacao": "satisfacao_hormonal",
    },
    {
        "titulo": "Pele (condições específicas)",
        "campos": [
            "acne", "melasma", "rosacea", "psoriase", "caspa", "urticaria", "dermatite",
            "queratose_pilar", "hidradenite", "acantose_nigricans", "acrocordons", "cabelo_branco_precoce",
        ],
        "satisfacao": None,
    },
    {
        "titulo": "Alimentação",
        "campos": [
            "horario_cafe_da_manha", "cafe_da_manha",
            "horario_almoco", "almoco",
            "horario_cafe_da_tarde", "faz_cafe_da_tarde", "cafe_da_tarde",
            "horario_jantar", "jantar",
            "faz_ceia", "horario_ceia", "ceia",
            "desejo_doces_carboidratos", "digestao_proteinas", "preferencia_carne", "ingestao_agua",
        ],
        "satisfacao": None,
    },
    {
        "titulo": "Atividade física e hábitos",
        "campos": [
            "tipo_exercicio", "frequencia_exercicio", "tabagismo", "alcool",
            "desodorante", "shampoo", "condicionador",
        ],
        "satisfacao": None,
    },
    {
        "titulo": "Histórico médico",
        "campos": [
            "tipo_parto", "idade_menarca", "cirurgias_previas", "retirada_orgaos", "diabetes",
            "hipo_hipertireoidismo", "tratamento_medico_atual", "alergias_bijuteria_perfume_produtos",
            "antecedentes_alergicos", "marcapasso", "alteracoes_cardiacas", "hipo_hipertensao_arterial",
            "disturbio_circulatorio", "disturbio_renal", "disturbio_hormonal", "disturbio_gastrointestinal",
            "epilepsia", "alteracoes_psicologicas_psiquiatricas", "antecedentes_oncologicos",
            "endometriose", "adenomiose", "outras_doencas",
        ],
        "satisfacao": None,
    },
    {
        "titulo": "Campo aberto",
        "campos": ["outros_sintomas_doencas", "orgaos_mais_atencao"],
        "satisfacao": None,
    },
    {
        "titulo": "Foto",
        "campos": ["foto_rosto"],
        "satisfacao": None,
    },
    {
        "titulo": "Documentos",
        "campos": ["numero_rg", "numero_cpf"],
        "satisfacao": None,
    },
]

# Rótulo curto de cada nota de satisfação, pro resumo visual no topo da aba.
SATISFACOES = [
    ("satisfacao_tratamentos_anteriores", "Tratamentos anteriores"),
    ("satisfacao_pele", "Pele"),
    ("satisfacao_intestino", "Intestino"),
    ("satisfacao_figado", "Disposição geral"),
    ("satisfacao_energia", "Energia"),
    ("satisfacao_sono", "Sono"),
    ("satisfacao_emocional", "Equilíbrio emocional"),
    ("satisfacao_hormonal", "Equilíbrio hormonal"),
]


class Anamnese(ModeloDaOrganizacao):
    """
    Levantamento completo de saúde da paciente, em 15 seções (ver
    `SECOES_ANAMNESE`) — preenchido pela própria paciente por um link público
    (`LinkAnamnese`) ou por um profissional na Ficha da Paciente. Um registro
    por paciente: preencher de novo atualiza o mesmo registro, não cria
    histórico (diferente da modulação, que é sempre um exame de saúde vivo,
    não uma linha do tempo de fases).
    """

    paciente = models.OneToOneField(
        Paciente, on_delete=models.PROTECT, related_name="anamnese"
    )

    # 1. Dados pessoais
    idade = models.PositiveIntegerField(null=True, blank=True)
    data_nascimento = models.DateField("data de nascimento", null=True, blank=True)
    telefone = _campo("telefone", max_length=20)
    endereco = _campo("endereço completo", max_length=255)
    cep = _campo("CEP", max_length=9)
    profissao = _campo("profissão")
    email = models.EmailField("e-mail", blank=True)
    peso = models.DecimalField("peso (kg)", max_digits=5, decimal_places=1, null=True, blank=True)
    altura = models.DecimalField("altura (cm)", max_digits=5, decimal_places=1, null=True, blank=True)

    # 2. Histórico estético
    tratamentos_anteriores = _campo_texto("tratamentos anteriores (quais)")
    tempo_desde_ultimo_tratamento = _campo("tempo desde o último tratamento")
    tempo_melasma_estabilizado = _campo("tempo que o melasma ficou estabilizado")
    satisfacao_tratamentos_anteriores = _campo_satisfacao(
        "os resultados dos tratamentos anteriores"
    )

    # 3. Skincare e hábitos de pele
    sabonete = _campo("sabonete")
    hidratante = _campo("hidratante")
    protetor_solar = _campo("protetor solar (marca/duração)")
    maquiagem = _campo("maquiagem")
    rotina_matinal = _campo_texto("rotina matinal")
    exposicao_solar = _campo("exposição solar")
    satisfacao_pele = _campo_satisfacao("sua pele")

    # 4. Intestino / Digestão
    tipo_fezes_bristol = models.CharField(
        "qual desses tipos mais se parece com o que você tem feito ultimamente",
        max_length=1, choices=OPCOES_BRISTOL, blank=True,
    )
    frequencia_intestinal = _campo("frequência intestinal")
    esforco_evacuatorio = _campo("esforço evacuatório")
    fezes_endurecidas_amolecidas = _campo("fezes (endurecidas/amolecidas)")
    eliminacao_incompleta = _campo("eliminação incompleta")
    diarreia = _campo("diarreia")
    alergia_alimentar = _campo("alergia alimentar")
    distensao_abdominal = _campo("distensão abdominal")
    gases = _campo("gases (frequência/cheiro)")
    arrotos = _campo("arrotos")
    azia_refluxo = _campo("azia/refluxo")
    candidiase_repeticao = _campo("candidíase de repetição")
    infeccao_urinaria_repeticao = _campo("infecção urinária de repetição")
    apetite = _campo("apetite (pouco/muito)")
    dor_abdominal = _campo("dor abdominal (frequência e se melhora/piora ao evacuar)")
    intestino_alternado = _campo("intestino alterna entre preso e solto")
    fezes_boiam_grudam = _campo("as fezes boiam, grudam no vaso/ânus ou usa muito papel")
    residuos_muco_fezes = _campo("resíduos de alimento ou muco nas fezes")
    uso_laxante_cha = _campo("uso de laxante, chá de sene ou chá \"detox\" (e há quanto tempo)")
    consumo_fibra = _campo("consumo de fibra (frutas com casca, verduras, aveia, linhaça etc.)")
    remedio_prende_intestino = _campo("uso de remédio que prende o intestino")
    cirurgia_vesicula_intestino = _campo("cirurgia de vesícula ou no intestino")
    alimento_piora_intestino = _campo(
        "alimento (ou outra coisa) que piora os sintomas intestinais e/ou a mancha de melasma"
    )
    micose_unha_pele = _campo("micose de unha ou de pele que sempre volta")
    tontura_jejum = _campo("tontura ou fraqueza quando passa tempo sem comer")
    historico_antibioticos = _campo("uso de antibióticos no último ano (quantas vezes e por quê)")
    uso_omeprazol = _campo("uso de omeprazol ou outro protetor gástrico")
    segura_xixi = _campo("segura a urina/fica muito tempo sem urinar")
    sinais_alarme_intestino = _campo_texto(
        "sinais de alarme no intestino (sangue ou fezes pretas, diarreia que passa de 7 dias "
        "com febre, fezes oleosas persistentes, perda de peso sem explicação, acordar à noite "
        "pra evacuar, mudança recente do hábito intestinal — principalmente após os 50 anos, "
        "histórico familiar de câncer de intestino ou doença inflamatória intestinal)"
    )
    satisfacao_intestino = _campo_satisfacao("o funcionamento do seu intestino")

    # 5. Fígado
    acorda_enjoada = _campo("acorda enjoada")
    saburra_amarelada = _campo("saburra amarelada")
    desperta_madrugada = _campo("desperta entre 2h e 3h da manhã")
    mau_cheiro_suor_forte = _campo("mau cheiro / suor forte")
    sede_excessiva = _campo("sede excessiva")
    gosto_metalico = _campo("gosto metálico")
    dor_de_cabeca = _campo("dor de cabeça")
    fadiga = _campo("fadiga")
    multiplas_alergias = _campo("múltiplas alergias")
    zumbido_vertigem = _campo("zumbido/vertigem")
    satisfacao_figado = _campo_satisfacao("sua disposição e bem-estar geral")

    # 6. Tireoide / Energia
    extremidades_frias = _campo("extremidades frias")
    pouco_suor_pos_treino = _campo("pouco suor pós-treino")
    marcas_dente_lingua = _campo("marcas de dente na língua")
    unhas_fracas = _campo("unhas fracas")
    queda_de_cabelo = _campo("queda de cabelo")
    calcanhar_rachado = _campo("calcanhar rachado")
    falta_de_energia = _campo("falta de energia")
    inchaco_retencao = _campo("inchaço/retenção")
    pele_ressecada = _campo("pele ressecada")
    satisfacao_energia = _campo_satisfacao("seu nível de energia")

    # 7. Língua
    cor_lingua = _campo("cor predominante da língua")
    saburra_lingual = _campo("saburra lingual (presença/intensidade)")
    cor_saburra = _campo("cor da saburra")
    textura_lingua = _campo("textura da língua")
    feridas_lingua = _campo("feridas, aftas ou nódulos na língua/boca com mais de 15-20 dias")
    umidade_boca = _campo("umidade da boca")
    sensibilidade_lingua = _campo("dor, queimação ou sensibilidade na língua/boca")
    mau_halito_caseos = _campo("mau hálito ou cáseos amigdalianos")
    raspagem_lingua = _campo("raspa a língua em jejum")

    # 8. Sono
    qualidade_sono = _campo("qualidade do sono")
    horas_dormidas = _campo("horas dormidas", max_length=50)
    horario_dormir = _campo("horário de dormir", max_length=50)
    horario_acordar = _campo("horário de acordar", max_length=50)
    insonia = _campo("insônia")
    despertares_noturnos = _campo("despertares noturnos")
    sono_agitado_superficial = _campo("sono agitado/superficial")
    acorda_cansada = _campo("acorda cansada")
    satisfacao_sono = _campo_satisfacao("a qualidade do seu sono")

    # 9. Saúde mental
    ansiedade = _campo("ansiedade")
    estresse = _campo("estresse")
    irritabilidade = _campo("irritabilidade")
    mau_humor_raiva = _campo("mau humor/raiva")
    depressao_tristeza = _campo("depressão/tristeza")
    foco_concentracao = _campo("foco/concentração")
    memoria = _campo("memória")
    descontrole_alimentar = _campo("descontrole alimentar")
    vicio_em_doce = _campo("vício em doce")
    baixa_libido_saude_mental = _campo("baixa libido")
    uso_medicamentos_controlados = _campo("uso de medicamentos controlados")
    satisfacao_emocional = _campo_satisfacao("seu equilíbrio emocional")

    # 10. Hormônios e metabolismo
    tpm = _campo("TPM")
    fluxo_menstrual = _campo("fluxo menstrual (intensidade/coágulos)")
    baixa_libido_hormonal = _campo("baixa libido")
    sobrepeso_obesidade = _campo("sobrepeso/obesidade")
    gordura_localizada = _campo("gordura localizada")
    celulite = _campo("celulite (região)")
    dificuldade_ganhar_peso = _campo("dificuldade de ganhar peso")
    massa_muscular = _campo("massa muscular")
    doencas_metabolicas = _campo("doenças metabólicas (diabetes/hipertensão/dislipidemia)", max_length=255)
    anticoncepcional = _campo("anticoncepcional (qual)")
    uso_espermicida_diafragma = _campo("uso de espermicida ou diafragma")
    gestacoes = _campo("gestações")
    menstruacao_atual = _campo("menstruação atual")
    gestante = _campo("gestante", max_length=100)
    sop = _campo("SOP (síndrome dos ovários policísticos)")
    satisfacao_hormonal = _campo_satisfacao("seu equilíbrio hormonal")

    # 11. Pele (condições específicas)
    acne = _campo("acne (região)")
    melasma = _campo("melasma")
    rosacea = _campo("rosácea")
    psoriase = _campo("psoríase")
    caspa = _campo("caspa")
    urticaria = _campo("urticária")
    dermatite = _campo("dermatite")
    queratose_pilar = _campo("queratose pilar")
    hidradenite = _campo("hidradenite")
    acantose_nigricans = _campo("acantose nigricans")
    acrocordons = _campo("acrocórdons")
    cabelo_branco_precoce = _campo("cabelo branco precoce")

    # 12. Alimentação
    horario_cafe_da_manha = _campo("horário do café da manhã", max_length=50)
    cafe_da_manha = _campo("o que consome no café da manhã", max_length=255)
    horario_almoco = _campo("horário do almoço", max_length=50)
    almoco = _campo("o que consome no almoço", max_length=255)
    horario_cafe_da_tarde = _campo("horário do café da tarde", max_length=50)
    faz_cafe_da_tarde = _campo("faz café da tarde?", max_length=50)
    cafe_da_tarde = _campo("o que consome no café da tarde", max_length=255)
    horario_jantar = _campo("horário do jantar", max_length=50)
    jantar = _campo("o que consome no jantar", max_length=255)
    faz_ceia = _campo("faz ceia?", max_length=50)
    horario_ceia = _campo("horário da ceia", max_length=50)
    ceia = _campo("o que consome na ceia", max_length=255)
    desejo_doces_carboidratos = _campo("desejo por doces/carboidratos")
    digestao_proteinas = _campo("digestão de proteínas")
    preferencia_carne = _campo("preferência de carne (branca/vermelha)", max_length=100)
    ingestao_agua = _campo("ingestão de água (copos/dia)", max_length=100)

    # 13. Atividade física e hábitos
    tipo_exercicio = _campo("tipo de exercício")
    frequencia_exercicio = _campo("frequência de exercício", max_length=100)
    tabagismo = _campo("tabagismo (quantidade/dia)")
    alcool = _campo("álcool (frequência/tipo)")
    desodorante = _campo("desodorante", max_length=100)
    shampoo = _campo("shampoo", max_length=100)
    condicionador = _campo("condicionador", max_length=100)

    # 14. Histórico médico
    tipo_parto = _campo("tipo de parto", max_length=100)
    idade_menarca = _campo("idade da menarca", max_length=50)
    cirurgias_previas = _campo_texto("cirurgias prévias")
    retirada_orgaos = _campo("retirada de órgãos")
    diabetes = _campo("diabetes")
    hipo_hipertireoidismo = _campo("hipo/hipertireoidismo")
    tratamento_medico_atual = _campo_texto("tratamento médico atual")
    alergias_bijuteria_perfume_produtos = _campo(
        "alergias (bijuteria/perfume/produtos)", max_length=255
    )
    antecedentes_alergicos = _campo("antecedentes alérgicos", max_length=255)
    marcapasso = _campo("marcapasso", max_length=100)
    alteracoes_cardiacas = _campo("alterações cardíacas")
    hipo_hipertensao_arterial = _campo("hipo/hipertensão arterial")
    disturbio_circulatorio = _campo("distúrbio circulatório")
    disturbio_renal = _campo("distúrbio renal")
    disturbio_hormonal = _campo("distúrbio hormonal")
    disturbio_gastrointestinal = _campo("distúrbio gastrointestinal")
    epilepsia = _campo("epilepsia (frequência)")
    alteracoes_psicologicas_psiquiatricas = _campo(
        "alterações psicológicas/psiquiátricas", max_length=255
    )
    antecedentes_oncologicos = _campo(
        "antecedentes oncológicos (câncer de mama/ovário/endométrio)", max_length=255
    )
    endometriose = _campo("endometriose", max_length=100)
    adenomiose = _campo("adenomiose", max_length=100)
    outras_doencas = _campo_texto("outras doenças")

    # 15. Campo aberto
    outros_sintomas_doencas = _campo_texto("você tem outros sintomas e/ou doenças?")
    orgaos_mais_atencao = _campo_texto("quais órgãos você sente que precisam de mais atenção?")

    # 16. Foto
    foto_rosto = models.ImageField(
        "foto do rosto", upload_to="anamnese_fotos/%Y/%m/", blank=True, null=True
    )

    # 17. Documentos
    numero_rg = _campo("número do RG", max_length=20)
    numero_cpf = _campo("número do CPF", max_length=20)

    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "anamnese"
        verbose_name_plural = "anamneses"

    def __str__(self):
        return f"Anamnese de {self.paciente}"

    @property
    def satisfacoes_preenchidas(self):
        """[(rótulo, nota), ...] só das notas de satisfação já respondidas, pro resumo visual."""
        return [
            (rotulo, getattr(self, campo))
            for campo, rotulo in SATISFACOES
            if getattr(self, campo) is not None
        ]

    @property
    def secoes_preenchidas(self):
        """
        [{"titulo": ..., "itens": [(rótulo, valor), ...]}, ...] só das seções
        (e campos) já respondidos — pra mostrar tudo de uma vez, sem precisar
        clicar em nada, tanto na Ficha da Paciente quanto na versão pra
        imprimir/exportar.
        """
        secoes = []
        for secao in SECOES_ANAMNESE:
            if secao["titulo"] == "Foto":
                continue
            itens = []
            for campo in secao["campos"]:
                valor = getattr(self, campo)
                if not valor:
                    continue
                campo_obj = self._meta.get_field(campo)
                rotulo = campo_obj.verbose_name.capitalize()
                # Só tipo_fezes_bristol tem choices nesta seção por enquanto —
                # resolve o rótulo bonito ("Tipo 4 — ...") em vez do valor
                # cru salvo no banco ("4"), igual já é feito na comparação
                # "antes x agora" da anamnese de evolução.
                if campo_obj.choices:
                    valor = dict(campo_obj.choices).get(valor, valor)
                itens.append((rotulo, valor))
            if itens:
                secoes.append({"titulo": secao["titulo"], "itens": itens})
        return secoes


_OPCOES_EVOLUCAO = [
    ("MELHOROU", "Melhorou"),
    ("IGUAL", "Continua igual"),
    ("PIOROU", "Piorou"),
    ("NAO_TINHA", "Não tinha esse sintoma"),
]


def _campo_evolucao(label):
    return models.CharField(label, max_length=20, choices=_OPCOES_EVOLUCAO, blank=True)


_OPCOES_SIM_PARCIAL_NAO = [("SIM", "Sim"), ("PARCIAL", "Um pouco"), ("NAO", "Não")]


def _campo_sim_parcial_nao(label):
    return models.CharField(label, max_length=10, choices=_OPCOES_SIM_PARCIAL_NAO, blank=True)


# Únicas seções cujos campos usam os mesmos nomes (e o mesmo tipo de
# resposta, por escolha) da Anamnese original — só essas entram no "antes x
# agora" de AnamneseEvolucao.comparar_com_anamnese. As outras seções têm
# campos próprios (medidas, texto livre) que não fazem sentido comparados
# assim.
SECOES_COMPARAVEIS_EVOLUCAO = (
    "Intestino / Digestão", "Pele", "Fígado", "Tireoide / Energia", "Sono", "Saúde mental",
    "Hormônios e metabolismo",
)

# Igual à SECOES_ANAMNESE: organiza os campos da anamnese de evolução nas
# seções mostradas no form e na Ficha da Paciente. Os campos de "Intestino"
# e "Tireoide / Energia" usam DE PROPÓSITO os mesmos nomes da Anamnese
# original (ver AnamneseEvolucao) — é isso que permite mostrar lado a lado,
# na Ficha da Paciente, o que a paciente respondeu antes e como ela diz que
# está agora, sem precisar de uma tabela de correspondência separada.
SECOES_ANAMNESE_EVOLUCAO = [
    {
        "titulo": "Intestino / Digestão",
        "campos": [
            "tipo_fezes_bristol",
            "frequencia_intestinal", "esforco_evacuatorio", "fezes_endurecidas_amolecidas",
            "eliminacao_incompleta", "diarreia", "alergia_alimentar", "distensao_abdominal",
            "gases", "arrotos", "azia_refluxo", "candidiase_repeticao",
            "infeccao_urinaria_repeticao", "apetite",
        ],
        "aberto": ("intestino_o_que_melhorou", "intestino_o_que_falta_melhorar"),
        "satisfacao": "satisfacao_intestino_evolucao",
    },
    {
        "titulo": "Pele",
        "campos": ["acne", "rosacea", "melasma"],
        "aberto": ("pele_o_que_melhorou", "pele_o_que_falta_melhorar"),
        "satisfacao": "satisfacao_pele_evolucao",
    },
    {
        "titulo": "Tireoide / Energia",
        "campos": [
            "extremidades_frias", "pouco_suor_pos_treino", "marcas_dente_lingua", "unhas_fracas",
            "queda_de_cabelo", "calcanhar_rachado", "falta_de_energia", "inchaco_retencao", "pele_ressecada",
        ],
        "aberto": ("tireoide_o_que_melhorou", "tireoide_o_que_falta_melhorar"),
        "satisfacao": "satisfacao_tireoide_evolucao",
    },
    {
        "titulo": "Fígado",
        "campos": [
            "acorda_enjoada", "saburra_amarelada", "desperta_madrugada", "mau_cheiro_suor_forte",
            "sede_excessiva", "gosto_metalico", "dor_de_cabeca", "fadiga",
            "multiplas_alergias", "zumbido_vertigem",
        ],
        "aberto": ("figado_o_que_melhorou", "figado_o_que_falta_melhorar"),
        "satisfacao": "satisfacao_figado_evolucao",
    },
    {
        "titulo": "Sono",
        "campos": [
            "qualidade_sono", "horas_dormidas", "horario_dormir", "horario_acordar", "insonia",
            "despertares_noturnos", "sono_agitado_superficial", "acorda_cansada",
        ],
        "aberto": ("sono_o_que_melhorou", "sono_o_que_falta_melhorar"),
        "satisfacao": "satisfacao_sono_evolucao",
    },
    {
        "titulo": "Saúde mental",
        "campos": [
            "ansiedade", "estresse", "irritabilidade", "mau_humor_raiva", "depressao_tristeza",
            "foco_concentracao", "memoria", "descontrole_alimentar", "vicio_em_doce",
            "baixa_libido_saude_mental", "uso_medicamentos_controlados",
        ],
        "aberto": ("saude_mental_o_que_melhorou", "saude_mental_o_que_falta_melhorar"),
        "satisfacao": "satisfacao_emocional_evolucao",
    },
    {
        "titulo": "Hormônios e metabolismo",
        "campos": ["tpm", "fluxo_menstrual", "baixa_libido_hormonal", "gordura_localizada", "celulite"],
        "aberto": ("hormonal_o_que_melhorou", "hormonal_o_que_falta_melhorar"),
        "satisfacao": "satisfacao_hormonal_evolucao",
    },
    {
        "titulo": "Alimentação",
        "campos": ["desejo_doces_carboidratos"],
        "aberto": ("alimentacao_atual", None),
        "satisfacao": None,
    },
    {
        "titulo": "Medidas e composição corporal",
        "campos": ["peso_atual", "circunferencia_abdominal_atual", "desinchou", "perdeu_peso", "ganhou_massa_muscular"],
        "aberto": (None, None),
        "satisfacao": None,
    },
    {
        "titulo": "Foto",
        "campos": ["foto_depois"],
        "aberto": (None, None),
        "satisfacao": None,
    },
    {
        "titulo": "Como você está se sentindo",
        "campos": [],
        "aberto": ("como_esta_se_sentindo", None),
        "satisfacao": "satisfacao_geral_evolucao",
    },
]


class AnamneseEvolucao(ModeloDaOrganizacao):
    """
    Segunda anamnese, preenchida pela paciente depois da modulação — pra
    acompanhar a evolução em cima do que ela respondeu na primeira (ver
    Anamnese). Mesma lógica de registro único por paciente (preencher de
    novo atualiza o mesmo registro, não versiona).

    Os campos de sintomas (Intestino e Tireoide/Energia) usam o mesmo nome
    dos campos equivalentes da Anamnese, de propósito — é o que permite
    comparar "antes" x "agora" lado a lado na Ficha da Paciente sem mapear
    campo por campo à mão.
    """

    paciente = models.OneToOneField(
        Paciente, on_delete=models.PROTECT, related_name="anamnese_evolucao"
    )

    # Intestino / Digestão
    tipo_fezes_bristol = models.CharField(
        "qual desses tipos mais se parece com o que você tem feito ultimamente",
        max_length=1, choices=OPCOES_BRISTOL, blank=True,
    )
    frequencia_intestinal = _campo_evolucao("frequência intestinal")
    esforco_evacuatorio = _campo_evolucao("esforço evacuatório")
    fezes_endurecidas_amolecidas = _campo_evolucao("fezes (endurecidas/amolecidas)")
    eliminacao_incompleta = _campo_evolucao("eliminação incompleta")
    diarreia = _campo_evolucao("diarreia")
    alergia_alimentar = _campo_evolucao("alergia alimentar")
    distensao_abdominal = _campo_evolucao("distensão abdominal")
    gases = _campo_evolucao("gases")
    arrotos = _campo_evolucao("arrotos")
    azia_refluxo = _campo_evolucao("azia/refluxo")
    candidiase_repeticao = _campo_evolucao("candidíase de repetição")
    infeccao_urinaria_repeticao = _campo_evolucao("infecção urinária de repetição")
    apetite = _campo_evolucao("apetite")
    intestino_o_que_melhorou = _campo_texto("o que você percebeu que melhorou no seu intestino")
    intestino_o_que_falta_melhorar = _campo_texto("o que você sente que ainda precisa melhorar no seu intestino")
    satisfacao_intestino_evolucao = _campo_satisfacao(
        "o quanto você sente que seu intestino melhorou desde a primeira anamnese"
    )

    # Pele
    acne = _campo_evolucao("acne")
    rosacea = _campo_evolucao("rosácea")
    melasma = _campo_evolucao("melasma")
    pele_o_que_melhorou = _campo_texto("o que você percebeu que melhorou na sua pele")
    pele_o_que_falta_melhorar = _campo_texto("o que você sente que a pele ainda precisa melhorar")
    satisfacao_pele_evolucao = _campo_satisfacao(
        "o quanto você sente que sua pele melhorou desde a primeira anamnese"
    )
    foto_depois = models.ImageField(
        "foto atual do rosto (se você já tiver uma)", upload_to="anamnese_evolucao_fotos/%Y/%m/",
        blank=True, null=True,
    )

    # Tireoide / Energia
    extremidades_frias = _campo_evolucao("extremidades frias")
    pouco_suor_pos_treino = _campo_evolucao("pouco suor pós-treino")
    marcas_dente_lingua = _campo_evolucao("marcas de dente na língua")
    unhas_fracas = _campo_evolucao("unhas fracas")
    queda_de_cabelo = _campo_evolucao("queda de cabelo")
    calcanhar_rachado = _campo_evolucao("calcanhar rachado")
    falta_de_energia = _campo_evolucao("falta de energia")
    inchaco_retencao = _campo_evolucao("inchaço/retenção")
    pele_ressecada = _campo_evolucao("pele ressecada")
    tireoide_o_que_melhorou = _campo_texto("quais sintomas de tireoide/energia você percebeu que melhoraram")
    tireoide_o_que_falta_melhorar = _campo_texto("quais sintomas de tireoide/energia ainda precisam melhorar")
    satisfacao_tireoide_evolucao = _campo_satisfacao(
        "o quanto você sente que sua energia melhorou desde a primeira anamnese"
    )

    # Fígado
    acorda_enjoada = _campo_evolucao("acorda enjoada")
    saburra_amarelada = _campo_evolucao("saburra amarelada")
    desperta_madrugada = _campo_evolucao("desperta entre 2h e 3h da manhã")
    mau_cheiro_suor_forte = _campo_evolucao("mau cheiro / suor forte")
    sede_excessiva = _campo_evolucao("sede excessiva")
    gosto_metalico = _campo_evolucao("gosto metálico")
    dor_de_cabeca = _campo_evolucao("dor de cabeça")
    fadiga = _campo_evolucao("fadiga")
    multiplas_alergias = _campo_evolucao("múltiplas alergias")
    zumbido_vertigem = _campo_evolucao("zumbido/vertigem")
    figado_o_que_melhorou = _campo_texto("o que você percebeu que melhorou nessa área")
    figado_o_que_falta_melhorar = _campo_texto("o que você sente que ainda precisa melhorar nessa área")
    satisfacao_figado_evolucao = _campo_satisfacao(
        "o quanto você sente que sua disposição e bem-estar geral melhoraram desde a primeira anamnese"
    )

    # Sono
    qualidade_sono = _campo_evolucao("qualidade do sono")
    horas_dormidas = _campo("horas dormidas agora", max_length=50)
    horario_dormir = _campo("horário de dormir agora", max_length=50)
    horario_acordar = _campo("horário de acordar agora", max_length=50)
    insonia = _campo_evolucao("insônia")
    despertares_noturnos = _campo_evolucao("despertares noturnos")
    sono_agitado_superficial = _campo_evolucao("sono agitado/superficial")
    acorda_cansada = _campo_evolucao("acorda cansada")
    sono_o_que_melhorou = _campo_texto("o que você percebeu que melhorou no seu sono")
    sono_o_que_falta_melhorar = _campo_texto("o que você sente que ainda precisa melhorar no seu sono")
    satisfacao_sono_evolucao = _campo_satisfacao(
        "o quanto você sente que seu sono melhorou desde a primeira anamnese"
    )

    # Saúde mental
    ansiedade = _campo_evolucao("ansiedade")
    estresse = _campo_evolucao("estresse")
    irritabilidade = _campo_evolucao("irritabilidade")
    mau_humor_raiva = _campo_evolucao("mau humor/raiva")
    depressao_tristeza = _campo_evolucao("depressão/tristeza")
    foco_concentracao = _campo_evolucao("foco/concentração")
    memoria = _campo_evolucao("memória")
    descontrole_alimentar = _campo_evolucao("descontrole alimentar")
    vicio_em_doce = _campo_evolucao("vício em doce")
    baixa_libido_saude_mental = _campo_evolucao("baixa libido")
    uso_medicamentos_controlados = _campo("uso de medicamentos controlados agora", max_length=150)
    saude_mental_o_que_melhorou = _campo_texto("o que você percebeu que melhorou no seu equilíbrio emocional")
    saude_mental_o_que_falta_melhorar = _campo_texto("o que você sente que ainda precisa melhorar no seu equilíbrio emocional")
    satisfacao_emocional_evolucao = _campo_satisfacao(
        "o quanto você sente que seu equilíbrio emocional melhorou desde a primeira anamnese"
    )

    # Hormônios e metabolismo
    tpm = _campo_evolucao("TPM")
    fluxo_menstrual = _campo_evolucao("fluxo menstrual")
    baixa_libido_hormonal = _campo_evolucao("baixa libido")
    gordura_localizada = _campo_evolucao("gordura localizada")
    celulite = _campo_evolucao("celulite")
    hormonal_o_que_melhorou = _campo_texto("o que você percebeu que melhorou nessa área")
    hormonal_o_que_falta_melhorar = _campo_texto("o que você sente que ainda precisa melhorar nessa área")
    satisfacao_hormonal_evolucao = _campo_satisfacao(
        "o quanto você sente que seu equilíbrio hormonal melhorou desde a primeira anamnese"
    )

    # Alimentação
    desejo_doces_carboidratos = _campo_evolucao("desejo por doces/carboidratos")
    alimentacao_atual = _campo_texto("como está sua alimentação hoje, depois da modulação")

    # Medidas e composição corporal
    peso_atual = models.DecimalField("peso atual (kg)", max_digits=5, decimal_places=1, null=True, blank=True)
    circunferencia_abdominal_atual = models.DecimalField(
        "circunferência abdominal atual (cm)", max_digits=5, decimal_places=1, null=True, blank=True
    )
    desinchou = _campo_sim_parcial_nao("você sente que desinchou")
    perdeu_peso = _campo_sim_parcial_nao("você sente que perdeu peso")
    ganhou_massa_muscular = _campo_sim_parcial_nao("você sente que ganhou massa muscular")

    # Fechamento
    como_esta_se_sentindo = _campo_texto("como você está se sentindo diante de tudo que foi feito até agora")
    satisfacao_geral_evolucao = _campo_satisfacao("sua evolução no geral desde que começou")

    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "anamnese de evolução"
        verbose_name_plural = "anamneses de evolução"

    def __str__(self):
        return f"Anamnese de evolução de {self.paciente}"

    @property
    def satisfacoes_preenchidas(self):
        campos = [
            ("satisfacao_intestino_evolucao", "Intestino"),
            ("satisfacao_pele_evolucao", "Pele"),
            ("satisfacao_figado_evolucao", "Fígado"),
            ("satisfacao_tireoide_evolucao", "Tireoide / Energia"),
            ("satisfacao_sono_evolucao", "Sono"),
            ("satisfacao_emocional_evolucao", "Equilíbrio emocional"),
            ("satisfacao_hormonal_evolucao", "Equilíbrio hormonal"),
            ("satisfacao_geral_evolucao", "Evolução geral"),
        ]
        return [
            (rotulo, getattr(self, campo))
            for campo, rotulo in campos
            if getattr(self, campo) is not None
        ]

    @property
    def secoes_preenchidas(self):
        """
        Mesmo formato de Anamnese.secoes_preenchidas, mas cada item já vem
        com o rótulo certo (texto da opção escolhida, não o código salvo).
        """
        secoes = []
        for secao in SECOES_ANAMNESE_EVOLUCAO:
            if secao["titulo"] == "Foto":
                continue
            itens = []
            for campo in secao["campos"]:
                valor_bruto = getattr(self, campo)
                if not valor_bruto:
                    continue
                campo_obj = self._meta.get_field(campo)
                rotulo = campo_obj.verbose_name.capitalize()
                valor_exibido = dict(campo_obj.choices).get(valor_bruto, valor_bruto) if campo_obj.choices else valor_bruto
                itens.append((rotulo, valor_exibido))
            for campo_aberto in secao["aberto"]:
                if campo_aberto and (valor := getattr(self, campo_aberto)):
                    rotulo = self._meta.get_field(campo_aberto).verbose_name.capitalize()
                    itens.append((rotulo, valor))
            if itens:
                secoes.append({"titulo": secao["titulo"], "itens": itens})
        return secoes

    def comparar_com_anamnese(self, anamnese):
        """
        Pra cada campo de sintoma que existe nos dois (Intestino e Tireoide/
        Energia, que usam os mesmos nomes de campo de propósito), devolve
        [{"titulo": secao, "linhas": [(rótulo, resposta na 1ª anamnese,
        resposta na evolução), ...]}] — só quem respondeu algo na evolução
        entra na lista. Uso exclusivo da Ficha da Paciente (tela interna);
        o link público de preenchimento nunca chama isso, pra paciente não
        ver a primeira anamnese enquanto preenche a segunda.
        """
        comparacao = []
        for secao in SECOES_ANAMNESE_EVOLUCAO:
            if secao["titulo"] not in SECOES_COMPARAVEIS_EVOLUCAO:
                continue
            linhas = []
            for campo in secao["campos"]:
                valor_evolucao = getattr(self, campo)
                if not valor_evolucao:
                    continue
                campo_obj = self._meta.get_field(campo)
                rotulo = campo_obj.verbose_name.capitalize()
                valor_antes = getattr(anamnese, campo, "") if anamnese else ""
                if campo_obj.choices:
                    # Os dois modelos usam o mesmo conjunto de choices pra
                    # esse campo (ex.: OPCOES_BRISTOL) — resolve o valor cru
                    # salvo na primeira anamnese ("4") pro rótulo bonito.
                    valor_antes = dict(campo_obj.choices).get(valor_antes, valor_antes)
                rotulo_evolucao = dict(campo_obj.choices).get(valor_evolucao, valor_evolucao) if campo_obj.choices else valor_evolucao
                linhas.append((rotulo, valor_antes, rotulo_evolucao))
            if linhas:
                comparacao.append({"titulo": secao["titulo"], "linhas": linhas})
        peso_antes = anamnese.peso if anamnese else None
        if peso_antes or self.peso_atual:
            comparacao.append({
                "titulo": "Peso",
                "linhas": [("Peso (kg)", peso_antes, self.peso_atual)],
            })
        return comparacao


class LinkAnamneseEvolucao(models.Model):
    """Link público da anamnese de evolução — mesmo mecanismo de LinkAnamnese, pra não precisar de login."""

    paciente = models.ForeignKey(Paciente, on_delete=models.CASCADE, related_name="links_anamnese_evolucao")
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    ativo = models.BooleanField(default=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )
    preenchido_em = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = "link de anamnese de evolução"
        verbose_name_plural = "links de anamnese de evolução"
        ordering = ["-criado_em"]

    def __str__(self):
        return f"Link de anamnese de evolução de {self.paciente} ({'preenchido' if self.preenchido_em else 'pendente'})"

    @property
    def disponivel(self):
        return self.ativo and not self.preenchido_em

    def marcar_preenchido(self):
        self.preenchido_em = timezone.now()
        self.ativo = False
        self.save(update_fields=["preenchido_em", "ativo"])


class LinkAnamnese(models.Model):
    """
    Link público de preenchimento da anamnese — a paciente abre e responde
    sem precisar de login. Um token por link; gerar um novo não invalida os
    anteriores automaticamente, mas o profissional pode desativar um link
    manualmente (campo `ativo`) se ele for enviado por engano.
    """

    paciente = models.ForeignKey(Paciente, on_delete=models.CASCADE, related_name="links_anamnese")
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    ativo = models.BooleanField(default=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )
    preenchido_em = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = "link de anamnese"
        verbose_name_plural = "links de anamnese"
        ordering = ["-criado_em"]

    def __str__(self):
        return f"Link de anamnese de {self.paciente} ({'preenchido' if self.preenchido_em else 'pendente'})"

    @property
    def disponivel(self):
        return self.ativo and not self.preenchido_em

    def marcar_preenchido(self):
        self.preenchido_em = timezone.now()
        self.ativo = False
        self.save(update_fields=["preenchido_em", "ativo"])


class SimNao(models.TextChoices):
    SIM = "SIM", "Sim"
    NAO = "NAO", "Não"


class SimUmPoucoNao(models.TextChoices):
    SIM = "SIM", "Sim"
    UM_POUCO = "UM_POUCO", "Um pouco"
    NAO = "NAO", "Não"


class SentimentoRefeicao(models.TextChoices):
    BEM = "BEM", "Bem"
    PESADA = "PESADA", "Pesada/inchada"
    SONO = "SONO", "Com sono"
    ENJOO = "ENJOO", "Enjoo/mal-estar"
    NAO_FEZ = "NAO_FEZ", "Não fez essa refeição"


class QualidadeSimples(models.TextChoices):
    RUIM = "RUIM", "Ruim"
    REGULAR = "REGULAR", "Regular"
    BOM = "BOM", "Bom"


def _campo_escala(label):
    return models.PositiveSmallIntegerField(
        label, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(10)],
    )


def _campo_melhora(tema):
    return models.PositiveSmallIntegerField(
        f"de 0 a 10, o quanto você sentiu que {tema} melhorou hoje?",
        null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(10)],
    )


# Mesma lógica de SECOES_ANAMNESE: uma única estrutura organiza os campos do
# check-in diário nas 4 seções da entrevista atual, usada pelo form e pelos
# templates (público e o de lançamento manual pelo profissional). Nenhuma
# seção tem pergunta de melhora (0-10) — só os campos específicos dela e uma
# caixa de observação livre no final, pra não ficar "engessado" como o
# formato antigo (ver SECOES_CHECKIN_LEGADO). A única nota de 0 a 10 que
# continua existindo é a de "Resumo" (disposição/pele), porque é o que
# alimenta o gráfico de evolução (ver METRICAS_GRAFICO, em pacientes/views.py).
SECOES_CHECKIN_ATUAL = [
    {
        "titulo": "Refeições",
        "campos": ["cafe_sentimento", "almoco_sentimento", "jantar_sentimento"],
        "melhora": None, "observacao": "observacao_refeicoes",
    },
    {
        "titulo": "Corpo e intestino",
        "campos": ["distensao_hoje", "intestino_funcionou_hoje", "desconforto_hoje"],
        "melhora": None, "observacao": "observacao_corpo_intestino",
    },
    {
        "titulo": "Rotina do dia",
        "campos": ["agua_suficiente", "teve_estresse", "atividade_fisica", "sono_hoje", "horas_dormidas"],
        "melhora": None, "observacao": "observacao_rotina",
    },
    {
        "titulo": "Resumo",
        "campos": ["disposicao_geral", "estado_pele"],
        "melhora": None, "observacao": "observacao_resumo",
    },
]

# Seções do formato antigo do check-in (uma nota de 0 a 10 por tema) — não
# aparecem mais no formulário novo (ver CAMPOS_CHECKIN, em forms.py, que usa
# só SECOES_CHECKIN_ATUAL), só continuam aqui pra exibir check-ins antigos já
# respondidos nesse formato, na Ficha da Paciente e no histórico pra
# imprimir. "Pele" e "Disposição geral" antigas não entram aqui: a nota em
# si (estado_pele/disposicao_geral) já aparece na seção "Resumo" acima — só
# ficam de fora a melhora/observação específicas de cada uma (se alguma
# paciente antiga chegou a responder), pra não duplicar a mesma nota em duas
# seções.
SECOES_CHECKIN_LEGADO = [
    {
        "titulo": "Intestino", "campos": ["evacuou", "fezes_endurecidas", "evacuacao_completa"],
        "melhora": "melhora_intestino", "observacao": "observacao_intestino",
    },
    {
        "titulo": "Digestão", "campos": ["distensao_abdominal", "plenitude_pos_comer", "arrotos", "dor_desconforto"],
        "melhora": "melhora_digestao", "observacao": "observacao_digestao",
    },
    {
        "titulo": "Energia", "campos": ["energia_acordar", "energia_apos_almoco", "energia_fim_dia"],
        "melhora": "melhora_energia", "observacao": "observacao_energia",
    },
    {
        "titulo": "Sono", "campos": ["qualidade_sono", "vezes_acordou_noite", "horarios_acordou"],
        "melhora": "melhora_sono", "observacao": "observacao_sono",
    },
    {
        "titulo": "Equilíbrio emocional", "campos": ["equilibrio_emocional"],
        "melhora": "melhora_emocional", "observacao": "observacao_emocional",
    },
    {
        "titulo": "Equilíbrio hormonal", "campos": ["equilibrio_hormonal"],
        "melhora": "melhora_hormonal", "observacao": "observacao_hormonal",
    },
    {
        "titulo": "Pele (antiga)", "campos": [],
        "melhora": "melhora_pele", "observacao": "observacao_pele",
    },
    {
        "titulo": "Disposição geral (antiga)", "campos": [],
        "melhora": "melhora_disposicao", "observacao": "observacao_disposicao",
    },
]

# Lista completa usada só pra EXIBIR qualquer check-in, novo ou antigo, por
# inteiro (ver RegistroEvolucao.secoes_preenchidas) — o formulário usa só
# SECOES_CHECKIN_ATUAL.
SECOES_CHECKIN = SECOES_CHECKIN_ATUAL + SECOES_CHECKIN_LEGADO


class RegistroEvolucao(ModeloDaOrganizacao):
    """
    Check-in diário de evolução — cada envio é um registro novo na linha do
    tempo da paciente (diferente da Anamnese, que é uma foto única sempre
    atualizada). Pode vir da própria paciente, pelo link público
    (`LinkCheckin`), ou lançado manualmente pelo profissional quando ela
    conta por outro canal (WhatsApp etc.) — lançar é sempre livre, sem
    exigir administrador, igual à criação de qualquer outro registro
    clínico novo neste sistema.
    """

    class Origem(models.TextChoices):
        PACIENTE = "PACIENTE", "Paciente"
        PROFISSIONAL = "PROFISSIONAL", "Equipe"

    paciente = models.ForeignKey(Paciente, on_delete=models.PROTECT, related_name="registros_evolucao")
    origem = models.CharField(max_length=12, choices=Origem.choices, default=Origem.PACIENTE)
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )

    # Refeições (seção atual do check-in)
    cafe_sentimento = models.CharField(
        "como se sentiu depois do café da manhã", max_length=8, choices=SentimentoRefeicao.choices, blank=True,
    )
    almoco_sentimento = models.CharField(
        "como se sentiu depois do almoço", max_length=8, choices=SentimentoRefeicao.choices, blank=True,
    )
    jantar_sentimento = models.CharField(
        "como se sentiu depois do jantar", max_length=8, choices=SentimentoRefeicao.choices, blank=True,
    )
    observacao_refeicoes = models.TextField(
        "tem alguma informação importante sobre as refeições de hoje que não está nas perguntas "
        "acima? Digite aqui.",
        blank=True,
    )

    # Corpo e intestino (seção atual do check-in)
    distensao_hoje = models.CharField(
        "teve distensão abdominal hoje?", max_length=3, choices=SimNao.choices, blank=True,
    )
    intestino_funcionou_hoje = models.CharField(
        "o intestino funcionou hoje?", max_length=3, choices=SimNao.choices, blank=True,
    )
    desconforto_hoje = models.CharField(
        "sentiu dor ou desconforto hoje?", max_length=3, choices=SimNao.choices, blank=True,
    )
    observacao_corpo_intestino = models.TextField(
        "tem alguma informação importante sobre o corpo ou o intestino hoje que não está nas "
        "perguntas acima? Digite aqui.",
        blank=True,
    )

    # Rotina do dia (seção atual do check-in)
    agua_suficiente = models.CharField(
        "tomou água suficiente hoje?", max_length=8, choices=SimUmPoucoNao.choices, blank=True,
    )
    teve_estresse = models.CharField("teve estresse hoje?", max_length=3, choices=SimNao.choices, blank=True)
    atividade_fisica = models.CharField(
        "fez atividade física hoje?", max_length=3, choices=SimNao.choices, blank=True,
    )
    sono_hoje = models.CharField("como foi o sono?", max_length=8, choices=QualidadeSimples.choices, blank=True)
    horas_dormidas = models.PositiveSmallIntegerField("quantas horas dormiu?", null=True, blank=True)
    observacao_rotina = models.TextField(
        "tem alguma informação importante sobre a rotina de hoje que não está nas perguntas acima? "
        "Digite aqui.",
        blank=True,
    )

    # Resumo (seção atual do check-in) — disposicao_geral e estado_pele, lá
    # embaixo, continuam sendo as únicas notas de 0 a 10 do check-in diário,
    # por serem as que alimentam o gráfico de evolução.
    observacao_resumo = models.TextField(
        "tem alguma informação importante sobre como você está hoje que não está nas perguntas "
        "acima? Digite aqui.",
        blank=True,
    )

    # Intestino (formato antigo — ver SECOES_CHECKIN_LEGADO)
    evacuou = models.CharField("evacuou?", max_length=3, choices=SimNao.choices, blank=True)
    fezes_endurecidas = models.CharField(
        "fezes endurecidas?", max_length=8, choices=SimUmPoucoNao.choices, blank=True
    )
    evacuacao_completa = models.CharField(
        "sensação de evacuação completa?", max_length=3, choices=SimNao.choices, blank=True
    )
    melhora_intestino = _campo_melhora("o intestino")
    observacao_intestino = models.TextField("observação (intestino)", blank=True)

    # Digestão
    distensao_abdominal = _campo_escala("distensão abdominal")
    plenitude_pos_comer = _campo_escala("plenitude após comer")
    arrotos = models.CharField("arrotos?", max_length=3, choices=SimNao.choices, blank=True)
    dor_desconforto = _campo_escala("dor ou desconforto")
    melhora_digestao = _campo_melhora("a digestão")
    observacao_digestao = models.TextField("observação (digestão)", blank=True)

    # Energia
    energia_acordar = _campo_escala("energia ao acordar")
    energia_apos_almoco = _campo_escala("energia após o almoço")
    energia_fim_dia = _campo_escala("energia no final do dia")
    melhora_energia = _campo_melhora("a energia")
    observacao_energia = models.TextField("observação (energia)", blank=True)

    # Sono
    qualidade_sono = _campo_escala("qualidade do sono")
    vezes_acordou_noite = models.PositiveSmallIntegerField(
        "quantas vezes acordou durante a noite?", null=True, blank=True
    )
    horarios_acordou = models.CharField("em quais horários?", max_length=255, blank=True)
    melhora_sono = _campo_melhora("o sono")
    observacao_sono = models.TextField("observação (sono)", blank=True)

    # Pele
    estado_pele = _campo_escala("como está sua pele hoje")
    melhora_pele = _campo_melhora("a pele")
    observacao_pele = models.TextField("observação (pele)", blank=True)

    # Emocional
    equilibrio_emocional = _campo_escala("seu equilíbrio emocional hoje")
    melhora_emocional = _campo_melhora("o equilíbrio emocional")
    observacao_emocional = models.TextField("observação (emocional)", blank=True)

    # Hormonal
    equilibrio_hormonal = _campo_escala("seu equilíbrio hormonal hoje")
    melhora_hormonal = _campo_melhora("o equilíbrio hormonal")
    observacao_hormonal = models.TextField("observação (hormonal)", blank=True)

    # Disposição
    disposicao_geral = _campo_escala("sua disposição geral hoje")
    melhora_disposicao = _campo_melhora("a disposição geral")
    observacao_disposicao = models.TextField("observação (disposição)", blank=True)

    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "registro de evolução"
        verbose_name_plural = "registros de evolução"
        ordering = ["-criado_em"]
        indexes = [models.Index(fields=["paciente", "criado_em"])]

    def __str__(self):
        return f"Check-in de {self.paciente} em {self.criado_em:%d/%m/%Y %H:%M}"

    @property
    def energia_media(self):
        vals = [v for v in [self.energia_acordar, self.energia_apos_almoco, self.energia_fim_dia] if v is not None]
        return sum(vals) / len(vals) if vals else None

    @property
    def digestao_media(self):
        vals = [
            v for v in [self.distensao_abdominal, self.plenitude_pos_comer, self.dor_desconforto]
            if v is not None
        ]
        return sum(vals) / len(vals) if vals else None

    @property
    def secoes_preenchidas(self):
        """
        [{"titulo": ..., "itens": [(rótulo, valor), ...], "melhora": N ou None,
        "observacao": "..."}, ...] só das seções (e campos) já respondidos —
        mesma lógica de Anamnese.secoes_preenchidas — pra mostrar o check-in
        inteiro de uma vez, tanto na Ficha da Paciente quanto na versão pra
        imprimir/exportar o histórico.
        """
        secoes = []
        for secao in SECOES_CHECKIN:
            itens = []
            for campo in secao["campos"]:
                valor = getattr(self, campo)
                if valor in (None, ""):
                    continue
                exibir = getattr(self, f"get_{campo}_display", None)
                itens.append((
                    self._meta.get_field(campo).verbose_name.capitalize(),
                    exibir() if exibir else valor,
                ))
            melhora = getattr(self, secao["melhora"]) if secao["melhora"] else None
            observacao = getattr(self, secao["observacao"])
            if itens or melhora is not None or observacao:
                secoes.append({
                    "titulo": secao["titulo"], "itens": itens,
                    "melhora": melhora, "observacao": observacao,
                })
        return secoes


class LinkCheckin(models.Model):
    """
    Link público e permanente de check-in diário — um por paciente, gerado
    uma vez e reaproveitado pra sempre (diferente do LinkAnamnese, que é
    de uso único e desativa sozinho depois do preenchimento).
    """

    paciente = models.OneToOneField(Paciente, on_delete=models.CASCADE, related_name="link_checkin")
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    criado_em = models.DateTimeField(auto_now_add=True)
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )

    class Meta:
        verbose_name = "link de check-in"
        verbose_name_plural = "links de check-in"

    def __str__(self):
        return f"Link de check-in de {self.paciente}"


class Documento(ModeloDaOrganizacao):
    """
    Exame, laudo ou outro documento anexado à paciente (não ligado a um
    acompanhamento específico). Tipo "Modulação" é especial: esses arquivos
    aparecem pra paciente baixar no link público dela (ver
    prontuarios.views.checkin_publico) — os outros tipos continuam
    só internos à equipe.
    """

    class Tipo(models.TextChoices):
        EXAME = "EXAME", "Exame"
        DOCUMENTO = "DOCUMENTO", "Documento"
        MODULACAO = "MODULACAO", "Modulação"
        OUTRO = "OUTRO", "Outro"

    paciente = models.ForeignKey(Paciente, on_delete=models.PROTECT, related_name="documentos")
    nome = models.CharField(max_length=200)
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.EXAME)
    arquivo = models.FileField(upload_to="documentos/%Y/%m/", storage=_storage_documento)
    observacoes = models.TextField(blank=True)
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "exame/documento"
        verbose_name_plural = "exames/documentos"
        ordering = ["-criado_em"]

    def __str__(self):
        return f"{self.nome} ({self.get_tipo_display()}) — {self.paciente}"


class GravacaoConsulta(ModeloDaOrganizacao):
    """
    Gravação de uma consulta online (feita fora do sistema, ex.: Google Meet
    gravado direto no Drive) — o link fica só como referência pra abrir a
    gravação completa; a análise por IA (transcrição + queixas) precisa do
    arquivo de áudio de verdade, enviado separadamente, porque o Drive não
    libera download automático de arquivo grande por link (ver
    webhook_importar_lead pra um caso parecido de "link não é a mesma coisa
    que o conteúdo").
    """

    class Status(models.TextChoices):
        PENDENTE = "PENDENTE", "Aguardando análise"
        PROCESSANDO = "PROCESSANDO", "Processando"
        CONCLUIDA = "CONCLUIDA", "Concluída"
        ERRO = "ERRO", "Erro ao processar"

    paciente = models.ForeignKey(Paciente, on_delete=models.CASCADE, related_name="gravacoes_consulta")
    consulta = models.ForeignKey(
        Consulta, on_delete=models.SET_NULL, related_name="gravacoes", blank=True, null=True,
        help_text="Consulta a que essa gravação pertence, se houver uma marcada no sistema.",
    )
    data = models.DateField(default=timezone.localdate)
    link_drive = models.URLField(
        "link da gravação (Drive)", blank=True,
        help_text="Só pra abrir a gravação completa depois — a análise por IA usa o áudio enviado abaixo, não esse link.",
    )
    arquivo_audio = models.FileField(
        "áudio pra análise", upload_to="gravacoes_consulta/%Y/%m/", storage=_storage_documento,
        blank=True, null=True,
        help_text="O áudio da consulta (de preferência só o áudio, não o vídeo inteiro — arquivo bem menor).",
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDENTE)
    transcricao = models.TextField(blank=True)
    dores_identificadas = models.TextField(
        "queixas identificadas pela IA", blank=True,
        help_text="Gerado automaticamente a partir da transcrição — sempre conferir com a gravação original antes de usar clinicamente.",
    )
    erro_detalhe = models.TextField(blank=True)
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "gravação de consulta"
        verbose_name_plural = "gravações de consulta"
        ordering = ["-data", "-criado_em"]

    def __str__(self):
        return f"Gravação de {self.paciente} em {self.data:%d/%m/%Y}"
