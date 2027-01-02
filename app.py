# ============================================================
# MÓDULO   : app.py   (servidor web Flask)
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
#
# DESCRIPCIÓN:
#
# Es el PROGRAMA PRINCIPAL del servidor (servicio metrobus-web). Con Flask:
#   - sirve la web (index.html) y los datos en /data/*;
#   - expone /data/vehicles.json con las posiciones EN VIVO de las unidades
#     (las baja de la API oficial de Sonda cada pocos segundos);
#   - arma /data/afectaciones_mexibus.json MEZCLANDO al vuelo el feed Mexibús,
#     el estado Metrobús y los avisos manuales (FEED_AFECT/FEED_METRO/MANUAL_AFECT);
#   - registra los "blueprints" (piezas): didit_backend (KYC), tts_backend
#     (voz Polly) y admin_afect (panel de afectaciones a mano).
#
# Corre con gunicorn (app:app) detrás de nginx. La docstring de abajo detalla
# las variables de entorno.
# ============================================================
"""
Metrobús CDMX — mapa en tiempo real (proceso único, listo para desplegar)
==========================================================================
Sirve la web (index.html + data/) y expone /data/vehicles.json con las
posiciones en vivo de las unidades.
Fuente de datos en vivo — API oficial de Sonda:
  Cada REFRESH_SECONDS hace POST a partnerValidation con usuario/senha y
  obtiene una urlRealTime fresca (el .proto, válido 10 min). Luego el poll
  descarga ese .proto cada POLL_SECONDS. Totalmente automático en la nube.
Catálogo de modelos:
  /data/modelos.csv sirve el catálogo (economico,marca,modelo). Si defines
  MODELOS_SHEET_URL (CSV publicado de un Google Sheet) lo proxea; si no,
  sirve data/modelos.csv del repo.
Push (FCM) — NUEVO:
  Si defines FIREBASE_CREDENTIALS_JSON, arranca el monitor de afectaciones /
  elevadores / mantenimiento (push_metrobus.iniciar_monitor). Si no está
  configurado o falta la dependencia, el servidor de unidades funciona igual.
Variables de entorno:
  PORT               (lo pone la plataforma; local 8000)
  PARTNER_USER       usuario de la API GTFS de Sonda
  PARTNER_PASS       contraseña (senha) de la API GTFS de Sonda
  MODELOS_SHEET_URL  (opcional) CSV publicado de un Google Sheet con modelos
  MB_RT_URL          (opcional/fallback) link .proto de 12 h ya firmado
  ADMIN_TOKEN        (opcional/fallback) token para POST /admin/rt_url
  FIREBASE_CREDENTIALS_JSON  (opcional) service account de Firebase para el push
  ACCOUNT_DELETE_BASE_URL    (opcional) dominio público para el enlace de /delete-account por
                             correo; default https://geomb.duckdns.org. Reusa GMAIL_ADDRESS/
                             GMAIL_APP_PASSWORD y GOOGLE_APPLICATION_CREDENTIALS/
                             FIREBASE_CREDENTIALS_JSON (ver account_deletion.py), ninguna
                             credencial nueva.
Ejecutar:  python app.py
"""
import email
import gzip
import hashlib
import imaplib
import json
import os
import re
import threading
import time
from datetime import datetime
import requests
from flask import Flask, Response, abort, jsonify, request, send_from_directory
from google.transit import gtfs_realtime_pb2

# --- Push (FCM) opcional: no rompe el servidor si falta la dependencia/credencial ---
try:
    from push_metrobus import iniciar_monitor, enviar_actualizacion
    _PUSH_DISPONIBLE = True
except Exception as _e_push:
    _PUSH_DISPONIBLE = False

    def enviar_actualizacion(*_a, **_k):   # no-op si el push no está disponible
        pass

# Alertas de proximidad de unidades guardadas (registro de token/preferencia; el detector y el
# envío FCM llegan en una etapa posterior, ver device_alertas.py). Sin credencial ni dependencia
# externa -- es solo SQLite, así que no necesita el mismo try/except que el bloque de arriba.
import device_alertas

# Jornada (línea, origen, destino) de cada route_id: catálogo -> GTFS estático -> aprendida del
# tiempo real (circuitos emergentes por manifestaciones). Ver jornadas_backend.py.
try:
    import jornadas_backend
    _JORNADAS_DISPONIBLE = True
except Exception as _e_jor:
    _JORNADAS_DISPONIBLE = False

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(APP_DIR, 'data')
# Panel de afectaciones: el feed (mexibus_afectaciones) escribe FEED_AFECT; los avisos
# manuales (admin_afect) van a MANUAL_AFECT con 'expira'. /data/afectaciones_mexibus.json
# se sirve MEZCLANDO ambos (el manual gana mientras no venza). Ajusta AFECT_MXB_OUT si el
# feed escribe en otra ruta.
FEED_AFECT = os.environ.get('AFECT_MXB_OUT', '').strip() or os.path.join(DATA_DIR, 'afectaciones_mexibus.json')
FEED_METRO = os.environ.get('AFECT_MTB_OUT', '').strip() or os.path.join(DATA_DIR, 'afect_metrobus.json')
MANUAL_AFECT = os.environ.get('AFECT_MANUAL_FILE', '').strip() or os.path.join(DATA_DIR, 'afect_manual.json')
POLL_SECONDS = int(os.environ.get('POLL_SECONDS', '15'))
RENEW_EVERY_SECONDS = int(float(os.environ.get('RENEW_HOURS', '11.5')) * 3600)
WAIT_FOR_EMAIL_SECONDS = 180
CHECK_EVERY_SECONDS = 10
IMAP_HOST = 'imap.gmail.com'
SENDER_FILTER = 'sinopticoplus.com'
RETRY_ON_ERROR_SECONDS = int(os.environ.get('RETRY_SECONDS', '600'))
PARTNER_URL = os.environ.get('PARTNER_URL',
                             'https://metrobus-gtfs.sinopticoplus.com/gtfs-api/partnerValidation')
