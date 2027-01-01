# Pruebas: no arrancar los hilos de fondo del panel (mensajes programados y vigilante de alertas),
# que podrían mandar notificaciones reales si hubiera credenciales en el entorno.
import os

os.environ.setdefault("ADMIN_MENSAJES_PROGRAMADOR", "0")
os.environ.setdefault("ADMIN_ALERTAS_VIGILANTE", "0")
