# data/servicios_estaciones.json

Servicios que paran en cada estación y sus correspondencias, para la ficha de estación del mapa web.
Se generan con la **lógica real de la app** (`ServiciosEstacion` y `Locuciones.basesCorresp`, lo mismo que
muestra `CartaEstacion`), no con una copia: así la web y la app no se desfasan.

Clave: `"<línea>|<nombre normalizado>"` (sin `MXB `/`MXC `, sin el paréntesis, sin acentos, minúsculas).
Valor: `{"svc":[{"t","c"}], "rutas":[...], "corr":[{"t","c","n"}]}`.

## Regenerar (cuando cambien horarios.json, servicios_mexibus.json, lineas.json o mexibus.json en GeoMB)

1. En el checkout de GeoMB, temporalmente:
   - `app/build.gradle.kts`: `testImplementation("org.robolectric:robolectric:4.16")` y, dentro de
     `android { }`, `testOptions { unitTests.isIncludeAndroidResources = true }`.
   - Copiar `GenerarServiciosWebTest.java` a `app/src/test/java/com/memegrados/GeoMB/`.
2. Correr:
   `SERVICIOS_WEB_OUT=/ruta/a/metrobus_app/data/servicios_estaciones.json ./gradlew :app:testDebugUnitTest --tests 'com.memegrados.GeoMB.GenerarServiciosWebTest'`
3. Deshacer los cambios del paso 1 (no se versionan en GeoMB).
