"""Parse and format Kubernetes resource quantities (``64Mi``, ``500m``, ``2``)."""

from __future__ import annotations

import re
from decimal import Decimal

_SUFFIXES = {
    "Ki": Decimal(1024),
    "Mi": Decimal(1024**2),
    "Gi": Decimal(1024**3),
    "Ti": Decimal(1024**4),
    "Pi": Decimal(1024**5),
    "Ei": Decimal(1024**6),
    "n": Decimal("1e-9"),
    "u": Decimal("1e-6"),
    "m": Decimal("1e-3"),
    "": Decimal(1),
    "k": Decimal(10**3),
    "M": Decimal(10**6),
    "G": Decimal(10**9),
    "T": Decimal(10**12),
    "P": Decimal(10**15),
    "E": Decimal(10**18),
}

_PATTERN = re.compile(r"^([+-]?[0-9.]+(?:[eE][+-]?[0-9]+)?)([a-zA-Z]*)$")


def parse(value: str | int | float | None) -> Decimal | None:
    """Return the quantity in base units (bytes or cores), or None if unparseable."""
    if value is None:
        return None
    text = str(value).strip()
    match = _PATTERN.match(text)
    if not match:
        return None
    number, suffix = match.groups()
    if suffix not in _SUFFIXES:
        return None
    try:
        return Decimal(number) * _SUFFIXES[suffix]
    except ArithmeticError:
        return None


def format_bytes(value: Decimal | int) -> str:
    """Format a byte count the way you'd write it in a manifest: ``128Mi``, ``1Gi``."""
    value = Decimal(value)
    for suffix in ("Gi", "Mi", "Ki"):
        unit = _SUFFIXES[suffix]
        if value >= unit:
            amount = value / unit
            if amount == amount.to_integral_value():
                return f"{int(amount)}{suffix}"
            if suffix != "Ki":
                return f"{int((value / _SUFFIXES['Mi']).to_integral_value())}Mi"
    return str(int(value))


def double_memory(limit: str) -> str | None:
    """Suggest a new memory limit: twice the old one, rounded to a whole Mi."""
    parsed = parse(limit)
    if parsed is None or parsed <= 0:
        return None
    mib = _SUFFIXES["Mi"]
    doubled = ((parsed * 2) / mib).to_integral_value() * mib
    return format_bytes(max(doubled, mib))
