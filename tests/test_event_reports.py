"""Event reports: detection, grouping, settling, writing checks, approval and delivery."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import event_reports as er
from app.database import Database
from app.models import Article
from app.notifier import RecordingNotifier
from app.programs import delivery as dl

T0 = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)   # 10:00 Taipei


def art(url, title, when, *, category="politics", summary="", source="中央社"):
    return Article(source_id="s", source_name=source, category=category, title=title, url=url,
                   published_at=when, fetched_at=when, position=1, summary=summary)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "n.db")
    d.connect()
    d.save_articles([
        art("https://x/old", "美國宣布對台軍售 F-16V戰機", T0 - timedelta(days=40)),
        art("https://x/1", "美國國務院宣布對台軍售 涉及防空飛彈", T0, summary="總額約20億美元，含3套系統。"),
        art("https://x/2", "美方宣布新一輪對台軍售 國防部感謝", T0 + timedelta(minutes=20)),
        art("https://x/3", "金門海域陸漁船與海巡艦碰撞 雙方展開調查", T0 + timedelta(minutes=5)),
        art("https://x/4", "台北股市收盤上漲", T0),
    ])
    d.save_article_texts({"https://x/1": "美國國務院11月30日批准對台出售防空飛彈，總額約20億美元，國會有30天審查期。"},
                         extractor="t", fetched_at=T0)
    yield d
    d.close()


class Writer:
    model = "strong"

    def __init__(self, **over):
        self.calls = []
        self.over = over

    def analyze(self, system, user):
        self.calls.append(json.loads(user))
        out = {"status": "success", "type": "taiwan_allied_security",
               "title": "美方批准對台防空飛彈軍售，進入國會審查",
               "summary": "美國國務院批准約20億美元對台軍售〔1〕。",
               "change": "美國國務院批准對台出售防空飛彈，總額約20億美元〔1〕。國防部表示感謝〔2〕。",
               "background": "此前美方曾宣布出售F-16V戰機〔3〕。",
               "impact": "對台防空能力有直接補強。",
               "basis": "依軍售程序，國會有30個日曆日審查期。",
               "next": "下一步是正式要約與簽約，日期待公告。",
               "timeline": [{"date": "11月30日", "kind": "發佈", "text": "國務院批准軍售", "refs": [1]}]}
        out.update(self.over)
        return out


class Judge:
    """The fast model's suddenness judgment; answers are used in turn, the last one repeats."""
    model = "fast"

    def __init__(self, *answers, **over):
        self.calls = []
        self.answers = list(answers)
        self.over = over

    def analyze(self, system, user):
        assert "突发" in system
        self.calls.append(json.loads(user))
        out = {"status": "success", "sudden": "是", "significant": "是", "kind": "未經預告的決定或宣布",
               "reason": "美方事前未預告即宣布對台軍售"}
        if self.answers:
            out.update(self.answers.pop(0) if len(self.answers) > 1 else self.answers[0])
        out.update(self.over)
        return out


@pytest.fixture(autouse=True)
def judge(monkeypatch):
    j = Judge()
    monkeypatch.setattr(er, "_judge_client", lambda: j)
    return j


def test_detects_configured_types_and_skips_others(db):
    cfg = er.load_config()
    found = {c.url: c for c in er.recent_candidates(db, cfg, T0 + timedelta(hours=1))}
    assert found["https://x/1"].type == "taiwan_allied_security"
    assert found["https://x/3"].type == "maritime_security"
    assert "https://x/4" not in found                     # local_election_moves has no reporting points
    assert "https://x/old" not in found                   # outside the scan window


def test_same_event_reports_are_grouped(db):
    cfg = er.load_config()
    now = T0 + timedelta(hours=1)
    out = er.assign(db.conn, er.recent_candidates(db, cfg, now), cfg, now)
    assert out == {"opened": 2, "joined": 1}
    rows = dict(db.conn.execute("SELECT url, event_id FROM event_report_articles"))
    assert rows["https://x/1"] == rows["https://x/2"] != rows["https://x/3"]
    assert er.assign(db.conn, er.recent_candidates(db, cfg, now), cfg, now) == {"opened": 0, "joined": 0}


