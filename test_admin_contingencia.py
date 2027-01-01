# ============================================================
# PRUEBAS : test_admin_contingencia.py
# PROYECTO : GeoMB — Backend
# ============================================================
# Modos de contingencia: activar con validaciones, fin automático por hora o porque el feed
# volvió, y regreso solo de lo que el modo cambió. Sin Firebase: push y mensajes se sustituyen.
import os
import tempfile
import time
from datetime import datetime

import app
import admin_afect
import admin_contingencia as ac
import admin_panel
import admin_servicio

_dir = tempfile.mkdtemp()
ac.CONTINGENCIA_FILE = os.path.join(_dir, "contingencia.json")
admin_servicio.SERVICIO_FILE = os.path.join(_dir, "servicio.json")
admin_servicio.LLAVE_FILE = os.path.join(_dir, "servicio_llave")
admin_afect.MANUAL_FILE = app.MANUAL_AFECT = os.path.join(_dir, "manual.json")
CERT = {"X-Client-Verify": "SUCCESS"}
PUSH, TODOS = [], []


def _falsos():
    # Se ponen en cada prueba: otros archivos de pruebas sustituyen las mismas funciones.
    admin_afect._empujar_fcm = lambda *a: PUSH.append(a)
    admin_panel._enviar_fcm = lambda t, x, dry_run=False: TODOS.append((t, x)) or "id"


def _hasta(seg=3600):
    return datetime.fromtimestamp(time.time() + seg, admin_panel._tz()).strftime("%Y-%m-%dT%H:%M")


def _reset():
    _falsos()
    PUSH.clear()
    TODOS.clear()
    for f in (ac.CONTINGENCIA_FILE, admin_servicio.SERVICIO_FILE, admin_afect.MANUAL_FILE):
        if os.path.exists(f):
            os.remove(f)


def _activar(**kw):
    return app.app.test_client().post("/admin/contingencia/activar", json=kw, headers=CERT)


def test_requiere_certificado_y_hora():
    _reset()
    assert app.app.test_client().post("/admin/contingencia/activar", json={"modo": "saturado"}).status_code == 403
    assert _activar(modo="saturado").status_code == 400                        # sin hora
    assert _activar(modo="saturado", hasta="2020-01-01T00:00").status_code == 400
    assert _activar(modo="nada", hasta=_hasta()).status_code == 400
    assert ac.activo() is None


def test_mantenimiento_y_fin_por_hora():
    _reset()
    r = _activar(modo="mantenimiento", hasta=_hasta(), mensaje_web="Volvemos a las 22:00",
                 avisar_todos=True, titulo="Mantenimiento", texto="Regresamos pronto")
    assert r.status_code == 200, r.get_json()
    e = admin_servicio.estado()
    assert e["web_soporte"] is True and e["mensaje"] == "Volvemos a las 22:00" and TODOS
    assert _activar(modo="saturado", hasta=_hasta()).status_code == 400       # uno a la vez
    assert ac.revisar(time.time()) is None                                     # aún no es hora
    assert "hora de fin" in ac.revisar(time.time() + 7200)
    e = admin_servicio.estado()
    assert e["web_soporte"] is False and e["mensaje"] == "" and ac.activo() is None


def test_respeta_cambio_manual_en_medio():
    _reset()
    _activar(modo="saturado", hasta=_hasta())
    e = admin_servicio.estado()
    assert e["voz_nueva"] is False and e["didit"] is False
    e["didit"] = True                       # el admin lo encendió a mano
    admin_servicio._guardar({k: e[k] for k in ("unidades", "web_soporte", "mensaje", "voz_nueva", "feed_mexibus", "didit")})
    ok, nota = ac.terminar()
    assert ok and "voz_nueva" in nota
    e = admin_servicio.estado()
    assert e["voz_nueva"] is True and e["didit"] is True


def test_feed_caido_termina_cuando_vuelve(monkeypatch):
    _reset()
    import admin_acciones
    monkeypatch.setitem(admin_acciones._callbacks, "sonda", lambda: True)
    _activar(modo="feed_caido", hasta=_hasta())
    assert admin_servicio.estado()["unidades"] is False
    inicio = ac.activo()["inicio"]
    monkeypatch.setattr(admin_panel, "_en_vivo", lambda: {"ultimo_feed_ts": inicio - 600})
    assert ac.revisar(inicio + 300) is None                                    # feed viejo
    monkeypatch.setattr(admin_panel, "_en_vivo", lambda: {"ultimo_feed_ts": inicio + 290})
    assert "volvió" in ac.revisar(inicio + 300)
    assert admin_servicio.estado()["unidades"] is True


def test_cierre_masivo_y_restablecido():
    _reset()
    assert _activar(modo="cierre", hasta=_hasta(), lineas=[], estado="Manifestación").status_code == 400
    assert _activar(modo="cierre", hasta=_hasta(), lineas=["1"], estado="Servicio restablecido").status_code == 400
    r = _activar(modo="cierre", hasta=_hasta(), lineas=["1", "2", "999"], estado="Manifestación",
                 lugar="Reforma", info="Marcha", restablecer=True)
    assert r.status_code == 200
    assert [p[0] for p in PUSH] == ["1", "2"]
    lineas = [a["linea"] for a in app.app.test_client().get("/data/afectaciones_mexibus.json").get_json()["afectaciones"]]
    assert 1 in lineas and 2 in lineas
    ok, nota = ac.terminar()
    assert ok and "restablecido" in nota and [p[1] for p in PUSH[-2:]] == ["Servicio restablecido"] * 2


def test_pagina():
    _reset()
    h = app.app.test_client().get("/admin/contingencia", headers=CERT).get_data(as_text=True)
    assert "Mantenimiento programado" in h and "Servidor saturado" in h
