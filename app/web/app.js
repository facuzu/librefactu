// Issuing page. Product lines stay in the browser: the API only takes tax totals.
// Amounts are BigInt cents, so that no binary rounding reaches an invoice.

const $ = (s) => document.querySelector(s);
const f = $("#f-factura").elements;

function el(etiqueta, props = {}, ...hijos) {
  const e = document.createElement(etiqueta);
  for (const [k, v] of Object.entries(props)) k in e ? (e[k] = v) : e.setAttribute(k, v);
  e.append(...hijos.filter((h) => h !== null && h !== undefined));
  return e;
}

// Each kind of operation fixes regime and VAT treatment, so that they cannot contradict each other
const TRATOS = {
  general: { nombre: "Venta con IVA", clave: "01", calif: "S1" },
  recargo: { nombre: "IVA y recargo de equivalencia", clave: "18", calif: "S1", recargo: true },
  alquiler: { nombre: "Alquiler de local de negocio", clave: "11", calif: "S1", tipos: ["21"] },
  caja: { nombre: "IVA, criterio de caja", clave: "07", calif: "S1", leyenda: "Régimen especial del criterio de caja." },
  isp: { nombre: "Inversión del sujeto pasivo", clave: "01", calif: "S2", leyenda: "Inversión del sujeto pasivo." },
  exenta: { nombre: "Exenta art. 20 (sanidad, enseñanza…)", clave: "01", exenta: "E1", leyenda: "Operación exenta: art. 20 Ley 37/1992 del IVA." },
  intra: { nombre: "Entrega a empresa de la UE", clave: "01", exenta: "E5", leyenda: "Entrega intracomunitaria exenta: art. 25 Ley 37/1992 del IVA." },
  exporta: { nombre: "Exportación", clave: "02", exenta: "E2", leyenda: "Exportación exenta: art. 21 Ley 37/1992 del IVA." },
  fuera: { nombre: "No sujeta: servicio a cliente extranjero", clave: "01", calif: "N2", leyenda: "Operación no sujeta por reglas de localización." },
  nosujeta: { nombre: "No sujeta (art. 7 y otros)", clave: "01", calif: "N1", leyenda: "Operación no sujeta al IVA." },
};
const TIPOS = ["21", "10", "4", "0"];
const RECARGOS = { 21: "5.2", 10: "1.4", 4: "0.5", 0: "0.26" };

// --- Numbers ------------------------------------------------------------------------------

function entero(texto, decimales) { // "12.5", 4 -> 125000n; null if it is not a valid number
  const m = /^(-?)(\d*)(?:\.(\d*))?$/.exec(String(texto).trim());
  if (!m || !(m[2] || m[3]) || (m[3] || "").length > decimales) return null;
  const n = BigInt((m[2] || "0") + (m[3] || "").padEnd(decimales, "0"));
  return m[1] ? -n : n;
}
function dividir(n, d) { // half away from zero
  const a = n < 0n ? -n : n, r = (a + d / 2n) / d;
  return n < 0n ? -r : r;
}
const texto2 = (c) => (c < 0n ? "-" : "") + String(c < 0n ? -c : c).padStart(3, "0").replace(/(..)$/, ".$1");
const euros = (c) => {
  const [e, d] = texto2(c).split(".");
  return `${e.replace(/\B(?=(\d{3})+$)/g, ".")},${d} €`;
};
const porcentaje = (base, tipo) => dividir(base * entero(tipo, 2), 10000n);
const coma = (t) => String(t).replace(".", ",");

// --- API ----------------------------------------------------------------------------------

const sesion = {
  get nif() { return sessionStorage.vfNif; },
  get clave() { return sessionStorage.vfClave; },
};
class ErrorApi extends Error {
  constructor(mensajes, estado) { super(mensajes.join(" ")); this.mensajes = mensajes; this.estado = estado; }
}
async function api(ruta, { clave = sesion.clave, cuerpo, metodo, tipo = "json" } = {}) {
  let r;
  try {
    r = await fetch(`/api/v1/emisores/${ruta}`, {
      method: metodo || (cuerpo ? "POST" : "GET"),
      headers: { Authorization: `Bearer ${clave}`, ...(cuerpo && { "Content-Type": "application/json" }) },
      body: cuerpo && JSON.stringify(cuerpo),
    });
  } catch {
    throw new ErrorApi(["No hay conexión con el servicio. Puede volver a intentarlo: la referencia evita que se emita dos veces."], 0);
  }
  if (r.ok) return r[tipo]();
  const x = await r.json().catch(() => ({}));
  const lista = x.errores?.map((e) => `${e.mensaje} [${e.codigo}, ${e.campo}]`)
    ?? (Array.isArray(x.detail) ? x.detail.map((e) => `${e.msg} [${e.loc.slice(1).join(".")}]`) : [x.detail || `Error ${r.status}`]);
  throw new ErrorApi(lista, r.status);
}
const registros = (resto = "", op) => api(`${encodeURIComponent(sesion.nif)}/registros${resto}`, op);

function mostrarError(donde, e) {
  if (!(e instanceof ErrorApi)) console.error(e);
  const m = e.mensajes ?? [e.message];
  donde.replaceChildren(m.length > 1 ? el("ul", {}, ...m.map((x) => el("li", {}, x))) : m[0]);
}
function preguntar(titulo, texto, boton) {
  const d = $("#dialogo");
  d.querySelector("h2").textContent = titulo;
  d.querySelector("p").textContent = texto;
  d.querySelector("[value=si]").textContent = boton;
  d.returnValue = "no";
  d.showModal();
  return new Promise((ok) => d.addEventListener("close", () => ok(d.returnValue === "si"), { once: true }));
}

// --- Draft --------------------------------------------------------------------------------

let borrador, cola = { modo: "no" }, facturas = [];
const hoy = () => new Intl.DateTimeFormat("sv-SE", { timeZone: "Europe/Madrid" }).format(new Date());
const aIso = (d) => d.split("-").reverse().join("-");
const nuevaRef = () => `web-${crypto.getRandomValues(new Uint32Array(3)).join("-")}`;
const vacia = () => ({ concepto: "", cantidad: "1", precio: "", descuento: "", trato: "general", tipo: "21", conIva: true });

function limpiar() {
  $("#f-factura").reset();
  // corrige: number and date of the invoice being corrected. original: data of the rectified one
  borrador = { lineas: [vacia()], ref: nuevaRef(), corrige: null, original: null, referencias: null, id: null };
  $("#errores").replaceChildren();
  $("#guardado").textContent = "";
  llenarOriginales();
  pintarFormulario();
}

const clase = () => f.clase.value;
const tipoFactura = () => {
  if (borrador.corrige) return borrador.corrige.tipo;
  if (clase() !== "R") return clase();
  return ["F2", "R5"].includes(borrador.original?.tipo) ? "R5" : f.motivo.value;
};
const conCliente = () => !["F2", "R5"].includes(tipoFactura());

function pintarFormulario() {
  const c = borrador.corrige, esR = clase() === "R";
  $("#titulo").textContent = c ? `Corregir ${c.num}` : esR ? "Nueva rectificativa" : clase() === "F2" ? "Nuevo ticket" : "Nueva factura";
  $("#emitir").textContent = c ? "Enviar corrección" : esR ? "Emitir rectificativa" : clase() === "F2" ? "Emitir ticket" : "Emitir factura";
  $("#clases").disabled = !!c;
  $("#l-original").hidden = !!c;
  f.fecha.value = c ? c.fecha : hoy();
  document.querySelectorAll(".solo-r").forEach((x) => (x.hidden = !esR));
  document.querySelectorAll(".solo-rf").forEach((x) => (x.hidden = !conCliente()));
  f.motivo.disabled = f.metodo.disabled = !!c;
  $("#s-cliente").hidden = !conCliente();
  $("#l-pais").hidden = ["nif", "02"].includes(f.cliente_tipo.value);
  $("#lineas").replaceChildren(...borrador.lineas.map(pintarLinea));
  pintarPrevias();
  calcular();
}

