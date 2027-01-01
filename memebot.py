"""Eight-agent Solana memecoin bot. Paper money unless config.json says "live".

Only the Executor ever holds the wallet. The other seven agents have no way to
place an order.
"""
import argparse, base64, csv, json, os, random, signal, statistics, subprocess, time
from datetime import datetime, timezone

import requests

SOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
JUP = "https://api.jup.ag"
LAMPORTS = 1_000_000_000
# Paper-only guess at network costs (Jupiter's own fee is already in its quotes).
PAPER_BUY_FEE, PAPER_SELL_FEE = 0.0025, 0.0005
DEPOSIT = 0.00203928        # SOL Solana holds for each coin's account; you get it back when the empty account is closed
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")


class ApiDown(Exception):
    """The service could not be reached. Says nothing about the coin."""


class NoRoute(Exception):
    """The service answered, and there is no way to make this swap."""


class TradeFailed(Exception):
    pass


def log(agent, msg):
    print(f"{datetime.now(timezone.utc):%H:%M:%S} [{agent}] {msg}", flush=True)


def num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def http(method, url, **kw):
    try:
        r = requests.request(method, url, timeout=12, **kw)
    except requests.RequestException as e:
        raise ApiDown(type(e).__name__) from None
    if r.status_code == 429 or r.status_code >= 500:
        raise ApiDown(f"HTTP {r.status_code}")
    if r.status_code >= 400:
        raise NoRoute(r.text[:150])
    try:
        return r.json()
    except ValueError:
        raise ApiDown("bad JSON") from None


def jup_headers():
    key = os.environ.get("JUPITER_API_KEY")
    return {"x-api-key": key} if key else {}


# 1 ─────────────────────────────────────────────────────────────────────────
class Scanner:
    """Finds coins. Can't buy."""

    LISTS = ("toptrending/5m", "toptrending/1h", "toporganicscore/1h")

    def __init__(self, cfg):
        self.c = cfg

    def scan(self):
        coins = {}
        for name in self.LISTS:
            try:
                for t in http("GET", f"{JUP}/tokens/v2/{name}", params={"limit": 100},
                              headers=jup_headers()):
                    coins[t["id"]] = t
            except (ApiDown, NoRoute) as e:
                log("scanner", f"{name} unavailable: {e}")
        biggest = {}
        for t in coins.values():
            k = (t.get("symbol") or "").lower()
            if k not in biggest or num(t.get("liquidity")) > num(biggest[k].get("liquidity")):
                biggest[k] = t
        good = [t for t in coins.values() if self.reject(t) is None
                and biggest[(t.get("symbol") or "").lower()] is t]  # smaller twin = copycat
        good.sort(key=lambda t: num((t.get("stats5m") or {}).get("priceChange")), reverse=True)
        log("scanner", f"{len(coins)} coins seen, {len(good)} worth a look")
        return good

    def refresh(self, mints):
        """Fresh numbers for coins we already know about."""
        if not mints:
            return {}
        rows = http("GET", f"{JUP}/tokens/v2/search", params={"query": ",".join(mints)},
                    headers=jup_headers())
        return {t["id"]: t for t in rows if t["id"] in mints}

    def reject(self, t):
        c, h1 = self.c, t.get("stats1h") or {}
        if not (t.get("launchpad") or "meme" in (t.get("tags") or [])):
            return "not a memecoin"
        if num(t.get("liquidity")) < c["min_liquidity_usd"]:
            return "pool too small"
        if not 0 < num(t.get("mcap")) <= c["max_mcap_usd"]:
            return "market cap out of range"
        try:
            born = datetime.fromisoformat(t["firstPool"]["createdAt"].replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError, AttributeError):
            return "age unknown"
        if (datetime.now(timezone.utc) - born).total_seconds() < c["min_age_minutes"] * 60:
            return "too new"
        ch = num(h1.get("priceChange"))
        if not c["min_change_1h_pct"] <= ch <= c["max_change_1h_pct"]:
            return "1h move out of range"
        if num((t.get("stats5m") or {}).get("priceChange")) <= 0:
            return "falling right now"
        return None


