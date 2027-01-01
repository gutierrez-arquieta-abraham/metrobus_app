# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_bitacora.py   (Blueprint de Flask + ganchos de la app)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Bitácora de TODO cambio hecho desde el panel admin, con "Deshacer".
#
# Es genérica: antes de cada POST a /admin/* se toma una copia de los archivos de
# estado vigilados (servicio, bloqueos, versión mínima, trazos, avisos manuales,
# mensajes programados, contingencia, alertas) y después se compara. Cada archivo
# que cambió queda registrado con su contenido antes y después, la hora, la ruta,
# quién (DN del certificado cliente, si nginx lo pasa en X-Client-DN) y la IP.
# Así ninguna sección tiene que acordarse de registrar sus cambios.
#
# Deshacer = volver a escribir el contenido "antes" del archivo. Solo se permite si
# el archivo sigue igual que como quedó en ese cambio (si hubo cambios después, hay
# que deshacer primero los más recientes). Lo ya hecho afuera NO se revierte: una
# notificación enviada no se retira; se avisa en el panel.
#
# Datos en data/bitacora.json (fuera de git), los últimos BITACORA_MAX cambios.
# ============================================================
"""
  GET  /admin/bitacora              -> lista de cambios.
  POST /admin/bitacora/deshacer     -> {"id": str}
"""

import html
import json
import os
import secrets
import threading
import time

from flask import Blueprint, Response, g, request

from admin_afect import _token_ok

