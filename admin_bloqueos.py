# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_bloqueos.py   (Blueprint de Flask)
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
"""
admin_bloqueos.py — Bloqueo de acceso por DISPOSITIVO y por RED (IP / rango CIDR).
-------------------------------------------------------------------------------------
Para cortar el acceso a quien use GeoMB o sus datos para fines propios sin autorización
(Términos y condiciones → "Usos no permitidos" / "Suspensión y bloqueo").

  GET  /admin/bloqueos          -> panel (mismo mTLS que /admin/afectacion): lista de bloqueos,
                                   dispositivos/IPs vistos recientemente y formulario.
  POST /admin/bloqueos/guardar  -> {"accion": "agregar"|"quitar", "tipo": "dispositivo"|"red"|"cuenta",
                                    "valor": "...", "motivo": "..."}
  GET  /data/acceso.json        -> {"bloqueado": bool, "motivo": str} para el dispositivo/red que
                                   pregunta (la app lo consulta al arrancar y muestra la pantalla
                                   de acceso bloqueado).

app.py rechaza con 403 {"error": "acceso_bloqueado"} las llamadas a /data/* y /api/* de un
dispositivo (header X-Device-ID, identificador aleatorio de la instalación) o una IP bloqueados.
Excepciones: /data/acceso.json y la eliminación de cuenta (/api/account/delete, /delete-account),
que siempre se permiten (derecho de cancelación de datos).

Ante cualquier duda (archivo ausente o corrupto) NO se bloquea a nadie.
La IP se toma de la ÚLTIMA entrada de X-Forwarded-For (la que fija/agrega nginx; las anteriores las
puede inventar el cliente) o, si no viene, de X-Real-IP.
"""

import collections
import ipaddress
import json
import os
import threading
import time

from flask import Blueprint, Response, request

from admin_afect import _token_ok   # mismo criterio mTLS/token que /admin/afectacion

