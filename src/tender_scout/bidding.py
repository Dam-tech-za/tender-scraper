"""Helpers for the daily bid desk: pick today's tenders and fetch + read their documents.

The bid desk itself (reading requirements, drafting packs, OneDrive, email) is done by the
scheduled Claude session following bidding/PLAYBOOK.md; this module gives it reliable building blocks.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from tender_scout.config import get_settings
from tender_scout.http import HttpClient
from tender_scout.models import Tender
from tender_scout.utils import now_sast

logger = logging.getLogger(__name__)

MAX_DOC_BYTES = 40 * 1024 * 1024


def load_bidding() -> dict[str, Any]:
    with (get_settings().config_dir / "bidding.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def register_uids(register_csv: str) -> set[str]:
    """uids already in the OneDrive Bid Register (any status), so they are never packed twice."""
    reader = csv.DictReader(io.StringIO(register_csv))
    return {row["uid"].strip() for row in reader if (row.get("uid") or "").strip()}


@dataclass
class Pick:
    tender: Tender
    action: str  # "pack" (full pack today) | "brief" (closes too soon: one line) | "queued" (pack on a later day)
    why: str


def shortlist(tenders: list[Tender], *, done: set[str], cfg: dict[str, Any], now: datetime | None = None) -> list[Pick]:
    now = now or now_sast()
    sc = cfg.get("shortlist") or {}
    bands = set(sc.get("bands") or ["Hot", "Strong"])
    limit = int(sc.get("full_packs_per_day", 3))
    min_days = int(sc.get("min_days_to_closing", 4))
    picks: list[Pick] = []
    packs = 0
    for t in sorted(tenders, key=lambda t: (-t.score, t.closing_at or now + timedelta(days=999))):
        if t.uid in done or t.band not in bands or "briefing_missed" in t.flags:
            continue
        if sc.get("skip_cidb_required", True) and "cidb_required" in t.flags:
            continue
        if t.closing_at and t.closing_at <= now:
            continue
        if t.closing_at and t.closing_at - now < timedelta(days=min_days):
            picks.append(Pick(t, "brief", f"closes {t.closing_at:%d %b %H:%M}: too soon for a full pack"))
            continue
        if packs < limit:
            picks.append(Pick(t, "pack", f"{t.band} {t.score}"))
            packs += 1
        else:
            # Not registered: it comes back tomorrow, until it gets a pack or closes too soon.
            picks.append(Pick(t, "queued", "over today's pack limit; queued for the next run"))
    return picks


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip()[:120] or "document"


def fetch_documents(tender: Tender, out_dir: Path, client: HttpClient | None = None) -> list[dict[str, Any]]:
    """Download every tender document and extract PDF text next to it (<name>.txt).

    Returns one entry per document with its local path, size, page count and whether text was
    found (scanned PDFs have none and must be read as images).
    """
    from pypdf import PdfReader  # optional dependency: pip install -e ".[bid]"

    out_dir.mkdir(parents=True, exist_ok=True)
    own = client is None
    client = client or HttpClient(allowed_hosts={"www.etenders.gov.za"}, timeout=120, retries=2, delay=0.5)
    results = []
    try:
        for doc in tender.documents:
            entry: dict[str, Any] = {"name": doc.name, "url": doc.url}
            try:
                data = client.request("GET", doc.url).content
                if len(data) > MAX_DOC_BYTES:
                    raise ValueError(f"document larger than {MAX_DOC_BYTES // 1024 // 1024} MB")
                path = out_dir / _safe_name(doc.name)
                path.write_bytes(data)
                entry.update(path=str(path), bytes=len(data))
                if data[:4] == b"%PDF":
                    reader = PdfReader(io.BytesIO(data))
                    text = "\n\n".join(f"--- page {i + 1} ---\n{p.extract_text() or ''}" for i, p in enumerate(reader.pages))
                    path.with_suffix(path.suffix + ".txt").write_text(text, encoding="utf-8")
                    entry.update(pages=len(reader.pages), text_chars=len(text.strip()), scanned=len(re.sub(r"--- page \d+ ---", "", text).strip()) < 200)
            except Exception as exc:  # noqa: BLE001
                entry["error"] = f"{type(exc).__name__}: {exc}"
                logger.warning("Document %s failed: %s", doc.name, exc)
            results.append(entry)
    finally:
        if own:
            client.close()
    return results
