# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : horarios_ocr.py
# PROYECTO : GeoMB — Backend
# ============================================================
#
# Lector GRATUITO (sin IA, nada sale del servidor) de las tablas de horarios que Mexibús /
# Mexicable / Metrobús publican en la imagen de sus avisos. Lo usa horarios_aviso.py cuando no
# hay ANTHROPIC_API_KEY (o con HORARIOS_LECTOR=ocr). El resultado es un BORRADOR: el admin lo
# revisa y corrige en /admin/horarios antes de publicar.
#
# Cómo lee:
#   1. Prepara la imagen (Pillow): la agranda al doble y deja en negro solo el texto claro
#      (blanco/gris, poco color) sobre fondo blanco; las tablas oficiales van en letra blanca
#      sobre fondos decorados, que Tesseract no lee tal cual. Prueba también la imagen en gris
#      (letra oscura sobre fondo claro) y se queda con la lectura que saque más horarios.
#   2. Tesseract (apt: tesseract-ocr tesseract-ocr-spa) con posiciones por palabra (TSV).
#   3. Cada «HH:MM a HH:MM» es un horario; su terminal es el renglón de texto justo ENCIMA en la
#      misma columna («OJO DE AGUA» / «04:00 a 00:39 hrs.»). La terminal se empata con el
#      catálogo de la app (data/horarios_terminales.json), con alias («AIFA», «Terminal UBM»…).
#   4. La línea sale del catálogo: dos horarios seguidos de la misma columna cuyas terminales
#      son las dos de una línea (Ojo de Agua + Ciudad Azteca = Mexibús 1; Ojo de Agua + AIFA =
#      1A). Un horario sin terminal con «MEXICABLE» en su renglón vale para Mexicable L1 y L2.
#   5. La fecha sale de la imagen («JUEVES 31 DE DICIEMBRE»; el año, de la publicación) o, si
#      no trae, del texto del aviso.
# ============================================================

import difflib
import re
import shutil
import subprocess
import tempfile
import os
import unicodedata
from datetime import datetime, timedelta, timezone

_MESES = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
          "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}
_HORA = re.compile(r"^(\d{1,2})[:.;](\d{2})")
# nombres que las tablas abrevian -> nombre del catálogo de la app
_ALIAS = {
    "aifa": "terminal de pasajeros",
    "terminal aifa": "terminal de pasajeros",
    "ubm": "universidad mexiquense del bicentenario",
    "terminal ubm": "universidad mexiquense del bicentenario",
    "americas": "las americas",
    "quebrada": "la quebrada",
    "central de abastos": "central de abastos chicoloapan",
    "hank gonzalez": "hank gonzalez ii",
}


