import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from fastapi.testclient import TestClient
from lxml import etree

from app import xml_builder as xb
from app.config import Settings
from app.huella import huella_alta, huella_anulacion
from app.main import create_app
from app.nif import es_nif_valido
from app.service import Servicio

H1 = "3C464DAF61ACB827C65FDA19F352A4E3BDC2C640E9E9FC4CC058073F38F12F60"
H2 = "F7B94CFD8924EDFF273501B01EE5153E4CE8F259766F88CF6ACB8935802A2B97"
H3 = "177547C0D57AC74748561D054A9CEC14B4C4EA23D1BEFD6F2E69E3A388F90C68"

NIF, NIF2 = "89890001K", "89890004R"
FECHA = "2025-06-01"
F1, F2 = "LF-FF-2025-00000001", "LF-FF-2025-00000002"


def ruta(resto, nif=NIF):
    return f"/api/v1/emisores/{nif}/registros{resto}"


ALTA, ANULACION, LOTE = ruta("/alta"), ruta("/anulacion"), ruta("/lote")


ADMIN = "clave-de-administracion-para-los-tests"
EMISORES = "/api/v1/emisores"


def cabecera(clave):
    return {"Authorization": f"Bearer {clave}"}


class Cliente(TestClient):
    """Sends the right key for each route, creating issuer keys on first use."""

    def __init__(self, app):
        super().__init__(app)
        self.claves = {}

    def request(self, method, url, **kw):
        if kw.get("headers") is None:
            partes = str(url).split("/")
            clave = self.clave(partes[4]) if {"registros", "borradores"} & set(partes) else ADMIN
            kw["headers"] = cabecera(clave)
        return super().request(method, url, **kw)

    def clave(self, nif):
        if nif not in self.claves:
            r = self.post(f"{EMISORES}/{nif}/claves")
            assert r.status_code == 201, r.text
            self.claves[nif] = r.json()["clave"]
        return self.claves[nif]


class Reloj:
    def __init__(self):
        self.fijar("2025-06-01")

    def fijar(self, fecha):
        self.ahora = datetime.fromisoformat(f"{fecha}T12:00").replace(
            tzinfo=ZoneInfo("Europe/Madrid"))

    def avanzar(self, segundos):
        self.ahora += timedelta(seconds=segundos)


@pytest.fixture(autouse=True)
def reloj(monkeypatch):
    r = Reloj()
    monkeypatch.setattr(Servicio, "ahora", lambda _: r.ahora)
    return r


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None, admin_api_key=ADMIN, obligado_nif="89890001K", obligado_nombre_razon="EMISOR SL",
        sif_nif="89890002E", sif_nombre_razon="SOFTWARE SL", sif_nombre_sistema="API",
        sif_id_sistema="01", sif_version="0.1",
        output_dir=tmp_path / "out", database_path=tmp_path / "db" / "t.db")


@pytest.fixture
def api(settings):
    return Cliente(create_app(settings))


def linea(**kw):
    return {"clave_regimen": "01", "calificacion_operacion": "S1", "tipo_impositivo": 21,
            "base_imponible": 100, "cuota_repercutida": 21} | kw


def factura(**kw):
    return {"fecha_expedicion": "2025-06-01", "tipo_factura": "F1",
            "descripcion_operacion": "Servicios",
            "destinatarios": [{"nombre_razon": "Cliente Ñandú & Cía", "nif": "89890003T"}],
            "desglose": [linea()]} | kw


def simplificada(**kw):
    return factura(tipo_factura="F2", destinatarios=[], **kw)


def ficheros(settings):
    return [f for f in settings.output_dir.rglob("*") if f.is_file()]


def codigos(respuesta):
    assert respuesta.status_code == 422, respuesta.text
    return {e["codigo"] for e in respuesta.json()["errores"]}


def textos(xml: bytes, nombre: str):
    return [e.text for e in etree.fromstring(xml).iter(f"{{{xb.NS['sf']}}}{nombre}")]


def test_huella_ejemplos_oficiales():
    base = ("01-01-2024", "F1", "12.35", "123.45")
    assert huella_alta("89890001K", "12345678/G33", *base, None,
                       "2024-01-01T19:20:30+01:00") == H1
    assert huella_alta("89890001K", "12345679/G34", *base, H1,
                       "2024-01-01T19:20:35+01:00") == H2
    assert huella_anulacion("89890001K", "12345679/G34", "01-01-2024", H2,
                            "2024-01-01T19:20:40+01:00") == H3


@pytest.mark.parametrize("nif,ok", [
    ("89890001K", True), ("89890002E", True), ("89890001A", False), ("A28015865", True),
    ("A28015866", False), ("Q2826000H", True), ("X0000000T", True), ("123", False)])
def test_nif(nif, ok):
    assert es_nif_valido(nif) is ok


