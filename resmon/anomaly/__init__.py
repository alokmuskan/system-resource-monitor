"""Anomaly detection (Phase 3): rule parameters and the episode state machine.

Only the fixed guard constant C-02 lives here so far (``rules.SIGMA_FLOOR``); implementing the
state machine before storage (Phase 2) and its acceptance tests (Phase 3) would invert the
phase order in ``IMPLEMENTATION_PLAN.md``.
"""
