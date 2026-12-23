#!/usr/bin/env python3
"""
podbeat - a dumb, tiny kubectl dashboard.

One file, stdlib only. It shells out to kubectl (so EKS auth / kubeconfig
just work) and serves a single-page UI. No build step, no Electron, no CRD
zoo. If it needs explaining, it's too clever.

    ./podbeat.sh                 # http://127.0.0.1:8484
    PODBEAT_ALLOW_WRITES=1 ./podbeat.sh   # unlock delete / restart / exec

Env knobs:
    PODBEAT_PORT=8484
    PODBEAT_KUBECTL=kubectl
    PODBEAT_TIMEOUT=25                 # seconds per kubectl call
    PODBEAT_ALLOW_WRITES=0             # destructive actions + exec
    PODBEAT_WATCH_NAMESPACES=default   # background restart watcher
    PODBEAT_HOME=~/.podbeat            # restart history file
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
VERSION = "0.1.0"
PORT = int(os.environ.get("PODBEAT_PORT", "8484"))
KUBECTL = os.environ.get("PODBEAT_KUBECTL", "kubectl")
TIMEOUT = int(os.environ.get("PODBEAT_TIMEOUT", "25"))
ALLOW_WRITES = os.environ.get("PODBEAT_ALLOW_WRITES", "0") == "1"
# context names matching this get the PRODUCTION marker in the UI; empty = never
PROD_PATTERN = os.environ.get("PODBEAT_PROD_PATTERN", "prod")
WATCH_NAMESPACES = [
    n.strip()
    for n in os.environ.get("PODBEAT_WATCH_NAMESPACES", "default").split(",")
    if n.strip()
]
HOME_DIR = Path(os.environ.get("PODBEAT_HOME", Path.home() / ".podbeat"))
HISTORY_FILE = HOME_DIR / "restarts.jsonl"
HISTORY_MAX = 2000
WATCH_INTERVAL = 15          # seconds between background restart checks
EXEC_TIMEOUT = 40            # seconds for a one-off exec
FORWARD_START_TIMEOUT = 15   # seconds for kubectl to report the port is open
LOG_CHUNK_BYTES = 64 * 1024
MAX_LOG_STREAMS = 50         # containers one workload log view may follow at once
PROXY_START_TIMEOUT = 10     # seconds for kubectl proxy to open its socket
PROXY_IDLE_SECONDS = 120     # stop the proxy of a context nobody looks at any more
METRICS_TIMEOUT = 10         # metrics are optional, so do not wait long for them

# --- request gate ---------------------------------------------------------
# The server listens on 127.0.0.1 only, but that alone does not stop other
# websites: a page on the internet can still POST to 127.0.0.1:8484 (a CSRF
# "simple request" needs no preflight), and DNS rebinding can make a hostile
# domain resolve to 127.0.0.1 and then READ responses. So every request must:
#   1. carry a Host we issued (kills DNS rebinding),
#   2. carry no foreign Origin (kills cross-site requests),
#   3. present the per-launch token (kills CSRF even if 1-2 regress).
ALLOWED_HOSTS = {
    f"127.0.0.1:{PORT}", f"localhost:{PORT}",
    "127.0.0.1", "localhost",
}
TOKEN = secrets.token_urlsafe(32)
CSP = "default-src 'self'; img-src 'self' data:; frame-ancestors 'self'"

# resource plural -> the API it is listed from. Anything not listed is refused.
KINDS = {
    "pods": "/api/v1",
    "nodes": "/api/v1",
    "deployments": "/apis/apps/v1",
    "statefulsets": "/apis/apps/v1",
    "daemonsets": "/apis/apps/v1",
    "jobs": "/apis/batch/v1",
    "cronjobs": "/apis/batch/v1",
    "services": "/api/v1",
    "ingresses": "/apis/networking.k8s.io/v1",
    "configmaps": "/api/v1",
    "secrets": "/api/v1",
    "events": "/api/v1",
    "persistentvolumeclaims": "/api/v1",
    "horizontalpodautoscalers": "/apis/autoscaling/v1",
}
METRICS_API = "/apis/metrics.k8s.io/v1beta1"

# kinds that own pods through a label selector
WORKLOADS = {"deployments", "statefulsets", "daemonsets", "jobs"}

# namespaced or cluster-scoped
CLUSTER_SCOPED = {"nodes"}

# configmap/secret data keys: alphanumerics, '-', '_' and '.'
CONFIG_KEY_RE = re.compile(r"^[-._a-zA-Z0-9]+$")

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[podbeat] {msg}", flush=True)


def parse_quantity(q) -> float:
    """k8s quantity -> float. '458m'->0.458, '928Mi'->973078528."""
    if q is None or q == "":
        return 0.0
    m = re.match(r"^([0-9.]+)([a-zA-Z]*)$", str(q))
    if not m:
        return 0.0
    n = float(m.group(1))
    mult = {
        "": 1.0,
        "n": 1e-9,
        "u": 1e-6,
        "m": 1e-3,
        "k": 1e3,
        "M": 1e6,
        "G": 1e9,
        "T": 1e12,
        "P": 1e15,
        "Ki": 1024.0,
        "Mi": 1024.0**2,
        "Gi": 1024.0**3,
        "Ti": 1024.0**4,
        "Pi": 1024.0**5,
    }.get(m.group(2))
    return n if mult is None else n * mult


def fmt_cpu(cores: float) -> str:
    if cores <= 0:
        return "-"
    return f"{cores * 1000:.0f}m" if cores < 1 else f"{cores:.1f}"


def fmt_mem(nbytes: float) -> str:
    if nbytes <= 0:
        return "-"
    for unit, div in (("Gi", 1024.0**3), ("Mi", 1024.0**2), ("Ki", 1024.0)):
        if nbytes >= div:
            return f"{nbytes / div:.0f}{unit}"
    return f"{nbytes:.0f}B"


def age_seconds(ts: str | None) -> int:
    if not ts:
        return 0
    try:
        dt = datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return max(0, int(time.time() - dt.timestamp()))
    except ValueError:
        return 0


# --------------------------------------------------------------------------
# kubectl
# --------------------------------------------------------------------------

class KubeError(Exception):
    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.message = message
        self.status = status


# --- input validation ------------------------------------------------------
# Every user-controlled string that reaches kubectl argv must pass one of
# these. Without it, values like "--kubeconfig=..." become kubectl flags.

# DNS-1123 subdomain: pod/configmap/service names (allows dots for subdomains)
NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
# DNS-1123 label: namespaces
NS_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
# contexts and container names are more relaxed, but never flag-shaped
SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]*$")


def require(value: str, pattern: re.Pattern, what: str, limit: int = 253) -> str:
    text = str(value or "")
    if not text or len(text) > limit or not pattern.match(text):
        raise KubeError(f"invalid {what}", 400)
    return text


def valid_name(value: str, what: str = "name") -> str:
    return require(value, NAME_RE, what)


def valid_namespace(value: str) -> str:
    return require(value, NS_RE, "namespace", limit=63)


def valid_context(value: str) -> str:
    return require(value, SAFE_RE, "context", limit=256)


def valid_container(value: str) -> str:
    return require(value, SAFE_RE, "container", limit=63)


def valid_kind(kind: str) -> str:
    if kind not in ("deployment", "statefulset", "daemonset"):
        raise KubeError(f"unsupported kind for this action: {kind}", 400)
    return kind


def valid_tail(value) -> int:
    try:
        tail = int(value)
    except (TypeError, ValueError):
        raise KubeError("tail must be an integer", 400)
    return min(max(tail, 1), 50000)


def clamp_int(value, lo: int, hi: int, default: int | None = None) -> int:
    """Bounded integer for query fields; bad input is a 400, not a 500."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        if default is None:
            raise KubeError("value must be an integer", 400)
        number = default
    return min(max(number, lo), hi)


