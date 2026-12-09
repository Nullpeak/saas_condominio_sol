from django.urls import path

from . import views

app_name = "reglamentos"

urlpatterns = [
    path("", views.lector, name="lector"),
    path("condominio/<int:condominio_id>/editar/", views.editar, name="editar"),
    path("extraer-texto/", views.extraer, name="extraer"),
    path("<int:reglamento_id>/versiones/", views.historial, name="historial"),
    path("version/<int:version_id>/", views.version, name="version"),
    path("version/<int:version_id>/archivo/", views.archivo, name="archivo"),
]
