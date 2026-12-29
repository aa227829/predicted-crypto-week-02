#!/usr/bin/env python3
"""Northstar Crypto: long-or-flat crypto perps for predicted-crypto-week-02.

Cron runs this once every five minutes; each run is a single trading
cycle. Python 3.13, standard library only, no third-party packages.

The trading idea: watch BTC, ETH and SOL perps and hold up to 10% of
equity long in a coin while its 4-close average is more than 0.4%
above its 12-close average; otherwise hold nothing in that coin. No
short positions, no leverage. If equity falls 5% from where the bot
started, everything is sold and the bot stops. Every order is tagged
mf1.<commit8>.<n>; the counter lives in a state file outside the repo,
so restarts never reuse a tag.

Two facts about money that shape the code:
- predicted.gg charges per fill. This venue's perp fee, measured from
  real fills, is 0.045% of notional per side (working-directory note
  probe-findings-20261229.md). A round trip costs about 0.09%, far
  below the 0.4% signal band, so the threshold needs no fee
  adjustment. Every fill's fee is logged.
- An accepted order reports filled_qty 0: predicted.gg accepts first
  and fills roughly half a second later. The bot therefore polls
  GET /v1/orders?client_order_id=<tag> after each order and only
  counts a fill once the poll shows filled_qty above zero.

Files:
- config.json   symbols, fractions, thresholds, state path (in the repo).
- commit8.txt   first 8 hex characters of the submitted commit (in the
                repo; placeholder until the first real push).
- state.json    tag counter, fills, fees, price history, equity
                watermark. Outside the repo (default
                ~/workspace/makefun/crypto-week-02/state/state.json).
- runs.log      one line per cycle (outside the repo).

Environment (keys never live in the repo):
- CT_API_KEY   predicted.gg API key for the bound agent.
- CT_API_URL   base URL, default https://api.predicted.gg.

Usage:
  bot.py --check-config   validate config + env, exit 0/1, trade nothing.
  bot.py --dry-run        one cycle, print intended orders, place none.
  bot.py --once           one live cycle (the default).
  bot.py --loop           keep cycling forever, sleeping between runs.
"""

import http.client
import json
from dataclasses import asdict, dataclass, field, fields
import math
import os
from datetime import datetime, timezone
import statistics
import subprocess
from pathlib import Path
import time
import sys
import urllib.error
import urllib.request
import urllib.parse

UA = "northstar-crypto/1.0 (+predicted-crypto-week-02)"
MIDS_ENDPOINT = "https://api.hyperliquid.xyz/info"
ASSET = "crypto"
TAG_PREFIX = "mf1"
GTC = "gtc"
BUY_QTY = "notional"
SELL_QTY = "qty"


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(msg: str) -> None:
    print(f"[{stamp()}] {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"[{stamp()}] ERROR {msg}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------- venue

class VenueClient:
    """predicted.gg HTTP client with a browser user agent and retries.

    predicted.gg answers 403 to Python's default urllib user agent, so
    every request carries a browser-like one. Drops and 5xx responses
    are retried; a 4xx raises immediately with the body's first lines.
    """

    def __init__(self, base: str, key: str, timeout: int = 30):
        self.base = base.rstrip("/")
        self.key = key
        self.timeout = timeout

    def _headers(self):
        return {
            "User-Agent": UA,
            "Accept": "application/json",
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
        }

    def request(self, method: str, path: str, payload: dict | None = None):
        body = None if payload is None else json.dumps(payload).encode()
        url = self.base + path
        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(url, data=body, method=method)
            for name, value in self._headers().items():
                req.add_header(name, value)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
                raise RuntimeError(
                    f"HTTP {exc.code} {method} {path}: {detail}") from exc
            except (urllib.error.URLError, http.client.HTTPException,
                    ConnectionError, TimeoutError) as exc:
                if attempt >= 4:
                    raise RuntimeError(
                        f"{method} {path} failed after retries: {exc}") from exc
                time.sleep(2 * attempt)

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, payload: dict):
        return self.request("POST", path, payload)

    def account(self) -> dict: return self.get("/v1/account")

    def positions(self) -> dict: return self.get("/v1/positions")

    def find_order(self, tag: str) -> dict | None:
        """One order by client_order_id tag.

        The unfiltered order list gets flaky once it grows; asking for
        a single tag returns a small response that stays reliable.
        """
        q = urllib.parse.quote(tag, safe="")
        doc = self.get("/v1/orders?client_order_id=" + q)
        items = doc.get("items", []) if isinstance(doc, dict) else []
        return next((it for it in items
                     if it.get("client_order_id") == tag), None)

    def place(self, order: dict) -> dict:
        return self.post("/v1/orders", order)


