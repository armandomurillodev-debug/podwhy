from unittest.mock import MagicMock

import pytest
from factories import ago, container, pod, status, terminated, waiting
from kubernetes import client as k
from kubernetes.client.exceptions import ApiException

from podwhy.collect import CollectError, Collector, parse_target


def api_error(code):
    return ApiException(status=code, reason={403: "Forbidden", 404: "Not Found"}.get(code))


def deployment(name="web", replicas=3, ready=2, revision="4"):
    return k.V1Deployment(
        metadata=k.V1ObjectMeta(
            name=name, annotations={"deployment.kubernetes.io/revision": revision}
        ),
        spec=k.V1DeploymentSpec(
            replicas=replicas,
            selector=k.V1LabelSelector(match_labels={"app": name}),
            template=k.V1PodTemplateSpec(),
        ),
        status=k.V1DeploymentStatus(ready_replicas=ready),
    )


def replicaset(name="web-7d9f8c6b5", deployment_name="web"):
    return k.V1ReplicaSet(
        metadata=k.V1ObjectMeta(
            name=name,
            owner_references=[
                k.V1OwnerReference(
                    api_version="apps/v1",
                    kind="Deployment",
                    name=deployment_name,
                    uid="d1",
                    controller=True,
                )
            ],
        ),
        spec=k.V1ReplicaSetSpec(selector=k.V1LabelSelector(match_labels={"app": "web"})),
        status=k.V1ReplicaSetStatus(replicas=3),
    )


@pytest.fixture
def apis():
    core, apps, batch, storage = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    core.list_namespaced_event.return_value = k.CoreV1EventList(items=[])
    core.read_node.return_value = k.V1Node(metadata=k.V1ObjectMeta(name="node-1"))
    apps.read_namespaced_replica_set.return_value = replicaset()
    apps.read_namespaced_deployment.return_value = deployment()
    storage.list_storage_class.return_value = k.V1StorageClassList(
        items=[
            k.V1StorageClass(
                metadata=k.V1ObjectMeta(
                    name="standard",
                    annotations={"storageclass.kubernetes.io/is-default-class": "true"},
                ),
                provisioner="x",
            )
        ]
    )
    core.read_namespaced_pod_log.return_value = ""
    return core, apps, batch, storage


def test_parse_target():
    assert parse_target("web-abc") == ("Pod", "web-abc")
    assert parse_target("deploy/web") == ("Deployment", "web")
    assert parse_target("sts/db") == ("StatefulSet", "db")
    with pytest.raises(CollectError):
        parse_target("service/web")


def test_owner_resolves_through_replicaset(apis):
    collector = Collector(*apis)
    c = collector.context_for(pod())
    assert (c.owner.kind, c.owner.name) == ("Deployment", "web")
    assert (c.owner.desired, c.owner.ready, c.owner.revision) == (3, 2, 4)
    assert c.target == "deployment/web"


def test_events_are_requested_for_the_pod_and_sorted(apis):
    core = apis[0]
    old = k.CoreV1Event(
        metadata=k.V1ObjectMeta(), involved_object=k.V1ObjectReference(), last_timestamp=ago(60)
    )
    new = k.CoreV1Event(
        metadata=k.V1ObjectMeta(), involved_object=k.V1ObjectReference(), last_timestamp=ago(5)
    )
    core.list_namespaced_event.return_value = k.CoreV1EventList(items=[new, old])
    c = Collector(*apis).context_for(pod())
    assert c.events == [old, new]
    core.list_namespaced_event.assert_any_call(
        "shop", field_selector="involvedObject.kind=Pod,involvedObject.name=web-7d9f8c6b5-x2x9q"
    )


