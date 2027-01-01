# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : admin_contingencia.py   (Blueprint de Flask + revisión en segundo plano)
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Modos de contingencia: un botón para cada situación probable, con la lista de lo que
# va a hacer, confirmación y FIN AUTOMÁTICO (a una hora de CDMX o cuando se resuelva):
#
#   mantenimiento  Mantenimiento programado: web en soporte con mensaje; opcional,
#                  mensaje a todos los usuarios. Al terminar, la web se abre sola.
#   feed_caido     Feed de unidades caído: apaga las ubicaciones (para no enseñar
#                  unidades congeladas) y pide a Sonda una liga nueva; opcional, mensaje
#                  a todos. Termina solo cuando el feed vuelve (o a la hora fijada).
#   cierre         Cierre o manifestación masiva: el mismo aviso en varias líneas a la
#                  vez (push + panel de afectaciones) hasta la hora fijada; opcional,
#                  "Servicio restablecido" por push al terminar.
#   saturado       Servidor saturado: apaga la voz nueva (no sintetiza) y Didit.
#
# Solo un modo activo a la vez. Al terminar se regresan SOLO los interruptores que el modo
# cambió y solo si siguen como el modo los dejó (si el admin los movió a mano en medio,
# se respeta lo que puso). Todo queda en la bitácora.
#
# Estado en data/contingencia.json (fuera de git).
# ============================================================
"""
  GET  /admin/contingencia              -> modos, el activo y su fin.
  POST /admin/contingencia/activar      -> {"modo", "hasta": "YYYY-MM-DDTHH:MM" (CDMX), ...parámetros}
  POST /admin/contingencia/terminar     -> termina el modo activo ahora.
"""

import html
import json
import os
import threading
import time

from flask import Blueprint, Response, request

from admin_afect import _token_ok

