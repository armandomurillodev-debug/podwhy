"""Liveness, readiness and startup probes that fail."""

from __future__ import annotations

import re
from typing import Any

from ..models import Finding, PodContext, Severity
from ._util import ContainerView, containers, event_line, events_for, matches


def describe_probe(probe: Any) -> str:
    if probe.http_get:
        h = probe.http_get
        what = f"HTTP GET {(h.scheme or 'HTTP').lower()}://:{h.port}{h.path or '/'}"
    elif probe.tcp_socket:
        what = f"TCP connect to port {probe.tcp_socket.port}"
    elif getattr(probe, "_exec", None):
        command = probe._exec.command or []
        what = f"exec `{' '.join(command)}`"
    elif getattr(probe, "grpc", None):
        what = f"gRPC health check on port {probe.grpc.port}"
    else:
        what = "unknown check"
    delay = probe.initial_delay_seconds or 0
    period = probe.period_seconds or 10
    timeout = probe.timeout_seconds or 1
    failures = probe.failure_threshold or 3
    return (
        f"{what}, first after {delay}s, every {period}s, timeout {timeout}s, "
        f"fails after {failures} misses"
    )


def probe_port(probe: Any) -> Any:
    for attr in ("http_get", "tcp_socket", "grpc"):
        handler = getattr(probe, attr, None)
        if handler is not None:
            return handler.port
    return None


def declared_ports(cv: ContainerView) -> tuple[set[int], set[str]]:
    numbers, names = set(), set()
    for port in cv.spec.ports or []:
        numbers.add(port.container_port)
        if port.name:
            names.add(port.name)
    return numbers, names


def port_mismatch(cv: ContainerView, probe: Any) -> str | None:
    """Explain a probe that targets a port the container doesn't declare."""
    port = probe_port(probe)
    if port is None:
        return None
    numbers, names = declared_ports(cv)
    if isinstance(port, str) and not port.isdigit():
        if port not in names:
            return (
                f'the probe uses named port "{port}", but the container defines no port '
                "with that name"
            )
        return None
    if numbers and int(port) not in numbers:
        listed = ", ".join(str(n) for n in sorted(numbers))
        return f"the probe checks port {port}, but the container declares port(s) {listed}"
    return None


def _analyse(message: str, cv: ContainerView, probe: Any) -> str:
    mismatch = port_mismatch(cv, probe)
    if mismatch:
        return f"Likely cause: {mismatch}."
    if matches(message, r"connection refused"):
        return (
            "Nothing was listening on the probe's port: the app isn't up yet, crashed, or "
            "listens on another port or only on 127.0.0.1."
        )
    status = re.search(r"statuscode: (\d+)", message, re.IGNORECASE)
    if status:
        code = int(status.group(1))
        if code == 404:
            return "The app answered 404 Not Found, so the probe path is probably wrong."
        if code in (401, 403):
            return f"The app answered {code}; health endpoints shouldn't require auth."
        if code >= 500:
            return (
                f"The app answered {code}: it's up but reports itself unhealthy (often a "
                "dependency check failing)."
            )
        return f"The app answered HTTP {code}; probes only accept 200-399."
    if matches(message, r"timeout", r"deadline exceeded", r"timed out"):
        return (
            "The app didn't answer within the probe's timeout. It may be slow to start, "
            "overloaded, or CPU-throttled."
        )
    return "See the probe failure message."


def probe_failures(ctx: PodContext) -> list[Finding]:
    findings = []
    for cv in containers(ctx):
        if cv.init or not cv.spec:
            continue
        unhealthy = events_for(ctx, cv, ["Unhealthy"])
        for kind in ("Startup", "Liveness", "Readiness"):
            probe = getattr(cv.spec, f"{kind.lower()}_probe", None)
            failures = [e for e in unhealthy if (e.message or "").startswith(f"{kind} probe")]
            if not failures or probe is None:
                continue
            if kind == "Readiness" and cv.status and cv.status.ready:
                continue  # it recovered
            last = failures[-1]
            message = last.message or ""
            evidence = [event_line(last), f"{kind.lower()} probe: {describe_probe(probe)}"]
            numbers, _ = declared_ports(cv)
            if numbers:
                evidence.append(f"container ports: {', '.join(str(n) for n in sorted(numbers))}")
            cause = _analyse(message, cv, probe)
            if kind == "Readiness":
                findings.append(
                    Finding(
                        rule="probe",
                        severity=Severity.WARNING,
                        title=(
                            f"{cv.label[:1].upper() + cv.label[1:]} is running but not Ready "
                            "(readiness probe failing)"
                        ),
                        explanation=(
                            "The container is up, but its readiness probe fails, so Services "
                            f"send it no traffic. {cause}"
                        ),
                        evidence=evidence,
                        fix=(
                            "Point the probe at an endpoint and port the app serves, or fix "
                            "whatever makes the app report not-ready."
                        ),
                        container=cv.name,
                    )
                )
                continue
            killing = cv.restarts > 0 or bool(events_for(ctx, cv, ["Killing"]))
            mismatch = port_mismatch(cv, probe)
            numbers, _ = declared_ports(cv)
            if mismatch and len(numbers) == 1:
                fix = f"Point the probe at port {next(iter(numbers))}, where the app listens."
            else:
                fix = "Make the probe match the app (port, path, timeout)."
            slow_start = (probe.initial_delay_seconds or 0) < 10 and cv.spec.startup_probe is None
            if slow_start and kind == "Liveness" and not mismatch:
                fix += (
                    " If the app is just slow to start, add a startupProbe so liveness checks "
                    "wait until it's up."
                )
            findings.append(
                Finding(
                    rule="probe",
                    severity=Severity.CRITICAL if killing else Severity.WARNING,
                    title=(
                        f"{kind} probe is restarting {cv.label}"
                        if killing
                        else f"{kind} probe is failing for {cv.label}"
                    ),
                    explanation=(
                        f"Kubernetes kills and restarts a container whose {kind.lower()} probe "
                        f"keeps failing. It has restarted {cv.restarts} time(s). {cause}"
                    ),
                    evidence=evidence,
                    fix=fix,
                    commands=[
                        ctx.kubectl(f"get {ctx.target} -o yaml | grep -A 8 {kind.lower()}Probe")
                    ],
                    container=cv.name,
                )
            )
    return findings