def test_alta_escribe_xml_valido_y_encadena(api, settings):
    r1 = api.post(ALTA, json=factura()).json()
    r2 = api.post(ALTA, json=factura()).json()
    r3 = api.post(ANULACION, json={"num_serie": F2, "fecha_expedicion": FECHA}).json()
    assert (r1["num_serie"], r2["num_serie"]) == (F1, F2)
    assert r1["huella_anterior"] is None
    assert (r2["huella_anterior"], r3["huella_anterior"]) == (r1["huella"], r2["huella"])
    assert r1["importe_total"] == "121.00"
    assert r1["qr_url"] == ("https://prewww2.aeat.es/wlpl/TIKE-CONT/ValidarQR?nif=89890001K"
                            f"&numserie={F1}&fecha=01-06-2025&importe=121.00")
    assert r3["qr_url"] is None

    # Recompute the hash from the file itself, as AEAT does
    x1 = (settings.output_dir / r1["fichero"]).read_bytes()
    x2 = (settings.output_dir / r2["fichero"]).read_bytes()
    assert textos(x1, "PrimerRegistro") == ["S"]
    assert textos(x2, "Huella") == [r1["huella"], r2["huella"]]
    esperada = huella_alta(*(textos(x2, n)[0] for n in (
        "IDEmisorFactura", "NumSerieFactura", "FechaExpedicionFactura", "TipoFactura",
        "CuotaTotal", "ImporteTotal", "Huella", "FechaHoraHusoGenRegistro")))
    assert esperada == r2["huella"]
    assert xb.errores_xsd(etree.fromstring(x1)) == []

    assert api.get(ruta(f"/{r1['id']}/xml")).content == x1
    assert api.get(ruta(f"/{r1['id']}/qr")).content.startswith(b"\x89PNG")
    assert api.get(ruta(f"/{r3['id']}/qr")).status_code == 404
    assert [r["id"] for r in api.get(ruta("")).json()] == [1, 2, 3]


def test_qr_codifica_numeros_externos(api):
    r = api.post(ALTA, json=factura(num_serie="A 1/&", subsanacion=True, rechazo_previo="X"))
    assert "&numserie=A%201%2F%26&" in r.json()["qr_url"]


def test_series_por_tipo_y_ejercicio_con_cadena_continua(api, reloj):
    orden = [
        (factura(), F1),
        (simplificada(), "LF-TT-2025-00000001"),
        (rectificativa(), "LF-RF-2025-00000001"),
        (rectificativa("LF-TT-2025-00000001", tipo_factura="R5", destinatarios=[]),
         "LF-RT-2025-00000001"),
        (factura(), F2),
        (factura(fecha_expedicion="2026-01-02"), "LF-FF-2026-00000001"),
    ]
    anterior = None
    for cuerpo, numero in orden:
        reloj.fijar(cuerpo["fecha_expedicion"])
        r = api.post(ALTA, json=cuerpo).json()
        assert (r["num_serie"], r["huella_anterior"]) == (numero, anterior)
        anterior = r["huella"]
    series = api.get(f"/api/v1/emisores/{NIF}/series").json()
    assert {(s["codigo"], s["ejercicio"]): s["ultimo_numero"] for s in series} == {
        ("LF-FF", 2025): 2, ("LF-TT", 2025): 1, ("LF-RF", 2025): 1, ("LF-RT", 2025): 1, ("LF-FF", 2026): 1}


def test_emisores_independientes(api, settings):
    a1 = api.post(ALTA, json=factura()).json()
    alta = {"nif": NIF2, "nombre_razon": "OTRO SL"}
    assert api.post("/api/v1/emisores", json=alta).status_code == 201
    assert api.post("/api/v1/emisores", json=alta).status_code == 409
    b1 = api.post(ruta("/alta", NIF2), json=factura()).json()
    a2 = api.post(ALTA, json=factura()).json()
    assert (b1["num_serie"], b1["huella_anterior"]) == (F1, None)
    assert (a2["num_serie"], a2["huella_anterior"]) == (F2, a1["huella"])

    def xml(r):
        return (settings.output_dir / r["fichero"]).read_bytes()
    assert textos(xml(b1), "NombreRazonEmisor") == ["OTRO SL"]
    assert set(textos(xml(b1), "IDEmisorFactura")) == {NIF2}
    # SaaS: different platform users do not affect each other, and installations differ
    assert textos(xml(a2), "IndicadorMultiplesOT") == ["N"]
    assert textos(xml(b1), "IndicadorMultiplesOT") == ["N"]
    assert textos(xml(a1), "NumeroInstalacion") == textos(xml(a2), "NumeroInstalacion")
    assert textos(xml(a1), "NumeroInstalacion") != textos(xml(b1), "NumeroInstalacion")

    # No cross-issuer access: neither reading nor rectifying
    assert api.get(ruta(f"/{a1['id']}", NIF2)).status_code == 404
    ajena = rectificativa(F2)
    ajena["facturas_rectificadas"][0]["nif_emisor"] = NIF
    assert api.post(ruta("/alta", NIF2), json=ajena).status_code == 409
    assert api.post(ruta("/alta", NIF2), json=rectificativa(F2)).status_code == 409


