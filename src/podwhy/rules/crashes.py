"""Containers that start and then die: OOMKilled, CrashLoopBackOff, bad commands."""

from __future__ import annotations

from ..models import Finding, PodContext, Severity
from ..quantity import double_memory
from ._util import (
    ContainerView,
    age_seconds,
    containers,
    events_for,
    log_tail,
    matches,
    resource,
    shorten,
)

EXIT_CODES = {
    0: (
        "exited with code 0, meaning it finished without an error",
        "Pods in a Deployment, StatefulSet or DaemonSet are expected to run forever, so "
        "Kubernetes restarts a process that ends, even a successful one. The command probably "
        "runs a one-off task, or starts a server in the background and then returns.",
    ),
    1: (
        "exited with code 1, a general application error",
        "The application started and then stopped itself because something went wrong. "
        "The reason is almost always in its own log output.",
    ),
    2: (
        "exited with code 2, usually a bad command-line argument or shell syntax error",
        "Check the container's command and args.",
    ),
    126: (
        "exited with code 126: the command exists but couldn't be executed",
        "The entrypoint file isn't executable (missing chmod +x) or is not a program.",
    ),
    127: (
        "exited with code 127: command not found",
        "The shell couldn't find the program named in the command or args. It's missing from "
        "the image or not on PATH.",
    ),
    134: (
        "was aborted (exit code 134, SIGABRT)",
        "The process aborted itself, often from a failed assertion or a fatal runtime error.",
    ),
    137: (
        "was killed with SIGKILL (exit code 137)",
        "Something forcibly killed the process. Without an OOMKilled reason this is usually a "
        "failing liveness probe that outlived the grace period, or the node under pressure.",
    ),
    139: (
        "crashed with a segmentation fault (exit code 139)",
        "The process accessed invalid memory. Often a native library built for a different "
        "platform or a bug in the application.",
    ),
    143: (
        "was stopped with SIGTERM (exit code 143)",
        "Kubernetes asked the container to stop, most often because a liveness probe failed.",
    ),
}

LOG_HINTS = [
    (
        (r"exec format error",),
        "The image was built for a different CPU architecture (for example arm64 on an "
        "amd64 node). Build a multi-arch image or one for the node's platform.",
    ),
    (
        (
            r"connection refused",
            r"econnrefused",
            r"could not connect",
            r"no route to host",
            r"name or service not known",
            r"temporary failure in name resolution",
            r"getaddrinfo",
            r"no such host",
            r"connection timed out",
        ),
        "The app couldn't reach something it depends on (a database, API or other service). "
        "Check the hostname and port it uses, and that the target Service has endpoints.",
    ),
    (
        (r"permission denied", r"read-only file system", r"operation not permitted"),
        "The app was denied access to a file or directory. Check the securityContext "
        "(runAsUser, readOnlyRootFilesystem) and volume permissions.",
    ),
    (
        (r"address already in use", r"eaddrinuse"),
        "Two processes are trying to listen on the same port.",
    ),
    (
        (
            r"environment variable",
            r"env var",
            r"keyerror",
            r"is not set",
            r"must be set",
            r"missing required",
        ),
        "The app expects a setting it didn't get. Compare its required environment "
        "variables or config with what the pod provides.",
    ),
    (
        (r"outofmemoryerror", r"out of memory", r"cannot allocate memory", r"heap"),
        "The app ran out of memory inside the container. Raise the memory limit or tune "
        "the runtime's heap size.",
    ),
    (
        (r"no such file or directory", r"filenotfound", r"enoent"),
        "The app looked for a file that isn't there. Check config file paths and volume mounts.",
    ),
]


def liveness_killed(ctx: PodContext, cv: ContainerView) -> bool:
    for event in events_for(ctx, cv, ["Killing"]):
        if matches(event.message or "", r"failed (liveness|startup) probe"):
            return True
    return False


