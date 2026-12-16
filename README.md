# podwhy

[![CI](https://github.com/armandomurillodev-debug/podwhy/actions/workflows/ci.yml/badge.svg)](https://github.com/armandomurillodev-debug/podwhy/actions/workflows/ci.yml)

**Ask a Kubernetes cluster why a pod is failing, and get the answer in plain language with the evidence and a fix.**

`kubectl get pods` tells you a pod is in `CrashLoopBackOff`. Finding out *why* means running `describe`, scrolling through events, pulling logs from the previous container, checking the node, the PVC, the ConfigMap it mounts... podwhy does that legwork in one read-only pass and tells you what's wrong.

<p align="center"><img src="docs/demo.svg" alt="podwhy scanning a namespace with ten broken workloads, then explaining a liveness probe on the wrong port and an app that crashes because it can't reach its database" width="900"></p>

The output above is real: it comes from the [broken example workloads](examples/broken/) running on a local [kind](https://kind.sigs.k8s.io/) cluster. The full report is in [docs/sample-output.txt](docs/sample-output.txt).

## What it catches

| Problem | What podwhy looks at | What it tells you |
|---|---|---|
| **ImagePullBackOff / ErrImagePull** | Pull events, image name, imagePullSecrets | Tag doesn't exist, repo is private or misspelled, registry unreachable (DNS, proxy, x509), Docker Hub rate limit, or the pull secret is missing |
| **OOMKilled** | Last termination, memory limit and request | The limit it hit and a concrete new value (`kubectl set resources ... --limits=memory=128Mi`), or that the node ran out because there's no limit |
| **CrashLoopBackOff** | Exit code, logs from the crashed run | What the exit code means (0, 1, 126, 127, 137, 139, 143, signals) and a hint from the logs: can't reach a dependency, missing env var, permission denied, wrong CPU architecture |
| **Bad command / entrypoint** | `StartError`, `RunContainerError` | The command isn't in the image, isn't executable, or the image was built for arm64 vs amd64 |
| **Missing ConfigMap / Secret / key** | Every `env`, `envFrom`, volume and projected source in the spec | Which object or key is missing, who references it, and the keys that *do* exist (names only, never values) |
| **Failing probes** | `Unhealthy` and `Killing` events, the probe spec, container ports | Liveness probe restarting the container, readiness keeping it out of Services, and the likely cause: wrong port, wrong path (404), timeouts, slow start |
| **Pending: can't schedule** | The scheduler's `PodScheduled` condition | Not enough CPU/memory for the requests, nodeSelector/affinity with no match, taints, cordoned nodes, hostPort clashes, anti-affinity |
| **Pending: storage** | PVCs, their events, StorageClasses | Claim doesn't exist, StorageClass doesn't exist, no default class, provisioning errors |
| **Node problems** | The pod's node and its conditions | Node NotReady or gone, Memory/Disk/PID pressure, cordoned |
| **Lifecycle** | Pod status, finalizers | Evicted (and for what resource), stuck terminating (finalizers or a dead node), init containers still waiting |

Every report names the owning **Deployment/StatefulSet/DaemonSet/Job** (resolved through the ReplicaSet), and the suggested commands target what you'd actually change (`deployment/web`, not a pod that'll be replaced). If a Deployment has an earlier revision, image problems also suggest `kubectl rollout undo`.

When nothing matches, podwhy says so and shows the latest warning events, rather than guessing.

## Quick start

```bash
git clone https://github.com/armandomurillodev-debug/podwhy.git
cd podwhy
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
```

podwhy uses your current kubeconfig context, like `kubectl` does.

```bash
podwhy                              # scan the current namespace for unhealthy pods
podwhy -A --brief                   # one line per unhealthy pod, all namespaces
podwhy web-7d9f8c6b5-x2x9q          # diagnose one pod
podwhy deploy/web -n shop           # every pod of a deployment (also sts/, ds/, rs/, job/)
podwhy -l app=web -o json           # JSON, for scripts and alerts
```

| Option | What it does |
|---|---|
| `-n, --namespace NS` | Namespace (default: the one in your kubeconfig context) |
| `-A, --all-namespaces` | Scan every namespace |
| `-l, --selector SEL` | Only pods matching a label selector |
| `--all` | When scanning, include pods that look healthy |
| `--brief` | When scanning, print only the one-line summary |
| `-o json` | Machine-readable output |
| `--no-logs` | Don't read container logs |
| `--context`, `--kubeconfig` | Pick a kubeconfig context or file |
| `--no-color` | Plain output (also honours `NO_COLOR`; `FORCE_COLOR` forces color) |

Exit codes: `0` nothing wrong, `1` problems found, `2` podwhy couldn't run (no cluster, not found, forbidden). That makes it usable as a post-deploy check in CI:

```bash
kubectl rollout status deploy/web --timeout=120s || podwhy deploy/web
```

## Try it on a broken cluster

[`examples/broken/`](examples/broken/) has ten small workloads that each fail in a different, realistic way, plus one healthy control:

| Manifest | Failure |
|---|---|
| `bad-image-tag.yaml` | Image tag that was never pushed |
| `oom.yaml` | Process that outgrows its 32Mi memory limit |
| `crashloop-db.yaml` | App that exits because it can't reach its database |
| `bad-command.yaml` | Entrypoint script that isn't in the image |
| `missing-configmap.yaml` | `envFrom` a ConfigMap nobody created |
| `missing-secret-key.yaml` | Secret exists, but the key is spelled differently |
| `liveness-wrong-port.yaml` | nginx on port 80, liveness probe on 8080 |
| `too-much-cpu.yaml` | Requests 64 CPUs |
| `node-selector.yaml` | `nodeSelector: disktype=ssd` and no such node |
| `pvc-bad-storageclass.yaml` | PVC for a StorageClass that doesn't exist |
| `healthy.yaml` | Nothing wrong: podwhy should say so |

With Docker, [kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation) and kubectl installed:

```bash
./demo/kind-demo.sh                      # creates a kind cluster, deploys, waits 90s, runs podwhy
kind delete cluster --name podwhy-demo   # clean up
```

CI runs the same thing on every pull request: it creates a kind cluster, deploys all eleven workloads, and fails the build if podwhy names the wrong cause for any of them ([demo/expected.json](demo/expected.json)).

## How it works

```text
  kubeconfig ──► collect.py ──► PodContext ──► rules/*.py ──► findings ──► render.py ──► text / JSON
                 (read-only       (pod, events,   (pure functions,
                  API calls)       node, owner,    no API access)
                                   PVCs, refs,
                                   log tails)
```

| Module | Role |
|---|---|
| `collect.py` | All cluster access, using the official [kubernetes Python client](https://github.com/kubernetes-client/python). Reads the pod, its events, node, owner chain, PVCs, StorageClasses, referenced ConfigMaps/Secrets and log tails. A `403` on anything is recorded as "unknown", so podwhy still works with narrow permissions and never claims something is missing just because it couldn't look |
| `rules/` | One module per area (images, crashes, config, scheduling, probes, node). Each rule is a plain function `PodContext -> list[Finding]` |
| `diagnose.py` | Runs the rules, sorts by severity, adds a fallback when nothing matched, and works out the `kubectl`-style status |
| `render.py` | Terminal output (wrapped, colored) and JSON |
| `cli.py` | Arguments, namespace scan vs. single target, exit codes |

The rules are deterministic and rule-based: the same cluster state always gives the same answer, it works offline and in air-gapped clusters, and nothing about your workloads leaves the machine.

### Permissions

podwhy only uses `get`/`list` and log reads. It never creates, patches or deletes anything; the fixes it suggests are commands for you to run. [deploy/rbac.yaml](deploy/rbac.yaml) has a minimal read-only ClusterRole for running it under a service account. Secrets are read only to compare key names, and values are never stored or printed. If you'd rather not grant `get` on Secrets, drop that rule and podwhy skips the check.

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
```

The unit tests build real `kubernetes.client` model objects (`V1Pod`, `CoreV1Event`, `V1Node`, ...) with small factories in [tests/factories.py](tests/factories.py), so each rule is tested against the same shapes the API returns, with no cluster needed. The collector is tested against mocked API clients, including 403 and 404 responses. GitHub Actions runs lint and tests on Python 3.10 and 3.13, then the kind end-to-end check.

Adding a rule: write a function in `src/podwhy/rules/`, add it to `RULES` in `rules/__init__.py`, and add tests (and ideally a broken manifest to `examples/broken/` plus a line in `demo/expected.json`).

## License

[MIT](LICENSE)
