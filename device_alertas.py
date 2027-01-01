# ============================================================
# MÓDULO   : device_alertas.py
# PROYECTO : GeoMB — Backend (EC2)
# ============================================================
#
# DESCRIPCIÓN:
#
# Almacenamiento SQLite propio (mismo criterio que ratelimit.py del asistente Gemini: archivo
# junto al módulo, sin servicio/infra nueva) para las ALERTAS DE PROXIMIDAD de unidades
# guardadas. Identificado por X-Device-ID (NUNCA por uid de Firebase Auth -- un mismo usuario
# puede tener varios dispositivos, y esta función debe funcionar sin depender de sesión).
#
# Dos tablas, separadas a propósito:
#   - device_tokens: el token FCM es un dato POR DISPOSITIVO, no por unidad guardada -- una
#     fila por device_id, nunca repetido en cada economico (mismo principio que ya se exige
#     para la ubicación: "el dispositivo tiene una última ubicación/token, independientemente
#     de cuántas unidades tenga guardadas").
#   - device_alertas: preferencia + estado de histéresis por (device_id, economico). Esta
#     etapa solo implementa el registro/actualización/baja de filas -- el detector de
#     proximidad (que lee dentro_del_radio/ultima_notificacion_ts) llega en una etapa posterior
#     (NO se implementa aquí todavía).
#   - device_ubicacion: ÚLTIMA ubicación conocida del dispositivo, UNA fila por device_id (ver
#     actualizar_ubicacion) -- nunca un historial. Independiente de cuántas unidades tenga
#     guardadas: el dispositivo tiene una sola ubicación vigente a la vez, igual criterio que
#     device_tokens para el token FCM.
#
# No construye historial: cada upsert REEMPLAZA el valor anterior, nunca se insertan filas
# nuevas para el mismo (device_id, economico) ni se conserva un registro de cambios.
# ============================================================
from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from pathlib import Path

_DB_PATH = Path(__file__).resolve().parent / "device_alertas.db"
_lock = threading.Lock()

RADIOS_VALIDOS = (250, 500, 1000)
RADIO_DEFAULT = 500


