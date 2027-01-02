import calendar
import datetime
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from agenda.models import Consulta
from contas.models import Organizacao, Usuario
from contas.utils import organizacao_do_usuario, usuario_e_administrador
from estoque.models import Venda
from financeiro.models import Pagamento
from financeiro.views import (
    MESES, consultas_agendadas_no_mes, consultas_mes_por_origem_agendamento, detalhe_recebido_no_periodo,
    previsao_parcelas_por_mes, recebido_no_periodo, totais_fechamentos_mes,
)
from leads.forms import RegistroSocialSellingForm
from leads.models import HistoricoLead, Lead, RegistroSocialSelling
from pacientes.models import Paciente
from programas.models import Acompanhamento

from .forms import ContratoMentoriaForm, ParcelaMentoriaForm, VendaKitMentoraForm
from .models import (
    ContratoMentoria, ParcelaMentoria, VendaKitMentora, totais_mentoria_no_periodo,
    totais_vendas_kit_mentora_no_periodo,
)

BADGE_POR_ETAPA = {
    Lead.Etapa.NOVO: "1º contato",
    Lead.Etapa.CONTATO_1: "1º contato",
    Lead.Etapa.CONTATO_2: "2º contato",
    Lead.Etapa.CONTATO_3: "3º contato — prova social",
    Lead.Etapa.CONTATO_4: "4º contato — encerramento",
}


def _leads_agendados_no_mes(org, ano, mes, pessoa):
    """
    Leads distintos que `pessoa` agendou no mês (um só por lead, mesmo que
    ela tenha mexido nele mais de uma vez), já com a situação da consulta
    vinculada — é a base tanto da comissão da SDR (só conta quem realmente
    compareceu à consulta, não qualquer agendamento: se a paciente não
    aparece, não gera comissão, mesmo que tenha pago algum sinal) quanto da
    conferência da administradora.

    "compareceu" é None enquanto a consulta ainda não aconteceu (segue
    pendente até o profissional marcar o desfecho) — só vira True quando
    alguma consulta de diagnóstico foi marcada como Realizada, e False
    quando foi marcada como Não compareceu (nesse caso, o motivo preenchido
    na consulta — se houver — vem em "motivo", pra explicar pra SDR por que
    aquele agendamento não entrou na comissão). Como a comissão é paga pelo
    mês do agendamento mas a consulta pode acontecer só num mês seguinte,
    quem fechar a comissão deve conferir de novo, mais pra frente, os leads
    que ainda estavam pendentes.

    Leads de origem marcada como "para mentoria" (profissional interessado
    em fazer a mentoria, não paciente da clínica) nem entram na lista — não
    são da mesma natureza de um agendamento de consulta e nunca geram
    comissão de agendamento.

    Só considera consulta de diagnóstico (tipo_consulta com
    conta_para_fechamento=True) — a comissão da SDR é só por agendamento de
    consulta de diagnóstico, não por qualquer outro tipo de consulta que o
    lead acabe tendo vinculada.
    """
    historico = (
        HistoricoLead.objects.filter(
            lead__organizacao=org, tipo=HistoricoLead.Tipo.AGENDAMENTO, responsavel=pessoa,
            data_hora__year=ano, data_hora__month=mes,
        )
        .exclude(lead__origem__para_mentoria=True)
        .select_related("lead").order_by("lead_id", "data_hora")
    )
    vistos = set()
    linhas = []
    for h in historico:
        if h.lead_id in vistos:
            continue
        vistos.add(h.lead_id)
        consultas_ativas = list(
            h.lead.consultas.filter(tipo_consulta__conta_para_fechamento=True)
            .exclude(status=Consulta.Status.CANCELADA).exclude(reagendamentos__isnull=False)
        )
        compareceu = None
        motivo = ""
        for consulta in consultas_ativas:
            if consulta.status == Consulta.Status.REALIZADA:
                compareceu = True
                motivo = ""
                break
            if consulta.status == Consulta.Status.NAO_COMPARECEU:
                compareceu = False
                motivo = consulta.motivo_cancelamento
        linhas.append({"historico": h, "lead": h.lead, "compareceu": compareceu, "motivo": motivo})
    return linhas


