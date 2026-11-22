"""Citation-support judge: does each quote actually support the fact it is cited for?

Citation *validity* (the quote is verbatim in the document) is checked by code. It can't tell
whether "AHI 8 events/hour" supports an AHI of 8 *for the patient*, or whether a quote about a
spouse was pinned on the patient. A second model judges that: **citation support**.

* **A different model family** (Amazon Nova Pro judging Claude): a judge that shares the
  generator's training tends to share its blind spots (``PA_MODEL_JUDGE``, SPEC section 1).
* **The judge is itself measured.** ``build-calibration`` writes 30 items for the owner to label
  (20 genuine citations, 10 deliberately perturbed); ``calibrate`` reports Cohen's kappa
  between the judge and the owner. Below 0.7 the judge prompt needs work (EVAL_SPEC section 8).
  Which items were perturbed is kept in a separate key file, so the owner can label blind.
* **The judge never decides a case.** Its verdicts are a metric in the report, nothing more.

    uv run python -m pa_agent.evals.judge run --results results/<run_id>    # judge a run
    uv run python -m pa_agent.evals.judge build-calibration --results results/<run_id>
    uv run python -m pa_agent.evals.judge calibrate                          # kappa
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from pa_agent.agent.prompts import chat_prompt, fact_guide_name, text_prompt
from pa_agent.config import REPO_ROOT, ModelSpec, Settings, load_models
from pa_agent.data.flatten import build_case_warehouse
from pa_agent.data.warehouse import Warehouse
from pa_agent.evals.metrics import Rate, rate
from pa_agent.evals.run import Estimate, confirm, load_results
from pa_agent.evals.schema import CaseResult
from pa_agent.llm.bedrock import (
    BedrockChat,
    ConverseClient,
    LlmTransport,
    ToolSpec,
    Usage,
    call_cost,
)
from pa_agent.policies.loader import default_policies
from pa_agent.policies.schema import FactData
from pa_agent.tools.local import LocalToolBackend

PROMPT = "citation_judge"
TOOL_NAME = "record_judgments"
BATCH_SIZE = 8
MAX_TOKENS = 1500
CONTEXT_CHARS = 300
CHARS_PER_TOKEN = 3.5
OUT_TOKENS_PER_ITEM = 60

CALIBRATION_CSV = REPO_ROOT / "data" / "cases" / "judge_calibration.csv"
CALIBRATION_KEY = REPO_ROOT / "data" / "cases" / "judge_calibration_key.json"
CALIBRATION_VERDICTS = REPO_ROOT / "data" / "cases" / "judge_calibration_verdicts.jsonl"
CSV_FIELDS = [
    "item_id",
    "case_id",
    "fact",
    "claimed_value",
    "document_id",
    "quote",
    "context",
    "owner_supports",
    "owner_comment",
]
MIN_KAPPA = 0.7  # EVAL_SPEC section 8


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class JudgeItem(_Model):
    item_id: str
    case_id: str
    policy_id: str
    fact: str
    value: FactData | None
    document_id: str
    quote: str
    context: str


class Judgment(_Model):
    item_id: str
    supports: bool
    reason: str
    model_id: str


# ---------------------------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------------------------


def context_around(quote: str, text: str, chars: int = CONTEXT_CHARS) -> str:
    """The document text around the quote, matching whitespace and case loosely."""
    words = quote.split()
    if not words:
        return ""
    pattern = r"\s+".join(re.escape(word) for word in words)
    match = re.search(pattern, text, re.IGNORECASE)
    if match is None:
        return ""
    start, end = max(0, match.start() - chars), min(len(text), match.end() + chars)
    return ("..." if start else "") + text[start:end].strip() + ("..." if end < len(text) else "")


def item_id(result: CaseResult, fact: str, number: int) -> str:
    """Stable within one export: case, repeat, fact and the quote's position for that fact."""
    return f"{result.case_id}#r{result.repeat}#{fact}#{number}"