def test_waits_for_the_event_to_settle_then_writes_within_daily_cap(db, monkeypatch):
    monkeypatch.setenv("EVENT_REPORTS_DAILY_MAX", "1")
    cfg = er.load_config()
    w = Writer()
    out = er.run(db, now=T0 + timedelta(minutes=30), client=w, cfg=cfg)
    assert out["written"] == [] and w.calls == []          # first report is only 30 minutes old
    out = er.run(db, now=T0 + timedelta(minutes=70), client=w, cfg=cfg)
    assert len(out["written"]) == 1 and out["due"] == 2    # cap of one a day; the critical arms sale first
    sent = w.calls[0]
    assert sent["event_type"]["code"] == "11" and sent["event_type"]["points"]
    roles = [(s["n"], s["role"], s["title"]) for s in sent["sources"]]
    assert roles[0][1] == "本次報導" and {r[2] for r in roles if r[1] == "本次報導"} == {
        "美國國務院宣布對台軍售 涉及防空飛彈", "美方宣布新一輪對台軍售 國防部感謝"}
    assert er.run(db, now=T0 + timedelta(minutes=100), client=w, cfg=cfg)["written"] == []
    assert json.loads((er.Path(out["written"][0]["folder"]) / "meta.json").read_text(encoding="utf-8"))["urls"] == [
        "https://x/1", "https://x/2"]                      # in time order
    # unwritten events expire instead of piling up
    out = er.run(db, now=T0 + timedelta(hours=30), client=w, cfg=cfg)
    assert out["expired"] == 1


def background(monkeypatch, db):
    """Source 3 is the earlier F-16V report."""
    monkeypatch.setattr(er, "related", lambda *a, **k: [db.get_articles_by_urls(["https://x/old"])["https://x/old"]])


def _write_one(db, writer, now=None):
    """Write the day's one report: the critical arms sale (the collision is only important)."""
    cfg = er.load_config()
    cfg["settings"]["daily_max"] = 1
    now = now or T0 + timedelta(minutes=70)
    out = er.run(db, now=now, client=writer, cfg=cfg)
    return out["written"][0]


def test_report_renders_parts_timeline_and_notes(db, monkeypatch):
    background(monkeypatch, db)
    res = _write_one(db, Writer())
    assert res["status"] == "draft" and res["flagged"] == 0
    text = (er.Path(res["folder"]) / "draft.md").read_text(encoding="utf-8")
    for heading in ("## 一、事件經過", "## 二、來龍去脈", "## 三、各方反應與直接影響", "## 四、研判依據", "## 五、後續節點與待核事項",
                    "## 時間記錄", "注釋："):
        assert heading in text
    assert "> 狀態：草稿" in text and "11 臺美及區域安全" in text
    assert "> 突發判定：未經預告的決定或宣布：美方事前未預告即宣布對台軍售；首報前14天內" in text
    assert "〔1〕中央社《美國國務院宣布對台軍售 涉及防空飛彈》" in text
    assert "⚠" not in text
    assert "字數提示" in text                                 # the fake report is far below 900 characters


def test_checks_flag_unsupported_numbers_missing_citations_and_jargon(db, monkeypatch):
    background(monkeypatch, db)
    w = Writer(change="美方批准軍售，總額約45億美元〔1〕。", background="此事源於長期政策〔9〕。",
               impact="依 P3-Q2 判斷影響有限。", timeline=[{"date": "12月9日", "kind": "發生", "text": "簽約", "refs": [1]}])
    res = _write_one(db, w)
    text = (er.Path(res["folder"]) / "draft.md").read_text(encoding="utf-8")
    assert "數字未見於所引材料：45" in text
    assert "引用了不存在的材料：〔9〕" in text and "〔?9〕" in text
    assert "內部術語：P3-Q2" in text
    assert "時間記錄「12月9日」的數字未見於所引材料：9" in text
    with pytest.raises(RuntimeError):
        er.decide(db.conn, res["event_id"], "approved", "analyst")