def test_indicador_multiples_ot_por_cuenta(api, settings):
    def indicador(nif):
        r = api.post(ruta("/alta", nif), json=factura()).json()
        return textos((settings.output_dir / r["fichero"]).read_bytes(), "IndicadorMultiplesOT")
    for nif in (NIF2, "89890005W"):
        api.post("/api/v1/emisores", json={"nif": nif, "nombre_razon": "X", "cuenta": "gestoria"})
    # Inactive issuers still count
    api.patch("/api/v1/emisores/89890005W", json={"activo": False})
    assert indicador(NIF2) == ["S"]
    assert indicador(NIF) == ["N"]


def quitar_v4(con):
    con.execute("DROP INDEX ix_pendientes")
    for c in ("entorno", "xml", "estado_envio", "codigo_error", "descripcion_error", "envio_id",
              "con_fallo", "sin_respuesta"):
        con.execute(f"ALTER TABLE registros DROP COLUMN {c}")
    con.execute("ALTER TABLE emisores DROP COLUMN domicilio")
    for tabla in ("colas", "envios", "documentos", "borradores", "rectificaciones"):
        con.execute(f"DROP TABLE {tabla}")


def test_migracion_v3_recupera_el_xml(api, settings):
    api.post(LOTE, json={"registros": [factura(tipo="alta") for _ in range(2)]})
    con = sqlite3.connect(settings.database_path)

    def guardados():
        return [etree.tostring(etree.fromstring(x), method="c14n")
                for (x,) in con.execute("SELECT xml FROM registros ORDER BY id")]
    antes = guardados()
    quitar_v4(con)
    con.execute("PRAGMA user_version = 3")
    con.commit()
    create_app(settings)
    assert guardados() == antes
    con.close()


def test_migracion_v4(api, settings):
    api.post(ALTA, json=factura())
    con = sqlite3.connect(settings.database_path)
    con.execute("DROP TABLE documentos")
    con.execute("DROP TABLE borradores")
    con.execute("DROP TABLE rectificaciones")
    con.execute("ALTER TABLE emisores DROP COLUMN domicilio")
    con.execute("PRAGMA user_version = 4")
    con.commit()
    con.close()
    nueva = Cliente(create_app(settings))
    assert nueva.get(ruta("/1")).json()["tiene_documento"] is False
    r = nueva.post(ALTA, json=factura(documento={"a": 1})).json()
    assert (r["num_serie"], r["tiene_documento"]) == (F2, True)


def test_documento_se_guarda_y_no_va_en_el_xml(api):
    doc = {"lineas": [{"concepto": "Silla Ñ", "precio": "10.5"}], "marca": "solo-local"}
    r = api.post(ALTA, json=factura(documento=doc)).json()
    assert api.get(ruta(f"/{r['id']}/documento")).json() == doc
    assert "solo-local" not in api.get(ruta(f"/{r['id']}/xml")).text
    sin = api.post(ALTA, json=factura()).json()
    assert api.get(ruta(f"/{sin['id']}/documento")).status_code == 404
    api.post(EMISORES, json={"nif": NIF2, "nombre_razon": "X"})
    assert api.get(ruta(f"/{r['id']}/documento", NIF2)).status_code == 404
    assert api.post(ALTA, json=factura(documento={"x": "a" * 200_001})).status_code == 422


DOMICILIO = {"direccion": "C/ Mayor 1", "codigo_postal": "28013", "municipio": "Madrid",
             "provincia": "Madrid"}


def test_domicilio_del_emisor(api):
    url = f"{EMISORES}/{NIF}"
    assert api.get(url).json()["domicilio"] is None
    assert api.put(f"{url}/domicilio", json=DOMICILIO).json()["domicilio"] == DOMICILIO
    assert api.get(url).json()["domicilio"] == DOMICILIO
    for malo in ({"codigo_postal": "2801"}, {"municipio": " "}, {"direccion": None}):
        assert api.put(f"{url}/domicilio", json=DOMICILIO | malo).status_code == 422
    # Changing something else keeps it, and it is not part of what AEAT gets
    api.patch(url, json={"nombre_razon": "OTRO NOMBRE SL"})
    assert api.get(url).json()["domicilio"] == DOMICILIO
    r = api.post(ALTA, json=factura()).json()
    assert "C/ Mayor 1" not in api.get(ruta(f"/{r['id']}/xml")).text
    otro = api.post(EMISORES, json={"nif": NIF2, "nombre_razon": "X", "domicilio": DOMICILIO})
    assert otro.json()["domicilio"] == DOMICILIO


def test_migracion_v6(api, settings):
    api.post(ALTA, json=factura())
    con = sqlite3.connect(settings.database_path)
    con.execute("ALTER TABLE emisores DROP COLUMN domicilio")
    con.execute("PRAGMA user_version = 6")
    con.commit()
    con.close()
    nueva = Cliente(create_app(settings))
    assert nueva.get(f"{EMISORES}/{NIF}").json()["domicilio"] is None
    assert nueva.post(ALTA, json=factura()).json()["num_serie"] == F2


