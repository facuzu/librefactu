"""Issues records: validates, numbers, chains, writes the XML and stores the state atomically."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import rectificaciones as rect
from . import series
from . import xml_builder as xb
from .config import Settings
from .models import (Borrador, Clave, Domicilio, Emisor, EmisorAlta, EmisorCambio,
                     GrupoPendiente, Rectificaciones, Rectificativa, RegistroAlta, RegistroAnulacion,
                     RegistroEmitido, Serie)
from .rules import ErrorRegla, validar_alta, validar_anulacion

_VERSION_BD = 7
_TABLA_CLAVES = """
CREATE TABLE claves (
    id        INTEGER PRIMARY KEY,
    emisor_id INTEGER NOT NULL REFERENCES emisores (id),
    resumen   TEXT NOT NULL UNIQUE,
    prefijo   TEXT NOT NULL,
    creada    TEXT NOT NULL,
    revocada  TEXT
)"""
_ESQUEMA = """
CREATE TABLE emisores (
    id                 INTEGER PRIMARY KEY,
    nif                TEXT NOT NULL UNIQUE,
    nombre_razon       TEXT NOT NULL,
    activo             INTEGER NOT NULL DEFAULT 1,
    cuenta             TEXT NOT NULL,
    numero_instalacion TEXT NOT NULL
);
CREATE TABLE series (
    emisor_id     INTEGER NOT NULL REFERENCES emisores (id),
    codigo        TEXT NOT NULL,
    ejercicio     INTEGER NOT NULL,
    ultimo_numero INTEGER NOT NULL,
    PRIMARY KEY (emisor_id, codigo, ejercicio)
);
CREATE TABLE registros (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    emisor_id             INTEGER NOT NULL REFERENCES emisores (id),
    instalacion           TEXT NOT NULL,
    tipo                  TEXT NOT NULL,
    subsanacion           INTEGER NOT NULL,
    num_serie             TEXT NOT NULL,
    fecha_expedicion      TEXT NOT NULL,
    tipo_factura          TEXT,
    ref_externa           TEXT,
    cuota_total           TEXT,
    importe_total         TEXT,
    fecha_hora_generacion TEXT NOT NULL,
    huella                TEXT NOT NULL,
    huella_anterior       TEXT,
    fichero               TEXT NOT NULL
);
CREATE INDEX ix_factura ON registros (emisor_id, num_serie, fecha_expedicion);
CREATE INDEX ix_cadena ON registros (emisor_id, instalacion, id);
CREATE UNIQUE INDEX ux_ref_externa ON registros (emisor_id, ref_externa)
    WHERE tipo = 'alta' AND subsanacion = 0 AND ref_externa IS NOT NULL;
