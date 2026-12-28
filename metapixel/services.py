"""
Envio de eventos de conversão (Schedule/Purchase) pra API de Conversões do
Meta — chamado de dois lugares só: `Lead.marcar_agendada` (leads/models.py)
e `Acompanhamento.iniciar` (programas/models.py). Ver o PDF da Beatriz
("Integração CRM Clínica Cláudia → Meta") pra todas as regras seguidas
aqui.

Pensado pra NUNCA travar quem chamou: sem token configurado, não faz nada;
com token, dispara o envio de verdade numa thread separada (o ciclo da
view/model não espera o Meta responder) e tenta até 3 vezes com espera
crescente antes de desistir. Erro de rede ou do Meta nunca sobe como
exceção pra quem chamou — fica só registrado no log (EventoMetaCapi).
"""

import hashlib
import re
import threading
import time
import unicodedata

import requests
from django.conf import settings
from django.utils import timezone

from .models import EventoMetaCapi

# Versão estável mais recente da Graph API na época desta implementação
# (dez/2026) — pode precisar atualizar esse número com o tempo, o Meta
# aposenta versões antigas depois de um tempo.
VERSAO_GRAPH_API = "v26.0"

# Primeira tentativa na hora, depois duas retentativas com espera crescente
# (regra: "até 3 tentativas com intervalo crescente em caso de erro").
ESPERAS_RETENTATIVA = [0, 2, 5]

_PADRAO_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_PADRAO_FBCLID = re.compile(r"[?&]fbclid=([^&\s]+)")


def _hash(valor):
    return hashlib.sha256(str(valor).encode("utf-8")).hexdigest()


def _so_digitos(texto):
    return "".join(ch for ch in str(texto or "") if ch.isdigit())


def _remover_acentos(texto):
    nfkd = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _so_letras_minusculas(texto):
    """Normalização pedida pro fn/ln/ct: minúsculo, sem acento, sem espaço/pontuação."""
    return re.sub(r"[^a-z]", "", _remover_acentos(texto).lower())


def _normalizar_telefone_br(telefone):
    digitos = _so_digitos(telefone)
    if not digitos:
        return None
    return digitos if digitos.startswith("55") and len(digitos) >= 12 else "55" + digitos


def _chaves_normalizadas(dados_formulario):
    """Mesma normalização do webhook de entrada (leads.views.webhook_importar_lead) — minúsculo, sem espaço nas pontas."""
    return {str(chave).strip().lower(): valor for chave, valor in (dados_formulario or {}).items()}


def _primeiro_email_em(dados_formulario):
    """
    Procura pelo FORMATO da resposta (algo com "@" e "."), não pelo nome da
    pergunta — cada origem/quiz pergunta o e-mail de um jeito diferente
    (confirmado na Fase 0: "E mail" no Quiz, "Qual o seu e mail principal"
    em Valor da consulta).
    """
    for valor in (dados_formulario or {}).values():
        if isinstance(valor, str) and _PADRAO_EMAIL.match(valor.strip()):
            return valor.strip()
    return None


def _primeiro_fbclid_em(dados_formulario):
    """Procura o parâmetro fbclid em QUALQUER valor salvo que pareça URL (não só num campo chamado "Página")."""
    for valor in (dados_formulario or {}).values():
        if isinstance(valor, str):
            encontrado = _PADRAO_FBCLID.search(valor)
            if encontrado:
                return encontrado.group(1)
    return None


def _montar_user_data(lead):
    """
    Monta o user_data com tudo que a lead tiver, hasheando o que precisa
    ser hasheado — nunca inclui uma chave vazia/nula, só omite. Retorna
    (user_data, lista_de_chaves_enviadas) — a lista é só pro log, pra dar
    pra ver depois quais dados de match foram usados sem reabrir o payload.
    """
    user_data = {}
    enviados = []
    chaves = _chaves_normalizadas(lead.dados_formulario)

    telefone = _normalizar_telefone_br(lead.whatsapp or lead.telefone)
    if telefone:
        user_data["ph"] = _hash(telefone)
        enviados.append("ph")

    email = _primeiro_email_em(lead.dados_formulario)
    if not email and lead.paciente_id and lead.paciente.email:
        email = lead.paciente.email
    if email:
        user_data["em"] = _hash(email.strip().lower().replace(" ", ""))
        enviados.append("em")

    partes_nome = (lead.nome or "").strip().split()
    if partes_nome:
        fn = _so_letras_minusculas(partes_nome[0])
        if fn:
            user_data["fn"] = _hash(fn)
            enviados.append("fn")
        if len(partes_nome) > 1:
            ln = _so_letras_minusculas(" ".join(partes_nome[1:]))
            if ln:
                user_data["ln"] = _hash(ln)
                enviados.append("ln")

    if lead.cidade:
        cidade_normalizada = _so_letras_minusculas(lead.cidade)
        if cidade_normalizada:
            user_data["ct"] = _hash(cidade_normalizada)
            enviados.append("ct")

    if lead.estado:
        user_data["st"] = _hash(lead.estado.strip().lower())
        enviados.append("st")

    cep = chaves.get("cep") or chaves.get("zip") or chaves.get("zipcode")
    if cep:
        cep_normalizado = _so_digitos(cep)
        if cep_normalizado:
            user_data["zp"] = _hash(cep_normalizado)
            enviados.append("zp")

    user_data["country"] = _hash("br")
    enviados.append("country")

    user_data["external_id"] = _hash(str(lead.pk))
    enviados.append("external_id")

    fbc = chaves.get("fbc")
    if not fbc:
        fbclid = _primeiro_fbclid_em(lead.dados_formulario)
        if fbclid:
            timestamp_ms = int(lead.entrou_em.timestamp() * 1000)
            fbc = f"fb.1.{timestamp_ms}.{fbclid}"
    if fbc:
        user_data["fbc"] = fbc
        enviados.append("fbc")

    fbp = chaves.get("fbp")
    if fbp:
        user_data["fbp"] = fbp
        enviados.append("fbp")

    ip = chaves.get("client_ip_address") or chaves.get("ip")
    if ip:
        user_data["client_ip_address"] = ip
        enviados.append("client_ip_address")

    user_agent = chaves.get("client_user_agent") or chaves.get("user_agent") or chaves.get("useragent")
    if user_agent:
        user_data["client_user_agent"] = user_agent
        enviados.append("client_user_agent")

    lead_id_meta = chaves.get("lead_id") or chaves.get("leadgen_id")
    if lead_id_meta:
        user_data["lead_id"] = lead_id_meta
        enviados.append("lead_id")

    return user_data, enviados