def test_numbers_from_the_type_guidance_are_allowed(db, monkeypatch):
    background(monkeypatch, db)
    res = _write_one(db, Writer(next="國會收到正式通知後有30個日曆日的審查期，簽約日期待公告。"))
    assert res["flagged"] == 0


def test_model_may_pick_another_matched_type_only(db, monkeypatch):
    background(monkeypatch, db)
    res = _write_one(db, Writer(type="judicial_political_cases"))
    meta = json.loads((er.Path(res["folder"]) / "meta.json").read_text(encoding="utf-8"))
    assert meta["type"] == "taiwan_allied_security"


def test_model_error_is_retried_later(db):
    cfg = er.load_config()
    bad = type("C", (), {"model": "m", "analyze": lambda self, s, u: {"status": "error", "error": "timeout"}})()
    out = er.run(db, now=T0 + timedelta(minutes=70), client=bad, cfg=cfg)
    assert {r["status"] for r in out["written"]} == {"error"}
    assert db.conn.execute("SELECT COUNT(*) FROM event_reports WHERE status = 'pending'").fetchone()[0] == 2
    assert len(er.run(db, now=T0 + timedelta(minutes=100), client=Writer(), cfg=cfg)["written"]) == 2


def test_approval_and_delivery_only_when_event_kind_is_on(db, monkeypatch):
    background(monkeypatch, db)
    res = _write_one(db, Writer())
    monkeypatch.setenv("PROGRAM_DELIVERY_ENABLED", "true")
    monkeypatch.delenv("DISABLE_FEISHU_SEND", raising=False)
    rec = RecordingNotifier()
    monkeypatch.delenv("PROGRAM_DELIVERY_KINDS", raising=False)
    er.decide(db.conn, res["event_id"], "approved", "analyst")
    assert dl.run(db, now=T0 + timedelta(hours=2), notifier=rec)["sent"] == []   # default: weekly only
    monkeypatch.setenv("PROGRAM_DELIVERY_KINDS", "weekly,event")
    out = dl.run(db, now=T0 + timedelta(hours=2), notifier=rec)
    assert out["sent"] == [f"event:{res['event_id']}"]
    msg = rec.messages[0]
    assert msg.startswith("【台海戰略研判】事件報告（已經分析員核准）") and "狀態" not in msg and "突發判定" not in msg and "事件經過" in msg
    assert dl.run(db, now=T0 + timedelta(hours=3), notifier=rec)["sent"] == []


def test_drafts_are_never_sent(db, monkeypatch):
    background(monkeypatch, db)
    _write_one(db, Writer())
    monkeypatch.setenv("PROGRAM_DELIVERY_ENABLED", "true")
    monkeypatch.setenv("PROGRAM_DELIVERY_KINDS", "event")
    assert dl.run(db, now=T0 + timedelta(hours=2), notifier=RecordingNotifier())["sent"] == []


def test_off_by_default_and_never_raises(db, monkeypatch):
    assert er.run_safe(db) == {}
    monkeypatch.setenv("EVENT_REPORTS_ENABLED", "true")
    monkeypatch.setattr(er, "run", lambda *a, **k: 1 / 0)
    assert er.run_safe(db)["status"] == "error"


def test_background_search_finds_earlier_reports(db):
    old = er.related(db, ["對台軍售"], before=T0, days=180, exclude={"https://x/1"}, limit=5)
    assert [a.url for a in old] == ["https://x/old"]


