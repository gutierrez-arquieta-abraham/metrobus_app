# ============================================================
# PRUEBAS : test_admin_bitacora.py
# PROYECTO : GeoMB — Backend
# ============================================================
# Bitácora del panel: registra cada cambio hecho por POST a /admin/* y permite deshacerlo
# solo si el archivo no cambió después. Archivos temporales: no toca datos reales.
import json
import os
import tempfile

os.environ.setdefault("ADMIN_TOKEN", "test-token")
os.environ.setdefault("ADMIN_MENSAJES_PROGRAMADOR", "0")

import app
import admin_bitacora
import admin_servicio

_dir = tempfile.mkdtemp()
admin_bitacora.BITACORA_FILE = os.path.join(_dir, "bitacora.json")
admin_servicio.SERVICIO_FILE = os.path.join(_dir, "servicio.json")
admin_servicio.LLAVE_FILE = os.path.join(_dir, "servicio_llave")
CERT = {"X-Client-Verify": "SUCCESS", "X-Client-DN": "CN=abraham-admin"}


def _c():
    return app.app.test_client()


def _reset():
    for f in (admin_bitacora.BITACORA_FILE, admin_servicio.SERVICIO_FILE):
        if os.path.exists(f):
            os.remove(f)


def _guardar(**kw):
    datos = {"unidades": True, "web_soporte": False, "mensaje": ""}
    datos.update(kw)
    return _c().post("/admin/servicio/guardar", json=datos, headers=CERT)


def test_registra_cambio_con_quien():
    _reset()
    assert _guardar(unidades=False).status_code == 200
    b = admin_bitacora._cargar()
    assert len(b) == 1 and b[0]["seccion"] == "servicio" and b[0]["quien"] == "CN=abraham-admin"
    assert b[0]["antes"] is None and json.loads(b[0]["despues"])["unidades"] is False


def test_peticion_rechazada_no_se_registra():
    _reset()
    _c().post("/admin/servicio/guardar", json={"unidades": False, "web_soporte": False})   # sin cert: 403
    assert admin_bitacora._cargar() == []


def test_deshacer_restaura_y_se_anota():
    _reset()
    _guardar(unidades=False)
    ident = admin_bitacora._cargar()[0]["id"]
    r = _c().post("/admin/bitacora/deshacer", json={"id": ident}, headers=CERT)
    assert r.status_code == 200
    assert not os.path.exists(admin_servicio.SERVICIO_FILE) and admin_servicio.estado()["unidades"] is True
    b = admin_bitacora._cargar()
    assert len(b) == 2 and b[0]["ruta"] == "/admin/bitacora/deshacer" and b[1]["deshecho"]
    assert _c().post("/admin/bitacora/deshacer", json={"id": ident}, headers=CERT).status_code == 409


def test_no_deshace_si_hubo_cambios_despues():
    _reset()
    _guardar(unidades=False)
    primero = admin_bitacora._cargar()[0]["id"]
    _guardar(unidades=False, web_soporte=True)
    r = _c().post("/admin/bitacora/deshacer", json={"id": primero}, headers=CERT)
    assert r.status_code == 409 and "recientes" in r.get_json()["error"]
    segundo = admin_bitacora._cargar()[0]["id"]
    assert _c().post("/admin/bitacora/deshacer", json={"id": segundo}, headers=CERT).status_code == 200
    assert admin_servicio.estado()["web_soporte"] is False and admin_servicio.estado()["unidades"] is False


def test_pagina_pide_certificado_y_escapa():
    _reset()
    _guardar(unidades=False, mensaje="<b>hola</b>")
    assert _c().get("/admin/bitacora").status_code == 403
    h = _c().get("/admin/bitacora", headers=CERT).get_data(as_text=True)
    assert "Bitácora" in h and "<b>hola</b>" not in h


# --- acciones del servidor (no ejecuta nada real: _sudo y los callbacks se sustituyen) --------
import admin_acciones


def test_acciones_lista_cerrada_y_bitacora(monkeypatch):
    _reset()
    llamadas = []
    monkeypatch.setattr(admin_acciones, "_sudo", lambda args, timeout=40: llamadas.append(args) or (True, ""))
    monkeypatch.setattr(admin_acciones, "_ultimo", {})
    post = lambda d, h=CERT: _c().post("/admin/acciones/ejecutar", json=d, headers=h)
    assert post({"accion": "reiniciar", "objetivo": "metrobus-push"}, {}).status_code == 403
    assert post({"accion": "reiniciar", "objetivo": "nginx"}).status_code == 400
    assert post({"accion": "borrar", "objetivo": "metrobus-push"}).status_code == 400
    assert post({"accion": "reiniciar", "objetivo": "metrobus-push"}).status_code == 200
    assert llamadas[-1] == ["systemctl", "restart", "metrobus-push"]
    assert post({"accion": "reiniciar", "objetivo": "metrobus-push"}).status_code == 429   # 20 s
    assert post({"accion": "reiniciar", "objetivo": "metrobus-web"}).status_code == 200
    assert llamadas[-1][0] == "systemd-run" and llamadas[-1][-1] == "metrobus-web"
    notas = [e["nota"] for e in admin_bitacora._cargar() if e["seccion"] == "acciones"]
    assert any("metrobus-push" in n for n in notas) and all(not e["deshacible"] for e in admin_bitacora._cargar())


def test_forzar_sonda_usa_callback(monkeypatch):
    _reset()
    monkeypatch.setattr(admin_acciones, "_ultimo", {})
    monkeypatch.setitem(admin_acciones._callbacks, "sonda", lambda: True)
    r = _c().post("/admin/acciones/ejecutar", json={"accion": "forzar", "objetivo": "sonda"}, headers=CERT)
    assert r.status_code == 200
    monkeypatch.setattr(admin_acciones, "_ultimo", {})
    monkeypatch.setitem(admin_acciones._callbacks, "sonda", lambda: False)
    r = _c().post("/admin/acciones/ejecutar", json={"accion": "forzar", "objetivo": "sonda"}, headers=CERT)
    assert r.status_code == 502
