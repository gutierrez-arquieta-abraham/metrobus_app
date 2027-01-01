# ============================================================
# PRUEBAS : test_admin_panel.py
# PROYECTO : GeoMB — Backend
# ============================================================
#
# Inicio del panel (/admin), estado del servidor, mensaje a todos (prueba, envío, programado,
# cancelar) y los interruptores nuevos de /admin/servicio (voz nueva, feed Mexibús, Didit).
# Nunca llama a Firebase: _enviar_fcm se sustituye por una función que anota las llamadas.
# Ejecutar con:
#   pytest test_admin_panel.py -v
import json
import os
import tempfile
import time

os.environ.setdefault("ADMIN_TOKEN", "test-token")
os.environ.setdefault("ADMIN_MENSAJES_PROGRAMADOR", "0")

import app
import admin_panel
import admin_servicio
import mexibus_afectaciones
import tts_backend

_dir = tempfile.mkdtemp()
admin_panel.MENSAJES_FILE = os.path.join(_dir, "mensajes.json")
admin_servicio.SERVICIO_FILE = os.path.join(_dir, "servicio.json")
admin_servicio.LLAVE_FILE = os.path.join(_dir, "servicio_llave")
CERT = {"X-Client-Verify": "SUCCESS"}
ENVIOS = []


def _fcm_falso(titulo, texto, dry_run=False):
    ENVIOS.append((titulo, texto, dry_run))
    return "projects/prueba/messages/%d" % len(ENVIOS)


admin_panel._enviar_fcm = _fcm_falso


def _c():
    return app.app.test_client()


def _reset():
    admin_panel._enviar_fcm = _fcm_falso
    ENVIOS.clear()
    for f in (admin_panel.MENSAJES_FILE, admin_servicio.SERVICIO_FILE):
        if os.path.exists(f):
            os.remove(f)


# --- inicio y estado -------------------------------------------------------------------------
def test_inicio_pide_certificado():
    assert _c().get("/admin/").status_code == 403
    assert _c().get("/admin/estado.json").status_code == 403


def test_inicio_con_certificado():
    _reset()
    r = _c().get("/admin/", headers=CERT)
    assert r.status_code == 200
    h = r.get_data(as_text=True)
    assert "Estado del servidor" in h and "/admin/mensaje" in h and "/admin/servicio" in h
    assert _c().get("/admin", headers=CERT).status_code == 200


def test_estado_json():
    _reset()
    d = _c().get("/admin/estado.json", headers=CERT).get_json()
    s = d["servidor"]
    assert s["disco"]["total"] > 0 and set(s["servicios"]) == set(admin_panel.SERVICIOS)
    assert "feed Mexibús" in s["archivos"]
    assert d["resumen"]["servicio"]["unidades"] is True and d["resumen"]["mensajes_programados"] == 0


# --- mensaje a todos -------------------------------------------------------------------------
def _enviar(**kw):
    datos = {"titulo": "Hola", "texto": "Mensaje de prueba", "modo": "prueba"}
    datos.update(kw)
    return _c().post("/admin/mensaje/enviar", json=datos, headers=CERT)


def test_mensaje_sin_certificado_rechaza():
    _reset()
    r = _c().post("/admin/mensaje/enviar", json={"titulo": "a", "texto": "b", "modo": "ahora"})
    assert r.status_code == 403 and not ENVIOS


def test_mensaje_prueba_en_seco():
    _reset()
    r = _enviar()
    assert r.status_code == 200 and r.get_json()["modo"] == "prueba"
    assert ENVIOS == [("Hola", "Mensaje de prueba", True)]
    assert admin_panel._cargar()["historial"] == []   # la prueba no se anota


def test_mensaje_ahora_queda_en_historial():
    _reset()
    assert _enviar(modo="ahora").status_code == 200
    assert ENVIOS == [("Hola", "Mensaje de prueba", False)]
    h = admin_panel._cargar()["historial"]
    assert len(h) == 1 and h[0]["resultado"] == "enviado"


def test_mensaje_valida():
    _reset()
    assert _enviar(titulo="").status_code == 400
    assert _enviar(titulo="x" * (admin_panel.TITULO_MAX + 1)).status_code == 400
    assert _enviar(texto="x" * (admin_panel.TEXTO_MAX + 1)).status_code == 400
    assert _enviar(modo="otro").status_code == 400
    assert _enviar(modo="programar", cuando="2020-01-01T00:00").status_code == 400   # ya pasó
    assert _enviar(modo="programar", cuando="no es fecha").status_code == 400
    assert not ENVIOS