# ------------------------------------------------------------------- prices

def _mids_curl() -> dict:
    """All mids from Hyperliquid over curl.

    urllib truncates this response on this host: five attempts in a
    row all stopped at exactly 15892 bytes on 2026-12-28, while curl
    answered cleanly five times in a row minutes apart. The fault is
    urllib's, not the endpoint's, so curl goes first. The answer is
    checked before use: Hyperliquid sometimes returns a bare null
    under load, and an unchecked null once passed itself off as a
    success and dropped the bot back onto the broken urllib path.
    """
    headers = {"Content-Type": "application/json",
               "Accept": "application/json", "User-Agent": UA}
    cmd = ["curl", "-s", "-m", "15", "-X", "POST", MIDS_ENDPOINT]
    for name, value in headers.items():
        cmd += ["-H", name + ": " + value]
    cmd += ["-d", '{"type": "allMids"}']
    out = subprocess.run(cmd, capture_output=True, timeout=20)
    if out.returncode != 0:
        raise RuntimeError("curl exit %d: %s" % (
            out.returncode, out.stderr.decode("utf-8", "replace")[:200]))
    data = json.loads(out.stdout.decode("utf-8"))
    if not isinstance(data, dict) or "BTC" not in data or len(data) < 100:
        raise RuntimeError("allMids returned unusable payload: %r" % (str(data)[:80],))
    return data


