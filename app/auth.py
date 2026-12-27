"""API keys. The admin key manages issuers; each issuer key only works for its own NIF."""

import secrets
from hashlib import sha256
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings
from .service import Servicio

_bearer = HTTPBearer(auto_error=False, description="Clave de administración o de emisor")
Credenciales = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


def generar_clave() -> str:
    return "vf_" + secrets.token_urlsafe(32)


def resumen(clave: str) -> str:
    # Plain SHA-256 is enough: keys are 256-bit random values, not passwords
    return sha256(clave.encode("utf-8")).hexdigest()


class Autenticacion:
    """FastAPI dependencies, one per level of access."""

    def __init__(self, settings: Settings, servicio: Servicio):
        self._admin = resumen(settings.admin_api_key.get_secret_value())
        self._servicio = servicio

    def _es_admin(self, clave: str) -> bool:
        return secrets.compare_digest(resumen(clave), self._admin)

    @staticmethod
    def _clave(credenciales: HTTPAuthorizationCredentials | None) -> str:
        if credenciales is None:
            raise HTTPException(401, "Falta la cabecera Authorization: Bearer <clave>",
                                headers={"WWW-Authenticate": "Bearer"})
        return credenciales.credentials

    def _nif(self, clave: str) -> str:
        nif = self._servicio.nif_de_clave(resumen(clave))
        if nif is None:
            raise HTTPException(401, "Clave no válida o revocada",
                                headers={"WWW-Authenticate": "Bearer"})
        return nif

    def admin(self, credenciales: Credenciales) -> None:
        clave = self._clave(credenciales)
        if not self._es_admin(clave):
            self._nif(clave)  # 401 if unknown
            raise HTTPException(403, "Requiere la clave de administración")

    def emisor(self, nif: str, credenciales: Credenciales) -> None:
        clave = self._clave(credenciales)
        if self._es_admin(clave):
            raise HTTPException(403, "Requiere una clave del emisor, no la de administración")
        # Same answer whether or not the other issuer exists
        if self._nif(clave) != nif.upper():
            raise HTTPException(403, "La clave no pertenece a este emisor")

    def admin_o_emisor(self, nif: str, credenciales: Credenciales) -> None:
        if not self._es_admin(self._clave(credenciales)):
            self.emisor(nif, credenciales)
