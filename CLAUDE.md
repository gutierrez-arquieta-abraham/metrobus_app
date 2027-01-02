# CLAUDE.md — Backend GeoMB (metrobus_app)

Backend del proyecto **GeoMB** (app Android de transporte CDMX/Edomex: Metrobús L1–L7, Mexibús, Mexicable).
Sirve la web + datos en vivo + afectaciones + push FCM. Producción: `https://geomb.duckdns.org` → **Oracle Cloud** (Ubuntu 24.04, región Querétaro, 45 GB de disco, 11 GB RAM),
desde ene-2027. El **EC2 de AWS** (IP 78.14.99.249) queda como **respaldo**: mismo layout, se activa moviendo la IP en DuckDNS
(la app siempre llama a `geomb.duckdns.org`). Detalle de la migración e instalación desde cero: `docs/SESION_2027-01_oracle.md`.

## Arquitectura (3 servicios systemd en el servidor)
- **`metrobus-web.service`** → `app.py` (Flask, corre con `gunicorn app:app` en `127.0.0.1:8000`).
  - Ubicación en el server: `/home/ubuntu/metrobus_app` · env: `/home/ubuntu/geomb.env` (+ drop-in `kyc.conf` con llaves Didit).
  - Sirve: `/` (index.html), `/data/vehicles.json` (posiciones en vivo, feed Sonda GTFS-rt), `/data/routes.json`,
    `/data/afectaciones_mexibus.json` (panel, ver abajo), `/data/modelos.csv`, `/health`.
  - Blueprints: `didit_backend.py` (KYC `/api/didit/*`), `tts_backend.py` (voz Polly/Fish `/api/tts` y paquete `.zip` `POST /api/tts/paquete`; caché PERMANENTE de mp3 en `TTS_CACHE` = `/home/ubuntu/metrobus_app/tts_cache`, cada frase se sintetiza una sola vez para todos los dispositivos; se sirve una copia NORMALIZADA `<clave>.n1.mp3` a `TTS_LUFS` = −16 LUFS, 64 kbps mono 24 kHz (`TTS_BITRATE`; ffmpeg de `imageio-ffmpeg`), hecha desde el crudo sin volver a sintetizar; el crudo se BORRA después por espacio salvo `TTS_GUARDAR_CRUDO=1` — `tools/compactar_tts_cache.py` hace lo mismo con lo ya guardado. **Disco:** Oracle tiene 45 GB; en el EC2 (6.7 GB) el disco lleno hace fallar las frases nuevas (502) y Fish cobra igual; journald limitado a 150 MB. **Audios importados:** si falta una frase, antes de sintetizar se busca en `TTS_IMPORTADOS` (= `tts_cache/importados`, el `.zip` que exporta la app descomprimido ahí) por voz + `String.hashCode()` del texto y se copia a la caché), `admin_afect.py` (panel afectaciones),
    `account_deletion.py` (`GET /privacy`, `GET/POST /delete-account(/confirmar)`, `POST /api/account/delete` — cumplimiento Google Play).
- **`metrobus-push.service`** → `push_metrobus.py` (en Oracle corre **desde el repo**, `WorkingDirectory=/home/ubuntu/metrobus_app`,
  porque importa `detector_proximidad`/`device_alertas` y la base `device_alertas.db` debe ser la misma que la del web; en el EC2
  era una copia en `/home/ubuntu`). Raspa el estado de Metrobús (gov) + elevadores/mantenimiento,
  empuja por FCM (topic `afectaciones`) **y escribe `metrobus_app/data/afect_metrobus.json`** (estado persistente para el panel).
