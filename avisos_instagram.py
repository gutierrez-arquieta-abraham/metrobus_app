"""Avisos de GeoMB desde la cuenta de Instagram del proyecto.

Lo que se publica en Instagram con el hashtag del aviso (INSTAGRAM_HASHTAG, default
#AvisoGeoMB) se manda SOLO a todos los dispositivos:
  - push FCM al tema "actualizaciones" (al que la app se suscribe siempre) con
    tipo "aviso_geomb": notificación con la imagen grande;
  - y queda en /data/avisos_geomb.json para que la app lo muestre como ventana emergente al
    abrirse (una sola vez por aviso), aunque el push no haya llegado.

La cuenta se lee con un feed de rss.app (INSTAGRAM_RSS_URL, en geomb.env). Sin esa variable
el módulo no hace nada. La imagen se descarga UNA vez y se vuelve a codificar como JPEG en
nuestro servidor (/data/imagen_aviso/<sha1>.jpg): la app nunca pide nada a Instagram.

La primera lectura del feed solo marca como vistas las publicaciones que ya existían (no
manda avisos viejos). Estado en data/avisos_geomb.json (fuera de git).
"""
import hashlib
import io
import json
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime


def _env(nombre, defecto=""):
    """Valor de la variable sin comentario al final ("valor  # nota")."""
    return os.environ.get(nombre, defecto).split(" #", 1)[0].strip()


def _int(nombre, defecto):
    try:
        return int(_env(nombre, str(defecto)) or defecto)
    except ValueError:
        return defecto


BASE = os.path.dirname(os.path.abspath(__file__))
AVISOS_FILE = os.environ.get("AVISOS_GEOMB_FILE") or os.path.join(BASE, "data", "avisos_geomb.json")
TEMA = "actualizaciones"
VISTOS_MAX = 500
AVISOS_MAX = 20
_MRSS = "{http://search.yahoo.com/mrss/}"
_lock = threading.Lock()
_img_dir = None
_alertar = None
_hilo = None


def rss_url():
    return _env("INSTAGRAM_RSS_URL")


def hashtag():
    h = _env("INSTAGRAM_HASHTAG", "#AvisoGeoMB") or "#AvisoGeoMB"
    return h if h.startswith("#") else "#" + h


def vigencia_s():
    return _int("INSTAGRAM_VIGENCIA_H", 72) * 3600


# ---------------------------------------------------------------- estado
def _cargar():
    try:
        with open(AVISOS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("vistos", [])
            d.setdefault("avisos", [])
            return d
    except (OSError, ValueError):
        pass
    return {"vistos": [], "avisos": [], "iniciado": False}


def _guardar(d):
    os.makedirs(os.path.dirname(AVISOS_FILE), exist_ok=True)
    d["vistos"] = d["vistos"][-VISTOS_MAX:]
    d["avisos"] = d["avisos"][:AVISOS_MAX]
    tmp = AVISOS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, AVISOS_FILE)


