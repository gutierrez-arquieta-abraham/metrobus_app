# ============================================================
# PRUEBAS : test_admin_servicio.py
# PROYECTO : GeoMB — Backend
# ============================================================
#
# Interruptores de /admin/servicio: ubicaciones de las unidades (vehicles.json vacío cuando se
# apagan) y web en soporte (aviso en / salvo con la cookie firmada de admin). Usa un
# SERVICIO_FILE temporal para no tocar datos reales.
# Ejecutar con:
#   pytest test_admin_servicio.py -v
import os
import tempfile

os.environ.setdefault("ADMIN_TOKEN", "test-token")

import app
import admin_servicio

_dir = tempfile.mkdtemp()
admin_servicio.SERVICIO_FILE = os.path.join(_dir, "servicio.json")
admin_servicio.LLAVE_FILE = os.path.join(_dir, "servicio_llave")
TK = {"X-Admin-Token": "test-token"}


def _client():
    return app.app.test_client()


def _reset():
    for f in (admin_servicio.SERVICIO_FILE,):
        if os.path.exists(f):
            os.remove(f)


def test_sin_archivo_todo_abierto():
    _reset()
    e = admin_servicio.estado()
    assert e["unidades"] is True and e["web_soporte"] is False


def test_guardar_sin_credenciales_rechaza():
    _reset()
    r = _client().post("/admin/servicio/guardar", json={"unidades": False, "web_soporte": True})
    assert r.status_code == 403
    assert admin_servicio.estado()["unidades"] is True


def test_guardar_valida_tipos():
    _reset()
    r = _client().post("/admin/servicio/guardar", json={"unidades": "no", "web_soporte": False}, headers=TK)
    assert r.status_code == 400


def test_unidades_apagadas_vehicles_vacio_y_afectaciones_siguen():
    _reset()
    c = _client()
    r = c.post("/admin/servicio/guardar", json={"unidades": False, "web_soporte": False}, headers=TK)
    assert r.status_code == 200 and r.get_json()["unidades"] is False
    v = c.get("/data/vehicles.json")
    assert v.status_code == 200 and v.get_json() == []
    assert "no-store" in v.headers.get("Cache-Control", "")
    a = c.get("/data/afectaciones_mexibus.json")
    assert a.status_code == 200
    c.post("/admin/servicio/guardar", json={"unidades": True, "web_soporte": False}, headers=TK)
    assert admin_servicio.unidades_activas() is True


def test_web_en_soporte_muestra_aviso_y_datos_siguen():
    _reset()
    c = _client()
    c.post("/admin/servicio/guardar", json={"unidades": True, "web_soporte": True, "mensaje": "Volvemos <pronto>"}, headers=TK)
    r = c.get("/")
    assert r.status_code == 503
    cuerpo = r.get_data(as_text=True)
    assert "mantenimiento" in cuerpo
    assert "Volvemos &lt;pronto&gt;" in cuerpo      # el mensaje se escapa
    assert c.get("/privacy").status_code == 200
    assert c.get("/data/version.json").status_code == 200


def test_header_falso_no_abre_la_web():
    _reset()
    c = _client()
    c.post("/admin/servicio/guardar", json={"unidades": True, "web_soporte": True}, headers=TK)
    r = c.get("/", headers={"X-Client-Verify": "SUCCESS"})
    assert r.status_code == 503


def test_cookie_de_admin_abre_la_web():
    _reset()
    c = _client()
    c.post("/admin/servicio/guardar", json={"unidades": True, "web_soporte": True}, headers=TK)
    r = c.get("/admin/servicio/ver-web", headers={"X-Client-Verify": "SUCCESS"})
    assert r.status_code == 302
    assert admin_servicio.COOKIE in r.headers.get("Set-Cookie", "")
    c.set_cookie(admin_servicio.COOKIE, admin_servicio._cookie_valor())
    assert c.get("/").status_code == 200


def test_cookie_falsa_o_vencida_no_sirve():
    _reset()
    assert admin_servicio.vista_previa_ok("123.abc") is False
    assert admin_servicio.vista_previa_ok("") is False
    vieja = admin_servicio._cookie_valor(ahora=0)
    assert admin_servicio.vista_previa_ok(vieja) is False
    assert admin_servicio.vista_previa_ok(admin_servicio._cookie_valor()) is True


def test_ver_web_sin_credenciales_rechaza():
    r = _client().get("/admin/servicio/ver-web")
    assert r.status_code == 403
