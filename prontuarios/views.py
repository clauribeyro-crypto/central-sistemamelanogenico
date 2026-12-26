from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from contas.utils import modulo_ativo_obrigatorio, organizacao_do_usuario, usuario_e_administrador
from pacientes.models import Paciente
from pacientes.views import _grafico_evolucao
from programas.models import FotoEvolucao

from .forms import (
    AnamneseEvolucaoForm, AnamnesePublicaForm, AnamneseForm, AtendimentoForm, DocumentoForm,
    GravacaoConsultaForm, RegistroEvolucaoForm,
)
from .models import (
    SECOES_ANAMNESE, SECOES_ANAMNESE_EVOLUCAO, SECOES_CHECKIN_ATUAL, SECOES_COMPARAVEIS_EVOLUCAO, Anamnese,
    AnamneseEvolucao, Atendimento, Documento, GravacaoConsulta, LinkAnamnese, LinkAnamneseEvolucao,
    LinkCheckin, RegistroEvolucao,
)
from .services_ia import ServicoIAIndisponivel, processar_gravacao

def _bristol_imagens():
    """
    Fotos reais (tiradas da apostila "Tipos de fezes" da própria clínica) pra
    mostrar ao lado de cada opção da escala de Bristol — a paciente reconhece
    visualmente em vez de precisar interpretar só o texto.

    De propósito, só resolve as URLs quando a view é chamada (não num
    dicionário de nível de módulo): em produção, o `collectstatic` que gera
    essas URLs hasheadas só roda depois do primeiro deploy dessas imagens, e
    qualquer comando `manage.py` (inclusive o `migrate` do início do deploy)
    já importa esse módulo de views — se a resolução acontecesse na
    importação, quebraria o deploy antes mesmo do `collectstatic` rodar.
    """
    return {str(n): static(f"prontuarios/bristol/tipo{n}.jpg") for n in range(1, 8)}


@login_required
def lista(request):
    """Tela de prontuários: lista de atendimentos recentes de todas as pacientes."""
    org = organizacao_do_usuario(request)
    busca = request.GET.get("q", "").strip()

    atendimentos = Atendimento.objects.filter(organizacao=org).select_related(
        "paciente", "profissional"
    )
    if busca:
        atendimentos = atendimentos.filter(
            Q(paciente__nome__icontains=busca) | Q(paciente__telefone__icontains=busca)
        )
    atendimentos = atendimentos.order_by("-data_hora")[:100]

    pacientes_json = list(
        Paciente.objects.filter(organizacao=org, ativo=True)
        .order_by("nome")
        .values("id", "nome", "telefone")
    )
    return render(request, "prontuarios/lista.html", {
        "atendimentos": atendimentos,
        "busca": busca,
        "pacientes_json": pacientes_json,
    })


def _redirecionar_apos_salvar(paciente):
    # Só a Ficha da paciente tem aba de Anamnese pra mostrar o atendimento
    # recém-criado quando a paciente tem um programa ativo; sem isso, a
    # tela de prontuários (lista geral) é sempre o destino que funciona.
    if paciente.acompanhamento_atual:
        return f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=anamnese"
    return reverse("prontuarios:lista")


@login_required
def criar(request, paciente_pk):
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)

    if request.method == "POST":
        form = AtendimentoForm(request.POST, organizacao=org, paciente=paciente)
        if form.is_valid():
            atendimento = form.save(commit=False)
            atendimento.organizacao = org
            atendimento.paciente = paciente
            atendimento.save()
            messages.success(request, "Atendimento registrado no prontuário.")
            return redirect(_redirecionar_apos_salvar(paciente))
    else:
        form = AtendimentoForm(
            organizacao=org, paciente=paciente,
            initial={"data_hora": timezone.localtime().strftime("%Y-%m-%dT%H:%M")},
        )
    return render(request, "prontuarios/form.html", {
        "paciente": paciente, "form": form, "atendimento": None,
    })


