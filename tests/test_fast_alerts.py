"""Fast alerts: screening, judging, one alert per event, timing of the event service."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import event_reports as er
from app.database import Database
from app.fast_alerts import config, judge, lane, sender, store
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
    x = make(model)
    for i in range(3):
        x.ingest(MEDIA, [art(f"陸委會宣布暫停大陸旅行團來台 第{i}則", f"https://x/{i}")], NOW)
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
    plain, marked, grave = ({"title": t} for t in ("陸委會談兩岸交流", "國台辦無預警宣布暫停旅遊", CABLE))
    assert not x.enough(plain, [], 4) and x.enough(plain, [], 5)
    assert not x.enough(marked, [], 9) and x.enough(marked, [], 10)
    assert not x.enough(grave, [], 999)


def test_drills_are_left_out_unless_there_is_an_accident(conn, out, make):
    x = make(Model(YES))
    x.ingest(MEDIA, [art("解放軍東部戰區突然宣布環台軍演", "https://x/1"),
                     art("共軍軍演期間戰機墜毀台海", "https://x/2")], NOW)
    settle(x)
    assert status(conn, "https://x/1") == "drill" and status(conn, "https://x/2") == "alerted"
    assert "一律不算重點" in judge.NO_DRILLS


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


# ── configuration ─────────────────────────────


def test_shipped_config_is_consistent():
    from app.main import COLLECTOR_MAP

    cfg = config.load_config()
    types = er.load_config()["types"]
    sources = config.load_sources(cfg)
    assert {s["type"] for s in sources} <= set(COLLECTOR_MAP) and not any(s.get("official") for s in sources)
    assert {r["type"] for r in cfg["urgent"]["rules"]} <= set(types)
    assert judge.urgent_type("快訊／台馬二號海纜斷裂", cfg) == "maritime_security"
    assert judge.urgent_type("宏泰輪撞斷海纜案 船長一審宣判", cfg) is None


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
