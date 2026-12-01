# ============================================================
# PRUEBAS : test_push_metrobus_restablecido.py
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
# Una lectura fallida del sitio del gobierno NO debe tomarse como "todo normal" (antes mandaba
# "Servicio restablecido" y al siguiente ciclo la misma afectación otra vez), y "restablecido"
# solo sale tras LECTURAS_RESTABLECER lecturas buenas seguidas sin la línea.
#   pytest test_push_metrobus_restablecido.py -v
import pytest

import push_metrobus as pm

GOMA = {"linea": 2, "estado": "Intervención en la estación", "estaciones": "Goma", "info": "x"}


@pytest.fixture
def ciclo(monkeypatch):
    pushes, paneles = [], []
    monkeypatch.setattr(pm, "_push", lambda tema, tipo, ln, estado, lugar, info: pushes.append((ln, estado)))
    monkeypatch.setattr(pm, "_escribir_estado_metrobus", lambda filas: paneles.append(filas))
    monkeypatch.setattr(pm, "leer_tablas", lambda: ([], []))
    monkeypatch.setattr(pm, "_prev", {"estado": {}, "eleva": set(), "manten": set()})
    monkeypatch.setattr(pm, "_ausente", {})
    lecturas = []
    monkeypatch.setattr(pm, "leer_estado", lambda: lecturas.pop(0))

    def correr(*seq):
        lecturas.extend(seq)
        for _ in seq:
            pm._ciclo()
        return pushes, paneles
    return correr


def test_lectura_fallida_no_restablece_ni_reavisa(ciclo):
    pushes, paneles = ciclo([GOMA], None, [GOMA])
    assert pushes == [(2, "Intervención en la estación")]   # un solo aviso, sin "restablecido"
    assert len(paneles) == 2                                  # el fallo no vació el panel


def test_una_sola_lectura_sin_la_linea_no_restablece(ciclo):
    pushes, _ = ciclo([GOMA], [], [GOMA])
    assert pushes == [(2, "Intervención en la estación")]


def test_restablece_tras_dos_lecturas_buenas_sin_la_linea(ciclo):
    pushes, _ = ciclo([GOMA], [], [])
    assert pushes == [(2, "Intervención en la estación"), (2, "Servicio restablecido")]


def test_tablas_fallidas_no_reavisan_elevadores(monkeypatch):
    pushes = []
    monkeypatch.setattr(pm, "_push", lambda *a: pushes.append(a[3]))
    monkeypatch.setattr(pm, "_escribir_estado_metrobus", lambda filas: None)
    monkeypatch.setattr(pm, "leer_estado", lambda: [])
    monkeypatch.setattr(pm, "_prev", {"estado": {}, "eleva": set(), "manten": set()})
    monkeypatch.setattr(pm, "_ausente", {})
    elev = {"linea": 1, "estacion": "Insurgentes", "direccion": "Norte", "motivo": "m", "fecha": ""}
    seq = [([elev], []), None, ([elev], [])]
    monkeypatch.setattr(pm, "leer_tablas", lambda: seq.pop(0))
    for _ in range(3):
        pm._ciclo()
    assert pushes == ["Elevador sin servicio"]
