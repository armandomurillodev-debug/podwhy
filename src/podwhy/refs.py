"""Find every ConfigMap and Secret a pod spec depends on."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Ref:
    kind: str  # "ConfigMap" or "Secret"
    name: str
    key: str | None  # None means the whole object
    optional: bool
    where: str  # human description, e.g. 'env DB_PASSWORD in container "app"'


def _containers(pod: Any) -> list[Any]:
    return list(pod.spec.init_containers or []) + list(pod.spec.containers or [])


def pod_refs(pod: Any) -> list[Ref]:
    refs: list[Ref] = []
    for c in _containers(pod):
        for env in c.env or []:
            source = env.value_from
            if not source:
                continue
            where = f'env {env.name} in container "{c.name}"'
            if source.config_map_key_ref:
                r = source.config_map_key_ref
                refs.append(Ref("ConfigMap", r.name, r.key, bool(r.optional), where))
            if source.secret_key_ref:
                r = source.secret_key_ref
                refs.append(Ref("Secret", r.name, r.key, bool(r.optional), where))
        for env_from in c.env_from or []:
            where = f'envFrom in container "{c.name}"'
            if env_from.config_map_ref:
                r = env_from.config_map_ref
                refs.append(Ref("ConfigMap", r.name, None, bool(r.optional), where))
            if env_from.secret_ref:
                r = env_from.secret_ref
                refs.append(Ref("Secret", r.name, None, bool(r.optional), where))
    for v in pod.spec.volumes or []:
        where = f'volume "{v.name}"'
        if v.config_map:
            refs.extend(_volume_refs("ConfigMap", v.config_map.name, v.config_map, where))
        if v.secret:
            refs.extend(_volume_refs("Secret", v.secret.secret_name, v.secret, where))
        if v.projected:
            for source in v.projected.sources or []:
                if source.config_map:
                    refs.extend(
                        _volume_refs("ConfigMap", source.config_map.name, source.config_map, where)
                    )
                if source.secret:
                    refs.extend(_volume_refs("Secret", source.secret.name, source.secret, where))
    for s in pod.spec.image_pull_secrets or []:
        # Kubernetes doesn't fail the pod over a missing pull secret; it just
        # pulls anonymously. Treat it as optional so it's a hint, not a blocker.
        refs.append(Ref("Secret", s.name, None, True, "imagePullSecrets"))
    return refs


def _volume_refs(kind: str, name: str, source: Any, where: str) -> list[Ref]:
    optional = bool(getattr(source, "optional", False))
    items = getattr(source, "items", None) or []
    if not items:
        return [Ref(kind, name, None, optional, where)]
    return [Ref(kind, name, item.key, optional, where) for item in items]


def referenced_objects(pod: Any) -> tuple[set[str], set[str]]:
    """Names of ConfigMaps and Secrets the pod references."""
    refs = pod_refs(pod)
    configmaps = {r.name for r in refs if r.kind == "ConfigMap" and r.name}
    secrets = {r.name for r in refs if r.kind == "Secret" and r.name}
    return configmaps, secrets
