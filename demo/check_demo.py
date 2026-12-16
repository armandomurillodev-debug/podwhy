"""Check podwhy's JSON output for the demo namespace against demo/expected.json.

Usage: podwhy -n podwhy-demo --all -o json | python demo/check_demo.py
"""

import json
import sys
from pathlib import Path

expected = json.loads((Path(__file__).parent / "expected.json").read_text())
diagnoses = json.load(sys.stdin)
by_app = {d["owner"]["name"]: d for d in diagnoses if d.get("owner")}

failures = 0
for app, rule in expected.items():
    d = by_app.get(app)
    if d is None:
        print(f"MISSING  {app}: no pod in the output")
        failures += 1
        continue
    top = d["findings"][0]["rule"] if d["findings"] and not d["healthy"] else None
    ok = top == rule
    failures += not ok
    print(f"{'ok      ' if ok else 'MISMATCH'} {app:<16} expected {rule}, got {top}")

sys.exit(1 if failures else 0)
