#!/usr/bin/env python3
"""
Bot de salidas VWAP STD para Alpaca (todo se calcula en el servidor, sin TradingView).

Qué hace:
  1. Vigila automáticamente cada acción que tengas en posición en Alpaca
     (las que compras después de filtrar con Momo Pro).
  2. Calcula el VWAP anclado a las 4:00 a.m. de Nueva York y su desviación estándar
     con cada operación (trade) en tiempo real.
  3. En cuanto el precio toca la banda superior N (3 por defecto) de 30m, 1H, 2H o 4H, vende el 100 % de la posición
     con una orden limitada agresiva (válida en premarket, sesión regular y after-hours).
  4. Si la orden no se llena en unos segundos, la cancela y la vuelve a mandar más abajo.
  5. Stop de protección siempre activo: vende todo si el precio cae un % debajo de tu precio promedio de compra.

Configuración: variables de entorno (ver .env.example).
"""

import asyncio
import json
import logging
import math
import os
import signal
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
import websockets

# ───────────────────────── CONFIGURACIÓN ─────────────────────────
def env(name, default):
    return os.environ.get(name, default)

API_KEY      = env("APCA_API_KEY_ID", "")
API_SECRET   = env("APCA_API_SECRET_KEY", "")
PAPER        = env("PAPER", "true").lower() == "true"
FEED         = env("FEED", "sip")                     # "sip" (todo el mercado, plan de pago) o "iex" (gratis, parcial)
BAND_MULT    = float(env("BAND_MULT", "3.0"))         # banda de salida: 3 = tercera banda
TIMEFRAMES   = [int(x) for x in env("TIMEFRAMES", "30,60,120,240").split(",") if x.strip()]  # minutos
MIN_BARS     = int(env("MIN_BARS", "2"))              # velas cerradas mínimas de cada temporalidad antes de usar su banda
USE_TICK_BAND = env("USE_TICK_BAND", "false").lower() == "true"   # banda extra calculada operación por operación
MIN_MINUTES  = float(env("MIN_MINUTES", "5"))         # minutos desde las 4:00 antes de permitir salidas
SLIP_PCT     = float(env("SLIP_PCT", "1.0"))          # % debajo del bid para la orden limitada
CHASE_SEC    = float(env("CHASE_SEC", "3"))           # segundos de espera antes de bajar el precio
MAX_TRIES    = int(env("MAX_TRIES", "4"))             # reintentos bajando el precio
DRY_RUN      = env("DRY_RUN", "true").lower() == "true"   # true = solo registra, no manda órdenes
STOP_PCT     = float(env("STOP_PCT", "5"))            # stop de protección SIEMPRE activo: % debajo de tu precio de compra
if STOP_PCT <= 0:
    STOP_PCT = 5.0                                    # no se puede apagar: si viene en 0 o negativo, usa 5 %
COOLDOWN_SEC = float(env("COOLDOWN_SEC", "30"))       # espera mínima entre intentos de salida de la misma acción
SESSION_START = (4, 0)                                # 4:00 a.m. Nueva York
SESSION_END   = (20, 0)                               # 8:00 p.m. Nueva York

NY = ZoneInfo("America/New_York")
TRADING_URL = "https://paper-api.alpaca.markets" if PAPER else "https://api.alpaca.markets"
TRADING_WS  = "wss://paper-api.alpaca.markets/stream" if PAPER else "wss://api.alpaca.markets/stream"
DATA_URL    = "https://data.alpaca.markets"
DATA_WS     = f"wss://stream.data.alpaca.markets/v2/{FEED}"
HEADERS     = {"APCA-API-KEY-ID": API_KEY, "APCA-API-SECRET-KEY": API_SECRET}

logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(levelname)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("vwap-bot")


# ───────────────────────── UTILIDADES ─────────────────────────
def parse_ts(s: str) -> datetime:
    """Convierte '2026-11-30T14:31:02.123456789Z' a datetime UTC (recorta nanosegundos)."""
    s = s.replace("Z", "").split("+")[0]
    if "." in s:
        base, frac = s.split(".", 1)
        s = f"{base}.{frac[:6].ljust(6, '0')}"
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)

