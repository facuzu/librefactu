import sqlite3
import time
from pathlib import Path

import pytest
from lxml import etree
from pydantic import ValidationError

from app import cola as modulo_cola
from app import xml_builder as xb
from app.aeat import EnvioRechazado, ErrorTemporal, interpretar
from app.config import Settings
from app.cola import Remitente
from app.main import create_app
from app.service import Servicio
from app.simulador import Simulador

from test_api import (ALTA, ANULACION, EMISORES, F1, FECHA, LOTE, NIF, NIF2, Cliente, api,  # noqa: F401
                      cabecera, factura, rectificativa, reloj, ruta, settings)

COLA = f"{EMISORES}/{NIF}/cola"
BAJA = {"num_serie": F1, "fecha_expedicion": FECHA}


class Aeat:
    """Simulator that records what it gets and can be told to fail."""

    def __init__(self):
        self.simulador = Simulador()
        self.mensajes = []
        self.guion = []  # one per call: None, "perdida" (arrives, answer lost), exception or bytes

    def __call__(self, mensaje):
        self.mensajes.append(mensaje)
        paso = self.guion.pop(0) if self.guion else None
        if isinstance(paso, Exception):
            raise paso
        if isinstance(paso, bytes):
            return paso
        respuesta = self.simulador(mensaje)
        if paso == "perdida":
            raise ErrorTemporal("La AEAT no ha respondido")
        return respuesta

    def numeros(self, i=-1):
        return [e.text for e in etree.fromstring(self.mensajes[i]).iter("{*}NumSerieFactura")
                if e.getparent().tag.endswith("IDFactura")]

    def incidencia(self, i=-1):
        return b"<sf:Incidencia>S" in self.mensajes[i]


@pytest.fixture
def aeat():
    return Aeat()


@pytest.fixture
def remitente(api, aeat):  # noqa: F811
    r = api.app.state.remitente
    r._transporte = aeat
    return r


def estados(api):  # noqa: F811
    return [r["estado_envio"] for r in api.get(ruta("")).json()]


def test_modo_no_deja_los_registros_en_cola(api, reloj):  # noqa: F811
    r = api.post(ALTA, json=factura()).json()
    assert (r["estado_envio"], r["csv"]) == ("pendiente", None)
    reloj.avanzar(9999)
    api.app.state.remitente.procesar()
    assert estados(api) == ["pendiente"]
    assert api.get(COLA).json() == {"modo": "no", "pendientes": 1, "bloqueo": None,
                                    "fallos_seguidos": 0, "ultimo_error": None, "proximo_envio": None}


def test_envio_y_control_de_flujo(api, aeat, remitente, reloj):  # noqa: F811
    api.post(ALTA, json=factura())
    remitente.procesar()
    api.post(ALTA, json=factura())
    api.post(ANULACION, json=BAJA)
    reloj.avanzar(59)
    remitente.procesar()
    assert estados(api) == ["correcto", "pendiente", "pendiente"]
    assert api.get(COLA).json()["proximo_envio"] == "2025-06-01T12:01:00+02:00"
    reloj.avanzar(1)
    remitente.procesar()
    remitente.procesar()
    assert estados(api) == ["correcto"] * 3
    assert len(aeat.mensajes) == 2 and not aeat.incidencia()
    for m in aeat.mensajes:
        assert xb.errores_xsd(etree.fromstring(m)) == []
    envios = api.get(f"{EMISORES}/{NIF}/envios").json()
    assert [(e["num_registros"], e["estado"], e["destino"]) for e in envios] == [
        (2, "Correcto", "pruebas"), (1, "Correcto", "pruebas")]
    assert api.get(ruta("/1")).json()["csv"] == envios[1]["csv"] is not None


@pytest.mark.parametrize("segundos,incidencia", [(240, False), (241, True)])
def test_registros_atrasados_llevan_incidencia(api, aeat, remitente, reloj,  # noqa: F811
                                               segundos, incidencia):
    api.post(ALTA, json=factura())
    reloj.avanzar(segundos)
    remitente.procesar()
    assert aeat.incidencia() is incidencia


def test_mensaje_completo_no_espera(api, aeat, remitente, monkeypatch):  # noqa: F811
    monkeypatch.setattr(modulo_cola, "MAX_REGISTROS", 2)
    api.post(LOTE, json={"registros": [factura(tipo="alta") for _ in range(5)]})
    for _ in range(4):
        remitente.procesar()
    assert [len(aeat.numeros(i)) for i in range(len(aeat.mensajes))] == [2, 2]
    assert estados(api) == ["correcto"] * 4 + ["pendiente"]


