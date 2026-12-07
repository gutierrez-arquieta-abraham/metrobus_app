# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : dtu_backend.py   (Blueprint de Flask)
# PROYECTO : Proyecto DTU (ICE Impulsa) — vive en el backend GeoMB (EC2)
# ============================================================
#
# DESCRIPCIÓN:
#
# Recibe por HTTPS (puerto 443, el mismo nginx de geomb.duckdns.org; no abre
# puertos nuevos en AWS) los objetos JSON que mandan los ESP32 del Proyecto DTU
# (medidor del tanque y carro de riego) y los guarda para que la app los lea
# aunque el teléfono no esté en la misma red Wi-Fi que el ESP32.
#
#   POST /api/dtu/<dispositivo>            guarda una lectura (JSON objeto)
#   GET  /api/dtu/<dispositivo>/ultimo     última lectura + recibido_ts
#   GET  /api/dtu/<dispositivo>/historial  ?limite=100&desde=<epoch s>
#   GET  /api/dtu/estado                   resumen: última hora de cada dispositivo
#
# <dispositivo>: letras, números, "_" o "-" (ej. tanque, carro, tanque_casa).
#
# Seguridad — firma HMAC por dispositivo (la clave NUNCA viaja por la red):
#   X-DTU-Id    : quién firma ("tanque", "carro", "app", ...)
#   X-DTU-Ts    : hora UNIX en segundos (el ESP32 la toma por NTP)
#   X-DTU-Nonce : 8-64 caracteres hex al azar, distinto en cada petición
#   X-DTU-Firma : hex( HMAC-SHA256( clave, METODO \n RUTA \n TS \n NONCE \n SHA256hex(cuerpo) ) )
#                 RUTA = path + "?" + query (si hay query).
# Claves en el entorno del EC2 (geomb.env), una por id: DTU_CLAVE_TANQUE, DTU_CLAVE_CARRO,
# DTU_CLAVE_APP ... (las genera deploy_backend.sh). Permisos:
#   - un dispositivo solo escribe/lee SUS lecturas (/api/dtu/<su id>...)
#   - "app" solo lee (todos los dispositivos y /api/dtu/estado); no puede escribir
# La firma vale ±5 min y no se acepta dos veces (anti-repetición). Sin clave
# configurada para ese id -> 401. Independiente de ADMIN_TOKEN/MB_SCRAPE_TOKEN.
# Límite de 8 KB por lectura y tope de filas por dispositivo (disco del EC2 chico).
# ============================================================
import contextlib
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

from flask import Blueprint, jsonify, request

dtu_bp = Blueprint("dtu_backend", __name__)

_DB_PATH = Path(os.environ.get("DTU_DB", Path(__file__).resolve().parent / "dtu.db"))
_lock = threading.Lock()

MAX_BYTES = 8 * 1024                                     # por lectura
MAX_FILAS = int(os.environ.get("DTU_MAX_FILAS", "20000"))  # por dispositivo (~2 semanas a 1/min)
MAX_DISPOSITIVOS = 20
LIMITE_HISTORIAL = 1000
_NOMBRE_OK = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
VENTANA_S = 300                       # tolerancia de reloj entre el ESP32/teléfono y el servidor
ID_LECTOR = "app"                     # id con permiso de solo lectura sobre todos los dispositivos
_firmas_vistas = {}                   # firma -> ts (anti-repetición, se purga solo)
_firmas_lock = threading.Lock()


def _abrir() -> sqlite3.Connection:
    con = sqlite3.connect(_DB_PATH, timeout=5)
    con.execute(
        "CREATE TABLE IF NOT EXISTS dtu_lecturas ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  dispositivo TEXT NOT NULL,"
        "  recibido_ts INTEGER NOT NULL,"
        "  datos TEXT NOT NULL"
        ")"
    )
    con.execute("CREATE INDEX IF NOT EXISTS ix_dtu_disp_ts ON dtu_lecturas (dispositivo, recibido_ts)")
    return con


@contextlib.contextmanager
def _conexion():
    """Conexión que se CIERRA al salir del 'with' (mismo patrón que device_alertas)."""
    con = _abrir()
    try:
        with con:
            yield con
    finally:
        con.close()


def _clave(id_firmante):
    if not _NOMBRE_OK.match(id_firmante or ""):
        return None
    valor = os.environ.get("DTU_CLAVE_" + id_firmante.upper().replace("-", "_"), "").strip()
    return valor.encode() if len(valor) >= 32 else None      # claves cortas = no configurada


_NONCE_OK = re.compile(r"^[0-9a-fA-F]{8,64}$")


def firmar(clave: bytes, metodo: str, ruta: str, ts: int, nonce: str, cuerpo: bytes) -> str:
    """Misma firma que calculan el ESP32 (firmware/comun/nube.py) y la app (NubeDTU.java)."""
    mensaje = "\n".join([metodo.upper(), ruta, str(ts), nonce, hashlib.sha256(cuerpo).hexdigest()])
    return hmac.new(clave, mensaje.encode(), hashlib.sha256).hexdigest()


def _autenticar(cuerpo: bytes = b""):
    """Devuelve el id firmante si la firma es válida, si no None."""
    id_firmante = request.headers.get("X-DTU-Id", "")
    clave = _clave(id_firmante)
    if clave is None:
        return None
    try:
        ts = int(request.headers.get("X-DTU-Ts", ""))
    except ValueError:
        return None
    nonce = request.headers.get("X-DTU-Nonce", "")
    if not _NONCE_OK.match(nonce):
        return None
    ahora = int(time.time())
    if abs(ahora - ts) > VENTANA_S:
        return None
    ruta = request.path + ("?" + request.query_string.decode() if request.query_string else "")
    esperada = firmar(clave, request.method, ruta, ts, nonce, cuerpo)
    dada = request.headers.get("X-DTU-Firma", "").lower()
    if not hmac.compare_digest(dada.encode(), esperada.encode()):
        return None
    with _firmas_lock:
        for f, t in list(_firmas_vistas.items()):
            if ahora - t > 2 * VENTANA_S:
                del _firmas_vistas[f]
        if dada in _firmas_vistas:
            return None                                    # misma petición reenviada
        _firmas_vistas[dada] = ts
    return id_firmante