def _descontos_pendentes_comissao(org, pessoa):
    """
    Agendamentos de `pessoa` (qualquer mês — a comissão às vezes já foi paga
    antes de saber o desfecho da consulta) cuja consulta virou "Não
    compareceu" depois e ainda não teve o desconto aplicado numa folha de
    pagamento (Consulta.comissao_descontada). Assim que a administradora
    marcar "já descontei", some dessa lista pra sempre — não é recalculado
    por mês, é um desconto único por consulta.
    """
    historico = (
        HistoricoLead.objects.filter(
            lead__organizacao=org, tipo=HistoricoLead.Tipo.AGENDAMENTO, responsavel=pessoa,
        )
        .exclude(lead__origem__para_mentoria=True)
        .select_related("lead").order_by("lead_id", "data_hora")
    )
    vistos = set()
    linhas = []
    for h in historico:
        if h.lead_id in vistos:
            continue
        vistos.add(h.lead_id)
        consulta_nao_compareceu = (
            h.lead.consultas.filter(
                tipo_consulta__conta_para_fechamento=True,
                status=Consulta.Status.NAO_COMPARECEU,
                comissao_descontada=False,
            )
            .exclude(reagendamentos__isnull=False)
            .order_by("-data_hora").first()
        )
        if consulta_nao_compareceu:
            linhas.append({"historico": h, "lead": h.lead, "consulta": consulta_nao_compareceu})
    return linhas


def _linha_da_fila(lead, hoje):
    pausa = lead.pausa_ativa
    if pausa and pausa.data_retomada_prevista <= hoje:
        subtitulo = (
            "Pediu para ser chamada(o) hoje" if pausa.data_retomada_prevista == hoje
            else "Retomada de cadência atrasada"
        )
        return {"lead": lead, "badge": "Retomar cadência", "subtitulo": subtitulo}

    if lead.etapa == Lead.Etapa.NOVO:
        entrada_local = timezone.localtime(lead.entrou_em)
        if entrada_local.date() == hoje:
            subtitulo = f"Entrou hoje às {entrada_local:%H:%M}"
        else:
            subtitulo = f"Entrou em {entrada_local:%d/%m}"
    elif lead.ultimo_contato_em:
        dias = (hoje - timezone.localtime(lead.ultimo_contato_em).date()).days
        if dias <= 0:
            subtitulo = "Contato feito hoje"
        elif dias == 1:
            subtitulo = "Último contato ontem"
        else:
            subtitulo = f"Sem resposta há {dias} dias"
    else:
        subtitulo = "Aguardando contato"

    return {
        "lead": lead,
        "badge": BADGE_POR_ETAPA.get(lead.etapa, lead.get_etapa_display()),
        "subtitulo": subtitulo,
    }