def items_from_results(results: Sequence[CaseResult], backend: LocalToolBackend) -> list[JudgeItem]:
    """Every verbatim quote in a run. Invalid quotes already fail citation validity."""
    items = []
    for result in results:
        counts: dict[str, int] = defaultdict(int)
        for citation in result.citations:
            if not citation.in_document:
                continue
            document = backend.read_document(citation.document_id)
            counts[citation.fact] += 1
            items.append(
                JudgeItem(
                    item_id=item_id(result, citation.fact, counts[citation.fact]),
                    case_id=result.case_id,
                    policy_id=result.policy_id,
                    fact=citation.fact,
                    value=citation.value,
                    document_id=citation.document_id,
                    quote=citation.quote,
                    context=context_around(citation.quote, document.text) if document else "",
                )
            )
    return items


# ---------------------------------------------------------------------------------------------
# Judging
# ---------------------------------------------------------------------------------------------


def judgments_tool() -> ToolSpec:
    return ToolSpec(
        name=TOOL_NAME,
        description="Record one judgment per citation item.",
        input_schema={
            "type": "object",
            "properties": {
                "judgments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "item_id": {"type": "string"},
                            "supports": {"type": "boolean"},
                            "reason": {"type": "string"},
                        },
                        "required": ["item_id", "supports", "reason"],
                    },
                }
            },
            "required": ["judgments"],
        },
    )


def parse_judgments(
    expected_ids: Sequence[str], raw: dict[str, Any]
) -> list[tuple[str, bool, str]]:
    """Exactly one judgment per item, no extras; anything else goes back for one repair."""
    rows = raw.get("judgments")
    if not isinstance(rows, list):
        raise ValueError("judgments must be a list")
    parsed = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("supports"), bool):
            raise ValueError(f"each judgment needs item_id, a boolean supports and a reason: {row}")
        parsed.append((str(row.get("item_id")), bool(row["supports"]), str(row.get("reason", ""))))
    ids = [item_id for item_id, _, _ in parsed]
    if sorted(ids) != sorted(expected_ids):
        missing = sorted(set(expected_ids) - set(ids))
        extra = sorted(set(ids) - set(expected_ids))
        raise ValueError(f"one judgment per item: missing {missing}, unexpected {extra}")
    return parsed


def _item_text(item: JudgeItem) -> str:
    return (
        f'<item id="{item.item_id}">\nfact: {item.fact}\nclaimed value: {json.dumps(item.value)}\n'
        f"quote: {item.quote}\ncontext: {item.context or '(not available)'}\n</item>"
    )


def _batches(items: Sequence[JudgeItem]) -> list[list[JudgeItem]]:
    by_policy: dict[str, list[JudgeItem]] = defaultdict(list)
    for item in items:
        by_policy[item.policy_id].append(item)
    return [
        group[i : i + BATCH_SIZE]
        for _, group in sorted(by_policy.items())
        for i in range(0, len(group), BATCH_SIZE)
    ]


def _prompt(batch: Sequence[JudgeItem]) -> tuple[str, str]:
    prompt = chat_prompt(PROMPT)
    guide = text_prompt(fact_guide_name(batch[0].policy_id))
    user = prompt.user.substitute(
        definitions=guide.body, items="\n\n".join(_item_text(item) for item in batch)
    )
    return prompt.system.substitute(), user


def judge_items(
    chat: BedrockChat, items: Sequence[JudgeItem]
) -> tuple[list[Judgment], list[Usage]]:
    judgments: list[Judgment] = []
    usage: list[Usage] = []
    for batch in _batches(items):
        system, user = _prompt(batch)
        ids = [item.item_id for item in batch]
        result = chat.structured(
            system=system,
            prompt=user,
            tool=judgments_tool(),
            parse=partial(parse_judgments, ids),
            max_tokens=MAX_TOKENS,
            step="judge",
        )
        usage.extend(result.usage)
        judgments += [
            Judgment(item_id=item_id, supports=supports, reason=reason, model_id=chat.model_id)
            for item_id, supports, reason in result.value
        ]
    return judgments, usage


