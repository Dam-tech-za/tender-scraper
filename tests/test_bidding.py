from datetime import timedelta

import httpx

from tender_scout import bidding
from tender_scout.http import HttpClient
from tender_scout.models import Document
from tests.conftest import NOW, make_tender

CFG = {"shortlist": {"bands": ["Hot", "Strong"], "full_packs_per_day": 2, "min_days_to_closing": 4, "skip_cidb_required": True}}


def t(uid, score, band="Hot", days=14, flags=()):
    return make_tender(uid=uid, score=score, band=band, closing_at=NOW + timedelta(days=days), flags=list(flags))


def test_shortlist_rules():
    tenders = [
        t("a", 90),
        t("b", 85),
        t("c", 80),  # over the daily limit -> queued for tomorrow
        t("d", 95, days=2),  # closes too soon -> brief
        t("e", 99, flags=["briefing_missed"]),  # can't bid
        t("f", 99, flags=["cidb_required"]),  # JV lead only
        t("g", 50, band="Possible"),  # below the bands
        t("done", 99),  # already in the register
    ]
    picks = bidding.shortlist(tenders, done={"done"}, cfg=CFG, now=NOW)
    assert [(p.tender.uid, p.action) for p in picks] == [("d", "brief"), ("a", "pack"), ("b", "pack"), ("c", "queued")]


def test_register_uids():
    csv_text = "uid,tender_no,status\netenders:1,T1,Pack ready\n,blank,\netenders:2,T2,Declined\n"
    assert bidding.register_uids(csv_text) == {"etenders:1", "etenders:2"}


def test_bidding_config_loads():
    cfg = bidding.load_bidding()
    assert cfg["pricing"]["markup_percent"] == 20
    assert cfg["shortlist"]["full_packs_per_day"] == 3
    assert "company" not in cfg and "onedrive" not in cfg  # company data stays out of the repo


def _pdf_bytes(text: str) -> bytes:
    """Smallest valid one-page PDF with a text layer."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return out


def test_fetch_documents(tmp_path):
    pdf = _pdf_bytes("BILL OF QUANTITIES 50 bags cement " * 10)

    def handler(request: httpx.Request) -> httpx.Response:
        if "bad" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, content=pdf)

    client = HttpClient(client=httpx.Client(transport=httpx.MockTransport(handler)), delay=0, retries=0)
    tender = make_tender(
        documents=[
            Document(name="RFQ: cement/sand.pdf", url="https://www.etenders.gov.za/home/Download?blobName=a.pdf"),
            Document(name="missing.pdf", url="https://www.etenders.gov.za/home/Download?blobName=bad.pdf"),
        ]
    )
    results = bidding.fetch_documents(tender, tmp_path, client=client)
    ok, bad = results
    assert ok["pages"] == 1 and not ok["scanned"]
    assert "cement" in (tmp_path / "RFQ_ cement_sand.pdf.txt").read_text()
    assert "error" in bad
