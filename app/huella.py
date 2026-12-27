"""SHA-256 record fingerprint (AEAT "Especificaciones huella o hash" v0.1.2)."""

from hashlib import sha256


def _calcular(campos: list[tuple[str, str]]) -> str:
    cadena = "&".join(f"{nombre}={valor.strip()}" for nombre, valor in campos)
    return sha256(cadena.encode("utf-8")).hexdigest().upper()


def huella_alta(nif: str, num_serie: str, fecha: str, tipo_factura: str, cuota_total: str,
                importe_total: str, huella_anterior: str | None, generado: str) -> str:
    return _calcular([
        ("IDEmisorFactura", nif),
        ("NumSerieFactura", num_serie),
        ("FechaExpedicionFactura", fecha),
        ("TipoFactura", tipo_factura),
        ("CuotaTotal", cuota_total),
        ("ImporteTotal", importe_total),
        ("Huella", huella_anterior or ""),
        ("FechaHoraHusoGenRegistro", generado),
    ])


def huella_anulacion(nif: str, num_serie: str, fecha: str, huella_anterior: str | None,
                     generado: str) -> str:
    return _calcular([
        ("IDEmisorFacturaAnulada", nif),
        ("NumSerieFacturaAnulada", num_serie),
        ("FechaExpedicionFacturaAnulada", fecha),
        ("Huella", huella_anterior or ""),
        ("FechaHoraHusoGenRegistro", generado),
    ])