@login_required
def home(request):
    org = organizacao_do_usuario(request)
    hoje = timezone.localdate()
    inicio_hoje = timezone.make_aware(datetime.datetime.combine(hoje, datetime.time.min))
    fim_hoje = inicio_hoje + datetime.timedelta(days=1)

    leads_ativos = Lead.objects.filter(
        organizacao=org, status__in=[Lead.Status.PENDENTE, Lead.Status.EM_ANDAMENTO]
    ).select_related("origem")
    leads_pausados_hoje = Lead.objects.filter(
        organizacao=org, status=Lead.Status.PAUSADO,
        pausas__retomado_em__isnull=True,
        pausas__data_retomada_prevista__lte=hoje,
    ).select_related("origem").distinct()

    fila = sorted(
        [_linha_da_fila(lead, hoje) for lead in list(leads_ativos) + list(leads_pausados_hoje)],
        key=lambda item: item["lead"].entrou_em,
    )

    limite_parado = timezone.now() - datetime.timedelta(days=org.dias_lead_parado)
    leads_parados = leads_ativos.filter(atualizado_em__lte=limite_parado).order_by("atualizado_em")

    # Agrupado por etapa — sem isso, dava pra ver que tem N leads parados no
    # total, mas não dava pra responder "onde estão parados, especificamente
    # quem já passou o valor da consulta?" sem abrir o board e contar card
    # por card. Mostra todos (sem cortar em 12), pra não esconder quem está
    # parado numa etapa só porque outra etapa tem mais gente parada há mais
    # tempo.
    rotulos_etapa = dict(Lead.Etapa.choices)
    leads_por_etapa = {}
    for lead in leads_parados:
        leads_por_etapa.setdefault(lead.etapa, []).append(lead)
    leads_parados_por_etapa = [
        {
            "etapa": rotulos_etapa.get(etapa_valor, etapa_valor),
            "total": len(leads_da_etapa),
            "leads": [
                {"lead": lead, "dias": (hoje - timezone.localtime(lead.atualizado_em).date()).days}
                for lead in leads_da_etapa
            ],
        }
        for etapa_valor in Lead.ETAPAS_KANBAN
        for leads_da_etapa in [leads_por_etapa.get(etapa_valor, [])]
        if leads_da_etapa
    ]

    alertas_acompanhamentos = []
    for acomp in Acompanhamento.objects.filter(
        organizacao=org, status__in=Acompanhamento.STATUS_ATIVOS
    ).select_related("paciente"):
        for alerta in acomp.alertas():
            alertas_acompanhamentos.append({"acompanhamento": acomp, "texto": alerta})

    organizacoes_acesso_vencendo = []
    if request.user.is_superuser:
        # Contrato de acesso por tempo determinado (ex.: mentorada que pagou
        # 1 ano de acesso ao sistema) — avisa com 30 dias de antecedência e
        # continua avisando se já passou, pra administradora não perder o
        # momento de renovar ou desativar o acesso.
        limite_aviso = hoje + datetime.timedelta(days=30)
        for outra_org in Organizacao.objects.filter(
            acesso_valido_ate__isnull=False, acesso_valido_ate__lte=limite_aviso,
        ).order_by("acesso_valido_ate"):
            dias = (outra_org.acesso_valido_ate - hoje).days
            organizacoes_acesso_vencendo.append({
                "organizacao": outra_org,
                "dias": abs(dias),
                "vencido": dias < 0,
            })

    contexto = {
        "org": org,
        "hoje": hoje,
        "organizacoes_acesso_vencendo": organizacoes_acesso_vencendo,
        "usuario_e_administrador": usuario_e_administrador(request),
        "novos_hoje": leads_ativos.filter(etapa=Lead.Etapa.NOVO, entrou_em__date=hoje).count(),
        "contato_1": leads_ativos.filter(etapa=Lead.Etapa.CONTATO_1).count(),
        "contato_2": leads_ativos.filter(etapa=Lead.Etapa.CONTATO_2).count(),
        "contato_3": leads_ativos.filter(etapa=Lead.Etapa.CONTATO_3).count(),
        "contato_4": leads_ativos.filter(etapa=Lead.Etapa.CONTATO_4).count(),
        "retomar_hoje": leads_pausados_hoje.count(),
        "atrasados": [lead for lead in leads_ativos if lead.esta_atrasado],
        "leads_parados_por_etapa": leads_parados_por_etapa,
        "total_leads_parados": len(leads_parados),
        "dias_lead_parado": org.dias_lead_parado,
        "fila": fila[:12],
        "alertas_acompanhamentos": alertas_acompanhamentos[:10],
        "consultas_hoje": Consulta.objects.filter(
            organizacao=org, data_hora__gte=inicio_hoje, data_hora__lt=fim_hoje
        ).exclude(status=Consulta.Status.CANCELADA).select_related(
            "paciente", "profissional", "tipo_consulta"
        ).order_by("data_hora"),
        "pagamentos_pendentes": Pagamento.objects.filter(
            organizacao=org, status=Pagamento.Status.PENDENTE
        ).order_by("data_vencimento")[:10],
    }

    if request.user.papel != Usuario.Papel.COMERCIAL:
        # Valor de produtos vendidos hoje — só pra dar uma visão do dia aqui
        # na home, sem entrar na meta do mês (que é só de tratamento/consulta).
        vendas_hoje = list(Venda.objects.filter(organizacao=org, data=hoje).prefetch_related("itens"))
        contexto["qtd_vendas_produtos_hoje"] = len(vendas_hoje)
        contexto["valor_vendas_produtos_hoje"] = sum((v.valor_total for v in vendas_hoje), Decimal("0.00"))

    if org.modulo_financeiro_ativo and request.user.papel != Usuario.Papel.COMERCIAL:
        totais_mes_atual = totais_fechamentos_mes(org, hoje.year, hoje.month)
        # A meta é sobre dinheiro em caixa, não sobre valor fechado/contratado —
        # tratamento ou consulta com saldo a receber não entra até ser pago. Por
        # isso usa recebido_no_periodo (soma pela data de cada recebimento) em
        # vez do total_recebido_geral de totais_fechamentos_mes, que contaria
        # errado um sinal pago num mês pra reservar consulta de outro mês.
        faturado = recebido_no_periodo(org, hoje.year, hoje.month)
        qtd_fechamentos_pagos = sum(1 for t in totais_mes_atual["tratamentos"] if t.total_recebido > 0)
        # "Consultas já pagas" é a meta de agendamento da SDR — conta pela
        # data em que a consulta foi marcada no sistema, não pela data da
        # consulta em si (ver consultas_agendadas_no_mes).
        todas_consultas_agendadas_mes = consultas_agendadas_no_mes(org, hoje.year, hoje.month)
        consultas_agendadas = [c for c in todas_consultas_agendadas_mes if c.total_recebido > 0]
        consultas_sem_recebimento = [c for c in todas_consultas_agendadas_mes if c.total_recebido <= 0]
        qtd_consultas_pagas = len(consultas_agendadas)
        # Venda de produto é um negócio à parte do agendamento (não tem meta
        # de quantidade/fechamento própria), mas o dinheiro que ela traz é
        # caixa da mesma empresa — por isso já soma dentro de "faturado"
        # (recebido_no_periodo não distingue a origem do recebimento). Essas
        # duas linhas só dão visão de quanto disso é produto, pelo valor
        # vendido (bruto) no mês — sem criar uma meta de produto separada.
        vendas_produtos_mes = list(
            Venda.objects.filter(organizacao=org, data__year=hoje.year, data__month=hoje.month)
            .prefetch_related("itens")
        )
        qtd_vendas_produtos_mes = len(vendas_produtos_mes)
        valor_vendas_produtos_mes = sum((v.valor_total for v in vendas_produtos_mes), Decimal("0.00"))
        faltam_faturamento = max(org.meta_faturamento_mensal - faturado, Decimal("0.00"))
        faltam_consultas = max(org.meta_consultas_mensal - qtd_consultas_pagas, 0)
        faltam_fechamentos = max(org.meta_fechamentos_mensal - qtd_fechamentos_pagos, 0)
        contexto["meta_mes"] = {
            "meta_faturamento": org.meta_faturamento_mensal,
            "faturado": faturado,
            "faltam_faturamento": faltam_faturamento,
            "percentual_faturamento": min(
                round(faturado / org.meta_faturamento_mensal * 100) if org.meta_faturamento_mensal else 0,
                100,
            ),
            "meta_consultas": org.meta_consultas_mensal,
            "qtd_consultas": qtd_consultas_pagas,
            "faltam_consultas": faltam_consultas,
            "detalhe_consultas_agendadas": consultas_agendadas,
            "detalhe_consultas_sem_recebimento": consultas_sem_recebimento,
            "meta_fechamentos": org.meta_fechamentos_mensal,
            "qtd_fechamentos": qtd_fechamentos_pagos,
            "faltam_fechamentos": faltam_fechamentos,
            "detalhe_recebimentos": detalhe_recebido_no_periodo(org, hoje.year, hoje.month),
            # Visão geral do mês (valor vendido e consultas), pra não precisar
            # ir no Financeiro só pra ver esses números — mesma fonte da
            # Financeiro → "Relatório por paciente" → "Tratamentos fechados e
            # consultas", pra não ter dois números diferentes pra mesma coisa.
            "total_vendas_mes": totais_mes_atual["total_geral"],
            "qtd_consultas_mes": totais_mes_atual["qtd_consultas"],
            "qtd_consultas_realizadas_mes": totais_mes_atual["qtd_consultas_realizadas"],
            # De onde vem o "Valor total vendido este mês" — cada tratamento
            # fechado e cada consulta cobrada que compõem esse total, pra dar
            # pra conferir item por item (mesmo padrão do detalhamento do
            # "Recebido este mês" abaixo).
            "detalhe_vendas_tratamentos_mes": totais_mes_atual["tratamentos"],
            "detalhe_vendas_consultas_mes": totais_mes_atual["consultas"],
            "qtd_vendas_produtos_mes": qtd_vendas_produtos_mes,
            "valor_vendas_produtos_mes": valor_vendas_produtos_mes,
            # Parcelas futuras já cadastradas (ex.: tratamento em 3x, uma por
            # mês) — visão de quanto deve entrar em cada mês à frente, só do
            # que já foi programado manualmente em "Contas a receber".
            "previsao_recebimentos": previsao_parcelas_por_mes(org),
            # Quantos agendamentos de diagnóstico a SDR fez neste mês, não
            # importa quando a consulta vai acontecer nem se já foi paga —
            # é o volume de trabalho de agendamento puro (qtd_consultas, logo
            # acima, já é só a fatia disso que também está paga).
            "qtd_consultas_agendadas_no_mes": len(todas_consultas_agendadas_mes),
        }
        # Das consultas que vão acontecer neste mês, quais já tinham sido
        # agendadas num mês anterior — pra deixar claro quando o trabalho de
        # agendamento de um mês só "fecha" (vira consulta de fato) no mês
        # seguinte, em vez de ficar escondido dentro de um número só.
        consultas_por_origem = consultas_mes_por_origem_agendamento(org, hoje.year, hoje.month)
        contexto["meta_mes"]["qtd_consultas_agendadas_mes_anterior"] = len(consultas_por_origem["de_mes_anterior"])
        contexto["meta_mes"]["detalhe_consultas_agendadas_mes_anterior"] = consultas_por_origem["de_mes_anterior"]
        if request.user.is_superuser:
            ultimo_dia_mes = calendar.monthrange(hoje.year, hoje.month)[1]
            inicio_mes = hoje.replace(day=1)
            fim_mes = hoje.replace(day=ultimo_dia_mes)
            contexto["meta_mes"]["vendas_kit_mentora"] = totais_vendas_kit_mentora_no_periodo(
                org, inicio_mes, fim_mes
            )
            contexto["meta_mes"]["mentoria"] = totais_mentoria_no_periodo(org, inicio_mes, fim_mes)
            contexto["meta_mes"]["parcelas_mentoria_previstas"] = list(
                ParcelaMentoria.objects.filter(
                    contrato__organizacao=org, data_pagamento__isnull=True,
                ).select_related("contrato__mentorada").order_by("data_prevista")[:10]
            )

            # Lista (por pessoa) dos leads agendados no mês, do jeito que a
            # comissão da SDR é calculada — mostra quais compareceram (contam
            # comissão), quais não compareceram e quais ainda estão
            # pendentes (consulta nem aconteceu ainda), pra administradora
            # conferir sem precisar logar como a pessoa.
            detalhe_agendamentos_por_pessoa = []
            for pessoa in Usuario.objects.filter(
                organizacao=org, papel=Usuario.Papel.COMERCIAL, is_active=True
            ).order_by("first_name", "username"):
                linhas_pessoa = _leads_agendados_no_mes(org, hoje.year, hoje.month, pessoa)
                if linhas_pessoa:
                    # .date() direto no datetime (aware, em UTC) compararia
                    # errado perto da virada do dia — São Paulo é UTC-3, então
                    # nas primeiras horas do dia em UTC ainda é "ontem" aqui.
                    # timezone.localtime() converte pro fuso certo antes de
                    # pegar a data, pra "hoje" bater com o que a pessoa vê no
                    # relógio dela.
                    for l in linhas_pessoa:
                        l["hoje"] = timezone.localtime(l["historico"].data_hora).date() == hoje
                    detalhe_agendamentos_por_pessoa.append({
                        "pessoa": pessoa,
                        "leads": linhas_pessoa,
                        "total": len(linhas_pessoa),
                        "total_pagos": sum(1 for l in linhas_pessoa if l["compareceu"]),
                        # Pra conferir rápido contra o extrato/maquininha do dia,
                        # sem precisar abrir a lista do mês inteiro e procurar
                        # a mão a data de hoje entre todos os leads.
                        "total_hoje": sum(1 for l in linhas_pessoa if l["hoje"]),
                    })
            contexto["meta_mes"]["detalhe_agendamentos_por_pessoa"] = detalhe_agendamentos_por_pessoa

    if org.modulo_programas_ativo and request.user.papel != Usuario.Papel.COMERCIAL:
        contexto["total_fila_fechamento"] = Paciente.objects.filter(
            organizacao=org,
            consultas__status=Consulta.Status.REALIZADA,
            consultas__tipo_consulta__conta_para_fechamento=True,
            fechamento_descartado_em__isnull=True,
        ).exclude(
            acompanhamentos__status__in=Acompanhamento.STATUS_ATIVOS
        ).distinct().count()

    if request.user.papel == Usuario.Papel.COMERCIAL:
        # Um lead só conta comissão se a consulta foi realmente realizada —
        # agendamento sem comparecimento não gera comissão, mesmo que tenha
        # pago algum sinal (ver _leads_agendados_no_mes). Como a consulta às
        # vezes só acontece num mês seguinte ao do agendamento, um lead pode
        # ficar "pendente" (nem compareceu nem foi marcado como não
        # compareceu ainda) até lá — some da comissão deste mês, mas não é
        # um não comparecimento definitivo. Um lead só é contado uma vez,
        # mesmo que ela tenha mexido nele mais de uma vez no mês.
        linhas_agendamentos = _leads_agendados_no_mes(org, hoje.year, hoje.month, request.user)
        agendamentos_mes = sum(1 for l in linhas_agendamentos if l["compareceu"])
        agendamentos_sem_pagamento = [l for l in linhas_agendamentos if not l["compareceu"]]
        comissao_agendamentos = agendamentos_mes * request.user.comissao_por_agendamento
        contexto["remuneracao"] = {
            "fixo_mensal": request.user.comissao_fixo_mensal,
            "valor_por_agendamento": request.user.comissao_por_agendamento,
            "agendamentos_mes": agendamentos_mes,
            "detalhe_agendamentos": linhas_agendamentos,
            "agendamentos_sem_pagamento": agendamentos_sem_pagamento,
            "comissao_agendamentos": comissao_agendamentos,
            "total_mes": request.user.comissao_fixo_mensal + comissao_agendamentos,
        }
        registro_hoje = RegistroSocialSelling.objects.filter(
            organizacao=org, usuario=request.user, data=hoje,
        ).first()
        contexto["form_social_selling"] = RegistroSocialSellingForm(instance=registro_hoje)
    else:
        campos_social = ["seguidores_novos", "pessoas_chamadas", "pessoas_responderam", "contatos_conseguidos"]
        registros_hoje = {
            r.usuario_id: r for r in RegistroSocialSelling.objects.filter(organizacao=org, data=hoje)
        }
        totais_mes = {
            r["usuario_id"]: r for r in RegistroSocialSelling.objects.filter(
                organizacao=org, data__year=hoje.year, data__month=hoje.month,
            ).values("usuario_id").annotate(**{campo: Sum(campo) for campo in campos_social})
        }
        # Contadores automáticos, direto do histórico do lead — não dependem
        # de ninguém digitar nada: "chamados" conta lead distinta com
        # WhatsApp enviado ou ligação registrada pelo CRM hoje; "movimentações"
        # conta lead distinta que mudou de etapa/status hoje por ação da pessoa.
        chamados_hoje = {
            row["responsavel_id"]: row["total"]
            for row in (
                HistoricoLead.objects.filter(
                    lead__organizacao=org, responsavel__isnull=False,
                    tipo__in=[HistoricoLead.Tipo.WHATSAPP, HistoricoLead.Tipo.LIGACAO],
                    data_hora__gte=inicio_hoje, data_hora__lt=fim_hoje,
                )
                .values("responsavel_id")
                .annotate(total=Count("lead_id", distinct=True))
            )
        }
        movimentacoes_hoje = {
            row["responsavel_id"]: row["total"]
            for row in (
                HistoricoLead.objects.filter(
                    lead__organizacao=org, responsavel__isnull=False,
                    tipo=HistoricoLead.Tipo.STATUS,
                    data_hora__gte=inicio_hoje, data_hora__lt=fim_hoje,
                )
                .values("responsavel_id")
                .annotate(total=Count("lead_id", distinct=True))
            )
        }
        equipe_social = [
            {
                "usuario": sdr,
                "hoje": registros_hoje.get(sdr.pk),
                "mes": totais_mes.get(sdr.pk),
                "chamados_hoje": chamados_hoje.get(sdr.pk, 0),
                "movimentacoes_hoje": movimentacoes_hoje.get(sdr.pk, 0),
            }
            for sdr in Usuario.objects.filter(organizacao=org, papel=Usuario.Papel.COMERCIAL, is_active=True)
        ]
        if equipe_social:
            contexto["equipe_social_selling"] = equipe_social

    return render(request, "core/home.html", contexto)