def test_rechazos_y_marcas_automaticas(api, aeat, remitente, reloj):  # noqa: F811
    for ref in ("SIM-RECHAZO-1", "SIM-ERRORES-1", "ok"):
        api.post(ALTA, json=factura(ref_externa=ref))
    remitente.procesar()
    assert estados(api) == ["rechazado", "aceptado_con_errores", "correcto"]
    malos = api.get(ruta(""), params={"estado": "rechazado"}).json()
    assert [(m["num_serie"], m["codigo_error"], m["csv"]) for m in malos] == [(F1, "1100", None)]
    assert api.get(f"{EMISORES}/{NIF}/envios").json()[0]["estado"] == "ParcialmenteCorrecto"

    def xml(r):
        return api.get(ruta(f"/{r.json()['id']}/xml")).text
    assert "RechazoPrevio>X<" in xml(api.post(ALTA, json=factura(num_serie=F1, subsanacion=True)))
    segunda = factura(num_serie="LF-FF-2025-00000002", subsanacion=True)
    assert "RechazoPrevio" not in xml(api.post(ALTA, json=segunda))
    reloj.avanzar(60)
    remitente.procesar()
    assert estados(api)[3:] == ["correcto", "correcto"]


def test_marcas_tras_rechazos_segun_lo_que_consta_en_la_aeat(api, settings):  # noqa: F811
    def poner(*valores):
        with sqlite3.connect(settings.database_path) as con:
            for id_, v in enumerate(valores, 1):
                con.execute("UPDATE registros SET estado_envio = ? WHERE id = ?", (v, id_))
        con.close()

    def xml(r):
        assert r.status_code == 201, r.text
        return api.get(ruta(f"/{r.json()['id']}/xml")).text
    api.post(ALTA, json=factura())
    api.post(ALTA, json=factura(num_serie=F1, subsanacion=True))
    poner("correcto", "rechazado")
    assert "RechazoPrevio>S<" in xml(api.post(ALTA, json=factura(num_serie=F1, subsanacion=True)))
    api.post(ANULACION, json=BAJA)
    # Rejected cancellation: the invoice is still in force, so it can be rectified
    poner("correcto", "rechazado", "correcto", "rechazado")
    assert api.post(ALTA, json=rectificativa()).status_code == 201
    x = xml(api.post(ANULACION, json=BAJA))
    assert "RechazoPrevio>S<" in x and "SinRegistroPrevio" not in x


def test_anular_factura_que_nunca_entro(api, remitente):  # noqa: F811
    api.post(ALTA, json=factura(ref_externa="SIM-RECHAZO"))
    remitente.procesar()
    r = api.post(ANULACION, json=BAJA).json()
    assert "SinRegistroPrevio>S<" in api.get(ruta(f"/{r['id']}/xml")).text


def test_reintentos_en_orden_y_con_incidencia(api, aeat, remitente, reloj):  # noqa: F811
    aeat.guion = [ErrorTemporal("sin red", entregado=False)] * 2
    api.post(ALTA, json=factura())
    remitente.procesar()
    api.post(ALTA, json=factura())
    reloj.avanzar(60)
    remitente.procesar()
    assert estados(api) == ["pendiente"] * 2
    cola = api.get(COLA).json()
    assert (cola["fallos_seguidos"], cola["ultimo_error"]) == (2, "sin red")
    assert cola["proximo_envio"] == "2025-06-01T12:03:00+02:00"
    reloj.avanzar(119)
    remitente.procesar()
    assert len(aeat.mensajes) == 2
    reloj.avanzar(1)
    remitente.procesar()
    assert estados(api) == ["correcto"] * 2
    assert aeat.numeros() == [F1, "LF-FF-2025-00000002"]
    assert not aeat.incidencia(0) and aeat.incidencia()
    cola = api.get(COLA).json()
    assert (cola["fallos_seguidos"], cola["ultimo_error"]) == (0, None)


def test_respuesta_perdida_no_acaba_en_duplicado(api, aeat, remitente, reloj):  # noqa: F811
    aeat.guion = ["perdida"]
    api.post(ALTA, json=factura())
    remitente.procesar()
    assert estados(api) == ["pendiente"]
    reloj.avanzar(60)
    remitente.procesar()
    assert estados(api) == ["correcto"]


@pytest.mark.parametrize("sin_conexion", [False, True])
def test_duplicado_real_se_rechaza(api, aeat, remitente, reloj, sin_conexion):  # noqa: F811
    """AEAT already had that number, and no earlier attempt of ours explains it."""
    aeat.simulador._altas.add((NIF, F1, "01-06-2025"))
    if sin_conexion:
        aeat.guion = [ErrorTemporal("sin red", entregado=False)]
    api.post(ALTA, json=factura())
    remitente.procesar()
    reloj.avanzar(60)
    remitente.procesar()
    assert estados(api) == ["rechazado"]
    assert api.get(ruta("/1")).json()["codigo_error"] == "3000"


def fault(codigo, quien="Client"):
    return (f'<env:Envelope xmlns:env="{xb.NS["soapenv"]}"><env:Body><env:Fault><faultcode>env:'
            f"{quien}</faultcode><faultstring>Codigo[{codigo}].Texto</faultstring></env:Fault>"
            "</env:Body></env:Envelope>").encode()


