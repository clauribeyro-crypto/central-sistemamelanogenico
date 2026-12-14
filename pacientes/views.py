import calendar
import datetime
from collections import Counter

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Exists, OuterRef, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from agenda.models import Consulta
from contas.utils import (
    modulo_ativo_obrigatorio, organizacao_do_usuario, rotular_dados_formulario, usuario_e_administrador,
)
from financeiro.models import Pagamento, Recebimento
from financeiro.views import MESES
from leads.models import HistoricoLead
from programas.models import (
    Acompanhamento, ConsultaPrevista, CustoAcompanhamento, FaseModulacao, FotoEvolucao, KitPrevisto,
)
from prontuarios.forms import GravacaoConsultaForm
from prontuarios.models import Anamnese, AnamneseEvolucao, Documento

from .forms import AchadosPrimeiraConsultaForm, IniciarProtocoloForm, PacienteRapidoForm
from .models import HistoricoFechamento, Paciente

ABAS = [
    ("geral", "Visão geral"),
    ("anamnese", "Anamnese"),
    ("evolucao", "Evolução"),
    ("modulacao", "Modulação"),
    ("feedbacks", "Feedbacks"),
    ("consultas", "Consultas"),
    ("fotos", "Fotos"),
    ("documentos", "Exames/Documentos"),
    ("gravacoes", "Gravações de consulta"),
    ("produtos", "Produtos"),
    ("financeiro", "Financeiro"),
    ("historico", "Histórico"),
]
ABAS_PRONTAS = {
    "geral", "anamnese", "evolucao", "modulacao", "feedbacks", "consultas", "fotos",
    "documentos", "gravacoes", "produtos", "financeiro", "historico",
}


# Cada linha do "Resumo visual": chave interna, como calcular a partir de um
# RegistroEvolucao (com inversão quando o campo mede o problema, não o
# bem-estar — ex.: digestao_media mede desconforto, quanto maior pior),
# o campo de satisfação correspondente na anamnese (usado só no ponto
# "Anamnese", o baseline) e a cor da linha no gráfico.
METRICAS_GRAFICO = [
    ("energia", lambda r: r.energia_media, "satisfacao_energia", "#7c5cbf"),
    ("sono", lambda r: r.qualidade_sono, "satisfacao_sono", "#3f9c6d"),
    ("conforto_digestivo", lambda r: None if r.digestao_media is None else 10 - r.digestao_media, "satisfacao_intestino", "#d1a12e"),
    ("pele", lambda r: r.estado_pele, "satisfacao_pele", "#d16b9e"),
    ("emocional", lambda r: r.equilibrio_emocional, "satisfacao_emocional", "#4a90d9"),
    ("hormonal", lambda r: r.equilibrio_hormonal, "satisfacao_hormonal", "#e0793c"),
    ("disposicao", lambda r: r.disposicao_geral, "satisfacao_figado", "#2fa89a"),
]


def _grafico_evolucao(registros, anamnese=None, largura=640, altura=170, margem_esquerda=30, margem=16, margem_baixo=22):
    """
    Coordenadas SVG já prontas pra desenhar as linhas do resumo visual da
    aba Evolução (ver `METRICAS_GRAFICO`) — `registros` deve vir em ordem
    cronológica (mais antigo primeiro).

    Cada data entra no eixo X assim que tiver PELO MENOS UMA das métricas
    calculável, e cada linha só desenha vértice nas datas em que a métrica
    dela específica está disponível — pulando o resto. Isso é de propósito:
    exigir todas as métricas de uma vez faria qualquer check-in antigo
    (de antes de uma métrica nova existir, ou qualquer dia em que a
    paciente pulou uma seção) sumir do gráfico inteiro, não só da linha
    daquela métrica.

    Todas as linhas usam a mesma convenção — quanto mais alto, melhor —,
    por isso `digestao_media` (que mede desconforto: quanto maior, pior)
    entra invertida (10 - valor) como "conforto". Sem isso a linha de
    digestão subiria quando a paciente piorasse, o que é o oposto do que as
    outras linhas mostram.

    Quando `anamnese` tem pelo menos uma nota de satisfação preenchida, ela
    entra como primeiro ponto ("Anamnese", antes de qualquer check-in) —
    dá pra comparar o relato da primeira consulta com a evolução depois
    (só nas linhas cuja nota ela realmente tem). É uma aproximação: a
    anamnese pergunta satisfação (0 a 10) com cada tema, não exatamente a
    mesma métrica calculada do check-in diário — mas segue a mesma escala e
    a mesma convenção (quanto mais alto, melhor), e cada campo de
    satisfação é o mais próximo que a anamnese já tinha do que o check-in
    mede.

    Além das linhas, monta um eixo Y (0 a 10, a régua pedida pra dar
    referência de escala) e um eixo X com a data de cada ponto — esse
    último só quando há poucos pontos, pra não amontoar texto quando o
    histórico tiver muitos check-ins (nesse caso a legenda de período
    embaixo do gráfico já cobre o intervalo).
    """
    pontos = []
    if anamnese is not None:
        valores_anamnese = {
            chave: getattr(anamnese, campo_satisfacao) for chave, _, campo_satisfacao, _ in METRICAS_GRAFICO
        }
        if any(v is not None for v in valores_anamnese.values()):
            pontos.append({"data": anamnese.criado_em, "rotulo": "Anamnese", "valores": valores_anamnese})

    for r in registros:
        valores = {chave: calcular(r) for chave, calcular, _, _ in METRICAS_GRAFICO}
        if any(v is not None for v in valores.values()):
            pontos.append({"data": r.criado_em, "rotulo": None, "valores": valores})

    largura_util = largura - margem_esquerda - margem
    altura_util = altura - 2 * margem - margem_baixo
    n = len(pontos)

    def x_de(i):
        return margem_esquerda if n <= 1 else margem_esquerda + largura_util * i / (n - 1)

    def y_de(valor):
        return margem + altura_util * (1 - valor / 10)

    def linha(chave):
        partes = []
        for i, p in enumerate(pontos):
            valor = p["valores"][chave]
            if valor is not None:
                partes.append(f"{x_de(i):.1f},{y_de(valor):.1f}")
        return " ".join(partes)

    # Formatadas como string (não como float) de propósito: template do
    # Django localiza número solto pro padrão pt-br (vírgula decimal), o
    # que quebraria a coordenada no SVG.
    eixo_y = [{"valor": v, "y": f"{y_de(v):.1f}"} for v in (0, 2, 4, 6, 8, 10)]
    eixo_x = (
        [
            {"data": p["data"], "rotulo": p["rotulo"], "x": f"{x_de(i):.1f}"}
            for i, p in enumerate(pontos)
        ]
        if n <= 6 else []
    )

    return {
        "pontos": pontos,
        "largura": largura,
        "altura": altura,
        "margem_esquerda": margem_esquerda,
        "eixo_y": eixo_y,
        "eixo_x": eixo_x,
        "linhas": [
            {"cor": cor, "points": linha(chave)}
            for chave, _, _, cor in METRICAS_GRAFICO
        ],
    }


