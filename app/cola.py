"""Sending queue. Each issuer has its own, sent in chain order and one message at a time.

Flow control (art. 16.2 Orden HAC/1177/2024): the next message waits the seconds AEAT asked for in
its last response, unless a full message (1000 records) is ready before.
"""

import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from threading import Event, Thread

from lxml import etree

from . import xml_builder as xb
from .aeat import (EnvioRechazado, ErrorTemporal, Linea, Respuesta, Transporte, crear_transporte,
                   interpretar)
from .models import Cola, Envio
from .service import Servicio

log = logging.getLogger("uvicorn.error")

MAX_REGISTROS = 1000
REINTENTO_MIN, REINTENTO_MAX = 60, 3600
# A send without result after this long was cut short, by a crash or a restart
CADUCIDAD = 600
# AEAT accepts older records with error 2004 (seen in preproduction). They go with Incidencia=S
DEMORA = 240
_ESTADOS = {"Correcto": "correcto", "AceptadoConErrores": "aceptado_con_errores",
            "Incorrecto": "rechazado"}


class Remitente:
    def __init__(self, servicio: Servicio, transporte: Transporte | None = None):
        self._srv = servicio
        self._transporte = transporte or crear_transporte(servicio.s)
        self._fin = Event()
        self._hilo: Thread | None = None

    # --- Background thread ---------------------------------------------------------------

    def arrancar(self) -> None:
        if self._transporte is None:
            return
        self._fin.clear()
        self._hilo = Thread(target=self._bucle, name="envios-aeat", daemon=True)
        self._hilo.start()

    def parar(self) -> None:
        """Waits for the message in progress, so that its response is not lost."""
        self._fin.set()
        if self._hilo:
            self._hilo.join()

    def _bucle(self) -> None:
        while not self._fin.wait(1):
            try:
                self.procesar()
            except Exception:
                log.exception("Error en la cola de envíos")

    def procesar(self) -> None:
        """Sends one message for every issuer whose turn has come."""
        if self._transporte is None:
            return
        with closing(self._srv.conectar()) as con:
            emisores = [f[0] for f in con.execute(
                "SELECT DISTINCT emisor_id FROM registros WHERE estado_envio = 'pendiente'"
                " UNION SELECT emisor_id FROM envios WHERE estado = 'en_curso'")
                if self._le_toca(con, f[0])]
        if emisores:
            with ThreadPoolExecutor(min(8, len(emisores))) as ex:
                list(ex.map(self._enviar_seguro, emisores))

    def _enviar_seguro(self, emisor_id: int) -> None:
        try:
            self._enviar(emisor_id)
        except Exception:
            log.exception("Error al enviar los registros del emisor %s", emisor_id)

    # --- Turn ----------------------------------------------------------------------------

    def _ahora(self) -> float:
        return self._srv.ahora().timestamp()

    @staticmethod
    def _cola(con: sqlite3.Connection, emisor_id: int) -> dict:
        fila = con.execute("SELECT * FROM colas WHERE emisor_id = ?", (emisor_id,)).fetchone()
        return dict(fila) if fila else {"espera": 60, "ultimo_envio": 0, "reintentar": 0,
                                        "fallos": 0, "bloqueo": None}

    @staticmethod
    def _pendientes(con: sqlite3.Connection, emisor_id: int) -> int:
        return con.execute("SELECT COUNT(*) FROM registros WHERE emisor_id = ?"
                           " AND estado_envio = 'pendiente'", (emisor_id,)).fetchone()[0]

    def _turno(self, con: sqlite3.Connection, emisor_id: int) -> float:
        cola = self._cola(con, emisor_id)
        lleno = self._pendientes(con, emisor_id) >= MAX_REGISTROS
        return max(cola["reintentar"], 0 if lleno else cola["ultimo_envio"] + cola["espera"])

    def _le_toca(self, con: sqlite3.Connection, emisor_id: int) -> bool:
        en_curso = con.execute("SELECT inicio FROM envios WHERE emisor_id = ?"
                               " AND estado = 'en_curso'", (emisor_id,)).fetchone()
        if en_curso:
            inicio = datetime.fromisoformat(en_curso["inicio"]).timestamp()
            return self._ahora() - inicio > CADUCIDAD
        return (self._cola(con, emisor_id)["bloqueo"] is None
                and self._ahora() >= self._turno(con, emisor_id))

    # --- Sending -------------------------------------------------------------------------

    def _enviar(self, emisor_id: int) -> None:
        reservado = self._reservar(emisor_id)
        if reservado is None:
            return
        envio_id, mensaje = reservado
        contenido = None
        try:
            contenido = self._transporte(mensaje)
            respuesta = interpretar(contenido)
        except EnvioRechazado as e:
            self._fallo(emisor_id, envio_id, str(e), contenido, bloquear=True, entregado=False)
        except ErrorTemporal as e:
            self._fallo(emisor_id, envio_id, str(e), contenido, entregado=e.entregado)
        except Exception as e:
            log.exception("Error inesperado en el envío %s", envio_id)
            self._fallo(emisor_id, envio_id, f"Error inesperado: {e!r}", contenido)
        else:
            self._resultado(emisor_id, envio_id, respuesta, contenido)

    def _reservar(self, emisor_id: int) -> tuple[int, bytes] | None:
        """Claims the next records. Rechecks the turn: another process may have been faster."""
        with self._srv.transaccion() as con:
            if not self._le_toca(con, emisor_id):
                return None
            self._recuperar_cortado(con, emisor_id)
            filas = con.execute(
                "SELECT id, xml, con_fallo, fecha_hora_generacion FROM registros"
                " WHERE emisor_id = ? AND estado_envio = 'pendiente' ORDER BY id LIMIT ?",
                (emisor_id, MAX_REGISTROS)).fetchall()
            if not filas:
                return None
            ahora = self._srv.ahora()
            limite = ahora - timedelta(seconds=DEMORA)
            incidencia = any(f["con_fallo"] or datetime.fromisoformat(f["fecha_hora_generacion"])
                             < limite for f in filas)
            emisor = con.execute("SELECT nif, nombre_razon FROM emisores WHERE id = ?",
                                 (emisor_id,)).fetchone()
            mensaje = xb.construir_mensaje([etree.fromstring(f["xml"]) for f in filas],
                                           emisor["nif"], emisor["nombre_razon"], incidencia)
            envio_id = con.execute(
                "INSERT INTO envios (emisor_id, destino, inicio, estado, num_registros)"
                " VALUES (?, ?, ?, 'en_curso', ?)",
                (emisor_id, self._srv.destino, ahora.isoformat(), len(filas))).lastrowid
            con.executemany("UPDATE registros SET estado_envio = 'enviando', envio_id = ?"
                            " WHERE id = ?", [(envio_id, f["id"]) for f in filas])
            return envio_id, xb.serializar(mensaje)

    def _recuperar_cortado(self, con: sqlite3.Connection, emisor_id: int) -> None:
        for (id_,) in con.execute("SELECT id FROM envios WHERE emisor_id = ?"
                                  " AND estado = 'en_curso'", (emisor_id,)).fetchall():
            self._cerrar(con, id_, "sin_respuesta", error="Envío interrumpido")
            self._devolver(con, id_, entregado=True)

    def _cerrar(self, con: sqlite3.Connection, envio_id: int, estado: str, csv: str | None = None,
                error: str | None = None, contenido: bytes | None = None) -> bool:
        """False if the send was already given up as interrupted."""
        return bool(con.execute(
            "UPDATE envios SET fin = ?, estado = ?, csv = ?, error = ?, respuesta = ?"
            " WHERE id = ? AND estado = 'en_curso'",
            (self._srv.ahora().isoformat(), estado, csv, error, contenido, envio_id)).rowcount)

    @staticmethod
    def _devolver(con: sqlite3.Connection, envio_id: int, entregado: bool) -> None:
        """Puts the records without a result back in the queue."""
        con.execute("UPDATE registros SET estado_envio = 'pendiente', envio_id = NULL,"
                    " con_fallo = 1, sin_respuesta = MAX(sin_respuesta, ?)"
                    " WHERE envio_id = ? AND estado_envio = 'enviando'", (entregado, envio_id))

    def _guardar_cola(self, con: sqlite3.Connection, emisor_id: int, **cambios) -> None:
        cola = self._cola(con, emisor_id) | cambios
        con.execute("INSERT OR REPLACE INTO colas (emisor_id, espera, ultimo_envio, reintentar,"
                    " fallos, bloqueo) VALUES (?, ?, ?, ?, ?, ?)",
                    (emisor_id, *(cola[c] for c in ("espera", "ultimo_envio", "reintentar",
                                                    "fallos", "bloqueo"))))

    def _aplazar(self, con: sqlite3.Connection, emisor_id: int, bloqueo: str | None = None) -> None:
        ahora, fallos = self._ahora(), self._cola(con, emisor_id)["fallos"] + 1
        # The exponent is capped so that a long outage does not build a huge number
        demora = min(REINTENTO_MIN * 2 ** min(fallos - 1, 10), REINTENTO_MAX)
        self._guardar_cola(con, emisor_id, ultimo_envio=ahora, reintentar=ahora + demora,
                           fallos=fallos, bloqueo=bloqueo)

    def _fallo(self, emisor_id: int, envio_id: int, error: str, contenido: bytes | None,
               bloquear: bool = False, entregado: bool = True) -> None:
        log.warning("Envío %s fallido: %s", envio_id, error)
        with self._srv.transaccion() as con:
            if self._cerrar(con, envio_id, "rechazado" if bloquear else "sin_respuesta",
                            error=error, contenido=contenido):
                self._devolver(con, envio_id, entregado)
                self._aplazar(con, emisor_id, bloqueo=error if bloquear else None)

    # --- Result --------------------------------------------------------------------------

    def _resultado(self, emisor_id: int, envio_id: int, r: Respuesta, contenido: bytes) -> None:
        with self._srv.transaccion() as con:
            filas = con.execute(
                "SELECT id, tipo, num_serie, fecha_expedicion, sin_respuesta FROM registros"
                " WHERE envio_id = ? AND estado_envio = 'enviando' ORDER BY id",
                (envio_id,)).fetchall()
            # Lines come in the order sent, and an invoice may appear more than once
            lineas = list(r.lineas)
            faltan = 0
            for f in filas:
                clave = (f["num_serie"], f["fecha_expedicion"], f["tipo"])
                linea = next((x for x in lineas if (x.num_serie, x.fecha, x.tipo) == clave
                              and x.estado in _ESTADOS), None)
                if linea is None:
                    faltan += 1
                    continue
                lineas.remove(linea)
                estado, codigo, descripcion = self._estado(linea, f["sin_respuesta"])
                con.execute("UPDATE registros SET estado_envio = ?, codigo_error = ?,"
                            " descripcion_error = ? WHERE id = ?",
                            (estado, codigo, descripcion, f["id"]))
            error = f"La AEAT no informó del resultado de {faltan} registros" if faltan else None
            if not self._cerrar(con, envio_id, r.estado, r.csv, error, contenido):
                return
            espera = {} if r.espera is None else {"espera": r.espera}
            self._guardar_cola(con, emisor_id, ultimo_envio=self._ahora(), **espera)
            if faltan:
                self._devolver(con, envio_id, entregado=True)
                self._aplazar(con, emisor_id)
            else:
                self._guardar_cola(con, emisor_id, reintentar=0, fallos=0, bloqueo=None)

    @staticmethod
    def _estado(x: Linea, sin_respuesta: bool) -> tuple[str, str | None, str | None]:
        # "Already there" after an unanswered attempt means that attempt did arrive
        if x.estado == "Incorrecto" and sin_respuesta and x.codigo in ("3000", "3001"):
            aviso = "Registrado en un envío anterior cuya respuesta no llegó"
            if x.estado_duplicado == "AceptadaConErrores":
                return "aceptado_con_errores", x.codigo, aviso
            return "correcto", None, aviso
        return _ESTADOS[x.estado], x.codigo, x.descripcion

    # --- Queries -------------------------------------------------------------------------

    def estado(self, nif: str) -> Cola:
        with closing(self._srv.conectar()) as con:
            id_ = self._srv.emisor(con, nif).id
            cola, pendientes = self._cola(con, id_), self._pendientes(con, id_)
            proximo = None
            if pendientes and cola["bloqueo"] is None and self._transporte:
                turno = max(self._turno(con, id_), self._ahora())
                proximo = datetime.fromtimestamp(turno, self._srv.ahora().tzinfo).isoformat()
            error = cola["fallos"] and con.execute(
                "SELECT error FROM envios WHERE emisor_id = ? AND error IS NOT NULL"
                " ORDER BY id DESC LIMIT 1", (id_,)).fetchone()
            return Cola(modo=self._srv.s.aeat_envio, pendientes=pendientes,
                        bloqueo=cola["bloqueo"], fallos_seguidos=cola["fallos"],
                        ultimo_error=error["error"] if error else None,
                        proximo_envio=proximo)

    def reintentar(self, nif: str) -> Cola:
        """Does not skip the wait between messages that AEAT asks for."""
        with self._srv.transaccion() as con:
            self._guardar_cola(con, self._srv.emisor(con, nif).id, reintentar=0, fallos=0,
                               bloqueo=None)
        return self.estado(nif)

    def listar_envios(self, nif: str, limite: int) -> list[Envio]:
        with closing(self._srv.conectar()) as con:
            return [Envio(**f) for f in con.execute(
                "SELECT * FROM envios WHERE emisor_id = ? ORDER BY id DESC LIMIT ?",
                (self._srv.emisor(con, nif).id, limite))]
