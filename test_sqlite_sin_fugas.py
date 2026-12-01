# Las conexiones SQLite deben cerrarse al salir del 'with' (antes cada llamada dejaba un archivo
# abierto y metrobus-push llegaba a "[Errno 24] Too many open files").
#   pytest test_sqlite_sin_fugas.py -v
import os

import pytest

import account_deletion
import device_alertas


def _fds():
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize("mod", [device_alertas, account_deletion])
def test_conexion_no_deja_archivos_abiertos(tmp_path, monkeypatch, mod):
    monkeypatch.setattr(mod, "_DB_PATH", tmp_path / "x.db")
    with mod._conexion():
        pass
    antes = _fds()
    for _ in range(200):
        with mod._conexion() as con:
            con.execute("SELECT 1").fetchall()
    assert _fds() <= antes + 2


def test_sigue_haciendo_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(device_alertas, "_DB_PATH", tmp_path / "x.db")
    device_alertas.registrar_token("dev1", "tok1")
    with device_alertas._conexion() as con:
        assert con.execute("SELECT fcm_token FROM device_tokens WHERE device_id='dev1'").fetchone()[0] == "tok1"
