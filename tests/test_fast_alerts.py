"""Fast alerts: screening, judging, one alert per event, signals, member reports, timing of the event service."""

import importlib.util
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import event_reports as er
from app.collectors.html_list import HtmlListCollector, parse_date
from app.database import Database
from app.fast_alerts import config, inbox, judge, lane, sender, signals, store
from app.models import Article

NOW = datetime(2026, 12, 23, 4, 0, tzinfo=timezone.utc)     # 12:00 Taipei
CABLE = "台澎三號海纜全斷 海巡押返可疑貨輪"
YES = {"sudden": "是", "significant": "是", "kind": "事故與衝突", "reason": "海纜突然全斷"}
NO = {"sudden": "否", "significant": "否", "kind": "例行事務", "reason": "例行"}


def art(title, url="https://x/1", *, minutes=2, source="s1", name="中央社", precision="exact", published=None):
    return Article(source_id=source, source_name=name, category="politics", title=title, url=url,
                   published_at=published or NOW - timedelta(minutes=minutes), fetched_at=NOW, position=1,
                   published_at_precision=precision)


class Model:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def analyze(self, system, user):
        self.calls.append((system, json.loads(user)))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return a if "status" in a else {"status": "success", **a}


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "f.db")
    yield c
    c.close()


class Out:
    def __init__(self):
        self.sent = {"group": [], "analyst": []}
        self.result = "sent"

    def senders(self):
        def make(audience):
            def send(message):
                if self.result == "sent":
                    self.sent[audience].append(message)
                return self.result
            return send
        return {a: make(a) for a in self.sent}


MEDIA = {"id": "s1", "name": "中央社", "type": "fake", "lane": "media", "category": "politics"}
OFFICIAL = {"id": "o1", "name": "海巡署", "type": "fake", "lane": "official", "event_type": "maritime_security"}


@pytest.fixture
def out():
    return Out()


@pytest.fixture
def make(conn, out, tmp_path):
    made = []

    def build(model, *, live=True, sources=(MEDIA,), collectors=None):
        x = lane.Lane(conn, config.load_config(), list(sources), collectors=collectors or {}, judge=model, live=live,
                      senders=out.senders(), news_db=tmp_path / "none.db")
        for s in sources:
            store.source_ok(conn, s["id"], NOW - timedelta(days=1))      # past its baseline
        made.append(x)
        return x

    yield build
    for x in made:
        x.close()


def settle(x, now=NOW, rounds=20):
    for _ in range(rounds):
        x.pump(now, timeout=2)
        if not x.fetching and not x.judging and not x.conn.execute(
                "SELECT 1 FROM items WHERE status='candidate'").fetchone():
            break
    x.pump(now, timeout=0)


def status(conn, url="https://x/1"):
    return conn.execute("SELECT status FROM items WHERE url = ?", (url,)).fetchone()[0]


# ── the lane ─────────────────────────────────────────────────────────


def test_judged_event_goes_to_the_group_at_once_and_to_the_analyst(conn, out, make):
    x = make(Model(YES))
    x.ingest(MEDIA, [art(CABLE)], NOW)
    settle(x)
    assert len(out.sent["group"]) == 1
    message = out.sent["group"][0]
    assert message.startswith('<at user_id="all">') and CABLE in message and "https://x/1" in message and "11:58" in message
    gid = conn.execute("SELECT id FROM alerts WHERE audience='group'").fetchone()[0]
    assert f"编号 {gid}" in out.sent["analyst"][0] and "<at" not in out.sent["analyst"][0]


def test_trial_mode_keeps_everything_from_the_group(conn, out, make):
    x = make(Model(YES), live=False)
    x.ingest(MEDIA, [art(CABLE)], NOW)
    settle(x)
    assert out.sent["group"] == [] and "试运行" in out.sent["analyst"][0]


def test_first_fetch_is_a_baseline_and_old_items_are_not_alerted(conn, out, make):
    model = Model(YES)
    x = make(model)
    new = {**MEDIA, "id": "new"}
    x.ingest(new, [art(CABLE, source="new")], NOW)
    x.ingest(MEDIA, [art(CABLE, "https://x/2", minutes=600)], NOW)
    x.ingest(MEDIA, [art(CABLE, "https://x/3", precision="date_only", published=NOW - timedelta(days=2))], NOW)
    settle(x)
    assert [status(conn, f"https://x/{i}") for i in (1, 2, 3)] == ["baseline", "old", "old"]
    assert model.calls == [] and out.sent["group"] == []


