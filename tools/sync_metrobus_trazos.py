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

    destino = os.path.join(APP_DIR, "data", "metrobus_trazos.json")
    with open(destino, "w", encoding="utf-8") as f:
        json.dump({"lineas": salida}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{destino}: {len(salida)} líneas, {total} puntos")


if __name__ == "__main__":
    main()
