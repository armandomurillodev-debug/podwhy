from factories import container, ctx, event, pod, running, status, terminated, waiting

from podwhy.models import Owner
from podwhy.rules.crashes import crash_loop, init_waiting, oom_killed, start_failure


def crashing(exit_code=1, reason="Error", restarts=5, **container_kwargs):
    return pod(
        containers=[container(**container_kwargs)],
        statuses=[
            status(
                state=waiting("CrashLoopBackOff", "back-off 5m0s restarting failed container"),
                last=terminated(exit_code, reason),
                restarts=restarts,
            )
        ],
    )


# ---- OOMKilled ---------------------------------------------------------


def test_oom_with_limit_suggests_double():
    p = crashing(137, "OOMKilled", limits={"memory": "256Mi"}, requests={"memory": "128Mi"})
    [f] = oom_killed(ctx(p))
    assert "OOMKilled" in f.title
    assert "256Mi memory limit" in f.explanation
    assert f.commands == [
        "kubectl -n shop set resources deployment/web -c app --limits=memory=512Mi"
    ]


def test_oom_when_request_equals_limit_raises_both():
    p = crashing(137, "OOMKilled", limits={"memory": "1Gi"}, requests={"memory": "1Gi"})
    [f] = oom_killed(ctx(p))
    assert f.commands[0].endswith("--limits=memory=2Gi --requests=memory=2Gi")


def test_oom_without_limit_blames_node():
    [f] = oom_killed(ctx(crashing(137, "OOMKilled")))
    assert "no memory limit" in f.explanation


def test_oom_on_bare_pod_has_no_set_resources_command():
    p = crashing(137, "OOMKilled", limits={"memory": "64Mi"})
    c = ctx(p)
    c.owner = None
    [f] = oom_killed(c)
    assert f.commands == []


def test_oom_is_not_reported_as_crash_loop():
    assert crash_loop(ctx(crashing(137, "OOMKilled"))) == []


# ---- CrashLoopBackOff --------------------------------------------------


def test_crash_loop_exit_1_uses_logs_for_the_hint():
    c = ctx(crashing(1))
    c.logs["app"] = "starting\nFATAL: could not connect to server: Connection refused\n"
    c.logs_previous["app"] = True
    [f] = crash_loop(c)
    assert f.title == 'Container "app" keeps crashing (exit code 1)'
    assert "couldn't reach something it depends on" in f.fix
    assert "log (previous run): FATAL: could not connect to server: Connection refused" in (
        f.evidence
    )
    assert f.commands == ["kubectl -n shop logs web-7d9f8c6b5-x2x9q -c app --previous"]


def test_crash_loop_exit_0_explains_long_running_processes():
    [f] = crash_loop(ctx(crashing(0, "Completed")))
    assert "finished without an error" in f.explanation
    assert "foreground" in f.fix


def test_crash_loop_unknown_signal():
    [f] = crash_loop(ctx(crashing(130)))
    assert "signal 2" in f.explanation


def test_crash_loop_without_logs_says_so():
    [f] = crash_loop(ctx(crashing(127)))
    assert "command not found" in f.explanation
    assert any("no logs" in line for line in f.evidence)


def test_arch_mismatch_hint_from_logs():
    c = ctx(crashing(1))
    c.logs["app"] = "exec /usr/bin/api: exec format error"
    [f] = crash_loop(c)
    assert "CPU architecture" in f.fix


def test_restarting_container_between_back_offs():
    """Between back-offs the state is 'terminated', not 'waiting'."""
    p = pod(statuses=[status(state=terminated(1), last=terminated(1), restarts=3)])
    [f] = crash_loop(ctx(p))
    assert "keeps crashing" in f.title


def test_liveness_kills_are_left_to_the_probe_rule():
    c = ctx(crashing(137))
    c.events = [
        event(
            "Killing",
            "Container app failed liveness probe, will be restarted",
            type_="Normal",
            field_path="spec.containers{app}",
        )
    ]
    assert crash_loop(c) == []


def test_failed_init_container():
    p = pod(
        phase="Pending",
        init_containers=[container("migrate")],
        init_statuses=[
            status("migrate", state=waiting("CrashLoopBackOff"), last=terminated(2), restarts=2)
        ],
        statuses=[status(state=waiting("PodInitializing"))],
    )
    [f] = crash_loop(ctx(p))
    assert f.title.startswith('Init container "migrate" keeps crashing')
    assert "Init containers must succeed" in f.explanation


def test_healthy_container_has_no_crash():
    assert crash_loop(ctx(pod(statuses=[status(ready=True)]))) == []


# ---- start failures ----------------------------------------------------


def test_missing_entrypoint():
    msg = (
        "failed to create containerd task: OCI runtime create failed: runc create failed: "
        'exec: "/app/start.sh": stat /app/start.sh: no such file or directory'
    )
    p = pod(
        containers=[container(command=["/app/start.sh"])],
        statuses=[
            status(
                state=waiting("CrashLoopBackOff"),
                last=terminated(128, "StartError", msg),
                restarts=3,
            )
        ],
    )
    c = ctx(p)
    [f] = start_failure(c)
    assert f.title == 'The command for container "app" doesn\'t exist in the image'
    assert f.evidence[0].startswith('container "app": exec: "/app/start.sh"')
    assert f.evidence[1] == "command: /app/start.sh"
    assert crash_loop(c) == []  # not double-reported


def test_run_container_error_exec_format():
    p = pod(statuses=[status(state=waiting("RunContainerError", "exec format error"))])
    [f] = start_failure(ctx(p))
    assert "different CPU architecture" in f.title


# ---- init containers still running ------------------------------------


def test_init_container_waiting_for_dependency():
    p = pod(
        phase="Pending",
        init_containers=[container("wait-for-db")],
        init_statuses=[status("wait-for-db", state=running(started=600))],
        statuses=[status(state=waiting("PodInitializing"))],
    )
    c = ctx(p, owner=Owner("Deployment", "web"))
    c.logs["wait-for-db"] = "waiting for postgres:5432...\nwaiting for postgres:5432...\n"
    [f] = init_waiting(c)
    assert f.title == 'Pod is waiting on init container "wait-for-db" for 10m'
    assert f.severity.label == "warning"
    assert "log: waiting for postgres:5432..." in f.evidence
