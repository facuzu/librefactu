"""Local stand-in for AEAT, to try the whole circuit without a certificate or valid NIFs.

It accepts everything that fits the schema, except new invoices whose ref_externa starts with
SIM-RECHAZO or SIM-ERRORES, and invoices sent twice. Its memory is lost on restart.
"""

from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

from lxml import etree

from . import xml_builder as xb

_R = xb.NS["sf"].replace("SuministroInformacion", "RespuestaSuministro")
_SF = f"{{{xb.NS['sf']}}}"
_NS = {"env": xb.NS["soapenv"], "sfR": _R, "sf": xb.NS["sf"]}
ESPERA = 60


def _hijo(padre: etree._Element, nombre: str, texto: str | None = None) -> etree._Element:
    prefijo, local = nombre.split(":")
    e = etree.SubElement(padre, f"{{{_NS[prefijo]}}}{local}")
    e.text = texto
    return e


class Simulador:
    def __init__(self):
        self._altas: set[tuple[str, str, str]] = set()
        self._cerrojo = Lock()

    def __call__(self, mensaje: bytes) -> bytes:
        sobre = etree.fromstring(mensaje)
        raiz = etree.Element(f"{{{_NS['env']}}}Envelope", nsmap=_NS)
        cuerpo = _hijo(raiz, "env:Body")
        if fallos := xb.errores_xsd(sobre):
            f = _hijo(cuerpo, "env:Fault")
            etree.SubElement(f, "faultcode").text = "env:Client"
            etree.SubElement(f, "faultstring").text = f"Codigo[4102].{fallos[0]}"
            return etree.tostring(raiz)

        with self._cerrojo:
            lineas = [self._registro(r[0]) for r in sobre.iter("{*}RegistroFactura")]
        buenas = sum(x["estado"] != "Incorrecto" for x in lineas)
        r = _hijo(cuerpo, "sfR:RespuestaRegFactuSistemaFacturacion")
        cabecera = next(sobre.iter("{*}Cabecera"))
        if buenas:
            _hijo(r, "sfR:CSV", f"SIM-{uuid4().hex[:12].upper()}")
            d = _hijo(r, "sfR:DatosPresentacion")
            _hijo(d, "sf:NIFPresentador", cabecera.findtext("{*}ObligadoEmision/{*}NIF"))
            _hijo(d, "sf:TimestampPresentacion",
                  datetime.now(timezone.utc).isoformat(timespec="seconds"))
        c = _hijo(r, "sfR:Cabecera")
        c.extend(list(cabecera))
        _hijo(r, "sfR:TiempoEsperaEnvio", str(ESPERA))
        _hijo(r, "sfR:EstadoEnvio", "Incorrecto" if not buenas else "Correcto"
              if all(x["estado"] == "Correcto" for x in lineas) else "ParcialmenteCorrecto")
        for x in lineas:
            self._linea(r, x)
        return etree.tostring(raiz, xml_declaration=True, encoding="UTF-8")

    def _registro(self, r: etree._Element) -> dict:
        id_ = tuple(e.text for e in r.find(f"{_SF}IDFactura"))
        alta = r.tag == f"{_SF}RegistroAlta"
        ref = r.findtext(f"{_SF}RefExterna")
        nueva = alta and r.findtext(f"{_SF}Subsanacion") != "S"
        x = {"id": id_, "tipo": "Alta" if alta else "Anulacion", "ref": ref,
             "estado": "Correcto", "codigo": None, "descripcion": None, "duplicado": False}
        if nueva and id_ in self._altas:
            x |= {"estado": "Incorrecto", "codigo": "3000", "duplicado": True,
                  "descripcion": "Registro de facturación duplicado."}
        elif nueva and (ref or "").startswith("SIM-RECHAZO"):
            x |= {"estado": "Incorrecto", "codigo": "1100",
                  "descripcion": "Rechazo simulado."}
        elif nueva and (ref or "").startswith("SIM-ERRORES"):
            x |= {"estado": "AceptadoConErrores", "codigo": "2001",
                  "descripcion": "Aceptación con errores simulada."}
        if alta and x["estado"] != "Incorrecto":
            self._altas.add(id_)
        return x

    @staticmethod
    def _linea(r: etree._Element, x: dict) -> None:
        g = _hijo(r, "sfR:RespuestaLinea")
        i = _hijo(g, "sfR:IDFactura")
        for nombre, valor in zip(("IDEmisorFactura", "NumSerieFactura", "FechaExpedicionFactura"),
                                 x["id"]):
            _hijo(i, f"sf:{nombre}", valor)
        _hijo(_hijo(g, "sfR:Operacion"), "sf:TipoOperacion", x["tipo"])
        if x["ref"]:
            _hijo(g, "sfR:RefExterna", x["ref"])
        _hijo(g, "sfR:EstadoRegistro", x["estado"])
        if x["codigo"]:
            _hijo(g, "sfR:CodigoErrorRegistro", x["codigo"])
            _hijo(g, "sfR:DescripcionErrorRegistro", x["descripcion"])
        if x["duplicado"]:
            d = _hijo(g, "sfR:RegistroDuplicado")
            _hijo(d, "sf:IdPeticionRegistroDuplicado", "SIMULADO")
            _hijo(d, "sf:EstadoRegistroDuplicado", "Correcta")
