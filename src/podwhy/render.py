"""Turn diagnoses into terminal text or JSON."""

from __future__ import annotations

import json
import textwrap

from .models import Diagnosis, Finding, Severity

WIDTH = 92

_ICONS = {Severity.CRITICAL: "✖", Severity.WARNING: "▲", Severity.INFO: "ℹ"}
_COLORS = {Severity.CRITICAL: "31", Severity.WARNING: "33", Severity.INFO: "36"}


class Style:
    def __init__(self, color: bool):
        self.color = color

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def sev(self, severity: Severity, text: str) -> str:
        return self._wrap(f"1;{_COLORS[severity]}", text)

    def ok(self, text: str) -> str:
        return self._wrap("1;32", text)


def _wrap(text: str, indent: str) -> list[str]:
    lines = []
    for paragraph in text.split("\n"):
        stripped = paragraph.lstrip()
        extra = " " * (len(paragraph) - len(stripped))
        hanging = extra + ("  " if stripped.startswith("- ") else "")
        lines.extend(
            textwrap.wrap(
                stripped,
                width=WIDTH,
                initial_indent=indent + extra,
                subsequent_indent=indent + hanging,
                break_on_hyphens=False,
            )
            or [indent]
        )
    return lines


def header(d: Diagnosis, style: Style) -> list[str]:
    title = f"Pod {d.namespace}/{d.pod}"
    parts = [f"Status {d.status}", f"Ready {d.ready}", f"Restarts {d.restarts}"]
    if d.node:
        parts.append(f"Node {d.node}")
    if d.owner:
        owner = f"{d.owner.kind} {d.owner.name}"
        if d.owner.desired is not None and d.owner.kind != "Job":
            owner += f" ({d.owner.ready or 0}/{d.owner.desired} ready)"
        parts.append(owner)
    return [style.bold(title), style.dim("  " + " · ".join(parts))]


def finding_lines(f: Finding, style: Style) -> list[str]:
    icon = _ICONS[f.severity]
    lines = ["", f"  {style.sev(f.severity, icon + ' ' + f.title)}"]
    lines += _wrap(f.explanation, "    ")
    if f.evidence:
        lines.append(f"    {style.bold('Evidence')}")
        for item in f.evidence:
            lines += _wrap("- " + item, "      ")
    if f.fix or f.commands:
        lines.append(f"    {style.bold('Fix')}")
        if f.fix:
            lines += _wrap(f.fix, "      ")
        for command in f.commands:
            lines.append(f"      $ {command}")
    return lines


def render_one(d: Diagnosis, style: Style, show_info: bool = True) -> str:
    lines = header(d, style)
    shown = [f for f in d.findings if show_info or f.severity > Severity.INFO]
    if d.healthy:
        lines += ["", f"  {style.ok('✔ No problems found.')} " + _healthy_line(d)]
    for f in shown:
        lines += finding_lines(f, style)
    return "\n".join(lines)


def _healthy_line(d: Diagnosis) -> str:
    if d.phase == "Succeeded":
        return "The pod ran to completion."
    return "All containers are running and ready."


def summary_line(d: Diagnosis, style: Style, name_w: int = 44, status_w: int = 28) -> str:
    worst = d.worst
    top = next((f for f in d.findings if f.severity == worst), None) if worst else None
    if top is None or d.healthy:
        icon, text = style.ok("✔"), "healthy"
    else:
        icon, text = style.sev(top.severity, _ICONS[top.severity]), top.title
    return f"  {icon} {d.pod:<{name_w}.{name_w}}  {d.status:<{status_w}.{status_w}}  {text}"


def render_text(
    diagnoses: list[Diagnosis],
    style: Style,
    scanned: int | None = None,
    scope: str = "",
    brief: bool = False,
) -> str:
    out = []
    if scanned is not None:
        unhealthy = [d for d in diagnoses if not d.healthy]
        out.append(style.bold(f"Checked {scanned} pod(s){scope}: {len(unhealthy)} need attention."))
        if not diagnoses:
            return "\n".join(out)
        out.append("")
        name_w = min(max(len(d.pod) for d in diagnoses), 63)
        status_w = min(max(len(d.status) for d in diagnoses), 30)
        out += [summary_line(d, style, name_w, status_w) for d in diagnoses]
        if brief:
            return "\n".join(out)
        out.append("")
    blocks = [render_one(d, style, show_info=scanned is None) for d in diagnoses]
    rule = style.dim("─" * WIDTH)
    out.append(f"\n{rule}\n".join(blocks))
    return "\n".join(out)


def render_json(diagnoses: list[Diagnosis]) -> str:
    return json.dumps([d.to_dict() for d in diagnoses], indent=2)