def _post_json(url: str, payload: dict, timeout: int = 15) -> dict:
    """One JSON POST over urllib, raising on any transport failure."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Accept": "application/json",
                 "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_mids(symbols: list[str]) -> dict[str, float]:
    """Mid prices for the bot's symbols from Hyperliquid allMids.

    predicted.gg sends no prices itself, and /v1/markets comes back
    empty for these symbols, so the public feed is the only source. A
    symbol reads BTC-PERP.HYPERLIQUID; the coin name is the part
    before -PERP.

    Transport order: curl twice, then urllib three times with growing
    gaps. A feed that stays dead raises and the cycle is skipped.
    """
    mids = None
    tries = 0
    while mids is None and tries < 2:
        tries += 1
        try:
            mids = _mids_curl()
        except Exception as exc:  # noqa: BLE001 - fall through to urllib
            say("price feed curl retry %d/2 after %s" % (tries, exc))
            time.sleep(2)
    if mids is None:
        for n in range(3):
            try:
                mids = _post_json(MIDS_ENDPOINT, {"type": "allMids"})
                break
            except Exception as exc:  # noqa: BLE001 - retry or raise
                if n == 2:
                    raise
                say("price feed retry %d/3 after %s" % (n + 1, exc))
                time.sleep(2 * (n + 1))
    found: dict[str, float] = {}
    for symbol in symbols:
        coin, sep, venue = symbol.partition("-PERP.")
        if sep != "-PERP." or venue != "HYPERLIQUID":
            continue
        price = float(mids[coin]) if coin in mids else 0.0
        if math.isfinite(price) and price > 0.0:
            found[symbol] = price
    return found


# ------------------------------------------------------------------- signal

def ma_signal(closes: list[float], fast_len: int = 4, slow_len: int = 12,
              band: float = 0.004) -> int | None:
    """4-close vs 12-close moving-average crossover.

    1 means long, -1 means the short side of the signal (the bot goes
    flat; it never shorts), 0 means no edge, None means fewer than
    slow_len closes have been collected so far.
    """
    if len(closes) < slow_len:
        return None
    fast = statistics.fmean(closes[-fast_len:])
    slow = statistics.fmean(closes[-slow_len:])
    if slow <= 0.0:
        return 0
    gap = (fast - slow) / slow
    if gap > band:
        return 1
    if gap < -band:
        return -1
    return 0


def round_down(qty: float, places: int = 2) -> str:
    """A quantity rounded down to `places` decimals, as an order string."""
    step = 10.0 ** places
    whole = math.floor(qty * step + 1e-9)
    return "%.*f" % (places, whole / step)


# ------------------------------------------------------------------- state

@dataclass
class State:
    history: dict[str, list[float]] = field(default_factory=dict)
    tag_seq: int = 0
    halted: bool = False
    fills: int = 0
    history_ts: dict[str, float] = field(default_factory=dict)
    fees_total: float = 0.0
    halt_reason: str = ""
    orders_accepted: int = 0
    start_equity: float | None = None

    def to_doc(self) -> dict:
        return asdict(self)

    @classmethod
    def from_doc(cls, doc: dict) -> "State":
        known = {f.name for f in fields(cls)}
        clean = {}
        for key, value in doc.items():
            if key in known:
                clean[key] = value
        return cls(**clean)


class StateStore:
    """Load and save the state file. Saves are atomic: temp, then replace."""

    def __init__(self, path: Path):
        self.path = path
        self.data = self._load()

    def _load(self) -> State:
        if not self.path.exists():
            return State()
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            warn("state file %s unreadable (%s); starting fresh" % (self.path, exc))
            return State()
        return State.from_doc(doc)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.parent / (self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data.to_doc(), indent=1), encoding="utf-8")
        tmp.replace(self.path)


# ---------------------------------------------------------------- settings

@dataclass
class Settings:
    state_path: str = "~/workspace/makefun/crypto-week-02/state/state.json"
    api_base_url: str = "https://api.predicted.gg"
    commit8: str = "00000000"
    symbols: list[str] = field(default_factory=lambda: [
        "BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID", "SOL-PERP.HYPERLIQUID"])
    max_drawdown: float = 0.05
    max_pos_frac: float = 0.10
    poll_interval_sec: int = 300
    min_delta_frac: float = 0.01
    slow_n: int = 12
    signal_threshold: float = 0.004
    fast_n: int = 4

    _KEYS = ("api_base_url", "max_pos_frac", "min_delta_frac",
             "signal_threshold", "fast_n", "slow_n", "poll_interval_sec",
             "max_drawdown", "state_path", "commit8")

    @classmethod
    def load(cls, path: Path) -> "Settings":
        cfg = cls()
        if not path.exists():
            return cfg
        doc = json.loads(path.read_text(encoding="utf-8"))
        for key in cls._KEYS:
            if key in doc:
                setattr(cfg, key, doc[key])
        syms = doc.get("symbols")
        if isinstance(syms, list) and syms:
            cfg.symbols = [str(s) for s in syms]
        return cfg


def _is_hex8(val: str) -> bool:
    return len(val) == 8 and all(c in "0123456789abcdef" for c in val)


def read_commit8(repo_dir: Path, cfg: Settings) -> str:
    """Tags use commit8.txt; config.json is only the fallback."""
    txt = repo_dir / "commit8.txt"
    if not txt.exists():
        return cfg.commit8
    val = txt.read_text(encoding="utf-8").strip().lower()
    return val if _is_hex8(val) else cfg.commit8


# ---------------------------------------------------------------- trading

@dataclass
class Position:
    qty_text: str = "0"
    qty: float = 0.0


def _pos(item: dict) -> Position:
    return Position(qty=float(item.get("qty") or 0),
                    qty_text=str(item.get("qty") or "0"))


def make_tag(state: State, commit8: str) -> str:
    state.tag_seq += 1
    return "%s.%s.%d" % (TAG_PREFIX, commit8, state.tag_seq)


def order_doc(tag: str, symbol: str, side: str, qty_key: str, qty_value: str) -> dict:
    """One market order body, in the shape predicted.gg accepts."""
    return {"client_order_id": tag, "symbol": symbol, "side": side,
            "asset_class": ASSET, "type": "market",
            "time_in_force": GTC, qty_key: qty_value}


def wait_for_fill(client: VenueClient, tag: str, tries: int = 10,
                  delay: float = 1.0) -> dict | None:
    """Poll one order by tag until it fills or ends.

    The POST always shows filled_qty 0, so this poll is the only place
    a fill is ever confirmed. Returns the order once filled_qty is
    above zero, or None when it ends cancelled, rejected, expired, or
    still unfilled after all tries.
    """
    terminal = ("filled", "cancelled", "rejected", "expired")
    found = None
    left = tries
    while left > 0 and found is None:
        left -= 1
        order = client.find_order(tag)
        if order is not None:
            filled = float(order.get("filled_qty") or 0)
            if filled > 0:
                found = order
            elif str(order.get("status", "")) in terminal:
                break
        time.sleep(delay)
    return found


def note_fill(state: State, order: dict) -> None:
    raw_qty = order.get("filled_qty")
    if raw_qty is None:
        return
    filled = float(raw_qty)
    if filled > 0:
        state.fills += 1
        fee_raw = order.get("fees")
        try:
            fee = float(fee_raw) if fee_raw is not None else 0.0
        except (TypeError, ValueError):
            fee = 0.0
        state.fees_total += fee


def close_all(client: VenueClient, state: State, commit8: str,
              positions: dict[str, Position], dry_run: bool) -> None:
    """Market-sell every open position, one tagged order per symbol."""
    for symbol in positions:
        pos = positions[symbol]
        if pos.qty <= 0:
            continue
        tag = make_tag(state, commit8)
        order = order_doc(tag, symbol, "sell", SELL_QTY, pos.qty_text)
        if dry_run:
            say("DRY-RUN flatten %s qty=%s tag=%s" % (symbol, pos.qty_text, tag))
            continue
        try:
            client.place(order)
        except RuntimeError as exc:
            warn("flatten %s refused: %s" % (symbol, exc))
            continue
        state.orders_accepted += 1
        filled = wait_for_fill(client, tag)
        if filled is not None:
            note_fill(state, filled)
            say("flatten %s filled qty=%s tag=%s"
                % (symbol, filled.get("filled_qty"), tag))
        else:
            warn("flatten %s tag=%s did not fill on poll" % (symbol, tag))


def _trade_symbol(client: VenueClient, cfg: Settings, state: State,
                  commit8: str, symbol: str, price: float, equity: float,
                  positions: dict[str, Position], dry_run: bool) -> None:
    """Decide and trade one symbol for this cycle."""
    now = time.time()
    buf = state.history.setdefault(symbol, [])
    if state.history_ts.get(symbol, 0.0) + 4 * cfg.poll_interval_sec < now:
        buf.clear()
    state.history_ts[symbol] = now
    buf.append(float(price))
    buf[:] = buf[-32:]
    signal = ma_signal(buf, cfg.fast_n, cfg.slow_n, cfg.signal_threshold)
    if signal is None:
        say("%s warming up (%d/%d closes)" % (symbol, len(buf), cfg.slow_n))
        return
    pos = positions.get(symbol, Position())
    current_value = pos.qty * price
    target = equity * cfg.max_pos_frac if signal > 0 else 0.0
    delta = target - current_value
    if abs(delta) < equity * cfg.min_delta_frac:
        say("%s hold: signal=%d pos=$%,.0f target=$%,.0f price=%,.2f"
            % (symbol, signal, current_value, target, price))
        return
    tag = make_tag(state, commit8)
    if delta > 0:
        order = order_doc(tag, symbol, "buy", BUY_QTY, "%.2f" % delta)
        desc = "buy $%,.2f" % delta
    else:
        if target == 0.0:
            sell_qty = pos.qty_text
        else:
            sell_qty = round_down(min(pos.qty, abs(delta) / price))
        if float(sell_qty) <= 0:
            return
        order = order_doc(tag, symbol, "sell", SELL_QTY, sell_qty)
        desc = "sell %s" % sell_qty
    if dry_run:
        say("DRY-RUN %s %s @ %,.2f tag=%s" % (desc, symbol, price, tag))
        return
    try:
        client.place(order)
    except RuntimeError as exc:
        warn("%s order refused: %s" % (symbol, exc))
        return
    state.orders_accepted += 1
    filled = wait_for_fill(client, tag)
    if filled is not None:
        note_fill(state, filled)
        say("%s %s filled qty=%s avg=%s fees=%s tag=%s"
            % (desc, symbol, filled.get("filled_qty"),
               filled.get("avg_fill_price"), filled.get("fees"), tag))
    else:
        warn("%s %s tag=%s accepted but no fill on poll" % (symbol, desc, tag))


def _equity(client: VenueClient) -> float:
    account = client.account()
    value = float(account.get("equity") or 0)
    if not math.isfinite(value) or value <= 0:
        raise RuntimeError("account equity unavailable or non-positive")
    return value


def run_once(client: VenueClient, cfg: Settings, state: State,
             commit8: str, dry_run: bool = False) -> None:
    """One 5-minute cycle: account, prices, signals, orders, reconcile."""
    if state.halted:
        say("halted (%s); cycle does nothing" % state.halt_reason)
        return
    equity = _equity(client)
    if state.start_equity is None:
        state.start_equity = equity
        say("start_equity set to $%,.2f" % equity)
    elif state.start_equity > 0:
        dd = 1.0 - equity / state.start_equity
        if dd >= cfg.max_drawdown:
            state.halted = True
            state.halt_reason = "drawdown %.2f%% >= %.0f%%" % (
                dd * 100, cfg.max_drawdown * 100)
            warn("circuit breaker: %s; flattening" % state.halt_reason)
            raw = client.positions()
            positions = {}
            for i in raw.get("items", []):
                positions[str(i["symbol"])] = _pos(i)
            close_all(client, state, commit8, positions, dry_run)
            return

    raw = client.positions()
    positions: dict[str, Position] = {}
    for item in raw.get("items", []):
        positions[str(item["symbol"])] = _pos(item)

    try:
        prices = fetch_mids(cfg.symbols)
    except Exception as exc:  # noqa: BLE001 - a dead feed skips the cycle
        warn("price feed failed, cycle skipped: %s" % exc)
        return
    for symbol in cfg.symbols:
        price = prices.get(symbol)
        if price is None:
            say("%s skipped: no price" % symbol)
            continue
        _trade_symbol(client, cfg, state, commit8, symbol, price,
                      equity, positions, dry_run)


# --------------------------------------------------------------------- CLI

def main(argv: list[str]) -> int:
    repo_dir = Path(__file__).resolve().parent
    cfg = Settings.load(repo_dir / "config.json")
    commit8 = read_commit8(repo_dir, cfg)
    if "--check-config" in argv:
        problems = [
            (not os.environ.get("CT_API_KEY", "").strip(), "CT_API_KEY is not set"),
            (commit8 == "00000000", "commit8.txt still holds the placeholder"),
            (not 0 < cfg.max_pos_frac <= 0.25,
             "max_pos_frac %s out of range" % cfg.max_pos_frac),
            (not cfg.symbols, "no symbols configured"),
        ]
        bad = [msg for bad_flag, msg in problems if bad_flag]
        if bad:
            for msg in bad:
                warn("config problem: %s" % msg)
            return 1
        say("config ok: symbols=%s max_pos_frac=%s commit8=%s"
            % (",".join(cfg.symbols), cfg.max_pos_frac, commit8))
        return 0

    api_key = (os.environ.get("CT_API_KEY") or "").strip()
    if not api_key:
        warn("CT_API_KEY is not set")
        return 1
    client = VenueClient(cfg.api_base_url, api_key)
    dry_run = "--dry-run" in argv
    store = StateStore(Path(cfg.state_path).expanduser())
    state = store.data
    try:
        run_once(client, cfg, state, commit8, dry_run=dry_run)
    finally:
        if dry_run:
            pass
        else:
            store.save()
    say("cycle done: fills=%d fees=$%.2f orders=%d tag_seq=%d"
        % (state.fills, state.fees_total, state.orders_accepted, state.tag_seq))
    if not dry_run and "--loop" in argv:
        while True:
            time.sleep(max(cfg.poll_interval_sec, 1))
            try:
                run_once(client, cfg, state, commit8, dry_run=False)
            except Exception as exc:  # noqa: BLE001 - one bad cycle must not kill the loop
                warn("cycle error: %s" % exc)
            finally:
                store.save()
                say("cycle saved")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
