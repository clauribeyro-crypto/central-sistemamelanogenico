import calendar
import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import F, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from agenda.models import Consulta
from contas.models import Usuario
from contas.utils import modulo_ativo_obrigatorio, organizacao_do_usuario, usuario_e_administrador
from core.models import totais_mentoria_no_periodo, totais_vendas_kit_mentora_no_periodo
from programas.models import Acompanhamento

from .forms import BancoForm, CategoriaFinanceiraForm, LancamentoForm, PagamentoForm, ParcelaPrevistaForm, RecebimentoForm
from .importador_extrato import (
    extrair_creditos_colados, extrair_texto_pdf, nomes_compativeis, parse_extrato, sugerir_categoria,
)
from .models import Banco, CategoriaFinanceira, Lancamento, Pagamento, ParcelaPrevista, Recebimento

SESSION_KEY_EXTRATO_PENDENTE = "extrato_importar_pendente"

MESES = [
    (1, "Janeiro"), (2, "Fevereiro"), (3, "Março"), (4, "Abril"),
    (5, "Maio"), (6, "Junho"), (7, "Julho"), (8, "Agosto"),
    (9, "Setembro"), (10, "Outubro"), (11, "Novembro"), (12, "Dezembro"),
]

# Chaves do JSON Organizacao.taxas_maquininha, na ordem exibida no formulário
# de configuração — ver Organizacao.taxa_maquininha() pra como são usadas.
TAXAS_MAQUININHA_CAMPOS = [
    ("DEBITO", "Débito"),
    ("CREDITO_1", "Crédito à vista"),
] + [(f"CREDITO_{n}", f"Crédito {n}x") for n in range(2, 13)]


def _totais_periodo(org, data_inicio, data_fim, status=Lancamento.Status.REALIZADO):
    """
    Soma receitas/despesas no período: lançamentos manuais pelo grupo da
    categoria, mais os recebimentos das pacientes (só entram como receita
    realizada — a cobrança em aberto de uma paciente é "previsto" e é
    tratada à parte, junto do saldo pendente dos pagamentos). Usa o valor
    líquido do recebimento (já descontada a taxa da maquininha, quando for
    cartão) — é o que realmente cai no caixa, não o valor bruto cobrado da
    paciente.
    """
    lancamentos = Lancamento.objects.filter(
        organizacao=org, status=status, data__gte=data_inicio, data__lte=data_fim
    )
    receitas = lancamentos.filter(
        categoria__grupo__in=CategoriaFinanceira.GRUPOS_RECEITA
    ).aggregate(t=Sum("valor"))["t"] or Decimal("0.00")
    despesas = lancamentos.exclude(
        categoria__grupo__in=CategoriaFinanceira.GRUPOS_RECEITA
    ).aggregate(t=Sum("valor"))["t"] or Decimal("0.00")

    if status == Lancamento.Status.REALIZADO:
        receitas += Recebimento.objects.filter(
            organizacao=org, data__gte=data_inicio, data__lte=data_fim
        ).aggregate(t=Sum("valor_liquido"))["t"] or Decimal("0.00")

    return {"receitas": receitas, "despesas": despesas, "resultado": receitas - despesas}


def _saldo_ate(org, data_limite):
    """Saldo em caixa acumulado (realizado) até uma data, a partir do saldo inicial da organização."""
    totais = _totais_periodo(org, datetime.date.min, data_limite)
    return org.saldo_inicial_financeiro + totais["resultado"]


