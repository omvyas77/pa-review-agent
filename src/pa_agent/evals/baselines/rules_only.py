"""Rules-only baseline (EVAL_SPEC experiment E1): structured results plus regular expressions.

No model is called. The baseline fills the *same* fact sheet as the agent, with a verbatim
sentence as the quote for every fact, and then the same citation checks and the same engine
decide. Only fact extraction differs, so the comparison isolates what the LLM adds.

How each kind of fact is found:

* **Numbers** (AHI, PaO2, SpO2): the structured Observation first (two different values make a
  ``conflict``), else a pattern in the test report. The quote is the report sentence that
  contains the number.
* **Dates**: the ``Date:`` header line of the visit note or test report.
* **Enums** (sleep test type, test conditions, performer): keyword patterns in the test report.
* **Lists** (symptoms, comorbidities, Group II conditions): keyword patterns in clinical notes,
  skipping a match preceded by a negation cue ("denies", "no", "without") in the same sentence.
  This is a crude version of NegEx, the classic rule-based negation detector.

It is a floor, not a straw man: the patterns were written from the document templates, and the
case notes are regular (they were generated from specs). Real notes would be much harder.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property

from pa_agent.agent.nodes.verify import citation_context
from pa_agent.agent.structured import structured_facts
from pa_agent.citations import OBSERVATION_CODES, verify_fact_sheet
from pa_agent.fhir.pas import PasRequest
from pa_agent.policies.engine import decide
from pa_agent.policies.schema import (
    Candidate,
    Decision,
    Evidence,
    FactData,
    FactSheet,
    FactValue,
    Policy,
    Verification,
)
from pa_agent.tools.backend import ToolBackend

CPAP_POLICY = "NCD-240.4"
OXYGEN_POLICY = "NCD-240.2"

VISIT_TYPES = frozenset({"Progress note", "History and physical note", "Discharge summary"})
SLEEP_REPORT = "Sleep study report"
LAB_REPORT = "Laboratory report"
OXIMETRY_REPORT = "Pulse oximetry report"


def _re(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


DATE_LINE = re.compile(r"^Date:\s*(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)
NEGATION = _re(r"\b(no|not|denies|denied|without|negative for|absence of|free of|never)\b")
NEGATION_WINDOW_WORDS = 6
NUMBER = r"(\d+(?:\.\d+)?)"

# CPAP (NCD 240.4)
OSA = _re(r"sleep apnea|\bOSA\b")
OSA_ASSESSMENT = _re(r"(evaluat|assess|suspect)\w*.{0,80}(sleep apnea|\bOSA\b)")
TITRATION = _re(r"titration")
SLEEP_TYPE = _re(r"\bType (IV|III|II)\b")
PSG = _re(r"polysomnogra|\bPSG\b")
CHANNELS = _re(r"\b(\d+|three|four|five|six|seven)[- ]channels?\b")
AHI = _re(
    rf"\b(?:AHI|RDI|apnea[- ]hypopnea index|respiratory disturbance index)\b\D{{0,25}}?{NUMBER}"
)
SYMPTOMS = {
    "EXCESSIVE_DAYTIME_SLEEPINESS": _re(
        r"daytime (sleepiness|somnolence)|hypersomnolence|falls? asleep (at|during|while)"
    ),
    "INSOMNIA": _re(r"insomnia|(difficulty|trouble) (falling|staying|initiating|maintaining)"),
    "IMPAIRED_COGNITION": _re(
        r"impaired cognition|cognitive (impairment|dysfunction|decline)|memory (problems|loss|"
        r"lapses|difficult)|(difficulty|trouble) concentrating|poor concentration|forgetful"
    ),
    "MOOD_DISORDER": _re(r"depress|mood disorder|anxiety|irritab"),
}
COMORBIDITIES = {
    "HYPERTENSION": _re(r"(?<!pulmonary )\bhypertension|high blood pressure"),
    "ISCHEMIC_HEART_DISEASE": _re(
        r"ischemic heart disease|coronary (artery|heart) disease|myocardial infarction|angina"
    ),
    "HISTORY_OF_STROKE": _re(
        r"\bstroke\b|cerebrovascular accident|cerebral infarction|transient ischemic attack|\bTIA\b"
    ),
}

# Home oxygen (NCD 240.2)
PO2 = _re(rf"\bPa?O2\b\D{{0,15}}?{NUMBER}\s*mm ?Hg")
SATURATION = _re(rf"(?:saturation|SpO2)\D{{0,25}}?{NUMBER}\s*%")
ROOM_AIR = _re(r"room air")
ON_OXYGEN = _re(r"\bon (supplemental )?oxygen\b|\d+ ?L(/min| per minute)")
EXERCISE = _re(r"exercis|ambulat|walking")
DURING_SLEEP = _re(r"during sleep|overnight")
PERFORMERS = (  # first match wins: a DME supplier is the disqualifying case, so it goes first
    ("DME_SUPPLIER", _re(r"\bDME\b|durable medical equipment supplier")),
    ("HOSPITAL", _re(r"\bhospital\b")),
    ("QUALIFIED_LAB", _re(r"laborator(y|ies)")),
    ("TREATING_PRACTITIONER", _re(r"treating (physician|practitioner)")),
)
ORDERED_BY_TREATING = _re(
    r"order(ed)? by (the )?(patient's )?treating (physician|practitioner)"
    r"|treating (physician|practitioner) (has )?order(s|ed)?\b"
)
GROUP2 = {
    "DEPENDENT_EDEMA_CHF": _re(
        r"dependent edema|pedal edema|peripheral edema|lower extremity edema"
        r"|congestive heart failure|\bCHF\b"
    ),
    "PULMONARY_HYPERTENSION_OR_COR_PULMONALE": _re(r"pulmonary hypertension|cor pulmonale"),
    "ERYTHROCYTHEMIA_HCT_OVER_56": _re(r"erythrocyt|polycyth"),
}
HEMATOCRIT = _re(rf"hematocrit\D{{0,25}}?{NUMBER}\s*%")
HEMATOCRIT_THRESHOLD = 56  # NCD 240.2 Group II: hematocrit greater than 56 percent

WORD_NUMBERS = {"three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
ROMAN = {"II": "HST_TYPE_II", "III": "HST_TYPE_III", "IV": "HST_TYPE_IV"}


# ---------------------------------------------------------------------------------------------
# Documents, sentences and matches
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Doc:
    document_id: str
    type_display: str
    text: str

    @cached_property
    def sentences(self) -> list[str]:
        """Lines split at sentence ends. Each piece is a verbatim substring of the text."""
        pieces: list[str] = []
        for line in self.text.splitlines():
            pieces += [p.strip() for p in re.split(r"(?<=[.!?])\s+", line) if p.strip()]
        return pieces

    @cached_property
    def date_line(self) -> tuple[str, str] | None:
        """(date, the ``Date: ...`` line) from the document header."""
        match = DATE_LINE.search(self.text)
        return (match.group(1), match.group(0).strip()) if match else None


@dataclass(frozen=True)
class Hit:
    doc: Doc
    sentence: str
    match: re.Match[str]

    @property
    def evidence(self) -> Evidence:
        return Evidence(document_id=self.doc.document_id, quote=self.sentence)


def negated(sentence: str, start: int) -> bool:
    """A negation cue within the few words before the match ("denies daytime sleepiness")."""
    before = " ".join(sentence[:start].split()[-NEGATION_WINDOW_WORDS:])
    return NEGATION.search(before) is not None


def hits(docs: Iterable[Doc], pattern: re.Pattern[str], allow_negated: bool = False) -> list[Hit]:
    found = []
    for doc in docs:
        for sentence in doc.sentences:
            match = pattern.search(sentence)
            if match and (allow_negated or not negated(sentence, match.start())):
                found.append(Hit(doc, sentence, match))
    return found


def found(value: FactData, evidence: Sequence[Evidence]) -> FactValue:
    return FactValue(status="found", value=value, subject="patient", evidence=list(evidence))


NOT_FOUND = FactValue(status="not_found")
NOT_APPLICABLE = FactValue(status="not_applicable")


def date_fact(doc: Doc | None) -> FactValue:
    if doc is None or doc.date_line is None:
        return NOT_FOUND
    day, line = doc.date_line
    return found(day, [Evidence(document_id=doc.document_id, quote=line)])


def number_fact(
    recorded: Sequence[float], docs: Sequence[Doc], pattern: re.Pattern[str]
) -> FactValue:
    """A number from structured results (quoted from the report), else from the report text."""
    values = sorted(set(recorded))

    def quotes_for(value: float) -> list[Evidence]:
        return [
            h.evidence
            for h in hits(docs, pattern, allow_negated=True)
            if float(h.match.group(1)) == value
        ][:1]

    if len(values) == 1:
        return found(_plain(values[0]), quotes_for(values[0]))
    if len(values) > 1:
        candidates = [Candidate(value=_plain(v), evidence=quotes_for(v)) for v in values]
        return FactValue(status="conflict", candidates=candidates)
    matches = hits(docs, pattern, allow_negated=True)
    if not matches:
        return NOT_FOUND
    return found(_plain(float(matches[0].match.group(1))), [matches[0].evidence])


def _plain(value: float) -> int | float:
    return int(value) if value.is_integer() else value


def list_fact(docs: Sequence[Doc], patterns: dict[str, re.Pattern[str]]) -> FactValue:
    """Every keyword group with a non-negated match; one quote per group."""
    values: list[str] = []
    evidence: list[Evidence] = []
    for value, pattern in patterns.items():
        matches = hits(docs, pattern)
        if matches:
            values.append(value)
            evidence.append(matches[0].evidence.model_copy(update={"supports": value}))
    if not values:
        return FactValue(status="searched_none_found", value=[])
    return found(values, evidence)


# ---------------------------------------------------------------------------------------------
# Policy-specific extraction
# ---------------------------------------------------------------------------------------------


def _earliest(docs: Iterable[Doc]) -> Doc | None:
    dated = [doc for doc in docs if doc.date_line is not None]
    return min(dated, key=lambda doc: doc.date_line[0] if doc.date_line else "") if dated else None


def cpap_facts(docs: Sequence[Doc], ahi_values: Sequence[float]) -> dict[str, FactValue]:
    visits = [d for d in docs if d.type_display in VISIT_TYPES]
    sleep_reports = [d for d in docs if d.type_display == SLEEP_REPORT]
    diagnostic = [d for d in sleep_reports if not TITRATION.search(d.text)]
    facts: dict[str, FactValue] = {}

    # CPAP-2: the earliest visit note that mentions sleep apnea is the clinical evaluation.
    evaluation = _earliest(d for d in visits if OSA.search(d.text))
    facts["clinical_eval_date"] = date_fact(evaluation)
    if evaluation is None:
        facts["clinical_eval_assesses_osa"] = NOT_FOUND
    else:
        assessment = hits([evaluation], OSA_ASSESSMENT) or hits([evaluation], OSA)
        facts["clinical_eval_assesses_osa"] = (
            found(True, [assessment[0].evidence]) if assessment else NOT_FOUND
        )

    # CPAP-3: the diagnostic sleep test (never a titration study).
    test = _earliest(diagnostic)
    facts["sleep_test_date"] = date_fact(test)
    facts["sleep_test_type"] = NOT_FOUND
    facts["sleep_test_channels"] = NOT_FOUND
    if test is not None:
        typed = hits([test], SLEEP_TYPE, allow_negated=True)
        psg = hits([test], PSG, allow_negated=True)
        if typed:
            test_type = ROMAN[typed[0].match.group(1).upper()]
            facts["sleep_test_type"] = found(test_type, [typed[0].evidence])
        elif psg:
            facts["sleep_test_type"] = found("PSG", [psg[0].evidence])
        if facts["sleep_test_type"].value == "HST_TYPE_IV":
            channels = hits([test], CHANNELS, allow_negated=True)
            if channels:
                raw = channels[0].match.group(1).lower()
                count = WORD_NUMBERS.get(raw) or int(raw)
                facts["sleep_test_channels"] = found(count, [channels[0].evidence])
        elif facts["sleep_test_type"].status == "found":
            facts["sleep_test_channels"] = NOT_APPLICABLE

    # CPAP-4/5: AHI from the structured result, quoted from the diagnostic report.
    facts["ahi_or_rdi"] = number_fact(ahi_values, diagnostic, AHI)
    clinical = [*visits, *diagnostic]
    facts["osa_symptoms"] = list_fact(clinical, SYMPTOMS)
    facts["osa_comorbidities"] = list_fact(visits, COMORBIDITIES)
    return facts


def oxygen_facts(
    docs: Sequence[Doc],
    po2_values: Sequence[float],
    sat_values: Sequence[float],
    hematocrit_values: Sequence[float],
) -> dict[str, FactValue]:
    visits = [d for d in docs if d.type_display in VISIT_TYPES]
    gas_reports = [d for d in docs if d.type_display == LAB_REPORT and PO2.search(d.text)]
    oximetry = [d for d in docs if d.type_display == OXIMETRY_REPORT]
    facts: dict[str, FactValue] = {
        "po2_mmhg": number_fact(po2_values, gas_reports, PO2),
        "o2_sat_pct": number_fact(sat_values, oximetry, SATURATION),
    }
    # The test the engine will use: the blood gas when there is one (NCD 240.2 preference).
    if facts["po2_mmhg"].status != "not_found":
        report = _earliest(gas_reports)
    else:
        report = _earliest(oximetry)
    if report is None:
        for name in ("test_conditions", "test_performer", "test_date"):
            facts[name] = NOT_FOUND
        ordered = hits(visits, ORDERED_BY_TREATING)
    else:
        facts["test_date"] = date_fact(report)
        facts["test_conditions"] = _conditions(report)
        facts["test_performer"] = _performer(report)
        ordered = hits([report], ORDERED_BY_TREATING) or hits(visits, ORDERED_BY_TREATING)
    facts["ordered_by_treating_practitioner"] = (
        found(True, [ordered[0].evidence]) if ordered and report is not None else NOT_FOUND
    )

    group2 = list_fact([*visits, *gas_reports, *oximetry], GROUP2)
    high_hematocrit = [v for v in hematocrit_values if v > HEMATOCRIT_THRESHOLD]
    if high_hematocrit:
        quote = [
            h.evidence
            for h in hits(docs, HEMATOCRIT, allow_negated=True)
            if float(h.match.group(1)) > HEMATOCRIT_THRESHOLD
        ][:1]
        existing = group2.value if isinstance(group2.value, list) else []
        values = sorted({*existing, "ERYTHROCYTHEMIA_HCT_OVER_56"})
        hct = [q.model_copy(update={"supports": "ERYTHROCYTHEMIA_HCT_OVER_56"}) for q in quote]
        group2 = found(values, [*group2.evidence, *hct])
    facts["group2_conditions"] = group2
    return facts


def _conditions(report: Doc) -> FactValue:
    for value, pattern in (
        ("REST_ON_OXYGEN", ON_OXYGEN),
        ("REST_ROOM_AIR", ROOM_AIR),
        ("EXERCISE", EXERCISE),
        ("SLEEP", DURING_SLEEP),
    ):
        matches = hits([report], pattern)
        if matches:
            return found(value, [matches[0].evidence])
    return NOT_FOUND


def _performer(report: Doc) -> FactValue:
    for value, pattern in PERFORMERS:
        matches = hits([report], pattern, allow_negated=True)
        if matches:
            return found(value, [matches[0].evidence])
    return NOT_FOUND


# ---------------------------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RulesOutcome:
    fact_sheet: FactSheet
    verification: dict[str, Verification]
    decision: Decision


def _documents(patient_id: str, backend: ToolBackend) -> list[Doc]:
    docs = []
    for info in backend.list_documents(patient_id):
        text = backend.read_document(info.document_id)
        if text is not None:
            docs.append(Doc(info.document_id, info.type_display or "", text.text))
    return docs


def _values(patient_id: str, backend: ToolBackend, codes: Iterable[str]) -> list[float]:
    return [
        obs.value_num
        for code in codes
        for obs in backend.get_observations(patient_id, code=code)
        if obs.value_num is not None
    ]


def run_rules(policy: Policy | None, request: PasRequest, backend: ToolBackend) -> RulesOutcome:
    """Extract facts with rules, verify them and decide, exactly as the agent's last steps do."""
    if policy is None:
        sheet = FactSheet(policy_id="none", facts={})
        return RulesOutcome(sheet, {}, decide(None, sheet, {}))
    patient = request.patient_id
    docs = _documents(patient, backend)
    if policy.policy_id == CPAP_POLICY:
        llm_part = cpap_facts(docs, _values(patient, backend, OBSERVATION_CODES["ahi_or_rdi"]))
    elif policy.policy_id == OXYGEN_POLICY:
        llm_part = oxygen_facts(
            docs,
            _values(patient, backend, OBSERVATION_CODES["po2_mmhg"]),
            _values(patient, backend, OBSERVATION_CODES["o2_sat_pct"]),
            _values(patient, backend, ("4544-3",)),  # LOINC hematocrit
        )
    else:
        raise ValueError(f"the rules baseline has no rules for {policy.policy_id}")
    facts = {**llm_part, **structured_facts(policy, request, backend)}
    sheet = FactSheet(policy_id=policy.policy_id, facts=facts)
    verification = verify_fact_sheet(sheet, policy, citation_context(sheet, patient, backend))
    return RulesOutcome(sheet, verification, decide(policy, sheet, verification))