def _financeiro_do_acompanhamento(acompanhamento):
    """
    Resumo financeiro do programa: recebido soma os recebimentos de verdade
    (não só pagamentos já 100% quitados), pra não esconder entradas parciais —
    mesmo bug já corrigido no relatório geral do Financeiro (financeiro/views.py).
    """
    recebido = Recebimento.objects.filter(
        pagamento__acompanhamento=acompanhamento
    ).aggregate(t=Sum("valor"))["t"] or 0
    total_custos = CustoAcompanhamento.objects.filter(
        acompanhamento=acompanhamento
    ).aggregate(t=Sum("valor"))["t"] or 0
    valor_vendido = acompanhamento.valor_contratado - acompanhamento.desconto
    return {
        "valor_vendido": valor_vendido,
        "recebido": recebido,
        "a_receber": valor_vendido - recebido,
        "total_custos": total_custos,
        "resultado": recebido - total_custos,
    }


@login_required
def lista(request):
    org = organizacao_do_usuario(request)
    busca = request.GET.get("q", "").strip()
    pacientes = Paciente.objects.filter(organizacao=org, ativo=True).annotate(
        tem_acompanhamento_ativo=Exists(
            Acompanhamento.objects.filter(paciente=OuterRef("pk"), status__in=Acompanhamento.STATUS_ATIVOS)
        )
    ).order_by("-tem_acompanhamento_ativo", "nome")
    if busca:
        pacientes = pacientes.filter(Q(nome__icontains=busca) | Q(telefone__icontains=busca))
    form_rapido = PacienteRapidoForm(initial={"nome": busca} if busca and not pacientes else None)
    return render(request, "pacientes/lista.html", {
        "pacientes": pacientes, "busca": busca, "form_rapido": form_rapido,
        "usuario_e_administrador": usuario_e_administrador(request),
    })


@login_required
@modulo_ativo_obrigatorio("modulo_programas_ativo", "PAP (Protocolo de Acompanhamento Personalizado)")
def fechamentos_por_mes(request):
    """
    Pacientes que fecharam tratamento, agrupadas pelo mês em que o
    acompanhamento começou — não por ordem alfabética (ver "lista" acima).
    Pensada pro operacional de turma: acompanhar consulta e principalmente
    envio de kit de cada uma, sem precisar abrir ficha por ficha nem
    lembrar o nome de quem fechou em cada mês.
    """
    org = organizacao_do_usuario(request)
    acompanhamentos = (
        Acompanhamento.objects.filter(organizacao=org)
        .exclude(status=Acompanhamento.Status.CANCELADO)
        .select_related("paciente", "programa")
        .prefetch_related("kits_previstos")
        .order_by("data_inicio", "paciente__nome")
    )

    # Dentro do mês, ordem cronológica (quem fechou primeiro aparece
    # primeiro — é quem precisa de kit enviado há mais tempo), mas os meses
    # em si aparecem do mais recente pro mais antigo (ver sorted abaixo).
    grupos_por_mes = {}
    for acompanhamento in acompanhamentos:
        chave = (acompanhamento.data_inicio.year, acompanhamento.data_inicio.month)
        grupos_por_mes.setdefault(chave, []).append(acompanhamento)

    nomes_meses = dict(MESES)
    grupos = [
        {"ano": ano, "mes": mes, "rotulo": f"{nomes_meses[mes]}/{ano}", "acompanhamentos": lista}
        for (ano, mes), lista in sorted(grupos_por_mes.items(), reverse=True)
    ]
    return render(request, "pacientes/fechamentos_por_mes.html", {"grupos": grupos})