REFRESH_SECONDS = int(os.environ.get('REFRESH_SECONDS', '540'))
MODELOS_SHEET_URL = os.environ.get('MODELOS_SHEET_URL', '').strip()
BROWSER_HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'),
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
    'Referer': 'https://metrobus-gtfs.sinopticoplus.com/',
    'Origin': 'https://metrobus-gtfs.sinopticoplus.com',
}
_state_lock = threading.Lock()
_rt_url = os.environ.get('MB_RT_URL', '').strip() or None
_vehicles_json = None
# Versión comprimida y ETag del payload actual (se calculan UNA vez por actualización del feed, no
# por petición): en roaming/redes lentas el JSON crudo (~200 KB) pesa 8-9 veces más que en gzip, y
# un 304 (feed sin cambios desde la última consulta del cliente) no manda cuerpo.
_vehicles_gz = None
_vehicles_etag = None
_vehiculos_n = None   # unidades en el último feed (para /admin)
_last_update_ts = None
# GTFS ESTÁTICO de Sonda (liga S3 de 12 h que llega en el mismo correo que la del tiempo real, o la que
# devuelva partnerValidation): se baja cuando cambia y regenera data/jornadas.json.
_static_url = os.environ.get('MB_STATIC_URL', '').strip() or None
STATIC_CHECK_SECONDS = int(os.environ.get('STATIC_CHECK_SECONDS', '1800'))
_jornadas = None
app = Flask(__name__, static_folder=None)

# Endpoints KYC (Didit): /api/didit/session, /webhook, /status. APAGADOS por omisión desde dic-2026:
# la app ya verifica en el teléfono y /status devolvía el nombre verificado de cualquier uid sin
# autenticación. Solo se registran con DIDIT_ENABLED=1 en el entorno (no hacerlo sin antes proteger
# las rutas). account_deletion._borrar_kyc sigue importando didit_backend como módulo para borrar
# kyc_store.json al eliminar una cuenta: eso no depende de que el blueprint esté registrado.
if os.environ.get('DIDIT_ENABLED', '').strip() == '1':
    try:
        from didit_backend import didit_bp
        app.register_blueprint(didit_bp)
    except Exception as _e:
        print(f'[didit] blueprint no cargado: {_e}', flush=True)
else:
    print('[didit] blueprint desactivado (DIDIT_ENABLED != 1)', flush=True)

# Voz TTS (AWS Polly, voz Mia): /api/tts. Requiere tts_backend.py + boto3 + credenciales AWS/Polly.
try:
    from tts_backend import tts_bp
    app.register_blueprint(tts_bp)
except Exception as _e:
    print(f'[tts] blueprint no cargado: {_e}', flush=True)

# Panel admin para mandar afectaciones A MANO: GET/POST /admin/afectacion (form web mobile).
# Protegido por mTLS (certificado cliente), con ADMIN_TOKEN como respaldo -- ver admin_afect.py.
# Se importa el MÓDULO completo (no solo el blueprint): admin_notificar_actualizacion() reusa
# su _token_ok() para aceptar el MISMO certificado cliente ahí, en vez de duplicar el criterio.
try:
    import admin_afect
    app.register_blueprint(admin_afect.admin_afect_bp)
    _ADMIN_AFECT_DISPONIBLE = True
except Exception as _e:
    _ADMIN_AFECT_DISPONIBLE = False
    print(f'[admin_afect] blueprint no cargado: {_e}', flush=True)

# Editor de trazos temporales (desvíos/servicios de apoyo con mapa): GET /admin/trazos,
# POST /admin/trazos/guardar. Mismo mTLS que /admin/afectacion -- ver admin_trazos.py.
# /data/rutas_temporales.json (abajo) sirve lo que guarda este panel.
try:
    import admin_trazos
    app.register_blueprint(admin_trazos.admin_trazos_bp)
    _ADMIN_TRAZOS_DISPONIBLE = True
except Exception as _e:
    _ADMIN_TRAZOS_DISPONIBLE = False
    print(f'[admin_trazos] blueprint no cargado: {_e}', flush=True)

# Versión mínima requerida (actualización obligatoria): GET /admin/version, POST
# /admin/version/guardar -- ver admin_version.py. GET /data/version.json y el
# 'before_request' de abajo (gate_version_minima) lo usan para bloquear clientes atrasados.
try:
    import admin_version
    app.register_blueprint(admin_version.admin_version_bp)
    _ADMIN_VERSION_DISPONIBLE = True
except Exception as _e:
    _ADMIN_VERSION_DISPONIBLE = False
    print(f'[admin_version] blueprint no cargado: {_e}', flush=True)

# Bloqueo de acceso por dispositivo (X-Device-ID) y por red (IP/CIDR): GET /admin/bloqueos,
# POST /admin/bloqueos/guardar, GET /data/acceso.json -- ver admin_bloqueos.py. El
# 'before_request' gate_bloqueos de abajo rechaza (403) /data/* y /api/* de los bloqueados.
try:
    import admin_bloqueos
    app.register_blueprint(admin_bloqueos.admin_bloqueos_bp)
    _ADMIN_BLOQUEOS_DISPONIBLE = True
except Exception as _e:
    _ADMIN_BLOQUEOS_DISPONIBLE = False
    print(f'[admin_bloqueos] blueprint no cargado: {_e}', flush=True)

# Interruptores de servicio: ubicaciones de unidades (encendidas/apagadas) y web abierta/en soporte.
# GET /admin/servicio, POST /admin/servicio/guardar, GET /admin/servicio/ver-web -- ver admin_servicio.py.
try:
    import admin_servicio
    app.register_blueprint(admin_servicio.admin_servicio_bp)
    _ADMIN_SERVICIO_DISPONIBLE = True
except Exception as _e:
    _ADMIN_SERVICIO_DISPONIBLE = False
    print(f'[admin_servicio] blueprint no cargado: {_e}', flush=True)

# Inicio del panel (/admin), estado del servidor y mensaje a todos -- ver admin_panel.py.
try:
    import admin_panel
    app.register_blueprint(admin_panel.admin_panel_bp)

    def _en_vivo_para_panel():
        with _state_lock:
            return {'ultimo_feed_ts': _last_update_ts, 'unidades': _vehiculos_n,
                    'archivos': {'feed Mexibús': FEED_AFECT, 'estado Metrobús': FEED_METRO},
                    'manual_file': MANUAL_AFECT}
    admin_panel.registrar_fuente_en_vivo(_en_vivo_para_panel)
    # Hilo de mensajes programados (gunicorn -w 1: un solo hilo). ADMIN_MENSAJES_PROGRAMADOR=0 lo apaga.
    if os.environ.get('ADMIN_MENSAJES_PROGRAMADOR', '1').split('#', 1)[0].strip() != '0':
        admin_panel.iniciar_programador()
except Exception as _e:
    print(f'[admin_panel] blueprint no cargado: {_e}', flush=True)

