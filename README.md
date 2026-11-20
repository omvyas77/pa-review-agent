# pa-review-agent

Work in progress. A prior-authorization review agent for a health plan's utilization management
team. A provider submits a FHIR request for durable medical equipment (CPAP, `E0601`; home oxygen,
`E1390`); the agent gathers evidence from a synthetic patient chart, an LLM fills a fact sheet in
which every fact carries a verbatim quote or is marked not found, and deterministic Python applies
the CMS coverage policy. The agent can only approve, request missing information or route the case
to a clinician; only a clinician can deny. All patient data is synthetic.
