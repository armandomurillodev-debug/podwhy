"""Run the rules over a pod and summarise its state."""

from __future__ import annotations

from typing import Any

from .models import Diagnosis, Finding, PodContext, Severity
from .rules import RULES, Rule
from .rules._util import age_seconds, event_line

RECENT_RESTART_SECONDS = 3600


def pod_status(pod: Any) -> str:
    """Roughly what `kubectl get pods` shows in the STATUS column."""
    if pod.metadata.deletion_timestamp:
        return "Terminating"
    if pod.status.reason:
        return pod.status.reason
    inits = pod.status.init_container_statuses or []
    for i, status in enumerate(inits):
        state = status.state
        if state and state.terminated and state.terminated.exit_code == 0:
            continue
        if (
            state
            and state.waiting
            and state.waiting.reason
            and state.waiting.reason != "PodInitializing"
        ):
            return f"Init:{state.waiting.reason}"
        if state and state.terminated:
            return f"Init:{state.terminated.reason or 'Error'}"
        return f"Init:{i}/{len(inits)}"
    for status in pod.status.container_statuses or []:
        state = status.state
        if state and state.waiting and state.waiting.reason:
            return state.waiting.reason
    for status in pod.status.container_statuses or []:
        state = status.state
        if state and state.terminated and state.terminated.reason:
            return state.terminated.reason
    return pod.status.phase or "Unknown"


def ready_count(pod: Any) -> str:
    statuses = pod.status.container_statuses or []
    total = len(pod.spec.containers or [])
    return f"{sum(1 for s in statuses if s.ready)}/{total}"


def restart_count(pod: Any) -> int:
    return sum(s.restart_count or 0 for s in pod.status.container_statuses or [])


def needs_attention(pod: Any) -> bool:
    """True for pods `podwhy` should look at when scanning a namespace."""
    phase = pod.status.phase
    if phase == "Succeeded":
        return False
    if phase in ("Pending", "Failed", "Unknown") or pod.metadata.deletion_timestamp:
        return True
    for status in (pod.status.init_container_statuses or []) + (
        pod.status.container_statuses or []
    ):
        if status.state and status.state.waiting:
            return True
    for status in pod.status.container_statuses or []:
        if not status.ready:
            return True
        last = status.last_state.terminated if status.last_state else None
        if last is not None:
            age = age_seconds(last.finished_at)
            if age is None or age < RECENT_RESTART_SECONDS:
                return True
    return False


def fallback(ctx: PodContext) -> Finding:
    """Used when a pod is unhealthy but no rule recognised why."""
    warnings = [e for e in ctx.events if e.type == "Warning"]
    evidence = [f"status: {pod_status(ctx.pod)}, phase: {ctx.pod.status.phase}"]
    evidence += [event_line(e) for e in warnings[-3:]] or ["no warning events"]
    return Finding(
        rule="unrecognised",
        severity=Severity.WARNING,
        title="Pod isn't healthy, but podwhy doesn't recognise the cause",
        explanation=(
            "None of podwhy's checks matched. The recent warning events below are the best "
            "starting point."
        ),
        evidence=evidence,
        fix="Look at the full pod description and logs.",
        commands=[
            ctx.kubectl(f"describe pod {ctx.name}"),
            ctx.kubectl(f"logs {ctx.name} --all-containers --previous"),
        ],
    )


def diagnose(ctx: PodContext, rules: list[Rule] | None = None) -> Diagnosis:
    findings: list[Finding] = []
    for rule in rules if rules is not None else RULES:
        findings.extend(rule(ctx))
    unexplained = not any(f.severity >= Severity.WARNING for f in findings)
    settling = ctx.pod.status.phase == "Pending" and _just_created(ctx.pod)
    if unexplained and needs_attention(ctx.pod) and not settling:
        findings.append(fallback(ctx))
    # Stable sort: severity first, rule order second.
    findings.sort(key=lambda f: -f.severity)
    pod = ctx.pod
    return Diagnosis(
        namespace=ctx.namespace,
        pod=ctx.name,
        phase=pod.status.phase or "Unknown",
        status=pod_status(pod),
        ready=ready_count(pod),
        restarts=restart_count(pod),
        node=pod.spec.node_name,
        owner=ctx.owner,
        findings=findings,
    )


def _just_created(pod: Any) -> bool:
    age = age_seconds(pod.metadata.creation_timestamp)
    return age is not None and age < 30
