#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Techos (andenes) medidos de GeoMB, para pintar las estaciones de la web en el MISMO punto que la app.

Lee AndenesMetrobus.java, AndenesMxb.java y AndenesMb.java del checkout de GeoMB (no hay otra copia:
la app es la fuente) y reproduce Planificador.centroPlataforma(): el punto medio a lo largo de cada
techo de la estación y, si hay varios, el promedio. Lo usan tools/sync_metrobus_estaciones.py y
tools/sync_mexibus_mapa.py.
"""
import math
import os
import re

RUTA_JAVA = os.path.join("app", "src", "main", "java", "com", "memegrados", "GeoMB")
MAX_PUNTO_A_TECHO_MB_M = 35.0      # Planificador.MAX_PUNTO_A_TECHO_MB_M
MAX_CENTRO_M = 60.0                # MapFragment.centrarEnPlataforma


def distancia(a, b):
    """Metros entre (lat, lon) -- haversine, como Linea.distancia."""
    r = 6371000.0
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dla, dlo = la2 - la1, math.radians(b[1] - a[1])
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def _proyecta(a, b, p):
    c = math.cos(math.radians(p[0]))
    ax, ay, bx, by, px, py = a[1] * c, a[0], b[1] * c, b[0], p[1] * c, p[0]
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    t = 0 if l2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return (ay + t * dy, (ax + t * dx) / c)


def _datos_java(ruta):
    """double[][][] DATOS = {...} -> lista de estaciones, cada una lista de filas de números."""
    with open(ruta, encoding="utf-8") as f:
        txt = f.read()
    cuerpo = txt[txt.index("DATOS = {") + len("DATOS = {"):]
    cuerpo = cuerpo[:cuerpo.index("};")]
    cuerpo = re.sub(r"//[^\n]*", "", cuerpo)
    estaciones = []
    for bloque in re.findall(r"\{((?:\s*\{[^{}]*\}\s*,?)+)\s*\}", cuerpo):
        filas = [[float(x) for x in f.split(",") if x.strip()] for f in re.findall(r"\{([^{}]*)\}", bloque)]
        if filas:
            estaciones.append(filas)
    return estaciones


def _andenes_mb(ruta):
    """AndenesMb.FILAS -> {(línea, nombre normalizado): (latIda, lonIda, latVue, lonVue, dLat, dLon)}."""
    with open(ruta, encoding="utf-8") as f:
        txt = f.read()
    out = {}
    for fila in re.findall(r'\{\s*"(\d+)",\s*"([^"]+)",((?:\s*"[-0-9.]+",?){6})\s*\}', txt):
        v = [float(x) for x in re.findall(r'"([-0-9.]+)"', fila[2])]
        out[(int(fila[0]), norm(fila[1]))] = tuple(v)
    return out


def norm(s):
    import unicodedata
    s = unicodedata.normalize("NFD", (s or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


class Andenes:
    def __init__(self, geomb):
        base = os.path.join(geomb, RUTA_JAVA)
        self.mb = _datos_java(os.path.join(base, "AndenesMetrobus.java"))
        self.mxb = _datos_java(os.path.join(base, "AndenesMxb.java"))
        self.por_sentido = _andenes_mb(os.path.join(base, "AndenesMb.java"))

    def _estacion(self, linea, pos):
        if 1 <= linea < 100:
            mejor, dmin = None, MAX_PUNTO_A_TECHO_MB_M
            for e in self.mb:
                if int(e[0][0]) != linea or distancia(pos, (e[0][1], e[0][2])) > 250:
                    continue
                for c in e[1:]:
                    for k in range(1, len(c) - 3, 2):
                        d = distancia(_proyecta((c[k], c[k + 1]), (c[k + 2], c[k + 3]), pos), pos)
                        if d <= dmin:
                            dmin, mejor = d, e
            return mejor
        if 100 <= linea < 200:
            ordn = linea - 20 if linea >= 120 else linea
            mejor, dmin = None, 25.0
            for e in self.mxb:
                if int(e[0][0]) != ordn:
                    continue
                d = distancia(pos, (e[0][1], e[0][2]))
                if d <= dmin:
                    dmin, mejor = d, e
            return mejor
        return None

    def centro(self, linea, pos, lado=0):
        """Planificador.centroPlataforma: (lat, lon) o None."""
        e = self._estacion(linea, pos)
        if not e:
            return None
        expres = 121 <= linea <= 124
        for pasada in range(2):
            usar_exp = expres and pasada == 0
            vistos, pts_medios = set(), []
            for c in e[1:]:
                lado_c = int(c[0])
                es_exp = lado_c >= 11
                if es_exp != usar_exp or len(c) < 5:
                    continue
                s = lado_c - 10 if es_exp else lado_c
                if lado and s != lado:
                    continue
                pts = list(zip(c[1::2], c[2::2]))
                clave = tuple(round(v * 1e6) for p in min(pts, pts[::-1]) for v in p)
                if clave in vistos:
                    continue
                vistos.add(clave)
                pts_medios.append(_punto_medio(pts))
            if pts_medios:
                return (sum(p[0] for p in pts_medios) / len(pts_medios),
                        sum(p[1] for p in pts_medios) / len(pts_medios))
            if not expres:
                break
        return None

    def pintar(self, linea, pos, lado=0):
        """Punto donde la app PINTA la estación (MapFragment.centrarEnPlataforma)."""
        c = self.centro(linea, pos, lado)
        return c if c and distancia(c, pos) <= MAX_CENTRO_M else pos

    def andenes_sentido(self, linea, nombre):
        return self.por_sentido.get((linea, norm(nombre)))


def _punto_medio(pts):
    if len(pts) == 1:
        return pts[0]
    tramos = [distancia(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    mitad = sum(tramos) / 2
    for i, t in enumerate(tramos):
        if mitad <= t or i == len(tramos) - 1:
            f = min(1.0, mitad / t) if t > 0 else 0
            return (pts[i][0] + (pts[i + 1][0] - pts[i][0]) * f, pts[i][1] + (pts[i + 1][1] - pts[i][1]) * f)
        mitad -= t
    return pts[0]