@login_required
def criar(request):
    org = organizacao_do_usuario(request)
    if request.method == "POST":
        form_rapido = PacienteRapidoForm(request.POST)
        if form_rapido.is_valid():
            paciente = form_rapido.save(commit=False)
            paciente.organizacao = org
            paciente.save()
            messages.success(request, f"Paciente \"{paciente.nome}\" cadastrada.")
            return redirect("pacientes:ficha", pk=paciente.pk)
        messages.error(request, "Não deu pra cadastrar — confira o formulário.")
        busca = request.POST.get("nome", "")
        pacientes = Paciente.objects.filter(organizacao=org, ativo=True).annotate(
            tem_acompanhamento_ativo=Exists(
                Acompanhamento.objects.filter(paciente=OuterRef("pk"), status__in=Acompanhamento.STATUS_ATIVOS)
            )
        ).order_by("-tem_acompanhamento_ativo", "nome")
        if busca:
            pacientes = pacientes.filter(Q(nome__icontains=busca) | Q(telefone__icontains=busca))
        return render(request, "pacientes/lista.html", {
            "pacientes": pacientes, "busca": busca, "form_rapido": form_rapido,
            "usuario_e_administrador": usuario_e_administrador(request),
        })
    return redirect("pacientes:lista")


@login_required
@require_POST
def criar_rapido_json(request):
    """
    Cadastro rápido de paciente por AJAX, sem sair da tela onde a pessoa
    estava (ex.: no meio de registrar uma venda de produto pra uma paciente
    antiga que ainda não tinha cadastro no sistema). Mesmo form enxuto da
    tela de lista — nome, telefone, cidade.
    """
    org = organizacao_do_usuario(request)
    form = PacienteRapidoForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"ok": False, "errors": form.errors.get_json_data()}, status=400)
    paciente = form.save(commit=False)
    paciente.organizacao = org
    paciente.save()
    return JsonResponse({"ok": True, "id": paciente.pk, "nome": paciente.nome})


@login_required
@require_POST
def excluir(request, pk):
    """
    Exclui a paciente definitivamente — a única coisa que nunca é apagada
    junto é dinheiro que já entrou de verdade (Recebimento) e consultas
    registradas na Agenda (histórico de horários, mexe com a agenda dos
    profissionais). Tudo o mais que só pertence a essa paciente —
    acompanhamento/programa (com tudo que ele gerou: consultas previstas,
    kits, modulação, fotos), anamnese, check-ins de evolução, atendimentos
    de prontuário sem consulta vinculada e documentos — é apagado junto,
    sem exigir nenhuma limpeza manual antes. Pagamentos pendentes (sem
    nenhum recebimento) também são cancelados junto, já que nada chegou a
    entrar no caixa por eles.
    """
    org = organizacao_do_usuario(request)
    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem excluir pacientes.")
        return redirect("pacientes:ficha", pk=pk)
    paciente = get_object_or_404(Paciente, organizacao=org, pk=pk)

    bloqueios = []
    if paciente.consultas.exists():
        bloqueios.append("consultas registradas na agenda")
    if Recebimento.objects.filter(pagamento__paciente=paciente).exists():
        bloqueios.append("pagamentos com dinheiro já recebido")

    if bloqueios:
        messages.error(
            request,
            f'Não dá pra excluir "{paciente.nome}" — ela já tem {", ".join(bloqueios)}. '
            'Se for um cadastro duplicado (mesma pessoa em duas fichas), use '
            '"Mesclar com paciente duplicada" na ficha dela.',
        )
        return redirect("pacientes:ficha", pk=paciente.pk)

    tinha_acompanhamento = paciente.acompanhamentos.exists()
    Acompanhamento.objects.filter(paciente=paciente).delete()
    Anamnese.objects.filter(paciente=paciente).delete()
    paciente.registros_evolucao.all().delete()
    paciente.atendimentos.all().delete()
    paciente.documentos.all().delete()
    valor_cancelado = Pagamento.objects.filter(paciente=paciente).aggregate(total=Sum("valor"))["total"] or 0
    Pagamento.objects.filter(paciente=paciente).delete()
    nome = paciente.nome
    paciente.delete()
    if valor_cancelado:
        extra = " (inclusive o programa/acompanhamento que ela tinha)" if tinha_acompanhamento else ""
        messages.success(
            request,
            f'"{nome}" foi excluída{extra} — e R$ {valor_cancelado:.2f} que estavam pendentes saíram do sistema junto.',
        )
    elif tinha_acompanhamento:
        messages.success(request, f'"{nome}" foi excluída, junto com o programa/acompanhamento que ela tinha.')
    else:
        messages.success(request, f'"{nome}" foi excluída.')
    return redirect("pacientes:lista")


