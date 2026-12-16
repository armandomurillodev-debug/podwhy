"""Missing ConfigMaps, Secrets and keys, and other CreateContainerConfigError causes."""

from __future__ import annotations

from collections import defaultdict

from ..models import Finding, PodContext, Severity
from ..refs import Ref, pod_refs
from ._util import containers, event_line, events_for, matches, shorten


def missing_refs(ctx: PodContext) -> list[Finding]:
    findings = []
    missing_objects: dict[tuple[str, str], list[Ref]] = defaultdict(list)
    missing_keys: dict[tuple[str, str, str], list[Ref]] = defaultdict(list)
    for ref in pod_refs(ctx.pod):
        lookups = ctx.configmaps if ref.kind == "ConfigMap" else ctx.secrets
        lookup = lookups.get(ref.name)
        if lookup is None or lookup.exists is None:
            continue  # not looked up, or RBAC wouldn't let us
        if lookup.exists is False:
            missing_objects[(ref.kind, ref.name)].append(ref)
        elif ref.key and ref.key not in lookup.keys:
            missing_keys[(ref.kind, ref.name, ref.key)].append(ref)

    for (kind, name), refs in missing_objects.items():
        required = [r for r in refs if not r.optional]
        if refs[0].where == "imagePullSecrets":
            findings.append(
                Finding(
                    rule="missing-reference",
                    severity=Severity.WARNING,
                    title=f'imagePullSecret "{name}" doesn\'t exist',
                    explanation=(
                        "The pod lists a registry pull secret that isn't in this namespace, so "
                        "pulls from private registries will be made without credentials. "
                        "Pull secrets are per-namespace; one in another namespace doesn't count."
                    ),
                    evidence=[f'spec.imagePullSecrets references Secret "{name}"'],
                    fix="Create the secret in this namespace or remove the reference.",
                )
            )
            continue
        if not required:
            continue
        used_by = sorted({r.where for r in required})
        creating = (
            f"create configmap {name} --from-literal=KEY=VALUE"
            if kind == "ConfigMap"
            else f"create secret generic {name} --from-literal=KEY=VALUE"
        )
        findings.append(
            Finding(
                rule="missing-reference",
                severity=Severity.CRITICAL,
                title=f'{kind} "{name}" doesn\'t exist',
                explanation=(
                    f'The pod needs the {kind} "{name}" but there is no such {kind} in namespace '
                    f"\"{ctx.namespace}\", so the kubelet can't build the container's "
                    "environment or volumes and won't start it. It's usually a typo, an object "
                    "created in another namespace, or a step in the deploy that didn't run."
                ),
                evidence=[f"referenced by {w}" for w in used_by] + _related_events(ctx, name),
                fix=(
                    f"Create the {kind} (or fix the name in the manifest). The pod retries on its "
                    "own once it exists."
                ),
                commands=[ctx.kubectl(f"get {kind.lower()}s"), ctx.kubectl(creating)],
            )
        )

    for (kind, name, key), refs in missing_keys.items():
        required = [r for r in refs if not r.optional]
        if not required:
            continue
        lookups = ctx.configmaps if kind == "ConfigMap" else ctx.secrets
        available = sorted(lookups[name].keys)
        findings.append(
            Finding(
                rule="missing-reference",
                severity=Severity.CRITICAL,
                title=f'{kind} "{name}" has no key "{key}"',
                explanation=(
                    f'The {kind} exists, but the pod asks for key "{key}", which isn\'t in it. '
                    "Keys are case-sensitive, so check for typos and different spellings."
                ),
                evidence=[f"referenced by {r.where}" for r in required]
                + [f'keys in {kind} "{name}": {", ".join(available) or "(none)"}'],
                fix=f'Add the key "{key}" to the {kind}, or change the pod to use an existing key.',
                commands=[ctx.kubectl(f"describe {kind.lower()} {name}")],
            )
        )
    return findings


def _related_events(ctx: PodContext, name: str) -> list[str]:
    for event in reversed(ctx.events):
        if event.type == "Warning" and name in (event.message or ""):
            return [event_line(event)]
    return []


def config_error(ctx: PodContext) -> list[Finding]:
    """CreateContainerConfigError that missing_refs can't explain (security context etc)."""
    findings = []
    explained = {
        name for name, lookup in {**ctx.configmaps, **ctx.secrets}.items() if lookup.exists is False
    }
    for cv in containers(ctx):
        if cv.waiting_reason != "CreateContainerConfigError":
            continue
        message = cv.waiting.message or ""
        if any(f'"{name}"' in message or f"/{name}" in message for name in explained):
            continue
        readable = any(lookup.exists for lookup in {**ctx.configmaps, **ctx.secrets}.values())
        if matches(message, r"couldn't find key") and readable:
            continue  # missing_refs reports this when it could read the object
        if matches(message, r"runasnonroot"):
            title = (
                f"{cv.label[:1].upper() + cv.label[1:]} would run as root, which the pod forbids"
            )
            explanation = (
                "The securityContext sets runAsNonRoot: true, but the image's default user is "
                "root (or a non-numeric user Kubernetes can't verify)."
            )
            fix = (
                "Set securityContext.runAsUser to a non-zero UID, or build the image with a "
                "numeric non-root USER."
            )
        else:
            title = f"Kubernetes can't build the configuration for {cv.label}"
            explanation = (
                "The kubelet rejected the container's configuration. The message says why."
            )
            fix = (
                "Fix what the message names (usually a missing ConfigMap/Secret or key) and "
                "the pod retries."
            )
        evidence = [f"{cv.label}: CreateContainerConfigError: {shorten(message)}"]
        evidence += [event_line(e) for e in events_for(ctx, cv, ["Failed"])[-1:]]
        findings.append(
            Finding(
                rule="config-error",
                severity=Severity.CRITICAL,
                title=title,
                explanation=explanation,
                evidence=evidence,
                fix=fix,
                container=cv.name,
            )
        )
    return findings