def oom_killed(ctx: PodContext) -> list[Finding]:
    findings = []
    for cv in containers(ctx):
        term = cv.recent_termination
        if not term or term.reason != "OOMKilled":
            continue
        limit = resource(cv, "limits", "memory")
        request = resource(cv, "requests", "memory")
        evidence = [
            f"{cv.label} last terminated: reason=OOMKilled exitCode={term.exit_code}",
            f"restarts: {cv.restarts}",
            f"memory limit: {limit or 'none'}, request: {request or 'none'}",
        ]
        if limit:
            new = double_memory(limit) or "<higher>"
            explanation = (
                f"The container used more than its {limit} memory limit, so the kernel killed it. "
                f"It has restarted {cv.restarts} time(s) and will keep being killed until it "
                "fits in its limit."
            )
            fix = (
                f"If the app really needs more memory, raise the limit (for example to {new}). "
                "If memory grows until it dies, look for a leak or an unbounded cache."
            )
            commands = []
            if ctx.owner:
                commands.append(
                    ctx.kubectl(
                        f"set resources {ctx.target} -c {cv.name} --limits=memory={new}"
                        + (f" --requests=memory={new}" if request and request == limit else "")
                    )
                )
        else:
            explanation = (
                "The container was killed for using too much memory. It has no memory limit, "
                "so the node itself ran low and the kernel picked this process to kill."
            )
            fix = "Set a memory request and limit so the scheduler places it on a node with room."
            commands = (
                [
                    ctx.kubectl(
                        f"set resources {ctx.target} -c {cv.name} "
                        "--requests=memory=256Mi --limits=memory=512Mi"
                    )
                ]
                if ctx.owner
                else []
            )
        evidence += log_tail(ctx, cv.name, 3)
        findings.append(
            Finding(
                rule="oom-killed",
                severity=Severity.CRITICAL,
                title=f"{_cap(cv.label)} is being killed for running out of memory (OOMKilled)",
                explanation=explanation,
                evidence=evidence,
                fix=fix,
                commands=commands,
                container=cv.name,
            )
        )
    return findings


def start_failure(ctx: PodContext) -> list[Finding]:
    """The runtime couldn't start the process at all: bad command, bad image platform."""
    findings = []
    for cv in containers(ctx):
        message = ""
        if cv.waiting_reason in ("RunContainerError", "CreateContainerError", "StartError"):
            message = cv.waiting.message or ""
        term = cv.recent_termination
        if not message and term and term.reason in ("StartError", "ContainerCannotRun"):
            message = term.message or ""
        if not message:
            continue
        # Runtime errors are long; the useful part starts at "exec:".
        core = message[message.index("exec:") :] if "exec:" in message else message
        evidence = [f"{cv.label}: {shorten(core)}"]
        command = " ".join((cv.spec.command or []) + (cv.spec.args or [])) or "(image default)"
        evidence.append(f"command: {command}")
        if matches(message, r"executable file not found", r"no such file or directory"):
            title = f"The command for {cv.label} doesn't exist in the image"
            explanation = (
                "The container runtime tried to start the command but there is no such file in "
                "the image. Either the command or path is misspelled, or the file was never "
                "copied into the image."
            )
            fix = (
                "Fix `command`/`args` in the manifest, or check what's in the image with "
                f"`docker run --rm -it --entrypoint sh {cv.spec.image}`."
            )
        elif matches(message, r"exec format error"):
            title = f"The image for {cv.label} was built for a different CPU architecture"
            explanation = (
                "The binary can't run on this node's CPU. This happens when an image built on an "
                "Apple Silicon (arm64) laptop is run on amd64 nodes, or the other way round."
            )
            fix = (
                "Build for the node's platform: "
                "`docker buildx build --platform linux/amd64,linux/arm64 ...`."
            )
        elif matches(message, r"permission denied"):
            title = f"The command for {cv.label} isn't executable"
            explanation = "The entrypoint exists but the runtime wasn't allowed to execute it."
            fix = "Add `RUN chmod +x <file>` in the Dockerfile, or call it through a shell."
        else:
            title = f"{_cap(cv.label)} couldn't be started"
            explanation = (
                "The container runtime failed to start the process. See the message below."
            )
            fix = "Fix the problem named in the message, then let the pod restart."
        findings.append(
            Finding(
                rule="start-failure",
                severity=Severity.CRITICAL,
                title=title,
                explanation=explanation,
                evidence=evidence,
                fix=fix,
                container=cv.name,
            )
        )
    return findings


