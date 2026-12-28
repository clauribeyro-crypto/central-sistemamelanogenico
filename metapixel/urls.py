from django.urls import path

from . import views

app_name = "metapixel"

urlpatterns = [
    path("eventos/", views.log_eventos, name="log_eventos"),
]
