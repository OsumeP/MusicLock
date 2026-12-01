"""
Límites de peticiones reutilizables.

`ScopedRateThrottle` (el limitador por defecto, ver `REST_FRAMEWORK` en settings)
limita todos los métodos de una vista que declara `throttle_scope`. Este mixin lo
restringe a métodos de escritura: consultar recursos no debe gastar el cupo de
operaciones que modifican datos o consumen recursos del servidor.
"""

from rest_framework.permissions import SAFE_METHODS


class WriteThrottleMixin:
    """
    Aplica el `throttle_scope` de la vista solo a POST/PUT/PATCH/DELETE. En las
    vistas autenticadas de MusicLock, `ScopedRateThrottle` cuenta por usuario.
    """

    def get_throttles(self):
        if self.request.method in SAFE_METHODS:
            return []
        return super().get_throttles()