@login_required
def indicadores(request):
    org = organizacao_do_usuario(request)
    hoje = timezone.localdate()

    todos_periodos = request.GET.get("todos_periodos") == "1"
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

    leads_qs = Lead.objects.filter(organizacao=org)
    consultas_qs = Consulta.objects.filter(organizacao=org)
    if not todos_periodos:
        ultimo_dia = calendar.monthrange(ano, mes)[1]
        data_inicio = datetime.date(ano, mes, 1)
        data_fim = datetime.date(ano, mes, ultimo_dia)
        leads_qs = leads_qs.filter(entrou_em__date__gte=data_inicio, entrou_em__date__lte=data_fim)
        consultas_qs = consultas_qs.filter(data_hora__date__gte=data_inicio, data_hora__date__lte=data_fim)

    por_status = leads_qs.values("status").annotate(total=Count("id")).order_by("-total")
    por_origem = leads_qs.values("origem__nome").annotate(total=Count("id")).order_by("-total")
    por_motivo_perda = (
        leads_qs.filter(status=Lead.Status.PERDIDA, perdido_motivo__isnull=False)
        .values("perdido_motivo__nome")
        .annotate(total=Count("id"))
        .order_by("-total")
    )
    consultas_por_status = (
        consultas_qs.values("status").annotate(total=Count("id")).order_by("-total")
    )

    status_labels = dict(Lead.Status.choices)

    contexto = {
        "total_leads": leads_qs.count(),
        "por_status": [
            {"label": status_labels.get(r["status"], r["status"]), "total": r["total"]}
            for r in por_status
        ],
        "por_origem": por_origem,
        "por_motivo_perda": por_motivo_perda,
        "consultas_por_status": [
            {"label": dict(Consulta.Status.choices).get(r["status"], r["status"]), "total": r["total"]}
            for r in consultas_por_status
        ],
        "ano": ano,
        "mes": mes,
        "mes_nome": dict(MESES)[mes],
        "meses": MESES,
        "anos": range(hoje.year - 3, hoje.year + 2),
        "todos_periodos": todos_periodos,
    }
    return render(request, "core/indicadores.html", contexto)


