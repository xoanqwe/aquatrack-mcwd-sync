import json
import os
import re
from datetime import datetime, timezone
from urllib.request import Request, urlopen

import firebase_admin
from firebase_admin import credentials, firestore

MCWD_URL = (
    "https://www.mcwd.gov.ph/ords/production/r/mcwd-website/"
    "news?clear=55&p55_news_selected=interruption"
)

MANDAUE_BARANGAYS = [
    "Alang-alang", "Bakilid", "Banilad", "Basak", "Cabancalan", "Cambaro",
    "Canduman", "Casili", "Casuntingan", "Centro", "Cubacub", "Guizo",
    "Ibabao-Estancia", "Jagobiao", "Labogon", "Looc", "Maguikay", "Mantuyong",
    "Opao", "Pagsabungan", "Paknaan", "Subangdaku", "Tabok", "Tawason",
    "Tingub", "Tipolo", "Umapad",
]


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def fetch_page_text(url: str) -> str:
    req = Request(url, headers={"User-Agent": "AquaTrackBot/1.0"})
    with urlopen(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", text)


def main() -> None:
    sa_json = os.environ["FIREBASE_SERVICE_ACCOUNT"]
    cred = credentials.Certificate(json.loads(sa_json))
    firebase_admin.initialize_app(cred)
    db = firestore.client()

    page_text = fetch_page_text(MCWD_URL)
    norm_page = normalize(page_text)

    segments = re.split(r"AA\s*:", page_text, flags=re.IGNORECASE)[1:]
    matched: dict[str, str] = {}

    for seg in segments:
        snippet = seg[:300].strip()
        norm_seg = normalize(snippet)
        mentions_mandaue = "mandaue" in norm_seg
        for brgy in MANDAUE_BARANGAYS:
            norm_brgy = normalize(brgy)
            if norm_brgy in norm_seg or (mentions_mandaue and norm_brgy in norm_page):
                matched[brgy] = snippet

    col = db.collection("advisories")
    now = datetime.now(timezone.utc).isoformat()

    for doc in col.where("active", "==", True).stream():
        brgy_id = doc.id
        if brgy_id not in matched:
            doc.reference.set(
                {"barangay": brgy_id, "active": False, "updatedAt": now},
                merge=True,
            )

    for brgy, snippet in matched.items():
        col.document(brgy).set(
            {
                "barangay": brgy,
                "active": True,
                "status": "Interruption",
                "message": snippet,
                "source": "MCWD",
                "updatedAt": now,
            },
            merge=True,
        )


if __name__ == "__main__":
    main()
