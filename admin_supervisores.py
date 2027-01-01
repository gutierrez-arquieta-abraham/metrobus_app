# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_supervisores.py   (Blueprint de Flask + control de roles del panel)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Superusuarios (supervisores / bases de patio o encierro) del panel :8443. Cada uno entra
# con SU PROPIO certificado cliente (misma CA que el del admin) y se le reconoce por el CN
# del certificado, que nginx manda en X-Client-DN ($ssl_client_s_dn).
#
# ROLES
#   admin       CN en ADMIN_CNS (por defecto "abraham-admin") o X-Admin-Token válido: todo.
#   supervisor  CN dado de alta en data/supervisores.json y activo: solo sus LÍNEAS y sus
#               PERMISOS:
#                 avisos      mandar avisos de afectación (/admin/afectacion) de sus líneas;
#                 trazos      publicar/terminar desvíos (/admin/trazos) de sus líneas;
#                 unidades    marcar unidades de sus líneas como guardadas o fuera de servicio
#                             (dejan de salir en /data/vehicles.json) o de vuelta en servicio;
#                 preferencia sus dispositivos y cuentas nunca quedan bloqueados.
#   nadie       cualquier otro certificado (aunque lo firme la CA): 403. Dar de baja a un
#               supervisor le quita el acceso al instante, sin revocar el certificado.
#
# SEGURIDAD: si nginx no manda X-Client-DN no se puede distinguir un certificado de otro.
# Mientras no haya supervisores, se trata como admin (como siempre). Con supervisores dados
# de alta y sin X-Client-DN, se niega todo certificado (el admin entra con ADMIN_TOKEN hasta
# que se corrija nginx).
#
# Datos (fuera de git): data/supervisores.json, data/unidades_estado.json.
# ============================================================
"""
  GET  /admin/sup                       -> inicio del supervisor (sus líneas y herramientas).
  GET  /admin/sup/unidades              -> unidades en vivo de sus líneas con su estado.
  POST /admin/sup/unidades/marcar       -> {"unidad", "estado": "guardada"|"fuera_servicio"|"en_servicio", "dias"}
  GET  /admin/supervisores              -> (admin) alta, baja y permisos.
  POST /admin/supervisores/guardar      -> (admin) {"accion": "guardar"|"borrar", ...}
"""

import html
import json
import os
import re
import threading
import time

from flask import Blueprint, Response, request

