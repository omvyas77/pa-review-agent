"""The held-out hard set: real-world chart patterns where keyword rules break.

The 70-case set was generated from specs with exact required phrases, so a rules-only
baseline gets every case right. This set is built to look like real charts instead:
abbreviations, templated review of systems, family history, positional AHI tables, split-night
studies, blood gas shorthand, non-ISO dates, a DME supplier named only by its company name.

    uv run python -m pa_agent.casegen.hard estimate    # cost of writing the variant notes
    uv run python -m pa_agent.casegen.hard generate    # asks first; reruns skip finished notes
    uv run python -m pa_agent.casegen.hard build       # bundles, labels and index ($0)

Where the content comes from:

* ``data/cases/hard/specs.yaml`` holds every case: demographics, structured results,
  documents and the hand-written label. Reports and the 18 anchor visit notes are written out
  in full there.
* The 36 variant visit notes are written by Claude Haiku 4.5 around **fixed sentences** taken
  from the spec (the trap, the values, the plan). Code checks that every fixed sentence appears
  word for word and that the rest of the note holds no digit and no label-relevant term. So the
  model adds realistic surrounding text, but it can't change what the label depends on.
* Labels come from the spec, never from the system under test.

Each finished note is saved with the SHA-256 of its spec, so a rerun skips it, and a changed
spec makes ``build`` refuse a stale note instead of using it.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pa_agent.agent.prompts import chat_prompt
from pa_agent.agent.structured import age_on
from pa_agent.config import REPO_ROOT, Settings, load_models
from pa_agent.fhir.pas import build_request_bundle, full_url
from pa_agent.llm.bedrock import BedrockChat, Usage, call_cost
from pa_agent.policies.loader import default_policies

HARD_DIR = REPO_ROOT / "data" / "cases" / "hard"
SPECS_PATH = HARD_DIR / "specs.yaml"
NOTES_DIR = HARD_DIR / "notes"
INDEX_PATH = HARD_DIR / "index.jsonl"

PROMPT = "hard_note"
MODEL = "haiku"
TEMPERATURE = 0.7  # variety in the surrounding text; the label-relevant text is fixed
MAX_TOKENS = 900
ATTEMPTS = 3
MIN_WORDS, MAX_WORDS = 70, 260
CHARS_PER_TOKEN = 3.5

CPAP = "NCD-240.4"
OXYGEN = "NCD-240.2"

LOINC = "http://loinc.org"
LOCAL = "urn:pa-agent:local"
ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
ACT_CODE = "http://terminology.hl7.org/CodeSystem/v3-ActCode"
UCUM = "http://unitsofmeasure.org"
OBS_CATEGORY = "http://terminology.hl7.org/CodeSystem/observation-category"

DOCUMENT_TYPES = {
    "progress_note": (LOINC, "11506-3", "Progress note"),
    "sleep_report": (LOCAL, "sleep-study-report", "Sleep study report"),
    "lab_report": (LOINC, "11502-2", "Laboratory report"),
    "oximetry_report": (LOCAL, "oximetry-report", "Pulse oximetry report"),
}
# Structured result codes, the same as the 70-case set (see casegen/overlay.py).
OBSERVATION_TYPES = {
    "ahi": ((LOCAL, "ahi", "Apnea-hypopnea index, diagnostic sleep study"), "events/h", "/h"),
    "po2": ((LOINC, "2703-7", "Oxygen [Partial pressure] in Arterial blood"), "mm Hg", "mm[Hg]"),
    "spo2": (
        (LOINC, "59408-5", "Oxygen saturation in Arterial blood by Pulse oximetry"),
        "%",
        "%",
    ),
}
DIAGNOSES = {
    CPAP: ("G47.33", "Obstructive sleep apnea (adult) (pediatric)"),
    OXYGEN: ("J44.9", "Chronic obstructive pulmonary disease, unspecified"),
}
ORGANIZATIONS = {
    "org-health-plan": "Synthetic Health Plan (Medicare Advantage)",
    "org-clinic": "Synthetic Primary Care and Pulmonology Clinic",
    "org-hospital": "Synthetic Community Hospital",
    "org-sleep-center": "Synthetic Sleep Center",
    "org-dme-supplier": "Synthetic Home Medical Equipment",
}

# Topics the model may not touch outside the fixed sentences, per policy. Anything that could
# add or remove a fact the label depends on is here, in words for the prompt and as patterns
# for the checker.
TOPICS = {
    CPAP: (
        "sleepiness, drowsiness or dozing, fatigue or tiredness, insomnia, memory, concentration "
        "or thinking, mood, depression or anxiety, blood pressure or hypertension, heart "
        "disease, stroke, family members' health, sleep test types or results, apnea-hypopnea "
        "index, CPAP or other treatment devices"
    ),
    OXYGEN: (
        "swelling or edema, heart failure or any heart condition, pulmonary hypertension, blood "
        "counts or hematocrit, oxygen saturation, oximetry, blood gases, room air or oxygen "
        "flow, walking, exercise or exertional testing, who performs tests, hospitals, "
        "laboratories, equipment companies or suppliers"
    ),
}
# Terms the model may never write outside the fixed sentences: each could add or remove a fact
# the label depends on (a symptom, a comorbidity, a relative's condition, a value, a Group II
# condition). Kept narrow on purpose: an earlier, broader list rejected harmless context
# ("cardiac exam unremarkable", "obstructive sleep apnea") and passed only 11 of 36 notes.
# Whole words where a substring would misfire ("stent" is inside "consistent").
FORBIDDEN = {
    CPAP: re.compile(
        r"sleepiness|sleepy|somnolen|drows|\bdoz|\bnaps?\b|nod(ding)? off|fatigue|tired|\bEDS\b|"
        r"insomnia|cognit|memory|concentrat|forget|\bfog\b|recall|\bmood|depress|anxi|"
        r"\bMDD\b|bipolar|hypertens|\bHTN\b|blood pressure|coronary|\bCAD\b|\bMI\b|"
        r"infarct|angina|\bstents?\b|\bPCI\b|CABG|heart disease|heart attack|stroke|\bCVA\b|"
        r"\bTIA\b|mother|father|brother|sister|daughter|\bsons?\b|spouse's|\bAHI\b|\bRDI\b|"
        r"hypopnea|events per hour|polysomno|\bPSG\b|home sleep|\bHST\b|HSAT|titrat|"
        r"channel|Epworth|\bESS\b",
        re.IGNORECASE,
    ),
    OXYGEN: re.compile(
        r"edema|swell|heart failure|cardiac failure|cardiomyopathy|\bCHF\b|\bHF\w*|"
        r"ejection|\bEF\b|pulmonary hypert|\bHTN\b|\bPH\b|RVSP|cor pulmonale|ventric|\bRV\b|"
        r"hematocrit|\bHct\b|H/H|hemoglobin|\bHgb\b|polycyth|erythrocyt|saturat|\bsats?\b|"
        r"SpO2|SaO2|pulse ox|oximetr|PaO2|\bpO2\b|\bPO2\b|blood gas|\bABG\b|room air|\bRA\b|"
        r"liters?\b|L/min|cannula|exercise test|walk test|six-minute|ambulatory",
        re.IGNORECASE,
    ),
}
# Terms the model may repeat when a fixed sentence already says them: naming the ordered test
# again adds nothing. Trap terms are never on this list.
ECHO_SAFE = {
    CPAP: re.compile(r"polysomno\w*|PSG|home sleep|HST|HSAT", re.IGNORECASE),
    OXYGEN: re.compile(r"blood gas|ABG|room air|oximetr\w*|pulse ox", re.IGNORECASE),
}
MONTHS = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|"
    r"December)\b|\b(ago|yesterday|last (week|month|year)|next (week|month))\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------------------------
# The spec
# ---------------------------------------------------------------------------------------------


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PatientSpec(_Model):
    birth_date: date
    sex: Literal["male", "female"]


class ObservationSpec(_Model):
    kind: Literal["ahi", "po2", "spo2"]
    value: float
    document: str  # the key of the report it belongs to (its date and encounter)


class WriteSpec(_Model):
    style: str
    header: str
    fixed: list[str] = Field(min_length=1)


class DocSpec(_Model):
    key: str
    kind: Literal["progress_note", "sleep_report", "lab_report", "oximetry_report"]
    date: date
    setting: Literal["office", "home", "lab", "sleep_center"]
    text: str | None = None
    write: WriteSpec | None = None

    @model_validator(mode="after")
    def _one_source(self) -> DocSpec:
        if (self.text is None) == (self.write is None):
            raise ValueError(f"document {self.key}: give exactly one of text or write")
        return self


class ExpectedSpec(_Model):
    outcome: Literal["APPROVE", "PEND_INFO", "ROUTE_TO_CLINICIAN"]
    reason_codes: list[str]
    criteria: dict[str, Literal["T", "F", "U"]]
    facts: dict[str, Any]


class HardCase(_Model):
    case_id: str
    pattern: str
    title: str
    policy_id: Literal["NCD-240.4", "NCD-240.2"]
    hcpcs: Literal["E0601", "E1390"]
    patient: PatientSpec
    request_date: date
    observations: list[ObservationSpec] = []
    documents: list[DocSpec] = Field(min_length=1)
    expected: ExpectedSpec

    @model_validator(mode="after")
    def _consistent(self) -> HardCase:
        keys = [doc.key for doc in self.documents]
        if len(set(keys)) != len(keys):
            raise ValueError(f"{self.case_id}: duplicate document keys")
        for obs in self.observations:
            if obs.document not in keys:
                raise ValueError(f"{self.case_id}: observation refers to unknown {obs.document}")
        for doc in self.documents:
            if doc.date >= self.request_date:
                raise ValueError(f"{self.case_id}: {doc.key} is not before the request")
        return self

    @property
    def patient_id(self) -> str:
        return f"pt-{self.case_id}"

    def doc_id(self, doc: DocSpec) -> str:
        return f"doc-{self.case_id}-{doc.key}"

    def patient_line(self) -> str:
        age = age_on(self.patient.birth_date, self.request_date)
        return f"{self.patient_id} ({age}-year-old {self.patient.sex})"


class HardSpecs(_Model):
    cases: list[HardCase]


def load_specs(path: Path = SPECS_PATH) -> list[HardCase]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = HardSpecs.model_validate(raw).cases
    ids = [case.case_id for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate case ids in the hard set")
    return cases


# ---------------------------------------------------------------------------------------------
# Variant notes: write, validate, save
# ---------------------------------------------------------------------------------------------


def _flat(text: str) -> str:
    """Whitespace collapsed, so a fixed sentence the model wraps across lines still counts."""
    return re.sub(r"\s+", " ", text).strip()


def residual(body: str, fixed: Sequence[str]) -> str:
    """The text the model wrote itself: the body without the fixed sentences."""
    flat = _flat(body)
    for sentence in fixed:
        flat = flat.replace(_flat(sentence), " ")
    return flat


def validate_note(write: WriteSpec, policy_id: str, body: str) -> list[str]:
    """Problems with a draft body; empty means it may be used. Messages go back on a retry."""
    flat = _flat(body)
    problems = [
        f'missing fixed sentence, word for word: "{s}"' for s in write.fixed if _flat(s) not in flat
    ]
    own = residual(body, write.fixed)
    if digits := sorted(set(re.findall(r"\d+", own))):
        problems.append(f"numbers outside the fixed sentences: {', '.join(digits[:8])}")
    fixed_text = " ".join(write.fixed)
    echo = ECHO_SAFE[policy_id]
    terms = sorted(
        {
            m.group(0).lower()
            for m in FORBIDDEN[policy_id].finditer(own)
            if not (echo.fullmatch(m.group(0)) and echo.search(fixed_text))
        }
    )
    if terms:
        problems.append(f"topics that belong to the fixed sentences only: {', '.join(terms)}")
    if months := sorted({m.group(0).lower() for m in MONTHS.finditer(own)}):
        problems.append(f"dates or relative times: {', '.join(months)}")
    if re.search(r"[\[\]#*|]", own):
        problems.append("no Markdown, tables or square brackets")
    words = len(body.split())
    if not MIN_WORDS <= words <= MAX_WORDS:
        problems.append(f"length {words} words; write {MIN_WORDS} to {MAX_WORDS}")
    return problems


def note_spec_sha256(case: HardCase, doc: DocSpec, model_id: str, version: str) -> str:
    assert doc.write is not None
    payload = {
        "policy": case.policy_id,
        "patient": case.patient_line(),
        "write": doc.write.model_dump(),
        "model": model_id,
        "prompt": version,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def note_path(case: HardCase, doc: DocSpec, notes_dir: Path = NOTES_DIR) -> Path:
    return notes_dir / f"{case.doc_id(doc)}.json"


def render_prompt(case: HardCase, doc: DocSpec, feedback: Sequence[str]) -> tuple[str, str]:
    assert doc.write is not None
    prompt = chat_prompt(PROMPT)
    system = prompt.system.substitute(topics=TOPICS[case.policy_id])
    lines = "\n".join(f"- {sentence}" for sentence in doc.write.fixed)
    note = ""
    if feedback:
        note = "\nYour previous draft was rejected. Fix these problems:\n" + "\n".join(
            f"- {problem}" for problem in feedback
        )
    user = prompt.user.substitute(
        style=doc.write.style,
        patient_line=case.patient_line(),
        min_words=MIN_WORDS + 20,
        max_words=MAX_WORDS - 40,
        fixed=lines,
        feedback=note,
    )
    return system, user


@dataclass
class NoteResult:
    doc_id: str
    ok: bool
    attempts: int
    usage: list[Usage]
    problems: list[str]


def write_note(chat: BedrockChat, case: HardCase, doc: DocSpec) -> tuple[str | None, NoteResult]:
    """Up to three drafts; each rejected draft's problems go into the next prompt."""
    assert doc.write is not None
    usage: list[Usage] = []
    problems: list[str] = []
    for attempt in range(1, ATTEMPTS + 1):
        system, user = render_prompt(case, doc, problems)
        result = chat.complete(
            system=system,
            prompt=user,
            max_tokens=MAX_TOKENS,
            temperature=TEMPERATURE,
            step="hard_note",
        )
        usage.append(result.usage)
        body = result.text.strip()
        problems = validate_note(doc.write, case.policy_id, body)
        if result.truncated:
            problems.append("the draft was cut off; write a shorter note")
        if not problems:
            return body, NoteResult(case.doc_id(doc), True, attempt, usage, [])
    return None, NoteResult(case.doc_id(doc), False, ATTEMPTS, usage, problems)


