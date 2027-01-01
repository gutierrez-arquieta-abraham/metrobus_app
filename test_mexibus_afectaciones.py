# ============================================================
# PRUEBAS : test_mexibus_afectaciones.py
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
#
# Cubre parse_post() / estado_de(), en particular el default por feed (RSS_URL_LINEAS /
# parámetro linea_feed): las cuentas POR LÍNEA (@MexibusL2, @Mexibuslll, @MexiBus_4, "Alerta
# de Tránsito Mexibús L1 Page") casi nunca repiten "Mexibús"/"línea N" en el texto -- antes de
# este fix esos posts se descartaban en silencio (nunca pasaban el filtro de palabras clave).
# Ejecutar con:
#   pytest test_mexibus_afectaciones.py -v
import mexibus_afectaciones as m


def test_autotest_ejemplos_no_regresion():
    # Mismos 6 ejemplos de _autotest(): deben seguir detectando línea/estado sin linea_feed.
    assert m.parse_post(
        "#MexibúsLínea1, #AIFA, #MexibúsLínea3 y #MexibúsLínea4 debido a la presencia de lluvia "
        "en los corredores , se presenta avance lento. #MexibusInforma ⚠Tome sus precauciones⚠"
    ) and len(m.parse_post(
        "#MexibúsLínea1, #AIFA, #MexibúsLínea3 y #MexibúsLínea4 debido a la presencia de lluvia "
        "en los corredores , se presenta avance lento. #MexibusInforma ⚠Tome sus precauciones⚠"
    )) == 3

    r = m.parse_post(
        "#MexibusLinea2, debido al alto nivel d agua en la zona de Tultitlán, se suspende el "
        "servicio. #MexibusInforma ⚠Tome sus precauciones⚠"
    )
    assert r == [{"tipo": "afectacion", "linea": "102", "etiqueta": "L2",
                  "estado": "Sin servicio", "lugar": "Tultitlán",
                  "info": "debido al alto nivel d agua en la zona de Tultitlán, se suspende el servicio",
                  "circuito": []}]


def test_texto_generico_sin_mencion_de_linea_se_descarta():
    # Sin linea_feed (feed genérico: MexibusInforma/Mexicable), un texto que no diga nada de
    # Mexibús/línea se sigue descartando -- NO queremos falsos positivos en esos feeds.
    assert m.parse_post("Hoy tuvimos una gran jornada de trabajo con el equipo") == []
    assert m.parse_post("17:58 Bloqueo en Adolfo López") == []   # sin linea_feed


def test_cuenta_mexibus_4_post_real_sin_mencionar_mexibus():
    # Caso real reportado: @MexiBus_4 nunca dice "Mexibús"/"línea 4" -- antes se perdía.
    texto = ("Se suspende el servicio continuo debido a un bloqueo de manifestantes a altura de "
             "La Viga (dirección UMB), contaremos con los siguientes circuitos:\n"
             "UMB-Puente de Fierro (Servicio ordinario)\n"
             "La Raza- Nuevo Laredo (Servicio express y ordinario)")
    r = m.parse_post(texto, linea_feed=104)
    assert len(r) == 1
    assert r[0]["linea"] == "104"
    assert r[0]["estado"] == "Servicio parcial"   # el circuito manda sobre "suspende" (igual que la app)


def test_feed_l1_facebook_bloqueo_y_transito_lento():
    # "Alerta de Tránsito Mexibús L1 Page": formato telegráfico, nunca dice Mexibús/L1.
    r = m.parse_post("17:58 Bloqueo en Adolfo López", linea_feed=101)
    assert len(r) == 1 and r[0]["linea"] == "101"
    assert r[0]["estado"] == "Afectación en el servicio"

    r2 = m.parse_post("11:57 UNITEC Tránsito lento debido a percance entre particulares", linea_feed=101)
    assert r2[0]["estado"] == "Retraso en el servicio"