class WindScanner(Scanner):
    """Second Wind: coins 1-30 days old that fell 30-60%, kept their pool, and are waking up."""

    LISTS = tuple(f"{a}/{b}" for a in ("toptrending", "toptraded", "toporganicscore")
                  for b in ("1h", "6h", "24h"))
    GECKO = "https://api.geckoterminal.com/api/v2/networks/solana"

    def __init__(self, cfg, nap):
        super().__init__(cfg)
        self.nap, self.last_call = nap, 0.0  # nap keeps the stops watched while we wait

    def patient(self, call):
        """Jupiter refuses quick bursts, so leave a gap and try again after a longer one."""
        for wait in (3, 20, 60):
            self.nap(wait)
            try:
                return call()
            except ApiDown:
                if wait == 60:
                    raise

    def gecko(self, path, **params):
        for wait in (13, 60):  # free limit: ~5 calls a minute; one slower retry if refused
            self.nap(max(0, self.last_call + wait - time.time()))
            self.last_call = time.time()
            try:
                return http("GET", self.GECKO + path, params=params)
            except ApiDown:
                if wait == 60:
                    raise

    def scan(self):
        mints = set()
        for page in range(1, self.c["pool_pages"] + 1):
            try:
                rows = self.gecko("/dexes/pumpswap/pools", page=page, sort="h24_volume_usd_desc")
                mints |= {x["relationships"]["base_token"]["data"]["id"].split("_", 1)[1]
                          for x in rows["data"]}
            except (ApiDown, NoRoute, KeyError, TypeError, IndexError) as e:
                log("scanner", f"pool list page {page} unavailable: {e}")
        coins, mints = {}, sorted(mints)
        for name in self.LISTS:
            try:
                for t in self.patient(lambda: http("GET", f"{JUP}/tokens/v2/{name}",
                                                   params={"limit": 100}, headers=jup_headers())):
                    coins[t["id"]] = t
            except (ApiDown, NoRoute) as e:
                log("scanner", f"{name} unavailable: {e}")
        for i in range(0, len(mints), 50):
            try:
                coins.update(self.patient(lambda: self.refresh(mints[i:i + 50])))
            except (ApiDown, NoRoute) as e:
                log("scanner", f"coin details unavailable: {e}")
        good = [t for t in coins.values() if self.reject(t) is None]
        good.sort(key=self.volume24, reverse=True)
        log("scanner", f"{len(coins)} coins seen, {len(good)} the right age and size")
        return good[:self.c["max_candle_checks"]]

    @staticmethod
    def volume24(t):
        d = t.get("stats24h") or {}
        return num(d.get("buyVolume")) + num(d.get("sellVolume"))

    def reject(self, t):
        c = self.c
        if not (t.get("launchpad") or "meme" in (t.get("tags") or [])):
            return "not a memecoin"
        try:
            born = datetime.fromisoformat(t["firstPool"]["createdAt"].replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError, AttributeError):
            return "age unknown"
        days = (datetime.now(timezone.utc) - born).total_seconds() / 86400
        if not 1 <= days <= 30:
            return "wrong age"
        if num(t.get("liquidity")) < c["min_liquidity_usd"]:
            return "pool too small"
        if self.volume24(t) < c["min_volume_24h_usd"]:
            return "too quiet"
        return None

    def candles(self, mint):
        """Closed 1h candles, oldest first: [start, open, high, low, close, volume]."""
        pools = http("GET", f"https://api.dexscreener.com/tokens/v1/solana/{mint}")
        if not pools:
            raise NoRoute("no pool found")
        pool = max(pools, key=lambda p: num((p.get("liquidity") or {}).get("usd")))
        rows = self.gecko(f"/pools/{pool['pairAddress']}/ohlcv/hour", limit=170,
                          currency="usd", token=mint)["data"]["attributes"]["ohlcv_list"]
        this_hour = time.time() // 3600 * 3600
        return sorted([float(v) for v in x] for x in rows if x[0] < this_hour)

    def btc_ok(self):
        k = http("GET", "https://data-api.binance.vision/api/v3/klines",
                 params={"symbol": "BTCUSDT", "interval": "1h", "limit": 2})[0]
        return float(k[4]) / float(k[1]) - 1 >= -0.03

    def trigger(self, rows, now=None):
        """None = the setup is there. Otherwise what is missing."""
        c, now = self.c, now or time.time()
        if len(rows) < 25:
            return "not enough history"
        last, before = rows[-1], rows[:-1]
        if last[0] != now // 3600 * 3600 - 3600:
            return "no trades last hour"
        drop = 100 * (1 - last[4] / max(x[2] for x in rows[-168:]))
        if not c["min_drop_pct"] <= drop <= c["max_drop_pct"]:
            return f"{drop:.0f}% under its high"
        if last[4] <= max(x[2] for x in before[-6:]):
            return "hasn't broken its 6-hour high"
        if last[5] < 2 * statistics.median(x[5] for x in before[-24:]):
            return "volume hasn't doubled"
        return None


# 2 ─────────────────────────────────────────────────────────────────────────
class Volume:
    """Spots fake buyers."""

    def __init__(self, cfg):
        self.c = cfg

    def reject(self, t):
        c, h = self.c, t.get("stats1h") or {}
        traders = num(h.get("numTraders"))
        trades = num(h.get("numBuys")) + num(h.get("numSells"))
        vol = num(h.get("buyVolume")) + num(h.get("sellVolume"))
        organic = num(h.get("buyOrganicVolume")) + num(h.get("sellOrganicVolume"))
        if traders < c["min_traders_1h"]:
            return f"only {traders:.0f} traders in the last hour"
        if trades / traders > c["max_trades_per_trader"]:
            return f"{trades / traders:.0f} trades per wallet, looks like bots"
        if vol <= 0 or 100 * organic / vol < c["min_organic_volume_pct"]:
            return f"{100 * organic / vol if vol else 0:.0f}% real volume"
        if num(t.get("organicScore")) < c["min_organic_score"]:
            return f"organic score {num(t.get('organicScore')):.0f}"
        if num(h.get("numNetBuyers")) <= 0:
            return "no net buyers"
        return None


# 3 ─────────────────────────────────────────────────────────────────────────
class RugCheck:
    """Hates every coin by default: missing data is a no."""

    BAD_EXT = ("permanentDelegate", "transferHook", "pausableConfig", "transferFeeConfig",
               "defaultAccountState", "mintCloseAuthority", "confidentialTransferFeeConfig")

    def __init__(self, cfg):
        self.c = cfg

    def reject(self, t):
        try:
            r = http("GET", f"https://api.rugcheck.xyz/v1/tokens/{t['id']}/report")
        except (ApiDown, NoRoute) as e:
            return f"no safety report ({e})"
        try:
            return self.judge(t, r)
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            return f"safety report incomplete ({type(e).__name__})"

    def judge(self, t, r):
        c = self.c
        if r["rugged"] is not False:
            return "already rugged"
        if r["mintAuthority"] is not None or r["token"]["mintAuthority"] is not None:
            return "dev can print more coins"
        if r["freezeAuthority"] is not None or r["token"]["freezeAuthority"] is not None:
            return "dev can freeze your coins"
        ext = r["token_extensions"] or {}
        if ext.get("nonTransferable"):
            return "can't be sold"
        for k in self.BAD_EXT:
            if ext.get(k):
                return f"dangerous token setting: {k}"
        if num(r["transferFee"]["pct"], 100) > 0:
            return "takes a cut of every trade"
        danger = [x["name"] for x in (r["risks"] or []) if x.get("level") == "danger"]
        if danger:
            return "danger flag: " + ", ".join(danger)
        if float(r["score_normalised"]) > c["max_rug_score"]:
            return f"risk score {r['score_normalised']}"
        if int(r["totalHolders"]) < c["min_holders"]:
            return f"only {r['totalHolders']} holders"
        if c.get("reject_insider_graph", True) and num(r.get("graphInsidersDetected")) > 0:
            return "insider wallets detected"

        pools = {a for a, k in (r["knownAccounts"] or {}).items()
                 if k.get("type") in ("AMM", "LOCKER")}
        holders = [h for h in r["topHolders"] if h["owner"] not in pools]
        if not holders:
            return "holder list missing"
        if any(h.get("insider") for h in holders):
            return "insider in the top holders"
        top10 = sum(float(h["pct"]) for h in holders[:10])
        if top10 > c["max_top10_pct"]:
            return f"top 10 wallets hold {top10:.0f}%"
        made = num((t.get("audit") or {}).get("devMints"))
        if made > c["max_dev_coins"]:
            return f"dev wallet has launched {made:.0f} coins"
        dev = num((t.get("audit") or {}).get("devBalancePercentage"))
        if dev > c["max_dev_pct"]:
            return f"dev holds {dev:.0f}%"

        lps = [(num(m["lp"].get("quoteUSD")), num(m["lp"].get("lpLockedPct")))
               for m in (r["markets"] or []) if m.get("lp")]
        if not lps or max(lps)[1] < c["min_lp_locked_pct"]:
            return "main pool isn't locked"
        return None


