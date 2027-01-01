# Sesión 2027-01 — Migración del backend a Oracle Cloud

El EC2 de AWS quedó suspendido (un pago no se reflejó). El backend se instaló desde cero en **Oracle Cloud**
y `geomb.duckdns.org` apunta ahí. El EC2 queda como **respaldo** una vez reactivado: mismo layout, se cambia de
servidor moviendo la IP en DuckDNS (la app siempre llama a `geomb.duckdns.org`).

> Aquí NO van secretos (valores de `geomb.env`, `firebase.json`, contraseñas, IPs privadas). Solo nombres y rutas.

## Servidor
- Ubuntu 24.04 LTS, región Querétaro (`mx-queretaro-1`), **45 GB** de disco, **11 GB** RAM. Usuario `ubuntu`.
- Acceso SSH con la llave de la instancia (en Termux: `~/.ssh/oracle.key`, `chmod 600`; una llave en
  `/storage/emulated/0/...` no sirve porque Android no deja ponerle permisos privados).
- Firewall en **dos capas**: Security List de la VCN (entradas TCP 22, 80, 443, 8443; **nunca 8000**) e `iptables` dentro
  de la imagen (las de Oracle traen REJECT por defecto) → reglas ACCEPT para 80/443/8443 guardadas con `netfilter-persistent save`.
- Al mover el dominio, SSH avisa `REMOTE HOST IDENTIFICATION HAS CHANGED` (era la huella del EC2): confirmar que el dominio
  resuelve a la IP de Oracle y `ssh-keygen -R geomb.duckdns.org`.

## Layout (igual que el EC2, salvo el push)
| Pieza | Ruta |
|---|---|
| Código (clon de git, rama `master`) | `/home/ubuntu/metrobus_app` |
| venv | `/home/ubuntu/venv` (`requirements.txt` + `gunicorn`) |
| Env del web y del push | `/home/ubuntu/geomb.env` (600) |
| Firebase service account | `/home/ubuntu/firebase.json` (600) — proyecto `quickfleet-7c940db9`; llave nueva generada en la migración |
| Feed Mexibús | `/opt/geomb-afect/mexibus_afectaciones.py` + `/opt/geomb-afect/.env` (600) |
| Caché de voz | `/home/ubuntu/metrobus_app/tts_cache` (+ `importados/`) |
| CA del panel admin | `/etc/nginx/certs/geomb-admin-ca.crt` |

### Servicios systemd
- `metrobus-web`: `gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 --timeout 120 app:app`, `EnvironmentFile=/home/ubuntu/geomb.env`.
  **Un solo worker**: `app.py` arranca hilos de sondeo al importarse; con varios workers habría varios sondeos y estados.
- `metrobus-push`: `python /home/ubuntu/metrobus_app/push_metrobus.py`, `WorkingDirectory=/home/ubuntu/metrobus_app`.
  Corre **desde el repo** (en el EC2 era una copia en `/home/ubuntu`): importa `detector_proximidad` y `device_alertas`, y
  `device_alertas.db` se crea junto a `device_alertas.py` — así comparte la base con el web.
- `mexibus-afectaciones`: `python /opt/geomb-afect/mexibus_afectaciones.py`, `EnvironmentFile=/opt/geomb-afect/.env`.

### Variables (solo nombres)
- `geomb.env`: `PARTNER_USER`, `PARTNER_PASS`, `ADMIN_TOKEN`, `GOOGLE_APPLICATION_CREDENTIALS`, `TTS_CACHE`,
  `FISH_AUDIO_API_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`,
  `MB_SCRAPE_TOKEN`, `MB_RESEND_URL`, `MODELOS_SHEET_URL` (la misma Sheet pública de la app, `Config.MODELOS_SHEET_URL`).
  - **Frentes de las unidades en el mapa web:** los PNG (`icons/frontales/`) vienen en el repo, pero el catálogo
    económico→marca/modelo NO: sin `MODELOS_SHEET_URL` ni `data/modelos.csv` (copia de `GeoMB/app/src/main/assets/modelos.csv`)
    todas las unidades salen como círculo.
  - **No** poner `FIREBASE_CREDENTIALS_JSON`: haría que el web también mande push (duplicados con `metrobus-push`).
    `/health` debe decir `"push": false`.
  - Sin `AWS_*` válidas no hay voz Mia nueva (Polly); lo ya guardado o importado sí se sirve.
  - Sin `GMAIL_*` no sale el correo de confirmación de `/delete-account` (el borrado desde la app no lo usa).