def _norm(s):
    s = unicodedata.normalize("NFD", (s or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def disponible():
    """¿Hay Tesseract (con español) y Pillow en el servidor?"""
    if not shutil.which("tesseract"):
        return False
    try:
        import PIL  # noqa: F401
    except Exception:
        return False
    return True


# ---------------------------------------------------------------- imagen -> palabras
def _preparar(ruta, modo):
    """Imagen lista para Tesseract (ruta de un PNG temporal). modo 'claro': solo texto claro;
       'gris': escala de grises agrandada."""
    from PIL import Image, ImageChops, ImageFilter, ImageOps
    im = Image.open(ruta).convert("RGB")
    im = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
    if modo == "claro":
        r, g, b = im.split()
        mn = ImageChops.darker(ImageChops.darker(r, g), b)
        mx = ImageChops.lighter(ImageChops.lighter(r, g), b)
        claro = mn.point(lambda v: 255 if v > 200 else 0)
        sin_color = ImageChops.subtract(mx, mn).point(lambda v: 255 if v < 60 else 0)
        texto = ImageChops.multiply(claro, sin_color)        # 255 = texto
        out = ImageOps.invert(texto).filter(ImageFilter.MedianFilter(3))
    else:
        out = ImageOps.autocontrast(im.convert("L"))
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    out.save(tmp)
    return tmp


def _tesseract_tsv(ruta_png):
    r = subprocess.run(["tesseract", ruta_png, "stdout", "-l", "spa", "--psm", "6", "tsv"],
                       capture_output=True, text=True, timeout=120)
    palabras = []
    for ln in r.stdout.splitlines()[1:]:
        c = ln.split("\t")
        if len(c) < 12 or not c[11].strip():
            continue
        try:
            conf = float(c[10])
            x, y, w, h = int(c[6]), int(c[7]), int(c[8]), int(c[9])
        except ValueError:
            continue
        palabras.append({"x": x, "y": y, "w": w, "h": h, "t": c[11].strip(), "conf": conf})
    return palabras


# ---------------------------------------------------------------- palabras -> horarios
def _hhmm(tok):
    m = _HORA.match(tok)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    return f"{h:02d}:{mi:02d}" if h < 24 and mi < 60 else None


def _rangos(palabras):
    """[{x, y, h, prim, ult}] de cada «HH:MM a HH:MM» (mismo renglón, seguidos)."""
    usadas = set()
    out = []
    orden = sorted(range(len(palabras)), key=lambda i: (palabras[i]["y"], palabras[i]["x"]))
    for i in orden:
        if i in usadas:
            continue
        a = palabras[i]
        t1 = _hhmm(a["t"])
        if not t1:
            continue
        mejor = None
        for j in orden:
            if j == i or j in usadas:
                continue
            b = palabras[j]
            if b["x"] <= a["x"] or abs(b["y"] - a["y"]) > a["h"] * 0.7:
                continue
            if b["x"] - (a["x"] + a["w"]) > a["h"] * 5:
                continue
            t2 = _hhmm(b["t"])
            if t2 and (mejor is None or b["x"] < palabras[mejor]["x"]):
                mejor = j
        if mejor is None:
            continue
        usadas.update((i, mejor))
        out.append({"x": a["x"], "y": a["y"], "h": a["h"], "prim": t1, "ult": _hhmm(palabras[mejor]["t"])})
    return out


def _es_ruido(t):
    n = _norm(t)
    return (not n) or _hhmm(t) is not None or n in ("a", "hrs", "hr", "h") or len(n) < 2 and not n.isalpha()


def _etiqueta(r, palabras, columnas):
    """Texto del renglón justo encima del horario, en su columna."""
    h = r["h"]
    sig = [c for c in columnas if c > r["x"] + h]
    limite = (min(sig) - h) if sig else r["x"] + h * 14
    cand = [p for p in palabras
            if r["y"] - h * 2.2 <= p["y"] <= r["y"] - h * 0.4
            and r["x"] - h * 1.5 <= p["x"] < limite and not _es_ruido(p["t"])]
    if not cand:
        return ""
    fila_y = max(p["y"] for p in cand)
    fila = sorted((p for p in cand if abs(p["y"] - fila_y) <= h * 0.6), key=lambda p: p["x"])
    return " ".join(p["t"] for p in fila)


def _en_renglon(r, palabras, prefijo):
    return any(_norm(p["t"]).startswith(prefijo) and abs(p["y"] - r["y"]) <= r["h"] * 1.6
               for p in palabras)


def _empatar(etiqueta, nombres):
    """Nombre del catálogo (de `nombres`) que mejor casa con la etiqueta leída, o None."""
    e = _norm(etiqueta)
    if len(e) < 3:
        return None
    e = _ALIAS.get(e, e)
    mejor, puntos = None, 0.0
    for n in nombres:
        nn = _norm(n)
        if nn == e:
            return n
        s = difflib.SequenceMatcher(None, e, nn).ratio()
        if len(e) >= 4 and (e in nn or nn in e):
            s = max(s, 0.86)
        if s > puntos:
            mejor, puntos = n, s
    return mejor if puntos >= 0.78 else None


def _fechas_en(texto, publicado):
    """Fechas AAAA-MM-DD mencionadas («31 de diciembre», «1° de enero»)."""
    t = _norm(texto)
    pub = datetime.fromtimestamp(float(publicado), _tz()).date() if publicado else datetime.now(_tz()).date()
    out = []
    meses = "|".join(_MESES)
    # «31 de diciembre», «1o de enero», «24 y 29 de diciembre», «24, 25 y 26 de diciembre»
    for m in re.finditer(r"\b((?:\d{1,2}\s*(?:o\s+)?(?:y|e|,)?\s*)+?)de\s*(" + meses + r")\b", t):
        mes = _MESES[m.group(2)]
        anio = pub.year + (1 if mes < pub.month - 6 else 0)
        for dia in re.findall(r"\d{1,2}", m.group(1)):
            try:
                f = datetime(anio, mes, int(dia)).date().isoformat()
            except ValueError:
                continue
            if f not in out:
                out.append(f)
    return sorted(out)


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Mexico_City")
    except Exception:
        return timezone(timedelta(hours=-6))


def interpretar(palabras, catalogo, lineas_aviso=None, texto_aviso="", publicado=None):
    """Palabras de Tesseract -> {"servicios": [...], "notas": str, "rangos": n}."""
    todas = palabras                                   # la fecha del encabezado suele leerse con poca confianza
    palabras = [p for p in palabras if p.get("conf", 100) >= 30]
    # líneas candidatas: las del aviso (con sus ramales) o todas las ordinarias
    cand = set()
    for ln in lineas_aviso or []:
        cand.add(ln)
        if 101 <= ln <= 103:
            cand.add(ln + 10)
    if not cand:
        cand = {ln for ln in catalogo if not 121 <= ln <= 129}
    cand = {ln for ln in cand if ln in catalogo}
    nombres = sorted({n for ln in cand for n in catalogo[ln]})

    rangos = _rangos(palabras)
    columnas = []
    for r in sorted(rangos, key=lambda r: r["x"]):
        if not columnas or r["x"] - columnas[-1] > r["h"] * 3:
            columnas.append(r["x"])
    for r in rangos:
        r["col"] = min(range(len(columnas)), key=lambda k: abs(columnas[k] - r["x"]))
        r["etiqueta"] = _etiqueta(r, palabras, columnas)
        r["terminal"] = _empatar(r["etiqueta"], nombres)

    # fecha: la de la imagen (encabezado) o la del texto del aviso
    texto = " ".join(p["t"] for p in todas)   # en el orden de lectura de Tesseract
    fechas = _fechas_en(texto, publicado)
    # aviso en frase (Mexicable: «estos próximos miércoles y jueves 31 de diciembre y 1 de enero
    # de 7:00 a 23:00»): pocos horarios que valen para todos los días mencionados, en la imagen
    # o en el texto del aviso. En una tabla, manda solo la fecha del encabezado de la imagen.
    en_frase = 0 < len(rangos) <= 3 and not any(r["terminal"] for r in rangos)
    if en_frase:
        fechas = sorted(set(fechas) | set(_fechas_en(texto_aviso, publicado)))
    elif not fechas:
        fechas = _fechas_en(texto_aviso, publicado)
    fecha = fechas[0] if len(fechas) == 1 else ""
    hay_mexicable = any(_norm(p["t"]).startswith("mexicab") for p in todas)

    servicios, notas = [], []
    for col in range(len(columnas)):
        lista = sorted((r for r in rangos if r["col"] == col), key=lambda r: r["y"])
        i = 0
        while i < len(lista):
            r = lista[i]
            if not r["terminal"]:
                if _en_renglon(r, palabras, "mexicab") or (en_frase and hay_mexicable):
                    dias = fechas if en_frase and fechas else [fecha]
                    for f in dias:
                        for ln in sorted(x for x in cand if 200 < x < 300) or [201, 202]:
                            servicios.append({"fecha": f, "linea": ln, "terminal": "", "prim": r["prim"], "ult": r["ult"]})
                else:
                    notas.append(f"horario {r['prim']}–{r['ult']} sin terminal reconocida («{r['etiqueta']}»)")
                i += 1
                continue
            # ¿forma par con el siguiente (las dos terminales de una misma línea)?
            sig = lista[i + 1] if i + 1 < len(lista) else None
            par = None
            if sig and sig["terminal"] and sig["terminal"] != r["terminal"]:
                par = [ln for ln in sorted(cand) if r["terminal"] in catalogo[ln] and sig["terminal"] in catalogo[ln]]
            if par:
                for x in (r, sig):
                    servicios.append({"fecha": fecha, "linea": par[0], "terminal": x["terminal"], "prim": x["prim"], "ult": x["ult"]})
                i += 2
                continue
            solas = [ln for ln in sorted(cand) if r["terminal"] in catalogo[ln]]
            if solas:
                servicios.append({"fecha": fecha, "linea": solas[0], "terminal": r["terminal"], "prim": r["prim"], "ult": r["ult"]})
                if len(solas) > 1:
                    notas.append(f"«{r['terminal']}» puede ser de varias líneas ({', '.join(map(str, solas))}): revisa la línea")
            i += 1
    if len(fechas) > 1 and not en_frase:
        notas.append("la imagen menciona varias fechas (" + ", ".join(fechas) + "): pon la fecha de cada fila")
    elif not fechas:
        notas.append("no se encontró la fecha: ponla en cada fila")
    return {"servicios": servicios, "notas": "; ".join(notas), "rangos": len(rangos)}


def leer(ruta_imagen, catalogo, lineas_aviso=None, texto_aviso="", publicado=None):
    """Lee la imagen y devuelve {"es_tabla_de_horarios", "servicios", "notas"} (formato de la IA)."""
    if not disponible():
        raise RuntimeError("falta Tesseract (apt install tesseract-ocr tesseract-ocr-spa) o Pillow en el servidor")
    mejor = None
    for modo in ("claro", "gris"):
        tmp = _preparar(ruta_imagen, modo)
        try:
            res = interpretar(_tesseract_tsv(tmp), catalogo, lineas_aviso, texto_aviso, publicado)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        puntos = lambda r: (len(r["servicios"]), sum(1 for x in r["servicios"] if x["fecha"]))
        if mejor is None or puntos(res) > puntos(mejor):
            mejor = res
        if len(res["servicios"]) >= 4 and all(x["fecha"] for x in res["servicios"]):
            break   # la primera pasada ya leyó la tabla
    notas = "Leído con OCR (Tesseract): compara cada hora con la imagen antes de aprobar."
    if mejor["notas"]:
        notas += " " + mejor["notas"]
    return {"es_tabla_de_horarios": mejor["rangos"] > 0, "servicios": mejor["servicios"], "notas": notas,
            "_modelo": "OCR Tesseract"}