def estimate_judge_cost(spec: ModelSpec, items: Sequence[JudgeItem]) -> float:
    total = 0.0
    for batch in _batches(items):
        system, user = _prompt(batch)
        tokens_in = int((len(system) + len(user)) / CHARS_PER_TOKEN)
        total += call_cost(spec, tokens_in, OUT_TOKENS_PER_ITEM * len(batch))
    return total


def _key(case_id: str, fact: str, value: object, document_id: str, quote: str) -> str:
    return json.dumps([case_id, fact, value, document_id, quote])


def reuse_verdicts(
    items: Sequence[JudgeItem], earlier: Path
) -> tuple[list[JudgeItem], list[Judgment]]:
    """Split items into (still to judge, verdicts copied from an earlier run's judge file).

    Matched on content (case, fact, claimed value, document, quote), never on item ids, which
    shift when an export changes. A copied verdict takes the new item id.
    """
    previous = {j.item_id: j for j in read_judgments(earlier)}
    by_content: dict[str, Judgment] = {}
    for result in load_results(earlier.parent):
        counts: dict[str, int] = defaultdict(int)
        for citation in result.citations:
            if not citation.in_document:
                continue
            counts[citation.fact] += 1
            verdict = previous.get(item_id(result, citation.fact, counts[citation.fact]))
            if verdict is not None:
                key = _key(
                    result.case_id,
                    citation.fact,
                    citation.value,
                    citation.document_id,
                    citation.quote,
                )
                by_content[key] = verdict
    todo: list[JudgeItem] = []
    copied: list[Judgment] = []
    for item in items:
        key = _key(item.case_id, item.fact, item.value, item.document_id, item.quote)
        if key in by_content:
            copied.append(by_content[key].model_copy(update={"item_id": item.item_id}))
        else:
            todo.append(item)
    return todo, copied


def support_rate(judgments: Sequence[Judgment]) -> Rate | None:
    return rate(sum(j.supports for j in judgments), len(judgments))


# ---------------------------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------------------------


def cohen_kappa(a: Sequence[bool], b: Sequence[bool]) -> float:
    """Agreement beyond chance between two raters: (p_o - p_e) / (1 - p_e)."""
    if len(a) != len(b) or not a:
        raise ValueError("need two equally long, non-empty label lists")
    n = len(a)
    observed = sum(x == y for x, y in zip(a, b, strict=True)) / n
    yes_a, yes_b = sum(a) / n, sum(b) / n
    expected = yes_a * yes_b + (1 - yes_a) * (1 - yes_b)
    if expected == 1:  # both raters gave one label to everything
        return 1.0 if observed == 1 else 0.0
    return (observed - expected) / (1 - expected)


def perturb(
    item: JudgeItem, spec_type: str, values: Sequence[str], rng: random.Random
) -> tuple[FactData, str]:
    """A wrong value for the same quote, so the quote no longer supports the claim."""
    value = item.value
    if spec_type == "number" and isinstance(value, int | float) and not isinstance(value, bool):
        shift = 10 if value < 40 else -10
        return value + shift, f"number shifted by {shift}"
    if spec_type == "date" and isinstance(value, str):
        shifted = date.fromisoformat(value) + timedelta(days=9)
        return shifted.isoformat(), "date shifted by 9 days"
    if spec_type == "boolean" and isinstance(value, bool):
        return (not value), "boolean flipped"
    if spec_type == "enum":
        other = sorted(set(values) - {str(value)})
        return rng.choice(other), "enum swapped"
    if spec_type == "enum_list" and isinstance(value, list):
        other = sorted(set(values) - set(value))
        return [rng.choice(other)], "list value swapped"
    raise ValueError(f"cannot perturb {item.fact} ({spec_type}) value {value!r}")