function pintarLinea(l, i) {
  const campo = (nombre, clave, extra = {}) => el("label", {}, nombre, el("input", {
    type: "number", step: "any", value: l[clave], oninput: (e) => { l[clave] = e.target.value; calcular(); }, ...extra }));
  const t = TRATOS[l.trato];
  const elegir = (clave, opciones) => el("select", {
    onchange: (e) => {
      l[clave] = e.target.value;
      const tipos = TRATOS[l.trato].tipos;
      if (tipos && !tipos.includes(l.tipo)) l.tipo = tipos[0];
      pintarFormulario();
    } }, ...opciones.map(([v, n]) => el("option", { value: v, selected: v === l[clave] }, n)));
  const precio = el("div", { className: "precio" }, el("label", { htmlFor: `precio-${i}` }, "Precio"), el("div", { className: "junto" },
    el("input", { id: `precio-${i}`, type: "number", step: "any", value: l.precio, oninput: (e) => { l.precio = e.target.value; calcular(); } }),
    t.calif === "S1" ? el("select", { ariaLabel: `Precio de la línea ${i + 1}: con o sin IVA`, onchange: (e) => { l.conIva = e.target.value === "con"; calcular(); } },
      el("option", { value: "con", selected: l.conIva }, "con IVA"), el("option", { value: "sin", selected: !l.conIva }, "sin IVA")) : null));
  return el("div", { className: "linea" },
    el("label", { className: "concepto" }, "Concepto", el("input", { value: l.concepto, maxLength: 250, oninput: (e) => (l.concepto = e.target.value) })),
    el("button", { type: "button", className: "enlace quitar", disabled: borrador.lineas.length === 1, ariaLabel: `Quitar línea ${i + 1}`,
      onclick: () => { borrador.lineas.splice(i, 1); pintarFormulario(); } }, "Quitar"),
    campo("Cantidad", "cantidad"), precio, campo("Dto. %", "descuento", { min: 0, max: 100 }),
    el("label", { className: "trato" }, "Operación", elegir("trato", Object.entries(TRATOS).map(([k, v]) => [k, v.nombre]))),
    t.calif === "S1" ? el("label", { className: "iva" }, "IVA", elegir("tipo", (t.tipos ?? TIPOS).map((x) => [x, `${x} %`]))) : el("span"),
    el("output", { className: "importe", title: "Importe con IVA" }),
    l.maximo && limitada() ? el("p", { className: "nota limite" },
      `Pendiente de rectificar: ${coma(l.maximo.cantidad.replace("-", ""))} × ${coma(l.maximo.precio)} €`) : null);
}

/** Amount of the line as typed: with or without VAT, depending on its selector. */
function importeLinea(l) {
  const q = entero(l.cantidad, 3), p = entero(l.precio, 4), d = entero(l.descuento || "0", 2);
  if (q === null || p === null || d === null || d < 0n || d > 10000n) return null;
  return dividir(q * p * (10000n - d), 1000000000n);
}

const tipoIva = (l) => (TRATOS[l.trato].calif === "S1" ? l.tipo : null);
const tipoRecargo = (l) => (TRATOS[l.trato].recargo ? RECARGOS[l.tipo] : null);
/** These two take VAT and surcharge out of an amount in any unit, or add them. */
const factor = (l) => 10000n + entero(tipoIva(l) ?? "0", 2) + entero(tipoRecargo(l) ?? "0", 2);
const sinIva = (n, l) => dividir(n * 10000n, factor(l));
const masIva = (n, l) => dividir(n * factor(l), 10000n);

/** Splits the sum of some lines of the same rate. With VAT included the total is what was typed, to the cent. */
function repartir(suma, l, conIva) {
  const base = conIva ? sinIva(suma, l) : suma;
  const recargo = tipoRecargo(l) ? porcentaje(base, tipoRecargo(l)) : 0n;
  const cuota = tipoIva(l) === null ? 0n : conIva ? suma - base - recargo : porcentaje(base, tipoIva(l));
  return { base, cuota, recargo };
}

const abs = (n) => (n < 0n ? -n : n);
/** Rounding line by line can miss the real sum by some cents: the largest line takes them. */
function cuadrar(x, campo, suma) {
  const mayor = x.reduce((a, b) => (abs(b[campo]) > abs(a[campo]) ? b : a));
  mayor[campo] += suma - x.reduce((s, y) => s + y[campo], 0n);
}

/** Groups lines by treatment and rate, as AEAT expects. Within a group, lines priced with and without
 * VAT are worked out apart, so that both kinds add up to what was typed. */
function totales(lineas) {
  const grupos = new Map(), detalle = new Map();
  for (const l of lineas) {
    if (importeLinea(l) === null) continue;
    const k = `${l.trato}|${tipoIva(l)}`;
    const g = grupos.get(k) ?? grupos.set(k, { trato: l.trato, tipo: tipoIva(l), tipoRecargo: tipoRecargo(l), base: 0n, cuota: 0n, recargo: 0n, lineas: [] }).get(k);
    g.lineas.push(l);
  }
  for (const g of grupos.values()) for (const conIva of [false, true]) {
    const suyas = g.lineas.filter((l) => l.conIva === conIva);
    if (!suyas.length) continue;
    const p = repartir(suyas.reduce((s, l) => s + importeLinea(l), 0n), suyas[0], conIva);
    for (const k of ["base", "cuota", "recargo"]) g[k] += p[k];
    const x = suyas.map((l) => {
      const i = importeLinea(l);
      return { l, base: conIva ? sinIva(i, l) : i, total: conIva ? i : masIva(i, l) };
    });
    cuadrar(x, "base", p.base);
    cuadrar(x, "total", p.base + p.cuota + p.recargo);
    x.forEach((y) => detalle.set(y.l, y));
  }
  let base = 0n, cuota = 0n;
  for (const g of grupos.values()) {
    base += g.base;
    cuota += g.cuota + g.recargo;
  }
  return { grupos: [...grupos.values()], detalle, base, cuota, total: base + cuota };
}

function filasTotales(t, irpf) {
  const fila = (a, b, c = "") => el("tr", { className: c }, el("td", {}, a), el("td", { className: "num" }, euros(b)));
  const filas = [fila("Base", t.base)];
  for (const g of t.grupos) {
    if (g.tipo !== null) filas.push(fila(`IVA ${g.tipo} % de ${euros(g.base)}`, g.cuota));
    if (g.tipoRecargo) filas.push(fila(`Recargo ${coma(g.tipoRecargo)} %`, g.recargo));
  }
  filas.push(fila("Total", t.total, "total"));
  if (irpf !== "0") {
    const r = porcentaje(t.base, irpf);
    filas.push(fila(`Retención IRPF ${irpf} %`, -r), fila("A pagar", t.total - r));
  }
  return filas;
}

function calcular() {
  const t = totales(borrador.lineas);
  document.querySelectorAll("#lineas output").forEach((o, i) => {
    const x = t.detalle.get(borrador.lineas[i]);
    o.textContent = x ? euros(x.total) : "–";
    o.parentElement.querySelector(".limite")?.classList.toggle("pasado", lineaPasada(borrador.lineas[i]));
  });
  $("#tabla-resumen tbody").replaceChildren(...filasTotales(t, f.irpf.value));
  const nota = $("#nota-pendiente"), q = limitada() ? quedara(t) : null;
  nota.hidden = !q;
  if (q) nota.textContent = `Quedaban ${euros(q.antes)} por rectificar. ${q.pasado ? "Esta rectificativa se pasa del límite." : `Después quedarán ${euros(q.despues)}.`}`;
  nota.classList.toggle("pasado", !!q?.pasado);
  $("#nota-irpf").hidden = f.irpf.value === "0";
  $("#json").textContent = JSON.stringify(peticion(), null, 2);
}

