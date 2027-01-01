# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_alertas.py   (Blueprint de Flask + vigilante en segundo plano)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Alertas automáticas al admin cuando algo falla, por push (solo a los teléfonos del
# admin) y por correo:
#   - un servicio systemd caído (metrobus-push, mexibus-afectaciones);
#   - disco con menos de ALERTA_DISCO_PCT % libre, memoria con menos de ALERTA_MEM_PCT %;
#   - feed de unidades sin actualizar más de ALERTA_FEED_MIN min (si las ubicaciones están
#     encendidas en /admin/servicio);
#   - feed de afectaciones Mexibús sin escribir más de ALERTA_MXB_MIN min (si está encendido).
# El propio web no puede avisar de su caída (es quien vigila): para eso sirve revisar el
# panel o un monitor externo.
#
# Reglas para no saturar: se avisa cuando un problema se confirma en 2 revisiones seguidas
# (1 min entre revisiones), se repite cada ALERTA_REPETIR_H horas mientras siga, y se avisa
# una vez cuando se resuelve.
#
# Destinatarios (data/alertas.json, se editan en /admin/alertas):
#   - "dispositivos": device_id a los que llega el push (token FCM de device_alertas);
#   - "cuentas": uid de Firebase; llega a TODOS los dispositivos vinculados a esa cuenta;
#   - "correos": direcciones. El correo sale con GMAIL_ADDRESS/GMAIL_APP_PASSWORD.
# El push usa el tipo "actualizacion" sin version_code: toda versión de la app lo muestra
# con el título y texto dados.
# ============================================================
"""
  GET  /admin/alertas             -> estado de las revisiones, destinatarios y prueba.
  POST /admin/alertas/guardar     -> {"activas": bool, "dispositivos": [..], "cuentas": [..], "correos": [..]}
  POST /admin/alertas/probar      -> manda una alerta de prueba a todos los destinatarios.
"""

import html
import json
import os
import re
import shutil
import smtplib
import threading
import time
from email.mime.text import MIMEText

from flask import Blueprint, Response, request

from admin_afect import _token_ok

admin_alertas_bp = Blueprint("admin_alertas", __name__)


def _num_env(nombre, defecto):
    try:
        return float(os.environ.get(nombre, "").split("#", 1)[0].strip() or defecto)
    except ValueError:
        return defecto


