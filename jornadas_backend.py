"""
jornadas_backend.py -- interpreta el route_id de cada unidad del tiempo real (feed GTFS-rt de Sonda)
y le pone su JORNADA: línea, estación inicial (origen) y estación final (destino). Así
/data/vehicles.json ya sale con letrero para todas las unidades que se pueda, y la app GeoMB solo lo
consume (antes lo resolvía cada teléfono por su cuenta: Jornadas.java / JornadasRt.java).

Orden para resolver un route_id (gana el primero que lo sepa):
  1. data/routes.json (catálogo con trazo, el de siempre).
  2. data/jornadas.json -> "rutas": TODAS las rutas del GTFS ESTÁTICO de Sonda. Se regenera solo cada
     vez que llega un GTFS estático nuevo (actualizar_estatico), así las rutas nuevas (p. ej. L4
     26268–26271, 27371/27372) salen con letrero sin tocar el código.
  3. Lo APRENDIDO del propio tiempo real (Aprendiz) para los route_id que no vienen en ningún catálogo:
     los CIRCUITOS EMERGENTES que Metrobús arma cuando hay manifestaciones (L1 20895/20896/20909/20910
     el 8-dic-2026). Esas unidades salen además con "emergente": true. Las CUENTAS del aprendizaje se
     reinician al cambiar de día (CDMX), pero la jornada ya aprendida (línea, origen, destino) se
     GUARDA PARA SIEMPRE por route_id (MEMORIA): si ese circuito vuelve a salir otro día, la unidad
     trae su letrero desde la primera lectura, sin esperar 1–2 min. Si Metrobús reusa el route_id para
     otro circuito, lo aprendido ese día reemplaza a lo guardado en cuanto hay datos suficientes.

Cómo aprende (mismo algoritmo que tenía la app): cada lectura se proyecta a la estación más cercana
(<= RADIO_M) de cada línea L1–L7 (data/jornadas_estaciones.json). Por route_id se acumulan votos de
línea, lecturas por estación (los extremos con >= MIN_VISTAS lecturas son las terminales) y el sentido
de avance (cuál extremo es el destino). Dos atajos: la pareja ida/vuelta (route_id vecino ±1 de la
misma línea) y las terminales conocidas del GTFS estático ("terminales" de jornadas.json). Las
unidades guardadas en un patio (data/patios.json, detenidas) no cuentan.
"""

import csv
import io
import json
import math
import os
import re
import threading
import time
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

RADIO_M = 250.0          # distancia máxima a una estación para contar la lectura
MIN_VISTAS = 2           # lecturas mínimas en una estación para tomarla como extremo
MIN_VOTOS_LINEA = 5      # votos de línea mínimos para decidir la línea
MIN_AVANCES = 3          # cambios de estación mínimos para decidir el sentido
MIN_TRAMO = 3            # separación mínima (estaciones) entre los extremos
ESTIRAR = 3              # estaciones que un extremo se puede estirar hacia una terminal conocida
ENCOGER = 2              # ... o recortar
OLVIDO_S = 24 * 3600     # un route_id que no se ve en este tiempo se olvida
GUARDAR_CADA_S = 60
VEL_DETENIDA_MS = 0.6    # (Patios.java) detenida = guardada si está en un patio
TERMINAL_M = 400.0       # parada inicial/final del GTFS estático -> estación de la app

CDMX = ZoneInfo('America/Mexico_City')


def _dia_cdmx(ahora):
    return datetime.fromtimestamp(ahora, CDMX).date().toordinal()


def _dist_m(lat1, lon1, lat2, lon2):
    cos = math.cos(math.radians(lat1))
    dy = (lat2 - lat1) * 111320.0
    dx = (lon2 - lon1) * 111320.0 * cos
    return math.hypot(dx, dy)


# --------------------------------------------------------------------------------------------
# Aprendizaje del tiempo real
# --------------------------------------------------------------------------------------------

