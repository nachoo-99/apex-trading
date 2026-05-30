# APEX TRADING — Manual de Operación para Franco

> Escrito pensando en alguien que sabe de tecnología pero no de economía.
> Ninguna explicación asume conocimiento previo de trading.

---

## 1. Qué intenta hacer el bot (en una línea)

**Comprar cuando algo está más barato de lo que "debería" estar, y vender cuando vuelve al precio normal.**

Eso se llama *mean reversion* (reversión a la media). La idea central es que los precios de las acciones tienden a oscilar alrededor de un precio promedio. Cuando caen demasiado, vuelven a subir. Cuando suben demasiado, vuelven a bajar.

---

## 2. Con qué activos trabaja

El bot monitorea 6 activos ahora mismo:

| Ticker | Qué es | Por qué lo elegimos |
|---|---|---|
| **AAPL** | Apple | La acción más negociada del mundo. Alta liquidez, se mueve mucho. |
| **MSFT** | Microsoft | Similar a AAPL. Estable y líquido. |
| **SPY** | ETF del S&P 500 | Es como comprar "el mercado" completo. Oscila bastante. |
| **NVDA** | NVIDIA | Altísima volatilidad por el boom de IA. Ideal para mean reversion. |
| **TTWO** | Take-Two Interactive (Rockstar) | Holding de GTA VI. Catalizador de corto plazo. |
| **QQQ** | ETF del NASDAQ 100 | Las 100 tecnológicas más grandes. Buenas oscilaciones. |

**Todos son en mercado americano (NYSE/NASDAQ).** El mercado abre 09:30 y cierra 16:00 hora de Nueva York (ET). En Argentina eso es 10:30 a 17:00 en invierno.

---

## 3. Cómo decide el bot comprar

El bot usa tres indicadores juntos. Los tres tienen que estar de acuerdo para que entre:

### Indicador 1: Banda de Bollinger (la que manda)

Imaginate que el precio de una acción se mueve dentro de un "tubo". La banda tiene:
- **Línea del medio:** el precio promedio de los últimos 20 minutos
- **Banda superior:** +2 desviaciones estándar sobre el promedio
- **Banda inferior:** -2 desviaciones estándar bajo el promedio

**Estadísticamente, el precio está dentro del tubo el 95% del tiempo.** Cuando sale, es raro — y eso es la oportunidad.

```
Banda superior  ─────────────────────────────────────
                          ╱╲       ╱╲
Precio medio   ──────────╱  ╲────╱  ╲────────────────
                    ╱╲  ╱    ╲  ╱    ╲
Banda inferior ────╱  ╲╱      ╲╱      ╲───────────────
                 ↑                      ↑
               COMPRA                 VENTA (en corto)
```

**Señal de COMPRA:** precio toca (o baja de) la banda inferior  
**Señal de VENTA EN CORTO:** precio toca (o sube de) la banda superior

### Indicador 2: RSI (confirmador)

RSI = *Relative Strength Index*. Es un número de 0 a 100 que mide si algo está muy comprado o muy vendido.

- **RSI < 30** → "sobreventa" → la acción cayó demasiado, la gente sobrereaccionó, es probable que rebote
- **RSI > 70** → "sobrecompra" → la acción subió demasiado, es probable que corrija

**El bot solo compra si AMBOS criterios se cumplen:**  
`precio ≤ banda inferior` **Y** `RSI ≤ 30`

Esto reduce las falsas alarmas. Un precio bajo sin RSI bajo podría ser una caída legítima. Con los dos juntos es mucho más probable que sea un rebote.

### Indicador 3: ATR (para el stop loss)

ATR = *Average True Range*. Mide cuánto se mueve el precio típicamente en un período. Sirve para saber cuánto espacio darle al precio antes de decidir que la posición está perdida.

**Stop loss = precio de entrada − ATR × 1.5**

Si el precio cae 1.5 veces su movimiento típico desde donde entró, la posición se cierra automáticamente para no perder más.

---

## 4. Cómo decide salir de una posición

### Salida de largo (cuando compró)

