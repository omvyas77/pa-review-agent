"""Evaluation harness: run an approach over labeled cases, measure it, report it.

* ``cases``: load the 70 labeled cases and pick subsets (all, the CI smoke set, recorded ones).
* ``run``: run one approach (the agent, or a baseline) and write ``results/<run_id>/``.
* ``metrics``: every metric in EVAL_SPEC section 4, with Wilson intervals, and the CI gates.
* ``baselines``: the rules-only floor and the single-prompt comparison.
* ``judge``: a second model family checks that each quote supports its fact.
* ``report``: the markdown report and charts in ``reports/``.

Labels are read from ``data/cases/generated/<case_id>/label.json`` and are never written here.
"""
