"""python -m app.fast_alerts.cli run | check | stats | correct | test-send | ais-check"""

from __future__ import annotations

import argparse
import logging
import os
import queue
import signal
import statistics
import sys
import threading
import time
from datetime import datetime, timedelta

from ..lock import InstanceLock
from ..settings import get_settings
from . import config, inbox, judge, lane, sender, signals, store


def _lane(conn, cfg: dict, ch: config.Channels, senders: dict) -> lane.Lane:
    from ..main import COLLECTOR_MAP

    return lane.Lane(conn, cfg, config.load_sources(cfg), collectors=COLLECTOR_MAP, live=ch.live, senders=senders,
                     judge=judge.make_judge(int(cfg["settings"].get("judge_timeout_seconds", 45))),
                     news_db=get_settings().news_db_path)


def run(stop: threading.Event | None = None) -> int:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(message)s")
    for name in ("httpx", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if not config.flag("FAST_ALERTS_ENABLED"):
        print("FAST_ALERTS_ENABLED is not true; nothing to do.")
        return 0
    cfg, ch = config.load_config(), config.channels()
    if not (ch.app_id and ch.app_secret and (ch.group_chat if ch.live else ch.analyst_chat)):
        print("Feishu app credentials or the chat for this mode are missing "
              "(trial mode needs FAST_ALERTS_ANALYST_CHAT_ID).", file=sys.stderr)
        return 2
    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: stop.set())
    lock = InstanceLock(config.db_path().with_name("fast_alerts.lock"))
    if not lock.acquire():
        print("Another fast-alert service is running.", file=sys.stderr)
        return 1
    conn = store.connect()
    fast = None
    try:
        feishu = sender.Feishu(ch)
        fast = _lane(conn, cfg, ch, feishu.senders())
        logging.info("Fast alerts: %s, %d sources", "live" if ch.live else "trial (analyst only)", len(fast.sources))
        s, pc, ac = cfg["settings"], cfg.get("probes") or {}, cfg.get("ais") or {}
        probes = signals.Probes(pc) if config.flag("FAST_ALERTS_PROBES") else None
        ais_key = os.getenv("AISSTREAM_API_KEY", "").strip()
        ships = signals.Loitering(ac) if ais_key else None
        ais = signals.start_ais(ais_key, ac, stop) if ais_key else None
        desk = inbox.Inbox(conn, feishu, live=ch.live, analysts={
            x.strip() for x in os.getenv("FAST_ALERTS_ANALYST_OPEN_IDS", "").split(",") if x.strip()})
        events = inbox.start(ch) if config.flag("FAST_ALERTS_INBOX") and ch.analyst_chat and ch.group_chat else None
        hours = float(s.get("corroborate_hours", 12))
        next_poll = next_probe = next_prune = 0.0
        while not stop.is_set():
            tick, now = time.monotonic(), signals.utcnow()
            try:
                if tick >= next_poll:
                    next_poll = tick + float(s.get("poll_seconds", 60))
                    fast.start_poll(now)
                found = []
                if probes and tick >= next_probe:
                    next_probe = tick + float(pc.get("interval_seconds", 60))
                    found += [("outage", *x) for x in probes.evaluate(probes.results(), now)]
                for m in _drain(ais, 5000):
                    found += [("loiter", *x) for x in ships.message(m, now)]
                for kind, area, key, detail in found:
                    signals.raise_signal(conn, kind=kind, area=area, key=key, detail=detail, live=ch.live, now=now,
                                         hours=hours)
                for e in _drain(events, 50):
                    desk.handle(e, now)
                if tick >= next_prune:
                    next_prune = tick + 3600
                    store.prune(conn, now)
                    if ships:
                        ships.prune(now)
                fast.pump(now)
            except Exception:  # noqa: BLE001 - the watch goes on
                logging.exception("Fast-alert pass failed")
            stop.wait(0.5)
        return 0
    finally:
        stop.set()
        if fast:
            fast.close()
        conn.close()
        lock.release()


def _drain(q: queue.Queue | None, most: int) -> list:
    out = []
    while q is not None and len(out) < most:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            break
    return out


