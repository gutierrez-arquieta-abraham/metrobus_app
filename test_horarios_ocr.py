# ============================================================
# PRUEBAS : test_horarios_ocr.py
# PROYECTO : GeoMB — Backend
# ============================================================
#
# Lector OCR gratuito (horarios_ocr.py) de las tablas de horarios de la imagen de los avisos.
# Las pruebas con imágenes reales (pruebas_datos/) necesitan Tesseract + Pillow y se saltan si no
# están; la de palabras simuladas corre siempre.
# Ejecutar con:
#   pytest test_horarios_ocr.py -v
import os
from datetime import datetime

import pytest

import horarios_aviso as ha
import horarios_ocr as ocr

AQUI = os.path.dirname(os.path.abspath(__file__))
con_tesseract = pytest.mark.skipif(not ocr.disponible(), reason="sin Tesseract/Pillow")
MEXIBUS = [101, 102, 103, 104, 111, 112, 113, 201, 202]


def _p(x, y, t, h=38):
    return {"x": x, "y": y, "w": len(t) * 20, "h": h, "t": t, "conf": 95}


def test_interpretar_empareja_terminal_y_linea_por_columna():
    pal = [_p(300, 50, "JUEVES", 60), _p(700, 50, "31DE\"DICIEMBRE", 60),
           _p(900, 720, "OJO"), _p(1000, 720, "DE"), _p(1050, 720, "AGUA"),
           _p(1540, 720, "OJO"), _p(1620, 720, "DE"), _p(1680, 720, "AGUA"),
           _p(900, 770, "04:00"), _p(1040, 775, "a"), _p(1080, 770, "00:39"), _p(1220, 770, "hrs."),
           _p(1540, 770, "04:00"), _p(1680, 775, "a"), _p(1720, 770, "00:33"),
           _p(900, 835, "CIUDAD"), _p(1050, 835, "AZTECA"), _p(1540, 835, "AIFA"),
           _p(900, 885, "04:46"), _p(1040, 890, "a"), _p(1080, 885, "01:25"),
           _p(1540, 885, "04:05"), _p(1680, 890, "a"), _p(1720, 885, "23:48"),
           _p(600, 1800, "MEXICABLE"), _p(900, 1800, "07:00A"), _p(1060, 1800, "23:00"),
           _p(1500, 1950, "12:00"), _p(1640, 1950, "14:00")]   # un horario sin terminal: nota
    pub = datetime(2026, 12, 30, 18).timestamp()
    r = ocr.interpretar(pal, ha.terminales(), MEXIBUS, "", pub)
    got = sorted((s["linea"], s["terminal"], s["prim"], s["ult"]) for s in r["servicios"])
    assert got == [(101, "Ciudad Azteca", "04:46", "01:25"), (101, "Ojo de Agua", "04:00", "00:39"),
                   (111, "Ojo de Agua", "04:00", "00:33"), (111, "Terminal de Pasajeros", "04:05", "23:48"),
                   (201, "", "07:00", "23:00"), (202, "", "07:00", "23:00")]
    assert {s["fecha"] for s in r["servicios"]} == {"2026-12-31"}
    assert "sin terminal" in r["notas"]


def test_fechas_en_texto():
    pub = datetime(2026, 12, 28, 18).timestamp()
    assert ocr._fechas_en("MIÉRCOLES Y JUEVES 31 DE DICIEMBRE Y 1 DE ENERO", pub) == ["2026-12-31", "2027-01-01"]
    assert ocr._fechas_en("24 y 25 de diciembre", pub) == ["2026-12-24", "2026-12-25"]
    assert ocr._fechas_en("LUNES 17 DENOVIEMBRE", datetime(2026, 11, 14).timestamp()) == ["2026-11-17"]


@con_tesseract
def test_tabla_real_mexibus_31_de_diciembre():
    pub = datetime(2026, 12, 30, 18).timestamp()
    d = ocr.leer(os.path.join(AQUI, "pruebas_datos", "horarios_mexibus_31dic.jpg"), ha.terminales(), MEXIBUS,
                 "Te compartimos los horarios de servicio … Jueves 31 de Diciembre y Viernes 1 de Enero", pub)
    got = {(s["linea"], s["terminal"]): (s["prim"], s["ult"]) for s in d["servicios"]}
    esperado = {
        (101, "Ojo de Agua"): ("04:00", "00:39"), (101, "Ciudad Azteca"): ("04:46", "01:25"),
        (111, "Ojo de Agua"): ("04:00", "00:33"), (111, "Terminal de Pasajeros"): ("04:05", "23:48"),
        (102, "Las Américas"): ("04:00", "23:56"), (102, "La Quebrada"): ("04:59", "00:55"),
        (112, "Las Américas"): ("05:00", "20:12"), (112, "Río de los Remedios"): ("05:40", "21:56"),
        (103, "Chimalhuacán"): ("04:00", "23:52"), (103, "Pantitlán"): ("04:57", "00:49"),
        (113, "Acuitlapilco"): ("04:00", "23:34"), (113, "Central de Abastos Chicoloapan"): ("04:22", "23:56"),
        (104, "Universidad Mexiquense del Bicentenario"): ("03:45", "23:33"), (104, "La Raza"): ("05:07", "00:55"),
        (201, ""): ("07:00", "23:00"), (202, ""): ("07:00", "23:00"),
    }
    assert got == esperado
    assert {s["fecha"] for s in d["servicios"]} == {"2026-12-31"}   # la de la imagen, no las del texto
    # todo pasa la validación del panel
    cat = ha.terminales()
    assert all(ha.validar_servicio(s, cat, pub)[1] is None for s in d["servicios"])


@con_tesseract
def test_frase_real_mexicable_dos_dias():
    pub = datetime(2026, 12, 28, 18).timestamp()
    d = ocr.leer(os.path.join(AQUI, "pruebas_datos", "mexicable_31dic_1ene.jpg"), ha.terminales(), [201], "", pub)
    assert sorted((s["fecha"], s["linea"], s["terminal"], s["prim"], s["ult"]) for s in d["servicios"]) == [
        ("2026-12-31", 201, "", "07:00", "23:00"), ("2027-01-01", 201, "", "07:00", "23:00")]