@login_required
def painel_mentoradas(request):
    """
    Visão geral só pra administradora geral (mentora) — os números
    principais de cada clínica mentorada lado a lado, sem precisar entrar
    organização por organização nem vasculhar o /admin/ bruto.
    """
    if not request.user.is_superuser:
        messages.error(request, "Só a administradora geral pode ver o painel de mentoradas.")
        return redirect("core:home")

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

    clinicas = []
    for org in Organizacao.objects.filter(ativo=True).order_by("nome"):
        totais = totais_fechamentos_mes(org, ano, mes)
        faturado = recebido_no_periodo(org, ano, mes)
        meta = org.meta_faturamento_mensal
        clinicas.append({
            "org": org,
            "faturado": faturado,
            "meta": meta,
            "percentual_meta": min(round(faturado / meta * 100) if meta else 0, 100),
            "qtd_consultas": totais["qtd_consultas"],
            "meta_consultas": org.meta_consultas_mensal,
            "qtd_fechamentos": totais["qtd_tratamentos"],
            "meta_fechamentos": org.meta_fechamentos_mensal,
        })

    contexto = {
        "ano": ano,
        "mes": mes,
        "mes_nome": dict(MESES)[mes],
        "meses": MESES,
        "anos": range(hoje.year - 3, hoje.year + 2),
        "clinicas": clinicas,
    }
    return render(request, "core/painel_mentoradas.html", contexto)


