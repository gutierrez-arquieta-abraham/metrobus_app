# -*- coding: utf-8 -*-
# ============================================================
# MÓDULO   : cuentas_dispositivos.py
# PROYECTO : GeoMB — Backend
# ============================================================
#
# DESCRIPCIÓN:
#
# Vínculo ID de instalación → cuenta (uid + correo) para el panel de bloqueos: permite ver
# el correo de cada dispositivo y bloquear por cuenta.
#
# El correo NUNCA se acepta tal como lo manda la app: la app envía su ID token de Firebase
# (Authorization: Bearer) a /data/acceso.json y aquí se verifica con Google; uid y correo
# salen del token verificado. Sin sesión iniciada no se guarda nada.
#
# CONSERVACIÓN: solo mientras exista la cuenta. Se borra al eliminar la cuenta
# (account_deletion.delete_account_core → borrar_uid). Si en ese dispositivo inicia sesión
# otra cuenta, el vínculo se reemplaza (un dispositivo = la última cuenta verificada).
#
# Datos en data/cuentas_dispositivos.json (fuera de git):
#   {device_id: {"uid", "email", "visto"}}
# ============================================================

import hashlib
import json
import os
import threading
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CUENTAS_FILE = os.environ.get("CUENTAS_DISPOSITIVOS_FILE", "").split("#", 1)[0].strip() \
    or os.path.join(APP_DIR, "data", "cuentas_dispositivos.json")
ACTUALIZAR_VISTO_S = 6 * 3600     # no reescribe el archivo por cada apertura de la app

_lock = threading.Lock()
_cache = {"mtime": None, "datos": {}}
_tokens_vistos = {}               # device_id -> hash del último token verificado (solo memoria)


def _cargar():
    try:
        mtime = os.path.getmtime(CUENTAS_FILE)
    except OSError:
        return {}
    if _cache["mtime"] == mtime:
        return _cache["datos"]
    try:
        with open(CUENTAS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        d = d if isinstance(d, dict) else {}
    except Exception:
        d = {}
    _cache.update(mtime=mtime, datos=d)
    return d


def _guardar(d):
    os.makedirs(os.path.dirname(CUENTAS_FILE), exist_ok=True)
    tmp = CUENTAS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, CUENTAS_FILE)
    try:
        os.chmod(CUENTAS_FILE, 0o600)
    except OSError:
        pass
    _cache.update(mtime=os.path.getmtime(CUENTAS_FILE), datos=d)


def de(device_id):
    """{"uid", "email", "visto"} del dispositivo, o None."""
    if not device_id:
        return None
    with _lock:
        return _cargar().get(device_id)


def todos():
    with _lock:
        return dict(_cargar())


def uid_de_correo(email):
    email = (email or "").strip().lower()
    for v in todos().values():
        if (v.get("email") or "").lower() == email:
            return v.get("uid")
    return None


def _verificar(token):
    """(uid, email) del ID token verificado por Firebase, o None."""
    try:
        import firebase_admin
        from firebase_admin import auth, credentials
        if not firebase_admin._apps:
            j = os.environ.get("FIREBASE_CREDENTIALS_JSON")
            firebase_admin.initialize_app(credentials.Certificate(json.loads(j)) if j
                                          else credentials.ApplicationDefault())
        d = auth.verify_id_token(token, check_revoked=True)
        return d.get("uid"), (d.get("email") or "")
    except Exception as e:
        print(f"[cuentas] token no verificado: {type(e).__name__}", flush=True)
        return None


def registrar(device_id, cabecera_auth, verificar=None):
    """Llamado desde /data/acceso.json. Con un token válido guarda/actualiza el vínculo.
    Devuelve el uid vinculado o None."""
    if not device_id or len(device_id) > 100:
        return None
    token = cabecera_auth[7:].strip() if (cabecera_auth or "").startswith("Bearer ") else ""
    ahora = int(time.time())
    if not token:
        # Sin sesión (o sin red para pedir el token): se conserva el último vínculo, así un
        # bloqueo por cuenta no se esquiva cerrando sesión. Se reemplaza si inicia otra cuenta.
        actual = de(device_id)
        return actual.get("uid") if actual else None
    h = hashlib.sha256(token.encode()).hexdigest()
    actual = de(device_id)
    if actual and _tokens_vistos.get(device_id) == h and ahora - actual.get("visto", 0) < ACTUALIZAR_VISTO_S:
        return actual.get("uid")
    r = (verificar or _verificar)(token)
    if not r or not r[0]:
        return actual.get("uid") if actual else None
    uid, email = r
    _tokens_vistos[device_id] = h
    with _lock:
        d = dict(_cargar())
        nuevo = {"uid": uid, "email": email, "visto": ahora}
        if d.get(device_id) != nuevo:
            d[device_id] = nuevo
            _guardar(d)
    try:
        import device_alertas
        device_alertas.vincular_device(device_id, uid)
    except Exception:
        pass
    return uid


def borrar_uid(uid):
    """Quita todos los vínculos de esa cuenta (eliminación de cuenta). True si quedó limpio."""
    if not uid:
        return True
    try:
        with _lock:
            d = _cargar()
            if any(v.get("uid") == uid for v in d.values()):
                _guardar({k: v for k, v in d.items() if v.get("uid") != uid})
        try:
            import admin_bloqueos
            admin_bloqueos.olvidar_correo(uid)
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"[cuentas] no se pudo borrar: {e}", flush=True)
        return False
