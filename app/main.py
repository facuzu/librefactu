import io
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import segno
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .auth import Autenticacion, generar_clave, resumen
from .cola import Remitente
from .config import Settings
from .models import (Borrador, BorradorDatos, Clave, ClaveNueva, Cola, Domicilio, Emisor,
                     EmisorAlta, EmisorCambio, Envio, EstadoEnvio, Lote, Rectificaciones,
                     RegistroAlta, RegistroAnulacion, RegistroEmitido, Serie)
from .service import Conflicto, ErrorValidacion, NoEncontrado, Ocupado, Servicio


class Pagina(StaticFiles):
    """Browsers must ask before reusing a file, or they keep showing an old version of the page."""

    def file_response(self, *args, **kwargs) -> Response:
        r = super().file_response(*args, **kwargs)
        r.headers["Cache-Control"] = "no-cache"
        return r


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    servicio = Servicio(settings)
    autenticacion = Autenticacion(settings, servicio)
    solo_admin = [Depends(autenticacion.admin)]
    admin_o_emisor = [Depends(autenticacion.admin_o_emisor)]
    remitente = Remitente(servicio)

    @asynccontextmanager
    async def ciclo_de_vida(_: FastAPI):
        remitente.arrancar()
        yield
        await run_in_threadpool(remitente.parar)

    app = FastAPI(
        lifespan=ciclo_de_vida,
        title="VERI*FACTU API",
        version="0.6.0",
        description="Genera registros de facturación VERI*FACTU y gestiona su envío a la AEAT. "
                    f"Modo de envío actual: {settings.aeat_envio}.",
    )

    app.state.remitente = remitente

    @app.exception_handler(ErrorValidacion)
    def _validacion(_: Request, exc: ErrorValidacion):
        return JSONResponse(status_code=422, content={"errores": [asdict(e) for e in exc.errores]})

    @app.exception_handler(Conflicto)
    def _conflicto(_: Request, exc: Conflicto):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(NoEncontrado)
    def _no_encontrado(_: Request, exc: NoEncontrado):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(Ocupado)
    def _ocupado(_: Request, exc: Ocupado):
        return JSONResponse(status_code=503, content={"detail": str(exc)},
                            headers={"Retry-After": "5"})

    # Sync handlers on purpose: SQLite and file I/O run in the threadpool

    @app.get("/health", tags=["sistema"])
    def health():
        return {"status": "ok", "entorno": settings.aeat_entorno, "envio": settings.aeat_envio}

    emisores = APIRouter(prefix="/api/v1/emisores", tags=["emisores"])

    @emisores.post("", status_code=201, dependencies=solo_admin)
    def crear_emisor(emisor: EmisorAlta) -> Emisor:
        return servicio.crear_emisor(emisor)

    @emisores.get("", dependencies=solo_admin)
    def listar_emisores() -> list[Emisor]:
        return servicio.listar_emisores()

    @emisores.get("/{nif}", dependencies=admin_o_emisor)
    def obtener_emisor(nif: str) -> Emisor:
        return servicio.obtener_emisor(nif)

    @emisores.patch("/{nif}", dependencies=solo_admin)
    def cambiar_emisor(nif: str, cambio: EmisorCambio) -> Emisor:
        """Cambia el nombre o el estado. Los emisores no se borran: se desactivan."""
        return servicio.cambiar_emisor(nif, cambio)

    @emisores.put("/{nif}/domicilio", dependencies=admin_o_emisor)
    def cambiar_domicilio(nif: str, domicilio: Domicilio) -> Emisor:
        """Domicilio fiscal que se imprime en las facturas. No se envía a la AEAT."""
        return servicio.cambiar_domicilio(nif, domicilio)

    @emisores.get("/{nif}/series", dependencies=admin_o_emisor)
    def listar_series(nif: str) -> list[Serie]:
        """Último número asignado en cada serie y ejercicio."""
        return servicio.listar_series(nif)

    @emisores.post("/{nif}/claves", status_code=201, dependencies=solo_admin)
    def crear_clave(nif: str) -> ClaveNueva:
        """Crea una clave para el emisor. Puede tener varias, para rotarlas sin cortes."""
        clave = generar_clave()
        guardada = servicio.guardar_clave(nif, resumen(clave), clave[:9])
        return ClaveNueva(**guardada.model_dump(), clave=clave)

    @emisores.get("/{nif}/claves", dependencies=solo_admin)
    def listar_claves(nif: str) -> list[Clave]:
        return servicio.listar_claves(nif)

    @emisores.delete("/{nif}/claves/{id_}", status_code=204, dependencies=solo_admin)
    def revocar_clave(nif: str, id_: int) -> None:
        """Revoca la clave de inmediato."""
        servicio.revocar_clave(nif, id_)

    @emisores.get("/{nif}/cola", dependencies=admin_o_emisor)
    def ver_cola(nif: str) -> Cola:
        """Registros pendientes de enviar a la AEAT y situación de los envíos."""
        return remitente.estado(nif)

    @emisores.post("/{nif}/cola/reintentar", dependencies=solo_admin)
    def reintentar(nif: str) -> Cola:
        """Reanuda los envíos tras resolver un bloqueo, o adelanta el siguiente reintento."""
        return remitente.reintentar(nif)

    @emisores.get("/{nif}/envios", dependencies=admin_o_emisor)
    def listar_envios(nif: str, limite: Annotated[int, Query(ge=1, le=1000)] = 100) -> list[Envio]:
        """Mensajes enviados a la AEAT, del más reciente al más antiguo."""
        return remitente.listar_envios(nif, limite)

    registros = APIRouter(prefix="/api/v1/emisores/{nif}/registros", tags=["registros"],
                          dependencies=[Depends(autenticacion.emisor)])

    @registros.post("/alta", status_code=201)
    def crear_alta(nif: str, factura: RegistroAlta) -> RegistroEmitido:
        """Emite una factura, asignándole número, o subsana una existente."""
        return servicio.emitir(nif, [factura])[0]

    @registros.post("/anulacion", status_code=201)
    def crear_anulacion(nif: str, anulacion: RegistroAnulacion) -> RegistroEmitido:
        """Anulación de un registro de facturación."""
        return servicio.emitir(nif, [anulacion])[0]

    @registros.post("/lote", status_code=201)
    def crear_lote(nif: str, lote: Lote) -> list[RegistroEmitido]:
        """Hasta 1000 altas/anulaciones de un emisor en un único XML. Todo o nada."""
        return servicio.emitir(nif, lote.registros, es_lote=True)

    @registros.get("")
    def listar(nif: str, limite: Annotated[int, Query(ge=1, le=1000)] = 100,
               desde_id: Annotated[int, Query(ge=0)] = 0,
               estado: EstadoEnvio | None = None) -> list[RegistroEmitido]:
        return servicio.listar(nif, limite, desde_id, estado)

    @registros.get("/{id_}")
    def obtener(nif: str, id_: int) -> RegistroEmitido:
        return servicio.obtener(nif, id_)

    @registros.get("/{id_}/xml")
    def descargar_xml(nif: str, id_: int) -> FileResponse:
        ruta = settings.output_dir / servicio.obtener(nif, id_).fichero
        if not ruta.is_file():
            raise HTTPException(404, "El fichero XML ya no está en la carpeta de salida")
        return FileResponse(ruta, media_type="application/xml", filename=ruta.name)

    @registros.get("/{id_}/qr")
    def descargar_qr(nif: str, id_: int) -> Response:
        """QR de cotejo en PNG (nivel de corrección M). Imprimir entre 30x30 y 40x40 mm."""
        url = servicio.obtener(nif, id_).qr_url
        if url is None:
            raise HTTPException(404, "Las anulaciones no tienen código QR")
        imagen = io.BytesIO()
        segno.make(url, error="m", boost_error=False, micro=False).save(
            imagen, kind="png", scale=8, border=4)
        return Response(imagen.getvalue(), media_type="image/png")

    @registros.get("/{id_}/rectificaciones")
    def ver_rectificaciones(nif: str, id_: int, excluir: str | None = None) -> Rectificaciones:
        """Rectificativas de la factura y lo que queda por rectificar, por tipo de IVA.

        `excluir`: número de una rectificativa que no se debe contar, para poder corregirla.
        """
        return servicio.rectificaciones(nif, id_, excluir)

    @registros.get("/{id_}/documento")
    def obtener_documento(nif: str, id_: int) -> dict:
        """Datos de impresión guardados al emitir la factura en el campo `documento`."""
        return servicio.documento(nif, id_)

    borradores = APIRouter(prefix="/api/v1/emisores/{nif}/borradores", tags=["borradores"],
                           dependencies=[Depends(autenticacion.emisor)])

    @borradores.get("")
    def listar_borradores(nif: str) -> list[Borrador]:
        return servicio.listar_borradores(nif)

    @borradores.post("", status_code=201)
    def crear_borrador(nif: str, borrador: BorradorDatos) -> Borrador:
        """Guarda un borrador. No tiene número ni se envía a la AEAT."""
        return servicio.guardar_borrador(nif, borrador.datos)

    @borradores.put("/{id_}")
    def cambiar_borrador(nif: str, id_: int, borrador: BorradorDatos) -> Borrador:
        return servicio.guardar_borrador(nif, borrador.datos, id_)

    @borradores.delete("/{id_}", status_code=204)
    def eliminar_borrador(nif: str, id_: int) -> None:
        """Lo quita de la lista. Se conserva en la base de datos."""
        servicio.eliminar_borrador(nif, id_)

    app.include_router(emisores)
    app.include_router(registros)
    app.include_router(borradores)
    # Public, but useless without an issuer key: the page asks for it
    app.mount("/app", Pagina(directory=Path(__file__).parent / "web", html=True))
    return app
