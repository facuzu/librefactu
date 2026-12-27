"""Builds the SOAP message expected by the AEAT VerifactuSOAP endpoint.

Element order matters: it follows the xsd:sequence definitions in SuministroInformacion.xsd.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import cache
from pathlib import Path

from lxml import etree

from .config import Settings
from .huella import huella_alta, huella_anulacion
from .models import FacturaReferida, Persona, RegistroAlta, RegistroAnulacion
from .rules import suma_cuotas, suma_total

_WS = ("https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones"
       "/es/aeat/tike/cont/ws/")
NS = {
    "soapenv": "http://schemas.xmlsoap.org/soap/envelope/",
    "sfLR": _WS + "SuministroLR.xsd",
    "sf": _WS + "SuministroInformacion.xsd",
}
_ESQUEMAS = Path(__file__).parent / "schemas"


@dataclass(frozen=True)
class Anterior:
    """Previous record in the chain."""
    nif_emisor: str
    num_serie: str
    fecha_expedicion: str
    huella: str


@dataclass(frozen=True)
class Contexto:
    """Who issues the records, and with which system."""
    s: Settings
    nif: str
    nombre_razon: str
    numero_instalacion: str
    multiples_ot: bool


def fmt_fecha(valor: date) -> str:
    return f"{valor.day:02}-{valor.month:02}-{valor.year:04}"


def fmt_importe(valor: Decimal) -> str:
    return f"{valor + 0:.2f}"  # "+ 0" turns -0 into 0


def _q(nombre: str) -> str:
    prefijo, local = nombre.split(":")
    return f"{{{NS[prefijo]}}}{local}"


def _grupo(padre: etree._Element, nombre: str) -> etree._Element:
    return etree.SubElement(padre, _q(f"sf:{nombre}"))


def _campo(padre: etree._Element, nombre: str, valor) -> None:
    """Append a leaf element; None and False are omitted (optional S/N flags default to N)."""
    if valor is None or valor is False:
        return
    if valor is True:
        valor = "S"
    elif isinstance(valor, Decimal):
        valor = fmt_importe(valor)
    elif isinstance(valor, date):
        valor = fmt_fecha(valor)
    _grupo(padre, nombre).text = valor


def _persona(padre: etree._Element, nombre: str, p: Persona) -> None:
    g = _grupo(padre, nombre)
    _campo(g, "NombreRazon", p.nombre_razon)
    _campo(g, "NIF", p.nif)
    if p.id_otro:
        o = _grupo(g, "IDOtro")
        _campo(o, "CodigoPais", p.id_otro.codigo_pais)
        _campo(o, "IDType", p.id_otro.id_type)
        _campo(o, "ID", p.id_otro.id)


def _referidas(padre: etree._Element, grupo: str, elemento: str,
               facturas: list[FacturaReferida], nif: str) -> None:
    if not facturas:
        return
    g = _grupo(padre, grupo)
    for f in facturas:
        i = _grupo(g, elemento)
        _campo(i, "IDEmisorFactura", f.nif_emisor or nif)
        _campo(i, "NumSerieFactura", f.num_serie)
        _campo(i, "FechaExpedicionFactura", f.fecha_expedicion)


def _encadenamiento(padre: etree._Element, anterior: Anterior | None) -> None:
    g = _grupo(padre, "Encadenamiento")
    if anterior is None:
        _campo(g, "PrimerRegistro", "S")
        return
    a = _grupo(g, "RegistroAnterior")
    _campo(a, "IDEmisorFactura", anterior.nif_emisor)
    _campo(a, "NumSerieFactura", anterior.num_serie)
    _campo(a, "FechaExpedicionFactura", anterior.fecha_expedicion)
    _campo(a, "Huella", anterior.huella)


def _sistema(padre: etree._Element, ctx: Contexto) -> None:
    s = ctx.s
    g = _grupo(padre, "SistemaInformatico")
    _campo(g, "NombreRazon", s.sif_nombre_razon)
    _campo(g, "NIF", s.sif_nif)
    _campo(g, "NombreSistemaInformatico", s.sif_nombre_sistema)
    _campo(g, "IdSistemaInformatico", s.sif_id_sistema)
    _campo(g, "Version", s.sif_version)
    _campo(g, "NumeroInstalacion", ctx.numero_instalacion)
    _campo(g, "TipoUsoPosibleSoloVerifactu", "S" if s.sif_solo_verifactu else "N")
    _campo(g, "TipoUsoPosibleMultiOT", "S")
    _campo(g, "IndicadorMultiplesOT", "S" if ctx.multiples_ot else "N")


def totales(f: RegistroAlta) -> tuple[Decimal, Decimal]:
    cuota = suma_cuotas(f) if f.cuota_total is None else f.cuota_total
    importe = suma_total(f) if f.importe_total is None else f.importe_total
    return cuota, importe


def construir_alta(f: RegistroAlta, ctx: Contexto, anterior: Anterior | None,
                   generado: str) -> tuple[etree._Element, str]:
    nif, fecha = ctx.nif, fmt_fecha(f.fecha_expedicion)
    cuota, importe = totales(f)

    r = etree.Element(_q("sf:RegistroAlta"), nsmap=NS)
    _campo(r, "IDVersion", "1.0")
    i = _grupo(r, "IDFactura")
    _campo(i, "IDEmisorFactura", nif)
    _campo(i, "NumSerieFactura", f.num_serie)
    _campo(i, "FechaExpedicionFactura", fecha)
    _campo(r, "RefExterna", f.ref_externa)
    _campo(r, "NombreRazonEmisor", ctx.nombre_razon)
    _campo(r, "Subsanacion", f.subsanacion)
    _campo(r, "RechazoPrevio", f.rechazo_previo)
    _campo(r, "TipoFactura", f.tipo_factura)
    _campo(r, "TipoRectificativa", f.tipo_rectificativa)
    _referidas(r, "FacturasRectificadas", "IDFacturaRectificada", f.facturas_rectificadas, nif)
    _referidas(r, "FacturasSustituidas", "IDFacturaSustituida", f.facturas_sustituidas, nif)
    if f.importe_rectificacion:
        g = _grupo(r, "ImporteRectificacion")
        _campo(g, "BaseRectificada", f.importe_rectificacion.base_rectificada)
        _campo(g, "CuotaRectificada", f.importe_rectificacion.cuota_rectificada)
        _campo(g, "CuotaRecargoRectificado", f.importe_rectificacion.cuota_recargo_rectificado)
    _campo(r, "FechaOperacion", f.fecha_operacion)
    _campo(r, "DescripcionOperacion", f.descripcion_operacion)
    _campo(r, "FacturaSimplificadaArt7273", f.factura_simplificada_art_7273)
    _campo(r, "FacturaSinIdentifDestinatarioArt61d", f.factura_sin_identif_destinatario_art_61d)
    _campo(r, "Macrodato", abs(importe) >= 100_000_000)
    _campo(r, "EmitidaPorTerceroODestinatario", f.emitida_por)
    if f.tercero:
        _persona(r, "Tercero", f.tercero)
    if f.destinatarios:
        g = _grupo(r, "Destinatarios")
        for p in f.destinatarios:
            _persona(g, "IDDestinatario", p)
    _campo(r, "Cupon", f.cupon)
    g = _grupo(r, "Desglose")
    for d in f.desglose:
        x = _grupo(g, "DetalleDesglose")
        _campo(x, "Impuesto", d.impuesto)
        _campo(x, "ClaveRegimen", d.clave_regimen)
        _campo(x, "CalificacionOperacion", d.calificacion_operacion)
        _campo(x, "OperacionExenta", d.operacion_exenta)
        _campo(x, "TipoImpositivo", d.tipo_impositivo)
        _campo(x, "BaseImponibleOimporteNoSujeto", d.base_imponible)
        _campo(x, "BaseImponibleACoste", d.base_imponible_a_coste)
        _campo(x, "CuotaRepercutida", d.cuota_repercutida)
        _campo(x, "TipoRecargoEquivalencia", d.tipo_recargo_equivalencia)
        _campo(x, "CuotaRecargoEquivalencia", d.cuota_recargo_equivalencia)
    _campo(r, "CuotaTotal", cuota)
    _campo(r, "ImporteTotal", importe)
    _encadenamiento(r, anterior)
    _sistema(r, ctx)
    _campo(r, "FechaHoraHusoGenRegistro", generado)
    _campo(r, "NumRegistroAcuerdoFacturacion", f.num_registro_acuerdo_facturacion)
    _campo(r, "IdAcuerdoSistemaInformatico", f.id_acuerdo_sistema_informatico)
    huella = huella_alta(nif, f.num_serie, fecha, f.tipo_factura, fmt_importe(cuota),
                         fmt_importe(importe), anterior and anterior.huella, generado)
    _campo(r, "TipoHuella", "01")
    _campo(r, "Huella", huella)
    return r, huella


def construir_anulacion(a: RegistroAnulacion, ctx: Contexto, anterior: Anterior | None,
                        generado: str) -> tuple[etree._Element, str]:
    nif, fecha = ctx.nif, fmt_fecha(a.fecha_expedicion)

    r = etree.Element(_q("sf:RegistroAnulacion"), nsmap=NS)
    _campo(r, "IDVersion", "1.0")
    i = _grupo(r, "IDFactura")
    _campo(i, "IDEmisorFacturaAnulada", nif)
    _campo(i, "NumSerieFacturaAnulada", a.num_serie)
    _campo(i, "FechaExpedicionFacturaAnulada", fecha)
    _campo(r, "RefExterna", a.ref_externa)
    _campo(r, "SinRegistroPrevio", a.sin_registro_previo)
    _campo(r, "RechazoPrevio", a.rechazo_previo)
    _campo(r, "GeneradoPor", a.generado_por)
    if a.generador:
        _persona(r, "Generador", a.generador)
    _encadenamiento(r, anterior)
    _sistema(r, ctx)
    _campo(r, "FechaHoraHusoGenRegistro", generado)
    huella = huella_anulacion(nif, a.num_serie, fecha, anterior and anterior.huella, generado)
    _campo(r, "TipoHuella", "01")
    _campo(r, "Huella", huella)
    return r, huella


def construir_mensaje(registros: list[etree._Element], nif: str, nombre_razon: str,
                      incidencia: bool = False) -> etree._Element:
    sobre = etree.Element(_q("soapenv:Envelope"), nsmap=NS)
    etree.SubElement(sobre, _q("soapenv:Header"))
    cuerpo = etree.SubElement(sobre, _q("soapenv:Body"))
    raiz = etree.SubElement(cuerpo, _q("sfLR:RegFactuSistemaFacturacion"))
    cabecera = etree.SubElement(raiz, _q("sfLR:Cabecera"))
    obligado = _grupo(cabecera, "ObligadoEmision")
    _campo(obligado, "NombreRazon", nombre_razon)
    _campo(obligado, "NIF", nif)
    if incidencia:
        _campo(_grupo(cabecera, "RemisionVoluntaria"), "Incidencia", "S")
    for registro in registros:
        etree.SubElement(raiz, _q("sfLR:RegistroFactura")).append(registro)
    return sobre


@cache
def _esquema() -> etree.XMLSchema:
    return etree.XMLSchema(etree.parse(_ESQUEMAS / "SuministroLR.xsd"))


def errores_xsd(sobre: etree._Element) -> list[str]:
    """Validate the SOAP body payload against the official AEAT schema."""
    # Re-parse so the payload is a standalone document, as AEAT will see it
    raiz = etree.fromstring(etree.tostring(sobre.find("soapenv:Body", NS)[0]))
    esquema = _esquema()
    if esquema.validate(raiz):
        return []
    return [error.message for error in esquema.error_log]


def serializar(sobre: etree._Element) -> bytes:
    return etree.tostring(sobre, xml_declaration=True, encoding="UTF-8", pretty_print=True)


def a_texto(registro: etree._Element) -> str:
    """The record on its own, as stored in the database until it is sent."""
    return etree.tostring(registro, encoding="unicode")


def extraer_registros(mensaje: bytes) -> list[str]:
    raiz = etree.fromstring(mensaje, etree.XMLParser(remove_blank_text=True))
    return [a_texto(r[0]) for r in raiz.iter(_q("sfLR:RegistroFactura"))]


def facturas_rectificadas(registro: str) -> list[tuple[str, str]]:
    """Number and date of the invoices that a stored record corrects."""
    return [(f.findtext(_q("sf:NumSerieFactura")), f.findtext(_q("sf:FechaExpedicionFactura")))
            for f in etree.fromstring(registro).iter(_q("sf:IDFacturaRectificada"))]