class _Estado:
    __slots__ = ('votos', 'vistas', 'sube', 'baja', 'visto', 'dia')

    def __init__(self):
        self.votos = [0] * 8
        self.vistas = {}      # línea -> [conteo por índice de estación]
        self.sube = 0
        self.baja = 0
        self.visto = 0.0
        self.dia = -1


class Aprendiz:
    """Puro (sin E/S): aprende la jornada de route_id desconocidos a partir de lecturas."""

    def __init__(self, lineas):
        # lineas: {numero: [(nombre, lat, lon), ...]} en orden
        self.lineas = lineas
        self.estados = {}
        self.memoria = {}     # ruta -> [linea, origen, destino, visto]: jornadas aprendidas, no caducan
        self._ultima = {}     # eco -> (ruta, linea, idx)

    # ---- lecturas ----
    def observar(self, ruta, eco, lat, lon, ahora):
        if not ruta:
            return
        e = self.estados.get(ruta)
        if e is None:
            e = self.estados[ruta] = _Estado()
        e.visto = ahora
        dia = _dia_cdmx(ahora)
        if e.dia >= 0 and dia != e.dia:
            e.votos = [0] * 8
            e.vistas = {}
            e.sube = e.baja = 0
        e.dia = dia
        cercanas = {}
        for n, ests in self.lineas.items():
            if not 1 <= n <= 7:
                continue
            idx = self._mas_cercana(ests, lat, lon)
            if idx < 0:
                continue
            cercanas[n] = idx
            e.votos[n] += 1
            v = e.vistas.get(n)
            if v is None or len(v) < len(ests):
                v = (v or []) + [0] * (len(ests) - len(v or []))
                e.vistas[n] = v
            v[idx] += 1
        lin = self._mejor_linea(e)
        antes = self._ultima.get(eco)
        if lin > 0 and lin in cercanas:
            idx = cercanas[lin]
            if antes and antes[0] == ruta and antes[1] == lin and antes[2] != idx:
                d = idx - antes[2]
                if abs(d) <= 3:      # un salto largo es un GPS que brincó, no un avance
                    if d > 0:
                        e.sube += 1
                    else:
                        e.baja += 1
            self._ultima[eco] = (ruta, lin, idx)

    def purgar(self, ahora):
        for k in [k for k, e in self.estados.items() if ahora - e.visto > OLVIDO_S]:
            del self.estados[k]
        if len(self._ultima) > 20000:
            self._ultima.clear()

    # ---- resultado ----
    def resultado(self, ruta, terminales=None):
        """(linea, origen, destino) aprendida, o None si aún no hay datos suficientes.

        Lo aprendido con los datos de hoy gana y se guarda en la memoria; sin datos suficientes
        hoy, se usa lo guardado de otro día para ese route_id."""
        r = self._aprender(ruta, terminales)
        if r is not None:
            e = self.estados.get(ruta)
            self.memoria[ruta] = [r[0], r[1], r[2], e.visto if e is not None else 0.0]
            return r
        m = self.memoria.get(ruta)
        return (m[0], m[1], m[2]) if m else None

    def _aprender(self, ruta, terminales=None):
        e = self.estados.get(ruta)
        if e is None:
            return None
        lin = self._mejor_linea(e)
        if lin <= 0 or e.votos[lin] < MIN_VOTOS_LINEA:
            return None
        ests = self.lineas.get(lin)
        v = e.vistas.get(lin)
        if not ests or not v:
            return None
        par = self._pareja(ruta, lin)
        sentido = self._sentido(e)
        if sentido == 0 and par is not None:
            sentido = -self._sentido(par)
        if sentido == 0:
            return None
        n = len(ests)
        suma = [0] * n
        for i in range(min(n, len(v))):
            suma[i] += v[i]
        vp = par.vistas.get(lin) if par is not None else None
        if vp:
            for i in range(min(n, len(vp))):
                suma[i] += vp[i]
        idxs = [i for i in range(n) if suma[i] >= MIN_VISTAS]
        if not idxs:
            return None
        lo, hi = idxs[0], idxs[-1]
        ts = (terminales or {}).get(lin)
        if ts:
            lo = self._ajustar(ests, ts, lo, -1)
            hi = self._ajustar(ests, ts, hi, +1)
        if hi - lo < MIN_TRAMO:
            return None
        if sentido > 0:
            return lin, ests[lo][0], ests[hi][0]
        return lin, ests[hi][0], ests[lo][0]

    @staticmethod
    def _ajustar(ests, ts, idx, afuera):
        if ests[idx][0] in ts:
            return idx
        n = len(ests)
        for k in range(1, ESTIRAR + 1):
            i = idx + afuera * k
            if i < 0 or i >= n:
                break
            if ests[i][0] in ts:
                return i
        for k in range(1, ENCOGER + 1):
            i = idx - afuera * k
            if i < 0 or i >= n:
                break
            if ests[i][0] in ts:
                return i
        return idx

    @staticmethod
    def _sentido(e):
        if e.sube + e.baja < MIN_AVANCES or e.sube == e.baja:
            return 0
        return 1 if e.sube > e.baja else -1

    def _pareja(self, ruta, lin):
        try:
            r = int(ruta)
        except (TypeError, ValueError):
            return None
        propio = self.estados.get(ruta)
        mejor, puntos_mejor = None, -1
        for cand in (r - 1, r + 1):
            p = self.estados.get(str(cand))
            if p is None or self._mejor_linea(p) != lin:
                continue
            sp = self._sentido(p)
            so = self._sentido(propio) if propio else 0
            if sp and so and sp == so:
                continue          # mismo sentido: no es su vuelta
            puntos = 2 if (sp and so and sp == -so) else 0
            if (r % 2 != 0) == (cand == r + 1):
                puntos += 1
            if puntos > puntos_mejor:
                mejor, puntos_mejor = p, puntos
        return mejor

    @staticmethod
    def _mejor_linea(e):
        mejor = 0
        for n in range(1, 8):
            if e.votos[n] > e.votos[mejor]:
                mejor = n
        return mejor if e.votos[mejor] > 0 else 0

    @staticmethod
    def _mas_cercana(ests, lat, lon):
        mejor, d_mejor = -1, RADIO_M
        for i, (_, la, lo) in enumerate(ests):
            d = _dist_m(lat, lon, la, lo)
            if d <= d_mejor:
                mejor, d_mejor = i, d
        return mejor

    # ---- persistencia ----
    def a_dict(self):
        return {'estados': {k: {'l': e.votos, 'v': {str(n): v for n, v in e.vistas.items()},
                                's': e.sube, 'b': e.baja, 't': e.visto, 'd': e.dia}
                            for k, e in self.estados.items()},
                'memoria': self.memoria}

    def de_dict(self, d):
        self.estados = {}
        d = d or {}
        # Formato anterior: el dict entero eran los estados (sin memoria).
        estados = d.get('estados', {}) if 'estados' in d or 'memoria' in d else d
        try:
            self.memoria = {str(k): [int(m[0]), str(m[1]), str(m[2]), float(m[3]) if len(m) > 3 else 0.0]
                            for k, m in (d.get('memoria') or {}).items()}
        except Exception:
            self.memoria = {}     # memoria corrupta: se vuelve a aprender
        try:
            for k, j in estados.items():
                e = _Estado()
                e.votos = (list(j.get('l', [])) + [0] * 8)[:8]
                e.vistas = {int(n): list(v) for n, v in j.get('v', {}).items()}
                e.sube, e.baja = int(j.get('s', 0)), int(j.get('b', 0))
                e.visto, e.dia = float(j.get('t', 0)), int(j.get('d', -1))
                self.estados[k] = e
        except Exception:
            self.estados = {}     # dato corrupto: se vuelve a aprender