# Bitácora de cambios del panel + Deshacer (ver admin_bitacora.py). Compara los archivos de estado
# antes y después de cada POST a /admin/*, así que cubre todas las secciones sin tocarlas.
try:
    import admin_bitacora as _bit

    def _modattr(nombre_mod, attr):
        import importlib
        return lambda: getattr(importlib.import_module(nombre_mod), attr)
    _bit.vigilar('servicio', _modattr('admin_servicio', 'SERVICIO_FILE'))
    _bit.vigilar('bloqueos', _modattr('admin_bloqueos', 'BLOQUEOS_FILE'))
    _bit.vigilar('versión mínima', _modattr('admin_version', 'VERSION_FILE'))
    _bit.vigilar('trazos temporales', _modattr('admin_trazos', 'RUTAS_TEMP_FILE'))
    _bit.vigilar('avisos manuales', _modattr('admin_afect', 'MANUAL_FILE'),
                 nota='Deshacer quita o restaura el aviso en el panel; la notificación que ya salió no se retira.')
    _bit.vigilar('mensajes programados', _modattr('admin_panel', 'MENSAJES_FILE'), deshacible=False)
    app.register_blueprint(_bit.admin_bitacora_bp)
    app.before_request(_bit.antes_de_peticion)
    app.after_request(_bit.despues_de_peticion)
except Exception as _e:
    print(f'[admin_bitacora] no cargada: {_e}', flush=True)

# Acciones del servidor desde el panel: reiniciar servicios (lista cerrada) y forzar actualizaciones.
try:
    import admin_acciones
    admin_acciones.registrar_callback('sonda', lambda: refresh_rt_url_from_api())
    admin_acciones.registrar_callback('gtfs', lambda: forzar_gtfs_estatico())
    app.register_blueprint(admin_acciones.admin_acciones_bp)
except Exception as _e:
    print(f'[admin_acciones] no cargado: {_e}', flush=True)

# Alertas automáticas al admin (push a sus teléfonos + correo) -- ver admin_alertas.py.
try:
    import admin_alertas
    app.register_blueprint(admin_alertas.admin_alertas_bp)
    try:
        _bit.vigilar('alertas', lambda: admin_alertas.ALERTAS_FILE)
        _bit.vigilar('supervisores', lambda: admin_supervisores.SUPERVISORES_FILE)
        _bit.vigilar('unidades', lambda: admin_supervisores.UNIDADES_FILE)
    except Exception:
        pass
    if os.environ.get('ADMIN_ALERTAS_VIGILANTE', '1').split('#', 1)[0].strip() != '0':
        admin_alertas.iniciar_vigilante()
except Exception as _e:
    print(f'[admin_alertas] no cargado: {_e}', flush=True)

# Modos de contingencia con fin automático -- ver admin_contingencia.py.
try:
    import admin_contingencia
    app.register_blueprint(admin_contingencia.admin_contingencia_bp)
    try:
        _bit.vigilar('contingencia', lambda: admin_contingencia.CONTINGENCIA_FILE, deshacible=False)
    except Exception:
        pass
    if os.environ.get('ADMIN_MENSAJES_PROGRAMADOR', '1').split('#', 1)[0].strip() != '0':
        admin_contingencia.iniciar_revision()
except Exception as _e:
    print(f'[admin_contingencia] no cargado: {_e}', flush=True)

# Horarios especiales leídos de la imagen de los avisos con IA (Claude) + revisión en el panel
# /admin/horarios; lo aprobado sale en /data/horarios_temporales.json -- ver horarios_aviso.py.
try:
    import horarios_aviso
    app.register_blueprint(horarios_aviso.horarios_aviso_bp)

    def _alerta_horarios(titulo, texto):
        import admin_alertas as _al
        return _al.enviar(titulo, texto)
    horarios_aviso.registrar(lambda: [FEED_AFECT, FEED_METRO], _alerta_horarios)
    try:
        _bit.vigilar('horarios especiales', lambda: horarios_aviso.TEMPORALES_FILE)
    except Exception:
        pass
    if os.environ.get('HORARIOS_IA', '1').split('#', 1)[0].strip() != '0':
        horarios_aviso.iniciar()
except Exception as _e:
    print(f'[horarios_aviso] no cargado: {_e}', flush=True)

# Política de privacidad + eliminación de cuenta: GET /privacy, GET/POST /delete-account(/confirmar),
# POST /api/account/delete. Requiere account_deletion.py + firebase-admin (ya es dependencia del push).
# Se importa el MÓDULO completo (no solo account_bp): device_registrar_token() de abajo reusa su
# _uid_desde_bearer() para vincular device_id<->uid -- ver _vincular_device_si_hay_sesion.
try:
    import account_deletion
    app.register_blueprint(account_deletion.account_bp)
    _ACCOUNT_DISPONIBLE = True
except Exception as _e:
    _ACCOUNT_DISPONIBLE = False
    print(f'[account] blueprint no cargado: {_e}', flush=True)

# Webhook del Lambda externo de scraping de Metrobús (mx-central-1, IP mexicana real):
# POST /internal/metrobus_scrape -- ver internal_metrobus_scrape.py. push_metrobus.py lee el
# caché que este endpoint escribe en vez de raspar él mismo, cuando el caché está fresco.
try:
    from internal_metrobus_scrape import internal_scrape_bp
    app.register_blueprint(internal_scrape_bp)
except Exception as _e:
    print(f'[internal_metrobus_scrape] blueprint no cargado: {_e}', flush=True)


# Rechaza (426 Upgrade Required) las llamadas de una app MÁS VIEJA que la versión mínima vigente
# (ver admin_version.py) -- cinturón y tirantes junto con el bloqueo que hace la propia app al
# arrancar (ActualizacionObligatoria en GeoMB), por si alguien manipula el APK para saltárselo.
# Solo mira peticiones que traen el header X-App-Version: así NUNCA afecta al mapa web
# (index.html/navegador) ni a webhooks de terceros (Didit, etc.), que no lo mandan. /admin/* se
# excluye SIEMPRE (el panel es para el staff, nunca para el cliente Android, pase lo que pase en
# ese header) y /data/version.json también -- la app necesita poder leer ESE endpoint SIEMPRE
# para enterarse de por qué la bloquearon.
# Roles del panel: admin o supervisor (certificado propio, por línea) -- ver admin_supervisores.py.
try:
    import admin_supervisores
    app.register_blueprint(admin_supervisores.admin_supervisores_bp)

    def _unidades_en_vivo():
        with _state_lock:
            p = _vehicles_json
        return json.loads(p) if p else []
    admin_supervisores._vivo['fn'] = _unidades_en_vivo
    _ADMIN_SUPERVISORES_DISPONIBLE = True
except Exception as _e:
    _ADMIN_SUPERVISORES_DISPONIBLE = False
    print(f'[admin_supervisores] no cargado: {_e}', flush=True)


