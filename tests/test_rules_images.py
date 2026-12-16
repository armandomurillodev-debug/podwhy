from factories import MISSING, container, ctx, event, pod, status, waiting

from podwhy.models import Owner, Severity
from podwhy.rules.images import classify, image_pull, registry_of

PATH = "spec.containers{app}"


def pull_ctx(message, reason="ImagePullBackOff", image="nginx:1.99", **kwargs):
    p = pod(
        containers=[container(image=image)],
        statuses=[status(state=waiting(reason, "Back-off pulling image"))],
        **kwargs,
    )
    events = [event("Failed", f'Failed to pull image "{image}": {message}', field_path=PATH)]
    return ctx(p, events=events)


def test_tag_not_found():
    c = pull_ctx("rpc error: code = NotFound desc = docker.io/library/nginx:1.99: not found")
    [f] = image_pull(c)
    assert f.severity is Severity.CRITICAL
    assert f.title == 'Image "nginx:1.99" doesn\'t exist'
    assert '"1.99"' in f.explanation
    assert any("set image deployment/web app=" in cmd for cmd in f.commands)
    # revision 4 means there is something to roll back to
    assert any("rollout undo deployment/web" in cmd for cmd in f.commands)


def test_no_rollback_suggested_on_first_revision():
    c = pull_ctx("not found")
    c.owner = Owner("Deployment", "web", revision=1)
    [f] = image_pull(c)
    assert not any("rollout undo" in cmd for cmd in f.commands)


def test_not_found_beats_a_later_rate_limit():
    p = pod(statuses=[status(state=waiting("ImagePullBackOff"))])
    events = [
        event("Failed", "Failed to pull image: x: not found", field_path=PATH, at=60),
        event("Failed", "Failed to pull image: 429 Too Many Requests", field_path=PATH, at=5),
    ]
    [f] = image_pull(ctx(p, events=events))
    assert "doesn't exist" in f.title
    assert "not found" in f.evidence[-1]


def test_rate_limit_alone():
    [f] = image_pull(pull_ctx("toomanyrequests: You have reached your pull rate limit"))
    assert "rate limit" in f.title
    assert "docker-registry regcred" in f.commands[0]


def test_private_repo_without_pull_secret():
    c = pull_ctx(
        "pull access denied, repository does not exist or may require authorization",
        image="acme/private-api:2.0",
    )
    [f] = image_pull(c)
    assert "refused" in f.title
    assert "repository name is wrong" in f.explanation
    assert "no imagePullSecrets" in f.explanation


def test_missing_pull_secret_is_named():
    c = pull_ctx("401 Unauthorized", image="ghcr.io/acme/api:1", image_pull_secrets=["ghcr"])
    c.secrets["ghcr"] = MISSING
    [f] = image_pull(c)
    assert 'imagePullSecret "ghcr" doesn\'t exist' in f.explanation
    assert "--docker-server=ghcr.io" in f.commands[0]


def test_registry_unreachable():
    c = pull_ctx(
        "dial tcp: lookup registry.internal.example: no such host",
        image="registry.internal.example/api:1",
    )
    [f] = image_pull(c)
    assert f.title == "The node can't reach the registry registry.internal.example"


def test_invalid_image_name():
    p = pod(
        containers=[container(image="Shop/API:1")],
        statuses=[status(state=waiting("InvalidImageName", "invalid reference format"))],
    )
    [f] = image_pull(ctx(p))
    assert "not a valid image reference" in f.title


def test_running_container_is_ignored():
    assert image_pull(ctx(pod(statuses=[status(ready=True)]))) == []


def test_events_for_other_containers_are_ignored():
    p = pod(
        containers=[container("app"), container("sidecar", image="envoy:bad")],
        statuses=[
            status("app", state=waiting("ImagePullBackOff")),
            status("sidecar", ready=True),
        ],
    )
    events = [
        event("Failed", "Failed to pull image: not found", field_path="spec.containers{sidecar}"),
        event("Failed", "Failed to pull image: 401 Unauthorized", field_path=PATH),
    ]
    [f] = image_pull(ctx(p, events=events))
    assert f.container == "app"
    assert "refused" in f.title


def test_registry_of():
    assert registry_of("nginx") == "docker.io"
    assert registry_of("bitnami/redis:7") == "docker.io"
    assert registry_of("ghcr.io/acme/api:1") == "ghcr.io"
    assert registry_of("localhost:5000/api") == "localhost:5000"


def test_classify_unknown():
    assert classify(["something odd"]) == ("unknown", "something odd")