# --------------------------------------------------------------------------------------------
# GTFS estático -> rutas + terminales
# --------------------------------------------------------------------------------------------

_SIGLAS = {'Aicm': 'AICM', 'Ipn': 'IPN', 'Unam': 'UNAM', 'Cu': 'CU', 'Imss': 'IMSS'}


def _titulo(s):
    t = s.strip().rstrip('.,').strip().title()   # "glorieta cuitláhuac sur." -> "Glorieta Cuitláhuac Sur"
    return ' '.join(_SIGLAS.get(w, w) for w in t.split(' '))


def nombre_jornada(long_name):
    """"L04e20-1 buenavista - san lázaro ote" -> ("Buenavista", "San Lázaro Ote"); None si no se entiende."""
    s = re.sub(r'^\s*L\d+\S*\s+', '', long_name or '')
    partes = re.split(r'\s+-\s*|\s*-\s+', s, maxsplit=1)
    if len(partes) != 2 or not partes[0].strip() or not partes[1].strip():
        return None
    return _titulo(partes[0]), _titulo(partes[1])


def jornadas_de_gtfs(zip_bytes, lineas):
    """Del zip del GTFS estático: ({route_id: [linea, origen, destino]}, {linea: [terminales]})."""
    zf = zipfile.ZipFile(io.BytesIO(zip_bytes))

    def leer(nombre):
        with zf.open(nombre) as f:
            return list(csv.DictReader(io.TextIOWrapper(f, encoding='utf-8-sig')))

    rutas, linea_de = {}, {}
    for r in leer('routes.txt'):
        try:
            n = int((r.get('route_short_name') or '').strip())
        except ValueError:
            continue
        if not 1 <= n <= 7:
            continue
        linea_de[r['route_id']] = n
        nj = nombre_jornada(r.get('route_long_name'))
        if nj:
            rutas[r['route_id']] = [n, nj[0], nj[1]]

    # terminales: parada inicial y final de cada viaje -> estación de su línea a <= TERMINAL_M
    stops = {s['stop_id']: (float(s['stop_lat']), float(s['stop_lon'])) for s in leer('stops.txt')
             if s.get('stop_lat') and s.get('stop_lon')}
    viaje_linea = {t['trip_id']: linea_de[t['route_id']] for t in leer('trips.txt') if t.get('route_id') in linea_de}
    extremos = {}   # trip -> [(seq, stop) min, (seq, stop) max]
    with zf.open('stop_times.txt') as f:
        for st in csv.DictReader(io.TextIOWrapper(f, encoding='utf-8-sig')):
            tid = st.get('trip_id')
            if tid not in viaje_linea:
                continue
            try:
                seq = int(st.get('stop_sequence') or 0)
            except ValueError:
                continue
            ex = extremos.get(tid)
            if ex is None:
                extremos[tid] = [(seq, st['stop_id']), (seq, st['stop_id'])]
            else:
                if seq < ex[0][0]:
                    ex[0] = (seq, st['stop_id'])
                if seq > ex[1][0]:
                    ex[1] = (seq, st['stop_id'])
    terminales = {}
    for tid, ex in extremos.items():
        n = viaje_linea[tid]
        ests = lineas.get(n) or []
        for _, sid in ex:
            p = stops.get(sid)
            if not p or not ests:
                continue
            nombre, dm = None, TERMINAL_M
            for (en, la, lo) in ests:
                d = _dist_m(p[0], p[1], la, lo)
                if d <= dm:
                    nombre, dm = en, d
            if nombre:
                terminales.setdefault(n, set()).add(nombre)
    return rutas, {n: sorted(v) for n, v in terminales.items()}