**Salida normal:** el precio vuelve a la media (línea del medio de Bollinger)  
→ El bot vendió donde quería. Ganancia realizada.

**Salida forzada (stop loss):** el precio bajó más de ATR × 1.5 desde la entrada  
→ El bot asumió pérdida y salió. Mejor perder poco que mucho.

### Salida de corto (cuando vendió en corto)

**Salida normal:** el precio baja hasta la media  
→ Ganancia.

**Salida forzada:** el precio sube más de ATR × 1.5 desde la entrada  
→ Pérdida controlada.

---

## 5. Qué es "vender en corto" (short)

Esto confunde a mucha gente. Se puede ganar dinero cuando el precio BAJA.

¿Cómo? El broker te "presta" 10 acciones. Las vendés a $100 cada una ($1000 total). El precio baja a $90. Las comprás de vuelta por $900. Devolvés las 10 acciones al broker. Ganaste $100.

El bot puede hacer esto en paper trading (dinero ficticio) sin problema. Con dinero real requiere margen y tiene riesgos adicionales. **Por ahora estamos en paper trading — no hay riesgo de perder dinero real.**

---

## 6. Los límites de riesgo (lo que nunca va a pasar)

El bot tiene 5 reglas de riesgo que no se pueden violar:

| Regla | Límite | Por qué |
|---|---|---|
| Tamaño máximo por posición | 5% del equity | Si tenés $100,000, máximo $5,000 en un activo |
| Exposición total máxima | 70% del equity | Nunca invierte más de $70,000 en total |
| Drawdown máximo | 20% del equity | Si pierde $20,000 del total, para todo |
| Posiciones abiertas | Máximo 3 | No se puede diversificar en más de 3 al mismo tiempo |
| Pérdidas consecutivas | 4 | Después de 4 pérdidas seguidas, espera 15 minutos |

Si se viola el drawdown máximo, el **circuit breaker** se activa y el bot para completamente hasta que vos lo resetees manualmente. Esto es para que nunca se destruya solo.

---

## 7. Qué pasa con TTWO (Rockstar / GTA VI)

**Take-Two Interactive (TTWO)** es la empresa madre de Rockstar Games. GTA VI es el evento más anticipado en la historia de los videojuegos.

**Cómo lo maneja el bot ahora mismo:**
- Monitorea TTWO junto con los otros 5 activos
- Si el precio de TTWO cae a la banda inferior de Bollinger + RSI ≤ 30, compra (espera rebote)
- Lee noticias sobre TTWO desde Alpaca/Benzinga. Si salen buenas noticias sobre GTA VI, el sentiment score es alto — esto refuerza la señal pero no es un detonador solo

**Lo que el bot NO hace (todavía):**  
No detecta automáticamente "GTA VI salió al mercado → comprar TTWO agresivamente". Para eso habría que activar el módulo AI Research (necesita API keys de OpenAI y FMP que todavía no configuramos).

**Cómo podrías aprovecharlo manualmente:**  
Si salé una noticia bomba de GTA VI (fecha de lanzamiento confirmada, cifras de ventas récord), podés evaluar aumentar el límite del 5% temporalmente. Cambiás `max_position_size_pct: 0.10` en `config/settings.yaml` y rebuildeás el container. Pero siempre con conciencia del riesgo.

---

## 8. El ciclo de aprendizaje (por qué el bot mejora con el tiempo)

El bot tiene un "meta-learner" que analiza todas las señales que generó:
- ¿Cuándo las señales de mean_reversion resultaron en ganancias?
- ¿En qué condiciones de mercado funciona mejor? (¿mercado en rango o en tendencia?)

Cada 6 horas hace un reentrenamiento. Necesita mínimo 500 señales históricas para activarse. Al principio trabaja con reglas fijas. Después de una semana de operación debería tener datos suficientes para ajustarse.

El panel **ML Model Accuracy** en Grafana muestra qué tan bueno está siendo el modelo. Por ahora dice 0% porque no tiene datos. El lunes empieza a acumular.

---

## 9. El flujo completo de una operación (de inicio a fin)