def _redirecionar_com_seguranca(request, destino_padrao):
    proximo = request.POST.get("next") or request.GET.get("next")
    if proximo and url_has_allowed_host_and_scheme(proximo, allowed_hosts={request.get_host()}):
        return redirect(proximo)
    return redirect(destino_padrao)


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def relatorio(request):
    """Relatório financeiro simples, filtrável por período (mês corrente por padrão)."""
    org = organizacao_do_usuario(request)
    hoje = datetime.date.today()

    data_inicio = request.GET.get("inicio")
    data_fim = request.GET.get("fim")

    if data_inicio:
        data_inicio = datetime.date.fromisoformat(data_inicio)
    else:
        data_inicio = hoje.replace(day=1)

    if data_fim:
        data_fim = datetime.date.fromisoformat(data_fim)
    else:
        data_fim = hoje

    pagamentos_vencendo_no_periodo = Pagamento.objects.filter(
        organizacao=org, data_vencimento__gte=data_inicio, data_vencimento__lte=data_fim
    )

    # "Recebido" é sempre baseado na data em que o dinheiro de fato entrou
    # (a data do recebimento), não na data de vencimento do lançamento —
    # senão uma entrada paga adiantado pra uma consulta futura (vencimento
    # fora do período) ficaria de fora do total recebido, mesmo já tendo
    # sido recebida dentro do período selecionado.
    recebimentos_no_periodo = Recebimento.objects.filter(
        organizacao=org, data__gte=data_inicio, data__lte=data_fim,
    )
    # "Recebido" é sempre o líquido (o que de fato cai no caixa, já descontada
    # a taxa da maquininha) — o bruto (o que a paciente pagou) aparece à parte,
    # pra quem quiser comparar.
    total_pago = recebimentos_no_periodo.aggregate(total=Sum("valor_liquido"))["total"] or Decimal("0.00")
    total_pago_bruto = recebimentos_no_periodo.aggregate(total=Sum("valor"))["total"] or Decimal("0.00")

    pagamentos_em_aberto = pagamentos_vencendo_no_periodo.filter(
        status__in=[Pagamento.Status.PENDENTE, Pagamento.Status.PARCIAL]
    )
    total_pendente = sum((p.saldo_pendente for p in pagamentos_em_aberto), Decimal("0.00"))

    # "Recebido por forma de pagamento" é a visão que confere o total bruto
    # vendido no cartão (ou em qualquer outra forma) num período, lado a lado
    # com o líquido — útil pra comparar com o extrato da maquininha e achar a
    # diferença (taxa). Troca o código salvo no banco (ex.: "CREDITO") pelo
    # rótulo em português, que o template original só mostrava cru.
    por_forma_pagamento = [
        {
            "forma_pagamento": Pagamento.FormaPagamento(item["forma_pagamento"]).label,
            "total": item["total"],
            "total_liquido": item["total_liquido"],
        }
        for item in (
            recebimentos_no_periodo.values("forma_pagamento")
            .annotate(total=Sum("valor"), total_liquido=Sum("valor_liquido"))
            .order_by("-total")
        )
    ]

    por_profissional = (
        recebimentos_no_periodo.filter(pagamento__consulta__isnull=False)
        .values("pagamento__consulta__profissional__nome")
        .annotate(total=Sum("valor"))
        .order_by("-total")
    )

    # "Recebido por origem" separa quanto do caixa do período veio de
    # consulta, de tratamento/programa ou de venda de produto — pra
    # conferir contra o extrato do banco por partes (ex.: "quanto foi de
    # produto nesse período?") em vez de só o total geral. Mesma lógica de
    # origem usada em detalhe_recebido_no_periodo, mas somada por categoria
    # em vez de listada linha a linha.
    totais_por_origem = {
        "Consulta": {"bruto": Decimal("0.00"), "liquido": Decimal("0.00")},
        "Tratamento": {"bruto": Decimal("0.00"), "liquido": Decimal("0.00")},
        "Produto": {"bruto": Decimal("0.00"), "liquido": Decimal("0.00")},
        "Avulso": {"bruto": Decimal("0.00"), "liquido": Decimal("0.00")},
    }
    for r in recebimentos_no_periodo.select_related("pagamento__consulta", "pagamento__acompanhamento", "pagamento__venda"):
        pagamento = r.pagamento
        if pagamento.consulta_id:
            chave = "Consulta"
        elif pagamento.acompanhamento_id:
            chave = "Tratamento"
        elif pagamento.venda_id:
            chave = "Produto"
        else:
            chave = "Avulso"
        totais_por_origem[chave]["bruto"] += r.valor
        totais_por_origem[chave]["liquido"] += r.valor_liquido
    por_origem = [
        {"origem": chave, "total": valores["bruto"], "total_liquido": valores["liquido"]}
        for chave, valores in totais_por_origem.items() if valores["bruto"] > 0
    ]

    # A tabela mostra tanto quem vence no período quanto quem recebeu algo
    # no período (mesmo com vencimento fora dele) — assim todo valor que
    # entra nos totais acima tem uma linha clicável pra conferir de onde veio.
    ids_com_recebimento_no_periodo = recebimentos_no_periodo.values_list("pagamento_id", flat=True)
    pagamentos = (
        Pagamento.objects.filter(organizacao=org)
        .filter(Q(pk__in=pagamentos_vencendo_no_periodo) | Q(pk__in=ids_com_recebimento_no_periodo))
        .distinct()
    )

    # Buscar por paciente ignora o período — é pra achar um lançamento
    # específico (ex.: um recebimento lançado com a data errada, que por
    # isso nem aparece no período certo) sem precisar adivinhar o filtro.
    paciente_busca = request.GET.get("paciente", "").strip()
    if paciente_busca:
        pagamentos = Pagamento.objects.filter(organizacao=org, paciente__nome__icontains=paciente_busca)

    # Pendências de fora do período: um lançamento que venceu num mês
    # anterior (ex.: tratamento fechado em outubro, com saldo ainda a
    # receber) nunca aparece na tabela acima enquanto nada for recebido
    # dele dentro do período selecionado — mas ainda é dinheiro em aberto
    # que a clínica precisa cobrar/acertar, então mostra à parte, com a
    # data de vencimento original pra saber há quanto tempo está parado.
    pendencias_de_outros_periodos = (
        Pagamento.objects.filter(organizacao=org, status__in=[Pagamento.Status.PENDENTE, Pagamento.Status.PARCIAL])
        .exclude(pk__in=pagamentos_vencendo_no_periodo.values_list("pk", flat=True))
        .order_by("data_vencimento")
    )
    if paciente_busca:
        pendencias_de_outros_periodos = pendencias_de_outros_periodos.filter(paciente__nome__icontains=paciente_busca)

    contexto = {
        "data_inicio": data_inicio,
        "data_fim": data_fim,
        "paciente_busca": paciente_busca,
        "pagamentos": pagamentos.order_by("-data_vencimento"),
        "pendencias_de_outros_periodos": pendencias_de_outros_periodos,
        "total_pago": total_pago,
        "total_pago_bruto": total_pago_bruto,
        "total_pendente": total_pendente,
        "por_forma_pagamento": por_forma_pagamento,
        "por_origem": por_origem,
        "por_profissional": por_profissional,
    }
    if request.user.is_superuser:
        contexto["vendas_kit_mentora"] = totais_vendas_kit_mentora_no_periodo(org, data_inicio, data_fim)
        contexto["mentoria"] = totais_mentoria_no_periodo(org, data_inicio, data_fim)
    return render(request, "financeiro/relatorio.html", contexto)


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def conferir_cartao(request):
    """
    Pra acertar, de uma vez só, o número de parcelas de recebimentos no
    cartão lançados antes das taxas da maquininha serem cadastradas — sem
    essa correção, eles ficam com líquido = bruto (parcelas=1/à vista),
    mesmo quando a venda de verdade foi parcelada em mais vezes. Só a
    paciente/a Cláudia sabe quantas parcelas cada venda antiga teve (o
    sistema não guardava isso antes); ajustando aqui, taxa e líquido são
    recalculados sozinhos ao salvar (ver Recebimento.save()).
    """
    org = organizacao_do_usuario(request)
    hoje = datetime.date.today()
    try:
        ano = int(request.GET.get("ano", hoje.year))
        mes = int(request.GET.get("mes", hoje.month))
    except ValueError:
        ano, mes = hoje.year, hoje.month
    if mes < 1 or mes > 12:
        mes = hoje.month
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim = datetime.date(ano, mes, ultimo_dia)

    recebimentos_qs = Recebimento.objects.filter(
        organizacao=org,
        forma_pagamento__in=[Pagamento.FormaPagamento.CREDITO, Pagamento.FormaPagamento.DEBITO],
        data__gte=data_inicio, data__lte=data_fim,
    ).select_related(
        "pagamento__paciente", "pagamento__consulta__tipo_consulta",
        "pagamento__acompanhamento__programa", "pagamento__venda",
    ).order_by("data", "criado_em")
    # Pra dar pra diferenciar as linhas quando a mesma paciente tem mais de
    # uma venda no cartão no mês (ex.: um tratamento e uma compra de produto).
    for recebimento in recebimentos_qs:
        pagamento = recebimento.pagamento
        if pagamento.consulta_id:
            recebimento.origem = f"Consulta ({pagamento.consulta.tipo_consulta})"
        elif pagamento.acompanhamento_id:
            recebimento.origem = f"Tratamento ({pagamento.acompanhamento.programa.nome})"
        elif pagamento.venda_id:
            recebimento.origem = "Produto"
        else:
            recebimento.origem = "Avulso"

    if request.method == "POST":
        if not usuario_e_administrador(request):
            messages.error(request, "Só administradores podem recalcular recebimentos.")
            return redirect(f"{reverse('financeiro:conferir_cartao')}?ano={ano}&mes={mes}")
        atualizados = 0
        for recebimento in recebimentos_qs:
            parcelas_novo = request.POST.get(f"parcelas_{recebimento.pk}")
            if parcelas_novo and parcelas_novo.isdigit() and int(parcelas_novo) != recebimento.parcelas:
                recebimento.parcelas = int(parcelas_novo)
                recebimento.save()
                atualizados += 1
            elif recebimento.valor_liquido is None:
                recebimento.save()
                atualizados += 1
        messages.success(
            request,
            f"{atualizados} recebimento{'s' if atualizados != 1 else ''} recalculado{'s' if atualizados != 1 else ''}."
            if atualizados else "Nenhuma parcela foi alterada.",
        )
        return redirect(f"{reverse('financeiro:conferir_cartao')}?ano={ano}&mes={mes}")

    return render(request, "financeiro/conferir_cartao.html", {
        "ano": ano, "mes": mes, "meses": MESES, "anos": range(hoje.year - 2, hoje.year + 1),
        "recebimentos": recebimentos_qs, "parcelas_opcoes": range(1, 13),
        "pode_editar": usuario_e_administrador(request),
    })


def recebido_no_periodo(org, ano, mes):
    """
    Dinheiro que realmente caiu no caixa no mês — soma os recebimentos pela
    data em que cada um foi recebido, não pela data da consulta/tratamento a
    que o lançamento pertence. É diferente de "total_recebido_geral" (ver
    totais_fechamentos_mes): aquele soma, para as consultas/tratamentos *do
    mês*, tudo que já foi recebido deles *a qualquer momento* — então um
    sinal pago em setembro pra reservar uma consulta de outubro entra no
    caixa de outubro (mês da consulta) em vez de no de setembro (mês em que
    o dinheiro realmente chegou). Esta função corrige isso pra quem precisa
    do valor real que entrou no caixa no período, tipo o card de meta do mês.
    Soma o valor líquido (já descontada a taxa da maquininha), não o bruto.
    """
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim = datetime.date(ano, mes, ultimo_dia)
    return Recebimento.objects.filter(
        pagamento__organizacao=org, data__gte=data_inicio, data__lte=data_fim,
    ).aggregate(total=Sum("valor_liquido"))["total"] or Decimal("0.00")