function peticion() {
  const t = totales(borrador.lineas), tipo = tipoFactura(), c = borrador.corrige;
  const p = { ref_externa: borrador.ref, fecha_expedicion: c ? c.fecha : hoy(), tipo_factura: tipo, descripcion_operacion: f.descripcion.value };
  if (c) Object.assign(p, { num_serie: c.num, subsanacion: true });
  if (!p.ref_externa) delete p.ref_externa;
  if (f.fecha_operacion.value && f.fecha_operacion.value !== p.fecha_expedicion) p.fecha_operacion = f.fecha_operacion.value;
  if (clase() === "R") {
    p.tipo_rectificativa = f.metodo.value;
    p.facturas_rectificadas = borrador.referencias ?? [];
    if (f.metodo.value === "S" && borrador.original?.importe) p.importe_rectificacion = borrador.original.importe;
  }
  if (conCliente()) {
    const cliente = { nombre_razon: f.cliente_nombre.value }, id = f.cliente_id.value.replace(/[\s-]/g, "").toUpperCase();
    if (f.cliente_tipo.value === "nif") cliente.nif = id;
    else {
      cliente.id_otro = { id_type: f.cliente_tipo.value, id: f.cliente_tipo.value === "02" ? id : f.cliente_id.value.trim() };
      if (f.cliente_tipo.value !== "02") cliente.id_otro.codigo_pais = f.cliente_pais.value.trim().toUpperCase();
    }
    p.destinatarios = [cliente];
  }
  p.desglose = t.grupos.map((g) => {
    const x = TRATOS[g.trato], d = { clave_regimen: x.clave };
    if (x.exenta) d.operacion_exenta = x.exenta; else d.calificacion_operacion = x.calif;
    d.base_imponible = texto2(g.base);
    if (x.calif === "S1") Object.assign(d, { tipo_impositivo: g.tipo, cuota_repercutida: texto2(g.cuota) });
    if (x.calif === "S2") Object.assign(d, { tipo_impositivo: "0", cuota_repercutida: "0.00" });
    if (g.tipoRecargo) Object.assign(d, { tipo_recargo_equivalencia: g.tipoRecargo, cuota_recargo_equivalencia: texto2(g.recargo) });
    return d;
  });
  return p;
}

function revisar() {
  const m = [];
  if (!f.descripcion.value.trim()) m.push("Falta la descripción general.");
  if (clase() === "R" && !borrador.referencias?.length) m.push("Elija la factura original.");
  if (conCliente()) {
    if (!f.cliente_nombre.value.trim()) m.push("Falta el nombre del cliente.");
    if (!f.cliente_id.value.trim()) m.push("Falta el número de identificación del cliente.");
    if (!$("#l-pais").hidden && !/^[a-z]{2}$/i.test(f.cliente_pais.value.trim())) m.push("Indique el país del cliente con dos letras.");
  }
  borrador.lineas.forEach((l, i) => {
    if (!l.concepto.trim()) m.push(`Línea ${i + 1}: falta el concepto.`);
    if (importeLinea(l) === null) m.push(`Línea ${i + 1}: revise cantidad (3 decimales), precio (4) y descuento (0 a 100).`);
  });
  if (limitada()) {
    borrador.lineas.forEach((l, i) => { if (lineaPasada(l)) m.push(`Línea ${i + 1}: supera lo que queda por rectificar.`); });
    if (!m.length && quedara(totales(borrador.lineas)).pasado) m.push("Supera lo que queda por rectificar, en total o en algún tipo de IVA.");
  }
  return m;
}

async function emitir(ev) {
  ev.preventDefault();
  $("#errores").replaceChildren();
  const fallos = revisar();
  if (fallos.length) return mostrarError($("#errores"), new ErrorApi(fallos));
  const cuerpo = peticion();
  const boton = $("#emitir");
  boton.disabled = true;
  try {
    if (!(await exigirDomicilio())) throw new Error("Falta su domicilio fiscal, que debe aparecer en la factura.");
    if (cola.modo === "real" && !(await preguntar("¿Emitir?", "Se enviará a la AEAT y no se podrá borrar.", "Emitir"))) return;
    const doc = {
      irpf: f.irpf.value, emisorNombre: emisor.nombre_razon, emisorDireccion: direccionEmisor(), operacion: cuerpo.fecha_operacion, descripcion: cuerpo.descripcion_operacion, referencias: cuerpo.facturas_rectificadas,
      metodo: cuerpo.tipo_rectificativa, lineas: borrador.lineas.map(({ maximo, ...l }) => l),
      cliente: conCliente() ? { nombre: f.cliente_nombre.value, id: f.cliente_id.value.toUpperCase(), direccion: f.cliente_direccion.value } : null,
    };
    const r = await registros("/alta", { cuerpo: { ...cuerpo, documento: doc } });
    // The invoice is already issued: failing to remove its draft must not look like an error. If it
    // stays, its reference prevents issuing it twice
    if (borrador.id) await borradores(`/${borrador.id}`, { metodo: "DELETE", tipo: "text" }).catch(console.warn);
    limpiar();
    await verDocumento({ ...doc, ...identidad(r) });
  } catch (e) {
    mostrarError($("#errores"), e);
  } finally {
    boton.disabled = false;
  }
}

// --- Reading back an issued invoice -----------------------------------------------------------

const EDITABLES = new Set(["IDVersion", "IDFactura", "RefExterna", "NombreRazonEmisor", "Subsanacion", "RechazoPrevio", "TipoFactura",
  "TipoRectificativa", "FacturasRectificadas", "ImporteRectificacion", "FechaOperacion", "DescripcionOperacion", "Macrodato",
  "Destinatarios", "Desglose", "CuotaTotal", "ImporteTotal", "Encadenamiento", "SistemaInformatico", "FechaHoraHusoGenRegistro", "TipoHuella", "Huella"]);

