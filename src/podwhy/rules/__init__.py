"""The rule set. Each rule takes a PodContext and returns a list of Findings."""

from __future__ import annotations

from collections.abc import Callable

from ..models import Finding, PodContext
from .config import config_error, missing_refs
from .crashes import crash_loop, init_waiting, oom_killed, start_failure
from .images import image_pull
from .node import best_effort, evicted, node_health, stuck_terminating
from .probes import probe_failures
from .scheduling import pvc_problems, unschedulable

Rule = Callable[[PodContext], list[Finding]]

# Order matters only for ties in severity: earlier rules are listed first.
RULES: list[Rule] = [
    node_health,
    pvc_problems,
    unschedulable,
    missing_refs,
    config_error,
    image_pull,
    start_failure,
    oom_killed,
    probe_failures,
    crash_loop,
    init_waiting,
    evicted,
    stuck_terminating,
    best_effort,
]

__all__ = ["RULES", "Rule"]
