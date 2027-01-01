#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Genera data/metrobus_trazos.json (trazos de Metrobús L1-L7 por tramos) a partir de
segmentos.json y lineas.json de GeoMB -- los MISMOS trazos del GTFS que dibuja la app
(MapFragment.dibujarRed() usa Linea.segmentos).

Antes la web dibujaba un trazo por cada route_id de data/routes.json (87 rutas, ~24 mil puntos,
casi todas encimadas sobre el mismo corredor). Con los tramos de la app son ~8.5 mil puntos sin
duplicados: el mapa pinta mucho más rápido. data/routes.json se sigue usando para los filtros.

Formato de salida: {"lineas":[{"numero":1,"color":"#D40D0D","segmentos":[[[lat,lon],...],...]}]}
Un tramo con sentidos separados ({"ida":[...],"vuelta":[...]}) se dibuja por su "ida", igual que
en la app.

Uso:
    python3 tools/sync_metrobus_trazos.py [ruta_al_checkout_de_GeoMB]

Si no se pasa ruta, usa GEOMB_REPO o "../GeoMB" relativo a este repo (mismo criterio que
tools/sync_metrobus_estaciones.py). Volver a correrlo cuando segmentos.json cambie en GeoMB.
"""
import json
import os
import sys

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    repo = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
        "GEOMB_REPO", os.path.join(os.path.dirname(APP_DIR), "GeoMB"))
    assets = os.path.join(repo, "app", "src", "main", "assets")
    with open(os.path.join(assets, "segmentos.json"), encoding="utf-8") as f:
        segmentos = json.load(f)
    with open(os.path.join(assets, "lineas.json"), encoding="utf-8") as f:
        colores = {l["numero"]: l.get("color") for l in json.load(f)["lineas"]}

    def pts(tramo):
        return [[round(p[0], 5), round(p[1], 5)] for p in tramo]

    salida, total = [], 0
    for l in sorted(segmentos, key=lambda x: x["numero"]):
        tramos = []
        for t in l["segmentos"]:
            ruta = t.get("ida") if isinstance(t, dict) else t
            if ruta and len(ruta) >= 2:
                tramos.append(pts(ruta))
        if tramos:
            total += sum(len(t) for t in tramos)
            salida.append({"numero": l["numero"], "color": colores.get(l["numero"]), "segmentos": tramos})

    # Rutas mixtas con trazo propio (MapFragment.dibujarMixtas): A31 Indios Verdes - Pueblo Sta. Cruz
    # Atoyac (L1 con L3) y H72 París/Glorieta Cuitláhuac - Alameda Tacubaya (L7 con L2). C2, C3 y C21
    # van por los corredores de sus líneas y no necesitan trazo aparte.
    with open(os.path.join(assets, "sublineas.json"), encoding="utf-8") as f:
        sub = {s["clave"]: s for s in json.load(f)}
    mixtas = []
    for clave, nombre, la, lb in (("MX-A31", "A31", 1, 3), ("MX-H72", "H72", 7, 2)):
        tramos = []
        for suf in ("-ida", "-vuelta"):
            puntos = (sub.get(clave + suf) or {}).get("puntos") or (sub.get(clave + suf) or {}).get("ruta") or []
            if len(puntos) >= 2:
                tramos.append(pts(puntos))
        if tramos:
            total += sum(len(t) for t in tramos)
            mixtas.append({"nombre": nombre, "linea_a": la, "linea_b": lb, "segmentos": tramos})

    destino = os.path.join(APP_DIR, "data", "metrobus_trazos.json")
    with open(destino, "w", encoding="utf-8") as f:
        json.dump({"lineas": salida, "mixtas": mixtas}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{destino}: {len(salida)} líneas, {total} puntos")


if __name__ == "__main__":
    main()
