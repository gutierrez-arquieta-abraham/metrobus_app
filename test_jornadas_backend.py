# Jornadas por route_id (jornadas_backend.py): GTFS estático, aprendizaje del tiempo real y
# completado de /data/vehicles.json.
#   pytest test_jornadas_backend.py -v
import io
import json
import zipfile

import jornadas_backend as jb

# Línea de prueba: 10 estaciones en línea recta norte-sur, ~500 m entre cada una.
EST = [(f'E{i}', 19.50 - i * 0.0045, -99.13) for i in range(10)]
LINEAS = {1: EST}
T0 = 1_796_755_660.0   # 2026-12-08 ~12:47 CDMX


def _aprendiz_con_recorrido(ruta, idxs, eco='u1', t0=T0):
    a = jb.Aprendiz(LINEAS)
    t = t0
    for _ in range(2):
        for i in idxs:
            a.observar(ruta, eco, EST[i][1], EST[i][2], t)
            t += 30
    return a, t


def test_nombre_jornada():
    assert jb.nombre_jornada('L04e20-1 buenavista - san lázaro ote') == ('Buenavista', 'San Lázaro Ote')
    assert jb.nombre_jornada('L01d05-2 ciudad universitaria- el caminero') == ('Ciudad Universitaria', 'El Caminero')
    assert jb.nombre_jornada('L04x1-1 amajac - aicm') == ('Amajac', 'AICM')
    assert jb.nombre_jornada('L02x-1 alameda tacubaya - glorieta cuitláhuac sur.')[1] == 'Glorieta Cuitláhuac Sur'
    assert jb.nombre_jornada('sin guion') is None


def test_aprende_linea_extremos_y_sentido():
    a, _ = _aprendiz_con_recorrido('900', range(1, 9))          # avanza hacia el sur
    assert a.resultado('900') == (1, 'E1', 'E8')
    b, _ = _aprendiz_con_recorrido('902', range(8, 0, -1))      # hacia el norte
    assert b.resultado('902') == (1, 'E8', 'E1')


def test_sin_datos_suficientes_no_inventa():
    a = jb.Aprendiz(LINEAS)
    a.observar('900', 'u1', EST[2][1], EST[2][2], T0)
    assert a.resultado('900') is None


def test_terminal_conocida_estira_el_extremo():
    a, _ = _aprendiz_con_recorrido('900', range(1, 8))
    assert a.resultado('900', {1: {'E0', 'E9'}}) == (1, 'E0', 'E9')


def test_pareja_da_el_sentido_contrario():
    a, t = _aprendiz_con_recorrido('901', range(1, 9))
    # 902: solo se vio quieto en dos estaciones (sin sentido propio) -> toma el contrario de 901
    for _ in range(3):
        for i in (8, 8, 1, 1):
            a.observar('902', 'u2', EST[i][1], EST[i][2], t)
            t += 30
    assert a.resultado('902') == (1, 'E8', 'E1')


def test_otro_dia_usa_la_jornada_guardada():
    a, t = _aprendiz_con_recorrido('900', range(1, 9))
    assert a.resultado('900') == (1, 'E1', 'E8')
    # Al día siguiente las cuentas se reinician, pero la jornada guardada sale desde la 1.ª lectura.
    a.observar('900', 'u1', EST[3][1], EST[3][2], t + 24 * 3600)
    assert a.resultado('900') == (1, 'E1', 'E8')


def test_route_id_reusado_reemplaza_lo_guardado():
    a, t = _aprendiz_con_recorrido('900', range(1, 9))
    assert a.resultado('900') == (1, 'E1', 'E8')
    # Otro día, el mismo route_id corre otro circuito (E6 -> E2): gana lo de hoy y se guarda.
    t2 = t + 24 * 3600
    for _ in range(2):
        for i in range(6, 1, -1):
            a.observar('900', 'u9', EST[i][1], EST[i][2], t2)
            t2 += 30
    assert a.resultado('900') == (1, 'E6', 'E2')
    assert a.memoria['900'][:3] == [1, 'E6', 'E2']


def test_memoria_no_se_purga():
    a, t = _aprendiz_con_recorrido('900', range(1, 9))
    a.resultado('900')
    a.purgar(t + 400 * 24 * 3600)          # más de un año sin verlo
    assert '900' not in a.estados
    assert a.resultado('900') == (1, 'E1', 'E8')


