import calendar
import datetime
import json
from decimal import Decimal
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from agenda.models import Consulta
from contas.models import Usuario
from contas.utils import modulo_ativo_obrigatorio, organizacao_do_usuario, rotular_dados_formulario
from financeiro.models import Pagamento, Recebimento
from financeiro.views import MESES
from pacientes.models import Paciente
from programas.models import Acompanhamento

from .forms import (
    AgendarConsultaForm, EditarLeadForm, EnviarWhatsAppForm, NovoLeadForm, OrigemForm,
    PausarCadenciaForm, PerderLeadForm, RegistrarLigacaoForm,
    RegistroSocialSellingForm, ResultadoContatoForm,
)
from .models import (
    HistoricoLead, Lead, MensagemModelo, Origem, PausaLead,
    RegistroSocialSelling, WebhookImportacao,
)
from .services_marketing import PlanilhaCampanhasIndisponivel, buscar_linhas_campanhas

MENSAGENS_PADRAO = {
    MensagemModelo.Etapa.CONTATO_1: (
        "Oi, {nome}! Vi que você entrou em contato buscando informações sobre "
        "o nosso acompanhamento para melasma. Quando conseguir, me responde "
        "por aqui que eu te explico direitinho. ❤️"
    ),
    MensagemModelo.Etapa.CONTATO_2: (
        "Oi, {nome}! Passando novamente por aqui porque talvez ontem você não "
        "tenha conseguido me responder. Vi que você entrou em contato buscando "
        "informações sobre o nosso acompanhamento para melasma e queria "
        "entender um pouquinho melhor o seu caso. Quando conseguir, me "
        "responde por aqui. ❤️"
    ),
    MensagemModelo.Etapa.CONTATO_3: (
        "Oi, {nome}! Separei um caso parecido com o seu para você ver os "
        "resultados do nosso acompanhamento. Dá uma olhada e me conta o que "
        "achou! ❤️"
    ),
    MensagemModelo.Etapa.CONTATO_4: (
        "Oi, {nome}! Como não tivemos retorno nas nossas últimas tentativas de "
        "contato, vou encerrar seu atendimento por aqui para não ficar te "
        "incomodando.\n\nSe em algum momento você quiser entender melhor o que "
        "pode estar acontecendo com o seu melasma e conhecer nosso "
        "acompanhamento, pode nos chamar novamente. Estaremos à disposição. ❤️"
    ),
}


def _leads_do_usuario(request):
    org = organizacao_do_usuario(request)
    return Lead.objects.filter(organizacao=org), org