@app.before_request
def gate_roles_admin():
    """/admin/*: el admin entra a todo; un supervisor solo a lo suyo; otro certificado, a nada.
       Sin el módulo queda como antes (cada sección revisa el certificado)."""
    if not request.path.startswith('/admin'):
        return None
    if not _ADMIN_SUPERVISORES_DISPONIBLE:
        return None
    return admin_supervisores.gate()


@app.before_request
def gate_bloqueos():
    """403 a /data/* y /api/* de un dispositivo o red bloqueados (ver admin_bloqueos.py). Nunca
       rompe una petición por un error propio: ante cualquier excepción, deja pasar."""
    if not _ADMIN_BLOQUEOS_DISPONIBLE:
        return None
    try:
        motivo = admin_bloqueos.gate()
    except Exception:
        return None
    return admin_bloqueos.respuesta_bloqueo(motivo) if motivo else None


@app.before_request
def gate_didit():
    """Didit apagado desde /admin/servicio: /api/didit/* responde 503 (no se crean sesiones)."""
    if not request.path.startswith('/api/didit') or not _ADMIN_SERVICIO_DISPONIBLE:
        return None
    try:
        if not admin_servicio.didit_activo():
            return Response(json.dumps({'error': 'didit_desactivado'}), status=503,
                            mimetype='application/json', headers={'Cache-Control': 'no-store'})
    except Exception:
        pass
    return None


@app.before_request
def gate_version_minima():
    if (not _ADMIN_VERSION_DISPONIBLE or request.path == '/data/version.json'
            or request.path.startswith('/admin/')):
        return None
    version = request.headers.get('X-App-Version', '').strip()
    if not version:
        return None
    try:
        actual = int(version)
    except ValueError:
        return None
    minima = admin_version.minima_vigente()
    if minima > 0 and actual < minima:
        return Response(json.dumps({'error': 'actualizacion_requerida', 'minima': minima, 'actual': actual},
                                    ensure_ascii=False), status=426, mimetype='application/json')
    return None


def log(msg):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f'[{ts}] {msg}', flush=True)


def get_rt_url():
    with _state_lock:
        return _rt_url


def set_rt_url(url):
    global _rt_url
    with _state_lock:
        _rt_url = url


def set_static_url(url):
    global _static_url
    if not url:
        return
    with _state_lock:
        _static_url = url


def get_jornadas():
    """Instancia única de jornadas_backend.Jornadas (perezosa); None si el módulo no cargó."""
    global _jornadas
    if not _JORNADAS_DISPONIBLE:
        return None
    if _jornadas is None:
        try:
            _jornadas = jornadas_backend.Jornadas(DATA_DIR)
        except Exception as e:
            log(f'[!] Jornadas no disponibles: {e}')
            return None
    return _jornadas


def static_loop():
    """Baja el GTFS estático (como mucho cada 6 h) y regenera las jornadas."""
    ultima, cuando = None, 0.0
    while True:
        try:
            with _state_lock:
                url = _static_url
            jor = get_jornadas()
            # partnerValidation entrega una liga firmada NUEVA cada ~9 min aunque el archivo sea el mismo:
            # con liga nueva, solo si ya pasaron 6 h; con la misma, cada 20 h.
            pasado = time.time() - cuando
            if url and jor and ((url != ultima and pasado > 6 * 3600) or pasado > 20 * 3600):
                resp = requests.get(url, timeout=120)
                resp.raise_for_status()
                n = jor.actualizar_estatico(resp.content)
                ultima, cuando = url, time.time()
                log(f'[OK] GTFS estático: {n} rutas en data/jornadas.json')
        except Exception as e:
            log(f'[!] Error con el GTFS estático: {e}')
        time.sleep(STATIC_CHECK_SECONDS)


def forzar_gtfs_estatico():
    """Baja el GTFS estático AHORA (botón del panel /admin/acciones), sin esperar a static_loop.
       Si no hay liga todavía, la pide a Sonda primero. Devuelve True si regeneró las jornadas."""
    try:
        with _state_lock:
            url = _static_url
        if not url and partner_config():
            refresh_rt_url_from_api()
            with _state_lock:
                url = _static_url
        jor = get_jornadas()
        if not url or not jor:
            log('[!] GTFS estático forzado: sin liga o sin jornadas')
            return False
        resp = requests.get(url, timeout=120)
        resp.raise_for_status()
        n = jor.actualizar_estatico(resp.content)
        log(f'[OK] GTFS estático (forzado desde el panel): {n} rutas')
        return True
    except Exception as e:
        log(f'[!] Error forzando el GTFS estático: {e}')
        return False


def partner_config():
    u = os.environ.get('PARTNER_USER', '').strip()
    p = os.environ.get('PARTNER_PASS', '').strip()
    return (u, p) if u and p else None


def refresh_rt_url_from_api():
    creds = partner_config()
    if not creds:
        return False
    usuario, senha = creds
    try:
        resp = requests.post(PARTNER_URL, json={'usuario': usuario, 'senha': senha},
                             headers=BROWSER_HEADERS, timeout=20)
    except Exception as e:
        log(f'[!] Error llamando partnerValidation: {e}')
        return False
    if resp.status_code != 200:
        log(f'[!] partnerValidation status {resp.status_code}: {resp.text[:120]}')
        return False
    try:
        data = resp.json()
    except Exception:
        log('[!] partnerValidation no devolvio JSON')
        return False
    url = (data.get('urlRealTime') or '').strip()
    if not url:
        log('[!] partnerValidation sin urlRealTime')
        return False
    set_rt_url(url)
    set_static_url(_liga_estatica_api(data))
    log(f'[OK] urlRealTime renovada (expira {data.get("expirationDateTime")})')
    return True


def _liga_estatica_api(data):
    """Liga del GTFS estático en la respuesta de partnerValidation, si la trae (clave con 'static'/'estatic'
       o una URL a un .zip / 'ESTATICO')."""
    if not isinstance(data, dict):
        return None
    for k, v in data.items():
        if not isinstance(v, str) or not v.startswith('http'):
            continue
        kl, vl = k.lower(), v.lower()
        if 'static' in kl or 'estatic' in kl or 'estatico' in vl or '.zip' in vl.split('?')[0]:
            return v.strip()
    return None


def api_refresh_loop():
    while True:
        try:
            refresh_rt_url_from_api()
        except Exception as e:
            log(f'[!] Error inesperado en api_refresh_loop: {e}')
        time.sleep(REFRESH_SECONDS)


def load_routes_lookup():
    with open(os.path.join(DATA_DIR, 'routes.json'), encoding='utf-8') as f:
        routes = json.load(f)
    return {r['route_id']: r for r in routes}


