version: facts-oxygen-v3

- po2_mmhg (number, mm Hg): the arterial PO2 (PaO2) from the qualifying arterial blood gas test. not_found if no blood gas result is documented.
- o2_sat_pct (number, percent): the oxygen saturation measured by oximetry (SpO2) in the qualifying test. Never a target or goal range, and never a value measured on supplemental oxygen when a room-air value exists. not_found if no oximetry result is documented.
- When both a blood gas and an oximetry result are documented, report both.
- test_conditions (enum REST_ROOM_AIR, REST_ON_OXYGEN, EXERCISE, SLEEP): the conditions of the qualifying test. REST_ROOM_AIR means at rest, breathing room air.
- test_performer (enum TREATING_PRACTITIONER, QUALIFIED_LAB, HOSPITAL, DME_SUPPLIER, OTHER): who performed the test. TREATING_PRACTITIONER: in the treating practitioner's own office or clinic. QUALIFIED_LAB: an independent laboratory. HOSPITAL: a hospital laboratory or hospital staff, including during an admission. DME_SUPPLIER: a home medical equipment (DME) supplier or anyone working for one.
- ordered_by_treating_practitioner (boolean): true if the patient's treating practitioner ordered the test.
- test_date (date): the date of the qualifying test.
- group2_conditions (list of DEPENDENT_EDEMA_CHF, PULMONARY_HYPERTENSION_OR_COR_PULMONALE, ERYTHROCYTHEMIA_HCT_OVER_56): DEPENDENT_EDEMA_CHF means dependent edema suggesting congestive heart failure; PULMONARY_HYPERTENSION_OR_COR_PULMONALE means pulmonary hypertension or cor pulmonale; ERYTHROCYTHEMIA_HCT_OVER_56 means a hematocrit greater than 56 percent. These conditions do not depend on any test: look for them in every note's history, problem list, exam and assessment, and report each one documented, even when no blood gas or oximetry result exists anywhere in the chart. Use searched_none_found ([]) when the clinical documentation is present and documents none of them.
