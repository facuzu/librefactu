"""What is left of an invoice after its corrective invoices, per tax group.

By differences (I) a corrective invoice adds its amounts, normally negative; by substitution (S) its
amounts replace what there was. Corrective invoices can be corrected too, so this is recursive.
Cancelled ones do not count. Those rejected by AEAT do: they were issued and will be resent.
"""

import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal as D

from lxml import etree

# Rounding of partial refunds: each one works out its own VAT
TOLERANCIA = D("0.05")
_CLAVE = ("Impuesto", "ClaveRegimen", "CalificacionOperacion", "OperacionExenta", "TipoImpositivo",
          "TipoRecargoEquivalencia")
_IMPORTES = ("BaseImponibleOimporteNoSujeto", "CuotaRepercutida", "CuotaRecargoEquivalencia")

Id = tuple[str, str]  # number and date


@dataclass
class Valor:
    total: D = D(0)
    grupos: dict[tuple, list[D]] = field(default_factory=dict)
    # A corrective invoice of several originals does not say how much belongs to each one
    compartida: bool = False

    def sumar(self, otro: "Valor") -> None:
        self.total += otro.total
        for clave, importes in otro.grupos.items():
            self.grupos[clave] = [a + b for a, b in
                                  zip(self.grupos.get(clave, [D(0)] * 3), importes)]


def _propio(fila: sqlite3.Row) -> Valor:
    v = Valor(total=D(fila["importe_total"]))
    for d in etree.fromstring(fila["xml"]).iterfind("{*}Desglose/{*}DetalleDesglose"):
        clave = tuple(d.findtext(f"{{*}}{c}") for c in _CLAVE)
        clave = (clave[0] or "01", *clave[1:])
        v.sumar(Valor(grupos={clave: [D(d.findtext(f"{{*}}{c}") or 0) for c in _IMPORTES]}))
    return v


def metodo(fila: sqlite3.Row) -> str | None:
    return etree.fromstring(fila["xml"]).findtext("{*}TipoRectificativa")


def vigente(con: sqlite3.Connection, emisor_id: int, id_: Id) -> sqlite3.Row | None:
    """Record in force of an invoice, or None if it was cancelled or does not exist."""
    fila = con.execute(
        "SELECT * FROM registros WHERE emisor_id = ? AND num_serie = ? AND fecha_expedicion = ?"
        " AND NOT (tipo = 'anulacion' AND estado_envio = 'rechazado') ORDER BY id DESC LIMIT 1",
        (emisor_id, *id_)).fetchone()
    return fila if fila and fila["tipo"] == "alta" else None


def originales(con: sqlite3.Connection, registro_id: int) -> list[Id]:
    return [tuple(f) for f in con.execute(
        "SELECT num_serie, fecha_expedicion FROM rectificaciones WHERE registro_id = ?",
        (registro_id,))]


def rectificativas(con: sqlite3.Connection, emisor_id: int, id_: Id) -> list[sqlite3.Row]:
    """Corrective invoices in force, in order of issue."""
    facturas = con.execute(
        "SELECT r.num_serie, r.fecha_expedicion FROM rectificaciones x"
        " JOIN registros r ON r.id = x.registro_id"
        " WHERE r.emisor_id = ? AND x.num_serie = ? AND x.fecha_expedicion = ?"
        " GROUP BY r.num_serie, r.fecha_expedicion ORDER BY MIN(r.id)", (emisor_id, *id_))
    filas = [vigente(con, emisor_id, tuple(f)) for f in facturas.fetchall()]
    # A later correction may have changed which invoice it refers to
    return [f for f in filas if f and id_ in originales(con, f["id"])]


def valor(con: sqlite3.Connection, emisor_id: int, id_: Id, excluir: str | None = None,
          vistas: frozenset[Id] = frozenset()) -> Valor:
    fila = vigente(con, emisor_id, id_)
    if fila is None:
        return Valor()
    v = _propio(fila)
    vistas |= {id_}
    for r in rectificativas(con, emisor_id, id_):
        suya = (r["num_serie"], r["fecha_expedicion"])
        if suya in vistas or r["num_serie"] == excluir:
            continue
        if len(originales(con, r["id"])) > 1:
            v.compartida = True
            continue
        otro = valor(con, emisor_id, suya, excluir, vistas)
        if metodo(r) == "S":
            otro.compartida |= v.compartida
            v = otro
        else:
            v.sumar(otro)
            v.compartida |= otro.compartida
    return v


def ascendientes(con: sqlite3.Connection, emisor_id: int, ids: list[Id]) -> set[Id]:
    """The given invoices, those they correct, and so on."""
    vistas: set[Id] = set()
    pendientes = list(ids)
    while pendientes:
        id_ = pendientes.pop()
        if id_ in vistas:
            continue
        vistas.add(id_)
        if fila := vigente(con, emisor_id, id_):
            pendientes += originales(con, fila["id"])
    return vistas


def exceso(antes: Valor, despues: Valor, signo: int) -> bool:
    """True if more has been given back than there was, in total or in any tax group."""
    if despues.compartida or not signo:
        return False
    cero = [D(0)] * 3
    pares = [(antes.total, despues.total)]
    for clave, importes in despues.grupos.items():
        pares += zip(antes.grupos.get(clave, cero), importes)
    # Groups that already had the opposite sign (discounts) may stay as they were
    return any(signo * b < -TOLERANCIA and signo * b < signo * a for a, b in pares)