def _renderizar_kanban(request, *, apenas_quadro_proprio, titulo_pagina, url_board_name):
    """
    Monta o board (kanban + abas Pausados/Agendados/Sem resposta/Perdidos)
    pra uma organização. Usado tanto pelo CRM de leads principal quanto pelo
    quadro separado de origens marcadas como "quadro próprio" (ver
    Origem.quadro_proprio) — ex.: social selling do Instagram, que não deve
    aparecer misturado com o funil de quem agenda consulta. Os dois nunca se
    sobrepõem: uma origem com quadro próprio some do board principal e só
    aparece no dela.
    """
    leads_qs, org = _leads_do_usuario(request)
    leads_qs = (
        leads_qs.filter(origem__quadro_proprio=True) if apenas_quadro_proprio
        else leads_qs.exclude(origem__quadro_proprio=True)
    )
    filtro = request.GET.get("filtro")
    origens = Origem.objects.filter(organizacao=org, ativo=True, quadro_proprio=apenas_quadro_proprio)

    # Filtro por origem ("funil") e por período de entrada — pra quem cuida
    # de tráfego conseguir ver só as leads de uma campanha/canal específico
    # num intervalo de datas (ex.: quantas leads do Quiz agendaram no mês),
    # sem precisar vasculhar o board inteiro. Vale tanto pro board principal
    # quanto pras abas (Agendados, Perdidos etc.) — filtra a mesma origem e
    # período nos dois, senão dava pra ver as leads mas não quantas delas
    # realmente agendaram.
    origem_selecionada = request.GET.get("origem") or ""
    data_inicio_filtro = request.GET.get("data_inicio") or ""
    data_fim_filtro = request.GET.get("data_fim") or ""
    data_inicio = None
    data_fim = None
    if data_inicio_filtro:
        try:
            data_inicio = datetime.date.fromisoformat(data_inicio_filtro)
        except ValueError:
            data_inicio_filtro = ""
    if data_fim_filtro:
        try:
            data_fim = datetime.date.fromisoformat(data_fim_filtro)
        except ValueError:
            data_fim_filtro = ""

    def _aplicar_filtros(queryset):
        if origem_selecionada:
            queryset = queryset.filter(origem_id=origem_selecionada)
        if data_inicio:
            queryset = queryset.filter(entrou_em__date__gte=data_inicio)
        if data_fim:
            queryset = queryset.filter(entrou_em__date__lte=data_fim)
        return queryset

    status_por_filtro = {
        "pausados": Lead.Status.PAUSADO,
        "agendados": Lead.Status.AGENDADA,
        "sem_resposta": Lead.Status.SEM_RESPOSTA,
        "perdidos": Lead.Status.PERDIDA,
    }
    if filtro in status_por_filtro:
        leads = _aplicar_filtros(
            leads_qs.filter(status=status_por_filtro[filtro])
        ).select_related("origem", "responsavel")
        return render(
            request, "leads/lista_filtrada.html",
            {
                "leads": leads, "filtro": filtro, "titulo": dict(
                    [("pausados", "Pausados"), ("agendados", "Agendados"),
                     ("sem_resposta", "Sem resposta"), ("perdidos", "Perdidos")]
                )[filtro],
                "origens": origens,
                "origem_selecionada": origem_selecionada,
                "data_inicio_filtro": data_inicio_filtro,
                "data_fim_filtro": data_fim_filtro,
                "titulo_pagina": titulo_pagina,
                "url_board_name": url_board_name,
            },
        )

    ativos = _aplicar_filtros(
        leads_qs.filter(status__in=[Lead.Status.PENDENTE, Lead.Status.EM_ANDAMENTO])
    ).select_related("origem", "responsavel")

    etapas_kanban = [e for e in Lead.Etapa.choices if e[0] != Lead.Etapa.CONCLUIDA]
    colunas = [(codigo, rotulo, []) for codigo, rotulo in etapas_kanban]
    colunas_por_codigo = {codigo: lista for codigo, _, lista in colunas}
    for lead in ativos:
        colunas_por_codigo[lead.etapa].append(lead)

    contadores = {
        chave: _aplicar_filtros(leads_qs.filter(status=status)).count()
        for chave, status in status_por_filtro.items()
    }

    # Dataset pra busca cruzando abas: todo lead da organização, com a aba
    # e a etapa já resolvidas em texto — a busca em si roda no navegador.
    aba_por_status = {
        Lead.Status.PENDENTE: "Cadência ativa",
        Lead.Status.EM_ANDAMENTO: "Cadência ativa",
        Lead.Status.PAUSADO: "Pausados",
        Lead.Status.AGENDADA: "Agendados",
        Lead.Status.SEM_RESPOSTA: "Sem resposta",
        Lead.Status.PERDIDA: "Perdidos",
    }
    etapa_por_codigo = dict(Lead.Etapa.choices)
    leads_busca = [
        {
            "id": lead.pk,
            "nome": lead.nome,
            "telefone": f"{lead.whatsapp} {lead.telefone}".strip(),
            "status": lead.status,
            "aba": aba_por_status.get(lead.status, ""),
            "etapa": etapa_por_codigo.get(lead.etapa, ""),
        }
        for lead in leads_qs.only("id", "nome", "whatsapp", "telefone", "status", "etapa")
    ]

    return render(
        request, "leads/kanban.html",
        {
            "colunas": colunas, "contadores": contadores, "origens": origens, "leads_busca": leads_busca,
            "origem_selecionada": origem_selecionada,
            "data_inicio_filtro": data_inicio_filtro,
            "data_fim_filtro": data_fim_filtro,
            "titulo_pagina": titulo_pagina,
            "url_board_name": url_board_name,
        },
    )


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def kanban(request):
    return _renderizar_kanban(
        request, apenas_quadro_proprio=False, titulo_pagina="CRM de leads", url_board_name="leads:kanban",
    )


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def kanban_social_selling(request):
    """
    Quadro separado só pra origens marcadas como "quadro próprio" (ver
    Origem.quadro_proprio) — ex.: a pessoa de social selling cuidando dos
    contatos do Instagram, sem misturar com o CRM de leads principal que a
    equipe de agendamento usa.
    """
    return _renderizar_kanban(
        request, apenas_quadro_proprio=True, titulo_pagina="CRM · Social Selling",
        url_board_name="leads:kanban_social_selling",
    )


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def origens_lista(request):
    """
    Lista as origens cadastradas — pra achar e editar uma já existente (ex.:
    marcar "tem quadro (CRM) separado" numa origem que já tem leads, sem
    precisar cadastrar uma nova e duplicar).
    """
    org = organizacao_do_usuario(request)
    origens = Origem.objects.filter(organizacao=org).order_by("nome")
    return render(request, "leads/origens_lista.html", {"origens": origens})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def origem_criar(request):
    """Cadastro de origem de lead (Indicação, Instagram...), livre pra qualquer usuária da organização."""
    org = organizacao_do_usuario(request)
    if request.method == "POST":
        form = OrigemForm(request.POST, organizacao=org)
        if form.is_valid():
            origem = form.save(commit=False)
            origem.organizacao = org
            origem.save()
            messages.success(request, "Origem cadastrada.")
            return redirect("leads:origens_lista")
    else:
        form = OrigemForm(organizacao=org)
    return render(request, "leads/origem_form.html", {"form": form})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def origem_editar(request, pk):
    """Corrige uma origem já cadastrada — ex.: marcar/desmarcar "tem quadro (CRM) separado"."""
    org = organizacao_do_usuario(request)
    origem = get_object_or_404(Origem, pk=pk, organizacao=org)
    if request.method == "POST":
        form = OrigemForm(request.POST, instance=origem, organizacao=org)
        if form.is_valid():
            form.save()
            messages.success(request, "Origem atualizada.")
            return redirect("leads:origens_lista")
    else:
        form = OrigemForm(instance=origem, organizacao=org)
    return render(request, "leads/origem_form.html", {"form": form, "origem": origem})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def criar_lead(request):
    """Cadastro rápido de lead direto no board (botão "+ Novo lead")."""
    org = organizacao_do_usuario(request)
    form = NovoLeadForm(request.POST, organizacao=org)
    if not form.is_valid():
        return JsonResponse({"ok": False, "errors": form.errors.get_json_data()}, status=400)

    lead = form.save(commit=False)
    lead.organizacao = org
    lead.status = Lead.Status.PENDENTE
    lead.etapa = Lead.Etapa.NOVO
    lead.save()
    lead.registrar_historico(HistoricoLead.Tipo.ENTRADA, "Lead cadastrada manualmente pelo board", request.user)

    html = render_to_string("leads/_lead_card.html", {"lead": lead}, request=request)
    return JsonResponse({"ok": True, "html": html, "etapa": lead.etapa})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def registrar_social_selling(request):
    """Salva (ou atualiza) o registro de social selling de hoje da pessoa logada."""
    org = organizacao_do_usuario(request)
    registro, _ = RegistroSocialSelling.objects.get_or_create(
        organizacao=org, usuario=request.user, data=timezone.localdate(),
    )
    form = RegistroSocialSellingForm(request.POST, instance=registro)
    if form.is_valid():
        form.save()
        messages.success(request, "Números de hoje atualizados.")
    else:
        messages.error(request, "Não deu pra salvar — confira os números.")
    return redirect("core:home")


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def painel_marketing(request):
    """
    Visão mensal de marketing e funil comercial pra gestora de tráfego.
    Investimento vem automaticamente da planilha de campanhas do Meta Ads
    (link configurado em Organizações → Marketing); leads, reuniões
    realizadas, vendas e valor são calculados a partir do que já existe no
    CRM de leads e no CRM de fechamento — não duplica lançamento nem corre
    o risco desses números baterem diferente do resto do sistema.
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

    ultimo_dia_mes = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim_mes = datetime.date(ano, mes, ultimo_dia_mes)
    data_fim = min(data_fim_mes, hoje)

    origens = list(Origem.objects.filter(organizacao=org, ativo=True).order_by("nome"))
    leads_por_origem_contagem = {
        row["origem_id"]: row["total"]
        for row in Lead.objects.filter(
            organizacao=org, entrou_em__date__gte=data_inicio, entrou_em__date__lte=data_fim,
        ).values("origem_id").annotate(total=Count("id"))
    }

    # "De onde vêm as leads": pra cada origem, quantas entraram no período e
    # quantas dessas mesmas leads já estão com consulta agendada — a taxa de
    # conversão que a gestora de tráfego precisa pra saber qual canal traz
    # gente que realmente agenda, não só quem preenche formulário.
    agendaram_por_origem = {
        row["origem_id"]: row["total"]
        for row in Lead.objects.filter(
            organizacao=org, entrou_em__date__gte=data_inicio, entrou_em__date__lte=data_fim,
            status=Lead.Status.AGENDADA,
        ).values("origem_id").annotate(total=Count("id"))
    }
    # Reuniões de fato realizadas, por origem da lead que originou a consulta
    # — usado na tabela "Por funil de campanha" (uma consulta agendada direto
    # na Agenda, sem lead vinculado, não entra em nenhuma origem, igual já
    # acontece com o resto do funil por origem).
    reunioes_por_origem = {
        row["lead__origem_id"]: row["total"]
        for row in Consulta.objects.filter(
            organizacao=org, status=Consulta.Status.REALIZADA, tipo_consulta__conta_para_fechamento=True,
            data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim, lead__isnull=False,
        ).values("lead__origem_id").annotate(total=Count("id"))
    }
    # Fechou = a paciente vinculada a essa lead tem um Acompanhamento (não
    # cancelado) cuja venda (data_inicio) caiu dentro do mês selecionado —
    # mesmo critério/mesmo período usado em "Vendas" mais abaixo nesta view,
    # pra bater exatamente com aquele número. Não usa a data de entrada da
    # lead no CRM: uma lead antiga que fechou agora conta como fechamento
    # deste mês, não do mês em que entrou.
    # Lista de verdade (não só a contagem) de quem fechou, por origem — pra
    # dar pra ver exatamente quais pacientes estão por trás do número, sem
    # precisar abrir uma lead de cada vez.
    pacientes_que_fecharam_no_mes = set(
        Acompanhamento.objects.filter(
            organizacao=org, data_inicio__gte=data_inicio, data_inicio__lte=data_fim_mes,
        ).exclude(status=Acompanhamento.Status.CANCELADO).values_list("paciente_id", flat=True)
    )
    leads_que_fecharam_por_origem = {}
    for lead in (
        Lead.objects.filter(
            organizacao=org, paciente_id__in=pacientes_que_fecharam_no_mes,
        ).select_related("paciente").distinct().order_by("nome")
    ):
        leads_que_fecharam_por_origem.setdefault(lead.origem_id, []).append(lead)

    origem_resumo = []
    for origem in origens:
        total_leads = leads_por_origem_contagem.get(origem.pk, 0)
        agendaram = agendaram_por_origem.get(origem.pk, 0)
        leads_fecharam = leads_que_fecharam_por_origem.get(origem.pk, [])
        fecharam = len(leads_fecharam)
        origem_resumo.append({
            "origem": origem,
            "leads": total_leads,
            "agendaram": agendaram,
            "taxa": (agendaram / total_leads * 100) if total_leads else None,
            "fecharam": fecharam,
            "taxa_fechamento": (fecharam / agendaram * 100) if agendaram else None,
            "leads_fecharam": leads_fecharam,
        })

    # Vendas/valor do mês inteiro. Usa data_fim_mes (o mês inteiro), não o
    # data_fim capado em "hoje" — um fechamento pode ter sido assinado hoje
    # com o protocolo pra começar daqui a uns dias, ainda dentro do mesmo
    # mês, e ele já conta como venda do mês mesmo que esse dia ainda não
    # tenha chegado (mesma regra de financeiro.views.totais_fechamentos_mes,
    # que também não capa em hoje).
    total_vendas = 0
    total_valor = Decimal("0.00")
    for acompanhamento in Acompanhamento.objects.filter(
        organizacao=org, data_inicio__gte=data_inicio, data_inicio__lte=data_fim_mes,
    ).exclude(status=Acompanhamento.Status.CANCELADO).prefetch_related("pagamentos"):
        # Mesma regra do relatório de fechamentos (financeiro.views.totais_fechamentos_mes):
        # o valor de verdade é o do pagamento vinculado, que pode ter sido corrigido
        # direto no Financeiro — valor_contratado só entra se não existir pagamento.
        pagamento = next(
            (p for p in acompanhamento.pagamentos.all() if p.status != Pagamento.Status.CANCELADO), None
        )
        valor_liquido = pagamento.valor if pagamento else (acompanhamento.valor_contratado - acompanhamento.desconto)
        total_vendas += 1
        total_valor += valor_liquido

    # Totais do funil inteiro (não só por origem) — soma por todas as chaves
    # dos dicionários de origem (incluindo origem desativada, que não aparece
    # na tabela por origem mas ainda conta no total geral de leads).
    total_leads_periodo = sum(leads_por_origem_contagem.values())
    total_agendaram = sum(agendaram_por_origem.values())
    total_fecharam = sum(len(v) for v in leads_que_fecharam_por_origem.values())
    total_reunioes = Consulta.objects.filter(
        organizacao=org, status=Consulta.Status.REALIZADA, tipo_consulta__conta_para_fechamento=True,
        data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim,
    ).count()

    totais = {
        "leads": total_leads_periodo,
        "leads_por_origem": [leads_por_origem_contagem.get(o.pk, 0) for o in origens],
        "agendaram": total_agendaram,
        "taxa_agendamento": (total_agendaram / total_leads_periodo * 100) if total_leads_periodo else None,
        "fecharam": total_fecharam,
        "taxa_fechamento": (total_fecharam / total_agendaram * 100) if total_agendaram else None,
        "reunioes": total_reunioes,
        # Essa é diferente da de cima: aqui a base é quem de fato compareceu à
        # consulta (reunião realizada), não quem só marcou — pra saber a taxa
        # de conversão real de quem sentou com a equipe pra fechamento.
        "taxa_fechamento_sobre_reunioes": (total_fecharam / total_reunioes * 100) if total_reunioes else None,
        "vendas": total_vendas,
        "valor": total_valor,
        "consultas_no_mes": Consulta.objects.filter(
            organizacao=org, data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim_mes,
        ).exclude(status=Consulta.Status.CANCELADA).exclude(reagendamentos__isnull=False).count(),
    }

    # Investimento e funil por campanha — vem da planilha de campanhas do
    # Meta Ads (link configurado em Organizações → Marketing), não é mais
    # lançado à mão. Cada campanha é associada a uma Origem pelo texto
    # configurado em Origem.padrao_campanha (o texto mais específico — mais
    # longo — vence quando mais de um bate no mesmo nome de campanha);
    # campanhas sem nenhuma origem configurada (ex.: campanhas de
    # engajamento/seguidores, que não captam lead) aparecem só com o
    # investimento, sem Leads/Agendamento/Reunião/Vendas.
    origens_com_padrao = sorted(
        (o for o in origens if o.padrao_campanha), key=lambda o: -len(o.padrao_campanha)
    )

    def origem_da_campanha(nome_campanha):
        nome_lower = nome_campanha.lower()
        for o in origens_com_padrao:
            if o.padrao_campanha.lower() in nome_lower:
                return o
        return None

    erro_planilha = None
    investimento_total = Decimal("0.00")
    investimento_por_campanha = {}
    objetivo_por_campanha = {}
    try:
        for linha in buscar_linhas_campanhas(org.planilha_campanhas_url, data_inicio, data_fim):
            investimento_total += linha["investimento"]
            investimento_por_campanha[linha["campanha"]] = (
                investimento_por_campanha.get(linha["campanha"], Decimal("0.00")) + linha["investimento"]
            )
            # Uma campanha pode mudar de nome de evento de resultado dia a dia,
            # mas o objetivo (OUTCOME_LEADS/TRAFFIC/ENGAGEMENT) é fixo por
            # campanha no Meta Ads — guarda o último valor visto, é o mesmo.
            if linha["objetivo"]:
                objetivo_por_campanha[linha["campanha"]] = linha["objetivo"]
    except PlanilhaCampanhasIndisponivel as exc:
        erro_planilha = str(exc)

    totais["investimento"] = investimento_total
    totais["custo_lead"] = (investimento_total / total_leads_periodo) if total_leads_periodo else None
    totais["custo_reuniao_agendada"] = (investimento_total / total_agendaram) if total_agendaram else None
    totais["custo_reuniao_realizada"] = (investimento_total / total_reunioes) if total_reunioes else None

    funil_campanhas = []
    for nome_campanha, investimento in sorted(investimento_por_campanha.items(), key=lambda item: -item[1]):
        # Só associa a uma Origem campanha com objetivo "captação de lead"
        # (OUTCOME_LEADS) de verdade — evita que uma campanha de outro
        # objetivo (ex.: engajamento/tráfego pra seguidores) bata sem querer
        # com o texto configurado só porque o nome contém a mesma palavra.
        origem = (
            origem_da_campanha(nome_campanha)
            if objetivo_por_campanha.get(nome_campanha) == "OUTCOME_LEADS" else None
        )
        if origem:
            leads_campanha = leads_por_origem_contagem.get(origem.pk, 0)
            agendamento_campanha = agendaram_por_origem.get(origem.pk, 0)
            reuniao_campanha = reunioes_por_origem.get(origem.pk, 0)
            vendas_campanha = len(leads_que_fecharam_por_origem.get(origem.pk, []))
        else:
            leads_campanha = agendamento_campanha = reuniao_campanha = vendas_campanha = None
        funil_campanhas.append({
            "campanha": nome_campanha,
            "origem": origem,
            "investimento": investimento,
            "leads": leads_campanha,
            "custo_lead": (investimento / leads_campanha) if leads_campanha else None,
            "agendamento": agendamento_campanha,
            "reuniao_realizada": reuniao_campanha,
            "vendas": vendas_campanha,
            "custo_venda": (investimento / vendas_campanha) if vendas_campanha else None,
        })

    # "Quem está agendando, por origem": todo agendamento passa por
    # Lead.marcar_agendada (CRM, arrastar no board ou direto na Agenda), que
    # sempre registra um HistoricoLead com quem fez — dá pra cruzar com a
    # origem do lead sem depender de ninguém preencher planilha à parte.
    contagem_agendamentos = {}
    responsaveis_ids = set()
    for row in (
        HistoricoLead.objects.filter(
            lead__organizacao=org, tipo=HistoricoLead.Tipo.AGENDAMENTO,
            data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim,
        )
        .values("responsavel_id", "lead__origem_id")
        .annotate(total=Count("id"))
    ):
        contagem_agendamentos[(row["responsavel_id"], row["lead__origem_id"])] = row["total"]
        responsaveis_ids.add(row["responsavel_id"])

    nomes_responsaveis = {
        u.pk: str(u) for u in Usuario.objects.filter(pk__in=[rid for rid in responsaveis_ids if rid])
    }
    matriz_quem_agendou = []
    for responsavel_id in sorted(responsaveis_ids, key=lambda rid: nomes_responsaveis.get(rid, "")):
        valores = [contagem_agendamentos.get((responsavel_id, o.pk), 0) for o in origens]
        matriz_quem_agendou.append({
            "nome": nomes_responsaveis.get(responsavel_id, "Sem responsável definido"),
            "valores": valores,
            "total": sum(valores),
        })

    # "Atividade da equipe no período" — chamados (WhatsApp/ligação) e
    # movimentações (mudança de status/etapa) são automáticos, direto do
    # histórico do CRM (mesmo cálculo da home, só que pro mês inteiro em vez
    # de só hoje); agendamentos reaproveita a contagem já feita acima.
    chamados_periodo = {
        row["responsavel_id"]: row["total"]
        for row in (
            HistoricoLead.objects.filter(
                lead__organizacao=org, responsavel__isnull=False,
                tipo__in=[HistoricoLead.Tipo.WHATSAPP, HistoricoLead.Tipo.LIGACAO],
                data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim,
            )
            .values("responsavel_id")
            .annotate(total=Count("lead_id", distinct=True))
        )
    }
    movimentacoes_periodo = {
        row["responsavel_id"]: row["total"]
        for row in (
            HistoricoLead.objects.filter(
                lead__organizacao=org, responsavel__isnull=False,
                tipo=HistoricoLead.Tipo.STATUS,
                data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim,
            )
            .values("responsavel_id")
            .annotate(total=Count("lead_id", distinct=True))
        )
    }
    agendamentos_por_pessoa = {
        responsavel_id: sum(
            contagem_agendamentos.get((responsavel_id, o.pk), 0) for o in origens
        )
        for responsavel_id in responsaveis_ids
    }
    todas_pessoas_ids = set(chamados_periodo) | set(movimentacoes_periodo) | responsaveis_ids
    nomes_atividade = {
        **nomes_responsaveis,
        **{
            u.pk: str(u)
            for u in Usuario.objects.filter(pk__in=[pid for pid in todas_pessoas_ids if pid])
        },
    }
    atividade_equipe = [
        {
            "nome": nomes_atividade.get(pid, "Sem responsável definido"),
            "chamados": chamados_periodo.get(pid, 0),
            "movimentacoes": movimentacoes_periodo.get(pid, 0),
            "agendamentos": agendamentos_por_pessoa.get(pid, 0),
        }
        for pid in sorted(todas_pessoas_ids, key=lambda pid: nomes_atividade.get(pid, ""))
    ]

    contexto = {
        "totais": totais,
        "origens": origens,
        "origem_resumo": origem_resumo,
        "matriz_quem_agendou": matriz_quem_agendou,
        "atividade_equipe": atividade_equipe,
        "funil_campanhas": funil_campanhas,
        "erro_planilha": erro_planilha,
        "ano": ano,
        "mes": mes,
        "mes_nome": dict(MESES)[mes],
        "meses": MESES,
        "anos": range(hoje.year - 3, hoje.year + 2),
    }
    return render(request, "leads/painel_marketing.html", contexto)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def relatorio_diario_sdr(request):
    """
    Dia a dia (não só o total do mês) de quanto cada pessoa da equipe fez de
    contato em cada etapa da cadência (1º a 4º contato), quantas leads
    responderam, quantas ficaram interessadas na consulta, quantas já
    receberam o valor e quantos agendamentos fecharam — direto do histórico
    do CRM, usando `HistoricoLead.etapa_no_momento` (a etapa da lead no
    instante exato de cada ação) pra não depender de texto livre.

    Cada contagem é de LEADS DIFERENTES, não de ações/mensagens — reenviar
    uma mensagem pro mesmo lead no mesmo dia e na mesma etapa conta como 1,
    não 2 (ver `Count("lead_id", distinct=True)` abaixo).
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

    try:
        pessoa_id = int(request.GET.get("pessoa") or 0) or None
    except ValueError:
        pessoa_id = None

    ultimo_dia_mes = calendar.monthrange(ano, mes)[1]

    try:
        dia = int(request.GET.get("dia") or 0) or None
    except ValueError:
        dia = None
    if dia is not None and not (1 <= dia <= ultimo_dia_mes):
        dia = None

    if dia is not None:
        data_inicio = data_fim = datetime.date(ano, mes, dia)
    else:
        data_inicio = datetime.date(ano, mes, 1)
        data_fim = min(datetime.date(ano, mes, ultimo_dia_mes), hoje)

    pessoas = Usuario.objects.filter(
        organizacao=org, papel=Usuario.Papel.COMERCIAL, is_active=True
    ).order_by("first_name", "username")

    # STATUS entra em todas as colunas (além de WHATSAPP/LIGACAO no 1º-4º
    # contato): sem isso, uma lead que a Mayara arrastou manualmente de uma
    # coluna pra outra (em vez de clicar em "Registrar ligação"/"Enviar
    # WhatsApp") não contava como atividade dela no 1º/2º/3º/4º contato,
    # mesmo ela tendo mexido na lead naquele dia.
    COLUNAS = [
        (
            "contato_1", "1º contato",
            (HistoricoLead.Tipo.WHATSAPP, HistoricoLead.Tipo.LIGACAO, HistoricoLead.Tipo.STATUS),
            Lead.Etapa.CONTATO_1,
        ),
        (
            "contato_2", "2º contato",
            (HistoricoLead.Tipo.WHATSAPP, HistoricoLead.Tipo.LIGACAO, HistoricoLead.Tipo.STATUS),
            Lead.Etapa.CONTATO_2,
        ),
        (
            "contato_3", "3º contato",
            (HistoricoLead.Tipo.WHATSAPP, HistoricoLead.Tipo.LIGACAO, HistoricoLead.Tipo.STATUS),
            Lead.Etapa.CONTATO_3,
        ),
        (
            "contato_4", "4º contato",
            (HistoricoLead.Tipo.WHATSAPP, HistoricoLead.Tipo.LIGACAO, HistoricoLead.Tipo.STATUS),
            Lead.Etapa.CONTATO_4,
        ),
        ("respondeu", "Respondeu", (HistoricoLead.Tipo.RESPOSTA,), Lead.Etapa.RESPONDEU),
        ("interessada", "Interessada na consulta", (HistoricoLead.Tipo.STATUS,), Lead.Etapa.INTERESSADA_CONSULTA),
        ("valor_passado", "Valor passado", (HistoricoLead.Tipo.STATUS,), Lead.Etapa.VALOR_PASSADO),
    ]

    historico_qs = HistoricoLead.objects.filter(
        lead__organizacao=org, data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim,
        responsavel__isnull=False,
    )
    if pessoa_id:
        historico_qs = historico_qs.filter(responsavel_id=pessoa_id)

    # Conta LEADS DIFERENTES, não ações — se ela mandar duas mensagens pro
    # mesmo lead no mesmo dia e na mesma etapa (ex.: reenviar porque não
    # entregou), isso continua sendo "1 lead contatado", não 2. Do mesmo
    # jeito, se o mesmo lead for contatado em mais de uma etapa no mesmo dia
    # (ex.: ela manda o 1º contato de manhã e, já tendo arrastado o card, o
    # 2º contato à tarde), cada etapa conta como 1 — são ações diferentes de
    # verdade —, mas o "Total de leads contatados" (mais abaixo) não soma
    # esse lead duas vezes.
    contagens = {}
    for chave, _rotulo, tipos, etapa in COLUNAS:
        for row in (
            historico_qs.filter(tipo__in=tipos, etapa_no_momento=etapa)
            .values("responsavel_id", "data_hora__date")
            .annotate(total=Count("lead_id", distinct=True))
        ):
            contagens[(chave, row["responsavel_id"], row["data_hora__date"])] = row["total"]

    # Total de leads diferentes contatados no dia (1º a 4º contato juntos,
    # sem repetir o mesmo lead que passou por mais de uma etapa no mesmo dia)
    # — é o número que responde "quantas pessoas ela chamou hoje, no total".
    total_contatados_por_dia_pessoa = {
        (row["responsavel_id"], row["data_hora__date"]): row["total"]
        for row in (
            historico_qs.filter(tipo__in=(HistoricoLead.Tipo.WHATSAPP, HistoricoLead.Tipo.LIGACAO))
            .values("responsavel_id", "data_hora__date")
            .annotate(total=Count("lead_id", distinct=True))
        )
    }

    agendamentos_por_dia_pessoa = {
        (row["responsavel_id"], row["data_hora__date"]): row["total"]
        for row in (
            historico_qs.filter(tipo=HistoricoLead.Tipo.AGENDAMENTO)
            .values("responsavel_id", "data_hora__date")
            .annotate(total=Count("lead_id", distinct=True))
        )
    }

    pessoas_do_relatorio = pessoas.filter(pk=pessoa_id) if pessoa_id else pessoas
    linhas = []
    dia_atual = data_inicio
    while dia_atual <= data_fim:
        for pessoa in pessoas_do_relatorio:
            # Lista na MESMA ordem de COLUNAS (não dict) — o template só
            # percorre as duas listas lado a lado, sem precisar de lookup
            # por chave variável (que o Django template não faz sozinho).
            valores = [contagens.get((chave, pessoa.pk, dia_atual), 0) for chave, *_ in COLUNAS]
            total_contatados = total_contatados_por_dia_pessoa.get((pessoa.pk, dia_atual), 0)
            agendamentos = agendamentos_por_dia_pessoa.get((pessoa.pk, dia_atual), 0)
            if any(valores) or agendamentos:
                linhas.append({
                    "data": dia_atual, "pessoa": pessoa, "valores": valores,
                    "total_contatados": total_contatados, "agendamentos": agendamentos,
                })
        dia_atual += datetime.timedelta(days=1)
    linhas.sort(key=lambda linha: (linha["data"], str(linha["pessoa"])), reverse=True)

    # Quando o filtro já está num dia + pessoa específicos, dá pra listar os
    # leads de verdade por trás do número de "Agendamentos" daquela célula —
    # é o que permite clicar no número e ver quem são, pra conferir contra o
    # extrato do banco (o número sozinho não diz quem é ninguém).
    leads_agendados_detalhe = None
    if dia is not None and pessoa_id:
        leads_agendados_detalhe = list(
            historico_qs.filter(tipo=HistoricoLead.Tipo.AGENDAMENTO)
            .select_related("lead", "lead__paciente").order_by("data_hora")
        )

    totais_colunas = [sum(l["valores"][i] for l in linhas) for i in range(len(COLUNAS))]
    total_contatados_geral = sum(l["total_contatados"] for l in linhas)
    total_agendamentos = sum(l["agendamentos"] for l in linhas)

    # Resumo geral do período — além do total por coluna (horizontal), a
    # visão de conjunto que faltava: quanto deu no total somando tudo junto.
    indice_respondeu = next(i for i, (chave, *_resto) in enumerate(COLUNAS) if chave == "respondeu")
    total_responderam_geral = totais_colunas[indice_respondeu]
    total_movimentacoes_geral = sum(totais_colunas)

    contexto = {
        "colunas": COLUNAS,
        "linhas": linhas,
        "totais_colunas": totais_colunas,
        "total_contatados_geral": total_contatados_geral,
        "total_agendamentos": total_agendamentos,
        "total_responderam_geral": total_responderam_geral,
        "total_movimentacoes_geral": total_movimentacoes_geral,
        "pessoas": pessoas,
        "pessoa_id": pessoa_id,
        "ano": ano,
        "mes": mes,
        "mes_nome": dict(MESES)[mes],
        "meses": MESES,
        "anos": range(hoje.year - 3, hoje.year + 2),
        "dia": dia,
        "dias_do_mes": range(1, ultimo_dia_mes + 1),
        "leads_agendados_detalhe": leads_agendados_detalhe,
    }
    return render(request, "leads/relatorio_diario_sdr.html", contexto)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def mover_etapa(request, pk):
    """Arrastar e soltar o card entre colunas do board."""
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    nova_etapa = request.POST.get("etapa")
    if nova_etapa not in Lead.ETAPAS_KANBAN:
        return JsonResponse({"ok": False, "erro": "Etapa inválida."}, status=400)
    lead.mover_para_etapa(nova_etapa, responsavel=request.user)
    return JsonResponse({"ok": True, "etapa": lead.etapa})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def marcar_respondido_rapido(request, pk):
    """Botão rápido do card: avança a cadência sem abrir a tela de detalhe."""
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    lead.marcar_respondido(responsavel=request.user)
    html = render_to_string("leads/_lead_card.html", {"lead": lead}, request=request)
    return JsonResponse({"ok": True, "etapa": lead.etapa, "html": html})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def mover_para_agendados(request, pk):
    """
    Fallback manual: arrastar o card do board direto pra aba "Agendados",
    para quando o vínculo automático (por telefone/nome) não pegar sozinho.
    Tenta achar a consulta correspondente para exibir na aba; se não achar,
    move o lead mesmo assim.
    """
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    consulta = lead.encontrar_consulta_correspondente()
    lead.marcar_agendada(consulta=consulta, responsavel=request.user)
    return JsonResponse({"ok": True})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def editar_lead(request, pk):
    """Editar os dados de contato de um lead (ex.: completar o telefone depois de abordar no Instagram)."""
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    if request.method == "POST":
        form = EditarLeadForm(request.POST, instance=lead, organizacao=org)
        if form.is_valid():
            form.save()
            messages.success(request, "Dados do lead atualizados.")
            return redirect("leads:detalhe", pk=lead.pk)
    else:
        form = EditarLeadForm(instance=lead, organizacao=org)
    return render(request, "leads/editar.html", {"lead": lead, "form": form})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def detalhe(request, pk):
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    historico = lead.historico.all()[:50]

    # "Voltar ao CRM" mantém o filtro (origem/período/aba) que a usuária
    # tinha montado antes de entrar nesse lead — sem isso, cada clique num
    # card perdia o filtro e ela tinha que refazer tudo de novo pra conferir
    # o próximo lead da mesma busca.
    proximo = request.GET.get("proximo")
    if proximo and not url_has_allowed_host_and_scheme(proximo, allowed_hosts={request.get_host()}):
        proximo = None

    contexto = {
        "lead": lead,
        "url_voltar": proximo or reverse("leads:kanban"),
        "dados_formulario": rotular_dados_formulario(lead.dados_formulario),
        "historico": historico,
        "pausa_ativa": lead.pausa_ativa,
        "pode_agir": lead.status not in (Lead.Status.AGENDADA, Lead.Status.PERDIDA),
        "form_ligacao": RegistrarLigacaoForm(),
        "form_resultado": ResultadoContatoForm(),
        "mostrar_ligacao": (
            bool(lead.whatsapp or lead.telefone)
            and lead.etapa == Lead.Etapa.CONTATO_1
            and lead.status in (Lead.Status.PENDENTE, Lead.Status.EM_ANDAMENTO)
            and lead.tentativas_etapa_atual < 2
        ),
        "numero_ligacao": lead.tentativas_etapa_atual + 1,
        "mostrar_whatsapp": (
            bool(lead.whatsapp)
            and lead.status in (Lead.Status.PENDENTE, Lead.Status.EM_ANDAMENTO)
            and lead.etapa != Lead.Etapa.NOVO
            and not (lead.etapa == Lead.Etapa.CONTATO_1 and lead.tentativas_etapa_atual < 2)
        ),
        "mostrar_resultado_contato": (
            lead.status in (Lead.Status.PENDENTE, Lead.Status.EM_ANDAMENTO)
            and lead.etapa != Lead.Etapa.NOVO
            and not (lead.etapa == Lead.Etapa.CONTATO_1 and lead.tentativas_etapa_atual < 2)
        ),
        "falta_contato": not lead.whatsapp and lead.status in (Lead.Status.PENDENTE, Lead.Status.EM_ANDAMENTO),
        "pacientes_da_org": Paciente.objects.filter(organizacao=org).order_by("nome"),
    }
    return render(request, "leads/detalhe.html", contexto)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def registrar_ligacao(request, pk):
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    if request.method == "POST":
        form = RegistrarLigacaoForm(request.POST)
        if form.is_valid():
            numero = lead.tentativas_etapa_atual + 1
            resultado = form.cleaned_data["resultado"]
            if resultado == "ATENDEU":
                lead.status = Lead.Status.EM_ANDAMENTO
                lead.ultimo_contato_em = timezone.now()
                lead.save(update_fields=["status", "ultimo_contato_em", "atualizado_em"])
                lead.registrar_historico(
                    HistoricoLead.Tipo.LIGACAO, f"{numero}ª ligação — atendeu", request.user
                )
                messages.success(request, "Ligação registrada. Decida o próximo passo com a paciente.")
            else:
                lead.tentativas_etapa_atual = numero
                lead.ultimo_contato_em = timezone.now()
                lead.save(update_fields=["tentativas_etapa_atual", "ultimo_contato_em", "atualizado_em"])
                lead.registrar_historico(
                    HistoricoLead.Tipo.LIGACAO, f"{numero}ª ligação — não atendeu", request.user
                )
                if numero >= 2:
                    messages.info(request, "Duas ligações sem sucesso. Hora de enviar o WhatsApp do 1º contato.")
                else:
                    messages.info(request, "Sem sucesso na 1ª ligação. Tente a 2ª ligação.")
    return redirect("leads:detalhe", pk=lead.pk)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def enviar_whatsapp(request, pk):
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)

    etapa_mensagem = lead.etapa if lead.etapa != Lead.Etapa.NOVO else MensagemModelo.Etapa.CONTATO_1
    modelo = MensagemModelo.objects.filter(
        organizacao=org, etapa=etapa_mensagem, ativo=True
    ).first()
    texto_padrao = modelo.render(lead) if modelo else MENSAGENS_PADRAO.get(
        etapa_mensagem, "Oi, {nome}!"
    ).format(nome=(lead.nome or "").split(" ")[0] or lead.nome)

    if request.method == "POST":
        form = EnviarWhatsAppForm(request.POST)
        if form.is_valid():
            texto = form.cleaned_data["texto"]
            lead.ultimo_contato_em = timezone.now()
            lead.save(update_fields=["ultimo_contato_em", "atualizado_em"])
            lead.registrar_historico(
                HistoricoLead.Tipo.WHATSAPP,
                f"WhatsApp enviado ({lead.get_etapa_display()})",
                request.user,
            )
            numero = "".join(ch for ch in lead.whatsapp if ch.isdigit())
            link = f"https://wa.me/{numero}?text={quote(texto)}"
            return redirect(link)
    else:
        form = EnviarWhatsAppForm(initial={"texto": texto_padrao})

    return render(request, "leads/enviar_whatsapp.html", {"lead": lead, "form": form})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def resultado_contato(request, pk):
    """Após uma mensagem de WhatsApp (ou ligação atendida): respondeu ou não respondeu."""
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    if request.method == "POST":
        form = ResultadoContatoForm(request.POST)
        if form.is_valid():
            if form.cleaned_data["resultado"] == "RESPONDEU":
                etapa_anterior = lead.get_etapa_display()
                lead.status = Lead.Status.EM_ANDAMENTO
                lead.etapa = Lead.Etapa.RESPONDEU
                lead.save(update_fields=["status", "etapa", "atualizado_em"])
                lead.registrar_historico(
                    HistoricoLead.Tipo.RESPOSTA, f"Lead respondeu (estava em {etapa_anterior})", request.user
                )
                messages.success(request, "Lead movido pra 'Respondeu'. Avance pro próximo passo quando for o caso.")
            else:
                etapa_anterior = lead.get_etapa_display()
                lead.avancar_etapa()
                lead.proxima_acao_em = timezone.now() + timezone.timedelta(days=1)
                lead.proxima_acao = f"Fazer {lead.get_etapa_display()}"
                lead.save(update_fields=["proxima_acao_em", "proxima_acao"])
                lead.registrar_historico(
                    HistoricoLead.Tipo.STATUS,
                    f"Sem resposta em {etapa_anterior} — avançou para {lead.get_etapa_display()}",
                    request.user,
                )
                if lead.etapa == Lead.Etapa.CONCLUIDA:
                    messages.warning(request, "Cadência encerrada: lead marcado como 'sem resposta'.")
                else:
                    messages.info(request, f"Lead avançou para {lead.get_etapa_display()}.")
    return redirect("leads:detalhe", pk=lead.pk)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def pausar(request, pk):
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    if request.method == "POST":
        form = PausarCadenciaForm(request.POST)
        if form.is_valid():
            lead.pausas.create(
                motivo=form.cleaned_data["motivo"],
                data_retomada_prevista=form.cleaned_data["data_retomada_prevista"],
                observacao=form.cleaned_data["observacao"],
                responsavel=request.user,
            )
            lead.status = Lead.Status.PAUSADO
            lead.save(update_fields=["status", "atualizado_em"])
            lead.registrar_historico(
                HistoricoLead.Tipo.PAUSA,
                f"Cadência pausada até {form.cleaned_data['data_retomada_prevista']:%d/%m/%Y} — {form.cleaned_data['motivo']}",
                request.user,
            )
            messages.success(request, "Cadência pausada.")
            return redirect("leads:detalhe", pk=lead.pk)
    else:
        form = PausarCadenciaForm()
    return render(request, "leads/pausar.html", {"lead": lead, "form": form})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def retomar(request, pk):
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    pausa = lead.pausa_ativa
    if request.method == "POST" and pausa:
        pausa.retomado_em = timezone.now()
        pausa.save(update_fields=["retomado_em"])
        lead.status = Lead.Status.EM_ANDAMENTO
        lead.save(update_fields=["status", "atualizado_em"])
        lead.registrar_historico(HistoricoLead.Tipo.RETOMADA, "Cadência retomada", request.user)
        messages.success(request, "Cadência retomada.")
    return redirect("leads:detalhe", pk=lead.pk)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def excluir(request, pk):
    """
    Exclui a lead definitivamente (cadastro feito por engano, duplicado,
    teste etc.) — diferente de "Marcar como perdida", que mantém o registro
    no histórico. Consultas já agendadas a partir dessa lead não são
    afetadas, só perdem o vínculo com ela.
    """
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    nome = lead.nome
    lead.delete()
    messages.success(request, f"Lead \"{nome}\" excluída.")
    return redirect("leads:kanban")