@login_required
def mesclar_selecionar(request, pk):
    """Passo 1 de mesclar pacientes duplicadas: escolher qual é a outra ficha."""
    org = organizacao_do_usuario(request)
    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem mesclar pacientes.")
        return redirect("pacientes:ficha", pk=pk)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)
    busca = request.GET.get("q", "").strip()
    candidatas = Paciente.objects.none()
    if busca:
        candidatas = Paciente.objects.filter(organizacao=org).exclude(pk=paciente.pk).filter(
            Q(nome__icontains=busca) | Q(telefone__icontains=busca)
        ).order_by("nome")
    return render(request, "pacientes/mesclar_selecionar.html", {
        "paciente": paciente, "busca": busca, "candidatas": candidatas,
    })


def _resumo_registros_paciente(paciente):
    return {
        "consultas": paciente.consultas.count(),
        "pagamentos": paciente.pagamentos.count(),
        "leads": paciente.leads.count(),
        "acompanhamentos": paciente.acompanhamentos.count(),
        "atendimentos": paciente.atendimentos.count(),
        "checkins": paciente.registros_evolucao.count(),
        "documentos": paciente.documentos.count(),
        "tem_anamnese": hasattr(paciente, "anamnese"),
    }


@login_required
def mesclar_confirmar(request, pk, duplicada_pk):
    """Passo 2 de mesclar pacientes duplicadas: preview lado a lado e confirmação."""
    org = organizacao_do_usuario(request)
    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem mesclar pacientes.")
        return redirect("pacientes:ficha", pk=pk)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)
    duplicada = get_object_or_404(Paciente, pk=duplicada_pk, organizacao=org)

    if request.method == "POST":
        nome_final = request.POST.get("nome_final", "").strip() or paciente.nome
        try:
            Paciente.mesclar(paciente, duplicada, nome_final=nome_final)
        except ValueError as erro:
            messages.error(request, str(erro))
            return redirect("pacientes:mesclar_confirmar", pk=paciente.pk, duplicada_pk=duplicada.pk)
        messages.success(
            request,
            f'"{duplicada.nome}" foi mesclada em "{nome_final}" — tudo junto numa ficha só agora.',
        )
        return redirect("pacientes:ficha", pk=paciente.pk)

    return render(request, "pacientes/mesclar_confirmar.html", {
        "paciente": paciente,
        "duplicada": duplicada,
        "resumo_paciente": _resumo_registros_paciente(paciente),
        "resumo_duplicada": _resumo_registros_paciente(duplicada),
        "conflito_anamnese": hasattr(paciente, "anamnese") and hasattr(duplicada, "anamnese"),
    })


