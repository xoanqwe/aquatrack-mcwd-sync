import datetime as dt
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

import firebase_admin
from firebase_admin import credentials, firestore

MCWD_URLS: List[str] = [
    u.strip()
    for u in os.environ.get(
        "MCWD_URLS",
        "https://www.mcwd.gov.ph/ords/production/r/mcwd-website/news?clear=55&p55_news_selected=interruption",
    ).split(",")
    if u.strip()
]

FRESHNESS_HOURS = int(os.environ.get("MCWD_FRESHNESS_HOURS", "48"))
ALLOW_FUTURE_DAYS = int(os.environ.get("MCWD_ALLOW_FUTURE_DAYS", "7"))
MAX_RETRIES = int(os.environ.get("MCWD_MAX_RETRIES", "3"))

# Canonical 27 barangays of Mandaue City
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
    "Tawason",
    "Tingub",
    "Tipolo",
    "Umapad",
]

BARANGAY_ALIASES: Dict[str, str] = {
    "cabangcalan": "Cabancalan",
    "cabancalan": "Cabancalan",
    "poblacion": "Centro (Poblacion)",
    "centro": "Centro (Poblacion)",
    "ibabao": "Ibabao-Estancia",
    "estancia": "Ibabao-Estancia",
    "subangdaku": "Subangdaku",
    "subang daku": "Subangdaku",
}

RESOLVED_RE = re.compile(
    r"\b(restored|resumed|completed|resolved|water\s+has\s+been\s+restored|supply\s+normalized)\b",
    re.IGNORECASE,
)

INTERRUPTION_RE = re.compile(
    r"\b(interruption|interruptions|no\s+water|water\s+service|leak\s+repair|valve|pipe|maintenance|advisory|low\s+pressure)\b",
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


def fetch_html_with_retry(url: str, timeout: int = 25) -> Tuple[Optional[str], Optional[str]]:
    last_err: Optional[str] = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                if len(body.strip()) < 200:
                    last_err = f"Short/empty response ({len(body)} bytes)"
                    continue
                return body, None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = f"Attempt {attempt}/{MAX_RETRIES} failed: {exc}"
    return None, last_err


def strip_tags(raw_html: str) -> str:
    cleaned = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"</(p|li|tr|h[1-6]|article|section|td|th)>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"[ \t\r\f\v]+", " ", cleaned)
    cleaned = re.sub(r"\n\s*\n+", "\n", cleaned)
    return cleaned.strip()


def extract_notice_chunks(page_html: str) -> List[str]:
    chunks: List[str] = []

    # Prefer semantic blocks first
    for tag in ("article", "tr", "li"):
        matches = re.findall(rf"<{tag}[^>]*>.*?</{tag}>", page_html, flags=re.S | re.I)
        for m in matches:
            text = strip_tags(m)
            if len(text) >= 35 and INTERRUPTION_RE.search(text):
                chunks.append(text)

    if chunks:
        return chunks

    # Fallback: group nearby lines into sliding windows so multi-line notices stay together
    lines = [ln.strip() for ln in strip_tags(page_html).splitlines() if len(ln.strip()) > 15]
    for i in range(len(lines)):
        window = " ".join(lines[i : i + 4])
        if "mandaue" in window.lower() and INTERRUPTION_RE.search(window):
            chunks.append(window)
    return chunks


def parse_dates(text: str, now_utc: dt.datetime) -> List[dt.datetime]:
    dates: List[dt.datetime] = []

    for m in re.finditer(
        r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
        text,
    ):
        month = MONTHS.get(m.group(1).lower())
        if not month:
            continue
        day = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now_utc.year
        try:
            d = dt.datetime(year, month, day, 23, 59, tzinfo=dt.timezone.utc)
            if not m.group(3) and (d - now_utc).days > 180:
                d = dt.datetime(year - 1, month, day, 23, 59, tzinfo=dt.timezone.utc)
            dates.append(d)
        except ValueError:
            continue

    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        try:
            dates.append(
                dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 23, 59, tzinfo=dt.timezone.utc)
            )
        except ValueError:
            continue

    return dates


