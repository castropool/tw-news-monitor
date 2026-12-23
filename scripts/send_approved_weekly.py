#!/usr/bin/env python3
"""Approve (if still draft) and send a combined weekly report exactly once."""

from __future__ import annotations

import argparse
import math
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.database import Database
from app.notifier import Notifier, create_notifier
from app.pilot import weekly as pw
from app.programs import delivery
from app.settings import get_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="Approve and send a combined weekly report once.")
    parser.add_argument("--week-ending", type=date.fromisoformat, required=True)
    parser.add_argument("--reviewer", default="user")
    parser.add_argument("--note", default="User approved for scheduled Feishu delivery")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    we: date = args.week_ending
    meta = pw.read_meta(we, "ALL")
    if meta is None:
        raise SystemExit(f"Missing meta.json for ALL/{we}")
    flagged = int(meta.get("flagged_judgments") or 0)
    open_revs = sum(1 for r in (meta.get("revisions") or []) if r.get("status") == "open")
    if flagged != 0:
        raise SystemExit(f"Refusing to send: flagged_judgments={flagged}")
    if open_revs != 0:
        raise SystemExit(f"Refusing to send: open_revisions={open_revs}")

    key = f"weekly:ALL:{we}"
    folder = pw.assessment_dir("ALL") / we.isoformat()
    with Database(get_settings().news_db_path) as db:
        already = delivery.already_sent(db.conn, key)
        if args.dry_run:
            src_file = folder / ("approved.md" if meta.get("status") == "approved" else "draft.md")
            msg = delivery.weekly_message("ALL", we, src_file.read_text(encoding="utf-8"))
            create_notifier(delivery.program_notifier_type())
            max_len = Notifier.MAX_MESSAGE_LENGTH
            header_len = len(msg.splitlines()[0]) if msg else 0
            chunk_cap = max(1, max_len - (header_len + 60))
            est_chunks = 1 if len(msg) <= max_len else math.ceil(len(msg) / chunk_cap)
            print(
                f"DRY_RUN_OK status={meta.get('status')} already_sent={already} "
                f"chars={len(msg)} est_chunks={est_chunks}"
            )
            return 0

        if meta.get("status") == "draft":
            pw.decide(we, "approved", args.reviewer, args.note, program="ALL")
        res = delivery.run(db, now=datetime.now(timezone.utc))
        print(f"DELIVERY_RESULT: {res}")
        if key not in (res.get("sent") or []) and not delivery.already_sent(db.conn, key):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
