#!/usr/bin/env python3
"""Genera data/significados_estaciones.json (mapa web) desde el de la app GeoMB.

Fuente: app/src/main/assets/significados_estaciones.json de GeoMB (significado OFICIAL del nombre y
del pictograma de cada estación de Metrobús L1-L7, de los mapas de línea de metrobus.cdmx.gob.mx;
ver docs/significados_estaciones.md en GeoMB). Mismo criterio que la app (SignificadosEstacion):
sin texto oficial o con texto cortado ("Parcial") no se incluye; nada se completa a mano.

Salida: {"fuente", "consulta", "porLinea": {"<linea>|<nombre normalizado>": texto},
         "porNombre": {"<nombre normalizado>": texto}} -- la clave usa la misma normalización que
claveEstacion()/normNombre() de index.html.

Uso:
    python3 tools/sync_significados.py [ruta_al_checkout_de_GeoMB]
"""
import json
import os
import re
import sys
import unicodedata

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def norm(s):
    s = unicodedata.normalize('NFD', s or '')
    s = ''.join(c for c in s if unicodedata.category(c) != 'Mn').lower()
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]+', ' ', s)).strip()


def main():
    geomb = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(APP_DIR), 'GeoMB')
    origen = os.path.join(geomb, 'app', 'src', 'main', 'assets', 'significados_estaciones.json')
    with open(origen, encoding='utf-8') as f:
        d = json.load(f)
    por_linea, por_nombre = {}, {}
    for l in d.get('lineas', []):
        num = int(l.get('numero', 0))
        for e in l.get('estaciones', []):
            sig = (e.get('significado') or '').strip()
            if not sig or str(e.get('estado', '')).startswith('Parcial'):
                continue
            for nom in (e.get('n'), e.get('nombre_oficial')):
                k = norm(nom)
                if k:
                    por_linea[f'{num}|{k}'] = sig
                    por_nombre.setdefault(k, sig)
    salida = {'fuente': d.get('fuente'), 'consulta': d.get('consulta'),
              'porLinea': por_linea, 'porNombre': por_nombre}
    destino = os.path.join(APP_DIR, 'data', 'significados_estaciones.json')
    with open(destino, 'w', encoding='utf-8') as f:
        json.dump(salida, f, ensure_ascii=False, separators=(',', ':'))
    print(f'OK: {len(por_linea)} claves por línea -> {destino}')


if __name__ == '__main__':
    main()
