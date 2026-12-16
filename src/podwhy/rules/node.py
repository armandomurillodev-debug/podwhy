"""Problems that come from the node or the pod's lifecycle, not the app."""

from __future__ import annotations

from ..models import Finding, PodContext, Severity
from ._util import age_seconds, containers, shorten

PRESSURE = {
    "MemoryPressure": "low on memory",
    "DiskPressure": "low on disk space",
    "PIDPressure": "running out of process IDs",
    "NetworkUnavailable": "without a working network",
}


def evicted(ctx: PodContext) -> list[Finding]:
    status = ctx.pod.status
    if status.reason != "Evicted":
        return []
    message = status.message or ""
    resource = "resources"
    for candidate in ("memory", "ephemeral-storage", "pid", "nodefs", "imagefs"):
        if candidate in message:
            resource = candidate
            break
    return [
        Finding(
            rule="evicted",
            severity=Severity.WARNING,
            title=f"Pod was evicted because its node ran low on {resource}",
            explanation=(
                "The kubelet removed this pod to protect the node. Its controller has usually "
                "started a replacement already, so this pod is a leftover record. If it keeps "
                "happening, the pods on that node use more than they request."
            ),
            evidence=[f"status: Evicted: {shorten(message, 300)}"],
            fix=(
                f"Set realistic {resource} requests and limits so the scheduler accounts for real "
                "usage. Evicted pods can be deleted safely once you've read this."
            ),
            commands=[ctx.kubectl(f"delete pod {ctx.name}")],
        )
    ]


def node_health(ctx: PodContext) -> list[Finding]:
    node_name = ctx.pod.spec.node_name
    if not node_name:
        return []
    if ctx.node_missing:
        return [
            Finding(
                rule="node",
                severity=Severity.CRITICAL,
                title=f'The pod\'s node "{node_name}" no longer exists',
                explanation=(
                    "The pod is bound to a node that was removed (scaled down, replaced or "
                    "crashed). It can't run there and its status won't update."
                ),
                evidence=[f"spec.nodeName={node_name}, node not found"],
                fix="Delete the pod so its controller creates a replacement on a live node.",
                commands=[ctx.kubectl(f"delete pod {ctx.name}")],
            )
        ]
    node = ctx.node
    if node is None:
        return []
    findings = []
    conditions = {c.type: c for c in (node.status.conditions or [])}
    ready = conditions.get("Ready")
    if ready is not None and ready.status != "True":
        state = "NotReady" if ready.status == "False" else "Unknown (the node stopped reporting)"
        findings.append(
            Finding(
                rule="node",
                severity=Severity.CRITICAL,
                title=f'Node "{node_name}" is {state.split(" ")[0]}',
                explanation=(
                    f"The node running this pod is {state}. Pods on it can't be started, "
                    "restarted or reported on. After about five minutes Kubernetes evicts them "
                    "and reschedules elsewhere."
                ),
                evidence=[
                    f"node condition Ready={ready.status}: "
                    + shorten(ready.message or ready.reason or "")
                ],
                fix="Check the node itself: kubelet and runtime status, disk and network.",
                commands=[f"kubectl describe node {node_name}"],
            )
        )
    for kind, meaning in PRESSURE.items():
        cond = conditions.get(kind)
        if cond is not None and cond.status == "True":
            findings.append(
                Finding(
                    rule="node",
                    severity=Severity.WARNING,
                    title=f'Node "{node_name}" is {meaning} ({kind})',
                    explanation=(
                        f"The node reports {kind}. The kubelet may evict pods and the scheduler "
                        "avoids placing new ones there."
                    ),
                    evidence=[f"node condition {kind}=True: {shorten(cond.message or '')}"],
                    fix="Free up the resource on the node, or move workloads off it.",
                    commands=[f"kubectl describe node {node_name}"],
                )
            )
    if node.spec and node.spec.unschedulable:
        findings.append(
            Finding(
                rule="node",
                severity=Severity.INFO,
                title=f'Node "{node_name}" is cordoned',
                explanation="No new pods will be scheduled there, probably for maintenance.",
                evidence=["node spec.unschedulable=true"],
            )
        )
    return findings


def stuck_terminating(ctx: PodContext) -> list[Finding]:
    meta = ctx.pod.metadata
    if not meta.deletion_timestamp:
        return []
    age = age_seconds(meta.deletion_timestamp) or 0
    grace = meta.deletion_grace_period_seconds or 30
    if age < grace + 60:
        return []
    finalizers = meta.finalizers or []
    evidence = [f"deletion requested {int(age // 60)}m ago, grace period {grace}s"]
    if finalizers:
        evidence.append(f"finalizers: {', '.join(finalizers)}")
        cause = (
            "It still has finalizers, which means a controller has to finish cleanup before "
            "the pod can go. That controller may be down."
        )
        fix = "Find the controller that owns the finalizer. Removing it by hand skips that cleanup."
    else:
        cause = (
            "That usually means its node is down and the kubelet can't confirm the containers "
            "stopped, or a container ignores SIGTERM."
        )
        fix = "Check the node. If the node is gone for good, force delete the pod."
    return [
        Finding(
            rule="terminating",
            severity=Severity.WARNING,
            title="Pod is stuck terminating",
            explanation=f"The pod was deleted but is still here. {cause}",
            evidence=evidence,
            fix=fix,
            commands=[ctx.kubectl(f"delete pod {ctx.name} --grace-period=0 --force")],
        )
    ]


def best_effort(ctx: PodContext) -> list[Finding]:
    """A note, not a failure: pods without requests are evicted first."""
    if ctx.pod.status.qos_class != "BestEffort":
        return []
    names = [cv.name for cv in containers(ctx) if not cv.init]
    return [
        Finding(
            rule="no-resources",
            severity=Severity.INFO,
            title="No CPU or memory requests set (BestEffort)",
            explanation=(
                "Without requests the scheduler can't plan for this pod and it's the first to be "
                "evicted when the node runs low."
            ),
            evidence=[f"containers without requests: {', '.join(names)}"],
            fix="Set resources.requests (and a memory limit) on each container.",
        )
    ]
