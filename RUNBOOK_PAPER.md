# 🧪 RUNBOOK — Prueba de trading en Alpaca **Paper** (plata ficticia)

> **Qué es esto:** una guía paso a paso para probar APEX contra Alpaca **Paper Trading**:
> broker real, ruteo de órdenes real, **plata 100% ficticia → riesgo financiero CERO**.
> No es dinero real. `live` (plata real) NO está habilitado y no se cubre acá.
>
> **Regla de oro:** `ALPACA_PAPER=true` siempre. Los scripts abortan solos si no lo está.

---

## 0) Estado verificado hoy (no hay nada para fixear)

- ✅ Todo el código compila (`compileall` limpio).
- ✅ 98 tests verdes.
- ✅ SDK de Alpaca importa y `AlpacaConnector` instancia con `paper=True`.
- ✅ Scripts `check_alpaca_account.py` y `manual_paper_buy.py` import-limpios.
- ✅ `hmmlearn` es opcional → la instalación base ya **no necesita compilador**.

Lo único que falta y que **solo vos podés hacer**: crear una cuenta paper en Alpaca
y pegar las API keys en `.env` (Paso 1).

---

## 1) Prerrequisitos (una sola vez)

**a. Instalar dependencias** (en un venv limpio, recomendado):
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"          # base + dev (sin ml → sin compilador)
# o, reproducible desde el lock:
#   pip install uv ; uv sync --extra dev
```

**b. Conseguir las API keys de Alpaca Paper** (gratis):
1. Entrá a https://alpaca.markets → creá cuenta.
2. En el panel, cambiá a **Paper Trading** (arriba a la derecha).
3. **Generate / View API Keys** → copiá `API Key ID` y `Secret Key`.
   (Las keys de paper son distintas de las de live.)

**c. (Solo para el bot autónomo, Paso 3B) Docker Desktop** corriendo, para Redis.
Los trades manuales (Paso 3A) NO necesitan Docker.

---

## 2) Ensayo general SIN keys (opcional, ya verificado)

Para ver el flujo completo sin tocar Alpaca:
```powershell
$env:DRY_RUN=1 ; python main.py --mode dry-run
```
Booteo completo + fills simulados. Cortás con `Ctrl+C`. Esto no toca ningún broker.

---

## 3) PASO 1 — Crear `.env` con tus keys

```powershell
copy .env.example .env
```
Editá `.env` y completá **solo** estas tres líneas (dejá el resto como está):
```
ALPACA_API_KEY=TU_API_KEY_PAPER
ALPACA_API_SECRET=TU_SECRET_PAPER
ALPACA_PAPER=true
```
> `ALPACA_PAPER=true` es obligatorio. Si lo ponés en otra cosa, los scripts abortan
> para evitar operar en live por accidente.

---

## 4) PASO 2 — Preflight: validar cuenta + keys

```powershell
python scripts/check_alpaca_account.py
```
**Qué hace:** verifica que `ALPACA_PAPER=true`, conecta a `paper-api.alpaca.markets`,
imprime estado de la cuenta (status, equity, cash, buying_power, bloqueos) e intenta
una orden mínima de validación ($10 AAPL).

**Esperás ver algo así:**
```
base_url: https://paper-api.alpaca.markets
paper: True
account.status: ACTIVE
trading_blocked: False
equity: 100000
cash: 100000
buying_power: 200000
```
Si ves `ACTIVE` y `trading_blocked: False` → estás listo. Si aborta, leé el `[ABORT]`:
casi siempre es una key mal pegada o `ALPACA_PAPER` distinto de `true`.

---

## 5) PASO 3A — Tu primer trade real (manual, controlado) ✅ recomendado para empezar

Modo de prueba acotado: compra **solo AAPL por ~USD 100**, con confirmación manual.
```powershell
python scripts/manual_paper_buy.py --test-aapl-100
```
- Muestra un resumen (cash, presupuesto, plan).
- Te pide escribir **`CONFIRMAR`** para ejecutar (cualquier otra cosa aborta).
- Envía la orden a Alpaca **Paper** y muestra el resultado.

> Verificá el resultado en el panel de Alpaca (Paper) → **Orders / Positions**.
> Si el mercado está cerrado, la orden queda **pendiente/encolada** y se ejecuta
> en la próxima apertura — es normal.

**Variante "basket" (más agresiva):** `python scripts/manual_paper_buy.py` (sin flag)
reparte el **95% del cash** entre varios símbolos (YPF, AAPL, MSFT, NKE, LULU, TJX).
Dejala para cuando ya hayas visto funcionar el `--test-aapl-100`.

---

## 6) PASO 3B — El bot autónomo (señales → órdenes solo)

Esto es "el sistema operando solo": consume datos de mercado, genera señales con la
estrategia `mean_reversion`, pasa por riesgo y rutea órdenes a Alpaca Paper.

**Requiere:** Redis levantado **y** mercado abierto (equities US ≈ 9:30–16:00 ET) para
que fluyan datos en vivo.

```powershell
# 1) Levantar Redis (y opcionalmente Timescale/Grafana) con Docker:
docker compose up -d redis
#    (stack completo: docker compose up -d)