async function leer(registro) {
  const xml = new DOMParser().parseFromString(await registros(`/${registro.id}/xml`, { tipo: "text" }), "text/xml");
  const hijo = (n, ...ruta) => ruta.reduce((x, r) => x && [...x.children].find((c) => c.localName === r), n);
  const valor = (n, ...ruta) => hijo(n, ...ruta)?.textContent ?? null;
  // A batch file holds several records
  const nodo = [...xml.getElementsByTagNameNS("*", "RegistroAlta")].find((n) => valor(n, "Huella") === registro.huella);
  if (!nodo) throw new Error("No se encuentra la factura en su XML.");
  const nodos = (g) => [...(hijo(nodo, g)?.children ?? [])];
  const x = {
    tipo: valor(nodo, "TipoFactura"), metodo: valor(nodo, "TipoRectificativa"), descripcion: valor(nodo, "DescripcionOperacion"),
    ref: valor(nodo, "RefExterna"), operacion: valor(nodo, "FechaOperacion"),
    raros: [...nodo.children].map((c) => c.localName).filter((c) => !EDITABLES.has(c)),
    referencias: nodos("FacturasRectificadas").map((r) => ({ num_serie: valor(r, "NumSerieFactura"), fecha_expedicion: aIso(valor(r, "FechaExpedicionFactura")) })),
    importe: null, cliente: null,
  };
  const i = hijo(nodo, "ImporteRectificacion");
  if (i) x.importe = importe(valor(i, "BaseRectificada"), valor(i, "CuotaRectificada"), valor(i, "CuotaRecargoRectificado"));
  const clientes = nodos("Destinatarios");
  if (clientes.length > 1) x.raros.push("varios destinatarios");
  if (clientes[0]) {
    const o = hijo(clientes[0], "IDOtro");
    x.cliente = { nombre: valor(clientes[0], "NombreRazon"), tipo: o ? valor(o, "IDType") : "nif",
      id: o ? valor(o, "ID") : valor(clientes[0], "NIF"), pais: (o && valor(o, "CodigoPais")) || "" };
    if (x.cliente.tipo === "07") x.raros.push("cliente no censado");
  }
  const importes = [];
  x.lineas = nodos("Desglose").map((d) => {
    const g = { impuesto: valor(d, "Impuesto") ?? "01", clave: valor(d, "ClaveRegimen"), calif: valor(d, "CalificacionOperacion"),
      exenta: valor(d, "OperacionExenta"), tipo: valor(d, "TipoImpositivo"), tipoRecargo: valor(d, "TipoRecargoEquivalencia"),
      base: entero(valor(d, "BaseImponibleOimporteNoSujeto"), 2), cuota: entero(valor(d, "CuotaRepercutida") ?? "0", 2),
      recargo: entero(valor(d, "CuotaRecargoEquivalencia") ?? "0", 2) };
    importes.push({ base: g.base, cuota: g.cuota, recargo: g.recargo });
    const { trato, l } = lineaDeGrupo(g, x.descripcion);
    if (!trato || valor(d, "BaseImponibleACoste")) x.raros.push(`régimen ${g.clave}`);
    return l;
  });
  x.desglose = nodos("Desglose").map((d, n) => ({ ...importes[n], tipo: valor(d, "TipoImpositivo"), leyenda: TRATOS[x.lineas[n].trato].leyenda,
    impuesto: { "02": "IPSI", "03": "IGIC", "05": "Otros" }[valor(d, "Impuesto")] ?? "IVA" }));
  x.clientes = clientes.map((c) => ({ nombre: valor(c, "NombreRazon"), id: valor(c, "NIF") ?? valor(c, "IDOtro", "ID") }));
  // If its document was stored, use its product lines instead of one line per tax group
  const doc = await documentoDe(registro);
  if (doc) {
    x.lineas = doc.lineas;
    x.irpf = doc.irpf;
    if (x.cliente) x.cliente.direccion = doc.cliente?.direccion;
  }
  if (x.raros.length) x.error = `Este formulario no admite algunos datos de la factura (${[...new Set(x.raros)].join(", ")}). Use la API.`;
  return x;
}
/** One line for a whole tax group, or null in `trato` if the form has no such operation. */
function lineaDeGrupo(g, concepto) {
  const tipo = String(Number(g.tipo ?? 21)), T = g.base + g.cuota + g.recargo;
  const trato = Object.keys(TRATOS).find((k) => {
    const t = TRATOS[k];
    return g.impuesto === "01" && t.clave === g.clave && t.calif === (g.calif ?? undefined) && t.exenta === (g.exenta ?? undefined)
      && (g.calif !== "S1" || (t.tipos ?? TIPOS).includes(tipo))
      && (t.recargo ? g.tipoRecargo !== null && Number(g.tipoRecargo) === Number(RECARGOS[tipo]) : g.tipoRecargo === null);
  });
  const l = { ...vacia(), concepto: concepto.slice(0, 250), trato: trato ?? "general", tipo: g.calif === "S1" ? tipo : "21", conIva: false };
  // VAT worked out from the base can miss by a cent if the prices had it included. Then start from the
  // total, which is always exact
  const y = repartir(g.base, l, false);
  l.conIva = y.cuota !== g.cuota || y.recargo !== g.recargo;
  const p = l.conIva ? T : g.base;
  return { trato, l: { ...l, cantidad: p < 0n ? "-1" : "1", precio: texto2(abs(p)) } };
}

const importe = (b, c, r) => ({ base_rectificada: b, cuota_rectificada: c, ...(r && { cuota_recargo_rectificado: r }) });

function ponerCliente(c) {
  f.cliente_nombre.value = c?.nombre ?? "";
  f.cliente_tipo.value = c?.tipo ?? "nif";
  f.cliente_id.value = c?.id ?? "";
  f.cliente_pais.value = c?.pais ?? "";
  f.cliente_direccion.value = c?.direccion ?? "";
}

/** By differences the refund starts as all that is left, in negative; by substitution, as it was. */
function lineasOriginal() {
  const invertir = f.metodo.value === "I";
  borrador.lineas = borrador.original.lineas.map((l) => ({ ...l,
    cantidad: !invertir ? l.cantidad : l.cantidad.startsWith("-") ? l.cantidad.slice(1) : `-${l.cantidad}` }));
}

let turnoOriginal = 0;
async function elegirOriginal(clave) {
  const turno = ++turnoOriginal;
  const fac = facturas.find((x) => x.clave === clave);
  borrador.original = borrador.referencias = null;
  $("#errores").replaceChildren();
  if (!fac) return pintarFormulario();
  try {
    const { x, original } = await originalPendiente(fac);
    if (turno !== turnoOriginal) return; // another one was chosen meanwhile
    borrador.original = original;
    borrador.referencias = [{ num_serie: fac.num, fecha_expedicion: aIso(fac.fecha) }];
    f.descripcion.value = `Rectificación de ${fac.num}`;
    f.irpf.value = x.irpf ?? "0";
    ponerCliente(x.cliente);
    lineasOriginal();
  } catch (e) {
    if (turno !== turnoOriginal) return;
    f.original.value = "";
    mostrarError($("#errores"), e);
  }
  pintarFormulario();
}

async function rectificar(fac) {
  await originalPendiente(fac); // nothing left, or not supported: say so before leaving the page
  limpiar();
  f.clase.value = "R";
  f.original.value = fac.clave;
  ver("nueva");
  await elegirOriginal(fac.clave);
}

async function corregir(fac) {
  const x = await leer(fac.alta);
  if (x.error) throw new Error(x.error);
  limpiar();
  borrador.corrige = { num: fac.num, fecha: aIso(fac.fecha), tipo: x.tipo };
  borrador.ref = x.ref;
  borrador.lineas = x.lineas;
  f.irpf.value = x.irpf ?? "0";
  f.clase.value = x.tipo.startsWith("R") ? "R" : x.tipo;
  if (x.metodo) {
    if (x.tipo !== "R5") f.motivo.value = x.tipo;
    f.metodo.value = x.metodo;
    borrador.referencias = x.referencias;
    borrador.original = { tipo: x.tipo, importe: x.importe };
    await actualizarPendiente(borrador, fac.num);
  }
  f.descripcion.value = x.descripcion;
  f.fecha_operacion.value = x.operacion ? aIso(x.operacion) : "";
  ponerCliente(x.cliente);
  pintarFormulario();
  ver("nueva");
}

/** Limits of a corrective invoice that is being corrected, or was saved as a draft. */
async function actualizarPendiente(este, excluir) {
  const [ref, ...mas] = este.referencias ?? [];
  const fac = ref && !mas.length && facturas.find((x) => x.num === ref.num_serie && aIso(x.fecha) === ref.fecha_expedicion);
  if (!fac?.alta || !este.original) return;
  Object.assign(este.original, { id: fac.alta.id, total: fac.alta.importe_total, pendiente: await verPendiente(fac.alta.id, excluir) });
}

async function anular(fac) {
  if (!(await preguntar(`¿Anular ${fac.num}?`, "Solo para facturas emitidas por error, sin venta real. Para devolver dinero a un cliente, use Rectificar.", "Anular"))) return;
  await registros("/anulacion", { cuerpo: { num_serie: fac.num, fecha_expedicion: aIso(fac.fecha) } });
  await cargar();
}

// --- What is left to correct -----------------------------------------------------------------

const MARGEN = 5n; // cents, as the server: rounding of partial refunds
const verPendiente = (id, excluir) => registros(`/${id}/rectificaciones${excluir ? `?excluir=${encodeURIComponent(excluir)}` : ""}`);
const gruposDe = (r) => r.desglose.map((d) => ({ impuesto: d.impuesto, clave: d.clave_regimen, calif: d.calificacion_operacion, exenta: d.operacion_exenta,
  tipo: d.tipo_impositivo, tipoRecargo: d.tipo_recargo_equivalencia, base: entero(d.base_imponible, 2), cuota: entero(d.cuota_repercutida, 2),
  recargo: entero(d.cuota_recargo_equivalencia, 2) }));