def _construir_payload(lead, event_name, valor, origem_nome):
    user_data, dados_match = _montar_user_data(lead)
    evento = {
        "event_name": event_name,
        "event_time": int(timezone.now().timestamp()),
        "event_id": f"{lead.pk}_{event_name.lower()}",
        "action_source": "system_generated",
        "user_data": user_data,
        "custom_data": {
            "value": float(valor) if valor is not None else 0,
            "currency": "BRL",
            "event_source": "crm",
            "lead_event_source": "CRM Clinica Claudia",
            "origem": origem_nome or "",
        },
    }
    payload = {"data": [evento]}
    if settings.META_TEST_EVENT_CODE:
        payload["test_event_code"] = settings.META_TEST_EVENT_CODE
    return payload, dados_match


def _enviar_em_background(evento_id):
    evento = EventoMetaCapi.objects.select_related("lead", "lead__paciente").filter(pk=evento_id).first()
    if evento is None:
        return
    lead = evento.lead
    if lead is None:
        evento.status = EventoMetaCapi.Status.ERRO
        evento.resposta_meta = {"erro": "Lead foi excluída antes do envio."}
        evento.save(update_fields=["status", "resposta_meta", "atualizado_em"])
        return

    payload, dados_match = _construir_payload(lead, evento.event_name, evento.valor, evento.origem_nome)
    url = f"https://graph.facebook.com/{VERSAO_GRAPH_API}/{settings.META_DATASET_ID}/events"

    ultimo_erro = None
    for tentativa, espera in enumerate(ESPERAS_RETENTATIVA, start=1):
        if espera:
            time.sleep(espera)
        evento.tentativas = tentativa
        try:
            resposta = requests.post(
                url, params={"access_token": settings.META_CAPI_TOKEN}, json=payload, timeout=10,
            )
            corpo = resposta.json()
        except Exception as exc:
            ultimo_erro = {"erro": str(exc)}
            continue

        if resposta.status_code == 200 and corpo.get("events_received"):
            evento.status = EventoMetaCapi.Status.ENVIADO
            evento.dados_match_enviados = dados_match
            evento.resposta_meta = corpo
            evento.save(update_fields=[
                "status", "tentativas", "dados_match_enviados", "resposta_meta", "atualizado_em",
            ])
            return
        ultimo_erro = corpo

    evento.status = EventoMetaCapi.Status.ERRO
    evento.dados_match_enviados = dados_match
    evento.resposta_meta = ultimo_erro or {}
    evento.save(update_fields=[
        "status", "tentativas", "dados_match_enviados", "resposta_meta", "atualizado_em",
    ])


def _registrar_e_enviar(lead, event_name, valor):
    if not settings.META_CAPI_TOKEN:
        return  # integração não configurada (ex.: ambiente local/teste) — não faz nada

    origem_nome = lead.origem.nome if lead.origem_id else ""
    evento, criado = EventoMetaCapi.objects.get_or_create(
        lead_id_numero=lead.pk,
        event_name=event_name,
        defaults={
            "organizacao": lead.organizacao,
            "lead": lead,
            "lead_nome": lead.nome,
            "origem_nome": origem_nome,
            "event_id": f"{lead.pk}_{event_name.lower()}",
            "valor": valor,
            "status": EventoMetaCapi.Status.ERRO,
        },
    )
    if not criado:
        if evento.status == EventoMetaCapi.Status.ENVIADO:
            return  # já foi enviado com sucesso antes — nunca reenvia (ver regra "no máximo 1 por lead")
        # Tentativa anterior tinha falhado — atualiza o que mudou e tenta de novo.
        evento.lead = lead
        evento.lead_nome = lead.nome
        evento.origem_nome = origem_nome
        evento.valor = valor
        evento.save(update_fields=["lead", "lead_nome", "origem_nome", "valor", "atualizado_em"])

    threading.Thread(target=_enviar_em_background, args=(evento.pk,), daemon=True).start()


def enviar_evento_agendamento(lead, valor):
    """Chamar quando uma lead vira "Agendada" (ver Lead.marcar_agendada). `valor` é o valor da consulta."""
    _registrar_e_enviar(lead, EventoMetaCapi.EventName.SCHEDULE, valor)


def enviar_evento_venda(lead, valor):
    """Chamar quando uma venda é fechada (ver Acompanhamento.iniciar). `valor` é o valor contratado do programa."""
    _registrar_e_enviar(lead, EventoMetaCapi.EventName.PURCHASE, valor)
