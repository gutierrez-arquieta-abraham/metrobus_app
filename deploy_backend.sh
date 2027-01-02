#!/usr/bin/env bash
# =============================================================================
# deploy_backend.sh  —  despliega el backend GeoMB (web + feed) y reinicia.
# Correr desde MINGW64 (Git Bash) en Escritorio/GeoMB:  bash deploy_backend.sh
#
# Layout real del server (confirmado):
#   WEB : /home/ubuntu/metrobus_app   -> app.py + admin_afect.py   (svc metrobus-web)
#         env: /home/ubuntu/geomb.env      venv: /home/ubuntu/venv
#   FEED: /opt/geomb-afect            -> mexibus_afectaciones.py    (svc mexibus-afectaciones)
#         env: /opt/geomb-afect/.env
# Requiere sudo SIN password para ubuntu (default en EC2). NO toca secretos ni metrobus-push.
# =============================================================================
set -euo pipefail

# Se pueden cambiar sin editar el script, p. ej. para otro servidor (Oracle / AWS de respaldo):
#   KEY=~/.ssh/oracle.key HOST=ubuntu@IP_DEL_SERVIDOR bash deploy_backend.sh
KEY="${KEY:-/c/Users/abrah/OneDrive/Escritorio/GeoMB/tu-clave.pem}"
HOST="${HOST:-ubuntu@geomb.duckdns.org}"
WEBDIR="/home/ubuntu/metrobus_app"
FEEDDIR="/opt/geomb-afect"
TTL_MIN="420"        # ventana "sin novedad" del feed (min): 300-540 = 5-9 h

cd "$(dirname "$0")"
chmod 600 "$KEY" 2>/dev/null || true
TS="$(date +%Y%m%d_%H%M%S)"

echo ">> 1/5  Env del servicio web (ADMIN_TOKEN + Firebase) ..."
ssh -i "$KEY" "$HOST" '
  GE=/home/ubuntu/geomb.env
  grep -q "^GOOGLE_APPLICATION_CREDENTIALS=" $GE || echo "GOOGLE_APPLICATION_CREDENTIALS=/home/ubuntu/firebase.json" >> $GE
  grep -q "^ADMIN_TOKEN=" $GE || echo "ADMIN_TOKEN=$(openssl rand -hex 24)" >> $GE
  # Caché PERMANENTE de voz (mp3 de Polly/Fish Audio): ruta fija, la misma de siempre. Nunca se borra.
  grep -q "^TTS_CACHE=" $GE || echo "TTS_CACHE=/home/ubuntu/metrobus_app/tts_cache" >> $GE
  mkdir -p /home/ubuntu/metrobus_app/tts_cache
  # ffmpeg para normalizar el volumen de la voz (tts_backend._normalizar); viene en el wheel, sin apt.
  /home/ubuntu/venv/bin/pip install -q "imageio-ffmpeg>=0.5" && echo "   imageio-ffmpeg OK"
  echo "   audios en caché: $(ls /home/ubuntu/metrobus_app/tts_cache 2>/dev/null | grep -c "\.mp3$")"
  echo "   claves en geomb.env:"; grep -oE "^[A-Za-z_]+=" $GE | sort -u | sed "s/^/     /"
'

echo ">> 2/5  TTL del feed a ${TTL_MIN} min ..."
ssh -i "$KEY" "$HOST" "sudo sed -i 's/^MXB_ESTADO_TTL=.*/MXB_ESTADO_TTL=${TTL_MIN}/' ${FEEDDIR}/.env; grep '^MXB_ESTADO_TTL=' ${FEEDDIR}/.env | sed 's/^/     /'"

echo ">> 3/5  Subiendo archivos (con respaldo) ..."
ssh -i "$KEY" "$HOST" "cp ${WEBDIR}/app.py ${WEBDIR}/app.py.bak.${TS}; cp /home/ubuntu/push_metrobus.py /home/ubuntu/push_metrobus.py.bak.${TS}; sudo cp ${FEEDDIR}/mexibus_afectaciones.py ${FEEDDIR}/mexibus_afectaciones.py.bak.${TS}"
# Web (metrobus_app): app.py + admin_afect.py + push_metrobus.py (este ultimo por el _push del panel)
# + admin_trazos.py + admin_version.py + tts_backend.py: antes NUNCA se subian con este script --
# admin_trazos/admin_version llegaron a master sin desplegarse nunca, y tts_backend.py se quedo
# fuera del deploy versionado (se noto al investigar por que Polly facturaba cada mes).
# tts_backend.py = voz /api/tts y /api/tts/paquete; NO toca la caché tts_cache/.
ssh -i "$KEY" "$HOST" "cp ${WEBDIR}/tts_backend.py ${WEBDIR}/tts_backend.py.bak.${TS} 2>/dev/null || true"
# + metrobus_scrape_cache.py + internal_metrobus_scrape.py: webhook que recibe el scraping de
# Metrobus del Lambda externo (geomb-metrobus-scraper-lambda, mx-central-1) y el cache que
# push_metrobus.py lee en vez de raspar el mismo (ver sus comentarios de cabecera).
scp -i "$KEY" app.py admin_afect.py push_metrobus.py admin_trazos.py admin_version.py tts_backend.py \
    metrobus_scrape_cache.py internal_metrobus_scrape.py "$HOST:${WEBDIR}/"