def is_fresh_mandaue_notice(chunk: str, now_utc: dt.datetime) -> Tuple[bool, Optional[str]]:
    lower = chunk.lower()
    if "mandaue" not in lower:
        return False, None
    if RESOLVED_RE.search(chunk):
        return False, None

    dates = parse_dates(chunk, now_utc)
    if not dates:
        return False, None

    latest = max(dates)
    earliest_allowed = now_utc - dt.timedelta(hours=FRESHNESS_HOURS)
    latest_allowed = now_utc + dt.timedelta(days=ALLOW_FUTURE_DAYS)

    if earliest_allowed <= latest <= latest_allowed:
        return True, latest.date().isoformat()
    return False, None


def match_barangays(chunk: str) -> List[str]:
    lower = chunk.lower()
    matched = set()

    for alias, canonical in BARANGAY_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", lower):
            matched.add(canonical)

    for b in MANDAUE_BARANGAYS:
        base = re.sub(r"\s*\(.*?\)", "", b).strip().lower()
        if re.search(rf"\b{re.escape(base)}\b", lower):
            matched.add(b)

    return sorted(matched)


def collect_active_advisories() -> Tuple[Dict[str, Dict[str, str]], int, List[str]]:
    now_utc = dt.datetime.now(dt.timezone.utc)
    active_by_barangay: Dict[str, Dict[str, str]] = {}
    fresh_chunks = 0
    errors: List[str] = []
    any_fetched = False

    for url in MCWD_URLS:
        page_html, err = fetch_html_with_retry(url)
        if err or not page_html:
            errors.append(f"{url}: {err or 'empty'}")
            continue
        any_fetched = True

        for chunk in extract_notice_chunks(page_html):
            fresh, notice_date = is_fresh_mandaue_notice(chunk, now_utc)
            if not fresh:
                continue
            fresh_chunks += 1
            compact = re.sub(r"\s+", " ", chunk).strip()[:280]
            digest = hashlib.sha256(compact.encode("utf-8")).hexdigest()[:12]

            for barangay in match_barangays(chunk):
                if barangay not in active_by_barangay:
                    active_by_barangay[barangay] = {
                        "message": compact,
                        "noticeDate": notice_date or "",
                        "sourceUrl": url,
                        "contentHash": digest,
                    }

    if not any_fetched:
        raise RuntimeError("All MCWD sources failed to fetch: " + " | ".join(errors))

    return active_by_barangay, fresh_chunks, errors


def sync_firestore(
    db: firestore.Client,
    active_by_barangay: Dict[str, Dict[str, str]],
    fetch_warnings: List[str],
) -> None:
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    col = db.collection("advisories")

    batch = db.batch()
    ops = 0

    for barangay in MANDAUE_BARANGAYS:
        doc_ref = col.document(barangay)
        info = active_by_barangay.get(barangay)

        if info:
            payload = {
                "active": True,
                "barangay": barangay,
                "status": "Interruption",
                "message": info["message"],
                "noticeDate": info["noticeDate"],
                "source": "MCWD",
                "sourceUrl": info["sourceUrl"],
                "contentHash": info["contentHash"],
                "syncWarnings": fetch_warnings,
                "updatedAt": now_iso,
            }
        else:
            payload = {
                "active": False,
                "barangay": barangay,
                "status": "Normal",
                "message": "",
                "noticeDate": "",
                "source": "MCWD",
                "contentHash": "",
                "syncWarnings": fetch_warnings,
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
    active_by_barangay, fresh_chunks, warnings = collect_active_advisories()
    sync_firestore(db, active_by_barangay, warnings)
    print(
        f"Synced {len(MANDAUE_BARANGAYS)} barangays. "
        f"Fresh Mandaue chunks: {fresh_chunks}. "
        f"Active interruptions: {sorted(active_by_barangay.keys())}. "
        f"Warnings: {len(warnings)}"
    )


if __name__ == "__main__":
    main()