def test_configmap_and_secret_lookups(apis):
    core = apis[0]
    p = pod(
        containers=[
            container(
                env_from=[
                    k.V1EnvFromSource(config_map_ref=k.V1ConfigMapEnvSource(name="gone")),
                    k.V1EnvFromSource(secret_ref=k.V1SecretEnvSource(name="db")),
                    k.V1EnvFromSource(secret_ref=k.V1SecretEnvSource(name="locked")),
                ]
            )
        ]
    )
    core.read_namespaced_config_map.side_effect = api_error(404)

    def read_secret(name, ns):
        if name == "locked":
            raise api_error(403)
        return k.V1Secret(data={"password": "c2VjcmV0"})

    core.read_namespaced_secret.side_effect = read_secret
    c = Collector(*apis).context_for(p)
    assert c.configmaps["gone"].exists is False
    assert c.secrets["db"].exists is True
    assert c.secrets["db"].keys == {"password"}
    assert c.secrets["locked"].exists is None
    # Secret values are never kept anywhere on the context
    assert "c2VjcmV0" not in repr(c.secrets)


def test_pvc_and_storage_classes(apis):
    core = apis[0]
    p = pod(
        volumes=[
            k.V1Volume(
                name="data",
                persistent_volume_claim=k.V1PersistentVolumeClaimVolumeSource(claim_name="gone"),
            )
        ]
    )
    core.read_namespaced_persistent_volume_claim.side_effect = api_error(404)
    c = Collector(*apis).context_for(p)
    assert c.pvcs == {"gone": None}
    assert c.storage_classes == {"standard"}
    assert c.default_storage_class == "standard"


def test_missing_node_is_flagged(apis):
    apis[0].read_node.side_effect = api_error(404)
    c = Collector(*apis).context_for(pod())
    assert c.node is None and c.node_missing


def test_forbidden_events_do_not_stop_the_diagnosis(apis):
    apis[0].list_namespaced_event.side_effect = api_error(403)
    c = Collector(*apis).context_for(pod())
    assert c.events == []


def test_logs_of_a_crashed_container_come_from_the_current_slot(apis):
    core = apis[0]
    p = pod(statuses=[status(state=waiting("CrashLoopBackOff"), last=terminated(1), restarts=3)])
    core.read_namespaced_pod_log.side_effect = lambda *a, previous, **kw: (
        "" if previous else "boom\n"
    )
    c = Collector(*apis).context_for(p)
    assert c.logs == {"app": "boom\n"}
    assert c.logs_previous == {"app": True}  # it's the run that failed


def test_logs_fall_back_when_kubelet_has_no_log(apis):
    core = apis[0]
    p = pod(statuses=[status(state=waiting("CrashLoopBackOff"), last=terminated(1), restarts=3)])
    core.read_namespaced_pod_log.side_effect = lambda *a, previous, **kw: (
        "old run\n" if previous else "unable to retrieve container logs for containerd://x"
    )
    c = Collector(*apis).context_for(p)
    assert c.logs == {"app": "old run\n"}


def test_no_logs_flag(apis):
    p = pod(statuses=[status(state=waiting("CrashLoopBackOff"), last=terminated(1), restarts=3)])
    Collector(*apis).context_for(p, fetch_logs=False)
    apis[0].read_namespaced_pod_log.assert_not_called()


def test_pods_for_deployment_target(apis):
    core = apis[0]
    core.list_namespaced_pod.return_value = k.V1PodList(items=[pod()])
    pods = Collector(*apis).pods_for_target("deploy/web", "shop")
    assert len(pods) == 1
    core.list_namespaced_pod.assert_called_with("shop", label_selector="app=web")


def test_unknown_pod_is_a_friendly_error(apis):
    apis[0].read_namespaced_pod.side_effect = api_error(404)
    with pytest.raises(CollectError, match='pod "nope" not found in namespace "shop"'):
        Collector(*apis).pods_for_target("nope", "shop")


def test_deployment_without_pods(apis):
    apis[0].list_namespaced_pod.return_value = k.V1PodList(items=[])
    with pytest.raises(CollectError, match="has no pods"):
        Collector(*apis).pods_for_target("deploy/web", "shop")