def test_previous_reports_feed_the_next_node(db, monkeypatch):
    background(monkeypatch, db)
    _write_one(db, Writer())
    later = T0 + timedelta(days=5)
    db.save_articles([art("https://x/9", "美方再度宣布對台軍售 防空飛彈", later)])
    w = Writer()
    _write_one(db, w, now=later + timedelta(minutes=70))
    prev = w.calls[-1]["previous_reports"]
    assert prev and prev[0]["title"] == "美方批准對台防空飛彈軍售，進入國會審查"


# ── suddenness (2026-12-03: a report needs a sudden event, judged by the model, not by words or outlet counts) ──


def _event_of(db, url):
    return db.conn.execute("SELECT event_id FROM event_report_articles WHERE url = ?", (url,)).fetchone()[0]


def test_scheduled_or_analysis_reports_are_not_sudden(db):
    cfg = er.load_config()
    a = art("u", "學者分析：川習會後美對台軍售恐延宕", T0)
    assert er.signals(a, cfg, ["taiwan_allied_security"]) == {"sudden": [], "outcome": [], "scheduled": ["分析", "學者"]}
    a = art("u", "含4080套PGK精準導引套件 M109A7自走砲2030年交付台灣", T0)
    assert er.signals(a, cfg, ["taiwan_allied_security"])["sudden"] == []
    a = art("u", "柯文哲案二審宣判 法院改判", T0)
    sig = er.signals(a, cfg, ["judicial_political_cases"])
    assert sig["scheduled"] == ["宣判"] and sig["outcome"] == ["改判"]
    a = art("u", "北檢搜索約談 前市長涉貪案聲押", T0)
    assert er.signals(a, cfg, ["judicial_political_cases"])["sudden"] == ["搜索", "約談", "聲押"]


def test_judged_not_sudden_is_decided_once_and_never_written(db):
    db.save_articles([art("https://x/5", "學者分析：川習會後美對台軍售恐延宕", T0 + timedelta(days=2), source="聯合新聞網"),
                      art("https://x/6", "學者分析：美對台軍售延宕 國防部回應", T0 + timedelta(days=2, minutes=5),
                          source="自由時報")])
    cfg = er.load_config()
    w = Writer()
    j = Judge(sudden="否", kind="評論分析", reason="學者評論軍售前景，不是新發生的事")
    later = T0 + timedelta(days=2)
    out = er.run(db, now=later + timedelta(minutes=70), client=w, judge=j, cfg=cfg)
    assert out["written"] == [] and w.calls == [] and out["not_sudden"] == 1
    status, why = db.conn.execute("SELECT status, sudden FROM event_reports WHERE event_id = ?",
                                  (_event_of(db, "https://x/5"),)).fetchone()
    assert status == "not_sudden" and "非突發｜評論分析：學者評論軍售前景" in why
    sent = j.calls[0]
    assert [r["title"] for r in sent["reports"]] == ["學者分析：川習會後美對台軍售恐延宕", "學者分析：美對台軍售延宕 國防部回應"]
    assert sent["signals"]["scheduled_words"] == ["分析", "學者"] and sent["event_type"]["focus"]
    er.run(db, now=later + timedelta(hours=3), client=w, judge=j, cfg=cfg)
    assert len(j.calls) == 1


def test_one_outlet_is_enough_when_judged_sudden(db):
    later = T0 + timedelta(days=3)
    db.save_articles([art("https://x/7", "大陸男子駕橡皮艇抵岸淡水河口 海巡署調查", later, source="自由時報")])
    j = Judge(kind="事故與衝突", reason="陸籍人士駕艇抵岸，事前無任何預告")
    out = er.run(db, now=later + timedelta(minutes=70), client=Writer(type="border_penetration"), judge=j,
                 cfg=er.load_config())
    assert len(out["written"]) == 1 and j.calls[0]["signals"]["outlets_in_first_hours"]["count"] == 1