@login_required
def ficha(request, pk):
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)
    acompanhamento = paciente.acompanhamento_atual

    abas = ABAS if org.modulo_gravacao_ia_ativo else [
        (slug, label) for slug, label in ABAS if slug != "gravacoes"
    ]

    aba = request.GET.get("aba", "geral")
    if aba not in dict(abas):
        aba = "geral"

    # Respostas do formulário/quiz de origem (ex.: Respondi) — vêm do(s)
    # lead(s) que deram origem a essa paciente, pra secretária não precisar
    # abrir a planilha pra conferir o que ela respondeu.
    dados_formulario_merge = {}
    respostas_formulario_manual = []
    for lead in paciente.leads.order_by("criado_em"):
        dados_formulario_merge.update(lead.dados_formulario)
        if lead.respostas_formulario_manual:
            respostas_formulario_manual.append(lead.respostas_formulario_manual)

    contexto = {
        "paciente": paciente,
        "dados_formulario": rotular_dados_formulario(dados_formulario_merge),
        "respostas_formulario_manual": "\n\n".join(respostas_formulario_manual),
        "acompanhamento": acompanhamento,
        "tem_algum_acompanhamento": paciente.acompanhamentos.exists(),
        "acompanhamentos_anteriores": paciente.acompanhamentos.exclude(
            pk=acompanhamento.pk if acompanhamento else None
        ).select_related("programa").order_by("-data_inicio"),
        "usuario_e_administrador": usuario_e_administrador(request),
        "abas": abas,
        "aba_atual": aba,
        "aba_pronta": aba in ABAS_PRONTAS,
        "jornada": acompanhamento.jornada() if acompanhamento else None,
        "alertas": acompanhamento.alertas() if acompanhamento else [],
        "historico_fechamento": paciente.historico_fechamento.select_related("responsavel"),
    }

    if aba == "geral":
        contexto["form_achados"] = AchadosPrimeiraConsultaForm(instance=paciente)
        contexto["link_checkin"] = getattr(paciente, "link_checkin", None)
        if contexto["link_checkin"]:
            contexto["link_checkin_url"] = request.build_absolute_uri(
                reverse("prontuarios:checkin_publico", args=[contexto["link_checkin"].token])
            )

    if acompanhamento and aba == "financeiro":
        pagamentos = Pagamento.objects.filter(acompanhamento=acompanhamento).order_by("-data_vencimento")
        custos = CustoAcompanhamento.objects.filter(acompanhamento=acompanhamento).order_by("-data")
        contexto.update({
            "pagamentos": pagamentos,
            "custos": custos,
            **_financeiro_do_acompanhamento(acompanhamento),
        })

    if aba == "anamnese":
        contexto["anamnese"] = Anamnese.objects.filter(paciente=paciente).first()
        contexto["link_anamnese_ativo"] = paciente.links_anamnese.filter(
            ativo=True, preenchido_em__isnull=True
        ).order_by("-criado_em").first()
        if contexto["link_anamnese_ativo"]:
            contexto["link_anamnese_url"] = request.build_absolute_uri(
                reverse("prontuarios:anamnese_publica", args=[contexto["link_anamnese_ativo"].token])
            )
        contexto["atendimentos"] = paciente.atendimentos.select_related("profissional").order_by("-data_hora")

        # Segunda anamnese (evolução pós-modulação) — mesmo padrão da
        # anamnese inicial, só que num link e registro separados.
        contexto["anamnese_evolucao"] = AnamneseEvolucao.objects.filter(paciente=paciente).first()
        contexto["link_anamnese_evolucao_ativo"] = paciente.links_anamnese_evolucao.filter(
            ativo=True, preenchido_em__isnull=True
        ).order_by("-criado_em").first()
        if contexto["link_anamnese_evolucao_ativo"]:
            contexto["link_anamnese_evolucao_url"] = request.build_absolute_uri(
                reverse(
                    "prontuarios:anamnese_evolucao_publica",
                    args=[contexto["link_anamnese_evolucao_ativo"].token],
                )
            )

    if aba == "evolucao":
        contexto["link_checkin"] = getattr(paciente, "link_checkin", None)
        if contexto["link_checkin"]:
            contexto["link_checkin_url"] = request.build_absolute_uri(
                reverse("prontuarios:checkin_publico", args=[contexto["link_checkin"].token])
            )
        registros = list(paciente.registros_evolucao.select_related("criado_por").order_by("-criado_em"))
        contexto["registros_evolucao"] = registros
        anamnese_da_paciente = Anamnese.objects.filter(paciente=paciente).first()
        contexto["grafico_evolucao"] = _grafico_evolucao(list(reversed(registros)), anamnese=anamnese_da_paciente)

    if acompanhamento and aba == "modulacao":
        contexto["modulacoes"] = acompanhamento.modulacoes.prefetch_related("fases").order_by("numero")
        contexto["resumo_evolucao"] = FaseModulacao.objects.filter(
            modulacao__acompanhamento=acompanhamento, status=FaseModulacao.Status.CONCLUIDA
        ).select_related("modulacao").order_by("modulacao__numero", "numero")

    if acompanhamento and aba == "feedbacks":
        contexto["feedbacks"] = acompanhamento.feedbacks.select_related("fase").order_by("-data_hora")

    if acompanhamento and aba == "fotos":
        fotos = list(acompanhamento.fotos.order_by("angulo", "momento", "-criado_em"))
        mais_recente_por_combo = {}
        for f in fotos:
            chave = (f.angulo, f.momento)
            if chave not in mais_recente_por_combo:
                mais_recente_por_combo[chave] = f
        contexto["grade_fotos"] = [
            {
                "angulo": angulo,
                "angulo_label": angulo_label,
                "colunas": [
                    {"momento": momento, "momento_label": momento_label, "foto": mais_recente_por_combo.get((angulo, momento))}
                    for momento, momento_label in FotoEvolucao.Momento.choices
                ],
            }
            for angulo, angulo_label in FotoEvolucao.Angulo.choices
        ]
        contexto["fotos_todas"] = fotos

    if aba == "documentos":
        contexto["documentos"] = paciente.documentos.order_by("-criado_em")

    if aba == "gravacoes":
        contexto["gravacoes"] = paciente.gravacoes_consulta.select_related("consulta").order_by("-data", "-criado_em")
        contexto["form_gravacao"] = GravacaoConsultaForm(paciente=paciente)

    if aba == "consultas":
        if acompanhamento:
            contexto["consultas_previstas"] = acompanhamento.consultas_previstas.select_related(
                "consulta__profissional", "consulta__tipo_consulta"
            ).order_by("numero")
        contexto["consultas_agenda"] = Consulta.objects.filter(
            organizacao=org, paciente=paciente
        ).exclude(status=Consulta.Status.CANCELADA).select_related(
            "profissional", "tipo_consulta"
        ).order_by("-data_hora")
        consulta_ja_vinculada = ConsultaPrevista.objects.exclude(consulta__isnull=True).values_list(
            "consulta_id", flat=True
        )
        contexto["consultas_para_vincular"] = Consulta.objects.filter(
            organizacao=org, paciente=paciente, status=Consulta.Status.REALIZADA,
        ).exclude(pk__in=consulta_ja_vinculada).order_by("-data_hora")

    if aba == "produtos":
        if acompanhamento:
            contexto["kits"] = acompanhamento.kits_previstos.prefetch_related("itens__produto").order_by("numero")
        contexto["compras_produtos"] = paciente.compras_produtos.prefetch_related(
            "itens__produto", "pagamentos"
        ).order_by("-data")

    if aba == "historico":
        eventos = []

        # Lado do lead: só os marcos (entrada e agendamento), não o log de
        # cada tentativa de contato da cadência — isso já vive na tela de Leads.
        for lead in paciente.leads.all():
            for h in lead.historico.filter(
                tipo__in=[HistoricoLead.Tipo.ENTRADA, HistoricoLead.Tipo.AGENDAMENTO]
            ):
                eventos.append({"data": h.data_hora.date(), "texto": h.descricao})

        # Cobre todos os acompanhamentos já feitos por essa paciente, não só o
        # atual — se ela finalizou um programa e ainda não começou outro, a
        # linha do tempo continua mostrando a jornada completa.
        todos_acompanhamentos = list(paciente.acompanhamentos.all())
        for acomp in todos_acompanhamentos:
            eventos.append({
                "data": acomp.data_inicio,
                "texto": f"Início do acompanhamento — {acomp.programa.nome}",
            })
            if acomp.status_atualizado_em and acomp.status != Acompanhamento.Status.EM_ACOMPANHAMENTO:
                eventos.append({
                    "data": acomp.status_atualizado_em.date(),
                    "texto": f"Acompanhamento — {acomp.get_status_display()}",
                })
            for k in acomp.kits_previstos.all():
                if k.status == k.Status.ENVIADO and k.data_envio:
                    eventos.append({"data": k.data_envio, "texto": f"Kit {k.numero} enviado"})
            for f in FaseModulacao.objects.filter(
                modulacao__acompanhamento=acomp, status=FaseModulacao.Status.CONCLUIDA
            ).select_related("modulacao"):
                eventos.append({
                    "data": f.avaliado_em.date(),
                    "texto": (
                        f"Fase {f.numero} da Modulação {f.modulacao.numero} concluída "
                        f"— {f.get_resultado_display()}"
                    ),
                })

        # Todas as consultas realizadas na Agenda — inclui a de diagnóstico e a
        # de venda (antes do programa existir), não só as previstas no programa.
        numero_por_consulta_id = {}
        for acomp in todos_acompanhamentos:
            numero_por_consulta_id.update({
                cp.consulta_id: cp.numero
                for cp in acomp.consultas_previstas.all()
                if cp.consulta_id
            })
        consultas_realizadas = Consulta.objects.filter(
            organizacao=org, paciente=paciente, status=Consulta.Status.REALIZADA
        ).select_related("tipo_consulta")
        for c in consultas_realizadas:
            if c.pk in numero_por_consulta_id:
                texto = f"Consulta {numero_por_consulta_id[c.pk]} do programa realizada"
            else:
                texto = f"Consulta ({c.tipo_consulta}) realizada"
            eventos.append({"data": c.data_hora.date(), "texto": texto})

        contexto["eventos"] = sorted(eventos, key=lambda e: e["data"])

    if acompanhamento and aba == "geral":
        contexto.update(_financeiro_do_acompanhamento(acompanhamento))

    return render(request, "pacientes/ficha.html", contexto)


