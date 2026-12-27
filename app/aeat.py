"""Talks to the AEAT web service: transports (real and simulated) and response parsing."""

import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection

from lxml import etree

from .config import Settings
from .simulador import Simulador

Transporte = Callable[[bytes], bytes]

_RUTA = "/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP"
_HOST = {  # (entorno, certificado de sello), from SistemaFacturacion.wsdl
    ("pruebas", False): "prewww1.aeat.es",
    ("pruebas", True): "prewww10.aeat.es",
    ("produccion", False): "www1.test.gob.es",
    ("produccion", True): "www10.test.gob.es",
}
# "Error técnico" / "Servicio no activo": worth retrying although AEAT blames the client
_TRANSITORIOS = {"3500", "3501", "4108", "4110", "4111", "4128", "4134"}


class ErrorTemporal(Exception):
    """Retry later. `entregado` is False only when AEAT certainly did not get the message."""

    def __init__(self, mensaje: str, entregado: bool = True):
        super().__init__(mensaje)
        self.entregado = entregado


class EnvioRechazado(Exception):
    """AEAT refused the whole message: resending it unchanged would fail again."""


@dataclass(frozen=True)
class Linea:
    num_serie: str
    fecha: str
    tipo: str
    estado: str
    codigo: str | None
    descripcion: str | None
    estado_duplicado: str | None


@dataclass(frozen=True)
class Respuesta:
    estado: str
    csv: str | None
    espera: int | None
    lineas: list[Linea]


def crear_transporte(s: Settings) -> Transporte | None:
    if s.aeat_envio == "real":
        return TransporteReal(s)
    return Simulador() if s.aeat_envio == "simulado" else None


class TransporteReal:
    def __init__(self, s: Settings):
        self._host = _HOST[s.aeat_entorno, s.aeat_cert_sello]
        self._ctx = ssl.create_default_context()
        self._ctx.load_cert_chain(s.aeat_cert_pem, s.aeat_key_pem,
                                  s.aeat_key_password.get_secret_value())

    def __call__(self, mensaje: bytes) -> bytes:
        con = HTTPSConnection(self._host, timeout=60, context=self._ctx)
        try:
            try:
                con.connect()
            except OSError as e:
                raise ErrorTemporal(f"Sin conexión con la AEAT: {e}", entregado=False) from e
            try:
                con.request("POST", _RUTA, mensaje, {
                    "Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'})
                r = con.getresponse()
                cuerpo = r.read()
            except (OSError, HTTPException) as e:
                raise ErrorTemporal(f"La AEAT no ha respondido: {e!r}") from e
        finally:
            con.close()
        # SOAP faults arrive as HTTP 500 with an XML body; anything else is not from the service
        if r.status not in (200, 500):
            raise ErrorTemporal(f"Respuesta HTTP {r.status} de la AEAT")
        return cuerpo


def _texto(padre: etree._Element, ruta: str) -> str | None:
    return (padre.findtext(ruta) or "").strip() or None


def interpretar(contenido: bytes) -> Respuesta:
    """Names are matched in any namespace: AEAT's own examples do not agree with its schema."""
    try:
        raiz = etree.fromstring(contenido, etree.XMLParser(resolve_entities=False,
                                                           no_network=True, huge_tree=True))
    except etree.XMLSyntaxError as e:
        raise ErrorTemporal("La respuesta de la AEAT no es un XML") from e

    fallo = next(raiz.iter("{*}Fault"), None)
    if fallo is not None:
        texto = _texto(fallo, "{*}faultstring") or "Error sin descripción"
        codigo = re.search(r"Codigo\[(\d+)\]", texto)
        es_cliente = (_texto(fallo, "{*}faultcode") or "").endswith("Client")
        if es_cliente and not (codigo and codigo[1] in _TRANSITORIOS):
            raise EnvioRechazado(texto)
        raise ErrorTemporal(texto)

    r = next(raiz.iter("{*}RespuestaRegFactuSistemaFacturacion"), None)
    estado = None if r is None else _texto(r, "{*}EstadoEnvio")
    if estado is None:
        raise ErrorTemporal("La respuesta de la AEAT no tiene el formato esperado")
    espera = _texto(r, "{*}TiempoEsperaEnvio")
    return Respuesta(estado, _texto(r, "{*}CSV"),
                     int(espera) if espera and espera.isdecimal() else None,
                     [_linea(x) for x in r.iterfind("{*}RespuestaLinea")])


def _linea(x: etree._Element) -> Linea:
    return Linea(
        num_serie=_texto(x, "{*}IDFactura/{*}NumSerieFactura") or "",
        fecha=_texto(x, "{*}IDFactura/{*}FechaExpedicionFactura") or "",
        tipo="anulacion" if _texto(x, "{*}Operacion/{*}TipoOperacion") == "Anulacion" else "alta",
        estado=_texto(x, "{*}EstadoRegistro") or "",
        codigo=_texto(x, "{*}CodigoErrorRegistro"),
        descripcion=_texto(x, "{*}DescripcionErrorRegistro"),
        estado_duplicado=_texto(x, "{*}RegistroDuplicado/{*}EstadoRegistroDuplicado"))
