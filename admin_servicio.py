# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_servicio.py   (Blueprint de Flask)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Interruptores del panel admin (mismo mTLS que /admin/afectacion):
#   1. Ubicaciones de las unidades: apagado, GET /data/vehicles.json responde
#      una lista vacía ("[]"); la app y la web muestran el mapa sin unidades.
#      Las afectaciones y el resto de /data/* siguen igual.
#   2. Web: "abierta" o "en soporte". En soporte, GET / (el mapa web) muestra
#      un aviso de mantenimiento en vez del mapa. El admin puede seguir viéndolo:
#      GET /admin/servicio/ver-web (con el certificado, en :8443) deja una
#      cookie firmada y lo manda a https://geomb.duckdns.org/.
#   3. Voz nueva: apagado, /api/tts solo sirve frases ya guardadas o importadas
#      (no sintetiza ni cobra Fish/Polly); las que faltan responden 503.
#   4. Feed de afectaciones Mexibús: apagado, mexibus_afectaciones.py no manda
#      push y el panel /data/afectaciones_mexibus.json no muestra ese feed
#      (Metrobús y avisos manuales siguen).
#   5. Didit (verificación de identidad): apagado, /api/didit/* responde 503.
#      Solo aplica si el servidor lo tiene habilitado (DIDIT_ENABLED=1).
#
# Estado en data/servicio.json (fuera de git). La llave de la cookie se genera
# sola la primera vez en data/servicio_llave (fuera de git, permisos 600).
# Ante cualquier error al leer el estado: todo ABIERTO (un fallo aquí nunca
# debe apagar el servicio).
# ============================================================
"""
  GET  /admin/servicio            -> panel con los dos interruptores.
  POST /admin/servicio/guardar    -> {"unidades": bool, "web_soporte": bool, "mensaje": str,
                                      "voz_nueva": bool, "feed_mexibus": bool, "didit": bool}
                                     (los tres últimos son opcionales: si faltan, se conservan)
  GET  /admin/servicio/ver-web    -> cookie de vista previa (12 h) + redirección a la web.
"""

import hashlib
import hmac
import html
import json
import os
import secrets
import time

from flask import Blueprint, Response, redirect, request

from admin_afect import _token_ok   # mismo criterio mTLS/token que /admin/afectacion

