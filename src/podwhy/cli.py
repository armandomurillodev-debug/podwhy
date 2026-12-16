"""Command line entry point: ``podwhy [TARGET] [options]``."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable

from . import __version__
from .collect import CollectError, Collector
from .diagnose import diagnose, needs_attention
from .render import Style, render_json, render_text

EXIT_OK, EXIT_PROBLEMS, EXIT_ERROR = 0, 1, 2

EPILOG = """\
examples:
  podwhy                          scan the current namespace for unhealthy pods
  podwhy -A --brief               one line per unhealthy pod, all namespaces
  podwhy web-7d9f8c6b5-x2x9q      diagnose one pod
  podwhy deploy/web -n shop       diagnose every pod of a deployment
  podwhy -l app=web -o json       machine-readable output

exit codes: 0 nothing wrong, 1 problems found, 2 podwhy couldn't run
podwhy only reads from the cluster. It never changes anything.
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="podwhy",
        description="Explain in plain language why a Kubernetes pod is failing, and how to fix it.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "target",
        nargs="?",
        help="pod name, or deploy/NAME, sts/NAME, ds/NAME, rs/NAME, job/NAME. "
        "Omit to scan the namespace.",
    )
    p.add_argument("-n", "--namespace", help="namespace (default: from your kubeconfig context)")
    p.add_argument("-A", "--all-namespaces", action="store_true", help="scan every namespace")
    p.add_argument("-l", "--selector", help="only pods matching this label selector")
    p.add_argument(
        "--all", action="store_true", help="when scanning, also show pods that look healthy"
    )
    p.add_argument("--brief", action="store_true", help="when scanning, print only the summary")
    p.add_argument("-o", "--output", choices=["text", "json"], default="text")
    p.add_argument("--no-logs", action="store_true", help="don't read container logs")
    p.add_argument("--no-color", action="store_true", help="plain text output")
    p.add_argument("--context", help="kubeconfig context to use")
    p.add_argument("--kubeconfig", help="path to a kubeconfig file")
    p.add_argument("--version", action="version", version=f"podwhy {__version__}")
    return p


def default_namespace(context: str | None, kubeconfig: str | None) -> str:
    try:
        from kubernetes import config

        contexts, current = config.list_kube_config_contexts(config_file=kubeconfig)
        chosen = (
            next((c for c in contexts if c["name"] == context), current) if context else current
        )
        return (chosen or {}).get("context", {}).get("namespace") or "default"
    except Exception:
        ns_file = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
        if os.path.exists(ns_file):
            with open(ns_file) as fh:
                return fh.read().strip() or "default"
        return "default"


def _use_color(args: argparse.Namespace) -> bool:
    if args.no_color or os.environ.get("NO_COLOR"):
        return False
    return bool(os.environ.get("FORCE_COLOR")) or sys.stdout.isatty()


def run(
    args: argparse.Namespace,
    collector: Collector,
    namespace: str,
    out: Callable[[str], None] = print,
) -> int:
    style = Style(_use_color(args))
    scanning = args.target is None
    if scanning:
        ns = None if args.all_namespaces else namespace
        pods = collector.list_pods(ns, args.selector)
        scanned = len(pods)
        if not args.all:
            pods = [p for p in pods if needs_attention(p)]
        scope = " across all namespaces" if ns is None else f' in namespace "{ns}"'
    else:
        pods = collector.pods_for_target(args.target, namespace)
        scanned, scope = None, ""
    pods.sort(key=lambda p: (p.metadata.namespace, p.metadata.name))
    diagnoses = [diagnose(collector.context_for(p, fetch_logs=not args.no_logs)) for p in pods]
    if args.output == "json":
        out(render_json(diagnoses))
    else:
        out(render_text(diagnoses, style, scanned=scanned, scope=scope, brief=args.brief))
    return EXIT_PROBLEMS if any(not d.healthy for d in diagnoses) else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        from kubernetes.client.exceptions import ApiException
        from kubernetes.config import ConfigException
        from urllib3.exceptions import HTTPError

        try:
            collector = Collector.from_kubeconfig(args.context, args.kubeconfig)
        except ConfigException as exc:
            print(f"podwhy: can't load a kubeconfig: {exc}", file=sys.stderr)
            return EXIT_ERROR
        namespace = args.namespace or default_namespace(args.context, args.kubeconfig)
        return run(args, collector, namespace)
    except CollectError as exc:
        print(f"podwhy: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except ApiException as exc:
        if exc.status in (401, 403):
            print(
                f"podwhy: the cluster refused the request ({exc.status} {exc.reason}). "
                "Check your credentials and RBAC (see deploy/rbac.yaml for what podwhy needs).",
                file=sys.stderr,
            )
        else:
            print(f"podwhy: API error {exc.status} {exc.reason}", file=sys.stderr)
        return EXIT_ERROR
    except HTTPError as exc:
        print(f"podwhy: can't reach the cluster API server: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
