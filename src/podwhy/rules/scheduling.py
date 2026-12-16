"""Pods stuck in Pending: scheduler refusals and storage that never binds."""

from __future__ import annotations

import re

from ..models import Finding, PodContext, Severity
from ._util import containers, event_line, shorten

_REASON_SPLIT = re.compile(r",\s*(?=\d+\s)")


def _condition(pod, kind: str):
    for cond in pod.status.conditions or []:
        if cond.type == kind:
            return cond
    return None


def scheduler_reasons(message: str) -> list[tuple[int, str]]:
    """Split '0/3 nodes are available: 1 Insufficient cpu, 2 node(s) had ...' into parts."""
    head = message.split(". preemption:")[0]
    _, sep, tail = head.partition("available: ")
    if not sep:
        return []
    parts = []
    for chunk in _REASON_SPLIT.split(tail.rstrip(". ")):
        match = re.match(r"(\d+)\s+(.*)", chunk.strip())
        if match:
            parts.append((int(match.group(1)), match.group(2).strip()))
    return parts


def _requests(ctx: PodContext, name: str) -> str:
    raw = []
    for cv in containers(ctx):
        if cv.init:
            continue
        value = ((cv.spec.resources.requests or {}) if cv.spec.resources else {}).get(name)
        if value:
            raw.append(f"{cv.name}={value}")
    return ", ".join(raw) if raw else "none"


def _is_storage(reason: str) -> bool:
    return "persistentvolumeclaim" in reason.lower()


def _explain(ctx: PodContext, reason: str) -> tuple[str, str, list[str]]:
    """Return (plain-language cause, fix, commands) for one scheduler reason."""
    pod = ctx.pod
    match = re.match(r"Insufficient (\S+)", reason)
    if match:
        res = match.group(1)
        return (
            f"not enough free {res.upper() if res == 'cpu' else res} for its requests "
            f"({_requests(ctx, res)})",
            f"Lower the {res} request if it's larger than the app needs, free capacity, or add "
            "nodes. Requests reserve capacity even when the app is idle.",
            ["kubectl describe nodes | grep -A 8 'Allocated resources'"],
        )
    if "node affinity/selector" in reason or "didn't match node selector" in reason:
        selector = pod.spec.node_selector or {}
        shown = ", ".join(f"{k}={v}" for k, v in selector.items()) or "nodeAffinity rules"
        commands = ["kubectl get nodes --show-labels"]
        if selector:
            k, v = next(iter(selector.items()))
            commands.append(f"kubectl label node <node-name> {k}={v}")
        return (
            f"no node has the labels it asks for ({shown})",
            "Fix the nodeSelector/affinity in the manifest, or label a node to match.",
            commands,
        )
    if "untolerated taint" in reason or "had taint" in reason:
        taint = re.search(r"\{(.*?)\}", reason)
        shown = taint.group(1) if taint else "see message"
        return (
            f"nodes have a taint it doesn't tolerate ({shown})",
            "Add a matching toleration to the pod if it's meant to run there, or remove the taint.",
            ["kubectl get nodes -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints"],
        )
    if _is_storage(reason):
        return (
            "its PersistentVolumeClaim isn't bound to a volume yet",
            "Fix the claim first (see the storage finding).",
            [ctx.kubectl("get pvc")],
        )
    if "were unschedulable" in reason:
        return (
            "nodes are cordoned (marked unschedulable)",
            "Uncordon a node when its maintenance is done.",
            ["kubectl get nodes", "kubectl uncordon <node-name>"],
        )
    if "Too many pods" in reason:
        return (
            "nodes are at their maximum pod count",
            "Add nodes or raise the kubelet's maxPods.",
            [],
        )
    if "free ports" in reason:
        return (
            "the pod asks for a hostPort that's already taken on every node",
            "Drop hostPort and use a Service, or make sure only one pod per node needs it.",
            [],
        )
    if "volume node affinity conflict" in reason:
        return (
            "its volume lives in a zone where no suitable node is available",
            "Schedule the pod in the volume's zone or recreate the volume where nodes exist.",
            ["kubectl get pv -o wide"],
        )
    if "anti-affinity" in reason or "pod affinity" in reason:
        return (
            "pod (anti-)affinity rules rule out every node",
            "Relax the podAntiAffinity (for example preferred instead of required) or add nodes.",
            [],
        )
    return (reason, "See the scheduler message.", [])