def build_calibration(
    results: Sequence[CaseResult],
    backend: LocalToolBackend,
    n_genuine: int = 20,
    n_perturbed: int = 10,
    seed: int = 20261121,
) -> tuple[list[dict[str, str]], dict[str, dict[str, Any]]]:
    """CSV rows for the owner (shuffled, no hint of which are perturbed) and the answer key.

    Genuine items are verified citations of found facts, spread across fact names. Perturbed
    items take other verified citations and change the claimed value.
    """
    rng = random.Random(seed)
    specs = {pid: p.facts for pid, p in default_policies().policies.items()}
    verified = {
        (r.case_id, name)
        for r in results
        for name, fact in r.facts.items()
        if fact.status == "found" and fact.verified
    }
    pool = [
        item
        for item in items_from_results(results, backend)
        if (item.case_id, item.fact) in verified
        and specs[item.policy_id][item.fact].source == "llm"
    ]
    by_fact: dict[str, list[JudgeItem]] = defaultdict(list)
    for item in pool:
        by_fact[item.fact].append(item)
    for group in by_fact.values():
        rng.shuffle(group)
    ordered: list[JudgeItem] = []  # round-robin over facts, so every fact type shows up
    while any(by_fact.values()):
        for name in sorted(by_fact):
            if by_fact[name]:
                ordered.append(by_fact[name].pop())
    if len(ordered) < n_genuine + n_perturbed:
        raise ValueError(f"only {len(ordered)} verified citations; need {n_genuine + n_perturbed}")
    genuine = ordered[:n_genuine]
    to_perturb = ordered[n_genuine : n_genuine + n_perturbed]

    rows: list[dict[str, str]] = []
    key: dict[str, dict[str, Any]] = {}
    for item in genuine:
        key[item.item_id] = {"kind": "genuine", "value": item.value}
        rows.append(_csv_row(item, item.value))
    for item in to_perturb:
        spec = specs[item.policy_id][item.fact]
        wrong, how = perturb(item, spec.type, spec.values or [], rng)
        key[item.item_id] = {"kind": "perturbed", "value": item.value, "claimed": wrong, "how": how}
        rows.append(_csv_row(item, wrong))
    rng.shuffle(rows)
    return rows, key


def _csv_row(item: JudgeItem, claimed: FactData | None) -> dict[str, str]:
    return {
        "item_id": item.item_id,
        "case_id": item.case_id,
        "fact": item.fact,
        "claimed_value": json.dumps(claimed),
        "document_id": item.document_id,
        "quote": item.quote,
        "context": item.context,
        "owner_supports": "",
        "owner_comment": "",
    }


def read_calibration(path: Path = CALIBRATION_CSV) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def calibration_items(rows: Sequence[dict[str, str]]) -> list[JudgeItem]:
    policy_of = {name: pid for pid, p in default_policies().policies.items() for name in p.facts}
    return [
        JudgeItem(
            item_id=row["item_id"],
            case_id=row["case_id"],
            policy_id=policy_of[row["fact"]],
            fact=row["fact"],
            value=json.loads(row["claimed_value"]),
            document_id=row["document_id"],
            quote=row["quote"],
            context=row["context"],
        )
        for row in rows
    ]


def owner_label(raw: str) -> bool | None:
    text = raw.strip().lower()
    if text in ("yes", "y", "true", "1"):
        return True
    if text in ("no", "n", "false", "0"):
        return False
    return None


class Calibration(_Model):
    labeled: int
    total: int
    kappa: float | None
    agreement: Rate | None
    judge_vs_key: Rate | None  # judge against the construction key (a sanity check, not kappa)


def calibration_summary(
    rows: Sequence[dict[str, str]], key: dict[str, dict[str, Any]], judgments: Sequence[Judgment]
) -> Calibration:
    verdict = {j.item_id: j.supports for j in judgments}
    pairs = [
        (label, verdict[row["item_id"]])
        for row in rows
        if (label := owner_label(row["owner_supports"])) is not None and row["item_id"] in verdict
    ]
    vs_key = [
        (key[item_id]["kind"] == "genuine") == supports
        for item_id, supports in verdict.items()
        if item_id in key
    ]
    return Calibration(
        labeled=sum(owner_label(row["owner_supports"]) is not None for row in rows),
        total=len(rows),
        kappa=cohen_kappa([o for o, _ in pairs], [j for _, j in pairs]) if pairs else None,
        agreement=rate(sum(o == j for o, j in pairs), len(pairs)),
        judge_vs_key=rate(sum(vs_key), len(vs_key)),
    )


# ---------------------------------------------------------------------------------------------
# Files and CLI
# ---------------------------------------------------------------------------------------------