def detalhe_recebido_no_periodo(org, ano, mes):
    """
    Lista cada recebimento que compõe recebido_no_periodo, com a origem
    (consulta/tratamento/produto/avulso) — pra dar pra conferir exatamente
    de onde vem o valor quando o número do caixa não bater com o esperado.
    """
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim = datetime.date(ano, mes, ultimo_dia)
    recebimentos = list(
        Recebimento.objects.filter(
            pagamento__organizacao=org, data__gte=data_inicio, data__lte=data_fim,
        ).select_related(
            "pagamento__paciente", "pagamento__consulta__tipo_consulta",
            "pagamento__acompanhamento__programa", "pagamento__venda",
        ).order_by("-data", "-criado_em")
    )
    for recebimento in recebimentos:
        pagamento = recebimento.pagamento
        if pagamento.consulta_id:
            recebimento.origem = f"Consulta ({pagamento.consulta.tipo_consulta})"
        elif pagamento.acompanhamento_id:
            recebimento.origem = f"Tratamento ({pagamento.acompanhamento.programa.nome})"
        elif pagamento.venda_id:
            recebimento.origem = "Produto"
        else:
            recebimento.origem = "Avulso"
    return recebimentos


def consultas_agendadas_no_mes(org, ano, mes):
    """
    Consultas de diagnóstico (tipo_consulta.conta_para_fechamento=True) cobradas
    *criadas* (agendadas no sistema) no mês — diferente das "consultas cobradas
    no mês" de totais_fechamentos_mes, que conta pela data da consulta em si.
    Uma consulta marcada em setembro pra acontecer em outubro, com sinal pago
    em setembro, deve contar pra meta de agendamento de setembro (é quando a
    SDR fez o trabalho), não pra de outubro — é essa a meta de "consultas por
    mês" da organização. Só entra consulta de diagnóstico (a meta é de
    agendamento de consulta de diagnóstico, não de qualquer tipo de consulta
    cobrada) — um outro tipo de consulta marcado com valor não deve contar.

    Remarcar (ver agenda.views.remarcar_consulta) cria uma consulta nova, com
    criado_em de hoje — usar esse criado_em direto faria uma remarcação mudar
    o mês em que o agendamento conta, mesmo sem nenhum trabalho novo de
    agendamento ter sido feito. Por isso sobe a cadeia de reagendada_de até a
    consulta raiz (a primeira, nunca remarcada) e usa o criado_em dela: uma
    consulta remarcada continua contando pro mês em que foi agendada a
    primeira vez, não pro mês da remarcação.
    """
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim = datetime.date(ano, mes, ultimo_dia)
    candidatas = (
        Consulta.objects.filter(organizacao=org, valor__gt=0, tipo_consulta__conta_para_fechamento=True)
        .exclude(status__in=[Consulta.Status.CANCELADA, Consulta.Status.REAGENDADA])
        .select_related("paciente", "tipo_consulta")
    )
    consultas = []
    for c in candidatas:
        raiz = c
        while raiz.reagendada_de_id:
            raiz = raiz.reagendada_de
        if data_inicio <= raiz.criado_em.date() <= data_fim:
            consultas.append(c)
    consultas.sort(key=lambda c: c.criado_em)
    for c in consultas:
        pagamento = c.pagamento_vinculado()
        c.total_recebido = pagamento.total_recebido if pagamento else Decimal("0.00")
    return consultas


def consultas_mes_por_origem_agendamento(org, ano, mes):
    """
    Das consultas que VÃO ACONTECER neste mês (mesmo critério de
    totais_fechamentos_mes — data_hora dentro do mês, de diagnóstico,
    cobrada, não cancelada/reagendada), separa as que já tinham sido
    agendadas num mês anterior das que foram agendadas neste mesmo mês —
    pra deixar visível quando o agendamento feito pela SDR num mês só
    "acontece" (vira consulta realizada) no mês seguinte. Usa a mesma
    lógica de raiz de reagendamentos que consultas_agendadas_no_mes, pra
    não contar remarcação como um novo agendamento.
    """
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim = datetime.date(ano, mes, ultimo_dia)
    consultas = (
        Consulta.objects.filter(
            organizacao=org, data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim, valor__gt=0,
        ).exclude(status=Consulta.Status.CANCELADA)
        .exclude(reagendamentos__isnull=False)
        .select_related("paciente", "tipo_consulta").order_by("data_hora")
    )
    deste_mes, de_mes_anterior = [], []
    for c in consultas:
        raiz = c
        while raiz.reagendada_de_id:
            raiz = raiz.reagendada_de
        c.data_agendamento = raiz.criado_em.date()
        (deste_mes if data_inicio <= c.data_agendamento <= data_fim else de_mes_anterior).append(c)
    return {"deste_mes": deste_mes, "de_mes_anterior": de_mes_anterior}


def totais_fechamentos_mes(org, ano, mes):
    """
    Tratamentos/programas fechados (contratos assinados no período) e
    consultas cobradas nesse mês — duas fontes de faturamento bem
    diferentes. Reaproveitado pelo relatório de fechamentos e pelo card
    de meta mensal da home, pra não calcular esse número de dois jeitos
    diferentes em dois lugares.

    Os valores "recebido" daqui (total_recebido_tratamentos/consultas/geral)
    somam, pra cada tratamento/consulta *deste mês*, tudo que já foi
    recebido dele a qualquer momento — bom pra saber "quanto já foi
    cobrado desse mês", mas não equivale a "quanto caiu no caixa neste
    mês" quando tem pagamento parcelado atravessando meses (ver
    recebido_no_periodo, que soma pela data de cada recebimento).
    """
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    data_inicio = datetime.date(ano, mes, 1)
    data_fim = datetime.date(ano, mes, ultimo_dia)

    tratamentos = list(
        Acompanhamento.objects.filter(
            organizacao=org, data_inicio__gte=data_inicio, data_inicio__lte=data_fim,
        ).exclude(status=Acompanhamento.Status.CANCELADO).select_related("paciente", "programa").order_by("data_inicio")
    )
    for t in tratamentos:
        # O valor de verdade é o do pagamento vinculado — é ele que pode ter
        # sido corrigido direto no Financeiro (Relatório por paciente ›
        # Gerenciar), sem passar pela edição do tratamento. valor_contratado
        # só entra como reserva se por algum motivo não existir pagamento.
        pagamento = t.pagamentos.exclude(status=Pagamento.Status.CANCELADO).first()
        t.valor_liquido = pagamento.valor if pagamento else (t.valor_contratado - t.desconto)
        t.total_recebido = pagamento.total_recebido if pagamento else Decimal("0.00")
    total_tratamentos = sum((t.valor_liquido for t in tratamentos), Decimal("0.00"))
    total_recebido_tratamentos = sum((t.total_recebido for t in tratamentos), Decimal("0.00"))

    consultas = list(
        Consulta.objects.filter(
            organizacao=org, data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim, valor__gt=0,
        ).exclude(status=Consulta.Status.CANCELADA)
        .exclude(reagendamentos__isnull=False)
        .select_related("paciente", "tipo_consulta", "profissional").order_by("data_hora")
    )
    for c in consultas:
        pagamento = c.pagamento_vinculado()
        c.total_recebido = pagamento.total_recebido if pagamento else Decimal("0.00")
    total_consultas = sum((c.valor for c in consultas), Decimal("0.00"))
    total_recebido_consultas = sum((c.total_recebido for c in consultas), Decimal("0.00"))
    # "Cobradas" (acima) é tudo que tem valor lançado, incluindo agendada,
    # reagendada etc. — pra saber quantas de fato aconteceram, conta só as
    # REALIZADA dentro dessa mesma lista (é o número que bate com o controle
    # manual da Cláudia, que só contabiliza consulta que rolou de verdade).
    qtd_consultas_realizadas = sum(1 for c in consultas if c.status == Consulta.Status.REALIZADA)

    return {
        "tratamentos": tratamentos,
        "qtd_tratamentos": len(tratamentos),
        "total_tratamentos": total_tratamentos,
        "total_recebido_tratamentos": total_recebido_tratamentos,
        "consultas": consultas,
        "qtd_consultas": len(consultas),
        "qtd_consultas_realizadas": qtd_consultas_realizadas,
        "total_consultas": total_consultas,
        "total_recebido_consultas": total_recebido_consultas,
        "total_geral": total_tratamentos + total_consultas,
        "total_recebido_geral": total_recebido_tratamentos + total_recebido_consultas,
    }


