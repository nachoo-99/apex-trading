# Bot en la cuenta demo de Binance

El perfil `binance-demo` hace que el bot opere BTC, ETH y SOL contra USDT en la cuenta demo de Binance. Es plata simulada. El conector no tiene opción para operar con plata real.

## Ponerlo en marcha

1. Entrá a Binance, abrí **Demo Trading** y creá ahí una clave de API. Las claves de la cuenta real no sirven.
2. Dale permiso de lectura y de trading spot. Si Binance pide restringir la IP, poné la IP pública del servidor.
3. Completá el `.env` del servidor. Nunca pegues las claves en un chat.

   ```
   APEX_PROFILE=binance-demo
   DRY_RUN=0
   BINANCE_API_KEY=...
   BINANCE_API_SECRET=...
   ```

4. Levantá el bot con la base de datos vacía, para no mezclar estos trades con los de la simulación de acciones.
5. Revisá que `/status` devuelva `connector: "binance"`. En los logs tiene que aparecer `binance.connected` con `environment=demo`.

Con `DRY_RUN=1` gana el simulador en memoria y no se conecta a Binance.

## Cómo se comporta

- **Solo compra y vende lo suyo.** El bot reconoce sus órdenes por el prefijo `apx-`. Las monedas compradas a mano no cuentan como posición ni como patrimonio, y nunca las vende.
- **El stop queda en Binance.** Después de cada compra deja cargada una orden `STOP_LOSS`, que funciona aunque el bot se caiga. Si falta, la vuelve a poner en la vela siguiente.
- **El stop no garantiza el precio.** Al activarse vende a mercado, así que en una caída brusca puede vender más abajo.
- **No vende en corto.** Las señales de venta en corto se descartan.
- **Los resultados descuentan comisiones.**
- **Quedan restos.** Binance cobra la comisión en la moneda comprada y solo deja vender múltiplos del lote mínimo. Cada compra puede dejar una fracción sin vender, que no figura en los resultados.

## Límites

- Los precios de la demo son parecidos a los reales, no iguales.
- Si se reinicia el saldo de la cuenta demo, hay que reiniciar el bot.
- Todavía no se puede levantar una segunda copia en el mismo servidor.
- Las estrategias se escribieron para acciones y no hay evidencia de que ganen plata en cripto.
