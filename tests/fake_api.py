"""A fake Moj Elektro API that follows the real API's rules.

Observed on the real API (December 2026):
- at most 35 days per request, otherwise an error,
- 15 minute data covers the days start..end-1, timestamps are interval ENDS,
- daily registers include both start and end, timestamps are 00:00 local.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from custom_components.mojelektro.const import READING_TYPE_ARRAY

TZ = ZoneInfo("Europe/Ljubljana")
TYPES = {r["readingType"]: r["oznaka"] for r in json.loads(READING_TYPE_ARRAY)}
REGISTER_BASE = {"A+_T0": 12000.0, "A-_T0": 5000.0}
# Tariff registers (VT/MT): split the total 60/40
TARIFF_SHARE = {"T0": 1.0, "T1": 0.6, "T2": 0.4}


def quarter_value(tag: str, end: datetime) -> float:
    """Deterministic synthetic 15 minute energy (kWh)."""
    h = end.hour + end.minute / 60
    if tag == "A+":
        return round(0.4 + 0.3 * math.cos(h / 24 * 2 * math.pi), 3)
    if tag == "A-":
        return round(max(0.0, 0.8 * math.sin((h - 6) / 12 * math.pi)), 3)
    return 0.0


def quarters(day_from: date, day_to: date):
    """End timestamps of all 15 min intervals on days day_from..day_to-1."""
    t = datetime(day_from.year, day_from.month, day_from.day, tzinfo=TZ)
    stop = datetime(day_to.year, day_to.month, day_to.day, tzinfo=TZ)
    # step in UTC so the DST days get 92/100 quarters, like the real meter
    t = t.astimezone(ZoneInfo("UTC"))
    stop = stop.astimezone(ZoneInfo("UTC"))
    while t < stop:
        t += timedelta(minutes=15)
        yield t.astimezone(TZ)


class FakeMojElektro:
    def __init__(self, first_day: date, published_until: date):
        """Data exists from first_day; 15 min data up to published_until 00:00."""
        self.first_day = first_day
        self.published_until = published_until
        self.calls: list[str] = []
        self.missing: set[datetime] = set()
        # status codes to return for the next requests (e.g. [429]) before normal answers
        self.fail_next: list[int] = []
        # answer 429 to every meter-readings request after this many (None = never)
        self.limit_after: int | None = None

    def register(self, tag: str, day: date) -> float:
        """Meter register at 00:00 on `day` (base + everything before that day)."""
        flow = "A+" if tag.startswith("A+") else "A-"
        if tag.startswith("R"):
            return 0.0  # reactive energy: not used
        share = TARIFF_SHARE[tag.split("_")[1]]
        if not hasattr(self, "_daily"):
            self._daily = {}
        total = REGISTER_BASE[f"{flow}_T0"] * share
        d = self.first_day
        while d < day:
            key = (flow, d)
            if key not in self._daily:
                self._daily[key] = sum(quarter_value(flow, e) for e in quarters(d, d + timedelta(days=1)))
            total += self._daily[key] * share
            d += timedelta(days=1)
        return round(total, 3)

    def handle(self, url: str):
        self.calls.append(url)
        if self.fail_next:
            return self.fail_next.pop(0), {}
        u = urlparse(url)
        if self.limit_after is not None and "meter-readings" in u.path:
            if sum("meter-readings" in c for c in self.calls) > self.limit_after:
                return 429, {}
        if "meter-readings" not in u.path:
            return 200, {}  # merilno-mesto etc.: not needed for these tests
        q = parse_qs(u.query)
        start = date.fromisoformat(q["startTime"][0])
        end = date.fromisoformat(q["endTime"][0])
        if (end - start).days > 35:
            return 400, {"errors": [{"koda": "E_4_000", "opis": "max 35 dni"}]}
        blocks = []
        for opt in q.get("option", []):
            rtype = opt.split("=", 1)[1]
            tag = TYPES[rtype]
            readings = []
            if tag in ("A+", "A-"):
                last = min(end, self.published_until)
                for ts in quarters(max(start, self.first_day), last):
                    if ts in self.missing:
                        continue
                    readings.append({"timestamp": ts.isoformat(), "value": f"{quarter_value(tag, ts):.4f}"})
            else:
                d = start
                while d <= min(end, self.published_until):
                    ts = datetime(d.year, d.month, d.day, tzinfo=TZ)
                    readings.append({"timestamp": ts.isoformat(), "value": f"{self.register(tag, d):.4f}"})
                    d += timedelta(days=1)
            blocks.append({"readingType": rtype, "intervalReadings": readings})
        return 200, {"intervalBlocks": blocks}


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload
        self.headers = {}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, server: FakeMojElektro):
        self.server = server

    def get(self, url, headers=None):
        return FakeResponse(*self.server.handle(url))
