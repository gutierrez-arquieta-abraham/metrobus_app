#!/usr/bin/env python3
"""Libera espacio en la caché de voz (tts_cache): por cada mp3 CRUDO, rehace su copia normalizada
(<clave>.<NORM_VER>.mp3) con los ajustes actuales (TTS_LUFS, TTS_BITRATE = 64k) y borra el crudo.
No sintetiza nada (no cuesta en Fish/Polly). Reanudable: lo ya compactado ya no tiene crudo.

    cd /home/ubuntu/metrobus_app
    set -a; . /home/ubuntu/geomb.env; set +a
    nice -n 19 /home/ubuntu/venv/bin/python tools/compactar_tts_cache.py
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
    hechos = fallidos = 0
    liberado = 0
    inicio = time.monotonic()
    for i, n in enumerate(crudos, 1):
        crudo = os.path.join(t.CACHE_DIR, n)
        destino = crudo[:-4] + "." + t.NORM_VER + ".mp3"
        antes = os.path.getsize(crudo) + (os.path.getsize(destino) if os.path.exists(destino) else 0)
        if t._normalizar(crudo, destino):
            os.remove(crudo)
            liberado += antes - os.path.getsize(destino)
            hechos += 1
        else:
            fallidos += 1
        if i % 200 == 0 or i == len(crudos):
            print(f"{i}/{len(crudos)}  compactados={hechos} fallidos={fallidos}  "
                  f"liberado={liberado / 1e6:.0f} MB  {time.monotonic() - inicio:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