# --------------------------------------------------------------------------------------------
# Patios
# --------------------------------------------------------------------------------------------

def _dentro(pol, lat, lon):
    dentro = False
    j = len(pol) - 1
    for i in range(len(pol)):
        yi, xi = pol[i][0], pol[i][1]
        yj, xj = pol[j][0], pol[j][1]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            dentro = not dentro
        j = i
    return dentro


class Patios:
    def __init__(self, patios):
        self.patios = patios or []

    def guardada(self, lat, lon, vel):
        if vel is not None and abs(vel) >= VEL_DETENIDA_MS:
            return False
        for p in self.patios:
            if any(_dist_m(lat, lon, e[0], e[1]) <= e[2] for e in p.get('excluir') or []):
                continue
            pol = p.get('poligono')
            if pol and len(pol) >= 3:
                if _dentro(pol, lat, lon):
                    return True
            elif _dist_m(lat, lon, p.get('lat', 0), p.get('lon', 0)) <= p.get('radio_m', 0):
                return True
        return False


# --------------------------------------------------------------------------------------------
# Servicio: completa las unidades de vehicles.json
# --------------------------------------------------------------------------------------------

class Jornadas:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self._lock = threading.Lock()
        self.lineas = self._leer_lineas()
        self.rutas, self.terminales = self._leer_jornadas()
        self.patios = Patios(self._leer_json('patios.json', {}).get('patios'))
        self.aprendiz = Aprendiz(self.lineas)
        self.aprendiz.de_dict(self._leer_json('jornadas_rt.json', {}))
        self._guardado = time.time()

    # ---- carga ----
    def _leer_json(self, nombre, defecto):
        try:
            with open(os.path.join(self.data_dir, nombre), encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return defecto

    def _leer_lineas(self):
        d = self._leer_json('jornadas_estaciones.json', {}).get('lineas', {})
        return {int(n): [(e[0], float(e[1]), float(e[2])) for e in ests] for n, ests in d.items()}

    def _leer_jornadas(self):
        # jornadas.json lo (re)escribe el server con cada GTFS estático (ignorado en git); la primera vez
        # se parte de jornadas_inicial.json (versionado).
        d = self._leer_json('jornadas.json', None) or self._leer_json('jornadas_inicial.json', {})
        rutas = {k: list(v) for k, v in (d.get('rutas') or {}).items()}
        terminales = {int(n): set(v) for n, v in (d.get('terminales') or {}).items()}
        return rutas, terminales

    def _escribir(self, nombre, obj):
        ruta = os.path.join(self.data_dir, nombre)
        tmp = ruta + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp, ruta)

    # ---- GTFS estático ----
    def actualizar_estatico(self, zip_bytes):
        """Regenera rutas/terminales con un GTFS estático nuevo. Devuelve cuántas rutas trae."""
        rutas, terminales = jornadas_de_gtfs(zip_bytes, self.lineas)
        if not rutas:
            return 0
        with self._lock:
            self.rutas = rutas
            self.terminales = {n: set(v) for n, v in terminales.items()}
        previo = self._leer_json('jornadas.json', None) or self._leer_json('jornadas_inicial.json', {})
        previo.update({'actualizado': int(time.time()), 'rutas': rutas,
                       'terminales': {str(n): v for n, v in sorted(terminales.items())}})
        self._escribir('jornadas.json', previo)
        return len(rutas)

    # ---- por lectura del feed ----
    def completar(self, vehicles, routes_by_id, ahora=None):
        """Completa line/origen/destino (y "emergente") de las unidades, en su lugar."""
        ahora = time.time() if ahora is None else ahora
        with self._lock:
            for v in vehicles:
                rid = v.get('route_id')
                if not rid or rid in routes_by_id or rid in self.rutas:
                    continue
                if v.get('destino'):
                    continue
                lat, lon = v.get('lat'), v.get('lon')
                if lat is None or lon is None or self.patios.guardada(lat, lon, v.get('speed')):
                    continue
                self.aprendiz.observar(rid, v.get('id') or v.get('label'), lat, lon, ahora)
            for v in vehicles:
                rid = v.get('route_id')
                if not rid or (v.get('destino') and v.get('line')):
                    continue
                emergente = False
                j = self.rutas.get(rid)
                if j is None and rid not in routes_by_id:
                    r = self.aprendiz.resultado(rid, self.terminales)
                    if r is not None:
                        j, emergente = list(r), True
                if j is None:
                    continue
                if not v.get('line'):
                    v['line'] = str(j[0])
                if not v.get('origen'):
                    v['origen'] = j[1]
                if not v.get('destino'):
                    v['destino'] = j[2]
                if emergente:
                    v['emergente'] = True
            if ahora - self._guardado > GUARDAR_CADA_S:
                self.aprendiz.purgar(ahora)
                try:
                    self._escribir('jornadas_rt.json', self.aprendiz.a_dict())
                except Exception:
                    pass
                self._guardado = ahora
        return vehicles
