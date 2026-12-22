# Backtesting

`scripts/backtest.py` pasa precios históricos por el bot y dice si hay evidencia de que sus estrategias ganan plata. Sigue el capítulo 1 de *Algorithmic Trading*, de Ernest Chan. No toca la base de datos ni manda órdenes.

## Resultado al 22/12/2026: ninguna variante pasa

| Velas | Acciones | Cripto |
|---|---|---|
| 1 minuto | -7,2% | -37,9% |
| 5 minutos | +0,2% | -33,4% |
| 15 minutos | +2,7% | -12,9% |
| 1 hora | +3,5% | -5,9% |
| 2 horas | +1,4% | sin probar |
| 4 horas | -1,4% | -5,4% |
| Comprar y esperar | +31,5% | -48,2% |

Son los resultados totales de enero de 2025 a noviembre de 2026, con costos y las dos estrategias juntas. Las acciones usan precios de Alpaca y las monedas, de Binance. El bot está casi siempre con la mayor parte en efectivo, y comprar y esperar invierte todo.

**La mejor variante no se distingue del azar.** Es acciones con velas de una hora:

| Prueba | Resultado | ¿Pasa? |
|---|---|---|
| Sharpe contra comprar y esperar | 0,81 contra 0,76 | Sí |
| Walk-forward | +2,6% | Sí |
| Azar 1, ganancias diarias | p = 0,131 | No |
| Azar 3, entradas en cualquier momento | p = 0,608 | No |

La p dice cada cuánto el azar da un resultado igual o mejor. Chan pide menos de 0,01. Acá se divide por la cantidad de variantes, porque la mejor de varias siempre parece buena: con seis, 0,0017. La prueba 2 no se corrió porque las otras dos ya fallaron.

### Reversión a la media sola: descartada

Un adelanto con precios de Yahoo sugería que esta estrategia, con velas de una hora, le ganaba al azar en acciones y en cripto. Se probó sola, sin cambiarle nada:

| Prueba | Resultado | El azar la iguala o supera |
|---|---|---|
| Acciones, 2025 y 2026, precios de Alpaca | 0,0% | 24% de las veces |
| Cripto, septiembre de 2020 a diciembre de 2024 | -6,1% | 97% de las veces |

La segunda es la que decide, porque son años que no se usaron para elegirla. La primera usa las mismas fechas que Yahoo, pero arma las velas en punto, como el bot, y no desde las 9:30. Que un cambio así borre la ganancia ya indica que era frágil.

### Una ventaja real que no alcanza para los costos

En acciones con velas de 1 minuto, reversión a la media sí supera al azar (p menor que 0,001 en 4088 trades). Gana 2,1 bps por trade antes de costos, y entrar y salir cuesta unos 4. La mayor parte viene de TTWO, la menos operada de las seis, y de AAPL. En SPY es de 0,4. Parte puede ser un efecto de los precios, que saltan entre la punta compradora y la vendedora sin que se pueda aprovechar.

### El modelo de aprendizaje no ayuda

Entrenado con 2025 y probado con 2026, con velas de 1 minuto, no aprueba un grupo de trades que gane con claridad en ningún caso. El mejor, reversión a la media en acciones, promedia +0,5 bps, con un intervalo de 95% entre -5,5 y +6,7.

Costos supuestos por cada compra o venta: 2 bps en acciones y 11 en cripto (0,10% de comisión más deslizamiento).

## Por qué no usamos un repositorio de backtesting

Chan recomienda que el backtest y el bot sean el mismo programa. Así el backtest no puede mirar el futuro ni opera distinto que el bot. Acá ya es así: las estrategias, el riesgo, los stops y la ejecución son los del bot, y solo cambian los precios y el reloj.

Con NautilusTrader, zipline-reloaded o LEAN habría que escribir las estrategias de nuevo en cada plataforma, o pasar todo el bot a ella. Lo primero rompe esa regla. Lo segundo solo tendría sentido con una estrategia que gane.

Sí usamos uno como control: `tests/test_backtest_crosscheck.py` escribe momentum otra vez desde sus reglas y la opera con [vectorbt](https://github.com/polakowa/vectorbt). Los trades y sus resultados coinciden. Corre en cada pull request.

## El capítulo 1, punto por punto

| Qué pide Chan | Qué hace el backtest |
|---|---|
| No mirar el futuro | Usa el código del bot, vela por vela. Las órdenes se ejecutan a la apertura de la vela siguiente. Un test cambia los precios futuros y comprueba que los trades anteriores no cambian. |
| No ajustar hasta que dé bien | Usa la configuración del bot sin tocarla, exige más cuando se prueban varias velas y hace walk-forward. |
| Significancia estadística | Las tres pruebas de azar del ejemplo 1.1. |
| Comparar con una referencia adecuada | Comprar y esperar, con Sharpe y ratio de información. |
| Tiempo para recuperarse de una caída | Días sin recuperar. |
| Splits y dividendos | Los precios de Alpaca se bajan ajustados. El control de precios avisa si hay saltos de más de 20%. |
| Costos | En cada compra y cada venta. |
| Ventas en corto | Se apagan con `--no-short`. Para acciones se supone que siempre hay para pedir prestadas, sin costo. |
| Cambios de régimen | Resultado período por período. |

**Lo que no cubre:**

- **Sesgo de supervivencia.** Las seis acciones y las tres monedas se eligieron hoy, no al principio del período. Chan aconseja usar solo los últimos años para reducir el daño, y son dos.
- **Precios de la bolsa principal.** Los precios juntan todos los mercados. Afecta sobre todo a la apertura.
- **Prueba definitiva.** Para Chan es operar hacia adelante. Eso lo hace el bot en simulación, con precios que nadie vio.

Una diferencia con el libro: en la segunda prueba, Chan inventa precios con los mismos cuatro momentos que los reales. Acá se mezclan las velas reales dentro de la misma hora del día. Eso conserva los momentos, los saltos de apertura y la relación entre acciones.

## Cómo correrlo

Con los archivos mensuales de Binance (`BTCUSDT-1m-2026-01.zip`, de [data.binance.vision](https://data.binance.vision/)) en `data/klines`:

```
python scripts/backtest.py --data data/klines --symbols BTCUSDT ETHUSDT SOLUSDT \
    --start 2025-01 --end 2026-12 --period-months 3 --minutes 15 60 240 \
    --cost-bps 11 --no-short --simulations 500
```

- `--minutes`: largo de las velas a comparar.
- `--cost-bps`: costo de cada compra o venta. 1 bp es 0,01%.
- `--strategies`: prueba solo esas, por ejemplo `mean_reversion`.
- `--simulations`: mercados con precios mezclados para la segunda prueba. Con 500 tarda varios minutos.

Para acciones, `scripts/bajar_precios_alpaca.sh` baja dos años de precios desde el servidor, con las claves que el bot ya tiene, y deja `~/apex-precios.tar`. Descomprimido, sirve como carpeta para `--data`.

## Diferencias con el bot en marcha

- El freno por pérdidas seguidas lo rearma una persona. El backtest lo rearma solo al día siguiente.
- El simulador del bot ejecuta al último precio y no cobra nada.
- Las velas son de operaciones reales. El bot arma las suyas con el punto medio entre compra y venta.
- El filtro de señales con IA queda apagado.
- Los stops se revisan al cierre de cada vela, no en el exchange.