- `/opt/geomb-afect/.env`: `AFECT_SOURCE=rss`, `RSS_URL` (6 feeds de RSS.app separados por coma), `RSS_URL_LINEAS`
  (línea por defecto de cada feed, mismo orden: `103,104,102,101,,` — @Mexibuslll, @MexiBus_4, @MexibusL2, Alerta de
  Tránsito L1 (FB); vacíos = @MexibusInforma y @Mexicablemx, la línea sale del texto), `GOOGLE_APPLICATION_CREDENTIALS`,
  `AFECT_MXB_OUT=/home/ubuntu/metrobus_app/data/afectaciones_mexibus.json`, `MXB_ESTADO_TTL=420`.

## nginx
- `sites-available/geomb` (:443 + redirect :80, Certbot): `location /admin/ { return 404; }`; en `location /`:
  `X-Forwarded-For $remote_addr`, `X-Client-Verify ""`, `X-Real-IP ""`, `client_max_body_size 5m`, `proxy_read_timeout 120s`.
  La config que traía la instancia NO bloqueaba `/admin` en el 443: con eso cualquiera podía mandar `X-Client-Verify: SUCCESS`.
- `sites-available/geomb-admin` (:8443): mismo certificado de Let's Encrypt, `ssl_client_certificate` = la CA,
  `ssl_verify_client on`; solo `location /admin/` hace proxy (con `X-Client-Verify $ssl_client_verify`), lo demás 404.
- Prueba: sin certificado `400`, con `geomb-admin.p12` `200`; `/admin/...` por el 443 → `404` aunque se mande el header.

## El mismo `.p12` en Oracle y en AWS
El certificado cliente no depende del servidor ni de la IP: nginx solo verifica que lo firmó la CA. La CA se sacó del propio
`.p12` (trae la cadena) y se copió a Oracle; basta copiar ese mismo `.crt` al EC2.
```
openssl pkcs12 -in geomb-admin.p12 -cacerts -nokeys -out geomb-admin-ca.crt     # (-legacy si el .p12 es viejo)
openssl x509 -in geomb-admin-ca.crt -noout -subject -fingerprint -sha256
```
CA `CN=GeoMB Admin CA`, SHA-256 `DF:92:BF:9D:AA:6D:B9:9F:69:7F:33:BD:D9:36:89:2A:6B:AD:EA:74:CE:98:EB:BB:17:92:74:16:55:C0:48:D4`.
Cert cliente `CN=abraham-admin`, vence **17-dic-2028** (renovarlo antes). El `.p12` nunca va al repo ni al chat (trae la llave privada).
El `ADMIN_TOKEN` (respaldo) debe ser el mismo en los dos servidores.

## Voz: audios importados
La caché del EC2 no estaba disponible. Se subió el `.zip` que exporta la app (Configuración → audios, `VozZip`: 1160 audios,
593 Mia + 567 Ximena) y se descomprimió en `tts_cache/importados/`. `tts_backend._desde_importados` busca ahí por
`(voz, Integer.toHexString(texto.hashCode()))` antes de sintetizar y copia el mp3 (ya normalizado) a `<clave>.n1.mp3`.
Cuando vuelva el EC2, copiar su `tts_cache/*.n1.mp3` a Oracle completa la caché (mismo nombre, sin conversión).

## Lo que se encontró en la instancia
- Un servicio viejo `geomb.service` (gunicorn en **`0.0.0.0:8000`**, venv dentro del repo, `.env` propio con
  `FIREBASE_CREDENTIALS_JSON`): expuesto hacia fuera y mandando push duplicados. Se apagó y se borró su unidad; su `.env` se movió
  a `~/respaldo_viejo/` (600).
- Sonda respondía `partnerValidation` **500** mientras seguía vigente la liga del servicio viejo (~9 min); al vencer, el servicio
  nuevo la tomó solo (reintenta cada 15 s).

## Actualizar Oracle
```
cd /home/ubuntu/metrobus_app && git pull -q origin master
sudo cp mexibus_afectaciones.py /opt/geomb-afect/        # solo si cambió
sudo systemctl restart metrobus-web metrobus-push mexibus-afectaciones
systemctl is-active metrobus-web metrobus-push mexibus-afectaciones; curl -s http://127.0.0.1:8000/health
```
Al pegar varios comandos en Termux: si uno lee la entrada (apt, nano) se come lo que sigue. Bloques largos → escribir un
script con `cat > archivo <<'FIN'` y correrlo con `bash archivo < /dev/null`.

## Pendientes
- Reactivar el EC2: CA en `/etc/nginx/certs/`, mismo `ADMIN_TOKEN`, código de master, y copiar su caché de voz a Oracle.
- Borrar las llaves viejas de la cuenta de servicio de Firebase (Google Cloud → IAM → Cuentas de servicio → Claves).
- `GMAIL_*` en `geomb.env` si se quiere el borrado de cuenta desde la web.
- La Lambda del scraper (`MB_SCRAPE_TOKEN`) vive en AWS: sin ella el push raspa Metrobús directo.
