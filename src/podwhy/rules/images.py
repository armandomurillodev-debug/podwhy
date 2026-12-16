"""Image pull failures: ErrImagePull, ImagePullBackOff, InvalidImageName."""

from __future__ import annotations

from ..models import Finding, PodContext, Severity
from ._util import containers, event_line, events_for, matches

PULL_REASONS = {"ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"}

# Checked in order. A registry can answer differently from one retry to the next
# (for example "not found" and then "429 Too Many Requests"), so the most specific
# answer seen in any event wins over the most recent one.
PATTERNS = [
    ("ambiguous", (r"pull access denied", r"may require authorization")),
    ("not-found", (r"not found", r"manifest unknown", r"notfound", r"name unknown")),
    (
        "auth",
        (r"unauthorized", r"authentication required", r"\b401\b", r"\b403\b", r"forbidden"),
    ),
    (
        "network",
        (
            r"no such host",
            r"i/o timeout",
            r"connection refused",
            r"dial tcp",
            r"context deadline exceeded",
            r"network is unreachable",
            r"x509",
            r"certificate",
        ),
    ),
    ("rate-limit", (r"toomanyrequests", r"too many requests", r"\b429\b", r"rate limit")),
]


def registry_of(image: str) -> str:
    first, sep, _ = image.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        return first
    return "docker.io"


def classify(messages: list[str]) -> tuple[str, str]:
    """Return (category, the message that shows it)."""
    for category, patterns in PATTERNS:
        for message in reversed(messages):
            if matches(message, *patterns):
                return category, message
    return "unknown", messages[-1] if messages else ""


def image_pull(ctx: PodContext) -> list[Finding]:
    findings = []
    for cv in containers(ctx):
        reason = cv.waiting_reason
        if reason not in PULL_REASONS:
            continue
        image = cv.spec.image or "?"
        failed = [
            e
            for e in events_for(ctx, cv, ["Failed"])
            if "failed to pull" in (e.message or "").lower()
        ]
        messages = [e.message or "" for e in failed] + [cv.waiting.message or ""]
        category, shown = classify([m for m in messages if m])
        evidence = [f"{cv.label} is waiting: {reason}", f"image: {image}"]
        event = next((e for e in reversed(failed) if e.message == shown), None)
        if event is not None:
            evidence.append(event_line(event, 400))
        elif shown:
            evidence.append(f"message: {shown}")

        registry = registry_of(image)
        commands = [ctx.kubectl(f"set image {ctx.target} {cv.name}=<image>:<tag-that-exists>")]
        if ctx.owner and ctx.owner.kind == "Deployment" and (ctx.owner.revision or 0) > 1:
            commands.append(ctx.kubectl(f"rollout undo {ctx.target}"))

        if reason == "InvalidImageName":
            title = f'Image name "{image}" is not a valid image reference'
            explanation = (
                "Kubernetes can't parse the image name, so it never tries to pull it. "
                "Common causes are uppercase letters, a stray space or a template variable "
                "that was never filled in."
            )
            fix = "Correct the image name in the manifest."
        elif reason == "ErrImageNeverPull":
            title = f'Image "{image}" isn\'t on the node and pulling is disabled'
            explanation = (
                "imagePullPolicy is Never, so the kubelet only uses images already on the node, "
                "and this one isn't there."
            )
            fix = (
                "Load the image onto the node (for kind: `kind load docker-image IMAGE`) "
                "or change imagePullPolicy to IfNotPresent."
            )
            commands = []
        elif category == "not-found":
            title = f'Image "{image}" doesn\'t exist'
            last = image.rsplit("/", 1)[-1]
            tag = last.split("@")[0].rsplit(":", 1)[1] if ":" in last else "latest"
            explanation = (
                f'The registry has no image by that name and tag ("{tag}"). Usually the tag is '
                "mistyped, was never pushed, or the CI build that should have pushed it failed."
            )
            fix = "Push the missing tag, or point the workload at a tag that exists."
        elif category in ("ambiguous", "auth"):
            secrets = [s.name for s in ctx.pod.spec.image_pull_secrets or []]
            missing = [s for s in secrets if ctx.secrets.get(s) and ctx.secrets[s].exists is False]
            title = f'Registry {registry} refused to give the node "{image}"'
            explanation = (
                "The registry answered but denied access. Either the repository is private and "
                "the pod has no working credentials for it"
            )
            explanation += (
                ", or the repository name is wrong (registries often say 'access denied' "
                "instead of 'not found')."
                if category == "ambiguous"
                else "."
            )
            if missing:
                explanation += f" The pod's imagePullSecret \"{missing[0]}\" doesn't exist."
            elif secrets:
                explanation += (
                    f" The pod uses imagePullSecrets {', '.join(secrets)}; "
                    "check they are for this registry and not expired."
                )
            else:
                explanation += " The pod has no imagePullSecrets."
            fix = (
                "Double-check the repository name. If it's private, create a pull secret and "
                "reference it from the pod spec (or its service account)."
            )
            commands = [_pull_secret_cmd(ctx, registry)]
        elif category == "network":
            title = f"The node can't reach the registry {registry}"
            explanation = (
                f"The image name may be fine, but the node failed to connect to {registry}. "
                "That points at DNS, a firewall or proxy, or (for x509 errors) a registry "
                "certificate the node doesn't trust."
            )
            fix = (
                "Check the registry hostname for typos, then test from a node: "
                f"`crictl pull {image}`. Fix DNS, egress rules or the node's CA trust as needed."
            )
            commands = []
        elif category == "rate-limit":
            title = f'Registry rate limit hit while pulling "{image}"'
            explanation = (
                "The registry refused the pull because too many anonymous pulls came from this "
                "node's IP. Docker Hub does this to unauthenticated clients."
            )
            fix = (
                "Authenticate pulls with an imagePullSecret, or mirror the image to your own "
                "registry."
            )
            commands = [_pull_secret_cmd(ctx, registry)]
        else:
            title = f'Kubernetes can\'t pull image "{image}"'
            explanation = "The image pull failed. The event message below has the registry's reply."
            fix = "Fix the image reference or registry access, then let the pod retry."

        findings.append(
            Finding(
                rule="image-pull",
                severity=Severity.CRITICAL,
                title=title,
                explanation=explanation,
                evidence=evidence,
                fix=fix,
                commands=commands,
                container=cv.name,
            )
        )
    return findings


def _pull_secret_cmd(ctx: PodContext, registry: str) -> str:
    server = "https://index.docker.io/v1/" if registry == "docker.io" else registry
    return ctx.kubectl(
        f"create secret docker-registry regcred --docker-server={server} "
        "--docker-username=<user> --docker-password=<token>"
    )