def test_headline_without_sudden_words_still_goes_to_the_judge(db, judge):
    later = T0 + timedelta(days=3)
    db.save_articles([art("https://x/s", "美國務院批准新一批對台軍售案 總額逾10億美元", later, source="中央社")])
    out = er.run(db, now=later + timedelta(minutes=70), client=Writer(), cfg=er.load_config())
    assert judge.calls[0]["signals"]["sudden_words"] == [] and len(out["written"]) == 1


def test_sudden_but_minor_is_not_key(db):
    later = T0 + timedelta(days=3)
    db.save_articles([art("https://x/7", "大陸男子駕橡皮艇抵岸淡水河口 海巡署調查", later, source="自由時報")])
    j = Judge(significant="否", kind="事故與衝突", reason="個案，無擴散影響")
    w = Writer()
    out = er.run(db, now=later + timedelta(minutes=70), client=w, judge=j, cfg=er.load_config())
    assert out["not_key"] == 1 and w.calls == []
    status, why = db.conn.execute("SELECT status, sudden FROM event_reports WHERE event_id = ?",
                                  (_event_of(db, "https://x/7"),)).fetchone()
    assert status == "not_key" and why.startswith('["不屬重點｜事故與衝突')


def test_undecided_is_asked_again_only_when_reports_join(db):
    later = T0 + timedelta(days=3)
    db.save_articles([art("https://x/7", "大陸男子駕橡皮艇抵岸淡水河口 海巡署調查", later, source="自由時報")])
    cfg = er.load_config()
    w = Writer(type="border_penetration")
    j = Judge({"sudden": "待定", "reason": "只有一篇報導"}, {"sudden": "是"})
    assert er.run(db, now=later + timedelta(minutes=70), client=w, judge=j, cfg=cfg)["waiting"] == 1
    assert er.run(db, now=later + timedelta(minutes=90), client=w, judge=j, cfg=cfg)["waiting"] == 1
    assert len(j.calls) == 1                                  # nothing new: not asked again
    db.save_articles([art("https://x/8", "淡水河口驚見陸籍男子駕艇抵岸", later + timedelta(minutes=80), source="聯合新聞網")])
    out = er.run(db, now=later + timedelta(minutes=100), client=w, judge=j, cfg=cfg)
    assert len(j.calls) == 2 and len(j.calls[1]["reports"]) == 2 and len(out["written"]) == 1


def test_undecided_events_expire(db):
    later = T0 + timedelta(days=3)
    db.save_articles([art("https://x/7", "大陸男子駕橡皮艇抵岸淡水河口 海巡署調查", later, source="自由時報")])
    cfg = er.load_config()
    j = Judge(sudden="待定")
    assert er.run(db, now=later + timedelta(minutes=70), client=Writer(), judge=j, cfg=cfg)["waiting"] == 1
    assert er.run(db, now=later + timedelta(hours=25), client=Writer(), judge=j, cfg=cfg)["expired"] == 1


def test_judge_failure_is_retried_then_given_up(db):
    later = T0 + timedelta(days=3)
    db.save_articles([art("https://x/7", "大陸男子駕橡皮艇抵岸淡水河口 海巡署調查", later, source="自由時報")])
    cfg = er.load_config()
    bad = type("J", (), {"model": "m", "analyze": lambda self, s, u: {"status": "error", "error": "timeout"}})()
    w = Writer()
    for minutes in (70, 80, 90, 100):
        er.run(db, now=later + timedelta(minutes=minutes), client=w, judge=bad, cfg=cfg)
    attempts, error = db.conn.execute("SELECT attempts, error FROM event_reports WHERE event_id = ?",
                                      (_event_of(db, "https://x/7"),)).fetchone()
    assert attempts == 3 and error == "突發判定失敗：timeout" and w.calls == []