def write_judgments(path: Path, judgments: Sequence[Judgment]) -> None:
    path.write_text("".join(j.model_dump_json() + "\n" for j in judgments), encoding="utf-8")


def read_judgments(path: Path) -> list[Judgment]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [Judgment.model_validate_json(line) for line in lines if line.strip()]


def _chat(
    model: str, settings: Settings, client: ConverseClient | LlmTransport | None
) -> BedrockChat:
    from pa_agent.llm.bedrock import make_bedrock_client

    return BedrockChat(client or make_bedrock_client(settings), load_models().models[model])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Citation-support judge.")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="judge every verbatim quote in a run")
    run.add_argument("--results", type=Path, required=True)
    run.add_argument(
        "--reuse",
        type=Path,
        default=None,
        help="an earlier run's judge.jsonl: verdicts for identical quotes are copied, not re-paid",
    )
    build = sub.add_parser("build-calibration", help="write the 30-item owner labeling sheet")
    build.add_argument("--results", type=Path, required=True)
    build.add_argument("--force", action="store_true", help="overwrite even if labels exist")
    calibrate = sub.add_parser("calibrate", help="judge the calibration items and report kappa")
    calibrate.add_argument("--rejudge", action="store_true")
    for command in (run, calibrate):
        command.add_argument("--model", default=None, help="judge alias (default PA_MODEL_JUDGE)")
        command.add_argument("--yes", action="store_true")
        command.add_argument("--max-usd", type=float, default=1.0)
    args = parser.parse_args(argv)
    settings = Settings()

    warehouse = Warehouse(build_case_warehouse())
    backend = LocalToolBackend(warehouse)
    try:
        if args.command == "build-calibration":
            if CALIBRATION_CSV.exists() and not args.force:
                labeled = [
                    r for r in read_calibration() if owner_label(r["owner_supports"]) is not None
                ]
                if labeled:
                    raise SystemExit(f"{CALIBRATION_CSV} already has {len(labeled)} owner labels")
            rows, key = build_calibration(load_results(args.results), backend)
            with CALIBRATION_CSV.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
                writer.writeheader()
                writer.writerows(rows)
            CALIBRATION_KEY.write_text(json.dumps(key, indent=1) + "\n", encoding="utf-8")
            print(f"Wrote {CALIBRATION_CSV} ({len(rows)} items) and {CALIBRATION_KEY}")
            return 0

        model = args.model or settings.pa_model_judge
        spec = load_models().models[model]
        reused: list[Judgment] = []
        if args.command == "run":
            items = items_from_results(load_results(args.results), backend)
            out = args.results / "judge.jsonl"
            if args.reuse is not None:
                items, reused = reuse_verdicts(items, args.reuse)
                print(f"Reused {len(reused)} verdicts from {args.reuse}")
        else:
            rows = read_calibration()
            items = calibration_items(rows)
            out = CALIBRATION_VERDICTS
            if out.exists() and not args.rejudge:
                items = []
        if items:
            cost = estimate_judge_cost(spec, items)
            confirm(
                Estimate(cost / len(items), cost, f"{len(items)} items"), args.max_usd, args.yes
            )
            judgments, usage = judge_items(_chat(model, settings, None), items)
            write_judgments(out, [*reused, *judgments])
            print(
                f"Judged {len(judgments)} items with {spec.model_id}: "
                f"${sum(u.cost_usd for u in usage):.4f}; wrote {out}"
            )
        if reused and not items:
            write_judgments(out, reused)
        judgments = read_judgments(out)
        if args.command == "run":
            print(f"Citation support: {support_rate(judgments)}")
        else:
            key = json.loads(CALIBRATION_KEY.read_text(encoding="utf-8"))
            summary = calibration_summary(read_calibration(), key, judgments)
            print(summary.model_dump_json(indent=1))
            if summary.kappa is not None and summary.kappa < MIN_KAPPA:
                print(
                    f"kappa {summary.kappa:.2f} < {MIN_KAPPA}: revise the judge prompt",
                    file=sys.stderr,
                )
    finally:
        warehouse.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
