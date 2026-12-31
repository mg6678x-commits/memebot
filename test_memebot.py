import copy, json, time
import pytest
import memebot as m

CFG = {**json.load(open("config.json")), "max_loss_usd": 30, "paper_balance_usd": 100, "min_bet_sol": 0.05}

class FakeEx:
    """price = SOL per raw token"""
    def __init__(s, live=False): s.live, s.price, s.bal, s.fail = live, 1e-6, 0, None; s.wallet = 1.0
    def sol_usd(s): return 100.0
    def value(s, mint, raw):
        if s.price is None: raise m.NoRoute("none")
        return raw * s.price
    def round_trip_loss(s, *a): return 1.0
    def cash(s, st): return s.wallet if s.live else st["cash_sol"]
    def token_balance(s, mint): return s.bal
    def swap(s, src, dst, raw):
        if s.fail: raise s.fail
        if src == m.SOL: s.bal += int(raw/1e9/s.price); return int(raw), int(raw/1e9/s.price), 0.0, "x"
        s.bal -= raw; return raw, int(raw*s.price*1e9), 0.0, "x"

@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "Executor", lambda c: FakeEx())
    monkeypatch.setattr(m.Scanner, "refresh", lambda s, ms: {})
    return m.Bot(copy.deepcopy(CFG), str(tmp_path))
def coin(i="A"): return {"id": i, "symbol": i, "liquidity": 1e6}

def test_refuses_without_loss_limit(tmp_path):
    with pytest.raises(SystemExit): m.Bot({**CFG, "max_loss_usd": None}, str(tmp_path))
def test_20pct_cap_and_max_3(bot):
    bot.st["max_loss_sol"] = 9
    for i in "ABCD": bot.buy(coin(i))
    assert len(bot.st["positions"]) == 3
    assert all(p["cost"] <= .2 + 1e-9 for p in bot.st["positions"].values())
def test_exposure_never_passes_loss_limit(bot):   # $30 at $100/SOL = 0.3 SOL
    for i in "ABC": bot.buy(coin(i))
    assert sum(p["cost"] for p in bot.st["positions"].values()) <= .3 + 1e-9
def test_total_wipeout_loses_at_most_limit_then_halts(bot):
    for r in range(20):
        for i in "ABC": bot.buy(coin(f"{i}{r}"))
        for k in list(bot.st["positions"]): bot.book_sale(k, bot.st["positions"][k]["raw"], 0, 0, "", "rug", 1.0)
    assert bot.st["realized_sol"] >= -.3 - 1e-9
    bot.hunt(); assert bot.st["halted"]
def test_stop_at_25(bot):
    bot.buy(coin()); bot.executor.price *= .76; bot.watch(True); assert bot.st["positions"]
    bot.executor.price = 1e-6 * .74; bot.watch(True); assert not bot.st["positions"]
    assert bot.st["realized_sol"] == pytest.approx(-.2 * .26, rel=1e-3)
def test_half_then_trail(bot):
    bot.buy(coin()); bot.executor.price = 1.6e-6; bot.watch(True)
    p = bot.st["positions"]["A"]; assert p["half_sold"] and p["cost"] == pytest.approx(.1)
    bot.executor.price = 3e-6; bot.watch(True); assert bot.st["positions"]
    bot.executor.price = 2.2e-6; bot.watch(True); assert not bot.st["positions"]
    assert bot.st["realized_sol"] == pytest.approx(.1*.6 + .1*1.2, rel=1e-3)
    assert bot.st["cash_sol"] == pytest.approx(1 + bot.st["realized_sol"])
def test_unsellable_written_off(bot):
    bot.buy(coin()); bot.executor.price = None; bot.watch(True); assert bot.st["positions"]
    bot.st["positions"]["A"]["no_route_since"] = time.time() - 2000; bot.watch(True)
    assert not bot.st["positions"] and bot.st["realized_sol"] == pytest.approx(-.2)
