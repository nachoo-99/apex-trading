# APEX TRADING

## Qué es

APEX TRADING es un proyecto de bot de trading algorítmico en Python.
Está pensado para conectarse a brokers, recibir datos de mercado, generar señales, aplicar reglas de riesgo y ejecutar órdenes de forma controlada.

Hoy el proyecto está orientado principalmente a **Alpaca Paper Trading** para pruebas y validación sin dinero real.

## Qué hace

- Arranca un orquestador principal desde `main.py`.
- Carga configuración desde `config/settings.py`, `config/settings.yaml` y variables de entorno.
- Se puede conectar a Alpaca mediante el conector de `connectors/alpaca.py`.
- Tiene modo `paper`, `live` y `dry-run`.
- Puede correr en `dry-run` sin enviar órdenes reales.
- Tiene motor de riesgo para limitar exposición, drawdown y cantidad de posiciones.
- Tiene circuit breaker para frenar la operatoria si algo sale mal.
- Tiene reconciliación de posiciones al iniciar.
- Tiene bus de eventos con Redis Streams.
- Tiene agregación de datos de mercado y base para estrategias.
- Incluye estrategias de ejemplo en `strategies/`.
- Tiene motor de ejecución en `execution/`.
- Tiene dashboard/API en FastAPI con endpoints como `/health` y `/status`.
- Exporta métricas y soporta observabilidad.
- Tiene tests automáticos.
- Incluye scripts manuales para revisar cuenta Alpaca y hacer compras manuales en Paper.

## Qué no hace

- No garantiza ganancias.
- No reemplaza supervisión humana.
- No debería usarse en `live` sin revisión operativa seria.
- No convierte pesos argentinos a dólares automáticamente.
- No interpreta saldos de Alpaca como ARS: Alpaca Paper trabaja en USD.
- No evita por sí solo errores de configuración si se cargan credenciales incorrectas.
- No ejecuta Binance o IOL como producción real hoy: esos conectores están incompletos o en estado stub.
- No es un portfolio manager completo.
- No hace backtesting avanzado listo para producción dentro del flujo principal.
- No es una plataforma bancaria ni contable.

## Modos principales

- `paper`: usa entorno de simulación del broker.
- `live`: pensado para trading real, pero requiere extrema precaución.
- `dry-run`: simula decisiones sin enviar órdenes.

## Componentes principales

- `main.py`: punto de entrada del sistema.
- `config/`: configuración tipada.
- `connectors/`: conexión con brokers.
- `risk/`: reglas de riesgo y circuit breaker.
- `execution/`: envío y seguimiento de órdenes.
- `strategies/`: generación de señales.
- `feeds/`: datos de mercado.
- `streaming/`: bus Redis.
- `api/`: dashboard y endpoints HTTP.
- `monitoring/`: logs, métricas y notificaciones.
- `scripts/`: utilidades manuales y pruebas operativas.
- `tests/`: validaciones automáticas.

## Estado actual práctico

- El proyecto sirve para desarrollar, probar y validar un bot de trading.
- El caso más seguro hoy es usarlo con **Alpaca Paper** o en **dry-run**.
- Hay piezas de infraestructura y observabilidad ya armadas.
- Hay documentación amplia en `README.md`, `RESUMEN.md` y `DIRECTORIO.md`.

## Cambios realizados en esta sesión

- Se corrigió `main.py` eliminando código accidental al final del archivo.
- El entrypoint quedó restaurado para ejecutar `main()` correctamente.
- Se creó `.env` en la raíz del proyecto con:
  - `ALPACA_API_KEY`
  - `ALPACA_API_SECRET`
  - `ALPACA_PAPER=true`
- Se corrigió el endpoint `/status` en `api/app.py`.
- `/status` ahora usa `Request` correctamente en FastAPI.
- Se evitó que FastAPI interpretara `request` como query param.
- Se agregó manejo de errores más claro para `/status`.
- Se creó `scripts/manual_paper_buy.py`.
- Ese script:
  - lee credenciales desde `.env`
  - obliga `ALPACA_PAPER=true`
  - consulta cash disponible
  - calcula un presupuesto usando 95% del cash
  - distribuye compras entre `YPF`, `AAPL`, `MSFT`, `NKE`, `LULU` y `TJX`
  - pide confirmación manual con `CONFIRMAR`
  - no vende nada
  - usa siempre Alpaca Paper
- `scripts/manual_paper_buy.py` fue mejorado para:
  - consultar el asset antes de cada orden
  - mostrar `symbol`, `tradable`, `fractionable`, `status` y `exchange`
  - usar `qty` entera si el activo no es fractionable
  - seguir con el siguiente símbolo si uno falla
  - incluir modo de prueba `--test-aapl-100`
- Se creó `scripts/check_alpaca_account.py`.
- Ese script:
  - lee `.env`
  - exige `ALPACA_PAPER=true`
  - inicializa `TradingClient` explícitamente con `paper=True`
  - muestra estado de cuenta y bloqueos
  - arma una orden mínima de prueba en `AAPL`
  - intenta validate/dry-run si la librería lo expone
  - si no existe validate, intenta la orden en Paper para capturar el error completo
  - muestra `base_url`, `paper`, `request_body` y excepciones crudas

## Recomendación de uso

- Para pruebas seguras: usar `dry-run` o Alpaca Paper.
- Para revisar salud del sistema: usar `/health` y `/status`.
- Para operaciones manuales de prueba: usar los scripts dentro de `scripts/`.
- Para producción real: revisar configuración, riesgo, credenciales, tests y entorno antes de habilitar cualquier operación live.
