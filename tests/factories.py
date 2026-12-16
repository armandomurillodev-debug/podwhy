"""Builders for kubernetes client model objects, so tests read like manifests."""

from __future__ import annotations

import datetime as dt

from kubernetes import client as k

from podwhy.models import ObjectLookup, Owner, PodContext

NOW = dt.datetime.now(dt.timezone.utc)


def ago(seconds: float) -> dt.datetime:
    return NOW - dt.timedelta(seconds=seconds)


def container(
    name="app",
    image="registry.example.com/shop/app:1.0",
    *,
    command=None,
    args=None,
    ports=(),
    limits=None,
    requests=None,
    env=None,
    env_from=None,
    liveness=None,
    readiness=None,
    startup=None,
) -> k.V1Container:
    return k.V1Container(
        name=name,
        image=image,
        command=command,
        args=args,
        ports=[k.V1ContainerPort(container_port=p) for p in ports] or None,
        resources=k.V1ResourceRequirements(limits=limits, requests=requests),
        env=env,
        env_from=env_from,
        liveness_probe=liveness,
        readiness_probe=readiness,
        startup_probe=startup,
    )


def waiting(reason, message=None) -> k.V1ContainerState:
    return k.V1ContainerState(waiting=k.V1ContainerStateWaiting(reason=reason, message=message))


def running(started=60) -> k.V1ContainerState:
    return k.V1ContainerState(running=k.V1ContainerStateRunning(started_at=ago(started)))


def terminated(exit_code=1, reason="Error", message=None, finished=30) -> k.V1ContainerState:
    return k.V1ContainerState(
        terminated=k.V1ContainerStateTerminated(
            exit_code=exit_code, reason=reason, message=message, finished_at=ago(finished)
        )
    )


def status(name="app", state=None, last=None, restarts=0, ready=False) -> k.V1ContainerStatus:
    return k.V1ContainerStatus(
        name=name,
        image="img",
        image_id="",
        ready=ready,
        restart_count=restarts,
        state=state or running(),
        last_state=last or k.V1ContainerState(),
    )


def pod(
    name="web-7d9f8c6b5-x2x9q",
    namespace="shop",
    *,
    containers=None,
    statuses=None,
    init_containers=None,
    init_statuses=None,
    phase="Running",
    node="node-1",
    reason=None,
    message=None,
    conditions=None,
    volumes=None,
    node_selector=None,
    image_pull_secrets=None,
    qos="Burstable",
    owner=("ReplicaSet", "web-7d9f8c6b5"),
    deletion=None,
    finalizers=None,
    created=600,
) -> k.V1Pod:
    refs = None
    if owner:
        refs = [
            k.V1OwnerReference(
                api_version="apps/v1", kind=owner[0], name=owner[1], uid="u1", controller=True
            )
        ]
    return k.V1Pod(
        metadata=k.V1ObjectMeta(
            name=name,
            namespace=namespace,
            owner_references=refs,
            creation_timestamp=ago(created),
            deletion_timestamp=deletion,
            deletion_grace_period_seconds=30 if deletion else None,
            finalizers=finalizers,
        ),
        spec=k.V1PodSpec(
            containers=containers or [container()],
            init_containers=init_containers,
            node_name=node,
            volumes=volumes,
            node_selector=node_selector,
            image_pull_secrets=[k.V1LocalObjectReference(name=n) for n in image_pull_secrets]
            if image_pull_secrets
            else None,
        ),
        status=k.V1PodStatus(
            phase=phase,
            reason=reason,
            message=message,
            conditions=conditions,
            container_statuses=statuses,
            init_container_statuses=init_statuses,
            qos_class=qos,
        ),
    )


def event(reason, message, *, type_="Warning", count=1, field_path=None, at=10, kind="Pod"):
    return k.CoreV1Event(
        metadata=k.V1ObjectMeta(name=f"ev-{reason}"),
        involved_object=k.V1ObjectReference(kind=kind, name="x", field_path=field_path),
        reason=reason,
        message=message,
        type=type_,
        count=count,
        last_timestamp=ago(at),
    )


def node(name="node-1", ready="True", **conditions) -> k.V1Node:
    conds = [k.V1NodeCondition(type="Ready", status=ready, reason="KubeletReady", message="ok")]
    for kind, value in conditions.items():
        conds.append(k.V1NodeCondition(type=kind, status=value, message=f"{kind} message"))
    return k.V1Node(
        metadata=k.V1ObjectMeta(name=name),
        spec=k.V1NodeSpec(),
        status=k.V1NodeStatus(conditions=conds),
    )


def pvc(name="data", phase="Pending", storage_class="standard") -> k.V1PersistentVolumeClaim:
    return k.V1PersistentVolumeClaim(
        metadata=k.V1ObjectMeta(name=name, namespace="shop"),
        spec=k.V1PersistentVolumeClaimSpec(
            storage_class_name=storage_class, access_modes=["ReadWriteOnce"]
        ),
        status=k.V1PersistentVolumeClaimStatus(phase=phase),
    )


def http_probe(port=8080, path="/healthz", delay=0) -> k.V1Probe:
    return k.V1Probe(
        http_get=k.V1HTTPGetAction(port=port, path=path),
        initial_delay_seconds=delay,
        period_seconds=10,
        failure_threshold=3,
    )


def ctx(p=None, *, events=None, owner=None, **kwargs) -> PodContext:
    c = PodContext(pod=p or pod(), events=events or [], **kwargs)
    c.owner = owner if owner is not None else Owner("Deployment", "web", 3, 2, revision=4)
    return c


def found(*keys) -> ObjectLookup:
    return ObjectLookup(exists=True, keys=set(keys))


MISSING = ObjectLookup(exists=False)
UNKNOWN = ObjectLookup(exists=None)