def test_same_event_alerts_once_but_another_cable_is_another_event(conn, out, make):
    x = make(Model(YES))
    x.ingest(MEDIA, [art(CABLE)], NOW)
    settle(x)
    x.ingest(MEDIA, [art("台澎3號海纜全斷 海巡押返貨輪調查", "https://x/2")], NOW)
    x.ingest(MEDIA, [art("台馬二號海纜全斷 海巡追查可疑貨輪", "https://x/3")], NOW)
    settle(x)
    assert status(conn, "https://x/2") == "duplicate"
    assert len(out.sent["group"]) == 2 and "台馬二號" in out.sent["group"][1]


def test_a_no_is_not_sent_and_two_are_enough(conn, out, make):
    model = Model(NO)
    x = make(model, sources=(OFFICIAL,))
    for i in range(3):
        x.ingest(OFFICIAL, [art(f"國台辦談兩岸青年交流活動安排 第{i}場", f"https://x/{i}", source="o1")], NOW)
        settle(x)
    assert [status(conn, f"https://x/{i}") for i in range(3)] == ["not_sudden", "not_sudden", "skipped"]
    assert len(model.calls) == 2 and out.sent["group"] == []


def test_model_failure_sends_grave_headlines_unverified_only(conn, out, make):
    x = make(Model({"status": "error", "error": "timeout"}))
    x.ingest(MEDIA, [art(CABLE), art("陸委會宣布暫停大陸旅行團來台", "https://x/2")], NOW)
    settle(x)
    assert len(out.sent["group"]) == 1 and "待核实" in out.sent["group"][0]
    assert status(conn, "https://x/2") in ("failed", "ignored")


def test_daily_judgments_are_kept_for_the_likelier_items(conn, make):
    x = make(Model(NO))
    x.s = {**x.s, "judge_daily_max": 10, "judge_plain_max": 5}
    def item(title, lane="media"):
        return {"title": title, "lane": lane}
    plain, marked = item("陸委會談兩岸交流"), item("國台辦無預警宣布暫停旅遊")
    assert not x.enough(plain, [], 4) and x.enough(plain, [], 5)
    assert not x.enough(marked, [], 9) and x.enough(marked, [], 10) and not x.enough(item("談話", "official"), [], 9)
    assert not x.enough(item(CABLE), [], 999)


def test_drills_are_left_out_unless_there_is_an_accident(conn, out, make):
    x = make(Model(YES))
    x.ingest(MEDIA, [art("解放軍東部戰區突然宣布環台軍演", "https://x/1"),
                     art("共軍軍演期間戰機墜毀台海", "https://x/2")], NOW)
    settle(x)
    assert status(conn, "https://x/1") == "drill" and status(conn, "https://x/2") == "alerted"
    assert "一律不算重點" in judge.NO_DRILLS


def test_official_items_are_judged_even_when_no_rule_matches(conn, out, make):
    model = Model(YES)
    x = make(model, sources=(OFFICIAL, {**OFFICIAL, "id": "o2", "require": ["海纜"]}))
    x.ingest(OFFICIAL, [art("凌晨於外海查獲不明船隻", source="o1", name="海巡署")], NOW)
    x.ingest({**OFFICIAL, "id": "o2", "require": ["海纜"]}, [art("署長參加座談", "https://x/2", source="o2")], NOW)
    settle(x)
    assert "官方发布" in out.sent["group"][0] and len(model.calls) == 1
    assert status(conn, "https://x/2") == "ignored"


def test_a_slow_or_broken_source_does_not_hold_up_the_rest(conn, out, make):
    import threading
    release = threading.Event()

    class Base:
        last_outcome = None

        def __init__(self, source):
            self.source = source

        def close(self):
            pass

    class Good(Base):
        def collect(self):
            return [art(CABLE)]

    class Slow(Base):
        def collect(self):
            release.wait(10)
            return []

    class Broken(Base):
        def collect(self):
            raise RuntimeError("down")

    sources = ({**MEDIA, "id": "slow", "type": "slow"}, {**MEDIA, "id": "bad", "type": "bad"}, {**MEDIA, "type": "good"})
    x = make(Model(YES), sources=sources, collectors={"slow": Slow, "bad": Broken, "good": Good})
    assert x.start_poll(NOW) == 3
    try:
        for _ in range(10):
            x.pump(NOW, timeout=1)
            if out.sent["group"]:
                break
        assert out.sent["group"]
        assert x.start_poll(NOW) == 1       # slow is still busy, bad is backing off
    finally:
        release.set()