const casiCero = (n) => abs(n) <= MARGEN;
const sinCeros = (n, decimales) => {
  const t = String(abs(n)).padStart(decimales + 1, "0");
  return `${n < 0n ? "-" : ""}${t.slice(0, -decimales)}.${t.slice(-decimales)}`.replace(/\.?0+$/, "");
};

/** Product lines not yet given back; null if the earlier corrections cannot be matched to lines. */
async function lineasPendientes(lineas, r) {
  const quedan = lineas.map((l) => ({ l, cantidad: entero(l.cantidad, 3), importe: importeLinea(l), entera: true }));
  for (const x of r.rectificativas) {
    const doc = x.metodo === "I" && !x.compartida && await documentoDe(x.registro);
    if (!doc) return null;
    for (const m of doc.lineas) {
      const q = quedan[m.origen];
      if (!q || ["trato", "tipo", "conIva"].some((k) => q.l[k] !== m[k])) return null;
      q.cantidad += entero(m.cantidad, 3);
      q.importe += importeLinea(m);
      if (Number(m.precio) !== Number(q.l.precio) || Number(m.descuento) !== Number(q.l.descuento)) q.entera = false;
    }
  }
  const salida = quedan.map(({ l, cantidad, importe: i, entera }, origen) => {
    if (i === 0n) return null;
    // Units if whole units were given back; an amount if the price was changed
    if (entera && cantidad !== 0n) return { ...l, origen, cantidad: sinCeros(cantidad, 3) };
    return { ...l, origen, cantidad: i < 0n ? "-1" : "1", precio: texto2(abs(i)), descuento: "" };
  }).filter(Boolean);
  // The server has the last word on what is left
  const mios = new Map(totales(salida).grupos.map((g) => [`${TRATOS[g.trato].clave}|${TRATOS[g.trato].calif ?? TRATOS[g.trato].exenta}|${g.tipo === null ? "" : Number(g.tipo)}`, g]));
  for (const g of gruposDe(r)) {
    const k = `${g.clave}|${g.calif ?? g.exenta}|${g.calif === "S1" ? Number(g.tipo) : ""}`, m = mios.get(k) ?? { base: 0n, cuota: 0n };
    if (!casiCero(g.base - m.base) || !casiCero(g.cuota - m.cuota)) return null;
    mios.delete(k);
  }
  return mios.size ? null : salida;
}

/** Loads what is left of an invoice into the draft as the starting point of a corrective one. */
async function originalPendiente(fac) {
  const [x, r] = await Promise.all([leer(fac.alta), verPendiente(fac.alta.id)]);
  if (r.agotada) throw new Error(`${fac.num} ya está rectificada por completo (${r.rectificativas.map((y) => y.registro.num_serie).join(", ")}).`);
  if (x.error) throw new Error(x.error);
  let lineas = !r.rectificativas.length || r.compartida ? x.lineas.map((l, origen) => ({ ...l, origen })) : await lineasPendientes(x.lineas, r);
  const g = gruposDe(r), suma = (k) => g.reduce((s, y) => s + y[k], 0n);
  if (!lineas) {
    const y = g.filter((z) => !(casiCero(z.base) && casiCero(z.cuota))).map((z) => lineaDeGrupo(z, x.descripcion));
    if (y.some((z) => !z.trato)) throw new Error("Este formulario no admite el régimen de lo que queda por rectificar. Use la API.");
    lineas = y.map((z) => z.l); // no `origen`: they are not lines of the invoice
  }
  lineas = lineas.map((l) => ({ ...l, maximo: { cantidad: l.cantidad, precio: l.precio, importe: texto2(importeLinea(l)) } }));
  return { x, original: { tipo: x.tipo, id: fac.alta.id, total: fac.alta.importe_total, lineas, pendiente: r,
    importe: importe(texto2(suma("base")), texto2(suma("cuota")), suma("recargo") ? texto2(suma("recargo")) : null) } };
}

const limitada = () => clase() === "R" && f.metodo.value === "I" && borrador.original?.pendiente && !borrador.original.pendiente.compartida;
/** True if the line gives back more than is left of it. */
function lineaPasada(l) {
  if (!l.maximo || !limitada()) return false;
  const i = importeLinea(l), m = entero(l.maximo.importe, 2);
  return i !== null && i * m < 0n && abs(i) > abs(m);
}
/** What would be left after this corrective invoice, and whether that is too much. */
function quedara(t) {
  const { pendiente: r, total } = borrador.original, s = total.startsWith("-") ? -1n : 1n, antes = entero(r.total_pendiente, 2);
  const mal = (a, b) => s * b < -MARGEN && s * b < s * a;
  let pasado = mal(antes, antes + t.total);
  const g = gruposDe(r);
  for (const m of t.grupos) {
    const x = TRATOS[m.trato];
    const p = g.find((y) => y.impuesto === "01" && y.clave === x.clave && y.calif === (x.calif ?? null) && y.exenta === (x.exenta ?? null)
      && (m.tipo === null || Number(y.tipo) === Number(m.tipo))) ?? { base: 0n };
    pasado ||= mal(p.base, p.base + m.base);
  }
  return { antes, despues: antes + t.total, pasado };
}

// --- List ---------------------------------------------------------------------------------

const ESTADOS = {
  pendiente: ["Pendiente de enviar", ""], enviando: ["Enviando", ""], correcto: ["Aceptada", "bien"],
  aceptado_con_errores: ["Aceptada con errores", "ojo"], rechazado: ["Rechazada", "mal"],
};
const nombreTipo = (t) => (t === "F2" ? "Ticket" : t.startsWith("R") ? "Rectificativa" : "Factura");

async function cargar() {
  const todos = [];
  for (let desde = 0; ;) {
    const x = await registros(`?limite=1000&desde_id=${desde}`);
    todos.push(...x);
    if (x.length < 1000) break;
    desde = x.at(-1).id;
  }
  const mapa = new Map();
  for (const r of todos) { // in order: the last record of each invoice is the one in force
    const clave = `${r.num_serie}|${r.fecha_expedicion}`;
    const x = mapa.get(clave) ?? mapa.set(clave, { clave, num: r.num_serie, fecha: r.fecha_expedicion }).get(clave);
    x.ultimo = r;
    if (r.tipo === "alta") { x.alta = r; x.anulada = false; } else if (r.estado_envio !== "rechazado") x.anulada = true;
  }
  facturas = [...mapa.values()].reverse();
  for (const x of facturas) x.rectificada = [];
  for (const x of [...facturas].reverse()) {
    if (!x.alta || x.anulada) continue;
    for (const o of x.alta.rectifica) mapa.get(`${o.num_serie}|${o.fecha_expedicion}`)?.rectificada.push(x.num);
  }
  llenarOriginales();
  let salud;
  [cola, salud] = await Promise.all([api(`${encodeURIComponent(sesion.nif)}/cola`), fetch("/health").then((r) => r.json())]);
  pintarLista();
  const [texto, tono] = { no: ["Sin envío a la AEAT", ""], simulado: ["AEAT simulada", "ojo"],
    real: [salud.entorno === "produccion" ? "AEAT: producción" : "AEAT: pruebas", "bien"] }[cola.modo];
  $("#modo").textContent = texto;
  $("#modo").className = `chip ${tono}`;
  $("#bloqueo").hidden = !cola.bloqueo;
  $("#bloqueo").textContent = `Envíos detenidos por la AEAT: ${cola.bloqueo}`;
}

function llenarOriginales() {
  const elegida = f.original.value;
  f.original.replaceChildren(el("option", { value: "" }, "Elija una factura…"), ...facturas.filter((x) => x.alta && !x.anulada)
    .map((x) => el("option", { value: x.clave }, `${x.num} · ${aIso(x.fecha).split("-").reverse().join("/")} · ${euros(entero(x.alta.importe_total, 2))}`)));
  f.original.value = elegida;
  if (f.original.selectedIndex < 0) f.original.value = "";
}