def _normalizar_telefone(valor):
    return "".join(ch for ch in (valor or "") if ch.isdigit())


def _normalizar_nome(valor):
    return " ".join((valor or "").split()).strip().lower()


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def duplicados(request):
    """
    Agrupa leads que parecem ser a mesma pessoa cadastrada mais de uma vez —
    primeiro por telefone (WhatsApp ou telefone, normalizado sem formatação),
    o sinal mais confiável; leads sem telefone em comum mas com o mesmo nome
    entram num segundo grupo, pra não se perder entre cadastros repetidos.
    """
    leads_qs, org = _leads_do_usuario(request)
    leads = list(leads_qs.select_related("origem").order_by("-entrou_em"))

    por_telefone = {}
    for lead in leads:
        chave = _normalizar_telefone(lead.whatsapp) or _normalizar_telefone(lead.telefone)
        if chave:
            por_telefone.setdefault(chave, []).append(lead)
    grupos_telefone = [grupo for grupo in por_telefone.values() if len(grupo) > 1]

    pks_ja_agrupados = {lead.pk for grupo in grupos_telefone for lead in grupo}
    por_nome = {}
    for lead in leads:
        if lead.pk in pks_ja_agrupados:
            continue
        chave = _normalizar_nome(lead.nome)
        if chave:
            por_nome.setdefault(chave, []).append(lead)
    grupos_nome = [grupo for grupo in por_nome.values() if len(grupo) > 1]

    return render(request, "leads/duplicados.html", {
        "grupos_telefone": grupos_telefone,
        "grupos_nome": grupos_nome,
    })


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def mesclar_duplicados(request):
    """
    Mescla um grupo de leads duplicadas numa só: transfere histórico, pausas
    e consultas vinculadas das descartadas para a mantida, preenche na
    mantida os campos que ela não tinha e as outras tinham, e por fim apaga
    as duplicatas.
    """
    leads_qs, org = _leads_do_usuario(request)
    try:
        manter_pk = int(request.POST.get("manter"))
        grupo_pks = [int(pk) for pk in request.POST.getlist("grupo")]
    except (TypeError, ValueError):
        messages.error(request, "Não deu pra mesclar — dados inválidos.")
        return redirect("leads:duplicados")

    if manter_pk not in grupo_pks:
        messages.error(request, "Não deu pra mesclar — dados inválidos.")
        return redirect("leads:duplicados")

    manter = get_object_or_404(leads_qs, pk=manter_pk)
    descartar_pks = [pk for pk in grupo_pks if pk != manter_pk]
    descartados = list(leads_qs.filter(pk__in=descartar_pks))
    if not descartados:
        messages.info(request, "Nada pra mesclar.")
        return redirect("leads:duplicados")

    for descartar in descartados:
        HistoricoLead.objects.filter(lead=descartar).update(lead=manter)
        PausaLead.objects.filter(lead=descartar).update(lead=manter)
        Consulta.objects.filter(lead=descartar).update(lead=manter)
        for campo in ("whatsapp", "telefone", "instagram", "cidade", "estado"):
            if not getattr(manter, campo) and getattr(descartar, campo):
                setattr(manter, campo, getattr(descartar, campo))
        if descartar.observacoes:
            separador = "\n\n" if manter.observacoes else ""
            manter.observacoes = (
                f"{manter.observacoes}{separador}[De \"{descartar.nome}\", mesclado] {descartar.observacoes}"
            )
        if descartar.dados_formulario:
            manter.dados_formulario = {**descartar.dados_formulario, **manter.dados_formulario}
        if descartar.paciente_id and not manter.paciente_id:
            manter.paciente = descartar.paciente
        nome_descartado = descartar.nome
        descartar.delete()
        manter.registrar_historico(
            HistoricoLead.Tipo.NOTA,
            f"Mesclado com lead duplicada \"{nome_descartado}\" (dados combinados, duplicata excluída).",
            request.user,
        )

    manter.save()
    messages.success(
        request,
        f"Mesclado! \"{manter.nome}\" agora reúne os dados de {len(descartados)} lead(s) duplicada(s).",
    )
    return redirect("leads:duplicados")


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def perder(request, pk):
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    if request.method == "POST":
        form = PerderLeadForm(request.POST, organizacao=org)
        if form.is_valid():
            lead.status = Lead.Status.PERDIDA
            lead.perdido_motivo = form.cleaned_data["motivo"]
            lead.perdido_detalhe = form.cleaned_data["detalhe"]
            lead.save(update_fields=["status", "perdido_motivo", "perdido_detalhe", "atualizado_em"])
            lead.registrar_historico(
                HistoricoLead.Tipo.PERDA, f"Lead perdida — {lead.perdido_motivo}", request.user
            )
            messages.warning(request, "Lead marcada como perdida.")
            return redirect("leads:detalhe", pk=lead.pk)
    else:
        form = PerderLeadForm(organizacao=org)
    return render(request, "leads/perder.html", {"lead": lead, "form": form})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def converter_em_paciente(request, pk):
    """
    Pra lead que já é cliente de antes (ex.: já fez o protocolo e quer
    repetir) e não precisa passar pela consulta de diagnóstico de novo —
    cria a ficha da paciente direto a partir da lead, sem agendar nenhuma
    consulta, e manda já pra "Iniciar protocolo".
    """
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    paciente = lead.paciente
    if paciente is None:
        paciente = Paciente.objects.create(organizacao=org, nome=lead.nome, telefone=lead.whatsapp)
    lead.paciente = paciente
    lead.status = Lead.Status.AGENDADA
    lead.save(update_fields=["paciente", "status", "atualizado_em"])
    lead.registrar_historico(
        HistoricoLead.Tipo.AGENDAMENTO,
        "Convertida direto em paciente, sem consulta de diagnóstico (já era cliente antes)",
        request.user,
    )
    messages.success(request, f"Ficha de {paciente.nome} criada — já pode iniciar o protocolo dela.")
    return redirect("pacientes:iniciar_protocolo", pk=paciente.pk)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