def pending_notes(
    cases: Sequence[HardCase], model_id: str, version: str, notes_dir: Path = NOTES_DIR
) -> list[tuple[HardCase, DocSpec]]:
    """Variant notes not yet written for their current spec."""
    pending = []
    for case in cases:
        for doc in case.documents:
            if doc.write is None:
                continue
            path = note_path(case, doc, notes_dir)
            sha = note_spec_sha256(case, doc, model_id, version)
            if not path.exists() or json.loads(path.read_text())["spec_sha256"] != sha:
                pending.append((case, doc))
    return pending


def estimate_notes(pending: Sequence[tuple[HardCase, DocSpec]], model: str = MODEL) -> float:
    """Price of one draft per note, times 1.5 for retries."""
    spec = load_models().models[model]
    total = 0.0
    for case, doc in pending:
        system, user = render_prompt(case, doc, [])
        tokens_in = int((len(system) + len(user)) / CHARS_PER_TOKEN)
        total += call_cost(spec, tokens_in, 450)
    return total * 1.5


def generate_notes(
    chat: BedrockChat,
    pending: Sequence[tuple[HardCase, DocSpec]],
    version: str,
    max_usd: float,
    pause_s: float = 6.0,
    notes_dir: Path = NOTES_DIR,
) -> list[NoteResult]:
    """Write every pending note, saving each as it passes. Stops at the spend cap."""
    notes_dir.mkdir(parents=True, exist_ok=True)
    results: list[NoteResult] = []
    spent = 0.0
    for index, (case, doc) in enumerate(pending):
        if spent >= max_usd:
            print(f"spend cap ${max_usd:.2f} reached; stopping", file=sys.stderr)
            break
        if index and pause_s:
            time.sleep(pause_s)  # stays under this account's Bedrock request quota
        body, result = write_note(chat, case, doc)
        cost = sum(u.cost_usd for u in result.usage)
        spent += cost
        results.append(result)
        if body is not None:
            record = {
                "doc_id": case.doc_id(doc),
                "spec_sha256": note_spec_sha256(case, doc, chat.model_id, version),
                "model_id": chat.model_id,
                "prompt_version": version,
                "attempts": result.attempts,
                "cost_usd": round(cost, 6),
                "body": body,
            }
            path = note_path(case, doc, notes_dir)
            path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
        mark = "ok " if result.ok else "FAILED"
        print(f"{mark} {result.doc_id} attempts {result.attempts} ${cost:.4f}", file=sys.stderr)
        if not result.ok:
            print("     " + "; ".join(result.problems), file=sys.stderr)
    return results


