"""Request/response models. Structure only: cross-field AEAT rules live in rules.py."""

import json
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from .nif import es_nif_valido


def _xml(valor: str) -> str:
    if any((ord(c) < 32 and c not in "\t\n\r") or 0xD800 <= ord(c) <= 0xDFFF
           or c in "\ufffe\uffff" for c in valor):
        raise ValueError("contiene caracteres no permitidos en XML")
    return valor


def _nif(valor: str) -> str:
    valor = valor.upper()
    if not es_nif_valido(valor):
        raise ValueError("[1123] El formato del NIF es incorrecto")
    return valor


def _num_serie(valor: str) -> str:
    if any(not 32 <= ord(c) <= 126 or c in "\"'<>=" for c in valor):
        raise ValueError("[1130] solo ASCII imprimible, sin los caracteres \" ' < > =")
    return valor


def _datos(valor: dict) -> dict:
    if len(json.dumps(valor, allow_nan=False)) > 200_000:
        raise ValueError("no puede superar 200.000 caracteres")
    return valor


def _texto(maximo: int):
    return Annotated[str, Field(min_length=1, max_length=maximo), AfterValidator(_xml)]


Nif = Annotated[str, AfterValidator(_nif)]
NumSerie = Annotated[str, Field(min_length=1, max_length=60), AfterValidator(_num_serie)]
Importe = Annotated[Decimal, Field(max_digits=14, decimal_places=2)]
# Free content that belongs to the caller: stored and returned as is
Datos = Annotated[dict[str, Any], AfterValidator(_datos)]
Tipo = Annotated[Decimal, Field(ge=0, max_digits=5, decimal_places=2)]


