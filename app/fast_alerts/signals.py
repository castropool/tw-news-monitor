"""Physical signs that come before any report.

- ``Probes``: public hosts on an offshore island all stop answering while
  hosts on Taiwan proper still do: perhaps a cable cut.
- ``Loitering``: a ship stays slow inside a cable zone for hours.  宏泰輪
  lingered over 台澎三號 from 19:10 on 22 February 2025; the cable failed at
  about 03:00 on the 25th.

One sign alone goes to the analyst.  Two kinds for the same area within
``corroborate_hours`` go to the group, marked unverified.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import lane, store

logger = logging.getLogger(__name__)
AIS_URL = "wss://stream.aisstream.io/v0/stream"
KINDS = {"outage": "网络中断", "loiter": "可疑船只滞留"}


def raise_signal(conn, *, kind: str, area: str, key: str, detail: str, live: bool, now: datetime, hours: float) -> bool:
    """Record a sign and alert on it once.  True when it was new."""
    if not store.touch_signal(conn, key, kind, area, detail, now):
        return False
    signs = store.recent_signals(conn, area, now, hours)
    lines = [f"・{KINDS[s['kind']]}：{s['detail']}" for s in signs]
    if len({s["kind"] for s in signs}) >= 2:
        message = "\n".join([f"【突发事件提醒】待核实：{area}出现多个独立信号", "", *lines, "",
                             "系统自动监测，尚无官方或媒体证实。"])
        lane.raise_alert(conn, message, live=live, now=now, origin="signals", title=f"{area}多個獨立信號",
                         etype="signals", detected_at=now, hours=hours)
    else:
        message = "\n".join([f"【线索】{area}：{KINDS[kind]}", "", *lines, "", "单一信号，只发给分析员，请核实。"])
        store.claim_alert(conn, audience=store.ANALYST, origin="signals", title=f"{area}{KINDS[kind]} {key}",
                          message=message, now=now, detected_at=now, dedupe=False)
    return True


# ── islands dropping off the network ─────────────────────────────────


def reachable(host: str, port: int = 443, timeout: float = 5) -> bool | None:
    """True/False for a TCP connection; None when the name cannot be looked up (says nothing about the island)."""
    try:
        address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
    except OSError:
        return None
    try:
        with socket.create_connection(address, timeout=timeout):
            return True
    except ConnectionRefusedError:
        return True         # something there answered
    except OSError:
        return False


class Probes:
    def __init__(self, cfg: dict, check=reachable):
        self.cfg, self.check = cfg, check
        self.seen_up: set[str] = set()
        self.down: dict[str, int] = {}
        self.since: dict[str, datetime] = {}
        self.pool = ThreadPoolExecutor(8, thread_name_prefix="probe")

    def results(self) -> dict[str, bool | None]:
        hosts = list(dict.fromkeys([*(self.cfg.get("control_hosts") or []),
                                    *(h for a in self.cfg.get("areas") or [] for h in a["hosts"])]))
        return dict(zip(hosts, self.pool.map(self.check, hosts)))

    def evaluate(self, results: dict, now: datetime) -> list[tuple[str, str, str]]:
        """(area, key, detail) for areas that are down now."""
        controls = [results.get(h) for h in self.cfg.get("control_hosts") or []]
        if not controls or sum(c is True for c in controls) * 2 <= len(controls):
            self.down.clear()       # our own line is the problem
            return []
        out = []
        for a in self.cfg.get("areas") or []:
            name = a["name"]
            self.seen_up |= {h for h in a["hosts"] if results.get(h) is True}
            known = [h for h in a["hosts"] if h in self.seen_up and results.get(h) is not None]
            if len(known) < int(self.cfg.get("min_hosts", 2)) or any(results[h] for h in known):
                self.down.pop(name, None)
                continue
            self.down[name] = self.down.get(name, 0) + 1
            if self.down[name] == 1:
                self.since[name] = now
            if self.down[name] >= int(self.cfg.get("consecutive", 3)):
                since = self.since[name]
                out.append((name, f"outage:{name}:{since:%Y%m%d%H%M}",
                            f"{len(known)} 个当地网站自 {lane.sd.clock(since)} 起全部无法连接，台湾本岛网站正常"))
        return out


# ── ships loitering over cables ──────────────────────────────────────


@dataclass(slots=True)
class Stay:
    since: datetime
    last: datetime
    fixes: int = 0
    slow: int = 0


@dataclass
class Loitering:
    cfg: dict
    stays: dict[tuple[int, str], Stay] = field(default_factory=dict)
    kinds: dict[int, int] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)

    def static(self, mmsi: int, ship_type: int | None, name: str = "") -> None:
        if ship_type:
            self.kinds[mmsi] = int(ship_type)
        if name.strip():
            self.names[mmsi] = name.strip()

    def update(self, mmsi: int, lat: float, lon: float, speed: float, now: datetime) -> list[tuple[str, str, str]]:
        """(area, key, detail) when this position makes a stay long enough."""
        out = []
        for z in self.cfg.get("zones") or []:
            key = (mmsi, z["cable"])
            s_lat, w_lon, n_lat, e_lon = z["box"]
            if not (s_lat <= lat <= n_lat and w_lon <= lon <= e_lon):
                self.stays.pop(key, None)
                continue
            stay = self.stays.get(key)
            if stay is None or now - stay.last > timedelta(hours=float(self.cfg.get("max_gap_hours", 6))):
                stay = self.stays[key] = Stay(now, now)
            stay.last, stay.fixes, stay.slow = now, stay.fixes + 1, stay.slow + (speed <= float(self.cfg.get("max_knots", 3)))
            hours = (now - stay.since).total_seconds() / 3600
            if hours < float(self.cfg.get("min_hours", 3)) or stay.fixes < 5 or stay.slow < 0.7 * stay.fixes:
                continue
            kind = self.kinds.get(mmsi)
            if kind is not None and any(lo <= kind <= hi for lo, hi in self.cfg.get("ignore_types") or []):
                continue
            label = "货轮" if kind and 70 <= kind <= 79 else "油轮" if kind and 80 <= kind <= 89 else "类型不明船只"
            name = lane.sd.clean(self.names.get(mmsi) or "未知船名", 40)
            out.append((z["area"], f"loiter:{mmsi}:{z['cable']}:{stay.since:%Y%m%d}",
                        f"{label} {name}（MMSI {mmsi}）在{z['cable']}海缆区低速滞留约 {hours:.0f} 小时"))
        return out

    def message(self, m: dict, now: datetime) -> list[tuple[str, str, str]]:
        """One aisstream.io message."""
        meta, kind = m.get("MetaData") or {}, m.get("MessageType")
        body = (m.get("Message") or {}).get(kind) or {}
        mmsi = int(meta.get("MMSI") or body.get("UserID") or 0)
        if not mmsi:
            return []
        self.static(mmsi, body.get("Type") if kind == "ShipStaticData" else None, str(meta.get("ShipName") or ""))
        lat, lon = body.get("Latitude"), body.get("Longitude")
        if lat is None or lon is None:
            return []
        return self.update(mmsi, float(lat), float(lon), float(body.get("Sog") or 0), now)

    def prune(self, now: datetime) -> None:
        old = now - timedelta(hours=float(self.cfg.get("max_gap_hours", 6)))
        self.stays = {k: s for k, s in self.stays.items() if s.last >= old}
        if len(self.kinds) + len(self.names) > 50_000:
            keep = {k[0] for k in self.stays}
            self.kinds = {k: v for k, v in self.kinds.items() if k in keep}
            self.names = {k: v for k, v in self.names.items() if k in keep}


def boxes(cfg: dict) -> list:
    return [[[z["box"][0], z["box"][1]], [z["box"][2], z["box"][3]]] for z in cfg.get("zones") or []]


async def _listen(key: str, cfg: dict, out: queue.Queue, stop: threading.Event) -> None:
    import websockets

    delay = 5
    while not stop.is_set():
        try:
            async with websockets.connect(AIS_URL, open_timeout=15) as ws:
                await ws.send(json.dumps({"APIKey": key, "BoundingBoxes": boxes(cfg), "FilterMessageTypes": [
                    "PositionReport", "StandardClassBPositionReport", "ShipStaticData"]}))
                while not stop.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5)
                    except asyncio.TimeoutError:
                        continue
                    m = json.loads(raw)
                    if m.get("error"):
                        raise RuntimeError(str(m["error"])[:200])
                    delay = 5
                    try:
                        out.put_nowait(m)
                    except queue.Full:
                        pass
        except Exception as exc:  # noqa: BLE001 - reconnect for as long as the service runs
            logger.warning("AIS stream lost (%s: %s); again in %ds", type(exc).__name__, exc, delay)
            stop.wait(delay)
            delay = min(300, delay * 2)


def start_ais(key: str, cfg: dict, stop: threading.Event) -> queue.Queue:
    out: queue.Queue = queue.Queue(maxsize=20_000)
    threading.Thread(target=lambda: asyncio.run(_listen(key, cfg, out, stop)), daemon=True, name="ais").start()
    return out


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
