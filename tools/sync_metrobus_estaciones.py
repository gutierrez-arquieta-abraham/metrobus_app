#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Genera data/metrobus_estaciones.json (estaciones de Metrobús L1-L7, CON su pictograma real
ic_est_<línea>_<n>) a partir de estaciones.json de GeoMB -- mismo checkout/convención que
tools/sync_mexibus_mapa.py.

A diferencia de data/stops.json (viene del GTFS oficial de Sonda, sin pictograma), este archivo
sí trae el campo "icono" porque GeoMB lo guarda explícito por estación en estaciones.json (no
hace falta adivinar/emparejar nada). Reemplaza los puntos blancos genéricos del mapa por los
pictogramas reales -- lo que pidió el usuario para que la web se vea "casi idéntica" a la app.

Uso:
    python3 tools/sync_metrobus_estaciones.py [ruta_al_checkout_de_GeoMB]

Si no se pasa ruta, usa la variable de entorno GEOMB_REPO o, en su defecto, "../GeoMB"
relativo a este repo. Volver a correr este script cuando estaciones.json cambie en GeoMB.
"""
import json
import os
import re
import sys

LINEAS_METROBUS = range(1, 8)

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sin_prefijo(nombre):
    return re.sub(r"^(MXB|MXC)\s+", "", nombre or "").strip()


# MapFragment.agregarEstacionesH72: paradas del GTFS de apoyo B_CMX03SL01 (no son las de la troncal).
H72 = [
    {"nombre": "Alameda Tacubaya", "lat": 19.401473, "lon": -99.185882, "icono": "ic_est_2_2", "ruta": "Tacubaya"},
    {"nombre": "De la Salle · dirección Alameda Tacubaya", "lat": 19.4083683, "lon": -99.1842078,
     "icono": "ic_est_2_4", "ruta": "De La Salle"},
    {"nombre": "De la Salle · dirección Glorieta Cuitláhuac", "lat": 19.4090201, "lon": -99.1834667,
     "icono": "ic_est_2_4", "ruta": "De La Salle"},
]
# Planificador.IV_L1_LLEGA / IV_L1_SALE: los dos andenes de Indios Verdes L1.
IV_L1 = [("Indios Verdes · andén sur (dir. Deportivo 18 de Marzo)", 19.49404, -99.11963),
         ("Indios Verdes · andén norte (ascenso)", 19.496963, -99.119262)]


def _r(v):
    return round(v, 7)


def _estaciones(l, andenes):
    """Como MapFragment.dibujarEstaciones(): cada pictograma en el centro de su techo medido;
    un ícono por andén donde cada sentido tiene su propio techo (AndenesMb); Indios Verdes L1 con sus
    dos andenes. "ruta" = nombre real de la estación cuando el mostrado lleva el sufijo del andén."""
    n, out, iv = l["numero"], [], False
    for e in l.get("estaciones", []):
        if e.get("soloMapa"):
            continue
        nombre, icono, pos = sin_prefijo(e.get("n", "")), e.get("icono", ""), (e["lat"], e["lon"])
        if n == 1 and nombre == "Indios Verdes":
            if not iv:
                iv = True
                out += [{"nombre": t, "lat": la, "lon": lo, "icono": icono, "ruta": nombre} for t, la, lo in IV_L1]
            continue
        d = andenes.andenes_sentido(n, nombre)
        if d:
            ida, vue = (d[0], d[1]), (d[2], d[3])
            from andenes_geomb import distancia
            if distancia(ida, vue) < 5:
                p = andenes.pintar(n, ida, 0)
                out.append({"nombre": nombre, "lat": _r(p[0]), "lon": _r(p[1]), "icono": icono})
            else:
                for lado, q in ((1, ida), (2, vue)):
                    p = andenes.pintar(n, q, lado)
                    out.append({"nombre": nombre, "lat": _r(p[0]), "lon": _r(p[1]), "icono": icono, "anden": lado})
            continue
        p = andenes.pintar(n, pos, 0)
        out.append({"nombre": nombre, "lat": _r(p[0]), "lon": _r(p[1]), "icono": icono})
    return out


def main():
    if len(sys.argv) > 1:
        geomb = sys.argv[1]
    else:
        geomb = os.environ.get("GEOMB_REPO") or os.path.join(APP_DIR, "..", "GeoMB")
    geomb = os.path.abspath(geomb)
    ruta_json = os.path.join(geomb, "app", "src", "main", "assets", "estaciones.json")

    with open(ruta_json, encoding="utf-8") as f:
        data = json.load(f)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from andenes_geomb import Andenes
    andenes = Andenes(geomb)

    lineas = []
    for l in data.get("lineas", []):
        if l.get("numero") not in LINEAS_METROBUS:
            continue
        lineas.append({"numero": l["numero"], "estaciones": _estaciones(l, andenes)})
    # H72 (París/Glorieta Cuitláhuac - Alameda Tacubaya): sus 3 paradas propias, como en
    # MapFragment.agregarEstacionesH72() -- ícono diagonal L7/L2.
    for l in lineas:
        if l["numero"] == 2:
            l["estaciones"] += [dict(e, transbordo=[2, 7]) for e in H72]
            for e in l["estaciones"]:
                if e["nombre"] in ("Tacubaya", "De La Salle", "De la Salle") and "transbordo" not in e:
                    e["transbordo"] = [7, 2]

    faltantes = [n for n in LINEAS_METROBUS if n not in {l["numero"] for l in lineas}]
    if faltantes:
        sys.exit(f"[sync_metrobus_estaciones] faltan líneas en estaciones.json: {faltantes}")

    destino = os.path.join(APP_DIR, "data", "metrobus_estaciones.json")
    with open(destino, "w", encoding="utf-8") as f:
        json.dump({"lineas": lineas}, f, ensure_ascii=False)

    total = sum(len(l["estaciones"]) for l in lineas)
    print(f"OK: {len(lineas)} líneas, {total} estaciones -> {destino}")


if __name__ == "__main__":
    main()