admin_servicio_bp = Blueprint("admin_servicio", __name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SERVICIO_FILE = os.environ.get("SERVICIO_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "servicio.json")
LLAVE_FILE = os.path.join(os.path.dirname(SERVICIO_FILE), "servicio_llave")
WEB_PUBLICA = os.environ.get("WEB_PUBLICA_URL", "https://geomb.duckdns.org/").strip() or "/"

COOKIE = "geomb_soporte"
COOKIE_DUR_S = 12 * 3600
MENSAJE_MAX = 300
_DEFECTO = {"unidades": True, "web_soporte": False, "mensaje": "",
            "voz_nueva": True, "feed_mexibus": True, "didit": True}
# Interruptores que están ENCENDIDOS salvo que el archivo diga false explícitamente.
_ENCENDIDOS_POR_DEFECTO = ("unidades", "voz_nueva", "feed_mexibus", "didit")


def estado():
    """Estado de los interruptores. Archivo ausente o inválido → todo abierto."""
    try:
        with open(SERVICIO_FILE, encoding="utf-8") as f:
            d = json.load(f)
        e = {k: d.get(k, True) is not False for k in _ENCENDIDOS_POR_DEFECTO}
        e["web_soporte"] = d.get("web_soporte", False) is True
        e["mensaje"] = str(d.get("mensaje") or "")[:MENSAJE_MAX]
        e["actualizado"] = d.get("actualizado")
        return e
    except Exception:
        return dict(_DEFECTO)


def unidades_activas():
    return estado()["unidades"]


def voz_nueva_activa():
    return estado()["voz_nueva"]


def feed_mexibus_activo():
    return estado()["feed_mexibus"]


def didit_activo():
    return estado()["didit"]


def _guardar(nuevo):
    os.makedirs(os.path.dirname(SERVICIO_FILE), exist_ok=True)
    tmp = SERVICIO_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(nuevo, actualizado=int(time.time())), f, ensure_ascii=False)
    os.replace(tmp, SERVICIO_FILE)


# --- cookie firmada de vista previa (para ver la web en soporte) ---------------------------
def _llave():
    try:
        with open(LLAVE_FILE, "rb") as f:
            k = f.read().strip()
        if len(k) >= 32:
            return k
    except FileNotFoundError:
        pass
    k = secrets.token_hex(32).encode()
    os.makedirs(os.path.dirname(LLAVE_FILE), exist_ok=True)
    fd = os.open(LLAVE_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(k)
    os.replace(LLAVE_FILE + ".tmp", LLAVE_FILE)
    return k


def _firma(exp):
    return hmac.new(_llave(), f"soporte:{exp}".encode(), hashlib.sha256).hexdigest()


def _cookie_valor(ahora=None):
    exp = int(ahora if ahora is not None else time.time()) + COOKIE_DUR_S
    return f"{exp}.{_firma(exp)}"


def vista_previa_ok(valor, ahora=None):
    """¿La cookie de vista previa es auténtica y no ha vencido?"""
    try:
        exp_s, firma = (valor or "").split(".", 1)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return False
    if exp < int(ahora if ahora is not None else time.time()):
        return False
    return hmac.compare_digest(firma, _firma(exp))


def web_cerrada_para_esta_peticion():
    """True si la web está en soporte y quien pide no trae una cookie de vista previa válida."""
    if not estado()["web_soporte"]:
        return False
    try:
        return not vista_previa_ok(request.cookies.get(COOKIE, ""))
    except Exception:
        return True


def pagina_soporte():
    msj = estado()["mensaje"] or ""
    cuerpo = _SOPORTE_TPL.replace("__MENSAJE__", f"<p class='msj'>{html.escape(msj)}</p>" if msj else "")
    return Response(cuerpo, status=503, mimetype="text/html",
                    headers={"Retry-After": "3600", "Cache-Control": "no-store"})


# --- rutas del panel -------------------------------------------------------------------------
@admin_servicio_bp.route("/admin/servicio", methods=["GET"])
def form():
    e = estado()
    h = (_HTML_TPL
         .replace("__UNIDADES__", "checked" if e["unidades"] else "")
         .replace("__SOPORTE__", "checked" if e["web_soporte"] else "")
         .replace("__VOZ__", "checked" if e["voz_nueva"] else "")
         .replace("__FEEDMXB__", "checked" if e["feed_mexibus"] else "")
         .replace("__DIDIT__", "checked" if e["didit"] else "")
         .replace("__DIDIT_NOTA__", "" if os.environ.get("DIDIT_ENABLED", "").strip() == "1"
                  else " <b>Hoy está desactivado en la configuración del servidor (DIDIT_ENABLED), así que este "
                       "interruptor no tiene efecto.</b>")
         .replace("__MENSAJE__", html.escape(e["mensaje"], quote=True)))
    return Response(h, mimetype="text/html")


@admin_servicio_bp.route("/admin/servicio/guardar", methods=["POST"])
def guardar():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("unidades"), bool) or not isinstance(body.get("web_soporte"), bool):
        return {"ok": False, "error": "datos inválidos"}, 400
    actual = estado()
    nuevo = {
        "unidades": body["unidades"],
        "web_soporte": body["web_soporte"],
        "mensaje": str(body.get("mensaje") or "").strip()[:MENSAJE_MAX],
    }
    for k in ("voz_nueva", "feed_mexibus", "didit"):
        v = body.get(k, actual[k])
        if not isinstance(v, bool):
            return {"ok": False, "error": "datos inválidos"}, 400
        nuevo[k] = v
    _guardar(nuevo)
    return dict(nuevo, ok=True)


@admin_servicio_bp.route("/admin/servicio/ver-web", methods=["GET"])
def ver_web():
    if not _token_ok():
        return Response("No autorizado", status=403, mimetype="text/plain")
    r = redirect(WEB_PUBLICA)
    # La cookie vale para el dominio sin importar el puerto: se pone en :8443 y se usa en :443.
    r.set_cookie(COOKIE, _cookie_valor(), max_age=COOKIE_DUR_S, secure=True, httponly=True, samesite="Lax")
    return r


_SOPORTE_TPL = """<!doctype html><html lang="es"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>GeoMB · En mantenimiento</title>
<style>
 :root{color-scheme:light dark}
 body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
   font:16px/1.5 system-ui,Segoe UI,Roboto,sans-serif;background:#FFF8F7;color:#1C1B1B;padding:24px}
 @media (prefers-color-scheme:dark){body{background:#141313;color:#E6E1E1}.card{background:#201F1F}}
 .card{max-width:440px;background:#fff;border-radius:20px;padding:28px 24px;box-shadow:0 2px 12px rgba(0,0,0,.12);text-align:center}
 img{width:64px;height:64px;border-radius:16px}
 h1{font-size:21px;margin:.5em 0 .3em}
 p{margin:.4em 0;color:inherit;opacity:.85}
 .msj{opacity:1;font-weight:600}
 .en{font-size:13px;opacity:.6;margin-top:1em}
 a{color:#D40D0D}
</style></head><body><div class="card">
<img src="/icons/app/ic_launcher.webp" alt="GeoMB">
<h1>Estamos dando mantenimiento</h1>
<p>El mapa web de GeoMB no está disponible por el momento. Vuelve pronto.</p>
__MENSAJE__
<p>La app de Android sigue funcionando.</p>
<p class="en">GeoMB web is under maintenance. Please come back soon.</p>
<p><a href="/privacy">Privacidad</a> · <a href="/terms">Términos</a> ·
<a href="mailto:abraham566712@gmail.com">Contacto</a></p>
</div></body></html>"""


_HTML_TPL = """<!doctype html><html lang="es"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GeoMB · Servicio</title>
<style>
 :root{color-scheme:dark}
 *{box-sizing:border-box}
 body{margin:0;font:16px/1.4 system-ui,Segoe UI,Roboto,sans-serif;background:#111;color:#eee;padding:16px}
 h1{font-size:19px;margin:.2em 0 .6em}
 .sw{display:flex;align-items:center;justify-content:space-between;gap:12px;background:#1c1c1c;
   border:1px solid #333;border-radius:12px;padding:14px;margin:12px 0 4px}
 .sw b{display:block}
 .sw input{width:26px;height:26px;flex:none}
 label{display:block;margin:.7em 0 .2em;font-size:13px;color:#bbb}
 input[type=text],input[type=password]{width:100%;padding:12px;border-radius:10px;border:1px solid #333;background:#1c1c1c;color:#eee;font-size:16px}
 button{margin-top:18px;width:100%;padding:15px;border:0;border-radius:12px;background:#D40D0D;color:#fff;font-size:17px;font-weight:600}
 a.btn{display:block;text-align:center;margin-top:10px;padding:13px;border-radius:12px;border:1px solid #444;color:#eee;text-decoration:none}
 #msg{margin-top:14px;padding:12px;border-radius:10px;display:none;font-size:14px}
 .ok{background:#123d1a;color:#9be7a6}.err{background:#3d1212;color:#e79b9b}
 .hint{font-size:12px;color:#888;margin-top:2px}
</style></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Servicio</h1>

<label>Token de admin (opcional, con certificado no hace falta)</label>
<input id="token" type="password" autocomplete="off" placeholder="solo si no usas certificado">

<div class="sw"><span><b>Ubicación de las unidades</b>
<span class="hint">Apagado: /data/vehicles.json manda la lista vacía y la app y la web muestran el mapa sin
unidades. Las afectaciones siguen funcionando.</span></span>
<input id="unidades" type="checkbox" __UNIDADES__></div>

<div class="sw"><span><b>Web en soporte</b>
<span class="hint">Encendido: quien abre geomb.duckdns.org ve un aviso de mantenimiento en vez del mapa.
La app, los datos, /privacy, /terms y /delete-account siguen igual.</span></span>
<input id="soporte" type="checkbox" __SOPORTE__></div>

<div class="sw"><span><b>Voz nueva</b>
<span class="hint">Apagado: la voz solo usa las frases ya guardadas o importadas; no se sintetiza nada nuevo
(no se paga Fish/Polly). Las frases que falten no suenan con la voz del servidor.</span></span>
<input id="voz" type="checkbox" __VOZ__></div>

<div class="sw"><span><b>Feed de afectaciones Mexibús</b>
<span class="hint">Apagado: no se mandan notificaciones del feed de Mexibús y el panel de afectaciones no lo muestra.
El estado de Metrobús y los avisos manuales siguen.</span></span>
<input id="feedmxb" type="checkbox" __FEEDMXB__></div>

<div class="sw"><span><b>Didit (verificación de identidad)</b>
<span class="hint">Apagado: /api/didit responde 503 y no se crean sesiones.__DIDIT_NOTA__</span></span>
<input id="didit" type="checkbox" __DIDIT__></div>

<label>Mensaje para el aviso de la web (opcional)</label>
<input id="mensaje" type="text" maxlength="300" value="__MENSAJE__" placeholder="p. ej. Volvemos hoy a las 20:00">

<button id="btnGuardar">Guardar</button>
<a class="btn" href="/admin/servicio/ver-web">Ver la web como admin (12 h)</a>
<div class="hint">Abre el mapa web aunque esté en soporte, solo en este navegador.</div>
<div id="msg"></div>
<script>
 var tk = document.getElementById('token');
 tk.value = localStorage.getItem('geomb_admin_token') || '';
 tk.addEventListener('change', function(){ localStorage.setItem('geomb_admin_token', tk.value); });
 var ini = {unidades: document.getElementById('unidades').checked, soporte: document.getElementById('soporte').checked,
   voz: document.getElementById('voz').checked, feedmxb: document.getElementById('feedmxb').checked,
   didit: document.getElementById('didit').checked, mensaje: document.getElementById('mensaje').value};
 var efectos = {
  unidades: ['Ubicaciones ENCENDIDAS: la app y la web vuelven a mostrar las unidades.',
             'Ubicaciones APAGADAS: la app y la web dejan de mostrar TODAS las unidades.'],
  soporte: ['Web en SOPORTE: quien abra geomb.duckdns.org verá el aviso de mantenimiento.',
            'Web ABIERTA: vuelve el mapa web.'],
  voz: ['Voz nueva ENCENDIDA: se vuelven a sintetizar frases nuevas (cuesta Fish/Polly).',
        'Voz nueva APAGADA: solo frases ya guardadas; las nuevas no suenan con la voz del servidor.'],
  feedmxb: ['Feed Mexibús ENCENDIDO: vuelven sus notificaciones y su panel.',
            'Feed Mexibús APAGADO: sin notificaciones del feed de Mexibús ni su panel.'],
  didit: ['Didit ENCENDIDO.', 'Didit APAGADO: no se crean verificaciones de identidad.']};
 document.getElementById('btnGuardar').addEventListener('click', function(){
  var cambios = [];
  ['unidades','voz','feedmxb','didit'].forEach(function(k){ var v = document.getElementById(k).checked;
    if (v !== ini[k]) cambios.push(efectos[k][v ? 0 : 1]); });
  var sop = document.getElementById('soporte').checked;
  if (sop !== ini.soporte) cambios.push(efectos.soporte[sop ? 0 : 1]);
  if (document.getElementById('mensaje').value !== ini.mensaje) cambios.push('Cambia el mensaje del aviso de la web.');
  if (!cambios.length) { alert('No cambiaste nada.'); return; }
  if (!confirm('¿Guardar estos cambios?\\n\\n• ' + cambios.join('\\n• '))) return;
  if (ini.unidades && !document.getElementById('unidades').checked &&
      !confirm('Confirma otra vez: TODOS los usuarios dejarán de ver las unidades.')) return;
  var m = document.getElementById('msg'); m.style.display = 'block';
  fetch('/admin/servicio/guardar', {method:'POST', headers:{'Content-Type':'application/json',
    'X-Admin-Token': tk.value}, body: JSON.stringify({
      unidades: document.getElementById('unidades').checked,
      web_soporte: document.getElementById('soporte').checked,
      voz_nueva: document.getElementById('voz').checked,
      feed_mexibus: document.getElementById('feedmxb').checked,
      didit: document.getElementById('didit').checked,
      mensaje: document.getElementById('mensaje').value})})
   .then(function(r){ return r.json().then(function(j){ return {s:r.status, j:j}; }); })
   .then(function(x){
    if (x.j.ok) { m.className = 'ok'; m.textContent = '✅ Guardado: unidades ' + (x.j.unidades ? 'encendidas' : 'APAGADAS') +
      ' · web ' + (x.j.web_soporte ? 'EN SOPORTE' : 'abierta') + ' · voz nueva ' + (x.j.voz_nueva ? 'sí' : 'NO') +
      ' · feed Mexibús ' + (x.j.feed_mexibus ? 'sí' : 'NO') + ' · Didit ' + (x.j.didit ? 'sí' : 'NO'); }
    else { m.className = 'err'; m.textContent = '⚠ ' + (x.j.error || ('error ' + x.s)); }
   })
   .catch(function(e){ m.className = 'err'; m.textContent = '⚠ ' + e; });
 });
</script>
</body></html>"""
