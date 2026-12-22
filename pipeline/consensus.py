"""Expected decisions and scheduled speeches.

* Forex Factory's public weekly calendar export: consensus forecasts for G10 and
  China rate decisions, plus scheduled G10 central-bank speeches (current week
  only, so each run archives what it sees).
* News headlines about polls and previews, for banks Forex Factory does not
  cover (most of Asia): plain word rules, no AI (add_polls).
An expectation is stored with its basis and date, and frozen once the meeting
has passed so 'expected vs actual' stays visible."""
from __future__ import annotations

import datetime as dt
import json
import re

from .common import ROOT, SGT, fetch, read_json, write_json, FetchError

FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CCY_BANK = {"USD": "FED", "EUR": "ECB", "GBP": "BOE", "JPY": "BOJ", "AUD": "RBA", "NZD": "RBNZ", "CNY": "PBOC"}
DECISION_TITLES = re.compile(r"(Federal Funds Rate|Main Refinancing Rate|Deposit Facility Rate|Official Bank Rate|BOJ Policy Rate|"
                             r"Cash Rate|Official Cash Rate|1-y Loan Prime Rate)", re.I)
SPEECH_ARCHIVE = ROOT / "data" / "scheduled_speeches.json"


def forex_factory() -> list[dict]:
    try:
        return json.loads(fetch(FF_URL, "CONSENSUS:forexfactory", min_bytes=50))
    except (FetchError, ValueError):
        return []


def _pct(s: str | None) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", s or "")
    return float(m.group(0)) if m else None


def ff_expectations(ff: list[dict], meetings: list[dict]) -> dict:
    """meeting id -> expectation from Forex Factory forecasts (this week only)."""
    out = {}
    by_bank_date = {(m["bank"], m["date"]): m for m in meetings if m["type"] in ("meeting", "lpr")}
    for e in ff:
        bank = CCY_BANK.get(e.get("country"))
        if not bank or not DECISION_TITLES.search(e.get("title", "")):
            continue
        # The ECB's row is the main refinancing rate, which moves one-for-one with
        # the deposit rate shown on the page: only the size of the move is used.
        what = "main refinancing rate " if bank == "ECB" and "Deposit" not in e["title"] else ""
        local = dt.datetime.fromisoformat(e["date"])
        cfg_tz = read_json(ROOT / "config" / "banks.json", {})["banks"][bank]["tz"]
        from zoneinfo import ZoneInfo
        ldate = local.astimezone(ZoneInfo(cfg_tz)).date().isoformat()
        m = by_bank_date.get((bank, ldate))
        fc, prev = _pct(e.get("forecast")), _pct(e.get("previous"))
        if not m or fc is None or prev is None:
            continue
        mv = int(round((fc - prev) * 100))
        label = "Hold" if mv == 0 else f"{mv:+d}bp"
        out[m["id"]] = {"move_bp": mv, "label": label, "basis": f"Consensus forecast {what}{e['forecast']} (previous {e['previous']})",
                        "outlets": ["Forex Factory calendar"], "as_of": dt.datetime.now(SGT).date().isoformat(), "kind": "consensus"}
    return out


def update(expectations: dict, meetings: list[dict], today: dt.date, horizon_days: int = 21, ff: list[dict] | None = None) -> dict:
    """Refresh expectations for upcoming meetings; never overwrite a frozen one."""
    ffx = ff_expectations(ff if ff is not None else forex_factory(), meetings)
    for m in meetings:
        if m["type"] not in ("meeting", "lpr"):
            continue
        d = dt.date.fromisoformat(m["date"])
        cur = expectations.get(m["id"])
        if cur and cur.get("frozen"):
            continue
        if d < today:
            if cur:
                cur["frozen"] = True
            continue
        if (d - today).days > horizon_days:
            continue
        new = ffx.get(m["id"])
        if new:
            expectations[m["id"]] = new
        if d == today and m["id"] in expectations:
            expectations[m["id"]]["frozen"] = True
    return expectations


