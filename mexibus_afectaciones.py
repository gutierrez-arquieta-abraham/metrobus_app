# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : mexibus_afectaciones.py   (servicio mexibus-afectaciones)
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
#
# DESCRIPCIÓN:
#
# Sondea los feeds RSS de "Mexibús Informa" (SITRAMYTEM), INTERPRETA cada
# publicación (qué línea, estado, lugar, circuito) y:
#   - la empuja por FCM (topic "afectaciones") en el formato que consume la app;
#   - escribe el estado actual del panel (afectaciones_mexibus.json).
#
# Regla clave: un post con "#ampliación" + línea 3 ⇒ L3A (113). Caduca los
# avisos por TTL y con tope a las 23:59 CDMX. Corre en bucle (poll cada 60 s).
# ============================================================
"""
mexibus_afectaciones.py  —  backend GeoMB (FastAPI / EC2)
---------------------------------------------------------
Sondea la página oficial de SITRAMYTEM en Facebook, interpreta las
publicaciones de afectaciones del Mexibús y las empuja por Firebase Cloud
Messaging (topic "afectaciones") en EXACTAMENTE el formato que consume la app
Android (MensajesService.notificarAfectacion):

    data = {
        "tipo":   "afectacion",     # opcional; la app usa afectacion por defecto
        "linea":  "102",            # código de línea de la app (ver LINEA_COD)
        "estado": "Sin servicio",   # razón general (contiene 'restablec' = restablecido)
        "lugar":  "Tultitlán",      # zona/estación afectada (puede ir vacío)
        "info":   "debido al alto nivel de agua..."  # detalle visible
    }

La app arma el texto visible como:  "Línea N · {lugar}\n{info}"  y deduplica por
"linea|estado|lugar" (el 'estado' NO se muestra: sirve para dedup y para detectar
'restablecido'). Por eso el detalle legible va en 'info'.

Facebook: leer posts de una página que NO administras requiere "Page Public
Content Access" (revisión de app) o un token de página con permisos. Si no lo
tienes, deja `fetch_posts` como punto de inyección: aliméntalo con textos de
posts desde cualquier fuente — el parser y el envío FCM funcionan igual.

Fuentes (env AFECT_SOURCE):
  · "rss"       → lee RSS_URL (p. ej. RSS.app de la cuenta de X/FB). Recomendado: sin claves ni review.
  · "x"         → API de X v2 con X_BEARER (resuelve @X_USER y usa since_id para pagar solo lo nuevo).
  · "facebook"  → Graph API (requiere Page Public Content Access; poco viable si no administras la página).
  · webhook     → además, un endpoint FastAPI POST /webhook/afectacion para que Zapier/Make/IFTTT te
                  manden el texto del post (lo más "en vivo", sin polling ni costo de lectura).

Deps:  pip install requests firebase-admin          # + fastapi uvicorn  (solo para el webhook)
Uso:   python mexibus_afectaciones.py --test         # prueba el parser (sin red)
       python mexibus_afectaciones.py --once         # un sondeo y salir
       python mexibus_afectaciones.py                # loop continuo (usa AFECT_SOURCE)
       python mexibus_afectaciones.py --serve        # levanta el webhook (o: uvicorn mexibus_afectaciones:app)
"""

import os, re, json, time, unicodedata, enum
from datetime import datetime, timezone
from typing import NamedTuple, Optional

def _int_env(nombre, defecto):
    """int() tolerante: ignora comentarios en línea/espacios (systemd no los limpia)."""
    v = os.getenv(nombre, str(defecto)).split("#", 1)[0].strip()
    try: return int(v)
    except ValueError: return int(defecto)

# ------------------------------------------------------------------------ CONFIG (env)
# Fuente de posts: "rss" (recomendado), "x" (API de X) o "facebook" (Graph API).
AFECT_SOURCE     = os.getenv("AFECT_SOURCE", "rss").lower()
# RSS (p. ej. RSS.app de la cuenta de X/FB de SITRAMYTEM):
RSS_URL          = os.getenv("RSS_URL", "")
# Línea por defecto de cada feed en RSS_URL (mismo orden, separado por comas; vacío = sin
# default, el texto decide). Las cuentas/páginas POR LÍNEA (@MexibusL2, @Mexibuslll, @MexiBus_4,
# "Alerta de Tránsito Mexibús L1 Page") casi nunca repiten "Mexibús"/"línea N" en sus posts —el
# canal mismo YA ES la confirmación de esa línea— así que sin este default esos posts se
# descartaban en silencio (nunca pasaban el filtro de palabras clave de parse_post). Los feeds
# GENÉRICOS (MexibusInforma, Mexicable: cubren varias líneas) se dejan vacíos aquí a propósito,
# para seguir detectando la línea solo por el texto.
RSS_URL_LINEAS   = os.getenv("RSS_URL_LINEAS", "")
# X (Twitter) API v2:
X_BEARER         = os.getenv("X_BEARER", "")
X_USER           = os.getenv("X_USER", "sitramytem")
# Facebook Graph API (solo si tienes Page Public Content Access):
FB_PAGE_ID       = os.getenv("FB_PAGE_ID", "sitramytem")
FB_TOKEN         = os.getenv("FB_PAGE_TOKEN", "")
FB_API_VER       = os.getenv("FB_API_VERSION", "v21.0")
# FCM / estado:
FCM_TOPIC        = os.getenv("FCM_TOPIC", "afectaciones")
GOOGLE_CREDS     = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
ESTADO_PATH      = os.getenv("MXB_AFECT_STATE", "/tmp/mxb_afect_state.json")
CONTENIDO_PATH   = os.getenv("MXB_CONTENIDO_STATE", "/tmp/mxb_contenido_state.json")   # dedup por línea+estado+lugar
XCACHE_PATH      = os.getenv("MXB_XCACHE", "/tmp/mxb_x_cache.json")   # since_id + user_id de X
POLL_SECONDS     = _int_env("MXB_AFECT_POLL", 60)
MAX_POST_AGE_MIN = _int_env("MXB_AFECT_MAX_AGE", 90)
DRY_RUN          = os.getenv("MXB_AFECT_DRYRUN", "0").split("#", 1)[0].strip() == "1"
# Estado actual (para el panel de la app): JSON que sirve tu FastAPI en /data/.
AFECT_MXB_OUT    = os.getenv("AFECT_MXB_OUT", "").split("#", 1)[0].strip()
# Feeds RSS de METROBÚS (p. ej. la página de Facebook, separados por coma). De ahí solo se toman
# avisos INFORMATIVOS (horarios, extensiones, modificaciones programadas): las afectaciones en
# vivo de Metrobús ya las da push_metrobus (estado oficial), así no se duplican.
RSS_URL_METROBUS = os.getenv("RSS_URL_METROBUS", "").split("#", 1)[0].strip()
# Imágenes de los avisos (las ligas de Facebook caducan): se guardan aquí y se sirven en
# /data/imagen_aviso/<sha1>.jpg (app.py). Por defecto junto a AFECT_MXB_OUT.
AFECT_IMG_DIR    = os.getenv("AFECT_IMG_DIR", "").split("#", 1)[0].strip() or (
    os.path.join(os.path.dirname(AFECT_MXB_OUT), "imagenes_avisos") if AFECT_MXB_OUT else "")