@login_required
def editar(request, pk):
    """
    Ver um atendimento já registrado é livre pra qualquer profissional
    logado — só a ação de salvar uma alteração nele é que fica restrita a
    quem administra a clínica (ver `usuario_e_administrador`), porque isso
    já é histórico clínico, diferente de criar um atendimento novo.
    """
    org = organizacao_do_usuario(request)
    atendimento = get_object_or_404(
        Atendimento.objects.select_related("paciente"), pk=pk, organizacao=org
    )
    paciente = atendimento.paciente
    pode_editar = usuario_e_administrador(request)

    if request.method == "POST":
        if not pode_editar:
            messages.error(
                request,
                "Só um administrador da clínica pode editar um atendimento já salvo.",
            )
            return redirect("prontuarios:editar", pk=atendimento.pk)
        form = AtendimentoForm(
            request.POST, instance=atendimento, organizacao=org, paciente=paciente
        )
        if form.is_valid():
            form.save()
            messages.success(request, "Atendimento atualizado.")
            return redirect(_redirecionar_apos_salvar(paciente))
    else:
        form = AtendimentoForm(instance=atendimento, organizacao=org, paciente=paciente)
        if not pode_editar:
            for field in form.fields.values():
                field.disabled = True
    return render(request, "prontuarios/form.html", {
        "paciente": paciente, "form": form, "atendimento": atendimento,
        "pode_editar": pode_editar,
    })


@login_required
def anamnese(request, paciente_pk):
    """
    Levantamento estruturado de saúde — um registro por paciente. Preencher
    pela primeira vez é livre pra qualquer profissional logado; alterar uma
    anamnese já preenchida exige administrador (mesma regra do Atendimento).
    """
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    instancia = Anamnese.objects.filter(paciente=paciente).first()
    pode_editar = instancia is None or usuario_e_administrador(request)

    if request.method == "POST":
        if not pode_editar:
            messages.error(
                request, "Só um administrador da clínica pode editar a anamnese já salva."
            )
            return redirect("prontuarios:anamnese", paciente_pk=paciente.pk)
        form = AnamneseForm(request.POST, request.FILES, instance=instancia)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.organizacao = org
            registro.paciente = paciente
            registro.save()
            messages.success(request, "Anamnese salva.")
            return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=anamnese")
    else:
        form = AnamneseForm(instance=instancia)
        if not pode_editar:
            for field in form.fields.values():
                field.disabled = True
    return render(request, "prontuarios/anamnese_form.html", {
        "paciente": paciente, "form": form, "anamnese": instancia, "pode_editar": pode_editar,
        "secoes": SECOES_ANAMNESE, "bristol_imagens": _bristol_imagens(),
    })


@login_required
def anamnese_imprimir(request, paciente_pk):
    """Versão limpa da anamnese, com tudo já expandido — pra imprimir ou salvar como PDF pelo navegador."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    instancia = get_object_or_404(Anamnese, paciente=paciente)
    return render(request, "prontuarios/anamnese_imprimir.html", {
        "paciente": paciente, "anamnese": instancia,
    })


@login_required
@require_POST
def link_anamnese_criar(request, paciente_pk):
    """Gera um link público novo pra paciente preencher a anamnese sem login."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    LinkAnamnese.objects.create(paciente=paciente, criado_por=request.user)
    messages.success(request, "Link de anamnese gerado — copie e envie pra paciente.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=anamnese")


@login_required
@require_POST
def link_anamnese_desativar(request, pk):
    org = organizacao_do_usuario(request)
    link = get_object_or_404(
        LinkAnamnese.objects.select_related("paciente"), pk=pk, paciente__organizacao=org
    )
    link.ativo = False
    link.save(update_fields=["ativo"])
    messages.success(request, "Link de anamnese desativado.")
    return redirect(f"{reverse('pacientes:ficha', args=[link.paciente.pk])}?aba=anamnese")


def anamnese_publica(request, token):
    """
    Tela pública (sem login) que a paciente abre pelo link gerado na Ficha
    dela pra preencher a própria anamnese. Preenchimento novo sempre
    atualiza o registro atual da paciente (não versiona, igual a edição
    interna) e desativa o link em seguida — cada link serve pra um envio.
    """
    link = get_object_or_404(LinkAnamnese.objects.select_related("paciente"), token=token)
    paciente = link.paciente

    if not link.disponivel:
        return render(request, "prontuarios/anamnese_publica_indisponivel.html", {
            "ja_preenchida": link.preenchido_em is not None,
        })

    instancia = Anamnese.objects.filter(paciente=paciente).first()

    if request.method == "POST":
        form = AnamnesePublicaForm(request.POST, request.FILES, instance=instancia)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.organizacao = paciente.organizacao
            registro.paciente = paciente
            registro.save()
            link.marcar_preenchido()
            return render(request, "prontuarios/anamnese_publica_sucesso.html", {"paciente": paciente})
    else:
        form = AnamnesePublicaForm(instance=instancia)

    return render(request, "prontuarios/anamnese_publica.html", {
        "paciente": paciente, "form": form, "secoes": SECOES_ANAMNESE,
        "bristol_imagens": _bristol_imagens(),
    })


