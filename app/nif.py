"""Offline NIF / EU VAT format checks. Census membership can only be checked by AEAT."""

import re
from datetime import date

_LETRAS = "TRWAGMYFPDXBNJZSQVHLCKE"


def es_nif_persona_fisica(nif: str) -> bool:
    if re.fullmatch(r"\d{8}[A-Z]", nif):
        numero = nif[:8]
    elif re.fullmatch(r"[XYZ]\d{7}[A-Z]", nif):
        numero = str("XYZ".index(nif[0])) + nif[1:8]
    elif re.fullmatch(r"[KLM]\d{7}[A-Z]", nif):
        numero = nif[1:8]
    else:
        return False
    return nif[8] == _LETRAS[int(numero) % 23]


def es_nif_valido(nif: str) -> bool:
    if es_nif_persona_fisica(nif):
        return True
    if not re.fullmatch(r"[ABCDEFGHJNPQRSUVW]\d{7}[0-9A-J]", nif):
        return False
    cifras = [int(c) for c in nif[1:8]]
    suma = sum(cifras[1::2]) + sum(sum(divmod(2 * c, 10)) for c in cifras[0::2])
    control = (10 - suma % 10) % 10
    letra = "JABCDEFGHI"[control]
    if nif[0] in "ABEH":
        return nif[8] == str(control)
    if nif[0] in "NPQRSW":
        return nif[8] == letra
    return nif[8] in (str(control), letra)


# Validaciones_Errores_Veri-Factu v1.2.2, note (1)
_NIF_IVA = {
    "DE": r"\d{9}", "AT": r"[A-Z0-9]{9}", "BE": r"\d{10}", "CY": r"[A-Z0-9]{9}",
    "CZ": r"\d{8,10}", "HR": r"\d{11}", "DK": r"\d{8}", "SK": r"\d{10}",
    "SI": r"\d{8}", "EE": r"\d{9}", "FI": r"\d{8}", "FR": r"[A-Z0-9]{11}",
    "EL": r"\d{9}", "GB": r"([A-Z0-9]{5}|[A-Z0-9]{9}|[A-Z0-9]{12})",
    "XI": r"([A-Z0-9]{5}|[A-Z0-9]{9}|[A-Z0-9]{12})", "NL": r"[A-Z0-9]{12}",
    "HU": r"\d{8}", "IT": r"\d{11}", "IE": r"[A-Z0-9]{8,9}", "LV": r"\d{11}",
    "LT": r"(\d{9}|\d{12})", "LU": r"\d{8}", "MT": r"\d{8}", "PL": r"\d{10}",
    "PT": r"\d{9}", "SE": r"\d{12}", "BG": r"\d{9,10}", "RO": r"[1-9]\d{1,9}",
}


def es_nif_iva_valido(identificador: str) -> bool:
    patron = _NIF_IVA.get(identificador[:2])
    return bool(patron and re.fullmatch(patron, identificador[2:]))


def error_brexit(identificador: str, fecha: date) -> str | None:
    """Return the AEAT error code when a GB/XI prefix is not allowed on that date."""
    if identificador.startswith("XI") and fecha < date(2021, 1, 1):
        return "1254"
    if identificador.startswith("GB") and fecha >= date(2021, 2, 1):
        return "1255"
    return None
