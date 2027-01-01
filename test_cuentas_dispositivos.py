# ============================================================
# PRUEBAS : test_cuentas_dispositivos.py
# PROYECTO : GeoMB — Backend
# ============================================================
# Vínculo dispositivo → cuenta (correo verificado por Firebase) y bloqueo por cuenta.
# Nunca llama a Firebase: la verificación del token se sustituye.
import os
import tempfile

import app
import admin_bloqueos
import cuentas_dispositivos as cd

_dir = tempfile.mkdtemp()
cd.CUENTAS_FILE = os.path.join(_dir, "cuentas.json")
admin_bloqueos.BLOQUEOS_FILE = os.path.join(_dir, "bloqueos.json")
CERT = {"X-Client-Verify": "SUCCESS"}
TOKENS = {"tok-ana": ("uid-ana", "ana@ejemplo.mx"), "tok-beto": ("uid-beto", "beto@ejemplo.mx")}


def _reset(monkeypatch):
    for f in (cd.CUENTAS_FILE, admin_bloqueos.BLOQUEOS_FILE):
        if os.path.exists(f):
            os.remove(f)
    cd._tokens_vistos.clear()
    cd._cache.update(mtime=None, datos={})
    admin_bloqueos._cache.update(mtime=None, datos=None)
    monkeypatch.setattr(cd, "_verificar", lambda t: TOKENS.get(t))


def _acceso(dev, token=None):
    h = {"X-Device-ID": dev}
    if token:
        h["Authorization"] = "Bearer " + token
    return app.app.test_client().get("/data/acceso.json", headers=h).get_json()


def test_solo_guarda_con_token_verificado(monkeypatch):
    _reset(monkeypatch)
    _acceso("dev1")                              # sin sesión: nada
    assert cd.de("dev1") is None
    _acceso("dev1", "tok-falso")                 # token inválido: nada
    assert cd.de("dev1") is None
    _acceso("dev1", "tok-ana")
    assert cd.de("dev1")["email"] == "ana@ejemplo.mx"
    _acceso("dev1")                              # cerró sesión: se conserva
    assert cd.de("dev1")["uid"] == "uid-ana"
    _acceso("dev1", "tok-beto")                  # otra cuenta en el mismo teléfono: se reemplaza
    assert cd.de("dev1")["uid"] == "uid-beto"


def test_bloqueo_por_cuenta_en_todos_sus_dispositivos(monkeypatch):
    _reset(monkeypatch)
    _acceso("cel-a", "tok-ana")
    _acceso("cel-b", "tok-ana")
    _acceso("cel-c", "tok-beto")
    c = app.app.test_client()
    r = c.post("/admin/bloqueos/guardar", headers=CERT,
               json={"accion": "agregar", "tipo": "cuenta", "valor": "ANA@ejemplo.mx", "motivo": "abuso"})
    assert r.status_code == 200, r.get_json()
    assert _acceso("cel-a")["bloqueado"] and _acceso("cel-b")["bloqueado"]
    assert not _acceso("cel-c")["bloqueado"]
    assert c.get("/data/vehicles.json", headers={"X-Device-ID": "cel-b"}).status_code == 403
    assert "ana@ejemplo.mx" in c.get("/admin/bloqueos", headers=CERT).get_data(as_text=True)
    c.post("/admin/bloqueos/guardar", headers=CERT, json={"accion": "quitar", "tipo": "cuenta", "valor": "uid-ana"})
    assert not _acceso("cel-a")["bloqueado"]


def test_correo_desconocido_no_se_bloquea(monkeypatch):
    _reset(monkeypatch)
    r = app.app.test_client().post("/admin/bloqueos/guardar", headers=CERT,
                                   json={"accion": "agregar", "tipo": "cuenta", "valor": "nadie@x.mx"})
    assert r.status_code == 400


def test_eliminar_cuenta_borra_vinculo_y_correo(monkeypatch):
    _reset(monkeypatch)
    _acceso("cel-a", "tok-ana")
    _acceso("cel-c", "tok-beto")
    app.app.test_client().post("/admin/bloqueos/guardar", headers=CERT,
                               json={"accion": "agregar", "tipo": "cuenta", "valor": "ana@ejemplo.mx"})
    assert cd.borrar_uid("uid-ana")
    assert cd.de("cel-a") is None and cd.de("cel-c")["uid"] == "uid-beto"
    admin_bloqueos._cache.update(mtime=None, datos=None)
    assert all(not x.get("email") for x in admin_bloqueos.cargar()["cuentas"])


def test_bloqueo_temporal_vence(monkeypatch):
    _reset(monkeypatch)
    c = app.app.test_client()
    c.post("/admin/bloqueos/guardar", headers=CERT,
           json={"accion": "agregar", "tipo": "dispositivo", "valor": "dev-t", "horas": 2})
    assert _acceso("dev-t")["bloqueado"]
    import time as _t
    real = _t.time
    monkeypatch.setattr(admin_bloqueos.time, "time", lambda: real() + 3 * 3600)
    assert not _acceso("dev-t")["bloqueado"]
    assert c.post("/admin/bloqueos/guardar", headers=CERT,
                  json={"accion": "agregar", "tipo": "dispositivo", "valor": "x", "horas": -1}).status_code == 400


def test_quien_es_red_detecta_movil():
    admin_bloqueos._rdap_cache.clear()
    telcel = {"name": "RADIOMOVIL DIPSA", "country": "MX", "cidr0_cidrs": [{"v4prefix": "189.128.0.0", "length": 10}],
              "entities": [{"vcardArray": ["vcard", [["fn", {}, "text", "Radiomovil Dipsa, S.A. de C.V."]]]}]}
    r = admin_bloqueos.quien_es_red("189.150.1.2", consultar=lambda u: telcel)
    assert r["movil"] == "Telcel" and r["bloque"] == "189.128.0.0/10" and r["nota"]
    casa = {"name": "UNINET", "country": "MX", "entities": []}
    r = admin_bloqueos.quien_es_red("201.141.1.2", consultar=lambda u: casa)
    assert r["movil"] == "" and r["organizacion"] == "UNINET"
    c = app.app.test_client()
    assert c.get("/admin/bloqueos/red?ip=no-es-ip", headers=CERT).status_code == 400
    assert c.get("/admin/bloqueos/red?ip=189.150.1.2", headers=CERT).get_json()["movil"] == "Telcel"