@login_required
def anamnese_evolucao(request, paciente_pk):
    """
    Segunda anamnese — acompanha a evolução depois da modulação. Mesma regra
    de permissão da Anamnese: preencher pela primeira vez é livre, editar
    uma já salva exige administrador.
    """
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    instancia = AnamneseEvolucao.objects.filter(paciente=paciente).first()
    pode_editar = instancia is None or usuario_e_administrador(request)

    if request.method == "POST":
        if not pode_editar:
            messages.error(
                request, "Só um administrador da clínica pode editar a anamnese de evolução já salva."
            )
            return redirect("prontuarios:anamnese_evolucao", paciente_pk=paciente.pk)
        form = AnamneseEvolucaoForm(request.POST, request.FILES, instance=instancia)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.organizacao = org
            registro.paciente = paciente
            registro.save()
            messages.success(request, "Anamnese de evolução salva.")
            return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=anamnese")
    else:
        form = AnamneseEvolucaoForm(instance=instancia)
        if not pode_editar:
            for field in form.fields.values():
                field.disabled = True
    return render(request, "prontuarios/anamnese_evolucao_form.html", {
        "paciente": paciente, "form": form, "anamnese_evolucao": instancia, "pode_editar": pode_editar,
        "secoes": SECOES_ANAMNESE_EVOLUCAO, "bristol_imagens": _bristol_imagens(),
        # Mostrada só aqui (tela interna, exige login) — nunca no link
        # público que a própria paciente preenche, ver anamnese_evolucao_publica.
        "anamnese_original": Anamnese.objects.filter(paciente=paciente).first(),
    })


@login_required
def anamnese_evolucao_imprimir(request, paciente_pk):
    """Versão limpa da anamnese de evolução, com a comparação com a primeira anamnese — pra imprimir ou exportar."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    instancia = get_object_or_404(AnamneseEvolucao, paciente=paciente)
    anamnese_original = Anamnese.objects.filter(paciente=paciente).first()
    # "Intestino" e "Tireoide / Energia" já aparecem dentro de `comparacao`
    # (lado a lado com a primeira anamnese) — tirar daqui pra não repetir a
    # mesma informação duas vezes na página.
    secoes_sem_comparacao = [
        secao for secao in instancia.secoes_preenchidas
        if secao["titulo"] not in SECOES_COMPARAVEIS_EVOLUCAO
    ]
    return render(request, "prontuarios/anamnese_evolucao_imprimir.html", {
        "paciente": paciente, "anamnese_evolucao": instancia, "anamnese_original": anamnese_original,
        "comparacao": instancia.comparar_com_anamnese(anamnese_original),
        "secoes_sem_comparacao": secoes_sem_comparacao,
    })


@login_required
@require_POST
def link_anamnese_evolucao_criar(request, paciente_pk):
    """Gera um link público novo pra paciente preencher a anamnese de evolução sem login."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    LinkAnamneseEvolucao.objects.create(paciente=paciente, criado_por=request.user)
    messages.success(request, "Link de anamnese de evolução gerado — copie e envie pra paciente.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=anamnese")


@login_required
@require_POST
def link_anamnese_evolucao_desativar(request, pk):
    org = organizacao_do_usuario(request)
    link = get_object_or_404(
        LinkAnamneseEvolucao.objects.select_related("paciente"), pk=pk, paciente__organizacao=org
    )
    link.ativo = False
    link.save(update_fields=["ativo"])
    messages.success(request, "Link de anamnese de evolução desativado.")
    return redirect(f"{reverse('pacientes:ficha', args=[link.paciente.pk])}?aba=anamnese")


def anamnese_evolucao_publica(request, token):
    """
    Tela pública (sem login) pra paciente preencher a anamnese de evolução
    sozinha. De propósito, NUNCA mostra o que ela respondeu na primeira
    anamnese — essa comparação é só pra equipe ver depois, na Ficha da
    Paciente (ver anamnese_evolucao, tela interna).
    """
    link = get_object_or_404(LinkAnamneseEvolucao.objects.select_related("paciente"), token=token)
    paciente = link.paciente

    if not link.disponivel:
        return render(request, "prontuarios/anamnese_publica_indisponivel.html", {
            "ja_preenchida": link.preenchido_em is not None,
        })

    instancia = AnamneseEvolucao.objects.filter(paciente=paciente).first()

    if request.method == "POST":
        form = AnamneseEvolucaoForm(request.POST, request.FILES, instance=instancia)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.organizacao = paciente.organizacao
            registro.paciente = paciente
            registro.save()
            link.marcar_preenchido()
            return render(request, "prontuarios/anamnese_publica_sucesso.html", {"paciente": paciente})
    else:
        form = AnamneseEvolucaoForm(instance=instancia)

    return render(request, "prontuarios/anamnese_evolucao_publica.html", {
        "paciente": paciente, "form": form, "secoes": SECOES_ANAMNESE_EVOLUCAO,
        "bristol_imagens": _bristol_imagens(),
    })