POLL_DAYS = 7
_DIRS = {1: r"hikes?|hiking|raises?|raising|tighten(?:s|ing)?|increases?", -1: r"cuts?|cutting|lowers?|lowering|eas(?:e|es|ing)|reduc(?:e|es|ing)",
         0: r"holds?|holding|keeps?|keeping|stand(?:s|ing)? pat|unchanged|steady|pauses?|pausing|no change"}
_FORECAST = re.compile(r"\b(?:poll|survey|economists?|analysts?|expected|expect|seen|likely|set|forecast|to (?:" + "|".join(_DIRS.values()) + r"))\b", re.I)
_SURVEY = re.compile(r"\b(?:poll|survey|economists|analysts)\b", re.I)
# Open questions, one person's view, later meetings and market stories are not a consensus.
_NOT_POLL = re.compile(r"\?|\b(?:may|might|could|should|if|next year|20\d\d rate|in 20\d\d|swaps?|traders?|stocks?|shares|yields?|bonds?|peso|rupee|baht|rupiah|"
                       r"won|economist (?:sees|says)|def(?:y|ies|ying)|further|after|surprises?|surprised|minutes|urges?|pressure)\b", re.I)


def read_poll(text: str, bank: str) -> tuple[int, float | None, int | None] | None:
    """(direction, level, size in bp) a preview headline expects, or None."""
    from .rules import AT_LEVEL, banks_in
    if bank not in banks_in(text)[:1] or not _FORECAST.search(text) or _NOT_POLL.search(text) or not re.search(r"\b(?:rates?|OPR|OCR|repo|policy|bps?)\b", text, re.I):
        return None
    dirs = {d for d, rx in _DIRS.items() if re.search(rf"\b(?:{rx})\b", text, re.I)}
    if len(dirs) != 1:
        return None
    lvl, size = AT_LEVEL.search(text), re.search(r"\b(\d{2}(?:\.5)?)[- ]?(?:bps?|basis)", text, re.I)
    return dirs.pop(), float(lvl[1]) if lvl else None, float(size[1]) if size else None


def poll_expectation(m: dict, name: str) -> dict | None:
    """What headlines dated before the meeting day expect: one poll of economists,
    or two outlets, and no headline pointing another way."""
    from . import news
    day = dt.date.fromisoformat(m["date"])
    q = f'"{name}" rate (poll OR economists OR expected OR seen OR likely OR "set to")'
    q += f" after:{day - dt.timedelta(days=POLL_DAYS + 1)} before:{day}"
    try:
        items = news._feed(q, f"NEWS-POLLS:{m['bank']}")
    except FetchError:
        return None
    found = []
    for x in items:
        ts = dt.datetime.fromisoformat(x["ts"])
        # Google stamps items it only has a date for at midnight US Pacific, so the
        # headline can be up to a day later than the stamp: count those a day later.
        d = ts.date() + dt.timedelta(days=1 if ts.astimezone(dt.timezone.utc).strftime("%H:%M") in ("07:00", "08:00") else 0)
        p = read_poll(x["text"], m["bank"]) if d < day else None
        if p:
            found.append((p, x))
    if not found or len({p[0] for p, _ in found}) != 1:
        return None
    outlets = sorted({x["source"].removesuffix(".com") for _, x in found})
    surveys = [x for _, x in found if _SURVEY.search(x["text"])]
    if not surveys and len(outlets) < 2:
        return None
    d = found[0][0][0]
    before = _pct((m.get("rate_before") or "").split("–")[-1])
    sizes = {p[2] for p, _ in found if p[2]} | {round((p[1] - before) * 100, 1) * d for p, _ in found if p[1] is not None and before is not None and (p[1] - before) * d > 0}
    mv = 0 if d == 0 else d * sizes.pop() if len(sizes) == 1 else None
    label = "Hold" if d == 0 else f"{mv:+g}bp" if mv else ("Hike" if d > 0 else "Cut") + " (size not polled)"
    lead = (surveys or [x for _, x in found])[0]
    return {"move_bp": mv, "dir": d, "label": label, "basis": f"{lead['source']}: {lead['text']}"[:160] + (f" (+{len(outlets) - 1} more)" if len(outlets) > 1 else ""),
            "outlets": outlets, "as_of": dt.datetime.now(SGT).date().isoformat(), "kind": "polls"}


