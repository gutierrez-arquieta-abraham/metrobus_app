# Compresión gzip + ETag/304 de /data/vehicles.json (roaming / redes lentas).
#   pytest test_vehicles_eficiente.py -v
import gzip
import json

import app as appmod


def _cargar(monkeypatch, datos):
    crudo = json.dumps(datos).encode()
    monkeypatch.setattr(appmod, "_vehicles_json", crudo.decode())
    monkeypatch.setattr(appmod, "_vehicles_gz", gzip.compress(crudo))
    monkeypatch.setattr(appmod, "_vehicles_etag", '"abc"')


def test_gzip_si_el_cliente_lo_acepta(monkeypatch):
    _cargar(monkeypatch, [{"label": "2306"}] * 50)
    r = appmod.app.test_client().get("/data/vehicles.json", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["Content-Encoding"] == "gzip"
    assert r.headers["ETag"] == '"abc"'
    assert json.loads(gzip.decompress(r.data))[0]["label"] == "2306"


def test_sin_gzip_manda_json_plano(monkeypatch):
    _cargar(monkeypatch, [{"label": "1"}])
    r = appmod.app.test_client().get("/data/vehicles.json")
    assert "Content-Encoding" not in r.headers
    assert json.loads(r.data) == [{"label": "1"}]


def test_304_si_ya_tiene_la_version(monkeypatch):
    _cargar(monkeypatch, [{"label": "1"}])
    r = appmod.app.test_client().get("/data/vehicles.json", headers={"If-None-Match": '"abc"'})
    assert r.status_code == 304
    assert r.data == b""
