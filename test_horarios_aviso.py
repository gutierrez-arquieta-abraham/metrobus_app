# ============================================================
# PRUEBAS : test_horarios_aviso.py
# PROYECTO : GeoMB — Backend
# ============================================================
#
# Horarios especiales leídos de la imagen de los avisos (horarios_aviso.py): candidatos desde el
# feed, lectura con la IA (SIMULADA: no se llama a la API real), validación contra el catálogo de
# terminales, propuesta -> aprobación en el panel -> /data/horarios_temporales.json.
# Ejecutar con:
#   pytest test_horarios_aviso.py -v
import json
import os
import tempfile
import time
from datetime import datetime

import pytest

os.environ.setdefault("ADMIN_TOKEN", "test-token")
os.environ["HORARIOS_IA"] = "0"   # sin hilo en segundo plano durante las pruebas

import app
import horarios_aviso as ha

TOK = {"X-Admin-Token": "test-token"}
IDENT = "a" * 40


def _preparar(monkeypatch, con_llave=True):
    d = tempfile.mkdtemp()
    monkeypatch.setattr(ha, "PROPUESTAS_FILE", os.path.join(d, "prop.json"))
    monkeypatch.setattr(ha, "TEMPORALES_FILE", os.path.join(d, "temp.json"))
    os.makedirs(os.path.join(d, "imagenes_avisos"))
    with open(os.path.join(d, "imagenes_avisos", IDENT + ".jpg"), "wb") as f:
        f.write(b"\xff\xd8\xff\xe0prueba")
    feed = os.path.join(d, "afectaciones_mexibus.json")
    # 30-dic-2026 12:00 CDMX
    pub = int(datetime(2026, 12, 30, 18, 0).timestamp())
    with open(feed, "w", encoding="utf-8") as f:
        json.dump({"afectaciones": [
            {"linea": ln, "estado": "Horario especial", "lugar": "", "info": "Te compartimos los horarios",
             "imagen": f"/data/imagen_aviso/{IDENT}.jpg", "publicado": pub} for ln in (101, 102, 201)
        ] + [{"linea": 103, "estado": "Sin servicio", "lugar": "", "info": "x"}]}, f)
    ha.registrar(lambda: [feed], None)
    if con_llave:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    else:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return d, pub


LECTURA = {
    "es_tabla_de_horarios": True,
    "servicios": [
        {"fecha": "2026-12-31", "linea": 101, "terminal": "Ojo de Agua", "prim": "04:00", "ult": "00:39"},
        {"fecha": "2026-12-31", "linea": 101, "terminal": "ciudad azteca", "prim": "04:46", "ult": "01:25"},
        {"fecha": "2026-12-31", "linea": 111, "terminal": "Terminal de Pasajeros", "prim": "04:05", "ult": "23:48"},
        {"fecha": "2026-12-31", "linea": 201, "terminal": "", "prim": "07:00", "ult": "23:00"},
        {"fecha": "2026-12-31", "linea": 102, "terminal": "Quebrada", "prim": "04:59", "ult": "00:55"},
    ],
    "notas": "",
}


def test_candidatos_solo_avisos_de_horario_con_imagen(monkeypatch):
    _preparar(monkeypatch)
    c = ha.candidatos()
    assert list(c) == [IDENT]
    assert sorted(c[IDENT]["lineas"]) == [101, 102, 201]


def test_sin_llave_ni_tesseract_queda_sin_lector_y_no_llama(monkeypatch):
    _preparar(monkeypatch, con_llave=False)
    monkeypatch.setattr(ha, "_ocr_disponible", lambda: False)
    llamado = []
    monkeypatch.setattr(ha, "leer_con_ia", lambda *a, **k: llamado.append(1))
    assert ha.procesar_pendientes() == 0
    assert ha.propuestas()[IDENT]["estado"] == "sin_lector"
    assert not llamado
    # al instalar Tesseract, la siguiente pasada la lee con OCR
    import horarios_ocr
    monkeypatch.setattr(ha, "_ocr_disponible", lambda: True)
    monkeypatch.setattr(horarios_ocr, "leer", lambda *a, **k: dict(LECTURA, _modelo="OCR Tesseract"))
    assert ha.procesar_pendientes() == 1
    p = ha.propuestas()[IDENT]
    assert p["estado"] == "pendiente" and p["modelo"] == "OCR Tesseract"
    assert not llamado


def test_con_llave_gana_la_ia_salvo_que_se_pida_ocr(monkeypatch):
    _preparar(monkeypatch, con_llave=True)
    monkeypatch.setattr(ha, "_ocr_disponible", lambda: True)
    assert ha.lector() == "ia"
    monkeypatch.setenv("HORARIOS_LECTOR", "ocr")
    assert ha.lector() == "ocr"
    monkeypatch.setenv("HORARIOS_LECTOR", "manual")
    assert ha.lector() is None


def test_lectura_valida_contra_catalogo_y_alerta(monkeypatch):
    _preparar(monkeypatch)
    avisos = []
    ha._alertar["fn"] = lambda t, x: avisos.append(t)
    monkeypatch.setattr(ha, "leer_con_ia", lambda *a, **k: dict(LECTURA, _modelo="m"))
    assert ha.procesar_pendientes() == 1
    p = ha.propuestas()[IDENT]
    assert p["estado"] == "pendiente"
    s = p["servicios"]
    assert s[1]["terminal"] == "Ciudad Azteca" and "problema" not in s[1]      # normaliza al catálogo
    assert "problema" not in s[3]                                               # Mexicable sin terminal
    assert "terminal" in s[4]["problema"]                                       # «Quebrada» no es del catálogo
    assert avisos == ["Horario especial por revisar"]
    # no la vuelve a leer en la siguiente pasada
    monkeypatch.setattr(ha, "leer_con_ia", lambda *a, **k: 1 / 0)
    assert ha.procesar_pendientes() == 0


