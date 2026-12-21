package com.memegrados.GeoMB;

import android.content.Context;
import org.robolectric.RuntimeEnvironment;
import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.annotation.Config;

import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

/** Generador LOCAL (no se versiona): vuelca, con la lógica real de la app (ServiciosEstacion y
 *  Locuciones.basesCorresp, como la CartaEstacion), los servicios y correspondencias de cada estación
 *  para el mapa web (metrobus_app/data/servicios_estaciones.json). */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 35, application = android.app.Application.class, qualifiers = "es")
public class GenerarServiciosWebTest {
    private static String hex(int c) { return String.format("#%06X", c & 0xFFFFFF); }

    @Test public void generar() throws Exception {
        String salida = System.getenv("SERVICIOS_WEB_OUT");
        if (salida == null) return;
        Context ctx = RuntimeEnvironment.getApplication();
        List<Linea> todas = new ArrayList<>(GtfsRepository.getLineas(ctx));
        todas.addAll(GtfsRepository.getMexibus(ctx));
        JSONObject out = new JSONObject();
        for (Linea l : todas) {
            int linea = l.numero;
            for (Estacion e : l.estaciones) {
                String clave = linea + "|" + Planificador.norm(Planificador.sinMxb(e.nombre));
                if (out.has(clave)) continue;
                ServiciosEstacion s = ServiciosEstacion.de(ctx, linea, e.nombre);
                JSONArray svc = new JSONArray();
                List<String> rutas = new ArrayList<>(s.rutas);
                if (linea < 100) {
                    if (rutas.isEmpty()) rutas.add(l.nombre);
                    for (String r : rutas) svc.put(new JSONObject().put("t", r).put("c", hex(s.colorRuta.getOrDefault(r, l.color))));
                    rutas.clear();
                } else {
                    for (ServiciosEstacion.Marca m : s.marcas) {
                        String txt;
                        if (m.tipo == ServiciosEstacion.ROSA && m.nombre != null) {
                            txt = ctx.getString(ServiciosEstacion.ROSA_EXPRES.equals(m.nombre)
                                    ? R.string.estacion_svc_rosa_expres : R.string.estacion_svc_rosa_ordinario);
                        } else if (m.nombre != null) {
                            String exp = ctx.getString(R.string.estacion_svc_expres);
                            txt = m.nombre.contains("Express") ? m.nombre.replace("Express", exp)
                                    : m.tipo == ServiciosEstacion.EXPRES ? exp + " " + m.nombre
                                    : m.tipo == ServiciosEstacion.ORDINARIO
                                            ? ctx.getString(R.string.estacion_svc_ordinario) + " " + m.nombre : m.nombre;
                            rutas.remove(m.nombre);
                        } else {
                            txt = ctx.getString(m.tipo == ServiciosEstacion.EXPRES ? R.string.estacion_svc_expres
                                    : m.tipo == ServiciosEstacion.ROSA ? R.string.estacion_svc_rosa
                                    : R.string.estacion_svc_ordinario);
                        }
                        svc.put(new JSONObject().put("t", txt).put("c", hex(m.color)));
                    }
                    if (s.rosa) rutas.removeIf(r -> r.toLowerCase(java.util.Locale.ROOT).contains("rosa"));
                }
                java.util.TreeSet<Integer> bases;
                try { bases = Locuciones.basesCorresp(ctx, linea, e.nombre, e.posicion); }
                catch (RuntimeException ex) { bases = new java.util.TreeSet<>(); }
                bases.remove(Planificador.claveTerminal(linea));
                JSONArray corr = new JSONArray();
                for (int n : bases) {
                    Linea ln = GtfsRepository.porNumero(ctx, n);
                    String sis = n >= 200 ? "Mexicable" : n >= 100 ? "Mexibús" : "Metrobús";
                    corr.put(new JSONObject().put("t", sis + " L" + Planificador.etiquetaLineaCortaPub(n))
                            .put("c", hex(ln != null ? ln.color : 0xFF757575)).put("n", n));
                }
                out.put(clave, new JSONObject().put("svc", svc).put("rutas", new JSONArray(rutas)).put("corr", corr));
            }
        }
        try (FileOutputStream f = new FileOutputStream(salida)) {
            f.write(out.toString().getBytes(StandardCharsets.UTF_8));
        }
    }
}