def crash_loop(ctx: PodContext) -> list[Finding]:
    findings = []
    for cv in containers(ctx):
        term = cv.recent_termination
        crashing = cv.waiting_reason == "CrashLoopBackOff" or (
            cv.restarts > 0 and term is not None and (term.exit_code or 0) != 0
        )
        failed_once = (
            cv.terminated is not None
            and (cv.terminated.exit_code or 0) != 0
            and (cv.init or ctx.pod.status.phase == "Failed")
        )
        if not (crashing or failed_once) or term is None:
            continue
        if term.reason in ("OOMKilled", "StartError", "ContainerCannotRun"):
            continue  # covered by oom_killed / start_failure
        if liveness_killed(ctx, cv):
            continue  # covered by the probe rule
        code = term.exit_code if term.exit_code is not None else -1
        meaning, detail = EXIT_CODES.get(
            code,
            (
                f"was killed by signal {code - 128} (exit code {code})"
                if code > 128
                else f"exited with code {code}",
                "The application stopped with an error. Its logs should say why.",
            ),
        )
        logs = log_tail(ctx, cv.name, 6)
        log_text = ctx.logs.get(cv.name, "")
        hints = [hint for patterns, hint in LOG_HINTS if matches(log_text, *patterns)]
        explanation = f"The {'init ' if cv.init else ''}container {meaning}. {detail}"
        if cv.init:
            explanation += " Init containers must succeed before the app containers start."
        if crashing:
            explanation += (
                f" It has restarted {cv.restarts} time(s); Kubernetes waits longer between each "
                "retry (CrashLoopBackOff)."
            )
        evidence = [
            f"{cv.label}: {cv.waiting_reason or 'terminated'}, "
            f"last exit code {code}" + (f" ({term.reason})" if term.reason else ""),
        ]
        evidence += logs or ["no logs from the last run (the app may exit before writing anything)"]
        if hints:
            fix = hints[0]
        elif code == 0:
            fix = (
                "Run the main process in the foreground so it doesn't exit, or use a Job "
                "for one-off tasks."
            )
        else:
            fix = "Read the logs from the crashed run and fix the error they show."
        commands = [
            ctx.kubectl(f"logs {ctx.name} -c {cv.name} --previous"),
        ]
        findings.append(
            Finding(
                rule="crash-loop",
                severity=Severity.CRITICAL,
                title=f"{_cap(cv.label)} keeps crashing (exit code {code})"
                if crashing
                else f"{_cap(cv.label)} failed (exit code {code})",
                explanation=explanation,
                evidence=evidence,
                fix=fix,
                commands=commands,
                container=cv.name,
            )
        )
    return findings


def init_waiting(ctx: PodContext) -> list[Finding]:
    """An init container that is still running and holding the pod back."""
    if ctx.pod.status.phase != "Pending":
        return []
    findings = []
    for cv in containers(ctx):
        if not cv.init or not cv.running:
            continue
        age = age_seconds(cv.running.started_at)
        severity = Severity.WARNING if age is None or age > 60 else Severity.INFO
        minutes = f" for {int(age // 60)}m" if age and age >= 60 else ""
        findings.append(
            Finding(
                rule="init-waiting",
                severity=severity,
                title=f"Pod is waiting on {cv.label}{minutes}",
                explanation=(
                    "The app containers won't start until every init container finishes. Init "
                    "containers often wait for a database or another service, so this one may "
                    "be waiting for something that isn't up."
                ),
                evidence=log_tail(ctx, cv.name, 5) or ["no log output yet"],
                fix="Check what the init container is waiting for in its command and logs.",
                commands=[ctx.kubectl(f"logs {ctx.name} -c {cv.name}")],
                container=cv.name,
            )
        )
    return findings


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]
