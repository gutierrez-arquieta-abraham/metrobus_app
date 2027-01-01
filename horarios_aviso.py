# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : horarios_aviso.py   (Blueprint de Flask + hilo en segundo plano)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Horarios especiales que Mexibús / Mexicable / Metrobús publican SOLO en la imagen de un
# aviso («Te compartimos los horarios de servicio…», fin de año, días festivos):
#
#   1. mexibus_afectaciones.py detecta el aviso («Horario especial/extendido/reducido») y guarda
#      la imagen en data/imagenes_avisos/ (ver ese módulo).
#   2. Este módulo, cada HORARIOS_IA_CADA_S s, busca avisos de horario CON imagen que aún no haya
#      leído y saca, por día, línea y terminal de salida, la primera y la última salida, con el
#      lector disponible (HORARIOS_LECTOR: auto | ia | ocr | manual; auto = IA si hay llave, si no
#      OCR):
#        - IA: Claude (API de Anthropic, visión), respuesta en JSON con esquema;
#        - OCR: Tesseract en el propio servidor, gratis y sin mandar nada fuera (horarios_ocr.py).
#      Lo leído se valida contra el catálogo de terminales de la app (data/horarios_terminales.json).
#   3. Lo leído queda como PROPUESTA (data/horarios_propuestas.json) y se avisa al admin
#      (admin_alertas: push/correo). NADA llega a la app sin revisión.
#   4. En el panel :8443 /admin/horarios el admin ve la imagen junto a lo leído, corrige y
#      aprueba. Lo aprobado se publica en data/horarios_temporales.json, que se sirve en
#      GET /data/horarios_temporales.json. La app (HorariosTemporales.java) lo aplica en lugar
#      de su assets/horarios.json SOLO en esas fechas, y solo a las rutas cuya terminal casa.
#
# IA: ANTHROPIC_API_KEY en geomb.env (solo en el servidor; nunca en el repo). OCR: apt
# tesseract-ocr tesseract-ocr-spa + Pillow en el venv. Sin ninguno, el panel sirve para capturar
# a mano sobre la imagen.
# Modelo: HORARIOS_IA_MODELO (default claude-opus-5-6) con HORARIOS_IA_ESFUERZO (default
# medium). Con rechazo del modelo se reintenta sola en otro (fallbacks "default").
# HORARIOS_IA=0 apaga el hilo (el panel sigue sirviendo para capturar/aprobar a mano).
#
# Rutas (todas bajo /admin: mismo mTLS que el resto del panel; solo admin, no supervisores):
#   GET  /admin/horarios                 -> página de revisión
#   GET  /admin/horarios/estado.json     -> propuestas + publicados + catálogo
#   POST /admin/horarios/aprobar         -> {id, servicios:[...]} publica (valida todo)
#   POST /admin/horarios/descartar       -> {id}
#   POST /admin/horarios/releer          -> {id} vuelve a leer la imagen con Claude ahora
#   POST /admin/horarios/retirar         -> {fuente} quita lo publicado de esa propuesta
#   GET  /data/horarios_temporales.json  -> lo publicado, desde ayer (CDMX) en adelante
# ============================================================

import base64
import json
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, request

from admin_afect import _token_ok