MXB_ESTADO_TTL   = _int_env("MXB_ESTADO_TTL", 420)   # min. que dura un aviso sin novedad (def. 7 h; usa 300–540 = 5–9 h)

# ---------------------------------------------------------------- normalización de texto
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", s).strip()

# --------------------------------------------------- detección de líneas → código de app
# Códigos de la app (GtfsRepository): Mexibús 101-104, ramales 111-113, Mexicable 201-202.
# Tolerante a "línea" mal escrita (linia/lnea/line) y a formas cortas ("L1", "MexibúsL1",
# "mexibus l1"), SIN falsos positivos (exige 'mexibus'+L pegado, o un límite de palabra antes
# del L/linea). Orden: ramales/alias ANTES que troncales para que "1a" no caiga en "1".
# ------------------------------------------------------------
# PARTE "REBUSCADA": detectar la LÍNEA con expresiones regulares
# ------------------------------------------------------------
# Los posts escriben la línea de mil formas: "Línea 4", "L4", "MexibúsLínea4",
# "linea4", con o sin acento, pegado o separado. _pat(n) arma una regex que
# atrapa todas esas variantes para el número n. Los "límites de palabra" (\b)
# evitan FALSOS POSITIVOS: p. ej. "...a la altura de la calle 1 a..." NO debe
# leerse como el ramal "1a"; por eso el ramal exige la "a" PEGADA (1a) y los
# troncales un límite de palabra alrededor del número.
_LW = r"(?:linea|linia|lnea|line|l)"   # "línea" y variantes + "L"
def _pat(n, ramal=False):
    suf = r"a\b" if ramal else r"\b"   # ramal: "1a" pegado (no "1 a", que es "…1 a la altura…")
    # pegado a "mexibus" (mexibuslinea4 / mexibusl1)  ó  con límite de palabra antes (linea 4 / l1)
    return (r"(?:mexibus\s*" + _LW + r"\s*" + str(n) + suf
            + r"|\b" + _LW + r"\s*" + str(n) + suf + r")")

# ------------------------------------------------------------------- LineaId (sistema+variante)
# Encapsula la convención numérica de GeoMB (ver CLAUDE.md: Metrobús 1-7, Mexibús 10X
# ordinario/11X ramal/12X exprés, Mexicable 20X) en UN solo lugar -- antes el entero "111",
# "201", etc. se escribía a mano en cada tupla de LINEA_COD, repitiendo la aritmética. El
# entero (.codigo) SIGUE siendo el único formato de cable (JSON/FCM/RSS_URL_LINEAS); esto es
# solo la capa de lectura/escritura de ese entero -- nada cambia en el payload.
class Sistema(enum.Enum):
    METROBUS = "metrobus"
    MEXIBUS = "mexibus"
    MEXICABLE = "mexicable"

class Variante(enum.Enum):
    ORDINARIO = "ordinario"
    RAMAL = "ramal"
    EXPRES = "expres"

class LineaId(NamedTuple):
    sistema: Sistema
    numero: int
    variante: Variante = Variante.ORDINARIO

    @property
    def codigo(self) -> int:
        if self.sistema is Sistema.METROBUS:
            return self.numero
        base = 100 if self.sistema is Sistema.MEXIBUS else 200
        if self.variante is Variante.RAMAL:  base += 10
        elif self.variante is Variante.EXPRES: base += 20
        return base + self.numero

    @property
    def etiqueta(self) -> str:
        if self.sistema is Sistema.MEXICABLE:
            return f"MXC L{self.numero}"
        suf = "A" if self.variante is Variante.RAMAL else (" Exprés" if self.variante is Variante.EXPRES else "")
        return f"L{self.numero}{suf}"

_L1A = LineaId(Sistema.MEXIBUS, 1, Variante.RAMAL)
_L2A = LineaId(Sistema.MEXIBUS, 2, Variante.RAMAL)
_L3A = LineaId(Sistema.MEXIBUS, 3, Variante.RAMAL)
_MXB1, _MXB2, _MXB3, _MXB4 = (LineaId(Sistema.MEXIBUS, n) for n in (1, 2, 3, 4))
_MXC1 = LineaId(Sistema.MEXICABLE, 1)
_MXC2 = LineaId(Sistema.MEXICABLE, 2)

LINEA_COD = [
    (r"aifa|afia|aeropuerto|felipe angeles|terminal de pasajeros", _L1A.codigo, _L1A.etiqueta),
    (_pat(1, ramal=True),                                     _L1A.codigo, _L1A.etiqueta),
    (r"servicio\s*electric\w*|servicioelectric\w*",          _L2A.codigo, _L2A.etiqueta),   # L2A = "Servicio Eléctrico" (tolera "electrici", etc.)
    (_pat(2, ramal=True),                                     _L2A.codigo, _L2A.etiqueta),
    (_pat(3, ramal=True),                                     _L3A.codigo, _L3A.etiqueta),   # (normalmente la etiquetan como L3)
    (r"mexicable\s*" + _LW + r"\s*1|linea roja",             _MXC1.codigo, _MXC1.etiqueta),
    (r"mexicable\s*" + _LW + r"\s*2",                        _MXC2.codigo, _MXC2.etiqueta),
    (_pat(1),                                                 _MXB1.codigo, _MXB1.etiqueta),
    (_pat(2),                                                 _MXB2.codigo, _MXB2.etiqueta),
    (_pat(3),                                                 _MXB3.codigo, _MXB3.etiqueta),
    (_pat(4),                                                 _MXB4.codigo, _MXB4.etiqueta),
]
# código -> etiqueta (para el default por feed de RSS_URL_LINEAS, cuando el texto no la trae).
_ETIQUETAS_COD = {cod: lab for _, cod, lab in LINEA_COD}
# etiqueta (normalizada, sin acentos/mayúsculas) -> código -- para poder escribir RSS_URL_LINEAS
# con la etiqueta real ("L4", "3A", "MXC L1") en vez de tener que saber el entero interno.
_COD_POR_ETIQUETA = {_norm(lab): cod for cod, lab in _ETIQUETAS_COD.items()}

# Palabras de incidente: sin alguna, un post que solo cae en "Afectación en el servicio" es promoción.
_INCIDENTE = (r"bloque|accident|manifest|percance|falla|cierre|cerrad|obra|trabajo|inundac|encharc|charco"
              r"|choque|incend|mantenimiento|evento|arbol|ruta alterna|desvi|lluvia|marcha|caravana"
              r"|contingencia|interrump|afectac|obstru|invade|descompu|averi|horario")

