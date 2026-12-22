# Simulación con precios pasados

`scripts/backtest.py` pasa meses de precios por el bot y mide si las estrategias ganan plata. Usa las mismas estrategias, reglas de riesgo, detector de régimen y stops que el bot en marcha. No toca la base de datos ni manda órdenes.

## Resultado al 22/12/2026: las dos estrategias pierden en cripto

BTC, ETH y SOL contra USDT, de enero de 2025 a noviembre de 2026, sin ventas en corto. Costo supuesto por cada compra o venta: 0,10% de comisión más 0,01% de deslizamiento (11 bps).

**El bot tal como está configurado**, con velas de 1 minuto y USD 100.000 simulados al empezar cada período:

| Período | Resultado | Trades | Veces que saltó el freno | Comprar y esperar |
|---|---|---|---|---|
| ene a jun 2025 | -12,6% | 1307 | 264 | -9,8% |
| jul a dic 2025 | -11,4% | 1215 | 280 | -6,0% |
| ene a jun 2026 | -11,4% | 1052 | 258 | -40,4% |
| jul a nov 2026 | -9,5% | 905 | 219 | +2,0% |

"Comprar y esperar" pone toda la plata en las tres monedas. El bot invierte como mucho un 30% a la vez, así que las dos columnas no tienen el mismo riesgo.

**Las señales no aciertan más que el azar.** Antes de costos, el resultado medio por trade está entre -1,3 y +1,9 bps según el período. Ida y vuelta cuestan 22 bps. Con comisión cero, tampoco habría una ganancia clara.

**Velas más largas no lo arreglan.** Se probaron 5, 15, 60 y 240 minutos. En 5, 15 y 60 minutos el bot pierde en los cuatro períodos. En 240 gana en dos y pierde en dos, con unos 35 trades por período, muy pocos para distinguirlo de la suerte.

**El modelo de aprendizaje no ayuda.** Entrenado con los trades de 2025 y probado con los de 2026, en velas de 1 minuto:

| Estrategia | Todos los trades | Solo los que aprueba el modelo |
|---|---|---|
| Reversión a la media | -21,6 bps | -22,8 bps |
| Momentum | -22,8 bps | -24,1 bps |

El modelo se activa igual, porque el bot le pide 55% de precisión. Con tan pocos trades ganadores, contestar siempre "pierde" acierta entre el 77% y el 87%, más que el modelo.

## Acciones: una pista con velas de una hora, sin confirmar

AAPL, MSFT, SPY, NVDA, TTWO y QQQ con precios de Yahoo, ventas en corto y un costo supuesto de 2 bps por compra o venta. Es un adelanto: Yahoo da un mes de velas de 1 minuto y dos años de velas de una hora.

| Velas | Desde | Resultado del bot | Trades |
|---|---|---|---|
| 1 minuto | 23 nov 2026 | -0,7% | 213 |
| 5 minutos | fines de oct 2026 | -0,7% | 148 |
| 1 hora | ene 2025 | +6,0% | 217 |

Con velas de una hora el bot termina arriba en los cuatro semestres. Comprar y esperar dio 18,2%, con toda la plata invertida. Son 217 trades y el intervalo de 95% del resultado medio va de -8 a +121 bps: incluye el cero, así que puede ser suerte. Además es la mejor de varias combinaciones probadas, y eso infla el resultado.

Falta repetirlo con dos años de precios por minuto de Alpaca.

## Cómo correrla

Con los archivos mensuales de Binance (`BTCUSDT-1m-2026-01.zip`, de [data.binance.vision](https://data.binance.vision/)) en `data/klines`:

```
python scripts/backtest.py --data data/klines --symbols BTCUSDT ETHUSDT SOLUSDT \
    --start 2025-01 --end 2026-12 --cost-bps 11 --no-short
```

`--minutes 60` cambia el largo de la vela. `--cost-bps` es el costo de cada compra o venta.

Para acciones, `scripts/bajar_precios_alpaca.sh` baja dos años de precios desde el servidor, con las claves que el bot ya tiene, y deja `~/apex-precios.tar`. Descomprimido, sirve como carpeta para `--data`.

## Cómo leerla

- **El bot tal como está configurado** incluye el freno por pérdidas seguidas. En la realidad lo rearma una persona. La simulación lo rearma sola al día siguiente.
- **Cada señal, sin freno** mide todas las señales, con y sin costos. Si el intervalo de 95% incluye el cero, no hay evidencia de que gane ni de que pierda.
- **Modelo de aprendizaje** entrena con la primera mitad de los períodos y prueba con la segunda. Un AUC de 0,5 significa que no distingue ganadores de perdedores.

## Diferencias con el bot en marcha

- Cada orden se ejecuta al precio de apertura de la vela siguiente, empeorado por el costo. El simulador del bot usa el último precio y no cobra nada.
- Las velas son de operaciones reales. El bot arma las suyas con el punto medio entre compra y venta.
- El filtro de señales con IA queda apagado.
- Los stops se revisan al cierre de cada vela, no en el exchange.