MAX_BODY_BYTES = 2 * 1024 * 1024  # a configmap editor payload never needs more


def friendly_error(stderr: str) -> str:
    text = (stderr or "").strip()
    low = text.lower()
    if ("expired" in low and "x509" not in low) or ("sso" in low and "token" in low):
        return "cloud session expired. Re-authenticate (e.g. aws sso login) and retry."
    if "getting credentials" in low or "get-token" in low or "exec plugin" in low:
        return "cloud session expired or the kubectl auth plugin failed. Re-authenticate (e.g. aws sso login) and retry."
    if "connection refused" in low or "dial tcp" in low or "no such host" in low:
        match = re.search(r'https?://[^\s"\\]+', text)
        return f"Cluster unreachable ({match.group(0) if match else 'no route'}). Check VPN / that the cluster is up."
    if "forbidden" in low:
        return "RBAC says no: " + text.splitlines()[0]
    if "not found" in low:
        return "Not found: " + text.splitlines()[0]
    if "no such context" in low or ("context" in low and "does not exist" in low):
        return "Unknown kubectl context. Check kubectl config get-contexts."
    for line in text.splitlines():
        if "error" in line.lower():
            return line[:300]
    return text.splitlines()[0][:300] if text else "kubectl failed"


def run_kubectl(args: list[str], ctx: str | None = None, ns: str | None = None,
                timeout: int | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
    """Run kubectl to completion; the caller decides what a non-zero exit means."""
    cmd = [KUBECTL]
    if ctx:
        cmd += ["--context", ctx]
    if ns:
        cmd += ["-n", ns]
    cmd += args
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout or TIMEOUT,
            input=stdin,
        )
    except subprocess.TimeoutExpired:
        raise KubeError(f"kubectl timed out after {timeout or TIMEOUT}s: {' '.join(args)}", 504)
    except FileNotFoundError:
        raise KubeError(f"kubectl binary not found ({KUBECTL})", 500)


def kubectl(args: list[str], ctx: str | None = None, ns: str | None = None,
            timeout: int | None = None, stdin: str | None = None) -> str:
    """kubectl's stdout. A failed command always raises, so no caller can report it as done."""
    proc = run_kubectl(args, ctx=ctx, ns=ns, timeout=timeout, stdin=stdin)
    if proc.returncode != 0:
        raise KubeError(friendly_error(proc.stderr), 502)
    return proc.stdout


def kubectl_json(args: list[str], ctx: str | None = None, ns: str | None = None) -> dict:
    out = kubectl(args + ["-o", "json"], ctx=ctx, ns=ns)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise KubeError("kubectl returned non-JSON output", 502)


class Children:
    """Long-lived kubectl processes (log follows, port-forwards), stopped when podbeat exits."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen] = set()
        self._closed = False

    def spawn(self, cmd: list[str]) -> subprocess.Popen:
        with self._lock:  # held while starting, so stop_all() cannot miss a new process
            if self._closed:
                raise KubeError("podbeat is shutting down", 503)
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, bufsize=0)
            except FileNotFoundError:
                raise KubeError(f"kubectl binary not found ({KUBECTL})", 500)
            self._procs.add(proc)
        return proc

    def spawn_until(self, cmd: list[str], ready_prefix: str, timeout: float) -> subprocess.Popen:
        """Start cmd and return once it prints ready_prefix; raise with its output if it never does."""
        proc = self.spawn(cmd)
        settled = threading.Event()  # set on the ready line, or on exit
        output: list[str] = []
        ready = False

        def drain() -> None:
            nonlocal ready
            # keep reading to EOF after the ready line: a full pipe would stall kubectl
            for raw in proc.stdout:
                if ready:
                    continue
                line = raw.decode("utf-8", "replace")
                output.append(line)
                if line.startswith(ready_prefix):
                    ready = True
                    settled.set()
            settled.set()

        threading.Thread(target=drain, daemon=True).start()
        settled.wait(timeout)
        if not ready:
            self.stop(proc)
            raise KubeError(friendly_error("".join(output)), 502)
        return proc

    def stop(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def stop_all(self) -> None:
        with self._lock:
            self._closed = True
            procs = list(self._procs)
        for proc in procs:
            self.stop(proc)


CHILDREN = Children()


class UnixHTTPConnection(http.client.HTTPConnection):
    """http.client over a unix socket; kubectl proxy only accepts Host: localhost."""

    def __init__(self, socket_path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


class KubeProxies:
    """
    One `kubectl proxy` per context, for everything podbeat polls.

    A kubectl call per poll means a new process, a TLS handshake and an auth
    plugin run (aws eks get-token) every few seconds. The proxy does that once
    and keeps the connection and the token. It listens on a unix socket in a
    private directory and refuses writes; those still go through kubectl.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._dir = ""
        self._items: dict[str, dict] = {}  # ctx -> {proc, path, used}
        self._next = 1

    def _socket_for(self, ctx: str) -> str:
        with self._lock:
            item = self._items.get(ctx)
            if item is None or item["proc"].poll() is not None:
                # not under PODBEAT_HOME: a unix socket path is limited to ~100 characters
                self._dir = self._dir or tempfile.mkdtemp(prefix="podbeat-")
                path = f"{self._dir}/{self._next}.sock"
                self._next += 1
                proc = CHILDREN.spawn_until(
                    [KUBECTL, "--context", ctx, "proxy", f"--unix-socket={path}",
                     "--reject-methods=^(POST|PUT|PATCH|DELETE)$"],
                    "Starting to serve", PROXY_START_TIMEOUT)
                item = self._items[ctx] = {"proc": proc, "path": path, "used": 0.0}
            item["used"] = time.time()
            return item["path"]

    def get(self, ctx: str, path: str, timeout: float | None = None) -> dict:
        """GET an API path as JSON, with the same error wording as a kubectl call."""
        timeout = timeout or TIMEOUT
        conn = UnixHTTPConnection(self._socket_for(ctx), timeout)
        try:
            conn.request("GET", path)
            res = conn.getresponse()
            body = res.read()
        except TimeoutError:
            raise KubeError(f"cluster timed out after {timeout}s: {path}", 504)
        except (OSError, http.client.HTTPException) as exc:
            self.stop(ctx)
            raise KubeError(f"kubectl proxy failed: {exc}", 502)
        finally:
            conn.close()
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        if res.status == 200 and payload:
            return payload
        if res.status == 403:
            raise KubeError(f"RBAC says no: {payload.get('message') or path}", 502)
        if res.status == 401:
            self.stop(ctx)  # start over with fresh credentials
            raise KubeError("cloud session expired. Re-authenticate (e.g. aws sso login) and retry.", 502)
        raise KubeError(friendly_error(payload.get("message") or body.decode("utf-8", "replace")), 502)

    def stop(self, ctx: str) -> None:
        with self._lock:
            item = self._items.pop(ctx, None)
        if item:
            CHILDREN.stop(item["proc"])

    def stop_idle(self) -> None:
        cutoff = time.time() - PROXY_IDLE_SECONDS
        with self._lock:
            idle = [ctx for ctx, item in self._items.items() if item["used"] < cutoff]
        for ctx in idle:
            self.stop(ctx)

    def remove_sockets(self) -> None:
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)


