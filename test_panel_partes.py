# Panel /data/afectaciones_mexibus.json: varias afectaciones de una línea se combinan en una fila
# y además viajan por separado en "partes" (la app pinta una tarjeta por cada una).
#   pytest test_panel_partes.py -v
import json

import app as appmod


def _feed(tmp_path, monkeypatch, metro, mxb=()):
    fm = tmp_path / "metro.json"; fm.write_text(json.dumps({"afectaciones": list(metro)}))
    fx = tmp_path / "mxb.json"; fx.write_text(json.dumps({"afectaciones": list(mxb)}))
    monkeypatch.setattr(appmod, "FEED_METRO", str(fm))
    monkeypatch.setattr(appmod, "FEED_AFECT", str(fx))
    monkeypatch.setattr(appmod, "MANUAL_AFECT", str(tmp_path / "no_existe.json"))
    r = appmod.app.test_client().get("/data/afectaciones_mexibus.json")
    return {a["linea"]: a for a in json.loads(r.data)["afectaciones"]}


def test_combinada_trae_partes(tmp_path, monkeypatch):
    out = _feed(tmp_path, monkeypatch, [
        {"linea": 2, "estado": "Estación sin servicio", "lugar": "Goma", "info": "obra"},
        {"linea": 2, "estado": "Servicio lento", "lugar": "Etiopía", "info": ""}])
    a = out[2]
    assert a["estado"] == "Estación sin servicio / Servicio lento"
    assert [p["lugar"] for p in a["partes"]] == ["Goma", "Etiopía"]


def test_una_sola_no_trae_partes(tmp_path, monkeypatch):
    out = _feed(tmp_path, monkeypatch, [{"linea": 3, "estado": "Marcha lenta", "lugar": "", "info": ""}])
    assert "partes" not in out[3]