const hora = (iso) => new Date(iso).toLocaleTimeString("es-ES");
/** What a waiting record is waiting for. */
function detalleEnvio(r) {
  if (r.estado_envio !== "pendiente") return null;
  const cuando = !cola.proximo_envio ? "" : new Date(cola.proximo_envio) <= new Date() ? "Se envía en unos segundos."
    : `${cola.fallos_seguidos ? "Próximo intento" : "Se enviará"} a las ${hora(cola.proximo_envio)}.`;
  const texto = cola.bloqueo ? "Envíos detenidos: vea el aviso de arriba."
    : [cola.ultimo_error && `El último envío falló: ${cola.ultimo_error}.`, cuando].filter(Boolean).join(" ");
  return texto ? el("small", {}, texto) : null;
}

/** Situation of the invoice itself; the AEAT column tells how its last message went. */
function estadoFactura(x) {
  if (x.anulada) return ["Cancelada", ""];
  if (x.rectificada.length) return ["Rectificada", "info", x.rectificada.length > 1 ? `${x.rectificada.length} rectificativas` : x.rectificada[0]];
  return ["correcto", "aceptado_con_errores"].includes(x.alta?.estado_envio) ? ["Enviada", "bien"] : ["Pendiente", "ojo"];
}

function pintarLista() {
  const q = $("#buscar").value.trim().toLowerCase();
  const vistas = facturas.filter((x) => !q || `${x.num} ${x.alta?.ref_externa ?? ""}`.toLowerCase().includes(q));
  $("#vacio").hidden = vistas.length > 0;
  $("#filas").replaceChildren(...vistas.map((x) => {
    const u = x.ultimo, [texto, tono] = ESTADOS[u.estado_envio], [estado, color, nota] = estadoFactura(x);
    const boton = (nombre, accion) => el("button", { type: "button", className: "enlace", onclick: async (e) => {
      e.target.disabled = true;
      $("#error-lista").replaceChildren();
      try { await accion(x); } catch (err) { mostrarError($("#error-lista"), err); } finally { e.target.disabled = false; }
    } }, nombre);
    const mal = ["rechazado", "aceptado_con_errores"].includes(u.estado_envio);
    return el("tr", { className: x.anulada ? "anulada" : "" },
      el("td", {}, el("span", { className: "numero" }, x.num), el("small", {}, x.alta ? nombreTipo(x.alta.tipo_factura) : "Factura de otro sistema")),
      el("td", {}, x.fecha.replaceAll("-", "/")),
      el("td", { className: "num" }, x.alta ? euros(entero(x.alta.importe_total, 2)) : ""),
      el("td", { className: "estado" }, el("span", { className: `chip ${color}` }, estado), nota ? el("small", {}, nota) : null),
      el("td", { className: "aeat" }, el("span", { className: `chip ${tono}` }, u.tipo === "anulacion" ? `Anulación: ${texto.toLowerCase()}` : texto),
        detalleEnvio(u),
        mal && u.descripcion_error ? el("small", {}, `${u.descripcion_error} [${u.codigo_error}]`) : null),
      el("td", { className: "botones" },
        x.alta ? boton("Ver", verFactura) : null,
        boton("XML", descargar),
        mal && u.tipo === "alta" ? boton("Corregir", corregir) : null,
        x.alta && !x.anulada ? boton("Rectificar", rectificar) : null,
        x.anulada ? null : boton("Anular", anular)));
  }));
}

