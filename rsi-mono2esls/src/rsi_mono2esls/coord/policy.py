"""The br workflow policy used by every rsi-mono2esls task board."""
from __future__ import annotations

STATUSES = ("open", "in_progress", "checking", "rework", "stale", "needs_human", "closed")
READY_STATUSES = ("open", "rework")
DONE_GATE = "done_check"
DISPATCHER_ACTOR = "rsi-dispatcher"

POLICY_YAML = """\
allow_bypass: false
workflow:
  strict: true
  statuses: [open, in_progress, checking, rework, stale, needs_human, closed]
  transitions:
    initial: [open]
    open: [in_progress, stale]
    in_progress: [checking, open]
    checking: [closed, rework, needs_human]
    rework: [in_progress, stale, needs_human]
    stale: [open]
    needs_human: [open, closed]
    closed: [stale]
  status_groups:
    ready: [open, rework]
  gates:
    "checking -> closed":
      require_all: [done_check]
  required_fields:
    "needs_human -> closed": [transition_comment]
    "needs_human -> open": [transition_comment]
"""