PROXIES = KubeProxies()


def list_objects(kind: str, ctx: str, ns: str, selector: str = "") -> list[dict]:
    path = f"{KINDS[kind]}/namespaces/{ns}/{kind}"
    if selector:
        path += f"?labelSelector={quote(selector)}"
    return PROXIES.get(ctx, path).get("items") or []


def label_selector(spec: dict) -> str:
    """A LabelSelector object in the string form the API and kubectl -l take."""
    parts = [f"{key}={value}" for key, value in (spec.get("matchLabels") or {}).items()]
    for rule in spec.get("matchExpressions") or []:
        key, values = rule["key"], ",".join(rule.get("values") or [])
        parts.append({"In": f"{key} in ({values})", "NotIn": f"{key} notin ({values})",
                      "Exists": key, "DoesNotExist": f"!{key}"}[rule["operator"]])
    return ",".join(parts)


def workload_selector(kind: str, ctx: str, ns: str, name: str) -> str:
    if kind not in WORKLOADS:
        raise KubeError(f"{kind} do not own pods", 400)
    obj = PROXIES.get(ctx, f"{KINDS[kind]}/namespaces/{ns}/{kind}/{name}")
    selector = label_selector(obj["spec"].get("selector") or {})
    if not selector:  # an empty selector would match every pod in the namespace
        raise KubeError(f"{name} has no pod selector", 502)
    return selector


# tiny TTL cache: kubectl is ~1s, this keeps tab switching snappy
class Cache:
    def __init__(self):
        self._data: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str, ttl: float):
        with self._lock:
            hit = self._data.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        return None

    def put(self, key: str, value):
        with self._lock:
            self._data[key] = (time.time(), value)
            while len(self._data) > 200:
                self._data.popitem(last=False)

    def drop(self):
        with self._lock:
            self._data.clear()


CACHE = Cache()

# --------------------------------------------------------------------------
# restart detection + history
# --------------------------------------------------------------------------