def test_borradores(api, settings):
    url = f"{EMISORES}/{NIF}/borradores"
    b = api.post(url, json={"datos": {"cliente": "", "total": None}})
    assert b.status_code == 201
    uno = f"{url}/{b.json()['id']}"
    assert api.put(uno, json={"datos": {"cliente": "Ñ"}}).json()["datos"] == {"cliente": "Ñ"}
    assert [x["datos"] for x in api.get(url).json()] == [{"cliente": "Ñ"}]
    # They take no number and leave no trace in the chain
    assert api.get(ruta("")).json() == [] and not ficheros(settings)
    r = api.post(ALTA, json=factura()).json()
    assert (r["num_serie"], r["huella_anterior"]) == (F1, None)
    # Another issuer cannot see or touch them
    api.post(EMISORES, json={"nif": NIF2, "nombre_razon": "X"})
    ajeno = f"{EMISORES}/{NIF2}/borradores"
    assert api.get(ajeno).json() == []
    assert api.put(f"{ajeno}/1", json={"datos": {}}).status_code == 404
    assert api.delete(f"{ajeno}/1").status_code == 404
    assert api.get(url, headers=cabecera(ADMIN)).status_code == 403
    assert api.delete(uno).status_code == 204
    assert api.get(url).json() == []
    assert api.delete(uno).status_code == api.put(uno, json={"datos": {}}).status_code == 404


def test_migracion_v1_conserva_cadena(api, settings):
    h = api.post(ALTA, json=factura()).json()["huella"]
    api.post("/api/v1/emisores", json={"nif": NIF2, "nombre_razon": "X"})
    con = sqlite3.connect(settings.database_path)
    con.execute("UPDATE registros SET instalacion = '89890002E|01|DEV-001'")
    con.execute("ALTER TABLE emisores DROP COLUMN cuenta")
    con.execute("ALTER TABLE emisores DROP COLUMN numero_instalacion")
    con.execute("DROP TABLE claves")
    quitar_v4(con)
    con.execute("PRAGMA user_version = 1")
    con.commit()
    con.close()
    nueva = Cliente(create_app(settings))
    emisores = {e["nif"]: e for e in nueva.get("/api/v1/emisores").json()}
    assert emisores[NIF]["numero_instalacion"] == "DEV-001"
    assert emisores[NIF2]["numero_instalacion"] not in ("", "DEV-001")
    assert emisores[NIF2]["cuenta"] == NIF2
    assert nueva.post(ALTA, json=factura()).json()["huella_anterior"] == h


def test_todas_las_rutas_exigen_clave(api):
    rutas = [(m, p) for p, ops in api.get("/openapi.json").json()["paths"].items()
             for m in ops if p != "/health"]
    assert len(rutas) == 25
    for metodo, plantilla in rutas:
        url = plantilla.replace("{nif}", NIF).replace("{id_}", "1")
        for cabeceras in ({}, cabecera("vf_falsa"), {"Authorization": "Basic eDp5"}):
            r = api.request(metodo.upper(), url, headers=cabeceras)
            assert r.status_code == 401, (metodo, url, r.text)


def test_pagina_web(api):
    for fichero, tipo in (("", "text/html"), ("app.js", "javascript"), ("estilo.css", "text/css")):
        r = api.get(f"/app/{fichero}", headers={})
        assert r.status_code == 200 and tipo in r.headers["content-type"]
        assert r.headers["cache-control"] == "no-cache"
        repetida = api.get(f"/app/{fichero}", headers={"If-None-Match": r.headers["etag"]})
        assert (repetida.status_code, repetida.headers["cache-control"]) == (304, "no-cache")


def test_alcance_de_las_claves(api):
    api.post(EMISORES, json={"nif": NIF2, "nombre_razon": "X"})
    propia, admin = cabecera(api.clave(NIF)), cabecera(ADMIN)
    # Issuer key: its own records and data, nothing else
    assert api.get(ruta(""), headers=propia).status_code == 200
    assert api.get(ruta("").lower(), headers=propia).status_code == 200
    assert api.get(f"{EMISORES}/{NIF}/series", headers=propia).status_code == 200
    assert api.get(f"{EMISORES}/{NIF2}/series", headers=propia).status_code == 403
    assert api.get(ruta("", NIF2), headers=propia).status_code == 403
    assert api.post(ruta("/alta", "B00000000"), json=factura(), headers=propia).status_code == 403
    assert api.post(ruta("/alta", NIF2), json=factura(), headers=propia).status_code == 403
    assert api.get(EMISORES, headers=propia).status_code == 403
    assert api.patch(f"{EMISORES}/{NIF}", json={"activo": False},
                     headers=propia).status_code == 403
    assert api.post(f"{EMISORES}/{NIF}/claves", headers=propia).status_code == 403
    # Admin key: cannot issue or read invoices
    assert api.post(ALTA, json=factura(), headers=admin).status_code == 403
    assert api.get(ruta(""), headers=admin).status_code == 403


