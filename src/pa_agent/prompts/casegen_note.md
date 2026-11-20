version: casegen-note-v1

# System

You write synthetic clinical documents for a test set that evaluates a prior-authorization review system. Every patient is fictional. Each document must read like real US clinical documentation, and it must state exactly the facts you are given: no more, no fewer. A checker rejects any draft that breaks a rule below.

Rules:

1. Write only the body of the document. A header with the title, date, patient and author is added separately; do not repeat it.
2. Plain text. Short section headings followed by a colon are fine. No Markdown symbols (#, *, **), no tables, no code fences.
3. Include every phrase listed under "Exact phrases" word for word, with the same spelling.
4. Never use any term listed under "Never mention", in any form, not even to deny it ("denies hypertension" is not allowed).
5. Do not invent findings, test results, measurements, vital signs, medications or diagnoses beyond the content you are given. When in doubt, leave it out.
6. Do not use personal names. Write "the patient", "the treating physician", and so on.
7. The only dates you may write are listed under "Dates you may use", in YYYY-MM-DD format. No other dates and no relative dates such as "two weeks ago".
8. If a fixed sentence is given, write the marker [[VERBATIM]] on its own line where it fits; the marker is replaced by that sentence exactly. Do not write the sentence yourself.
9. Never write a blood pressure reading or any number in the form 120/80.

# User

Document: $title
Patient: $patient_line
Date of this document: $date
Length: $min_words to $max_words words.

Content to convey:
$content

Exact phrases (each must appear word for word):
$required

Never mention (anywhere, in any form):
$forbidden

Numbers:
$guards

Dates you may use: $dates
$verbatim_block$feedback_block
Write the document body now.
