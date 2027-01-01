# ============================================================
# PRUEBAS : test_admin_supervisores.py
# PROYECTO : GeoMB — Backend
# ============================================================
# Roles del panel por certificado (CN en X-Client-DN): admin, supervisor por línea y permiso,
# certificado sin alta. Estado de unidades y preferencia ante bloqueos. Sin Firebase.
import json
import os
import tempfile

import app
import admin_afect
import admin_bloqueos
import admin_supervisores as sup

_dir = tempfile.mkdtemp()
sup.SUPERVISORES_FILE = os.path.join(_dir, "sup.json")
sup.UNIDADES_FILE = os.path.join(_dir, "unidades.json")
admin_bloqueos.BLOQUEOS_FILE = os.path.join(_dir, "bloqueos.json")
ADMIN = {"X-Client-Verify": "SUCCESS", "X-Client-DN": "CN=abraham-admin"}
JUAN = {"X-Client-Verify": "SUCCESS", "X-Client-DN": "CN=sup-juan,O=GeoMB supervisor"}
EXTRANO = {"X-Client-Verify": "SUCCESS", "X-Client-DN": "CN=otro"}
VIVAS = [{"id": "1", "label": "2306", "line": "6", "origen": "A", "destino": "B"},
         {"id": "2", "label": "0101", "line": "1", "origen": "C", "destino": "D"}]
ENVIADOS = []


def _reset():
    for f in (sup.SUPERVISORES_FILE, sup.UNIDADES_FILE, admin_bloqueos.BLOQUEOS_FILE):
        if os.path.exists(f):
            os.remove(f)
    sup._cache.clear()
    admin_bloqueos._cache.update(mtime=None, datos=None)
    sup._vivo["fn"] = lambda: VIVAS
    ENVIADOS.clear()
    admin_afect._empujar_fcm = lambda *a: ENVIADOS.append(a)


def _alta(c, **kw):
    d = {"accion": "guardar", "cn": "sup-juan", "nombre": "Patio Norte", "lineas": ["1"],
         "permisos": ["avisos", "unidades", "preferencia"], "dispositivos": ["dev-juan"]}
    d.update(kw)
    return c.post("/admin/supervisores/guardar", headers=ADMIN, json=d)


def test_sin_supervisores_cualquier_certificado_es_admin_como_antes():
    _reset()
    c = app.app.test_client()
    assert c.get("/admin/servicio", headers={"X-Client-Verify": "SUCCESS"}).status_code == 200


def test_roles():
    _reset()
    c = app.app.test_client()
    assert _alta(c).status_code == 200
    assert c.get("/admin/servicio", headers=ADMIN).status_code == 200
    assert c.get("/admin/servicio", headers=JUAN).status_code == 403          # solo del admin
    assert c.get("/admin/supervisores", headers=JUAN).status_code == 403
    assert c.get("/admin/", headers=JUAN).status_code == 302                   # a su panel
    assert c.get("/admin/sup", headers=JUAN).status_code == 200
    assert c.get("/admin/trazos", headers=JUAN).status_code == 403            # sin permiso de trazos
    assert c.get("/admin/servicio", headers=EXTRANO).status_code == 403       # certificado sin alta
    # Con supervisores y sin X-Client-DN: se niega (no se sabe de quién es el certificado).
    assert c.get("/admin/servicio", headers={"X-Client-Verify": "SUCCESS"}).status_code == 403
    _alta(c, activo=False)
    assert c.get("/admin/sup", headers=JUAN).status_code == 403


def test_avisos_solo_de_sus_lineas():
    _reset()
    c = app.app.test_client()
    _alta(c)
    h = c.get("/admin/afectacion", headers=JUAN).get_data(as_text=True)
    assert '<option value="1">' in h and '<option value="2">' not in h
    r = c.post("/admin/afectacion", headers=JUAN, data={"linea": "2", "estado": "Sin servicio"})
    assert r.status_code == 403 and not ENVIADOS
    r = c.post("/admin/afectacion", headers=JUAN, data={"linea": "1", "estado": "Retraso en el servicio"})
    assert r.status_code == 200 and ENVIADOS


def test_unidades_guardadas_no_salen_en_el_mapa():
    _reset()
    c = app.app.test_client()
    _alta(c)
    r = c.post("/admin/sup/unidades/marcar", headers=JUAN, json={"unidad": "2306", "estado": "guardada"})
    assert r.status_code == 403                                               # es de la L6
    assert c.post("/admin/sup/unidades/marcar", headers=JUAN, json={"unidad": "0101", "estado": "guardada"}).status_code == 200
    payload = json.dumps(VIVAS)
    assert [u["label"] for u in json.loads(sup.filtrar_vehiculos(payload))] == ["2306"]
    assert "0101" in c.get("/admin/sup/unidades", headers=JUAN).get_data(as_text=True)
    c.post("/admin/sup/unidades/marcar", headers=JUAN, json={"unidad": "0101", "estado": "en_servicio"})
    assert sup.filtrar_vehiculos(payload) is None


def test_preferencia_no_se_bloquea():
    _reset()
    c = app.app.test_client()
    _alta(c)
    c.post("/admin/bloqueos/guardar", headers=ADMIN, json={"accion": "agregar", "tipo": "dispositivo", "valor": "dev-juan"})
    c.post("/admin/bloqueos/guardar", headers=ADMIN, json={"accion": "agregar", "tipo": "dispositivo", "valor": "dev-x"})
    acc = lambda d: c.get("/data/acceso.json", headers={"X-Device-ID": d}).get_json()["bloqueado"]
    assert not acc("dev-juan") and acc("dev-x")


def test_validaciones_alta():
    _reset()
    c = app.app.test_client()
    assert _alta(c, cn="abraham-admin").status_code == 400
    assert _alta(c, cn="mal cn!").status_code == 400
    assert _alta(c, lineas=[]).status_code == 400
