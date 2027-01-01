# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_panel.py   (Blueprint de Flask)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Tres piezas del panel admin (mismo mTLS que /admin/afectacion, :8443):
#   1. Inicio (/admin): botones a todas las secciones + resumen (interruptores,
#      bloqueos, avisos manuales vigentes, versión mínima, parches de trazo,
#      mensajes programados).
#   2. Estado del servidor (en el inicio y en /admin/estado.json): disco, memoria,
#      carga, servicios systemd, último feed de unidades, archivos de
#      afectaciones y caché de voz. Solo lectura.
#   3. Mensaje a todos (/admin/mensaje): notificación a TODAS las instalaciones
#      por el tema FCM "actualizaciones" (al que la app se suscribe siempre),
#      con tipo "actualizacion" sin version_code: la app la muestra con el
#      título y el texto dados, traducidos al idioma del teléfono; al tocarla
#      abre la ficha de Play Store. Prueba en seco, envío inmediato o
#      programado a una fecha y hora de CDMX.
#
# Los mensajes programados y el historial viven en data/mensajes.json (fuera
# de git). El programador es un hilo del proceso web (gunicorn con 1 worker):
# cada mensaje se QUITA de la lista antes de enviarse, así un reinicio a media
# entrega nunca lo manda dos veces (a lo más, se pierde uno y queda en el
# historial como error).
# ============================================================
"""
  GET  /admin                     -> inicio del panel (resumen + estado del servidor).
  GET  /admin/estado.json         -> estado del servidor y resumen en JSON.
  GET  /admin/mensaje             -> formulario del mensaje a todos.
  POST /admin/mensaje/enviar      -> {"titulo", "texto", "modo": "prueba"|"ahora"|"programar",
                                      "cuando": "YYYY-MM-DDTHH:MM" (hora CDMX, solo "programar")}
  POST /admin/mensaje/cancelar    -> {"id": str}
"""

import html
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime

from flask import Blueprint, Response, request

from admin_afect import _token_ok

admin_panel_bp = Blueprint("admin_panel", __name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
MENSAJES_FILE = os.environ.get("MENSAJES_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "mensajes.json")
TEMA = "actualizaciones"
TITULO_MAX = 65
TEXTO_MAX = 240
HISTORIAL_MAX = 30
PROGRAMAR_MAX_DIAS = 60
SERVICIOS = ("metrobus-web", "metrobus-push", "mexibus-afectaciones")

_lock = threading.Lock()
_fuente_en_vivo = None      # app.py registra una función con datos del proceso web
_hilo = None


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Mexico_City")
    except Exception:
        from datetime import timedelta, timezone
        return timezone(timedelta(hours=-6))


def _fecha(ts):
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts), _tz()).strftime("%d/%m/%Y %H:%M")
    except Exception:
        return "—"


def registrar_fuente_en_vivo(fn):
    """app.py pasa una función sin argumentos que devuelve {"ultimo_feed_ts", "unidades",
       "archivos": {nombre: ruta}, "manual_file": ruta}."""
    global _fuente_en_vivo
    _fuente_en_vivo = fn


def _en_vivo():
    try:
        return (_fuente_en_vivo() if _fuente_en_vivo else {}) or {}
    except Exception:
        return {}


# --- mensajes: almacenamiento --------------------------------------------------------------
def _cargar():
    try:
        with open(MENSAJES_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return {"programados": list(d.get("programados") or []), "historial": list(d.get("historial") or [])}
    except Exception:
        return {"programados": [], "historial": []}


def _guardar(d):
    os.makedirs(os.path.dirname(MENSAJES_FILE), exist_ok=True)
    tmp = MENSAJES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, MENSAJES_FILE)


def _anotar(d, m, resultado, error=""):
    d["historial"].insert(0, {"titulo": m["titulo"], "texto": m["texto"], "enviado": int(time.time()),
                              "programado": m.get("cuando"), "resultado": resultado, "error": error})
    del d["historial"][HISTORIAL_MAX:]


def _enviar_fcm(titulo, texto, dry_run=False):
    """Manda la notificación al tema 'actualizaciones'. Devuelve el id de FCM. Lanza si falla."""
    from push_metrobus import _init   # misma inicialización de Firebase que las afectaciones
    from firebase_admin import messaging
    _init()
    msg = messaging.Message(
        topic=TEMA,
        data={"tipo": "actualizacion", "titulo": titulo, "texto": texto},
        android=messaging.AndroidConfig(priority="high"),
    )
    return messaging.send(msg, dry_run=dry_run)