async function descargar(x) {
  const url = URL.createObjectURL(await registros(`/${x.ultimo.id}/xml`, { tipo: "blob" }));
  el("a", { href: url, download: `${x.num.replace(/[^\w-]+/g, "-")}.xml` }).click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

// --- Drafts ---------------------------------------------------------------------------------

const borradores = (resto = "", op) => api(`${encodeURIComponent(sesion.nif)}/borradores${resto}`, op);
const CAMPOS = ["clase", "motivo", "metodo", "original", "fecha_operacion", "descripcion", "cliente_nombre", "cliente_tipo",
  "cliente_id", "cliente_pais", "cliente_direccion", "irpf"];

async function guardarBorrador() {
  const boton = $("#guardar"), este = borrador, { id, ...resto } = borrador;
  $("#errores").replaceChildren();
  boton.disabled = true;
  try {
    const datos = { campos: Object.fromEntries(CAMPOS.map((c) => [c, f[c].value])), borrador: resto,
      tipo: tipoFactura(), total: texto2(totales(borrador.lineas).total) };
    const b = await borradores(id ? `/${id}` : "", { metodo: id ? "PUT" : "POST", cuerpo: { datos } });
    este.id = b.id;
    if (borrador === este) $("#guardado").textContent = `Borrador guardado a las ${hora(b.modificado)}`;
  } catch (e) {
    if (e.estado === 404) este.id = null; // removed elsewhere: saving again makes a new one
    mostrarError($("#errores"), e);
  } finally {
    boton.disabled = false;
  }
}

function abrirBorrador(b) {
  limpiar();
  borrador = { ...borrador, ...b.datos.borrador, id: b.id };
  for (const c of CAMPOS) f[c].value = b.datos.campos[c] ?? "";
  if (f.original.selectedIndex < 0) f.original.value = "";
  pintarFormulario();
  const este = borrador;
  if (este.original) actualizarPendiente(este, este.corrige?.num).then(() => { if (borrador === este) { pintarPrevias(); calcular(); } }, console.warn);
  $("#guardado").textContent = `Borrador guardado el ${new Date(b.modificado).toLocaleString("es-ES")}`;
  ver("nueva");
}

async function cargarBorradores() {
  const error = $("#error-borradores");
  try {
    const lista = await borradores();
    error.replaceChildren();
    $("#sin-borradores").hidden = lista.length > 0;
    $("#filas-borradores").replaceChildren(...lista.map((b) => {
      const { campos: c, borrador: d, tipo, total } = b.datos;
      const accion = (nombre, hacer) => el("button", { type: "button", className: "enlace", onclick: async () => {
        try { await hacer(); } catch (e) { mostrarError(error, e); }
      } }, nombre);
      const titulo = (!["F2", "R5"].includes(tipo) && c.cliente_nombre) || c.descripcion || "Sin título";
      return el("tr", {},
        el("td", {}, titulo, titulo !== c.descripcion && c.descripcion ? el("small", {}, c.descripcion) : null),
        el("td", {}, d.corrige ? `Corrección de ${d.corrige.num}` : nombreTipo(tipo)),
        el("td", {}, new Date(b.modificado).toLocaleString("es-ES", { dateStyle: "short", timeStyle: "short" })),
        el("td", { className: "num" }, euros(entero(total, 2))),
        el("td", { className: "botones" }, accion("Abrir", () => abrirBorrador(b)), accion("Eliminar", async () => {
          if (!(await preguntar("¿Eliminar borrador?", titulo, "Eliminar"))) return;
          await borradores(`/${b.id}`, { metodo: "DELETE", tipo: "text" });
          if (borrador.id === b.id) { borrador.id = null; $("#guardado").textContent = ""; }
          await cargarBorradores();
        })));
    }));
  } catch (e) {
    mostrarError(error, e);
  }
}

// --- Tax address of the issuer ----------------------------------------------------------------

let emisor;

function direccionEmisor() {
  const d = emisor.domicilio;
  if (!d) return "";
  const provincia = d.provincia.toLowerCase() === d.municipio.toLowerCase() ? "" : ` (${d.provincia})`;
  return `${d.direccion}\n${d.codigo_postal} ${d.municipio}${provincia}`;
}

/** Asks for the address. Resolves to true if it was saved. */
function pedirDomicilio() {
  const d = $("#d-domicilio"), x = d.querySelector("form").elements;
  // Before the API kept it, the address was a single text in this browser
  const datos = emisor.domicilio ?? { direccion: localStorage.getItem(`vfDireccion|${sesion.nif}`) ?? "" };
  for (const c of ["direccion", "codigo_postal", "municipio", "provincia"]) x[c].value = datos[c] ?? "";
  d.querySelector(".error").replaceChildren();
  d.returnValue = "";
  d.showModal();
  return new Promise((ok) => d.addEventListener("close", () => ok(d.returnValue === "si"), { once: true }));
}

async function guardarDomicilio(ev) {
  ev.preventDefault();
  const d = $("#d-domicilio"), boton = d.querySelector(".principal");
  boton.disabled = true;
  try {
    const cuerpo = Object.fromEntries([...new FormData(ev.target)].map(([k, v]) => [k, v.trim()]));
    emisor = await api(`${encodeURIComponent(sesion.nif)}/domicilio`, { metodo: "PUT", cuerpo });
    localStorage.removeItem(`vfDireccion|${sesion.nif}`);
    if (!$("#v-documento").hidden) repintarDocumento();
    d.close("si");
  } catch (e) {
    mostrarError(d.querySelector(".error"), e);
  } finally {
    boton.disabled = false;
  }
}

/** False if there is still no address, after asking for it. */
async function exigirDomicilio() {
  if (!emisor.domicilio) emisor = await api(encodeURIComponent(sesion.nif)); // maybe added elsewhere
  return !!emisor.domicilio || pedirDomicilio();
}

function repintarDocumento() {
  const qr = $("#documento figure img")?.src;
  pintarDocumento(docActual);
  if (qr) $("#documento figure img").src = qr;
}

// --- Printable document -------------------------------------------------------------------

const identidad = (r) => ({ num: r.num_serie, fecha: r.fecha_expedicion, tipo: r.tipo_factura, id: r.id });
let docActual;

/** Stored document of an invoice, or null if there is none, or it is not from this page. */
async function documentoDe(r) {
  // Before the API stored them, documents were only kept in the tab
  const d = r.tiene_documento ? await registros(`/${r.id}/documento`) : JSON.parse(sessionStorage.getItem(`vfDoc|${sesion.nif}|${r.id}`) ?? "null");
  try {
    const doc = { ...d, ...identidad(r), lineas: d.lineas.map((l) => ({ ...l, conIva: l.conIva ?? !!d.conIva })) };
    return texto2(totales(doc.lineas).total) === r.importe_total ? doc : null;
  } catch {
    return null;
  }
}

async function verFactura(fac) {
  const doc = await documentoDe(fac.alta);
  if (doc) return verDocumento(doc);
  const x = await leer(fac.alta);
  await verDocumento({ ...identidad(fac.alta), irpf: "0", operacion: x.operacion && aIso(x.operacion), descripcion: x.descripcion,
    referencias: x.referencias, metodo: x.metodo, clientes: x.clientes, desglose: x.desglose, total: fac.alta.importe_total });
}

async function verDocumento(d) {
  docActual = d;
  $("#documento").replaceChildren();
  ver("documento");
  pintarDocumento(d);
  verRectificaciones(d);
  try {
    const url = URL.createObjectURL(await registros(`/${d.id}/qr`, { tipo: "blob" }));
    if (docActual === d) $("#documento figure img").src = url;
  } catch (e) {
    $("#documento").prepend(el("p", { className: "error" }, `La factura está emitida, pero no se ha podido cargar el QR: ${e.message}`));
  }
}

const buscarFactura = (num, fecha) => facturas.find((x) => x.num === num && x.fecha === fecha);

function enlaceFactura(num, fecha) {
  const fac = buscarFactura(num, fecha);
  return fac?.alta ? el("button", { type: "button", className: "enlace", onclick: () => verFactura(fac).catch((e) => alert(e.message)) }, num) : num;
}

/** Corrective invoices already issued for an invoice, and what is left of it. */
function listaRectificaciones(r, total) {
  if (!r.rectificativas.length) return [el("p", {}, "Sin rectificaciones.")];
  return [
    el("table", {}, el("tbody", {}, ...r.rectificativas.map(({ registro: x, metodo, compartida }) => el("tr", {},
      el("td", {}, enlaceFactura(x.num_serie, x.fecha_expedicion)), el("td", {}, x.fecha_expedicion.replaceAll("-", "/")),
      el("td", {}, compartida ? "Compartida con otras facturas" : metodo === "S" ? "Por sustitución" : "Por diferencias"),
      el("td", {}, el("span", { className: `chip ${ESTADOS[x.estado_envio][1]}` }, ESTADOS[x.estado_envio][0])),
      el("td", { className: "num" }, euros(entero(x.importe_total, 2))))))),
    r.compartida ? null : el("p", {}, r.agotada ? "Rectificada por completo."
      : `Pendiente de rectificar: ${euros(entero(r.total_pendiente, 2))} de ${euros(entero(total, 2))}.`)].filter(Boolean);
}

/** In the form of a corrective invoice: the earlier ones of the same original. */
function pintarPrevias() {
  const o = clase() === "R" ? borrador.original : null, caja = $("#previas");
  caja.hidden = !o?.pendiente;
  caja.replaceChildren(...(caja.hidden ? [] : [el("h3", {}, borrador.corrige ? "Otras rectificaciones de la factura original" : "Rectificaciones ya hechas"),
    ...listaRectificaciones(o.pendiente, o.total)]));
}

/** Above the document, not printed: its corrective invoices, or the invoices it corrects. */
async function verRectificaciones(d) {
  const caja = $("#rectificaciones");
  caja.hidden = true;
  let r;
  try {
    [r] = await Promise.all([verPendiente(d.id), cargar()]);
  } catch (e) {
    if (docActual !== d) return;
    caja.replaceChildren(el("p", { className: "error" }, `No se han podido cargar las rectificaciones: ${e.message}`));
    caja.hidden = false;
    return;
  }
  if (docActual !== d) return;
  const este = buscarFactura(d.num, d.fecha), hijos = [];
  if (d.referencias?.length) hijos.push(el("h2", {}, "Rectifica a"), el("p", {}, ...d.referencias.map((x) => enlaceFactura(x.num_serie, aIso(x.fecha_expedicion)))));
  if (!d.referencias?.length || r.rectificativas.length) hijos.push(el("h2", {}, "Rectificaciones"), ...listaRectificaciones(r, este.alta.importe_total));
  if (este?.anulada) hijos.push(el("p", {}, "Factura cancelada."));
  caja.replaceChildren(...hijos);
  caja.hidden = false;
}

/** A full invoice must show prices before VAT; tickets show them with VAT included. */
function lineasImpresas(d, t) {
  const incluido = ["F2", "R5"].includes(d.tipo);
  return d.lineas.map((l) => {
    const p = entero(l.precio, 4), x = t.detalle.get(l);
    return { l, precio: l.conIva === incluido ? l.precio : precio4((incluido ? masIva : sinIva)(p, l)), importe: incluido ? x.total : x.base };
  });
}
const precio4 = (n) => `${n < 0n ? "-" : ""}${abs(n) / 10000n}.${String(abs(n) % 10000n).padStart(4, "0")}`.replace(/0{1,2}$/, "");

const tabla = (cabeceras, filas) => el("table", {},
  el("thead", {}, el("tr", {}, ...cabeceras.map((x, i) => el("th", { className: i ? "num" : "" }, x)))),
  el("tbody", {}, ...filas.map((fila) => el("tr", {}, ...fila.map((x, i) => el("td", { className: i ? "num" : "" }, x))))));

/** Product lines, totals and legal wording. */
function cuerpoLineas(d) {
  const t = totales(d.lineas), incluido = ["F2", "R5"].includes(d.tipo);
  return [
    tabla(["Concepto", "Cantidad", incluido ? "Precio (IVA incl.)" : "Precio", "Dto.", "IVA", incluido ? "Importe (IVA incl.)" : "Importe"],
      lineasImpresas(d, t).map(({ l, precio, importe: i }) => [l.concepto, coma(l.cantidad), `${coma(precio)} €`,
        Number(l.descuento) ? `${coma(l.descuento)} %` : "", TRATOS[l.trato].calif === "S1" ? `${l.tipo} %` : "–", euros(i)])),
    el("table", { className: "sumas" }, el("tbody", {}, ...filasTotales(t, d.irpf))),
    ...leyendas(t.grupos.map((g) => TRATOS[g.trato].leyenda))];
}
const leyendas = (x) => [...new Set(x.filter(Boolean))].map((y) => el("p", { className: "leyenda" }, y));

/** Without a stored document: what was sent to AEAT, by tax rate. */
function cuerpoDesglose(d) {
  return [
    el("p", { className: "nota no-imprimir" }, "Esta factura se guardó sin detalle de productos. Se muestra con los datos enviados a la AEAT."),
    tabla(["Concepto", "Base", "Tipo", "Cuota", "Recargo", "Importe"], d.desglose.map((x) => [d.descripcion, euros(x.base),
      x.tipo === null ? "–" : `${x.impuesto} ${coma(Number(x.tipo))} %`, euros(x.cuota), x.recargo ? euros(x.recargo) : "", euros(x.base + x.cuota + x.recargo)])),
    el("table", { className: "sumas" }, el("tbody", {}, el("tr", { className: "total" }, el("td", {}, "Total"), el("td", { className: "num" }, euros(entero(d.total, 2)))))),
    ...leyendas(d.desglose.map((x) => x.leyenda))];
}

function pintarDocumento(d) {
  const parte = (titulo, ...x) => el("div", {}, el("h2", {}, titulo), ...x.filter(Boolean).map((y) => el("p", {}, y)));
  const titulo = d.tipo === "F2" ? "Factura simplificada" : d.tipo.startsWith("R") ? "Factura rectificativa" : "Factura";
  $("#documento").replaceChildren(
    el("header", {},
      el("div", {}, el("h1", {}, titulo), el("p", {}, el("strong", {}, d.num)),
        el("p", {}, `Fecha de expedición: ${d.fecha.replaceAll("-", "/")}`),
        d.operacion ? el("p", {}, `Fecha de la operación: ${aIso(d.operacion).replaceAll("-", "/")}`) : null,
        ...(d.referencias ?? []).map((r) => el("p", {}, `Rectifica ${r.num_serie} de ${aIso(r.fecha_expedicion).replaceAll("-", "/")}, ${d.metodo === "S" ? "por sustitución" : "por diferencias"}`)),
        d.referencias?.length ? el("p", {}, d.descripcion) : null),
      el("figure", {}, "QR tributario:", el("img", { alt: "Código QR para verificar la factura en la AEAT" }), "Factura verificable en la sede electrónica de la AEAT", el("br"), "VERI*FACTU")),
    el("div", { className: "partes" },
      // The address of the day of issue; the current one if the invoice was stored without it
      parte("Emisor", d.emisorNombre || emisor.nombre_razon, sesion.nif, d.emisorDireccion || direccionEmisor()),
      el("div", {}, ...(d.clientes ?? (d.cliente ? [d.cliente] : [])).map((c) => parte("Cliente", c.nombre, c.id, c.direccion)))),
    ...(d.desglose ? cuerpoDesglose(d) : cuerpoLineas(d)));
}

// --- Navigation -----------------------------------------------------------------------------

function ver(vista) {
  for (const v of ["nueva", "borradores", "lista", "documento"]) $(`#v-${v}`).hidden = v !== vista;
  document.querySelectorAll("[data-vista]").forEach((b) => (b.ariaCurrent = b.dataset.vista === vista ? "page" : null));
  if (vista === "lista") refrescar();
  if (vista === "borradores") cargarBorradores();
  scrollTo(0, 0);
}
async function refrescar() {
  try {
    await cargar();
    $("#error-lista").replaceChildren();
  } catch (e) {
    if (e.estado === 401) return salir("La clave ya no es válida.");
    mostrarError($("#error-lista"), e);
  }
}
function salir(motivo = "") {
  sessionStorage.clear();
  sessionStorage.vfAviso = motivo;
  location.reload();
}

async function entrar() {
  emisor = await api(encodeURIComponent(sesion.nif));
  $("#emisor-nombre").textContent = emisor.nombre_razon;
  $("#emisor-nif").textContent = emisor.nif;
  $("#acceso").hidden = true;
  $("#programa").hidden = false;
  limpiar();
  ver("nueva");
  if (!emisor.domicilio) pedirDomicilio();
  await refrescar();
}

$("#f-acceso").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const x = ev.target.elements;
  sessionStorage.vfNif = x.nif.value.trim().toUpperCase();
  sessionStorage.vfClave = x.clave.value.trim();
  try { await entrar(); } catch (e) {
    sessionStorage.clear();
    mostrarError(ev.target.querySelector(".error"), e);
  }
});
$("#f-clave").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const x = ev.target.elements, error = ev.target.querySelector(".error");
  error.replaceChildren();
  try {
    const nif = x.nif.value.trim().toUpperCase();
    const r = await api(`${encodeURIComponent(nif)}/claves`, { clave: x.admin.value.trim(), metodo: "POST" });
    x.admin.value = "";
    $("#clave-nueva").hidden = false;
    $("#clave-nueva code").textContent = r.clave;
    $("#f-acceso").elements.nif.value = nif;
    $("#f-acceso").elements.clave.value = r.clave;
  } catch (e) { mostrarError(error, e); }
});
$("#f-factura").addEventListener("submit", emitir);
$("#f-factura").addEventListener("input", (e) => { if (!e.target.closest(".linea")) calcular(); });
for (const n of ["motivo", "cliente_tipo"]) f[n].addEventListener("change", pintarFormulario);
document.querySelectorAll("[name=clase]").forEach((r) => r.addEventListener("change", () => {
  // The amounts of a refund must not end up in a new invoice
  if (borrador.original) { limpiar(); f.clase.value = r.value; }
  pintarFormulario();
}));
f.original.addEventListener("change", () => elegirOriginal(f.original.value));
f.metodo.addEventListener("change", () => { if (borrador.original?.lineas) lineasOriginal(); pintarFormulario(); });
$("#guardar").addEventListener("click", guardarBorrador);
$("#anadir").addEventListener("click", () => {
  borrador.lineas.push(vacia());
  pintarFormulario();
  [...document.querySelectorAll(".concepto input")].at(-1).focus();
});
$("#descartar").addEventListener("click", limpiar);
$("#buscar").addEventListener("input", pintarLista);
$("#recargar").addEventListener("click", refrescar);
$("#salir").addEventListener("click", () => salir());
$("#imprimir").addEventListener("click", async () => {
  try {
    if (docActual.emisorDireccion || await exigirDomicilio()) { repintarDocumento(); print(); }
  } catch (e) { $("#documento").prepend(el("p", { className: "error no-imprimir" }, e.message)); }
});
$("#domicilio").addEventListener("click", pedirDomicilio);
$("#d-domicilio form").addEventListener("submit", guardarDomicilio);
$("#domicilio-no").addEventListener("click", () => $("#d-domicilio").close());
$("#otra").addEventListener("click", () => ver("nueva"));
document.querySelectorAll("[data-vista]").forEach((b) => b.addEventListener("click", () => ver(b.dataset.vista)));
// Results from AEAT arrive later: keep the list current while something is on its way
setInterval(() => {
  if (!$("#v-lista").hidden && !document.hidden && cola.modo !== "no"
    && facturas.some((x) => ["pendiente", "enviando"].includes(x.ultimo.estado_envio))) refrescar();
}, 5000);

if (sesion.clave) {
  entrar().catch((e) => salir(e.message));
} else {
  $("#acceso").hidden = false;
  if (sessionStorage.vfAviso) $("#f-acceso .error").textContent = sessionStorage.vfAviso;
  sessionStorage.clear();
}