def test_feed_l1_facebook_liberado_es_restablecido():
    # "Se libera el paso de nuestras unidades" debe leerse como reanudación, no como afectación.
    r = m.parse_post("20:29 Se libera el paso de nuestras unidades", linea_feed=101)
    assert len(r) == 1
    assert r[0]["estado"] == "Servicio restablecido"
    # computar_estado() excluye las líneas cuya última noticia es "restablecido".
    posts = [{"message": "20:29 Se libera el paso de nuestras unidades",
              "created_time": __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
              "linea_feed": 101}]
    assert m.computar_estado(posts) == []


def test_resolver_linea_feed_acepta_entero_legacy_y_etiqueta():
    # RSS_URL_LINEAS acepta el entero interno (compat) o la etiqueta real -- no hay que saber
    # la convención numérica (ver LineaId) para configurar un feed nuevo.
    assert m._resolver_linea_feed("104") == 104
    assert m._resolver_linea_feed("L4") == 104
    assert m._resolver_linea_feed("l4") == 104
    assert m._resolver_linea_feed("3A") == 113
    assert m._resolver_linea_feed("MXC L1") == 201
    assert m._resolver_linea_feed("") is None
    try:
        m._resolver_linea_feed("no-existe")
        assert False, "debió lanzar ValueError"
    except ValueError:
        pass


def test_lineaid_codigo_coincide_con_la_convencion_legacy():
    # LineaId.codigo debe reproducir exactamente la convención de CLAUDE.md (Mexibús
    # 10X ordinario/11X ramal/12X exprés, Mexicable 20X) para no romper el formato de cable.
    assert m.LineaId(m.Sistema.MEXIBUS, 4).codigo == 104
    assert m.LineaId(m.Sistema.MEXIBUS, 1, m.Variante.RAMAL).codigo == 111
    assert m.LineaId(m.Sistema.MEXIBUS, 2, m.Variante.EXPRES).codigo == 122
    assert m.LineaId(m.Sistema.MEXICABLE, 2).codigo == 202
    assert m.LineaId(m.Sistema.MEXIBUS, 4).etiqueta == "L4"
    assert m.LineaId(m.Sistema.MEXIBUS, 1, m.Variante.RAMAL).etiqueta == "L1A"
    assert m.LineaId(m.Sistema.MEXICABLE, 1).etiqueta == "MXC L1"


def test_linea_explicita_en_texto_gana_sobre_el_default_del_feed():
    # Si el propio texto YA menciona otra línea, esa manda (el default del feed es solo respaldo).
    r = m.parse_post("Afectación en Mexibús línea 2 por agua en la vía", linea_feed=104)
    assert [a["linea"] for a in r] == ["102"]


def test_lugar_sin_prefijo_estacion_e_info_sin_hora():
    import mexibus_afectaciones as m
    assert m.lugar_de("trabajos de reencarpetamiento a la altura de la estación Nuevo Laredo, se presenta "
                      "retraso en el servicio") == "Nuevo Laredo"
    assert m.info_de("2:32 p.m.  , debido al intenso tráfico en la zona de Río Churubusco").startswith("debido")


def test_l3_bloqueo_con_circuitos_y_emoji():
    # Caso real (11-dic-2026): "se realizan circuitos" en plural y cada tramo con 🚍 al inicio.
    texto = ("#MexibusLinea3, debido a bloqueo por manifestantes a la altura de Palacio Municipal, "
             "se realizan circuitos:\n🚍 Chimalhuacán - Sor Juana\n🚍 Pantitlan - Adolfo López Mateos\n"
             "#MexibusInforma")
    r = m.parse_post(texto)
    assert len(r) == 1 and r[0]["linea"] == "103"
    assert r[0]["estado"] == "Servicio parcial"
    assert r[0]["lugar"] == "Palacio Municipal"
    assert r[0]["circuito"] == [["Chimalhuacán", "Sor Juana"], ["Pantitlan", "Adolfo López Mateos"]]