def check() -> int:
    """Fetch every source and probe every host once.  Stores and sends nothing."""
    from concurrent.futures import ThreadPoolExecutor

    from ..main import COLLECTOR_MAP

    get_settings()
    cfg = config.load_config()
    sources = config.load_sources(cfg)

    def one(source: dict) -> tuple[bool, str]:
        start = time.monotonic()
        try:
            items = lane.fetch(COLLECTOR_MAP[source["type"]], source)
        except Exception as exc:  # noqa: BLE001
            return False, f"[失败] {source['id']}: {type(exc).__name__}: {exc}"
        if not items:
            return True, f"[正常] {source['id']}: 目前没有条目"
        newest = items[0]
        return True, (f"[正常] {source['id']}: {len(items)} 篇，{time.monotonic() - start:.1f}s，"
                      f"首篇 {sender.clock(lane.er._aware(newest.published_at))}《{newest.title[:30]}》")

    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(one, sources))
    for _, line in results:
        print(line)
    probes = signals.Probes(cfg.get("probes") or {})
    for host, up in probes.results().items():
        print(f"[{'连得上' if up else '查无域名' if up is None else '连不上'}] {host}")
    bad = sum(not ok for ok, _ in results)
    print(f"\n来源 {len(results)} 个，失败 {bad} 个。失败的来源不影响其他来源。")
    return 1 if bad == len(results) else 0


def stats(days: int) -> int:
    get_settings()
    conn = store.connect()
    since = store.utc(signals.utcnow() - timedelta(days=days))
    rows = conn.execute("SELECT * FROM alerts WHERE status = 'sent' AND sent_at >= ? AND origin IN ('media', 'official', "
                        "'event_report') AND message NOT LIKE '%已发到群里%' ORDER BY id", (since,)).fetchall()

    def minutes(a, b):
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60 if a and b else None

    for name, a, b in (("发布→送达", "published_at", "sent_at"), ("发布→抓到", "published_at", "detected_at"),
                       ("抓到→送达", "detected_at", "sent_at")):
        v = [m for r in rows if (m := minutes(r[a], r[b])) is not None]
        print(f"{name}：" + (f"中位 {statistics.median(v):.1f} 分钟，最慢 {max(v):.1f} 分钟（{len(v)} 则）" if v else "没有数据"))
    print("\n条目处理：" + "，".join(f"{k} {n}" for k, n in conn.execute(
        "SELECT status, COUNT(*) FROM items WHERE first_seen >= ? GROUP BY status ORDER BY 2 DESC", (since,))))
    for r in rows:
        print(f"  {r['id']:>4} {sender.clock(datetime.fromisoformat(r['sent_at']))} [{r['audience']}] {r['title'][:50]}"
              + ("（已更正）" if r["corrected_at"] else ""))
    for r in conn.execute("SELECT source_id, failures, last_error FROM sources WHERE failures > 0"):
        print(f"  来源失败 {r['source_id']}：连续 {r['failures']} 次，{r['last_error']}")
    conn.close()
    return 0


def ais_check(minutes: float) -> int:
    """How many ships the free feed shows in each cable zone: is there coverage at all?"""
    get_settings()
    key = os.getenv("AISSTREAM_API_KEY", "").strip()
    if not key:
        print("请先在 .env 设 AISSTREAM_API_KEY。", file=sys.stderr)
        return 2
    cfg, stop = config.load_config()["ais"], threading.Event()
    q, seen, end = signals.start_ais(key, cfg, stop), {z["cable"]: set() for z in cfg["zones"]}, time.monotonic() + minutes * 60
    ships = signals.Loitering({**cfg, "min_hours": 1e9})
    while time.monotonic() < end:
        for m in _drain(q, 5000):
            ships.message(m, signals.utcnow())
        time.sleep(0.5)
    stop.set()
    for mmsi, cable in ships.stays:
        seen[cable].add(mmsi)
    for cable, found in seen.items():
        print(f"{cable}：{len(found)} 艘")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.fast_alerts.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="the service")
    sub.add_parser("check", help="fetch every source once; stores and sends nothing")
    st = sub.add_parser("stats", help="how fast alerts went out")
    st.add_argument("--days", type=int, default=7)
    co = sub.add_parser("correct", help="queue a correction to whoever got the alert")
    co.add_argument("--id", type=int, required=True)
    co.add_argument("--text", required=True)
    sub.add_parser("test-send", help="one test message to the analyst's chat")
    ai = sub.add_parser("ais-check", help="count ships per cable zone")
    ai.add_argument("--minutes", type=float, default=10)
    args = p.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    if args.cmd == "run":
        return run()
    if args.cmd == "check":
        return check()
    if args.cmd == "stats":
        return stats(args.days)
    if args.cmd == "ais-check":
        return ais_check(args.minutes)
    get_settings()
    if args.cmd == "test-send":
        ch = config.channels()
        result = sender.Feishu(ch).text(ch.analyst_chat, "【测试】快速提醒通道已连通。") if ch.analyst_chat else "未设置分析员会话"
        print(result)
        return 0 if result == "sent" else 1
    conn = store.connect()
    try:
        print(f"已排入更正 {lane.correct(conn, args.id, args.text, signals.utcnow())}，由服务送出。")
        return 0
    except (LookupError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
