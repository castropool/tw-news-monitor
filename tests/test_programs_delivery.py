"""Scheduled Sunday drafts and once-only Feishu delivery (approved weeks, daily digest, alerts)."""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.notifier import RecordingNotifier
from app.pilot import weekly as pw
from app.programs import delivery as dl
from tests import test_programs_daily_backtest as base  # db fixture: P3 decision fact on 2026-11-13

db = base.db
DAY = base.DAY  # 2026-11-13 (Friday)


def at_taipei(d: date, hour: int) -> datetime:
    return datetime(d.year, d.month, d.day, hour, tzinfo=timezone(timedelta(hours=8))).astimezone(timezone.utc)


@pytest.fixture
def delivering(monkeypatch):
    monkeypatch.setenv("PROGRAM_DELIVERY_ENABLED", "true")
    monkeypatch.setenv("PROGRAM_DELIVERY_KINDS", "weekly,daily,alert")
    monkeypatch.delenv("DISABLE_FEISHU_SEND", raising=False)


def test_everything_off_by_default(db):
    rec = RecordingNotifier()
    assert dl.run(db, now=at_taipei(DAY + timedelta(days=1), 10), notifier=rec) == {}
    assert rec.messages == []


def test_alerts_sent_immediately_and_only_once(db, delivering):
    rec = RecordingNotifier()
    now = at_taipei(DAY, 7)  # before the digest hour: alerts only
    out = dl.run(db, now=now, notifier=rec)
    assert len(out["sent"]) == 1 and all(k.startswith("alert:") for k in out["sent"])
    assert any("正式決定" in m for m in rec.messages)
    assert dl.run(db, now=now, notifier=rec)["sent"] == []
    assert len(rec.messages) == 1


def test_daily_digest_after_the_hour_once(db, delivering):
    rec = RecordingNotifier()
    morning = at_taipei(DAY + timedelta(days=1), 8)
    out = dl.run(db, now=morning, notifier=rec)
    assert f"daily:{DAY}" in out["sent"]
    digest = next(m for m in rec.messages if "每日戰略摘要" in m)
    assert "未經分析員審核" in digest and "跨計畫事件" in digest
    assert f"daily:{DAY}" not in dl.run(db, now=morning + timedelta(hours=1), notifier=rec)["sent"]


def test_disable_feishu_send_holds_messages_back(db, delivering, monkeypatch):
    monkeypatch.setenv("DISABLE_FEISHU_SEND", "1")
    rec = RecordingNotifier()
    assert dl.run(db, now=at_taipei(DAY, 7), notifier=rec)["sent"] == [] and rec.messages == []
    monkeypatch.delenv("DISABLE_FEISHU_SEND")
    assert len(dl.run(db, now=at_taipei(DAY, 7), notifier=rec)["sent"]) == 1


def test_failed_send_is_retried_next_run(db, delivering):
    class Broken(RecordingNotifier):
        def send(self, text):
            return False

    assert dl.run(db, now=at_taipei(DAY, 7), notifier=Broken())["sent"] == []
    assert len(dl.run(db, now=at_taipei(DAY, 7), notifier=RecordingNotifier())["sent"]) == 1


