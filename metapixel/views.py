from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from contas.utils import modulo_ativo_obrigatorio, organizacao_do_usuario

from .models import EventoMetaCapi


@login_required
@modulo_ativo_obrigatorio("modulo_leads_ativo", "CRM de leads")
def log_eventos(request):
    """Tela simples pra ver o que foi mandado pro Meta — com filtro por origem (ver PDF da Beatriz, regras de robustez)."""
    org = organizacao_do_usuario(request)
    eventos = EventoMetaCapi.objects.filter(organizacao=org).select_related("lead")

    origem_filtro = request.GET.get("origem", "").strip()
    if origem_filtro:
        eventos = eventos.filter(origem_nome=origem_filtro)

    origens = (
        EventoMetaCapi.objects.filter(organizacao=org)
        .exclude(origem_nome="")
        .order_by("origem_nome")
        .values_list("origem_nome", flat=True)
        .distinct()
    )

    token = settings.META_CAPI_TOKEN
    contexto = {
        "eventos": eventos[:300],
        "origens": origens,
        "origem_filtro": origem_filtro,
        "token_configurado": bool(token),
        "token_ultimos_4": token[-4:] if token else "",
        "modo_teste_ativo": bool(settings.META_TEST_EVENT_CODE),
        "dataset_id_configurado": bool(settings.META_DATASET_ID),
    }
    return render(request, "metapixel/log_eventos.html", contexto)
