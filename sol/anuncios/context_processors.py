from .models import LecturaAnuncioOficial, LecturaAnuncioResidente


def anuncios_nuevos(request):
    """Punto rojo de «Anuncios» en el menú: hay algo que la persona puede ver y aún no ha visto.

    Usa las mismas reglas de visibilidad que la lista (anuncios.views); si fueran distintas,
    el punto contaría anuncios que la persona no puede abrir (borradores, archivados, de otro
    edificio) y no se apagaría nunca.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {"anuncios_nuevos": False}
    perfil = getattr(user, "usuario", None)
    if perfil is None or perfil.rol not in ("Super Administrador", "Administrador", "Gestor", "Residente"):
        return {"anuncios_nuevos": False}

    from .views import _anuncios_residentes_visibles, _oficiales_visibles

    oficiales = _oficiales_visibles(perfil).exclude(
        pk__in=LecturaAnuncioOficial.objects.filter(usuario=perfil).values("anuncio_id")
    )
    residentes = _anuncios_residentes_visibles(perfil).exclude(
        pk__in=LecturaAnuncioResidente.objects.filter(usuario=perfil).values("anuncio_id")
    )
    return {"anuncios_nuevos": oficiales.exists() or residentes.exists()}