def enviar_vencidos(ahora=None):
    """Manda los programados cuya hora ya llegó. Devuelve cuántos intentó."""
    ahora = time.time() if ahora is None else ahora
    with _lock:
        d = _cargar()
        vencidos = [m for m in d["programados"] if float(m.get("cuando", 0)) <= ahora]
        if not vencidos:
            return 0
        # Se quitan ANTES de enviar: un reinicio a media entrega nunca duplica el mensaje.
        d["programados"] = [m for m in d["programados"] if m not in vencidos]
        _guardar(d)
    for m in vencidos:
        try:
            fid = _enviar_fcm(m["titulo"], m["texto"])
            resultado, error = "enviado", ""
            print(f"[admin_panel] mensaje programado enviado: {fid}", flush=True)
        except Exception as e:
            resultado, error = "error", str(e)[:200]
            print(f"[admin_panel] error al enviar mensaje programado: {e}", flush=True)
        with _lock:
            d = _cargar()
            _anotar(d, m, resultado, error)
            _guardar(d)
    return len(vencidos)


def iniciar_programador(cada_s=20):
    """Hilo que revisa los mensajes programados. app.py lo llama una vez (gunicorn -w 1)."""
    global _hilo
    if _hilo and _hilo.is_alive():
        return

    def bucle():
        while True:
            try:
                enviar_vencidos()
            except Exception as e:
                print(f"[admin_panel] programador: {e}", flush=True)
            time.sleep(cada_s)

    _hilo = threading.Thread(target=bucle, name="mensajes-programados", daemon=True)
    _hilo.start()


# --- estado del servidor y resumen ---------------------------------------------------------
def _memoria():
    try:
        datos = {}
        with open("/proc/meminfo") as f:
            for linea in f:
                k, v = linea.split(":", 1)
                datos[k] = int(v.split()[0]) * 1024
        return {"total": datos["MemTotal"], "disponible": datos.get("MemAvailable", datos.get("MemFree", 0))}
    except Exception:
        return None


def _servicio(nombre):
    try:
        r = subprocess.run(["systemctl", "is-active", nombre], capture_output=True, text=True, timeout=3)
        return (r.stdout or r.stderr).strip() or "desconocido"
    except Exception:
        return "desconocido"


def _cache_voz():
    d = os.environ.get("TTS_CACHE", "").strip() or os.path.join(APP_DIR, "tts_cache")
    n, tam = 0, 0
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.is_file() and e.name.endswith(".mp3"):
                    n += 1
                    tam += e.stat().st_size
    except OSError:
        return None
    return {"frases": n, "bytes": tam}


def estado_servidor():
    vivo = _en_vivo()
    disco = None
    try:
        u = shutil.disk_usage(APP_DIR)
        disco = {"total": u.total, "libre": u.free}
    except Exception:
        pass
    try:
        carga = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        carga = None
    try:
        with open("/proc/uptime") as f:
            encendido_s = int(float(f.read().split()[0]))
    except Exception:
        encendido_s = None
    archivos = {}
    for nombre, ruta in (vivo.get("archivos") or {}).items():
        try:
            archivos[nombre] = int(os.path.getmtime(ruta))
        except OSError:
            archivos[nombre] = None
    return {
        "hora": int(time.time()),
        "disco": disco, "memoria": _memoria(), "carga": carga, "encendido_s": encendido_s,
        "servicios": {s: _servicio(s) for s in SERVICIOS},
        "unidades": {"en_vivo": vivo.get("unidades"), "ultimo_feed": vivo.get("ultimo_feed_ts")},
        "archivos": archivos,
        "voz": _cache_voz(),
    }


def resumen():
    r = {}
    try:
        import admin_servicio
        r["servicio"] = admin_servicio.estado()
    except Exception:
        r["servicio"] = None
    try:
        import admin_bloqueos
        b = admin_bloqueos.cargar()
        r["bloqueos"] = {"dispositivos": len(b.get("dispositivos") or []), "redes": len(b.get("redes") or [])}
    except Exception:
        r["bloqueos"] = None
    try:
        import admin_version
        r["version_minima"] = admin_version.minima_vigente()
    except Exception:
        r["version_minima"] = None
    try:
        import admin_trazos
        r["parches_trazo"] = len(admin_trazos.cargar_patches_vigentes())
    except Exception:
        r["parches_trazo"] = None
    manual = _en_vivo().get("manual_file")
    try:
        with open(manual, encoding="utf-8") as f:
            ahora = time.time()
            r["avisos_manuales"] = sum(1 for m in json.load(f) if float(m.get("expira", 0)) > ahora)
    except Exception:
        r["avisos_manuales"] = 0 if manual else None
    d = _cargar()
    r["mensajes_programados"] = len(d["programados"])
    return r