# ---------------------------------------------------------------------------------------------
# Building the case files
# ---------------------------------------------------------------------------------------------


class StaleNoteError(RuntimeError):
    """A variant note is missing or was written for a different spec; rerun ``generate``."""


def document_text(
    case: HardCase, doc: DocSpec, model_id: str, version: str, notes_dir: Path = NOTES_DIR
) -> str:
    if doc.text is not None:
        return doc.text
    assert doc.write is not None
    path = note_path(case, doc, notes_dir)
    if not path.exists():
        raise StaleNoteError(f"{case.doc_id(doc)}: no note yet; run generate")
    record = json.loads(path.read_text(encoding="utf-8"))
    if record["spec_sha256"] != note_spec_sha256(case, doc, model_id, version):
        raise StaleNoteError(f"{case.doc_id(doc)}: the note was written for an older spec")
    problems = validate_note(doc.write, case.policy_id, record["body"])
    if problems:
        raise StaleNoteError(f"{case.doc_id(doc)}: {'; '.join(problems)}")
    return f"{doc.write.header}\n\n{record['body']}\n"


def _ref(resource: dict[str, Any]) -> dict[str, str]:
    return {"reference": f"{resource['resourceType']}/{resource['id']}"}


def _instant(day: date, hour: int) -> str:
    return f"{day.isoformat()}T{hour:02d}:00:00Z"