admin_bloqueos_bp = Blueprint("admin_bloqueos", __name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
BLOQUEOS_FILE = os.environ.get("BLOQUEOS_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "bloqueos.json")

# Rutas que NUNCA se bloquean (la consulta de estado y el derecho a borrar la cuenta).
RUTAS_LIBRES = ("/data/acceso.json", "/api/account/delete", "/data/version.json")

_lock = threading.Lock()
_cache = {"mtime": None, "datos": None}
# Últimos dispositivos/IPs vistos (solo en memoria, para identificar a quién bloquear desde el
# panel; se pierde al reiniciar). device_id -> {ip, version, visto, peticiones}
_RECIENTES_MAX = 300
_recientes = collections.OrderedDict()


# ---------------------------------------------------------------- datos

def _vacio():
    return {"dispositivos": [], "redes": [], "cuentas": []}


def cargar():
    """Bloqueos vigentes (con caché por mtime). Nunca lanza: ante error, sin bloqueos."""
    try:
        mtime = os.path.getmtime(BLOQUEOS_FILE)
    except OSError:
        return _vacio()
    with _lock:
        if _cache["mtime"] == mtime and _cache["datos"] is not None:
            return _cache["datos"]
    try:
        with open(BLOQUEOS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        datos = {"dispositivos": [x for x in d.get("dispositivos", []) if x.get("id")],
                 "redes": [x for x in d.get("redes", []) if x.get("cidr")],
                 "cuentas": [x for x in d.get("cuentas", []) if x.get("uid")]}
        for r in datos["redes"]:
            r["_net"] = ipaddress.ip_network(r["cidr"], strict=False)
    except Exception:
        datos = _vacio()
    with _lock:
        _cache["mtime"], _cache["datos"] = mtime, datos
    return datos


def _guardar(datos):
    os.makedirs(os.path.dirname(BLOQUEOS_FILE), exist_ok=True)
    limpio = {"actualizado": int(time.time()),
              "dispositivos": [x for x in datos["dispositivos"] if _vigente(x)],
              "cuentas": [x for x in datos.get("cuentas", []) if _vigente(x)],
              "redes": [{k: v for k, v in r.items() if not k.startswith("_")} for r in datos["redes"] if _vigente(r)]}
    tmp = BLOQUEOS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(limpio, f, ensure_ascii=False, indent=1)
    os.replace(tmp, BLOQUEOS_FILE)


def ip_cliente(req=None):
    """IP real del cliente. Primero la ÚLTIMA entrada de X-Forwarded-For: el nginx del EC2 la fija con
       $remote_addr (sobrescribe lo que mande el cliente) y, con $proxy_add_x_forwarded_for, la agrega al
       final. X-Real-IP solo como respaldo: ese nginx NO lo pone, así que podría venir inventado."""
    req = req or request
    xff = [p.strip() for p in (req.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
    if xff:
        return xff[-1]
    real = (req.headers.get("X-Real-IP") or "").strip()
    if real:
        return real
    return req.remote_addr or ""


def _vigente(x, ahora=None):
    """Un bloqueo con "hasta" (epoch) deja de aplicar a esa hora; sin "hasta" es permanente."""
    h = x.get("hasta")
    return not h or float(h) > (ahora or time.time())


def motivo_bloqueo(device_id, ip):
    """Motivo del bloqueo del dispositivo, la cuenta o la red, o None si tiene acceso."""
    try:
        import admin_supervisores
        if admin_supervisores.preferente(device_id):
            return None          # supervisor con preferencia: nunca se bloquea
    except Exception:
        pass
    datos = cargar()
    datos = {k: [x for x in v if _vigente(x)] for k, v in datos.items()}
    if device_id:
        for x in datos["dispositivos"]:
            if x["id"] == device_id:
                return x.get("motivo") or "dispositivo bloqueado"
        if datos["cuentas"]:
            try:
                import cuentas_dispositivos
                v = cuentas_dispositivos.de(device_id)
            except Exception:
                v = None
            if v:
                for x in datos["cuentas"]:
                    if x["uid"] == v.get("uid"):
                        return x.get("motivo") or "cuenta bloqueada"
    if ip:
        try:
            dir_ip = ipaddress.ip_address(ip)
        except ValueError:
            dir_ip = None
        if dir_ip is not None:
            for r in datos["redes"]:
                if dir_ip.version == r["_net"].version and dir_ip in r["_net"]:
                    return r.get("motivo") or "red bloqueada"
    return None


def olvidar_correo(uid):
    """Al eliminar una cuenta: quita su correo de los bloqueos (el uid ya no sirve para nada)."""
    datos = cargar()
    if not any(x["uid"] == uid and x.get("email") for x in datos["cuentas"]):
        return
    datos = {"dispositivos": list(datos["dispositivos"]), "redes": list(datos["redes"]),
             "cuentas": [dict(x, email="") if x["uid"] == uid else x for x in datos["cuentas"]]}
    _guardar(datos)


# Compañías de telefonía móvil en México, por el nombre con que registran sus redes en LACNIC.
# Sus clientes salen a internet por NAT de operador (CGNAT): una IP pública la comparten cientos o
# miles de teléfonos a la vez y cambia seguido. Bloquearla afecta a gente que no tiene que ver.
MOVILES = (("radiomovil dipsa", "Telcel"), ("telcel", "Telcel"), ("at&t", "AT&T"), ("att comunicaciones", "AT&T"),
           ("iusacell", "AT&T"), ("nextel", "AT&T"), ("pegaso", "Movistar"), ("telefonica moviles", "Movistar"),
           ("movistar", "Movistar"), ("altan", "Altán (Red Compartida: Bait, etc.)"))
_rdap_cache = {}


def quien_es_red(ip, consultar=None):
    """Dueño registrado de la red de una IP (RDAP de LACNIC, solo cuando el admin lo pide).
    {"ip", "organizacion", "bloque", "pais", "movil": nombre de compañía o "", "nota"}."""
    dir_ip = ipaddress.ip_address(ip)
    if dir_ip.is_private or dir_ip.is_loopback:
        return {"ip": ip, "organizacion": "red local", "bloque": "", "pais": "", "movil": "", "nota": ""}
    if ip in _rdap_cache and time.time() - _rdap_cache[ip][0] < 86400:
        return _rdap_cache[ip][1]
    if consultar is None:
        import requests

        def consultar(u):
            r = requests.get(u, timeout=8, headers={"Accept": "application/rdap+json"})
            r.raise_for_status()
            return r.json()
    try:
        j = consultar(f"https://rdap.lacnic.net/rdap/ip/{ip}")
    except Exception:
        j = consultar(f"https://rdap.org/ip/{ip}")
    nombres = [j.get("name") or ""]
    for ent in j.get("entities") or []:
        for v in ((ent.get("vcardArray") or [None, []])[1] or []):
            if v and v[0] in ("fn", "org"):
                nombres.append(str(v[3]))
    org = next((n for n in nombres[1:] if n), nombres[0]) or "desconocida"
    bloque = ""
    if j.get("cidr0_cidrs"):
        c = j["cidr0_cidrs"][0]
        bloque = f"{c.get('v4prefix') or c.get('v6prefix')}/{c.get('length')}"
    elif j.get("startAddress"):
        bloque = f"{j['startAddress']} - {j.get('endAddress', '')}"
    texto = " ".join(nombres).lower()
    movil = next((m for k, m in MOVILES if k in texto), "")
    nota = (f"Es red de telefonía móvil ({movil}): esa IP la comparten muchos teléfonos y cambia seguido. "
            "Bloquea mejor el dispositivo o la cuenta; si hace falta la red, que sea por pocas horas."
            if movil else "")
    res = {"ip": ip, "organizacion": org, "bloque": bloque, "pais": j.get("country") or "", "movil": movil, "nota": nota}
    _rdap_cache[ip] = (time.time(), res)
    return res


def registrar_visto(device_id, ip, version):
    if not device_id:
        return
    with _lock:
        e = _recientes.pop(device_id, None) or {"peticiones": 0}
        e.update({"ip": ip, "version": version, "visto": int(time.time())})
        e["peticiones"] += 1
        _recientes[device_id] = e
        while len(_recientes) > _RECIENTES_MAX:
            _recientes.popitem(last=False)


def gate(req=None):
    """Para el before_request de app.py: (motivo, None) si se debe rechazar; None si pasa."""
    req = req or request
    p = req.path
    if not (p.startswith("/data/") or p.startswith("/api/")) or p in RUTAS_LIBRES:
        return None
    device_id = (req.headers.get("X-Device-ID") or "").strip()
    ip = ip_cliente(req)
    registrar_visto(device_id, ip, (req.headers.get("X-App-Version") or "").strip())
    return motivo_bloqueo(device_id, ip)


def respuesta_bloqueo(motivo):
    return Response(json.dumps({"error": "acceso_bloqueado", "motivo": motivo}, ensure_ascii=False),
                    status=403, mimetype="application/json", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- rutas

@admin_bloqueos_bp.route("/data/acceso.json")
def acceso():
    device_id = (request.headers.get("X-Device-ID") or "").strip()
    try:
        import cuentas_dispositivos
        cuentas_dispositivos.registrar(device_id, request.headers.get("Authorization", ""))
    except Exception as e:
        print(f"[bloqueos] vínculo de cuenta: {type(e).__name__}", flush=True)
    motivo = motivo_bloqueo(device_id, ip_cliente())
    return Response(json.dumps({"bloqueado": motivo is not None, "motivo": motivo or ""}, ensure_ascii=False),
                    mimetype="application/json", headers={"Cache-Control": "no-store"})


@admin_bloqueos_bp.route("/admin/bloqueos", methods=["GET"])
def panel():
    if not _token_ok():
        return Response("Acceso denegado", status=403)
    return Response(_html(), mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_bloqueos_bp.route("/admin/bloqueos/guardar", methods=["POST"])
def guardar():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    b = request.get_json(silent=True) or {}
    accion, tipo = b.get("accion"), b.get("tipo")
    valor = str(b.get("valor") or "").strip()
    motivo = str(b.get("motivo") or "").strip()[:200]
    try:
        horas = float(b.get("horas") or 0)
    except (TypeError, ValueError):
        horas = -1
    if horas < 0 or horas > 24 * 365:
        return {"ok": False, "error": "duración inválida"}, 400
    hasta = int(time.time() + horas * 3600) if horas else None
    if accion not in ("agregar", "quitar") or tipo not in ("dispositivo", "red", "cuenta") or not valor:
        return {"ok": False, "error": "datos incompletos"}, 400
    if tipo == "cuenta":
        import cuentas_dispositivos
        datos = cargar()
        datos = {"dispositivos": list(datos["dispositivos"]), "redes": list(datos["redes"]),
                 "cuentas": list(datos["cuentas"])}
        if "@" in valor:
            email, uid = valor.lower(), cuentas_dispositivos.uid_de_correo(valor)
            if not uid and accion == "agregar":
                return {"ok": False, "error": "ese correo no ha abierto la app con sesión iniciada; "
                                              "no se puede saber su cuenta todavía"}, 400
        else:
            uid, email = valor, next((v.get("email", "") for v in cuentas_dispositivos.todos().values()
                                      if v.get("uid") == valor), "")
        if accion == "quitar":
            datos["cuentas"] = [x for x in datos["cuentas"] if x["uid"] != uid and (not email or x.get("email") != email)]
        else:
            datos["cuentas"] = [x for x in datos["cuentas"] if x["uid"] != uid]
            datos["cuentas"].append({"uid": uid, "email": email, "motivo": motivo, "desde": int(time.time()),
                                     **({"hasta": hasta} if hasta else {})})
        _guardar(datos)
        return {"ok": True, "accion": accion, "tipo": tipo, "valor": email or uid}
    if tipo == "red":
        try:
            valor = str(ipaddress.ip_network(valor, strict=False))
        except ValueError:
            return {"ok": False, "error": "IP o rango inválido (ej. 201.141.10.5 o 201.141.0.0/16)"}, 400
        red = ipaddress.ip_network(valor)
        if red.is_private or red.is_loopback or red.is_link_local:
            return {"ok": False, "error": "IP local/privada: bloquearía al propio servidor (nginx) y a todos"}, 400
        if red.num_addresses > 65536:
            return {"ok": False, "error": "rango demasiado grande (máximo /16): bloquearía a muchos usuarios"}, 400
    elif len(valor) > 100:
        return {"ok": False, "error": "ID de dispositivo inválido"}, 400
    datos = cargar()
    datos = {"dispositivos": list(datos["dispositivos"]), "redes": list(datos["redes"]),
             "cuentas": list(datos["cuentas"])}
    lista, clave = (datos["dispositivos"], "id") if tipo == "dispositivo" else (datos["redes"], "cidr")
    lista[:] = [x for x in lista if x[clave] != valor]
    if accion == "agregar":
        lista.append({clave: valor, "motivo": motivo, "desde": int(time.time()), **({"hasta": hasta} if hasta else {})})
    _guardar(datos)
    return {"ok": True, "accion": accion, "tipo": tipo, "valor": valor}


@admin_bloqueos_bp.route("/admin/bloqueos/red", methods=["GET"])
def red():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    ip = (request.args.get("ip") or "").strip()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return {"ok": False, "error": "IP inválida"}, 400
    try:
        return dict(quien_es_red(ip), ok=True)
    except Exception as e:
        return {"ok": False, "error": f"no se pudo consultar el registro de la red ({type(e).__name__})"}, 502


# ---------------------------------------------------------------- HTML

def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _fecha(ts):
    return time.strftime("%d/%m %H:%M", time.localtime(ts)) if ts else ""


def _vence(x):
    return ("<br><small>vence " + _fecha(x["hasta"]) + "</small>") if x.get("hasta") else "<br><small>permanente</small>"


def _html():
    datos = cargar()
    filas = []
    datos = {k: [x for x in v if _vigente(x)] for k, v in datos.items()}
    for x in datos["dispositivos"]:
        filas.append(f'<tr><td>📱</td><td class="m">{_esc(x["id"])}</td><td>{_esc(x.get("motivo", ""))}</td>'
                     f'<td>{_fecha(x.get("desde"))}{_vence(x)}</td><td><button class="q" data-t="dispositivo" '
                     f'data-v="{_esc(x["id"])}">Quitar</button></td></tr>')
    for c in datos["cuentas"]:
        filas.append(f'<tr><td>👤</td><td class="m">{_esc(c.get("email") or c["uid"])}</td><td>{_esc(c.get("motivo", ""))}</td>'
                     f'<td>{_fecha(c.get("desde"))}{_vence(c)}</td><td><button class="q" data-t="cuenta" '
                     f'data-v="{_esc(c["uid"])}">Quitar</button></td></tr>')
    for r in datos["redes"]:
        filas.append(f'<tr><td>🌐</td><td class="m">{_esc(r["cidr"])}</td><td>{_esc(r.get("motivo", ""))}</td>'
                     f'<td>{_fecha(r.get("desde"))}{_vence(r)}</td><td><button class="q" data-t="red" '
                     f'data-v="{_esc(r["cidr"])}">Quitar</button></td></tr>')
    with _lock:
        recientes = list(_recientes.items())[::-1][:100]
    try:
        import cuentas_dispositivos
        cuentas = cuentas_dispositivos.todos()
    except Exception:
        cuentas = {}

    def _fila(d, e):
        c = cuentas.get(d) or {}
        try:
            import admin_supervisores
            estrella = ' <span title="supervisor con preferencia: no se bloquea">⭐</span>' if admin_supervisores.preferente(d) else ""
        except Exception:
            estrella = ""
        correo = estrella + (f'<br><small>{_esc(c.get("email") or "cuenta sin correo")}</small>' if c.get("uid")
                  else '<br><small style="color:#888">sin sesión</small>')
        cuenta = (f'<button class="b" data-t="cuenta" data-v="{_esc(c["uid"])}">👤</button>' if c.get("uid") else "")
        return (f'<tr><td class="m">{_esc(d)}{correo}</td><td class="m">{_esc(e["ip"])}</td><td>{_esc(e["version"])}</td>'
                f'<td>{e["peticiones"]}</td><td>{_fecha(e["visto"])}</td>'
                f'<td><button class="b" data-t="dispositivo" data-v="{_esc(d)}">📱</button>'
                f'<button class="b" data-t="red" data-v="{_esc(e["ip"])}">🌐</button>{cuenta}'
                f'<button class="w" data-v="{_esc(e["ip"])}" title="¿De quién es esta red?">🔎</button></td></tr>')
    vistos = "".join(_fila(d, e) for d, e in recientes)
    return (_HTML_TPL.replace("__FILAS__", "".join(filas) or '<tr><td colspan="5">Sin bloqueos.</td></tr>')
            .replace("__VISTOS__", vistos or '<tr><td colspan="6">Aún no hay datos (se llenan con el uso).</td></tr>'))


_HTML_TPL = """<!doctype html><html lang="es"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GeoMB · Bloqueos</title>
<style>
 :root{color-scheme:dark}
 *{box-sizing:border-box}
 body{margin:0;font:15px/1.4 system-ui,Segoe UI,Roboto,sans-serif;background:#111;color:#eee;padding:16px}
 h1{font-size:19px;margin:.2em 0 .4em} h2{font-size:16px;margin:1.4em 0 .4em}
 label{display:block;margin:.7em 0 .2em;font-size:13px;color:#bbb}
 input,select{width:100%;padding:11px;border-radius:10px;border:1px solid #333;background:#1c1c1c;color:#eee;font-size:15px}
 button{border:0;border-radius:10px;background:#D40D0D;color:#fff;font-weight:600;cursor:pointer}
 #btn{margin-top:14px;width:100%;padding:14px;font-size:16px}
 .q,.b{padding:6px 9px;font-size:13px;margin:1px}.b{background:#333}
 table{width:100%;border-collapse:collapse;font-size:13px} td{padding:6px 4px;border-bottom:1px solid #262626;vertical-align:top}
 .m{font-family:ui-monospace,monospace;word-break:break-all}
 .wrap{overflow-x:auto}
 #msg{margin-top:12px;padding:11px;border-radius:10px;display:none;font-size:14px}
 .ok{background:#123d1a;color:#9be7a6}.err{background:#3d1212;color:#e79b9b}
 .hint{font-size:12px;color:#888}
</style></head><body>
<h1>Bloqueos de acceso</h1>
<div class="hint">Un dispositivo (ID aleatorio de la instalación) o una red (IP o rango, máximo /16) bloqueados
reciben 403 en /data y /api, y la app muestra una pantalla de acceso bloqueado. Siempre pueden eliminar su
cuenta. Bloquear una IP de datos móviles (Telcel, AT&amp;T, Movistar, Bait…) afecta a otros usuarios de la misma
compañía, porque comparten IP: prefiere el dispositivo o la cuenta, y si hace falta la red, por pocas horas. Usa 🔎
en «Vistos recientemente» para saber de quién es una red.</div>

<label>Token de admin (opcional, con certificado no hace falta)</label>
<input id="token" type="password" autocomplete="off" placeholder="solo si no usas certificado">

<h2>Agregar bloqueo</h2>
<label>Tipo</label>
<select id="tipo"><option value="dispositivo">Dispositivo (ID)</option><option value="red">Red (IP o rango CIDR)</option><option value="cuenta">Cuenta (correo o uid)</option></select>
<label>Valor</label>
<input id="valor" autocomplete="off" placeholder="ID del dispositivo, o 201.141.10.5, o 201.141.0.0/24">
<label>Duración</label>
<select id="horas"><option value="0">Permanente</option><option value="2">2 horas</option><option value="24">24 horas</option>
<option value="168">7 días</option><option value="720">30 días</option></select>
<label>Motivo (se le muestra al usuario)</label>
<input id="motivo" maxlength="200" placeholder="Uso no autorizado de la información de GeoMB">
<button id="btn">Bloquear</button>
<div id="msg"></div>

<h2>Vigentes</h2>
<div class="wrap"><table>__FILAS__</table></div>

<h2>Vistos recientemente</h2>
<div class="hint">Solo en memoria (se borra al reiniciar el servicio). 📱 bloquea el dispositivo, 🌐 su IP, 👤 su cuenta (todos los teléfonos donde inicie sesión). El correo sale
solo si la app abrió con sesión iniciada (versión nueva) y se borra al eliminar la cuenta.</div>
<div class="wrap"><table><tr><td>Dispositivo</td><td>IP</td><td>Versión</td><td>Pet.</td><td>Visto</td><td></td></tr>__VISTOS__</table></div>
<script>
 var tk = document.getElementById('token');
 tk.value = localStorage.getItem('geomb_admin_token') || '';
 tk.addEventListener('change', function(){ localStorage.setItem('geomb_admin_token', tk.value); });
 function enviar(accion, tipo, valor, motivo){
  var m = document.getElementById('msg'); m.style.display = 'block';
  fetch('/admin/bloqueos/guardar', {method:'POST', headers:{'Content-Type':'application/json',
    'X-Admin-Token': tk.value}, body: JSON.stringify({accion:accion, tipo:tipo, valor:valor, motivo:motivo,
    horas: accion === 'agregar' ? parseFloat(document.getElementById('horas').value || '0') : 0})})
   .then(function(r){ return r.json(); })
   .then(function(j){
    if (j.ok) { m.className = 'ok'; m.textContent = '✅ ' + (j.accion === 'agregar' ? 'Bloqueado: ' : 'Quitado: ') + j.valor;
                setTimeout(function(){ location.reload(); }, 700); }
    else { m.className = 'err'; m.textContent = '⚠ ' + j.error; }
   }).catch(function(e){ m.className = 'err'; m.textContent = '⚠ ' + e; });
 }
 document.getElementById('btn').addEventListener('click', function(){
  var t = document.getElementById('tipo').value, v = document.getElementById('valor').value.trim();
  var qu = {dispositivo: 'ese dispositivo deja de recibir datos (unidades, afectaciones, voz) y ve un aviso de bloqueo',
            red: 'TODOS los dispositivos con esa IP o rango dejan de recibir datos (puede afectar a más personas en la misma red)',
            cuenta: 'esa cuenta queda bloqueada en todos los teléfonos donde inicie sesión'}[t] || 'se bloquea';
  if (!v) { alert('Falta el valor a bloquear.'); return; }
  if (!confirm('¿Bloquear ' + t + ' «' + v + '»?\\n\\nEfecto: ' + qu + '.\\nSe puede quitar después o deshacer en la bitácora.')) return;
  var hs = document.getElementById('horas'); var hsTxt = hs.options[hs.selectedIndex].text;
  if (!confirm('Duración: ' + hsTxt + '.' + (t === 'red' && hs.value === '0' ? '\\n\\nUn bloqueo de red PERMANENTE puede dejar fuera a otras personas cuando esa IP pase a otro usuario (pasa mucho en datos móviles).' : ''))) return;
  if (t === 'red' && v.indexOf('/') >= 0 && !confirm('Es un rango de red: puede bloquear a muchas personas. ¿Seguro?')) return;
  enviar('agregar', document.getElementById('tipo').value, document.getElementById('valor').value,
         document.getElementById('motivo').value);
 });
 document.querySelectorAll('.q').forEach(function(b){ b.addEventListener('click', function(){
  if (confirm('¿Quitar el bloqueo de ' + b.dataset.v + '?')) enviar('quitar', b.dataset.t, b.dataset.v, '');
 }); });
 document.querySelectorAll('.w').forEach(function(b){ b.addEventListener('click', function(){
  var m = document.getElementById('msg'); m.style.display = 'block'; m.className = ''; m.textContent = 'Consultando el registro de la red…';
  window.scrollTo(0, 0);
  fetch('/admin/bloqueos/red?ip=' + encodeURIComponent(b.dataset.v), {headers:{'X-Admin-Token': tk.value}})
   .then(function(r){ return r.json(); })
   .then(function(j){
    if (!j.ok) { m.className = 'err'; m.textContent = '⚠ ' + j.error; return; }
    m.className = j.movil ? 'err' : 'ok';
    m.textContent = j.ip + ': ' + j.organizacion + (j.pais ? ' (' + j.pais + ')' : '') + (j.bloque ? ' · bloque ' + j.bloque : '') +
      (j.nota ? '\\n\\n⚠ ' + j.nota : '');
    m.style.whiteSpace = 'pre-line';
    document.getElementById('tipo').value = 'red'; document.getElementById('valor').value = j.ip;
    if (j.movil) document.getElementById('horas').value = '2';
   }).catch(function(e){ m.className = 'err'; m.textContent = '⚠ ' + e; });
 }); });
 document.querySelectorAll('.b').forEach(function(b){ b.addEventListener('click', function(){
  document.getElementById('tipo').value = b.dataset.t; document.getElementById('valor').value = b.dataset.v;
  window.scrollTo(0, 0);
 }); });
</script>
</body></html>"""
