import json
from decimal import Decimal

import pytest
from factories import container, ctx, event, pod, running, status, terminated, waiting

from podwhy.cli import EXIT_OK, EXIT_PROBLEMS, build_parser, run
from podwhy.diagnose import diagnose, needs_attention, pod_status
from podwhy.quantity import double_memory, format_bytes, parse
from podwhy.render import Style, render_text

# ---- quantities --------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("64Mi", Decimal(64 * 1024**2)),
        ("1Gi", Decimal(1024**3)),
        ("500m", Decimal("0.5")),
        ("2", Decimal(2)),
        ("1e3", Decimal(1000)),
        ("128M", Decimal(128 * 10**6)),
        ("bogus", None),
        (None, None),
    ],
)
def test_parse(value, expected):
    assert parse(value) == expected


def test_double_memory():
    assert double_memory("64Mi") == "128Mi"
    assert double_memory("512Mi") == "1Gi"
    assert double_memory("100M") == "191Mi"
    assert double_memory("nonsense") is None
    assert format_bytes(1536 * 1024**2) == "1536Mi"


# ---- status and triage -------------------------------------------------


def test_pod_status_strings():
    assert pod_status(pod(statuses=[status(state=waiting("CrashLoopBackOff"))])) == (
        "CrashLoopBackOff"
    )
    assert pod_status(pod(phase="Failed", reason="Evicted")) == "Evicted"
    init = pod(
        phase="Pending",
        init_containers=[container("a"), container("b")],
        init_statuses=[
            status("a", state=terminated(0, "Completed")),
            status("b", state=running()),
        ],
        statuses=[status(state=waiting("PodInitializing"))],
    )
    assert pod_status(init) == "Init:1/2"


def test_needs_attention():
    assert needs_attention(pod(phase="Pending"))
    assert not needs_attention(pod(phase="Succeeded"))
    assert not needs_attention(pod(statuses=[status(ready=True)]))
    assert needs_attention(pod(statuses=[status(ready=False)]))
    recent = pod(statuses=[status(ready=True, last=terminated(1, finished=60), restarts=1)])
    assert needs_attention(recent)
    old = pod(statuses=[status(ready=True, last=terminated(1, finished=86400), restarts=1)])
    assert not needs_attention(old)


def test_healthy_pod_has_no_findings():
    d = diagnose(ctx(pod(statuses=[status(ready=True)])))
    assert d.healthy and d.findings == []


def test_unrecognised_problem_gets_a_fallback():
    p = pod(statuses=[status(state=waiting("SomethingNew"))])
    c = ctx(p, events=[event("FailedSomething", "a brand new failure")])
    d = diagnose(c)
    [f] = d.findings
    assert f.rule == "unrecognised"
    assert "event FailedSomething: a brand new failure" in f.evidence


def test_brand_new_pending_pod_is_given_time():
    d = diagnose(ctx(pod(phase="Pending", node=None, created=5)))
    assert d.findings == []


def test_findings_sorted_by_severity():
    p = pod(
        qos="BestEffort",
        statuses=[status(state=waiting("CrashLoopBackOff"), last=terminated(1), restarts=2)],
    )
    d = diagnose(ctx(p))
    assert [f.rule for f in d.findings] == ["crash-loop", "no-resources"]


def test_render_text_has_evidence_and_fix():
    p = pod(statuses=[status(state=waiting("CrashLoopBackOff"), last=terminated(1), restarts=2)])
    text = render_text([diagnose(ctx(p))], Style(color=False))
    assert "Pod shop/web-7d9f8c6b5-x2x9q" in text
    assert "Deployment web (2/3 ready)" in text
    assert '✖ Container "app" keeps crashing (exit code 1)' in text
    assert "$ kubectl -n shop logs web-7d9f8c6b5-x2x9q -c app --previous" in text


# ---- CLI ---------------------------------------------------------------


class FakeCollector:
    def __init__(self, pods):
        self.pods = pods
        self.listed = None

    def list_pods(self, namespace, selector=None):
        self.listed = (namespace, selector)
        return list(self.pods)

    def pods_for_target(self, target, namespace):
        return [p for p in self.pods if p.metadata.name == target]

    def context_for(self, p, fetch_logs=True):
        return ctx(p)


HEALTHY = pod("healthy-1", statuses=[status(ready=True)])
BROKEN = pod("broken-1", statuses=[status(state=waiting("CrashLoopBackOff"), last=terminated(1))])


def run_cli(argv, pods):
    lines = []
    collector = FakeCollector(pods)
    code = run(build_parser().parse_args(argv), collector, "shop", out=lines.append)
    return code, "\n".join(lines), collector


def test_scan_shows_only_unhealthy_pods():
    code, out, collector = run_cli(["--no-color"], [HEALTHY, BROKEN])
    assert code == EXIT_PROBLEMS
    assert collector.listed == ("shop", None)
    assert 'Checked 2 pod(s) in namespace "shop": 1 need attention.' in out
    assert "broken-1" in out and "healthy-1" not in out


def test_scan_all_namespaces_with_selector():
    _, _, collector = run_cli(["-A", "-l", "app=web"], [HEALTHY])
    assert collector.listed == (None, "app=web")


def test_healthy_scan_exits_zero():
    code, out, _ = run_cli(["--no-color"], [HEALTHY])
    assert code == EXIT_OK
    assert "0 need attention" in out


def test_single_pod_json():
    code, out, _ = run_cli(["broken-1", "-o", "json"], [HEALTHY, BROKEN])
    data = json.loads(out)
    assert code == EXIT_PROBLEMS
    assert data[0]["pod"] == "broken-1"
    assert data[0]["healthy"] is False
    assert data[0]["findings"][0]["rule"] == "crash-loop"
    assert data[0]["owner"]["kind"] == "Deployment"


def test_brief_prints_summary_only():
    _, out, _ = run_cli(["--brief", "--no-color"], [BROKEN])
    assert "keeps crashing" in out
    assert "Evidence" not in out
