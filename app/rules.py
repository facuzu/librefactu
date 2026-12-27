"""AEAT business rules that can be checked offline.

Source: Validaciones_Errores_Veri-Factu.pdf v1.2.2 (section 3.1). Codes come from AEAT's
errores.properties. Rules AEAT only reports as "accepted with errors" (totals) are also
rejected here, since such records would have to be corrected afterwards.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D

from .models import DetalleDesglose, Persona, RegistroAlta, RegistroAnulacion
from .nif import error_brexit, es_nif_iva_valido, es_nif_persona_fisica

RECTIFICATIVAS = {"R1", "R2", "R3", "R4", "R5"}
COMPLETAS = {"F1", "F3", "R1", "R2", "R3", "R4"}
MARGEN = D(10)
# Regimes where AEAT does not reconcile totals with the breakdown
SIN_CUADRE = {"03", "05", "06", "08", "09"}

_L8A = {f"{n:02}" for n in (*range(1, 12), 14, 15, 17, 18, 19, 20)}
CLAVES = {
    "01": _L8A,
    "02": {"01", "08", "11", "18", "19", "20"},
    "03": _L8A | {"21"},
}


@dataclass(frozen=True)
class ErrorRegla:
    codigo: str
    campo: str
    mensaje: str


class Errores(list[ErrorRegla]):
    def si(self, condicion, codigo: str, campo: str, mensaje: str) -> None:
        if condicion:
            self.append(ErrorRegla(codigo, campo, mensaje))


def requiere_totales(f: RegistroAlta) -> bool:
    return any(d.clave_regimen in SIN_CUADRE for d in f.desglose)


def suma_cuotas(f: RegistroAlta) -> D:
    return sum(((d.cuota_repercutida or 0) + (d.cuota_recargo_equivalencia or 0)
                for d in f.desglose), D(0))


def suma_total(f: RegistroAlta) -> D:
    return suma_cuotas(f) + sum((d.base_imponible for d in f.desglose), D(0))


def _persona(e: Errores, p: Persona, campo: str, fecha: date, admite_no_censado: bool) -> None:
    o = p.id_otro
    if o is None:
        return
    campo += ".id_otro"
    if o.id_type == "02":
        e.si(not es_nif_iva_valido(o.id), "1103", f"{campo}.id",
             "El ID no se ajusta a la estructura NIF-IVA (prefijo de país + número)")
        codigo = error_brexit(o.id, fecha)
        e.si(codigo, codigo or "", f"{campo}.id", "Prefijo GB/XI no permitido para esa fecha")
        if o.codigo_pais:
            prefijos = {"GR": {"EL"}, "GB": {"GB", "XI"}}.get(o.codigo_pais, {o.codigo_pais})
            e.si(o.id[:2] not in prefijos, "1122", f"{campo}.codigo_pais",
                 "CodigoPais no coincide con el prefijo del identificador")
        return
    e.si(not o.codigo_pais, "1111", f"{campo}.codigo_pais",
         "CodigoPais es obligatorio salvo para NIF-IVA (02)")
    if o.id_type == "07":
        if not admite_no_censado:
            e.si(True, "1211", f"{campo}.id_type", "No se admite IDType 07 (No censado)")
            return
        e.si(o.codigo_pais and o.codigo_pais != "ES", "1126", f"{campo}.codigo_pais",
             "Con IDType 07 el CodigoPais debe ser ES")
        e.si(not es_nif_persona_fisica(o.id), "1131", f"{campo}.id",
             "Con IDType 07 el ID debe ser el NIF de una persona física")
    elif o.id_type != "03":
        e.si(o.codigo_pais == "ES", "1126", f"{campo}.id_type",
             "Con CodigoPais ES solo se admite Pasaporte (03) o No censado (07)")


def _recargo(e: Errores, d: DetalleDesglose, c: str, fecha: date) -> None:
    """IVA equivalence surcharge allowed for each VAT rate."""
    tipo, recargo = d.tipo_impositivo, d.tipo_recargo_equivalencia
    if recargo is None:
        return
    if tipo == 5:
        permitidos, codigo = ({D("0.5")}, "1167") if fecha <= date(2022, 12, 31) else (
            {D("0.62")}, "1168")
    elif tipo == 0:
        if fecha >= date(2024, 10, 1):
            permitidos, codigo = {D("0.26")}, "1170"
        elif fecha >= date(2023, 1, 1):
            permitidos, codigo = {D(0)}, "1165"
        else:
            permitidos, codigo = {D(x) for x in
                                  ("0", "0.26", "0.5", "0.62", "1", "1.4", "1.75", "5.2")}, "1127"
    else:
        permitidos, codigo = {
            D(21): ({D("5.2"), D("1.75")}, "1162"),
            D(10): ({D("1.4")}, "1163"),
            D("7.5"): ({D(1)}, "1169"),
            D(4): ({D("0.5")}, "1164"),
            D(2): ({D("0.26")}, "1166"),
        }.get(tipo, (set(), "1127"))
    e.si(recargo not in permitidos, codigo, f"{c}.tipo_recargo_equivalencia",
         f"TipoRecargoEquivalencia {recargo} no permitido para TipoImpositivo {tipo}")


def _cuota(e: Errores, f: RegistroAlta, d: DetalleDesglose, c: str) -> None:
    if d.tipo_impositivo is None or d.cuota_repercutida is None:
        e.si(True, "1208", c, "Con S1 son obligatorios TipoImpositivo y CuotaRepercutida")
        return
    if f.tipo_rectificativa == "I" or f.tipo_factura in ("R2", "R3"):
        return
    a_coste = d.base_imponible_a_coste is not None
    base = d.base_imponible_a_coste if a_coste else d.base_imponible
    e.si(base * d.cuota_repercutida < 0, "1140" if a_coste else "1143",
         f"{c}.cuota_repercutida", "La cuota y la base deben tener el mismo signo")
    esperada = base * d.tipo_impositivo / 100
    e.si(abs(d.cuota_repercutida - esperada) > MARGEN, "1144" if a_coste else "1142",
         f"{c}.cuota_repercutida", f"CuotaRepercutida no cuadra: se esperaba {esperada:.2f} ± 10")


def _detalle(e: Errores, f: RegistroAlta, d: DetalleDesglose, c: str, fecha: date) -> None:
    clave, calif, exenta = d.clave_regimen, d.calificacion_operacion, d.operacion_exenta
    iva, iva_igic = d.impuesto == "01", d.impuesto in ("01", "03")

    if d.impuesto == "05":
        e.si(clave, "1260", f"{c}.clave_regimen", "ClaveRegimen no se admite con Impuesto 05")
    elif not clave:
        e.si(True, "1245", f"{c}.clave_regimen", "ClaveRegimen es obligatoria")
    else:
        e.si(clave not in CLAVES[d.impuesto], "1246", f"{c}.clave_regimen",
             f"ClaveRegimen {clave} no válida para Impuesto {d.impuesto}")

    e.si(not calif and not exenta, "1195", c,
         "Debe informarse calificacion_operacion u operacion_exenta")
    e.si(calif and exenta, "1196", c,
         "calificacion_operacion y operacion_exenta son excluyentes")

    e.si(d.base_imponible_a_coste is not None and clave != "06"
         and d.impuesto not in ("02", "05"), "1257", f"{c}.base_imponible_a_coste",
         "Solo se admite con ClaveRegimen 06 o Impuesto 02/05")

    impositivos = (d.tipo_impositivo, d.cuota_repercutida,
                   d.tipo_recargo_equivalencia, d.cuota_recargo_equivalencia)
    hay_impositivos = any(x is not None for x in impositivos)
    e.si((d.tipo_recargo_equivalencia is None) != (d.cuota_recargo_equivalencia is None),
         "1284", c, "Tipo y cuota de recargo de equivalencia deben informarse juntos")

    if exenta:
        e.si(hay_impositivos, "1238", c,
             "Una operación exenta no admite tipos, cuotas ni recargos")
        e.si(exenta in ("E7", "E8") and d.impuesto != "03", "1182", f"{c}.operacion_exenta",
             "E7 y E8 solo se admiten para IGIC")
        e.si(iva_igic and clave == "01" and exenta in ("E2", "E3"), "1199",
             f"{c}.operacion_exenta", "Con ClaveRegimen 01 no se admiten E2 ni E3")
        e.si(iva and exenta == "E5" and any(p.nif for p in f.destinatarios), "1289",
             "destinatarios", "Con E5 los destinatarios deben identificarse con id_otro")
    elif calif == "S1":
        _cuota(e, f, d, c)
        if iva and d.tipo_impositivo is not None:
            tipo = d.tipo_impositivo
            campo = f"{c}.tipo_impositivo"
            e.si(tipo not in {D(0), D(2), D(4), D(5), D("7.5"), D(10), D(21)}, "1124", campo,
                 f"TipoImpositivo {tipo} no permitido para IVA")
            e.si(tipo == 5 and not date(2022, 7, 1) <= fecha <= date(2024, 9, 30), "1194",
                 campo, "El 5% solo se admite del 01-07-2022 al 30-09-2024")
            e.si(tipo in (D(2), D("7.5"))
                 and not date(2024, 10, 1) <= fecha <= date(2024, 12, 31), "1235",
                 campo, "El 2% y el 7,5% solo se admiten del 01-10-2024 al 31-12-2024")
            _recargo(e, d, c, fecha)
    elif calif:
        if calif == "S2":
            e.si(f.tipo_factura not in COMPLETAS, "1197", "tipo_factura",
                 "S2 no se admite en facturas F2 ni R5")
            e.si(d.tipo_impositivo != 0 or d.cuota_repercutida != 0, "1198", c,
                 "Con S2, TipoImpositivo y CuotaRepercutida deben informarse con valor 0")
        elif iva:
            e.si(hay_impositivos, "1237", c, "N1/N2 no admite tipos, cuotas ni recargos en IVA")
        else:
            e.si(d.cuota_repercutida, "1207", f"{c}.cuota_repercutida",
                 "La cuota solo puede ser distinta de 0 con S1")
        e.si((calif == "S2" or not iva) and d.tipo_recargo_equivalencia is not None, "1281", c,
             "El recargo de equivalencia solo se admite con S1")

    if iva and clave == "11":
        e.si(d.tipo_impositivo is not None and d.tipo_impositivo != 21, "1206",
             f"{c}.tipo_impositivo", "Con ClaveRegimen 11 el tipo debe ser 21")
    if d.impuesto == "03" and clave == "20":
        e.si(calif != "N2", "1293", c, "Con ClaveRegimen 20 (IGIC) la calificación debe ser N2")
    if not iva_igic:
        return
    if clave == "02":
        e.si(not exenta, "1286", c, "Con ClaveRegimen 02 solo se admite operacion_exenta")
    elif clave == "03":
        e.si(calif and calif != "S1", "1200", c, "Con ClaveRegimen 03 solo se admite S1")
    elif clave == "04":
        e.si(calif and calif != "S2", "1201", c,
             "Con ClaveRegimen 04 solo se admite S2 u operacion_exenta")
    elif clave == "06":
        e.si(f.tipo_factura in ("F2", "F3", "R5") or d.base_imponible_a_coste is None, "1202", c,
             "Con ClaveRegimen 06 no se admiten F2/F3/R5 y es obligatoria la base a coste")
    elif clave == "07":
        e.si(calif in ("S2", "N1", "N2") or exenta in ("E2", "E3", "E4", "E5"), "1203", c,
             "Calificación o exención no compatible con ClaveRegimen 07")
    elif clave == "08":
        e.si(calif != "N2", "1252", c, "Con ClaveRegimen 08 la calificación debe ser N2")
    elif clave == "10":
        e.si(calif != "N1" or f.tipo_factura != "F1" or any(not p.nif for p in f.destinatarios),
             "1205", c, "ClaveRegimen 10 exige N1, factura F1 y destinatarios con NIF")
    elif clave == "14":
        e.si(not f.fecha_operacion or f.fecha_operacion <= f.fecha_expedicion, "1147",
             "fecha_operacion", "Con ClaveRegimen 14 es obligatoria y posterior a la expedición")
        e.si(f.tipo_factura not in ("F1", "R1", "R2", "R3", "R4"), "1148", "tipo_factura",
             "Con ClaveRegimen 14 solo se admiten F1, R1, R2, R3 o R4")
        e.si(any(not p.nif or p.nif[0] not in "PQSV" for p in f.destinatarios), "1149",
             "destinatarios", "Con ClaveRegimen 14 el NIF debe comenzar por P, Q, S o V")


def validar_alta(f: RegistroAlta, nif_obligado: str, hoy: date) -> list[ErrorRegla]:
    e = Errores()
    fecha = f.fecha_operacion or f.fecha_expedicion
    es_rect = f.tipo_factura in RECTIFICATIVAS

    # Dates
    e.si(f.fecha_expedicion > hoy, "1112", "fecha_expedicion", "Es superior a la fecha actual")
    e.si(f.fecha_expedicion < date(2024, 10, 28), "1152", "fecha_expedicion",
         "No puede ser inferior al 28-10-2024")
    # A new invoice is issued now. Corrections keep the date of the invoice they correct
    e.si(not f.subsanacion and f.fecha_expedicion < hoy, "LOCAL", "fecha_expedicion",
         "Una factura nueva debe llevar la fecha de hoy; indique la del servicio en "
         "fecha_operacion")
    if f.fecha_operacion:
        # Compare tuples: replace(year=...) would fail on 29 February
        e.si((f.fecha_operacion.year + 20, f.fecha_operacion.month, f.fecha_operacion.day)
             < (hoy.year, hoy.month, hoy.day), "1134", "fecha_operacion",
             "Es anterior a la fecha actual menos veinte años")
        e.si(f.fecha_operacion.year > hoy.year + 1, "1125", "fecha_operacion",
             "Es superior al año siguiente al actual")
        diferible = (any(d.clave_regimen in ("14", "15") for d in f.desglose)
                     or all(d.impuesto not in ("01", "03") for d in f.desglose))
        e.si(f.fecha_operacion > f.fecha_expedicion and not diferible, "1146",
             "fecha_operacion", "Solo puede ser posterior a la expedición con ClaveRegimen 14 o 15")
        e.si(f.fecha_operacion > hoy and not diferible, "1173", "fecha_operacion",
             "Solo puede ser futura con ClaveRegimen 14 o 15")

    # Numbering (local rules)
    e.si(f.num_serie and not f.subsanacion, "LOCAL", "num_serie",
         "El número lo asigna el servicio; indíquelo solo con subsanacion=true")
    e.si(f.subsanacion and not f.num_serie, "LOCAL", "num_serie",
         "Es obligatorio al subsanar una factura ya emitida")

    # Correction flags
    e.si(f.rechazo_previo == "X" and not f.subsanacion, "1153", "rechazo_previo",
         "El valor X exige subsanacion=true")
    e.si(f.rechazo_previo == "S" and not f.subsanacion, "1161", "rechazo_previo",
         "El valor S exige subsanacion=true")

    # Corrective / substitute invoices
    e.si(es_rect and not f.tipo_rectificativa, "1114", "tipo_rectificativa",
         "Es obligatorio en facturas rectificativas")
    e.si(not es_rect and f.tipo_rectificativa, "1115", "tipo_rectificativa",
         "Solo se admite en facturas rectificativas")
    e.si(f.facturas_sustituidas and f.tipo_factura != "F3", "1116", "facturas_sustituidas",
         "Solo se admite en facturas F3")
    e.si(f.facturas_rectificadas and not es_rect, "1117", "facturas_rectificadas",
         "Solo se admite en facturas rectificativas")
    # Local rule: optional for AEAT, but without it the original cannot be checked
    e.si(es_rect and not f.facturas_rectificadas, "LOCAL", "facturas_rectificadas",
         "Debe indicarse al menos una factura original en las rectificativas")
    e.si(f.tipo_rectificativa == "S" and not f.importe_rectificacion, "1118",
         "importe_rectificacion", "Es obligatorio en rectificativas por sustitución")
    e.si(f.tipo_rectificativa != "S" and f.importe_rectificacion, "1119",
         "importe_rectificacion", "Solo se admite en rectificativas por sustitución")

    # Invoice-type flags
    e.si(f.factura_simplificada_art_7273 and f.tipo_factura not in COMPLETAS, "1183",
         "factura_simplificada_art_7273", "Solo se admite con F1, F3, R1, R2, R3 o R4")
    e.si(f.factura_sin_identif_destinatario_art_61d and f.tipo_factura not in ("F2", "R5"),
         "1185", "factura_sin_identif_destinatario_art_61d", "Solo se admite con F2 o R5")
    e.si(f.cupon and f.tipo_factura not in ("R1", "R5"), "1157", "cupon",
         "Solo se admite con R1 o R5")

    # Third party and recipients
    e.si(f.emitida_por, "LOCAL", "emitida_por",
         "Las facturas emitidas por terceros o por el destinatario requieren series propias "
         "(art. 6.1.a RD 1619/2012), aún no disponibles")
    e.si(f.emitida_por == "T" and not f.tercero, "1186", "tercero", "Es obligatorio")
    e.si(f.emitida_por == "D" and not f.destinatarios, "1158", "destinatarios", "Es obligatorio")
    e.si(f.tercero and f.emitida_por != "T", "1187", "tercero",
         "Solo se admite con emitida_por = T")
    if f.tercero:
        e.si(f.tercero.nif == nif_obligado, "1188", "tercero.nif",
             "Debe ser distinto del NIF del obligado a la emisión")
        _persona(e, f.tercero, "tercero", fecha, admite_no_censado=False)
    e.si(f.tipo_factura in COMPLETAS and not f.destinatarios, "1189", "destinatarios",
         f"Es obligatorio en facturas {f.tipo_factura}")
    e.si(f.tipo_factura not in COMPLETAS and f.destinatarios, "1190", "destinatarios",
         f"No se admite en facturas {f.tipo_factura}")
    for i, p in enumerate(f.destinatarios):
        _persona(e, p, f"destinatarios[{i}]", fecha, admite_no_censado=True)
        if p.id_otro:
            e.si(f.tipo_factura == "R3" and p.id_otro.id_type != "07", "1191",
                 f"destinatarios[{i}]", "En R3 solo se admite NIF o IDType 07")
            e.si(f.tipo_factura == "R2" and p.id_otro.id_type not in ("02", "07"), "1192",
                 f"destinatarios[{i}]", "En R2 solo se admite NIF o IDType 02 o 07")

    # Breakdown and totals
    for i, d in enumerate(f.desglose):
        _detalle(e, f, d, f"desglose[{i}]", fecha)
    if (f.tipo_factura == "F2" and not f.factura_sin_identif_destinatario_art_61d
            and not f.num_registro_acuerdo_facturacion):
        suma = sum((d.base_imponible + (d.cuota_repercutida or 0) for d in f.desglose), D(0))
        e.si(suma > 3000 + MARGEN, "1150", "desglose",
             "Una factura simplificada no puede superar 3.000 euros")
    if requiere_totales(f):
        # Local rule: the breakdown sum is not reliable here, so never guess the totals
        for campo in ("cuota_total", "importe_total"):
            e.si(getattr(f, campo) is None, "LOCAL", campo,
                 "Debe indicarse explícitamente con ClaveRegimen 03, 05, 06, 08 o 09")
    else:
        e.si(f.cuota_total is not None and abs(f.cuota_total - suma_cuotas(f)) > MARGEN, "2006",
             "cuota_total", f"No cuadra con el desglose ({suma_cuotas(f):.2f} ± 10)")
        e.si(f.importe_total is not None and abs(f.importe_total - suma_total(f)) > MARGEN, "2005",
             "importe_total", f"No cuadra con el desglose ({suma_total(f):.2f} ± 10)")
    return e


def validar_anulacion(a: RegistroAnulacion, nif_obligado: str, hoy: date) -> list[ErrorRegla]:
    e = Errores()
    e.si((a.generado_por is None) != (a.generador is None), "1224", "generador",
         "generado_por y generador deben informarse juntos")
    if a.generador:
        e.si(a.generado_por == "E" and not a.generador.nif, "1227", "generador.nif",
             "Es obligatorio con generado_por = E")
        e.si(a.generador.nif == nif_obligado, "1259", "generador.nif",
             "Debe ser distinto del NIF del obligado a la emisión")
        _persona(e, a.generador, "generador", hoy, admite_no_censado=a.generado_por == "D")
    return e