# --- rutas ---------------------------------------------------------------------------------
def _no_autorizado():
    return Response("No autorizado", status=403, mimetype="text/plain")


@admin_panel_bp.route("/admin", methods=["GET"])
@admin_panel_bp.route("/admin/", methods=["GET"])
def inicio():
    if not _token_ok():
        return _no_autorizado()
    return Response(_html_inicio(resumen(), estado_servidor()), mimetype="text/html",
                    headers={"Cache-Control": "no-store"})


@admin_panel_bp.route("/admin/estado.json", methods=["GET"])
def estado_json():
    if not _token_ok():
        return {"error": "no autorizado"}, 403
    return Response(json.dumps({"resumen": resumen(), "servidor": estado_servidor()}, ensure_ascii=False),
                    mimetype="application/json", headers={"Cache-Control": "no-store"})


@admin_panel_bp.route("/admin/mensaje", methods=["GET"])
def mensaje_form():
    if not _token_ok():
        return _no_autorizado()
    return Response(_html_mensaje(_cargar()), mimetype="text/html", headers={"Cache-Control": "no-store"})


def _hora_cdmx(texto):
    """'YYYY-MM-DDTHH:MM' en hora de CDMX → epoch, o None si no es válida."""
    try:
        dt = datetime.strptime((texto or "").strip()[:16], "%Y-%m-%dT%H:%M")
        return dt.replace(tzinfo=_tz()).timestamp()
    except Exception:
        return None


@admin_panel_bp.route("/admin/mensaje/enviar", methods=["POST"])
def mensaje_enviar():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    body = request.get_json(silent=True) or {}
    titulo = " ".join(str(body.get("titulo") or "").split())
    texto = str(body.get("texto") or "").strip()
    modo = body.get("modo")
    if not titulo or not texto:
        return {"ok": False, "error": "falta el título o el texto"}, 400
    if len(titulo) > TITULO_MAX or len(texto) > TEXTO_MAX:
        return {"ok": False, "error": f"máximo {TITULO_MAX} caracteres de título y {TEXTO_MAX} de texto"}, 400
    if modo not in ("prueba", "ahora", "programar"):
        return {"ok": False, "error": "modo inválido"}, 400

    if modo == "programar":
        cuando = _hora_cdmx(body.get("cuando"))
        ahora = time.time()
        if cuando is None:
            return {"ok": False, "error": "fecha y hora inválidas"}, 400
        if cuando <= ahora + 30:
            return {"ok": False, "error": "esa hora ya pasó (hora de CDMX)"}, 400
        if cuando > ahora + PROGRAMAR_MAX_DIAS * 86400:
            return {"ok": False, "error": f"máximo {PROGRAMAR_MAX_DIAS} días adelante"}, 400
        m = {"id": secrets.token_hex(6), "titulo": titulo, "texto": texto,
             "cuando": int(cuando), "creado": int(ahora)}
        with _lock:
            d = _cargar()
            d["programados"].append(m)
            d["programados"].sort(key=lambda x: x["cuando"])
            _guardar(d)
        return {"ok": True, "modo": modo, "id": m["id"], "cuando": _fecha(cuando)}

    try:
        fid = _enviar_fcm(titulo, texto, dry_run=(modo == "prueba"))
    except Exception as e:
        if modo == "ahora":
            with _lock:
                d = _cargar()
                _anotar(d, {"titulo": titulo, "texto": texto}, "error", str(e)[:200])
                _guardar(d)
        return {"ok": False, "error": f"Firebase: {str(e)[:200]}"}, 502
    if modo == "ahora":
        with _lock:
            d = _cargar()
            _anotar(d, {"titulo": titulo, "texto": texto}, "enviado")
            _guardar(d)
    return {"ok": True, "modo": modo, "fcm": fid}


@admin_panel_bp.route("/admin/mensaje/cancelar", methods=["POST"])
def mensaje_cancelar():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    ident = str((request.get_json(silent=True) or {}).get("id") or "")
    with _lock:
        d = _cargar()
        antes = len(d["programados"])
        d["programados"] = [m for m in d["programados"] if m.get("id") != ident]
        if len(d["programados"]) == antes:
            return {"ok": False, "error": "ese mensaje ya no está programado"}, 404
        _guardar(d)
    return {"ok": True}