@login_required
@require_POST
def achados_editar(request, pk):
    """Salva os achados da primeira consulta — texto que a paciente vê no link dela, separado da anamnese."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)
    form = AchadosPrimeiraConsultaForm(request.POST, instance=paciente)
    if form.is_valid():
        form.save()
        messages.success(request, "Achados da primeira consulta salvos.")
    else:
        messages.error(request, "Não deu pra salvar — confira o texto.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=geral")


@login_required
@modulo_ativo_obrigatorio("modulo_programas_ativo", "PAP (Protocolo de Acompanhamento Personalizado)")
def iniciar_protocolo(request, pk):
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)

    if request.method == "POST":
        form = IniciarProtocoloForm(request.POST, organizacao=org)
        if form.is_valid():
            ja_paga = form.cleaned_data["ja_paga_em_outro_lancamento"]
            acompanhamento = Acompanhamento.iniciar(
                paciente=paciente,
                programa=form.cleaned_data["programa"],
                data_inicio=form.cleaned_data["data_inicio"],
                valor_contratado=form.cleaned_data["valor_contratado"],
                desconto=form.cleaned_data["desconto"] or 0,
                forma_pagamento=form.cleaned_data["forma_pagamento"],
                observacoes=form.cleaned_data["observacoes"],
                gerar_cobranca=not ja_paga,
            )
            valor_recebido = form.cleaned_data.get("valor_recebido_agora")
            if valor_recebido and not ja_paga:
                pagamento = acompanhamento.pagamentos.exclude(status=Pagamento.Status.CANCELADO).first()
                Recebimento.objects.create(
                    organizacao=org, pagamento=pagamento, valor=valor_recebido,
                    forma_pagamento=form.cleaned_data["forma_recebimento"],
                    parcelas=form.cleaned_data.get("parcelas_cartao") or 1,
                    data=form.cleaned_data["data_inicio"],
                )
            if ja_paga:
                messages.success(
                    request,
                    "Protocolo iniciado, sem gerar cobrança nova. Pra ligar o pagamento que já existe a "
                    "esse tratamento, vá no lançamento dela no Financeiro e escolha esse programa em "
                    "\"Tratamento/programa vinculado\".",
                )
            else:
                messages.success(request, "Protocolo de acompanhamento iniciado.")
            return redirect("pacientes:ficha", pk=paciente.pk)
    else:
        # Sem isso o campo de data começa em branco — fácil de digitar/
        # selecionar o dia errado sem perceber, e aí o fechamento de hoje
        # silenciosamente não entra na contagem do mês certo no CRM de
        # fechamento nem no relatório do Financeiro.
        form = IniciarProtocoloForm(organizacao=org, initial={"data_inicio": timezone.localdate()})

    return render(request, "pacientes/iniciar_protocolo.html", {"paciente": paciente, "form": form})


@login_required
@modulo_ativo_obrigatorio("modulo_programas_ativo", "PAP (Protocolo de Acompanhamento Personalizado)")
@require_POST
def descartar_fechamento(request, pk):
    """Marca que a paciente decidiu não continuar após a consulta — tira ela da fila de fechamento."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)
    motivo = request.POST.get("motivo", "").strip()
    paciente.fechamento_descartado_em = timezone.now()
    paciente.fechamento_descartado_motivo = motivo
    paciente.save(update_fields=["fechamento_descartado_em", "fechamento_descartado_motivo", "atualizado_em"])
    HistoricoFechamento.objects.create(
        paciente=paciente, tipo=HistoricoFechamento.Tipo.PERDA, motivo=motivo,
        responsavel=request.user if request.user.is_authenticated else None,
    )
    messages.success(request, "Marcado — essa paciente não aparece mais na fila de fechamento.")
    proximo = request.POST.get("proximo")
    if proximo and url_has_allowed_host_and_scheme(proximo, allowed_hosts={request.get_host()}):
        return redirect(proximo)
    return redirect("pacientes:ficha", pk=paciente.pk)