horarios_aviso_bp = Blueprint("horarios_aviso", __name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _env(nombre, defecto=""):
    return (os.environ.get(nombre, "").split("#", 1)[0].strip()) or defecto


DATA_DIR = os.path.join(APP_DIR, "data")
PROPUESTAS_FILE = _env("HORARIOS_PROPUESTAS_FILE", os.path.join(DATA_DIR, "horarios_propuestas.json"))
TEMPORALES_FILE = _env("HORARIOS_TEMPORALES_FILE", os.path.join(DATA_DIR, "horarios_temporales.json"))
TERMINALES_FILE = _env("HORARIOS_TERMINALES_FILE", os.path.join(DATA_DIR, "horarios_terminales.json"))
MODELO = _env("HORARIOS_IA_MODELO", "claude-opus-5-6")
ESFUERZO = _env("HORARIOS_IA_ESFUERZO", "medium")
MAX_INTENTOS = 3

# Avisos cuya imagen se lee (los demás informativos, como «Modificaciones programadas», no
# traen tabla de horarios).
ESTADOS_HORARIO = ("Horario especial", "Horario extendido", "Horario reducido")

NOMBRES_LINEA = {
    1: "Metrobús Línea 1", 2: "Metrobús Línea 2", 3: "Metrobús Línea 3", 4: "Metrobús Línea 4",
    5: "Metrobús Línea 5", 6: "Metrobús Línea 6", 7: "Metrobús Línea 7",
    101: "Mexibús Línea 1 (I)",
    102: "Mexibús Línea 2 (II)",
    103: "Mexibús Línea 3 (III)",
    104: "Mexibús Línea 4 (IV)",
    111: "Mexibús Línea 1A, ramal al AIFA (en las tablas de Mexibús suele ir en la columna derecha de la Línea 1)",
    112: "Mexibús Línea 2A, ramal Las Américas–Río de los Remedios (columna derecha de la Línea 2)",
    113: "Mexibús Línea 3A, ampliación Acuitlapilco–Central de Abastos (columna derecha de la Línea 3)",
    121: "Mexibús Línea 1 exprés", 122: "Mexibús Línea 2 exprés", 123: "Mexibús Línea 3 exprés",
    124: "Mexibús Línea 4 exprés",
    201: "Mexicable Línea 1 (I)", 202: "Mexicable Línea 2 (II)",
}

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID = re.compile(r"^[0-9a-f]{40}$")

_lock = threading.Lock()
_hilo = None
_fuentes = {"archivos": lambda: []}   # app.py registra de dónde leer los avisos
_alertar = {"fn": None}               # app.py registra admin_alertas.enviar


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Mexico_City")
    except Exception:
        return timezone(timedelta(hours=-6))


def registrar(archivos_fn, alertar_fn=None):
    """archivos_fn() -> rutas de los JSON de afectaciones (feed Mexibús, estado Metrobús);
       alertar_fn(titulo, texto) avisa al admin."""
    _fuentes["archivos"] = archivos_fn
    _alertar["fn"] = alertar_fn


def hay_llave():
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def _ocr_disponible():
    try:
        import horarios_ocr
        return horarios_ocr.disponible()
    except Exception:
        return False


def lector():
    """'ia', 'ocr' o None (captura a mano), según HORARIOS_LECTOR y lo instalado."""
    modo = _env("HORARIOS_LECTOR", "auto").lower()
    if modo in ("auto", "ia") and hay_llave():
        return "ia"
    if modo in ("auto", "ocr") and _ocr_disponible():
        return "ocr"
    return None


# ---------------------------------------------------------------- archivos
def _leer_json(ruta, defecto):
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return defecto


def _escribir_json(ruta, datos):
    os.makedirs(os.path.dirname(ruta) or ".", exist_ok=True)
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta)


def terminales():
    """{linea(int): [terminales]} del catálogo de la app."""
    d = _leer_json(TERMINALES_FILE, {}).get("lineas", {})
    out = {}
    for k, v in d.items():
        try:
            out[int(k)] = [str(t) for t in v]
        except (TypeError, ValueError):
            pass
    return out


def propuestas():
    d = _leer_json(PROPUESTAS_FILE, {})
    return d if isinstance(d, dict) else {}


def _guardar_propuestas(d):
    _escribir_json(PROPUESTAS_FILE, d)


def publicados():
    d = _leer_json(TEMPORALES_FILE, {})
    s = d.get("servicios") if isinstance(d, dict) else None
    return s if isinstance(s, list) else []


def _guardar_publicados(servicios):
    servicios = sorted(servicios, key=lambda s: (s["fecha"], s["linea"], s.get("terminal", "")))
    _escribir_json(TEMPORALES_FILE, {"actualizado": int(time.time()), "servicios": servicios})


# ---------------------------------------------------------------- candidatos
def _id_de_imagen(ruta_publica):
    m = re.search(r"/data/imagen_aviso/([0-9a-f]{40})\.jpg$", ruta_publica or "")
    return m.group(1) if m else None


def _dir_imagenes():
    # mismo criterio que app.py / mexibus_afectaciones.py: junto al feed Mexibús
    d = _env("AFECT_IMG_DIR")
    if d:
        return d
    archivos = list(_fuentes["archivos"]() or [])
    base = os.path.dirname(archivos[0]) if archivos else DATA_DIR
    return os.path.join(base, "imagenes_avisos")


def candidatos():
    """Avisos de horario con imagen que están en las afectaciones ahora mismo, agrupados por
       imagen: {id: {"imagen", "lineas", "estado", "info", "publicado"}}."""
    out = {}
    for ruta in _fuentes["archivos"]() or []:
        doc = _leer_json(ruta, {})
        for a in doc.get("afectaciones", []) if isinstance(doc, dict) else []:
            if a.get("estado") not in ESTADOS_HORARIO:
                continue
            ident = _id_de_imagen(a.get("imagen"))
            if not ident:
                continue
            c = out.setdefault(ident, {"imagen": a["imagen"], "lineas": [], "estado": a.get("estado", ""),
                                       "info": a.get("info", ""), "publicado": a.get("publicado")})
            try:
                ln = int(a.get("linea", 0))
            except (TypeError, ValueError):
                continue
            if ln and ln not in c["lineas"]:
                c["lineas"].append(ln)
    return out