class RestartTracker:
    """
    Remembers the last restart count per container and records increases.

    This is the whole point of the tool: you should never have to ask
    'did that pod restart?' again.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._prev: dict[tuple, tuple[str, int]] = {}  # container -> (pod uid, restarts)
        self._events: list[dict] = []
        self._seq = 0
        self._load()

    # --- persistence -------------------------------------------------------
    def _load(self):
        if not HISTORY_FILE.exists():
            return
        try:
            lines = HISTORY_FILE.read_text().splitlines()
        except OSError:
            return
        if len(lines) > HISTORY_MAX:
            # bound the append-only file so it cannot grow forever
            self._rewrite_history(lines[-HISTORY_MAX:])
            lines = lines[-HISTORY_MAX:]
        for line in lines:
            try:
                ev = json.loads(line)
                self._seq = max(self._seq, int(ev.get("seq") or 0))
                # seed what we already know so a podbeat restart doesn't re-record
                # the same container state as brand new history
                key = (ev.get("ctx"), ev.get("ns"), ev.get("pod"), ev.get("container"))
                self._prev[key] = (ev.get("uid") or "", int(ev.get("total") or 0))
                self._events.append(ev)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue  # one corrupt line must never stop the server
        log(f"loaded {len(self._events)} restart events from {HISTORY_FILE}")

    def _rewrite_history(self, lines: list[str]) -> None:
        """Bound the history file to its last HISTORY_MAX lines, once at load."""
        try:
            HISTORY_FILE.write_text("\n".join(lines) + "\n")
            HISTORY_FILE.chmod(0o600)
        except OSError as exc:
            log(f"could not compact history: {exc}")

    def _append(self, ev: dict):
        try:
            HOME_DIR.mkdir(parents=True, exist_ok=True)
            HOME_DIR.chmod(0o700)
            existed = HISTORY_FILE.exists()
            with HISTORY_FILE.open("a") as fh:
                fh.write(json.dumps(ev) + "\n")
            if not existed:
                HISTORY_FILE.chmod(0o600)  # pod/node topology stays owner-only
        except OSError as exc:
            log(f"could not persist restart history: {exc}")

    # --- detection ---------------------------------------------------------
    def detect(self, ctx: str, ns: str, pods: list[dict]) -> None:
        with self._lock:
            for pod in pods:
                for c in pod["initContainers"] + pod["containers"]:
                    key = (ctx, ns, pod["name"], c["name"])
                    count = c["restarts"]
                    prev = self._prev.get(key)
                    if prev is None:
                        # first time we see this container: seed history from what
                        # k8s already knows, so day one isn't empty
                        self._prev[key] = (pod["uid"], count)
                        if count > 0 and c["lastFinishedAt"]:
                            self._record(ctx, ns, pod, c, delta=count, total=count, historical=True)
                        continue
                    prev_uid, prev_count = prev
                    if prev_uid and prev_uid != pod["uid"]:
                        prev_count = 0  # same name, new pod (StatefulSet): its counter restarted
                    elif prev_uid and count < prev_count:
                        # the watcher and the UI poll in parallel, so a slower response can
                        # carry an older count; accepting it would record the restart twice
                        continue
                    self._prev[key] = (pod["uid"], count)
                    if count > prev_count:
                        self._record(ctx, ns, pod, c, delta=count - prev_count, total=count, historical=False)
            if len(self._events) > HISTORY_MAX:
                self._events = self._events[-HISTORY_MAX:]

    def _record(self, ctx: str, ns: str, pod: dict, c: dict, delta: int,
                total: int, historical: bool) -> None:
        self._seq += 1
        # k8s knows when the container died; a restart from last night is not "just now"
        ended_ago = age_seconds(c["lastFinishedAt"]) if c["lastFinishedAt"] else 0
        ev = {
            "seq": self._seq,
            "ts": int(time.time()) - ended_ago,
            "ctx": ctx,
            "ns": ns,
            "pod": pod["name"],
            "uid": pod["uid"],
            "node": pod["node"],
            "container": c["name"],
            "delta": delta,
            "total": total,
            "reason": c["lastReason"] or "unknown",
            "exitCode": c["lastExitCode"],
            "ranForSec": c["ranForSec"],
            "owner": pod["owner"],
            "historical": historical,
        }
        self._events.append(ev)
        self._append(ev)

    def since(self, after: int, limit: int, ctx: str = "", ns: str = "") -> list[dict]:
        """Newest events after a sequence number; empty ctx / ns means any."""
        with self._lock:
            return [e for e in self._events
                    if e["seq"] > after and ctx in ("", e["ctx"]) and ns in ("", e["ns"])][-limit:]

    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def count_since(self, ts: int) -> dict[str, int]:
        """Events since ts, per context: prod and qa restarts must never be summed."""
        with self._lock:
            return dict(Counter(e["ctx"] for e in self._events if e["ts"] >= ts))


RESTARTS = RestartTracker()

# --------------------------------------------------------------------------
# data shaping
# --------------------------------------------------------------------------

def split_init_containers(spec: dict) -> tuple[list[dict], list[dict]]:
    """(run-to-completion init containers, long-running containers incl. native sidecars)"""
    init = spec.get("initContainers") or []
    sidecars = [c for c in init if c.get("restartPolicy") == "Always"]
    return [c for c in init if c not in sidecars], sidecars + (spec.get("containers") or [])


def init_status(pod: dict) -> str:
    """What the init phase is stuck on ("Init:CrashLoopBackOff", "Init:0/2"), or "" when done."""
    init_specs, _ = split_init_containers(pod["spec"])
    statuses = {cs["name"]: cs for cs in pod["status"].get("initContainerStatuses") or []}
    for index, spec_c in enumerate(init_specs):
        state = (statuses.get(spec_c["name"]) or {}).get("state") or {}
        terminated = state.get("terminated")
        if terminated:
            if terminated.get("exitCode") == 0:
                continue
            return f"Init:{terminated.get('reason') or 'Error'}"
        reason = (state.get("waiting") or {}).get("reason")
        if reason and reason != "PodInitializing":
            return f"Init:{reason}"
        return f"Init:{index}/{len(init_specs)}"
    return ""


def pod_status(pod: dict) -> tuple[str, bool]:
    """(human status, ready-for-traffic?)"""
    phase = pod["status"].get("phase") or "Unknown"
    statuses = pod["status"].get("containerStatuses") or []
    if (pod.get("metadata") or {}).get("deletionTimestamp"):
        return "Terminating", False
    if phase == "Pending":
        init = init_status(pod)
        # an unscheduled pod has no container statuses yet: plain Pending says more
        if init and pod["status"].get("initContainerStatuses"):
            return init, False
    for cs in statuses:
        reason = ((cs.get("state") or {}).get("waiting") or {}).get("reason")
        if reason:
            return reason, False
    if phase == "Running":
        ready = pod["status"].get("conditions") or []
        if any(c.get("type") == "Ready" and c.get("status") == "False" for c in ready):
            return "NotReady", False
        return "Running", all(cs.get("ready") for cs in statuses) if statuses else False
    if phase == "Succeeded":
        return "Completed", False
    if phase == "Failed":
        for cs in statuses:
            term = ((cs.get("state") or {}).get("terminated") or {})
            if term.get("reason") and term.get("exitCode") != 0:
                return term["reason"], False
        return pod["status"].get("reason") or "Failed", False
    return phase, False


def container_info(cs: dict, spec_c: dict) -> dict:
    state = cs.get("state") or {}
    last = (cs.get("lastState") or {}).get("terminated") or {}
    waiting = state.get("waiting") or {}
    terminated = state.get("terminated") or {}
    running = state.get("running") or {}
    ran_for = 0
    if last.get("startedAt") and last.get("finishedAt"):
        ran_for = max(0, age_seconds(last["startedAt"]) - age_seconds(last["finishedAt"]))
    res = spec_c.get("resources") or {}
    req = res.get("requests") or {}
    lim = res.get("limits") or {}
    return {
        "name": cs.get("name"),
        "image": cs.get("image") or spec_c.get("image"),
        "ready": bool(cs.get("ready")),
        "restarts": int(cs.get("restartCount") or 0),
        "state": "running" if running else "waiting" if waiting else "terminated" if terminated else "unknown",
        "reason": waiting.get("reason") or terminated.get("reason") or "",
        "startedAt": running.get("startedAt") or "",
        "lastReason": last.get("reason") or "",
        "lastExitCode": last.get("exitCode"),
        "lastFinishedAt": last.get("finishedAt") or "",
        "ranForSec": ran_for,
        "cpuReq": parse_quantity(req.get("cpu")),
        "cpuLim": parse_quantity(lim.get("cpu")),
        "memReq": parse_quantity(req.get("memory")),
        "memLim": parse_quantity(lim.get("memory")),
    }


def owner_of(meta: dict) -> str:
    for ref in meta.get("ownerReferences") or []:
        return f"{ref.get('kind')}/{ref.get('name')}"
    return ""


def uptime_seconds(containers: list[dict]) -> int:
    """
    Time since the newest running container started. The oldest one would let an
    untouched sidecar hide that the app next to it restarted a minute ago.
    """
    started = [c["startedAt"] for c in containers if c["state"] == "running" and c["startedAt"]]
    if not started:
        return 0
    return age_seconds(max(started))


def pod_rows(ctx: str, ns: str, selector: str = "") -> list[dict]:
    rows = []
    for pod in list_objects("pods", ctx, ns, selector):
        meta = pod["metadata"]
        status = pod["status"]
        spec = pod["spec"]
        init_specs, main_specs = split_init_containers(spec)
        statuses = {cs["name"]: cs for cs in
                    (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or [])}
        init_containers = [container_info(statuses[c["name"]], c) for c in init_specs if c["name"] in statuses]
        containers = [container_info(statuses[c["name"]], c) for c in main_specs if c["name"] in statuses]
        every = init_containers + containers
        ready_n = sum(1 for c in containers if c["ready"])
        total_n = len(main_specs)
        human, ready = pod_status(pod)
        restarts = sum(c["restarts"] for c in every)
        last_died = max(every, key=lambda c: c["lastFinishedAt"], default=None)
        last_restart_at = last_died["lastFinishedAt"] if last_died else ""
        rows.append({
            "ns": ns,
            "name": meta["name"],
            "uid": meta.get("uid") or "",
            "node": spec.get("nodeName") or "",
            "status": human,
            "ready": ready,
            "readyText": f"{ready_n}/{total_n}",
            "restarts": restarts,
            "ageSec": age_seconds(meta.get("creationTimestamp")),
            "upSec": uptime_seconds(containers),
            "lastRestartAgoSec": age_seconds(last_restart_at) if last_restart_at else None,
            "lastReason": last_died["lastReason"] if last_died else "",
            "owner": owner_of(meta),
            "qos": status.get("qosClass") or "",
            "podIP": status.get("podIP") or "",
            "images": [c["image"] for c in containers],
            "containers": containers,
            "initContainers": init_containers,
        })
    return rows


def pod_metrics(ctx: str, ns: str) -> dict[str, dict[str, tuple[float, float]]]:
    """pod -> container -> (cpu cores, memory bytes); empty when the cluster has no metrics"""
    try:
        data = PROXIES.get(ctx, f"{METRICS_API}/namespaces/{ns}/pods", timeout=METRICS_TIMEOUT)
    except KubeError:
        return {}
    return {
        item["metadata"]["name"]: {
            c["name"]: (parse_quantity(c["usage"].get("cpu")), parse_quantity(c["usage"].get("memory")))
            for c in item.get("containers") or []
        }
        for item in data.get("items", [])
    }


def percent(used: float, limit: float) -> int | None:
    """None when either side is unknown: "0%" would read as a measurement."""
    return round(used / limit * 100) if used and limit else None


def add_usage(row: dict, usage: dict[str, tuple[float, float]]) -> None:
    """
    Usage per container and for the pod. The pod's percentage is that of its
    fullest container: limits are enforced per container, so a sum would hide
    the one about to be OOM-killed behind an idle neighbour.
    """
    for c in row["containers"]:
        cpu, mem = usage.get(c["name"], (0.0, 0.0))
        c.update({"cpuText": fmt_cpu(cpu), "memText": fmt_mem(mem),
                  "cpuPct": percent(cpu, c["cpuLim"]), "memPct": percent(mem, c["memLim"])})
    cpu = sum(used for used, _ in usage.values())
    mem = sum(used for _, used in usage.values())
    row.update({
        "cpu": cpu, "mem": mem, "cpuText": fmt_cpu(cpu), "memText": fmt_mem(mem),
        "cpuPct": max((c["cpuPct"] for c in row["containers"] if c["cpuPct"] is not None), default=None),
        "memPct": max((c["memPct"] for c in row["containers"] if c["memPct"] is not None), default=None),
    })


def pods_with_usage(ctx: str, ns: str, selector: str = "") -> list[dict]:
    # two independent requests; run them together
    with ThreadPoolExecutor(max_workers=2) as pool:
        metrics_future = pool.submit(pod_metrics, ctx, ns)
        rows = pod_rows(ctx, ns, selector)
        metrics = metrics_future.result()
    for row in rows:
        add_usage(row, metrics.get(row["name"], {}))
    return rows


def node_rows(ctx: str, pods: list[dict]) -> tuple[list[dict], str]:
    """
    Core node objects are RBAC-blocked for regular devs, so we build the node
    list out of metrics (which include nodegroup/instance-type labels) plus
    pod placement. Returns (rows, note).
    """
    note = ""
    metrics = {}
    try:
        metrics = PROXIES.get(ctx, f"{METRICS_API}/nodes", timeout=METRICS_TIMEOUT)
    except KubeError as exc:
        note = f"node metrics unavailable: {exc}"

    counts: dict[str, int] = {}
    restarts: dict[str, int] = {}
    for p in pods:
        counts[p["node"]] = counts.get(p["node"], 0) + 1
        restarts[p["node"]] = restarts.get(p["node"], 0) + p["restarts"]

    rows = []
    for item in metrics.get("items", []):
        name = item["metadata"]["name"]
        labels = item["metadata"].get("labels") or {}
        usage = item.get("usage") or {}  # NodeMetrics keeps usage flat, not per-container
        cpu = parse_quantity(usage.get("cpu"))
        mem = parse_quantity(usage.get("memory"))
        rows.append({
            "name": name,
            "short": name.split(".")[0],
            "instanceType": labels.get("beta.kubernetes.io/instance-type") or labels.get("node.kubernetes.io/instance-type") or "",
            "nodegroup": labels.get("eks.amazonaws.com/nodegroup") or "",
            "capacityType": labels.get("eks.amazonaws.com/capacityType") or "",
            "zone": labels.get("topology.kubernetes.io/zone") or "",
            "pods": counts.get(name, 0),
            "restarts": restarts.get(name, 0),
            "cpu": cpu,
            "mem": mem,
            "cpuText": fmt_cpu(cpu),
            "memText": fmt_mem(mem),
        })
    # pods on nodes that report no metrics still deserve a row
    known = {r["name"] for r in rows}
    for n in counts:
        if n and n not in known:
            rows.append({
                "name": n, "short": n.split(".")[0], "instanceType": "", "nodegroup": "",
                "capacityType": "", "zone": "", "pods": counts[n],
                "restarts": restarts.get(n, 0), "cpu": 0.0, "mem": 0.0,
                "cpuText": "-", "memText": "-",
            })
    rows.sort(key=lambda r: r["name"])
    if not note and not rows:
        note = "no node metrics available"
    return rows, note


def generic_rows(kind: str, ctx: str, ns: str) -> list[dict]:
    rows = []
    for obj in list_objects(kind, ctx, ns):
        meta = obj["metadata"]
        row = {
            "ns": meta.get("namespace") or ns,
            "name": meta["name"],
            "ageSec": age_seconds(meta.get("creationTimestamp")),
            "labels": meta.get("labels") or {},
        }
        if kind in ("deployments", "statefulsets", "daemonsets"):
            spec = obj.get("spec") or {}
            status = obj.get("status") or {}
            desired = spec.get("replicas", status.get("desiredNumberScheduled", 0)) or 0
            if kind == "daemonsets":
                ready = status.get("numberReady") or 0
                desired = status.get("desiredNumberScheduled") or 0
            else:
                ready = status.get("readyReplicas") or 0
            images = [c.get("image") for c in
                      ((spec.get("template") or {}).get("spec") or {}).get("containers") or []]
            row.update({
                "ready": ready,
                "desired": desired,
                "readyText": f"{ready}/{desired}",
                "healthy": ready == desired and desired > 0,
                "images": images,
                "strategy": (spec.get("strategy") or {}).get("type") or (spec.get("updateStrategy") or {}).get("type") or "",
            })
        elif kind == "services":
            spec = obj.get("spec") or {}
            ports = spec.get("ports") or []
            row.update({
                "type": spec.get("type") or "",
                "clusterIP": spec.get("clusterIP") or "",
                "ports": ", ".join(
                    f"{p.get('port')}→{p.get('targetPort', p.get('port'))}/{p.get('protocol', 'TCP')}"
                    for p in ports
                ),
                "selector": ", ".join(f"{k}={v}" for k, v in (spec.get("selector") or {}).items()),
                "external": ", ".join(
                    (i.get("ip") or i.get("hostname") or "")
                    for i in (obj.get("status") or {}).get("loadBalancer", {}).get("ingress", [])
                ),
            })
        elif kind in ("configmaps", "secrets"):
            data = obj.get("data") or {}
            row.update({
                "keys": sorted(data),
                "keyCount": len(data),
                "type": obj.get("type") or "",
                "immutable": bool(obj.get("immutable")),
            })
        elif kind == "events":
            involved = obj.get("involvedObject") or {}
            seen_at = (obj.get("lastTimestamp") or obj.get("eventTime")
                       or (obj.get("metadata") or {}).get("creationTimestamp") or "")
            row.update({
                "reason": obj.get("reason") or "",
                "message": obj.get("message") or "",
                "type": obj.get("type") or "",
                "count": obj.get("count") or 1,
                "objectKind": involved.get("kind") or "",
                "objectName": involved.get("name") or "",
                "lastSeenAgoSec": age_seconds(seen_at),
                "source": (obj.get("source") or {}).get("component") or "",
            })
        elif kind == "jobs":
            spec = obj.get("spec") or {}
            status = obj.get("status") or {}
            done = {c.get("type") for c in status.get("conditions") or [] if c.get("status") == "True"}
            started, ended = status.get("startTime"), status.get("completionTime")
            row.update({
                "status": "Failed" if "Failed" in done else "Completed" if "Complete" in done
                          else "Suspended" if spec.get("suspend") else "Running",
                "succeeded": status.get("succeeded") or 0,
                "completions": spec.get("completions") or 1,
                "failed": status.get("failed") or 0,
                "durationSec": age_seconds(started) - (age_seconds(ended) if ended else 0) if started else None,
            })
        elif kind == "cronjobs":
            spec = obj.get("spec") or {}
            status = obj.get("status") or {}
            last = status.get("lastScheduleTime")
            row.update({
                "schedule": spec.get("schedule") or "",
                "suspend": bool(spec.get("suspend")),
                "active": len(status.get("active") or []),
                "lastScheduleAgoSec": age_seconds(last) if last else None,
            })
        elif kind == "persistentvolumeclaims":
            spec = obj.get("spec") or {}
            capacity = (obj.get("status") or {}).get("capacity") or {}
            row.update({
                "status": (obj.get("status") or {}).get("phase") or "",
                "storageClass": spec.get("storageClassName") or "",
                "size": capacity.get("storage") or "",
                "accessModes": ", ".join(spec.get("accessModes") or []),
            })
        elif kind == "ingresses":
            rules = (obj.get("spec") or {}).get("rules") or []
            row.update({
                "hosts": ", ".join(r.get("host", "") for r in rules if r.get("host")),
                "class": (obj.get("spec") or {}).get("ingressClassName") or "",
                "loadBalancers": ", ".join(
                    (i.get("ip") or i.get("hostname") or "")
                    for i in (obj.get("status") or {}).get("loadBalancer", {}).get("ingress", [])
                ),
            })
        elif kind == "horizontalpodautoscalers":
            spec = obj.get("spec") or {}
            status = obj.get("status") or {}
            row.update({
                "target": f"{spec.get('scaleTargetRef', {}).get('kind')}/{spec.get('scaleTargetRef', {}).get('name')}",
                "min": spec.get("minReplicas", 1),
                "max": spec.get("maxReplicas") or 0,
                "current": status.get("currentReplicas") or 0,
                "desired": status.get("desiredReplicas") or 0,
                "cpuNow": status.get("currentCPUUtilizationPercentage"),
                "cpuTarget": spec.get("targetCPUUtilizationPercentage"),
            })
        rows.append(row)
    rows.sort(key=lambda r: r["name"])
    return rows


# --------------------------------------------------------------------------
# port forwards
# --------------------------------------------------------------------------

PORTS_RE = re.compile(r"^\d+(:\d+)?(\s+\d+(:\d+)?)*$")


class PortForwards:
    """kubectl port-forward children, because `kubectl pf` does not exist."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[int, dict] = {}
        self._next = 1

    def start(self, ctx: str, ns: str, pod: str, ports: str) -> dict:
        if not PORTS_RE.match(ports.strip()):
            raise KubeError("ports must look like 8080:80 (host:container)", 400)
        # one explicit address: by default kubectl also tries ::1, and reports success
        # when only that works while 127.0.0.1 is taken by something else
        cmd = [KUBECTL, "--context", ctx, "-n", ns, "port-forward", "--address", "127.0.0.1",
               f"pod/{pod}", *ports.split()]
        proc = CHILDREN.spawn_until(cmd, "Forwarding from", FORWARD_START_TIMEOUT)
        with self._lock:
            pid = self._next
            self._next += 1
            self._items[pid] = {"id": pid, "ctx": ctx, "ns": ns, "pod": pod, "ports": ports,
                                "proc": proc, "started": int(time.time())}
        return {"id": pid, "pod": pod, "ports": ports, "local": ports.split(":")[0]}

    def list(self) -> list[dict]:
        out = []
        with self._lock:
            for pid, item in list(self._items.items()):
                alive = item["proc"].poll() is None
                if not alive:
                    self._items.pop(pid, None)
                    CHILDREN.stop(item["proc"])
                    continue
                out.append({k: item[k] for k in ("id", "pod", "ns", "ports", "started")})
        return out

    def stop(self, pid: int) -> bool:
        with self._lock:
            item = self._items.pop(pid, None)
        if not item:
            return False
        CHILDREN.stop(item["proc"])
        return True