def fetch_and_update(routes_by_id):
    global _vehicles_json, _last_update_ts
    url = get_rt_url()
    if not url:
        log('[!] Sin urlRealTime todavia. Define PARTNER_USER/PASS, MB_RT_URL o /admin/rt_url.')
        return False
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        log(f'[!] Error descargando el feed RT: {e}')
        return False
    feed = gtfs_realtime_pb2.FeedMessage()
    try:
        feed.ParseFromString(resp.content)
    except Exception as e:
        log(f'[!] Error parseando protobuf (link caduco?): {e}')
        return False
    vehicles = []
    for entity in feed.entity:
        if not entity.HasField('vehicle'):
            continue
        v = entity.vehicle
        rid = v.trip.route_id
        r = routes_by_id.get(rid)
        if r is not None and not r.get('destino'):
            r = None
        vehicles.append({
            'id': v.vehicle.id,
            'label': v.vehicle.label,
            'plate': v.vehicle.license_plate,
            'route_id': rid,
            'line': r['line'] if r else None,
            'destino': r['destino'] if r else None,
            'origen': r['origen'] if r else None,
            'direction_id': v.trip.direction_id,
            'lat': round(v.position.latitude, 6),
            'lon': round(v.position.longitude, 6),
            'bearing': v.position.bearing,
            'speed': v.position.speed,
            'timestamp': v.timestamp,
        })
    jor = get_jornadas()
    if jor is not None:
        try:
            jor.completar(vehicles, routes_by_id)
        except Exception as e:
            log(f'[!] Error completando jornadas: {e}')
    payload = json.dumps(vehicles, ensure_ascii=False)
    crudo = payload.encode('utf-8')
    gz = gzip.compress(crudo, 6)
    etag = '"' + hashlib.sha1(crudo).hexdigest()[:20] + '"'
    global _vehicles_gz, _vehicles_etag, _vehiculos_n
    with _state_lock:
        _vehicles_json = payload
        _vehiculos_n = len(vehicles)
        _vehicles_gz = gz
        _vehicles_etag = etag
        _last_update_ts = feed.header.timestamp
    log(f'[OK] {len(vehicles)} unidades (feed timestamp {feed.header.timestamp})')
    return True


def poll_loop():
    routes_by_id = load_routes_lookup()
    while True:
        ok = False
        try:
            ok = fetch_and_update(routes_by_id)
        except Exception as e:
            log(f'[!] Error inesperado en poll_loop: {e}')
        if not ok and partner_config():
            refresh_rt_url_from_api()
        time.sleep(POLL_SECONDS)


def trigger_resend(resend_url):
    log('Solicitando reenvio del correo con el link nuevo...')
    resp = requests.get(resend_url, headers=BROWSER_HEADERS, timeout=20)
    resp.raise_for_status()
    log(f'Solicitud de reenvio enviada (status {resp.status_code}).')


def extract_static_link(html_body):
    """Liga del GTFS estático en el correo de Sonda (texto 'estático'/'static' o archivo *ESTATICO*.zip)."""
    anchors = re.findall(
        r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        html_body, re.IGNORECASE | re.DOTALL)
    for href, text in anchors:
        clean_text = re.sub('<[^<]+?>', '', text).lower()
        h = href.lower()
        if 'estatico' in h or 'estático' in clean_text or 'estatico' in clean_text or 'static' in clean_text:
            return href.replace('&amp;', '&')
    return None


def extract_realtime_link(html_body):
    anchors = re.findall(
        r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        html_body, re.IGNORECASE | re.DOTALL)
    for href, text in anchors:
        clean_text = re.sub('<[^<]+?>', '', text)
        if 'realtime' in clean_text.lower():
            return href.replace('&amp;', '&')
    return None


def fetch_latest_realtime_link(cfg, since_uid):
    imap = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        imap.login(cfg['GMAIL_ADDRESS'], cfg['GMAIL_APP_PASSWORD'])
        imap.select('INBOX')
        status, data = imap.uid('search', None, f'(FROM "{SENDER_FILTER}")')
        if status != 'OK' or not data or not data[0]:
            return None, since_uid
        uids = sorted(int(u) for u in data[0].split())
        new_uids = [u for u in uids if since_uid is None or u > since_uid]
        if not new_uids:
            return None, since_uid
        latest_uid = new_uids[-1]
        status, msg_data = imap.uid('fetch', str(latest_uid), '(RFC822)')
        if status != 'OK' or not msg_data or not msg_data[0]:
            return None, since_uid
        msg = email.message_from_bytes(msg_data[0][1])
        html_body = None
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == 'text/html':
                    charset = part.get_content_charset() or 'utf-8'
                    html_body = part.get_payload(decode=True).decode(charset, errors='ignore')
                    break
        elif msg.get_content_type() == 'text/html':
            charset = msg.get_content_charset() or 'utf-8'
            html_body = msg.get_payload(decode=True).decode(charset, errors='ignore')
        if not html_body:
            return None, latest_uid
        set_static_url(extract_static_link(html_body))
        return extract_realtime_link(html_body), latest_uid
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def renew_once(cfg, last_uid):
    trigger_resend(cfg['MB_RESEND_URL'])
    waited = 0
    while waited < WAIT_FOR_EMAIL_SECONDS:
        time.sleep(CHECK_EVERY_SECONDS)
        waited += CHECK_EVERY_SECONDS
        try:
            link, uid = fetch_latest_realtime_link(cfg, last_uid)
        except imaplib.IMAP4.error as e:
            log(f'Error IMAP: {e}')
            return last_uid
        if link:
            set_rt_url(link)
            log('Link de Realtime renovado en memoria.')
            return uid
    return last_uid


def renew_loop(cfg):
    log(f'Bot de renovacion por correo activo para {cfg["GMAIL_ADDRESS"]}.')
    last_uid = None
    while True:
        try:
            last_uid = renew_once(cfg, last_uid)
            dormir = RENEW_EVERY_SECONDS
        except Exception as e:
            log(f'Error inesperado en renew_loop: {e}')
            dormir = RETRY_ON_ERROR_SECONDS
        log(f'Durmiendo {dormir/3600:.2f} h hasta el proximo intento...')
        time.sleep(dormir)


def read_renew_config():
    cfg = {
        'GMAIL_ADDRESS': os.environ.get('GMAIL_ADDRESS', '').strip(),
        'GMAIL_APP_PASSWORD': os.environ.get('GMAIL_APP_PASSWORD', '').replace(' ', '').strip(),
        'MB_RESEND_URL': os.environ.get('MB_RESEND_URL', '').strip(),
    }
    if all(cfg.values()):
        return cfg
    return None