# 4 ─────────────────────────────────────────────────────────────────────────
class Sizer:
    """Picks the bet. Every open coin is assumed able to go to zero, so the
    cost of open coins plus losses so far can never pass the loss limit."""

    def __init__(self, cfg):
        self.c = cfg

    def budget(self, st):
        return st["max_loss_sol"] + st["realized_sol"] - sum(
            p["cost"] for p in st["positions"].values())

    def ladder(self, st):
        """Real money starts at 25% size, then 50%, then full. A step up needs you to raise
        live_size_step AND 20 closed trades in profit on the current step."""
        if self.c["mode"] != "live":
            return 1.0
        lad = st["ladder"]
        want = min(3, max(1, int(self.c["live_size_step"])))
        if want < lad["step"] or (want > lad["step"] and lad["trades"] >= 20 and lad["sol"] > 0):
            lad.update(step=want if want < lad["step"] else lad["step"] + 1, trades=0, sol=0.0)
            log("sizer", f"now on size step {lad['step']} of 3")
        return {1: 0.25, 2: 0.5, 3: 1.0}[lad["step"]]

    def size(self, st, cash, liquidity_usd, sol_usd):
        if len(st["positions"]) >= self.c["max_open"]:
            return 0.0
        equity = cash + sum(p["value"] for p in st["positions"].values())
        cap = equity * self.c["max_pct_per_coin"] / 100
        share = self.ladder(st)
        want = cap * share
        if share < 1:  # small steps use the smallest sensible bet, never above the 20% cap
            want = min(cap, max(want, self.c["min_bet_sol"]))
        bet = min(want, cash, self.budget(st), 0.01 * liquidity_usd / sol_usd)
        return bet if bet >= self.c["min_bet_sol"] else 0.0