# --- HTML ----------------------------------------------------------------------------------
_ESTILO = """<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
 :root{color-scheme:dark}
 *{box-sizing:border-box}
 body{margin:0;font:16px/1.4 system-ui,Segoe UI,Roboto,sans-serif;background:#111;color:#eee;padding:16px;max-width:760px;margin:auto}
 h1{font-size:20px;margin:.2em 0 .6em} h2{font-size:16px;margin:1.4em 0 .5em;color:#ccc}
 a{color:#ff8a80}
 .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:10px}
 .btn{display:block;padding:14px;border-radius:12px;background:#1c1c1c;border:1px solid #333;color:#eee;text-decoration:none}
 .btn b{display:block} .btn span{font-size:12px;color:#999}
 table{width:100%;border-collapse:collapse;font-size:14px}
 td{padding:7px 6px;border-bottom:1px solid #262626;vertical-align:top} td:first-child{color:#aaa;width:45%}
 .ok{color:#9be7a6} .mal{color:#ff8a80} .aviso{color:#ffd180}
 label{display:block;margin:.8em 0 .25em;font-size:13px;color:#bbb}
 input,textarea{width:100%;padding:12px;border-radius:10px;border:1px solid #333;background:#1c1c1c;color:#eee;font:inherit}
 textarea{min-height:90px}
 .modos label{display:flex;gap:8px;align-items:center;font-size:15px;color:#eee;margin:.4em 0}
 .modos input{width:auto}
 button{margin-top:14px;width:100%;padding:15px;border:0;border-radius:12px;background:#D40D0D;color:#fff;font-size:17px;font-weight:600}
 button.sec{background:#333;font-size:14px;padding:8px;width:auto;margin:0}
 #msg{margin-top:14px;padding:12px;border-radius:10px;display:none;font-size:14px}
 .okm{background:#123d1a;color:#9be7a6}.errm{background:#3d1212;color:#e79b9b}
 .hint{font-size:12px;color:#888;margin-top:4px}
 .item{background:#1c1c1c;border:1px solid #333;border-radius:12px;padding:12px;margin:8px 0}
 .item small{color:#999}
</style>"""


def _e(s):
    return html.escape(str(s if s is not None else ""), quote=True)


def _tam(b):
    if b is None:
        return "—"
    for u in ("B", "KB", "MB", "GB"):
        if b < 1024 or u == "GB":
            return f"{b:.1f} {u}" if u != "B" else f"{b} B"
        b /= 1024


def _hace(ts, ahora):
    if not ts:
        return "<span class='mal'>nunca</span>"
    s = int(ahora - float(ts))
    txt = f"hace {s} s" if s < 90 else f"hace {s // 60} min" if s < 5400 else f"hace {s // 3600} h"
    return f"{_e(_fecha(ts))} ({txt})"