# ---------------------------------------------------------------- lectura del feed
def _sin_acentos(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def _texto_plano(html):
    t = re.sub(r"<br\s*/?>", "\n", html or "", flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    import html as _h
    return _h.unescape(t).replace("\r", "").strip()


def tiene_hashtag(texto, etiqueta=None):
    etiqueta = _sin_acentos(etiqueta or hashtag())
    return re.search(re.escape(etiqueta) + r"(?![\w])", _sin_acentos(texto or "")) is not None


def _imagen_de(item, descripcion_html):
    for mc in item.iter(_MRSS + "content"):
        if (mc.get("medium") or "image") == "image" and (mc.get("url") or "").startswith("https://"):
            return mc.get("url").strip()
    enc = item.find("enclosure")
    if enc is not None and (enc.get("type") or "").startswith("image/") and (enc.get("url") or "").startswith("https://"):
        return enc.get("url").strip()
    m = re.search(r'<img[^>]+src="(https://[^"]+)"', descripcion_html or "")
    return m.group(1) if m else None


def titulo_y_texto(caption):
    """Primera línea (sin hashtags) = título; el resto = texto. Se quitan TODOS los hashtags."""
    limpio = re.sub(r"(?<![\w])#[\w\u00C0-\u024F]+", "", caption or "")
    lineas = [re.sub(r"[ \t]+", " ", l).strip() for l in limpio.split("\n")]
    lineas = [l for l in lineas if l]
    if not lineas:
        return "Aviso de GeoMB", ""
    if len(lineas[0]) <= 80:
        titulo, resto = lineas[0], lineas[1:]
    else:                         # la primera línea es ya el mensaje: va completa en el texto
        titulo, resto = "Aviso de GeoMB", lineas
    texto = "\n".join(resto)
    if len(texto) > 600:
        texto = texto[:597].rstrip() + "…"
    return titulo, texto


def leer_feed(xml_bytes):
    """Publicaciones del feed: [{guid, caption, imagen, publicado, link}]."""
    raiz = ET.fromstring(xml_bytes)
    posts = []
    for it in raiz.iter("item"):
        desc_html = it.findtext("description") or ""
        titulo = it.findtext("title") or ""
        # rss.app pone en <title> el texto recortado ("…") y en <description> el completo.
        caption = _texto_plano(desc_html) or _texto_plano(titulo)
        guid = (it.findtext("guid") or it.findtext("link") or "").strip() \
            or hashlib.sha1(caption.encode()).hexdigest()
        pub = None
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate") or "").timestamp()
        except (TypeError, ValueError):
            pass
        posts.append({"guid": guid, "caption": caption, "imagen": _imagen_de(it, desc_html),
                      "publicado": pub, "link": (it.findtext("link") or "").strip()})
    return posts


# ---------------------------------------------------------------- imagen
def guardar_imagen(url, destino=None):
    """Descarga la imagen (hasta 8 MB), la vuelve a codificar como JPEG (máx. 1440 px) y devuelve
    /data/imagen_aviso/<sha1>.jpg, o None."""
    destino = destino or _img_dir
    if not url or not destino:
        return None
    nombre = hashlib.sha1(url.split("?", 1)[0].encode()).hexdigest() + ".jpg"
    ruta = os.path.join(destino, nombre)
    if not os.path.exists(ruta):
        try:
            import requests
            from PIL import Image
            r = requests.get(url, timeout=20, stream=True)
            r.raise_for_status()
            if not (r.headers.get("Content-Type") or "image/").startswith("image/"):
                return None
            datos = r.raw.read(8 * 1024 * 1024 + 1, decode_content=True)
            if len(datos) > 8 * 1024 * 1024:
                return None
            img = Image.open(io.BytesIO(datos))
            img = img.convert("RGB")
            img.thumbnail((1440, 1440))
            os.makedirs(destino, exist_ok=True)
            img.save(ruta + ".tmp", "JPEG", quality=88)
            os.replace(ruta + ".tmp", ruta)
        except Exception as e:
            print(f"[avisos_instagram] imagen: {e}", flush=True)
            return None
    return "/data/imagen_aviso/" + nombre


# ---------------------------------------------------------------- envío
def enviar_fcm(aviso, dry_run=False):
    from push_metrobus import _init
    from firebase_admin import messaging
    _init()
    return messaging.send(messaging.Message(
        topic=TEMA,
        data={"tipo": "aviso_geomb", "id": aviso["id"], "titulo": aviso["titulo"],
              "texto": aviso["texto"], "imagen": aviso.get("imagen") or ""},
        android=messaging.AndroidConfig(priority="high"),
    ), dry_run=dry_run)


def procesar(xml_bytes, ahora=None, enviar=None, bajar_imagen=None):
    """Lee el feed y manda los avisos nuevos con el hashtag. Devuelve la lista de avisos enviados."""
    ahora = time.time() if ahora is None else ahora
    enviar = enviar or enviar_fcm
    bajar_imagen = bajar_imagen or guardar_imagen
    posts = leer_feed(xml_bytes)
    with _lock:
        d = _cargar()
        vistos = set(d["vistos"])
        nuevos = [p for p in posts if p["guid"] not in vistos]
        if not d.get("iniciado"):
            # Primera lectura: lo que ya estaba publicado no se manda.
            d["vistos"].extend(p["guid"] for p in nuevos)
            d["iniciado"] = True
            _guardar(d)
            return []
        d["vistos"].extend(p["guid"] for p in nuevos)
        _guardar(d)
    enviados = []
    for p in reversed(nuevos):    # el feed viene del más nuevo al más viejo
        if not tiene_hashtag(p["caption"]):
            continue
        if p["publicado"] and ahora - p["publicado"] > vigencia_s():
            continue              # publicación vieja que el feed apenas trajo
        titulo, texto = titulo_y_texto(p["caption"])
        aviso = {"id": hashlib.sha1(p["guid"].encode()).hexdigest()[:16], "titulo": titulo,
                 "texto": texto, "imagen": bajar_imagen(p["imagen"]) or "",
                 "publicado": int(p["publicado"] or ahora), "vence": int(ahora + vigencia_s()),
                 "link": p["link"]}
        try:
            aviso["fcm"] = enviar(aviso)
            aviso["resultado"] = "enviado"
        except Exception as e:
            aviso["resultado"] = "error"
            aviso["error"] = str(e)[:200]
            print(f"[avisos_instagram] error al enviar: {e}", flush=True)
            if _alertar:
                try:
                    _alertar("Aviso de Instagram sin enviar", f"{titulo}: {e}")
                except Exception:
                    pass
        with _lock:
            d = _cargar()
            d["avisos"].insert(0, aviso)
            _guardar(d)
        enviados.append(aviso)
        print(f"[avisos_instagram] aviso {aviso['resultado']}: {titulo}", flush=True)
    return enviados


def vigentes(ahora=None):
    """Avisos para la ventana emergente de la app (los que no han vencido)."""
    ahora = time.time() if ahora is None else ahora
    d = _cargar()
    return [{k: a.get(k, "") for k in ("id", "titulo", "texto", "imagen", "publicado", "vence")}
            for a in d["avisos"] if a.get("resultado") == "enviado" and a.get("vence", 0) > ahora]


# ---------------------------------------------------------------- hilo
def revisar_una_vez():
    url = rss_url()
    if not url:
        return []
    import requests
    r = requests.get(url, timeout=20, headers={"User-Agent": "GeoMB/1.0"})
    r.raise_for_status()
    return procesar(r.content)


def registrar(img_dir, alertar_fn=None):
    global _img_dir, _alertar
    _img_dir = img_dir
    _alertar = alertar_fn


def iniciar():
    global _hilo
    if _hilo is not None or not rss_url():
        return
    cada = max(60, _int("INSTAGRAM_CADA_S", 60))

    def bucle():
        time.sleep(30)
        while True:
            try:
                revisar_una_vez()
            except Exception as e:
                print(f"[avisos_instagram] {e}", flush=True)
            time.sleep(cada)

    _hilo = threading.Thread(target=bucle, name="avisos_instagram", daemon=True)
    _hilo.start()
    print(f"[avisos_instagram] leyendo Instagram cada {cada} s (hashtag {hashtag()})", flush=True)
