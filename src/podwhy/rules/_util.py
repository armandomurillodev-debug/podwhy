"""Small helpers shared by the rules."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from ..models import PodContext


@dataclass
class ContainerView:
    """A container's spec and status side by side."""

    name: str
    init: bool
    spec: Any | None
    status: Any | None

    @property
    def label(self) -> str:
        return f'{"init container" if self.init else "container"} "{self.name}"'

    @property
    def waiting(self) -> Any | None:
        state = self.status.state if self.status else None
        return state.waiting if state else None

    @property
    def running(self) -> Any | None:
        state = self.status.state if self.status else None
        return state.running if state else None

    @property
    def terminated(self) -> Any | None:
        state = self.status.state if self.status else None
        return state.terminated if state else None

    @property
    def last_terminated(self) -> Any | None:
        last = self.status.last_state if self.status else None
        return last.terminated if last else None

    @property
    def recent_termination(self) -> Any | None:
        """The termination that explains the current trouble, if any."""
        return self.terminated or self.last_terminated

    @property
    def waiting_reason(self) -> str | None:
        return self.waiting.reason if self.waiting else None

    @property
    def restarts(self) -> int:
        return (self.status.restart_count or 0) if self.status else 0

    @property
    def field_path(self) -> str:
        return f"spec.{'initContainers' if self.init else 'containers'}{{{self.name}}}"


def containers(ctx: PodContext) -> Iterator[ContainerView]:
    pod = ctx.pod
    for init, specs, statuses in (
        (True, pod.spec.init_containers, pod.status.init_container_statuses),
        (False, pod.spec.containers, pod.status.container_statuses),
    ):
        by_name = {s.name: s for s in statuses or []}
        for spec in specs or []:
            yield ContainerView(spec.name, init, spec, by_name.get(spec.name))


def events_for(ctx: PodContext, cv: ContainerView | None = None, reasons: Iterable[str] = ()):
    """Pod events, optionally only those about one container or with given reasons."""
    reasons = set(reasons)
    out = []
    for event in ctx.events:
        if reasons and event.reason not in reasons:
            continue
        if cv is not None:
            path = (
                getattr(event.involved_object, "field_path", None)
                if event.involved_object
                else None
            )
            if path and path != cv.field_path:
                continue
        out.append(event)
    return out


def event_line(event: Any, limit: int = 240) -> str:
    count = getattr(event, "count", None) or 1
    times = f" (x{count})" if count > 1 else ""
    return f"event {event.reason}{times}: {shorten(event.message or '', limit)}"


def shorten(text: str, limit: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def log_tail(ctx: PodContext, name: str, lines: int = 5) -> list[str]:
    text = ctx.logs.get(name, "")
    kept = [line.rstrip() for line in text.splitlines() if line.strip()]
    prefix = "log (previous run)" if ctx.logs_previous.get(name) else "log"
    return [f"{prefix}: {shorten(line, 200)}" for line in kept[-lines:]]


def resource(cv: ContainerView, kind: str, name: str) -> str | None:
    res = cv.spec.resources if cv.spec else None
    values = getattr(res, kind, None) if res else None
    return (values or {}).get(name)


def age_seconds(when: dt.datetime | None) -> float | None:
    if not when:
        return None
    now = dt.datetime.now(dt.timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return (now - when).total_seconds()


def matches(text: str, *patterns: str) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)