def test_live_uncertain_buy_blocks_then_adopts(bot):
    e = bot.executor; e.live = True; e.fail = m.ApiDown("timeout")
    bot.buy(coin()); assert bot.st["pending"] and not bot.st["positions"]
    bot.resolve_pending(); assert bot.st["pending"]
    e.bal = 200000; bot.resolve_pending()
    assert not bot.st["pending"] and bot.st["positions"]["A"]["raw"] == 200000
def test_live_uncertain_sell_booked_once(bot):
    e = bot.executor; e.live = True; bot.buy(coin()); e.price *= .7; e.fail = m.ApiDown("timeout")
    bot.watch(True); assert bot.st["positions"]["A"]["sell_pending"]
    e.bal = 0; bot.watch(True); assert not bot.st["positions"]
    assert bot.st["realized_sol"] == pytest.approx(-.2*.3, rel=1e-3)
def test_sell_all(bot):
    bot.buy(coin()); bot.sell_all(wait=0); assert not bot.st["positions"] and bot.st["halted"]
def test_rugcheck_missing_data_is_no(monkeypatch):
    monkeypatch.setattr(m, "http", lambda *a, **k: {}); assert m.RugCheck(CFG).reject(coin())
def test_signing_verifies():
    from solders.keypair import Keypair; from solders.hash import Hash
    from solders.message import MessageV0; from solders.system_program import transfer, TransferParams
    from solders.transaction import VersionedTransaction as V; from solders.signature import Signature
    import base64
    k, o = Keypair(), Keypair()
    msg = MessageV0.try_compile(k.pubkey(), [transfer(TransferParams(from_pubkey=k.pubkey(), to_pubkey=o.pubkey(), lamports=1))], [], Hash.default())
    e = m.Executor(CFG); e.key = k
    out = e.sign(base64.b64encode(bytes(V.populate(msg, [Signature.default()]))).decode())
    assert V.from_bytes(base64.b64decode(out)).verify_with_results() == [True]
def test_shipped_config_10_dollars(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "Executor", lambda c: FakeEx())
    monkeypatch.setattr(FakeEx, "sol_usd", lambda s: 62.5)
    b = m.Bot(json.load(open("config.json")), str(tmp_path))
    for i in "ABCD": b.buy(coin(i))
    ps = b.st["positions"].values()
    assert len(ps) == 3 and all(1.25 <= p["cost"] * 62.5 <= 2.0001 for p in ps)
def test_pool_drain_exits(bot, monkeypatch):
    liq = {"v": 1e5}
    monkeypatch.setattr(m.Scanner, "refresh", lambda s, ms: {i: {"id": i, "liquidity": liq["v"]} for i in ms})
    bot.buy(coin()); bot.watch(True); liq["v"] = 6e4; bot.watch(True); assert bot.st["positions"]
    liq["v"] = 4e4; bot.watch(True); assert not bot.st["positions"]
def test_three_stops_pause(bot, monkeypatch):
    monkeypatch.setattr(m.Scanner, "scan", lambda s: pytest.fail("scanned while paused"))
    for i in "ABC":
        bot.executor.price = 1e-6; bot.buy(coin(i)); bot.executor.price = .7e-6; bot.watch(True)
    assert bot.st["pause_until"] > time.time(); bot.hunt()
def test_dip_room():
    d = m.DipRoom(CFG); d.add(coin())
    f = lambda p: {"A": {**coin(), "usdPrice": p, "stats5m": {"numBuys": 10, "numSells": 10}}}
    assert not d.ready(f(100)) and not d.ready(f(90)) and d.ready(f(80))
    assert not d.ready(f(60)) and not d.coins
def test_dip_is_always_paper(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "Executor", lambda c: FakeEx())
    b = m.Bot({**CFG, "mode": "live"}, str(tmp_path), dip=True)
    assert b.c["mode"] == "paper" and b.logger.fills_path.endswith("fills_paper_dip.csv")
def test_copycat_dropped(monkeypatch):
    a, b = {**coin("a"), "symbol": "X"}, {**coin("b"), "symbol": "x", "liquidity": 5}
    monkeypatch.setattr(m, "http", lambda *x, **k: [a, b]); monkeypatch.setattr(m.Scanner, "reject", lambda s, t: None)
    assert [t["id"] for t in m.Scanner(CFG).scan()] == ["a"]