def test_circuito_exterior_mexiquense_no_es_circuito():
    r = m.parse_post("#MexibusLinea1, retraso por tránsito en Circuito Exterior Mexiquense")
    assert r[0]["estado"] == "Retraso en el servicio"



def test_historico_falsos_positivos_y_lugares():
    # Reportes de estación sin problema (feed de L1): nada que avisar.
    assert m.parse_post("17:38\nINSURGENTES\nTránsito cordial", linea_feed=101) == []
    # Promociones de Mexicable: ni Mexicable ni (por "#Mexicable L1") Mexibús L1.
    assert m.parse_post("¡Cumplimos 10 años conectando historias ! GRACIAS por tu confianza diaria. "
                        "Seguiremos trabajando para darte el viaje que mereces. #Mexicable L1 #Ecatepec") == []
    assert m.parse_post("Santa regresa este año del 12 al 25 de Diciembre al Pasaje Comercial Mexicable "
                        "en la Estación 4 Tablas del Pozo") == []
    # Un aviso real de Mexicable se sigue detectando.
    r = m.parse_post("La Línea Roja de #Mexicable iniciará este 18 de Julio su #MantenimientoAnual")
    assert [a["linea"] for a in r] == ["201"]
    # "Bloqueo en Adolfo López" (feed de L1) sigue siendo afectación.
    assert m.parse_post("17:58 Bloqueo en Adolfo López", linea_feed=101)[0]["linea"] == "101"
    # Árbol caído en L3A: la vialidad sale como lugar.
    r = m.parse_post("#MexibusLinea3 , #ampliación debido a caida d árbol caido en av. Arca de Noé, "
                     "se continua con ruta alterna. #MexibusInforma")
    assert r[0]["linea"] == "113" and r[0]["lugar"] == "av. Arca de Noé"


def test_extension_de_servicio_es_informativa():
    # Avisos de extensión de horario: estado informativo, nunca "Sin servicio" aunque digan "cierre".
    r = m.parse_post("#MexibusLinea1 Por fin de año se extiende el horario de servicio hasta las 02:00 h; "
                     "el cierre de estaciones será a la 01:30. #MexibusInforma")
    assert [(a["linea"], a["estado"]) for a in r] == [("101", "Horario extendido")]
    # "ampliación del horario" en L3 es la troncal L3, no el ramal L3A
    r = m.parse_post("#MexibusLinea3 Ampliación del horario de servicio por el partido. #MexibusInforma")
    assert [(a["linea"], a["estado"]) for a in r] == [("103", "Horario extendido")]
    # el ramal sigue igual
    r = m.parse_post("#MexibusLinea3 #ampliación debido a choque se suspende el servicio. #MexibusInforma")
    assert [(a["linea"], a["estado"]) for a in r] == [("113", "Sin servicio")]
    r = m.parse_post("#MexibusLinea4 Horario especial por día festivo: de 6:00 a 22:00 h.")
    assert [(a["linea"], a["estado"]) for a in r] == [("104", "Horario especial")]


def test_extension_no_tapa_afectacion_y_dura_pasada_medianoche():
    from datetime import datetime, timezone, timedelta
    ahora = datetime.now(timezone.utc)
    posts = [
        {"created_time": ahora - timedelta(minutes=5), "linea_feed": None,
         "message": "#MexibusLinea2 se extiende el horario de servicio hasta las 01:00 h"},
        {"created_time": ahora - timedelta(minutes=30), "linea_feed": None,
         "message": "#MexibusLinea2, debido a inundación en Tultitlán, se suspende el servicio."},
    ]
    est = {(a["linea"], a["estado"]) for a in m.computar_estado(posts)}
    assert est == {(102, "Horario extendido"), (102, "Sin servicio")}