# Avisos de EXTENSIÓN de servicio / horario especial (p. ej. fin de año, conciertos, partidos): no
# son afectaciones. Salen como estado INFORMATIVO (no cierran ni bloquean nada en la app) y no
# tapan una afectación real de la misma línea. Antes caían en "Afectación en el servicio" (por la
# palabra "horario") y, si decían "cierre" o "se cierra", hasta en "Sin servicio" -> la app cerraba
# la línea entera; y "ampliación del horario" en L3 se mandaba a la L3A.
_EXTENSION = (r"horario\s+extendido|servicio\s+extendido|extension\s+(?:del?\s+)?(?:horario|servicio)"
              r"|(?:se\s+)?(?:extiende|extendera|extenderemos|extendemos|amplia|ampliara|ampliamos|ampliaremos)"
              r"\s+(?:el\s+|su\s+|nuestro\s+)?(?:horario|servicio)"
              r"|ampliacion\s+(?:del?\s+)?horario|horario\s+ampliado|servicio\s+ampliado")
_HORARIO_ESPECIAL = r"horario\s+especial"
_HORARIO_REDUCIDO = r"horario\s+reducido|(?:reduce|reducimos|reduciremos)\s+(?:el\s+|su\s+|nuestro\s+)?horario"
# "Te compartimos los horarios de servicio para el 31 de diciembre…" (los horarios vienen en la
# imagen): solo si el texto no trae ningún incidente (ver estado_de, va al final).
_HORARIOS_DE_SERVICIO = r"horarios?\s+de\s+servicio|conoce\s+(?:los|el)\s+horarios?"
# "El jueves 31 de diciembre el servicio de línea 7 tendrá modificaciones por eventos programados"
_MODIFICACIONES = (r"(?:tendra|tendran|habra|presentara|presentaran)\s+modificacion"
                   r"|modificaciones\s+(?:en\s+el\s+servicio|al\s+servicio|por\s+eventos?)|servicio\s+modificado")
ESTADOS_INFORMATIVOS = ("Horario extendido", "Horario especial", "Horario reducido", "Modificaciones programadas")
LINEAS_METROBUS = {n: f"L{n}" for n in range(1, 8)}
# Todas las líneas de cada sistema (para avisos generales sin línea: "#Mexibús y #Mexicable").
LINEAS_MEXIBUS = {101: "L1", 102: "L2", 103: "L3", 104: "L4", 111: "L1A", 112: "L2A", 113: "L3A"}
LINEAS_MEXICABLE = {201: "MXC L1", 202: "MXC L2"}
_MESES = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
          "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}


def es_informativo(estado: str) -> bool:
    return estado in ESTADOS_INFORMATIVOS


def lineas_en_texto(tn: str):
    enc = {}
    for rx, cod, lab in LINEA_COD:
        if re.search(rx, tn):
            enc.setdefault(cod, lab)
    # "#Mexicable L1" es la línea 1 de Mexicable, no Mexibús L1: si el texto no dice "mexibus",
    # quita la troncal de Mexibús del mismo número que se coló por el patrón corto "l1"/"linea 1".
    if "mexibus" not in tn:
        for n in (1, 2):
            if 200 + n in enc: enc.pop(100 + n, None)
    # "Servicio Eléctrico" = L2A: su "#MexibusLinea2" es solo el corredor troncal → deja L2A, quita L2.
    if re.search(r"servicio\s*electric|servicioelectric", tn) and 112 in enc:
        enc.pop(102, None)
    # AIFA/Terminal de Pasajeros = L1A: su "#MexibusLinea1" es solo el corredor troncal → deja L1A,
    # quita L1 (evita que, p. ej., "Loma Bonita" -estación exclusiva de L1A- salga también en L1).
    if re.search(r"aifa|afia|aeropuerto|felipe angeles|terminal de pasajeros", tn) and 111 in enc:
        enc.pop(101, None)
    # "Ampliación" de L3 = ramal L3A: sus posts la etiquetan "#MexibusLinea3" (troncal) + "#ampliación"
    # (sin el "3a" pegado). Si aparece "ampliacion" junto a L3, es la L3A → deja L3A y quita L3.
    # (no la "ampliación del horario": eso es extensión de servicio, no el ramal)
    if re.search(r"ampliacion(?!\s+(?:del?\s+)?horario)", tn) and 103 in enc:
        enc[113] = "L3A"
        enc.pop(103, None)
    return enc

# ----------------------------------------------------------------- estado (razón general)
def estado_de(tn: str) -> str:
    if re.search(_EXTENSION, tn):
        return "Horario extendido"      # informativo: va antes que "cierre"/"se cierra"
    if re.search(_HORARIO_REDUCIDO, tn):
        return "Horario reducido"
    if re.search(_HORARIO_ESPECIAL, tn):
        return "Horario especial"
    if re.search(r"restablec|reanud|normaliz|opera con normalidad|se libera el paso|libera la circulacion|circulacion liberada", tn):
        return "Servicio restablecido"
    # "se realizan circuitos" (plural) también: antes solo casaba "circuito" en singular y el aviso
    # real de L3 Palacio Municipal (11-dic-2026) salía como "Afectación en el servicio" genérica.
    # Se excluye la vialidad "Circuito Exterior Mexiquense" (misma regla que la app).
    if re.search(r"realiza circuito|se realiza circuito|\bcircuitos?\b(?!\s+exterior\s+mexiquense)", tn):
        return "Servicio parcial"   # el circuito manda sobre 'suspende': la línea corre parcial
    if re.search(r"suspend|sin servicio|cierre total|se cierra", tn):
        return "Sin servicio"
    if re.search(r"retras|avance lento|servicio lento|marcha lenta|demora|\blento\b", tn):
        return "Retraso en el servicio"
    if re.search(r"omite acople|pasa de largo|sin parada|no se detiene", tn):
        return "Paso de largo"     # estación suelta que no se atiende (la línea sigue)
    # "no se tiene servicio en estación X" NO contiene "sin servicio" (es "no ... tiene", no "sin"),
    # así que no caía en el check de arriba y se iba al genérico "Afectación en el servicio" aunque
    # el texto sea bien específico: estaciones puntuales sin servicio (la línea sigue en el resto).
    if re.search(r"estacion(es)? cerrad|cerrad|no (?:hay|se tiene) servicio en", tn):
        return "Estación cerrada"
    if re.search(_MODIFICACIONES, tn):
        return "Modificaciones programadas"
    if re.search(_HORARIOS_DE_SERVICIO, tn):
        return "Horario especial"       # horarios publicados (p. ej. en la imagen del post)
    return "Afectación en el servicio"


