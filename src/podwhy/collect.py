"""Read-only fetching of everything the rules need, from a live cluster.

Every call here is a ``get``, ``list`` or log read. If RBAC forbids one of
them, the collector records "unknown" and carries on, so podwhy still works
with a narrow service account.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import Any

from kubernetes.client.exceptions import ApiException

from .models import ObjectLookup, Owner, PodContext

LOG_TAIL_LINES = 20

_KIND_ALIASES = {
    "pod": "Pod",
    "pods": "Pod",
    "po": "Pod",
    "deployment": "Deployment",
    "deployments": "Deployment",
    "deploy": "Deployment",
    "statefulset": "StatefulSet",
    "statefulsets": "StatefulSet",
    "sts": "StatefulSet",
    "daemonset": "DaemonSet",
    "daemonsets": "DaemonSet",
    "ds": "DaemonSet",
    "replicaset": "ReplicaSet",
    "replicasets": "ReplicaSet",
    "rs": "ReplicaSet",
    "job": "Job",
    "jobs": "Job",
}


class CollectError(Exception):
    """A problem the user needs to fix before podwhy can say anything."""


def _status(exc: ApiException) -> int:
    return getattr(exc, "status", 0) or 0


def _event_time(event: Any) -> dt.datetime:
    for attr in ("last_timestamp", "event_time", "first_timestamp"):
        value = getattr(event, attr, None)
        if value:
            return value
    created = getattr(getattr(event, "metadata", None), "creation_timestamp", None)
    return created or dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def parse_target(target: str) -> tuple[str, str]:
    """Split ``deploy/web`` into ``("Deployment", "web")``. A bare name is a pod."""
    if "/" not in target:
        return "Pod", target
    kind, _, name = target.partition("/")
    resolved = _KIND_ALIASES.get(kind.lower())
    if not resolved or not name:
        raise CollectError(
            f"don't know how to look up {target!r}; use a pod name or "
            "deploy/NAME, sts/NAME, ds/NAME, rs/NAME, job/NAME"
        )
    return resolved, name


class Collector:
    """Builds :class:`PodContext` objects using the official kubernetes client."""

    def __init__(self, core: Any, apps: Any, batch: Any = None, storage: Any = None):
        self.core = core
        self.apps = apps
        self.batch = batch
        self.storage = storage
        self._storage_classes: tuple[set[str] | None, str | None] | None = None
        self._nodes: dict[str, Any] = {}

    @classmethod
    def from_kubeconfig(cls, context: str | None = None, kubeconfig: str | None = None):
        from kubernetes import client, config

        try:
            config.load_kube_config(config_file=kubeconfig, context=context)
        except config.ConfigException:
            if context or kubeconfig:
                raise
            config.load_incluster_config()
        return cls(
            client.CoreV1Api(), client.AppsV1Api(), client.BatchV1Api(), client.StorageV1Api()
        )

    # ---- finding pods -------------------------------------------------

    def pods_for_target(self, target: str, namespace: str) -> list[Any]:
        kind, name = parse_target(target)
        if kind == "Pod":
            try:
                return [self.core.read_namespaced_pod(name, namespace)]
            except ApiException as exc:
                if _status(exc) == 404:
                    raise CollectError(
                        f'pod "{name}" not found in namespace "{namespace}"'
                    ) from exc
                raise
        workload = self._read_workload(kind, name, namespace)
        if workload is None:
            raise CollectError(f'{kind.lower()} "{name}" not found in namespace "{namespace}"')
        labels = (workload.spec.selector.match_labels or {}) if workload.spec.selector else {}
        if not labels:
            raise CollectError(
                f"{kind.lower()}/{name} has no matchLabels selector to find its pods"
            )
        selector = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
        pods = self.core.list_namespaced_pod(namespace, label_selector=selector).items
        if not pods:
            raise CollectError(
                f"{kind.lower()}/{name} has no pods. Check its events: "
                f"kubectl -n {namespace} describe {kind.lower()}/{name}"
            )
        return pods

    def list_pods(self, namespace: str | None, label_selector: str | None = None) -> list[Any]:
        kwargs = {"label_selector": label_selector} if label_selector else {}
        if namespace is None:
            return self.core.list_pod_for_all_namespaces(**kwargs).items
        return self.core.list_namespaced_pod(namespace, **kwargs).items

    # ---- building the context ----------------------------------------

    def context_for(self, pod: Any, fetch_logs: bool = True) -> PodContext:
        ns = pod.metadata.namespace
        ctx = PodContext(pod=pod)
        ctx.events = self._events(ns, "Pod", pod.metadata.name)
        node_name = pod.spec.node_name
        if node_name:
            ctx.node, ctx.node_missing = self._node(node_name)
        ctx.owner = self._owner(pod)
        self._collect_volumes(ctx)
        self._collect_refs(ctx)
        if fetch_logs:
            self._collect_logs(ctx)
        return ctx

    def _events(self, namespace: str, kind: str, name: str) -> list[Any]:
        selector = f"involvedObject.kind={kind},involvedObject.name={name}"
        try:
            items = self.core.list_namespaced_event(namespace, field_selector=selector).items
        except ApiException as exc:
            if _status(exc) in (401, 403):
                return []
            raise
        return sorted(items, key=_event_time)

    def _node(self, name: str) -> tuple[Any | None, bool]:
        if name in self._nodes:
            node = self._nodes[name]
            return node, node is None
        try:
            node = self.core.read_node(name)
        except ApiException as exc:
            if _status(exc) == 404:
                self._nodes[name] = None
                return None, True
            if _status(exc) in (401, 403):
                return None, False
            raise
        self._nodes[name] = node
        return node, False

    def _read_workload(self, kind: str, name: str, namespace: str) -> Any | None:
        readers = {
            "Deployment": (self.apps, "read_namespaced_deployment"),
            "StatefulSet": (self.apps, "read_namespaced_stateful_set"),
            "DaemonSet": (self.apps, "read_namespaced_daemon_set"),
            "ReplicaSet": (self.apps, "read_namespaced_replica_set"),
            "Job": (self.batch, "read_namespaced_job"),
        }
        api, method = readers.get(kind, (None, None))
        if api is None:
            return None
        try:
            return getattr(api, method)(name, namespace)
        except ApiException as exc:
            if _status(exc) in (401, 403, 404):
                return None
            raise

    def _owner(self, pod: Any) -> Owner | None:
        refs = [r for r in (pod.metadata.owner_references or []) if r.controller]
        if not refs:
            return None
        ref = refs[0]
        ns = pod.metadata.namespace
        kind, name = ref.kind, ref.name
        obj = self._read_workload(kind, name, ns)
        if kind == "ReplicaSet" and obj is not None:
            parents = [r for r in (obj.metadata.owner_references or []) if r.controller]
            if parents and parents[0].kind == "Deployment":
                kind, name = "Deployment", parents[0].name
                obj = self._read_workload(kind, name, ns)
        owner = Owner(kind=kind, name=name)
        if obj is None:
            return owner
        spec, status = obj.spec, obj.status
        if kind == "DaemonSet":
            owner.desired = status.desired_number_scheduled
            owner.ready = status.number_ready
        elif kind == "Job":
            owner.desired = getattr(spec, "completions", None)
            owner.ready = getattr(status, "succeeded", None) or 0
        else:
            owner.desired = spec.replicas
            owner.ready = status.ready_replicas or 0
        annotations = obj.metadata.annotations or {}
        revision = annotations.get("deployment.kubernetes.io/revision")
        if revision and revision.isdigit():
            owner.revision = int(revision)
        return owner

    def _collect_volumes(self, ctx: PodContext) -> None:
        ns = ctx.namespace
        for volume in ctx.pod.spec.volumes or []:
            claim = volume.persistent_volume_claim
            if not claim:
                continue
            name = claim.claim_name
            try:
                ctx.pvcs[name] = self.core.read_namespaced_persistent_volume_claim(name, ns)
            except ApiException as exc:
                if _status(exc) == 404:
                    ctx.pvcs[name] = None
                elif _status(exc) in (401, 403):
                    continue
                else:
                    raise
            if ctx.pvcs.get(name) is not None:
                ctx.pvc_events[name] = self._events(ns, "PersistentVolumeClaim", name)
        if ctx.pvcs:
            ctx.storage_classes, ctx.default_storage_class = self._storage_class_info()

    def _storage_class_info(self) -> tuple[set[str] | None, str | None]:
        if self._storage_classes is not None:
            return self._storage_classes
        if self.storage is None:
            return None, None
        try:
            items = self.storage.list_storage_class().items
        except ApiException as exc:
            if _status(exc) in (401, 403):
                self._storage_classes = (None, None)
                return self._storage_classes
            raise
        default = None
        for sc in items:
            annotations = sc.metadata.annotations or {}
            if annotations.get("storageclass.kubernetes.io/is-default-class") == "true":
                default = sc.metadata.name
        self._storage_classes = ({sc.metadata.name for sc in items}, default)
        return self._storage_classes

    def _collect_refs(self, ctx: PodContext) -> None:
        from .refs import referenced_objects

        ns = ctx.namespace
        configmaps, secrets = referenced_objects(ctx.pod)
        for name in configmaps:
            ctx.configmaps[name] = self._lookup("config_map", name, ns)
        for name in secrets:
            ctx.secrets[name] = self._lookup("secret", name, ns)

    def _lookup(self, kind: str, name: str, namespace: str) -> ObjectLookup:
        try:
            obj = getattr(self.core, f"read_namespaced_{kind}")(name, namespace)
        except ApiException as exc:
            if _status(exc) == 404:
                return ObjectLookup(exists=False)
            if _status(exc) in (401, 403):
                return ObjectLookup(exists=None)
            raise
        # Keep only key names. Secret values are never stored or printed.
        keys = set((obj.data or {}).keys())
        keys |= set((getattr(obj, "binary_data", None) or {}).keys())
        keys |= set((getattr(obj, "string_data", None) or {}).keys())
        return ObjectLookup(exists=True, keys=keys)

    def _collect_logs(self, ctx: PodContext) -> None:
        """Fetch the log tail that explains each container's last failure.

        While a container is waiting to restart or has exited, its "current" log is the
        run that just failed. Once it is running again, that run is the "previous" log.
        """
        pod = ctx.pod
        statuses: Iterable[Any] = list(pod.status.init_container_statuses or []) + list(
            pod.status.container_statuses or []
        )
        init_names = _init_names(pod)
        for status in statuses:
            state = status.state
            running = bool(state and state.running)
            restarted = bool(status.restart_count) and bool(
                status.last_state and status.last_state.terminated
            )
            stopped = bool(state and (state.terminated or state.waiting))
            if running and restarted:
                attempts = [True]
            elif stopped and (restarted or (state and state.terminated)):
                attempts = [False, True]
            elif running and status.name in init_names:
                attempts = [False]
            else:
                continue
            for previous in attempts:
                text = self._read_log(pod, status.name, previous)
                if text:
                    ctx.logs[status.name] = text
                    ctx.logs_previous[status.name] = previous or not running
                    break

    def _read_log(self, pod: Any, container: str, previous: bool) -> str:
        try:
            text = self.core.read_namespaced_pod_log(
                pod.metadata.name,
                pod.metadata.namespace,
                container=container,
                previous=previous,
                tail_lines=LOG_TAIL_LINES,
            )
        except ApiException:
            return ""
        if not text or text.startswith("unable to retrieve container logs"):
            return ""
        return text


def _init_names(pod: Any) -> set[str]:
    return {c.name for c in (pod.spec.init_containers or [])}