def test_rotacion_y_revocacion(api, settings):
    url = f"{EMISORES}/{NIF}/claves"
    vieja, nueva = (api.post(url).json() for _ in range(2))
    for c in (vieja, nueva):
        assert api.get(ruta(""), headers=cabecera(c["clave"])).status_code == 200
    api.post(EMISORES, json={"nif": NIF2, "nombre_razon": "X"})
    assert api.delete(f"{EMISORES}/{NIF2}/claves/{vieja['id']}").status_code == 404
    assert api.delete(f"{url}/{vieja['id']}").status_code == 204
    assert api.get(ruta(""), headers=cabecera(vieja["clave"])).status_code == 401
    assert api.get(ruta(""), headers=cabecera(nueva["clave"])).status_code == 200
    listado = api.get(url)
    assert [bool(c["revocada"]) for c in listado.json()] == [True, False]
    # The key itself is never stored or shown again
    assert nueva["clave"] not in listado.text
    assert nueva["clave"].encode() not in settings.database_path.read_bytes()


def test_emisor_inactivo_o_inexistente(api):
    assert api.post(f"{EMISORES}/{NIF2}/claves").status_code == 404
    url = f"/api/v1/emisores/{NIF}"
    assert api.patch(url, json={"activo": False}).json()["activo"] is False
    assert api.post(ALTA, json=factura()).status_code == 409
    api.patch(url, json={"activo": True})
    assert api.post(ALTA, json=factura()).json()["num_serie"] == F1
    assert api.post("/api/v1/emisores",
                    json={"nif": "89890001A", "nombre_razon": "X"}).status_code == 422


def test_un_error_no_consume_numero(api):
    malo = factura(destinatarios=[{"nombre_razon": "X", "id_otro": {
        "codigo_pais": "ZZ", "id_type": "04", "id": "1"}}])  # fails at the XSD, after numbering
    assert api.post(ALTA, json=malo).status_code == 422
    assert api.post(ALTA, json=factura()).json()["num_serie"] == F1


def test_ref_externa_evita_duplicados(api):
    assert api.post(ALTA, json=factura(ref_externa="P-1")).status_code == 201
    r = api.post(ALTA, json=factura(ref_externa="P-1"))
    assert r.status_code == 409 and F1 in r.json()["detail"]
    assert api.post(ALTA, json=factura(ref_externa="P-1", num_serie=F1,
                                       subsanacion=True)).status_code == 201


def test_cadena_y_numeracion_sobreviven_al_reinicio(api, settings):
    h = api.post(ALTA, json=factura()).json()["huella"]
    r = Cliente(create_app(settings)).post(ALTA, json=factura()).json()
    assert (r["num_serie"], r["huella_anterior"]) == (F2, h)


def test_concurrencia(api):
    with ThreadPoolExecutor(8) as ex:
        rs = list(ex.map(lambda _: api.post(ALTA, json=factura()), range(24)))
    assert {r.status_code for r in rs} == {201}
    filas = api.get(ruta("")).json()
    assert [f["num_serie"] for f in filas] == [f"LF-FF-2025-{n:08}" for n in range(1, 25)]
    assert [f["huella_anterior"] for f in filas] == [None] + [f["huella"] for f in filas[:-1]]


def emitir_en_otro_proceso(settings, n):
    """Its own service, as in another server process, and no fake clock. One in three fails."""
    api = Cliente(create_app(settings))
    hoy = datetime.now(ZoneInfo("Europe/Madrid")).date().isoformat()
    api.claves[NIF] = settings.sif_nombre_razon  # key created by the test
    malo = [{"nombre_razon": "X", "id_otro": {"codigo_pais": "ZZ", "id_type": "04", "id": "1"}}]
    return [api.post(ALTA, json=[factura, simplificada][i % 2](fecha_expedicion=hoy) | (
        {"tipo_factura": "F1", "destinatarios": malo} if i % 3 == 2 else {})).status_code
        for i in range(n)]


def test_varios_procesos_a_la_vez(api, settings):
    otros = settings.model_copy(update={"sif_nombre_razon": api.clave(NIF)})
    with ProcessPoolExecutor(4) as ex:
        codigos_ = [c for f in [ex.submit(emitir_en_otro_proceso, otros, 15) for _ in range(4)]
                    for c in f.result()]
    assert (codigos_.count(201), codigos_.count(422)) == (40, 20)
    filas = api.get(ruta("")).json()
    assert [f["huella_anterior"] for f in filas] == [None] + [f["huella"] for f in filas[:-1]]
    for prefijo in ("LF-FF", "LF-TT"):
        numeros = [int(f["num_serie"][-8:]) for f in filas if f["num_serie"].startswith(prefijo)]
        assert numeros == list(range(1, len(numeros) + 1)) and numeros
    assert len(ficheros(settings)) == len(filas) == 40


def test_espera_agotada_no_emite_nada(api, settings, monkeypatch):
    api.clave(NIF)
    conectar = sqlite3.connect
    bloqueo = conectar(settings.database_path, isolation_level=None)
    bloqueo.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: conectar(*a, **k | {"timeout": 0.1}))
    r = api.post(ALTA, json=factura())
    assert r.status_code == 503 and r.headers["retry-after"]
    bloqueo.execute("ROLLBACK")
    bloqueo.close()
    assert api.post(ALTA, json=factura()).json()["num_serie"] == F1