@login_required
@modulo_ativo_obrigatorio("modulo_programas_ativo", "PAP (Protocolo de Acompanhamento Personalizado)")
@require_POST
def reabrir_fechamento(request, pk):
    """Desfaz o 'não vai continuar' — a paciente volta a aparecer na fila de fechamento."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)
    paciente.fechamento_descartado_em = None
    paciente.fechamento_descartado_motivo = ""
    paciente.save(update_fields=["fechamento_descartado_em", "fechamento_descartado_motivo", "atualizado_em"])
    HistoricoFechamento.objects.create(
        paciente=paciente, tipo=HistoricoFechamento.Tipo.REABERTURA,
        responsavel=request.user if request.user.is_authenticated else None,
    )
    messages.success(request, "Paciente voltou pra fila de fechamento.")
    return redirect("pacientes:ficha", pk=paciente.pk)


@login_required
@modulo_ativo_obrigatorio("modulo_programas_ativo", "PAP (Protocolo de Acompanhamento Personalizado)")
@require_POST
def salvar_oferta_consulta(request, pk):
    """Anotação rápida de quem atendeu: o que foi ofertado na consulta de diagnóstico — ajuda a planejar uma ação de retomada pra quem ainda não decidiu."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=pk, organizacao=org)
    paciente.oferta_consulta_diagnostico = request.POST.get("oferta_consulta_diagnostico", "").strip()
    paciente.save(update_fields=["oferta_consulta_diagnostico", "atualizado_em"])
    messages.success(request, f"Anotação de {paciente.nome} salva.")
    proximo = request.POST.get("proximo")
    if proximo and url_has_allowed_host_and_scheme(proximo, allowed_hosts={request.get_host()}):
        return redirect(proximo)
    return redirect("pacientes:crm_fechamento")


@login_required
@modulo_ativo_obrigatorio("modulo_programas_ativo", "PAP (Protocolo de Acompanhamento Personalizado)")
@require_POST
def salvar_limite_fila_fechamento(request):
    """Admin ajusta a partir de quantas pessoas na fila de fechamento o CRM de fechamento mostra um aviso."""
    org = organizacao_do_usuario(request)
    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem alterar esse ajuste.")
        return redirect("pacientes:crm_fechamento")
    try:
        limite = int(request.POST.get("limite_fila_fechamento", "0"))
    except ValueError:
        limite = 0
    if limite > 0:
        org.limite_fila_fechamento = limite
        org.save(update_fields=["limite_fila_fechamento"])
        messages.success(request, "Aviso da fila de fechamento atualizado.")
    else:
        messages.error(request, "Valor inválido.")
    return redirect("pacientes:crm_fechamento")


