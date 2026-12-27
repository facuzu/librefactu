"""Invoice numbering: {prefix}-{year}-{8 digits}, consecutive per issuer, prefix and year.

RD 1619/2012 requires separate series for corrective invoices (art. 6.1.a) and for full and
simplified invoices issued in the same year (art. 7.1.a). Prefixes come from the settings.
"""

import re

from .config import Settings

DIGITOS = 8
_NUMERO = re.compile(rf"(.+)-\d{{4}}-\d{{{DIGITOS}}}")


def prefijo(s: Settings, tipo_factura: str) -> str:
    if tipo_factura in ("F1", "F3"):
        return s.serie_facturas
    if tipo_factura == "F2":
        return s.serie_tickets
    return s.serie_rect_tickets if tipo_factura == "R5" else s.serie_rect_facturas


def prefijos(s: Settings) -> set[str]:
    return {s.serie_facturas, s.serie_tickets, s.serie_rect_facturas, s.serie_rect_tickets}


def formatear(codigo: str, ejercicio: int, numero: int) -> str:
    return f"{codigo}-{ejercicio}-{numero:0{DIGITOS}}"


def prefijo_de(num_serie: str) -> str | None:
    """Prefix of a number with our format, whoever issued it."""
    m = _NUMERO.fullmatch(num_serie)
    return m and m[1]