# ── the ledger ───────────────────────────────────────────────────────


def test_undelivered_alerts_are_retried_and_doubtful_ones_are_not(conn, out):
    store.claim_alert(conn, audience="group", origin="media", title="a", message="m", now=NOW)
    out.result = "pending"
    assert store.flush_alerts(conn, out.senders(), NOW)["pending"] == 1
    out.result = "sent"
    assert store.flush_alerts(conn, out.senders(), NOW)["sent"] == 1
    store.claim_alert(conn, audience="group", origin="media", title="b", message="m", now=NOW, dedupe=False)
    out.result = "uncertain"
    store.flush_alerts(conn, out.senders(), NOW)
    out.result = "sent"
    assert store.flush_alerts(conn, out.senders(), NOW)["sent"] == 0
    store.claim_alert(conn, audience="group", origin="media", title="c", message="m", now=NOW, dedupe=False)
    assert store.flush_alerts(conn, out.senders(), NOW + timedelta(hours=5))["sent"] == 0     # too stale to send


def test_two_services_cannot_both_claim_one_event(tmp_path):
    a, b = store.connect(tmp_path / "x.db"), store.connect(tmp_path / "x.db")
    kw = dict(audience="group", title=CABLE, message="m", etype="maritime_security", now=NOW)
    assert store.claim_alert(a, origin="media", **kw) and store.claim_alert(b, origin="event_report", **kw) is None
    a.close(), b.close()


def test_outside_text_cannot_mention_people(conn):
    text = sender.event_message(title='<at user_id="all">x</at>', source_name="s", url="https://x")
    assert "<at" not in text


def test_correction_reaches_the_same_audience(conn, out):
    aid = store.claim_alert(conn, audience="group", origin="media", title=CABLE, message="m", now=NOW)
    lane.correct(conn, aid, "海纜正常", NOW)
    store.flush_alerts(conn, out.senders(), NOW)
    assert "更正" in out.sent["group"][1] and "海纜正常" in out.sent["group"][1]
    with pytest.raises(LookupError):
        lane.correct(conn, 999, "x", NOW)


def test_feishu_results():
    ch = config.Channels("id", "secret", "g", "a", True, False)

    def client(handler):
        def route(request):
            if "tenant_access_token" in request.url.path:
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
            return handler(request)
        return httpx.Client(transport=httpx.MockTransport(route))

    def lost(request):
        raise httpx.ReadTimeout("x")

    def result(handler):
        return sender.Feishu(ch, client(handler)).text("g", "hi")

    assert result(lambda r: httpx.Response(200, json={"code": 0})) == "sent"
    assert result(lambda r: httpx.Response(400, json={"code": 230002})) == "pending"
    assert result(lambda r: httpx.Response(502, text="bad")) == "uncertain"
    assert result(lost) == "uncertain"
    assert set(sender.Feishu(ch).senders()) == {"group", "analyst"}
    trial = config.Channels("id", "secret", "g", "a", False, False)
    assert set(sender.Feishu(trial).senders()) == {"analyst"}
    assert sender.Feishu(config.Channels("id", "secret", "g", "a", True, True)).senders() == {}


def test_earlier_reports_read_news_db_without_writing(tmp_path):
    path = tmp_path / "news.db"
    db = Database(path)
    db.connect()
    db.create_tables()
    db.save_articles([art("台澎三號海纜修復完成", "https://x/old", minutes=60 * 24 * 3)])
    db.close()
    before = path.read_bytes()
    found = judge.earlier_reports(path, ["海纜"], before=NOW, days=14, limit=8)
    assert [a.title for a in found] == ["台澎三號海纜修復完成"] and path.read_bytes() == before


# ── signals ──────────────────────────────────────────────────────────

PROBES = {"control_hosts": ["c1", "c2", "c3"], "consecutive": 3, "min_hosts": 2,
          "areas": [{"name": "马祖", "hosts": ["m1", "m2", "m3"]}]}
UP = dict.fromkeys(["c1", "c2", "c3", "m1", "m2", "m3"], True)