admin_bitacora_bp = Blueprint("admin_bitacora", __name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
BITACORA_FILE = os.environ.get("BITACORA_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "bitacora.json")
BITACORA_MAX = 300
CONTENIDO_MAX = 256 * 1024     # un archivo más grande se registra, pero sin poder deshacerlo

_lock = threading.Lock()
# seccion -> (función que da la ruta, ¿se puede deshacer?, nota para el panel)
_VIGILADOS = {}


def vigilar(seccion, ruta_fn, deshacible=True, nota=""):
    _VIGILADOS[seccion] = (ruta_fn, deshacible, nota)


def _leer(ruta):
    try:
        with open(ruta, "rb") as f:
            datos = f.read(CONTENIDO_MAX + 1)
        return datos.decode("utf-8", "replace")
    except FileNotFoundError:
        return None
    except Exception:
        return None


def _rutas():
    r = {}
    for seccion, (fn, _d, _n) in _VIGILADOS.items():
        try:
            r[seccion] = fn()
        except Exception:
            pass
    return r


def _cargar():
    try:
        with open(BITACORA_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _guardar(lista):
    os.makedirs(os.path.dirname(BITACORA_FILE), exist_ok=True)
    tmp = BITACORA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(lista[:BITACORA_MAX], f, ensure_ascii=False)
    os.replace(tmp, BITACORA_FILE)


def _quien():
    try:
        import admin_supervisores
        cn = admin_supervisores.cn_actual()
        s = admin_supervisores.supervisor_actual()
        if s:
            return f"supervisor {s.get('nombre') or cn} ({cn})"[:120]
        if cn:
            return cn[:120]
    except Exception:
        pass
    dn = (request.headers.get("X-Client-DN") or "").strip()
    if dn:
        return dn[:120]
    if request.headers.get("X-Client-Verify", "") == "SUCCESS":
        return "certificado admin"
    return "token de admin"


def _ip():
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")
    return (xff[-1].strip() if xff and xff[-1].strip() else request.remote_addr or "")[:64]


def registrar(seccion, antes, despues, ruta_peticion, nota=""):
    """Anota un cambio. Devuelve la entrada."""
    deshacible = _VIGILADOS.get(seccion, (None, False, ""))[1]
    grande = any(c is not None and len(c) > CONTENIDO_MAX for c in (antes, despues))
    e = {"id": secrets.token_hex(6), "ts": int(time.time()), "seccion": seccion, "ruta": ruta_peticion,
         "quien": _quien(), "ip": _ip(), "nota": nota,
         "deshacible": bool(deshacible and not grande),
         "antes": None if grande else antes, "despues": None if grande else despues}
    with _lock:
        lista = _cargar()
        lista.insert(0, e)
        _guardar(lista)
    return e


# --- ganchos: app.py los registra -------------------------------------------------------------
def _es_cambio_admin():
    return (request.method == "POST" and request.path.startswith("/admin/")
            and not request.path.startswith("/admin/bitacora"))


def antes_de_peticion():
    if not _es_cambio_admin():
        return None
    try:
        g._bitacora = {s: (ruta, _leer(ruta)) for s, ruta in _rutas().items()}
    except Exception:
        g._bitacora = None
    return None


def despues_de_peticion(resp):
    copia = getattr(g, "_bitacora", None)
    if not copia or resp.status_code >= 400:
        return resp
    try:
        for seccion, (ruta, antes) in copia.items():
            despues = _leer(ruta)
            if despues != antes:
                registrar(seccion, antes, despues, request.path)
    except Exception as e:
        print(f"[bitacora] no se pudo registrar: {e}", flush=True)
    return resp


# --- deshacer ----------------------------------------------------------------------------------
def deshacer(ident):
    """Restaura el 'antes' de un cambio. Devuelve (ok, mensaje)."""
    with _lock:
        lista = _cargar()
    e = next((x for x in lista if x.get("id") == ident), None)
    if not e:
        return False, "ese cambio ya no está en la bitácora"
    if not e.get("deshacible"):
        return False, "este cambio no se puede deshacer desde aquí"
    if e.get("deshecho"):
        return False, "ese cambio ya se deshizo"
    fn = _VIGILADOS.get(e["seccion"], (None,))[0]
    if not fn:
        return False, "sección desconocida"
    ruta = fn()
    if _leer(ruta) != e.get("despues"):
        return False, "el archivo cambió después de eso: deshaz primero los cambios más recientes de esa sección"
    if e.get("antes") is None:
        try:
            os.remove(ruta)
        except FileNotFoundError:
            pass
    else:
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        tmp = ruta + ".deshacer.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(e["antes"])
        os.replace(tmp, ruta)
    with _lock:
        lista = _cargar()
        for x in lista:
            if x.get("id") == ident:
                x["deshecho"] = int(time.time())
        _guardar(lista)
    registrar(e["seccion"], e.get("despues"), e.get("antes"), "/admin/bitacora/deshacer",
              nota=f"deshace el cambio de las {_fecha(e['ts'])}")
    return True, "listo"


# --- rutas -------------------------------------------------------------------------------------
@admin_bitacora_bp.route("/admin/bitacora", methods=["GET"])
def pagina():
    if not _token_ok():
        return Response("No autorizado", status=403, mimetype="text/plain")
    return Response(_html(_cargar()), mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_bitacora_bp.route("/admin/bitacora/deshacer", methods=["POST"])
def deshacer_ruta():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    ok, msj = deshacer(str((request.get_json(silent=True) or {}).get("id") or ""))
    return ({"ok": True}, 200) if ok else ({"ok": False, "error": msj}, 409)


# --- HTML --------------------------------------------------------------------------------------
def _fecha(ts):
    try:
        from admin_panel import _fecha as f
        return f(ts)
    except Exception:
        return time.strftime("%d/%m/%Y %H:%M", time.localtime(ts))


def _bonito(texto):
    if texto is None:
        return "(no existía)"
    try:
        return json.dumps(json.loads(texto), ensure_ascii=False, indent=1)[:4000]
    except Exception:
        return texto[:4000]


def _html(lista):
    from admin_panel import _ESTILO
    e_ = lambda s: html.escape(str(s if s is not None else ""), quote=True)
    filas = []
    for e in lista[:100]:
        nota_sec = _VIGILADOS.get(e["seccion"], (None, None, ""))[2]
        boton = ""
        if e.get("deshecho"):
            boton = f"<small class='aviso'>deshecho el {e_(_fecha(e['deshecho']))}</small>"
        elif e.get("deshacible"):
            boton = f"<button class='sec' data-id='{e_(e['id'])}'>Deshacer</button>"
        filas.append(
            f"<div class='item'><b>{e_(e['seccion'])}</b> · {e_(_fecha(e['ts']))}"
            f"<br><small>{e_(e['ruta'])} · {e_(e['quien'])} · {e_(e['ip'])}</small>"
            + (f"<br><small class='aviso'>{e_(e['nota'])}</small>" if e.get("nota") else "")
            + (f"<br><small>{e_(nota_sec)}</small>" if nota_sec and e.get("deshacible") and not e.get("deshecho") else "")
            + f"<details><summary>Ver antes / después</summary><pre>{e_(_bonito(e.get('antes')))}</pre>"
              f"<pre>{e_(_bonito(e.get('despues')))}</pre></details>{boton}</div>")
    cuerpo = "".join(filas) or "<p class='hint'>Todavía no hay cambios registrados.</p>"
    return f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Bitácora</title>
<style>pre{{white-space:pre-wrap;font-size:12px;background:#151515;padding:8px;border-radius:8px;max-height:260px;overflow:auto}}
details{{margin:6px 0}}</style></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Bitácora de cambios</h1>
<p class="hint">Cada cambio hecho desde el panel, del más reciente al más antiguo. «Deshacer» vuelve a poner el
archivo como estaba; solo se puede si nadie lo cambió después. Lo que ya salió del servidor (una notificación
enviada) no se retira.</p>
<div id="msg"></div>
{cuerpo}
<script>
 var tk = localStorage.getItem('geomb_admin_token') || '';
 function aviso(ok, t){{ var m = document.getElementById('msg'); m.style.display = 'block'; m.className = ok ? 'okm' : 'errm'; m.textContent = t; }}
 document.querySelectorAll('button[data-id]').forEach(function(b){{
  b.addEventListener('click', function(){{
   if (!confirm('¿Deshacer este cambio? El archivo vuelve a como estaba antes.')) return;
   fetch('/admin/bitacora/deshacer', {{method:'POST', headers:{{'Content-Type':'application/json','X-Admin-Token': tk}},
     body: JSON.stringify({{id: b.dataset.id}})}}).then(function(r){{ return r.json(); }}).then(function(j){{
     if (j.ok) location.reload(); else aviso(false, '⚠ ' + j.error);
   }}).catch(function(e){{ aviso(false, '⚠ ' + e); }});
  }});
 }});
</script>
</body></html>"""
