"""Extract CMS esMD reason codes and statements from the official PDFs into JSON.

The PDFs (dated June 9, 2025) are downloaded once into data/raw/cms/ and checked against pinned
SHA-256 hashes, so a silently updated PDF can't change the codes without anyone noticing.

Usage: uv run --with pypdf python scripts/extract_reason_codes.py
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from pathlib import Path

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw" / "cms"
OUT_DIR = ROOT / "data" / "policies" / "reason_codes"

DOCUMENTS = {
    "cpap": {
        "url": "https://www.cms.gov/files/document/esmd-continuous-positive-airway-pressure-cpap-reason-codes-and-statements.pdf",
        "sha256": "16f565f683be9d43cce14acffd7355d9522eafcb07bfe9bff858dca2358f88aa",
        "title": "Continuous Positive Airway Pressure (CPAP) Reason Codes and Statements",
    },
    "oxygen": {
        "url": "https://www.cms.gov/files/document/home-oxygen-therapy-reason-codes-and-statements.pdf",
        "sha256": "c6ea64a883125438286657908173f2b798768580d23dc3449588ddab59857086",
        "title": "Home Oxygen Therapy Reason Codes and Statements",
    },
}
DOCUMENT_DATE = "2025-06-09"

CODE = re.compile(r"^(CP\d{3}|OX\d{3}|GEX\d{2})\b\s*(.*)$")
# Annotations printed beside a code, e.g. "CP102 (For RAC Reviews)", "GEX19 (Effective 10/01/2021)".
NOTE_PARTS = re.compile(r"^(\(For RAC|Reviews\)|\(Effective|\d{2}/\d{2}/\d{4}\))$")
NOISE = re.compile(r"^(Reason|Code|June 9, 2025|\*Updated.*|----- page.*|\(For Transmission.*)$")


def download(name: str, url: str, sha256: str) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"{name}_reason_codes.pdf"
    if not path.exists():
        request = urllib.request.Request(url, headers={"User-Agent": "pa-review-agent/0.1"})
        with urllib.request.urlopen(request, timeout=60) as response:
            path.write_bytes(response.read())
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != sha256:
        raise SystemExit(f"{path.name}: SHA-256 {digest} does not match the pinned hash")
    return path


def section_name(line: str) -> str | None:
    """Table section headers are all caps, sometimes behind a bookmark label like '0B'."""
    text = re.sub(r"^(\d+B\s*|Code\s+)", "", line)
    # Statement fragments such as "(LCD) L33718." are also all caps; headers never start with
    # "(" or end with ".".
    if text.startswith("(") or text.endswith("."):
        return None
    if len(text) > 3 and not re.search(r"[a-z]", text) and re.search(r"[A-Z]{3}", text):
        return text
    return None


def parse(path: Path, title: str) -> dict[str, dict[str, str | None]]:
    lines: list[str] = []
    for page in PdfReader(path).pages:
        for raw in page.extract_text().splitlines():
            line = re.sub(r"\s+", " ", raw).strip()
            if line and line != title and not NOISE.match(line):
                lines.append(line)

    codes: dict[str, dict[str, str | None]] = {}
    section: str | None = None
    current: str | None = None
    note: list[str] = []
    for line in lines:
        match = CODE.match(line)
        if match:
            current, note = match.group(1), []
            codes[current] = {"section": section, "statement": match.group(2), "note": None}
            continue
        header = section_name(line)
        if header:
            section, current = header, None
            continue
        if current is None:
            continue
        if NOTE_PARTS.match(line):
            note.append(line)
            codes[current]["note"] = " ".join(note)
            continue
        statement = codes[current]["statement"] or ""
        codes[current]["statement"] = f"{statement} {line}".strip()
    return codes


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, document in DOCUMENTS.items():
        path = download(name, document["url"], document["sha256"])
        output = {
            "title": document["title"],
            "source_url": document["url"],
            "document_date": DOCUMENT_DATE,
            "sha256": document["sha256"],
            "codes": parse(path, document["title"]),
        }
        out = OUT_DIR / f"{name}.json"
        out.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {out.relative_to(ROOT)}: {len(output['codes'])} codes")


if __name__ == "__main__":
    main()
