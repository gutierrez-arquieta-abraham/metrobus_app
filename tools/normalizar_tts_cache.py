#!/usr/bin/env python3
"""Normaliza de una sola vez TODOS los mp3 crudos de la caché de voz (tts_cache) a la versión que
sirve tts_backend (<clave>.<NORM_VER>.mp3, a TTS_LUFS). No sintetiza nada (no cuesta en Fish/Polly):
solo procesa los crudos que ya están. Correrlo con baja prioridad para no frenar el servicio web:

    cd /home/user/metrobus_app   # o /home/ubuntu/metrobus_app en el EC2
    set -a; . /home/ubuntu/geomb.env; set +a          # TTS_CACHE / TTS_LUFS si están definidos
    nice -n 19 /home/ubuntu/venv/bin/python tools/normalizar_tts_cache.py

Es reanudable: lo ya normalizado se salta.
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tts_backend as t  # noqa: E402

CRUDO = re.compile(r"^[0-9a-f]{64}\.mp3$")


def main():
    if not t._ffmpeg():
        print("No hay ffmpeg: instala imageio-ffmpeg en el venv.")
        return 1
    crudos = sorted(n for n in os.listdir(t.CACHE_DIR) if CRUDO.match(n))
    hechos = saltados = fallidos = 0
    inicio = time.monotonic()
    for i, n in enumerate(crudos, 1):
        crudo = os.path.join(t.CACHE_DIR, n)
        destino = crudo[:-4] + "." + t.NORM_VER + ".mp3"
        if os.path.exists(destino) and os.path.getsize(destino) > 0:
            saltados += 1
        elif t._normalizar(crudo, destino):
            hechos += 1
        else:
            fallidos += 1
        if i % 200 == 0 or i == len(crudos):
            print(f"{i}/{len(crudos)}  nuevos={hechos} ya={saltados} fallidos={fallidos}  "
                  f"{time.monotonic() - inicio:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
