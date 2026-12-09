"""
Quién ve y quién edita el reglamento. Las vistas solo preguntan aquí.

- Ver: todas las personas del condominio. Los residentes ven el reglamento general de sus
  condominios y las reglas de los edificios donde tienen una unidad; el staff ve todo lo
  de sus condominios.
- Editar: solo el Super Administrador y los administradores del condominio.
"""
from django.db.models import Q

from core.models import Condominio, Edificio, Usuario

Rol = Usuario.Rol
ROLES_EDITAN = (Rol.SUPER, Rol.ADMINISTRADOR)
ROLES_STAFF = (Rol.SUPER, Rol.ADMINISTRADOR, Rol.GESTOR)


def condominios_visibles(perfil):
    if not perfil or not perfil.activo:
        return Condominio.objects.none()
    if perfil.rol in ROLES_STAFF:
        return perfil.condominios_asignados()
    return Condominio.objects.filter(
        Q(pk=perfil.condominio_id)
        | Q(edificios_set__unidades__dueno=perfil)
        | Q(edificios_set__unidades__arrendatario=perfil)
    ).distinct()


def edificios_visibles(perfil, condominio):
    edificios = Edificio.objects.filter(condominio=condominio)
    if perfil.rol in ROLES_STAFF:
        return edificios
    return edificios.filter(Q(unidades__dueno=perfil) | Q(unidades__arrendatario=perfil)).distinct()


def puede_ver(perfil, reglamento):
    if not condominios_visibles(perfil).filter(pk=reglamento.condominio_id).exists():
        return False
    return reglamento.es_general or edificios_visibles(perfil, reglamento.condominio).filter(
        pk=reglamento.edificio_id
    ).exists()


def puede_editar(perfil, condominio_id):
    return bool(
        perfil and perfil.activo and perfil.rol in ROLES_EDITAN and perfil.puede_acceder_condominio(condominio_id)
    )