def _puede_leer(id_firmante, dispositivo):
    return id_firmante in (ID_LECTOR, dispositivo)


def _error(mensaje, codigo):
    return jsonify({"ok": False, "error": mensaje}), codigo


@dtu_bp.route("/api/dtu/<dispositivo>", methods=["POST"])
def recibir(dispositivo):
    if not _NOMBRE_OK.match(dispositivo):
        return _error("nombre de dispositivo invalido", 400)
    if request.content_length is not None and request.content_length > MAX_BYTES:
        return _error("lectura demasiado grande (max 8 KB)", 413)
    crudo = request.get_data(cache=False)
    if len(crudo) > MAX_BYTES:
        return _error("lectura demasiado grande (max 8 KB)", 413)
    id_firmante = _autenticar(crudo)
    if id_firmante is None:
        return _error("no autorizado", 401)
    if id_firmante != dispositivo:                  # "app" ni otro dispositivo escriben aquí
        return _error("sin permiso para escribir en este dispositivo", 403)
    try:
        datos = json.loads(crudo or b"null")
    except ValueError:
        return _error("JSON invalido", 400)
    if not isinstance(datos, dict):
        return _error("se espera un objeto JSON", 400)

    ahora = int(time.time())
    texto = json.dumps(datos, ensure_ascii=False, separators=(",", ":"))
    with _lock, _conexion() as con:
        existe = con.execute("SELECT 1 FROM dtu_lecturas WHERE dispositivo=? LIMIT 1", (dispositivo,)).fetchone()
        if not existe:
            n = con.execute("SELECT COUNT(DISTINCT dispositivo) FROM dtu_lecturas").fetchone()[0]
            if n >= MAX_DISPOSITIVOS:
                return _error("demasiados dispositivos", 429)
        con.execute("INSERT INTO dtu_lecturas (dispositivo, recibido_ts, datos) VALUES (?,?,?)",
                    (dispositivo, ahora, texto))
        # Tope de filas: borra las más viejas de ESTE dispositivo
        con.execute(
            "DELETE FROM dtu_lecturas WHERE dispositivo=? AND id <= ("
            "  SELECT id FROM dtu_lecturas WHERE dispositivo=? ORDER BY id DESC LIMIT 1 OFFSET ?)",
            (dispositivo, dispositivo, MAX_FILAS))
    return jsonify({"ok": True, "recibido_ts": ahora})


def _fila_a_json(fila):
    recibido_ts, datos = fila
    return {"recibido_ts": recibido_ts, "datos": json.loads(datos)}


@dtu_bp.route("/api/dtu/<dispositivo>/ultimo", methods=["GET"])
def ultimo(dispositivo):
    if not _NOMBRE_OK.match(dispositivo):
        return _error("nombre de dispositivo invalido", 400)
    id_firmante = _autenticar()
    if id_firmante is None:
        return _error("no autorizado", 401)
    if not _puede_leer(id_firmante, dispositivo):
        return _error("sin permiso", 403)
    with _conexion() as con:
        fila = con.execute(
            "SELECT recibido_ts, datos FROM dtu_lecturas WHERE dispositivo=? ORDER BY id DESC LIMIT 1",
            (dispositivo,)).fetchone()
    if not fila:
        return _error("sin lecturas", 404)
    r = _fila_a_json(fila)
    r["ok"] = True
    r["edad_s"] = int(time.time()) - r["recibido_ts"]
    return jsonify(r)


@dtu_bp.route("/api/dtu/<dispositivo>/historial", methods=["GET"])
def historial(dispositivo):
    if not _NOMBRE_OK.match(dispositivo):
        return _error("nombre de dispositivo invalido", 400)
    id_firmante = _autenticar()
    if id_firmante is None:
        return _error("no autorizado", 401)
    if not _puede_leer(id_firmante, dispositivo):
        return _error("sin permiso", 403)
    try:
        limite = max(1, min(LIMITE_HISTORIAL, int(request.args.get("limite", 100))))
        desde = int(request.args.get("desde", 0))
    except ValueError:
        return _error("limite/desde invalidos", 400)
    with _conexion() as con:
        filas = con.execute(
            "SELECT recibido_ts, datos FROM dtu_lecturas WHERE dispositivo=? AND recibido_ts>=? "
            "ORDER BY id DESC LIMIT ?", (dispositivo, desde, limite)).fetchall()
    lecturas = [_fila_a_json(f) for f in reversed(filas)]     # de la más vieja a la más nueva
    return jsonify({"ok": True, "dispositivo": dispositivo, "lecturas": lecturas})


@dtu_bp.route("/api/dtu/estado", methods=["GET"])
def estado():
    id_firmante = _autenticar()
    if id_firmante is None:
        return _error("no autorizado", 401)
    if id_firmante != ID_LECTOR:
        return _error("sin permiso", 403)
    with _conexion() as con:
        filas = con.execute(
            "SELECT dispositivo, MAX(recibido_ts), COUNT(*) FROM dtu_lecturas GROUP BY dispositivo").fetchall()
    ahora = int(time.time())
    return jsonify({"ok": True, "dispositivos": [
        {"dispositivo": d, "ultimo_ts": ts, "edad_s": ahora - ts, "lecturas": n} for d, ts, n in filas]})