@app.route('/')
def index():
    # Web "en soporte" (panel /admin/servicio): aviso de mantenimiento salvo con la cookie de admin.
    if _ADMIN_SERVICIO_DISPONIBLE:
        try:
            if admin_servicio.web_cerrada_para_esta_peticion():
                return admin_servicio.pagina_soporte()
        except Exception:
            pass
    return send_from_directory(APP_DIR, 'index.html')


def _respuesta_json_eficiente(payload, gz, etag):
    """JSON con ETag (304 si el cliente ya tiene esta versión) y gzip si el cliente lo acepta.
    'no-cache' (no 'no-store'): el cliente puede guardar la copia, pero debe revalidarla siempre."""
    cab = {'Cache-Control': 'no-cache', 'Vary': 'Accept-Encoding'}
    if etag:
        cab['ETag'] = etag
        if etag in (request.headers.get('If-None-Match') or ''):
            return Response(status=304, headers=cab)
    if gz is not None and 'gzip' in (request.headers.get('Accept-Encoding') or '').lower():
        cab['Content-Encoding'] = 'gzip'
        return Response(gz, mimetype='application/json', headers=cab)
    return Response(payload, mimetype='application/json', headers=cab)


@app.route('/data/vehicles.json')
def vehicles():
    # Ubicaciones apagadas desde el panel (/admin/servicio): lista vacía, sin caché.
    if _ADMIN_SERVICIO_DISPONIBLE:
        try:
            if not admin_servicio.unidades_activas():
                return Response('[]', mimetype='application/json', headers={'Cache-Control': 'no-store'})
        except Exception:
            pass
    with _state_lock:
        payload, gz, etag = _vehicles_json, _vehicles_gz, _vehicles_etag
    if payload is None:
        return send_from_directory(DATA_DIR, 'vehicles.json', mimetype='application/json')
    # Unidades guardadas / fuera de servicio marcadas por un supervisor: no salen en el mapa.
    if _ADMIN_SUPERVISORES_DISPONIBLE:
        try:
            filtrado = admin_supervisores.filtrar_vehiculos(payload)
        except Exception:
            filtrado = None
        if filtrado is not None:
            return Response(filtrado, mimetype='application/json', headers={'Cache-Control': 'no-cache'})
    return _respuesta_json_eficiente(payload, gz, etag)


def _unicos(vals):
    """Lista de valores no vacíos, únicos y en orden (para juntar textos sin repetir)."""
    out = []
    for v in vals:
        v = (v or '').strip()
        if v and v not in out:
            out.append(v)
    return out


# Imágenes de los avisos (tablas de horarios que Mexibús/Mexicable/Metrobús publican solo en la
# foto). Las guarda mexibus_afectaciones.py al detectar el aviso (las ligas de Facebook caducan);
# la app las pide AQUÍ, nunca a X ni a Facebook (la IP del usuario no le llega a terceros).
AFECT_IMG_DIR = (os.environ.get('AFECT_IMG_DIR', '').split('#', 1)[0].strip()
                 or os.path.join(os.path.dirname(FEED_AFECT), 'imagenes_avisos'))


@app.route('/data/imagen_aviso/<nombre>')
def imagen_aviso(nombre):
    if not re.fullmatch(r'[0-9a-f]{40}\.jpg', nombre or ''):
        abort(404)
    r = send_from_directory(AFECT_IMG_DIR, nombre, max_age=7 * 86400)
    r.headers['X-Content-Type-Options'] = 'nosniff'
    return r


# Avisos de GeoMB publicados en Instagram con el hashtag del aviso: push a todos + ventana
# emergente en la app (lee /data/avisos_geomb.json al abrir) -- ver avisos_instagram.py.
try:
    import avisos_instagram

    def _alerta_instagram(titulo, texto):
        import admin_alertas as _al
        return _al.enviar(titulo, texto)
    avisos_instagram.registrar(AFECT_IMG_DIR, _alerta_instagram)
    avisos_instagram.iniciar()
except Exception as _e:
    avisos_instagram = None
    print(f'[avisos_instagram] no cargado: {_e}', flush=True)


@app.route('/data/avisos_geomb.json')
def avisos_geomb():
    avisos = avisos_instagram.vigentes() if avisos_instagram else []
    r = jsonify({"avisos": avisos})
    r.headers['Cache-Control'] = 'no-cache'
    return r


@app.route('/data/afectaciones_mexibus.json')
def afectaciones_mxb():
    """Panel de afectaciones = feed + overrides manuales (los manuales ganan mientras no
       venzan). Se calcula al vuelo; no se escribe archivo, así el feed no pisa lo manual.
       Si una línea trae varias afectaciones a la vez, se COMBINAN en una fila."""
    ahora = time.time()
    # Feed Mexibús (mexibus_afectaciones) + estado Metrobús (push_metrobus). No colisionan
    # (Mexibús 101+ vs Metrobús 1-7); cada uno ya trae su propia expiración/actualización.
    porlinea = {}   # linea -> lista de afectaciones del feed
    fuentes = (FEED_AFECT, FEED_METRO)
    if _ADMIN_SERVICIO_DISPONIBLE:
        try:
            if not admin_servicio.feed_mexibus_activo():
                fuentes = (FEED_METRO,)   # feed Mexibús apagado desde /admin/servicio
        except Exception:
            pass
    for ruta in fuentes:
        try:
            with open(ruta, encoding='utf-8') as f:
                doc = json.load(f)
            for a in doc.get('afectaciones', []):
                porlinea.setdefault(int(a.get('linea', 0)), []).append(a)
        except Exception:
            pass
    # combina varias afectaciones de la MISMA línea en una sola fila (junta estado/lugar/info)
    combinado = {}
    for ln, items in porlinea.items():
        if len(items) == 1:
            combinado[ln] = items[0]
            continue
        circ = []
        for i in items:
            if i.get('circuito'):
                circ.extend(i['circuito'])
        e = {'linea': ln,
             'estado': ' / '.join(_unicos([i.get('estado', '') for i in items])),
             'lugar': ' / '.join(_unicos([i.get('lugar', '') for i in items])),
             'info': ' · '.join(_unicos([i.get('info', '') for i in items])),
             # las afectaciones por separado: la app pinta una tarjeta por cada una (la fila
             # combinada queda para clientes viejos y para la tabla/bloqueo de ruteo)
             'partes': [dict({'estado': i.get('estado', ''), 'lugar': i.get('lugar', ''),
                               'info': i.get('info', '')}, **({'imagen': i['imagen']} if i.get('imagen') else {}))
                        for i in items]}
        imgs = [i['imagen'] for i in items if i.get('imagen')]
        if imgs:
            e['imagen'] = imgs[0]
        if circ:
            e['circuito'] = circ
        combinado[ln] = e
    # overrides manuales: reemplazan la línea completa (ganan mientras no venzan)
    try:
        with open(MANUAL_AFECT, encoding='utf-8') as f:
            manual = json.load(f)
    except Exception:
        manual = []
    for m in manual:
        try:
            if float(m.get('expira', 0)) <= ahora:
                continue   # aviso manual vencido (pasó su ventana o las 23:59)
            ln = int(m.get('linea', 0))
            a = {'linea': ln, 'estado': m.get('estado', ''),
                 'lugar': m.get('lugar', ''), 'info': m.get('info', '')}
            if m.get('circuito'):
                a['circuito'] = m['circuito']
            combinado[ln] = a
        except Exception:
            pass
    salida = {'actualizado': int(ahora),
              'afectaciones': sorted(combinado.values(), key=lambda x: x.get('linea', 0))}
    return Response(json.dumps(salida, ensure_ascii=False),
                    mimetype='application/json', headers={'Cache-Control': 'no-store'})