def test_mensaje_programado_se_envia_una_sola_vez():
    _reset()
    futuro = time.time() + 3600
    cuando = time.strftime("%Y-%m-%dT%H:%M", time.localtime(0))   # placeholder, se reemplaza abajo
    from datetime import datetime
    cuando = datetime.fromtimestamp(futuro, admin_panel._tz()).strftime("%Y-%m-%dT%H:%M")
    r = _enviar(modo="programar", cuando=cuando)
    assert r.status_code == 200, r.get_json()
    assert len(admin_panel._cargar()["programados"]) == 1 and not ENVIOS
    assert admin_panel.enviar_vencidos(ahora=time.time()) == 0          # todavía no es hora
    assert admin_panel.enviar_vencidos(ahora=futuro + 120) == 1          # ya es hora
    assert ENVIOS == [("Hola", "Mensaje de prueba", False)]
    assert admin_panel.enviar_vencidos(ahora=futuro + 240) == 0          # no se repite
    d = admin_panel._cargar()
    assert d["programados"] == [] and d["historial"][0]["resultado"] == "enviado"


def test_mensaje_programado_se_cancela():
    _reset()
    from datetime import datetime
    cuando = datetime.fromtimestamp(time.time() + 7200, admin_panel._tz()).strftime("%Y-%m-%dT%H:%M")
    ident = _enviar(modo="programar", cuando=cuando).get_json()["id"]
    assert _c().post("/admin/mensaje/cancelar", json={"id": ident}).status_code == 403
    assert _c().post("/admin/mensaje/cancelar", json={"id": ident}, headers=CERT).status_code == 200
    assert admin_panel._cargar()["programados"] == []
    assert _c().post("/admin/mensaje/cancelar", json={"id": ident}, headers=CERT).status_code == 404


def test_formulario_mensaje_escapa_html():
    _reset()
    from datetime import datetime
    cuando = datetime.fromtimestamp(time.time() + 7200, admin_panel._tz()).strftime("%Y-%m-%dT%H:%M")
    _enviar(modo="programar", cuando=cuando, titulo="<script>x</script>")
    h = _c().get("/admin/mensaje", headers=CERT).get_data(as_text=True)
    assert "<script>x</script>" not in h and "&lt;script&gt;x&lt;/script&gt;" in h


# --- interruptores nuevos --------------------------------------------------------------------
def _guardar(**kw):
    datos = {"unidades": True, "web_soporte": False, "mensaje": ""}
    datos.update(kw)
    return _c().post("/admin/servicio/guardar", json=datos, headers=CERT)


def test_interruptores_nuevos_por_defecto_encendidos_y_se_conservan():
    _reset()
    e = admin_servicio.estado()
    assert e["voz_nueva"] and e["feed_mexibus"] and e["didit"]
    assert _guardar(voz_nueva=False, didit=False).status_code == 200
    assert _guardar().status_code == 200                      # cliente viejo: no los manda
    e = admin_servicio.estado()
    assert e["voz_nueva"] is False and e["didit"] is False and e["feed_mexibus"] is True
    assert _guardar(feed_mexibus="no").status_code == 400


def test_voz_nueva_apagada_no_sintetiza():
    _reset()
    _guardar(voz_nueva=False)
    llamadas = []
    original = tts_backend._obtener_crudo
    tts_backend._obtener_crudo = lambda *a: llamadas.append(a) or (_ for _ in ()).throw(AssertionError("sintetizó"))
    try:
        r = _c().get("/api/tts?texto=Frase%20que%20no%20existe%20" + str(time.time()) + "&voz=Mia")
    finally:
        tts_backend._obtener_crudo = original
    assert r.status_code == 503 and not llamadas


def test_feed_mexibus_apagado_sale_del_panel(monkeypatch):
    _reset()
    feed = os.path.join(_dir, "feed.json")
    with open(feed, "w", encoding="utf-8") as f:
        json.dump({"afectaciones": [{"linea": 103, "estado": "Retraso", "lugar": "X", "info": ""}]}, f)
    monkeypatch.setattr(app, "FEED_AFECT", feed)
    monkeypatch.setattr(app, "FEED_METRO", os.path.join(_dir, "no_existe.json"))
    monkeypatch.setattr(app, "MANUAL_AFECT", os.path.join(_dir, "no_existe2.json"))
    lineas = lambda: [a["linea"] for a in _c().get("/data/afectaciones_mexibus.json").get_json()["afectaciones"]]
    assert lineas() == [103]
    _guardar(feed_mexibus=False)
    assert lineas() == []


def test_feed_mexibus_proceso_aparte_lee_el_interruptor(monkeypatch):
    _reset()
    monkeypatch.setattr(mexibus_afectaciones, "SERVICIO_FILE", admin_servicio.SERVICIO_FILE)
    assert mexibus_afectaciones.feed_activo() is True          # sin archivo: encendido
    _guardar(feed_mexibus=False)
    assert mexibus_afectaciones.feed_activo() is False


def test_didit_apagado_503():
    _reset()
    _guardar(didit=False)
    r = _c().get("/api/didit/status")
    assert r.status_code == 503 and r.get_json()["error"] == "didit_desactivado"
