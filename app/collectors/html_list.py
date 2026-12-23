"""Collector for official "latest releases" list pages: links whose address matches a pattern.

``link_pattern`` (regular expression, searched in the absolute URL) picks the
release links out of the page's navigation.  The date is read from the link's
own row; such pages give a day at most, so it is marked ``date_only``.
"""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup

from ..models import Article
from ..source_health import SourceOutcome
from ..time_utils import TAIPEI
from .base import BaseCollector

# One separator throughout: "2026年1-11月" is a period, not 11 January.
DATE_RE = re.compile(r"(?<!\d)(\d{4}|1\d{2})(?:([-/.])(\d{1,2})\2(\d{1,2})(?!\d)|\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日)")
EN_DATE_RE = re.compile(r"\b([A-Z][a-z]{2})[a-z]*\.? (\d{1,2}), (\d{4})\b")
LEAD_DATE_RE = re.compile(r"^\s*(?:\d{4}|1\d{2})\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}\s*")
FAULT_DATE_RE = re.compile(r"^1\d{2}/\d{1,2}/\d{1,2}$")
ROW_TAGS = ("li", "tr", "article", "dd")
MIN_TITLE = 6


def parse_date(text: str) -> datetime | None:
    """2026-12-23, 2026年12月23日, 115/12/23 (ROC year) or December 23, 2026."""
    m = DATE_RE.search(text or "")
    try:
        if m:
            year = int(m.group(1))
            return datetime(year + 1911 if year < 1000 else year, int(m.group(3) or m.group(5)), int(m.group(4) or m.group(6)),
                            tzinfo=TAIPEI)
        m = EN_DATE_RE.search(text or "")
        if m:
            return datetime.strptime(" ".join(m.groups()), "%b %d %Y").replace(tzinfo=TAIPEI)
    except ValueError:
        pass
    return None


class HtmlListCollector(BaseCollector):
    def collect(self) -> list[Article]:
        pattern = re.compile(self.source["link_pattern"])
        response = self.get_with_retry(self.url)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")
        now = datetime.now(TAIPEI)
        found: dict[str, Article] = {}
        for anchor in soup.find_all("a", href=True):
            href = urljoin(str(response.url), anchor["href"].strip())
            if not pattern.search(href):
                continue
            url = self.normalize_url(href)
            text = " ".join(anchor.get_text(" ", strip=True).split())
            title = " ".join((anchor.get("title") or text).split()).removeprefix("移至")
            if len(title) < MIN_TITLE or url in found:
                continue
            published = parse_date(title) or parse_date(text)
            row = anchor.find_parent(ROW_TAGS) or anchor.parent
            # Unclosed <li> tags (cga.gov.tw) nest every later row in the first: its date is then not this link's.
            links = {a["href"] for a in row.find_all("a", href=True) if pattern.search(urljoin(str(response.url), a["href"]))}
            if published is None and len(links) == 1:
                published = parse_date(row.get_text(" ", strip=True))
            title = LEAD_DATE_RE.sub("", title) or title
            found[url] = Article(
                source_id=self.source_id, source_name=self.source_name, category=self.category, title=title, url=url,
                published_at=published, fetched_at=now, position=len(found) + 1,
                published_at_precision="date_only" if published else "unknown")
            if len(found) >= self.MAX_ITEMS:
                break
        # A page with none of the expected links has changed its layout (or refused us): a failure, not "no news".
        self.last_outcome = SourceOutcome(response.status_code, bool(found), len(found), None if found else "schema")
        return list(found.values())


class ModaCableFaultCollector(BaseCollector):
    """數位發展部「海纜障礙狀況」: one item for each fault in the table, keyed by cable and fault date.

    The table is the ministry's running list, so a fault is news when its row
    first appears, whatever day it happened: the day goes in the title and
    ``published_at`` stays unknown.
    """

    def collect(self) -> list[Article]:
        response = self.get_with_retry(self.url)
        response.raise_for_status()
        table = BeautifulSoup(response.content, "html.parser").find("table")
        now = datetime.now(TAIPEI)
        found: dict[str, Article] = {}
        cable = ""
        for tr in table.find_all("tr") if table else []:
            cells = ["".join(td.get_text().split()) for td in tr.find_all("td")]
            at = next((i for i, c in enumerate(cells) if FAULT_DATE_RE.match(c)), None)
            if at is None or at + 1 >= len(cells):
                continue
            if at:                      # a cable's later faults share its name cell (rowspan)
                cable = re.sub(r"[（(].*", "", cells[at - 1]).replace("臺", "台")
            if not cable:
                continue
            day = cells[at]
            url = self.normalize_url(f"{self.url}?{urlencode({'fault': f'{cable}-{day}'})}")
            found.setdefault(url, Article(
                source_id=self.source_id, source_name=self.source_name, category=self.category,
                title=f"{cable}{'' if '纜' in cable else '海纜'}障礙：{cells[at + 1].replace('臺', '台')}（{day}發生）",
                url=url, published_at=None, fetched_at=now, position=len(found) + 1, published_at_precision="unknown"))
        # Every cable mended would leave the table without rows, so an empty table is no error; a missing one is.
        self.last_outcome = SourceOutcome(response.status_code, table is not None, len(found), None if table else "schema")
        return list(found.values())