class Modelo(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class IDOtro(Modelo):
    codigo_pais: str | None = Field(None, pattern=r"^[A-Z]{2}$")
    id_type: Literal["02", "03", "04", "05", "06", "07"]
    id: _texto(20)


class Persona(Modelo):
    nombre_razon: _texto(120)
    nif: Nif | None = None
    id_otro: IDOtro | None = None

    @model_validator(mode="after")
    def _uno_u_otro(self):
        if (self.nif is None) == (self.id_otro is None):
            raise ValueError("debe informarse exactamente uno de: nif, id_otro")
        return self


class FacturaReferida(Modelo):
    nif_emisor: Nif | None = Field(None, description="Por defecto, el NIF del obligado")
    num_serie: _texto(60)
    fecha_expedicion: date


class ImporteRectificacion(Modelo):
    base_rectificada: Importe
    cuota_rectificada: Importe
    cuota_recargo_rectificado: Importe | None = None


class DetalleDesglose(Modelo):
    impuesto: Literal["01", "02", "03", "05"] = Field(
        "01", description="01 IVA, 02 IPSI, 03 IGIC, 05 otros")
    clave_regimen: str | None = Field(None, pattern=r"^\d{2}$", description="Listas L8A/L8B")
    calificacion_operacion: Literal["S1", "S2", "N1", "N2"] | None = None
    operacion_exenta: Literal["E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8"] | None = None
    tipo_impositivo: Tipo | None = None
    base_imponible: Importe = Field(description="BaseImponibleOimporteNoSujeto")
    base_imponible_a_coste: Importe | None = None
    cuota_repercutida: Importe | None = None
    tipo_recargo_equivalencia: Tipo | None = None
    cuota_recargo_equivalencia: Importe | None = None


class RegistroAlta(Modelo):
    tipo: Literal["alta"] = "alta"
    num_serie: NumSerie | None = Field(
        None, description="Lo asigna el servicio. Indicar solo con subsanacion=true")
    fecha_expedicion: date
    ref_externa: _texto(60) | None = Field(
        None, description="Identificador propio, único por emisor: evita duplicados al reintentar")
    subsanacion: bool = False
    rechazo_previo: Literal["N", "S", "X"] | None = None
    tipo_factura: Literal["F1", "F2", "F3", "R1", "R2", "R3", "R4", "R5"]
    tipo_rectificativa: Literal["S", "I"] | None = None
    facturas_rectificadas: list[FacturaReferida] = Field([], max_length=1000)
    facturas_sustituidas: list[FacturaReferida] = Field([], max_length=1000)
    importe_rectificacion: ImporteRectificacion | None = None
    fecha_operacion: date | None = None
    descripcion_operacion: _texto(500)
    factura_simplificada_art_7273: bool = False
    factura_sin_identif_destinatario_art_61d: bool = False
    emitida_por: Literal["T", "D"] | None = Field(
        None, description="EmitidaPorTerceroODestinatario: T tercero, D destinatario")
    tercero: Persona | None = None
    destinatarios: list[Persona] = Field([], max_length=1000)
    cupon: bool = False
    desglose: list[DetalleDesglose] = Field(min_length=1, max_length=12)
    cuota_total: Importe | None = Field(None, description="Si se omite, se calcula del desglose")
    importe_total: Importe | None = Field(None, description="Si se omite, se calcula del desglose")
    num_registro_acuerdo_facturacion: _texto(15) | None = None
    id_acuerdo_sistema_informatico: _texto(16) | None = None
    documento: Datos | None = Field(
        None, description="Datos propios para volver a imprimir la factura (líneas de producto, "
                          "direcciones...). Se guardan con ella y no se envían a la AEAT")


class RegistroAnulacion(Modelo):
    tipo: Literal["anulacion"] = "anulacion"
    num_serie: NumSerie
    fecha_expedicion: date
    ref_externa: _texto(60) | None = None
    sin_registro_previo: bool = False
    rechazo_previo: bool = False
    generado_por: Literal["E", "D", "T"] | None = None
    generador: Persona | None = None


Registro = Annotated[RegistroAlta | RegistroAnulacion, Field(discriminator="tipo")]


class Lote(Modelo):
    registros: list[Registro] = Field(min_length=1, max_length=1000)


class BorradorDatos(Modelo):
    datos: Datos = Field(description="Contenido libre. No se valida: puede estar incompleto")


class Borrador(BaseModel):
    id: int
    creado: str
    modificado: str
    datos: dict[str, Any]


class Domicilio(Modelo):
    """Domicilio fiscal. Se imprime en las facturas y no se envía a la AEAT."""
    direccion: _texto(200) = Field(description="Calle, número, piso...")
    codigo_postal: Annotated[str, Field(pattern=r"^[0-9]{5}$")]
    municipio: _texto(100)
    provincia: _texto(100)


class EmisorAlta(Modelo):
    nif: Nif
    nombre_razon: _texto(120)
    cuenta: _texto(100) | None = Field(
        None, description="Usuario de la plataforma que gestiona este emisor. Usar la misma "
                          "cuenta si gestiona varios (p. ej. una gestoría). Por defecto, el NIF")
    domicilio: Domicilio | None = None


class EmisorCambio(Modelo):
    nombre_razon: _texto(120) | None = None
    activo: bool | None = None


class Emisor(BaseModel):
    id: int
    nif: str
    nombre_razon: str
    activo: bool
    cuenta: str
    numero_instalacion: str
    domicilio: Domicilio | None = Field(description="Nulo si aún no se ha indicado")


class Clave(BaseModel):
    id: int
    prefijo: str
    creada: str
    revocada: str | None


class ClaveNueva(Clave):
    clave: str = Field(description="Solo se muestra una vez: guárdela")


class Serie(BaseModel):
    codigo: str
    ejercicio: int
    ultimo_numero: int
    ultima_factura: str


EstadoEnvio = Literal["pendiente", "enviando", "correcto", "aceptado_con_errores", "rechazado"]


class Envio(BaseModel):
    """Un mensaje enviado a la AEAT."""
    id: int
    destino: str
    inicio: str
    fin: str | None
    estado: str
    num_registros: int
    csv: str | None
    error: str | None


class Cola(BaseModel):
    modo: Literal["no", "simulado", "real"]
    pendientes: int
    bloqueo: str | None = Field(description="Error de la AEAT que hay que resolver antes de seguir")
    fallos_seguidos: int
    ultimo_error: str | None = Field(description="Motivo del último fallo, si aún no se ha resuelto")
    proximo_envio: str | None


class FacturaRef(BaseModel):
    num_serie: str
    fecha_expedicion: str


class RegistroEmitido(BaseModel):
    id: int
    tipo: Literal["alta", "anulacion"]
    nif_emisor: str
    num_serie: str
    fecha_expedicion: str
    tipo_factura: str | None
    ref_externa: str | None
    cuota_total: str | None
    importe_total: str | None
    fecha_hora_generacion: str
    huella: str
    huella_anterior: str | None
    fichero: str
    qr_url: str | None
    estado_envio: EstadoEnvio
    codigo_error: str | None
    descripcion_error: str | None
    csv: str | None = Field(description="Código seguro de verificación del envío a la AEAT")
    tiene_documento: bool
    rectifica: list[FacturaRef] = Field(description="Facturas que rectifica este registro")


class Rectificativa(BaseModel):
    registro: RegistroEmitido
    metodo: Literal["S", "I"] = Field(description="S por sustitución, I por diferencias")
    compartida: bool = Field(description="Rectifica varias facturas: no se sabe cuánto de cada una")


class GrupoPendiente(BaseModel):
    impuesto: str
    clave_regimen: str | None
    calificacion_operacion: str | None
    operacion_exenta: str | None
    tipo_impositivo: str | None
    tipo_recargo_equivalencia: str | None
    base_imponible: str
    cuota_repercutida: str
    cuota_recargo_equivalencia: str


class Rectificaciones(BaseModel):
    """Rectificativas vigentes de una factura y lo que queda de ella."""
    rectificativas: list[Rectificativa]
    total_pendiente: str
    agotada: bool = Field(description="No queda nada por rectificar")
    compartida: bool = Field(description="Alguna rectificativa es compartida: el pendiente no la "
                                         "descuenta y no se limita")
    desglose: list[GrupoPendiente]