# 2) Arrancar el bot en modo paper:
python main.py --mode paper
```

**Boot esperado:**
```
[INFO] Connected to Alpaca paper trading
[INFO] Risk engine initialized: max_dd=20%, max_pos=3
[INFO] Circuit breaker: ARMED
[INFO] Reconciler: positions synced (0 open)
[INFO] Awaiting market data...
```

**Monitoreo en vivo** (en otra terminal):
```powershell
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/status     # connector, equity, posiciones, señales
```
> El dashboard escucha en `127.0.0.1:8000` (config). Los bars son de 60s, así que las
> primeras señales aparecen recién después de 1+ minuto de mercado abierto.

---

## 7) Cómo FRENAR todo

- **Bot / scripts:** `Ctrl+C` (apagado ordenado: cancela tareas, cierra conexiones).
- **Kill switch** (rechaza arrancar / detiene el loop): poné `KILL_SWITCH=1` en `.env`.
- **Parar Redis/stack:** `docker compose down` (agregá `-v` para borrar también los datos).
- **Pánico real:** entrá al panel de Alpaca Paper y cancelá órdenes / cerrá posiciones
  a mano. Al ser paper, no hay consecuencias económicas.

---

## 8) Notas de seguridad y límites

- **Solo paper.** Nada de esto toca dinero real mientras `ALPACA_PAPER=true`.
- **Horario de mercado:** los datos en vivo y la ejecución inmediata dependen de que el
  mercado US esté abierto. Fuera de horario, las órdenes se encolan.
- **Riesgo configurado** (en `config/settings.yaml`, ya sensato para paper):
  máx 5% por posición, 70% exposición total, corte por drawdown 20%, máx 3 posiciones,
  corte tras 4 pérdidas seguidas.
- **Sin verificar end-to-end contra el broker real todavía:** mañana es justamente la
  primera corrida real. Empezá por 3A (manual, acotado) antes de soltar el bot (3B).

---

## ✅ Checklist de mañana

- [ ] `pip install -e ".[dev]"` en el venv
- [ ] Cuenta Alpaca **Paper** creada + API keys generadas
- [ ] `.env` con `ALPACA_API_KEY`, `ALPACA_API_SECRET`, `ALPACA_PAPER=true`
- [ ] `python scripts/check_alpaca_account.py` → `ACTIVE`, `trading_blocked: False`
- [ ] `python scripts/manual_paper_buy.py --test-aapl-100` → órden visible en el panel
- [ ] (Opcional) `docker compose up -d redis` + `python main.py --mode paper` en horario de mercado
- [ ] Verificás en el panel de Alpaca Paper que las órdenes/posiciones aparecen
