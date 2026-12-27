from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .nif import es_nif_valido

RAIZ = Path(__file__).resolve().parent.parent


def _nif(valor: str) -> str:
    valor = valor.strip().upper()
    if not es_nif_valido(valor):
        raise ValueError("NIF con formato o carácter de control incorrecto")
    return valor


def _zona(valor: str) -> str:
    ZoneInfo(valor)
    return valor


def _ruta(valor: Path) -> Path:
    return valor if valor.is_absolute() else RAIZ / valor


Nif = Annotated[str, AfterValidator(_nif)]
# Letters and digits in groups joined by hyphens: they go in invoice numbers, URLs and file names
Serie = Annotated[str, Field(max_length=20, pattern=r"^[A-Z0-9]+(-[A-Z0-9]+)*$")]
Ruta = Annotated[Path, AfterValidator(_ruta)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=RAIZ / ".env", env_file_encoding="utf-8", extra="ignore",
        env_ignore_empty=True,
    )

    admin_api_key: SecretStr = Field(min_length=32)

    # Optional first issuer, registered at startup. The rest are managed through the API
    obligado_nif: Nif | None = None
    obligado_nombre_razon: str | None = Field(None, min_length=1, max_length=120)

    sif_nif: Nif
    sif_nombre_razon: str = Field(min_length=1, max_length=120)
    sif_nombre_sistema: str = Field(min_length=1, max_length=30)
    sif_id_sistema: str = Field(pattern=r"^[A-Z0-9]{2}$")
    sif_version: str = Field(min_length=1, max_length=50)
    sif_prefijo_instalacion: str = Field("SIF", min_length=1, max_length=60)
    sif_solo_verifactu: bool = True

    # Prefixes of the invoice numbers, completed with -{year}-{8 digits}
    serie_facturas: Serie = "LF-FF"
    serie_tickets: Serie = "LF-TT"
    serie_rect_facturas: Serie = "LF-RF"
    serie_rect_tickets: Serie = "LF-RT"

    aeat_entorno: Literal["pruebas", "produccion"] = "pruebas"
    # no: records just queue up. simulado: local stand-in for AEAT. real: sends to aeat_entorno
    aeat_envio: Literal["no", "simulado", "real"] = "no"
    aeat_cert_pem: Ruta | None = None
    aeat_key_pem: Ruta | None = None
    aeat_key_password: SecretStr = SecretStr("")
    aeat_cert_sello: bool = False
    zona_horaria: Annotated[str, AfterValidator(_zona)] = "Europe/Madrid"
    output_dir: Ruta = Path("output")
    database_path: Ruta = Path("data/librefactu.db")

    @model_validator(mode="after")
    def _obligado_completo(self):
        if (self.obligado_nif is None) != (self.obligado_nombre_razon is None):
            raise ValueError("OBLIGADO_NIF y OBLIGADO_NOMBRE_RAZON deben informarse juntos")
        return self

    @model_validator(mode="after")
    def _series_distintas(self):
        if len({self.serie_facturas, self.serie_tickets, self.serie_rect_facturas,
                self.serie_rect_tickets}) < 4:
            raise ValueError("Las cuatro SERIE_* deben ser distintas (RD 1619/2012, arts. 6 y 7)")
        return self

    @model_validator(mode="after")
    def _certificado(self):
        if self.aeat_envio == "real" and not (self.aeat_cert_pem and self.aeat_key_pem):
            raise ValueError("AEAT_ENVIO=real requiere AEAT_CERT_PEM y AEAT_KEY_PEM")
        return self