def test_cambio_de_prefijo(api, settings):
    h = api.post(ALTA, json=factura()).json()["huella"]
    otra = Cliente(create_app(settings.model_copy(update={"serie_facturas": "AB"})))
    r = otra.post(ALTA, json=factura()).json()
    assert (r["num_serie"], r["huella_anterior"]) == ("AB-2025-00000001", h)
    # The old series is still ours: its invoices can be corrected, but none can be made up
    assert otra.post(ALTA, json=factura(num_serie=F1, subsanacion=True)).status_code == 201
    assert otra.post(ANULACION, json={"num_serie": F2, "fecha_expedicion": FECHA,
                                      "sin_registro_previo": True}).status_code == 409
    assert Cliente(create_app(settings)).post(ALTA, json=factura()).json()["num_serie"] == F2


@pytest.mark.parametrize("valor", ["LF-TT", "lf-ff", "LF_FF", "LF-", "A" * 21, "LF FF"])
def test_prefijos_no_validos(settings, valor):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **settings.model_dump() | {"serie_facturas": valor})


def test_lote_atomico(api, settings):
    altas = [factura(tipo="alta") for _ in range(3)]
    mala = {"tipo": "anulacion", "num_serie": "NO", "fecha_expedicion": FECHA}
    assert api.post(LOTE, json={"registros": altas + [mala]}).status_code == 409
    assert api.get(ruta("")).json() == [] and not ficheros(settings)
    r = api.post(LOTE, json={"registros": altas})
    assert r.status_code == 201, r.text
    assert [x["num_serie"][-1] for x in r.json()] == ["1", "2", "3"]
    assert len(ficheros(settings)) == 1


def test_estado_previo(api):
    baja = {"num_serie": F1, "fecha_expedicion": FECHA}
    assert "LOCAL" in codigos(api.post(ALTA, json=factura(num_serie=F1)))
    assert "LOCAL" in codigos(api.post(ALTA, json=factura(subsanacion=True)))
    assert api.post(ALTA, json=factura(num_serie=F1, subsanacion=True)).status_code == 409
    assert api.post(ANULACION, json=baja).status_code == 409
    # Our own numbers cannot be claimed before being assigned
    assert api.post(ANULACION, json=baja | {"sin_registro_previo": True}).status_code == 409
    assert api.post(ALTA, json=factura(num_serie=F1, subsanacion=True,
                                       rechazo_previo="X")).status_code == 409
    assert api.post(ALTA, json=factura()).status_code == 201
    assert api.post(ALTA, json=factura(num_serie=F1, subsanacion=True)).status_code == 201
    assert api.post(ANULACION, json=baja).status_code == 201
    assert api.post(ANULACION, json={"num_serie": "OLD-7", "fecha_expedicion": FECHA,
                                     "sin_registro_previo": True}).status_code == 201


@pytest.mark.parametrize("con_datos", [False, True])
def test_base_de_datos_antigua(settings, con_datos):
    settings.database_path.parent.mkdir(parents=True)
    con = sqlite3.connect(settings.database_path)
    con.execute("CREATE TABLE registros (id INTEGER, cadena TEXT)")
    if con_datos:
        con.execute("INSERT INTO registros VALUES (1, 'x')")
    con.commit()
    con.close()
    if con_datos:
        with pytest.raises(RuntimeError):
            create_app(settings)
    else:
        assert Cliente(create_app(settings)).post(ALTA, json=factura()).status_code == 201


RECT = {"base_rectificada": 100, "cuota_rectificada": 21}
UE = [{"nombre_razon": "GmbH", "id_otro": {"id_type": "02", "id": "DE123456789"}}]


@pytest.mark.parametrize("cuerpo", [
    simplificada(),
    factura(tipo_factura="F3", facturas_sustituidas=[
        {"num_serie": "S-1", "fecha_expedicion": "2025-05-01"}]),
    factura(destinatarios=UE, desglose=[{"clave_regimen": "01", "operacion_exenta": "E5",
                                         "base_imponible": 500}]),
    factura(desglose=[linea(calificacion_operacion="S2", tipo_impositivo=0,
                            cuota_repercutida=0)]),
    factura(desglose=[{"clave_regimen": "01", "calificacion_operacion": "N2",
                       "base_imponible": 80}]),
    factura(desglose=[linea(clave_regimen="18", tipo_recargo_equivalencia=5.2,
                            cuota_recargo_equivalencia=5.2)]),
    factura(desglose=[linea(impuesto="03", tipo_impositivo=7, cuota_repercutida=7)]),
    factura(desglose=[linea(base_imponible=100_000_000, cuota_repercutida=21_000_000)]),
])
def test_casos_admitidos(api, cuerpo):
    r = api.post(ALTA, json=cuerpo)
    assert r.status_code == 201, r.text