@require_POST
def vincular_paciente_existente(request, pk):
    """
    Corrige o vínculo lead -> paciente quando ele nunca foi feito ou ficou
    errado (ex.: a consulta foi agendada direto na Agenda com uma ficha de
    paciente diferente da que já existia, deixando a lead órfã) — sem esse
    vínculo, a lead nunca aparece como "fechou" nos relatórios de marketing,
    mesmo com o tratamento rodando normalmente.
    """
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)
    paciente = get_object_or_404(Paciente, pk=request.POST.get("paciente_id"), organizacao=org)
    lead.paciente = paciente
    lead.save(update_fields=["paciente", "atualizado_em"])
    lead.registrar_historico(
        HistoricoLead.Tipo.AGENDAMENTO,
        f"Vínculo com a ficha de {paciente.nome} corrigido manualmente.",
        request.user,
    )
    messages.success(request, f"Lead vinculada à ficha de {paciente.nome}.")
    return redirect("leads:detalhe", pk=lead.pk)


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def agendar(request, pk):
    leads_qs, org = _leads_do_usuario(request)
    lead = get_object_or_404(leads_qs, pk=pk)

    # Se já existe uma consulta ativa pra essa lead, "Agendar" de novo criaria
    # uma segunda consulta solta (sem ligação com a primeira) — conta de novo
    # na meta do mês e gera uma segunda comissão de agendamento pra mesma
    # lead, mesmo sendo a mesma pessoa. O jeito certo de trocar a data de uma
    # consulta que já existe é "Remarcar consulta" (agenda.views.
    # remarcar_consulta), que mantém a cobrança ligada à consulta original.
    consulta_ativa = lead.consultas.filter(
        status__in=[Consulta.Status.AGENDADA, Consulta.Status.CONFIRMADA]
    ).order_by("-data_hora").first()
    if consulta_ativa:
        messages.error(
            request,
            f"Essa lead já tem uma consulta marcada pra "
            f"{timezone.localtime(consulta_ativa.data_hora):%d/%m/%Y %H:%M} — pra trocar a data, "
            f"use \"Remarcar consulta\" nessa consulta (não agende uma nova), senão conta duas vezes "
            f"na meta do mês e na comissão.",
        )
        return redirect("agenda:detalhe_consulta", pk=consulta_ativa.pk)

    if request.method == "POST":
        form = AgendarConsultaForm(request.POST, organizacao=org)
        if form.is_valid():
            paciente = lead.paciente
            if paciente is None:
                paciente = Paciente.objects.create(
                    organizacao=org, nome=lead.nome, telefone=lead.whatsapp,
                )
                lead.paciente = paciente

            data_hora = timezone.make_aware(
                timezone.datetime.combine(form.cleaned_data["data"], form.cleaned_data["hora"])
            )
            consulta = Consulta.objects.create(
                organizacao=org,
                paciente=paciente,
                profissional=form.cleaned_data["profissional"],
                tipo_consulta=form.cleaned_data["tipo_consulta"],
                lead=lead,
                data_hora=data_hora,
                duracao_minutos=form.cleaned_data["duracao_minutos"],
                observacoes=form.cleaned_data["observacoes"],
            )
            valor_recebido = form.cleaned_data.get("valor_recebido_agora")
            if valor_recebido:
                # A consulta recém-criada já gerou o lançamento pendente sozinha
                # (ver agenda.signals.sincronizar_receita_prevista) — só falta
                # lançar o sinal que já caiu na hora de reservar o horário.
                pagamento = Pagamento.objects.filter(consulta=consulta, organizacao=org).first()
                if pagamento:
                    Recebimento.objects.create(
                        organizacao=org, pagamento=pagamento, valor=valor_recebido,
                        forma_pagamento=form.cleaned_data["forma_recebimento"],
                        parcelas=form.cleaned_data.get("parcelas_cartao") or 1,
                        data=timezone.localdate(),
                    )
            lead.marcar_agendada(consulta=consulta, responsavel=request.user)
            messages.success(request, "Consulta agendada! A cadência foi interrompida.")
            return redirect("leads:detalhe", pk=lead.pk)
    else:
        form = AgendarConsultaForm(organizacao=org)
    return render(request, "leads/agendar.html", {"lead": lead, "form": form})