def test_rechazo_del_mensaje_bloquea_solo_a_ese_emisor(api, aeat, remitente, reloj):  # noqa: F811
    api.post(ALTA, json=factura())
    aeat.guion = [fault(4112)]
    remitente.procesar()
    reloj.avanzar(99999)
    remitente.procesar()
    assert len(aeat.mensajes) == 1 and estados(api) == ["pendiente"]
    assert "4112" in api.get(COLA).json()["bloqueo"]
    api.post(EMISORES, json={"nif": NIF2, "nombre_razon": "OTRO"})
    reloj.fijar("2025-06-03")
    api.post(ruta("/alta", NIF2), json=factura(fecha_expedicion="2025-06-03"))
    remitente.procesar()
    assert api.get(ruta("/2", NIF2)).json()["estado_envio"] == "correcto"
    propia = cabecera(api.clave(NIF))
    assert api.post(f"{COLA}/reintentar", headers=propia).status_code == 403
    assert api.post(f"{COLA}/reintentar").json()["bloqueo"] is None
    remitente.procesar()
    assert estados(api) == ["correcto"]


def test_interpretar_fallos():
    for contenido in (fault(3501), fault(4103, "Server"), b"<html/>", b"no xml", b""):
        with pytest.raises(ErrorTemporal):
            interpretar(contenido)
    with pytest.raises(EnvioRechazado, match="4104"):
        interpretar(fault(4104))


def test_registros_sin_linea_en_la_respuesta(api, aeat, remitente, reloj):  # noqa: F811
    api.post(LOTE, json={"registros": [factura(tipo="alta") for _ in range(2)]})
    completa = Simulador()

    def parcial(mensaje):
        x = etree.fromstring(completa(mensaje))
        ultima = list(x.iter("{*}RespuestaLinea"))[-1]
        ultima.getparent().remove(ultima)
        return etree.tostring(x)
    remitente._transporte = parcial
    remitente.procesar()
    assert estados(api) == ["correcto", "pendiente"]
    remitente._transporte = completa
    reloj.avanzar(60)
    remitente.procesar()
    assert estados(api) == ["correcto"] * 2


def test_envio_interrumpido_se_recupera(api, aeat, remitente, reloj):  # noqa: F811
    api.post(ALTA, json=factura())
    _, mensaje = remitente._reservar(1)
    aeat.simulador(mensaje)  # it arrived, but the service stopped before reading the answer
    otro = Remitente(remitente._srv, aeat)
    otro.procesar()
    assert estados(api) == ["enviando"] and not aeat.mensajes
    reloj.avanzar(modulo_cola.CADUCIDAD + 1)
    otro.procesar()
    assert estados(api) == ["correcto"] and len(aeat.mensajes) == 1


def test_un_solo_envio_a_la_vez_por_emisor(api, remitente):  # noqa: F811
    api.post(ALTA, json=factura())
    assert remitente._reservar(1) is not None
    assert remitente._reservar(1) is None


def test_no_se_mezclan_destinos(settings):  # noqa: F811
    def con(**kw):
        return create_app(settings.model_copy(update=kw))
    simulada = con(aeat_envio="simulado")
    Cliente(simulada).post(ALTA, json=factura())
    with pytest.raises(RuntimeError):
        con(aeat_entorno="produccion")
    simulada.state.remitente.procesar()
    settings_real = settings.model_copy(update={"aeat_envio": "real"})
    with pytest.raises(RuntimeError, match="simulado"):
        Servicio(settings_real)
    con()


def test_real_exige_certificado(settings):  # noqa: F811
    datos = settings.model_dump() | {"aeat_envio": "real"}
    with pytest.raises(ValidationError, match="AEAT_CERT_PEM"):
        Settings(_env_file=None, **datos)


def test_hilo_en_segundo_plano(settings):  # noqa: F811
    app = create_app(settings.model_copy(update={"aeat_envio": "simulado"}))
    with Cliente(app) as c:
        c.post(ALTA, json=factura())
        for _ in range(50):
            if estados(c) == ["correcto"]:
                break
            time.sleep(0.1)
        assert estados(c) == ["correcto"]


def test_simulador_cumple_el_esquema_de_respuesta(api, aeat, remitente):  # noqa: F811
    for ref in ("SIM-RECHAZO", "SIM-ERRORES", "ok"):
        api.post(ALTA, json=factura(ref_externa=ref))
    api.post(ANULACION, json=BAJA | {"num_serie": "LF-FF-2025-00000003"})
    remitente.procesar()
    esquema = etree.XMLSchema(etree.parse(
        Path(xb.__file__).parent / "schemas" / "RespuestaSuministro.xsd"))
    for _ in range(2):  # the second time, with duplicates
        cuerpo = next(etree.fromstring(aeat.simulador(aeat.mensajes[0])).iter("{*}Body"))[0]
        esquema.assertValid(etree.fromstring(etree.tostring(cuerpo)))
