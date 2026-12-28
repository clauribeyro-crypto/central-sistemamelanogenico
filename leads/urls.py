from django.urls import path

from . import views

app_name = "leads"

urlpatterns = [
    path("", views.kanban, name="kanban"),
    path("social-selling/quadro/", views.kanban_social_selling, name="kanban_social_selling"),
    path("novo/", views.criar_lead, name="criar_lead"),
    path("origens/", views.origens_lista, name="origens_lista"),
    path("origens/nova/", views.origem_criar, name="origem_criar"),
    path("origens/<int:pk>/editar/", views.origem_editar, name="origem_editar"),
    path("importacao/", views.configuracao_importacao, name="configuracao_importacao"),
    path("social-selling/", views.registrar_social_selling, name="registrar_social_selling"),
    path("marketing/", views.painel_marketing, name="painel_marketing"),
    path("marketing/relatorio-diario-sdr/", views.relatorio_diario_sdr, name="relatorio_diario_sdr"),
    path("duplicados/", views.duplicados, name="duplicados"),
    path("duplicados/mesclar/", views.mesclar_duplicados, name="mesclar_duplicados"),
    path("webhook/<str:token>/", views.webhook_importar_lead, name="webhook_importar_lead"),
    path("<int:pk>/", views.detalhe, name="detalhe"),
    path("<int:pk>/editar/", views.editar_lead, name="editar_lead"),
    path("<int:pk>/mover/", views.mover_etapa, name="mover_etapa"),
    path("<int:pk>/responder-rapido/", views.marcar_respondido_rapido, name="marcar_respondido_rapido"),
    path("<int:pk>/mover-agendados/", views.mover_para_agendados, name="mover_para_agendados"),
    path("<int:pk>/ligacao/", views.registrar_ligacao, name="registrar_ligacao"),
    path("<int:pk>/whatsapp/", views.enviar_whatsapp, name="enviar_whatsapp"),
    path("<int:pk>/resultado/", views.resultado_contato, name="resultado_contato"),
    path("<int:pk>/pausar/", views.pausar, name="pausar"),
    path("<int:pk>/retomar/", views.retomar, name="retomar"),
    path("<int:pk>/perder/", views.perder, name="perder"),
    path("<int:pk>/excluir/", views.excluir, name="excluir"),
    path("<int:pk>/agendar/", views.agendar, name="agendar"),
    path("<int:pk>/converter-em-paciente/", views.converter_em_paciente, name="converter_em_paciente"),
    path("<int:pk>/vincular-paciente/", views.vincular_paciente_existente, name="vincular_paciente_existente"),
]
