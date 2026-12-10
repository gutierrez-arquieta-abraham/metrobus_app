# ============================================================
# PRUEBAS : test_admin_bloqueos.py
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
# Bloqueo por dispositivo (X-Device-ID) y por red (IP/CIDR): panel /admin/bloqueos (mTLS/token),
# GET /data/acceso.json y el 'before_request' gate_bloqueos (403 en /data y /api).
# Usa un BLOQUEOS_FILE temporal para no tocar datos reales.
#   pytest test_admin_bloqueos.py -v
import os
import tempfile

os.environ.setdefault("ADMIN_TOKEN", "test-token")

import app
import admin_bloqueos

admin_bloqueos.BLOQUEOS_FILE = os.path.join(tempfile.mkdtemp(), "bloqueos.json")
TK = {"X-Admin-Token": "test-token"}


def _c():
    return app.app.test_client()


def _guardar(**body):
    return _c().post("/admin/bloqueos/guardar", json=body, headers=TK)


def test_sin_bloqueos_nadie_se_bloquea():
    r = _c().get("/data/acceso.json", headers={"X-Device-ID": "abc"})
    assert r.get_json() == {"bloqueado": False, "motivo": ""}
    assert _c().get("/data/routes.json", headers={"X-Device-ID": "abc"}).status_code != 403


def test_panel_y_guardar_requieren_credencial():
    assert _c().get("/admin/bloqueos").status_code == 403
    r = _c().post("/admin/bloqueos/guardar", json={"accion": "agregar", "tipo": "dispositivo", "valor": "x"})
    assert r.status_code == 403
    assert _c().get("/admin/bloqueos", headers=TK).status_code == 200


def test_bloqueo_por_dispositivo_y_desbloqueo():
    assert _guardar(accion="agregar", tipo="dispositivo", valor="dev-malo",
                    motivo="Uso no autorizado").get_json()["ok"]
    h = {"X-Device-ID": "dev-malo"}
    r = _c().get("/data/routes.json", headers=h)
    assert r.status_code == 403 and r.get_json() == {"error": "acceso_bloqueado", "motivo": "Uso no autorizado"}
    assert _c().get("/data/acceso.json", headers=h).get_json()["bloqueado"] is True
    # otro dispositivo pasa; la eliminación de cuenta y el estado siempre se permiten
    assert _c().get("/data/routes.json", headers={"X-Device-ID": "otro"}).status_code != 403
    assert _c().post("/api/account/delete", headers=h).status_code != 403
    assert _c().get("/data/version.json", headers=h).status_code == 200
    _guardar(accion="quitar", tipo="dispositivo", valor="dev-malo")
    assert _c().get("/data/routes.json", headers=h).status_code != 403


def test_bloqueo_por_red_cidr_con_ip_de_nginx():
    assert _guardar(accion="agregar", tipo="red", valor="201.141.10.0/24", motivo="").get_json()["ok"]
    assert _c().get("/data/routes.json", headers={"X-Real-IP": "201.141.10.77"}).status_code == 403
    assert _c().get("/data/routes.json", headers={"X-Real-IP": "201.141.11.1"}).status_code != 403
    # X-Forwarded-For: cuenta la última entrada (la que agrega nginx), no la que inventa el cliente
    assert _c().get("/data/routes.json", headers={"X-Forwarded-For": "201.141.10.5, 8.8.8.8"}).status_code != 403
    assert _c().get("/data/routes.json", headers={"X-Forwarded-For": "8.8.8.8, 201.141.10.5"}).status_code == 403
    # X-Real-IP inventado por el cliente no gana a la IP que pone nginx en X-Forwarded-For
    assert _c().get("/data/routes.json", headers={"X-Real-IP": "9.9.9.9",
                                                  "X-Forwarded-For": "201.141.10.5"}).status_code == 403
    # páginas públicas (privacidad/términos) nunca se bloquean
    assert _c().get("/privacy", headers={"X-Real-IP": "201.141.10.77"}).status_code != 403
    _guardar(accion="quitar", tipo="red", valor="201.141.10.0/24")


def test_rechaza_rangos_enormes_e_ip_invalida():
    assert _guardar(accion="agregar", tipo="red", valor="10.0.0.0/8").status_code == 400
    assert _guardar(accion="agregar", tipo="red", valor="no-es-ip").status_code == 400
    assert _guardar(accion="agregar", tipo="red", valor="127.0.0.1").status_code == 400


def test_archivo_corrupto_no_bloquea():
    with open(admin_bloqueos.BLOQUEOS_FILE, "w") as f:
        f.write("{roto")
    assert _c().get("/data/routes.json", headers={"X-Device-ID": "dev-malo"}).status_code != 403