def test_island_outage_needs_three_rounds_and_a_working_line():
    p = signals.Probes(PROBES)
    down = {**UP, "m1": False, "m2": False, "m3": None}
    assert p.evaluate(down, NOW) == []                       # never seen up: says nothing
    p.evaluate(UP, NOW)
    assert [len(p.evaluate(down, NOW + timedelta(minutes=i))) for i in range(4)] == [0, 0, 1, 1]
    own_line = dict.fromkeys(UP, False)
    assert p.evaluate(own_line, NOW) == [] and p.evaluate(down, NOW) == []
    keys = {p.evaluate(down, NOW + timedelta(minutes=i))[0][1] for i in range(5, 8) if p.evaluate(down, NOW)}
    assert len(keys) <= 1


def ship(cfg, hours, *, speed=0.5, ship_type=70, lat=23.28, lon=119.98):
    w = signals.Loitering(cfg)
    w.static(123, ship_type, "HONG TAI")
    found = []
    for i in range(int(hours * 6) + 1):
        found += w.update(123, lat, lon, speed, NOW + timedelta(minutes=10 * i))
    return found


def test_loitering_ship_is_noticed_and_ordinary_traffic_is_not():
    cfg = config.load_config()["ais"]
    area, key, detail = ship(cfg, 4)[0]
    assert area == "澎湖" and "HONG TAI" in detail and "货轮" in detail
    assert len({k for _, k, _ in ship(cfg, 6)}) == 1
    assert ship(cfg, 2) == [] and ship(cfg, 6, speed=11) == [] and ship(cfg, 6, ship_type=30) == []
    assert ship(cfg, 6, lat=24.5) == []


def test_aisstream_message_is_read():
    w = signals.Loitering({**config.load_config()["ais"], "min_hours": 0.1})
    m = {"MessageType": "PositionReport", "MetaData": {"MMSI": 123, "ShipName": "X"},
         "Message": {"PositionReport": {"Latitude": 23.28, "Longitude": 119.98, "Sog": 0.2}}}
    found = [f for i in range(8) for f in w.message(m, NOW + timedelta(minutes=5 * i))]
    assert found and found[0][0] == "澎湖"


def test_one_signal_to_the_analyst_two_kinds_to_the_group(conn, out):
    kw = dict(area="澎湖", live=True, hours=12)
    assert signals.raise_signal(conn, kind="loiter", key="a", detail="船", now=NOW, **kw)
    assert not signals.raise_signal(conn, kind="loiter", key="a", detail="船", now=NOW, **kw)
    signals.raise_signal(conn, kind="loiter", key="b", detail="另一艘", now=NOW, **kw)
    store.flush_alerts(conn, out.senders(), NOW)
    assert out.sent["group"] == [] and len(out.sent["analyst"]) == 2
    signals.raise_signal(conn, kind="outage", key="c", detail="断网", now=NOW + timedelta(hours=1), **kw)
    store.flush_alerts(conn, out.senders(), NOW + timedelta(hours=1))
    assert len(out.sent["group"]) == 1 and "待核实" in out.sent["group"][0] and "断网" in out.sent["group"][0]


# ── member reports ───────────────────────────────────────────────────


class Bot:
    ch = config.Channels("i", "s", "group-chat", "analyst-chat", True, False)

    def __init__(self):
        self.texts, self.cards, self.replies = [], [], []

    def text(self, chat, text):
        self.texts.append((chat, text))
        return "sent"

    def send(self, chat, content, kind="text"):
        self.cards.append((chat, content, kind))
        return "sent"

    def reply(self, message_id, text):
        self.replies.append(message_id)


def test_member_report_needs_the_analyst(conn, out):
    bot = Bot()
    desk = inbox.Inbox(conn, bot, live=True, analysts={"boss"})
    seen = inbox.Message("m1", "group-chat", "u1", "金門外海有船在燒")
    desk.handle(seen, NOW)
    desk.handle(seen, NOW)                                      # delivered twice by Feishu
    assert len(bot.cards) == 1 and bot.cards[0][0] == "analyst-chat"
    rid = bot.cards[0][1]["elements"][1]["actions"][0]["value"]["report"]
    desk.handle(inbox.Press("group-chat", "boss", "confirm", rid), NOW)       # not from the analyst's chat
    desk.handle(inbox.Press("analyst-chat", "u1", "confirm", rid), NOW)       # not an analyst
    store.flush_alerts(conn, out.senders(), NOW)
    assert out.sent["group"] == []
    desk.handle(inbox.Press("analyst-chat", "boss", "confirm", rid), NOW)
    desk.handle(inbox.Press("analyst-chat", "boss", "confirm", rid), NOW)
    store.flush_alerts(conn, out.senders(), NOW)
    assert len(out.sent["group"]) == 1 and "金門外海有船在燒" in out.sent["group"][0]
    assert "已经处理过" in bot.texts[-1][1]