@app.route('/data/rutas_temporales.json')
def rutas_temporales():
    """Parches de ruta temporales (desvíos/servicios de apoyo) vigentes, escritos a mano desde
       /admin/trazos -- ver admin_trazos.py. GeoMB los fusiona en tiempo de ejecución, sin
       recompilar. Reusa admin_trazos.cargar_patches_vigentes() en vez de leer el archivo
       aquí también (mismo criterio que /admin/afectacion con admin_afect._token_ok())."""
    vigentes = admin_trazos.cargar_patches_vigentes() if _ADMIN_TRAZOS_DISPONIBLE else []
    return Response(json.dumps({'actualizado': int(time.time()), 'rutas': vigentes}, ensure_ascii=False),
                    mimetype='application/json', headers={'Cache-Control': 'no-store'})


@app.route('/data/version.json')
def version_minima():
    """versionCode mínimo vigente (ver admin_version.py) -- la app lo consulta al arrancar
       (ActualizacionObligatoria en GeoMB) para autobloquearse si está atrasada. Exento a
       propósito del gate_version_minima de arriba: la app debe poder leer esto SIEMPRE,
       incluso ya bloqueada, para saber por qué."""
    minima = admin_version.minima_vigente() if _ADMIN_VERSION_DISPONIBLE else 0
    return Response(json.dumps({'minima': minima}, ensure_ascii=False),
                    mimetype='application/json', headers={'Cache-Control': 'no-store'})


@app.route('/data/modelos.csv')
def modelos_csv():
    if MODELOS_SHEET_URL:
        try:
            resp = requests.get(MODELOS_SHEET_URL, timeout=15)
            if resp.status_code == 200 and resp.text.strip():
                return Response(resp.text, mimetype='text/csv',
                                headers={'Cache-Control': 'no-store'})
            log(f'[!] MODELOS_SHEET_URL status {resp.status_code}')
        except Exception as e:
            log(f'[!] Error leyendo MODELOS_SHEET_URL: {e}')
    try:
        return send_from_directory(DATA_DIR, 'modelos.csv', mimetype='text/csv')
    except Exception:
        return Response('economico,marca,modelo\n', mimetype='text/csv',
                        headers={'Cache-Control': 'no-store'})


@app.route('/health')
def health():
    with _state_lock:
        return {
            'rt_url_configurada': _rt_url is not None,
            'ultimo_feed_timestamp': _last_update_ts,
            'modo': 'api' if partner_config() else 'manual',
            'modelos': 'sheet' if MODELOS_SHEET_URL else 'archivo',
            'push': _PUSH_DISPONIBLE and bool(os.environ.get('FIREBASE_CREDENTIALS_JSON')),
        }


@app.route('/admin/rt_url', methods=['POST'])
def admin_set_rt_url():
    token = os.environ.get('ADMIN_TOKEN', '')
    if not token or request.headers.get('X-Admin-Token', '') != token:
        return {'ok': False, 'error': 'token invalido'}, 403
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return {'ok': False, 'error': 'url vacio'}, 400
    set_rt_url(url)
    log('MB_RT_URL actualizada via /admin/rt_url')
    return {'ok': True}


@app.route('/admin/notificar_actualizacion', methods=['POST'])
def admin_notificar_actualizacion():
    """Dispara manualmente el aviso 'actualización disponible' (mismo topic "actualizaciones"
    que usa revisar_actualizacion() al subir versión). Acepta el MISMO certificado cliente
    (mTLS, vía :8443) que /admin/afectacion -- reusa admin_afect._token_ok() en vez de duplicar
    ese criterio; si admin_afect no cargó (ver arriba), cae de vuelta al ADMIN_TOKEN de siempre."""
    autorizado = _ADMIN_AFECT_DISPONIBLE and admin_afect._token_ok()
    if not autorizado:
        token = os.environ.get('ADMIN_TOKEN', '')
        autorizado = bool(token) and request.headers.get('X-Admin-Token', '') == token
    if not autorizado:
        return {'ok': False, 'error': 'token invalido'}, 403
    data = request.get_json(silent=True) or {}
    enviar_actualizacion(data.get('titulo', 'Actualización disponible'),
                         data.get('texto', 'Hay una nueva versión de GeoMB.'))
    return {'ok': True}


def _device_id() -> str:
    return (request.headers.get('X-Device-ID') or '').strip()


def _vincular_device_si_hay_sesion(device_id: str) -> None:
    """Si esta petición trae ADEMÁS un ID token de Firebase válido (Authorization: Bearer...),
    vincula este device_id a ese uid -- ver device_alertas.vincular_device y
    account_deletion._verificar_propiedad_device (la ÚNICA forma de que la eliminación de cuenta
    pueda borrar más adelante los datos de ESTE dispositivo). Opcional y aditivo a propósito: el
    cliente Android actual todavía no manda ese header aquí, así que esto no cambia NADA para
    ningún dispositivo existente -- mismo comportamiento de siempre si el header no llega."""
    if not _ACCOUNT_DISPONIBLE:
        return
    try:
        uid = account_deletion._uid_desde_bearer()
        if uid:
            device_alertas.vincular_device(device_id, uid)
    except Exception as e:
        log(f'[!] Error vinculando device/uid (no bloqueante): {e}')