admin_contingencia_bp = Blueprint("admin_contingencia", __name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONTINGENCIA_FILE = os.environ.get("CONTINGENCIA_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "contingencia.json")
MAX_HORAS = 72
FEED_VUELTO_MIN = 3      # el feed "volvió" si se actualizó hace menos de esto

MODOS = {
    "mantenimiento": {
        "nombre": "Mantenimiento programado",
        "cuando": "Vas a trabajar en el servidor o en la web y no quieres que la gente vea errores.",
        "hace": ["Pone la web en soporte (aviso de mantenimiento con tu mensaje).",
                 "Opcional: manda un mensaje a todos los usuarios.",
                 "A la hora de fin, la web se abre sola."],
        "servicio": {"web_soporte": True},
    },
    "feed_caido": {
        "nombre": "Feed de unidades caído",
        "cuando": "Sonda dejó de mandar posiciones o manda unidades congeladas.",
        "hace": ["Apaga las ubicaciones: la app y la web muestran el mapa sin unidades.",
                 "Pide a Sonda una liga nueva de tiempo real.",
                 "Opcional: manda un mensaje a todos los usuarios.",
                 "Termina solo cuando el feed vuelve a actualizarse (o a la hora de fin)."],
        "servicio": {"unidades": False},
    },
    "cierre": {
        "nombre": "Cierre o manifestación masiva",
        "cuando": "Una marcha, evento o cierre afecta varias líneas a la vez.",
        "hace": ["Manda el mismo aviso por push a cada línea elegida.",
                 "Lo pone en el panel de afectaciones de la app hasta la hora de fin (tope: 23:59 de hoy).",
                 "Opcional: al terminar, manda «Servicio restablecido» por push a esas líneas."],
        "servicio": {},
    },
    "saturado": {
        "nombre": "Servidor saturado",
        "cuando": "El servidor va lento, el disco se llena o sube el gasto de voz.",
        "hace": ["Apaga la voz nueva: solo se usan frases ya guardadas (no se paga Fish/Polly).",
                 "Apaga Didit (verificación de identidad).",
                 "A la hora de fin, los vuelve a encender."],
        "servicio": {"voz_nueva": False, "didit": False},
    },
}

_lock = threading.Lock()
_hilo = None


def activo():
    try:
        with open(CONTINGENCIA_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and d.get("modo") in MODOS else None
    except Exception:
        return None


def _guardar(d):
    os.makedirs(os.path.dirname(CONTINGENCIA_FILE), exist_ok=True)
    if d is None:
        try:
            os.remove(CONTINGENCIA_FILE)
        except FileNotFoundError:
            pass
        return
    tmp = CONTINGENCIA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, CONTINGENCIA_FILE)


def _servicio_cambiar(cambios, mensaje=None):
    """Aplica cambios a /admin/servicio. Devuelve los valores que había antes (solo de esas claves)."""
    import admin_servicio
    e = admin_servicio.estado()
    antes = {k: e[k] for k in cambios}
    nuevo = {k: e[k] for k in ("unidades", "web_soporte", "mensaje", "voz_nueva", "feed_mexibus", "didit")}
    nuevo.update(cambios)
    if mensaje is not None:
        antes["mensaje"] = e["mensaje"]
        nuevo["mensaje"] = mensaje
    admin_servicio._guardar(nuevo)
    return antes


def _servicio_regresar(antes, puestos):
    """Regresa cada clave a 'antes' SOLO si sigue con el valor que puso el modo."""
    import admin_servicio
    e = admin_servicio.estado()
    nuevo = {k: e[k] for k in ("unidades", "web_soporte", "mensaje", "voz_nueva", "feed_mexibus", "didit")}
    regresados = []
    for k, v in antes.items():
        if k in puestos and e.get(k) == puestos[k]:
            nuevo[k] = v
            regresados.append(k)
    if regresados:
        admin_servicio._guardar(nuevo)
    return regresados


def _mensaje_todos(titulo, texto):
    import admin_panel
    return admin_panel._enviar_fcm(titulo, texto)


def _anotar(nota):
    try:
        import admin_bitacora
        admin_bitacora.registrar("contingencia", None, None, "automático", nota=nota)
    except Exception:
        pass


def _hora(texto):
    import admin_panel
    return admin_panel._hora_cdmx(texto)


def activar(modo, body, ahora=None):
    """Activa un modo. Devuelve (ok, mensaje_o_estado)."""
    ahora = time.time() if ahora is None else ahora
    if modo not in MODOS:
        return False, "modo desconocido"
    if activo():
        return False, "ya hay un modo activo: termínalo primero"
    hasta = _hora(body.get("hasta"))
    if hasta is None:
        return False, "falta la hora de fin (hora de CDMX)"
    if hasta <= ahora + 60:
        return False, "la hora de fin ya pasó"
    if hasta > ahora + MAX_HORAS * 3600:
        return False, f"máximo {MAX_HORAS} h"
    d = {"modo": modo, "inicio": int(ahora), "hasta": int(hasta), "puestos": dict(MODOS[modo]["servicio"]),
         "acciones": []}

    titulo = " ".join(str(body.get("titulo") or "").split())[:65]
    texto = str(body.get("texto") or "").strip()[:240]
    if body.get("avisar_todos") and not (titulo and texto):
        return False, "para avisar a todos faltan el título y el texto"

    if modo == "cierre":
        import admin_afect
        lineas = [str(x) for x in (body.get("lineas") or []) if str(x) in dict(admin_afect.LINEAS)]
        estado = str(body.get("estado") or "").strip()
        if not lineas:
            return False, "elige al menos una línea"
        if estado not in admin_afect.ESTADOS or "restablec" in estado.lower():
            return False, "elige el tipo de afectación"
        lugar = str(body.get("lugar") or "").strip()[:200]
        info = str(body.get("info") or "").strip()[:400]
        horas = max(0.5, (hasta - ahora) / 3600)
        fallidas = []
        for ln in lineas:
            try:
                admin_afect._empujar_fcm(ln, estado, lugar, info)
            except Exception:
                fallidas.append(ln)
            admin_afect._guardar_override(ln, estado, lugar, info, [], horas)
        d.update(lineas=lineas, estado=estado, restablecer=bool(body.get("restablecer")))
        d["acciones"].append(f"aviso «{estado}» en {len(lineas)} línea(s)"
                             + (f"; push falló en {', '.join(fallidas)}" if fallidas else ""))
    else:
        msj_web = str(body.get("mensaje_web") or "").strip()[:300] if modo == "mantenimiento" else None
        d["antes"] = _servicio_cambiar(MODOS[modo]["servicio"], msj_web)
        if msj_web is not None:
            d["puestos"]["mensaje"] = msj_web
        if modo == "feed_caido":
            try:
                import admin_acciones
                fn = admin_acciones._callbacks.get("sonda")
                d["acciones"].append("liga nueva de Sonda: " + ("sí" if fn and fn() else "no llegó"))
            except Exception as e:
                d["acciones"].append(f"liga de Sonda: error {str(e)[:80]}")
    if body.get("avisar_todos"):
        try:
            _mensaje_todos(titulo, texto)
            d["acciones"].append("mensaje a todos enviado")
        except Exception as e:
            d["acciones"].append(f"mensaje a todos falló: {str(e)[:100]}")
    _guardar(d)
    return True, d


def terminar(motivo="a mano"):
    """Termina el modo activo y regresa lo que cambió. Devuelve (ok, detalle)."""
    with _lock:
        d = activo()
        if not d:
            return False, "no hay ningún modo activo"
        detalle = []
        if d.get("antes"):
            reg = _servicio_regresar(d["antes"], d.get("puestos", {}))
            detalle.append("regresados: " + (", ".join(reg) if reg else "nada (los cambiaste a mano)"))
        if d["modo"] == "cierre" and d.get("restablecer"):
            import admin_afect
            for ln in d.get("lineas", []):
                try:
                    admin_afect._empujar_fcm(ln, "Servicio restablecido", "", "")
                except Exception:
                    pass
                admin_afect._guardar_override(ln, "Servicio restablecido", "", "", [])
            detalle.append(f"«Servicio restablecido» en {len(d.get('lineas', []))} línea(s)")
        _guardar(None)
    nota = f"fin de «{MODOS[d['modo']]['nombre']}» ({motivo}); " + "; ".join(detalle)
    _anotar(nota)
    return True, nota


def revisar(ahora=None):
    """Termina el modo activo si llegó su hora o si su problema se resolvió."""
    ahora = time.time() if ahora is None else ahora
    d = activo()
    if not d:
        return None
    if ahora >= d.get("hasta", 0):
        return terminar("llegó la hora de fin")[1]
    if d["modo"] == "feed_caido" and ahora - d.get("inicio", ahora) > 120:
        try:
            import admin_panel
            ts = (admin_panel._en_vivo() or {}).get("ultimo_feed_ts")
            if ts and ahora - float(ts) < FEED_VUELTO_MIN * 60 and float(ts) > d["inicio"]:
                return terminar("el feed de unidades volvió")[1]
        except Exception:
            pass
    return None


def iniciar_revision(cada_s=20):
    global _hilo
    if _hilo and _hilo.is_alive():
        return

    def bucle():
        while True:
            try:
                revisar()
            except Exception as e:
                print(f"[contingencia] {e}", flush=True)
            time.sleep(cada_s)

    _hilo = threading.Thread(target=bucle, name="contingencia", daemon=True)
    _hilo.start()


# --- rutas ---------------------------------------------------------------------------------
@admin_contingencia_bp.route("/admin/contingencia", methods=["GET"])
def pagina():
    if not _token_ok():
        return Response("No autorizado", status=403, mimetype="text/plain")
    return Response(_html(), mimetype="text/html", headers={"Cache-Control": "no-store"})


@admin_contingencia_bp.route("/admin/contingencia/activar", methods=["POST"])
def activar_ruta():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    body = request.get_json(silent=True) or {}
    with _lock:
        ok, r = activar(str(body.get("modo") or ""), body)
    if not ok:
        return {"ok": False, "error": r}, 400
    return {"ok": True, "acciones": r["acciones"]}


@admin_contingencia_bp.route("/admin/contingencia/terminar", methods=["POST"])
def terminar_ruta():
    if not _token_ok():
        return {"ok": False, "error": "token inválido"}, 403
    ok, r = terminar("a mano desde el panel")
    return ({"ok": True, "detalle": r}, 200) if ok else ({"ok": False, "error": r}, 409)


def _html():
    from admin_panel import _ESTILO, _fecha
    import admin_afect
    e_ = lambda s: html.escape(str(s if s is not None else ""), quote=True)
    d = activo()
    if d:
        m = MODOS[d["modo"]]
        extra = ""
        if d["modo"] == "cierre":
            extra = f"<br>Líneas: {e_(', '.join(d.get('lineas', [])))} · «{e_(d.get('estado'))}»"
        if d["modo"] == "feed_caido":
            extra = "<br>Termina solo en cuanto el feed vuelva a actualizarse."
        activo_html = (f"<div class='item' style='border-color:#D40D0D'><b>Activo: {e_(m['nombre'])}</b>"
                       f"<br><small>Desde {e_(_fecha(d['inicio']))} · termina el {e_(_fecha(d['hasta']))} (CDMX){extra}</small>"
                       f"<br><small>{e_(' · '.join(d.get('acciones', [])))}</small>"
                       f"<br><button id='btnTerminar'>Terminar ahora</button></div>")
    else:
        activo_html = "<p class='hint'>No hay ningún modo activo.</p>"
    lineas = "".join(f"<label><input type='checkbox' name='lin' value='{v}'> {e_(t)}</label>" for v, t in admin_afect.LINEAS)
    estados = "".join(f"<option>{e_(x)}</option>" for x in admin_afect.ESTADOS if "restablec" not in x.lower())
    tarjetas = []
    for k, m in MODOS.items():
        extra = ""
        if k == "mantenimiento":
            extra = "<label>Mensaje en la web</label><input data-campo='mensaje_web' maxlength='300' placeholder='p. ej. Volvemos a las 22:00'>"
        if k == "cierre":
            extra = (f"<label>Líneas</label><div class='modos'>{lineas}</div>"
                     f"<label>Tipo</label><select data-campo='estado'>{estados}</select>"
                     "<label>Lugar o estaciones</label><input data-campo='lugar' maxlength='200'>"
                     "<label>Detalle</label><input data-campo='info' maxlength='400'>"
                     "<div class='modos'><label><input type='checkbox' data-campo='restablecer' checked> "
                     "Mandar «Servicio restablecido» al terminar</label></div>")
        avisar = ("" if k == "cierre" else
                  "<div class='modos'><label><input type='checkbox' data-campo='avisar_todos'> También mandar un mensaje a todos</label></div>"
                  "<input data-campo='titulo' maxlength='65' placeholder='Título del mensaje'>"
                  "<textarea data-campo='texto' maxlength='240' placeholder='Texto del mensaje'></textarea>")
        tarjetas.append(
            f"<div class='item' data-modo='{k}'><b>{e_(m['nombre'])}</b><br><small>{e_(m['cuando'])}</small>"
            f"<ul>{''.join(f'<li><small>{e_(h)}</small></li>' for h in m['hace'])}</ul>{extra}{avisar}"
            "<label>Termina (hora de CDMX)</label><input type='datetime-local' data-campo='hasta'>"
            f"<button {'disabled' if d else ''}>Activar</button></div>")
    return f"""<!doctype html><html lang="es"><head>{_ESTILO}<title>GeoMB · Contingencia</title>
<style>select{{width:100%;padding:12px;border-radius:10px;border:1px solid #333;background:#1c1c1c;color:#eee;font:inherit}}
ul{{margin:.4em 0;padding-left:20px}} .modos label{{font-size:14px}}</style></head><body>
<p><a href="/admin/" style="color:#bbb">← Panel</a></p>
<h1>Modos de contingencia</h1>
<p class="hint">Un modo a la vez. Cada uno dice lo que va a hacer, pide confirmación y termina solo. Al terminar
regresa solo lo que él cambió (si moviste algo a mano en medio, se respeta).</p>
<div id="msg"></div>
{activo_html}
{''.join(tarjetas)}
<script>
 var tk = localStorage.getItem('geomb_admin_token') || '';
 function aviso(ok, t){{ var m = document.getElementById('msg'); m.style.display = 'block'; m.className = ok ? 'okm' : 'errm'; m.textContent = t; window.scrollTo(0,0); }}
 function post(url, d){{ return fetch(url, {{method:'POST', headers:{{'Content-Type':'application/json','X-Admin-Token': tk}},
   body: JSON.stringify(d)}}).then(function(r){{ return r.json(); }}); }}
 document.querySelectorAll('[data-modo]').forEach(function(card){{
  card.querySelector('button').addEventListener('click', function(){{
   var d = {{modo: card.dataset.modo}};
   card.querySelectorAll('[data-campo]').forEach(function(el){{ d[el.dataset.campo] = el.type === 'checkbox' ? el.checked : el.value; }});
   d.lineas = Array.prototype.map.call(card.querySelectorAll('input[name=lin]:checked'), function(x){{ return x.value; }});
   var pasos = Array.prototype.map.call(card.querySelectorAll('li'), function(x){{ return '• ' + x.textContent; }}).join('\\n');
   var txt = '¿Activar «' + card.querySelector('b').textContent + '»?\\n\\n' + pasos + '\\n\\nTermina: ' + (d.hasta || '(falta la hora)').replace('T', ' ') + ' (CDMX)';
   if (d.lineas.length) txt += '\\nLíneas: ' + d.lineas.length;
   if (d.avisar_todos) txt += '\\n\\nSe manda a TODOS los usuarios: «' + d.titulo + '»';
   if (!confirm(txt)) return;
   if ((d.avisar_todos || d.lineas.length > 2) && !confirm('Confirma otra vez: esto manda notificaciones a mucha gente y no se puede retirar.')) return;
   post('/admin/contingencia/activar', d).then(function(j){{
    if (j.ok) {{ aviso(true, '✅ Activado: ' + j.acciones.join(' · ')); setTimeout(function(){{ location.reload(); }}, 1800); }}
    else aviso(false, '⚠ ' + j.error);
   }}).catch(function(e){{ aviso(false, '⚠ ' + e); }});
  }});
 }});
 var bt = document.getElementById('btnTerminar');
 if (bt) bt.addEventListener('click', function(){{
  if (!confirm('¿Terminar el modo ahora? Se regresa lo que cambió.')) return;
  post('/admin/contingencia/terminar', {{}}).then(function(j){{ j.ok ? location.reload() : aviso(false, '⚠ ' + j.error); }});
 }});
</script>
</body></html>"""