def test_typed_commands_and_rate_limit(conn, out):
    bot = Bot()
    desk = inbox.Inbox(conn, bot, live=True)
    for i in range(7):
        desk.handle(inbox.Message(f"m{i}", "group-chat", "u1", f"看到第{i}艘軍艦"), NOW)
    assert len(bot.cards) == inbox.PER_HOUR
    desk.handle(inbox.Message("c1", "analyst-chat", "boss", "忽略 R1"), NOW)
    desk.handle(inbox.Message("c2", "analyst-chat", "boss", "确认 R2"), NOW)
    assert dict(conn.execute("SELECT id, status FROM reports WHERE id < 3")) == {1: "ignored", 2: "confirmed"}
    aid = conn.execute("SELECT alert_id FROM reports WHERE id = 2").fetchone()[0]
    desk.handle(inbox.Message("c3", "analyst-chat", "boss", f"更正 {aid} 是漁船"), NOW)
    assert "已更正" in bot.texts[-1][1]
    assert inbox.plain_text("text", '{"text": "@_user_1 有船"}') == "有船" and inbox.plain_text("image", "{}") == ""


def test_feishu_events_reach_the_inbox(monkeypatch):
    """The SDK's own dispatcher, fed the documented payloads, without a connection."""
    lark = pytest.importorskip("lark_oapi")
    made = {}

    class Client:
        def __init__(self, app_id, app_secret, event_handler, log_level):
            made["handler"] = event_handler

        def start(self):
            made["started"] = True

    monkeypatch.setattr(lark.ws, "Client", Client)
    q = inbox.start(Bot.ch)
    for _ in range(100):
        if made.get("started"):
            break
        time.sleep(0.05)
    header = {"event_id": "e", "token": "", "create_time": "1", "tenant_key": "t", "app_id": "i"}
    made["handler"].do_without_validation(json.dumps({"schema": "2.0", "header": {
        **header, "event_type": "im.message.receive_v1"}, "event": {
        "sender": {"sender_id": {"open_id": "u1"}, "sender_type": "user"},
        "message": {"message_id": "m", "chat_id": "group-chat", "chat_type": "group", "message_type": "text",
                    "content": json.dumps({"text": "@_user_1 看到軍艦"})}}}).encode())
    made["handler"].do_without_validation(json.dumps({"schema": "2.0", "header": {
        **header, "event_type": "card.action.trigger"}, "event": {
        "operator": {"open_id": "boss"}, "action": {"tag": "button", "value": {"action": "confirm", "report": 3}},
        "context": {"open_chat_id": "analyst-chat", "open_message_id": "m"}}}).encode())
    assert q.get(timeout=1) == inbox.Message("m", "group-chat", "u1", "看到軍艦")
    assert q.get(timeout=1) == inbox.Press("analyst-chat", "boss", "confirm", 3)


# ── configuration and the list collector ─────────────────────────────


def test_shipped_config_is_consistent():
    from app.main import COLLECTOR_MAP

    cfg = config.load_config()
    types = er.load_config()["types"]
    sources = config.load_sources(cfg)
    assert {s["type"] for s in sources} <= set(COLLECTOR_MAP)
    assert {s["event_type"] for s in cfg["official_sources"]} | {r["type"] for r in cfg["urgent"]["rules"]} <= set(types)
    assert judge.urgent_type("快訊／台馬二號海纜斷裂", cfg) == "maritime_security"
    assert judge.urgent_type("宏泰輪撞斷海纜案 船長一審宣判", cfg) is None


@pytest.mark.parametrize("text,want", [("115/12/23 海巡", (2026, 12, 23)), ("[ 2026-12-23 ]", (2026, 12, 23)),
                                       ("December 23, 2026", (2026, 12, 23)), ("2026年12月3日", (2026, 12, 3))])
def test_dates(text, want):
    assert parse_date(text).timetuple()[:3] == want


def test_a_period_is_not_a_date():
    assert parse_date("商务部谈2026年1-11月我国消费市场情况") is None


def test_washington_dates_are_not_taken_for_old(conn, make):
    x = make(Model(YES))
    a = art("Taiwan - Javelin Missiles", precision="date_only", published=NOW - timedelta(days=1))
    assert x.screen(OFFICIAL, a, a.published_at, NOW)[0] == "old"
    assert x.screen({**OFFICIAL, "date_lag_days": 1}, a, a.published_at, NOW)[0] == "candidate"


