from factories import MISSING, UNKNOWN, container, ctx, event, found, pod, status, waiting
from kubernetes import client as k

from podwhy.models import Severity
from podwhy.refs import pod_refs, referenced_objects
from podwhy.rules.config import config_error, missing_refs


def env_from_configmap(name, optional=None):
    return [k.V1EnvFromSource(config_map_ref=k.V1ConfigMapEnvSource(name=name, optional=optional))]


def secret_env(var, name, key, optional=None):
    return [
        k.V1EnvVar(
            name=var,
            value_from=k.V1EnvVarSource(
                secret_key_ref=k.V1SecretKeySelector(name=name, key=key, optional=optional)
            ),
        )
    ]


def config_pod(**container_kwargs):
    return pod(
        containers=[container(**container_kwargs)],
        statuses=[status(state=waiting("CreateContainerConfigError", "configmap not found"))],
    )


def test_missing_configmap():
    c = ctx(config_pod(env_from=env_from_configmap("app-settings")))
    c.configmaps["app-settings"] = MISSING
    c.events = [event("Failed", 'Error: configmap "app-settings" not found')]
    [f] = missing_refs(c)
    assert f.severity is Severity.CRITICAL
    assert f.title == 'ConfigMap "app-settings" doesn\'t exist'
    assert 'referenced by envFrom in container "app"' in f.evidence
    assert 'event Failed: Error: configmap "app-settings" not found' in f.evidence
    assert "create configmap app-settings" in f.commands[1]


def test_optional_missing_configmap_is_fine():
    c = ctx(config_pod(env_from=env_from_configmap("extra", optional=True)))
    c.configmaps["extra"] = MISSING
    assert missing_refs(c) == []


def test_missing_secret_key_lists_available_keys():
    c = ctx(config_pod(env=secret_env("DB_PASSWORD", "db", "password")))
    c.secrets["db"] = found("username", "db-password")
    [f] = missing_refs(c)
    assert f.title == 'Secret "db" has no key "password"'
    assert 'keys in Secret "db": db-password, username' in f.evidence


def test_unreadable_secret_is_not_reported():
    c = ctx(config_pod(env=secret_env("DB_PASSWORD", "db", "password")))
    c.secrets["db"] = UNKNOWN
    assert missing_refs(c) == []


def test_missing_volume_secret():
    p = pod(
        volumes=[k.V1Volume(name="tls", secret=k.V1SecretVolumeSource(secret_name="web-tls"))],
        statuses=[status(state=waiting("ContainerCreating"))],
    )
    c = ctx(p)
    c.secrets["web-tls"] = MISSING
    [f] = missing_refs(c)
    assert 'Secret "web-tls"' in f.title
    assert 'referenced by volume "tls"' in f.evidence


def test_missing_image_pull_secret_is_a_warning():
    c = ctx(pod(image_pull_secrets=["regcred"]))
    c.secrets["regcred"] = MISSING
    [f] = missing_refs(c)
    assert f.severity is Severity.WARNING
    assert "imagePullSecret" in f.title


def test_refs_cover_every_source():
    p = pod(
        init_containers=[container("init", env_from=env_from_configmap("init-cm"))],
        containers=[container(env=secret_env("X", "s1", "k1"))],
        volumes=[
            k.V1Volume(name="v1", config_map=k.V1ConfigMapVolumeSource(name="cm-vol")),
            k.V1Volume(
                name="v2",
                projected=k.V1ProjectedVolumeSource(
                    sources=[
                        k.V1VolumeProjection(secret=k.V1SecretProjection(name="proj-secret")),
                        k.V1VolumeProjection(
                            config_map=k.V1ConfigMapProjection(
                                name="proj-cm", items=[k.V1KeyToPath(key="a", path="a")]
                            )
                        ),
                    ]
                ),
            ),
        ],
        image_pull_secrets=["pull"],
    )
    configmaps, secrets = referenced_objects(p)
    assert configmaps == {"init-cm", "cm-vol", "proj-cm"}
    assert secrets == {"s1", "proj-secret", "pull"}
    keyed = [r for r in pod_refs(p) if r.key]
    assert {(r.name, r.key) for r in keyed} == {("s1", "k1"), ("proj-cm", "a")}


def test_run_as_non_root_config_error():
    p = pod(
        statuses=[
            status(
                state=waiting(
                    "CreateContainerConfigError",
                    "container has runAsNonRoot and image will run as root",
                )
            )
        ]
    )
    [f] = config_error(ctx(p))
    assert "would run as root" in f.title


def test_config_error_already_explained_by_missing_ref():
    c = ctx(config_pod(env_from=env_from_configmap("app-settings")))
    c.pod.status.container_statuses[0].state = waiting(
        "CreateContainerConfigError", 'configmap "app-settings" not found'
    )
    c.configmaps["app-settings"] = MISSING
    assert config_error(c) == []