def test_earlier_announcement_is_shown_to_the_judge(db, judge):
    db.save_articles([art("https://x/p", "美國國務院預計本週宣布對台軍售 防空飛彈", T0 - timedelta(days=3), source="聯合新聞網")])
    er.run(db, now=T0 + timedelta(minutes=70), client=Writer(), cfg=er.load_config())
    sent = next(c for c in judge.calls if "防空飛彈" in c["reports"][0]["title"])
    assert [e["title"] for e in sent["earlier_reports"]] == ["美國國務院預計本週宣布對台軍售 防空飛彈"]   # not the 40-day-old one
    status, why = db.conn.execute("SELECT status, sudden FROM event_reports WHERE event_id = ?",
                                  (_event_of(db, "https://x/1"),)).fetchone()
    assert "首報前14天內同主題報導 1 篇（最近：聯合新聞網《美國國務院預計本週宣布對台軍售 防空飛彈》）" in why


def test_review_replays_a_period_without_touching_the_event_tables(db, judge):
    results = er.review(db, er.load_config(), T0 + timedelta(hours=3), hours=48)
    assert [(r["title"], r["articles"], r["verdict"]) for r in results] == [
        ("美國國務院宣布對台軍售 涉及防空飛彈", 2, "write"), ("金門海域陸漁船與海巡艦碰撞 雙方展開調查", 1, "write")]
    assert sorted(len(c["reports"]) for c in judge.calls) == [1, 2]          # as they stood an hour after the first
    assert db.conn.execute("SELECT name FROM sqlite_master WHERE name = 'event_reports'").fetchone() is None