APP_DIR = os.path.dirname(os.path.abspath(__file__))
ALERTAS_FILE = os.environ.get("ALERTAS_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "alertas.json")
DISCO_PCT = _num_env("ALERTA_DISCO_PCT", 10)
MEM_PCT = _num_env("ALERTA_MEM_PCT", 5)
FEED_MIN = _num_env("ALERTA_FEED_MIN", 10)
MXB_MIN = _num_env("ALERTA_MXB_MIN", 15)
REPETIR_H = _num_env("ALERTA_REPETIR_H", 6)
SERVICIOS_VIGILADOS = ("metrobus-push", "mexibus-afectaciones")
CONFIRMAR = 2          # revisiones malas seguidas antes de avisar
_CORREO_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_lock = threading.Lock()
_estado = {}           # clave -> {"malas": n, "avisado": ts|None, "detalle": str, "ok": bool, "desde": ts}
_hilo = None


# --- configuración -------------------------------------------------------------------------
def config():
    try:
        with open(ALERTAS_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    correo_def = os.environ.get("GMAIL_ADDRESS", "").strip()
    return {
        "activas": d.get("activas", True) is not False,
        "dispositivos": [str(x) for x in d.get("dispositivos") or []][:20],
        "cuentas": [str(x) for x in d.get("cuentas") or []][:10],
        "correos": [str(x) for x in (d.get("correos") if "correos" in d else ([correo_def] if correo_def else []))][:10],
    }


def _guardar_config(c):
    os.makedirs(os.path.dirname(ALERTAS_FILE), exist_ok=True)
    tmp = ALERTAS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)
    os.replace(tmp, ALERTAS_FILE)


# --- revisiones ----------------------------------------------------------------------------
def revisar():
    """Lista de {"clave", "nombre", "ok", "detalle"} con el estado actual del servidor."""
    import admin_panel
    res = []
    e = admin_panel.estado_servidor()
    for s in SERVICIOS_VIGILADOS:
        est = e["servicios"].get(s, "desconocido")
        res.append({"clave": f"servicio:{s}", "nombre": f"Servicio {s}",
                    "ok": est == "active", "detalle": est})
    d = e.get("disco")
    if d and d["total"]:
        pct = 100 * d["libre"] / d["total"]
        res.append({"clave": "disco", "nombre": "Disco", "ok": pct >= DISCO_PCT,
                    "detalle": f"{pct:.0f}% libre ({d['libre'] // 2**20} MB)"})
    m = e.get("memoria")
    if m and m["total"]:
        pct = 100 * m["disponible"] / m["total"]
        res.append({"clave": "memoria", "nombre": "Memoria", "ok": pct >= MEM_PCT,
                    "detalle": f"{pct:.0f}% disponible"})
    try:
        import admin_servicio
        serv = admin_servicio.estado()
    except Exception:
        serv = {"unidades": True, "feed_mexibus": True}
    ahora = time.time()
    if serv.get("unidades", True):
        ts = (e.get("unidades") or {}).get("ultimo_feed")
        edad = (ahora - float(ts)) / 60 if ts else None
        res.append({"clave": "feed_unidades", "nombre": "Feed de unidades (Sonda)",
                    "ok": edad is not None and edad <= FEED_MIN,
                    "detalle": "sin datos desde que arrancó" if edad is None else f"hace {edad:.0f} min"})
    if serv.get("feed_mexibus", True):
        ts = (e.get("archivos") or {}).get("feed Mexibús")
        edad = (ahora - float(ts)) / 60 if ts else None
        res.append({"clave": "feed_mexibus", "nombre": "Feed de afectaciones Mexibús",
                    "ok": edad is not None and edad <= MXB_MIN,
                    "detalle": "nunca se ha escrito" if edad is None else f"hace {edad:.0f} min"})
    return res


def procesar(resultados=None, ahora=None):
    """Aplica las reglas (confirmar, repetir, resuelto) y manda lo que toque. Devuelve los avisos."""
    ahora = time.time() if ahora is None else ahora
    resultados = revisar() if resultados is None else resultados
    avisos = []
    with _lock:
        for r in resultados:
            s = _estado.setdefault(r["clave"], {"malas": 0, "avisado": None, "ok": True, "desde": ahora})
            s["detalle"], s["nombre"] = r["detalle"], r["nombre"]
            if r["ok"]:
                if s["avisado"]:
                    avisos.append(("resuelto", r))
                if not s["ok"]:
                    s["desde"] = ahora
                s.update(malas=0, avisado=None, ok=True)
                continue
            if s["ok"]:
                s["desde"] = ahora
            s["ok"] = False
            s["malas"] += 1
            if s["malas"] < CONFIRMAR:
                continue
            if s["avisado"] is None or ahora - s["avisado"] >= REPETIR_H * 3600:
                s["avisado"] = ahora
                avisos.append(("problema", r))
    if avisos and config()["activas"]:
        lineas = [("✅ Resuelto: " if t == "resuelto" else "⚠ ") + f"{r['nombre']} — {r['detalle']}" for t, r in avisos]
        hay_problema = any(t == "problema" for t, _ in avisos)
        titulo = "GeoMB: problema en el servidor" if hay_problema else "GeoMB: servidor normal otra vez"
        enviar(titulo, "\n".join(lineas))
    return avisos


# --- envío ---------------------------------------------------------------------------------
def _tokens(c):
    import device_alertas
    ids = list(c["dispositivos"])
    for uid in c["cuentas"]:
        ids.extend(device_alertas.dispositivos_de(uid))
    vistos, tokens = set(), []
    for d in ids:
        if d in vistos:
            continue
        vistos.add(d)
        t = device_alertas.token_de(d)
        if t:
            tokens.append(t)
    return tokens


def _enviar_push(tokens, titulo, texto):
    from push_metrobus import _init
    from firebase_admin import messaging
    _init()
    enviados = 0
    for t in tokens:
        try:
            messaging.send(messaging.Message(
                token=t, data={"tipo": "actualizacion", "titulo": titulo[:65], "texto": texto[:900]},
                android=messaging.AndroidConfig(priority="high")))
            enviados += 1
        except Exception as e:
            print(f"[alertas] push no enviado: {type(e).__name__}", flush=True)
    return enviados


def _enviar_correo(destinos, titulo, texto):
    remitente = os.environ.get("GMAIL_ADDRESS", "").strip()
    clave = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not (remitente and clave and destinos):
        return 0
    msg = MIMEText(texto + "\n\nPanel: https://geomb.duckdns.org:8443/admin/\n", "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = titulo, remitente, ", ".join(destinos)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
            smtp.login(remitente, clave)
            smtp.sendmail(remitente, destinos, msg.as_string())
        return len(destinos)
    except Exception as e:
        print(f"[alertas] correo no enviado: {type(e).__name__}", flush=True)
        return 0


def enviar(titulo, texto):
    """Manda a todos los destinatarios. Devuelve {"push": n, "correo": n}."""
    c = config()
    try:
        n_push = _enviar_push(_tokens(c), titulo, texto)
    except Exception as e:
        print(f"[alertas] push: {e}", flush=True)
        n_push = 0
    n_correo = _enviar_correo(c["correos"], titulo, texto)
    print(f"[alertas] {titulo}: push={n_push} correo={n_correo}", flush=True)
    return {"push": n_push, "correo": n_correo}


def iniciar_vigilante(cada_s=60):
    global _hilo
    if _hilo and _hilo.is_alive():
        return

    def bucle():
        time.sleep(90)    # deja que el web cargue su primer feed antes de juzgar
        while True:
            try:
                procesar()
            except Exception as e:
                print(f"[alertas] vigilante: {e}", flush=True)
            time.sleep(cada_s)

    _hilo = threading.Thread(target=bucle, name="alertas-admin", daemon=True)
    _hilo.start()


# --- rutas ---------------------------------------------------------------------------------
@admin_alertas_bp.route("/admin/alertas", methods=["GET"])
def pagina():
    if not _token_ok():
        return Response("No autorizado", status=403, mimetype="text/plain")
    return Response(_html(), mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_alertas_bp.route("/admin/alertas/guardar", methods=["POST"])
def guardar():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    b = request.get_json(silent=True) or {}
    if not isinstance(b.get("activas"), bool):
        return {"ok": False, "error": "datos inválidos"}, 400
    limpiar = lambda xs, n: [str(x).strip() for x in (xs or []) if str(x).strip()][:n]
    correos = limpiar(b.get("correos"), 10)
    if any(not _CORREO_RE.match(x) for x in correos):
        return {"ok": False, "error": "hay un correo inválido"}, 400
    c = {"activas": b["activas"], "dispositivos": limpiar(b.get("dispositivos"), 20),
         "cuentas": limpiar(b.get("cuentas"), 10), "correos": correos}
    _guardar_config(c)
    return dict(c, ok=True)


@admin_alertas_bp.route("/admin/alertas/probar", methods=["POST"])
def probar():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    r = enviar("GeoMB: alerta de prueba", "Si lees esto, las alertas del panel te llegan bien.")
    if not r["push"] and not r["correo"]:
        return {"ok": False, "error": "no llegó a ningún destinatario: revisa que haya dispositivos con la app "
                                      "(token registrado) o correo con GMAIL_* configurado"}, 502
    return dict(r, ok=True)


def _html():
    from admin_panel import _ESTILO, _fecha
    import admin_bloqueos
    c = config()
    e_ = lambda s: html.escape(str(s if s is not None else ""), quote=True)
    try:
        estado = revisar()
    except Exception as ex:
        estado = [{"nombre": "Revisión", "ok": False, "detalle": str(ex)}]
    filas = "".join(f"<tr><td>{e_(r['nombre'])}</td><td class='{'ok' if r['ok'] else 'mal'}'>"
                    f"{'bien' if r['ok'] else 'PROBLEMA'} · {e_(r['detalle'])}</td></tr>" for r in estado)
    try:
        import device_alertas
        recientes = list(admin_bloqueos._recientes.items())[-40:][::-1]
        cand = "".join(
            f"<tr><td><code>{e_(d[:12])}…</code><br><small>{e_(v.get('ip'))} · v{e_(v.get('version'))} · "
            f"{e_(_fecha(v.get('visto')))}</small></td><td>"
            + (f"<button class='sec' data-add='{e_(d)}'>Agregar</button>" if device_alertas.token_de(d)
               else "<small>sin token de push</small>") + "</td></tr>"
            for d, v in recientes)
    except Exception:
        cand = ""
    cand = cand or "<tr><td colspan=2><small>No hay dispositivos vistos desde el último reinicio.</small></td></tr>"
    correo_ok = bool(os.environ.get("GMAIL_ADDRESS", "").strip() and os.environ.get("GMAIL_APP_PASSWORD", "").strip())
    return f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Alertas</title></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Alertas al admin</h1>
<p class="hint">Se revisa cada minuto. Un problema se avisa cuando se repite en 2 revisiones, se recuerda cada
{REPETIR_H:g} h mientras siga y se avisa cuando se resuelve. Si el servidor web completo se cae, no puede avisar.</p>
<h2>Estado ahora</h2><table>{filas}</table>

<h2>Destinatarios</h2>
<div class="modos"><label><input type="checkbox" id="activas" {'checked' if c['activas'] else ''}> Alertas activas</label></div>
<label>Dispositivos (ID de instalación, uno por línea)</label>
<textarea id="dispositivos">{e_(chr(10).join(c['dispositivos']))}</textarea>
<label>Cuentas (uid de Firebase, uno por línea): llega a todos los teléfonos donde inicies sesión</label>
<textarea id="cuentas">{e_(chr(10).join(c['cuentas']))}</textarea>
<label>Correos (uno por línea){'' if correo_ok else ' — <b>falta GMAIL_ADDRESS/GMAIL_APP_PASSWORD en geomb.env: el correo no saldrá</b>'}</label>
<textarea id="correos">{e_(chr(10).join(c['correos']))}</textarea>
<button id="btnGuardar">Guardar destinatarios</button>
<button id="btnProbar" class="sec" style="width:100%;margin-top:10px;padding:12px">Mandar alerta de prueba</button>
<div id="msg"></div>

<h2>Dispositivos vistos recientemente</h2>
<p class="hint">Para agregar tu teléfono: abre la app en él y búscalo aquí por IP, versión y hora.</p>
<table>{cand}</table>
<script>
 var tk = localStorage.getItem('geomb_admin_token') || '';
 function aviso(ok, t){{ var m = document.getElementById('msg'); m.style.display = 'block'; m.className = ok ? 'okm' : 'errm'; m.textContent = t; }}
 function lista(id){{ return document.getElementById(id).value.split('\\n').map(function(x){{ return x.trim(); }}).filter(Boolean); }}
 function post(url, d){{ return fetch(url, {{method:'POST', headers:{{'Content-Type':'application/json','X-Admin-Token': tk}},
   body: JSON.stringify(d)}}).then(function(r){{ return r.json(); }}); }}
 document.getElementById('btnGuardar').addEventListener('click', function(){{
  var d = {{activas: document.getElementById('activas').checked, dispositivos: lista('dispositivos'), cuentas: lista('cuentas'), correos: lista('correos')}};
  var txt = '¿Guardar?\\n\\nAlertas ' + (d.activas ? 'ACTIVAS' : 'APAGADAS') + '\\n' + d.dispositivos.length + ' dispositivo(s), ' +
    d.cuentas.length + ' cuenta(s), ' + d.correos.length + ' correo(s).';
  if (!d.activas) txt += '\\n\\nOjo: con las alertas apagadas no te enterarás si algo falla.';
  if (!confirm(txt)) return;
  post('/admin/alertas/guardar', d).then(function(j){{ j.ok ? aviso(true, '✅ Guardado') : aviso(false, '⚠ ' + j.error); }});
 }});
 document.getElementById('btnProbar').addEventListener('click', function(){{
  if (!confirm('¿Mandar una alerta de prueba a los destinatarios guardados?')) return;
  post('/admin/alertas/probar', {{}}).then(function(j){{
   j.ok ? aviso(true, '✅ Enviada: ' + j.push + ' push, ' + j.correo + ' correo(s)') : aviso(false, '⚠ ' + j.error);
  }});
 }});
 document.querySelectorAll('button[data-add]').forEach(function(b){{
  b.addEventListener('click', function(){{
   var t = document.getElementById('dispositivos');
   if (t.value.indexOf(b.dataset.add) < 0) t.value = (t.value.trim() ? t.value.trim() + '\\n' : '') + b.dataset.add;
   aviso(true, 'Agregado a la lista. Falta «Guardar destinatarios».');
  }});
 }});
</script>
</body></html>"""