admin_supervisores_bp = Blueprint("admin_supervisores", __name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SUPERVISORES_FILE = os.environ.get("SUPERVISORES_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "supervisores.json")
UNIDADES_FILE = os.environ.get("UNIDADES_ESTADO_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "unidades_estado.json")
PERMISOS = {"avisos": "Avisos de afectación", "trazos": "Desvíos y trazos",
            "unidades": "Estado de unidades", "preferencia": "Sin bloqueos"}
ESTADOS_UNIDAD = {"guardada": "Guardada en patio", "fuera_servicio": "Fuera de servicio"}
# Rutas del panel que un supervisor puede abrir (lo demás es solo del admin).
RUTAS_SUPERVISOR = ("/admin/sup", "/admin/afectacion", "/admin/trazos")
_CN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,62}$")

_lock = threading.Lock()
_cache = {}
_vivo = {"fn": None}          # lo fija app.py: devuelve la lista de unidades en vivo


def _admin_cns():
    return {x.strip() for x in os.environ.get("ADMIN_CNS", "abraham-admin").split("#", 1)[0].split(",") if x.strip()}


def _leer(ruta, defecto):
    try:
        mtime = os.path.getmtime(ruta)
    except OSError:
        return defecto
    c = _cache.get(ruta)
    if c and c[0] == mtime:
        return c[1]
    try:
        with open(ruta, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = defecto
    _cache[ruta] = (mtime, d)
    return d


def _escribir(ruta, d):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta)
    _cache.pop(ruta, None)


def supervisores():
    d = _leer(SUPERVISORES_FILE, {})
    return [s for s in (d.get("supervisores") or []) if isinstance(s, dict) and s.get("cn")]


# --- identidad y rol ------------------------------------------------------------------------
def cn_actual(req=None):
    """CN del certificado cliente (de X-Client-DN, p. ej. "CN=sup-juan,O=GeoMB"), o ""."""
    req = req or request
    dn = (req.headers.get("X-Client-DN") or "").strip()
    for parte in re.split(r"[,/]", dn):
        k, _, v = parte.strip().partition("=")
        if k.strip().upper() == "CN":
            return v.strip()
    return ""


def rol(req=None):
    """("admin", None) | ("supervisor", registro) | (None, motivo)."""
    req = req or request
    esperado = os.environ.get("ADMIN_TOKEN", "")
    if esperado:
        dado = req.headers.get("X-Admin-Token", "") or (req.form.get("token", "") if req.method == "POST" else "")
        if dado == esperado:
            return "admin", None
    if req.headers.get("X-Client-Verify", "") != "SUCCESS":
        return None, "sin certificado"
    cn = cn_actual(req)
    sups = supervisores()
    if not cn:
        if not sups:
            return "admin", None            # como siempre, mientras no haya supervisores
        return None, "nginx no manda X-Client-DN: no se puede saber de quién es el certificado"
    if cn in _admin_cns():
        return "admin", None
    for s in sups:
        if s["cn"] == cn:
            return ("supervisor", s) if s.get("activo", True) else (None, "supervisor dado de baja")
    return None, "certificado sin permiso en el panel"


def supervisor_actual():
    r, s = rol()
    return s if r == "supervisor" else None


def puede(permiso, linea=None):
    """¿El usuario de esta petición puede usar ese permiso (en esa línea)? El admin siempre."""
    r, s = rol()
    if r == "admin":
        return True
    if r != "supervisor" or permiso not in (s.get("permisos") or []):
        return False
    return linea is None or str(linea) in {str(x) for x in s.get("lineas") or []}


def gate():
    """before_request de app.py para /admin/*: respuesta 403 o None si pasa."""
    p = request.path
    if not p.startswith("/admin"):
        return None
    r, s = rol()
    if r == "admin":
        return None
    if r == "supervisor" and p in ("/admin", "/admin/"):
        from flask import redirect
        return redirect("/admin/sup")
    if r == "supervisor" and any(p == x or p.startswith(x + "/") for x in RUTAS_SUPERVISOR):
        if p.startswith("/admin/afectacion") and "avisos" not in s.get("permisos", []):
            return _prohibido("No tienes permiso de avisos.")
        if p.startswith("/admin/trazos") and "trazos" not in s.get("permisos", []):
            return _prohibido("No tienes permiso de desvíos.")
        if p.startswith("/admin/sup/unidades") and "unidades" not in s.get("permisos", []):
            return _prohibido("No tienes permiso de unidades.")
        return None
    if r == "supervisor":
        return _prohibido("Esta sección es solo del administrador.")
    return _prohibido(s or "No autorizado")


def _prohibido(motivo):
    if request.method == "GET" and "text/html" in (request.headers.get("Accept") or ""):
        return Response(f"<!doctype html><meta charset=utf-8><body style='font:16px system-ui;background:#111;color:#eee;padding:20px'>"
                        f"<h2>Acceso no permitido</h2><p>{html.escape(motivo)}</p><p><a style='color:#bbb' href='/admin/sup'>Ir a mi panel</a></p>",
                        status=403, mimetype="text/html")
    return Response(json.dumps({"ok": False, "error": motivo}, ensure_ascii=False), status=403, mimetype="application/json")


def filtrar_lineas_html(texto):
    """Quita de un <select> de líneas las que el supervisor no tiene (páginas de avisos/trazos)."""
    s = supervisor_actual()
    if not s:
        return texto
    mias = {str(x) for x in s.get("lineas") or []}
    return re.sub(r'<option value="(\d+)">[^<]*</option>',
                  lambda m: m.group(0) if m.group(1) in mias else "", texto)


# --- preferencia ----------------------------------------------------------------------------
def preferente(device_id):
    """¿Este dispositivo es de un supervisor con preferencia (directo o por su cuenta)?"""
    if not device_id:
        return False
    uid = None
    for s in supervisores():
        if not s.get("activo", True) or "preferencia" not in (s.get("permisos") or []):
            continue
        if device_id in (s.get("dispositivos") or []):
            return True
        if s.get("cuentas"):
            if uid is None:
                try:
                    import cuentas_dispositivos
                    uid = (cuentas_dispositivos.de(device_id) or {}).get("uid") or ""
                except Exception:
                    uid = ""
            if uid and uid in s["cuentas"]:
                return True
    return False


# --- estado de unidades ---------------------------------------------------------------------
def marcas(ahora=None):
    ahora = ahora or time.time()
    d = _leer(UNIDADES_FILE, {})
    return {k: v for k, v in d.items() if isinstance(v, dict) and float(v.get("hasta", 0)) > ahora}


_filtro_cache = {"clave": None, "out": None}


def filtrar_vehiculos(payload):
    """Quita de /data/vehicles.json las unidades marcadas guardadas o fuera de servicio.
    payload: str JSON (lista). Devuelve str o None si no hay nada que quitar."""
    m = marcas()
    if not m:
        return None
    try:
        clave = (hash(payload), os.path.getmtime(UNIDADES_FILE), int(time.time() // 60))
    except OSError:
        return None
    if _filtro_cache["clave"] == clave:
        return _filtro_cache["out"]
    lista = json.loads(payload)
    out = json.dumps([u for u in lista if str(u.get("label") or u.get("id")) not in m], ensure_ascii=False,
                     separators=(",", ":"))
    _filtro_cache.update(clave=clave, out=out)
    return out


def _fin_del_dia(ts, dias=1):
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Mexico_City")
    except Exception:
        from datetime import timezone, timedelta
        tz = timezone(timedelta(hours=-6))
    from datetime import datetime, timedelta as td
    d = datetime.fromtimestamp(ts, tz) + td(days=dias - 1)
    return d.replace(hour=23, minute=59, second=0, microsecond=0).timestamp()


def _unidades_vivas():
    try:
        return list(_vivo["fn"]() or []) if _vivo["fn"] else []
    except Exception:
        return []


# --- rutas del supervisor -------------------------------------------------------------------
@admin_supervisores_bp.route("/admin/sup", methods=["GET"])
def inicio():
    r, s = rol()
    if r == "admin":
        s = {"nombre": "Administrador", "lineas": ["todas"], "permisos": list(PERMISOS)}
    elif r != "supervisor":
        return _prohibido(s or "No autorizado")
    from admin_panel import _ESTILO
    e_ = html.escape
    botones = []
    if "avisos" in s["permisos"]:
        botones.append(("/admin/afectacion", "Avisos", "afectación de tus líneas"))
    if "trazos" in s["permisos"]:
        botones.append(("/admin/trazos", "Desvíos", "trazos temporales"))
    if "unidades" in s["permisos"]:
        botones.append(("/admin/sup/unidades", "Unidades", "guardadas / fuera de servicio"))
    grid = "".join(f"<a class='btn' href='{h}'><b>{t}</b><span>{d}</span></a>" for h, t, d in botones)
    pref = ("<p class='hint'>⭐ Tus dispositivos tienen preferencia: nunca quedan bloqueados.</p>"
            if "preferencia" in s["permisos"] else "")
    return Response(f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Supervisor</title></head><body>
<h1>{e_(s.get('nombre') or s.get('cn', ''))}</h1>
<p class="hint">Líneas: {e_(', '.join(str(x) for x in s['lineas']))}</p>
<div class="grid">{grid or '<p>No tienes herramientas asignadas.</p>'}</div>{pref}
</body></html>""", mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_supervisores_bp.route("/admin/sup/unidades", methods=["GET"])
def unidades():
    r, s = rol()
    mias = None if r == "admin" else {str(x) for x in (s or {}).get("lineas") or []}
    from admin_panel import _ESTILO, _fecha
    e_ = lambda x: html.escape(str(x if x is not None else ""), quote=True)
    m = marcas()
    vivas = [u for u in _unidades_vivas() if mias is None or str(u.get("line")) in mias]
    vivas.sort(key=lambda u: (str(u.get("line")), str(u.get("label"))))
    vistas = {str(u.get("label")) for u in vivas}
    filas = []
    for u in vivas:
        lab = str(u.get("label") or u.get("id"))
        filas.append(f"<tr><td><b>{e_(lab)}</b><br><small>L{e_(u.get('line'))} · {e_(u.get('origen'))} → {e_(u.get('destino'))}</small></td>"
                     f"<td><button class='sec' data-u='{e_(lab)}' data-l='{e_(u.get('line'))}' data-e='guardada'>Guardada</button> "
                     f"<button class='sec' data-u='{e_(lab)}' data-l='{e_(u.get('line'))}' data-e='fuera_servicio'>Fuera de servicio</button></td></tr>")
    ocultas = []
    for lab, v in sorted(m.items()):
        if mias is not None and str(v.get("linea")) not in mias:
            continue
        ocultas.append(f"<tr><td><b>{e_(lab)}</b><br><small>L{e_(v.get('linea'))} · {e_(ESTADOS_UNIDAD.get(v.get('estado'), v.get('estado')))}"
                       f" · hasta {e_(_fecha(v.get('hasta')))} · {e_(v.get('por'))}</small></td>"
                       f"<td><button data-u='{e_(lab)}' data-l='{e_(v.get('linea'))}' data-e='en_servicio'>En servicio</button></td></tr>")
    return Response(f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Unidades</title></head><body>
<p><a href="/admin/sup" style="color:#bbb">← Mi panel</a></p>
<h1>Estado de unidades</h1>
<p class="hint">Una unidad guardada o fuera de servicio deja de salir en el mapa de la app y de la web hasta la
fecha elegida o hasta que la regreses a servicio.</p>
<label>Duración</label><select id="dias" style="width:100%;padding:12px;border-radius:10px;background:#1c1c1c;color:#eee;border:1px solid #333">
<option value="1">Hasta hoy 23:59</option><option value="2">Hasta mañana 23:59</option><option value="7">7 días</option><option value="30">30 días</option></select>
<div id="msg"></div>
<h2>Ocultas ahora ({len(ocultas)})</h2><table>{''.join(ocultas) or '<tr><td>Ninguna.</td></tr>'}</table>
<h2>En vivo ({len(vivas)})</h2><table>{''.join(filas) or '<tr><td>No hay unidades en vivo de tus líneas.</td></tr>'}</table>
<script>
 var tk = localStorage.getItem('geomb_admin_token') || '';
 var nom = {{guardada:'GUARDADA en patio', fuera_servicio:'FUERA DE SERVICIO', en_servicio:'de vuelta EN SERVICIO'}};
 document.querySelectorAll('button[data-u]').forEach(function(b){{
  b.addEventListener('click', function(){{
   var d = document.getElementById('dias'); var dur = d.options[d.selectedIndex].text;
   var txt = '¿Marcar la unidad ' + b.dataset.u + ' (L' + b.dataset.l + ') como ' + nom[b.dataset.e] + '?' +
     (b.dataset.e === 'en_servicio' ? '\\n\\nVuelve a salir en el mapa.' : '\\n\\nDeja de salir en el mapa de la app y la web. Duración: ' + dur + '.');
   if (!confirm(txt)) return;
   fetch('/admin/sup/unidades/marcar', {{method:'POST', headers:{{'Content-Type':'application/json','X-Admin-Token': tk}},
     body: JSON.stringify({{unidad: b.dataset.u, linea: b.dataset.l, estado: b.dataset.e, dias: parseInt(d.value, 10)}})}})
    .then(function(r){{ return r.json(); }}).then(function(j){{
     var m = document.getElementById('msg'); m.style.display = 'block';
     if (j.ok) {{ m.className = 'okm'; m.textContent = '✅ Listo'; setTimeout(function(){{ location.reload(); }}, 700); }}
     else {{ m.className = 'errm'; m.textContent = '⚠ ' + j.error; }}
    }});
  }});
 }});
</script></body></html>""", mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_supervisores_bp.route("/admin/sup/unidades/marcar", methods=["POST"])
def marcar():
    b = request.get_json(silent=True) or {}
    lab = str(b.get("unidad") or "").strip()[:20]
    estado = b.get("estado")
    if not lab or estado not in ("guardada", "fuera_servicio", "en_servicio"):
        return {"ok": False, "error": "datos inválidos"}, 400
    # La línea sale del feed (o de la marca ya puesta), nunca de lo que mande el navegador.
    linea = next((str(u.get("line")) for u in _unidades_vivas() if str(u.get("label") or u.get("id")) == lab), None)
    with _lock:
        d = dict(_leer(UNIDADES_FILE, {}))
        if linea is None and lab in d:
            linea = str(d[lab].get("linea"))
        if linea is None:
            return {"ok": False, "error": "esa unidad no está en vivo"}, 404
        if not puede("unidades", linea):
            return {"ok": False, "error": f"la unidad es de la línea {linea}, que no tienes asignada"}, 403
        r, s = rol()
        quien = "admin" if r == "admin" else (s.get("nombre") or s["cn"])
        ahora = time.time()
        d = {k: v for k, v in d.items() if float(v.get("hasta", 0)) > ahora}
        if estado == "en_servicio":
            d.pop(lab, None)
        else:
            try:
                dias = max(1, min(30, int(b.get("dias") or 1)))
            except (TypeError, ValueError):
                dias = 1
            d[lab] = {"estado": estado, "linea": linea, "por": quien, "desde": int(ahora),
                      "hasta": int(_fin_del_dia(ahora, dias))}
        _escribir(UNIDADES_FILE, d)
    return {"ok": True, "unidad": lab, "estado": estado}


# --- administración (solo admin) ------------------------------------------------------------
@admin_supervisores_bp.route("/admin/supervisores", methods=["GET"])
def pagina():
    if rol()[0] != "admin":
        return _prohibido("Solo el administrador.")
    return Response(_html_admin(), mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_supervisores_bp.route("/admin/supervisores/guardar", methods=["POST"])
def guardar():
    if rol()[0] != "admin":
        return {"ok": False, "error": "solo el administrador"}, 403
    b = request.get_json(silent=True) or {}
    cn = str(b.get("cn") or "").strip()
    if not _CN_RE.match(cn):
        return {"ok": False, "error": "CN inválido: letras, números, punto, guion (2 a 63)"}, 400
    if cn in _admin_cns():
        return {"ok": False, "error": "ese CN es del administrador"}, 400
    sups = [dict(s) for s in supervisores()]
    if b.get("accion") == "borrar":
        sups = [s for s in sups if s["cn"] != cn]
    else:
        import admin_afect
        validas = {v for v, _ in admin_afect.LINEAS}
        lineas = [str(x) for x in b.get("lineas") or [] if str(x) in validas]
        permisos = [p for p in b.get("permisos") or [] if p in PERMISOS]
        if not lineas and any(p in permisos for p in ("avisos", "trazos", "unidades")):
            return {"ok": False, "error": "asigna al menos una línea"}, 400
        cuentas = []
        for c in b.get("cuentas") or []:
            c = str(c).strip()
            if "@" in c:
                import cuentas_dispositivos
                uid = cuentas_dispositivos.uid_de_correo(c)
                if not uid:
                    return {"ok": False, "error": f"{c} no ha abierto la app con sesión iniciada"}, 400
                c = uid
            if c:
                cuentas.append(c)
        reg = {"cn": cn, "nombre": str(b.get("nombre") or "").strip()[:80], "lineas": lineas, "permisos": permisos,
               "dispositivos": [str(x).strip() for x in b.get("dispositivos") or [] if str(x).strip()][:10],
               "cuentas": cuentas[:5], "activo": b.get("activo", True) is not False}
        sups = [s for s in sups if s["cn"] != cn] + [reg]
    _escribir(SUPERVISORES_FILE, {"supervisores": sups})
    return {"ok": True}


def _html_admin():
    from admin_panel import _ESTILO
    import admin_afect
    e_ = lambda x: html.escape(str(x if x is not None else ""), quote=True)
    sin_dn = not cn_actual()
    aviso = ("<div class='item' style='border-color:#D40D0D'><b>⚠ nginx no manda X-Client-DN.</b> Hasta agregar "
             "<code>proxy_set_header X-Client-DN $ssl_client_s_dn;</code> en el sitio :8443, en cuanto des de alta un "
             "supervisor se negarán TODOS los certificados (tú entrarías solo con ADMIN_TOKEN).</div>") if sin_dn else ""
    try:
        import cuentas_dispositivos
        correos = {v.get("uid"): v.get("email") for v in cuentas_dispositivos.todos().values()}
    except Exception:
        correos = {}
    tarjetas = "".join(
        f"<div class='item'><b>{e_(s.get('nombre') or s['cn'])}</b> · <code>{e_(s['cn'])}</code>"
        f"{'' if s.get('activo', True) else ' · <span class=mal>DADO DE BAJA</span>'}<br>"
        f"<small>Líneas: {e_(', '.join(s.get('lineas') or []) or '—')} · "
        f"{e_(', '.join(PERMISOS[p] for p in s.get('permisos') or [] if p in PERMISOS) or 'sin permisos')}<br>"
        f"Dispositivos: {len(s.get('dispositivos') or [])} · Cuentas: {e_(', '.join(correos.get(u) or u for u in s.get('cuentas') or []) or '—')}</small><br>"
        f"<button class='sec' data-editar='{e_(json.dumps(dict(s, cuentas=[correos.get(u) or u for u in s.get('cuentas') or []]), ensure_ascii=False))}'>Editar</button> "
        f"<button class='sec' data-borrar='{e_(s['cn'])}'>Borrar</button></div>"
        for s in supervisores()) or "<p class='hint'>No hay supervisores.</p>"
    lineas = "".join(f"<label><input type='checkbox' name='lin' value='{v}'> {e_(t)}</label>" for v, t in admin_afect.LINEAS)
    permisos = "".join(f"<label><input type='checkbox' name='perm' value='{k}'> {e_(t)}</label>" for k, t in PERMISOS.items())
    return f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Supervisores</title>
<style>.modos label{{font-size:14px}}</style></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Superusuarios</h1>
<p class="hint">Cada supervisor o base de patio entra a https://geomb.duckdns.org:8443/admin/sup con SU certificado
(se emite con <code>tools/emitir_cert_supervisor.sh</code> donde tengas la llave de la CA). El CN del certificado debe
ser el mismo que pongas aquí. Darlo de baja o borrarlo le quita el acceso al instante.</p>
{aviso}
{tarjetas}
<h2>Alta o cambio</h2>
<label>CN del certificado</label><input id="cn" maxlength="63" placeholder="sup-patio-norte">
<label>Nombre</label><input id="nombre" maxlength="80" placeholder="Patio Norte (encierro L1)">
<label>Líneas</label><div class="modos">{lineas}</div>
<label>Permisos</label><div class="modos">{permisos}</div>
<label>Dispositivos con preferencia (ID de instalación, uno por línea)</label><textarea id="dispositivos"></textarea>
<label>Cuentas con preferencia (correo o uid, uno por línea)</label><textarea id="cuentas"></textarea>
<div class="modos"><label><input type="checkbox" id="activo" checked> Activo</label></div>
<button id="btnGuardar">Guardar</button>
<div id="msg"></div>
<script>
 var tk = localStorage.getItem('geomb_admin_token') || '';
 function aviso(ok, t){{ var m = document.getElementById('msg'); m.style.display = 'block'; m.className = ok ? 'okm' : 'errm'; m.textContent = t; }}
 function lista(id){{ return document.getElementById(id).value.split('\\n').map(function(x){{ return x.trim(); }}).filter(Boolean); }}
 function marcados(n){{ return Array.prototype.map.call(document.querySelectorAll('input[name=' + n + ']:checked'), function(x){{ return x.value; }}); }}
 function post(d){{ return fetch('/admin/supervisores/guardar', {{method:'POST', headers:{{'Content-Type':'application/json','X-Admin-Token': tk}},
   body: JSON.stringify(d)}}).then(function(r){{ return r.json(); }}); }}
 document.getElementById('btnGuardar').addEventListener('click', function(){{
  var d = {{accion:'guardar', cn: document.getElementById('cn').value.trim(), nombre: document.getElementById('nombre').value.trim(),
   lineas: marcados('lin'), permisos: marcados('perm'), dispositivos: lista('dispositivos'), cuentas: lista('cuentas'),
   activo: document.getElementById('activo').checked}};
  var txt = '¿Guardar al supervisor ' + d.cn + '?\\n\\nLíneas: ' + (d.lineas.join(', ') || 'ninguna') + '\\nPermisos: ' +
   (d.permisos.join(', ') || 'ninguno') + '\\n' + (d.activo ? 'Puede entrar con su certificado.' : 'DADO DE BAJA: no podrá entrar.');
  if (!confirm(txt)) return;
  post(d).then(function(j){{ j.ok ? location.reload() : aviso(false, '⚠ ' + j.error); }});
 }});
 document.querySelectorAll('[data-editar]').forEach(function(b){{ b.addEventListener('click', function(){{
  var s = JSON.parse(b.dataset.editar);
  document.getElementById('cn').value = s.cn; document.getElementById('nombre').value = s.nombre || '';
  document.querySelectorAll('input[name=lin]').forEach(function(x){{ x.checked = (s.lineas || []).indexOf(x.value) >= 0; }});
  document.querySelectorAll('input[name=perm]').forEach(function(x){{ x.checked = (s.permisos || []).indexOf(x.value) >= 0; }});
  document.getElementById('dispositivos').value = (s.dispositivos || []).join('\\n');
  document.getElementById('cuentas').value = (s.cuentas || []).join('\\n');
  document.getElementById('activo').checked = s.activo !== false; window.scrollTo(0, document.body.scrollHeight);
 }}); }});
 document.querySelectorAll('[data-borrar]').forEach(function(b){{ b.addEventListener('click', function(){{
  if (!confirm('¿Borrar al supervisor ' + b.dataset.borrar + '? Pierde el acceso al instante.')) return;
  post({{accion:'borrar', cn: b.dataset.borrar}}).then(function(j){{ j.ok ? location.reload() : aviso(false, '⚠ ' + j.error); }});
 }}); }});
</script></body></html>"""
