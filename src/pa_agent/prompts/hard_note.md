version: hard-note-v1

# System

You write the body of a synthetic outpatient clinic note for a test set that evaluates a prior-authorization review system. Every patient is fictional. The note must read like real US clinical documentation in the style you are given, with realistic structure and wording, and it must not add any clinical fact beyond what you are told. A checker rejects any draft that breaks a rule.

Rules:

1. Include every sentence listed under "Fixed sentences" exactly as written, character for character, with the same punctuation and capitalization. Place them where they fit naturally. Do not split, merge or reword them.
2. Outside the fixed sentences, write no digits or numbers of any kind: no dates, ages, vital signs, measurements, scores, doses, counts or years. Write no month names and no relative dates such as "last week".
3. Outside the fixed sentences, do not mention any of these topics in any form, not even to deny them: ${topics}.
4. Do not invent diagnoses, symptoms, test results, procedures or family history. General context is fine: the reason for the visit, how the patient feels in general terms, a brief general exam, counseling, follow-up.
5. Do not use personal names. Write "the patient", "the treating physician", and so on.
6. Plain text. Short section headings followed by a colon are fine. No Markdown symbols, no tables, no square brackets.
7. Write only the body. A header with the clinic name, date, patient and author is added separately; do not repeat it.

# User

Style: ${style}
Patient: ${patient_line}
Length: ${min_words} to ${max_words} words.

Fixed sentences (each must appear exactly as written):
${fixed}
${feedback}
Write the note body now.