@app.route('/device/token', methods=['POST'])
def device_registrar_token():
    """Registra/actualiza el token FCM de este dispositivo (ver device_alertas.registrar_token).
    Se llama desde MensajesService.onNewToken() y al activar una alerta por primera vez -- un
    token nuevo siempre REEMPLAZA al anterior, nunca se acumulan."""
    device_id = _device_id()
    if not device_id:
        return {'ok': False, 'error': 'falta X-Device-ID'}, 400
    data = request.get_json(silent=True) or {}
    fcm_token = (data.get('fcmToken') or '').strip()
    if not fcm_token:
        return {'ok': False, 'error': 'fcmToken vacio'}, 400
    device_alertas.registrar_token(device_id, fcm_token)
    _vincular_device_si_hay_sesion(device_id)
    return {'ok': True}


@app.route('/device/alerta', methods=['POST'])
def device_actualizar_alerta():
    """Activa/actualiza la alerta de proximidad de UNA unidad guardada para este dispositivo.
    Mismo endpoint para activar y desactivar (alertaActiva=false) -- para quitar la unidad de
    Guardadas por completo se usa DELETE /device/alerta, no esto."""
    device_id = _device_id()
    if not device_id:
        return {'ok': False, 'error': 'falta X-Device-ID'}, 400
    data = request.get_json(silent=True) or {}
    economico = (data.get('economico') or '').strip()
    if not economico:
        return {'ok': False, 'error': 'economico vacio'}, 400
    device_alertas.actualizar_alerta(
        device_id, economico,
        alerta_activa=bool(data.get('alertaActiva', False)),
        radio_alerta_m=data.get('radioAlertaM'),
    )
    return {'ok': True}


@app.route('/device/alerta', methods=['DELETE'])
def device_eliminar_alerta():
    """Baja completa de la preferencia de alerta de una unidad -- se llama cuando la unidad se
    quita de 'Guardadas' por completo (no solo al apagar su alerta)."""
    device_id = _device_id()
    if not device_id:
        return {'ok': False, 'error': 'falta X-Device-ID'}, 400
    data = request.get_json(silent=True) or {}
    economico = (data.get('economico') or '').strip()
    if not economico:
        return {'ok': False, 'error': 'economico vacio'}, 400
    device_alertas.eliminar_alerta(device_id, economico)
    return {'ok': True}


@app.route('/device/ubicacion', methods=['POST'])
def device_actualizar_ubicacion():
    """Guarda la ÚLTIMA ubicación conocida de este dispositivo (ver
    device_alertas.actualizar_ubicacion) -- upsert, nunca historial. Android solo llama esto
    mientras AlertasUnidadesService está corriendo (al menos una alerta activa); este endpoint
    no vuelve a comprobar eso, solo persiste lat/lon/timestamp."""
    device_id = _device_id()
    if not device_id:
        return {'ok': False, 'error': 'falta X-Device-ID'}, 400
    data = request.get_json(silent=True) or {}
    try:
        lat = float(data.get('lat'))
        lon = float(data.get('lon'))
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'lat/lon invalidos'}, 400
    try:
        timestamp = int(data.get('timestamp'))
    except (TypeError, ValueError):
        timestamp = int(time.time())
    device_alertas.actualizar_ubicacion(device_id, lat, lon, timestamp)
    return {'ok': True}


# Archivos públicos. Antes esta ruta servía CUALQUIER archivo de la carpeta del proyecto (código .py,
# .git/, docs/, estado interno en data/); ahora solo lo que la web y la app usan de verdad.
_PUBLICOS_PREFIJOS = ('icons/', 'fonts/', 'js/')
_PUBLICOS_DATA = {
    'data/routes.json', 'data/stops.json', 'data/mexibus_mapa.json',
    'data/metrobus_estaciones.json', 'data/metrobus_trazos.json',
    'data/servicios_estaciones.json', 'data/significados_estaciones.json', 'data/empresas.csv',
}


def es_archivo_publico(path):
    p = (path or '').replace('\\', '/')
    if not p or p.startswith('/') or '..' in p.split('/') or any(s.startswith('.') for s in p.split('/')):
        return False
    return p in _PUBLICOS_DATA or p.startswith(_PUBLICOS_PREFIJOS)


@app.route('/robots.txt')
def robots_txt():
    texto = ('User-agent: *\n'
             'Disallow: /admin/\n'
             'Disallow: /api/\n'
             'Disallow: /data/\n'
             'Disallow: /device/\n'
             'Sitemap: https://geomb.duckdns.org/sitemap.xml\n')
    return Response(texto, mimetype='text/plain')


@app.route('/sitemap.xml')
def sitemap_xml():
    urls = ['/', '/privacy', '/terms', '/desarrollador', '/delete-account']
    cuerpo = ''.join(f'<url><loc>https://geomb.duckdns.org{u}</loc></url>' for u in urls)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + cuerpo + '</urlset>')
    return Response(xml, mimetype='application/xml')


@app.after_request
def cabeceras_seguridad(resp):
    # HSTS solo tiene efecto sobre HTTPS (nginx termina el TLS). Sin CSP por ahora: Google Maps
    # carga scripts, estilos e imágenes de muchos dominios y una CSP mal hecha rompería el mapa.
    resp.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    resp.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=(self)')
    return resp


@app.route('/<path:path>')
def static_files(path):
    if not es_archivo_publico(path):
        return Response('No encontrado', status=404, mimetype='text/plain')
    return send_from_directory(APP_DIR, path)


def start_background_workers():
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=static_loop, daemon=True).start()

    # Push (FCM): monitorea afectaciones/elevadores/mantenimiento y difunde por tema.
    if _PUSH_DISPONIBLE and os.environ.get('FIREBASE_CREDENTIALS_JSON'):
        try:
            iniciar_monitor()
            log('[i] Push (FCM) activo: afectaciones, elevadores y mantenimiento.')
        except Exception as e:
            log(f'[!] No se pudo iniciar el push FCM: {e}')
    else:
        log('[i] Push FCM desactivado (falta FIREBASE_CREDENTIALS_JSON o el módulo).')

    if partner_config():
        refresh_rt_url_from_api()
        threading.Thread(target=api_refresh_loop, daemon=True).start()
        log('[i] Modo API oficial activo (partnerValidation cada %ds).' % REFRESH_SECONDS)
        return
    cfg = read_renew_config()
    if cfg:
        threading.Thread(target=renew_loop, args=(cfg,), daemon=True).start()
    else:
        log('[i] Sin PARTNER_USER/PASS ni bot de correo. Usa MB_RT_URL o /admin/rt_url.')


start_background_workers()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8000'))
    log(f'Servidor escuchando en http://0.0.0.0:{port}')
    app.run(host='0.0.0.0', port=port)