@pytest.mark.parametrize("cuerpo,codigo", [
    (factura(destinatarios=[]), "1189"),
    (simplificada() | {"destinatarios": UE}, "1190"),
    (factura(fecha_expedicion="2999-01-01"), "1112"),
    (factura(fecha_expedicion="2025-05-31"), "LOCAL"),
    (factura(fecha_expedicion="2024-01-01"), "1152"),
    (factura(fecha_operacion="2025-06-02"), "1146"),
    (factura(tipo_factura="R1"), "1114"),
    (factura(tipo_rectificativa="I"), "1115"),
    (factura(tipo_factura="R1", tipo_rectificativa="S"), "1118"),
    (factura(rechazo_previo="X"), "1153"),
    (factura(desglose=[linea(tipo_impositivo=20)]), "1124"),
    (factura(desglose=[linea(tipo_impositivo=5, cuota_repercutida=5)]), "1194"),
    (factura(desglose=[linea(cuota_repercutida=40)]), "1142"),
    (factura(desglose=[linea(cuota_repercutida=-1)]), "1143"),
    (factura(desglose=[linea(clave_regimen=None)]), "1245"),
    (factura(desglose=[linea(operacion_exenta="E1")]), "1196"),
    (factura(desglose=[linea(tipo_recargo_equivalencia=1.4,
                             cuota_recargo_equivalencia=1.4)]), "1162"),
    (factura(desglose=[linea(clave_regimen="03")]), "LOCAL"),
    (factura(importe_total=500), "2005"),
    (factura(emitida_por="T", tercero={"nombre_razon": "Gestor", "nif": "89890002E"}), "LOCAL"),
    (simplificada(desglose=[linea(base_imponible=3000, cuota_repercutida=630)]), "1150"),
    (factura(destinatarios=[{"nombre_razon": "X", "id_otro": {
        "codigo_pais": "ZZ", "id_type": "04", "id": "1"}}]), "4102"),
])
def test_casos_rechazados(api, settings, cuerpo, codigo):
    assert codigo in codigos(api.post(ALTA, json=cuerpo))
    assert not ficheros(settings)
    assert api.get(ruta("")).json() == []


def rectificativa(original=F1, **kw):
    return factura(tipo_factura="R1", tipo_rectificativa="I",
                   facturas_rectificadas=[{"num_serie": original, "fecha_expedicion": FECHA}],
                   desglose=[linea(base_imponible=-100, cuota_repercutida=-21)]) | kw


def test_rectificativa_por_sustitucion(api):
    api.post(ALTA, json=factura())
    r = api.post(ALTA, json=rectificativa(tipo_rectificativa="S", importe_rectificacion=RECT,
                                          desglose=[linea()]))
    assert r.status_code == 201, r.text


def test_rectificativa_sin_original_se_rechaza(api, settings):
    assert "LOCAL" in codigos(api.post(ALTA, json=rectificativa(facturas_rectificadas=[])))
    assert api.post(ALTA, json=rectificativa()).status_code == 409
    assert not ficheros(settings)
    api.post(ALTA, json=factura())
    otra_fecha = [{"num_serie": F1, "fecha_expedicion": "2025-06-02"}]
    una_falta = rectificativa()["facturas_rectificadas"] + [
        {"num_serie": "NO", "fecha_expedicion": FECHA}]
    for refs in (otra_fecha, una_falta):
        assert api.post(ALTA, json=rectificativa(facturas_rectificadas=refs)).status_code == 409


def test_rectificativa_de_factura_anulada(api):
    api.post(ALTA, json=factura())
    api.post(ANULACION, json={"num_serie": F1, "fecha_expedicion": FECHA})
    r = api.post(ALTA, json=rectificativa())
    assert r.status_code == 409 and "anulada" in r.json()["detail"]


def pendiente(api, id_=1, **kw):
    r = api.get(ruta(f"/{id_}/rectificaciones"), params=kw).json()
    return r["total_pendiente"], r["agotada"], [x["registro"]["num_serie"][-1]
                                                for x in r["rectificativas"]]


def parcial(base, tipo=21, original=F1, **kw):
    return rectificativa(original, desglose=[linea(
        base_imponible=base, cuota_repercutida=round(base * tipo / 100, 2), tipo_impositivo=tipo)],
        **kw)


def test_devoluciones_parciales_hasta_agotar(api, settings):
    api.post(ALTA, json=factura())
    assert pendiente(api) == ("121.00", False, [])
    assert api.post(ALTA, json=parcial(-60)).status_code == 201
    assert pendiente(api) == ("48.40", False, ["1"])
    assert [x["rectifica"] for x in api.get(ruta("")).json()] == [
        [], [{"num_serie": F1, "fecha_expedicion": "01-06-2025"}]]
    r = api.post(ALTA, json=parcial(-41))
    assert r.status_code == 409 and "48.40" in r.json()["detail"]
    assert len(ficheros(settings)) == 2
    assert api.post(ALTA, json=parcial(-40)).json()["num_serie"] == "LF-RF-2025-00000002"
    assert pendiente(api) == ("0.00", True, ["1", "2"])
    assert api.post(ALTA, json=parcial(-1)).status_code == 409
    assert api.post(ALTA, json=parcial(10)).status_code == 201  # it can go up