def _somar_meses(data, meses):
    """Soma N meses a uma data, ajustando o dia se o mês de chegada for mais curto (ex.: 31/01 + 1 mês -> 28 ou 29/02)."""
    mes_total = data.month - 1 + meses
    ano = data.year + mes_total // 12
    mes = mes_total % 12 + 1
    dia = min(data.day, calendar.monthrange(ano, mes)[1])
    return datetime.date(ano, mes, dia)


def previsao_parcelas_por_mes(org):
    """
    Agrupa por mês as parcelas futuras cadastradas (ParcelaPrevista) que
    ainda não foram pagas, de cobranças ainda pendentes/parciais — pro card
    de previsão de caixa da home. Separa quem já venceu ("atrasado") de quem
    ainda vai vencer, mês a mês, na ordem em que os meses forem aparecendo.
    """
    hoje = datetime.date.today()
    parcelas = (
        ParcelaPrevista.objects.filter(
            organizacao=org, data_pagamento__isnull=True,
            pagamento__status__in=[Pagamento.Status.PENDENTE, Pagamento.Status.PARCIAL],
        )
        .exclude(pagamento__acompanhamento__status=Acompanhamento.Status.CANCELADO)
        .order_by("data_prevista")
    )
    nomes_meses = dict(MESES)
    atrasado = Decimal("0.00")
    por_mes = {}
    ordem_meses = []
    for p in parcelas:
        if p.data_prevista < hoje:
            atrasado += p.valor
            continue
        chave = (p.data_prevista.year, p.data_prevista.month)
        if chave not in por_mes:
            por_mes[chave] = Decimal("0.00")
            ordem_meses.append(chave)
        por_mes[chave] += p.valor
    meses = [
        {"rotulo": f"{nomes_meses[mes]}/{ano}", "valor": por_mes[(ano, mes)]}
        for ano, mes in ordem_meses
    ]
    return {"atrasado": atrasado, "meses": meses}


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def relatorio_fechamentos(request):
    """
    Relatório do mês pra imprimir: programas/tratamentos fechados de um
    lado, consultas cobradas do outro — são duas fontes de faturamento
    bem diferentes e a Cláudia quer ver cada uma separada, não misturada
    num total só de "pagamentos".
    """
    org = organizacao_do_usuario(request)
    hoje = datetime.date.today()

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

    contexto = {
        "ano": ano,
        "mes": mes,
        "mes_nome": dict(MESES)[mes],
        "meses": MESES,
        "anos": range(hoje.year - 3, hoje.year + 2),
        "usuario_e_administrador": usuario_e_administrador(request),
        **totais_fechamentos_mes(org, ano, mes),
    }

    if usuario_e_administrador(request):
        # Import local pra evitar import circular (core.views já importa
        # várias funções deste módulo) — conferência da comissão da SDR por
        # agendamento de consulta de diagnóstico, pro mês/ano filtrado acima
        # (diferente do card equivalente na home, que é sempre do mês atual
        # e por isso não serve pra conferir um mês já fechado).
        from core.views import _descontos_pendentes_comissao, _leads_agendados_no_mes

        if request.method == "POST" and request.POST.get("acao") == "marcar_desconto_aplicado":
            consulta_desconto = get_object_or_404(
                Consulta, pk=request.POST.get("consulta_id"), organizacao=org,
                status=Consulta.Status.NAO_COMPARECEU,
            )
            consulta_desconto.comissao_descontada = True
            consulta_desconto.save(update_fields=["comissao_descontada"])
            messages.success(request, "Desconto marcado como aplicado.")
            return redirect(f"{reverse('financeiro:relatorio_fechamentos')}?ano={ano}&mes={mes}")

        detalhe_agendamentos_por_pessoa = []
        descontos_pendentes_por_pessoa = []
        for pessoa in Usuario.objects.filter(
            organizacao=org, papel=Usuario.Papel.COMERCIAL, is_active=True
        ).order_by("first_name", "username"):
            linhas_pessoa = _leads_agendados_no_mes(org, ano, mes, pessoa)
            if linhas_pessoa:
                leads_pagos = [l for l in linhas_pessoa if l["compareceu"]]
                total_pagos = len(leads_pagos)
                detalhe_agendamentos_por_pessoa.append({
                    "pessoa": pessoa,
                    "leads": linhas_pessoa,
                    # Só quem pagou de verdade — é só essa lista que importa
                    # pra conferir a comissão, sem misturar com quem não pagou.
                    "leads_pagos": leads_pagos,
                    "total": len(linhas_pessoa),
                    "total_pagos": total_pagos,
                    "total_sem_pagamento": len(linhas_pessoa) - total_pagos,
                    "comissao_total": total_pagos * pessoa.comissao_por_agendamento,
                })
            # Independente do mês filtrado acima — um agendamento de um mês
            # já pago pode só revelar o não comparecimento bem depois, e
            # essa lista tem que continuar aparecendo até alguém marcar que
            # já descontou, não importa qual mês está sendo visto na tela.
            descontos = _descontos_pendentes_comissao(org, pessoa)
            if descontos:
                descontos_pendentes_por_pessoa.append({
                    "pessoa": pessoa,
                    "descontos": descontos,
                    "valor_total": len(descontos) * pessoa.comissao_por_agendamento,
                })
        contexto["detalhe_agendamentos_por_pessoa"] = detalhe_agendamentos_por_pessoa
        contexto["descontos_pendentes_por_pessoa"] = descontos_pendentes_por_pessoa

    return render(request, "financeiro/relatorio_fechamentos.html", contexto)


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def editar_pagamento(request, pk):
    org = organizacao_do_usuario(request)
    pagamento = get_object_or_404(Pagamento, pk=pk, organizacao=org)
    proximo = request.GET.get("next") or request.POST.get("next") or ""
    url_desta_pagina = f"{reverse('financeiro:editar_pagamento', args=[pagamento.pk])}?next={proximo}"

    form = None
    recebimento_form = None

    if request.method == "POST":
        acao = request.POST.get("acao")

        if acao == "salvar_pagamento":
            form = PagamentoForm(request.POST, instance=pagamento)
            if form.is_valid():
                form.save()
                messages.success(request, "Lançamento atualizado.")
                return _redirecionar_com_seguranca(request, reverse("financeiro:relatorio"))

        elif acao == "adicionar_recebimento":
            recebimento_form = RecebimentoForm(request.POST, pagamento=pagamento, prefix="recebimento")
            if recebimento_form.is_valid():
                recebimento = recebimento_form.save(commit=False)
                recebimento.organizacao = org
                recebimento.pagamento = pagamento
                recebimento.save()
                messages.success(request, "Recebimento registrado.")
                return redirect(url_desta_pagina)

        elif acao == "editar_recebimento":
            recebimento = get_object_or_404(
                Recebimento, pk=request.POST.get("recebimento_id"), pagamento=pagamento, organizacao=org
            )
            form_recebimento_editar = RecebimentoForm(request.POST, instance=recebimento)
            if form_recebimento_editar.is_valid():
                form_recebimento_editar.save()
                messages.success(request, "Recebimento atualizado.")
            else:
                messages.error(request, "Não deu pra salvar o recebimento — confira os valores.")
            return redirect(url_desta_pagina)

        elif acao == "excluir_recebimento":
            recebimento = get_object_or_404(
                Recebimento, pk=request.POST.get("recebimento_id"), pagamento=pagamento, organizacao=org
            )
            recebimento.delete()
            messages.success(request, "Recebimento excluído.")
            return redirect(url_desta_pagina)

        elif acao == "adicionar_parcela_prevista":
            parcela_form = ParcelaPrevistaForm(request.POST)
            if parcela_form.is_valid():
                parcela = parcela_form.save(commit=False)
                parcela.organizacao = org
                parcela.pagamento = pagamento
                parcela.save()
                messages.success(request, "Parcela prevista adicionada.")
            else:
                messages.error(request, "Não deu pra salvar a parcela prevista — confira os valores.")
            return redirect(url_desta_pagina)

        elif acao == "gerar_parcelas_previstas":
            try:
                quantidade = int(request.POST.get("quantidade", "0"))
                valor_parcela = Decimal(request.POST.get("valor_parcela", "0").replace(",", "."))
                primeira_data = datetime.datetime.strptime(
                    request.POST.get("primeira_data", ""), "%Y-%m-%d"
                ).date()
            except (ValueError, TypeError, InvalidOperation):
                messages.error(request, "Não deu pra gerar as parcelas — confira a quantidade, o valor e a data.")
                return redirect(url_desta_pagina)
            if quantidade < 1 or quantidade > 24 or valor_parcela <= 0:
                messages.error(request, "Não deu pra gerar as parcelas — confira a quantidade, o valor e a data.")
                return redirect(url_desta_pagina)
            for n in range(quantidade):
                ParcelaPrevista.objects.create(
                    organizacao=org, pagamento=pagamento,
                    data_prevista=_somar_meses(primeira_data, n), valor=valor_parcela,
                )
            messages.success(request, f"{quantidade} parcelas previstas geradas.")
            return redirect(url_desta_pagina)

        elif acao == "marcar_parcela_paga":
            parcela = get_object_or_404(
                ParcelaPrevista, pk=request.POST.get("parcela_id"), pagamento=pagamento, organizacao=org
            )
            parcela.data_pagamento = datetime.date.today()
            parcela.save(update_fields=["data_pagamento"])
            messages.success(request, "Parcela marcada como paga.")
            return redirect(url_desta_pagina)

        elif acao == "excluir_parcela_prevista":
            parcela = get_object_or_404(
                ParcelaPrevista, pk=request.POST.get("parcela_id"), pagamento=pagamento, organizacao=org
            )
            parcela.delete()
            messages.success(request, "Parcela prevista excluída.")
            return redirect(url_desta_pagina)

        elif acao == "cancelar_pagamento":
            # Pra uma venda/cobrança que não vai mais acontecer (ex.: tratamento
            # cancelado) sem apagar nenhum recebimento já registrado — diferente
            # de "Excluir lançamento", que some com tudo. recalcular_status()
            # nunca mexe sozinho num lançamento já cancelado (ver o método), por
            # isso esse status só muda por ação manual como essa.
            pagamento.status = Pagamento.Status.CANCELADO
            pagamento.save(update_fields=["status", "atualizado_em"])
            messages.success(request, "Cobrança cancelada — não conta mais como pendente no financeiro.")
            return redirect(url_desta_pagina)

        elif acao == "reativar_pagamento":
            # recalcular_status() ignora o lançamento enquanto o status for
            # Cancelado (de propósito — ver o método) — por isso muda pra
            # Pendente primeiro, e só depois deixa o recálculo normal decidir
            # o status certo (Pendente/Parcial/Pago) a partir dos recebimentos
            # que já existirem.
            pagamento.status = Pagamento.Status.PENDENTE
            pagamento.save(update_fields=["status", "atualizado_em"])
            pagamento.recalcular_status()
            messages.success(request, "Cobrança reativada.")
            return redirect(url_desta_pagina)

    if form is None:
        form = PagamentoForm(instance=pagamento)
    if recebimento_form is None:
        recebimento_form = RecebimentoForm(pagamento=pagamento, prefix="recebimento")

    contexto = {
        "form": form,
        "pagamento": pagamento,
        "recebimento_form": recebimento_form,
        "recebimentos": pagamento.recebimentos.all(),
        "parcelas_opcoes": range(1, 13),
        "parcelas_previstas": pagamento.parcelas_previstas.all(),
        "parcela_prevista_form": ParcelaPrevistaForm(),
        "next": proximo,
    }
    return render(request, "financeiro/editar_pagamento.html", contexto)


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
@require_POST
def excluir_pagamento(request, pk):
    org = organizacao_do_usuario(request)
    pagamento = get_object_or_404(Pagamento, pk=pk, organizacao=org)
    if pagamento.total_recebido > 0:
        messages.error(
            request,
            "Esse lançamento já tem recebimento registrado — excluir apagaria esse valor do seu caixa. "
            "Use \"Cancelar cobrança\" em vez disso.",
        )
        return _redirecionar_com_seguranca(request, reverse("financeiro:relatorio"))
    pagamento.delete()
    messages.success(request, "Lançamento excluído.")
    return _redirecionar_com_seguranca(request, reverse("financeiro:relatorio"))


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
@require_POST
def registrar_recebimentos_lote(request):
    """
    Marca várias cobranças pendentes/parciais como totalmente pagas de uma
    vez, todas na mesma data e forma de pagamento — pra quando várias
    pacientes já pagaram de verdade só que ninguém lançou no sistema ainda
    (ex.: um grupo de consultas de um mês que a SDR esqueceu). Cada uma
    recebe um Recebimento no valor do seu próprio saldo pendente (não um
    valor fixo pra todas), então quita exatamente o que falta de cada —
    sem mexer em quem já estiver com status diferente de Pendente/Parcial.
    Só administrador pode usar (mesmo controle de "pode_editar" das outras
    ações em lote desta tela).
    """
    org = organizacao_do_usuario(request)
    destino = _redirecionar_com_seguranca(request, reverse("financeiro:painel") + "?aba=a_receber")

    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem marcar cobranças como pagas em lote.")
        return destino

    ids = request.POST.getlist("pagamento_id")
    if not ids:
        messages.error(request, "Selecione pelo menos uma cobrança pra marcar como paga.")
        return destino

    try:
        data = datetime.date.fromisoformat(request.POST.get("data", ""))
    except ValueError:
        messages.error(request, "Escolha uma data válida pra marcar os pagamentos.")
        return destino

    forma_pagamento = request.POST.get("forma_pagamento", "")
    if forma_pagamento not in dict(Pagamento.FormaPagamento.choices):
        messages.error(request, "Escolha uma forma de pagamento válida.")
        return destino

    pagamentos = Pagamento.objects.filter(
        organizacao=org, pk__in=ids, status__in=[Pagamento.Status.PENDENTE, Pagamento.Status.PARCIAL],
    )
    qtd = 0
    for pagamento in pagamentos:
        saldo = pagamento.saldo_pendente
        if saldo <= 0:
            continue
        Recebimento.objects.create(
            organizacao=org, pagamento=pagamento, valor=saldo, forma_pagamento=forma_pagamento, data=data,
        )
        pagamento.recalcular_status()
        qtd += 1

    if qtd:
        messages.success(request, f"{qtd} cobrança(s) marcada(s) como paga(s) em {data:%d/%m/%Y}.")
    else:
        messages.info(request, "Nenhuma cobrança válida foi selecionada (pode já ter sido paga ou cancelada).")
    return destino


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def painel(request):
    """Controle Financeiro: painel com abas Geral (dashboard), Lançamentos e Resumo Mensal."""
    org = organizacao_do_usuario(request)
    hoje = datetime.date.today()
    aba = request.GET.get("aba", "geral")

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

    contexto = {
        "aba": aba,
        "ano": ano,
        "mes": mes,
        "meses": MESES,
        "anos": range(hoje.year - 3, hoje.year + 2),
        "pode_editar": usuario_e_administrador(request),
    }

    if aba == "lancamentos":
        todos_periodos = request.GET.get("todos_periodos") == "1"
        lancamentos = Lancamento.objects.filter(organizacao=org)
        if not todos_periodos:
            lancamentos = lancamentos.filter(data__year=ano, data__month=mes)

        banco_id = request.GET.get("banco")
        if banco_id:
            lancamentos = lancamentos.filter(banco_id=banco_id)

        status = request.GET.get("status")
        if status in Lancamento.Status.values:
            lancamentos = lancamentos.filter(status=status)

        grupo = request.GET.get("grupo")
        if grupo in CategoriaFinanceira.Grupo.values:
            lancamentos = lancamentos.filter(categoria__grupo=grupo)

        if todos_periodos:
            # "ver de todos os períodos" existe pra caçar lançamentos previstos
            # esquecidos em qualquer data — não faz sentido somar um total de
            # receitas/despesas "do período" quando não há período nenhum.
            total_receitas = total_despesas = None
        else:
            totais = _totais_periodo(
                org, datetime.date(ano, mes, 1), datetime.date(ano, mes, calendar.monthrange(ano, mes)[1])
            )
            total_receitas = totais["receitas"]
            total_despesas = totais["despesas"]

        contexto.update({
            "lancamentos": lancamentos.select_related("categoria", "banco"),
            "bancos": Banco.objects.filter(organizacao=org, ativo=True),
            "grupos": CategoriaFinanceira.Grupo.choices,
            "banco_selecionado": banco_id or "",
            "status_selecionado": status or "",
            "grupo_selecionado": grupo or "",
            "todos_periodos": todos_periodos,
            "total_receitas": total_receitas,
            "total_despesas": total_despesas,
        })

    elif aba == "a_receber":
        # Visão dedicada de "quem ainda deve", sem filtro de período — o
        # problema de confiar só no Relatório financeiro (filtrado por
        # vencimento) é que uma pessoa que vai pagar só no mês que vem não
        # aparece em lugar nenhum até esse mês chegar, mesmo a cobrança já
        # existindo. Aqui entra todo Pendente/Parcial, não importa quando
        # vence — do mais atrasado ao que ainda nem venceu.
        # Exclui cobrança de tratamento cancelado: cancelar o acompanhamento
        # não mexe no pagamento vinculado (de propósito, pra não apagar valor
        # já recebido) — mas se nada foi recebido, essa cobrança vira uma
        # pendência fantasma, de um tratamento que não vai mais acontecer.
        pendentes = (
            Pagamento.objects.filter(organizacao=org, status__in=[Pagamento.Status.PENDENTE, Pagamento.Status.PARCIAL])
            .exclude(acompanhamento__status=Acompanhamento.Status.CANCELADO)
            .select_related("paciente", "consulta", "acompanhamento__programa", "venda")
            .order_by(F("data_vencimento").asc(nulls_last=True))
        )

        paciente_busca = request.GET.get("paciente", "").strip()
        if paciente_busca:
            pendentes = pendentes.filter(paciente__nome__icontains=paciente_busca)

        pendentes = list(pendentes)
        contexto.update({
            "pendentes": pendentes,
            "total_a_receber": sum((p.saldo_pendente for p in pendentes), Decimal("0.00")),
            "paciente_busca": paciente_busca,
            "hoje": hoje,
            "formas_pagamento": Pagamento.FormaPagamento.choices,
        })

    elif aba == "resumo_mensal":
        saldo = _saldo_ate(org, datetime.date(ano, 1, 1) - datetime.timedelta(days=1))
        linhas = []
        for numero_mes, nome_mes in MESES:
            ultimo_dia = calendar.monthrange(ano, numero_mes)[1]
            totais = _totais_periodo(org, datetime.date(ano, numero_mes, 1), datetime.date(ano, numero_mes, ultimo_dia))
            saldo_inicial = saldo
            saldo = saldo_inicial + totais["resultado"]
            linhas.append({
                "mes": nome_mes,
                "saldo_inicial": saldo_inicial,
                "entradas": totais["receitas"],
                "saidas": totais["despesas"],
                "saldo_final": saldo,
            })
        contexto["linhas"] = linhas

    else:  # geral (dashboard)
        totais_ano = _totais_periodo(org, datetime.date(ano, 1, 1), datetime.date(ano, 12, 31))
        ultimo_dia_mes = calendar.monthrange(ano, mes)[1]
        totais_mes = _totais_periodo(org, datetime.date(ano, mes, 1), datetime.date(ano, mes, ultimo_dia_mes))

        saldo_hoje = _saldo_ate(org, hoje)

        # Só a pendência real de paciente (dinheiro que ainda vai entrar) —
        # sem misturar com "lançamentos previstos" do Financeiro geral, que
        # é um conceito à parte e só confunde essa conta. Exclui cobrança de
        # tratamento cancelado (ver comentário em "a_receber" logo acima).
        saldo_pendente_pacientes = sum(
            (
                p.saldo_pendente
                for p in Pagamento.objects.filter(organizacao=org)
                .exclude(status=Pagamento.Status.CANCELADO)
                .exclude(acompanhamento__status=Acompanhamento.Status.CANCELADO)
            ),
            Decimal("0.00"),
        )
        saldo_futuro_previsto = saldo_hoje + saldo_pendente_pacientes

        grafico = []
        maior_valor = Decimal("0.01")
        for numero_mes, nome_mes in MESES:
            ultimo_dia = calendar.monthrange(ano, numero_mes)[1]
            totais_do_mes = _totais_periodo(org, datetime.date(ano, numero_mes, 1), datetime.date(ano, numero_mes, ultimo_dia))
            grafico.append({"mes": nome_mes[:3], "receitas": totais_do_mes["receitas"], "despesas": totais_do_mes["despesas"]})
            maior_valor = max(maior_valor, totais_do_mes["receitas"], totais_do_mes["despesas"])

        for item in grafico:
            item["altura_receitas"] = int(item["receitas"] / maior_valor * 100)
            item["altura_despesas"] = int(item["despesas"] / maior_valor * 100)

        contexto.update({
            "receitas_ano": totais_ano["receitas"],
            "despesas_ano": totais_ano["despesas"],
            "resultado_ano": totais_ano["resultado"],
            "receitas_mes": totais_mes["receitas"],
            "despesas_mes": totais_mes["despesas"],
            "resultado_mes": totais_mes["resultado"],
            "saldo_hoje": saldo_hoje,
            "saldo_pendente_pacientes": saldo_pendente_pacientes,
            "saldo_futuro_previsto": saldo_futuro_previsto,
            "grafico": grafico,
            "saldo_inicial_financeiro": org.saldo_inicial_financeiro,
            "taxas_maquininha_campos": [
                {"chave": chave, "rotulo": rotulo, "valor": org.taxas_maquininha.get(chave, "")}
                for chave, rotulo in TAXAS_MAQUININHA_CAMPOS
            ],
        })

    return render(request, "financeiro/painel.html", contexto)


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
@require_POST
def salvar_saldo_inicial(request):
    org = organizacao_do_usuario(request)
    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem alterar o saldo inicial.")
        return redirect(f"{reverse('financeiro:painel')}?aba=geral")

    try:
        valor = Decimal(request.POST.get("saldo_inicial_financeiro", "0").replace(",", "."))
    except Exception:
        messages.error(request, "Valor inválido.")
        return redirect(f"{reverse('financeiro:painel')}?aba=geral")

    org.saldo_inicial_financeiro = valor
    org.save(update_fields=["saldo_inicial_financeiro"])
    messages.success(request, "Saldo inicial atualizado.")
    return redirect(f"{reverse('financeiro:painel')}?aba=geral")


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
@require_POST
def salvar_taxas_maquininha(request):
    org = organizacao_do_usuario(request)
    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem alterar as taxas da maquininha.")
        return redirect(f"{reverse('financeiro:painel')}?aba=geral")

    taxas = {}
    for chave, _rotulo in TAXAS_MAQUININHA_CAMPOS:
        bruto = (request.POST.get(f"taxa_{chave}") or "").strip().replace(",", ".")
        if bruto:
            try:
                taxas[chave] = str(Decimal(bruto))
            except Exception:
                messages.error(request, f"Taxa inválida em \"{chave}\" — nada foi salvo.")
                return redirect(f"{reverse('financeiro:painel')}?aba=geral")

    org.taxas_maquininha = taxas
    org.save(update_fields=["taxas_maquininha"])
    messages.success(
        request,
        "Taxas da maquininha atualizadas — valem pra recebimentos novos de cartão a partir de agora "
        "(recebimentos já registrados mantêm a taxa que tinham quando foram salvos).",
    )
    return redirect(f"{reverse('financeiro:painel')}?aba=geral")


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
@require_POST
def salvar_meta_mes(request):
    org = organizacao_do_usuario(request)
    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem alterar a meta do mês.")
        return redirect("core:home")

    try:
        meta_faturamento = Decimal(request.POST.get("meta_faturamento_mensal", "0").replace(",", "."))
        meta_consultas = int(request.POST.get("meta_consultas_mensal", "0"))
        meta_fechamentos = int(request.POST.get("meta_fechamentos_mensal", "0"))
    except Exception:
        messages.error(request, "Valor inválido.")
        return redirect("core:home")

    org.meta_faturamento_mensal = meta_faturamento
    org.meta_consultas_mensal = meta_consultas
    org.meta_fechamentos_mensal = meta_fechamentos
    org.save(update_fields=["meta_faturamento_mensal", "meta_consultas_mensal", "meta_fechamentos_mensal"])
    messages.success(request, "Meta do mês atualizada.")
    return redirect("core:home")


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def lancamento_criar(request):
    org = organizacao_do_usuario(request)
    ano = request.GET.get("ano") or datetime.date.today().year
    mes = request.GET.get("mes") or datetime.date.today().month

    if request.method == "POST":
        form = LancamentoForm(request.POST, organizacao=org)
        if form.is_valid():
            lancamento = form.save(commit=False)
            lancamento.organizacao = org
            lancamento.save()
            messages.success(request, "Lançamento criado.")
            return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos&ano={lancamento.data.year}&mes={lancamento.data.month}")
    else:
        form = LancamentoForm(organizacao=org, initial={"data": datetime.date(int(ano), int(mes), min(datetime.date.today().day, 28))})

    return render(request, "financeiro/lancamento_form.html", {"form": form, "titulo": "Novo lançamento"})


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def lancamento_editar(request, pk):
    org = organizacao_do_usuario(request)
    lancamento = get_object_or_404(Lancamento, pk=pk, organizacao=org)

    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem editar um lançamento já salvo.")
        return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos&ano={lancamento.data.year}&mes={lancamento.data.month}")

    if request.method == "POST":
        form = LancamentoForm(request.POST, instance=lancamento, organizacao=org)
        if form.is_valid():
            lancamento = form.save()
            messages.success(request, "Lançamento atualizado.")
            return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos&ano={lancamento.data.year}&mes={lancamento.data.month}")
    else:
        form = LancamentoForm(instance=lancamento, organizacao=org)

    return render(request, "financeiro/lancamento_form.html", {"form": form, "titulo": "Editar lançamento", "lancamento": lancamento})


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
@require_POST
def lancamento_excluir(request, pk):
    org = organizacao_do_usuario(request)
    lancamento = get_object_or_404(Lancamento, pk=pk, organizacao=org)

    if not usuario_e_administrador(request):
        messages.error(request, "Só administradores podem excluir um lançamento já salvo.")
        return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos&ano={lancamento.data.year}&mes={lancamento.data.month}")

    ano, mes = lancamento.data.year, lancamento.data.month
    lancamento.delete()
    messages.success(request, "Lançamento excluído.")
    return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos&ano={ano}&mes={mes}")


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def extrato_importar(request):
    """
    Passo 1 da importação de extrato: sobe um arquivo OFX ou CSV do banco,
    escolhe a qual Banco cadastrado ele pertence, e guarda as transações lidas
    na sessão pra revisar (escolher categoria linha a linha) no passo 2 —
    nada é gravado como Lançamento ainda aqui.
    """
    org = organizacao_do_usuario(request)
    bancos = Banco.objects.filter(organizacao=org, ativo=True)

    if request.method == "POST":
        banco_id = request.POST.get("banco")
        arquivo = request.FILES.get("arquivo")
        if not arquivo:
            messages.error(request, "Selecione o arquivo OFX ou CSV exportado do seu banco.")
        elif not banco_id:
            messages.error(request, "Selecione a qual banco esse extrato pertence.")
        else:
            banco = get_object_or_404(Banco, pk=banco_id, organizacao=org)
            try:
                transacoes = parse_extrato(arquivo.name, arquivo.read())
            except ValueError as erro:
                messages.error(request, f"Não consegui ler o arquivo: {erro}")
                transacoes = None
            if transacoes is not None:
                if not transacoes:
                    messages.error(request, "Não encontrei nenhuma transação nesse arquivo.")
                else:
                    request.session[SESSION_KEY_EXTRATO_PENDENTE] = {
                        "banco_id": banco.pk,
                        "transacoes": [
                            {"data": t["data"].isoformat(), "valor": str(t["valor"]), "descricao": t["descricao"]}
                            for t in transacoes
                        ],
                    }
                    return redirect("financeiro:extrato_importar_revisar")

    return render(request, "financeiro/extrato_importar.html", {"bancos": bancos})


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def extrato_importar_revisar(request):
    """
    Passo 2: mostra cada transação lida do extrato com uma sugestão de
    categoria (baseada nas categorias já cadastradas), marca como possível
    duplicata quem já bate com um Lançamento existente (mesmo banco+data+
    valor), e só cria os Lançamentos de fato quando o formulário é confirmado.
    """
    org = organizacao_do_usuario(request)
    pendente = request.session.get(SESSION_KEY_EXTRATO_PENDENTE)
    if not pendente:
        messages.error(request, "Nenhum extrato pendente de revisão — envie o arquivo de novo.")
        return redirect("financeiro:extrato_importar")

    banco = get_object_or_404(Banco, pk=pendente["banco_id"], organizacao=org)
    categorias_despesa = list(
        CategoriaFinanceira.objects.filter(organizacao=org, ativo=True)
        .exclude(grupo__in=CategoriaFinanceira.GRUPOS_RECEITA)
    )
    categorias_receita = list(
        CategoriaFinanceira.objects.filter(
            organizacao=org, ativo=True, grupo__in=CategoriaFinanceira.GRUPOS_RECEITA
        )
    )
    lancamentos_existentes = set(
        Lancamento.objects.filter(organizacao=org, banco=banco).values_list("data", "valor")
    )

    linhas = []
    for indice, t in enumerate(pendente["transacoes"]):
        data = datetime.date.fromisoformat(t["data"])
        valor = Decimal(t["valor"])
        categorias = categorias_receita if valor >= 0 else categorias_despesa
        linhas.append({
            "indice": indice,
            "data": data,
            "valor": valor,
            "descricao": t["descricao"],
            "categorias": categorias,
            "duplicada": (data, abs(valor)) in lancamentos_existentes,
            "sugestao": sugerir_categoria(t["descricao"], categorias),
        })

    if request.method == "POST":
        algum_erro = False
        novos_lancamentos = []
        for linha in linhas:
            linha["marcada"] = f"linha_{linha['indice']}" in request.POST
            linha["categoria_selecionada_id"] = request.POST.get(f"categoria_{linha['indice']}", "")
            if not linha["marcada"]:
                continue
            if not linha["categoria_selecionada_id"]:
                messages.error(request, f'Escolha a categoria da linha "{linha["descricao"]}" (ou desmarque ela).')
                algum_erro = True
                continue
            categoria = get_object_or_404(
                CategoriaFinanceira, pk=linha["categoria_selecionada_id"], organizacao=org
            )
            novos_lancamentos.append(Lancamento(
                organizacao=org, data=linha["data"], descricao=linha["descricao"][:255],
                categoria=categoria, banco=banco, valor=abs(linha["valor"]),
                status=Lancamento.Status.REALIZADO,
            ))

        if algum_erro:
            return render(request, "financeiro/extrato_importar_revisar.html", {"banco": banco, "linhas": linhas})

        Lancamento.objects.bulk_create(novos_lancamentos)
        del request.session[SESSION_KEY_EXTRATO_PENDENTE]
        if novos_lancamentos:
            messages.success(request, f"{len(novos_lancamentos)} lançamento(s) importado(s) do extrato.")
        else:
            messages.info(request, "Nenhuma linha foi selecionada — nada foi importado.")
        return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos")

    for linha in linhas:
        linha["marcada"] = not linha["duplicada"]
        linha["categoria_selecionada_id"] = linha["sugestao"].pk if linha["sugestao"] else ""

    return render(request, "financeiro/extrato_importar_revisar.html", {"banco": banco, "linhas": linhas})


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def conciliar_extrato(request):
    """
    Ferramenta só de conferência, não grava nada no sistema: cola o texto do
    extrato do banco (copiado de um PDF ou da tela do internet banking) e
    compara cada Pix recebido com os Recebimentos já lançados, pra achar o
    que caiu na conta mas ainda não foi registrado em nenhuma paciente —
    um raio-x pra guiar o que falta lançar manualmente depois (em "Contas a
    receber" → "Gerenciar" → "Registrar recebimento", do jeito normal).
    O casamento exige valor + data (±3 dias) + nome compatível — só valor e
    data não bastam quando o mesmo valor (ex.: R$100,00) se repete várias
    vezes na semana: sem checar o nome, duas pacientes diferentes acabam
    casando uma com a outra só por coincidência.
    Repasse de maquininha (MT) só é listado à parte, sem tentar casar
    automaticamente — a data do repasse não é a da venda, então um "não
    achei" ali não quer dizer nada sozinho. Aceita o texto colado na mão OU
    o PDF do extrato direto (o texto é extraído dele automaticamente) — os
    dois caem no mesmo "texto" pra conferência.
    """
    org = organizacao_do_usuario(request)
    hoje = datetime.date.today()
    texto = ""
    ano = hoje.year
    resultado = None

    if request.method == "POST":
        texto = request.POST.get("texto", "")
        try:
            ano = int(request.POST.get("ano", hoje.year))
        except ValueError:
            ano = hoje.year

        arquivo_pdf = request.FILES.get("arquivo_pdf")
        if arquivo_pdf:
            try:
                texto = extrair_texto_pdf(arquivo_pdf.read())
            except ValueError as erro:
                messages.error(request, f"Não consegui ler o PDF: {erro}")
                texto = ""

        creditos = extrair_creditos_colados(texto, ano) if texto else []
        if not creditos:
            if texto:
                messages.error(
                    request,
                    "Não consegui achar nenhum crédito nesse texto — confira se é o trecho certo do extrato "
                    "(precisa ter linhas como \"03/11 PIX RECEB.OUTRA IF 100,00C\").",
                )
            elif not arquivo_pdf:
                messages.error(request, "Cola o texto do extrato ou escolhe um arquivo PDF.")
        else:
            pix_diretos = [c for c in creditos if "MT" not in c["tipo"]]
            maquininha = [c for c in creditos if "MT" in c["tipo"]]

            datas = [c["data"] for c in creditos]
            margem = datetime.timedelta(days=3)
            candidatos = list(
                Recebimento.objects.filter(
                    organizacao=org, forma_pagamento=Pagamento.FormaPagamento.PIX,
                    data__gte=min(datas) - margem, data__lte=max(datas) + margem,
                ).select_related("pagamento__paciente")
            )
            usados = set()
            linhas_pix = []
            for credito in sorted(pix_diretos, key=lambda c: c["data"]):
                encontrado = None
                for r in candidatos:
                    if r.pk in usados:
                        continue
                    if r.valor != credito["valor"] or abs((r.data - credito["data"]).days) > 3:
                        continue
                    # Confere o nome também, não só valor+data — com valores
                    # repetidos (ex.: muito R$100,00 na mesma semana), duas
                    # pessoas diferentes acabavam casando uma com a outra só
                    # por coincidência de valor/data.
                    if not nomes_compativeis(credito["nome"], r.pagamento.paciente.nome):
                        continue
                    encontrado = r
                    break
                if encontrado:
                    usados.add(encontrado.pk)
                linhas_pix.append({
                    "data": credito["data"], "nome": credito["nome"], "valor": credito["valor"],
                    "recebimento": encontrado,
                })

            nao_achados = [linha for linha in linhas_pix if not linha["recebimento"]]
            resultado = {
                "linhas_pix": linhas_pix,
                "qtd_pix": len(linhas_pix),
                "qtd_achados": len(linhas_pix) - len(nao_achados),
                "nao_achados": nao_achados,
                "total_nao_achado": sum((linha["valor"] for linha in nao_achados), Decimal("0.00")),
                "maquininha": sorted(maquininha, key=lambda c: c["data"]),
                "total_maquininha": sum((c["valor"] for c in maquininha), Decimal("0.00")),
            }

    return render(request, "financeiro/conciliar_extrato.html", {"texto": texto, "ano": ano, "resultado": resultado})


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def banco_criar(request):
    org = organizacao_do_usuario(request)
    if request.method == "POST":
        form = BancoForm(request.POST, organizacao=org)
        if form.is_valid():
            banco = form.save(commit=False)
            banco.organizacao = org
            banco.save()
            messages.success(request, "Banco cadastrado.")
            return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos")
    else:
        form = BancoForm(organizacao=org)
    return render(request, "financeiro/banco_form.html", {"form": form})


@login_required
@modulo_ativo_obrigatorio("modulo_financeiro_ativo", "Controle Financeiro")
def categoria_criar(request):
    org = organizacao_do_usuario(request)
    if request.method == "POST":
        form = CategoriaFinanceiraForm(request.POST, organizacao=org)
        if form.is_valid():
            categoria = form.save(commit=False)
            categoria.organizacao = org
            categoria.save()
            messages.success(request, "Categoria cadastrada.")
            return redirect(f"{reverse('financeiro:painel')}?aba=lancamentos")
    else:
        form = CategoriaFinanceiraForm(organizacao=org)
    return render(request, "financeiro/categoria_form.html", {"form": form})