def _abrir() -> sqlite3.Connection:
    con = sqlite3.connect(_DB_PATH, timeout=5)
    con.execute(
        "CREATE TABLE IF NOT EXISTS device_tokens ("
        "  device_id TEXT PRIMARY KEY,"
        "  fcm_token TEXT NOT NULL,"
        "  actualizado_ts INTEGER NOT NULL"
        ")"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS device_alertas ("
        "  device_id TEXT NOT NULL,"
        "  economico TEXT NOT NULL,"
        "  alerta_activa INTEGER NOT NULL DEFAULT 0,"
        "  radio_alerta_m INTEGER NOT NULL DEFAULT 500,"
        "  dentro_del_radio INTEGER NOT NULL DEFAULT 0,"
        "  ultima_notificacion_ts INTEGER,"
        "  PRIMARY KEY (device_id, economico)"
        ")"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS device_ubicacion ("
        "  device_id TEXT PRIMARY KEY,"
        "  lat REAL NOT NULL,"
        "  lon REAL NOT NULL,"
        "  timestamp INTEGER NOT NULL"
        ")"
    )
    # Migración aditiva (no toca las 3 tablas de arriba ni sus filas existentes): vínculo
    # device_id -> uid de Firebase, SOLO para que la eliminación de cuenta (account_deletion.py)
    # pueda demostrar que un dispositivo es de quien pide borrarlo. Un device_id de ANTES de esta
    # tabla (ya con filas en device_tokens/device_alertas/device_ubicacion) simplemente no tiene
    # fila aquí -- eso se trata como "no se puede demostrar que es suyo" (ver
    # account_deletion._verificar_propiedad_device), NUNCA se asume ni se reconstruye esa
    # propiedad; el dispositivo sigue funcionando igual que siempre en /device/* mientras tanto.
    con.execute(
        "CREATE TABLE IF NOT EXISTS device_owner ("
        "  device_id TEXT PRIMARY KEY,"
        "  uid TEXT NOT NULL,"
        "  vinculado_ts INTEGER NOT NULL"
        ")"
    )
    return con


@contextlib.contextmanager
def _conexion():
    """Conexión que se CIERRA al salir del 'with'. Antes era 'with sqlite3.connect(...) as con:',
    que en Python hace commit/rollback pero NO cierra la conexión: cada llamada dejaba un archivo
    abierto y el proceso (metrobus-push llama esto cada minuto) llegaba a "[Errno 24] Too many open
    files", tras lo cual ya no podía abrir ni conexiones de red. Mismo commit/rollback de siempre."""
    con = _abrir()
    try:
        with con:
            yield con
    finally:
        con.close()


def _radio_valido(radio_m) -> int:
    try:
        r = int(radio_m)
    except (TypeError, ValueError):
        return RADIO_DEFAULT
    return r if r in RADIOS_VALIDOS else RADIO_DEFAULT


# ---------------------------------------------------------------- token FCM (por dispositivo)

def registrar_token(device_id: str, fcm_token: str) -> None:
    """Upsert del token FCM de este dispositivo. Reemplaza el anterior (un dispositivo tiene UN
    token vigente a la vez -- igual que ya documenta DeviceUtils.java del lado Android)."""
    if not device_id or not fcm_token:
        return
    with _lock, _conexion() as con:
        con.execute(
            "INSERT INTO device_tokens (device_id, fcm_token, actualizado_ts) VALUES (?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET fcm_token = excluded.fcm_token, "
            "actualizado_ts = excluded.actualizado_ts",
            (device_id, fcm_token, int(time.time())),
        )
        con.commit()


def token_de(device_id: str) -> str | None:
    with _lock, _conexion() as con:
        row = con.execute(
            "SELECT fcm_token FROM device_tokens WHERE device_id = ?", (device_id,)
        ).fetchone()
        return row[0] if row else None


def eliminar_token(device_id: str) -> None:
    """Se llama cuando FCM reporta que el token ya no es válido (UNREGISTERED/NOT_FOUND) -- ver
    la etapa de envío. No borra las filas de device_alertas: la preferencia del usuario se
    conserva, solo deja de poder recibir el push hasta que la app registre un token nuevo."""
    with _lock, _conexion() as con:
        con.execute("DELETE FROM device_tokens WHERE device_id = ?", (device_id,))
        con.commit()


# ---------------------------------------------------------------- alertas por unidad

def actualizar_alerta(device_id: str, economico: str, alerta_activa: bool, radio_alerta_m) -> None:
    """Upsert de la preferencia de UNA unidad guardada. Si la fila no existía, la crea con
    dentro_del_radio=0 (arranca "fuera": la primera evaluación del detector decide de verdad si
    ya está dentro, nunca se asume un estado de histéresis previo que no existió)."""
    if not device_id or not economico:
        return
    radio = _radio_valido(radio_alerta_m)
    with _lock, _conexion() as con:
        con.execute(
            "INSERT INTO device_alertas "
            "(device_id, economico, alerta_activa, radio_alerta_m, dentro_del_radio, ultima_notificacion_ts) "
            "VALUES (?, ?, ?, ?, 0, NULL) "
            "ON CONFLICT(device_id, economico) DO UPDATE SET "
            "alerta_activa = excluded.alerta_activa, radio_alerta_m = excluded.radio_alerta_m",
            (device_id, economico, 1 if alerta_activa else 0, radio),
        )
        con.commit()


def eliminar_alerta(device_id: str, economico: str) -> None:
    """Baja completa de la fila -- se llama cuando la unidad se quita de 'Guardadas' por completo
    (no solo cuando se apaga la alerta, eso es actualizar_alerta con alerta_activa=False): evita
    que queden filas huérfanas de unidades que el usuario ya ni siquiera tiene guardadas."""
    if not device_id or not economico:
        return
    with _lock, _conexion() as con:
        con.execute(
            "DELETE FROM device_alertas WHERE device_id = ? AND economico = ?",
            (device_id, economico),
        )
        con.commit()


def alertas_activas_de(device_id: str) -> list[dict]:
    """Filas con alerta_activa=1 de este dispositivo -- para que Android pueda, si lo necesita,
    confirmar el estado real del backend (no se usa todavía, queda lista para la UI)."""
    with _lock, _conexion() as con:
        rows = con.execute(
            "SELECT economico, radio_alerta_m, dentro_del_radio, ultima_notificacion_ts "
            "FROM device_alertas WHERE device_id = ? AND alerta_activa = 1",
            (device_id,),
        ).fetchall()
        return [
            {
                "economico": r[0],
                "radioAlertaM": r[1],
                "dentroDelRadio": bool(r[2]),
                "ultimaNotificacionTs": r[3],
            }
            for r in rows
        ]


def hay_alguna_alerta_activa(device_id: str) -> bool:
    with _lock, _conexion() as con:
        row = con.execute(
            "SELECT EXISTS(SELECT 1 FROM device_alertas WHERE device_id = ? AND alerta_activa = 1)",
            (device_id,),
        ).fetchone()
        return bool(row[0]) if row else False


def todas_las_alertas_activas() -> list[dict]:
    """TODAS las filas con alerta_activa=1, de TODOS los dispositivos -- para el detector de
    proximidad (ver detector_proximidad.evaluar_alertas), que evalúa cada (device_id, economico)
    de forma independiente contra UNA sola descarga del feed por ciclo, nunca dispositivo por
    dispositivo."""
    with _lock, _conexion() as con:
        rows = con.execute(
            "SELECT device_id, economico, radio_alerta_m, dentro_del_radio "
            "FROM device_alertas WHERE alerta_activa = 1"
        ).fetchall()
        return [
            {
                "device_id": r[0],
                "economico": r[1],
                "radio_alerta_m": r[2],
                "dentro_del_radio": bool(r[3]),
            }
            for r in rows
        ]


def actualizar_estado_radio(device_id: str, economico: str, dentro: bool) -> None:
    """Solo la histéresis (dentro_del_radio) -- ver detector_proximidad.evaluar_alertas. NUNCA
    toca alerta_activa/radio_alerta_m (eso lo decide el usuario desde Android, ver
    actualizar_alerta) ni ultima_notificacion_ts (esa columna se actualiza cuando de verdad se
    mande un push -- etapa posterior, todavía no implementada)."""
    with _lock, _conexion() as con:
        con.execute(
            "UPDATE device_alertas SET dentro_del_radio = ? WHERE device_id = ? AND economico = ?",
            (1 if dentro else 0, device_id, economico),
        )
        con.commit()


# ---------------------------------------------------------------- ubicación (una por dispositivo)

def actualizar_ubicacion(device_id: str, lat: float, lon: float, timestamp: int) -> None:
    """Upsert de la ÚLTIMA ubicación conocida de este dispositivo -- REEMPLAZA la anterior, nunca
    agrega una fila nueva ni conserva historial (ver el javadoc/comentario del módulo). Android
    solo llama esto mientras tiene al menos una alerta activa (AlertasUnidadesService); aquí no
    se valida eso de nuevo -- esta función solo persiste lo que se le pasa."""
    if not device_id:
        return
    with _lock, _conexion() as con:
        con.execute(
            "INSERT INTO device_ubicacion (device_id, lat, lon, timestamp) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET lat = excluded.lat, lon = excluded.lon, "
            "timestamp = excluded.timestamp",
            (device_id, float(lat), float(lon), int(timestamp)),
        )
        con.commit()


def ubicacion_de(device_id: str) -> dict | None:
    """La última ubicación conocida de este dispositivo, o None si nunca mandó una -- para que
    el futuro detector de proximidad (push_metrobus.py, etapa posterior) sepa contra qué comparar
    cada unidad con alerta activa. No se usa todavía en esta etapa."""
    with _lock, _conexion() as con:
        row = con.execute(
            "SELECT lat, lon, timestamp FROM device_ubicacion WHERE device_id = ?", (device_id,)
        ).fetchone()
        return {"lat": row[0], "lon": row[1], "timestamp": row[2]} if row else None


# ---------------------------------------------------------------- vínculo device_id <-> uid

def vincular_device(device_id: str, uid: str) -> None:
    """Asocia este device_id al uid de Firebase que demostró su identidad (ID token verificado)
    en la MISMA petición -- ver app.py:device_registrar_token/account_deletion._uid_desde_bearer.
    Es la ÚNICA fuente de verdad que account_deletion usa para decidir si puede borrar los datos
    de un dispositivo al eliminar una cuenta (ver _verificar_propiedad_device). Upsert: si el
    dispositivo ya estaba vinculado a otro uid (p. ej. un dispositivo compartido donde ahora
    inicia sesión otra persona), el vínculo se actualiza al uid autenticado AHORA -- mismo
    criterio que el resto del módulo (la fila vigente refleja el estado más reciente, nunca se
    acumula historial)."""
    if not device_id or not uid:
        return
    with _lock, _conexion() as con:
        con.execute(
            "INSERT INTO device_owner (device_id, uid, vinculado_ts) VALUES (?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET uid = excluded.uid, vinculado_ts = excluded.vinculado_ts",
            (device_id, uid, int(time.time())),
        )
        con.commit()


def propietario_de(device_id: str) -> str | None:
    """El uid vinculado a este device_id, o None si nunca se vinculó (dispositivo histórico o
    que todavía no mandó un ID token junto con su X-Device-ID)."""
    with _lock, _conexion() as con:
        row = con.execute(
            "SELECT uid FROM device_owner WHERE device_id = ?", (device_id,)
        ).fetchone()
        return row[0] if row else None


def dispositivos_de(uid: str) -> list[str]:
    """device_id vinculados a este uid (para avisar a TODOS los teléfonos del admin, ver
    admin_alertas). Vacío si el uid nunca demostró su identidad desde un dispositivo."""
    if not uid:
        return []
    with _lock, _conexion() as con:
        return [r[0] for r in con.execute(
            "SELECT device_id FROM device_owner WHERE uid = ?", (uid,)).fetchall()]


def tiene_datos(device_id: str) -> bool:
    """True si este device_id tiene AL MENOS una fila en alguna de las 3 tablas originales
    (token, alguna alerta o ubicación) -- distingue un device_id realmente inexistente (nada que
    proteger, borrarlo es un no-op seguro para cualquiera) de uno histórico sin vínculo
    registrado (sí hay datos, pero no se puede demostrar de quién son) -- ver
    account_deletion._verificar_propiedad_device."""
    with _lock, _conexion() as con:
        for tabla in ("device_tokens", "device_alertas", "device_ubicacion"):
            row = con.execute(
                f"SELECT EXISTS(SELECT 1 FROM {tabla} WHERE device_id = ?)", (device_id,)
            ).fetchone()
            if row and row[0]:
                return True
        return False


# ---------------------------------------------------------------- borrado completo (1 dispositivo)

def eliminar_todo_device(device_id: str) -> None:
    """Borra TODAS las filas de este device_id -- token FCM, alertas de proximidad (todas las
    unidades guardadas), última ubicación conocida y su vínculo de propiedad (device_owner, si
    tenía uno). Lo usa la eliminación de cuenta (ver account_deletion.py) SOLO después de haber
    verificado la propiedad del dispositivo (_verificar_propiedad_device) -- esta función en sí
    misma no vuelve a comprobar nada, confía en que el llamador ya lo hizo. Un DELETE sobre filas
    que no existen no falla -- la función es idempotente por construcción, igual que el resto de
    este módulo."""
    if not device_id:
        return
    with _lock, _conexion() as con:
        con.execute("DELETE FROM device_tokens WHERE device_id = ?", (device_id,))
        con.execute("DELETE FROM device_alertas WHERE device_id = ?", (device_id,))
        con.execute("DELETE FROM device_ubicacion WHERE device_id = ?", (device_id,))
        con.execute("DELETE FROM device_owner WHERE device_id = ?", (device_id,))
        con.commit()