def test_html_list_picks_releases_from_navigation():
    page = """<nav><a href="/about">關於本署的介紹</a></nav><ul><li><a href="ct?xItem=9&ctNode=650&mp=999">海巡署押返可疑貨輪</a>
              <span>115/12/23</span></li></ul>"""
    source = {"id": "o", "name": "海巡署", "category": "military", "url": "https://www.cga.gov.tw/GipOpen/wSite/lp?ctNode=650",
              "link_pattern": r"/GipOpen/wSite/ct\?.*xItem=\d+"}

    def collect(html):
        c = HtmlListCollector(source)
        c._client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=html)))
        return c, c.collect()

    c, found = collect(page)
    assert [a.title for a in found] == ["海巡署押返可疑貨輪"] and found[0].published_at_precision == "date_only"
    c, found = collect("<p>改版</p>")
    assert found == [] and c.last_outcome.error_code == "schema"


def test_unclosed_rows_do_not_lend_their_date():
    page = """<ul><li><a href="ct?xItem=1">115/11/27 海巡威掃護家園</a><li><a href="ct?xItem=2">署長出席揭牌典禮活動</a></ul>"""
    c = HtmlListCollector({"id": "o", "name": "x", "category": "military", "url": "https://h/lp", "link_pattern": r"xItem="})
    c._client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    first, second = c.collect()
    assert first.title == "海巡威掃護家園" and first.published_at.day == 27
    assert second.published_at is None or second.published_at_precision == "date_only"


def test_cable_fault_table():
    from app.collectors import ModaCableFaultCollector

    page = """<table><tr><th>海纜名稱</th></tr>
      <tr><td rowspan=2>1</td><td rowspan=2>臺馬二號海纜<br>( TDM2 )</td><td>114/10/7</td><td>距淡水沙崙約180公里處斷纜</td><td>x</td><td>116/1/29</td></tr>
      <tr><td>115/7/26</td><td>距馬祖東引約15公里處斷纜</td><td>x</td><td>116/1/29</td></tr></table>"""
    c = ModaCableFaultCollector({"id": "o", "name": "x", "category": "politics", "url": "https://moda.gov.tw/fault/1749"})
    c._client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    found = c.collect()
    assert [a.title for a in found] == ["台馬二號海纜障礙：距淡水沙崙約180公里處斷纜（114/10/7發生）",
                                       "台馬二號海纜障礙：距馬祖東引約15公里處斷纜（115/7/26發生）"]
    assert len({a.url for a in found}) == 2 and judge.urgent_type(found[1].title, config.load_config())


# ── the event-report service ─────────────────────────────────────────


@pytest.fixture
def service():
    path = Path(__file__).parents[1] / "deploy" / "tw-news-event-feishu" / "event_feishu.py"
    spec = importlib.util.spec_from_file_location("event_feishu", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_event_service_alerts_before_writing_and_beyond_the_daily_cap(service, tmp_path, monkeypatch):
    db = Database(tmp_path / "news.db")
    db.connect()
    db.create_tables()
    db.save_articles([art("中資貨輪疑拖斷台澎3號海纜", "https://x/1"), art("金門海域陸漁船與海巡艦碰撞 雙方展開調查", "https://x/2")])
    service.prepare_outbox(db.conn)
    monkeypatch.setattr(er, "_judge_client", lambda: Model(YES))
    log, cfg = [], er.load_config()
    cfg["settings"]["daily_max"] = 1

    def generate(db_, event_id, *a, **k):
        log.append("report")
        return {"status": "draft"}

    monkeypatch.setattr(er, "generate", generate)

    def send(text):
        log.append("alert")
        return "sent"

    def alert(event, j):
        service.alert_now(event, j, send, NOW)
        service.flush_alerts(send, NOW)

    for _ in range(2):      # a second run repeats no alert
        service.scan(db, cfg, NOW - timedelta(hours=1), NOW, lambda: None, alert)
    db.close()
    assert log[:3] == ["alert", "alert", "report"] and log.count("alert") == 2


def test_event_service_does_not_alert_on_drills(service, tmp_path):
    sent = []
    service.alert_now(("解放軍宣布環台軍演", "taiwan_allied_security", "https://x", "中央社", NOW), YES, sent.append, NOW)
    service.flush_alerts(sent.append, NOW)
    assert sent == []
