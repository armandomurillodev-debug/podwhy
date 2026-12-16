"""Data passed between the collector, the rules and the renderers."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any


class Severity(IntEnum):
    """How bad a finding is. Higher sorts first."""

    INFO = 1
    WARNING = 2
    CRITICAL = 3

    @property
    def label(self) -> str:
        return self.name.lower()


@dataclass
class Finding:
    """One diagnosis: what is wrong, why we think so, and what to do about it."""

    rule: str
    severity: Severity
    title: str
    explanation: str
    evidence: list[str] = field(default_factory=list)
    fix: str = ""
    commands: list[str] = field(default_factory=list)
    container: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "severity": self.severity.label,
            "container": self.container,
            "title": self.title,
            "explanation": self.explanation,
            "evidence": self.evidence,
            "fix": self.fix,
            "commands": self.commands,
        }


@dataclass
class Owner:
    """The controller that manages a pod, resolved through its ReplicaSet."""

    kind: str
    name: str
    desired: int | None = None
    ready: int | None = None
    revision: int | None = None

    @property
    def ref(self) -> str:
        """kubectl-style reference, such as ``deployment/web``."""
        return f"{self.kind.lower()}/{self.name}"


@dataclass
class ObjectLookup:
    """Result of looking up a ConfigMap or Secret by name.

    ``exists`` is ``None`` when we were not allowed to look (RBAC), so rules
    must not claim the object is missing.
    """

    exists: bool | None
    keys: set[str] = field(default_factory=set)


@dataclass
class PodContext:
    """Everything the rules need to know about one pod, fetched up front.

    The rules never talk to the API server, which keeps them easy to test:
    build a PodContext from plain kubernetes client models and call the rule.
    """

    pod: Any  # kubernetes.client.V1Pod
    events: list[Any] = field(default_factory=list)  # CoreV1Event, oldest first
    node: Any | None = None  # V1Node, None if unscheduled or not readable
    node_missing: bool = False  # pod points at a node that no longer exists
    owner: Owner | None = None
    pvcs: dict[str, Any | None] = field(default_factory=dict)  # claim name -> PVC or None
    pvc_events: dict[str, list[Any]] = field(default_factory=dict)
    storage_classes: set[str] | None = None  # None if not readable
    default_storage_class: str | None = None
    configmaps: dict[str, ObjectLookup] = field(default_factory=dict)
    secrets: dict[str, ObjectLookup] = field(default_factory=dict)
    logs: dict[str, str] = field(default_factory=dict)  # container -> log tail
    logs_previous: dict[str, bool] = field(default_factory=dict)  # tail is from last run

    @property
    def name(self) -> str:
        return self.pod.metadata.name

    @property
    def namespace(self) -> str:
        return self.pod.metadata.namespace

    @property
    def target(self) -> str:
        """What to point kubectl at when suggesting a change."""
        return self.owner.ref if self.owner else f"pod/{self.name}"

    def kubectl(self, args: str) -> str:
        return f"kubectl -n {self.namespace} {args}"


@dataclass
class Diagnosis:
    """All findings for one pod plus a short status line."""

    namespace: str
    pod: str
    phase: str
    status: str
    ready: str
    restarts: int
    node: str | None
    owner: Owner | None
    findings: list[Finding]

    @property
    def healthy(self) -> bool:
        return not any(f.severity >= Severity.WARNING for f in self.findings)

    @property
    def worst(self) -> Severity | None:
        return max((f.severity for f in self.findings), default=None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "pod": self.pod,
            "phase": self.phase,
            "status": self.status,
            "ready": self.ready,
            "restarts": self.restarts,
            "node": self.node,
            "owner": (
                {
                    "kind": self.owner.kind,
                    "name": self.owner.name,
                    "desired": self.owner.desired,
                    "ready": self.owner.ready,
                }
                if self.owner
                else None
            ),
            "healthy": self.healthy,
            "findings": [f.to_dict() for f in self.findings],
        }
