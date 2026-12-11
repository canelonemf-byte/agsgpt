# AGsGPT — endurecimiento de resiliencia

**Autoría:** Lázaro López Paz, El Prat de Llobregat, Barcelona, España. Desarrollo con asistencia de inteligencia artificial.  
**Repositorio:** `canelonemf-byte/agsgpt`  
**Rama:** `fix/resilience-hardening-2026-12-11`

## Cambios

- El circuito HALF_OPEN reserva una única sonda concurrente mediante una transacción atómica en el backend.
- Las reservas de sonda tienen una concesión temporal para recuperarse de la caída de un worker.
- Los errores de contexto liberan la sonda sin contabilizar una caída del proveedor.
- El estado SQLite admite esquemas anteriores y gestiona rollback/close de conexiones.
- Se preservan los mensajes originales: cada proveedor recibe su propia copia y el truncamiento no contamina el fallback siguiente.
- La respuesta informa del número total de llamadas de la cadena.
- Se valida la configuración de modelos, la forma de los mensajes y el tipo de respuesta.
- El presupuesto temporal global limita esperas y ajusta el timeout pasado a clientes compatibles. La cancelación dura de una llamada depende de que el cliente del proveedor respete ese timeout.
- El estado del circuito se conserva en un volumen Docker; el arranque ya no elimina la base de datos.
- Se añade una matriz de CI para Python 3.11 y 3.12 y se declara PyYAML como dependencia de desarrollo de los tests de configuración.

## Verificación automatizada

El workflow existente `.github/workflows/ci.yml` instala `requirements-dev.txt`, compila `app/`, `tests/` y `scripts/`, y ejecuta toda la suite pytest en Python 3.11 y 3.12, y conserva la auditoría de aislamiento MEEP (GPL-2.0) del proyecto.

No se considera validación de producción hasta que ambos trabajos de CI terminen correctamente y se complete una prueba de integración con Docker. Las llamadas a proveedores reales requieren credenciales válidas y no se ejecutan en CI para evitar costes y exponer secretos.

## Operación

- El backend SQLite comparte el estado entre workers del mismo contenedor.
- El volumen Docker `agsgpt_state` conserva la base de datos al recrear el contenedor.
- En despliegues fuera de Docker, configura `AGSGPT_CIRCUIT_DB` en una ruta persistente y con permisos de escritura.
- `MemoryBackend` es exclusivamente para procesos individuales y pruebas.