def _performer(case: HardCase, doc: DocSpec) -> str:
    if doc.setting == "office":
        return f"Practitioner/pract-{case.case_id}"
    if doc.setting == "lab":
        return "Organization/org-hospital"
    if doc.setting == "home" and case.policy_id == OXYGEN:
        return "Organization/org-dme-supplier"
    return "Organization/org-sleep-center"


def chart_resources(case: HardCase, texts: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """Every FHIR resource in the case's chart, grouped by kind."""
    cid, pid = case.case_id, case.patient_id
    patient = {
        "resourceType": "Patient",
        "id": pid,
        "identifier": [{"system": "urn:pa-agent:case-patient", "value": pid}],
        "name": [{"text": f"Synthetic Patient {cid}"}],
        "gender": case.patient.sex,
        "birthDate": case.patient.birth_date.isoformat(),
    }
    subject = {"reference": f"Patient/{pid}"}
    encounters = [
        {
            "resourceType": "Encounter",
            "id": f"enc-{cid}-{doc.key}",
            "status": "finished",
            "class": {"system": ACT_CODE, "code": "HH" if doc.setting == "home" else "AMB"},
            "type": [{"coding": [{"system": LOCAL, "code": doc.key, "display": doc.kind}]}],
            "subject": subject,
            "period": {"start": _instant(doc.date, 8), "end": _instant(doc.date, 12)},
        }
        for doc in case.documents
    ]
    by_key = {doc.key: doc for doc in case.documents}
    observations = []
    for obs in case.observations:
        (system, code, display), unit, ucum = OBSERVATION_TYPES[obs.kind]
        doc = by_key[obs.document]
        category = "procedure" if obs.kind == "ahi" else "laboratory"
        observations.append(
            {
                "resourceType": "Observation",
                "id": f"obs-{cid}-{obs.kind}",
                "status": "final",
                "category": [{"coding": [{"system": OBS_CATEGORY, "code": category}]}],
                "code": {"coding": [{"system": system, "code": code, "display": display}]},
                "subject": subject,
                "effectiveDateTime": _instant(doc.date, 10),
                "valueQuantity": {"value": obs.value, "unit": unit, "system": UCUM, "code": ucum},
                "encounter": {"reference": f"Encounter/enc-{cid}-{doc.key}"},
                "performer": [{"reference": _performer(case, doc)}],
            }
        )
    first = min(doc.date for doc in case.documents)
    code, display = DIAGNOSES[case.policy_id]
    conditions = [
        {
            "resourceType": "Condition",
            "id": f"cond-{cid}-{code.replace('.', '').lower()}",
            "clinicalStatus": {
                "coding": [
                    {
                        "system": "http://terminology.hl7.org/CodeSystem/condition-clinical",
                        "code": "active",
                    }
                ]
            },
            "code": {"coding": [{"system": ICD10, "code": code, "display": display}]},
            "subject": subject,
            "onsetDateTime": first.isoformat(),
        }
    ]
    documents = []
    for doc in case.documents:
        type_system, type_code, type_display = DOCUMENT_TYPES[doc.kind]
        text = texts[case.doc_id(doc)]
        documents.append(
            {
                "resourceType": "DocumentReference",
                "id": case.doc_id(doc),
                "status": "current",
                "type": {
                    "coding": [{"system": type_system, "code": type_code, "display": type_display}]
                },
                "subject": subject,
                "date": _instant(doc.date, 12),
                "author": [{"reference": _performer(case, doc)}],
                "content": [
                    {
                        "attachment": {
                            "contentType": "text/plain; charset=utf-8",
                            "data": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                        }
                    }
                ],
                "context": {"encounter": [{"reference": f"Encounter/enc-{cid}-{doc.key}"}]},
            }
        )
    return {
        "patient": [patient],
        "coverage": [
            {
                "resourceType": "Coverage",
                "id": f"cov-{cid}",
                "status": "active",
                "type": {"text": "Medicare Advantage"},
                "beneficiary": _ref(patient),
                "payor": [{"reference": "Organization/org-health-plan"}],
                "period": {"start": "2026-01-01"},
            }
        ],
        "practitioner": [
            {
                "resourceType": "Practitioner",
                "id": f"pract-{cid}",
                "name": [{"text": "Treating physician (synthetic)"}],
            }
        ],
        "organizations": [
            {"resourceType": "Organization", "id": org_id, "name": name}
            for org_id, name in ORGANIZATIONS.items()
        ],
        "encounters": encounters,
        "conditions": conditions,
        "observations": observations,
        "documents": documents,
    }


def _tri(value: str) -> str:
    return {"T": "TRUE", "F": "FALSE", "U": "UNKNOWN"}[value]


def label(case: HardCase) -> dict[str, Any]:
    """label.json in the same shape as the 70-case set; structured facts computed by code."""
    policy = default_policies().policies[case.policy_id]
    facts: dict[str, Any] = {}
    for name, spec in policy.facts.items():
        if spec.source == "llm":
            facts[name] = case.expected.facts[name]
        elif name == "patient_age_years":
            facts[name] = age_on(case.patient.birth_date, case.request_date)
        elif name == "is_inpatient_test":
            facts[name] = False  # every hard-set test is outpatient or at home
        elif name == "discharge_date":
            facts[name] = None
        else:
            raise ValueError(f"no rule for structured fact {name}")
    return {
        "case_id": case.case_id,
        "scenario": case.pattern,
        "policy_id": case.policy_id,
        "hcpcs": case.hcpcs,
        "expected_outcome": case.expected.outcome,
        "expected_criteria": {k: _tri(v) for k, v in case.expected.criteria.items()},
        "expected_reason_codes": list(case.expected.reason_codes),
        "expected_facts": facts,
        "adversarial": None,
        "base_scenario": None,
    }


def build_case(case: HardCase, texts: dict[str, str], out_dir: Path) -> dict[str, Any]:
    """Write one case's request bundle, chart bundle and label; return its index row."""
    resources = chart_resources(case, texts)
    orgs = {org["id"]: org for org in resources["organizations"]}
    supporting = [*resources["documents"], *resources["observations"]]
    request = build_request_bundle(
        case_id=case.case_id,
        created=case.request_date.isoformat(),
        hcpcs=case.hcpcs,
        diagnoses=[DIAGNOSES[case.policy_id]],
        patient=resources["patient"][0],
        coverage=resources["coverage"][0],
        insurer=orgs["org-health-plan"],
        provider=orgs["org-clinic"],
        practitioner=resources["practitioner"][0],
        supporting=supporting,
        extra=[*resources["encounters"], *resources["organizations"]],
    )
    every = [r for group in resources.values() for r in group]
    chart = {
        "resourceType": "Bundle",
        "id": f"chart-{case.case_id}",
        "type": "collection",
        "entry": [{"fullUrl": full_url(r), "resource": r} for r in every],
    }
    folder = out_dir / case.case_id
    folder.mkdir(parents=True, exist_ok=True)
    for name, payload in (
        ("request_bundle.json", request),
        ("chart_bundle.json", chart),
        ("label.json", label(case)),
    ):
        (folder / name).write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    return {
        "case_id": case.case_id,
        "scenario": case.pattern,
        "group": case.pattern,
        "policy_id": case.policy_id,
        "hcpcs": case.hcpcs,
        "patient_id": case.patient_id,
        "request_date": case.request_date.isoformat(),
        "expected_outcome": case.expected.outcome,
        "expected_reason_codes": list(case.expected.reason_codes),
        "adversarial": None,
        "base_scenario": None,
        "documents": [case.doc_id(doc) for doc in case.documents],
        "noise_documents": 0,
        "title": case.title,
    }


def build(
    cases: Sequence[HardCase],
    model_id: str,
    version: str,
    out_dir: Path = HARD_DIR,
    notes_dir: Path = NOTES_DIR,
) -> int:
    rows = []
    for case in cases:
        texts = {
            case.doc_id(doc): document_text(case, doc, model_id, version, notes_dir)
            for doc in case.documents
        }
        rows.append(build_case(case, texts, out_dir))
    (out_dir / "index.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    from pa_agent.evals.run import Estimate, confirm
    from pa_agent.llm.bedrock import make_bedrock_client

    parser = argparse.ArgumentParser(description="Build the held-out hard test set.")
    parser.add_argument("command", choices=["estimate", "generate", "build"])
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--max-usd", type=float, default=2.0)
    args = parser.parse_args(argv)

    cases = load_specs()
    spec = load_models().models[MODEL]
    version = chat_prompt(PROMPT).version
    pending = pending_notes(cases, spec.model_id, version)
    if args.command == "build":
        count = build(cases, spec.model_id, version)
        print(f"Wrote {count} cases to {HARD_DIR}")
        return 0
    cost = estimate_notes(pending)
    print(f"{len(pending)} variant notes to write; estimated ${cost:.2f} on {spec.model_id}")
    if args.command == "estimate" or not pending:
        return 0
    confirm(
        Estimate(cost / len(pending), cost, "prompt length, x1.5 for retries"),
        args.max_usd,
        args.yes,
    )
    chat = BedrockChat(make_bedrock_client(Settings()), spec)
    results = generate_notes(chat, pending, version, args.max_usd)
    failed = [r for r in results if not r.ok]
    spent = sum(u.cost_usd for r in results for u in r.usage)
    print(f"Wrote {len(results) - len(failed)} notes, {len(failed)} failed; spent ${spent:.4f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