# ---------------------------------------------------------------- lectura con Claude
ESQUEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["es_tabla_de_horarios", "servicios", "notas"],
    "properties": {
        "es_tabla_de_horarios": {"type": "boolean"},
        "servicios": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["fecha", "linea", "terminal", "prim", "ult"],
                "properties": {
                    "fecha": {"type": "string"},
                    "linea": {"type": "integer"},
                    "terminal": {"type": "string"},
                    "prim": {"type": "string"},
                    "ult": {"type": "string"},
                },
            },
        },
        "notas": {"type": "string"},
    },
}

SISTEMA = (
    "Lees imágenes de avisos oficiales del transporte de la Ciudad de México y el Estado de México "
    "(Metrobús, Mexibús, Mexicable) y extraes los horarios de servicio exactamente como aparecen. "
    "No inventes ni completes datos: si un valor no se lee con seguridad, no incluyas ese servicio "
    "y explícalo en «notas». Responde en español."
)


def _instrucciones(texto_aviso, publicado, cat):
    lineas = "\n".join(f"- {n}: {NOMBRES_LINEA.get(n, 'línea ' + str(n))}. Terminales: {', '.join(ts)}"
                       for n, ts in sorted(cat.items()))
    if publicado:
        pub = datetime.fromtimestamp(float(publicado), _tz()).strftime("%Y-%m-%d %H:%M")
    else:
        pub = "desconocida"
    return (
        f"Fecha de publicación del aviso (hora CDMX): {pub}\n"
        f"Texto del aviso: {texto_aviso or '(sin texto)'}\n\n"
        "Catálogo de líneas (número interno) y sus terminales con el nombre que usa la app:\n"
        f"{lineas}\n\n"
        "Extrae de la imagen, por cada día que indique, línea y terminal de SALIDA, la primera y "
        "la última salida:\n"
        "- «fecha»: AAAA-MM-DD. Si la imagen no dice el año, usa el de la publicación (o el "
        "siguiente si el día ya pasó, p. ej. un aviso de diciembre para el 1 de enero).\n"
        "- «linea»: el número interno del catálogo.\n"
        "- «terminal»: copia el nombre tal como está en el catálogo para esa línea (la imagen "
        "puede abreviar: «AIFA» = «Terminal de Pasajeros», «Terminal UBM» = «Universidad "
        "Mexiquense del Bicentenario», «Américas» = «Las Américas», «Central de Abastos» en la "
        "Línea 3A = «Central de Abastos Chicoloapan»). Si un horario vale para toda la línea sin "
        "distinguir terminal (p. ej. Mexicable «07:00 a 23:00»), deja «terminal» vacío y repite "
        "el servicio por cada línea que abarque.\n"
        "- «prim» y «ult»: HH:MM en 24 h, tal cual (la última puede pasar de medianoche, p. ej. "
        "«00:39»).\n"
        "- Si la imagen trae dos días distintos, repite los servicios por fecha. Si no es una "
        "tabla de horarios, «es_tabla_de_horarios» = false y «servicios» vacío.\n"
        "- En «notas», solo lo que no cupo en la tabla (cierres de estaciones, dudas de lectura)."
    )


def leer_con_ia(ruta_imagen, texto_aviso="", publicado=None, cat=None):
    """Manda la imagen a Claude y devuelve el dict del esquema (sin validar contra el catálogo).
       Lanza excepción con un mensaje legible si algo falla."""
    import anthropic   # solo aquí: el resto del backend no depende de la librería

    if not hay_llave():
        raise RuntimeError("falta ANTHROPIC_API_KEY en el servidor")
    with open(ruta_imagen, "rb") as f:
        datos = f.read()
    tipo = "image/png" if datos[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    cat = cat if cat is not None else terminales()
    client = anthropic.Anthropic(timeout=180.0)
    resp = client.beta.messages.create(
        model=MODELO,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SISTEMA,
        output_config={"effort": ESFUERZO, "format": {"type": "json_schema", "schema": ESQUEMA}},
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": tipo,
                                             "data": base64.standard_b64encode(datos).decode("ascii")}},
                {"type": "text", "text": _instrucciones(texto_aviso, publicado, cat)},
            ],
        }],
    )
    if resp.stop_reason != "end_turn":
        raise RuntimeError(f"la IA no terminó la lectura ({resp.stop_reason})")
    texto = next((b.text for b in reversed(resp.content) if b.type == "text"), "")
    d = json.loads(texto)
    if not isinstance(d, dict) or not isinstance(d.get("servicios"), list):
        raise RuntimeError("respuesta de la IA con formato inesperado")
    d["_modelo"] = getattr(resp, "model", MODELO)
    return d