# Paginas publicas: plantillas (aviso de privacidad / borrar cuenta), su blueprint, la web del mapa
# e icons/dev (logo AG Developments del pie). Antes no se subian con este script.
ssh -i "$KEY" "$HOST" "cp -r ${WEBDIR}/templates ${WEBDIR}/templates.bak.${TS} 2>/dev/null || true; mkdir -p ${WEBDIR}/icons/dev ${WEBDIR}/js"
scp -i "$KEY" account_deletion.py index.html "$HOST:${WEBDIR}/"
# Papa Parse local (antes venía de unpkg; si el CDN tardaba, la web se quedaba en blanco).
scp -i "$KEY" js/papaparse.min.js "$HOST:${WEBDIR}/js/"
# Jornadas por route_id (letrero de TODAS las unidades, ver jornadas_backend.py): el módulo + sus datos.
# data/jornadas.json lo genera el server con cada GTFS estático (no se sube); jornadas_inicial.json es la semilla.
scp -i "$KEY" jornadas_backend.py admin_bloqueos.py admin_servicio.py admin_panel.py admin_bitacora.py admin_acciones.py admin_alertas.py admin_contingencia.py cuentas_dispositivos.py admin_supervisores.py horarios_aviso.py horarios_ocr.py avisos_instagram.py "$HOST:${WEBDIR}/"
scp -i "$KEY" data/jornadas_estaciones.json data/patios.json data/jornadas_inicial.json data/metrobus_trazos.json data/servicios_estaciones.json data/significados_estaciones.json data/horarios_terminales.json "$HOST:${WEBDIR}/data/"
# Mapa web: trazos/estaciones de Mexibús-Mexicable y estaciones de Metrobús (los generan tools/sync_*.py
# desde la app) + pictogramas de estación y de línea. Antes no se subían y el server se quedaba con
# los trazos viejos de Mexibús (sin un carril por sentido ni los exprés).
scp -i "$KEY" data/mexibus_mapa.json data/metrobus_estaciones.json "$HOST:${WEBDIR}/data/"
ssh -i "$KEY" "$HOST" "mkdir -p ${WEBDIR}/icons/estaciones ${WEBDIR}/icons/lineas"
scp -q -i "$KEY" icons/estaciones/* "$HOST:${WEBDIR}/icons/estaciones/"
scp -q -i "$KEY" icons/lineas/* "$HOST:${WEBDIR}/icons/lineas/"
scp -i "$KEY" templates/*.html "$HOST:${WEBDIR}/templates/"
scp -i "$KEY" icons/dev/*.svg "$HOST:${WEBDIR}/icons/dev/"
ssh -i "$KEY" "$HOST" "mkdir -p ${WEBDIR}/fonts"
scp -i "$KEY" fonts/* "$HOST:${WEBDIR}/fonts/"
# Scraper (metrobus-push, /home/ubuntu): push_metrobus.py (escribe el estado Metrobus) +
# metrobus_scrape_cache.py -- push_metrobus.py lo importa, y este servicio corre APARTE del web
# (systemd metrobus-push), así que necesita su propia copia o truena el import al arrancar.
scp -i "$KEY" push_metrobus.py metrobus_scrape_cache.py "$HOST:/home/ubuntu/"
# Feed Mexibus (/opt/geomb-afect): via /tmp + sudo
scp -i "$KEY" mexibus_afectaciones.py "$HOST:/tmp/mexibus_afectaciones.py"
ssh -i "$KEY" "$HOST" "sudo cp /tmp/mexibus_afectaciones.py ${FEEDDIR}/mexibus_afectaciones.py && rm -f /tmp/mexibus_afectaciones.py"

echo ">> 4/5  Prueba del parser (#ampliacion -> L3A) ..."
ssh -i "$KEY" "$HOST" "/home/ubuntu/venv/bin/python ${FEEDDIR}/mexibus_afectaciones.py --test | sed 's/^/     /'" || true

echo ">> 5/5  Reiniciando servicios ..."
ssh -i "$KEY" "$HOST" "sudo systemctl restart metrobus-web.service metrobus-push.service mexibus-afectaciones.service && sleep 2 && systemctl is-active metrobus-web.service metrobus-push.service mexibus-afectaciones.service | sed 's/^/     /'"

echo ">> Verificacion:"
curl -s -o /dev/null -w "     /admin/afectacion -> HTTP %{http_code}\n" "https://geomb.duckdns.org/admin/afectacion" || true
curl -s -o /dev/null -w "     /api/tts/paquete -> HTTP %{http_code} (400 = vivo, sin textos)\n" -X POST -H "Content-Type: application/json" -d '{"textos":[]}' "https://geomb.duckdns.org/api/tts/paquete" || true
curl -s -o /dev/null -w "     /privacy -> HTTP %{http_code}\n" "https://geomb.duckdns.org/privacy" || true
curl -s -o /dev/null -w "     /icons/dev/ag_developments_naranja_oscuro.svg -> HTTP %{http_code}\n" "https://geomb.duckdns.org/icons/dev/ag_developments_naranja_oscuro.svg" || true
echo "     panel actual:"; curl -s "https://geomb.duckdns.org/data/afectaciones_mexibus.json" | sed 's/^/       /'; echo
# El token NO se imprime (quedaba en capturas de pantalla e historial). Solo se confirma que existe;
# para verlo, entra al server y corre: grep ^ADMIN_TOKEN= /home/ubuntu/geomb.env
echo ">> ADMIN_TOKEN:"
ssh -i "$KEY" "$HOST" 'grep -q "^ADMIN_TOKEN=." /home/ubuntu/geomb.env && echo "     configurado (no se muestra)" || echo "     FALTA"'
echo ">> Limpiando carpeta suelta /home/ubuntu/backend ..."
ssh -i "$KEY" "$HOST" 'rm -rf /home/ubuntu/backend'
echo ">> Listo. Abre en el celular:  https://geomb.duckdns.org/admin/afectacion"
