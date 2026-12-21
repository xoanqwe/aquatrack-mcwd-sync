import datetime as dt
import html
import json
import os
import re
import urllib.request
from typing import Dict, List, Optional, Tuple

import firebase_admin
from firebase_admin import credentials, firestore

MCWD_URL = "https://mcwd.gov.ph/water-service-interruptions/"
FRESHNESS_HOURS = int(os.environ.get("MCWD_FRESHNESS_HOURS", "48"))

MANDAUE_BARANGAYS: List[str] = [
    "Alang-alang",
    "Bakilid",
    "Banilad",
    "Basak",
    "Cabancalan",
    "Cambaro",
    "Canduman",
    "Casili",
    "Casuntingan",
    "Centro (Poblacion)",
    "Cubacub",
    "Guizo",
    "Ibabao-Estancia",
    "Jagobiao",
    "Labogon",
    "Looc",
    "Maguikay",
    "Mantuyong",
    "Opao",
    "Pagsabungan",
    "Paknaan",
    "Subangdaku",
    "Tabok",
    "Tingub",
    "Tipolo",
    "Umapad",
]

# Aliases help catch spelling variants in MCWD notices while normalizing to your doc IDs.
BARANGAY_ALIASES: Dict[str, str] = {
    "cabangcalan": "Cabancalan",
    "cabancalan": "Cabancalan",
    "poblacion": "Centro (Poblacion)",
    "centro": "Centro (Poblacion)",
    "ibabao": "Ibabao-Estancia",
    "estancia": "Ibabao-Estancia",
}

RESOLVED_WORDS = re.compile(
    r"\b(restored|resumed|completed|resolved|normal\s+water\s+supply|water\s+has\s+been\s+restored)\b",
    re.IGNORECASE,
)

MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def init_firestore() -> firestore.Client:
    raw_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not raw_json:
        raise RuntimeError("Missing FIREBASE_SERVICE_ACCOUNT environment variable.")

    service_account_info = json.loads(raw_json)
    if not firebase_admin._apps:
        cred = credentials.Certificate(service_account_info)
        firebase_admin.initialize_app(cred)
    return firestore.client()


def fetch_html(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def strip_tags(raw_html: str) -> str:
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"</(p|li|tr|div|h[1-6]|article|section)>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"[ \t\r\f\v]+", " ", cleaned)
    cleaned = re.sub(r"\n\s*\n+", "\n", cleaned)
    return cleaned.strip()


def extract_notice_blocks(page_html: str) -> List[str]:
    # Split on common card/article containers first, then fall back to paragraphs/lines.
    blocks = re.findall(
        r"<(?:article|li|tr|div)[^>]*(?:advisory|notice|interruption|post|card|item)[^>]*>.*?</(?:article|li|tr|div)>",
        page_html,
        flags=re.S | re.I,
    )
    candidates = [strip_tags(b) for b in blocks if strip_tags(b)]
    if candidates:
        return candidates

    full_text = strip_tags(page_html)
    return [line.strip() for line in full_text.splitlines() if len(line.strip()) > 25]


def parse_latest_date(text: str, now_utc: dt.datetime) -> Optional[dt.datetime]:
    dates: List[dt.datetime] = []

    # Match e.g. "December 21, 2026" or "Dec 21 2026"
    for m in re.finditer(
        r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
        text,
    ):
        month_key = m.group(1).lower()
        if month_key not in MONTHS:
            continue
        month = MONTHS[month_key]
        day = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now_utc.year
        try:
            parsed = dt.datetime(year, month, day, 23, 59, tzinfo=dt.timezone.utc)
            # If no explicit year and date looks > 180 days in the future, assume previous year.
            if not m.group(3) and (parsed - now_utc).days > 180:
                parsed = dt.datetime(year - 1, month, day, 23, 59, tzinfo=dt.timezone.utc)
            dates.append(parsed)
        except ValueError:
            continue

    # Match ISO or MM/DD/YYYY dates
    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        try:
            dates.append(
                dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 23, 59, tzinfo=dt.timezone.utc)
            )
        except ValueError:
            continue

    return max(dates) if dates else None


def is_fresh_mandaue_notice(block: str, now_utc: dt.datetime, cutoff: dt.datetime) -> bool:
    if "mandaue" not in block.lower():
        return False
    if RESOLVED_WORDS.search(block):
        return False

    notice_dt = parse_latest_date(block, now_utc)
    # Require a parseable date inside the freshness window so undated archive/APEX noise doesn't linger.
    if notice_dt is None:
        return False
    return notice_dt >= cutoff


def match_barangays(block: str) -> List[str]:
    lowered = block.lower()
    matched = set()

    for alias, canonical in BARANGAY_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", lowered):
            matched.add(canonical)

    for b in MANDAUE_BARANGAYS:
        base = re.sub(r"\s*\(.*?\)", "", b).strip().lower()
        if re.search(rf"\b{re.escape(base)}\b", lowered):
            matched.add(b)

    return sorted(matched)


def collect_active_advisories(html_text: str) -> Tuple[Dict[str, str], int]:
    now_utc = dt.datetime.now(dt.timezone.utc)
    cutoff = now_utc - dt.timedelta(hours=FRESHNESS_HOURS)

    blocks = extract_notice_blocks(html_text)
    active_messages: Dict[str, str] = {}
    fresh_blocks = 0

    for block in blocks:
        if not is_fresh_mandaue_notice(block, now_utc, cutoff):
            continue
        fresh_blocks += 1
        compact_msg = re.sub(r"\s+", " ", block).strip()[:280]
        for barangay in match_barangays(block):
            if barangay not in active_messages:
                active_messages[barangay] = compact_msg

    return active_messages, fresh_blocks


def sync_firestore(db: firestore.Client, active_messages: Dict[str, str]) -> None:
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    col = db.collection("advisories")

    batch = db.batch()
    ops = 0

    for barangay in MANDAUE_BARANGAYS:
        doc_ref = col.document(barangay)
        if barangay in active_messages:
            payload = {
                "active": True,
                "barangay": barangay,
                "message": active_messages[barangay],
                "source": "MCWD",
                "status": "Interruption",
                "updatedAt": now_iso,
            }
        else:
            payload = {
                "active": False,
                "barangay": barangay,
                "message": "",
                "source": "MCWD",
                "status": "Normal",
                "updatedAt": now_iso,
            }

        batch.set(doc_ref, payload, merge=True)
        ops += 1

        if ops >= 400:
            batch.commit()
            batch = db.batch()
            ops = 0

    if ops > 0:
        batch.commit()


def main() -> None:
    db = init_firestore()
    html_text = fetch_html(MCWD_URL)
    active_messages, fresh_blocks = collect_active_advisories(html_text)
    sync_firestore(db, active_messages)
    print(
        f"Synced {len(MANDAUE_BARANGAYS)} barangays. "
        f"Fresh Mandaue blocks: {fresh_blocks}. "
        f"Active interruptions: {sorted(active_messages.keys())}"
    )


if __name__ == "__main__":
    main()