def test_limite_por_tipo_de_iva(api):
    api.post(ALTA, json=factura(desglose=[
        linea(), linea(tipo_impositivo=4, base_imponible=1000, cuota_repercutida=40)]))
    assert api.post(ALTA, json=parcial(-150)).status_code == 409  # there were 100 at 21 %
    # Wrong rate: out of one group, into another
    cambio = [linea(base_imponible=-100, cuota_repercutida=-21),
              linea(base_imponible=100, tipo_impositivo=10, cuota_repercutida=10)]
    assert api.post(ALTA, json=rectificativa(desglose=cambio)).status_code == 201
    grupos = api.get(ruta("/1/rectificaciones")).json()["desglose"]
    assert {g["tipo_impositivo"]: g["base_imponible"] for g in grupos} == {
        "21.00": "0.00", "4.00": "1000.00", "10.00": "100.00"}


def test_lote_no_puede_pasarse_entre_varias(api, settings):
    api.post(ALTA, json=factura())
    dos = [parcial(-60) | {"tipo": "alta"} for _ in range(2)]
    assert api.post(LOTE, json={"registros": dos}).status_code == 409
    assert pendiente(api) == ("121.00", False, [])
    assert len(ficheros(settings)) == 1


def test_devoluciones_simultaneas(api):
    api.post(ALTA, json=factura())
    with ThreadPoolExecutor(8) as ex:
        rs = list(ex.map(lambda _: api.post(ALTA, json=parcial(-30)).status_code, range(8)))
    assert sorted(rs) == [201] * 3 + [409] * 5


def test_sustitucion_anulacion_y_correccion(api):
    api.post(ALTA, json=factura())
    api.post(ALTA, json=parcial(-60))
    # Correcting a corrective invoice replaces it, and must not compete with itself
    assert pendiente(api, excluir="LF-RF-2025-00000001") == ("121.00", False, [])
    fix = {"num_serie": "LF-RF-2025-00000001", "subsanacion": True}
    assert api.post(ALTA, json=parcial(-90, **fix)).status_code == 201
    assert api.post(ALTA, json=parcial(-101, **fix)).status_code == 409
    assert pendiente(api)[0] == "12.10"
    api.post(ANULACION, json={"num_serie": "LF-RF-2025-00000001", "fecha_expedicion": FECHA})
    assert pendiente(api) == ("121.00", False, [])
    # By substitution: from now on the invoice is worth 50
    s = rectificativa(tipo_rectificativa="S", importe_rectificacion=RECT,
                      desglose=[linea(base_imponible=50, cuota_repercutida=10.5)])
    assert api.post(ALTA, json=s).status_code == 201
    assert pendiente(api)[0] == "60.50"
    assert api.post(ALTA, json=parcial(-51)).status_code == 409
    assert api.post(ALTA, json=parcial(-50)).status_code == 201


def test_rectificar_una_rectificativa(api):
    api.post(ALTA, json=factura())
    api.post(ALTA, json=parcial(-100))
    rf = "LF-RF-2025-00000001"
    # More refund through the corrective invoice would leave the original below zero
    assert api.post(ALTA, json=parcial(-10, original=rf)).status_code == 409
    assert api.post(ALTA, json=parcial(101, original=rf)).status_code == 409
    assert api.post(ALTA, json=parcial(100, original=rf)).status_code == 201
    assert pendiente(api)[:2] == ("121.00", False)  # the refund was undone
    assert pendiente(api, 2)[:2] == ("0.00", True)


def test_rectificativa_de_varias_facturas_no_se_limita(api):
    for _ in range(2):
        api.post(ALTA, json=factura())
    refs = [{"num_serie": n, "fecha_expedicion": FECHA} for n in (F1, F2)]
    assert api.post(ALTA, json=parcial(-150, facturas_rectificadas=refs)).status_code == 201
    r = api.get(ruta("/1/rectificaciones")).json()
    assert r["compartida"] and r["rectificativas"][0]["compartida"] and not r["agotada"]


def test_migracion_v5_reconoce_rectificativas(api, settings):
    api.post(ALTA, json=factura())
    api.post(ALTA, json=parcial(-60))
    con = sqlite3.connect(settings.database_path)
    con.execute("DROP TABLE rectificaciones")
    con.execute("ALTER TABLE emisores DROP COLUMN domicilio")
    con.execute("PRAGMA user_version = 5")
    con.commit()
    con.close()
    assert pendiente(Cliente(create_app(settings))) == ("48.40", False, ["1"])


def test_cambio_de_sif(api, settings):
    """New chain, but invoices and numbering belong to the issuer and carry on."""
    api.post(ALTA, json=factura())
    nueva = Cliente(create_app(settings.model_copy(update={"sif_id_sistema": "02"})))
    r = nueva.post(ALTA, json=rectificativa())
    assert r.status_code == 201 and r.json()["huella_anterior"] is None
    assert nueva.post(ALTA, json=factura()).json()["num_serie"] == F2


@pytest.mark.parametrize("cambio", [
    *({"subsanacion": True, "rechazo_previo": "X", "num_serie": n} for n in ("A<1", "Ñ1", "  ")),
    {"descripcion_operacion": "a\x00b"}, {"campo_desconocido": 1}, {"importe_total": 1.234},
    {"destinatarios": [{"nombre_razon": "X", "nif": "89890001A"}]},
])
def test_estructura_invalida(api, cambio):
    assert api.post(ALTA, json=factura() | cambio).status_code == 422