def unschedulable(ctx: PodContext) -> list[Finding]:
    pod = ctx.pod
    if pod.status.phase != "Pending" or pod.spec.node_name:
        return []
    cond = _condition(pod, "PodScheduled")
    if cond is None or cond.status != "False":
        return []
    if cond.reason == "SchedulingGated":
        return [
            Finding(
                rule="unschedulable",
                severity=Severity.WARNING,
                title="Pod is held back by scheduling gates",
                explanation=(
                    "The pod has schedulingGates, so the scheduler won't place it until a "
                    "controller removes them."
                ),
                evidence=[f"schedulingGates: {[g.name for g in pod.spec.scheduling_gates or []]}"],
                fix=(
                    "Find the controller that owns the gate (often a queueing system) and check "
                    "why it hasn't released it."
                ),
            )
        ]
    message = cond.message or ""
    parts = scheduler_reasons(message)
    if not parts and "available: " in message:
        # Newer schedulers sometimes give a reason with no node count.
        reason = message.split("available: ", 1)[1].split(". preemption:")[0]
        parts = [(0, reason)]
    if not parts:
        explanation = "The scheduler couldn't find a node for this pod."
        fix, commands = "See the scheduler message.", []
        title = "Pod can't be scheduled on any node"
    else:
        explained = [(count, _explain(ctx, reason)) for count, reason in parts]
        # Put taints last: they usually belong to control-plane nodes and are noise.
        explained.sort(key=lambda item: "taint" in item[1][0])
        lines = [
            f"{count} node(s): {cause}" if count else cause for count, (cause, _, _) in explained
        ]
        total = re.match(r"0/(\d+)", message)
        if total and total.group(1) == "1":
            intro = "The cluster's only node can't take the pod:"
        elif total:
            intro = f"The scheduler checked all {total.group(1)} nodes and none can take the pod:"
        else:
            intro = "No node can take the pod:"
        explanation = f"{intro}\n" + "\n".join(f"  - {line}" for line in lines)
        fix = explained[0][1][1]
        commands = explained[0][1][2]
        title = f"Pod can't be scheduled: {explained[0][1][0]}"
    evidence = [f"scheduler: {shorten(message, 300)}"]
    # When storage is the only blocker, the PVC finding is the real diagnosis.
    storage_only = bool(parts) and all(_is_storage(reason) for _, reason in parts)
    return [
        Finding(
            rule="unschedulable",
            severity=Severity.WARNING if storage_only and ctx.pvcs else Severity.CRITICAL,
            title=title,
            explanation=explanation,
            evidence=evidence,
            fix=fix,
            commands=commands,
        )
    ]


def pvc_problems(ctx: PodContext) -> list[Finding]:
    findings = []
    for claim, pvc in ctx.pvcs.items():
        if pvc is None:
            findings.append(
                Finding(
                    rule="pvc",
                    severity=Severity.CRITICAL,
                    title=f'PersistentVolumeClaim "{claim}" doesn\'t exist',
                    explanation=(
                        "The pod mounts a claim that isn't in this namespace, so it can't be "
                        "scheduled. Claims are namespaced and the name must match exactly."
                    ),
                    evidence=[f'volume references claimName "{claim}"'],
                    fix="Create the PVC or correct claimName in the manifest.",
                    commands=[ctx.kubectl("get pvc")],
                )
            )
            continue
        phase = pvc.status.phase if pvc.status else None
        if phase == "Bound":
            continue
        sc = pvc.spec.storage_class_name
        events = ctx.pvc_events.get(claim, [])
        evidence = [f'PVC "{claim}" is {phase}, storageClassName={sc or "(default)"}']
        evidence += [event_line(e) for e in events[-2:]]
        if phase == "Lost":
            title = f'PersistentVolumeClaim "{claim}" lost its volume'
            explanation = "The PersistentVolume behind this claim was deleted or is unreachable."
            fix = "Restore the PV from backup or recreate the claim."
            commands = [ctx.kubectl(f"describe pvc {claim}")]
        elif sc and ctx.storage_classes is not None and sc not in ctx.storage_classes:
            title = f'StorageClass "{sc}" doesn\'t exist'
            available = ", ".join(sorted(ctx.storage_classes)) or "none"
            explanation = (
                f'PVC "{claim}" asks for StorageClass "{sc}", which isn\'t defined in the cluster, '
                "so nothing will ever provision a volume for it and the pod stays Pending."
            )
            evidence.append(f"StorageClasses in the cluster: {available}")
            fix = (
                "Change storageClassName to one that exists. A PVC's storage class can't be "
                "edited, so delete and recreate the claim."
            )
            commands = ["kubectl get storageclass"]
        elif not sc and ctx.storage_classes is not None and not ctx.default_storage_class:
            title = f'PersistentVolumeClaim "{claim}" has no StorageClass and there is no default'
            explanation = (
                "Without a storageClassName or a default StorageClass, the claim waits for an "
                "admin to create a matching PersistentVolume by hand."
            )
            fix = "Set storageClassName, mark a StorageClass as default, or create a matching PV."
            commands = ["kubectl get storageclass"]
        elif any(e.reason == "WaitForFirstConsumer" for e in events) and not ctx.pod.spec.node_name:
            # Normal: the volume is created once the pod is scheduled. Another rule
            # will say why it isn't.
            continue
        else:
            title = f'PersistentVolumeClaim "{claim}" is stuck {phase or "unbound"}'
            explanation = (
                "The claim hasn't been bound to a volume, so the pod can't start. The "
                "provisioner's events usually say why (quota, zone or driver errors)."
            )
            fix = "Check the claim's events and the storage provisioner's logs."
            commands = [ctx.kubectl(f"describe pvc {claim}")]
        findings.append(
            Finding(
                rule="pvc",
                severity=Severity.CRITICAL,
                title=title,
                explanation=explanation,
                evidence=evidence,
                fix=fix,
                commands=commands,
            )
        )
    return findings