```
1. Alpaca transmite precio de NVDA cada segundo (WebSocket)
         ↓
2. El bot agrega los precios en barras de 1 minuto (OHLCV)
         ↓
3. Calcula Bollinger, RSI, ATR con la nueva barra
         ↓
4. Estrategia evalúa: ¿precio ≤ banda inferior Y RSI ≤ 30?
         ↓
5. SÍ → genera señal ENTER_LONG con confianza 0.65
         ↓
6. Motor de riesgo valida:
   - ¿Tengo < 3 posiciones abiertas? ✓
   - ¿$5,000 no supera el 5% del equity? ✓
   - ¿El drawdown total < 20%? ✓
   - ¿No tuve 4 pérdidas seguidas? ✓
         ↓
7. Ejecuta orden de mercado en Alpaca Paper
         ↓
8. Alpaca confirma: orden llena a $X
         ↓
9. Bot guarda la posición, actualiza el dashboard
         ↓
10. Cada barra siguiente: ¿precio ≥ media de Bollinger?
          ↓
11. SÍ → señal EXIT_LONG → vende → ganancia/pérdida registrada
```

---

## 10. Dónde ver cada cosa

### Grafana (lo visual) — `http://localhost:3000`

| Panel | Qué estoy mirando |
|---|---|
| **Circuit Breaker** | Verde = operando, Rojo = parado. Si está rojo, hay que resetear. |
| **Account Equity** | Tu saldo en la cuenta paper. Empieza en $99,999. |
| **Open Positions** | Cuántas posiciones tiene el bot ahora mismo (máx 3) |
| **ML Accuracy** | % de acierto del modelo. Empieza en 0, mejora con el tiempo |
| **Equity Over Time** | La curva de tu cuenta. Debería subir gradualmente |
| **Signals Generated** | Cada puntito es un momento donde el bot detectó oportunidad |
| **Orders Submitted** | Cada orden que se mandó a Alpaca |
| **Risk Rejections** | Señales que el riesgo bloqueó. Normal ver algunos |

### Dashboard REST (técnico) — `http://127.0.0.1:8000/status`

Requiere el token del `.env`. Útil para ver:
- Qué noticias está leyendo el bot (`/news`)
- Las últimas órdenes (`/orders`)
- Las últimas señales (`/signals`)

### Logs (para debug) — terminal

```bash
# Todo lo que hace el bot
docker compose logs apex-trader -f

# Solo trades (señales y órdenes)
docker compose logs apex-trader -f | grep -i "signal\|order\|fill"

# Solo noticias
docker compose logs apex-trader -f | grep -i "news"

# Si hay errores
docker compose logs apex-trader -f | grep -i "error\|trip\|warn"
```

---

## 11. Qué no debería pasar (señales de alarma)

| Síntoma | Qué significa | Qué hacer |
|---|---|---|
| Circuit Breaker en ROJO | Se activó una protección de riesgo | Ver logs → entender por qué → resetear si está justificado |
| Equity bajando sostenido | El mercado está en tendencia (mean reversion no funciona en tendencias fuertes) | Revisar si está en trending market. Considerar parar. |
| 0 señales por muchas horas | El mercado está lateral muy estrecho (las bandas están muy cerradas) | Normal en días de baja volatilidad. El bot no fuerza trades. |
| `reconciler.drift` en logs | El bot tiene posiciones que la base de datos no conoce | Resetear circuit breaker + verificar posiciones en Alpaca |

---

## 12. La diferencia entre paper trading y dinero real

**Ahora mismo todo es simulado.** Alpaca Paper Trading usa:
- Precios reales de mercado
- Órdenes que "se ejecutan" como si fueran reales
- Pero con $100,000 ficticios

**No se puede perder dinero real en este estado.**

Cuando queramos pasar a dinero real hay que:
1. Abrir una cuenta real en Alpaca (no paper)
2. Cambiar `ALPACA_PAPER=false` en `.env`
3. Cargar dinero real en Alpaca
4. Revisar los resultados de semanas de paper trading primero

Recomendación: al menos 2-4 semanas de paper trading positivo antes de considerar dinero real.

---

*Última actualización: 2026-05-30*
