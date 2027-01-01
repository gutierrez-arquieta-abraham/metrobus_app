# ============================================================
# PRUEBAS : test_admin_alertas.py
# PROYECTO : GeoMB — Backend
# ============================================================
# Reglas de las alertas al admin (confirmar en 2 revisiones, repetir cada N h, avisar al
# resolverse) y su página. Nunca manda push ni correo reales: enviar() se sustituye.
import os
import tempfile

os.environ.setdefault("ADMIN_TOKEN", "test-token")
os.environ.setdefault("ADMIN_MENSAJES_PROGRAMADOR", "0")
os.environ.setdefault("ADMIN_ALERTAS_VIGILANTE", "0")

import app
import admin_alertas

_dir = tempfile.mkdtemp()
admin_alertas.ALERTAS_FILE = os.path.join(_dir, "alertas.json")
CERT = {"X-Client-Verify": "SUCCESS"}
ENVIADOS = []
admin_alertas.enviar = lambda t, x: ENVIADOS.append((t, x)) or {"push": 1, "correo": 0}


def _r(ok, clave="disco"):
    return [{"clave": clave, "nombre": "Disco", "ok": ok, "detalle": "5% libre" if not ok else "50% libre"}]


def _reset():
    ENVIADOS.clear()
    admin_alertas._estado.clear()
    if os.path.exists(admin_alertas.ALERTAS_FILE):
        os.remove(admin_alertas.ALERTAS_FILE)


def test_confirma_en_dos_revisiones_y_avisa_una_vez():
    _reset()
    t = 1_000_000
    assert admin_alertas.procesar(_r(False), t) == []                 # 1a mala: todavía no
    assert [a[0] for a in admin_alertas.procesar(_r(False), t + 60)] == ["problema"]
    assert admin_alertas.procesar(_r(False), t + 120) == []           # no repite enseguida
    assert len(ENVIADOS) == 1 and "problema" in ENVIADOS[0][0]


def test_repite_cada_n_horas_y_avisa_al_resolverse():
    _reset()
    t = 2_000_000
    admin_alertas.procesar(_r(False), t)
    admin_alertas.procesar(_r(False), t + 60)
    assert [a[0] for a in admin_alertas.procesar(_r(False), t + 60 + admin_alertas.REPETIR_H * 3600)] == ["problema"]
    assert [a[0] for a in admin_alertas.procesar(_r(True), t + 99999)] == ["resuelto"]
    assert admin_alertas.procesar(_r(True), t + 99999 + 60) == []
    assert "normal" in ENVIADOS[-1][0]


def test_un_tropiezo_suelto_no_avisa():
    _reset()
    admin_alertas.procesar(_r(False), 10)
    admin_alertas.procesar(_r(True), 70)
    admin_alertas.procesar(_r(False), 130)
    assert ENVIADOS == []


def test_apagadas_no_envia():
    _reset()
    admin_alertas._guardar_config({"activas": False, "dispositivos": [], "cuentas": [], "correos": []})
    admin_alertas.procesar(_r(False), 10)
    assert admin_alertas.procesar(_r(False), 70)[0][0] == "problema" and ENVIADOS == []


def test_revisar_da_estado_real():
    _reset()
    claves = {r["clave"] for r in admin_alertas.revisar()}
    assert "disco" in claves and "servicio:metrobus-push" in claves


def test_pagina_y_guardar():
    _reset()
    c = app.app.test_client()
    assert c.get("/admin/alertas").status_code == 403
    assert c.get("/admin/alertas", headers=CERT).status_code == 200
    r = c.post("/admin/alertas/guardar", headers=CERT,
               json={"activas": True, "dispositivos": ["abc"], "cuentas": [], "correos": ["no-es-correo"]})
    assert r.status_code == 400
    r = c.post("/admin/alertas/guardar", headers=CERT,
               json={"activas": True, "dispositivos": ["abc", " "], "cuentas": ["uid1"], "correos": ["a@b.mx"]})
    assert r.status_code == 200 and admin_alertas.config()["dispositivos"] == ["abc"]
    assert c.post("/admin/alertas/probar", headers=CERT).status_code == 200