# 5 ─────────────────────────────────────────────────────────────────────────
class Executor:
    """Places the order. The only agent with the wallet."""

    def __init__(self, cfg):
        self.c, self.live, self.key = cfg, cfg["mode"] == "live", None
        if self.live:
            from solders.keypair import Keypair
            secret = os.environ.get("SOLANA_PRIVATE_KEY", "").strip()
            if not secret:
                raise SystemExit("Live mode needs the SOLANA_PRIVATE_KEY secret.")
            try:
                self.key = Keypair.from_base58_string(secret)
            except Exception:  # never echo the key back in an error
                raise SystemExit("SOLANA_PRIVATE_KEY isn't a valid private key.") from None
            self.addr = str(self.key.pubkey())

    def order(self, src, dst, raw, taker=False):
        p = {"inputMint": src, "outputMint": dst, "amount": int(raw)}
        if taker:
            p["taker"] = self.addr
        o = http("GET", f"{JUP}/swap/v2/order", params=p, headers=jup_headers())
        if int(num(o.get("outAmount"))) <= 0:
            raise NoRoute(o.get("errorMessage") or "no quote")
        return o

    def sol_usd(self):
        return int(self.order(SOL, USDC, LAMPORTS)["outAmount"]) / 1e6

    def value(self, mint, raw):
        """SOL you'd really get for selling this whole position now."""
        return int(self.order(mint, SOL, raw)["outAmount"]) / LAMPORTS

    def round_trip_loss(self, mint, sol):
        got = int(self.order(SOL, mint, sol * LAMPORTS)["outAmount"])
        return 100 * (1 - self.value(mint, got) / sol)

    def rpc(self, method, params):
        url = os.environ.get("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"
        try:
            r = http("POST", url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                        "params": params})
        except NoRoute as e:
            raise ApiDown(str(e)) from None
        if "result" not in r:
            raise ApiDown("wallet lookup failed")
        return r["result"]["value"]

    def cash(self, st):
        if not self.live:
            return st["cash_sol"]
        bal = self.rpc("getBalance", [self.addr, {"commitment": "confirmed"}]) / LAMPORTS
        return max(0.0, bal - self.c["fee_reserve_sol"])

    def token_balance(self, mint):
        rows = self.rpc("getTokenAccountsByOwner", [
            self.addr, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        return sum(int(x["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                   for x in rows)

    def close_empty(self, mint):
        """After everything of a coin is sold: close its empty account so Solana returns the deposit. Returns SOL got back.
        Only ever touches this wallet's own accounts that hold zero, and the deposit can only go to this same wallet."""
        if not self.live:
            return DEPOSIT
        from solders.hash import Hash
        from solders.instruction import AccountMeta, Instruction
        from solders.message import Message
        from solders.pubkey import Pubkey
        from solders.transaction import Transaction
        me, back = self.key.pubkey(), 0
        rows = self.rpc("getTokenAccountsByOwner", [
            self.addr, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        todo = []
        for x in rows:
            info, prog = x["account"]["data"]["parsed"]["info"], x["account"]["owner"]
            if int(info["tokenAmount"]["amount"]) == 0 and info["owner"] == self.addr and prog in TOKEN_PROGRAMS:
                todo.append(Instruction(Pubkey.from_string(prog), bytes([9]), [       # 9 = CloseAccount
                    AccountMeta(Pubkey.from_string(x["pubkey"]), False, True), AccountMeta(me, False, True), AccountMeta(me, True, False)]))
                back += x["account"]["lamports"]
        if not todo:
            return 0.0
        block = Hash.from_string(self.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["blockhash"])
        tx = Transaction([self.key], Message.new_with_blockhash(todo, me, block), block)
        url = os.environ.get("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"
        r = http("POST", url, json={"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": [
            base64.b64encode(bytes(tx)).decode(), {"encoding": "base64", "preflightCommitment": "confirmed"}]})
        if "result" not in r:
            raise ApiDown("could not close the empty account")
        return back / LAMPORTS

    def sign(self, tx_b64):
        from solders.message import to_bytes_versioned
        from solders.transaction import VersionedTransaction
        tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
        sigs = list(tx.signatures)
        sigs[list(tx.message.account_keys).index(self.key.pubkey())] = \
            self.key.sign_message(to_bytes_versioned(tx.message))
        return base64.b64encode(bytes(VersionedTransaction.populate(tx.message, sigs))).decode()

    def swap(self, src, dst, raw):
        """Returns (raw_in, raw_out, network_fee_sol, signature)."""
        if not self.live:
            o = self.order(src, dst, raw)
            fee = PAPER_BUY_FEE if src == SOL else PAPER_SELL_FEE
            return int(raw), int(o["outAmount"]), fee, "paper"
        o = self.order(src, dst, raw, taker=True)
        if not o.get("transaction"):
            raise TradeFailed(o.get("errorMessage") or "order refused")
        fee = sum(num(o.get(k)) for k in ("signatureFeeLamports", "prioritizationFeeLamports",
                                          "rentFeeLamports")) / LAMPORTS
        # From here on, any error means "might have gone through" -> ApiDown.
        body = {"signedTransaction": self.sign(o["transaction"]), "requestId": o["requestId"]}
        if o.get("lastValidBlockHeight"):
            body["lastValidBlockHeight"] = str(o["lastValidBlockHeight"])
        try:
            r = http("POST", f"{JUP}/swap/v2/execute", json=body, headers=jup_headers())
        except NoRoute as e:
            raise ApiDown(f"execute: {e}") from None
        if r.get("status") != "Success":
            raise ApiDown(f"order not confirmed (code {r.get('code')})")
        got = int(num(r.get("totalOutputAmount") or r.get("outputAmountResult")))
        if got <= 0:
            raise ApiDown("fill size missing")
        spent = int(num(r.get("totalInputAmount") or r.get("inputAmountResult"), raw)) or int(raw)
        return spent, got, fee, r.get("signature", "")


# 6 ─────────────────────────────────────────────────────────────────────────
class StopGuard:
    """Cuts the losers."""

    def __init__(self, cfg):
        self.c = cfg

    def check(self, p, now):
        ch = 100 * (p["value"] / p["cost"] - 1)
        if ch <= -self.c["stop_loss_pct"]:
            return f"stop loss ({ch:+.0f}%)"
        if p.get("liq") and p.get("liq_now") is not None and \
                p["liq_now"] < p["liq"] * (1 - self.c["pool_drain_pct"] / 100):
            return f"pool draining ({ch:+.0f}%)"
        if now - p["opened"] > self.c["max_hold_hours"] * 3600 and (
                not p["half_sold"] or self.c.get("time_exit_always")):
            return f"going nowhere ({ch:+.0f}%)"
        return None


# 7 ─────────────────────────────────────────────────────────────────────────
class TakeProfit:
    """Sells the winners: half at the target, the rest when it falls back from its high."""

    def __init__(self, cfg):
        self.c = cfg

    def check(self, p):
        ratio = p["value"] / p["cost"]
        p["peak"] = max(p["peak"], ratio)
        if not p["half_sold"]:
            if 100 * (ratio - 1) >= self.c["take_half_at_pct"]:
                return 0.5, f"take profit ({100 * (ratio - 1):+.0f}%)"
        elif ratio <= p["peak"] * (1 - self.c["trail_pct"] / 100):
            return 1.0, f"fell back from its high ({100 * (ratio - 1):+.0f}%)"
        return None


# 8 ─────────────────────────────────────────────────────────────────────────
class Logger:
    """Writes down every fill, and keeps the books."""

    COLS = ["time", "side", "coin", "mint", "sol", "usd", "tokens_raw", "fee_sol",
            "profit_sol", "reason", "signature"]

    def __init__(self, mode, folder="data"):
        os.makedirs(folder, exist_ok=True)
        self.state_path = f"{folder}/state_{mode}.json"
        self.fills_path = f"{folder}/fills_{mode}.csv"

    def load(self):
        if not os.path.exists(self.state_path):
            return None
        with open(self.state_path) as f:
            return json.load(f)

    def save(self, st):
        st["saved_at"] = int(time.time())  # the phone app shows this
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1)
        os.replace(tmp, self.state_path)

    def fill(self, **row):
        new = not os.path.exists(self.fills_path)
        with open(self.fills_path, "a", newline="") as f:
            w = csv.DictWriter(f, self.COLS)
            if new:
                w.writeheader()
            w.writerow({"time": f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}", **row})
        pnl = "" if row["profit_sol"] == "" else f", profit {row['profit_sol']:+.4f} SOL"
        log("logger", f"{row['side']} {row['coin']} {row['sol']:.4f} SOL{pnl} - {row['reason']}")

    def sync(self):
        """Save the books to GitHub (only inside the workflow)."""
        if os.environ.get("GIT_SYNC") != "1":
            return
        run = lambda *a: subprocess.run(["git", *a], capture_output=True, timeout=60).returncode
        try:
            run("add", "data")
            if run("diff", "--cached", "--quiet") == 0:
                return
            run("commit", "-m", "bot: update books")
            for _ in range(6):  # three wallets save to the same repo
                if run("push") == 0:
                    return
                time.sleep(random.uniform(0, 3))
                run("pull", "--rebase")
            log("logger", "WARNING: couldn't save the books to GitHub")
        except subprocess.TimeoutExpired:
            log("logger", "WARNING: saving to GitHub timed out")


# ────────────────────────────────────────────────────────────────────────────
class Skipped:
    """Follows coins we said no to, with the same exits, to see if each no was right.
    Uses listed prices plus a flat guess at costs, so it's rougher than the paper wallets."""

    COLS = ["skipped_at", "closed_at", "coin", "mint", "who_said_no", "why", "result_pct", "exit"]
    COST_PCT, MAX_OPEN = 10.0, 150  # ~10% round trip on a $2 bet

    def __init__(self, cfg, st, path):
        self.c, self.st, self.path = cfg, st, path
        st.setdefault("skipped", {})
        st.setdefault("skipped_seen", {})
        st.setdefault("skipped_score", {})
        self.rescore()

    def rescore(self):
        """Rebuild the running score from the saved rows, leaving out broken prices."""
        if not os.path.exists(self.path):
            return
        with open(self.path, newline="") as f:
            rows = [r for r in csv.DictReader(f) if float(r["result_pct"]) < 1000]
        with open(self.path, "w", newline="") as f:
            w = csv.DictWriter(f, self.COLS)
            w.writeheader()
            w.writerows(rows)
        score = {}
        for r in rows:
            s = score.setdefault(r["who_said_no"], {"n": 0, "won": 0, "sum": 0.0})
            s["n"] += 1
            s["won"] += float(r["result_pct"]) > 0
            s["sum"] += float(r["result_pct"])
        self.st["skipped_score"] = score

    def add(self, t, who, why):
        now, mint = time.time(), t["id"]
        seen = self.st["skipped_seen"]
        for k in [k for k, v in seen.items() if now - v > 86400]:
            del seen[k]
        price = num(t.get("usdPrice"))
        if mint in seen or price <= 0 or len(self.st["skipped"]) >= self.MAX_OPEN:
            return
        seen[mint] = now
        self.st["skipped"][mint] = {"name": t.get("symbol") or mint[:6], "who": who, "why": why,
                                    "at": now, "price": price, "liq": num(t.get("liquidity")),
                                    "peak": 1.0, "banked": 0.0, "left": 1.0, "missing": None}

    def update(self, refresh):
        mints = list(self.st["skipped"])
        for i in range(0, len(mints), 50):
            batch = mints[i:i + 50]
            try:
                fresh = refresh(batch)
            except (ApiDown, NoRoute):
                continue
            if not fresh:
                continue  # looks like a glitch on their side, not dead coins
            for m in batch:
                self.step(m, fresh.get(m))

    def step(self, mint, t):
        x, c, now = self.st["skipped"][mint], self.c, time.time()
        price = num(t.get("usdPrice")) if t else 0
        if price <= 0:
            x["missing"] = x["missing"] or now
            if now - x["missing"] > 1800:
                self.close(mint, 0.0, "vanished")
            return
        x["missing"] = None
        r = price / x["price"]
        if r > 5 * x.get("last", 1.0):  # 5x between two looks a minute apart is a bad price feed, not a pump
            log("logger", f"{x['name']}: price feed looks broken ({r:.0f}x in a minute), not counted")
            del self.st["skipped"][mint]
            return
        x["last"] = r
        if x["liq"] and num(t.get("liquidity")) < 1000:
            return self.close(mint, 0.0, "pool gone")
        x["peak"] = max(x["peak"], r)
        if r <= 1 - c["stop_loss_pct"] / 100:
            return self.close(mint, r, "stop loss")
        if x["left"] == 1 and r >= 1 + c["take_half_at_pct"] / 100:
            x["banked"], x["left"] = r / 2, 0.5
        elif x["left"] < 1 and r <= x["peak"] * (1 - c["trail_pct"] / 100):
            return self.close(mint, r, "take profit")
        if now - x["at"] > c["max_hold_hours"] * 3600 and (
                x["left"] == 1 or c.get("time_exit_always")):
            self.close(mint, r, "time limit")

    def close(self, mint, r, how):
        x = self.st["skipped"].pop(mint)
        pct = max(-100.0, round(100 * (x["banked"] + x["left"] * r - 1) - self.COST_PCT, 1))
        s = self.st["skipped_score"].setdefault(x["who"], {"n": 0, "won": 0, "sum": 0.0})
        s["n"] += 1
        s["won"] += pct > 0
        s["sum"] += pct
        new, ts = not os.path.exists(self.path), lambda v: f"{datetime.fromtimestamp(v, timezone.utc):%Y-%m-%d %H:%M}"
        with open(self.path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(self.COLS)
            w.writerow([ts(x["at"]), ts(time.time()), x["name"], mint, x["who"], x["why"], pct, how])

    def summary(self):
        done = ", ".join(f"{w}: {s['n']} skipped, {s['won']} would have won, avg {s['sum'] / s['n']:+.0f}%"
                         for w, s in self.st["skipped_score"].items())
        return f"following {len(self.st['skipped'])} skipped coins. {done or 'none finished yet'}"


class DipRoom:
    """Entry test: approved coins wait here for a pullback instead of being bought at once."""

    def __init__(self, cfg):
        self.c, self.coins, self.on_skip = cfg, {}, lambda *a: None

    def add(self, t):
        self.coins.setdefault(t["id"], {"since": time.time(), "prices": []})

    def ready(self, fresh):
        now, out = time.time(), []
        for mint in list(self.coins):
            w, t = self.coins[mint], fresh.get(mint)
            if now - w["since"] > self.c["dip_wait_minutes"] * 60:
                del self.coins[mint]
                if t:
                    self.on_skip(t, "dip", "never dipped")
                continue
            price = num(t.get("usdPrice")) if t else 0
            if price <= 0:
                continue
            w["prices"] = [x for x in w["prices"] if now - x[0] <= 600] + [(now, price)]
            drop = 100 * (1 - price / max(x[1] for x in w["prices"]))
            m5 = t.get("stats5m") or {}
            if drop > self.c["dip_max_pct"]:
                log("dip", f"{t.get('symbol')}: fell {drop:.0f}%, too deep, dropped")
                self.on_skip(t, "dip", f"fell {drop:.0f}%")
                del self.coins[mint]
            elif drop >= self.c["dip_min_pct"] and \
                    num(m5.get("numSells")) <= 1.5 * num(m5.get("numBuys")):
                out.append(t)
        return out


class Bot:
    WATCH_EVERY, SCAN_EVERY, SYNC_EVERY, SYNC_HOLDING = 10, 60, 900, 300

    def __init__(self, cfg, folder="data", strategy="main"):
        if strategy != "main":  # the test wallets can never touch real money
            cfg = {**cfg, "mode": "paper"}
        if strategy == "wind":
            cfg = {**cfg, **cfg["second_wind"]}
        dip, self.wind = strategy == "dip", strategy == "wind"
        if cfg["mode"] not in ("paper", "live"):
            raise SystemExit('mode must be "paper" or "live"')
        if num(cfg["max_loss_usd"]) <= 0:
            raise SystemExit("STOPPED: set max_loss_usd in config.json first. "
                             "It's the most you're OK losing. No trades until then.")
        self.c = cfg
        self.scanner = WindScanner(cfg, self.nap) if self.wind else Scanner(cfg)
        self.volume, self.rug = Volume(cfg), RugCheck(cfg)
        self.sizer, self.executor = Sizer(cfg), Executor(cfg)
        self.stop, self.profit = StopGuard(cfg), TakeProfit(cfg)
        self.logger = Logger(cfg["mode"] + ("" if strategy == "main" else "_" + strategy), folder)
        self.dip = DipRoom(cfg) if dip else None
        self.sol_usd = self.executor.sol_usd()
        self.st = self.logger.load() or {
            "cash_sol": cfg["paper_balance_usd"] / self.sol_usd, "realized_sol": 0.0,
            "positions": {}, "cooldown": {}, "pending": None, "halted": False}
        self.st.setdefault("bad_streak", 0)
        self.st.setdefault("pause_until", 0)
        self.st.setdefault("ladder", {"step": 1, "trades": 0, "sol": 0.0})
        self.skipped = Skipped(cfg, self.st, self.logger.fills_path.replace("fills_", "skipped_"))
        if self.dip:
            self.dip.on_skip = self.skipped.add
        # The dollar limit becomes SOL once, and only changes if you change it.
        if self.st.get("max_loss_usd") != cfg["max_loss_usd"]:
            self.st["max_loss_usd"] = cfg["max_loss_usd"]
            self.st["max_loss_sol"] = cfg["max_loss_usd"] / self.sol_usd
        self.last_watch, self.quit = 0.0, False
        self.logger.save(self.st)

    def nap(self, seconds):
        """Wait without taking our eyes off open coins."""
        end = time.time() + seconds
        while time.time() < end and not self.quit:
            self.watch()
            time.sleep(min(1, max(0, end - time.time())))

    # buying
    def buy(self, t):
        mint, name = t["id"], t.get("symbol") or t["id"][:6]
        cash = self.executor.cash(self.st)
        sol = self.sizer.size(self.st, cash, num(t.get("liquidity")), self.sol_usd)
        if not sol:
            return False
        loss = self.executor.round_trip_loss(mint, sol)
        if loss > self.c["max_round_trip_loss_pct"]:
            log("executor", f"{name}: buying and selling back would cost {loss:.1f}%, skipped")
            self.skipped.add(t, "executor", f"round trip cost {loss:.1f}%")
            return False
        if self.executor.live:  # write the plan down before any money moves
            before = self.executor.token_balance(mint)
            self.st["pending"] = {"mint": mint, "name": name, "sol": sol, "before": before,
                                  "at": time.time()}
            self.logger.save(self.st)
            self.logger.sync()
        try:
            spent, got, fee, sig = self.executor.swap(SOL, mint, sol * LAMPORTS)
        except (NoRoute, TradeFailed) as e:  # refused before anything was sent
            self.st["pending"] = None
            self.logger.save(self.st)
            log("executor", f"{name}: order refused ({e})")
            return False
        except ApiDown as e:
            if self.executor.live:
                log("executor", f"{name}: not sure the buy went through ({e}); "
                                "no new buys until the wallet confirms")
            return False
        self.open(mint, name, spent / LAMPORTS, got, fee, sig, "passed all checks")
        return True

    def open(self, mint, name, sol, raw, fee, sig, reason):
        if not self.executor.live:
            self.st["cash_sol"] -= sol + fee
        self.st["realized_sol"] -= fee
        self.st["pending"] = None
        self.st["positions"][mint] = {"name": name, "raw": raw, "cost": sol, "value": sol,
                                      "peak": 1.0, "opened": time.time(), "half_sold": False,
                                      "no_route_since": None, "sell_pending": None}
        self.logger.save(self.st)
        self.logger.fill(side="BUY", coin=name, mint=mint, sol=sol, usd=round(sol * self.sol_usd, 2),
                         tokens_raw=raw, fee_sol=fee, profit_sol="", reason=reason, signature=sig)
        self.logger.sync()

    def resolve_pending(self):
        p = self.st["pending"]
        if not p:
            return
        got = self.executor.token_balance(p["mint"]) - p["before"]
        if got > 0:
            self.open(p["mint"], p["name"], p["sol"], got, 0.0, "", "buy confirmed late")
        elif time.time() - p["at"] > 180:
            log("executor", f"{p['name']}: the buy never landed")
            self.st["pending"] = None
            self.logger.save(self.st)

    # selling
    def sell(self, mint, fraction, reason):
        p = self.st["positions"][mint]
        if self.executor.live:
            have = self.executor.token_balance(mint)
            if p["sell_pending"] and have < p["raw"]:  # the earlier sell did land
                sp = p["sell_pending"]
                sold = p["raw"] - have
                self.book_sale(mint, sold, sp["sol"] * min(1, sold / sp["raw"]), 0.0, "",
                               sp["reason"] + " (amount estimated)", sp["fraction"])
                return
            if have == 0:
                p["gone_since"] = p.get("gone_since") or time.time()
                if time.time() - p["gone_since"] > 600:
                    self.book_sale(mint, p["raw"], p["value"], 0.0, "",
                                   "sold outside the bot (amount estimated)", 1.0)
                    return
                raise ApiDown("wallet shows none of this coin yet")
            p["gone_since"] = None
            p["raw"] = min(p["raw"], have)
            p["sell_pending"] = None
        raw = max(1, int(p["raw"] * fraction))
        if self.executor.live:
            p["sell_pending"] = {"raw": raw, "sol": p["value"] * raw / p["raw"],
                                 "reason": reason, "fraction": fraction}
            self.logger.save(self.st)
        try:
            sold, lamports, fee, sig = self.executor.swap(mint, SOL, raw)
        except (NoRoute, TradeFailed):
            p["sell_pending"] = None
            raise
        self.book_sale(mint, min(sold, p["raw"]), lamports / LAMPORTS, fee, sig, reason, fraction)

    def book_sale(self, mint, sold, sol, fee, sig, reason, fraction):
        p = self.st["positions"][mint]
        cost = p["cost"] * sold / p["raw"]
        profit = sol - cost - fee
        self.st["realized_sol"] += profit
        self.st["ladder"]["sol"] += profit
        if not self.executor.live:
            self.st["cash_sol"] += sol - fee
        if fraction >= 1 or sold >= p["raw"]:
            bad = reason.startswith(("stop loss", "pool draining", "rugged"))
            self.st["ladder"]["trades"] += 1
            self.st["bad_streak"] = self.st["bad_streak"] + 1 if bad else 0
            if self.st["bad_streak"] >= self.c["max_stops_in_a_row"]:
                self.st["bad_streak"] = 0
                self.st["pause_until"] = time.time() + self.c["pause_hours"] * 3600
                log("sizer", f"too many stops in a row, no buys for {self.c['pause_hours']}h")
            del self.st["positions"][mint]
            self.st["cooldown"][mint] = time.time() + self.c["cooldown_hours"] * 3600
            try:
                got = self.executor.close_empty(mint) if sol > 0 else 0.0     # a coin that could not be sold is still in there
            except Exception as e:  # the coin is already sold; a deposit left behind must never stop the bot
                log("executor", f"{p['name']}: deposit not returned yet ({type(e).__name__})")
                got = 0.0
            profit += got
            self.st["realized_sol"] += got
            self.st["ladder"]["sol"] += got
            if not self.executor.live:
                self.st["cash_sol"] += got
        else:
            p["value"] *= 1 - sold / p["raw"]
            p.update(raw=p["raw"] - sold, cost=p["cost"] - cost, half_sold=True, sell_pending=None)
        self.logger.save(self.st)
        self.logger.fill(side="SELL", coin=p["name"], mint=mint, sol=sol,
                         usd=round(sol * self.sol_usd, 2), tokens_raw=sold, fee_sol=fee,
                         profit_sol=round(profit, 6), reason=reason, signature=sig)
        self.logger.sync()

    def watch(self, force=False):
        if not force and time.time() - self.last_watch < self.WATCH_EVERY:
            return
        self.last_watch = time.time()
        try:
            for mint, t in self.scanner.refresh(list(self.st["positions"])).items():
                if num(t.get("liquidity")) > 0:
                    p = self.st["positions"][mint]
                    p["liq_now"] = num(t["liquidity"])
                    p["liq"] = p.get("liq") or p["liq_now"]
        except (ApiDown, NoRoute):
            pass  # the price stop below still works without this
        for mint in list(self.st["positions"]):
            p = self.st["positions"][mint]
            try:
                p["value"] = self.executor.value(mint, p["raw"])
                p["no_route_since"] = None
                why = self.stop.check(p, time.time())
                if why:
                    self.sell(mint, 1.0, why)
                    continue
                hit = self.profit.check(p)
                if hit:
                    self.sell(mint, *hit)
            except ApiDown as e:
                log("stop-guard", f"{p['name']}: can't check or sell right now ({e}), retrying")
            except (NoRoute, TradeFailed) as e:
                p["no_route_since"] = p["no_route_since"] or time.time()
                p["value"] = 0.0
                log("stop-guard", f"{p['name']}: NO WAY TO SELL ({e})")
                if time.time() - p["no_route_since"] > 1800:
                    self.book_sale(mint, p["raw"], 0.0, 0.0, "", "rugged: unsellable for 30 min", 1.0)
        self.logger.save(self.st)

    def wind_hunt(self):
        """Once an hour, right after the candle closes."""
        hour = time.time() // 3600
        if self.st.get("wind_hour") == hour or time.time() % 3600 < 60:
            return
        self.st["wind_hour"] = hour
        if not self.scanner.btc_ok():
            log("scanner", "BTC fell over 3% in the last hour, sitting this one out")
            return
        for t in self.scanner.scan():
            if self.quit:
                return
            mint, name = t["id"], t.get("symbol") or t["id"][:6]
            if mint in self.st["positions"] or self.st["cooldown"].get(mint, 0) > time.time():
                continue
            try:
                rows = self.scanner.candles(mint)
                why = self.scanner.trigger(rows)
            except (ApiDown, NoRoute, KeyError, TypeError, ValueError) as e:
                log("scanner", f"{name}: no price history ({e})")
                continue
            if why:
                log("scanner", f"{name}: waiting, {why}")
                continue
            t = self.scanner.refresh([mint]).get(mint) or t
            if num(t.get("usdPrice")) > rows[-1][4] * 1.05:
                log("scanner", f"{name}: already ran past the signal")
                self.skipped.add(t, "scanner", "ran past the signal")
                continue
            if self.approve(t):
                self.buy(t)
            if len(self.st["positions"]) >= self.c["max_open"]:
                return

    def approve(self, t):
        name = t.get("symbol") or t["id"][:6]
        for who, agent in (("volume", self.volume), ("rug-check", self.rug)):
            why = agent.reject(t)
            if why:
                log(who, f"{name}: no, {why}")
                if not self.dip:  # the main wallet already follows these for the dip test
                    self.skipped.add(t, who, why)
                return False
        return True

    # looking for coins
    def hunt(self):
        self.sol_usd = self.st["sol_usd"] = self.executor.sol_usd()
        self.resolve_pending()
        if self.st["halted"] or self.st["pending"]:
            return
        if len(self.st["positions"]) >= self.c["max_open"]:
            return
        if self.sizer.budget(self.st) < self.c["min_bet_sol"]:
            if not self.st["positions"]:
                self.st["halted"] = True
                self.logger.save(self.st)
                log("sizer", "LOSS LIMIT REACHED. No more buys.")
            return
        if time.time() < self.st["pause_until"]:
            return
        if self.wind:
            return self.wind_hunt()
        if self.dip:
            for t in self.dip.ready(self.scanner.refresh(list(self.dip.coins))):
                why = self.rug.reject(t)  # things can change while waiting
                if why:
                    log("rug-check", f"{t.get('symbol')}: no longer safe, {why}")
                    self.skipped.add(t, "rug-check", why)
                    del self.dip.coins[t["id"]]
                elif self.buy(t):
                    del self.dip.coins[t["id"]]
        for t in self.scanner.scan():
            if self.quit:
                return
            self.watch()
            mint = t["id"]
            if mint in self.st["positions"] or self.st["cooldown"].get(mint, 0) > time.time():
                continue
            if not self.approve(t):
                continue
            if self.dip:
                self.dip.add(t)
                continue
            self.buy(t)
            if self.st["pending"] or len(self.st["positions"]) >= self.c["max_open"]:
                return

    def summary(self):
        s = self.st
        open_pl = sum(p["value"] - p["cost"] for p in s["positions"].values())
        total = s["realized_sol"] + open_pl
        return (f"{self.c['mode'].upper()} | closed {s['realized_sol']:+.4f} SOL | open {open_pl:+.4f} "
                f"({len(s['positions'])} coins) | total {total:+.4f} SOL (${total * self.sol_usd:+.2f})")

    def sell_all(self, tries=30, wait=10):
        self.st["halted"] = True
        self.logger.save(self.st)
        for _ in range(tries):
            try:
                self.resolve_pending()
            except ApiDown:
                pass
            for mint in list(self.st["positions"]):
                try:
                    p = self.st["positions"][mint]
                    p["value"] = self.executor.value(mint, p["raw"])
                    self.sell(mint, 1.0, "you hit sell all")
                except (ApiDown, NoRoute, TradeFailed) as e:
                    log("executor", f"still trying to sell: {e}")
            if not self.st["positions"] and not self.st["pending"]:
                break
            time.sleep(wait)
        if self.st["positions"] or self.st["pending"]:
            log("executor", "WARNING: NOT everything sold. Sell the rest in your wallet app.")
        log("logger", self.summary())
        self.logger.sync()

    def run(self, minutes):
        for s in (signal.SIGINT, signal.SIGTERM):
            signal.signal(s, lambda *_: setattr(self, "quit", True))
        end, next_scan, next_sync = time.time() + minutes * 60, 0.0, time.time() + self.SYNC_EVERY
        log("logger", self.summary() + (" | HALTED" if self.st["halted"] else ""))
        while not self.quit and time.time() < end:
            try:
                self.watch()
                if time.time() >= next_scan:
                    next_scan = time.time() + self.SCAN_EVERY
                    self.hunt()
                    self.skipped.update(self.scanner.refresh)
                    log("logger", self.summary())
                if time.time() >= next_sync:
                    next_sync = time.time() + (
                        self.SYNC_HOLDING if self.st["positions"] else self.SYNC_EVERY)
                    log("logger", self.skipped.summary())
                    self.logger.sync()
            except (ApiDown, NoRoute) as e:
                log("bot", f"service problem ({e}), retrying")
            time.sleep(1)
        self.logger.save(self.st)
        log("logger", self.summary())
        self.logger.sync()


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--minutes", type=float, default=330)
    a.add_argument("--action", choices=["run", "sell_all", "resume"], default="run")
    a.add_argument("--strategy", choices=["main", "dip", "wind"], default="main",
                   help="dip and wind are paper-only tests")
    a = a.parse_args()
    with open("config.json") as f:
        bot = Bot(json.load(f), strategy=a.strategy)
    if a.action == "sell_all":
        bot.sell_all()
    else:
        if a.action == "resume":
            bot.st.update(halted=False, pause_until=0)
        bot.run(a.minutes)
