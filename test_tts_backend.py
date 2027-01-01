# ============================================================
# MÓDULO   : test_tts_backend.py
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
#
# DESCRIPCIÓN:
#
# Pruebas de /api/tts (ver tts_backend.py): que "voz=Ximena" (y solo esa, por ahora) vaya
# por Fish Audio y cualquier otro valor (incluido el default "Mia") siga yendo por Polly, que
# la caché en disco evite repetir la llamada externa, y que un error de cualquiera de los dos
# motores responda 502 en vez de tronar; y POST /api/tts/paquete (zip de varias frases desde la
# misma caché, con pendientes si se acaba el tiempo de síntesis). Usa un directorio de caché TEMPORAL propio (nunca
# tts_cache/ real) y mockea boto3/requests -- no pega contra AWS ni Fish Audio de verdad.
#
# Ejecutar:  python3 -m unittest test_tts_backend -v
# ============================================================
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask

import tts_backend


def _app_con_cliente(tmpdir):
    app = Flask(__name__)
    app.register_blueprint(tts_backend.tts_bp)
    tts_backend.CACHE_DIR = tmpdir
    tts_backend._polly = None   # fuerza reconstruir el cliente mockeado en cada prueba
    return app.test_client()


class TtsBackendTest(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._cache_original = tts_backend.CACHE_DIR
        self.client = _app_con_cliente(self._tmpdir.name)

    def tearDown(self):
        tts_backend.CACHE_DIR = self._cache_original
        self._tmpdir.cleanup()

    @patch("tts_backend._cliente_polly")
    def test_vozPorDefecto_mia_vaPorPolly(self, cliente_polly):
        polly = MagicMock()
        polly.synthesize_speech.return_value = {"AudioStream": MagicMock(read=lambda: b"AUDIO_POLLY")}
        cliente_polly.return_value = polly

        r = self.client.get("/api/tts?texto=Llegando+a+Indios+Verdes")

        self.assertEqual(200, r.status_code)
        self.assertEqual(b"AUDIO_POLLY", r.data)
        polly.synthesize_speech.assert_called_once_with(
            Text="Llegando a Indios Verdes", VoiceId="Mia", OutputFormat="mp3", LanguageCode="es-MX")

    @patch("tts_backend._cliente_polly")
    def test_vozXimena_vaPorFishAudio_noPorPolly(self, cliente_polly):
        with patch.dict(os.environ, {"FISH_AUDIO_API_KEY": "clave-de-prueba"}), \
             patch("tts_backend.requests.post") as post:
            post.return_value = MagicMock(status_code=200, content=b"AUDIO_FISH",
                                            raise_for_status=lambda: None)

            r = self.client.get("/api/tts?texto=Llegando+a+Indios+Verdes&voz=Ximena")

            self.assertEqual(200, r.status_code)
            self.assertEqual(b"AUDIO_FISH", r.data)
            cliente_polly.assert_not_called()
            post.assert_called_once()
            args, kwargs = post.call_args
            self.assertEqual("https://api.fish.audio/v1/tts", args[0])
            self.assertEqual("Bearer clave-de-prueba", kwargs["headers"]["Authorization"])
            self.assertEqual(tts_backend.FISH_AUDIO_VOICES["Ximena"], kwargs["json"]["reference_id"])
            self.assertEqual("Llegando a Indios Verdes.", kwargs["json"]["text"])   # punto final para Fish

    @patch("tts_backend._cliente_polly")
    def test_otraVozPolly_distintaDeMia_sigueYendoPorPolly(self, cliente_polly):
        # Cualquier VoiceId de Polly (no solo "Mia") debe seguir funcionando igual que antes --
        # el mapeo a Fish Audio es SOLO por los nombres que estén en FISH_AUDIO_VOICES.
        polly = MagicMock()
        polly.synthesize_speech.return_value = {"AudioStream": MagicMock(read=lambda: b"AUDIO_OTRA")}
        cliente_polly.return_value = polly

        r = self.client.get("/api/tts?texto=Hola&voz=Lupe")

        self.assertEqual(200, r.status_code)
        polly.synthesize_speech.assert_called_once_with(
            Text="Hola", VoiceId="Lupe", OutputFormat="mp3", LanguageCode="es-MX")

    @patch("tts_backend._cliente_polly")
    def test_cacheEnDisco_evitaSegundaLlamadaExterna(self, cliente_polly):
        with patch.dict(os.environ, {"FISH_AUDIO_API_KEY": "clave-de-prueba"}), \
             patch("tts_backend.requests.post") as post:
            post.return_value = MagicMock(status_code=200, content=b"AUDIO_FISH",
                                            raise_for_status=lambda: None)

            self.client.get("/api/tts?texto=Hola&voz=Ximena")
            self.client.get("/api/tts?texto=Hola&voz=Ximena")

            post.assert_called_once()   # la segunda vino de la caché, no de otra llamada real

    @patch("tts_backend._cliente_polly")
    def test_errorFishAudio_responde502_noTronar(self, cliente_polly):
        with patch.dict(os.environ, {"FISH_AUDIO_API_KEY": "clave-de-prueba"}), \
             patch("tts_backend.requests.post", side_effect=RuntimeError("502 upstream")):
            r = self.client.get("/api/tts?texto=Hola&voz=Ximena")
            self.assertEqual(502, r.status_code)

    def test_errorPolly_responde502_noTronar(self):
        with patch("tts_backend._cliente_polly", side_effect=RuntimeError("AWS caído")):
            r = self.client.get("/api/tts?texto=Hola")
            self.assertEqual(502, r.status_code)

    def test_sinTexto_responde400(self):
        r = self.client.get("/api/tts")
        self.assertEqual(400, r.status_code)

    # --- POST /api/tts/paquete -------------------------------------------------------------

    def _zip(self, r):
        import io, json, zipfile
        z = zipfile.ZipFile(io.BytesIO(r.data))
        return z, json.loads(z.read("manifest.json"))

    @patch("tts_backend._cliente_polly")
    def test_paquete_devuelveZipConCadaTextoPorIndice(self, cliente_polly):
        polly = MagicMock()
        polly.synthesize_speech.side_effect = lambda **kw: {"AudioStream": MagicMock(read=lambda: kw["Text"].encode())}
        cliente_polly.return_value = polly

        r = self.client.post("/api/tts/paquete", json={"voz": "Mia", "textos": ["Uno", "Dos", ""]})

        self.assertEqual(200, r.status_code)
        self.assertEqual("application/zip", r.mimetype)
        z, m = self._zip(r)
        self.assertEqual([0, 1], m["ok"])
        self.assertEqual([2], m["fallidos"])
        self.assertEqual(b"Uno", z.read("0000.mp3"))
        self.assertEqual(b"Dos", z.read("0001.mp3"))

    @patch("tts_backend._cliente_polly")
    def test_paquete_usaLaMismaCacheQueGet_sinVolverASintetizar(self, cliente_polly):
        polly = MagicMock()
        polly.synthesize_speech.return_value = {"AudioStream": MagicMock(read=lambda: b"AUDIO")}
        cliente_polly.return_value = polly

        self.client.get("/api/tts?texto=Hola")                                   # 1 síntesis
        r = self.client.post("/api/tts/paquete", json={"textos": ["Hola"]})     # sale de caché

        self.assertEqual(1, polly.synthesize_speech.call_count)
        z, m = self._zip(r)
        self.assertEqual([0], m["ok"])

    @patch("tts_backend._cliente_polly")
    def test_paquete_sinTiempoParaSintetizar_dejaPendientes(self, cliente_polly):
        polly = MagicMock()
        polly.synthesize_speech.return_value = {"AudioStream": MagicMock(read=lambda: b"AUDIO")}
        cliente_polly.return_value = polly
        with patch.object(tts_backend, "PAQUETE_SEG_SINTESIS", -1):
            r = self.client.post("/api/tts/paquete", json={"textos": ["A", "B"]})
        z, m = self._zip(r)
        self.assertEqual([], m["ok"])
        self.assertEqual([0, 1], m["pendientes"])
        polly.synthesize_speech.assert_not_called()

    def test_paquete_errorDelMotor_marcaFallido_noTruena(self):
        with patch("tts_backend._cliente_polly", side_effect=RuntimeError("AWS caído")):
            r = self.client.post("/api/tts/paquete", json={"textos": ["Hola"]})
        self.assertEqual(200, r.status_code)
        z, m = self._zip(r)
        self.assertEqual([0], m["fallidos"])

    def test_paquete_sinTextos_400_yDemasiados_413(self):
        self.assertEqual(400, self.client.post("/api/tts/paquete", json={"textos": []}).status_code)
        with patch.object(tts_backend, "PAQUETE_MAX_TEXTOS", 2):
            r = self.client.post("/api/tts/paquete", json={"textos": ["a", "b", "c"]})
        self.assertEqual(413, r.status_code)


if __name__ == "__main__":
    unittest.main()


def test_punto_final_para_fish():
    # Fish se comía el número final: "…correspondencia con… Línea 4" salía sin el "4".
    assert tts_backend._texto_para_fish("correspondencia con… Línea 4") == "correspondencia con… Línea 4."
    assert tts_backend._texto_para_fish("Próxima estación…") == "Próxima estación…"
    assert tts_backend._texto_para_fish("Hola.") == "Hola."
    assert tts_backend._texto_para_fish("") == ""


def test_normalizado_desde_crudo_sin_volver_a_sintetizar(tmp_path, monkeypatch):
    # Un crudo ya cacheado se normaliza a NORM_LUFS sin llamar al motor; sin ffmpeg se sirve el crudo.
    import shutil as _sh
    monkeypatch.setattr(tts_backend, "CACHE_DIR", str(tmp_path))
    crudo = os.path.join(str(tmp_path), tts_backend._clave("Hola", "Mia") + ".mp3")
    exe = tts_backend._ffmpeg()
    if exe:
        import subprocess
        subprocess.run([exe, "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=1",
                        "-codec:a", "libmp3lame", crudo], check=True)
    else:
        with open(crudo, "wb") as f:
            f.write(b"AUDIO")
    monkeypatch.setattr(tts_backend, "_sintetizar_polly", lambda *a: (_ for _ in ()).throw(AssertionError("no debe sintetizar")))
    ruta = tts_backend._obtener("Hola", "Mia")
    if exe:
        assert ruta.endswith("." + tts_backend.NORM_VER + ".mp3")
        assert abs(tts_backend._lufs(exe, ruta) - tts_backend.NORM_LUFS) < 1.5
        assert not os.path.exists(crudo)   # por espacio, el crudo se borra (GUARDAR_CRUDO apagado)
        assert tts_backend._obtener("Hola", "Mia") == ruta   # y se sigue sirviendo sin sintetizar
    else:
        assert ruta == crudo


def test_hash_java_igual_que_la_app():
    # Valores calculados con Java (Integer.toHexString(s.hashCode())).
    assert tts_backend.hash_java("Próxima estación: Insurgentes") == "64d68371"
    assert tts_backend.hash_java("Línea 1 — correspondencia con 🚇 Metro") == "d99b8870"
    assert tts_backend.hash_java("a") == "61"
    assert tts_backend.hash_java("") == "0"


def test_usa_audio_importado_sin_sintetizar(tmp_path, monkeypatch):
    # Estructura del .zip de la app: voz/<voz>/<sistema>/<línea>/<estación>/<hash>.mp3
    monkeypatch.setattr(tts_backend, "CACHE_DIR", str(tmp_path))
    imp = tmp_path / "importados"
    monkeypatch.setattr(tts_backend, "IMPORTADOS_DIR", str(imp))
    monkeypatch.setattr(tts_backend, "_importados_idx", None)
    texto = "Próxima estación: Insurgentes"
    d = imp / "voz" / "Ximena" / "Metrobus" / "L1" / "Insurgentes"
    d.mkdir(parents=True)
    (d / (tts_backend.hash_java(texto) + ".mp3")).write_bytes(b"MP3-IMPORTADO")
    falla = lambda *a: (_ for _ in ()).throw(AssertionError("no debe sintetizar"))
    monkeypatch.setattr(tts_backend, "_sintetizar_polly", falla)
    monkeypatch.setattr(tts_backend, "_sintetizar_fish_audio", falla)
    ruta = tts_backend._obtener(texto, "Ximena")
    assert ruta == tts_backend._ruta_normalizada(texto, "Ximena")
    with open(ruta, "rb") as f:
        assert f.read() == b"MP3-IMPORTADO"
    # Otra voz con la misma frase no se confunde.
    monkeypatch.setattr(tts_backend, "_sintetizar_polly", lambda *a: b"POLLY")
    monkeypatch.setattr(tts_backend, "_normalizar", lambda crudo, destino: False)
    assert tts_backend._obtener(texto, "Mia").endswith(".mp3")
    with open(tts_backend._obtener(texto, "Mia"), "rb") as f:
        assert f.read() == b"POLLY"