def vigencia_informativo(texto: str, publicado):
    """Epoch hasta el que vale un aviso de horario. Estos avisos se publican DÍAS ANTES ("este
    próximo jueves #31deDiciembre y viernes #1deEnero…"): vale hasta las 04:00 del día siguiente
    a la ÚLTIMA fecha que mencione (la extensión pasa la medianoche), con tope de 14 días. Sin
    fechas: 12 h desde la publicación, y a lo más las 04:00 del día siguiente."""
    from datetime import timedelta
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Mexico_City")
    except Exception:
        tz = timezone(timedelta(hours=-6))
    pub = publicado.astimezone(tz)
    tn = _norm(texto).replace("#", " ")
    # "31 de diciembre", "31dediciembre", "1 de enero"; y "jueves 24 y viernes 25 de diciembre"
    # (el día suelto toma el mes que le sigue).
    mes_rx = "|".join(_MESES)
    # Si alguna fecha trae día de la semana, solo cuentan esas: en "lunes #17deNoviembre …
    # #20deNoviembre" el 20 es el nombre de la fiesta, no un día de servicio.
    fechas = []
    for m in re.finditer(r"(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo)\s*(\d{1,2})(?!\d)", tn):
        sig = re.search(r"(" + mes_rx + r")\b", tn[m.end():])
        fechas.append((int(m.group(1)), _MESES[sig.group(1)] if sig else pub.month))
    if not fechas:
        for m in re.finditer(r"(?<!\d)(\d{1,2})\s*(?:de\s*)?(" + mes_rx + r")\b", tn):
            fechas.append((int(m.group(1)), _MESES[m.group(2)]))
    fin = None
    for dia, mes in fechas:
        anio = pub.year + (1 if mes < pub.month - 6 else 0)    # dic -> ene del año siguiente
        try:
            d = datetime(anio, mes, dia, 23, 59, tzinfo=tz)
        except ValueError:
            continue
        if d < pub - timedelta(days=1) or d > pub + timedelta(days=14):
            continue      # fecha pasada o absurda: no cuenta
        fin = d if fin is None or d > fin else fin
    if fin is None:
        return min(publicado.timestamp() + 12 * 3600, _fin_del_dia_local(publicado.timestamp()) + 4 * 3600 + 60)
    return fin.timestamp() + 4 * 3600 + 60

# ------------------------------------------------------------------- lugar (zona/estación)
# Antes el corte era solo por [,.;\n] con un tope duro de 35 caracteres: si la coma quedaba más
# lejos que eso (p. ej. "a la altura de la Estación Laureles y Clínica 93 POR TRABAJOS DE
# reencarpetamiento, ...") el lugar salía cortado a la mitad de una palabra ("...93 po"). Ahora
# la captura es perezosa y también se detiene en conectores comunes ("por", "debido a", etc.)
# aunque la coma esté lejos, y se le quita el artículo inicial ("la Estación..." -> "Estación...").
# El tope de repetición (antes 35) sigue siendo necesario para no correr sin límite si nunca aparece
# un conector/puntuación, pero 35 es MUY corto para "estación X y estación Y" (dos nombres juntados
# por "y", común en estos avisos): con el tope tan bajo, el lookahead nunca llegaba a cumplirse
# dentro del límite y el regex fallaba entero, dejando 'lugar' vacío. Se sube a 70.
_LUGAR_FIN = r"(?:[,.;\n]|\s+(?:por|debido|ya que|mientras|hasta|se\s)\b)"

def lugar_de(texto: str) -> str:
    for rx in [r"a la altura de ([A-Za-zÁÉÍÓÚÑáéíóúñ0-9][\wáéíóúñ.\- ]{2,70}?)(?=" + _LUGAR_FIN + r"|$)",
               r"zona de ([A-ZÁÉÍÓÚÑ][\wáéíóúñ.\- ]{2,70}?)(?=" + _LUGAR_FIN + r"|$)",
               r"estaci[oó]n(?:es)? ([A-ZÁÉÍÓÚÑ][\wáéíóúñ.\- ]{2,70}?)(?=" + _LUGAR_FIN + r"|$)",
               # vialidad: "… en av. Arca de Noé, …" (árbol caído en L3A, 10-dic-2026)
               r"\ben ((?:[Aa]v\.?|[Aa]venida|[Cc]alz\.?|[Cc]alzada|[Bb]lvd\.?|[Bb]ulevar|[Cc]alle) [A-ZÁÉÍÓÚÑ][\wáéíóúñ.\- ]{2,60}?)(?=" + _LUGAR_FIN + r"|$)"]:
        m = re.search(rx, texto)
        if m:
            # el punto de una abreviatura de vialidad ("av.", "calz.", "blvd.") no corta el lugar
            lugar = re.split(r"[,;\n]|(?<![Aa]v)(?<!alz)(?<!lvd)\.", m.group(1))[0].strip()
            # "a la altura de la estación Nuevo Laredo" -> "Nuevo Laredo" (si no, el lugar no casa con
            # ninguna estación real y la app no puede marcarla ni mostrar su pictograma).
            return re.sub(r"(?i)^(?:la|las)?\s*estaci[oó]n(?:es)?\s+(?:de\s+)?", "", lugar).strip()
    return ""

