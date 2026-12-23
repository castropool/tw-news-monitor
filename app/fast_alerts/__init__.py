"""Fast alert lane: tell the group about a sudden event minutes, not half an hour, after it is out.

A long-running service of its own (``python -m app.fast_alerts.cli run``),
separate from the 30-minute news run:

- ``lane``     polls the quickest media lists every minute, has the fast model
               judge new items, and alerts at once;
- ``store``    the ledger (``data/fast_alerts.db``) of items and alerts.
               ``news.db`` is only ever opened read-only here: an article
               saved there early would look like a duplicate to the regular
               run and drop out of the digest;
- ``sender``   Feishu messages.

An event judged sudden and key goes to the group, @all.  Media sources only,
and no PLA drills (user decisions 2026-12-23).  Everything is off until
``FAST_ALERTS_ENABLED=true``, and goes to the analyst only until
``FAST_ALERTS_MODE=live``.
"""