def _html_inicio(r, e):
    ahora = e["hora"]
    serv = r.get("servicio") or {}
    def sw(v, si="encendido", no="APAGADO", malo_si_no=True):
        if v is None:
            return "—"
        return f"<span class='ok'>{si}</span>" if v else f"<span class='{'mal' if malo_si_no else 'aviso'}'>{no}</span>"
    filas_res = [
        ("Ubicación de las unidades", sw(serv.get("unidades"))),
        ("Web", "<span class='mal'>EN SOPORTE</span>" if serv.get("web_soporte") else "<span class='ok'>abierta</span>"),
        ("Voz nueva", sw(serv.get("voz_nueva"))),
        ("Feed Mexibús", sw(serv.get("feed_mexibus"))),
        ("Didit", sw(serv.get("didit"))),
        ("Bloqueos", "—" if r.get("bloqueos") is None else
         f"{r['bloqueos']['dispositivos']} dispositivo(s) · {r['bloqueos']['redes']} red(es)"),
        ("Avisos manuales vigentes", _e(r.get("avisos_manuales", "—"))),
        ("Parches de trazo vigentes", _e(r.get("parches_trazo", "—"))),
        ("Versión mínima de la app", _e(r.get("version_minima") or "sin mínimo")),
        ("Mensajes programados", _e(r.get("mensajes_programados", 0))),
    ]
    disco, mem = e.get("disco"), e.get("memoria")
    filas_srv = []
    if disco:
        libre_pct = 100 * disco["libre"] / disco["total"] if disco["total"] else 0
        cls = "mal" if libre_pct < 10 else "aviso" if libre_pct < 20 else "ok"
        filas_srv.append(("Disco libre", f"<span class='{cls}'>{_tam(disco['libre'])}</span> de {_tam(disco['total'])} ({libre_pct:.0f}%)"))
    if mem:
        filas_srv.append(("Memoria disponible", f"{_tam(mem['disponible'])} de {_tam(mem['total'])}"))
    if e.get("carga"):
        filas_srv.append(("Carga (1/5/15 min)", " / ".join(str(x) for x in e["carga"])))
    if e.get("encendido_s") is not None:
        s = e["encendido_s"]
        filas_srv.append(("Servidor encendido", f"{s // 86400} d {s % 86400 // 3600} h"))
    for nombre, est in e["servicios"].items():
        filas_srv.append((nombre, f"<span class='{'ok' if est == 'active' else 'mal'}'>{_e(est)}</span>"))
    u = e.get("unidades") or {}
    filas_srv.append(("Unidades en vivo", _e(u.get("en_vivo") if u.get("en_vivo") is not None else "—")))
    filas_srv.append(("Último feed de unidades", _hace(u.get("ultimo_feed"), ahora)))
    for nombre, ts in (e.get("archivos") or {}).items():
        filas_srv.append((f"Actualizado: {_e(nombre)}", _hace(ts, ahora)))
    if e.get("voz"):
        filas_srv.append(("Caché de voz", f"{e['voz']['frases']} frases · {_tam(e['voz']['bytes'])}"))
    tabla = lambda filas: "<table>" + "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in filas) + "</table>"
    botones = [
        ("/admin/afectacion", "Afectación", "aviso manual a una línea"),
        ("/admin/mensaje", "Mensaje a todos", "notificación general"),
        ("/admin/servicio", "Servicio", "interruptores"),
        ("/admin/bloqueos", "Bloqueos", "dispositivos y redes"),
        ("/admin/version", "Versión", "versión mínima de la app"),
        ("/admin/trazos", "Trazos", "desvíos temporales"),
        ("/admin/horarios", "Horarios", "especiales leídos de avisos"),
        ("/admin/contingencia", "Contingencia", "modos con fin automático"),
        ("/admin/acciones", "Acciones", "reiniciar y forzar"),
        ("/admin/alertas", "Alertas", "avisos cuando algo falla"),
        ("/admin/bitacora", "Bitácora", "historial y deshacer"),
        ("/admin/supervisores", "Supervisores", "superusuarios por línea"),
        ("/admin/sup/unidades", "Unidades", "guardadas / fuera de servicio"),
    ]
    grid = "".join(f"<a class='btn' href='{h}'><b>{t}</b><span>{d}</span></a>" for h, t, d in botones)
    return f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Panel</title></head><body>