@login_required
def vendas_kit_mentoradas(request):
    """
    Controle de venda de kit/produto da Cláudia pras organizações
    mentoradas — negócio à parte da clínica em si (cada mentorada compra
    pra revender às próprias pacientes). Só a administradora geral vê isso.
    """
    if not request.user.is_superuser:
        messages.error(request, "Só a administradora geral pode ver essa página.")
        return redirect("core:home")

    org = organizacao_do_usuario(request)

    if request.method == "POST":
        form = VendaKitMentoraForm(request.POST, organizacao=org)
        if form.is_valid():
            venda = form.save(commit=False)
            venda.organizacao = org
            venda.save()
            form.save_m2m()
            produtos_negativos = []
            for produto in venda.produtos.all():
                produto.estoque_atual = produto.estoque_atual - venda.quantidade
                produto.save(update_fields=["estoque_atual"])
                if produto.estoque_atual < 0:
                    produtos_negativos.append(produto.nome)
            if produtos_negativos:
                messages.warning(
                    request,
                    "Venda registrada, mas o estoque de "
                    + ", ".join(f'"{nome}"' for nome in produtos_negativos)
                    + " ficou negativo — o estoque atual estava contando a menos do que o que "
                    "realmente tinha. Ajuste com uma entrada de estoque.",
                )
            else:
                messages.success(request, "Venda registrada.")
            return redirect("core:vendas_kit_mentoradas")
    else:
        form = VendaKitMentoraForm(organizacao=org, initial={"data_venda": timezone.localdate()})

    vendas = list(
        VendaKitMentora.objects.filter(organizacao=org).select_related("mentorada").prefetch_related("produtos")
    )

    hoje = timezone.localdate()
    for venda in vendas:
        venda.previsao_vencida = bool(
            venda.previsao_proxima_compra and venda.previsao_proxima_compra <= hoje
        )

    resumo_por_mentorada = {}
    for venda in vendas:
        resumo = resumo_por_mentorada.setdefault(venda.mentorada_id, {
            "mentorada": venda.mentorada,
            "total_comprado": Decimal("0.00"),
            "total_pago": Decimal("0.00"),
            "total_pendente": Decimal("0.00"),
            "ultima_compra": None,
        })
        resumo["total_comprado"] += venda.valor_total
        resumo["total_pago"] += venda.valor_pago
        resumo["total_pendente"] += venda.saldo_pendente
        if resumo["ultima_compra"] is None or venda.data_venda > resumo["ultima_compra"]:
            resumo["ultima_compra"] = venda.data_venda
    for resumo in resumo_por_mentorada.values():
        resumo["dias_desde_ultima_compra"] = (
            (hoje - resumo["ultima_compra"]).days if resumo["ultima_compra"] else None
        )
    resumos = sorted(resumo_por_mentorada.values(), key=lambda r: r["mentorada"].nome)

    contexto = {
        "form": form,
        "vendas": vendas,
        "resumos": resumos,
        "hoje": hoje,
    }
    return render(request, "core/vendas_kit_mentoradas.html", contexto)


