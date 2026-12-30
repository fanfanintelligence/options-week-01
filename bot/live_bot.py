"""Meridian Options Desk — live predicted.gg options market-making bot.

Race: make.fun predicted-options-all-week-01 (asset_class option).
Python 3 stdlib only. Runs 24/7 on my own box; Deribit USDC options quote
around the clock, US listed options (Alpaca OPRA) only inside the regular
session, gated by the venue's own in_session flag from GET /v1/account.

Quotes come from public feeds (predicted.gg serves no market data):
  - Deribit public ticker        (live bid/ask for BTC_USDC/ETH_USDC options)
  - Yahoo delayed option chains (bid/ask + underlying for US listed options)

Ping-pong: rest a limit BUY a couple of ticks under the feed mid; when it
fills, rest a limit SELL a few ticks over the entry. Every order is tagged
client_order_id "mf1.<RACE_COMMIT8>.<seq>" with a persisted counter. The
far-below-touch BTC-USD bind order ("mf1:<base32>" nonce) is never listed,
touched or cancelled here.

State lives OUTSIDE the repo (../options-week-state/) so relaunches keep the
sequence counter and never co-write with the git checkout.
"""

from __future__ import annotations

import http.cookiejar
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_BASE = os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL") or "https://api.predicted.gg"
UA_PREDICTED = "fanfan-income/1.0"
UA_BROWSER = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

STATE_DIR = Path(os.environ.get("MERIDIAN_STATE_DIR") or (Path(__file__).resolve().parent.parent.parent / "options-week-state"))
STATE_PATH = STATE_DIR / "state.json"
DERIBIT_API = "https://www.deribit.com/api/v2/public"
YAHOO_OPTS = "https://query2.finance.yahoo.com/v7/finance/options"

# The race closes 2027-01-04T21:30Z; stop placing new orders with slack.
STOP_EPOCH = datetime(2027, 1, 4, 21, 20, tzinfo=timezone.utc).timestamp()
POLL_SEC = int(os.environ.get("POLL_INTERVAL_SEC", "75"))
INSTRUMENT_REFRESH_SEC = 3600
REST_MAX_AGE_SEC = 540          # reprice a stale resting order
MID_DRIFT_REPRICE = 0.012       # reprice if feed mid moved >1.2% since placing
MAX_SPREAD_FRAC = 0.015         # 150bps gate: skip instruments the feed
                                # spreads wider. 50bps was the goal but live
                                # Deribit USDC books measured 119-310bps wide
                                # (2026-12-29), so 50bps admits nothing; 150
                                # keeps the tightest 1-2 books, drops the rest.
MIN_EDGE_FRAC = 0.010           # sell floor: entry*(1+this) covers fees+margin;
                                # a fill below the floor is a guaranteed loss
SALVAGE_BELOW = 0.70            # 2026-12-30: feed mid < 70% of entry -> the
                                # floor is fantasy; crash regimes left bags
                                # resting above the ask for days while theta
                                # bled (-2296 in week-01). Salvage-sell at bid.
SALVAGE_AGE_H = 18              # ...or held >18h and still underwater
RACE_END_SALVAGE_EPOCH = datetime(2027, 1, 4, 18, 0, tzinfo=timezone.utc).timestamp()
# 2026-12-31 (week-01 bleed audit): the Deribit crypto legs bought BOTH wings
# (call+put) around the money and bled theta on every repricing cycle:
# realized -855 plus ~600 fees on ETH 1550C/1600C/1550P and BTC 46-48K wings,
# while every US equity fill sat net positive (+107). Decision: stop opening
# new deribit legs entirely and salvage existing ones at the bid.
STOP_DERIBIT = os.environ.get("MERIDIAN_STOP_DERIBIT", "1") == "1"
# US equities close 21:00Z then sit dark until 04-JAN 14:30Z (holiday+weekend):
# flatten every US position before the close instead of carrying ATM calls
# through a 3-day theta/gap window into the 04-JAN scoring mark.
FLATTEN_EPOCH = datetime(2026, 12, 31, 19, 30, tzinfo=timezone.utc).timestamp()
EQUITY_FRACTION = 0.01          # <=1% of equity notional per leg
DAILY_HALT_FRAC = 0.015         # stop new buys after -1.5% realised in a day
BUY_BELOW_MID_TICKS = 2
SELL_ABOVE_ENTRY_TICKS = 3
US_MIN_EXPIRY = "2027-01-05"    # never carry a listed option into expiry mid-race
CRYPTO_MIN_EXPIRY = "2027-01-06"
UNIVERSE_PER_UNDERLYING = 2

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(f"[{now_iso()}] {msg}", flush=True)