- **`mexibus-afectaciones.service`** → `mexibus_afectaciones.py` en `/opt/geomb-afect`. Sondea 3 feeds RSS.app de SITRAMYTEM →
  FCM + escribe `data/afectaciones_mexibus.json`. poll 60 s. Regla: `#ampliación` + línea 3 ⇒ **L3A (113)**.
  **Avisos informativos** (no bloquean ruteo ni tapan una afectación real): `Horario extendido`, `Horario reducido`,
  `Horario especial` (incl. «Te compartimos los horarios de servicio…»), `Modificaciones programadas`. Vigencia por las
  FECHAS del texto (se publican días antes), hasta las 04:00 del día siguiente a la última; sin fechas, 12 h. Sin línea
  («#Mexibús y #Mexicable», cuenta de Mexicable) ⇒ todas las líneas del sistema, **un solo push** (`general`).
  **Imagen adjunta** (media:content de X o Facebook): se descarga UNA vez a `AFECT_IMG_DIR` (default
  `data/imagenes_avisos/`, junto a `AFECT_MXB_OUT`) y sale como `"imagen": "/data/imagen_aviso/<sha1>.jpg"` (la sirve
  `app.py`; la app nunca pide a X/Facebook). `RSS_URL_METROBUS` (en `/opt/geomb-afect/.env`): feeds de Metrobús, de los
  que solo se toman avisos informativos (lo demás ya lo da el estado oficial de `push_metrobus`).

nginx (Certbot/Let's Encrypt) termina el TLS y hace proxy a gunicorn. `firebase.json` y llaves viven **solo en el servidor** (Oracle / EC2).

## Jornadas por route_id (letrero de las unidades)
`jornadas_backend.py` completa `line`/`origen`/`destino` de **cada** unidad de `/data/vehicles.json` (la app solo lo consume):
1. `data/routes.json` (catálogo con trazo) → 2. `data/jornadas.json` (todas las rutas del **GTFS estático** de Sonda; lo
genera el server, como mucho cada 6 h, con la liga del correo de Sonda, `partnerValidation` o `MB_STATIC_URL`; **ignorado en git**,
semilla versionada en `data/jornadas_inicial.json`) →
3. **aprendido del tiempo real** para route_id que no vienen en ningún catálogo = **circuitos emergentes** por manifestaciones
(salen con `"emergente": true`; las cuentas se reinician al cambiar de día CDMX, pero la jornada aprendida se **guarda
para siempre** por route_id en `memoria` y sale desde la primera lectura cuando ese circuito vuelve; si el route_id se reusa
para otro circuito, lo aprendido ese día la reemplaza en 1–2 min). Estado en `data/jornadas_rt.json`
(ignorado en git). Datos: `data/jornadas_estaciones.json` (estaciones L1–L7 de la app) y `data/patios.json` (unidades guardadas
no enseñan); regenerarlos si cambian en la app. Tests: `test_jornadas_backend.py`.

## Panel de afectaciones = fusión al vuelo (no archivo estático)
`app.py` calcula `/data/afectaciones_mexibus.json` en **cada request**, mezclando por línea 3 fuentes:
1. Feed Mexibús — `AFECT_MXB_OUT` (= `data/afectaciones_mexibus.json`, lo escribe `mexibus_afectaciones.py`).
2. Estado Metrobús — `data/afect_metrobus.json` (lo escribe `push_metrobus.py`).
3. **Overrides manuales** — `data/afect_manual.json` (los escribe `admin_afect.py`).

El manual **gana** mientras no venza. Si una línea trae varias afectaciones a la vez, se **combinan** en una fila
(junta estado/lugar/info con ` / ` y ` · `). La app Android (`AfectacionesMexibus`) ingiere cualquier línea (Metrobús 1–7 y Mexibús 10X+).

## Aviso manual (admin) + seguridad mTLS
- `admin_afect.py`: formulario móvil `GET/POST /admin/afectacion`. Empuja FCM (reusa `push_metrobus._push`) y escribe el override
  con `expira = min(now + AFECT_DUR_H h, 23:59 CDMX)` (default 7 h). Cubre Metrobús L1–L7 y Mexibús/ramales (Mexicable no).
- **Auth por certificado cliente (mTLS)**, no token: el panel vive en `https://geomb.duckdns.org:8443/admin/afectacion`
  (nginx `ssl_verify_client on`, CA propia en `/etc/nginx/certs/geomb-admin-ca.crt`). `/admin` está **bloqueado (404) en el `:443`**
  para que no se pueda falsear el header. El cliente importa `geomb-admin.p12` (llave dedicada, NO la .jks de firma del APK).
  Flask confía en `X-Client-Verify: SUCCESS` (lo pone nginx). `ADMIN_TOKEN` solo como respaldo local. Puerto 8443 abierto en la Security List de Oracle / el SG de AWS. La **misma CA** en los dos servidores ⇒ el mismo `geomb-admin.p12` entra en ambos (CN `GeoMB Admin CA`, cert cliente `abraham-admin`, vence dic-2028).

## Bloqueos por dispositivo y red (`admin_bloqueos.py`)
Panel `https://geomb.duckdns.org:8443/admin/bloqueos` (mismo mTLS): bloquea un **dispositivo** (header `X-Device-ID`, ID aleatorio
de la instalación) o una **red** (IP o CIDR, máximo /16; nunca privadas/loopback). `gate_bloqueos` (before_request) responde
**403 `{"error":"acceso_bloqueado","motivo"}`** a `/data/*` y `/api/*`; libres siempre `/data/acceso.json`, `/data/version.json` y
`/api/account/delete`. La app consulta `/data/acceso.json` al arrancar (`AccesoBloqueado`) y muestra un aviso fijo. Datos en
`data/bloqueos.json`; "vistos recientemente" solo en memoria. La IP sale de la última entrada de `X-Forwarded-For` (el nginx
del servidor la fija con `$remote_addr`, config en `sites-available/geomb` y `geomb-admin`); `X-Real-IP` solo de respaldo (nginx no
lo pone: podría venir del cliente). Tests: `test_admin_bloqueos.py`.
Base legal: Términos → "Usos no permitidos", "Cita de la fuente", "Actualizaciones obligatorias", "Suspensión y bloqueo".

## Superusuarios (`admin_supervisores.py`)
Supervisores / bases de patio con **su propio certificado** (misma CA; `tools/emitir_cert_supervisor.sh` donde esté la
llave de la CA). Se les reconoce por el CN que nginx manda en `X-Client-DN` (`proxy_set_header X-Client-DN $ssl_client_s_dn;`
en el sitio :8443 — **obligatorio antes de dar de alta al primero**; sin él y con supervisores, se niega todo certificado).
Admin = CN en `ADMIN_CNS` (default `abraham-admin`) o `ADMIN_TOKEN`. Alta en `/admin/supervisores` (líneas + permisos:
avisos, trazos, unidades, preferencia); el supervisor entra a `/admin/sup`. `gate_roles_admin` (before_request) limita
/admin/* por rol; un certificado sin alta recibe 403. **Unidades** guardadas/fuera de servicio (`data/unidades_estado.json`,
por `label`, hasta 23:59 CDMX o N días) se quitan de `/data/vehicles.json`. **Preferencia**: sus dispositivos/cuentas nunca
se bloquean. Tests: `test_admin_supervisores.py`.

## Interruptores de servicio (`admin_servicio.py`)
Panel `https://geomb.duckdns.org:8443/admin/servicio` (mismo mTLS): **ubicaciones de las unidades** (apagado ⇒
`/data/vehicles.json` responde `[]`, sin caché; las afectaciones y demás `/data/*` siguen) y **web en soporte**
(encendido ⇒ `GET /` responde 503 con aviso de mantenimiento; `/privacy`, `/terms`, `/delete-account`, `/data/*` y
`/api/*` siguen). Para ver el mapa web en soporte: botón "Ver la web como admin" (`/admin/servicio/ver-web`, cookie
firmada HMAC de 12 h). Estado en `data/servicio.json`, llave en `data/servicio_llave` (ambos fuera de git). Archivo
ausente o inválido ⇒ todo abierto. Tests: `test_admin_servicio.py`.

## Horarios especiales desde la imagen de avisos (`horarios_aviso.py`)
Los avisos de horario (`Horario especial/extendido/reducido`) traen la tabla SOLO en la imagen. Un hilo del web (cada
`HORARIOS_IA_CADA_S`, 300 s; `HORARIOS_IA=0` lo apaga) lee cada imagen nueva con el lector disponible
(`HORARIOS_LECTOR` = `auto` | `ia` | `ocr` | `manual`; auto = IA si hay llave, si no OCR):
**OCR gratuito** `horarios_ocr.py` (Tesseract `apt install tesseract-ocr tesseract-ocr-spa` + Pillow; aísla la letra blanca,
empareja cada «HH:MM a HH:MM» con la terminal escrita encima y la línea por el catálogo; avisos en frase de Mexicable
⇒ L1/L2 en cada fecha mencionada; tests con imágenes reales en `pruebas_datos/`, `test_horarios_ocr.py`) o
**Claude** (API de Anthropic, visión, `HORARIOS_IA_MODELO` default `claude-opus-5-6`, JSON con esquema,
`fallbacks: "default"`). Deja una **propuesta**
(`data/horarios_propuestas.json`) validada contra `data/horarios_terminales.json` (terminales de `assets/horarios.json`
de la app; regenerarlo si cambia) + alerta al admin. **Nada se publica sin aprobar** en `:8443/admin/horarios` (imagen +
tabla editable). Lo aprobado va a `data/horarios_temporales.json` y se sirve en `/data/horarios_temporales.json`
(desde ayer CDMX); la app (`HorariosTemporales`) lo aplica en lugar del horario normal SOLO esas fechas y en las rutas
cuya terminal de salida casa. Llave de IA (opcional): `ANTHROPIC_API_KEY` en `geomb.env` (solo servidor); sin IA ni
Tesseract el panel sirve para capturar a mano. Dependencia `Pillow` (requirements); `anthropic` solo si se usa la IA (no va en requirements). Tests:
`test_horarios_aviso.py` (IA simulada), `test_horarios_ocr.py`.

## Avisos de GeoMB desde Instagram (`avisos_instagram.py`)
Lo que se publica en la cuenta de Instagram del proyecto con el hashtag `INSTAGRAM_HASHTAG` (default `#AvisoGeoMB`)
se manda **solo y a todos**: push FCM al tema `actualizaciones` con `tipo: "aviso_geomb"` (id, titulo = primera línea
sin hashtags, texto, imagen) y queda en `GET /data/avisos_geomb.json` (vigentes `INSTAGRAM_VIGENCIA_H`, 72 h) para
que la app lo muestre como **ventana emergente** al abrir, una vez por aviso (`AvisosGeoMB` en la app). La cuenta se
lee con un feed de rss.app: `INSTAGRAM_RSS_URL` en `geomb.env` (sin ella no corre); hilo del web cada
`INSTAGRAM_CADA_S` (60 s). La primera lectura solo marca lo ya publicado (no manda avisos viejos) y se ignoran
publicaciones de más de 72 h. La imagen se baja una vez, se recodifica a JPEG con Pillow y sale en
`/data/imagen_aviso/<sha1>.jpg`. Si el envío falla, alerta al admin. Estado en `data/avisos_geomb.json` (fuera de git).
Tests: `test_avisos_instagram.py`.

## Caducidad de afectaciones
`MXB_ESTADO_TTL` (min, default 420 = 7 h; usar 300–540 para 5–9 h) **y tope duro a las 23:59 CDMX** del día del post
(`_fin_del_dia_local`, `zoneinfo America/Mexico_City`). Aplica al feed Mexibús, al estado Metrobús y a los overrides manuales.

## Deploy
- **Oracle:** el código es un clon de git en `/home/ubuntu/metrobus_app`. Actualizar = `git pull origin master` + copiar
  `mexibus_afectaciones.py` a `/opt/geomb-afect/` si cambió + `sudo systemctl restart metrobus-web metrobus-push mexibus-afectaciones`
  (comandos en `docs/SESION_2027-01_oracle.md`). gunicorn con **1 worker** (`-w 1 --threads 8`): los hilos de sondeo viven en el
  proceso; con varios workers se duplicarían.
- **EC2 (respaldo):** `deploy_backend.sh` (desde una PC con la llave `.pem`): scp a las 3 rutas + reinicia los 3 servicios + `--test` del parser + verificación HTTP.
- El **venv** `/home/ubuntu/venv` ya trae todas las deps. **No** usar el pip del sistema (Ubuntu lo bloquea, PEP 668). Usar `/home/ubuntu/venv/bin/pip`.
- `.env` de systemd: comentarios **en su propia línea** (systemd no ignora comentarios en línea).

## Seguridad — NO commitear
`.gitignore` ya excluye: `*.pem`, `*.p12`, `*.key`, `*.jks`, `firebase.json`, `*.env` (salvo `.env.example`), `kyc_store.json`.
Nunca poner llaves/tokens en el repo ni en claro. Los secretos viven en `geomb.env` / `/opt/geomb-afect/.env` / `firebase.json`, solo en el servidor.

## Pendientes backend
- L2 Express: capturar patrón de paradas.
- Integrar TripUpdates GTFS-rt de Metrobús (arribos por estación, unidades sin GPS).
- Limpiar unidades fantasma también en el server (hoy el filtro es del cliente).