def anchor_for(ts_utc: datetime) -> datetime | None:
    """Inicio del VWAP (4:00 NY) del día de esa operación; None si está fuera de 4:00–20:00 NY."""
    ny = ts_utc.astimezone(NY)
    start = ny.replace(hour=SESSION_START[0], minute=SESSION_START[1], second=0, microsecond=0)
    end = ny.replace(hour=SESSION_END[0], minute=SESSION_END[1], second=0, microsecond=0)
    if not (start <= ny < end):
        return None
    return start.astimezone(timezone.utc)

def is_regular(ts_utc: datetime) -> bool:
    ny = ts_utc.astimezone(NY)
    return ny.weekday() < 5 and (9, 30) <= (ny.hour, ny.minute) < (16, 0)

def round_down_price(p: float) -> float:
    """Precio válido de venta: 2 decimales desde $1, 4 decimales debajo de $1."""
    dec = 2 if p >= 1 else 4
    f = 10 ** dec
    return math.floor(p * f) / f


def fmt_qty(q: float) -> str:
    return str(int(q)) if float(q).is_integer() else f"{q:.9f}".rstrip("0").rstrip(".")


# ───────────────────────── VWAP + DESVIACIÓN ─────────────────────────
@dataclass
class TFAgg:
    """VWAP + desviación de una temporalidad, igual que TradingView: hlc3 de cada vela ponderado por volumen.
    Incluye la vela en formación, así la banda se mueve en vivo como en el gráfico."""
    minutes: int
    sum_v: float = 0.0
    sum_pv: float = 0.0
    sum_p2v: float = 0.0
    closed: int = 0
    idx: int = -1
    h: float = 0.0
    l: float = 0.0
    c: float = 0.0
    v: float = 0.0

    def reset(self):
        self.sum_v = self.sum_pv = self.sum_p2v = 0.0
        self.closed, self.idx, self.v = 0, -1, 0.0

    def _close_bar(self):
        if self.v > 0:
            p = (self.h + self.l + self.c) / 3.0
            self.sum_v += self.v
            self.sum_pv += p * self.v
            self.sum_p2v += p * p * self.v
            self.closed += 1

    def update(self, idx: int, h: float, l: float, c: float, v: float):
        if idx != self.idx:
            if self.idx >= 0:
                self._close_bar()
            self.idx, self.h, self.l, self.c, self.v = idx, h, l, c, v
        else:
            self.h, self.l, self.c, self.v = max(self.h, h), min(self.l, l), c, self.v + v

    def band(self, mult: float):
        if self.closed < MIN_BARS:
            return None, None
        sv, spv, sp2v = self.sum_v, self.sum_pv, self.sum_p2v
        if self.v > 0:
            p = (self.h + self.l + self.c) / 3.0
            sv, spv, sp2v = sv + self.v, spv + p * self.v, sp2v + p * p * self.v
        if sv <= 0:
            return None, None
        vw = spv / sv
        sd = math.sqrt(max(sp2v / sv - vw * vw, 0.0))
        return (vw + mult * sd, vw) if sd > 0 else (None, None)


