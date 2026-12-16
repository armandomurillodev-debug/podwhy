from factories import (
    ago,
    container,
    ctx,
    event,
    http_probe,
    node,
    pod,
    running,
    status,
    terminated,
    waiting,
)

from podwhy.models import Severity
from podwhy.rules.node import best_effort, evicted, node_health, stuck_terminating
from podwhy.rules.probes import describe_probe, probe_failures

PATH = "spec.containers{app}"


def probed(liveness=None, readiness=None, ports=(80,), restarts=4, ready=False):
    return pod(
        containers=[container(ports=ports, liveness=liveness, readiness=readiness)],
        statuses=[
            status(
                state=waiting("CrashLoopBackOff") if restarts else running(),
                last=terminated(0, "Completed") if restarts else None,
                restarts=restarts,
                ready=ready,
            )
        ],
    )


def test_liveness_probe_on_wrong_port():
    c = ctx(probed(liveness=http_probe(8080, "/")))
    c.events = [
        event(
            "Unhealthy",
            'Liveness probe failed: Get "http://10.0.0.5:8080/": connect: connection refused',
            field_path=PATH,
            count=12,
        )
    ]
    [f] = probe_failures(c)
    assert f.severity is Severity.CRITICAL
    assert f.title == 'Liveness probe is restarting container "app"'
    assert "probe checks port 8080, but the container declares port(s) 80" in f.explanation
    assert f.fix == "Point the probe at port 80, where the app listens."
    assert "container ports: 80" in f.evidence


def test_liveness_404_blames_the_path():
    c = ctx(probed(liveness=http_probe(80, "/healthz")))
    c.events = [
        event(
            "Unhealthy",
            "Liveness probe failed: HTTP probe failed with statuscode: 404",
            field_path=PATH,
        )
    ]
    [f] = probe_failures(c)
    assert "probe path is probably wrong" in f.explanation
    assert "startupProbe" in f.fix  # delay 0 and no startup probe


def test_readiness_failure_is_a_warning():
    c = ctx(probed(readiness=http_probe(80, "/ready"), restarts=0))
    c.events = [
        event("Unhealthy", "Readiness probe failed: context deadline exceeded", field_path=PATH)
    ]
    [f] = probe_failures(c)
    assert f.severity is Severity.WARNING
    assert "not Ready" in f.title
    assert "didn't answer within the probe's timeout" in f.explanation


def test_recovered_readiness_is_ignored():
    c = ctx(probed(readiness=http_probe(80), restarts=0, ready=True))
    c.events = [event("Unhealthy", "Readiness probe failed: refused", field_path=PATH)]
    assert probe_failures(c) == []


def test_named_port_that_does_not_exist():
    c = ctx(probed(liveness=http_probe("http-metrics", "/")))
    c.events = [event("Unhealthy", "Liveness probe failed: whatever", field_path=PATH)]
    [f] = probe_failures(c)
    assert 'named port "http-metrics"' in f.explanation


def test_describe_probe():
    text = describe_probe(http_probe(8080, "/healthz", delay=5))
    assert text == (
        "HTTP GET http://:8080/healthz, first after 5s, every 10s, timeout 1s, fails after 3 misses"
    )


# ---- node and lifecycle ------------------------------------------------


def test_node_not_ready():
    c = ctx(pod(), node=node(ready="Unknown"))
    [f] = node_health(c)
    assert f.title == 'Node "node-1" is Unknown'
    assert f.severity is Severity.CRITICAL


def test_node_pressure_is_a_warning():
    c = ctx(pod(), node=node(DiskPressure="True", MemoryPressure="False"))
    [f] = node_health(c)
    assert f.title == 'Node "node-1" is low on disk space (DiskPressure)'
    assert f.severity is Severity.WARNING


def test_deleted_node():
    [f] = node_health(ctx(pod(), node_missing=True))
    assert "no longer exists" in f.title


def test_healthy_node():
    assert node_health(ctx(pod(), node=node())) == []


def test_evicted_pod():
    p = pod(
        phase="Failed",
        reason="Evicted",
        message="The node was low on resource: ephemeral-storage. Threshold quantity: 1Gi.",
    )
    [f] = evicted(ctx(p))
    assert f.title == "Pod was evicted because its node ran low on ephemeral-storage"


def test_stuck_terminating_with_finalizer():
    p = pod(deletion=ago(900), finalizers=["example.com/cleanup"])
    [f] = stuck_terminating(ctx(p))
    assert "finalizers: example.com/cleanup" in f.evidence


def test_recently_deleted_pod_is_not_stuck():
    assert stuck_terminating(ctx(pod(deletion=ago(5)))) == []


def test_best_effort_note():
    [f] = best_effort(ctx(pod(qos="BestEffort")))
    assert f.severity is Severity.INFO