<h1>Panel de GeoMB</h1>
{_aviso_contingencia()}<div class="grid">{grid}</div>
<h2>Resumen</h2>{tabla(filas_res)}
<h2>Estado del servidor</h2>{tabla(filas_srv)}
<p class="hint">Hora del servidor (CDMX): {_e(_fecha(ahora))} · <a href="/admin/">Actualizar</a> ·
<a href="/admin/estado.json">JSON</a></p>
</body></html>"""


def _aviso_contingencia():
    try:
        import admin_contingencia
        d = admin_contingencia.activo()
    except Exception:
        d = None
    if not d:
        return ""
    nombre = admin_contingencia.MODOS[d["modo"]]["nombre"]
    return (f"<div class='item' style='border-color:#D40D0D'><b>Modo activo: {_e(nombre)}</b> · termina el "
            f"{_e(_fecha(d['hasta']))} · <a href='/admin/contingencia' style='color:#fff'>ver</a></div>")


def _html_mensaje(d):
    prog = "".join(
        f"<div class='item'><b>{_e(m['titulo'])}</b><br>{_e(m['texto'])}<br>"
        f"<small>Sale el {_e(_fecha(m['cuando']))} (CDMX)</small><br>"
        f"<button class='sec' data-id='{_e(m['id'])}'>Cancelar</button></div>"
        for m in d["programados"]) or "<p class='hint'>No hay mensajes programados.</p>"
    hist = "".join(
        f"<div class='item'><b>{_e(m['titulo'])}</b> · "
        f"<span class='{'ok' if m.get('resultado') == 'enviado' else 'mal'}'>{_e(m.get('resultado'))}</span><br>"
        f"{_e(m['texto'])}<br><small>{_e(_fecha(m.get('enviado')))}"
        f"{' · ' + _e(m['error']) if m.get('error') else ''}</small></div>"
        for m in d["historial"][:10]) or "<p class='hint'>Todavía no se ha mandado ninguno desde el panel.</p>"
    return f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Mensaje a todos</title></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Mensaje a todos los usuarios</h1>
<p class="hint">Llega como notificación a todas las instalaciones de la app (tema «{TEMA}»), traducida al idioma
del teléfono. Al tocarla se abre la ficha de GeoMB en Play Store. Una vez enviada no se puede retirar.</p>

<label>Token de admin (opcional, con certificado no hace falta)</label>
<input id="token" type="password" autocomplete="off" placeholder="solo si no usas certificado">

<label>Título (máx. {TITULO_MAX})</label>
<input id="titulo" maxlength="{TITULO_MAX}" placeholder="p. ej. ¡Feliz año nuevo! 🎉">
<label>Texto (máx. {TEXTO_MAX})</label>
<textarea id="texto" maxlength="{TEXTO_MAX}" placeholder="Lo que verá el usuario al desplegar la notificación"></textarea>

<div class="modos">
<label><input type="radio" name="modo" value="prueba" checked> Prueba en seco (Firebase lo valida, no se envía)</label>
<label><input type="radio" name="modo" value="ahora"> Enviar ahora</label>
<label><input type="radio" name="modo" value="programar"> Programar (hora de CDMX)</label>
</div>
<input id="cuando" type="datetime-local">

<button id="btnEnviar">Continuar</button>
<div id="msg"></div>

<h2>Programados</h2>{prog}
<h2>Últimos enviados</h2>{hist}
<script>
 var tk = document.getElementById('token');
 tk.value = localStorage.getItem('geomb_admin_token') || '';
 tk.addEventListener('change', function(){{ localStorage.setItem('geomb_admin_token', tk.value); }});
 function aviso(ok, t){{ var m = document.getElementById('msg'); m.style.display = 'block'; m.className = ok ? 'okm' : 'errm'; m.textContent = t; }}
 function post(url, datos){{
  return fetch(url, {{method:'POST', headers:{{'Content-Type':'application/json','X-Admin-Token': tk.value}},
    body: JSON.stringify(datos)}}).then(function(r){{ return r.json().then(function(j){{ return {{s:r.status, j:j}}; }}); }});
 }}
 document.getElementById('btnEnviar').addEventListener('click', function(){{
  var modo = document.querySelector('input[name=modo]:checked').value;
  var datos = {{titulo: document.getElementById('titulo').value, texto: document.getElementById('texto').value,
               modo: modo, cuando: document.getElementById('cuando').value}};
  if (modo === 'ahora' && !confirm('¿Mandar ESTE mensaje a TODOS los usuarios ahora? No se puede retirar.')) return;
  if (modo === 'programar' && !confirm('¿Programar este mensaje para todos los usuarios el ' + datos.cuando.replace('T', ' ') + ' (CDMX)?')) return;
  post('/admin/mensaje/enviar', datos).then(function(x){{
   if (!x.j.ok) return aviso(false, '⚠ ' + (x.j.error || ('error ' + x.s)));
   if (x.j.modo === 'prueba') aviso(true, '✅ Prueba correcta: Firebase aceptó el mensaje (no se envió).');
   else if (x.j.modo === 'ahora') {{ aviso(true, '✅ Enviado a todos los usuarios.'); setTimeout(function(){{ location.reload(); }}, 1500); }}
   else {{ aviso(true, '✅ Programado para el ' + x.j.cuando + ' (CDMX).'); setTimeout(function(){{ location.reload(); }}, 1500); }}
  }}).catch(function(e){{ aviso(false, '⚠ ' + e); }});
 }});
 document.querySelectorAll('button[data-id]').forEach(function(b){{
  b.addEventListener('click', function(){{
   if (!confirm('¿Cancelar este mensaje programado?')) return;
   post('/admin/mensaje/cancelar', {{id: b.dataset.id}}).then(function(x){{
    if (x.j.ok) location.reload(); else aviso(false, '⚠ ' + (x.j.error || ('error ' + x.s)));
   }});
  }});
 }});
</script>
</body></html>"""