@dataclass
class SymState:
    symbol: str
    qty: float = 0.0
    avg_entry: float = 0.0
    last_exit_try: float = float("-inf")
    anchor: datetime | None = None
    sum_v: float = 0.0
    sum_pv: float = 0.0
    sum_p2v: float = 0.0
    bid: float = 0.0
    last: float = 0.0
    exiting: bool = False
    seeding: bool = True
    seed_until: datetime | None = None
    buffer: list = field(default_factory=list)
    tfs: dict = field(default_factory=lambda: {m: TFAgg(m) for m in TIMEFRAMES})

    def reset(self, anchor):
        self.anchor, self.sum_v, self.sum_pv, self.sum_p2v = anchor, 0.0, 0.0, 0.0
        for agg in self.tfs.values():
            agg.reset()

    def add_bar(self, h: float, l: float, c: float, vol: float, ts: datetime):
        """Actualiza las velas de 30m, 1H, 2H y 4H (alineadas a las 4:00 NY, como TradingView)."""
        a = anchor_for(ts)
        if a is None or vol <= 0:
            return
        if self.anchor != a:
            self.reset(a)
        mins = (ts - a).total_seconds() / 60.0
        for m, agg in self.tfs.items():
            agg.update(int(mins // m), h, l, c, vol)

    def add(self, price: float, vol: float, ts: datetime):
        a = anchor_for(ts)
        if a is None or vol <= 0:
            return False
        if self.anchor != a:          # nuevo día: reinicia a las 4:00, nunca a las 9:30
            self.reset(a)
        self.sum_v += vol
        self.sum_pv += price * vol
        self.sum_p2v += price * price * vol
        return True

    def bands(self):
        if self.sum_v <= 0:
            return None, None
        vwap = self.sum_pv / self.sum_v
        var = max(self.sum_p2v / self.sum_v - vwap * vwap, 0.0)
        return vwap, math.sqrt(var)


# ───────────────────────── BOT ─────────────────────────
class Bot:
    def __init__(self):
        self.states: dict[str, SymState] = {}
        self.http: aiohttp.ClientSession | None = None
        self.data_ws = None
        self.stop = asyncio.Event()

    # ---------- REST ----------
    async def get(self, url, **params):
        async with self.http.get(url, params=params) as r:
            r.raise_for_status()
            return await r.json()

    async def positions(self):
        return await self.get(f"{TRADING_URL}/v2/positions")

    async def submit_sell(self, symbol, qty, limit_price, extended):
        body = {"symbol": symbol, "qty": fmt_qty(qty), "side": "sell", "type": "limit",
                "time_in_force": "day", "limit_price": f"{limit_price}", "extended_hours": extended}
        if DRY_RUN:
            log.warning("DRY_RUN orden NO enviada: %s", body)
            return {"id": None, "status": "dry_run"}
        async with self.http.post(f"{TRADING_URL}/v2/orders", json=body) as r:
            data = await r.json()
            if r.status >= 300:
                log.error("Orden rechazada %s: %s", symbol, data)
                return None
            return data

    async def order_status(self, oid):
        return await self.get(f"{TRADING_URL}/v2/orders/{oid}")

    async def cancel(self, oid):
        async with self.http.delete(f"{TRADING_URL}/v2/orders/{oid}") as r:
            return r.status

    # ---------- Alta de una acción a vigilar ----------
    async def watch(self, symbol, qty, avg=0.0):
        st = self.states.get(symbol)
        if st:
            st.qty = qty
            if avg:
                st.avg_entry = avg
            return
        st = SymState(symbol, qty=qty, avg_entry=avg)
        self.states[symbol] = st
        log.info("Vigilando %s (%s acciones, compra promedio %.4f)", symbol, fmt_qty(qty), avg)
        await self.subscribe([symbol])
        await self.seed(st)

    async def seed(self, st: SymState):
        """Carga las velas de 1 min desde las 4:00 NY para que el VWAP arranque completo."""
        now = datetime.now(timezone.utc)
        a = anchor_for(now)
        if a is None:
            st.seeding, st.seed_until = False, now
            return
        bars, token = [], None
        while True:
            params = {"timeframe": "1Min", "start": a.isoformat().replace("+00:00", "Z"),
                      "feed": FEED, "limit": 10000, "adjustment": "raw"}
            if token:
                params["page_token"] = token
            try:
                data = await self.get(f"{DATA_URL}/v2/stocks/{st.symbol}/bars", **params)
            except Exception as e:
                log.error("No pude cargar velas de %s: %s", st.symbol, e)
                break
            bars += data.get("bars") or []
            token = data.get("next_page_token")
            if not token:
                break
        last_t = a
        for b in bars:
            t = parse_ts(b["t"])
            st.add((b["h"] + b["l"] + b["c"]) / 3.0, float(b["v"]), t)   # hlc3, igual que TradingView
            st.add_bar(float(b["h"]), float(b["l"]), float(b["c"]), float(b["v"]), t)
            last_t = t + timedelta(minutes=1)
        st.seed_until = last_t
        for price, vol, t in st.buffer:                 # trades que llegaron mientras cargaba
            if t >= st.seed_until:
                st.add(price, vol, t)
                st.add_bar(price, price, price, vol, t)
        st.buffer.clear()
        st.seeding = False
        vw, sd = st.bands()
        tf_txt = " | ".join(f"{m}m banda3={(st.tfs[m].band(BAND_MULT)[0] or 0):.4f}" for m in TIMEFRAMES)
        log.info("%s VWAP listo con %d velas: VWAP=%.4f | %s", st.symbol, len(bars), vw or 0, tf_txt)

    async def subscribe(self, symbols):
        if self.data_ws is not None:
            try:
                await self.data_ws.send(json.dumps({"action": "subscribe", "trades": symbols, "quotes": symbols}))
            except Exception as e:
                log.error("Error al suscribir %s: %s", symbols, e)

    # ---------- Lógica de salida ----------
    def on_trade(self, sym, price, vol, ts):
        st = self.states.get(sym)
        if not st:
            return
        st.last = price
        if st.seeding:
            st.buffer.append((price, vol, ts))
            return
        if st.seed_until and ts < st.seed_until:
            return
        if not st.add(price, vol, ts):
            return
        try:
            self.check_exit(st, sym, price, ts)       # compara contra la banda tal como estaba al llegar la operación
        finally:
            st.add_bar(price, price, price, vol, ts)

    def check_exit(self, st, sym, price, ts):
        if st.qty <= 0 or st.exiting or time.monotonic() - st.last_exit_try < COOLDOWN_SEC:
            return
        reason = None
        if st.avg_entry > 0 and price <= st.avg_entry * (1 - STOP_PCT / 100):
            reason = f"STOP {STOP_PCT:.1f}% (compra {st.avg_entry:.4f})"
        else:
            hits = []
            for m, agg in st.tfs.items():                  # banda 3 de 30m, 1H, 2H y 4H, en vivo
                band, vw = agg.band(BAND_MULT)
                if band and price >= band:
                    hits.append(f"{m}m {band:.4f}")
            if USE_TICK_BAND and ts - st.anchor >= timedelta(minutes=MIN_MINUTES):
                vw, sd = st.bands()
                if sd and price >= vw + BAND_MULT * sd:
                    hits.append(f"tick {vw + BAND_MULT * sd:.4f}")
            if hits:
                reason = f"BANDA {BAND_MULT:.1f} tocada en " + ", ".join(hits)
        if reason:
            st.exiting = True
            st.last_exit_try = time.monotonic()
            lag_ms = (datetime.now(timezone.utc) - ts).total_seconds() * 1000
            log.warning("SALIDA %s: precio %.4f | %s | retraso del dato %.0f ms", sym, price, reason, lag_ms)
            asyncio.create_task(self.exit_position(st))

    async def exit_position(self, st: SymState):
        t0 = time.perf_counter()
        try:
            for i in range(MAX_TRIES):
                qty = st.qty
                if qty <= 0:
                    return
                ref = st.bid or st.last
                px = round_down_price(ref * (1 - SLIP_PCT / 100 * (i + 1)))
                extended = not is_regular(datetime.now(timezone.utc))
                order = await self.submit_sell(st.symbol, qty, px, extended)
                log.info("Orden venta %s qty=%s limit=%s ext=%s intento %d (%.0f ms)",
                         st.symbol, qty, px, extended, i + 1, (time.perf_counter() - t0) * 1000)
                if not order or DRY_RUN:
                    return
                oid, waited = order["id"], 0.0
                while waited < CHASE_SEC:
                    await asyncio.sleep(0.25)
                    waited += 0.25
                    try:
                        o = await self.order_status(oid)
                    except Exception as e:
                        log.error("No pude leer la orden %s: %s", oid, e)
                        continue
                    if o["status"] == "filled":
                        log.warning("VENDIDO %s a %s en %.0f ms", st.symbol, o.get("filled_avg_price"),
                                    (time.perf_counter() - t0) * 1000)
                        st.qty = 0
                        return
                    if o["status"] in ("canceled", "rejected", "expired"):
                        break
                try:
                    await self.cancel(oid)
                except Exception as e:
                    log.error("No pude cancelar %s: %s", oid, e)
                await asyncio.sleep(0.2)
                await self.refresh_positions()
            log.error("No se pudo vender %s después de %d intentos. Revísalo a mano.", st.symbol, MAX_TRIES)
        finally:
            st.exiting = False

    async def refresh_positions(self):
        try:
            pos = await self.positions()
        except Exception as e:
            log.error("No pude leer posiciones: %s", e)
            return
        held = {p["symbol"]: (float(p["qty"]), float(p.get("avg_entry_price") or 0))
                for p in pos if float(p["qty"]) > 0}
        for sym, st in self.states.items():
            q, avg = held.get(sym, (0.0, 0.0))
            st.qty = q
            if avg:
                st.avg_entry = avg
        for sym, (q, avg) in held.items():
            if sym not in self.states:
                await self.watch(sym, q, avg)

    # ---------- Streams ----------
    async def run_data_stream(self):
        while not self.stop.is_set():
            try:
                async with websockets.connect(DATA_WS, max_size=None, ping_interval=15) as ws:
                    await ws.recv()
                    await ws.send(json.dumps({"action": "auth", "key": API_KEY, "secret": API_SECRET}))
                    log.info("Datos: %s", await ws.recv())
                    self.data_ws = ws
                    if self.states:
                        await self.subscribe(list(self.states))
                    async for raw in ws:
                        for m in json.loads(raw):
                            t = m.get("T")
                            if t == "t":
                                self.on_trade(m["S"], float(m["p"]), float(m["s"]), parse_ts(m["t"]))
                            elif t == "q":
                                st = self.states.get(m["S"])
                                if st and m.get("bp"):
                                    st.bid = float(m["bp"])
                            elif t == "error":
                                log.error("Datos error: %s", m)
                            elif t == "success" or t == "subscription":
                                log.info("Datos: %s", m)
            except Exception as e:
                log.error("Stream de datos caído (%s). Reconectando en 2 s...", e)
            self.data_ws = None
            await asyncio.sleep(2)

    async def run_trading_stream(self):
        while not self.stop.is_set():
            try:
                async with websockets.connect(TRADING_WS, max_size=None, ping_interval=15) as ws:
                    await ws.send(json.dumps({"action": "auth", "key": API_KEY, "secret": API_SECRET}))
                    await ws.send(json.dumps({"action": "listen", "data": {"streams": ["trade_updates"]}}))
                    async for raw in ws:
                        msg = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
                        if msg.get("stream") != "trade_updates":
                            continue
                        d = msg["data"]
                        if d.get("event") in ("fill", "partial_fill"):
                            sym = d["order"]["symbol"]
                            q = float(d.get("position_qty") or 0)
                            log.info("Ejecución %s %s %s | posición ahora %.0f", d["order"]["side"], sym, d.get("qty"), q)
                            if q > 0:
                                await self.watch(sym, q)
                                await self.refresh_positions()      # trae el precio promedio de compra
                            elif sym in self.states:
                                self.states[sym].qty = 0
            except Exception as e:
                log.error("Stream de órdenes caído (%s). Reconectando en 2 s...", e)
            await asyncio.sleep(2)

    async def reconcile_loop(self):
        while not self.stop.is_set():
            await self.refresh_positions()
            await asyncio.sleep(30)

    async def main(self):
        if not API_KEY or not API_SECRET:
            raise SystemExit("Faltan APCA_API_KEY_ID y APCA_API_SECRET_KEY")
        log.info("Bot VWAP | %s | feed=%s | banda=%.1f en %s min | stop=%s | DRY_RUN=%s",
                 "PAPER" if PAPER else "REAL", FEED, BAND_MULT, TIMEFRAMES, f"{STOP_PCT}%", DRY_RUN)
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as http:   # conexión persistente
            self.http = http
            tasks = [asyncio.create_task(c) for c in
                     (self.run_data_stream(), self.run_trading_stream(), self.reconcile_loop())]
            await self.stop.wait()
            for t in tasks:
                t.cancel()


if __name__ == "__main__":
    bot = Bot()
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, bot.stop.set)
    loop.run_until_complete(bot.main())