# ============================================================
# PRUEBAS : test_dtu_backend.py
# PROYECTO : Proyecto DTU dentro del backend GeoMB
# ============================================================
# /api/dtu/*: firma HMAC por dispositivo (válida, vencida, repetida, de otro id), permisos
# (dispositivo solo lo suyo, "app" solo lectura), validación de JSON/nombre, tope de tamaño y
# de filas. Ejecutar con:
#   pytest test_dtu_backend.py -v
import json
import os
import secrets
import time

import pytest

import app
import dtu_backend

VECTOR = "ba14441e29370fc4cdd3c34d05a23225169b9241356c5a8517740bb9ec7db3d4"
CLAVES = {"tanque": "t" * 48, "carro": "c" * 48, "app": "a" * 48}


@pytest.fixture(autouse=True)
def _aislado(tmp_path, monkeypatch):
    monkeypatch.setattr(dtu_backend, "_DB_PATH", tmp_path / "dtu.db")
    dtu_backend._firmas_vistas.clear()
    for k, v in CLAVES.items():
        monkeypatch.setenv("DTU_CLAVE_" + k.upper(), v)


def _c():
    return app.app.test_client()


def _h(quien, metodo, ruta, cuerpo=b"", ts=None, clave=None, nonce=None):
    ts = int(time.time()) if ts is None else ts
    nonce = nonce or secrets.token_hex(8)
    f = dtu_backend.firmar((clave or CLAVES[quien]).encode(), metodo, ruta, ts, nonce, cuerpo)
    return {"X-DTU-Id": quien, "X-DTU-Ts": str(ts), "X-DTU-Nonce": nonce, "X-DTU-Firma": f,
            "Content-Type": "application/json"}


def _post(quien, disp, obj, **kw):
    cuerpo = json.dumps(obj).encode()
    ruta = f"/api/dtu/{disp}"
    return _c().post(ruta, data=cuerpo, headers=_h(quien, "POST", ruta, cuerpo, **kw))


def _get(quien, ruta):
    return _c().get(ruta, headers=_h(quien, "GET", ruta))


def test_sin_firma_401():
    assert _c().post("/api/dtu/tanque", json={"a": 1}).status_code == 401
    assert _c().get("/api/dtu/tanque/ultimo").status_code == 401


def test_clave_incorrecta_401():
    assert _post("tanque", "tanque", {"a": 1}, clave="x" * 48).status_code == 401


def test_id_sin_clave_configurada_401(monkeypatch):
    monkeypatch.delenv("DTU_CLAVE_TANQUE")
    assert _post("tanque", "tanque", {"a": 1}).status_code == 401


def test_firma_vencida_401():
    assert _post("tanque", "tanque", {"a": 1}, ts=int(time.time()) - 600).status_code == 401


def test_cuerpo_alterado_401():
    ruta = "/api/dtu/tanque"
    h = _h("tanque", "POST", ruta, b'{"nivel":10}')
    assert _c().post(ruta, data=b'{"nivel":99}', headers=h).status_code == 401


def test_repeticion_rechazada():
    cuerpo = b'{"a":1}'
    h = _h("tanque", "POST", "/api/dtu/tanque", cuerpo)
    assert _c().post("/api/dtu/tanque", data=cuerpo, headers=h).status_code == 200
    assert _c().post("/api/dtu/tanque", data=cuerpo, headers=h).status_code == 401


def test_peticiones_iguales_mismo_segundo_ok():
    _post("tanque", "tanque", {"a": 1})
    assert _get("app", "/api/dtu/tanque/ultimo").status_code == 200
    assert _get("app", "/api/dtu/tanque/ultimo").status_code == 200   # nonce distinto


def test_sin_nonce_401():
    h = _h("app", "GET", "/api/dtu/estado")
    del h["X-DTU-Nonce"]
    assert _c().get("/api/dtu/estado", headers=h).status_code == 401


def test_firma_compatible_con_esp32():
    # Vector fijo: firmware/comun/nube.py y NubeDTU.java deben dar exactamente esto
    f = dtu_backend.firmar(b"k" * 32, "POST", "/api/dtu/tanque", 1796600000, "0011223344556677", b'{"a":1}')
    assert f == VECTOR


def test_permisos():
    assert _post("carro", "tanque", {"a": 1}).status_code == 403     # otro dispositivo
    assert _post("app", "tanque", {"a": 1}).status_code == 403       # la app no escribe
    assert _post("tanque", "tanque", {"a": 1}).status_code == 200
    assert _get("carro", "/api/dtu/tanque/ultimo").status_code == 403
    assert _get("tanque", "/api/dtu/estado").status_code == 403
    assert _get("app", "/api/dtu/estado").status_code == 200


def test_guarda_y_lee_ultimo():
    _post("tanque", "tanque", {"nivel_porcentaje": 40})
    time.sleep(0.001)
    assert _post("tanque", "tanque", {"nivel_porcentaje": 58.2, "alerta": "NORMAL"}).status_code == 200
    u = _get("app", "/api/dtu/tanque/ultimo").get_json()
    assert u["datos"] == {"nivel_porcentaje": 58.2, "alerta": "NORMAL"} and u["edad_s"] >= 0
    assert _get("tanque", "/api/dtu/tanque/ultimo").status_code == 200


def test_historial_con_query_firmada():
    for i in range(5):
        _post("carro", "carro", {"i": i})
    h = _get("app", "/api/dtu/carro/historial?limite=3").get_json()
    assert [l["datos"]["i"] for l in h["lecturas"]] == [2, 3, 4]
    e = _get("app", "/api/dtu/estado").get_json()
    assert e["dispositivos"][0]["dispositivo"] == "carro" and e["dispositivos"][0]["lecturas"] == 5


def test_rechaza_json_invalido_y_no_objeto():
    ruta = "/api/dtu/tanque"
    malo = b"{no es json"
    assert _c().post(ruta, data=malo, headers=_h("tanque", "POST", ruta, malo)).status_code == 400
    assert _post("tanque", "tanque", [1, 2]).status_code == 400
    assert _c().post("/api/dtu/" + "x" * 40, json={"a": 1}).status_code == 400


def test_rechaza_lectura_grande():
    assert _post("tanque", "tanque", {"x": "a" * 9000}).status_code == 413


def test_tope_de_filas(monkeypatch):
    monkeypatch.setattr(dtu_backend, "MAX_FILAS", 3)
    for i in range(6):
        _post("tanque", "tanque", {"i": i})
    h = _get("app", "/api/dtu/tanque/historial?limite=100").get_json()
    assert [l["datos"]["i"] for l in h["lecturas"]] == [3, 4, 5]


def test_ultimo_sin_lecturas_404(monkeypatch):
    monkeypatch.setenv("DTU_CLAVE_NUEVO", "n" * 48)
    assert _get("app", "/api/dtu/nuevo/ultimo").status_code == 404


def test_conexion_no_deja_archivos_abiertos():
    with dtu_backend._conexion():
        pass
    antes = len(os.listdir("/proc/self/fd"))
    for _ in range(200):
        with dtu_backend._conexion() as con:
            con.execute("SELECT 1").fetchall()
    assert len(os.listdir("/proc/self/fd")) <= antes + 2