@login_required
@require_POST
def link_checkin_criar(request, paciente_pk):
    """
    Gera o link permanente de check-in diário pra paciente (um só por
    paciente pra sempre — diferente do link de anamnese, esse nunca é
    desativado nem trocado).
    """
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    LinkCheckin.objects.get_or_create(paciente=paciente, defaults={"criado_por": request.user})
    messages.success(request, "Link de check-in gerado — copie e envie pra paciente.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=evolucao")


@login_required
def checkin_criar(request, paciente_pk):
    """Lançamento manual de um check-in pelo profissional (ex.: paciente contou por WhatsApp) — sempre livre, igual à criação de qualquer registro clínico novo."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    if request.method == "POST":
        form = RegistroEvolucaoForm(request.POST)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.organizacao = org
            registro.paciente = paciente
            registro.origem = RegistroEvolucao.Origem.PROFISSIONAL
            registro.criado_por = request.user
            registro.save()
            messages.success(request, "Registro de evolução adicionado.")
            return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=evolucao")
    else:
        form = RegistroEvolucaoForm()
    return render(request, "prontuarios/checkin_form.html", {
        "paciente": paciente, "form": form, "secoes": SECOES_CHECKIN_ATUAL,
    })


@login_required
@require_POST
def checkin_excluir(request, pk):
    """Excluir um check-in já registrado exige administrador — igual a Documento."""
    org = organizacao_do_usuario(request)
    registro = get_object_or_404(
        RegistroEvolucao.objects.select_related("paciente"), pk=pk, organizacao=org
    )
    paciente = registro.paciente
    if not usuario_e_administrador(request):
        messages.error(request, "Só um administrador da clínica pode excluir um registro de evolução.")
        return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=evolucao")
    registro.delete()
    messages.success(request, "Registro de evolução excluído.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=evolucao")


@login_required
def checkin_historico_imprimir(request, paciente_pk):
    """Histórico completo de check-ins, um embaixo do outro — pra imprimir ou salvar como PDF pelo navegador."""
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    registros = paciente.registros_evolucao.select_related("criado_por").order_by("-criado_em")
    return render(request, "prontuarios/checkin_historico_imprimir.html", {
        "paciente": paciente, "registros": registros,
    })


def checkin_publico(request, token):
    """
    Tela pública (sem login) pra paciente registrar o check-in diário — o
    link é permanente (nunca desativa) e cada envio cria um registro novo
    na linha do tempo, diferente da anamnese que sempre atualiza a mesma.
    """
    link = get_object_or_404(LinkCheckin.objects.select_related("paciente"), token=token)
    paciente = link.paciente

    if request.method == "POST":
        form = RegistroEvolucaoForm(request.POST)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.organizacao = paciente.organizacao
            registro.paciente = paciente
            registro.origem = RegistroEvolucao.Origem.PACIENTE
            registro.save()
            return render(request, "prontuarios/checkin_publico_sucesso.html", {"paciente": paciente})
    else:
        form = RegistroEvolucaoForm()

    # Modulações que a clínica fez upload pra essa paciente baixar (ver
    # Documento.Tipo.MODULACAO) — só esse tipo aparece aqui, os outros
    # (exame, documento, outro) continuam só internos à equipe.
    modulacoes = Documento.objects.filter(paciente=paciente, tipo=Documento.Tipo.MODULACAO).order_by("-criado_em")

    registros = list(paciente.registros_evolucao.order_by("-criado_em"))
    anamnese_da_paciente = Anamnese.objects.filter(paciente=paciente).first()
    grafico_evolucao = _grafico_evolucao(list(reversed(registros)), anamnese=anamnese_da_paciente)

    # Fotos de evolução de qualquer acompanhamento da paciente (não só o
    # atual) — a grade mostra a mais recente de cada ângulo/momento, igual
    # já é feito na aba interna "Fotos" da ficha.
    fotos = list(
        FotoEvolucao.objects.filter(acompanhamento__paciente=paciente)
        .order_by("angulo", "momento", "-criado_em")
    )
    mais_recente_por_combo = {}
    for f in fotos:
        chave = (f.angulo, f.momento)
        if chave not in mais_recente_por_combo:
            mais_recente_por_combo[chave] = f
    grade_fotos = []
    for angulo, angulo_label in FotoEvolucao.Angulo.choices:
        colunas = [
            {"momento": momento, "momento_label": momento_label, "foto": mais_recente_por_combo.get((angulo, momento))}
            for momento, momento_label in FotoEvolucao.Momento.choices
        ]
        grade_fotos.append({
            "angulo": angulo, "angulo_label": angulo_label, "colunas": colunas,
            "tem_foto": any(c["foto"] for c in colunas),
        })

    return render(request, "prontuarios/checkin_publico.html", {
        "paciente": paciente, "form": form, "secoes": SECOES_CHECKIN_ATUAL,
        "modulacoes": modulacoes,
        "grafico_evolucao": grafico_evolucao,
        "grade_fotos": grade_fotos,
        "tem_fotos": bool(fotos),
    })


@login_required
def documento_criar(request, paciente_pk):
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    if request.method == "POST":
        form = DocumentoForm(request.POST, request.FILES)
        if form.is_valid():
            documento = form.save(commit=False)
            documento.organizacao = org
            documento.paciente = paciente
            documento.enviado_por = request.user
            documento.save()
            messages.success(request, "Documento enviado.")
        else:
            messages.error(request, "Não deu pra enviar o documento — confira o formulário.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=documentos")


@login_required
@require_POST
def documento_excluir(request, pk):
    """Excluir um documento já enviado exige administrador — anexar um novo é livre."""
    org = organizacao_do_usuario(request)
    documento = get_object_or_404(
        Documento.objects.select_related("paciente"), pk=pk, organizacao=org
    )
    paciente = documento.paciente
    if not usuario_e_administrador(request):
        messages.error(request, "Só um administrador da clínica pode excluir um documento.")
        return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=documentos")
    documento.delete()
    messages.success(request, "Documento excluído.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=documentos")


@login_required
@modulo_ativo_obrigatorio("modulo_gravacao_ia_ativo", "Gravação de consulta com IA")
def gravacao_criar(request, paciente_pk):
    org = organizacao_do_usuario(request)
    paciente = get_object_or_404(Paciente, pk=paciente_pk, organizacao=org)
    if request.method == "POST":
        form = GravacaoConsultaForm(request.POST, request.FILES, paciente=paciente)
        if form.is_valid():
            gravacao = form.save(commit=False)
            gravacao.organizacao = org
            gravacao.paciente = paciente
            gravacao.enviado_por = request.user
            gravacao.save()
            messages.success(request, "Gravação registrada.")
        else:
            messages.error(request, "Não deu pra registrar a gravação — confira o formulário.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=gravacoes")


@login_required
@require_POST
@modulo_ativo_obrigatorio("modulo_gravacao_ia_ativo", "Gravação de consulta com IA")
def gravacao_processar(request, pk):
    """Dispara a transcrição + análise por IA — roda na hora (sem fila em segundo plano), pode demorar um pouco."""
    org = organizacao_do_usuario(request)
    gravacao = get_object_or_404(
        GravacaoConsulta.objects.select_related("paciente"), pk=pk, organizacao=org
    )
    paciente = gravacao.paciente
    if not gravacao.arquivo_audio:
        messages.error(request, "Essa gravação não tem áudio enviado — a análise por IA precisa do arquivo, não só do link.")
        return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=gravacoes")

    try:
        processar_gravacao(gravacao)
        messages.success(request, "Gravação analisada — confira a transcrição e as queixas identificadas abaixo.")
    except ServicoIAIndisponivel as exc:
        messages.error(request, str(exc))
    except Exception:
        messages.error(request, "Não deu pra analisar essa gravação — veja o detalhe do erro na própria gravação.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=gravacoes")


@login_required
@require_POST
@modulo_ativo_obrigatorio("modulo_gravacao_ia_ativo", "Gravação de consulta com IA")
def gravacao_excluir(request, pk):
    """Excluir uma gravação já enviada exige administrador — anexar uma nova é livre."""
    org = organizacao_do_usuario(request)
    gravacao = get_object_or_404(
        GravacaoConsulta.objects.select_related("paciente"), pk=pk, organizacao=org
    )
    paciente = gravacao.paciente
    if not usuario_e_administrador(request):
        messages.error(request, "Só um administrador da clínica pode excluir uma gravação.")
        return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=gravacoes")
    gravacao.delete()
    messages.success(request, "Gravação excluída.")
    return redirect(f"{reverse('pacientes:ficha', args=[paciente.pk])}?aba=gravacoes")