def test_lee_formato_anterior_de_jornadas_rt():
    a, _ = _aprendiz_con_recorrido('900', range(1, 9))
    viejo = a.a_dict()['estados']            # antes el archivo eran solo los estados
    b = jb.Aprendiz(LINEAS)
    b.de_dict(json.loads(json.dumps(viejo)))
    assert b.resultado('900') == (1, 'E1', 'E8')


def test_persistencia_ida_y_vuelta():
    a, _ = _aprendiz_con_recorrido('900', range(1, 9))
    b = jb.Aprendiz(LINEAS)
    b.de_dict(json.loads(json.dumps(a.a_dict())))
    assert b.resultado('900') == (1, 'E1', 'E8')


def test_persistencia_de_la_memoria():
    a, t = _aprendiz_con_recorrido('900', range(1, 9))
    a.resultado('900')
    a.purgar(t + 2 * 24 * 3600)
    b = jb.Aprendiz(LINEAS)
    b.de_dict(json.loads(json.dumps(a.a_dict())))
    assert b.estados == {} and b.resultado('900') == (1, 'E1', 'E8')


def _datos(tmp_path):
    (tmp_path / 'jornadas_estaciones.json').write_text(json.dumps(
        {'lineas': {'1': [list(e) for e in EST]}}), encoding='utf-8')
    (tmp_path / 'jornadas.json').write_text(json.dumps(
        {'rutas': {'800': [1, 'E0', 'E9']}, 'terminales': {}}), encoding='utf-8')
    (tmp_path / 'patios.json').write_text(json.dumps({'patios': []}), encoding='utf-8')
    return jb.Jornadas(str(tmp_path))


def test_completar_estatico_y_emergente(tmp_path):
    jor = _datos(tmp_path)
    t = T0
    vs = []
    for _ in range(2):
        for i in range(1, 9):
            vs = [{'id': 'a', 'route_id': '800', 'lat': 0, 'lon': 0, 'line': None, 'origen': None, 'destino': None},
                  {'id': 'b', 'route_id': '900', 'lat': EST[i][1], 'lon': EST[i][2],
                   'line': None, 'origen': None, 'destino': None, 'speed': 8},
                  {'id': 'c', 'route_id': '700', 'line': '1', 'origen': 'X', 'destino': 'Y', 'lat': 0, 'lon': 0}]
            jor.completar(vs, {'700': {'destino': 'Y'}}, ahora=t)
            t += 30
    est, emer, cat = vs
    assert (est['line'], est['origen'], est['destino']) == ('1', 'E0', 'E9') and 'emergente' not in est
    assert (emer['line'], emer['origen'], emer['destino'], emer['emergente']) == ('1', 'E1', 'E8', True)
    assert cat['destino'] == 'Y' and 'emergente' not in cat


def test_actualizar_estatico_desde_zip(tmp_path):
    jor = _datos(tmp_path)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('routes.txt', 'route_id,route_short_name,route_long_name\n'
                                 '1001,1,L01x-1 e0 - e9\n2002,M,L99 otra - cosa\n')
        z.writestr('stops.txt', f'stop_id,stop_lat,stop_lon\ns0,{EST[0][1]},{EST[0][2]}\ns9,{EST[9][1]},{EST[9][2]}\n')
        z.writestr('trips.txt', 'route_id,trip_id\n1001,t1\n')
        z.writestr('stop_times.txt', 'trip_id,stop_id,stop_sequence\nt1,s0,1\nt1,s9,2\n')
    assert jor.actualizar_estatico(buf.getvalue()) == 1
    assert jor.rutas == {'1001': [1, 'E0', 'E9']}
    assert jor.terminales == {1: {'E0', 'E9'}}
    guardado = json.loads((tmp_path / 'jornadas.json').read_text(encoding='utf-8'))
    assert guardado['rutas']['1001'] == [1, 'E0', 'E9'] and guardado['terminales'] == {'1': ['E0', 'E9']}


def test_unidad_guardada_en_patio_no_ensena():
    p = jb.Patios([{'poligono': [[19.0, -99.0], [19.0, -98.9], [19.1, -98.9], [19.1, -99.0]]}])
    assert p.guardada(19.05, -98.95, 0.0)
    assert not p.guardada(19.05, -98.95, 5.0)
    assert not p.guardada(19.5, -98.95, 0.0)