@login_required
@require_POST
def vendas_kit_mentora_editar(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Só a administradora geral pode alterar isso.")
        return redirect("core:home")
    org = organizacao_do_usuario(request)
    venda = get_object_or_404(VendaKitMentora, pk=pk, organizacao=org)
    try:
        venda.valor_pago = Decimal(request.POST.get("valor_pago", "0") or "0")
    except Exception:
        messages.error(request, "Valor pago inválido.")
        return redirect("core:vendas_kit_mentoradas")
    venda.data_pagamento_restante = request.POST.get("data_pagamento_restante") or None
    venda.previsao_proxima_compra = request.POST.get("previsao_proxima_compra") or None
    venda.save(update_fields=["valor_pago", "data_pagamento_restante", "previsao_proxima_compra"])
    messages.success(request, "Venda atualizada.")
    return redirect("core:vendas_kit_mentoradas")


@login_required
@require_POST
def vendas_kit_mentora_excluir(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Só a administradora geral pode excluir isso.")
        return redirect("core:home")
    org = organizacao_do_usuario(request)
    venda = get_object_or_404(VendaKitMentora, pk=pk, organizacao=org)
    produtos = list(venda.produtos.all())
    if produtos:
        for produto in produtos:
            produto.estoque_atual = produto.estoque_atual + venda.quantidade
            produto.save(update_fields=["estoque_atual"])
        venda.delete()
        messages.success(request, "Venda excluída — a quantidade voltou pro seu estoque.")
    else:
        venda.delete()
        messages.success(request, "Venda excluída.")
    return redirect("core:vendas_kit_mentoradas")


@login_required
def pagamentos_mentoria(request):
    """
    Controle do contrato de mentoria de cada organização mentorada — quanto
    foi combinado no total, quanto já entrou e o que falta, já que cada uma
    paga aos poucos conforme bate as próprias metas (não é parcela fixa).
    Só a administradora geral vê isso.
    """
    if not request.user.is_superuser:
        messages.error(request, "Só a administradora geral pode ver essa página.")
        return redirect("core:home")

    org = organizacao_do_usuario(request)

    if request.method == "POST" and request.POST.get("acao") == "novo_contrato":
        form_contrato = ContratoMentoriaForm(request.POST, organizacao=org)
        form_parcela = ParcelaMentoriaForm(organizacao=org)
        if form_contrato.is_valid():
            contrato = form_contrato.save(commit=False)
            contrato.organizacao = org
            contrato.save()
            messages.success(request, "Contrato de mentoria registrado.")
            return redirect("core:pagamentos_mentoria")
    elif request.method == "POST" and request.POST.get("acao") == "nova_parcela":
        form_contrato = ContratoMentoriaForm(organizacao=org)
        form_parcela = ParcelaMentoriaForm(request.POST, organizacao=org)
        if form_parcela.is_valid():
            form_parcela.save()
            messages.success(request, "Parcela registrada.")
            return redirect("core:pagamentos_mentoria")
    else:
        form_contrato = ContratoMentoriaForm(organizacao=org)
        form_parcela = ParcelaMentoriaForm(organizacao=org)

    contratos = list(
        ContratoMentoria.objects.filter(organizacao=org)
        .select_related("mentorada").prefetch_related("parcelas")
    )
    hoje = timezone.localdate()
    for contrato in contratos:
        parcelas = sorted(
            contrato.parcelas.all(),
            key=lambda p: p.data_pagamento or p.data_prevista or hoje,
            reverse=True,
        )
        contrato.parcelas_ordenadas = parcelas
        contrato.proximas_previstas = [p for p in parcelas if not p.paga]

    contexto = {
        "form_contrato": form_contrato,
        "form_parcela": form_parcela,
        "contratos": contratos,
        "hoje": hoje,
    }
    return render(request, "core/pagamentos_mentoria.html", contexto)


@login_required
@require_POST
def pagamentos_mentoria_parcela_editar(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Só a administradora geral pode alterar isso.")
        return redirect("core:home")
    org = organizacao_do_usuario(request)
    parcela = get_object_or_404(ParcelaMentoria, pk=pk, contrato__organizacao=org)
    try:
        parcela.valor = Decimal(request.POST.get("valor", "0") or "0")
    except Exception:
        messages.error(request, "Valor inválido.")
        return redirect("core:pagamentos_mentoria")
    parcela.data_prevista = request.POST.get("data_prevista") or None
    parcela.data_pagamento = request.POST.get("data_pagamento") or None
    parcela.save(update_fields=["valor", "data_prevista", "data_pagamento"])
    messages.success(request, "Parcela atualizada.")
    return redirect("core:pagamentos_mentoria")


@login_required
@require_POST
def pagamentos_mentoria_parcela_excluir(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Só a administradora geral pode excluir isso.")
        return redirect("core:home")
    org = organizacao_do_usuario(request)
    parcela = get_object_or_404(ParcelaMentoria, pk=pk, contrato__organizacao=org)
    parcela.delete()
    messages.success(request, "Parcela excluída.")
    return redirect("core:pagamentos_mentoria")


@login_required
def em_breve(request, modulo):
    return render(request, "core/em_breve.html", {"modulo": modulo})
