# ============================================================
# MÓDULO   : tts_backend.py   (Blueprint de Flask)
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
#
# DESCRIPCIÓN:
#
# Síntesis de VOZ con AWS Polly (voz "Mia", es-MX) O Fish Audio (voz "Ximena", clon de
# Loquendo). Endpoint /api/tts?texto=...&voz=... devuelve el audio (mp3) de una frase, con
# CACHÉ en disco por (voz|texto): cada frase se sintetiza UNA sola vez (los nombres de
# estación son finitos), así no se repite el costo -- esto importa el doble con Ximena,
# que se paga por uso (Mia/Polly tiene su propio costo pero ya está presupuestado).
#
# Requiere boto3 + credenciales AWS (rol IAM del EC2 o llaves en el entorno) para Mia, y
# FISH_AUDIO_API_KEY en el entorno para Ximena. Voz "experimental": la app la trae apagada
# por default (ajuste oculto) mientras se decide el modelo de costo/pago hacia el usuario.
# La voz la usa el "modo recorrido" de la app. Se registra como blueprint en app.py.
# ============================================================
"""
tts_backend.py — Síntesis de voz (AWS Polly "Mia" / Fish Audio "Ximena") para GeoMB, Blueprint Flask.

Rutas (regístralas en app.py: `from tts_backend import tts_bp; app.register_blueprint(tts_bp)`):
  GET  /api/tts?texto=...&voz=Mia|Ximena   -> audio/mpeg (mp3), con caché en disco por (voz|texto)
  POST /api/tts/paquete  {"voz": "Mia", "textos": [...]}  -> application/zip con los audios de
       TODAS esas frases en un solo archivo (descarga manual de una línea en la app): sale de la
       misma caché; solo se sintetizan las que falten (con tope de tiempo por petición, ver abajo).

Requisitos:
  pip install boto3 requests
  Para "Mia" (Polly) -- credenciales AWS con permiso polly:SynthesizeSpeech, vía:
    - Rol IAM de la instancia EC2 (recomendado), o
    - AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY en el env del servicio.
  Para "Ximena" (Fish Audio) -- FISH_AUDIO_API_KEY en el env del servicio (clave propia del
  backend, NUNCA en la app ni en el repo -- mismo trato que las credenciales de Polly).
  AWS_REGION (opcional, default us-east-1).  TTS_CACHE (opcional, dir de caché).

El resultado se cachea, así que cada frase se sintetiza UNA vez (los nombres de estación son
finitos) y no se repite el costo -- en Ximena (Fish Audio, de pago por uso) esto es lo único
que mantiene el costo bajo mientras no hay un límite de uso propio.
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile

import boto3
import requests
from flask import Blueprint, Response, abort, jsonify, request

tts_bp = Blueprint("tts", __name__)

# Caché PERMANENTE en el disco del EC2 (EBS: sobrevive reinicios y apagados; solo se pierde si se
# elimina la instancia). Nunca se purga sola ni la borra deploy_backend.sh. TTS_CACHE permite
# moverla fuera del repo (p. ej. /var/lib/geomb/tts_cache) sin cambiar código.
CACHE_DIR = os.environ.get(
    "TTS_CACHE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts_cache"))
os.makedirs(CACHE_DIR, exist_ok=True)

_polly = None

# ID del modelo de "Ximena" en Fish Audio. Clonado del anuncio REAL del Metrobús CDMX (locución
# original de abordo, no una voz genérica tipo Loquendo) a partir de un clip limpio de la
# grabación "Antiguo Anuncio Metrobús CDMX Línea 1" que proporcionó el usuario -- modelo propio
# (visibility=private), creado vía POST /model, no un modelo público del catálogo. Solo se
# mapean aquí las voces que realmente corren por Fish Audio; cualquier otro valor de "voz" sigue
# yendo por Polly.
FISH_AUDIO_VOICES = {
    "Ximena": "883dfc99945b47bd83efaaa87f99925b",
}


def _cliente_polly():
    global _polly
    if _polly is None:
        _polly = boto3.client("polly", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return _polly


def _sintetizar_polly(texto, voz):
    r = _cliente_polly().synthesize_speech(
        Text=texto, VoiceId=voz, OutputFormat="mp3", LanguageCode="es-MX")
    return r["AudioStream"].read()


def _texto_para_fish(texto):
    """Fish Audio tiende a comerse la última palabra/número si la frase no cierra con puntuación
    ("…correspondencia con… Línea 4" salía sin el "4"). Se le manda con punto final; la clave de
    caché sigue siendo el texto original (no cambia el nombre del mp3 ni lo que pide la app)."""
    t = (texto or "").rstrip()
    return t if not t or t[-1] in ".!?…:;," else t + "."


def _sintetizar_fish_audio(texto, model_id):
    texto = _texto_para_fish(texto)
    api_key = os.environ["FISH_AUDIO_API_KEY"]
    r = requests.post(
        "https://api.fish.audio/v1/tts",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"text": texto, "reference_id": model_id, "format": "mp3"},
        timeout=30)
    r.raise_for_status()
    return r.content


def _clave(texto, voz):
    """Nombre en caché de (voz, texto). Incluye el ID del modelo de Fish Audio (no solo "voz"): así,
    si alguna vez se cambia el reference_id de una voz (como pasó con Ximena, de un clon genérico al
    anuncio real del Metrobús), la caché vieja queda automáticamente huérfana -- nunca sirve audio de
    un modelo distinto al que está configurado ahora, sin tener que purgar el directorio a mano."""
    fish_model = FISH_AUDIO_VOICES.get(voz)
    return hashlib.sha256((voz + "|" + (fish_model or "") + "|" + texto).encode("utf-8")).hexdigest()


# --- Normalización de volumen (EBU R128) ----------------------------------------------------
# Cada motor entrega a un nivel distinto (Fish/Ximena ~-13 LUFS y variable entre frases, Polly/Mia
# ~-22): con el mismo volumen multimedia del teléfono un aviso sonaba fuerte y el siguiente bajo. Se
# guarda una copia NORMALIZADA a TTS_LUFS (el mp3 CRUDO del motor se borra después, ver GUARDAR_CRUDO) (pico ≤ -1.5 dBFS y 150 ms de silencio al final para que el teléfono no
# corte la última sílaba). Eso es lo que se sirve. Normalizar lo ya cacheado NO vuelve a sintetizar.
NORM_LUFS = float(os.environ.get("TTS_LUFS", "-16"))
NORM_VER = "n1"          # cambiarlo regenera las copias normalizadas (a partir del crudo)
# 64 kbps mono a 24 kHz sobra para voz y ocupa la mitad que 128k (el disco del EC2 es chico: con el
# disco lleno las frases nuevas fallaban al guardarse -- y Fish cobraba cada intento perdido).
NORM_BITRATE = os.environ.get("TTS_BITRATE", "64k")
# El crudo solo sirve para volver a normalizar sin re-sintetizar. Por espacio, se borra en cuanto
# existe la copia normalizada, salvo TTS_GUARDAR_CRUDO=1.
GUARDAR_CRUDO = os.environ.get("TTS_GUARDAR_CRUDO", "0") == "1"
_ffmpeg_exe = None


def _ffmpeg():
    """ffmpeg del sistema o el que trae imageio-ffmpeg (pip, sin apt). None si no hay."""
    global _ffmpeg_exe
    if _ffmpeg_exe is None:
        exe = shutil.which("ffmpeg")
        if not exe:
            try:
                import imageio_ffmpeg
                exe = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                exe = ""
        _ffmpeg_exe = exe
    return _ffmpeg_exe or None


def _lufs(exe, path):
    """Sonoridad integrada (LUFS) del mp3. Se mide con silencio de relleno (excluido por el gate de
    R128) para que las frases cortas (<0.4 s) también den lectura."""
    r = subprocess.run([exe, "-hide_banner", "-nostats", "-i", path, "-af",
                        "apad=whole_dur=3,ebur128=framelog=quiet", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=30)
    m = re.findall(r"I:\s+(-?[\d.]+|-inf) LUFS", r.stderr)
    if not m or m[-1] == "-inf":
        return None
    return float(m[-1])


def _normalizar(crudo, destino):
    """Escribe en `destino` el mp3 a NORM_LUFS. False si no se pudo (sin ffmpeg, etc.)."""
    exe = _ffmpeg()
    if not exe:
        return False
    try:
        medido = _lufs(exe, crudo)
        if medido is None:
            return False
        ganancia = max(-20.0, min(15.0, NORM_LUFS - medido))
        tmp = f"{destino}.{os.getpid()}.{threading.get_ident()}.tmp.mp3"
        try:
            r = subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y", "-i", crudo, "-af",
                                f"volume={ganancia:.2f}dB,alimiter=limit=0.84:level=false,apad=pad_dur=0.15",
                                "-ac", "1", "-ar", "24000", "-codec:a", "libmp3lame", "-b:a", NORM_BITRATE, tmp],
                               capture_output=True, timeout=60)
            if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
                return False
            os.replace(tmp, destino)
            return True
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    except Exception as e:
        print(f"[tts] normalización falló: {e}", flush=True)
        return False


def _ruta_normalizada(texto, voz):
    return os.path.join(CACHE_DIR, _clave(texto, voz) + "." + NORM_VER + ".mp3")


def _ruta_en_cache(texto, voz):
    """Ruta del mp3 LISTO para servir (normalizado) de (voz, texto) si ya está; None si no."""
    path = _ruta_normalizada(texto, voz)
    return path if os.path.exists(path) and os.path.getsize(path) > 0 else None


# --- Audios importados del .zip que exporta la app (VozZip) -------------------------------------
# La app nombra cada audio con String.hashCode() del texto en hex (Fragmento.nombreArchivo), bajo
# voz/<voz>/.../<hash>.mp3, y guarda la copia YA normalizada que le dio el servidor. Aquí se
# descomprime ese .zip en TTS_IMPORTADOS (por defecto <caché>/importados): cuando piden una frase
# que no está en la caché, se busca ahí por (voz, hash) ANTES de sintetizar y se copia con el nombre
# de la caché. Sirve para migrar de servidor sin volver a pagar las frases que ya tienen los teléfonos.
IMPORTADOS_DIR = os.environ.get("TTS_IMPORTADOS", "").strip() or os.path.join(CACHE_DIR, "importados")
_importados_idx = None
_importados_mtime = None
_importados_hecho = 0.0
_importados_lock = threading.Lock()


def hash_java(texto):
    """Integer.toHexString(texto.hashCode()) de Java (UTF-16, 32 bits sin signo en hex)."""
    h = 0
    datos = texto.encode("utf-16-be")
    for i in range(0, len(datos), 2):
        h = (31 * h + ((datos[i] << 8) | datos[i + 1])) & 0xFFFFFFFF
    return format(h, "x")


def _indice_importados():
    """{(voz en minúsculas, hash): ruta}. Se rehace si cambia la fecha de la carpeta importados o
    cada 10 min (un .zip descomprimido encima no cambia la fecha de la carpeta de arriba)."""
    global _importados_idx, _importados_mtime, _importados_hecho
    try:
        mtime = os.stat(IMPORTADOS_DIR).st_mtime
    except OSError:
        return {}
    with _importados_lock:
        if _importados_idx is None or mtime != _importados_mtime or time.time() - _importados_hecho > 600:
            idx = {}
            base = os.path.join(IMPORTADOS_DIR, "voz")
            for raiz, _dirs, archivos in os.walk(base):
                rel = os.path.relpath(raiz, base)
                if rel == ".":
                    continue
                v = rel.split(os.sep, 1)[0].lower()
                for a in archivos:
                    if a.endswith(".mp3"):
                        idx.setdefault((v, a[:-4].lower()), os.path.join(raiz, a))
            _importados_idx, _importados_mtime, _importados_hecho = idx, mtime, time.time()
        return _importados_idx


def _desde_importados(texto, voz):
    """Si la frase viene en los audios importados, la copia a la caché normalizada y da su ruta."""
    origen = _indice_importados().get(((voz or "").lower(), hash_java(texto)))
    if not origen or not os.path.exists(origen) or os.path.getsize(origen) == 0:
        return None
    destino = _ruta_normalizada(texto, voz)
    tmp = f"{destino}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        shutil.copyfile(origen, tmp)
        os.replace(tmp, destino)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return destino


class VozNuevaApagada(Exception):
    """La frase no está guardada y el panel (/admin/servicio) apagó la síntesis de frases nuevas."""


def _voz_nueva_activa():
    try:
        import admin_servicio
        return admin_servicio.voz_nueva_activa()
    except Exception:
        return True   # sin el panel: como siempre


def _obtener(texto, voz):
    """Ruta del mp3 normalizado de (voz, texto). Si falta: lo toma de los audios importados, o
    normaliza el crudo cacheado o, si tampoco hay crudo, sintetiza UNA vez. Sin ffmpeg, sirve el
    crudo. Lanza la excepción del motor si falla, o VozNuevaApagada si la síntesis está apagada."""
    listo = _ruta_en_cache(texto, voz)
    if listo:
        return listo
    importado = _desde_importados(texto, voz)
    if importado:
        return importado
    crudo_guardado = os.path.join(CACHE_DIR, _clave(texto, voz) + ".mp3")
    if not (os.path.exists(crudo_guardado) and os.path.getsize(crudo_guardado) > 0) and not _voz_nueva_activa():
        raise VozNuevaApagada()
    crudo = _obtener_crudo(texto, voz)
    destino = _ruta_normalizada(texto, voz)
    if not _normalizar(crudo, destino):
        return crudo
    if not GUARDAR_CRUDO:
        try:
            os.remove(crudo)
        except OSError:
            pass
    return destino


def _obtener_crudo(texto, voz):
    """mp3 tal como lo entregó el motor (caché permanente: cada frase se paga UNA vez)."""
    path = os.path.join(CACHE_DIR, _clave(texto, voz) + ".mp3")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    fish_model = FISH_AUDIO_VOICES.get(voz)
    audio = (_sintetizar_fish_audio(texto, fish_model) if fish_model
             else _sintetizar_polly(texto, voz))
    # Temporal ÚNICO por proceso/hilo: con ".tmp" fijo, dos workers sintetizando la misma frase a la
    # vez escribían el mismo archivo y podía quedar un mp3 mezclado/cortado en la caché permanente.
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(audio)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


@tts_bp.route("/api/tts")
def tts():
    texto = (request.args.get("texto") or "").strip()
    voz = (request.args.get("voz") or "Mia").strip()
    if not texto:
        abort(400)
    if len(texto) > 800:
        texto = texto[:800]
    try:
        path = _obtener(texto, voz)
    except VozNuevaApagada:
        # 503 (no 502): la app usa su voz de respaldo de Android, igual que sin servidor.
        return Response("voz nueva apagada", status=503, mimetype="text/plain",
                        headers={"Retry-After": "3600", "Cache-Control": "no-store"})
    except Exception as e:
        motor = "Fish Audio" if FISH_AUDIO_VOICES.get(voz) else "Polly"
        print(f"[tts] {motor} error: {e}", flush=True)
        abort(502)
    with open(path, "rb") as f:
        data = f.read()
    return Response(data, mimetype="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=604800"})


# --- Paquete .zip (descarga manual de una línea) ---------------------------------------------
# Límites: frases por petición y segundos que una petición puede pasar SINTETIZANDO frases nuevas
# (gunicorn corta un worker a los 30 s por default). Las que no alcanzaron a sintetizarse salen en
# "pendientes" del manifiesto y la app las vuelve a pedir en otra petición -- para entonces las
# anteriores ya están en caché y salen al instante.
PAQUETE_MAX_TEXTOS = int(os.environ.get("TTS_PAQUETE_MAX_TEXTOS", "600"))
PAQUETE_SEG_SINTESIS = float(os.environ.get("TTS_PAQUETE_SEG", "18"))


@tts_bp.route("/api/tts/paquete", methods=["POST"])
def tts_paquete():
    """Body JSON {"voz": "Mia", "textos": ["...", ...]}. Responde un .zip con "NNNN.mp3" (NNNN =
    índice del texto en la lista pedida) y "manifest.json" {"voz", "ok": [...], "pendientes": [...],
    "fallidos": [...]} -- índices. Sin compresión (mp3 ya viene comprimido)."""
    datos = request.get_json(silent=True) or {}
    voz = str(datos.get("voz") or "Mia").strip()
    textos = datos.get("textos")
    if not isinstance(textos, list) or not textos:
        return jsonify(error="textos vacío"), 400
    if len(textos) > PAQUETE_MAX_TEXTOS:
        return jsonify(error=f"máximo {PAQUETE_MAX_TEXTOS} textos por petición"), 413

    inicio = time.monotonic()
    ok, pendientes, fallidos = [], [], []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for i, t in enumerate(textos):
            texto = str(t or "").strip()[:800]
            if not texto:
                fallidos.append(i)
                continue
            path = _ruta_en_cache(texto, voz)
            if path is None:
                if time.monotonic() - inicio > PAQUETE_SEG_SINTESIS:
                    pendientes.append(i)     # se pedirá en la siguiente petición
                    continue
                try:
                    path = _obtener(texto, voz)
                except Exception as e:
                    print(f"[tts/paquete] error ({voz}): {e}", flush=True)
                    fallidos.append(i)
                    continue
            z.write(path, "%04d.mp3" % i)
            ok.append(i)
        z.writestr("manifest.json", json.dumps(
            {"voz": voz, "ok": ok, "pendientes": pendientes, "fallidos": fallidos}))
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": "attachment; filename=voz.zip"})