def test_avisos_de_horario_reales_mexibus_y_mexicable():
    from datetime import datetime, timezone
    # Aviso general de horarios (los horarios vienen en la imagen): todas las líneas, con imagen.
    img = "https://pbs.twimg.com/media/HaSmMxkW8AAWQEk.jpg"
    t = ("👉 Te compartimos los horarios de servicio que brindarán el #Mexicable y #Mexibús para este "
         "Jueves 31 de Diciembre y Viernes 1 de Enero del 2027. #ElPoderDeServir")
    r = m.parse_post(t, None, img)
    assert {a["linea"] for a in r} == {"101", "102", "103", "104", "111", "112", "113", "201", "202"}
    assert all(a["estado"] == "Horario especial" and a["general"] and a["imagen"] == img for a in r)
    # Se publica días antes: vale hasta las 04:00 CDMX del 2-ene (día siguiente a la última fecha).
    pub = datetime(2026, 12, 30, 18, 0, tzinfo=timezone.utc)
    assert datetime.fromtimestamp(m.vigencia_informativo(t, pub), timezone.utc) == datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc)
    # Cuenta de Mexicable (sin decir línea): horario reducido, las dos líneas.
    t = ("Estimado usuario - Te recordamos que este próximo jueves #31deDiciembre #NocheVieja y viernes "
         "#1deEnero #AñoNuevo2027 🎊 operaremos en horario reducido¡¡ 07:00 - 23:00hrs- Toma tus precauciones¡¡⏰")
    r = m.parse_post(t, 201)
    assert [(a["linea"], a["estado"]) for a in r] == [("201", "Horario reducido"), ("202", "Horario reducido")]
    # "#20deNoviembre" es el nombre de la fiesta: cuenta solo el "lunes #17deNoviembre".
    t = ("Te recordamos que este próximo Lunes #17deNoviembre, recordando nuestra #RevolucionMexicana "
         "#20deNoviembre operaremos en horario reducido¡¡ 07:00 - 23:00hrs")
    pub = datetime(2025, 11, 11, 20, 11, tzinfo=timezone.utc)
    assert datetime.fromtimestamp(m.vigencia_informativo(t, pub), timezone.utc).date().isoformat() == "2025-11-18"
    # La miniatura de un video no es imagen de horarios.
    import xml.etree.ElementTree as ET
    it = ET.fromstring('<item xmlns:media="http://search.yahoo.com/mrss/"><media:content medium="image" '
                       'url="https://pbs.twimg.com/amplify_video_thumb/1/img/x.jpg"/></item>')
    assert m.imagen_de_item(it) is None



def test_feed_metrobus_solo_informativos_y_imagen_guardada(tmp_path, monkeypatch):
    t = ("ATENCIÓN 🚨\n El jueves 31 de diciembre el servicio de línea 7 tendrá modificaciones por eventos "
         "programados.\n Mantente pendiente y consulta el Estado del Servicio en metrobus.cdmx.gob.mx/ServicioMB")
    r = m.parse_post(t, None, "https://scontent-iad6-1.xx.fbcdn.net/v/t39/1_n.jpg?oe=1", "metrobus")
    assert [(a["linea"], a["estado"]) for a in r] == [("7", "Modificaciones programadas")]
    # incidentes de Metrobús NO (ya los da el estado oficial de push_metrobus)
    assert m.parse_post("Línea 1: por manifestación se suspende el servicio en Insurgentes", None, None, "metrobus") == []
    # promociones tampoco
    assert m.parse_post("En el CAU te ayudamos con tu Tarjeta de Movilidad Integrada", None, None, "metrobus") == []
    # la imagen se descarga UNA vez y se sirve desde nuestro servidor
    monkeypatch.setattr(m, "AFECT_IMG_DIR", str(tmp_path))
    llamadas = []

    class R:
        headers = {"Content-Type": "image/jpeg"}
        def raise_for_status(self): pass
        class raw:
            @staticmethod
            def read(n, decode_content=True): return b"\xff\xd8\xff" + b"0" * 100

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: llamadas.append(a) or R())
    a = m._con_imagen_local([dict(r[0])])[0]
    assert a["imagen"].startswith("/data/imagen_aviso/") and a["imagen"].endswith(".jpg")
    m._con_imagen_local([dict(r[0])])
    assert len(llamadas) == 1
