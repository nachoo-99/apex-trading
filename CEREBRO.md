# Cerebro: un solo inversor

Le das un capital y decide solo cuánto tener en acciones, bonos, oro, Bitcoin y efectivo. Es **una sola cuenta**: adentro usa varias reglas a la vez, suma lo que pide cada una y hace una sola compra. El objetivo es crecer a largo plazo sin caer más de 30%. **Corre en simulación, con USD 10.000 inventados.** También puede mandar las mismas órdenes a la cuenta de práctica de Alpaca ([cómo](#cuenta-de-práctica-de-alpaca)), nunca a una con plata real.

## Reglas

| Parte | Fondo | Tope |
| --- | --- | --- |
| Acciones | SPY | 54% |
| Bonos del Tesoro | IEF | 18% |
| Oro | GLD | 18% |
| Bitcoin | BTC/USD | 10% |
| Efectivo con interés | BIL | lo que queda |

| Regla | Peso | Qué pide |
| --- | --- | --- |
| Reparto | 50% | Una vez por mes: el tope de cada parte, o la mitad si está abajo de su promedio de 200 días |
| Tendencia | 50% | Todos los días: el tope si vale más que hace 250 ruedas y nada si vale menos, entrando y saliendo en 25 pasos (Chan, *Algorithmic Trading*, Ejemplo 6.1) |
| Activas | 0% | Se suman acá cuando una pase el backtesting ([BACKTEST.md](BACKTEST.md)). La excepción es la [IA](#trades-de-una-ia), que se mide en vivo y viene apagada |

- **Mitad y mitad, fijo.** No se eligió por cuál ganó más: eso sería acomodar el pasado.
- **Seguro sobre toda la cuenta** (Chan, capítulo 8): lo que piden las reglas se multiplica por `min(1; 4,83 × (30% − caída) / (1 − caída))`. Empieza a achicar cerca de 12% de caída desde el máximo. Al 30% vende lo que quede y no compra hasta que una persona lo rearme. El 4,83 es medio Kelly, medido solo con 2002 a 2012.
- Decide con el cierre de un día y opera al siguiente. No mueve diferencias menores a 2% de la cuenta, salvo para cerrar una posición.
- Sin plata prestada ni ventas en corto. Cada operación paga 0,05%, y 0,25% en Bitcoin.
- El precio de Bitcoin es el de las 16:00 de Nueva York, cuando cierra la bolsa.

Las reglas están en `cerebro/engine.py`. Cambiarlas para que el pasado dé mejor invalida la medición.

## Qué dio en el pasado

Medido con el mismo código que corre todos los días:

| | Por año | Caída máxima | Sharpe |
| --- | --- | --- | --- |
| **La cuenta, noviembre de 2015 a 2026** | 14,8% | 16,8% | 1,11 |
| Solo con reparto | 15,2% | 18,4% | 1,15 |
| Solo con tendencia | 14,2% | 19,2% | 1,04 |
| Bolsa (SPY) | 13,7% | 33,7% | 0,68 |
| **La cuenta, 2022 a 2026** | 9,3% | 13,9% | 0,52 |
| Bolsa (SPY) | 10,4% | 24,5% | 0,43 |

Con costos tres veces mayores, el primer tramo da 14,7%.

- **Lo que suma juntar las reglas es una caída algo menor, no más ganancia.**
- **No hay que esperar que se repita el 14,8%.** Son once años de Bitcoin subiendo muchísimo. Sin Bitcoin, estas reglas dieron cerca de 8,4% por año entre 2002 y 2026.
- La tendencia no pasa la prueba de azar que exige Chan, y del reparto no está demostrado que agregue ganancia. La tendencia tampoco protege en caídas rápidas, como las de 1987 y 2020.
- Una caída pasada no limita la futura: un salto de un día para el otro puede pasar el 30%.

```bash
python3 scripts/download_daily_bars.py --out daily SPY IEF GLD BTC-USD ^IRX
python -m scripts.backtest_cerebro --data daily   # --years, --start 2022-01-03, --cost 3
```

De dónde salió el reparto: [recomendación original](https://claude.ai/artifact/M2mKQtwYcGtiUoaHVvnPzi).

## Uso, dentro de la VM

```bash
cd /opt/apex-trading && sudo git pull
sudo bash scripts/cerebro.sh instalar
```

Si ya estaba corriendo, no hay que reinstalar: con el `git pull` sigue la misma cuenta con las reglas nuevas.

El primer día solo anota el punto de partida y compra al cierre siguiente. Después corre solo dos veces por día; la segunda cubre a la primera si falló. No toca el bot: comparte las claves de Alpaca y de Telegram del `.env`, y nada más.

| Para | Comando |
| --- | --- |
| Ver cómo va | `sudo bash scripts/cerebro.sh estado` |
| Ver además qué pide cada regla | `sudo bash scripts/cerebro.sh detalle` |
| Volver a invertir después del freno | `sudo bash scripts/cerebro.sh rearmar` |
| Cambiar el nivel de riesgo | `sudo bash scripts/cerebro.sh riesgo arriesgado` (o `normal`) |
| Sumar plata simulada | `sudo bash scripts/cerebro.sh aporte 200 ana` |
| Apagarlo sin borrar la historia | `sudo bash scripts/cerebro.sh quitar` |
| Ver si falló alguna vez | `journalctl -t apex-cerebro --since yesterday` |

Al rearmar, el 30% se cuenta de nuevo desde la plata de ese día. Si antes cayó 30%, otro 30% deja la cuenta 51% abajo del máximo original.

Con Telegram configurado avisa cuando opera, cuando salta el freno y cuando no puede correr. Su estado entra en el backup cifrado de cada 2 horas.

## Aportes

Para simular que ponen más plata, por ejemplo todos los meses:

```bash
sudo bash scripts/cerebro.sh aporte 200 ana    # dólares, sin separar los miles, y quién los pone
sudo bash scripts/cerebro.sh aporte cancelar   # saca el último, si todavía no entró
```

Queda anotado con la fecha, entra al primer cierre después de ese día y se invierte ahí mismo según las reglas. No se repite solo: se carga cada vez.

- **No es ganancia.** `estado` separa lo puesto de lo ganado, y el rendimiento no cuenta los aportes. La comparación con la bolsa recibe la misma plata el mismo día.
- **Es una sola cuenta.** El nombre es solo una etiqueta. `estado` muestra cuánto puso cada uno y cuánto vale hoy su parte: cada aporte compra una porción de la cuenta al valor del día en que entra, como en un fondo. Los USD 10.000 del arranque figuran como `inicio`.
- **No tapa una caída.** Si la cuenta está 20% abajo de su máximo, después del aporte sigue 20% abajo para el seguro.
- **No cambia cómo se juzga a la IA.** Sus trades nuevos son más grandes, pero la vara de los 100, la pausa y el corte de 2% se miden como si no hubiera aportes. Las empresas se miden en porcentaje: tampoco cambian. No se compra más de las que ya están, así que pesan menos en la cuenta.

La cuenta de práctica de Alpaca no los recibe.

## Nivel de riesgo

Es la misma cuenta con las mismas reglas. Cambia cuánto Bitcoin puede tener: 10% en `normal`, el de siempre, y 20% en `arriesgado`, con lo demás achicado en proporción (48% acciones, 16% bonos, 16% oro). Se cambia cuando quieras: compra o vende al próximo cierre y no borra la historia. `estado` muestra el nivel y desde cuándo.

Medido una vez, con costos y sin la IA ni las empresas:

| | normal | arriesgado |
| --- | --- | --- |
| Por año, desde nov. de 2015 | 14,9% | 20,1% |
| Peor caída | 16,8% | 22,2% |
| Peor año | -15,6% | -21,2% |
| Por año si Bitcoin hubiera subido 10% por año | 11,9% | 13,6% |
| Por año si Bitcoin no hubiera subido | 11,3% | 11,9% |
| Peor caída en esos dos casos | 17,0% | 24,8% |

Casi toda la ventaja sale de que Bitcoin subió muchísimo. En el nivel arriesgado, un derrumbe de dos días (acciones -21% y Bitcoin -52%) con la cuenta ya 12% abajo la lleva a cerca de 29,7%, contra 26,3% en el normal. Algo peor pasaría el límite de 30%, porque el seguro reacciona al cierre del día siguiente.

## Trades de una IA

Una parte chica de la misma cuenta la opera un modelo, **solo en simulación**. Cada noche, Claude Opus 5.6 recibe los precios de 36 acciones y fondos (los mismos datos que dibujan un gráfico: un año por semana, los últimos 25 días completos, promedios, RSI y volumen) y propone hasta dos compras, o ninguna. Antes de mirar cada nombre recibe un panorama: cómo están la bolsa, los bonos, el oro y Bitcoin, cuánto de la lista viene subiendo, los más fuertes y los más flojos.

```bash
sudo bash scripts/cerebro.sh ia          # pide la clave de Anthropic y la prende
sudo bash scripts/cerebro.sh ia-apagar   # cierra lo abierto a la próxima apertura
```

El modelo propone y el código decide qué se puede (`cerebro/bets.py`):

| Límite | Valor |
| --- | --- |
| Parte de la cuenta | 10%. Las reglas de siempre manejan el otro 90% |
| Cada trade | 2,5% de la cuenta, hasta 4 abiertos |
| Antes de entrar deja escrito | estrategia, motivo, qué lo haría equivocarse, pérdida máxima, cómo sale si gana y plazo |
| Salida con pérdida | entre 2% y 12% abajo. Un salto al abrir puede perder más |
| Después de entrar | nadie cambia nada. En las de tendencia, la salida sube sola con una regla fija y nunca baja |
| Ventas en corto y deuda | no |
| Costos | 0,10% al comprar y al vender, 0,20% si sale perdiendo |
| Seguro de 30% | mira la cuenta entera: achica los trades nuevos y, si frena, cierra todo |
| Pérdida total | si suma 2% de la cuenta, la IA se apaga sola y no se vuelve a prender |
| Gasto en el modelo | deja de consultar a los USD 10 del mes |

**No se probó con el pasado a propósito.** El modelo puede conocer lo que pasó después de esos precios. Solo vale lo que haga de acá en adelante, con una vara escrita antes de empezar. Se mira una sola vez, a los 100 trades cerrados, y sirve si cumple las dos:

1. Por trade, le gana a tener toda la lista en partes iguales esos mismos días (estadístico t de 2 o más).
2. Lo que ganó en dólares paga lo que costó el modelo.

Cambiar la lista, las instrucciones, las estrategias o el modelo reinicia la cuenta: se sube `VERSION` en `cerebro/bets.py` y los trades anteriores dejan de contar. `estado` muestra cada trade, el resultado por estrategia y cuántos van. `detalle` suma la revisión de cada trade.

### Estrategias

El modelo elige una y el código rechaza el trade que no la cumple (`cerebro/playbook.py`). El estado del mercado también sale de una regla fija: favorable si SPY está arriba de su promedio de 200 ruedas y al menos la mitad de la lista arriba del suyo de 50; adverso si SPY está abajo y menos del 40% de la lista arriba; mixto en el resto.

| Estrategia | Cuándo | Mercado | Cómo sale si gana |
| --- | --- | --- | --- |
| retroceso | viene subiendo, bajó 3% o más desde su máximo de 60 ruedas y está cerca de su promedio de 20 o de 50 | favorable o mixto | tendencia |
| ruptura | cierra en su máximo de 60 ruedas, con 1,3 veces el volumen normal | favorable o mixto | tendencia |
| lider | entre los 7 que más subieron en 3 meses | favorable o mixto | tendencia |
| rebote | cayó rápido (RSI de 35 o menos) dentro de una suba larga | favorable o mixto | objetivo fijo, 2 a 7 ruedas |
| refugio | subió más que SPY en el último mes | mixto o adverso | objetivo fijo, 5 a 20 ruedas |

**Perder poco y dejar correr la ganancia.** Las de tendencia no tienen precio objetivo. La salida sigue al cierre más alto desde una distancia fija (tres movimientos diarios, o la del primer stop si es mayor), hasta 60 ruedas. Lo que se paga por eso: devuelve una parte de cada ganancia antes de salir, acierta menos veces y los 100 trades tardan más en juntarse. Ninguna estrategia está probada como ganadora: son ideas conocidas, elegidas antes del primer trade.

### Cómo aprende

- **Por regla fija:** el modelo recibe cuántos trades cerró cada estrategia, cuánto gana al acertar, cuánto pierde al errar y cómo le fue contra la lista. Una con 20 trades o más que pierde contra la lista (t de -1 o menos) queda en pausa. La regla es parte de lo que se mide, así que no reinicia la cuenta.
- **Para la revisión de los 100:** cada trade cerrado queda revisado, con la causa y una lección. Eso lo leen ustedes y no vuelve al modelo: un trade suelto es casi todo suerte, y corregirse por uno solo es perseguir ruido. Cambiar el manual por esas lecciones sí reinicia la cuenta.

### ¿Elige mejor que el manual?

Cada trade cerrado se compara con todas las señales que dio el manual esa misma noche, sin IA y con una salida fija (`cerebro/rule.py`): stop a 3 movimientos diarios en las de tendencia y a 2 en las otras, objetivo mínimo y plazo máximo. Las dos partes se miden contra la lista. Solo se anota: no compra ni frena nada, el modelo no lo lee, no gasta y no reinicia la cuenta. Aparece en `estado` cuando cierran todas las señales de esa noche, lo que puede tardar unos tres meses, y se mira a los mismos 100 trades.

**Lo que cuesta.** Cerca de USD 0,20 por consulta y unos centavos por revisión, estimado sin medir: USD 5 a 6 por mes, y menos cuando los cuatro lugares están ocupados, porque esas noches no consulta. Con USD 10.000 de cuenta, la IA maneja USD 1.000, así que tiene que ganar 6% a 7% por año solo para pagarse. La clave se paga aparte de una suscripción a Claude y queda en `.env` como `CEREBRO_ANTHROPIC_API_KEY`. No la pongas como `ANTHROPIC_API_KEY`: esa la lee el bot. Anthropic guarda lo que recibe durante 30 días: son precios públicos y los trades simulados.

La cuenta de práctica de Alpaca no hace estos trades.

## Empresas buenas a largo plazo

Otra parte de la misma cuenta, **solo en simulación** y apagada hasta que la prendas: 6 empresas con 2% cada una, para tenerlas por años.

```bash
sudo bash scripts/cerebro.sh empresas          # pide un contacto para la SEC y la prende
sudo bash scripts/cerebro.sh empresas-apagar   # las vende al próximo cierre
```

**De dónde sale la plata.** De lo que las reglas quieren tener en acciones, así que el total en acciones no sube. Ese 12% es lo que mantienen incluso a la defensiva: un cambio de tendencia no vende las empresas. El seguro de 30% sí las achica, como a todo lo demás.

**Cómo elige.** Cuatro veces por año, desde el 20 de febrero, mayo, agosto y noviembre, cuando ya están los balances (y la primera vez, al prenderla):

1. Lee en la SEC, el regulador de EE. UU., los balances de las 400 empresas que más ganan.
2. Una regla fija (`cerebro/companies.py`) deja las que venden más (5% por año o más en tres años, y más que hace un año), ganaron plata los últimos tres años, generan caja, ganan al menos 7% de lo que tienen, deben hasta 4 años de su caja y valen entre 5 y 40 veces su ganancia. Quedan afuera bancos, seguros, fondos e inmobiliarias. De esas toma las 20 mejores sumando crecimiento, rentabilidad y precio.
3. Claude elige 6 de las 20 con esos números, hasta 2 por sector, y deja escrito el motivo, el riesgo y tres límites: ventas, margen y deuda.

Si un dato falta, la empresa queda afuera: no se completa nada. Por eso faltan algunas conocidas.

**Cuándo vende.** En la revisión, si el balance nuevo rompe un límite escrito al comprar. Que baje el precio no es motivo. Si pasó el 4% de la cuenta, se recorta a ese tope. También vende si deja de cotizar, si salta el freno o si la apagás.

**Cómo se mide.** `estado` la compara, en los mismos días, con el fondo del S&P 500 (si elegir empresas suma) y con las 20 del filtro en partes iguales (si la IA suma algo sobre la regla). Hacen falta de 3 a 5 años para distinguir habilidad de suerte. `detalle` muestra el motivo y los límites de cada una.

**Costo.** Menos de USD 0,50 por revisión, estimado, dentro del mismo tope de USD 10 por mes. La SEC es gratis y pide un nombre y un mail de contacto: quedan en `.env` como `SEC_CONTACTO` y solo se mandan a la SEC. La cuenta de práctica de Alpaca no compra estas empresas.

## Cuenta de práctica de Alpaca

Sirve para ver si las órdenes se cumplen como supone la simulación, con plata ficticia:

```bash
sudo bash scripts/cerebro.sh practica
```

- Usa las mismas reglas. Mira los cierres del día anterior y opera una vez por rueda, en los últimos 20 minutos. Vende primero y compra después. Lo que sobra va a BIL, salvo un colchón de 0,5%.
- **Bitcoin se compra con IBIT**, un fondo de BlackRock que tiene Bitcoin y cotiza como una acción, porque Alpaca no le habilitó las criptos a esta cuenta. Las reglas siguen mirando el precio de Bitcoin. El fondo cobra 0,25% por año, ya descontado de su precio, y solo opera con la bolsa abierta. La simulación sigue usando Bitcoin directo, así que esa parte puede dar un poco distinto.
- Usa **todo el saldo de la cuenta de práctica**, que puede ser distinto de los USD 10.000 de la simulación. Por eso `estado` compara las dos en porcentaje, sobre los mismos días.
- La cuenta tiene que ser solo del inversor. Si encuentra otra posición, por ejemplo una compra de prueba, no opera y avisa cuál es.
- Nunca pide prestado ni manda dos veces la misma orden: cada parte tiene como máximo una compra y una venta por día.
- Si falla, reintenta a los 10 minutos con lo que Alpaca diga que hay.
- **No puede usar plata real.** La dirección de la cuenta de práctica está fija en `cerebro/practice.py`, sin opción para cambiarla, y además exige `ALPACA_PAPER=true`.
- Si reiniciás la cuenta de práctica en Alpaca, borrá `/var/lib/apex-cerebro/practica.json`: si no, el cambio de saldo parece una ganancia o una caída.
- `quitar` apaga la simulación y la práctica. No vende lo comprado.

## Diferencias con la plata real

- La simulación opera siempre al precio de cierre exacto y con fracciones. La cuenta de práctica opera minutos antes, a precios de mercado, pero tampoco refleja demoras ni órdenes grandes.
- No descuenta impuestos ni comisiones propias del broker.
- El seguro actúa al cierre siguiente: en un derrumbe de un día no evita esa caída.
