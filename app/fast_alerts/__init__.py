"""Fast alert lane: tell the group about a sudden event minutes, not half an hour, after it is out.

A long-running service of its own (``python -m app.fast_alerts.cli run``),
separate from the 30-minute news run:

- ``lane``     polls the quickest media lists and official release pages every
               minute, has the fast model judge new items, and alerts at once;
- ``signals``  watches physical signs that precede any report: offshore
               islands dropping off the network, ships loitering over cables;
- ``inbox``    takes reports from group members and puts them to the analyst;
- ``store``    the ledger (``data/fast_alerts.db``) of items, alerts and
               signals.  ``news.db`` is only ever opened read-only here: an
               article saved there early would look like a duplicate to the
               regular run and drop out of the digest;
- ``sender``   Feishu messages.

Who gets what (user decision 2026-12-23):
  judged sudden and key, from media or an official page -> the group, @all;
  two independent signals for one area                  -> the group, marked unverified;
  one signal alone                                      -> the analyst only.
PLA drills are left out (same decision).  Everything is off until
``FAST_ALERTS_ENABLED=true``, and goes to the analyst only until
``FAST_ALERTS_MODE=live``.
"""