"""
# Applied after _ESQUEMA and _TABLA_CLAVES, both to new databases and to v3 ones
_AMPLIACION_V4 = """
CREATE TABLE envios (
    id              INTEGER PRIMARY KEY,
    emisor_id       INTEGER NOT NULL REFERENCES emisores (id),
    destino         TEXT NOT NULL,
    inicio          TEXT NOT NULL,
    fin             TEXT,
    estado          TEXT NOT NULL,
    num_registros   INTEGER NOT NULL,
    csv             TEXT,
    error           TEXT,
    respuesta       BLOB
);
CREATE INDEX ix_envios ON envios (emisor_id, id);
CREATE TABLE colas (
    emisor_id    INTEGER PRIMARY KEY REFERENCES emisores (id),
    espera       INTEGER NOT NULL DEFAULT 60,
    ultimo_envio REAL NOT NULL DEFAULT 0,
    reintentar   REAL NOT NULL DEFAULT 0,
    fallos       INTEGER NOT NULL DEFAULT 0,
    bloqueo      TEXT
);
ALTER TABLE registros ADD COLUMN entorno TEXT NOT NULL DEFAULT 'pruebas';
ALTER TABLE registros ADD COLUMN xml TEXT NOT NULL DEFAULT '';
ALTER TABLE registros ADD COLUMN estado_envio TEXT NOT NULL DEFAULT 'pendiente';
ALTER TABLE registros ADD COLUMN codigo_error TEXT;
ALTER TABLE registros ADD COLUMN descripcion_error TEXT;
ALTER TABLE registros ADD COLUMN envio_id INTEGER REFERENCES envios (id);
ALTER TABLE registros ADD COLUMN con_fallo INTEGER NOT NULL DEFAULT 0;
ALTER TABLE registros ADD COLUMN sin_respuesta INTEGER NOT NULL DEFAULT 0;
CREATE INDEX ix_pendientes ON registros (emisor_id, id) WHERE estado_envio = 'pendiente';
"""
_AMPLIACION_V5 = """
CREATE TABLE documentos (
    registro_id INTEGER PRIMARY KEY REFERENCES registros (id),
    datos       TEXT NOT NULL
);
CREATE TABLE borradores (
    id         INTEGER PRIMARY KEY,
    emisor_id  INTEGER NOT NULL REFERENCES emisores (id),
    creado     TEXT NOT NULL,
    modificado TEXT NOT NULL,
    eliminado  TEXT,
    datos      TEXT NOT NULL
);
CREATE INDEX ix_borradores ON borradores (emisor_id, id) WHERE eliminado IS NULL;
"""
_AMPLIACION_V6 = """
CREATE TABLE rectificaciones (
    registro_id      INTEGER NOT NULL REFERENCES registros (id),
    num_serie        TEXT NOT NULL,
    fecha_expedicion TEXT NOT NULL,
    PRIMARY KEY (registro_id, num_serie, fecha_expedicion)
);
CREATE INDEX ix_rectificadas ON rectificaciones (num_serie, fecha_expedicion);
"""
_AMPLIACION_V7 = "ALTER TABLE emisores ADD COLUMN domicilio TEXT"
_HOST_QR = {
    "pruebas": "https://prewww2.aeat.es",
    "produccion": "https://www2.agenciatributaria.gob.es",
}
_SELECT = ("SELECT r.*, e.nif AS nif_emisor,"
           " CASE WHEN r.estado_envio <> 'rechazado' THEN v.csv END AS csv,"
           " EXISTS (SELECT 1 FROM documentos d WHERE d.registro_id = r.id) AS tiene_documento,"
           " (SELECT json_group_array(json_object('num_serie', x.num_serie,"
           " 'fecha_expedicion', x.fecha_expedicion))"
           " FROM rectificaciones x WHERE x.registro_id = r.id) AS rectifica"
           " FROM registros r"
           " JOIN emisores e ON e.id = r.emisor_id LEFT JOIN envios v ON v.id = r.envio_id ")


class ErrorValidacion(Exception):
    def __init__(self, errores: list[ErrorRegla]):
        self.errores = errores


class Conflicto(Exception):
    """The request is valid but incompatible with the stored records."""


class NoEncontrado(Exception):
    pass


class Ocupado(Exception):
    """The write lock was not free in time. Nothing was read or stored."""


class Servicio:
    def __init__(self, settings: Settings):
        self.s = settings
        settings.output_dir.mkdir(parents=True, exist_ok=True)
        settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaccion() as con:
            self._preparar_bd(con)
            self._comprobar_entorno(con)
            if settings.obligado_nif and not con.execute(
                    "SELECT 1 FROM emisores WHERE nif = ?", (settings.obligado_nif,)).fetchone():
                self._insertar_emisor(con, settings.obligado_nif, settings.obligado_nombre_razon)

    # --- Database ----------------------------------------------------------------------

    def conectar(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.s.database_path, timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    @contextmanager
    def transaccion(self):
        """Takes the write lock: concurrent requests cannot fork a chain or reuse a number."""
        with closing(self.conectar()) as con:
            try:
                con.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as e:
                if e.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:
                    raise Ocupado("Hay demasiadas peticiones en espera: no se ha emitido nada, "
                                  "vuelva a intentarlo") from e
                raise
            try:
                yield con
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise

    def _preparar_bd(self, con: sqlite3.Connection) -> None:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version == _VERSION_BD:
            return
        if version in (1, 2, 3, 4, 5, 6):
            if version == 1:
                self._migrar_v1(con)
            if version < 3:
                con.execute(_TABLA_CLAVES)
            if version < 4:
                self._ejecutar(con, _AMPLIACION_V4)
                self._recuperar_xml(con)
            if version < 5:
                self._ejecutar(con, _AMPLIACION_V5)
            if version < 6:
                self._ejecutar(con, _AMPLIACION_V6)
                for id_, xml in con.execute(
                        "SELECT id, xml FROM registros WHERE tipo_factura LIKE 'R%'").fetchall():
                    self._anotar_rectificadas(con, id_, xb.facturas_rectificadas(xml))
            self._ejecutar(con, _AMPLIACION_V7)
            con.execute(f"PRAGMA user_version = {_VERSION_BD}")
            return
        if version:
            raise RuntimeError(f"Versión de base de datos no soportada: {version}")
        if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'registros'").fetchone():
            # Single-issuer layout. Only discarded when it holds nothing
            if con.execute("SELECT 1 FROM registros LIMIT 1").fetchone():
                raise RuntimeError("La base de datos tiene registros del formato antiguo de un "
                                   "solo emisor: use otro DATABASE_PATH o migre los datos")
            con.execute("DROP TABLE registros")
        self._ejecutar(con, _ESQUEMA + _TABLA_CLAVES + ";" + _AMPLIACION_V4 + _AMPLIACION_V5
                       + _AMPLIACION_V6 + _AMPLIACION_V7)
        con.execute(f"PRAGMA user_version = {_VERSION_BD}")

    @staticmethod
    def _ejecutar(con: sqlite3.Connection, sql: str) -> None:
        # Not executescript(): it would commit the open transaction
        for sentencia in filter(str.strip, sql.split(";")):
            con.execute(sentencia)

    @staticmethod
    def _anotar_rectificadas(con: sqlite3.Connection, id_: int, facturas) -> None:
        con.executemany("INSERT OR IGNORE INTO rectificaciones VALUES (?, ?, ?)",
                        [(id_, *f) for f in facturas])

    def _comprobar_entorno(self, con: sqlite3.Connection) -> None:
        """One database per destination: test records must never reach production, and what the
        simulator accepted does not exist in AEAT."""
        otro = con.execute("SELECT entorno FROM registros WHERE entorno <> ? LIMIT 1",
                           (self.s.aeat_entorno,)).fetchone()
        if otro is None and self.s.aeat_envio != "no":
            otro = con.execute("SELECT destino FROM envios WHERE destino <> ? LIMIT 1",
                               (self.destino,)).fetchone()
        if otro:
            raise RuntimeError(f"La base de datos tiene registros de otro destino ({otro[0]}): "
                               "use otro DATABASE_PATH")

    @property
    def destino(self) -> str:
        return "simulado" if self.s.aeat_envio == "simulado" else self.s.aeat_entorno

    def _recuperar_xml(self, con: sqlite3.Connection) -> None:
        """Before v4 the XML of each record was only in the output folder."""
        for (fichero,) in con.execute("SELECT DISTINCT fichero FROM registros").fetchall():
            try:
                elementos = xb.extraer_registros((self.s.output_dir / fichero).read_bytes())
            except FileNotFoundError:
                raise RuntimeError(f"Falta {fichero} en la carpeta de salida: es necesario para "
                                   "actualizar la base de datos") from None
            ids = con.execute("SELECT id FROM registros WHERE fichero = ? ORDER BY id",
                              (fichero,)).fetchall()
            for (id_,), xml in zip(ids, elementos, strict=True):
                con.execute("UPDATE registros SET xml = ? WHERE id = ?", (xml, id_))

    def _migrar_v1(self, con: sqlite3.Connection) -> None:
        """v1 shared one installation number. Issuers with records keep it, and their chain."""
        con.execute("ALTER TABLE emisores ADD COLUMN cuenta TEXT NOT NULL DEFAULT ''")
        con.execute("ALTER TABLE emisores ADD COLUMN numero_instalacion TEXT NOT NULL DEFAULT ''")
        for id_, nif in con.execute("SELECT id, nif FROM emisores").fetchall():
            ultimo = con.execute("SELECT instalacion FROM registros WHERE emisor_id = ?"
                                 " ORDER BY id DESC LIMIT 1", (id_,)).fetchone()
            numero = ultimo[0].split("|", 2)[2] if ultimo else self._nueva_instalacion(nif)
            con.execute("UPDATE emisores SET cuenta = nif, numero_instalacion = ? WHERE id = ?",
                        (numero, id_))

    def _nueva_instalacion(self, nif: str) -> str:
        """AEAT treats each issuer's invoicing as a separate SIF, whose number is never reused.

        It recommends a timestamp, which also holds if the database is ever recreated.
        """
        ahora = datetime.now(timezone.utc)
        return f"{self.s.sif_prefijo_instalacion}-{nif}-{ahora:%Y%m%dT%H%M%S%f}Z"

    def _insertar_emisor(self, con: sqlite3.Connection, nif: str, nombre: str,
                         cuenta: str | None = None) -> None:
        con.execute("INSERT INTO emisores (nif, nombre_razon, cuenta, numero_instalacion)"
                    " VALUES (?, ?, ?, ?)",
                    (nif, nombre, cuenta or nif, self._nueva_instalacion(nif)))

    def ahora(self) -> datetime:
        return datetime.now(ZoneInfo(self.s.zona_horaria)).replace(microsecond=0)

    # --- Issuers -----------------------------------------------------------------------

    @staticmethod
    def emisor(con: sqlite3.Connection, nif: str) -> Emisor:
        fila = con.execute("SELECT * FROM emisores WHERE nif = ?", (nif.upper(),)).fetchone()
        if fila is None:
            raise NoEncontrado(f"No existe el emisor {nif}")
        return Servicio._ficha(fila)

    @staticmethod
    def _ficha(fila: sqlite3.Row) -> Emisor:
        return Emisor(**{**fila, "domicilio": json.loads(fila["domicilio"] or "null")})

    def crear_emisor(self, datos: EmisorAlta) -> Emisor:
        with self.transaccion() as con:
            if con.execute("SELECT 1 FROM emisores WHERE nif = ?", (datos.nif,)).fetchone():
                raise Conflicto(f"El emisor {datos.nif} ya existe")
            self._insertar_emisor(con, datos.nif, datos.nombre_razon, datos.cuenta)
            if datos.domicilio:
                self._guardar_domicilio(con, datos.nif, datos.domicilio)
            return self.emisor(con, datos.nif)

    @staticmethod
    def _guardar_domicilio(con: sqlite3.Connection, nif: str, domicilio: Domicilio) -> None:
        con.execute("UPDATE emisores SET domicilio = ? WHERE nif = ?",
                    (domicilio.model_dump_json(), nif))

    def cambiar_domicilio(self, nif: str, domicilio: Domicilio) -> Emisor:
        with self.transaccion() as con:
            self._guardar_domicilio(con, self.emisor(con, nif).nif, domicilio)
            return self.emisor(con, nif)

    def cambiar_emisor(self, nif: str, cambio: EmisorCambio) -> Emisor:
        with self.transaccion() as con:
            emisor = self.emisor(con, nif)
            nuevo = emisor.model_copy(update=cambio.model_dump(exclude_none=True))
            con.execute("UPDATE emisores SET nombre_razon = ?, activo = ? WHERE id = ?",
                        (nuevo.nombre_razon, nuevo.activo, emisor.id))
            return nuevo

    def obtener_emisor(self, nif: str) -> Emisor:
        with closing(self.conectar()) as con:
            return self.emisor(con, nif)

    def listar_emisores(self) -> list[Emisor]:
        with closing(self.conectar()) as con:
            return [self._ficha(f) for f in con.execute("SELECT * FROM emisores ORDER BY id")]

    def listar_series(self, nif: str) -> list[Serie]:
        with closing(self.conectar()) as con:
            filas = con.execute(
                "SELECT codigo, ejercicio, ultimo_numero FROM series WHERE emisor_id = ?"
                " ORDER BY ejercicio, codigo", (self.emisor(con, nif).id,))
            return [Serie(**f, ultima_factura=series.formatear(*f)) for f in filas]

    # --- API keys (only their hash is stored) ----------------------------------------

    def guardar_clave(self, nif: str, resumen: str, prefijo: str) -> Clave:
        with self.transaccion() as con:
            creada = datetime.now(timezone.utc).isoformat(timespec="seconds")
            id_ = con.execute("INSERT INTO claves (emisor_id, resumen, prefijo, creada)"
                              " VALUES (?, ?, ?, ?)",
                              (self.emisor(con, nif).id, resumen, prefijo, creada)).lastrowid
            return Clave(id=id_, prefijo=prefijo, creada=creada, revocada=None)

    def listar_claves(self, nif: str) -> list[Clave]:
        with closing(self.conectar()) as con:
            return [Clave(**f) for f in con.execute(
                "SELECT id, prefijo, creada, revocada FROM claves WHERE emisor_id = ? ORDER BY id",
                (self.emisor(con, nif).id,))]

    def revocar_clave(self, nif: str, id_: int) -> None:
        with self.transaccion() as con:
            ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if not con.execute(
                    "UPDATE claves SET revocada = COALESCE(revocada, ?)"
                    " WHERE id = ? AND emisor_id = ?",
                    (ahora, id_, self.emisor(con, nif).id)).rowcount:
                raise NoEncontrado("Clave no encontrada")

    def nif_de_clave(self, resumen: str) -> str | None:
        with closing(self.conectar()) as con:
            fila = con.execute(
                "SELECT e.nif FROM claves c JOIN emisores e ON e.id = c.emisor_id"
                " WHERE c.resumen = ? AND c.revocada IS NULL", (resumen,)).fetchone()
        return fila and fila["nif"]

    # --- Issuing -----------------------------------------------------------------------

    def emitir(self, nif: str, registros: list[RegistroAlta | RegistroAnulacion],
               es_lote: bool = False) -> list[RegistroEmitido]:
        destino = None
        try:
            with self.transaccion() as con:
                emisor = self.emisor(con, nif)
                if not emisor.activo:
                    raise Conflicto(f"El emisor {emisor.nif} está inactivo")
                self._validar(emisor, registros, es_lote)
                antes = self._antes_de_rectificar(con, emisor, registros)
                ids, destino = self._emitir(con, emisor, registros, es_lote)
                self._comprobar_exceso(con, emisor, antes)
                filas = con.execute(_SELECT + "WHERE r.id BETWEEN ? AND ? ORDER BY r.id",
                                    (ids[0], ids[-1])).fetchall()
        except BaseException:
            if destino:
                destino.unlink(missing_ok=True)
            raise
        return [self._salida(f) for f in filas]

    @staticmethod
    def _antes_de_rectificar(con: sqlite3.Connection, emisor: Emisor, registros) -> dict:
        """What is left now of the invoices about to be corrected by differences."""
        ids = [(f.num_serie, xb.fmt_fecha(f.fecha_expedicion)) for r in registros
               if isinstance(r, RegistroAlta) and r.tipo_rectificativa == "I"
               for f in r.facturas_rectificadas]
        return {id_: rect.valor(con, emisor.id, id_)
                for id_ in rect.ascendientes(con, emisor.id, ids)}

    @staticmethod
    def _comprobar_exceso(con: sqlite3.Connection, emisor: Emisor, antes: dict) -> None:
        """Runs after storing, in the same transaction: it also sees the rest of the batch."""
        for id_, previo in antes.items():
            fila = rect.vigente(con, emisor.id, id_)
            if fila is None:
                continue
            total = Decimal(fila["importe_total"])
            if rect.exceso(previo, rect.valor(con, emisor.id, id_), (total > 0) - (total < 0)):
                raise Conflicto(f"Supera lo pendiente de rectificar de {id_[0]}: quedan "
                                f"{xb.fmt_importe(previo.total)} € en total. Revise también cada "
                                "tipo de IVA")

    def _validar(self, emisor: Emisor, registros, es_lote: bool) -> None:
        hoy = self.ahora().date()
        errores = []
        for i, r in enumerate(registros):
            validar = validar_alta if isinstance(r, RegistroAlta) else validar_anulacion
            for e in validar(r, emisor.nif, hoy):
                campo = f"registros[{i}].{e.campo}" if es_lote else e.campo
                errores.append(ErrorRegla(e.codigo, campo, e.mensaje))
        if errores:
            raise ErrorValidacion(errores)

    def _emitir(self, con: sqlite3.Connection, emisor: Emisor, registros,
                es_lote: bool) -> tuple[list[int], Path]:
        # The chain depends only on issuer and SIF identity: it runs across series and years
        instalacion = "|".join((self.s.sif_nif, self.s.sif_id_sistema, emisor.numero_instalacion))
        ultimo = con.execute(
            "SELECT * FROM registros WHERE emisor_id = ? AND instalacion = ?"
            " ORDER BY id DESC LIMIT 1", (emisor.id, instalacion)).fetchone()
        ahora = self.ahora()
        if ultimo and ahora < datetime.fromisoformat(ultimo["fecha_hora_generacion"]):
            raise Conflicto("El reloj del sistema es anterior al último registro de la cadena")
        generado = ahora.isoformat()
        anterior = ultimo and xb.Anterior(
            emisor.nif, ultimo["num_serie"], ultimo["fecha_expedicion"], ultimo["huella"])
        # AEAT FAQ, SaaS: counted per platform user, not globally, whatever the issuers' status
        total = con.execute("SELECT COUNT(*) FROM emisores WHERE cuenta = ?",
                            (emisor.cuenta,)).fetchone()[0]
        ctx = xb.Contexto(self.s, emisor.nif, emisor.nombre_razon, emisor.numero_instalacion,
                          multiples_ot=total > 1)

        registros = [self._preparar(con, emisor, r) for r in registros]
        siguiente = con.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM registros").fetchone()[0]
        tipo = "lote" if es_lote else registros[0].tipo
        nombre = re.sub(r"[^A-Za-z0-9]+", "-", registros[0].num_serie).strip("-") or "factura"
        fichero = f"{emisor.nif}/{ahora:%Y%m%dT%H%M%S}_{siguiente:06}_{tipo}_{nombre}.xml"

        elementos, ids = [], []
        for r in registros:
            es_alta = isinstance(r, RegistroAlta)
            construir = xb.construir_alta if es_alta else xb.construir_anulacion
            elemento, huella = construir(r, ctx, anterior, generado)
            elementos.append(elemento)
            cuota, importe = map(xb.fmt_importe, xb.totales(r)) if es_alta else (None, None)
            fecha = xb.fmt_fecha(r.fecha_expedicion)
            ids.append(con.execute(
                "INSERT INTO registros (emisor_id, instalacion, tipo, subsanacion, num_serie,"
                " fecha_expedicion, tipo_factura, ref_externa, cuota_total, importe_total,"
                " fecha_hora_generacion, huella, huella_anterior, fichero, entorno, xml)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (emisor.id, instalacion, r.tipo, es_alta and r.subsanacion, r.num_serie,
                 fecha, r.tipo_factura if es_alta else None, r.ref_externa, cuota, importe,
                 generado, huella, anterior and anterior.huella, fichero,
                 self.s.aeat_entorno, xb.a_texto(elemento))).lastrowid)
            if es_alta:
                self._anotar_rectificadas(con, ids[-1], [
                    (f.num_serie, xb.fmt_fecha(f.fecha_expedicion))
                    for f in r.facturas_rectificadas])
            if es_alta and r.documento is not None:
                con.execute("INSERT INTO documentos (registro_id, datos) VALUES (?, ?)",
                            (ids[-1], json.dumps(r.documento)))
            anterior = xb.Anterior(emisor.nif, r.num_serie, fecha, huella)

        mensaje = xb.construir_mensaje(elementos, emisor.nif, emisor.nombre_razon)
        if fallos := xb.errores_xsd(mensaje):
            raise ErrorValidacion([ErrorRegla("4102", "xml", m) for m in fallos])
        destino = self.s.output_dir / fichero
        self._escribir(destino, xb.serializar(mensaje))
        return ids, destino

    @staticmethod
    def _escribir(destino: Path, contenido: bytes) -> None:
        destino.parent.mkdir(exist_ok=True)
        with open(destino, "xb") as f:  # "x": never overwrite an issued file
            try:
                f.write(contenido)
                f.flush()
            except BaseException:
                f.close()
                destino.unlink(missing_ok=True)
                raise

    def _preparar(self, con: sqlite3.Connection, emisor: Emisor, r):
        """Check the record against the stored ones and assign its number if it is new.

        Admissible operations follow the annex of the AEAT validations document. References are
        to invoices issued by earlier requests, as callers cannot know numbers in advance.
        """
        es_alta = isinstance(r, RegistroAlta)
        if es_alta:
            self._comprobar_originales(con, emisor, r)
            if not r.subsanacion:
                self._comprobar_ref_externa(con, emisor, r)
                return r.model_copy(update={"num_serie": self._numerar(con, emisor, r)})
        if self._ultimo_tipo(con, emisor, r.num_serie, xb.fmt_fecha(r.fecha_expedicion)):
            return self._marcar_rechazo(con, emisor, r)
        if self._es_serie_propia(con, emisor, r.num_serie):
            raise Conflicto(f"[3002] {r.num_serie} pertenece a una serie de este servicio y no "
                            "se ha emitido con esa fecha")
        if es_alta and r.rechazo_previo != "X":
            raise Conflicto(f"[3002] No existe registro previo de {r.num_serie}; para subsanar "
                            "sin registro previo use rechazo_previo=X")
        if not es_alta and not r.sin_registro_previo:
            raise Conflicto(f"[3002] No existe registro previo de {r.num_serie}; para anular "
                            "sin registro previo use sin_registro_previo=true")
        return r

    @staticmethod
    def _marcar_rechazo(con: sqlite3.Connection, emisor: Emisor, r):
        """AEAT needs to be told when the previous attempt was rejected, and we know it was."""
        filas = con.execute(
            "SELECT tipo, estado_envio FROM registros WHERE emisor_id = ? AND num_serie = ?"
            " AND fecha_expedicion = ? ORDER BY id",
            (emisor.id, r.num_serie, xb.fmt_fecha(r.fecha_expedicion))).fetchall()
        ultimo = next((f["estado_envio"] for f in reversed(filas) if f["tipo"] == r.tipo), None)
        ninguno = all(f["estado_envio"] == "rechazado" for f in filas)  # AEAT holds nothing
        if isinstance(r, RegistroAnulacion):
            return r.model_copy(update={
                "rechazo_previo": r.rechazo_previo or ultimo == "rechazado",
                "sin_registro_previo": r.sin_registro_previo or ninguno})
        if r.rechazo_previo is None and ultimo == "rechazado":
            return r.model_copy(update={"rechazo_previo": "X" if ninguno else "S"})
        return r

    def _es_serie_propia(self, con: sqlite3.Connection, emisor: Emisor, num_serie: str) -> bool:
        """Also with prefixes used before a change in the settings."""
        prefijo = series.prefijo_de(num_serie)
        return prefijo in series.prefijos(self.s) or con.execute(
            "SELECT 1 FROM series WHERE emisor_id = ? AND codigo = ?",
            (emisor.id, prefijo)).fetchone() is not None

    def _numerar(self, con: sqlite3.Connection, emisor: Emisor, f: RegistroAlta) -> str:
        codigo, ejercicio = series.prefijo(self.s, f.tipo_factura), f.fecha_expedicion.year
        numero = con.execute(
            "INSERT INTO series (emisor_id, codigo, ejercicio, ultimo_numero) VALUES (?, ?, ?, 1)"
            " ON CONFLICT DO UPDATE SET ultimo_numero = ultimo_numero + 1"
            " RETURNING ultimo_numero", (emisor.id, codigo, ejercicio)).fetchone()[0]
        if numero >= 10 ** series.DIGITOS:
            raise Conflicto(f"La serie {codigo}-{ejercicio} está agotada")
        return series.formatear(codigo, ejercicio, numero)

    @staticmethod
    def _comprobar_ref_externa(con: sqlite3.Connection, emisor: Emisor, f: RegistroAlta) -> None:
        previa = f.ref_externa and con.execute(
            "SELECT num_serie FROM registros WHERE emisor_id = ? AND ref_externa = ?"
            " AND tipo = 'alta' AND subsanacion = 0", (emisor.id, f.ref_externa)).fetchone()
        if previa:
            raise Conflicto(f"ref_externa {f.ref_externa} ya se usó en la factura "
                            f"{previa['num_serie']}")

    @staticmethod
    def _ultimo_tipo(con: sqlite3.Connection, emisor: Emisor, num_serie: str,
                     fecha: str) -> str | None:
        fila = con.execute(
            "SELECT tipo FROM registros WHERE emisor_id = ? AND num_serie = ?"
            " AND fecha_expedicion = ? AND NOT (tipo = 'anulacion' AND estado_envio = 'rechazado')"
            " ORDER BY id DESC LIMIT 1",
            (emisor.id, num_serie, fecha)).fetchone()
        return fila and fila["tipo"]

    def _comprobar_originales(self, con: sqlite3.Connection, emisor: Emisor,
                              f: RegistroAlta) -> None:
        """Every rectified invoice must have been issued by this issuer and not be cancelled."""
        for ref in f.facturas_rectificadas:
            fecha = xb.fmt_fecha(ref.fecha_expedicion)
            ultimo = None
            if ref.nif_emisor in (None, emisor.nif):
                ultimo = self._ultimo_tipo(con, emisor, ref.num_serie, fecha)
            if ultimo is None:
                raise Conflicto(f"No existe la factura original {ref.num_serie} de fecha {fecha}")
            if ultimo == "anulacion":
                raise Conflicto(f"La factura original {ref.num_serie} de fecha {fecha} "
                                "está anulada")

    # --- Queries -----------------------------------------------------------------------

    def listar(self, nif: str, limite: int, desde_id: int,
               estado: str | None = None) -> list[RegistroEmitido]:
        with closing(self.conectar()) as con:
            return [self._salida(f) for f in con.execute(
                _SELECT + "WHERE r.emisor_id = ? AND r.id > ? AND r.estado_envio = COALESCE(?, r.estado_envio)"
                          " ORDER BY r.id LIMIT ?",
                (self.emisor(con, nif).id, desde_id, estado, limite))]

    def obtener(self, nif: str, id_: int) -> RegistroEmitido:
        with closing(self.conectar()) as con:
            fila = con.execute(_SELECT + "WHERE r.emisor_id = ? AND r.id = ?",
                               (self.emisor(con, nif).id, id_)).fetchone()
        if fila is None:
            raise NoEncontrado("Registro no encontrado")
        return self._salida(fila)

    def rectificaciones(self, nif: str, id_: int, excluir: str | None) -> Rectificaciones:
        r = self.obtener(nif, id_)
        with closing(self.conectar()) as con:
            con.execute("BEGIN")  # one consistent picture
            emisor, factura = self.emisor(con, nif), (r.num_serie, r.fecha_expedicion)
            lista = [f for f in rect.rectificativas(con, emisor.id, factura)
                     if f["num_serie"] != excluir]
            v = rect.valor(con, emisor.id, factura, excluir)
            salida = [Rectificativa(
                registro=self._salida(con.execute(_SELECT + "WHERE r.id = ?",
                                                  (f["id"],)).fetchone()),
                metodo=rect.metodo(f), compartida=len(rect.originales(con, f["id"])) > 1)
                for f in lista]
            con.execute("COMMIT")
        nada = max((abs(x) for x in (v.total, *(i for g in v.grupos.values() for i in g))),
                   default=Decimal(0))
        return Rectificaciones(
            rectificativas=salida, total_pendiente=xb.fmt_importe(v.total),
            agotada=not v.compartida and nada <= (rect.TOLERANCIA if lista else 0),
            compartida=v.compartida,
            desglose=[GrupoPendiente(**dict(zip(GrupoPendiente.model_fields,
                                                (*clave, *map(xb.fmt_importe, importes)))))
                      for clave, importes in v.grupos.items()])

    def documento(self, nif: str, id_: int) -> dict:
        with closing(self.conectar()) as con:
            fila = con.execute(
                "SELECT d.datos FROM documentos d JOIN registros r ON r.id = d.registro_id"
                " WHERE r.emisor_id = ? AND r.id = ?", (self.emisor(con, nif).id, id_)).fetchone()
        if fila is None:
            raise NoEncontrado("El registro no existe o se emitió sin documento")
        return json.loads(fila["datos"])

    # --- Drafts: no number, no hash, no validation -------------------------------------

    def listar_borradores(self, nif: str) -> list[Borrador]:
        with closing(self.conectar()) as con:
            return [Borrador(**{**f, "datos": json.loads(f["datos"])}) for f in con.execute(
                "SELECT * FROM borradores WHERE emisor_id = ? AND eliminado IS NULL"
                " ORDER BY modificado DESC, id DESC", (self.emisor(con, nif).id,))]

    def guardar_borrador(self, nif: str, datos: dict, id_: int | None = None) -> Borrador:
        ahora, texto = self.ahora().isoformat(), json.dumps(datos)
        with self.transaccion() as con:
            emisor = self.emisor(con, nif)
            if id_ is None:
                id_ = con.execute("INSERT INTO borradores (emisor_id, creado, modificado, datos)"
                                  " VALUES (?, ?, ?, ?)", (emisor.id, ahora, ahora, texto)).lastrowid
            elif not con.execute(
                    "UPDATE borradores SET modificado = ?, datos = ?"
                    " WHERE id = ? AND emisor_id = ? AND eliminado IS NULL",
                    (ahora, texto, id_, emisor.id)).rowcount:
                raise NoEncontrado("Borrador no encontrado")
            creado = con.execute("SELECT creado FROM borradores WHERE id = ?", (id_,)).fetchone()[0]
        return Borrador(id=id_, creado=creado, modificado=ahora, datos=datos)

    def eliminar_borrador(self, nif: str, id_: int) -> None:
        """Hidden, not erased: AEAT's FAQ asks to keep preparatory records such as proformas."""
        with self.transaccion() as con:
            if not con.execute("UPDATE borradores SET eliminado = ? WHERE id = ? AND emisor_id = ?"
                               " AND eliminado IS NULL",
                               (self.ahora().isoformat(), id_, self.emisor(con, nif).id)).rowcount:
                raise NoEncontrado("Borrador no encontrado")

    def _salida(self, fila: sqlite3.Row) -> RegistroEmitido:
        return RegistroEmitido(**{**fila, "rectifica": json.loads(fila["rectifica"])},
                               qr_url=self._qr_url(fila))

    def _qr_url(self, fila: sqlite3.Row) -> str | None:
        if fila["tipo"] != "alta":
            return None
        return (f"{_HOST_QR[self.s.aeat_entorno]}/wlpl/TIKE-CONT/ValidarQR"
                f"?nif={fila['nif_emisor']}&numserie={quote(fila['num_serie'], safe='')}"
                f"&fecha={fila['fecha_expedicion']}&importe={fila['importe_total']}")