def test_cli_judge_review_and_generate_gate(tmp_path, capsys, judge):
    path = tmp_path / "cli.db"
    d = Database(path)
    d.connect()
    when = datetime.now(timezone.utc) - timedelta(hours=3)
    d.save_articles([art("https://k/1", "金門海域陸漁船與海巡艦碰撞 雙方展開調查", when, source="自由時報")])
    d.close()
    assert er.main(["review", "--hours", "24", "--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "【寫報告】金門海域陸漁船與海巡艦碰撞" in out and "1 event(s) in the last 24h: 寫報告 1" in out
    judge.over = {"sudden": "否", "kind": "例行事務", "reason": "例行執法"}
    assert er.main(["judge", "--url", "https://k/1", "--db", str(path)]) == 0
    assert "突發判定：非突發｜例行事務：例行執法" in capsys.readouterr().out
    assert er.main(["generate", "--url", "https://k/1", "--db", str(path)]) == 1
    assert "!! not written" in capsys.readouterr().out


# ── the sudden-event rule, on a real case: Hong Tai 58 cuts the Taiwan–Penghu No. 3 cable (Feb 2025) ──

CABLE = [("台澎3號海纜凌晨通報全斷 滯留現場多哥籍權宜輪遭押返安平港", "公視新聞網", 0),
         ("中資貨輪疑拖斷台澎3號海纜 台押回偵辦", "大紀元", 3),
         ("中資貨輪涉拖斷台澎3號海纜遭押返 船名一變再變", "中央廣播電臺", 5),
         ("涉扯斷台澎3號海底電纜 中權宜輪宏泰號船長遭聲押", "公視新聞網", 30),
         ("拖斷海纜…宏泰輪船長聲押 陸：常見事故", "聯合新聞網", 44),
         ("中國船長涉毀海纜遭聲押 卓榮泰：必要司法管制權", "中央社", 50),
         ("快訊／拖斷台澎電纜！中資貨輪船長遭羈押禁見", "ETtoday", 54)]


def test_real_cable_cut_is_found_and_grouped(tmp_path):
    d = Database(tmp_path / "c.db")
    d.connect()
    t0 = datetime(2025, 2, 25, 1, 0, tzinfo=timezone.utc)
    d.save_articles([art(f"https://c/{i}", t, t0 + timedelta(hours=h), source=src) for i, (t, src, h) in enumerate(CABLE)]
                    + [art("https://c/x", "大陸漁船越界 海巡驅離", t0 + timedelta(hours=10), source="聯合新聞網")])
    cfg = er.load_config()
    for i, (title, _, _) in enumerate(CABLE):    # the importance rules miss most of these (海纜/拖斷 vs 海底光纜/割斷)
        c = er.classify(d.get_articles_by_urls([f"https://c/{i}"])[f"https://c/{i}"], cfg, er._rules())
        assert c is not None and c.type == "maritime_security", title
    for h in (2, 12, 40, 60):
        now = t0 + timedelta(hours=h)
        er.assign(d.conn, er.recent_candidates(d, cfg, now), cfg, now)
    events = dict(d.conn.execute("SELECT event_id, COUNT(*) FROM event_report_articles GROUP BY event_id"))
    cable = _event_of(d, "https://c/0")
    assert events[cable] == len(CABLE)                       # follow-ups (聲押, 卓榮泰, 國台辦) join the event
    assert _event_of(d, "https://c/x") != cable              # a routine expulsion is another event
    ev = er.evidence(d, cable, cfg, until=t0 + timedelta(hours=1))  # what the judge reads an hour in
    assert [a.url for a in ev["members"]] == ["https://c/0"] and {"全斷", "押返"} <= set(ev["sudden_words"])
    sent = er.judge_payload(ev, cfg)
    assert sent["event_type"]["name"] == "海上安全事件" and sent["reports"][0]["time"] == "2025-02-25 09:00"
    d.close()


def test_sudden_rule_needs_topic_and_marker_without_scheduled_wording():
    cfg = er.load_config()
    assert er.sudden_types("中資貨輪疑拖斷台澎3號海纜 台押回偵辦", cfg) == ["maritime_security"]
    assert er.sudden_types("海纜七法三讀 故意破壞海底電纜可處7年刑", cfg) == []           # no sudden marker
    assert er.sudden_types("海巡署年度記者會 盤點今年扣押大陸漁船", cfg) == []            # scheduled wording
    assert er.sudden_types("國台辦宣布制裁台獨頑固分子", cfg) == ["cross_strait_policy"]


def test_unexpected_outcome_of_a_scheduled_event_counts(db, judge):
    """User decision 2026-12-03: a verdict on an announced date is sudden when the outcome is unexpected."""
    cfg = er.load_config()
    assert er.sudden_types("柯文哲案二審宣判 改判無罪", cfg) == ["judicial_political_cases"]
    assert er.sudden_types("柯文哲案二審宣判 維持原判", cfg) == []                # as expected: scheduled
    assert "预排事件的意外结果" in er.judge_prompt() and "日期事前已公告不等于不突发" in er.judge_prompt()
    later = T0 + timedelta(days=3)
    db.save_articles([art("https://x/v", "柯文哲案二審宣判 改判無罪", later, source="中央社")])
    judge.over = {"kind": "預排事件的意外結果", "reason": "一審判刑，二審改判無罪"}
    out = er.run(db, now=later + timedelta(minutes=70), client=Writer(type="judicial_political_cases"),
                 cfg=cfg)
    sent = judge.calls[-1]["signals"]
    assert sent["unexpected_outcome_words"] == ["改判", "無罪"] and sent["scheduled_words"] == ["宣判"]
    assert len(out["written"]) == 1


def test_scan_can_look_back_further_than_the_window(tmp_path, capsys):
    path = tmp_path / "s.db"
    d = Database(path)
    d.connect()
    ten_days_ago = datetime.now(timezone.utc) - timedelta(days=10)
    d.save_articles([art("https://s/1", "中資貨輪疑拖斷台澎3號海纜 台押回偵辦", ten_days_ago, source="大紀元")])
    d.close()
    assert er.main(["scan", "--db", str(path)]) == 0
    assert "拖斷" not in capsys.readouterr().out                     # outside the 48h window
    assert er.main(["scan", "--hours", "720", "--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "突發字眼：拖斷、押回" in out and "1 article(s) in the last 720h" in out