def test_sunday_auto_draft_and_only_approved_weeks_are_sent(db, delivering, monkeypatch):
    monkeypatch.setenv("WEEKLY_AUTO_DRAFT", "true")
    monkeypatch.setenv("WEEKLY_FORMAT", "separate")  # per-program drafts (the default is one combined report)
    monkeypatch.setenv("WEEKLY_PROGRAMS", "P4,P3")
    monkeypatch.setenv("SUMMARIZER_API_KEY", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    sunday = DAY + timedelta(days=2)  # 2026-11-15
    saturday = DAY + timedelta(days=1)
    rec = RecordingNotifier()
    assert dl.run(db, now=at_taipei(sunday, 8), notifier=rec)["drafted"] == []  # before 09:00
    out = dl.run(db, now=at_taipei(sunday, 9), notifier=rec)
    assert out["drafted"] == ["P4", "P3"]
    assert pw.read_meta(saturday)["status"] == "draft" and pw.read_meta(saturday, "P3")["status"] == "draft"
    assert not any("週報" in m for m in rec.messages)  # drafts are never sent
    assert dl.run(db, now=at_taipei(sunday, 10), notifier=rec)["drafted"] == []  # not redrafted
    pw.decide(saturday, "approved", "analyst")
    out = dl.run(db, now=at_taipei(sunday, 11), notifier=rec)
    assert f"weekly:P4:{saturday}" in out["sent"]
    weekly = next(m for m in rec.messages if "週報（已經分析員核准）" in m)
    assert "P4 台海安全與突發情勢" in weekly
    assert f"weekly:P4:{saturday}" not in dl.run(db, now=at_taipei(sunday, 12), notifier=rec)["sent"]


def test_last_saturday():
    assert dl.last_saturday(date(2026, 11, 15)) == date(2026, 11, 14)
    assert dl.last_saturday(date(2026, 11, 14)) == date(2026, 11, 7)


def test_run_safe_never_raises(db, delivering):
    class Exploding:
        def send_long(self, text):
            raise RuntimeError("network")

    out = dl.run_safe(db, now=at_taipei(DAY, 7), notifier=Exploding())
    assert out.get("sent") == []


def test_program_notifier_has_its_own_pause_switch(db, delivering, monkeypatch):
    monkeypatch.setenv("DISABLE_FEISHU_SEND", "1")  # news digest stays off on this server
    monkeypatch.setenv("PROGRAM_NOTIFIER", "feishu")
    rec = RecordingNotifier()
    assert len(dl.run(db, now=at_taipei(DAY, 7), notifier=rec)["sent"]) == 1
    monkeypatch.setenv("PROGRAM_DISABLE_SEND", "1")
    assert dl.sending_paused() is True


def test_program_notifier_type_reaches_the_factory(db, delivering, monkeypatch):
    seen = {}

    def fake_factory(kind=None):
        seen["kind"] = kind
        return RecordingNotifier()

    monkeypatch.setenv("PROGRAM_NOTIFIER", "feishu")
    monkeypatch.setattr("app.notifier.create_notifier", fake_factory)
    dl.run(db, now=at_taipei(DAY, 7))
    assert seen["kind"] == "feishu"


def test_missing_feishu_settings_never_stop_the_run(db, delivering, monkeypatch):
    monkeypatch.setenv("PROGRAM_NOTIFIER", "feishu")
    monkeypatch.delenv("FEISHU_WEBHOOK_URL", raising=False)
    assert dl.run_safe(db, now=at_taipei(DAY, 7))["status"] == "notifier_not_configured"


def test_sunday_draft_is_the_combined_report_by_default(db, delivering, monkeypatch):
    monkeypatch.setenv("WEEKLY_AUTO_DRAFT", "true")
    monkeypatch.delenv("WEEKLY_FORMAT", raising=False)
    monkeypatch.setenv("SUMMARIZER_API_KEY", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    sunday, saturday = DAY + timedelta(days=2), DAY + timedelta(days=1)
    rec = RecordingNotifier()
    assert dl.run(db, now=at_taipei(sunday, 9), notifier=rec)["drafted"] == ["ALL"]
    assert pw.read_meta(saturday, "ALL")["status"] == "draft"
    assert not any("綜合研判週報" in m for m in rec.messages)  # drafts are never sent
    pw.decide(saturday, "approved", "analyst", program="ALL")
    out = dl.run(db, now=at_taipei(sunday, 10), notifier=rec)
    assert f"weekly:ALL:{saturday}" in out["sent"]
    sent = next(m for m in rec.messages if "六課題綜合研判週報（已經分析員核准）" in m)
    assert "> 狀態：" not in sent and "## 總論" in sent      # the analyst's status line is not sent
    assert "・工作底稿" not in sent and "### 一、研判要點" not in sent   # nor the worksheet


def test_default_sends_only_approved_weekly_reports(db, monkeypatch, tmp_path):
    """2026-12-03: only the approved weekly report goes to the group; the
    daily digest is still written locally for the analyst."""
    monkeypatch.setenv("PROGRAM_DELIVERY_ENABLED", "true")
    monkeypatch.delenv("PROGRAM_DELIVERY_KINDS", raising=False)
    monkeypatch.delenv("DISABLE_FEISHU_SEND", raising=False)
    monkeypatch.setenv("ASSESSMENT_ROOT", str(tmp_path))
    assert dl.delivery_kinds() == {"weekly"}
    rec = RecordingNotifier()
    out = dl.run(db, now=at_taipei(DAY + timedelta(days=1), 10), notifier=rec)
    assert out["sent"] == [] and rec.messages == []  # alerts and digest exist but are not sent
    assert (tmp_path / "daily" / f"{DAY}.md").exists()
    week_end = date(2026, 11, 14)
    folder = pw.assessment_dir("ALL") / str(week_end)
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(f'{{"status": "approved", "week_end": "{week_end}"}}', encoding="utf-8")
    (folder / "approved.md").write_text("# 週報\n\n> 狀態：已核准\n\n正文", encoding="utf-8")
    out = dl.run(db, now=at_taipei(DAY + timedelta(days=1), 11), notifier=rec)
    assert out["sent"] == [f"weekly:ALL:{week_end}"] and len(rec.messages) == 1
    assert "正文" in rec.messages[0] and "狀態" not in rec.messages[0]


def test_kinds_switch(monkeypatch):
    monkeypatch.setenv("PROGRAM_DELIVERY_KINDS", "all")
    assert dl.delivery_kinds() == {"weekly", "daily", "alert", "event"}
    monkeypatch.setenv("PROGRAM_DELIVERY_KINDS", "weekly, alert, bogus")
    assert dl.delivery_kinds() == {"weekly", "alert"}


def test_preview_sends_nothing_and_skip_prevents_backfill(db, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ASSESSMENT_ROOT", str(tmp_path))
    week_end = date(2026, 11, 7)
    folder = pw.assessment_dir("P4") / str(week_end)
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(f'{{"status": "approved", "week_end": "{week_end}"}}', encoding="utf-8")
    (folder / "approved.md").write_text("舊試點週報", encoding="utf-8")
    key = f"weekly:P4:{week_end}"
    assert [k for k, _, _ in dl.pending(db.conn, at_taipei(DAY, 10))] == [key]
    dl.ensure_table(db.conn)
    db.conn.execute("INSERT INTO program_deliveries VALUES (?, 'skipped', 'x')", (key,))
    assert dl.pending(db.conn, at_taipei(DAY, 10)) == []


def test_weekly_message_at_all_only_on_first_chunk(monkeypatch):
    from app.notifier import FeishuNotifier

    body = "\n".join(f"第{i}行分析內容測試" * 10 for i in range(60))
    monkeypatch.delenv("WEEKLY_FEISHU_AT_ALL", raising=False)
    plain = dl.weekly_message("ALL", DAY, body)
    assert '<at user_id="all">' not in plain

    monkeypatch.setenv("WEEKLY_FEISHU_AT_ALL", "true")
    msg = dl.weekly_message("ALL", DAY, body)
    lines = msg.splitlines()
    assert lines[1] == '<at user_id="all">所有人</at>'

    sent = []
    notifier = FeishuNotifier(app_id="a", app_secret="s", chat_id="c")
    monkeypatch.setattr(notifier, "send", lambda text: (sent.append(text), True)[1])
    assert notifier.send_long(msg) is True
    assert len(sent) >= 2
    assert '<at user_id="all">所有人</at>' in sent[0]
    assert all('<at user_id="all">' not in chunk for chunk in sent[1:])
