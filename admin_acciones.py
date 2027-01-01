# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_acciones.py   (Blueprint de Flask)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Acciones sobre el servidor desde el panel (mismo mTLS), cada una con confirmación:
#   - Reiniciar un servicio de una LISTA CERRADA (metrobus-push, mexibus-afectaciones,
#     metrobus-web) con "sudo -n systemctl restart". El web se reinicia a sí mismo con
#     unos segundos de retraso (systemd-run) para que la respuesta alcance a salir.
#     Necesita que el usuario del servicio pueda usar sudo sin contraseña para esos
#     comandos (en la imagen de Oracle, ubuntu ya puede; si no, el panel lo dice).
#   - Forzar: pedir de nuevo la liga de Sonda (partnerValidation), bajar el GTFS
#     estático ahora (jornadas) y releer los feeds de Mexibús (= reiniciar su servicio).
#
# Nunca ejecuta nada que no esté en las listas de abajo; no hay texto libre.
# Cada acción queda en la bitácora. Entre dos acciones iguales deben pasar 20 s.
# ============================================================
"""
  GET  /admin/acciones            -> botones.
  POST /admin/acciones/ejecutar   -> {"accion": "reiniciar"|"forzar", "objetivo": str}
"""

import subprocess
import threading
import time

from flask import Blueprint, Response, request

from admin_afect import _token_ok

admin_acciones_bp = Blueprint("admin_acciones", __name__)

SERVICIOS = {
    "metrobus-push": "Push de Metrobús (estado del servicio, elevadores, alertas de unidad cercana).",
    "mexibus-afectaciones": "Feed de afectaciones de Mexibús (RSS). Al reiniciar vuelve a leer los feeds enseguida.",
    "metrobus-web": "Servidor web y datos en vivo. La app y la web dejan de responder unos 5–10 s.",
}
FORZAR = {
    "sonda": "Pedir de nuevo la liga de Sonda (tiempo real). Úsalo si las unidades dejaron de actualizarse.",
    "gtfs": "Bajar ahora el GTFS estático de Sonda y regenerar los letreros (origen/destino) de las rutas.",
    "feeds": "Releer ahora los feeds de afectaciones de Mexibús (reinicia ese servicio).",
}
ESPERA_S = 20

_ultimo = {}
_lock = threading.Lock()
_callbacks = {}     # app.py registra "sonda" y "gtfs"


def registrar_callback(nombre, fn):
    _callbacks[nombre] = fn


def _anotar(nota):
    try:
        import admin_bitacora
        admin_bitacora.registrar("acciones", None, None, request.path, nota=nota)
    except Exception:
        pass


