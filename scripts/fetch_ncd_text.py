"""Fetch NCD text from the CMS Coverage API into data/policies/text/*.md.

NCDs are US government works (public domain). The policy JSON files quote this text verbatim,
and a test checks every quote against these files, so re-running this script after CMS updates
an NCD shows exactly which quotes no longer match.

Usage: uv run python scripts/fetch_ncd_text.py
"""

from __future__ import annotations

import html
import json
import re
import urllib.request
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path

API = "https://api.coverage.cms.gov/v1/data/ncd/?ncdid={ncd_id}&ncdver={version}"
MCD_PAGE = (
    "https://www.cms.gov/medicare-coverage-database/view/ncd.aspx?ncdid={ncd_id}&ncdver={version}"
)
OUT_DIR = Path(__file__).resolve().parents[1] / "data" / "policies" / "text"

# (CMS document id, version, output name)
NCDS = [(226, 3, "ncd_240_4"), (169, 2, "ncd_240_2")]


class _Markdown(HTMLParser):
    """Turn the NCD's simple HTML (p, ol, li, strong) into numbered plain-text lines."""

    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []
        self.lists: list[tuple[str, int]] = []  # (numbering type, counter) per open <ol>/<ul>

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("ol", "ul"):
            kind = dict(attrs).get("type") or ("1" if tag == "ol" else "-")
            self.lists.append((kind, 0))
        elif tag == "li" and self.lists:
            kind, count = self.lists[-1]
            count += 1
            self.lists[-1] = (kind, count)
            label = (
                "-" if kind == "-" else (chr(ord("a") + count - 1) if kind == "a" else str(count))
            )
            suffix = "" if kind == "-" else "."
            # \x00 marks one indent level; it survives the whitespace cleanup below.
            self.out.append("\n\n" + "\x00" * (len(self.lists) - 1) + f"{label}{suffix} ")
        elif tag in ("p", "br", "div"):
            self.out.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("ol", "ul") and self.lists:
            self.lists.pop()
            self.out.append("\n\n")
        elif tag == "p":
            self.out.append("\n\n")

    def handle_data(self, data: str) -> None:
        self.out.append(data)


def to_markdown(fragment: str) -> str:
    parser = _Markdown()
    # The API double-escapes its HTML (&lt;p&gt;), so unescape once before parsing.
    parser.feed(html.unescape(fragment or ""))
    text = html.unescape("".join(parser.out)).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip(" \t") for line in text.splitlines()]
    lines = [line.replace("\x00", "   ") for line in lines]
    cleaned: list[str] = []
    for line in lines:
        if line.strip() or (cleaned and cleaned[-1].strip()):
            cleaned.append(line if line.strip() else "")
    return "\n".join(cleaned).strip()


def us_date(value: str) -> str:
    """CMS dates are MM/DD/YYYY; store ISO."""
    return datetime.strptime(value, "%m/%d/%Y").date().isoformat()


def fetch(ncd_id: int, version: int) -> dict[str, object]:
    url = API.format(ncd_id=ncd_id, version=version)
    request = urllib.request.Request(url, headers={"User-Agent": "pa-review-agent/0.1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        record: dict[str, object] = json.load(response)["data"][0]
    return record


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    retrieved = datetime.now(UTC).date().isoformat()
    for ncd_id, version, name in NCDS:
        record = fetch(ncd_id, version)
        header = "\n".join(
            [
                f"# NCD {record['document_display_id']}: {record['title']}",
                "",
                f"- Source: {MCD_PAGE.format(ncd_id=ncd_id, version=version)}",
                f"- Retrieved from: {API.format(ncd_id=ncd_id, version=version)}",
                f"- Version: {record['document_version']}",
                f"- Effective date: {us_date(str(record['effective_date']))}",
                f"- Implementation date: {us_date(str(record['implementation_date']))}",
                f"- Retrieved on: {retrieved}",
                "- Status: US government work (public domain). Text below is unedited except for"
                " HTML-to-text conversion.",
            ]
        )
        body = "\n\n".join(
            to_markdown(str(record.get(field) or ""))
            for field in ("item_service_description", "indications_limitations")
        )
        path = OUT_DIR / f"{name}.md"
        path.write_text(f"{header}\n\n{body}\n", encoding="utf-8")
        print(f"wrote {path.relative_to(OUT_DIR.parents[2])} ({date.today()})")


if __name__ == "__main__":
    main()