@login_required
@modulo_ativo_obrigatorio("modulo_programas_ativo", "PAP (Protocolo de Acompanhamento Personalizado)")
def crm_fechamento(request):
    """
    CRM separado do de leads: acompanha só quem já passou pela consulta de
    diagnóstico com o Fábio e ainda não fechou nem foi marcada como perdida
    — e mostra, mês a mês, quantas pessoas a clínica está conseguindo
    fechar contra quantas está perdendo, pra medir a taxa de conversão do
    follow-up (não só listar quem falta chamar).
    """
    org = organizacao_do_usuario(request)
    hoje = timezone.localdate()

    try:
        ano = int(request.GET.get("ano", hoje.year))
    except ValueError:
        ano = hoje.year
    try:
        mes = int(request.GET.get("mes", hoje.month))
    except ValueError:
        mes = hoje.month
    if mes < 1 or mes > 12:
        mes = hoje.month

    ultimo_dia = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim = datetime.date(ano, mes, ultimo_dia)
    inicio_dt = timezone.make_aware(datetime.datetime.combine(data_inicio, datetime.time.min))
    fim_dt = timezone.make_aware(datetime.datetime.combine(data_fim, datetime.time.max))

    pacientes_candidatas = Paciente.objects.filter(
        organizacao=org,
        consultas__status=Consulta.Status.REALIZADA,
        consultas__tipo_consulta__conta_para_fechamento=True,
        fechamento_descartado_em__isnull=True,
    ).exclude(
        acompanhamentos__status__in=Acompanhamento.STATUS_ATIVOS
    ).distinct()
    fila = []
    for paciente in pacientes_candidatas:
        ultima_consulta = paciente.consultas.filter(
            status=Consulta.Status.REALIZADA, tipo_consulta__conta_para_fechamento=True
        ).select_related("profissional", "tipo_consulta").order_by("-data_hora").first()
        if ultima_consulta:
            fila.append({"paciente": paciente, "consulta": ultima_consulta})
    fila.sort(key=lambda item: item["consulta"].data_hora, reverse=True)

    consultas_mes_qs = Consulta.objects.filter(
        organizacao=org, status=Consulta.Status.REALIZADA, tipo_consulta__conta_para_fechamento=True,
        data_hora__gte=inicio_dt, data_hora__lte=fim_dt,
    ).select_related("paciente", "profissional", "tipo_consulta").order_by("-data_hora")
    consultas_no_mes = consultas_mes_qs.count()
    lista_consultas_mes = list(consultas_mes_qs[:100])
    contagem_por_paciente = Counter(c.paciente_id for c in lista_consultas_mes)
    for c in lista_consultas_mes:
        c.possivel_duplicada = contagem_por_paciente[c.paciente_id] > 1
    fechados_qs = Acompanhamento.objects.filter(
        organizacao=org, data_inicio__gte=data_inicio, data_inicio__lte=data_fim,
    ).exclude(status=Acompanhamento.Status.CANCELADO).select_related("paciente", "programa").order_by("-data_inicio")
    fechados_no_mes = fechados_qs.count()
    perdidos_qs = HistoricoFechamento.objects.filter(
        paciente__organizacao=org, tipo=HistoricoFechamento.Tipo.PERDA,
        data_hora__gte=inicio_dt, data_hora__lte=fim_dt,
    ).select_related("paciente", "responsavel").order_by("-data_hora")
    perdidos_no_mes = perdidos_qs.count()

    total_decisoes = fechados_no_mes + perdidos_no_mes
    taxa_conversao = round(fechados_no_mes / total_decisoes * 100) if total_decisoes else None
    # Métrica diferente da de cima: aqui a base é TODA consulta de diagnóstico
    # realizada no mês (inclui quem ainda está na fila, esperando decisão),
    # não só quem já foi fechado ou perdido — dá o "quantas consultas viraram
    # venda" que a Cláudia espera bater com o controle manual dela.
    taxa_conversao_consultas = round(fechados_no_mes / consultas_no_mes * 100) if consultas_no_mes else None

    contexto = {
        "ano": ano,
        "mes": mes,
        "mes_nome": dict(MESES)[mes],
        "meses": MESES,
        "anos": range(hoje.year - 3, hoje.year + 2),
        "fila_fechamento": fila,
        "total_fila_fechamento": len(fila),
        "limite_fila_fechamento": org.limite_fila_fechamento,
        "fila_atingiu_limite": len(fila) >= org.limite_fila_fechamento,
        "usuario_e_administrador": usuario_e_administrador(request),
        "consultas_no_mes": consultas_no_mes,
        "fechados_no_mes": fechados_no_mes,
        "perdidos_no_mes": perdidos_no_mes,
        "taxa_conversao": taxa_conversao,
        "taxa_conversao_consultas": taxa_conversao_consultas,
        "lista_perdidos": perdidos_qs[:50],
        "lista_fechados": fechados_qs[:50],
        "lista_consultas_mes": lista_consultas_mes,
    }
    return render(request, "pacientes/crm_fechamento.html", contexto)