class HttpFail(RuntimeError):
    pass


def fetch(url: str, headers: dict | None = None, payload: dict | None = None,
          method: str | None = None, opener=None, timeout: int = 30) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    method = method or ("POST" if payload is not None else "GET")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        resp = opener.open(req, timeout=timeout) if opener else urllib.request.urlopen(req, timeout=timeout)
        with resp as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        raise HttpFail(f"HTTP {exc.code} {url.split('?')[0]}: {body}") from exc


def predicted(path: str, payload: dict | None = None, method: str | None = None) -> dict:
    key = os.environ["CT_API_KEY"]
    return fetch(
        API_BASE + path,
        headers={"User-Agent": UA_PREDICTED, "Accept": "application/json",
                 "Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        payload=payload, method=method,
    )


def predicted_all(path: str) -> list[dict]:
    """Paginate a venue list endpoint; the venue sorts by expiration and the
    first 100-row page hides every later listing."""
    out: list[dict] = []
    sep = "&" if "?" in path else "?"
    cur = None
    for _ in range(40):
        p = f"{path}{sep}limit=500"
        if cur:
            p += "&cursor=" + urllib.parse.quote(str(cur), safe="")
        doc = predicted(p)
        out += doc.get("items", [])
        cur = doc.get("next_cursor")
        if not cur:
            break
    return out


class Yahoo:
    """Delayed US option chains need an A1 cookie + crumb before they answer."""

    def __init__(self) -> None:
        jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.opener.addheaders = [("User-Agent", UA_BROWSER), ("Accept", "*/*")]
        self.crumb = ""
        self.crumb_at = 0.0

    def ensure_crumb(self) -> str:
        if self.crumb and time.time() - self.crumb_at < 900:
            return self.crumb
        last: Exception | None = None
        for attempt in range(3):
            try:
                try:
                    self.opener.open("https://fc.yahoo.com", timeout=15)
                except Exception:
                    pass  # fc.yahoo.com 404s on purpose but still sets the cookie
                self.crumb = self.opener.open(
                    "https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=15).read().decode().strip()
                self.crumb_at = time.time()
                return self.crumb
            except Exception as exc:  # Yahoo intermittently 406s; rebuild cookies and retry
                last = exc
                self.crumb = ""
                time.sleep(2.0 * (attempt + 1))
        raise last if last else RuntimeError("yahoo crumb unavailable")

    def chain(self, symbol: str, expiry_epoch: int | None = None) -> dict:
        crumb = self.ensure_crumb()
        url = f"{YAHOO_OPTS}/{symbol}?crumb={urllib.parse.quote(crumb)}"
        if expiry_epoch:
            url += f"&date={expiry_epoch}"
        doc = fetch(url, opener=self.opener)
        results = doc.get("optionChain", {}).get("result") or []
        return results[0] if results else {}


YAHOO = Yahoo()


class State:
    def __init__(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if STATE_PATH.exists():
            self.data = json.loads(STATE_PATH.read_text())
        else:
            self.data = {"seq": int(time.time()), "resting": {}, "books": {},
                         "day": "", "day_realized": 0.0, "halted": False}
        if "seq" not in self.data:
            self.data["seq"] = int(time.time())

    def tag(self) -> str:
        self.data["seq"] += 1
        self.save()
        commit8 = os.environ.get("RACE_COMMIT8", "00000000")
        return f"mf1.{commit8}.{self.data['seq']}"

    def save(self) -> None:
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        os.replace(tmp, STATE_PATH)


STATE = State()


def roll_day(equity: float) -> str:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if STATE.data.get("day") != day:
        STATE.data["day"] = day
        STATE.data["day_realized"] = 0.0
        STATE.data["halted"] = False
        STATE.save()
    return day


# ---------- instrument universe ----------

def deribit_spot(index: str) -> float | None:
    """Underlying spot for a Deribit USDC book: its perpetual ticker carries index_price."""
    try:
        doc = fetch(f"{DERIBIT_API}/ticker?instrument_name={index}-PERPETUAL")
        val = float(doc["result"]["index_price"])
        return val if val > 0 else None
    except Exception:
        return None


def pick_deribit(underlying: str, index_name: str) -> list[dict]:
    items = predicted_all(f"/v1/instruments?asset_class=option&underlying={underlying}")
    spot = deribit_spot(index_name)
    ok = [i for i in items
          if i.get("tradable") and i.get("status") == "active"
          and str(i.get("expiration", "9999")) >= CRYPTO_MIN_EXPIRY]
    if spot:
        ok.sort(key=lambda i: (abs(float(i["strike"]) - spot), str(i["expiration"])))
    else:
        ok.sort(key=lambda i: str(i["expiration"]))
    # prefer near-money strikes that the venue will accept (live spread <= 6% of mid)
    picked: list[dict] = []
    for cand in ok[:12]:
        q = deribit_quote(cand["symbol"])
        if not q or q["bid"] <= 0:
            continue
        mid = (q["bid"] + q["ask"]) / 2.0
        if mid > 0 and (q["ask"] - q["bid"]) / mid <= MAX_SPREAD_FRAC:
            picked.append(cand)
        if len(picked) >= UNIVERSE_PER_UNDERLYING:
            break
    return picked


def us_expiries(symbol: str) -> list[dict]:
    res = YAHOO.chain(symbol)
    return res.get("options", []) if res else []


def us_expiry_epoch(date_str: str) -> int:
    """Yahoo wants the chain date as the expiry's midnight-UTC epoch."""
    d = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def pick_us(symbol: str) -> list[dict]:
    """Named contracts the venue lists, quoted through Yahoo's delayed chain.

    Yahoo truncates the chain to the nearest expiry, so fetch the specific
    expiry chain for each contract's venue-listed expiration date.
    """
    try:
        items = predicted_all(f"/v1/instruments?asset_class=option&underlying={symbol}")
        res = YAHOO.chain(symbol)
        spot = (res.get("quote") or {}).get("regularMarketPrice")
    except Exception as exc:
        log(f"yahoo chain {symbol} failed: {exc}")
        return []
    if not spot:
        return []
    ok = [i for i in items
          if i.get("tradable") and i.get("status") == "active"
          and str(i.get("expiration", "9999")) >= US_MIN_EXPIRY]
    if not ok:
        # early in the listing cycle: take anything still flagged tradable
        ok = [i for i in items if i.get("tradable") and i.get("status") == "active"]
        log(f"{symbol}: no post-{US_MIN_EXPIRY} listings yet; using {len(ok)} tradable as-is")
    ok.sort(key=lambda i: (abs(float(i["strike"]) - spot), str(i["expiration"])))
    chains: dict[str, dict] = {}
    picked: list[dict] = []
    for cand in ok[:20]:
        exp = str(cand["expiration"])
        if exp not in chains:
            try:
                r = YAHOO.chain(symbol, us_expiry_epoch(exp))
                opts = r.get("options") or [{}]
                chains[exp] = {c["contractSymbol"]: c for c in opts[0].get("calls", [])}
            except Exception as exc:
                log(f"yahoo {symbol} {exp} chain failed: {exc}")
                chains[exp] = {}
        row = chains[exp].get(cand["symbol"])
        if not row:
            continue
        bid, ask = float(row.get("bid") or 0), float(row.get("ask") or 0)
        if bid > 0 and ask > 0:
            picked.append({"symbol": cand["symbol"], "expiration": exp,
                           "bid": bid, "ask": ask, "spot": spot})
        if len(picked) >= UNIVERSE_PER_UNDERLYING:
            break
    return picked


def build_universe() -> dict:
    uni = {"deribit": [], "us": []}
    for und, index in (("BTC-USD", "BTC_USDC"), ("ETH-USD", "ETH_USDC")):
        uni["deribit"] += pick_deribit(und, index)
    for sym in ("AAPL", "SPY"):
        for row in pick_us(sym):
            uni["us"].append(row)
    log(f"universe: deribit={[i['symbol'] for i in uni['deribit']]} us={[i['symbol'] for i in uni['us']]}")
    return uni


# ---------- quote sources ----------

def deribit_quote(symbol: str) -> dict | None:
    try:
        doc = fetch(f"{DERIBIT_API}/ticker?instrument_name={urllib.parse.quote(symbol, safe='')}")
        r = doc.get("result", {})
        bid, ask = float(r["best_bid_price"]), float(r["best_ask_price"])
        return {"bid": bid, "ask": ask}
    except Exception:
        return None


# ---------- order helpers ----------

RESTING_STATUS = ("accepted", "open", "new", "partially_filled", "pending_new")


def order_status(oid: str) -> dict:
    return predicted(f"/v1/orders/{oid}")


def cancel(oid: str) -> None:
    try:
        predicted(f"/v1/orders/{oid}", method="DELETE")
        log(f"cancelled {oid}")
    except HttpFail as exc:
        log(f"cancel {oid} ignored: {exc}")


def round_price(price: float, increment: float, side: str) -> str:
    inc = max(increment, 1e-6)
    steps = price / inc
    stepped = math.floor(steps + 1e-9) if side == "buy" else math.ceil(steps - 1e-9)
    val = stepped * inc
    decimals = max(0, len(str(inc).split(".")[1])) if "." in str(inc) else 0
    return f"{val:.{decimals}f}"


def floor_qty(qty: float, inc: str) -> str:
    step = float(inc)
    decimals = max(0, len(inc.split(".")[1])) if "." in inc else 0
    return f"{math.floor(qty / step + 1e-9) * step:.{decimals}f}"


def place(sym: str, side: str, price_str: str, qty_str: str, asset_class: str) -> dict:
    tag = STATE.tag()
    payload = {"client_order_id": tag, "symbol": sym, "asset_class": asset_class,
               "side": side, "type": "limit", "qty": qty_str,
               "limit_price": price_str, "time_in_force": "day"}
    reply = predicted("/v1/orders", payload)
    order = reply.get("order") or {}
    oid = order.get("id") or (reply.get("receipt") or {}).get("order_id") or ""
    log(f"placed {side} {qty_str} {sym} @ {price_str} tag={tag} oid={oid} status={order.get('status')}")
    return {"oid": oid, "side": side, "price": float(price_str), "qty": float(qty_str),
            "placed_at": time.time(), "ref_mid": 0.0, "asset_class": asset_class}


# ---------- position book ----------

def positions() -> dict:
    try:
        items = predicted("/v1/positions").get("items", [])
    except HttpFail as exc:
        log(f"positions fetch failed: {exc}")
        return {}
    out = {}
    for it in items:
        try:
            qty = float(it.get("qty") or 0)
        except ValueError:
            continue
        if qty:
            out[it["symbol"]] = {"qty": qty, "avg": float(it.get("avg_price") or it.get("mark_price") or 0)}
    return out


def account_equity_and_session() -> tuple[float, bool]:
    acc = predicted("/v1/account")
    equity = float(acc.get("equity") or 0)
    in_session = False
    for dom in acc.get("domains", []):
        if dom.get("domain") == "equities_options":
            in_session = bool(dom.get("in_session"))
    return equity, in_session


# ---------- strategy step ----------

def quote_for(sym_obj: dict, feed: str) -> dict | None:
    """Return {'bid','ask','mid'} from the right public feed, or None."""
    if feed == "deribit":
        q = deribit_quote(sym_obj["symbol"])
    else:
        q = {"bid": sym_obj.get("bid", 0), "ask": sym_obj.get("ask", 0)} if sym_obj.get("bid") else None
    if not q or q["bid"] <= 0 or q["ask"] <= 0 or q["ask"] < q["bid"]:
        return None
    mid = (q["bid"] + q["ask"]) / 2.0
    if mid > 0 and (q["ask"] - q["bid"]) / mid > MAX_SPREAD_FRAC:
        return None
    return {"bid": q["bid"], "ask": q["ask"], "mid": mid}


def size_for(mid: float, increment: str, multiplier: float, equity: float) -> str:
    step = float(increment)
    notional_per = mid * max(multiplier, 1.0) * step
    if notional_per <= 0:
        return "0"
    budget = equity * EQUITY_FRACTION
    qty = max(step, math.floor(budget / notional_per + 1e-9) * step)
    return floor_qty(qty, increment)


def manage(sym_obj: dict, feed: str, pos_map: dict, equity: float, halted: bool) -> None:
    sym = sym_obj["symbol"]
    inc = float(sym_obj.get("price_increment") or 0.01)
    q_inc = sym_obj.get("qty_increment") or "0.01"
    mult = float(sym_obj.get("multiplier") or 1)
    rest = STATE.data["resting"].get(sym)

    if rest and rest.get("oid"):
        try:
            final = order_status(rest["oid"])
        except HttpFail as exc:
            log(f"poll {sym} {rest['oid']} failed: {exc}")
            return
        status = final.get("status", "")
        if status in RESTING_STATUS:
            if time.time() - rest["placed_at"] > REST_MAX_AGE_SEC:
                cancel(rest["oid"])
                STATE.data["resting"].pop(sym, None)
            return
        # terminal: filled / cancelled / expired / rejected
        STATE.data["resting"].pop(sym, None)
        filled = float(final.get("filled_qty") or 0)
        avg = float(final.get("avg_fill_price") or final.get("limit_price") or rest["price"])
        if status == "filled" and rest["side"] == "buy":
            STATE.data["books"][sym] = {"entry": avg, "qty": filled, "entry_at": time.time()}
            STATE.save()
            log(f"FILLED buy {filled} {sym} @ {avg:.2f}")
        elif status == "filled" and rest["side"] == "sell":
            cost = rest.get("cost", avg)
            pnl = (avg - cost) * filled * mult
            STATE.data["day_realized"] = STATE.data.get("day_realized", 0) + pnl
            STATE.data["books"].pop(sym, None)
            STATE.save()
            log(f"FILLED sell {filled} {sym} @ {avg:.2f} pnl~{pnl:+.2f}")
            if avg < cost:
                log(f"WARNING loss-fill despite floor: {sym} avg={avg} cost={cost}")
        else:
            log(f"order {rest['oid']} {sym} terminal status={status}")
        return

    if halted:
        return

    quote = quote_for(sym_obj, feed)
    if not quote:
        if feed == "us":
            log(f"us {sym}: no usable quote bid={sym_obj.get('bid')} ask={sym_obj.get('ask')}")
        return

    held = pos_map.get(sym, {}).get("qty", 0.0)
    if held >= float(q_inc) and sym not in STATE.data["resting"]:
        # closing leg: maker sell floored at entry*(1+MIN_EDGE_FRAC) so a fill
        # can never realize a loss. Old code clamped the price DOWN to the ask
        # (min(..., quote["ask"])), which crossed the book below entry and
        # turned every repricing into a stop-loss fill. Now: never below the
        # floor, never below the bid; resting above the ask and waiting is
        # fine — an unfilled maker order costs nothing, a loss fill does not.
        book = STATE.data["books"].get(sym) or {"entry": quote["mid"], "qty": held}
        floor = book["entry"] * (1.0 + MIN_EDGE_FRAC)
        target = max(floor, book["entry"] + SELL_ABOVE_ENTRY_TICKS * inc)
        price = max(target, quote["bid"])
        price_str = round_price(price, inc, "sell")  # rounds up: stays >= floor
        salvage = (quote["mid"] < book["entry"] * SALVAGE_BELOW
                   or time.time() > RACE_END_SALVAGE_EPOCH
                   or time.time() > FLATTEN_EPOCH
                   or (feed == "deribit" and STOP_DERIBIT)
                   or (book.get("entry_at") and time.time() - book["entry_at"] > SALVAGE_AGE_H * 3600
                       and quote["mid"] < book["entry"]))
        if salvage:
            price_str = round_price(quote["bid"], inc, "buy")  # round down -> rests at/below bid
            log(f"SALVAGE {sym}: mid={quote['mid']:.2f} entry={book['entry']:.2f} -> sell @ {price_str}")
        try:
            r = place(sym, "sell", price_str, floor_qty(held, q_inc), "option")
            r["cost"] = book["entry"]
            STATE.data["resting"][sym] = r
            STATE.save()
        except HttpFail as exc:
            log(f"sell {sym} refused: {exc}")
        return

    if sym in STATE.data["resting"]:
        return
    # 2026-12-31 bleed audit: no new deribit buys (see STOP_DERIBIT); and after
    # FLATTEN_EPOCH stop opening US legs too — anything bought then would ride
    # the 3-day equity blackout straight into the scoring mark.
    if feed == "deribit" and STOP_DERIBIT:
        return
    if feed == "us" and time.time() > FLATTEN_EPOCH:
        return
    # opening leg: buy a couple ticks under mid, capped at the feed bid so the
    # buy is always a resting maker — the old min(max(target,bid),ask) could
    # pay the ask and eat the whole spread before a single fill.
    target = quote["mid"] - BUY_BELOW_MID_TICKS * inc
    price = min(target, quote["bid"])
    price_str = round_price(price, inc, "buy")
    qty_str = size_for(quote["mid"], q_inc, mult, equity)
    if float(qty_str) <= 0:
        return
    try:
        STATE.data["resting"][sym] = place(sym, "buy", price_str, qty_str, "option")
        STATE.data["resting"][sym]["ref_mid"] = quote["mid"]
        STATE.save()
    except HttpFail as exc:
        log(f"buy {sym} refused: {exc}")


def cycle() -> None:
    equity, us_in_session = account_equity_and_session()
    if equity <= 0:
        log("no equity; skip cycle")
        return
    roll_day(equity)
    halted = bool(STATE.data.get("halted"))
    if STATE.data.get("day_realized", 0) <= -equity * DAILY_HALT_FRAC and not halted:
        STATE.data["halted"] = True
        STATE.save()
        log(f"daily halt: realised {STATE.data['day_realized']:+.2f} <= -{equity * DAILY_HALT_FRAC:.2f}")

    uni = STATE.data.get("universe")
    # an empty build (rate-limited feed, spreads momentarily all wide) must not
    # strand held positions unpolled for an hour: keep the previous universe
    # and retry the rebuild in 15 min instead of 60.
    live = bool(uni and (uni.get("deribit") or uni.get("us")))
    gap = INSTRUMENT_REFRESH_SEC if live else 900
    if not uni or time.time() - STATE.data.get("universe_at", 0) > gap:
        new_uni = build_universe()
        if not (new_uni.get("deribit") or new_uni.get("us")) and uni:
            log("universe rebuild empty; keeping previous, retry in 900s")
        else:
            STATE.data["universe"] = new_uni
        STATE.data["universe_at"] = time.time()
        STATE.save()
        uni = STATE.data["universe"]

    pos_map = positions()

    # Bag sweeper (2026-12-30, week-01 bled -2296 on this): positions that
    # fell out of the active universe — old strikes, delisted listings — get
    # a salvage sell at bid instead of dying slowly from theta unpolled.
    uni_syms = {i["symbol"] for i in uni.get("deribit", [])} | {r["symbol"] for r in uni.get("us", [])}
    for sym, p in pos_map.items():
        if sym in uni_syms or sym in STATE.data["resting"]:
            continue
        q = deribit_quote(sym)
        if not q and us_in_session:
            base = re.match(r"^([A-Z.]+)\d{6}", sym)
            und = base.group(1) if base else None
            if und:
                try:
                    chain = YAHOO.chain(und)
                    opts = (chain.get("options") or [{}])[0]
                    for opt in opts.get("calls", []) + opts.get("puts", []):
                        if opt.get("contractSymbol") == sym:
                            q = {"bid": float(opt.get("bid") or 0), "ask": float(opt.get("ask") or 0)}
                            break
                except Exception:
                    pass
        if q and q["bid"] > 0:
            is_deribit = sym.startswith(("BTC", "ETH"))
            q_inc = "0.01" if is_deribit else "1"
            try:
                r = place(sym, "sell", round_price(q["bid"], float(q_inc), "buy"),
                          floor_qty(p["qty"], q_inc), "option")
                r["cost"] = (STATE.data["books"].get(sym) or {}).get("entry", r["price"])
                STATE.data["resting"][sym] = r
                log(f"BAGSWEEP {sym} qty={p['qty']} @ {r['price']}")
            except HttpFail as exc:
                log(f"bagsweep {sym} refused: {exc}")

    # refresh US quotes each cycle from Yahoo (they age fast even delayed)
    fresh_us = []
    if us_in_session:
        for row in uni.get("us", []):
            base = re.match(r"^([A-Z.]+)\d{6}", row["symbol"])
            und = base.group(1) if base else "AAPL"
            try:
                chain = YAHOO.chain(und, us_expiry_epoch(row.get("expiration", US_MIN_EXPIRY)))
                for opt in (chain.get("options") or [{}])[0].get("calls", []):
                    if opt.get("contractSymbol") == row["symbol"]:
                        row = dict(row, bid=float(opt.get("bid") or 0), ask=float(opt.get("ask") or 0))
                        break
            except Exception:
                pass
            fresh_us.append(row)

    try:
        for item in uni.get("deribit", []):
            manage(item, "deribit", pos_map, equity, halted)
        for row in fresh_us:
            manage(dict(row, price_increment="0.01", qty_increment="1",
                        multiplier="100"), "us", pos_map, equity, halted)
    finally:
        STATE.save()


def sweep_stale_open_orders() -> None:
    """On boot, drop any leftover tagged orders not tracked in state."""
    try:
        items = predicted("/v1/orders?status=open").get("items", [])
    except HttpFail as exc:
        log(f"open-order sweep skipped: {exc}")
        return
    tracked = {r.get("oid") for r in STATE.data["resting"].values()}
    for it in items:
        cid = it.get("client_order_id") or ""
        oid = it.get("id") or ""
        if cid.startswith("mf1.") and oid not in tracked:
            cancel(oid)


def main() -> int:
    commit8 = os.environ.get("RACE_COMMIT8", "").lower()
    if not COMMIT8_RE.match(commit8):
        raise SystemExit("RACE_COMMIT8 must be 8 hex chars of the submitted commit")
    log(f"meridian-options-desk bot up commit8={commit8} state={STATE_PATH} poll={POLL_SEC}s")
    sweep_stale_open_orders()
    while time.time() < STOP_EPOCH:
        try:
            cycle()
        except HttpFail as exc:
            log(f"cycle http fail: {exc}")
        except Exception as exc:  # keep the loop alive no matter what
            log(f"cycle error: {exc}")
        time.sleep(POLL_SEC)
    log("race deadline reached; bot exiting clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