@csrf_exempt
@require_POST
def webhook_importar_lead(request, token):
    """
    Recebe leads automaticamente de fora do sistema (ex.: um Google Apps
    Script vinculado à planilha do Respondi, disparado a cada nova resposta
    de formulário). O token na URL é a autenticação — sem sessão, sem CSRF.
    Aceita tanto JSON quanto form-urlencoded no corpo do POST.
    """
    webhook = WebhookImportacao.objects.filter(token=token, ativo=True).first()
    if not webhook:
        return JsonResponse({"ok": False, "erro": "Token inválido."}, status=404)

    if request.content_type == "application/json":
        try:
            dados = json.loads(request.body or "{}")
        except ValueError:
            return JsonResponse({"ok": False, "erro": "JSON inválido."}, status=400)
    else:
        dados = request.POST

    CAMPOS_RECONHECIDOS = {
        "nome", "name", "telefone", "whatsapp", "phone", "origem",
        "data", "data_primeiro_contato", "timestamp",
    }
    # Chave normalizada (sem espaço nas pontas, minúscula) pra reconhecer nome/telefone/origem/data
    # não importa como a planilha escreveu o cabeçalho (ex.: "Nome", "Telefone ") — sem isso, um
    # cabeçalho com maiúscula não batia com "nome"/"telefone" e a lead nem chegava a ser criada,
    # além de vazar como se fosse resposta de formulário.
    dados_normalizados = {str(chave).strip().lower(): valor for chave, valor in dados.items()}
    dados_extras = {
        chave: valor for chave, valor in dados.items()
        if str(chave).strip().lower() not in CAMPOS_RECONHECIDOS and str(valor).strip()
    }

    nome = dados_normalizados.get("nome") or dados_normalizados.get("name") or ""
    telefone = (
        dados_normalizados.get("telefone")
        or dados_normalizados.get("whatsapp")
        or dados_normalizados.get("phone")
        or ""
    )

    origem = None
    nome_origem = str(dados_normalizados.get("origem") or "").strip()
    if nome_origem:
        origem = Origem.objects.filter(organizacao=webhook.organizacao, nome__iexact=nome_origem).first()
        if origem is None:
            # O formulário mandou uma origem, mas ela não bate com nenhuma
            # origem cadastrada (nome diferente, cadastro desativado etc.) —
            # sem isso, a lead caía na origem padrão do webhook em silêncio e
            # não tinha como descobrir depois qual origem o formulário
            # realmente mandou (campos reconhecidos como "origem" nem entram
            # em dados_extras). Fica registrado na ficha da lead pra dar pra
            # conferir e corrigir o nome da origem ou o que o formulário envia.
            dados_extras["origem_recebida_sem_correspondencia"] = nome_origem

    data_primeiro_contato = None
    valor_data = (
        dados_normalizados.get("data")
        or dados_normalizados.get("data_primeiro_contato")
        or dados_normalizados.get("timestamp")
    )
    if valor_data:
        # Mesmo motivo do nome/telefone: a célula pode não vir como texto
        # (ex.: planilha manda só os milissegundos de um timestamp).
        valor_data = str(valor_data)
        data_primeiro_contato = parse_datetime(valor_data)
        if not data_primeiro_contato:
            # aceita também "dd/mm/aaaa hh:mm:ss", formato comum de planilha do Google
            try:
                data_primeiro_contato = timezone.datetime.strptime(valor_data, "%d/%m/%Y %H:%M:%S")
            except ValueError:
                data_primeiro_contato = None
        if data_primeiro_contato and timezone.is_naive(data_primeiro_contato):
            data_primeiro_contato = timezone.make_aware(data_primeiro_contato)

    lead, criado, motivo = webhook.registrar_lead_importado(
        nome=nome, telefone=telefone, origem=origem, data_primeiro_contato=data_primeiro_contato,
        dados_extras=dados_extras,
    )
    if lead is None:
        return JsonResponse({"ok": False, "erro": motivo}, status=400)
    return JsonResponse({"ok": True, "criado": criado, "lead_id": lead.pk, "motivo": motivo})


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def configuracao_importacao(request):
    """Tela de configuração do webhook de importação automática de leads."""
    org = organizacao_do_usuario(request)
    webhook = WebhookImportacao.objects.filter(organizacao=org).first()

    if request.method == "POST":
        acao = request.POST.get("acao")
        if acao == "criar" and not webhook:
            origem_padrao = Origem.objects.filter(organizacao=org, ativo=True).first()
            if not origem_padrao:
                messages.error(request, "Cadastre pelo menos uma origem de lead antes de criar o webhook.")
                return redirect("leads:configuracao_importacao")
            webhook = WebhookImportacao.objects.create(organizacao=org, origem_padrao=origem_padrao)
            messages.success(request, "Webhook de importação criado.")
        elif acao == "regenerar_token" and webhook:
            webhook.gerar_novo_token()
            messages.success(request, "Token regenerado — atualize a URL onde ela estiver configurada.")
        elif acao == "mudar_origem" and webhook:
            nova_origem = get_object_or_404(Origem, pk=request.POST.get("origem_padrao"), organizacao=org)
            webhook.origem_padrao = nova_origem
            webhook.save(update_fields=["origem_padrao"])
            messages.success(request, "Origem padrão atualizada.")
        elif acao == "alternar_ativo" and webhook:
            webhook.ativo = not webhook.ativo
            webhook.save(update_fields=["ativo"])
            messages.success(request, "Webhook ativado." if webhook.ativo else "Webhook desativado.")
        return redirect("leads:configuracao_importacao")

    url_webhook = None
    if webhook:
        url_webhook = request.build_absolute_uri(
            reverse("leads:webhook_importar_lead", kwargs={"token": webhook.token})
        )
    contexto = {
        "webhook": webhook,
        "url_webhook": url_webhook,
        "origens": Origem.objects.filter(organizacao=org, ativo=True),
    }
    return render(request, "leads/configuracao_importacao.html", contexto)