def test_error_reintenta_hasta_tres(monkeypatch):
    _preparar(monkeypatch)

    def falla(*a, **k):
        raise RuntimeError("sin red")
    monkeypatch.setattr(ha, "leer_con_ia", falla)
    for _ in range(5):
        ha.procesar_pendientes()
    p = ha.propuestas()[IDENT]
    assert p["estado"] == "error" and p["intentos"] == 3


def test_aprobar_publica_y_la_app_lo_recibe(monkeypatch):
    _preparar(monkeypatch)
    monkeypatch.setattr(ha, "leer_con_ia", lambda *a, **k: dict(LECTURA))
    ha.procesar_pendientes()
    c = app.app.test_client()
    # sin credenciales no
    assert c.post("/admin/horarios/aprobar", json={"id": IDENT, "servicios": []}).status_code == 403
    # con la fila mala tal cual, rechaza
    servs = ha.propuestas()[IDENT]["servicios"]
    r = c.post("/admin/horarios/aprobar", json={"id": IDENT, "servicios": servs}, headers=TOK)
    assert r.status_code == 400 and "fila 5" in r.get_json()["error"]
    # corregida, publica
    servs[4]["terminal"] = "La Quebrada"
    r = c.post("/admin/horarios/aprobar", json={"id": IDENT, "servicios": servs}, headers=TOK)
    assert r.get_json() == {"ok": True, "publicados": 5}
    assert ha.propuestas()[IDENT]["estado"] == "aprobada"
    # lo publicado se sirve mientras esté vigente (ayer en adelante, CDMX)
    dia = datetime(2026, 12, 31, 20, 0).timestamp()
    v = ha.vigentes(ahora=dia)
    assert len(v) == 5 and all("fuente" not in x for x in v)
    assert ha.vigentes(ahora=dia + 2 * 86400 + 3600) == []
    # retirar devuelve la propuesta a pendiente
    r = c.post("/admin/horarios/retirar", json={"fuente": IDENT}, headers=TOK)
    assert r.get_json()["retirados"] == 5 and ha.publicados() == []
    assert ha.propuestas()[IDENT]["estado"] == "pendiente"


def test_repetidos_y_fechas_lejanas_se_rechazan(monkeypatch):
    _, pub = _preparar(monkeypatch)
    monkeypatch.setattr(ha, "leer_con_ia", lambda *a, **k: dict(LECTURA))
    ha.procesar_pendientes()
    c = app.app.test_client()
    fila = {"fecha": "2026-12-31", "linea": 101, "terminal": "Ojo de Agua", "prim": "04:00", "ult": "00:39"}
    r = c.post("/admin/horarios/aprobar", json={"id": IDENT, "servicios": [fila, fila]}, headers=TOK)
    assert "repetido" in r.get_json()["error"]
    lejos = dict(fila, fecha="2027-03-01")
    r = c.post("/admin/horarios/aprobar", json={"id": IDENT, "servicios": [lejos]}, headers=TOK)
    assert "lejos" in r.get_json()["error"]
    mala = dict(fila, prim="4:00")
    r = c.post("/admin/horarios/aprobar", json={"id": IDENT, "servicios": [mala]}, headers=TOK)
    assert "prim" in r.get_json()["error"]


def test_data_publica_y_panel(monkeypatch):
    _preparar(monkeypatch)
    c = app.app.test_client()
    r = c.get("/data/horarios_temporales.json")
    assert r.status_code == 200 and r.get_json()["servicios"] == []
    assert c.get("/admin/horarios/estado.json").status_code == 403
    j = c.get("/admin/horarios/estado.json", headers=TOK).get_json()
    assert j["ok"] and "101" in j["terminales"] and j["llave"] is True
    assert c.get("/admin/horarios").status_code in (200, 403)


def test_leer_con_ia_arma_la_peticion(monkeypatch):
    """Simula el cliente de Anthropic: revisa imagen, esquema, fallbacks y el parseo."""
    d, pub = _preparar(monkeypatch)
    visto = {}

    class _Bloque:
        type = "text"
        text = json.dumps(LECTURA)

    class _Resp:
        stop_reason = "end_turn"
        content = [_Bloque()]
        model = "claude-opus-5-6"

    class _Msgs:
        def create(self, **kw):
            visto.update(kw)
            return _Resp()

    class _Cliente:
        def __init__(self, **kw):
            self.beta = type("B", (), {"messages": _Msgs()})()

    anthropic = pytest.importorskip("anthropic")   # opcional: no va en requirements
    monkeypatch.setattr(anthropic, "Anthropic", _Cliente)
    out = ha.leer_con_ia(os.path.join(d, "imagenes_avisos", IDENT + ".jpg"), "aviso", pub)
    assert out["servicios"][0]["ult"] == "00:39" and out["_modelo"] == "claude-opus-5-6"
    assert visto["model"] == ha.MODELO and visto["fallbacks"] == "default"
    assert visto["output_config"]["format"]["schema"] == ha.ESQUEMA
    img = visto["messages"][0]["content"][0]
    assert img["type"] == "image" and img["source"]["media_type"] == "image/jpeg"
    assert "2026-12-30" in visto["messages"][0]["content"][1]["text"]

    class _Corta(_Resp):
        stop_reason = "max_tokens"
    _Msgs.create = lambda self, **kw: _Corta()
    try:
        ha.leer_con_ia(os.path.join(d, "imagenes_avisos", IDENT + ".jpg"))
        assert False
    except RuntimeError as e:
        assert "max_tokens" in str(e)