# ---------------------------------------------------------------- validación
def _norm(s):
    s = unicodedata.normalize("NFD", (s or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _terminal_del_catalogo(linea, terminal, cat):
    """Nombre del catálogo que casa con `terminal` (sin acentos ni mayúsculas) o None."""
    t = _norm(terminal)
    for nombre in cat.get(linea, []):
        if _norm(nombre) == t:
            return nombre
    return None


def validar_servicio(s, cat, publicado=None):
    """Devuelve (servicio_normalizado, problema|None)."""
    fila = {"fecha": str(s.get("fecha", "")).strip(), "terminal": str(s.get("terminal", "")).strip(),
            "prim": str(s.get("prim", "")).strip(), "ult": str(s.get("ult", "")).strip()}
    try:
        fila["linea"] = int(s.get("linea", 0))
    except (TypeError, ValueError):
        fila["linea"] = 0
    if fila["linea"] not in cat:
        return fila, "línea que no está en la app"
    if not _FECHA.match(fila["fecha"]):
        return fila, "fecha inválida (AAAA-MM-DD)"
    try:
        dia = datetime.strptime(fila["fecha"], "%Y-%m-%d").date()
    except ValueError:
        return fila, "fecha inválida"
    if publicado:
        pub = datetime.fromtimestamp(float(publicado), _tz()).date()
        if not (pub - timedelta(days=1) <= dia <= pub + timedelta(days=21)):
            return fila, "fecha lejos de la publicación del aviso"
    for k in ("prim", "ult"):
        if not _HHMM.match(fila[k]):
            return fila, f"hora «{k}» inválida (HH:MM)"
    if fila["terminal"]:
        nombre = _terminal_del_catalogo(fila["linea"], fila["terminal"], cat)
        if not nombre:
            return fila, "terminal que no es de esa línea en la app"
        fila["terminal"] = nombre
    elif fila["linea"] < 200:
        return fila, "falta la terminal (solo Mexicable puede ir sin terminal)"
    return fila, None


def _con_problemas(servicios, cat, publicado):
    out = []
    for s in servicios or []:
        fila, prob = validar_servicio(s, cat, publicado)
        if prob:
            fila["problema"] = prob
        out.append(fila)
    return out


# ---------------------------------------------------------------- proceso
def _leer_propuesta(ident, c, prop_previa=None):
    """Lee una imagen y arma la propuesta (no guarda)."""
    p = dict(prop_previa or {})
    p.update({"imagen": c["imagen"], "lineas": c.get("lineas", []), "estado_aviso": c.get("estado", ""),
              "info": c.get("info", ""), "publicado": c.get("publicado"), "creado": p.get("creado") or int(time.time())})
    ruta = os.path.join(_dir_imagenes(), ident + ".jpg")
    lec = lector()
    if not lec:
        p.update({"estado": "sin_lector", "servicios": p.get("servicios") or [], "notas": ""})
        return p
    p["intentos"] = int(p.get("intentos", 0)) + 1
    try:
        cat = terminales()
        if lec == "ia":
            d = leer_con_ia(ruta, c.get("info", ""), c.get("publicado"), cat)
        else:
            import horarios_ocr
            d = horarios_ocr.leer(ruta, cat, c.get("lineas", []), c.get("info", ""), c.get("publicado"))
        p.update({"estado": "pendiente", "error": "",
                  "es_tabla": bool(d.get("es_tabla_de_horarios")),
                  "servicios": _con_problemas(d.get("servicios"), cat, c.get("publicado")),
                  "notas": str(d.get("notas", ""))[:2000], "modelo": d.get("_modelo", MODELO),
                  "leido": int(time.time())})
    except Exception as e:
        p.update({"estado": "error", "error": str(e)[:500], "servicios": p.get("servicios") or []})
    return p


def procesar_pendientes():
    """Lee las imágenes nuevas (o que fallaron / no tenían llave). Devuelve cuántas leyó."""
    cands = candidatos()
    if not cands:
        return 0
    with _lock:
        props = propuestas()
    nuevas = 0
    for ident, c in cands.items():
        prev = props.get(ident)
        if prev:
            est = prev.get("estado")
            if est in ("pendiente", "aprobada", "descartada"):
                continue
            if est == "error" and int(prev.get("intentos", 0)) >= MAX_INTENTOS:
                continue
            if est in ("sin_lector", "sin_llave") and not lector():
                continue
        p = _leer_propuesta(ident, c, prev)
        with _lock:
            props = propuestas()
            props[ident] = p
            _guardar_propuestas(props)
        if p["estado"] == "pendiente":
            nuevas += 1
            _avisar_admin(p)
    return nuevas


def _avisar_admin(p):
    fn = _alertar["fn"]
    if not fn:
        return
    n = len(p.get("servicios") or [])
    malos = sum(1 for s in p.get("servicios") or [] if s.get("problema"))
    try:
        fn("Horario especial por revisar",
           f"Se leyeron {n} horario(s) de un aviso ({p.get('estado_aviso', '')}, {p.get('modelo', '')})"
           + (f", {malos} con dudas" if malos else "")
           + ". Revisa y aprueba en el panel: /admin/horarios")
    except Exception as e:
        print(f"[horarios_aviso] alerta: {e}", flush=True)


def iniciar(cada_s=None):
    global _hilo
    if _hilo and _hilo.is_alive():
        return
    cada = cada_s or int(_env("HORARIOS_IA_CADA_S", "300"))

    def bucle():
        time.sleep(20)   # deja arrancar el web primero
        while True:
            try:
                procesar_pendientes()
            except Exception as e:
                print(f"[horarios_aviso] {e}", flush=True)
            time.sleep(max(60, cada))

    _hilo = threading.Thread(target=bucle, name="horarios_aviso", daemon=True)
    _hilo.start()


# ---------------------------------------------------------------- publicación
def vigentes(ahora=None):
    """Lo publicado desde AYER (CDMX) en adelante: la salida de ayer puede seguir pasada la
       medianoche."""
    hoy = datetime.fromtimestamp(ahora or time.time(), _tz()).date()
    desde = (hoy - timedelta(days=1)).isoformat()
    return [{k: s[k] for k in ("fecha", "linea", "terminal", "prim", "ult") if k in s}
            for s in publicados() if s.get("fecha", "") >= desde]


@horarios_aviso_bp.route("/data/horarios_temporales.json")
def data_temporales():
    cuerpo = json.dumps({"actualizado": int(time.time()), "servicios": vigentes()}, ensure_ascii=False)
    return Response(cuerpo, mimetype="application/json", headers={"Cache-Control": "no-cache"})


def _json_body():
    return request.get_json(silent=True) or {}


@horarios_aviso_bp.route("/admin/horarios", methods=["GET"])
def pagina():
    return Response(_HTML, mimetype="text/html")


@horarios_aviso_bp.route("/admin/horarios/estado.json", methods=["GET"])
def estado():
    if not _token_ok():
        return {"ok": False, "error": "sin permiso"}, 403
    props = propuestas()
    lista = [dict(p, id=k) for k, p in props.items()]
    lista.sort(key=lambda p: -(p.get("creado") or 0))
    lec = lector()
    return {"ok": True, "llave": hay_llave(), "lector": lec,
            "modelo": MODELO if lec == "ia" else ("OCR Tesseract" if lec == "ocr" else ""),
            "propuestas": lista[:30],
            "publicados": publicados(), "terminales": {str(k): v for k, v in terminales().items()},
            "nombres": {str(k): v for k, v in NOMBRES_LINEA.items()}}


@horarios_aviso_bp.route("/admin/horarios/aprobar", methods=["POST"])
def aprobar():
    if not _token_ok():
        return {"ok": False, "error": "sin permiso"}, 403
    b = _json_body()
    ident = str(b.get("id", ""))
    if not _ID.match(ident):
        return {"ok": False, "error": "propuesta inválida"}, 400
    with _lock:
        props = propuestas()
        p = props.get(ident)
        if not p:
            return {"ok": False, "error": "no existe la propuesta"}, 404
        cat = terminales()
        filas, errores = [], []
        for i, s in enumerate(b.get("servicios") or []):
            fila, prob = validar_servicio(s, cat, p.get("publicado"))
            if prob:
                errores.append(f"fila {i + 1}: {prob}")
            fila["fuente"] = ident
            filas.append(fila)
        if errores:
            return {"ok": False, "error": "; ".join(errores[:5])}, 400
        if not filas:
            return {"ok": False, "error": "sin horarios que publicar (usa Descartar)"}, 400
        claves = set()
        for f in filas:
            k = (f["fecha"], f["linea"], _norm(f["terminal"]))
            if k in claves:
                return {"ok": False, "error": f"repetido: {f['fecha']} línea {f['linea']} {f['terminal'] or '(toda)'}"}, 400
            claves.add(k)
        # reemplaza lo que ya hubiera publicado de esta propuesta y, para el mismo día/línea/
        # terminal, lo de otras (gana lo último aprobado)
        resto = [s for s in publicados()
                 if s.get("fuente") != ident and (s.get("fecha"), s.get("linea"), _norm(s.get("terminal", ""))) not in claves]
        _guardar_publicados(resto + filas)
        p.update({"estado": "aprobada", "aprobado": int(time.time()),
                  "servicios": [{k: v for k, v in f.items() if k != "fuente"} for f in filas]})
        props[ident] = p
        _guardar_propuestas(props)
    return {"ok": True, "publicados": len(filas)}


@horarios_aviso_bp.route("/admin/horarios/descartar", methods=["POST"])
def descartar():
    if not _token_ok():
        return {"ok": False, "error": "sin permiso"}, 403
    ident = str(_json_body().get("id", ""))
    with _lock:
        props = propuestas()
        if ident not in props:
            return {"ok": False, "error": "no existe la propuesta"}, 404
        props[ident]["estado"] = "descartada"
        _guardar_propuestas(props)
    return {"ok": True}


@horarios_aviso_bp.route("/admin/horarios/releer", methods=["POST"])
def releer():
    if not _token_ok():
        return {"ok": False, "error": "sin permiso"}, 403
    ident = str(_json_body().get("id", ""))
    with _lock:
        prev = propuestas().get(ident)
    if not prev:
        return {"ok": False, "error": "no existe la propuesta"}, 404
    if not lector():
        return {"ok": False, "error": "no hay lector: falta ANTHROPIC_API_KEY o Tesseract en el servidor"}, 400
    prev = dict(prev, intentos=0)
    c = {"imagen": prev.get("imagen"), "lineas": prev.get("lineas", []), "estado": prev.get("estado_aviso", ""),
         "info": prev.get("info", ""), "publicado": prev.get("publicado")}
    p = _leer_propuesta(ident, c, prev)
    with _lock:
        props = propuestas()
        props[ident] = p
        _guardar_propuestas(props)
    if p["estado"] == "error":
        return {"ok": False, "error": p.get("error", "error")}, 502
    return {"ok": True, "servicios": len(p.get("servicios") or [])}


@horarios_aviso_bp.route("/admin/horarios/retirar", methods=["POST"])
def retirar():
    if not _token_ok():
        return {"ok": False, "error": "sin permiso"}, 403
    fuente = str(_json_body().get("fuente", ""))
    with _lock:
        antes = publicados()
        resto = [s for s in antes if s.get("fuente") != fuente]
        if len(resto) == len(antes):
            return {"ok": False, "error": "nada publicado de esa propuesta"}, 404
        _guardar_publicados(resto)
        props = propuestas()
        if fuente in props:
            props[fuente]["estado"] = "pendiente"
            _guardar_propuestas(props)
    return {"ok": True, "retirados": len(antes) - len(resto)}


_HTML = """<!doctype html><html lang="es"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GeoMB · Horarios especiales</title>
<style>
 :root{color-scheme:dark}
 *{box-sizing:border-box}
 body{margin:0;font:15px/1.4 system-ui,Segoe UI,Roboto,sans-serif;background:#111;color:#eee;padding:14px;max-width:980px;margin:auto}
 h1{font-size:19px;margin:.2em 0 .4em} h2{font-size:16px;margin:1.2em 0 .4em}
 .hint{font-size:12px;color:#999}
 .card{background:#1a1a1a;border:1px solid #2c2c2c;border-radius:12px;padding:12px;margin:12px 0}
 .card img{max-width:100%;border-radius:8px;display:block;margin:8px 0}
 table{width:100%;border-collapse:collapse;font-size:13px} td,th{padding:3px 2px;border-bottom:1px solid #262626;text-align:left}
 input,select{width:100%;padding:6px;border-radius:7px;border:1px solid #333;background:#202020;color:#eee;font-size:13px}
 button{padding:9px 12px;border:0;border-radius:9px;background:#333;color:#fff;font-size:14px;margin:6px 6px 0 0}
 button.prim{background:#D40D0D;font-weight:600} button.x{background:#3a1f1f;padding:5px 8px;margin:0}
 .prob{color:#f0a0a0;font-size:12px} .tag{display:inline-block;padding:1px 8px;border-radius:9px;font-size:12px;background:#333}
 .pendiente{background:#5a4a12}.aprobada{background:#174d22}.error{background:#5a1a1a}.sin_llave{background:#5a1a1a}.sin_lector{background:#5a1a1a}.descartada{background:#333}
 #msg{position:sticky;top:0;padding:10px;border-radius:9px;display:none;font-size:14px;z-index:2}
 .ok{background:#123d1a;color:#9be7a6}.err{background:#3d1212;color:#e79b9b}
</style></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Horarios especiales (imagen de avisos)</h1>
<div class="hint">El servidor lee la tabla de la imagen de los avisos de horario y deja aquí una propuesta. Nada llega a
la app hasta que la apruebas. La app usa lo aprobado en lugar de su horario normal SOLO esas fechas, en las rutas
cuya terminal de salida coincide; las demás rutas no cambian.</div>
<div id="msg"></div>
<div id="llave" class="hint"></div>
<h2>Publicado</h2><div id="pub" class="hint">Cargando…</div>
<h2>Propuestas</h2><div id="props">Cargando…</div>
<datalist id="dl-vacia"></datalist>
<script>
var E = {};
function msg(t, ok){ var m=document.getElementById('msg'); m.textContent=t; m.className=ok?'ok':'err'; m.style.display='block'; }
function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];}); }
function api(ruta, cuerpo){
  return fetch(ruta, cuerpo===undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json',
      'X-Admin-Token': localStorage.getItem('geomb_admin_token')||''}, body: JSON.stringify(cuerpo)})
    .then(function(r){ return r.json().then(function(j){ j._status=r.status; return j; }); });
}
function nomLinea(n){ return (E.nombres[String(n)]||('Línea '+n)).split(',')[0]; }
function opcionesLinea(sel){
  return Object.keys(E.terminales).map(function(k){ return '<option value="'+k+'"'+(String(sel)===k?' selected':'')+'>'+k+' · '+esc(nomLinea(k))+'</option>'; }).join('');
}
function fila(s){
  var dl = 'dl-'+s.linea;
  return '<tr><td><input class="f" value="'+esc(s.fecha)+'" placeholder="AAAA-MM-DD"></td>'+
    '<td><select class="l" onchange="this.closest(\\'tr\\').querySelector(\\'.t\\').setAttribute(\\'list\\',\\'dl-\\'+this.value)">'+opcionesLinea(s.linea)+'</select></td>'+
    '<td><input class="t" list="'+dl+'" value="'+esc(s.terminal)+'" placeholder="(toda la línea)"></td>'+
    '<td><input class="p" value="'+esc(s.prim)+'" placeholder="HH:MM" size="5"></td>'+
    '<td><input class="u" value="'+esc(s.ult)+'" placeholder="HH:MM" size="5"></td>'+
    '<td><button class="x" onclick="this.closest(\\'tr\\').remove()">✕</button></td></tr>'+
    (s.problema ? '<tr><td colspan="6" class="prob">⚠ '+esc(s.problema)+'</td></tr>' : '');
}
function leerTabla(id){
  var out=[]; document.querySelectorAll('#t-'+id+' tr').forEach(function(tr){
    var f=tr.querySelector('.f'); if(!f) return;
    out.push({fecha:f.value.trim(), linea:parseInt(tr.querySelector('.l').value,10), terminal:tr.querySelector('.t').value.trim(),
              prim:tr.querySelector('.p').value.trim(), ult:tr.querySelector('.u').value.trim()});
  }); return out;
}
function agregar(id){
  var tb=document.querySelector('#t-'+id); var d=new Date(); var hoy=d.toISOString().slice(0,10);
  tb.insertAdjacentHTML('beforeend', fila({fecha:hoy, linea:Object.keys(E.terminales)[0], terminal:'', prim:'', ult:''}));
}
function resumen(servs){
  var por={}; servs.forEach(function(s){ (por[s.fecha]=por[s.fecha]||[]).push(nomLinea(s.linea)+' '+(s.terminal||'(toda)')+' '+s.prim+'–'+s.ult); });
  return Object.keys(por).sort().map(function(f){ return f+':\\n  '+por[f].join('\\n  '); }).join('\\n');
}
function aprobar(id){
  var servs=leerTabla(id);
  if(!servs.length){ msg('Sin filas: agrega horarios o usa Descartar.'); return; }
  if(!confirm('¿Publicar estos '+servs.length+' horarios en la app?\\n\\n'+resumen(servs)+'\\n\\nLa app los usa en lugar del horario normal esas fechas.')) return;
  api('/admin/horarios/aprobar', {id:id, servicios:servs}).then(function(j){
    if(j.ok){ msg('Publicado: '+j.publicados+' horarios.', true); cargar(); } else msg(j.error||'error');
  });
}
function descartar(id){ if(!confirm('¿Descartar esta propuesta? No se publica nada.')) return;
  api('/admin/horarios/descartar', {id:id}).then(function(j){ if(j.ok){ msg('Descartada.', true); cargar(); } else msg(j.error||'error'); }); }
function releer(id){ if(!confirm('¿Leer otra vez la imagen? Se pierden las correcciones que no hayas aprobado.')) return;
  msg('Leyendo la imagen… (puede tardar un minuto)', true);
  api('/admin/horarios/releer', {id:id}).then(function(j){ if(j.ok){ msg('Leída: '+j.servicios+' horarios.', true); cargar(); } else msg(j.error||'error'); }); }
function retirar(f){ if(!confirm('¿Quitar de la app estos horarios especiales? Vuelve el horario normal.')) return;
  api('/admin/horarios/retirar', {fuente:f}).then(function(j){ if(j.ok){ msg('Retirados: '+j.retirados+'.', true); cargar(); } else msg(j.error||'error'); }); }
function fecha(ts){ return ts ? new Date(ts*1000).toLocaleString('es-MX',{timeZone:'America/Mexico_City'}) : '—'; }
function pintar(){
  document.getElementById('llave').innerHTML = E.lector ? 'Lector: '+esc(E.modelo)+' (lectura automática cada 5 min).'
    : '<span class="prob">⚠ Sin lector automático (ni ANTHROPIC_API_KEY ni Tesseract en el servidor). Puedes capturar a mano sobre la imagen.</span>';
  document.getElementById('dl-vacia').insertAdjacentHTML('afterend', Object.keys(E.terminales).map(function(k){
    return '<datalist id="dl-'+k+'">'+E.terminales[k].map(function(t){return '<option value="'+esc(t)+'">';}).join('')+'</datalist>'; }).join(''));
  var por={}; E.publicados.forEach(function(s){ (por[s.fuente]=por[s.fuente]||[]).push(s); });
  var ks=Object.keys(por);
  document.getElementById('pub').innerHTML = ks.length ? ks.map(function(f){
    return '<div class="card"><pre style="white-space:pre-wrap;margin:0">'+esc(resumen(por[f]))+'</pre><button onclick="retirar(\\''+f+'\\')">Retirar de la app</button></div>'; }).join('')
    : 'Nada publicado: la app usa su horario normal.';
  document.getElementById('props').innerHTML = E.propuestas.length ? E.propuestas.map(function(p){
    var est={pendiente:'Por revisar',aprobada:'Publicada',descartada:'Descartada',error:'Error',sin_llave:'Sin lector',sin_lector:'Sin lector automático'}[p.estado]||p.estado;
    return '<div class="card"><span class="tag '+esc(p.estado)+'">'+esc(est)+'</span> <b>'+esc(p.estado_aviso)+'</b> · líneas '+
      esc((p.lineas||[]).map(nomLinea).join(', '))+'<div class="hint">Publicado: '+fecha(p.publicado)+' · leído: '+fecha(p.leido)+
      (p.modelo?' · '+esc(p.modelo):'')+'</div>'+(p.error?'<div class="prob">⚠ '+esc(p.error)+'</div>':'')+
      (p.es_tabla===false?'<div class="prob">⚠ No se encontraron horarios en la imagen: captura a mano o descarta.</div>':'')+
      '<div class="hint">'+esc(p.info)+'</div><a href="'+esc(p.imagen)+'" target="_blank"><img src="'+esc(p.imagen)+'" alt="imagen del aviso"></a>'+
      (p.notas?'<div class="hint">Notas de la lectura: '+esc(p.notas)+'</div>':'')+
      '<table><thead><tr><th>Fecha</th><th>Línea</th><th>Terminal de salida</th><th>Primera</th><th>Última</th><th></th></tr></thead><tbody id="t-'+p.id+'">'+
      (p.servicios||[]).map(fila).join('')+'</tbody></table>'+
      '<button onclick="agregar(\\''+p.id+'\\')">+ Fila</button><button class="prim" onclick="aprobar(\\''+p.id+'\\')">Aprobar y publicar</button>'+
      '<button onclick="releer(\\''+p.id+'\\')">Leer otra vez</button><button onclick="descartar(\\''+p.id+'\\')">Descartar</button></div>';
  }).join('') : '<div class="hint">Sin avisos de horario con imagen por ahora.</div>';
}
function cargar(){
  fetch('/admin/horarios/estado.json', {headers:{'X-Admin-Token': localStorage.getItem('geomb_admin_token')||''}})
    .then(function(r){ return r.json(); }).then(function(j){ if(!j.ok){ msg(j.error||'sin permiso'); return; } E=j; pintar(); });
}
cargar();
</script></body></html>"""
