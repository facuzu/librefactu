<p align="center"><img src="librefactu_logo.svg" alt="LIBRE*FACTU, código abierto" width="540"></p>

# LIBRE\*FACTU

Microservicio escrito en **Python** con **FastAPI** para implementar **VERI\*FACTU** de forma sencilla.
Recibe los datos de una factura en JSON y se encarga del resto: la numera, calcula la huella, la encadena
con la anterior, genera el XML de la AEAT, crea el código QR y gestiona el envío.

> [!WARNING]
> **Proyecto para pruebas. No es un producto final ni está preparado para usarse en producción.**
>
> - No tiene ninguna certificación ni incluye la declaración responsable que la normativa exige a los
>   sistemas informáticos de facturación.
> - No tiene soporte ni garantía de ningún tipo.
> - Su uso es responsabilidad exclusiva de quien lo utiliza.
> - No es un proyecto de la AEAT ni está avalado por ella.

## Contenido

- [Qué hace](#qué-hace)
- [Cómo correrlo](#cómo-correrlo)
- [Ejemplos cURL](#ejemplos-curl)
- [Página web](#página-web)
- [Configuración](#configuración)
- [Claves de acceso](#claves-de-acceso)
- [Endpoints](#endpoints)
- [Reglas de facturación](#reglas-de-facturación)
- [Envío a la AEAT](#envío-a-la-aeat)
- [Base de datos y ficheros](#base-de-datos-y-ficheros)
- [Estructura del código](#estructura-del-código)
- [Limitaciones](#limitaciones)
- [Licencia](#licencia)

## Qué hace

- Emite facturas, tickets (facturas simplificadas), rectificativas, correcciones y anulaciones.
- Gestiona varios emisores (NIF), cada uno con su numeración, su cadena de huellas y su clave.
- Valida los datos con las reglas y los esquemas XSD de la AEAT antes de emitir.
- Controla que no se rectifique más de lo que queda de cada factura.
- Envía los registros a la AEAT mediante una cola con reintentos, o simula el envío.
- Incluye una página web para emitir, consultar e imprimir facturas.

## Cómo correrlo

Necesita [uv](https://docs.astral.sh/uv/), que instala Python 3.12 o posterior si hace falta.

1. Instale las dependencias y cree su configuración:

   ```sh
   uv sync
   cp .env.example .env
   ```

2. Genere una clave de administración y cópiela en `ADMIN_API_KEY`, dentro de `.env`:

   ```sh
   uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

3. Para probar sin certificado ni conexión con la AEAT, ponga también en `.env`:

   ```ini
   AEAT_ENVIO=simulado
   ```

4. Arranque el servicio:

   ```sh
   uv run uvicorn --factory app.main:create_app --reload
   ```

| Dirección | Contenido |
|---|---|
| <http://localhost:8000/app/> | Página web |
| <http://localhost:8000/docs> | Documentación interactiva de la API |
| <http://localhost:8000/health> | Estado del servicio |

Para ejecutar las pruebas automáticas:

```sh
uv run pytest
```

Las claves viajan en una cabecera: use HTTPS si el servicio sale de su equipo.

## Ejemplos cURL

Están escritos para Bash (en Windows, Git Bash o WSL) y pensados para ejecutarse **en orden, con una base de
datos nueva y `AEAT_ENVIO=simulado`**. Usan el emisor ficticio de `.env.example`.

### 1. Preparar las variables

```bash
API=http://localhost:8000/api/v1/emisores
NIF=89890001K
ADMIN_API_KEY=su-clave-de-administracion
HOY=$(date +%F)
ANIO=$(date +%Y)
```

### 2. Crear la clave del emisor

La respuesta incluye `clave`, que solo se muestra esta vez. Este ejemplo la guarda en `CLAVE`:

```bash
CLAVE=$(curl -sS -X POST "$API/$NIF/claves" \
  -H "Authorization: Bearer $ADMIN_API_KEY" | sed 's/.*"clave":"\([^"]*\)".*/\1/')
```

### 3. Indicar el domicilio fiscal

Se imprime en las facturas de la página web. No se envía a la AEAT.

```bash
curl -sS -X PUT "$API/$NIF/domicilio" \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" -d '{
    "direccion": "Calle Mayor 1", "codigo_postal": "28013",
    "municipio": "Madrid", "provincia": "Madrid"
  }'
```

### 4. Emitir una factura

```bash
curl -sS -X POST "$API/$NIF/registros/alta" \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" -d @- <<JSON
{
  "ref_externa": "pedido-1001",
  "fecha_expedicion": "$HOY",
  "tipo_factura": "F1",
  "descripcion_operacion": "Servicios de consultoria",
  "destinatarios": [{"nombre_razon": "CLIENTE DE PRUEBAS", "nif": "89890003T"}],
  "desglose": [{
    "clave_regimen": "01", "calificacion_operacion": "S1",
    "tipo_impositivo": 21, "base_imponible": 100, "cuota_repercutida": 21
  }]
}
JSON
```

La respuesta incluye el `id` del registro, el número asignado (`num_serie`), la huella y la dirección del QR.

### 5. Emitir un ticket con dos tipos de IVA

```bash
curl -sS -X POST "$API/$NIF/registros/alta" \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" -d @- <<JSON
{
  "ref_externa": "ticket-1",
  "fecha_expedicion": "$HOY",
  "tipo_factura": "F2",
  "descripcion_operacion": "Venta en tienda",
  "desglose": [
    {"clave_regimen": "01", "calificacion_operacion": "S1",
     "tipo_impositivo": 21, "base_imponible": 10, "cuota_repercutida": 2.10},
    {"clave_regimen": "01", "calificacion_operacion": "S1",
     "tipo_impositivo": 10, "base_imponible": 20, "cuota_repercutida": 2}
  ]
}
JSON
```

### 6. Consultar facturas y descargar el XML y el QR

```bash
curl -sS "$API/$NIF/registros" -H "Authorization: Bearer $CLAVE"
curl -sS "$API/$NIF/registros/1" -H "Authorization: Bearer $CLAVE"
curl -sS "$API/$NIF/registros/1/xml" -H "Authorization: Bearer $CLAVE" -o factura.xml
curl -sS "$API/$NIF/registros/1/qr" -H "Authorization: Bearer $CLAVE" -o qr.png
```

### 7. Rectificar parte de una factura

Devuelve 40 € de base de la factura del paso 4, por diferencias:

```bash
curl -sS -X POST "$API/$NIF/registros/alta" \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" -d @- <<JSON
{
  "ref_externa": "devolucion-1001",
  "fecha_expedicion": "$HOY",
  "tipo_factura": "R1",
  "tipo_rectificativa": "I",
  "facturas_rectificadas": [{"num_serie": "LF-FF-$ANIO-00000001", "fecha_expedicion": "$HOY"}],
  "descripcion_operacion": "Devolucion parcial",
  "destinatarios": [{"nombre_razon": "CLIENTE DE PRUEBAS", "nif": "89890003T"}],
  "desglose": [{
    "clave_regimen": "01", "calificacion_operacion": "S1",
    "tipo_impositivo": 21, "base_imponible": -40, "cuota_repercutida": -8.40
  }]
}
JSON
```

Para ver las rectificaciones de una factura y lo que queda por rectificar:

```bash
curl -sS "$API/$NIF/registros/1/rectificaciones" -H "Authorization: Bearer $CLAVE"
```

### 8. Anular un ticket

La anulación es para registros emitidos por error. Para una devolución, use una rectificativa.

```bash
curl -sS -X POST "$API/$NIF/registros/anulacion" \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" \
  -d "{\"num_serie\": \"LF-TT-$ANIO-00000001\", \"fecha_expedicion\": \"$HOY\"}"
```

### 9. Ver la cola y los envíos

```bash
curl -sS "$API/$NIF/cola" -H "Authorization: Bearer $CLAVE"
curl -sS "$API/$NIF/envios" -H "Authorization: Bearer $CLAVE"
```

### 10. Dar de alta otro emisor

```bash
curl -sS -X POST "$API" \
  -H "Authorization: Bearer $ADMIN_API_KEY" -H "Content-Type: application/json" \
  -d '{"nif": "89890002E", "nombre_razon": "OTRA EMPRESA DE PRUEBAS SL"}'
```

## Página web

En <http://localhost:8000/app/> puede emitir facturas, tickets y rectificativas, seguir su estado en la AEAT,
corregir las rechazadas e imprimirlas con su QR. Se entra con el NIF y la clave de un emisor. Si no la
tiene, la propia página la crea con la clave de administración.

- Cada línea admite el precio con IVA (por defecto) o sin IVA. Las líneas suman exactamente el total.
- Los borradores no tienen número ni afectan a la cadena hasta que se emiten.
- Pide el domicilio fiscal del emisor si falta y lo añade a las facturas.
- Solo admite IVA y un cliente por factura. Para el resto, use la API.

La clave del emisor es permanente: no hay que generar una cada vez. Guárdela en un lugar seguro, porque la
página la olvida al cerrar la pestaña y la pedirá de nuevo al volver a entrar. Tenerla en el navegador sirve para
pruebas; en una plataforma pública debería guardarla cifrada el servidor de la plataforma, sin enviarla al
navegador.

### Capturas

Hechas con el simulador y datos ficticios.

**Listado de facturas**, con su estado y la respuesta de la AEAT:

![Listado de facturas con las columnas Estado y AEAT](docs/capturas/facturas.png)

**Factura emitida**, lista para imprimir, con sus rectificaciones:

![Factura con su código QR y la lista de rectificaciones](docs/capturas/ver-factura.png)

<details>
<summary><b>Nueva factura</b></summary>

![Formulario de una factura nueva con dos líneas y el resumen de importes](docs/capturas/nueva-factura.png)

</details>

<details>
<summary><b>Rectificar una factura</b>, limitado a lo que queda pendiente</summary>

![Formulario de una rectificativa con las rectificaciones ya hechas y lo pendiente en cada línea](docs/capturas/rectificar.png)

</details>

## Configuración

Todo se configura en `.env`. Las opciones están comentadas en `.env.example`.

| Variable | Para qué sirve |
|---|---|
| `OBLIGADO_NIF`, `OBLIGADO_NOMBRE_RAZON` | Primer emisor. Opcional: se pueden crear más con la API |
| `SIF_*` | Datos del sistema informático de facturación y de su productor |
| `SERIE_*` | Prefijos de las series |
| `ADMIN_API_KEY` | Clave de administración, de 32 caracteres como mínimo |
| `AEAT_ENTORNO` | `pruebas` o `produccion` |
| `AEAT_ENVIO` | `no`, `simulado` o `real` |
| `AEAT_CERT_PEM`, `AEAT_KEY_PEM`, `AEAT_KEY_PASSWORD` | Certificado, clave privada y su contraseña |
| `AEAT_CERT_SELLO` | `true` si es un certificado de sello |
| `ZONA_HORARIA` | Zona horaria de las fechas |
| `DATABASE_PATH`, `OUTPUT_DIR` | Base de datos y carpeta de los XML |

No publique `.env`, los certificados ni las claves privadas.

## Claves de acceso

Todos los endpoints de la API necesitan `Authorization: Bearer <clave>`. `/health` es público.

- **Clave de administración**: gestiona los emisores y sus claves. No puede emitir ni leer facturas.
- **Clave de emisor**: emite y lee solo las facturas de su NIF. Se crea una vez y **no caduca**: sirve hasta que
  se revoca.

La base de datos guarda la clave de emisor **hasheada** (SHA-256), nunca la clave completa. Con el hash se
comprueba que es válida, pero no se puede recuperar: por eso solo se muestra al crearla. Si la pierde o quiere
renovarla, cree otra, cambie a ella y revoque la anterior.

## Endpoints

Todos empiezan por `/api/v1/emisores`.

| Método | Ruta | Descripción |
|---|---|---|
| POST, GET | *(raíz)* | Crear / listar emisores |
| GET, PATCH | `/{nif}` | Ver, renombrar o desactivar un emisor. No se borran |
| PUT | `/{nif}/domicilio` | Domicilio fiscal que se imprime en las facturas |
| POST, GET | `/{nif}/claves` | Crear / listar claves del emisor |
| DELETE | `/{nif}/claves/{id}` | Revocar una clave |
| GET | `/{nif}/series` | Último número de cada serie y año |
| POST | `/{nif}/registros/alta` | Factura nueva, o su corrección (`subsanacion`) |
| POST | `/{nif}/registros/anulacion` | Anulación |
| POST | `/{nif}/registros/lote` | De 1 a 1000 registros en un XML, todos o ninguno. Cada uno lleva `tipo` |
| GET | `/{nif}/registros` | Listado. Admite filtros, como `?estado=rechazado` |
| GET | `/{nif}/registros/{id}` | Un registro |
| GET | `/{nif}/registros/{id}/xml` | XML generado |
| GET | `/{nif}/registros/{id}/qr` | Código QR en PNG |
| GET | `/{nif}/registros/{id}/documento` | Datos de impresión guardados con la factura |
| GET | `/{nif}/registros/{id}/rectificaciones` | Rectificativas y lo que queda por rectificar |
| GET, POST | `/{nif}/borradores` | Listar / guardar borradores |
| PUT, DELETE | `/{nif}/borradores/{id}` | Cambiar un borrador / quitarlo de la lista (se conserva en la base) |
| GET | `/{nif}/cola` | Registros pendientes, bloqueos y próximo envío |
| POST | `/{nif}/cola/reintentar` | Reanudar los envíos tras un bloqueo (clave de administración) |
| GET | `/{nif}/envios` | Mensajes enviados, con su CSV o su error |

| Código | Significado |
|---|---|
| `401`, `403` | Falta la clave, no es válida o no sirve para esa operación |
| `404` | No existe |
| `409` | La operación no encaja con lo ya registrado (referencia repetida, límite de rectificación...) |
| `422` | Datos no válidos. `errores[].codigo` es el código de la AEAT, o `LOCAL` si la regla es propia |
| `503` | Base de datos ocupada. No se ha emitido nada: repita la petición |

## Reglas de facturación

### Numeración

El servicio asigna `{prefijo}-{año}-{8 cifras}`, por ejemplo `LF-FF-2026-00000001`. Los números son consecutivos
dentro de cada emisor y serie, y **vuelven a empezar en 1 cada año**, según la fecha de expedición: después de
`LF-FF-2026-00000125` viene `LF-FF-2027-00000001`. La cadena de huellas no se reinicia: la primera factura del año
se encadena con la última del anterior. Una petición fallida no consume número.

| Variable | Prefijo por defecto | Tipos |
|---|---|---|
| `SERIE_FACTURAS` | `LF-FF` | `F1`, `F3` |
| `SERIE_TICKETS` | `LF-TT` | `F2` |
| `SERIE_RECT_FACTURAS` | `LF-RF` | `R1` a `R4` |
| `SERIE_RECT_TICKETS` | `LF-RT` | `R5` |

Los cuatro prefijos deben ser distintos. Un prefijo nuevo empieza en 1, así que conviene cambiarlos a
principio de año.

### Emisión

- Las facturas nuevas llevan la fecha de hoy. Si el servicio se prestó otro día, indíquelo en
  `fecha_operacion`. Las correcciones y anulaciones conservan la fecha original.
- Los totales se calculan si no se envían.
- Envíe siempre una `ref_externa` propia y única. Si la repite, la respuesta es `409` con el número ya
  asignado: así un reintento no emite dos veces la misma factura.
- Envíe `num_serie` solo para corregir (`subsanacion=true`) o anular.
- `documento` es un JSON propio y opcional, de hasta 200.000 caracteres, para volver a imprimir la factura
  (líneas, direcciones...). Se guarda con ella y no se envía a la AEAT.

### Rectificativas

- Deben indicar en `facturas_rectificadas` al menos una factura del mismo emisor, emitida con este servicio
  y no anulada.
- Por diferencias (`I`), no pueden devolver más de lo que queda, ni en total ni en cada tipo de IVA. Hay un
  margen de 5 céntimos por redondeos.
- Por sustitución (`S`), sus importes reemplazan a los anteriores.
- No hay límite si una rectificativa corrige varias facturas a la vez, porque no indica cuánto corresponde
  a cada una.

### Varios emisores

Cada emisor recibe su propio `NumeroInstalacion`. Si un usuario gestiona varios (por ejemplo, una gestoría),
créelos con la misma `cuenta`: se usa para calcular `IndicadorMultiplesOT`.

## Envío a la AEAT

`AEAT_ENVIO` indica qué hacer con los registros:

| Valor | Comportamiento |
|---|---|
| `no` | Se quedan en la cola como `pendiente`. Es el valor por defecto |
| `simulado` | Responde un simulador local. Rechaza las facturas nuevas cuya `ref_externa` empieza por `SIM-RECHAZO` y acepta con errores las que empiezan por `SIM-ERRORES` |
| `real` | Se envían a la AEAT, según `AEAT_ENTORNO`, con el certificado. Incluye los que ya estaban en la cola |

La API responde al emitir, antes de enviar. El resultado aparece después en el registro: `estado_envio`
(`pendiente`, `enviando`, `correcto`, `aceptado_con_errores` o `rechazado`), `codigo_error`, `descripcion_error`
y `csv`.

- **Cola**: hay una por emisor, en orden, con hasta 1000 registros por mensaje y respetando la espera que pide
  la AEAT.
- **Sin respuesta**: reintenta a los 1, 2, 4... minutos, hasta una vez por hora, con `Incidencia=S`.
- **Mensaje rechazado entero** (por ejemplo, por el certificado): la cola de ese emisor se bloquea y `bloqueo`
  dice el motivo. Corríjalo y llame a `cola/reintentar`.
- **Registro rechazado o aceptado con errores**: envíe la factura corregida con su `num_serie` y
  `subsanacion=true`.

> [!IMPORTANT]
> En `app/aeat.py`, las direcciones de producción están cambiadas a propósito para que este proyecto **no envíe
> nada al entorno real de la AEAT**.

### Entorno de pruebas de la AEAT

Se ha probado con facturas, tickets, sus rectificativas y una corrección. Necesita `AEAT_ENVIO=real`,
`AEAT_ENTORNO=pruebas`, un certificado y NIF que la AEAT pueda identificar: con los ficticios rechazará el
mensaje. El emisor debe ser el titular del certificado o alguien a quien represente.

Para convertir un certificado `.p12` o `.pfx`:

```sh
openssl pkcs12 -in cert.p12 -clcerts -nokeys -out cert.pem
openssl pkcs12 -in cert.p12 -nocerts -out key.pem
```

La contraseña que elija para `key.pem` va en `AEAT_KEY_PASSWORD`. Guarde estos ficheros fuera de la carpeta del
proyecto.

## Base de datos y ficheros

- La base SQLite (`data/librefactu.db`) guarda los emisores, la numeración y los registros. **Haga copias de
  seguridad** y no la borre después de enviar: la numeración empezaría de nuevo y la AEAT rechazaría las
  facturas por duplicadas.
- Cada emisor tiene una sola cadena de huellas, que continúa entre series y años.
- Cada petición que escribe usa su propia transacción. Las simultáneas esperan su turno, así que no se repiten
  números ni se rompe la cadena.
- Use una base distinta para el simulador, las pruebas y producción. El servicio no arranca si se mezclan.
- No borre los XML de `output/`: ya forman parte de la cadena.

## Estructura del código

| Ruta | Contenido |
|---|---|
| `app/main.py`, `app/models.py` | Endpoints y modelos |
| `app/auth.py`, `app/config.py` | Claves y configuración |
| `app/service.py`, `app/series.py` | Emisores, numeración, cadena y base de datos |
| `app/rules.py`, `app/nif.py` | Reglas de validación de la AEAT |
| `app/rectificaciones.py` | Límite de las rectificativas |
| `app/huella.py`, `app/xml_builder.py` | Huella y XML |
| `app/cola.py`, `app/aeat.py`, `app/simulador.py` | Cola, conexión con la AEAT y simulador |
| `app/web/` | Página web, sin compilación |
| `app/schemas/` | XSD oficiales. Solo cambia la importación de `xmldsig`, que apunta a una copia local |
| `tests/` | Pruebas automáticas |

## Limitaciones

- Solo funciona en modalidad VERI\*FACTU: no hay registro de eventos, firma XAdES ni envío por requerimiento.
- No admite `Representante`.
- No admite facturas emitidas por terceros o por el destinatario (`emitida_por`).
- No importa facturas emitidas con otros programas.

## Licencia

LIBRE\*FACTU se distribuye bajo la licencia **GNU Affero General Public License v3.0** (AGPL-3.0). El texto
completo está en [LICENSE](LICENSE).

Puede usarlo, estudiarlo, modificarlo y compartirlo. Si distribuye una versión modificada, o la ofrece a otras
personas a través de una red, debe poner a su disposición el código fuente con esta misma licencia.

Se ofrece **sin ninguna garantía**, en los términos de la licencia.