# ------------------------------------------------------------------- info (detalle limpio)
def info_de(texto: str) -> str:
    t = re.sub(r"#\w+", "", texto)                     # quita hashtags
    # quita la hora con la que abre el post ("2:32 p.m.  , debido al intenso tráfico..." -> "debido...")
    t = re.sub(r"(?i)^\s*\d{1,2}:\d{2}\s*(?:[ap]\.?\s*m\.?|hrs?\.?)?\s*[,.\-]?\s*", "", t)
    t = re.sub(r"[⚠️]", "", t)               # quita ⚠ / variation selector
    t = re.sub(r"(?i)tome sus precauciones|ver menos|ver mas", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", " · ", t.strip())          # multilínea → " · " (p. ej. tramos de circuito)
    t = t.strip(" ·,.-")                                # limpia comas/puntos/bullets colados de los hashtags
    t = re.sub(r"^(y|e)\s+", "", t, flags=re.I)         # quita conjunción inicial ("y debido...")
    return t.strip(" ·,.-")

# ------------------------------------------------------- tramos del circuito ("A - B")
def segmentos_circuito(texto: str):
    """Pares [terminal, estacion] de los tramos que SÍ operan cuando hay circuito."""
    if "circuito" not in _norm(texto):
        return []
    segs = []
    for ln in texto.split("\n"):
        ln = ln.strip(" .")
        if not ln or ln.startswith("#") or "circuito" in ln.lower():
            continue
        # Quita emojis/viñetas al inicio ("🚍 Chimalhuacán - Sor Juana"): sin esto el tramo no casaba
        # y la app no sabía qué parte de la línea sí opera (misma regla que la app).
        ln = re.sub(r"^[^A-Za-zÁÉÍÓÚÑáéíóúñ0-9]+", "", ln)
        m = re.match(r"^([A-Za-zÁÉÍÓÚÑáéíóúñ0-9.\s]{3,32}?)\s+-\s+([A-Za-zÁÉÍÓÚÑáéíóúñ0-9.\s]{3,32}?)$", ln)
        if m:
            segs.append([m.group(1).strip(), m.group(2).strip()])
    return segs

# --------------------------------------------------------------------- parser de un post
def parse_post_metrobus(texto: str, imagen=None):
    """Post de un feed de METROBÚS: solo avisos informativos (ver RSS_URL_METROBUS)."""
    tn = _norm(texto)
    estado = estado_de(tn)
    if not es_informativo(estado):
        return []
    lineas = {int(n): f"L{n}" for n in re.findall(r"\b(?:linea|lineas|l)\s*([1-7])\b", tn)}
    # "líneas 1, 2 y 7"
    for grupo in re.findall(r"\blineas?\s+((?:[1-7]\s*(?:,|y|e)\s*)+[1-7])\b", tn):
        lineas.update({int(n): f"L{n}" for n in re.findall(r"[1-7]", grupo)})
    general = not lineas
    if general:
        lineas = dict(LINEAS_METROBUS)      # "horarios de servicio de Metrobús": todas
    out = [{"tipo": "afectacion", "linea": str(cod), "etiqueta": lab, "estado": estado,
            "lugar": lugar_de(texto), "info": info_de(texto), "circuito": []}
           for cod, lab in sorted(lineas.items())]
    for a in out:
        if general:
            a["general"] = True
        if imagen:
            a["imagen"] = imagen
    return out


def parse_post(texto: str, linea_feed=None, imagen=None, sistema=None):
    if sistema == "metrobus":
        return parse_post_metrobus(texto, imagen)
    """linea_feed: código de línea por defecto del feed de origen (ver RSS_URL_LINEAS), o None
    para feeds genéricos. Con default, un post sin ninguna mención textual de Mexibús/línea
    (normal en las cuentas por línea) NO se descarta: se asume esa línea."""
    tn = _norm(texto)
    # "Tránsito cordial" (feed de L1): reporte de estación SIN problema → nada que avisar (igual que la app).
    if re.search(r"transito cordial|trafico cordial|sin incidentes|circulacion normal", tn):
        return []
    if linea_feed is None and not any(k in tn for k in ("mexibus", "mexicable", "aifa", "afia",
                                                         "servicio electrico", "servicioelectrico")):
        return []
    lineas = lineas_en_texto(tn)
    estado = estado_de(tn)
    general = False
    if not lineas and es_informativo(estado):
        # Aviso general de horario ("#Mexicable y #Mexibús", o la cuenta de Mexicable sin decir
        # línea): va a TODAS las líneas del sistema. Se empuja UNA sola vez (ver procesar_una_vez).
        if "mexibus" in tn:
            lineas.update(LINEAS_MEXIBUS)
        if "mexicable" in tn or (linea_feed and 200 < linea_feed < 300):
            lineas.update(LINEAS_MEXICABLE)
        general = bool(lineas)
    if not lineas:
        if linea_feed is None:
            return []
        lineas = {linea_feed: _ETIQUETAS_COD.get(linea_feed, "L" + str(linea_feed))}
    # Publicaciones promocionales/informativas (aniversarios, Santa en una estación, …): si el estado
    # quedó en el genérico y el texto no habla de ningún incidente, no es afectación.
    if estado == "Afectación en el servicio" and not re.search(_INCIDENTE, tn):
        return []
    lugar  = lugar_de(texto)
    info   = info_de(texto)
    circ   = segmentos_circuito(texto)
    out = [{"tipo": "afectacion", "linea": str(cod), "etiqueta": lab,
            "estado": estado, "lugar": lugar, "info": info, "circuito": circ}
           for cod, lab in lineas.items()]
    for a in out:
        if general:
            a["general"] = True
        if imagen and es_informativo(estado):
            a["imagen"] = imagen        # los horarios suelen venir SOLO en la imagen del post
    return out

# ------------------------------------------------------------------------ FUENTES DE POSTS
def fetch_posts():
    """Despacha según AFECT_SOURCE. Devuelve [{'id','message','created_time':datetime}]."""
    if AFECT_SOURCE == "x":        return fetch_posts_x()
    if AFECT_SOURCE == "facebook": return fetch_posts_facebook()
    return fetch_posts_rss()       # por defecto: RSS

def _resolver_linea_feed(v: str) -> Optional[int]:
    """Entrada de RSS_URL_LINEAS -> código interno. Acepta el entero legacy ("104") O la
    etiqueta real ("L4", "3A", "MXC L1", sin importar mayúsculas/acentos) -- no hay que saber
    la convención numérica para configurar un feed nuevo."""
    if not v:
        return None
    if v.isdigit():
        return int(v)
    v_norm = _norm(v)
    if v_norm in _COD_POR_ETIQUETA:
        return _COD_POR_ETIQUETA[v_norm]
    # tolera "3a"/"l3a" sin espacio -> etiqueta real es "L3A"
    v_norm2 = _norm("l" + v) if not v_norm.startswith("l") else v_norm
    if v_norm2 in _COD_POR_ETIQUETA:
        return _COD_POR_ETIQUETA[v_norm2]
    raise ValueError(f"RSS_URL_LINEAS: etiqueta de línea desconocida {v!r}")

# --- RSS (RSS.app u otro puente de la cuenta de X/FB) -------------------------------------
_MRSS = "{http://search.yahoo.com/mrss/}"


def imagen_de_item(item):
    """Primera imagen ADJUNTA del post (media:content de RSS.app). Solo fotos de X
    (pbs.twimg.com/media/…): las miniaturas de video (amplify_video_thumb) no traen horarios."""
    for mc in item.iter(_MRSS + "content"):
        url = (mc.get("url") or "").strip()
        if (mc.get("medium") or "image") != "image":
            continue
        if re.match(r"^https://pbs\.twimg\.com/media/[\w\-]+\.(?:jpg|jpeg|png)(?:\?[\w=&]*)?$", url):
            return url
        # Facebook: foto del post en scontent-*.fbcdn.net (la liga caduca: se guarda al detectarla)
        if re.match(r"^https://scontent[\w.\-]*\.fbcdn\.net/v/[^\s\"'<>]+$", url):
            return url
    return None


def guardar_imagen(url):
    """Descarga UNA vez la imagen del aviso a AFECT_IMG_DIR y devuelve la ruta pública
    (/data/imagen_aviso/<sha1>.jpg), o None. Nombre = sha1 de la liga SIN parámetros (las de
    Facebook cambian de firma pero no de ruta). Borra las de más de 30 días."""
    if not url or not AFECT_IMG_DIR:
        return None
    import hashlib
    nombre = hashlib.sha1(url.split("?", 1)[0].encode()).hexdigest() + ".jpg"
    ruta = os.path.join(AFECT_IMG_DIR, nombre)
    if not os.path.exists(ruta):
        try:
            import requests
            r = requests.get(url, timeout=15, stream=True)
            r.raise_for_status()
            if not (r.headers.get("Content-Type") or "").startswith("image/"):
                return None
            datos = r.raw.read(4 * 1024 * 1024 + 1, decode_content=True)
            if len(datos) > 4 * 1024 * 1024 or datos[:3] not in (b"\xff\xd8\xff", b"\x89PN"):
                return None          # solo JPEG/PNG de hasta 4 MB
            os.makedirs(AFECT_IMG_DIR, exist_ok=True)
            with open(ruta + ".tmp", "wb") as f:
                f.write(datos)
            os.replace(ruta + ".tmp", ruta)
            limite = time.time() - 30 * 86400
            for n in os.listdir(AFECT_IMG_DIR):
                p = os.path.join(AFECT_IMG_DIR, n)
                if os.path.getmtime(p) < limite:
                    os.remove(p)
        except Exception as e:
            print("[warn] imagen del aviso:", e)
            return None
    return "/data/imagen_aviso/" + nombre


def _con_imagen_local(avisos):
    """Cambia la liga externa de la imagen por la copia guardada en nuestro servidor."""
    for a in avisos:
        if a.get("imagen"):
            local = guardar_imagen(a["imagen"])
            if local:
                a["imagen"] = local
            else:
                a.pop("imagen")
    return avisos


def fetch_posts_rss():
    """Lee uno o VARIOS feeds RSS (RSS_URL separados por coma) y usa el título como texto."""
    import requests, xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    urls = [u.strip() for u in RSS_URL.split(",") if u.strip()]
    urls_mb = [u.strip() for u in RSS_URL_METROBUS.split(",") if u.strip()]
    if not urls and not urls_mb:
        raise RuntimeError("Falta RSS_URL")
    # Línea por defecto de cada feed, por POSICIÓN (mismo orden que RSS_URL); "" o falta = None.
    lineas_raw = RSS_URL_LINEAS.split(",")
    lineas_feed = []
    for i in range(len(urls)):
        v = lineas_raw[i].strip() if i < len(lineas_raw) else ""
        lineas_feed.append(_resolver_linea_feed(v))
    out = []
    fuentes = [(u, lf, None) for u, lf in zip(urls, lineas_feed)] + [(u, None, "metrobus") for u in urls_mb]
    for url, linea_feed, sistema in fuentes:
        try:
            r = requests.get(url, timeout=20); r.raise_for_status()
            root = ET.fromstring(r.content)
        except Exception as e:
            print(f"[warn] RSS {url}: {e}"); continue
        for item in root.iter("item"):
            titulo = item.findtext("title") or ""
            # La DESCRIPCIÓN conserva los saltos de línea (<br>) → tramos del circuito en líneas aparte.
            desc = item.findtext("description") or ""
            desc = re.sub(r"(?i)<br\s*/?>", "\n", desc)          # <br> → salto de línea
            desc = re.sub(r"<[^>]+>", " ", desc)                 # quita el resto de HTML
            # Quita el pie de firma que RSS.app agrega a TODOS los embeds de X, no solo los de
            # Mexibús Informa: "— <Nombre de la cuenta> (@handle) <fecha>". Antes solo se quitaba
            # el de "Mexibús Informa" específicamente; al agregar cuentas por línea (@MexibusL2,
            # @Mexibuslll, @MexiBus_4) su propio nombre ("Mexibus L2", etc.) se quedaba pegado al
            # texto, y como ese nombre por sí mismo hace match con el patrón de línea (p. ej.
            # "mexibus l2" cae en el patrón de "mexibus linea 2"), un tuit sin ningún texto real
            # (solo un video) se interpretaba como afectación real de esa línea.
            desc = re.sub(r"—\s*.+?\(@[\w.]+\).*$", "", desc, flags=re.S)
            texto = desc.strip() or titulo.strip()
            if not texto:
                continue
            pub = item.findtext("pubDate")
            try:    dt = parsedate_to_datetime(pub) if pub else datetime.now(timezone.utc)
            except Exception: dt = datetime.now(timezone.utc)
            if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
            # id estable = guid o link (evita reprocesar el mismo post entre feeds/rondas)
            out.append({"id": item.findtext("guid") or item.findtext("link") or titulo,
                        "message": texto, "created_time": dt, "linea_feed": linea_feed,
                        "imagen": imagen_de_item(item), "sistema": sistema})
    return out

# --- X (Twitter) API v2 ------------------------------------------------------------------
def _xcache():
    try:
        with open(XCACHE_PATH, encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def _xcache_save(c):
    try:
        with open(XCACHE_PATH, "w", encoding="utf-8") as f: json.dump(c, f)
    except Exception as e: print("[warn] xcache:", e)

def fetch_posts_x():
    """Tuits nuevos de @X_USER usando el Bearer (env X_BEARER) y since_id persistido."""
    import requests
    if not X_BEARER:
        raise RuntimeError("Falta X_BEARER")
    h = {"Authorization": "Bearer " + X_BEARER}
    c = _xcache()
    uid = c.get("uid")
    if not uid:   # resuelve username → id una sola vez
        ru = requests.get(f"https://api.x.com/2/users/by/username/{X_USER}", headers=h, timeout=20)
        ru.raise_for_status()
        uid = ru.json()["data"]["id"]; c["uid"] = uid; _xcache_save(c)
    params = {"max_results": 10, "tweet.fields": "created_at"}
    if c.get("since_id"): params["since_id"] = c["since_id"]
    r = requests.get(f"https://api.x.com/2/users/{uid}/tweets", headers=h, params=params, timeout=20)
    r.raise_for_status()
    data = r.json().get("data", [])
    out, maxid = [], c.get("since_id")
    for t in data:
        ct = t.get("created_at")
        dt = datetime.fromisoformat(ct.replace("Z", "+00:00")) if ct else datetime.now(timezone.utc)
        out.append({"id": t["id"], "message": t.get("text", ""), "created_time": dt})
        if maxid is None or int(t["id"]) > int(maxid): maxid = t["id"]
    if maxid: c["since_id"] = maxid; _xcache_save(c)
    return out

# --- Facebook Graph API (requiere Page Public Content Access) -----------------------------
def fetch_posts_facebook():
    import requests
    url = f"https://graph.facebook.com/{FB_API_VER}/{FB_PAGE_ID}/posts"
    params = {"fields": "id,message,created_time", "limit": 15, "access_token": FB_TOKEN}
    r = requests.get(url, params=params, timeout=20); r.raise_for_status()
    out = []
    for p in r.json().get("data", []):
        if not p.get("message"):
            continue
        ct = p.get("created_time")
        dt = datetime.fromisoformat(ct.replace("Z", "+00:00")) if ct else datetime.now(timezone.utc)
        out.append({"id": p.get("id"), "message": p["message"], "created_time": dt})
    return out

# ---------------------------------------------------------------- estado persistente (dedup)
def _cargar_estado():
    try:
        with open(ESTADO_PATH, encoding="utf-8") as f: return set(json.load(f))
    except Exception: return set()

def _guardar_estado(claves):
    try:
        with open(ESTADO_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(claves), f, ensure_ascii=False)
    except Exception as e: print("[warn] no se pudo guardar estado:", e)

def _clave(a):  # misma clave de dedup que la app
    return f"{a['linea']}|{a['estado'].lower()}|{a['lugar'].lower()}"

# ------------------------------------------- dedup por CONTENIDO (varias cuentas, mismo aviso)
def _cargar_contenido():
    try:
        with open(CONTENIDO_PATH, encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def _guardar_contenido(mapa):
    try:
        with open(CONTENIDO_PATH, "w", encoding="utf-8") as f:
            json.dump(mapa, f, ensure_ascii=False)
    except Exception as e: print("[warn] no se pudo guardar estado de contenido:", e)

# ------------------------------------------------------------------------------ envío FCM
_fcm_ready = False
def _init_fcm():
    global _fcm_ready
    if _fcm_ready: return
    import firebase_admin
    from firebase_admin import credentials
    if not firebase_admin._apps:
        cred = credentials.Certificate(GOOGLE_CREDS) if GOOGLE_CREDS else credentials.ApplicationDefault()
        firebase_admin.initialize_app(cred)
    _fcm_ready = True

# Interruptor del panel admin (/admin/servicio, data/servicio.json del web): "feed_mexibus": false
# apaga los push de este feed. Este proceso vive en /opt/geomb-afect, así que lee el archivo junto a
# AFECT_MXB_OUT (o SERVICIO_FILE). Ante cualquier error: encendido.
SERVICIO_FILE = (os.getenv("SERVICIO_FILE", "").split("#", 1)[0].strip()
                 or (os.path.join(os.path.dirname(AFECT_MXB_OUT), "servicio.json") if AFECT_MXB_OUT else ""))

def feed_activo():
    if not SERVICIO_FILE:
        return True
    try:
        with open(SERVICIO_FILE, encoding="utf-8") as f:
            return json.load(f).get("feed_mexibus", True) is not False
    except Exception:
        return True

def enviar_fcm(a):
    data = {"tipo": "afectacion", "linea": a["linea"],
            "estado": a["estado"], "lugar": a["lugar"], "info": a["info"]}
    if a.get("imagen"):
        data["imagen"] = a["imagen"]
    if a.get("general"):
        data["general"] = ",".join(a.get("lineas") or [a["linea"]])
    if not feed_activo():
        print("  [apagado en el panel] sin push →", json.dumps(data, ensure_ascii=False)); return
    if DRY_RUN:
        print("  [DRY] FCM →", json.dumps(data, ensure_ascii=False)); return
    _init_fcm()
    from firebase_admin import messaging
    messaging.send(messaging.Message(
        data=data, topic=FCM_TOPIC,
        android=messaging.AndroidConfig(priority="high")))

# ---------------------------------------------- estado actual (para el panel de la app)
def _fin_del_dia_local(ts):
    """Epoch de las 23:59 (hora CDMX) del día de 'ts' (tope duro de vigencia de un aviso)."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Mexico_City")
    except Exception:
        from datetime import timedelta
        tz = timezone(timedelta(hours=-6))
    d = datetime.fromtimestamp(ts, tz).replace(hour=23, minute=59, second=0, microsecond=0)
    return d.timestamp()


def computar_estado(posts):
    """Situación vigente por línea: el post MÁS RECIENTE (dentro del TTL y del mismo día)
       manda; si es 'reanudado' o no hay, la línea está OK. Devuelve lista para el JSON."""
    ahora = datetime.now(timezone.utc)
    reciente = {}   # linea -> afectación más reciente
    informativo = {}  # linea -> aviso de horario extendido/especial más reciente
    for post in sorted(posts, key=lambda p: p["created_time"], reverse=True):
        edad_min = (ahora - post["created_time"]).total_seconds() / 60
        ts = post["created_time"].timestamp()
        for a in parse_post(post["message"], post.get("linea_feed"), post.get("imagen"), post.get("sistema")):
            if es_informativo(a["estado"]):
                # Vigencia por las FECHAS que menciona (se publican días antes) o 12 h; nunca
                # el tope de las 23:59 de las afectaciones (la extensión pasa la medianoche).
                if ahora.timestamp() <= vigencia_informativo(post["message"], post["created_time"]) \
                        and a["linea"] not in informativo:
                    informativo[a["linea"]] = dict(_con_imagen_local([a])[0], publicado=int(ts))
                continue
            if edad_min > MXB_ESTADO_TTL:
                continue
            # tope duro: nunca pasado las 23:59 (CDMX) del día en que se publicó
            if ahora.timestamp() > _fin_del_dia_local(ts):
                continue
            reciente.setdefault(a["linea"], a)   # el primero (más reciente) por línea gana
    out = []
    # el aviso informativo va APARTE: no tapa ni lo tapa una afectación real de la línea
    # (app.py junta las dos en una fila con "partes").
    for ln, a in informativo.items():
        e = {"linea": int(ln), "estado": a["estado"], "lugar": a["lugar"], "info": a["info"]}
        if a.get("imagen"):
            e["imagen"] = a["imagen"]
        if a.get("publicado"):
            e["publicado"] = a["publicado"]   # lo usa horarios_aviso.py (año de la tabla)
        out.append(e)
    for ln, a in reciente.items():
        if "restablec" in a["estado"].lower():
            continue   # su última noticia es que se reanudó → no está afectada
        e = {"linea": int(ln), "estado": a["estado"], "lugar": a["lugar"], "info": a["info"]}
        if a.get("circuito"):
            e["circuito"] = a["circuito"]   # tramos que SÍ operan (la app habilita solo esos)
        out.append(e)
    out.sort(key=lambda x: x["linea"])
    return out

def escribir_estado(posts):
    """Escribe afectaciones_mexibus.json (estado actual) de forma atómica."""
    if not AFECT_MXB_OUT:
        return
    data = {"actualizado": int(time.time()), "afectaciones": computar_estado(posts)}
    try:
        tmp = AFECT_MXB_OUT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, AFECT_MXB_OUT)   # atómico
    except Exception as e:
        print("[warn] escribir_estado:", e)

# --------------------------------------------------------------------------- ciclo principal
def procesar_una_vez():
    vistos = _cargar_estado(); enviados = 0
    contenido = _cargar_contenido()
    try:
        posts = fetch_posts()
    except Exception as e:
        print("[error] fetch_posts:", e); return 0
    ahora = datetime.now(timezone.utc)
    ahora_ts = ahora.timestamp()
    ids_actuales = {str(p.get("id")) for p in posts}
    for post in sorted(posts, key=lambda p: p["created_time"]):
        if (ahora - post["created_time"]).total_seconds() / 60 > MAX_POST_AGE_MIN:
            continue
        avisos = parse_post(post["message"], post.get("linea_feed"), post.get("imagen"), post.get("sistema"))
        _con_imagen_local(avisos)
        generales = [a for a in avisos if a.get("general")]
        if generales:
            # Aviso general (todas las líneas de Mexibús y/o Mexicable): UN solo push, no uno por línea.
            g = dict(generales[0], lineas=[a["linea"] for a in generales])
            avisos = [a for a in avisos if not a.get("general")] + [g]
        for a in avisos:
            # Dedup POR PUBLICACIÓN + línea: cada post se empuja UNA sola vez (incl. "restablecido").
            k = str(post.get("id")) + "|" + a["linea"]
            if k in vistos:
                continue
            # Dedup POR CONTENIDO (línea+estado+lugar): con varias cuentas vigilando la misma línea
            # (SITRAMYTEM/MexibusInforma + la cuenta específica de esa línea, p. ej. @MexibusL2), el
            # MISMO aviso real llega como posts DISTINTOS (id distinto) desde cuentas distintas. Sin
            # esto se mandaba un push duplicado por cada cuenta que republicara el mismo aviso. Vigente
            # mientras el aviso lo esté (MXB_ESTADO_TTL), igual que el panel de la app.
            ck = _clave(a)
            ya_enviado = ck in contenido and (ahora_ts - contenido[ck]) / 60 <= MXB_ESTADO_TTL
            vistos.add(k)   # no reevaluar este post de nuevo, se haya mandado o no
            if ya_enviado:
                continue
            enviar_fcm(a); enviados += 1
            contenido[ck] = ahora_ts
    # Poda: conserva solo claves de posts aún presentes en el feed (evita crecer sin límite; los
    # que salen del feed ya no se reprocesan, así que no se reenviarán aunque se olviden).
    vistos = {k for k in vistos if k.split("|", 1)[0] in ids_actuales}
    contenido = {k: ts for k, ts in contenido.items() if (ahora_ts - ts) / 60 <= MXB_ESTADO_TTL}
    _guardar_estado(vistos)
    _guardar_contenido(contenido)
    escribir_estado(posts)   # actualiza el estado actual para el panel de la app
    return enviados

def loop():
    print(f"[mexibus_afectaciones] topic={FCM_TOPIC} dry={DRY_RUN} cada {POLL_SECONDS}s")
    while True:
        try:
            n = procesar_una_vez()
            if n: print(f"[{datetime.now():%H:%M:%S}] {n} afectación(es) enviada(s)")
        except Exception as e:
            print("[error] loop:", e)
        time.sleep(POLL_SECONDS)

# ------------------------------------------------ procesar un texto suelto (para webhook)
def procesar_texto(texto: str):
    """Interpreta un texto de post, deduplica y empuja por FCM. Devuelve cuántas envió."""
    vistos = _cargar_estado(); enviados = 0
    for a in parse_post(texto or ""):
        k = _clave(a)
        if "restablec" in a["estado"].lower():
            vistos = {c for c in vistos if not c.startswith(a["linea"] + "|")}
        elif k in vistos:
            continue
        enviar_fcm(a); enviados += 1
        if "restablec" not in a["estado"].lower():
            vistos.add(k)
    _guardar_estado(vistos)
    return enviados

# ------------------------------------------------ webhook FastAPI (Zapier / Make / IFTTT)
# Corre con:  uvicorn mexibus_afectaciones:app --host 0.0.0.0 --port 8000
# Zapier/Make: disparador "nuevo tuit de @SITRAMYTEM" → POST JSON {"text": "<contenido>"}.
try:
    from fastapi import FastAPI, Request
    app = FastAPI(title="GeoMB · afectaciones Mexibús")

    @app.get("/health")
    def _health():
        return {"ok": True, "source": AFECT_SOURCE}

    @app.post("/webhook/afectacion")
    async def _webhook(req: Request):
        texto = ""
        try:
            body = await req.json()
            texto = body.get("text") or body.get("message") or body.get("post") or ""
        except Exception:
            texto = (await req.body()).decode("utf-8", "ignore")
        return {"enviadas": procesar_texto(texto)}
except ImportError:
    app = None   # FastAPI no instalado: el resto (polling) sigue funcionando

# ----------------------------------------------------------------------------- autotest
def _autotest():
    ejemplos = [
        "#MexibúsLínea1, #AIFA, #MexibúsLínea3 y #MexibúsLínea4 debido a la presencia de lluvia "
        "en los corredores , se presenta avance lento. #MexibusInforma ⚠Tome sus precauciones⚠",
        "#MexibusLinea2, debido al intenso tráfico y al alto nivel d agua en la zona de Tultitlán, "
        "se presenta retraso en el servicio. #MexibusInforma ⚠Tome sus precauciones⚠",
        "#MexibusLinea2, debido al alto nivel d agua en la zona de Tultitlán, se suspende el "
        "servicio. #MexibusInforma ⚠Tome sus precauciones⚠",
        "#MexibusLinea1, a partir de este momento se reanuda el servicio, te solicitamos paciencia "
        "en lo que se restablece por completo. #MexibusInforma",
        "#MexibúslÍnea1, debido a bloqueo de colonos a la altura de Aquiles Serdán, se suspende el "
        "servicio.\nSe realiza circuito.\nCiudad Azteca - 1ro de Mayo\nCentral de Abastos - Ojo de Agua\n"
        "#MexibúsInforma ⚠Tome sus precauciones⚠",
        "#MexibúsLínea4 debido a choque de camión de transporte público que invade carril confinado "
        "a la altura de periférico, se realiza circuito.\nClínica 76 - UMB\n#MexibusInforma",
        "#MexibusLinea3 #ampliación Por fin de año ampliamos el horario de servicio hasta las 02:00 h; "
        "el cierre de estaciones será a la 01:30. #MexibusInforma",
    ]
    for i, e in enumerate(ejemplos, 1):
        print(f"--- Ejemplo {i} ---")
        for a in parse_post(e):
            print(f"  linea={a['linea']} ({a['etiqueta']}) | estado={a['estado']} | "
                  f"lugar={a['lugar']!r} | info={a['info']!r}")

if __name__ == "__main__":
    import sys
    if "--test" in sys.argv:
        _autotest()
    elif "--once" in sys.argv:
        procesar_una_vez()
    elif "--serve" in sys.argv:            # levanta el webhook FastAPI
        import uvicorn
        uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
    else:
        loop()                             # polling continuo (RSS / X / Facebook)
