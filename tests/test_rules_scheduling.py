from factories import container, ctx, event, pod, pvc
from kubernetes import client as k

from podwhy.models import Severity
from podwhy.rules.scheduling import pvc_problems, scheduler_reasons, unschedulable


def pending(message, **kwargs):
    cond = k.V1PodCondition(
        type="PodScheduled", status="False", reason="Unschedulable", message=message
    )
    return pod(phase="Pending", node=None, conditions=[cond], **kwargs)


def claim_volume(name="data"):
    return [
        k.V1Volume(
            name="data",
            persistent_volume_claim=k.V1PersistentVolumeClaimVolumeSource(claim_name=name),
        )
    ]


def test_parse_scheduler_message():
    msg = (
        "0/3 nodes are available: 1 Insufficient memory, 2 node(s) had untolerated taint "
        "{node-role.kubernetes.io/control-plane: }. preemption: 0/3 nodes are available: "
        "3 Preemption is not helpful for scheduling."
    )
    assert scheduler_reasons(msg) == [
        (1, "Insufficient memory"),
        (2, "node(s) had untolerated taint {node-role.kubernetes.io/control-plane: }"),
    ]


def test_insufficient_cpu():
    p = pending(
        "0/1 nodes are available: 1 Insufficient cpu. preemption: 0/1 nodes are available.",
        containers=[container(requests={"cpu": "64", "memory": "64Mi"})],
    )
    [f] = unschedulable(ctx(p))
    assert f.severity is Severity.CRITICAL
    assert f.title == "Pod can't be scheduled: not enough free CPU for its requests (app=64)"
    assert "only node" in f.explanation


def test_taints_go_last_so_the_real_reason_leads():
    p = pending(
        "0/3 nodes are available: 1 node(s) had untolerated taint {dedicated: gpu}, "
        "2 Insufficient memory."
    )
    [f] = unschedulable(ctx(p))
    assert "not enough free memory" in f.title
    assert "taint it doesn't tolerate (dedicated: gpu)" in f.explanation
    assert "all 3 nodes" in f.explanation


def test_node_selector_suggests_label_command():
    p = pending(
        "0/2 nodes are available: 2 node(s) didn't match Pod's node affinity/selector.",
        node_selector={"disktype": "ssd"},
    )
    [f] = unschedulable(ctx(p))
    assert "disktype=ssd" in f.title
    assert "kubectl label node <node-name> disktype=ssd" in f.commands


def test_storage_only_block_is_a_warning_when_pvc_known():
    p = pending(
        "0/1 nodes are available: pod has unbound immediate PersistentVolumeClaims.",
        volumes=claim_volume(),
    )
    c = ctx(p)
    c.pvcs["data"] = pvc()
    [f] = unschedulable(c)
    assert f.severity is Severity.WARNING
    assert "PersistentVolumeClaim" in f.title


def test_scheduled_pod_is_ignored():
    assert unschedulable(ctx(pod())) == []


def test_missing_pvc():
    c = ctx(pod(phase="Pending", volumes=claim_volume("uploads")))
    c.pvcs["uploads"] = None
    [f] = pvc_problems(c)
    assert f.title == 'PersistentVolumeClaim "uploads" doesn\'t exist'


def test_unknown_storage_class():
    c = ctx(pod(phase="Pending", node=None, volumes=claim_volume()))
    c.pvcs["data"] = pvc(storage_class="fast-ssd")
    c.storage_classes = {"standard", "premium"}
    c.pvc_events["data"] = [
        event(
            "ProvisioningFailed",
            'storageclass.storage.k8s.io "fast-ssd" not found',
            kind="PersistentVolumeClaim",
        )
    ]
    [f] = pvc_problems(c)
    assert f.title == 'StorageClass "fast-ssd" doesn\'t exist'
    assert "StorageClasses in the cluster: premium, standard" in f.evidence


def test_no_storage_class_and_no_default():
    c = ctx(pod(phase="Pending", volumes=claim_volume()))
    c.pvcs["data"] = pvc(storage_class=None)
    c.storage_classes = {"manual"}
    [f] = pvc_problems(c)
    assert "no default" in f.title


def test_wait_for_first_consumer_is_normal_before_scheduling():
    c = ctx(pod(phase="Pending", node=None, volumes=claim_volume()))
    c.pvcs["data"] = pvc()
    c.storage_classes = {"standard"}
    c.pvc_events["data"] = [
        event("WaitForFirstConsumer", "waiting for first consumer", type_="Normal")
    ]
    assert pvc_problems(c) == []


def test_bound_pvc_is_fine():
    c = ctx(pod(volumes=claim_volume()))
    c.pvcs["data"] = pvc(phase="Bound")
    assert pvc_problems(c) == []