FORWARDS = PortForwards()

# --------------------------------------------------------------------------
# background restart watcher
# --------------------------------------------------------------------------

def current_context() -> str:
    """Cached briefly: /api/health is token-exempt, so uncached calls would let
    any website churn one kubectl subprocess per request."""
    global _current_context_cache
    cached_at, cached_ctx = _current_context_cache
    if time.time() - cached_at < 5.0:
        return cached_ctx
    try:
        ctx = kubectl(["config", "current-context"], timeout=10).strip()
    except KubeError:
        return ""
    _current_context_cache = (time.time(), ctx)
    return ctx


_current_context_cache = (0.0, "")


def background_watcher():
    """Keep restart history warm even when the UI is sitting on another tab."""
    while not (ctx := current_context()):
        time.sleep(WATCH_INTERVAL)
    log(f"watching restarts in ctx={ctx} namespaces={WATCH_NAMESPACES}")
    last_error: dict[str, str] = {}
    while True:
        for ns in WATCH_NAMESPACES:
            error = ""
            try:
                RESTARTS.detect(ctx, ns, pod_rows(ctx, ns))
            except KubeError as exc:
                error = exc.message
            except Exception as exc:  # noqa: BLE001 - one odd pod must not end the watcher for good
                error = f"{type(exc).__name__}: {exc}"
            # an expired session fails every round; log the change, not every round
            if error != last_error.get(ns, ""):
                log(f"watcher {ns}: {error or 'recovered'}")
                last_error[ns] = error
        PROXIES.stop_idle()
        time.sleep(WATCH_INTERVAL)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "podbeat"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quieter logs
        if "/api/" not in (args[0] if args else ""):
            return

    # -- request gate ------------------------------------------------------
    def check_request(self) -> None:
        """
        Reject anything that is not from the podbeat UI running on this
        machine. Host mismatch = DNS rebinding; foreign Origin = cross-site
        request; missing token = CSRF. /api/health is the only /api path
        allowed without a token, because it is where the UI fetches the token.
        """
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in ALLOWED_HOSTS:
            raise KubeError("forbidden host", 403)
        origin = self.headers.get("Origin")
        if origin:
            origin_host = urlparse(origin).hostname or ""
            if origin_host not in ("127.0.0.1", "localhost"):
                raise KubeError("forbidden origin", 403)
        path = urlparse(self.path).path
        if path == "/api/health":
            return
        if path.startswith("/api/"):
            token = self.headers.get("X-Podbeat-Token", "")
            if not token or not secrets.compare_digest(token, TOKEN):
                raise KubeError("missing or invalid token", 401)

    # -- plumbing -----------------------------------------------------------
    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _text(self, body: str, status=200, ctype="text/plain; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(data)

    def _fail(self, exc: KubeError):
        self._json({"error": exc.message}, exc.status)

    def _internal_error(self, path: str, exc: Exception):
        """Last resort: log the cause, never leak internals to the client."""
        log(f"error on {path}: {type(exc).__name__}: {exc}")
        return self._json({"error": "internal error (see server log)"}, 500)

    def query(self):
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    # -- routing ------------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            self.check_request()
            if path == "/":
                return self._serve_file("index.html", "text/html; charset=utf-8")
            if path.startswith("/static/"):
                return self._serve_file(path[len("/static/"):])
            if path == "/api/health":
                return self._json({
                    "ok": True,
                    "app": "podbeat",
                    "version": VERSION,
                    "writes": ALLOW_WRITES,
                    "prodPattern": PROD_PATTERN,
                    "context": current_context(),
                    "watch": WATCH_NAMESPACES,
                    "token": TOKEN,
                })
            if path == "/api/contexts":
                return self._json(self.contexts())
            if path == "/api/namespaces":
                ctx = valid_context(self.query().get("ctx") or current_context())
                return self._json(self.namespaces(ctx))
            if path == "/api/pods":
                return self._json(self.pods(self.query()))
            if path == "/api/workload-pods":
                return self._json(self.workload_pods(self.query()))
            if path == "/api/nodes":
                q = self.query()
                ctx = valid_context(q.get("ctx") or current_context())
                ns = valid_namespace(q.get("ns") or "default")
                rows, note = node_rows(ctx, pod_rows(ctx, ns))
                return self._json({"nodes": rows, "note": note, "ts": int(time.time())})
            if path == "/api/resources":
                q = self.query()
                kind = q.get("kind", "")
                if kind not in KINDS:
                    return self._json({"error": f"unsupported kind: {kind}"}, 400)
                ctx = valid_context(q.get("ctx") or current_context())
                ns = valid_namespace(q.get("ns") or "default")
                rows = generic_rows(kind, ctx, ns)
                return self._json({"kind": kind, "rows": rows, "ts": int(time.time())})
            if path == "/api/object":
                return self._json(self.object_detail(self.query()))
            if path == "/api/secret":
                return self._json(self.secret(self.query()))
            if path == "/api/yaml":
                q = self.query()
                return self._text(self.raw_object(q, "-o", "yaml"))
            if path == "/api/describe":
                q = self.query()
                return self._text(self.describe(q))
            if path == "/api/logs":
                return self.stream_logs(self.query())
            if path == "/api/restarts":
                q = self.query()
                after = clamp_int(q.get("after", 0), 0, 10**9)
                limit = clamp_int(q.get("limit", 200), 1, 2000)
                ctx = valid_context(q["ctx"]) if q.get("ctx") else ""
                ns = valid_namespace(q["ns"]) if q.get("ns") else ""
                return self._json({
                    "events": RESTARTS.since(after, limit, ctx, ns),
                    "latest": RESTARTS.latest_seq(),
                    "count24h": RESTARTS.count_since(int(time.time()) - 86400),
                })
            if path == "/api/forwards":
                return self._json({"forwards": FORWARDS.list()})
            return self._json({"error": "not found"}, 404)
        except KubeError as exc:
            return self._fail(exc)
        except BrokenPipeError:
            return
        except Exception as exc:  # noqa: BLE001 - a page request must never kill the server
            return self._internal_error(path, exc)

    def do_POST(self):
        path = urlparse(self.path).path
        # a rejected request leaves its body unread, which a kept-alive connection would
        # parse as the next request. POSTs are rare, so never reuse their connection.
        self.close_connection = True
        try:
            self.check_request()
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._json({"error": "content-type must be application/json"}, 415)
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY_BYTES:
                return self._json({"error": "request body too large"}, 413)
            body = json.loads(self.rfile.read(length) or b"{}")
        except KubeError as exc:
            return self._fail(exc)
        except (ValueError, json.JSONDecodeError):
            return self._json({"error": "bad JSON body"}, 400)
        try:
            if path == "/api/action":
                return self._json(self.action(body))
            if path == "/api/forwards/start":
                if not ALLOW_WRITES:
                    return self._json({"error": "port-forward is disabled in read-only mode"}, 403)
                return self._json(FORWARDS.start(
                    valid_context(body.get("ctx") or current_context()),
                    valid_namespace(body.get("ns") or "default"),
                    valid_name(body["pod"], "pod"), body["ports"]))
            if path == "/api/forwards/stop":
                return self._json({"stopped": FORWARDS.stop(clamp_int(body.get("id", 0), 0, 10**9, default=0))})
            return self._json({"error": "not found"}, 404)
        except KubeError as exc:
            return self._fail(exc)
        except KeyError as exc:
            return self._json({"error": f"missing field: {exc}"}, 400)
        except Exception as exc:  # noqa: BLE001 - an action request must never kill the server
            return self._internal_error(path, exc)

    # -- handlers -----------------------------------------------------------
    def _serve_file(self, name: str, ctype: str | None = None):
        target = (STATIC / name).resolve()
        if not target.is_relative_to(STATIC.resolve()) or not target.is_file():
            return self._json({"error": "not found"}, 404)
        if ctype is None:
            ctype = {
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".html": "text/html; charset=utf-8",
                ".svg": "image/svg+xml",
            }.get(target.suffix, "application/octet-stream")
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(body)

    def contexts(self):
        raw = kubectl(["config", "view", "-o", "json"], timeout=15)
        view = json.loads(raw)
        out = []
        current = view.get("current-context") or ""
        ctx_objects = {c["name"]: c.get("context", {}) for c in view.get("contexts") or []}
        for name, body in ctx_objects.items():
            out.append({
                "name": name,
                "cluster": body.get("cluster") or "",
                "namespace": body.get("namespace") or "default",
                "current": name == current,
            })
        out.sort(key=lambda c: (not c["current"], c["name"]))
        return {"contexts": out, "current": current}

    def namespaces(self, ctx: str | None):
        cached = CACHE.get(f"ns:{ctx}", 30)
        if cached is not None:
            return cached
        raw = PROXIES.get(ctx, "/api/v1/namespaces")
        names = sorted(i["metadata"]["name"] for i in raw.get("items", [])
                       if (i.get("status") or {}).get("phase") != "Terminating")
        payload = {"namespaces": names}
        CACHE.put(f"ns:{ctx}", payload)
        return payload

    def pods(self, q: dict):
        ctx = valid_context(q.get("ctx") or current_context())
        ns = valid_namespace(q.get("ns") or "default")
        rows = pods_with_usage(ctx, ns)
        RESTARTS.detect(ctx, ns, rows)
        return {
            "pods": rows,
            "ts": int(time.time()),
            "ctx": ctx,
            "ns": ns,
            "summary": {
                "total": len(rows),
                "ready": sum(1 for p in rows if p["ready"]),
                "problems": sum(1 for p in rows if p["status"] not in ("Running", "Completed")),
                "restarts": sum(p["restarts"] for p in rows),
                "nodes": len({p["node"] for p in rows if p["node"]}),
            },
        }

    def workload_pods(self, q: dict):
        ctx, kind, name, ns = self._resolve(q)
        return {"pods": pods_with_usage(ctx, ns, workload_selector(kind, ctx, ns, name))}

    def _resolve(self, q: dict) -> tuple[str, str, str, str | None]:
        kind = q.get("kind", "pods")
        if kind not in KINDS:
            raise KubeError(f"unsupported kind: {kind}", 400)
        ctx = valid_context(q.get("ctx") or current_context())
        ns = None if kind in CLUSTER_SCOPED else valid_namespace(q.get("ns") or "default")
        name = valid_name(q.get("name", ""))
        return ctx, kind, name, ns

    def object_detail(self, q: dict):
        ctx, kind, name, ns = self._resolve(q)
        raw = kubectl_json(["get", kind, name], ctx=ctx, ns=ns)
        return {"kind": kind, "object": raw}

    def secret(self, q: dict):
        ctx, kind, name, ns = self._resolve({**q, "kind": "secrets"})
        raw = kubectl_json(["get", kind, name], ctx=ctx, ns=ns)
        decoded = {}
        for key, value in (raw.get("data") or {}).items():
            try:
                decoded[key] = base64.b64decode(value).decode("utf-8", "replace")
            except (ValueError, TypeError):
                decoded[key] = "<binary>"
        return {"name": name, "type": raw.get("type") or "", "data": decoded}

    def raw_object(self, q: dict, *args):
        ctx, kind, name, ns = self._resolve(q)
        return kubectl(["get", kind, name, *args], ctx=ctx, ns=ns)

    def describe(self, q: dict):
        ctx, kind, name, ns = self._resolve(q)
        return kubectl(["describe", kind, name], ctx=ctx, ns=ns)

    def stream_logs(self, q: dict):
        ctx = valid_context(q.get("ctx") or current_context())
        ns = valid_namespace(q.get("ns") or "default")
        raw_container = q.get("container") or ""
        container = valid_container(raw_container) if raw_container else None
        if q.get("pod"):
            target = [valid_name(q["pod"], "pod")]
        else:
            # every pod of a workload in one stream, each line marked with its pod
            _, kind, name, _ = self._resolve(q)
            target = [f"--selector={workload_selector(kind, ctx, ns, name)}", "--all-containers", "--prefix",
                      "--ignore-errors", f"--max-log-requests={MAX_LOG_STREAMS}"]
        tail = valid_tail(q.get("tail") or "300")
        follow = q.get("follow") == "1"
        previous = q.get("previous") == "1"
        timestamps = q.get("timestamps") == "1"
        cmd = [KUBECTL, "--context", ctx, "-n", ns, "logs", *target, f"--tail={tail}",
               f"--timestamps={'true' if timestamps else 'false'}"]
        if container:
            cmd += ["-c", container]
        if previous:
            cmd.append("--previous")
        if follow:
            cmd.append("--follow")
        proc = CHILDREN.spawn(cmd)

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")  # the stream ends when either side hangs up
        self.end_headers()

        def chunk(data: bytes):
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

        try:
            while True:
                # the UI sends nothing on this socket, so readable means it hung up. Without
                # watching it, a quiet pod's kubectl would outlive the closed log view.
                readable, _, _ = select.select([proc.stdout, self.connection], [], [])
                if self.connection in readable:
                    return
                data = proc.stdout.read(LOG_CHUNK_BYTES)
                if not data:
                    break
                chunk(data)
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            CHILDREN.stop(proc)

    def action(self, body: dict):
        action = body.get("action", "")
        ctx = valid_context(body.get("ctx") or current_context())
        ns = valid_namespace(body.get("ns") or "default")

        if action == "exec":
            if not ALLOW_WRITES:
                raise KubeError("exec is disabled in read-only mode (PODBEAT_ALLOW_WRITES=1)", 403)
            pod = valid_name(body.get("pod") or "", "pod")
            raw_container = body.get("container") or ""
            container = valid_container(raw_container) if raw_container else None
            cmd = body.get("cmd") or ""
            if not cmd:
                raise KubeError("missing cmd", 400)
            args = ["exec", pod]
            if container:
                args += ["-c", container]
            args += ["--", "sh", "-c", cmd]
            proc = run_kubectl(args, ctx=ctx, ns=ns, timeout=EXEC_TIMEOUT)
            return {"output": proc.stdout + proc.stderr, "exitCode": proc.returncode}

        if not ALLOW_WRITES:
            raise KubeError("action disabled in read-only mode (set PODBEAT_ALLOW_WRITES=1)", 403)

        if action == "delete-pod":
            pod = valid_name(body.get("pod") or "", "pod")
            out = kubectl(["delete", "pod", pod, "--wait=false"], ctx=ctx, ns=ns)
            CACHE.drop()
            return {"output": out}

        if action == "save-configmap":
            return self.save_configmap(body, ctx, ns)

        if action == "rollout-restart":
            kind = valid_kind(body.get("kind") or "")
            name = valid_name(body.get("name") or "")
            out = kubectl(["rollout", "restart", kind, name], ctx=ctx, ns=ns)
            CACHE.drop()
            return {"output": out}

        if action == "scale":
            kind = valid_kind(body.get("kind") or "")
            name = valid_name(body.get("name") or "")
            replicas = str(body["replicas"])
            if not replicas.isdecimal():
                raise KubeError("replicas must be a non-negative number", 400)
            out = kubectl(["scale", kind, name, f"--replicas={replicas}"],
                          ctx=ctx, ns=ns)
            CACHE.drop()
            return {"output": out}

        raise KubeError(f"unknown action: {action}", 400)

    def save_configmap(self, body: dict, ctx: str, ns: str) -> dict:
        """
        Replace a configmap's data map.

        Uses `kubectl replace` with the resourceVersion we read, so a concurrent
        edit fails loudly (409) instead of being silently overwritten.
        """
        name = valid_name(body.get("name") or "", "configmap name")
        data = body.get("data")
        expected_rv = body.get("resourceVersion") or ""
        if not isinstance(data, dict):
            raise KubeError("data must be an object of key -> string", 400)

        clean = {}
        for key, value in data.items():
            if not isinstance(key, str) or not CONFIG_KEY_RE.match(key):
                raise KubeError(
                    f"invalid key {key!r}: use letters, digits, '-', '_' or '.'", 400)
            if not isinstance(value, str):
                raise KubeError(f"value for {key!r} must be a string", 400)
            clean[key] = value

        live = kubectl_json(["get", "configmaps", name], ctx=ctx, ns=ns)
        meta = live.get("metadata") or {}
        if live.get("immutable"):
            raise KubeError(f"configmap {name} is immutable: it cannot be edited", 409)
        live_rv = str(meta.get("resourceVersion") or "")
        if expected_rv and live_rv and expected_rv != live_rv:
            raise KubeError(
                "configmap changed since you opened it (someone else edited it). "
                "Reload the key list and re-apply your change.", 409)

        before = live.get("data") or {}
        changed = sorted(k for k in clean if before.get(k) != clean.get(k))
        removed = sorted(k for k in before if k not in clean)

        live["data"] = clean
        meta.pop("managedFields", None)
        out = kubectl(["replace", "-f", "-", "-o", "json"], ctx=ctx, ns=ns,
                      stdin=json.dumps(live))
        try:
            new_rv = str((json.loads(out).get("metadata") or {}).get("resourceVersion") or "")
        except json.JSONDecodeError:
            new_rv = ""
        CACHE.drop()
        return {
            "name": name,
            "resourceVersion": new_rv,
            "changed": changed,
            "removed": removed,
            "keys": len(clean),
        }


def migrate_state() -> None:
    """One-time move of ~/.podlite (the pre-rename state dir) to ~/.podbeat."""
    old = Path.home() / ".podlite"
    if HOME_DIR.is_dir() or not old.is_dir():
        return
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    for item in old.iterdir():
        if item.is_file():
            try:
                item.rename(HOME_DIR / item.name)
            except OSError:
                pass
    log(f"migrated state from {old} to {HOME_DIR}")


def interrupt(*_args) -> None:
    # the window's SIGTERM and the kernel's parent-died SIGTERM can both arrive; a
    # second one must not break off the cleanup the first one started
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    raise KeyboardInterrupt


def main():
    global PORT, ALLOWED_HOSTS
    args = sys.argv[1:]
    if args and args[0] in ("--version", "-v"):
        print(f"podbeat {VERSION}")
        return
    if "--open" in args:
        threading.Timer(0.8, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    args = [a for a in args if a != "--open"]
    if args and args[0].isdigit():
        PORT = int(args[0])
        # the port is part of the allowed Host list, rebuild it
        ALLOWED_HOSTS = {
            f"127.0.0.1:{PORT}", f"localhost:{PORT}", "127.0.0.1", "localhost",
        }

    HOME_DIR.mkdir(parents=True, exist_ok=True)
    HOME_DIR.chmod(0o700)
    migrate_state()
    if not PROD_PATTERN:
        log("PODBEAT_PROD_PATTERN is empty: the PRODUCTION marker is disabled")
    threading.Thread(target=background_watcher, daemon=True).start()

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    log(f"podbeat on http://127.0.0.1:{PORT}  (writes={'ON' if ALLOW_WRITES else 'off'})")
    if not ALLOW_WRITES:
        log("read-only mode: delete / rollout restart / exec / port-forward are locked")
    signal.signal(signal.SIGTERM, interrupt)  # the desktop window stops us with SIGTERM
    signal.signal(signal.SIGHUP, interrupt)   # closing the terminal
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("bye")
    finally:
        CHILDREN.stop_all()
        PROXIES.remove_sockets()


if __name__ == "__main__":
    main()
