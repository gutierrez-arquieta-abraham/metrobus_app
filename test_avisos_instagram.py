import json
import os

import pytest

import avisos_instagram as ai

FEED = b"""<?xml version="1.0"?>
<rss xmlns:media="http://search.yahoo.com/mrss/" version="2.0"><channel>
<item><title><![CDATA[Nueva version 1.8.2]]></title>
<description><![CDATA[<p>Nueva version 1.8.2<br>El planificador ya respeta los cierres de un sentido. #AvisoGeoMB #Metrobus</p>]]></description>
<link>https://www.instagram.com/p/AAA/</link><guid>g-nuevo</guid>
<pubDate>Sat, 02 Jan 2027 02:00:00 GMT</pubDate>
<media:content medium="image" url="https://scontent.cdninstagram.com/a.jpg"/></item>
<item><title>Foto sin aviso</title><description>Paseo en Mexicable #Domingo</description>
<guid>g-sin</guid><pubDate>Sat, 02 Jan 2027 01:00:00 GMT</pubDate></item>
</channel></rss>"""

AHORA = 1798857600.0 + 3 * 3600   # 2027-01-02 03:00 UTC


@pytest.fixture(autouse=True)
def archivo(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "AVISOS_FILE", str(tmp_path / "avisos.json"))
    monkeypatch.delenv("INSTAGRAM_HASHTAG", raising=False)


def _iniciado():
    with open(ai.AVISOS_FILE, "w") as f:
        json.dump({"vistos": [], "avisos": [], "iniciado": True}, f)


def test_primera_lectura_no_manda_lo_viejo():
    enviados = []
    assert ai.procesar(FEED, ahora=AHORA, enviar=enviados.append, bajar_imagen=lambda u: None) == []
    assert enviados == []
    assert ai.procesar(FEED, ahora=AHORA, enviar=enviados.append, bajar_imagen=lambda u: None) == []


def test_manda_solo_con_hashtag_y_una_vez():
    _iniciado()
    llamados = []
    r = ai.procesar(FEED, ahora=AHORA, enviar=lambda a: llamados.append(a) or "id-fcm",
                    bajar_imagen=lambda u: "/data/imagen_aviso/" + "a" * 40 + ".jpg")
    assert len(r) == 1 and len(llamados) == 1
    a = r[0]
    assert a["titulo"] == "Nueva version 1.8.2"
    assert a["texto"] == "El planificador ya respeta los cierres de un sentido."
    assert a["imagen"].startswith("/data/imagen_aviso/")
    assert ai.procesar(FEED, ahora=AHORA + 60, enviar=llamados.append, bajar_imagen=lambda u: None) == []
    assert [v["id"] for v in ai.vigentes(AHORA)] == [a["id"]]
    assert ai.vigentes(AHORA + 80 * 3600) == []


def test_publicacion_vieja_no_se_manda():
    _iniciado()
    assert ai.procesar(FEED, ahora=AHORA + 5 * 86400, enviar=lambda a: "x", bajar_imagen=lambda u: None) == []


def test_error_de_envio_no_queda_vigente():
    _iniciado()

    def falla(a):
        raise RuntimeError("sin red")
    r = ai.procesar(FEED, ahora=AHORA, enviar=falla, bajar_imagen=lambda u: None)
    assert r[0]["resultado"] == "error"
    assert ai.vigentes(AHORA) == []


def test_hashtag_configurable_y_sin_acentos(monkeypatch):
    monkeypatch.setenv("INSTAGRAM_HASHTAG", "AvisoGeoMB")
    assert ai.hashtag() == "#AvisoGeoMB"
    assert ai.tiene_hashtag("hola #avisogeomb")
    assert not ai.tiene_hashtag("hola #AvisoGeoMBx")
    monkeypatch.setenv("INSTAGRAM_HASHTAG", "#AvisoTránsito")
    assert ai.tiene_hashtag("corte #AVISOTRANSITO hoy")


def test_titulo_y_texto_quita_hashtags():
    assert ai.titulo_y_texto("#AvisoGeoMB\nHola\nmundo #x") == ("Hola", "mundo")
    assert ai.titulo_y_texto("#AvisoGeoMB") == ("Aviso de GeoMB", "")


def test_primera_linea_larga_va_en_el_texto():
    t, x = ai.titulo_y_texto("Atención usuarios " + "x" * 90 + "\nGracias #AvisoGeoMB")
    assert t == "Aviso de GeoMB" and x.startswith("Atención usuarios") and x.endswith("Gracias")


def test_titulo_recortado_de_rss_app_no_se_duplica():
    xml = FEED.replace(b"<title><![CDATA[Nueva version 1.8.2]]></title>",
                       b"<title><![CDATA[Nueva version 1.8.2 El planificador...]]></title>")
    p = ai.leer_feed(xml)[0]
    assert p["caption"].count("Nueva version 1.8.2") == 1