def _sudo(args, timeout=40):
    try:
        r = subprocess.run(["sudo", "-n"] + args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return False, "sudo no está disponible"
    except subprocess.TimeoutExpired:
        return False, "el comando tardó demasiado"
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        if "password" in err.lower():
            return False, "el servidor no permite sudo sin contraseña para esto (ver docs/SESION_2027-01_oracle.md)"
        return False, err[:200] or f"código {r.returncode}"
    return True, ""


def reiniciar(servicio):
    if servicio not in SERVICIOS:
        return False, "servicio no permitido"
    if servicio == "metrobus-web":
        # Este mismo proceso: se programa con 3 s de retraso para que la respuesta salga.
        return _sudo(["systemd-run", "--on-active=3", f"--unit=geomb-reinicio-web-{int(time.time())}",
                      "/usr/bin/systemctl", "restart", "metrobus-web"])
    return _sudo(["systemctl", "restart", servicio])


def forzar(objetivo):
    if objetivo == "feeds":
        return reiniciar("mexibus-afectaciones")
    fn = _callbacks.get(objetivo)
    if not fn:
        return False, "esta acción no está disponible en este servidor"
    if objetivo == "gtfs":
        # La descarga puede tardar hasta 2 min: en segundo plano.
        threading.Thread(target=fn, name="forzar-gtfs", daemon=True).start()
        return True, "descargando en segundo plano; el resultado sale en el registro del servicio"
    try:
        return (True, "") if fn() else (False, "Sonda no entregó una liga nueva (ver el registro del servicio)")
    except Exception as e:
        return False, str(e)[:200]


@admin_acciones_bp.route("/admin/acciones", methods=["GET"])
def pagina():
    if not _token_ok():
        return Response("No autorizado", status=403, mimetype="text/plain")
    return Response(_html(), mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_acciones_bp.route("/admin/acciones/ejecutar", methods=["POST"])
def ejecutar():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    body = request.get_json(silent=True) or {}
    accion, objetivo = body.get("accion"), str(body.get("objetivo") or "")
    if accion not in ("reiniciar", "forzar") or objetivo not in (SERVICIOS if accion == "reiniciar" else FORZAR):
        return {"ok": False, "error": "acción no permitida"}, 400
    clave = f"{accion}:{objetivo}"
    with _lock:
        if time.time() - _ultimo.get(clave, 0) < ESPERA_S:
            return {"ok": False, "error": f"espera {ESPERA_S} s entre dos acciones iguales"}, 429
        _ultimo[clave] = time.time()
    ok, detalle = reiniciar(objetivo) if accion == "reiniciar" else forzar(objetivo)
    _anotar(f"{accion} {objetivo}: {'ok' if ok else 'falló'}{' — ' + detalle if detalle else ''}")
    return ({"ok": True, "detalle": detalle}, 200) if ok else ({"ok": False, "error": detalle}, 502)


def _html():
    from admin_panel import _ESTILO
    bloque = lambda acc, dic, verbo: "".join(
        f"<div class='item'><b>{verbo} {k}</b><br><small>{v}</small><br>"
        f"<button class='sec' data-acc='{acc}' data-obj='{k}' data-desc='{v}'>{verbo}</button></div>"
        for k, v in dic.items())
    return f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Acciones</title></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Acciones del servidor</h1>
<p class="hint">Cada botón pide confirmación y queda en la bitácora. Entre dos acciones iguales deben pasar {ESPERA_S} s.</p>
<div id="msg"></div>
<h2>Forzar actualizaciones</h2>
{bloque("forzar", {k: v for k, v in FORZAR.items()}, "Forzar")}
<h2>Reiniciar servicios</h2>
{bloque("reiniciar", SERVICIOS, "Reiniciar")}
<script>
 var tk = localStorage.getItem('geomb_admin_token') || '';
 function aviso(ok, t){{ var m = document.getElementById('msg'); m.style.display = 'block'; m.className = ok ? 'okm' : 'errm'; m.textContent = t; window.scrollTo(0,0); }}
 document.querySelectorAll('button[data-acc]').forEach(function(b){{
  b.addEventListener('click', function(){{
   var acc = b.dataset.acc, obj = b.dataset.obj;
   var txt = (acc === 'reiniciar' ? '¿Reiniciar ' : '¿Forzar ') + obj + '?\\n\\n' + b.dataset.desc;
   if (!confirm(txt)) return;
   if (obj === 'metrobus-web' && !confirm('Confirma otra vez: la app y la web se cortan unos segundos.')) return;
   b.disabled = true;
   fetch('/admin/acciones/ejecutar', {{method:'POST', headers:{{'Content-Type':'application/json','X-Admin-Token': tk}},
     body: JSON.stringify({{accion: acc, objetivo: obj}})}}).then(function(r){{ return r.json(); }}).then(function(j){{
     b.disabled = false;
     if (j.ok) aviso(true, '✅ ' + acc + ' ' + obj + ' listo' + (j.detalle ? ': ' + j.detalle : '') +
        (obj === 'metrobus-web' ? ' (recarga esta página en 10 s)' : ''));
     else aviso(false, '⚠ ' + j.error);
   }}).catch(function(e){{ b.disabled = false; aviso(false, '⚠ ' + e); }});
  }});
 }});
</script>
</body></html>"""