def add_polls(expectations: dict, meetings: list[dict], today: dt.date, back_days: int = 0) -> dict:
    """Fill meetings in the next week that Forex Factory has no forecast for.
    back_days also fills past ones, from headlines dated before each meeting."""
    cfg = read_json(ROOT / "config" / "banks.json", {})["banks"]
    lo, hi = (today - dt.timedelta(days=back_days)).isoformat(), (today + dt.timedelta(days=POLL_DAYS)).isoformat()
    for m in meetings:
        cur = expectations.get(m["id"])
        if m["type"] != "meeting" or m["bank"] == "MAS" or not lo <= m["date"] <= hi or (cur and (cur.get("frozen") or cur.get("kind") != "polls")):
            continue
        new = poll_expectation(m, cfg[m["bank"]]["news_name"])
        if new:
            expectations[m["id"]] = dict(new, **({"frozen": True} if m["date"] <= today.isoformat() else {}))
    return expectations


_ECB_NAMES = (r"ECB|Lagarde|Lane|Schnabel|Cipollone|Elderson|Vujčić|Vujcic|Buba|Nagel|Moulin|Panetta|Rehn|Sleijpen|Kazaks|"
              r"Kazāks|Wunsch|Escrivá|Escriva|Stournaras|Makhlouf|Kocher|Kažimír|Kazimir|Šimkus|Simkus|Kaasik|Reinesch|Radev|"
              r"Demarco|Patsalides|Dolenc|Pereira|Žigman|Zigman")


def _is_cb_speech(bank: str, title: str) -> bool:
    """Speeches/testimony/press conferences by central-bank officials only
    (drops e.g. China's statistics bureau 'NBS Press Conference')."""
    if not re.search(r"Speaks|Testifies|Press Conference|Testimony", title):
        return False
    if not re.search(r"\b(Fed|FOMC|ECB|Buba|BOE|MPC|BOJ|RBA|RBNZ|PBOC|PBoC|Gov|Governor|President|Chair|Lagarde|Bailey|Ueda|Bullock)\b", title):
        return False
    return bank != "ECB" or bool(re.search(_ECB_NAMES, title))


def archive_speeches(ff: list[dict]) -> list[dict]:
    """Scheduled G10/China central-bank speeches from the weekly calendar,
    archived so past weeks stay on the calendar."""
    arch = read_json(SPEECH_ARCHIVE, []) or []
    seen = {(x["bank"], x["ts"], x["title"]) for x in arch}
    arch = [x for x in arch if _is_cb_speech(x["bank"], x["title"])]
    seen = {(x["bank"], x["ts"], x["title"]) for x in arch}
    if ff:   # speeches still to come this week: the calendar as it is now replaces what was seen earlier (moved or cancelled)
        now, last = dt.datetime.now(SGT).isoformat(timespec="minutes"), max(dt.datetime.fromisoformat(e["date"]) for e in ff).astimezone(SGT).isoformat(timespec="minutes")
        arch = [x for x in arch if not now < x["ts"] <= last]
        seen = {(x["bank"], x["ts"], x["title"]) for x in arch}
    for e in ff:
        bank = CCY_BANK.get(e.get("country"))
        t = e.get("title", "")
        if not bank or not _is_cb_speech(bank, t):
            continue
        ts = dt.datetime.fromisoformat(e["date"]).astimezone(SGT).isoformat(timespec="minutes")
        key = (bank, ts, t)
        if key not in seen:
            arch.append({"bank": bank, "ts": ts, "title": t, "impact": e.get("impact"), "src": "Forex Factory calendar"})
            seen.add(key)
    arch.sort(key=lambda x: x["ts"])
    write_json(SPEECH_ARCHIVE, arch)
    return arch
