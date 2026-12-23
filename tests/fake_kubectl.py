#!/usr/bin/env python3
"""A stand-in for kubectl: canned pods, and every write fails the way RBAC fails it."""

import json
import os
import socketserver
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

DAY = 86400
HANG = 600


def ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def reply(obj):
    print(json.dumps(obj))
    sys.exit()


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def container(name, restarts=0, started=DAY, waiting="", died=None):
    status = {"name": name, "restartCount": restarts, "ready": not waiting, "image": "img",
              "state": {"waiting": {"reason": waiting}} if waiting else {"running": {"startedAt": ago(started)}}}
    if died is not None:
        status["lastState"] = {"terminated": {"reason": "Error", "exitCode": 1,
                                              "startedAt": ago(died + 50), "finishedAt": ago(died)}}
    return status


def pod(name, containers, phase="Running", init=()):
    limits = {"requests": {"cpu": "100m", "memory": "100Mi"}, "limits": {"cpu": "500m", "memory": "200Mi"}}
    return {
        "metadata": {"name": name, "uid": f"uid-{name}", "creationTimestamp": ago(3 * DAY), "labels": {"app": name}},
        "spec": {"nodeName": "node-1.example", "initContainers": [{"name": c["name"]} for c in init],
                 "containers": [{"name": c["name"], "resources": limits} for c in containers]},
        "status": {"phase": phase, "containerStatuses": containers, "initContainerStatuses": list(init)},
    }


PODS = [
    pod("steady", [container("app")]),
    pod("with-sidecar", [container("sidecar", started=3 * DAY), container("app", restarts=1, started=300, died=305)]),
    pod("bad-create", [container("app", waiting="CreateContainerError")], phase="Pending"),
    pod("init-crash", [container("app", waiting="PodInitializing")], phase="Pending",
        init=[container("migrate", restarts=9, waiting="CrashLoopBackOff")]),
]
CONFIGMAP = {"metadata": {"name": "settings", "resourceVersion": "1", "creationTimestamp": ago(DAY)},
             "data": {"app.conf": "\nfirst line is blank\nend"}}
SECRET = {"metadata": {"name": "token", "creationTimestamp": ago(DAY)}, "type": "Opaque",
          "data": {"key": "c2VjcmV0"}}


WEB = {"metadata": {"name": "web", "creationTimestamp": ago(DAY)}, "status": {"readyReplicas": 1},
       "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "steady"}}}}
JOB = {"metadata": {"name": "import", "creationTimestamp": ago(DAY)}, "spec": {"completions": 1},
       "status": {"failed": 2, "startTime": ago(500), "conditions": [{"type": "Failed", "status": "True"}]}}
CRONJOB = {"metadata": {"name": "nightly", "creationTimestamp": ago(DAY)}, "spec": {"schedule": "0 2 * * *"},
           "status": {"lastScheduleTime": ago(3600)}}
HPA = {"metadata": {"name": "web", "creationTimestamp": ago(DAY)},
       "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "web"}, "maxReplicas": 5,
                "targetCPUUtilizationPercentage": 70},
       "status": {"currentReplicas": 5, "desiredReplicas": 5, "currentCPUUtilizationPercentage": 93}}
POD_METRICS = [{"metadata": {"name": "with-sidecar"}, "containers": [
    {"name": "sidecar", "usage": {"cpu": "5m", "memory": "10Mi"}},
    {"name": "app", "usage": {"cpu": "50m", "memory": "190Mi"}}]}]

LISTS = {"namespaces": [{"metadata": {"name": "default"}}, {"metadata": {"name": "other"}}],
         "pods": PODS, "configmaps": [CONFIGMAP], "secrets": [SECRET],
         "deployments": [WEB], "jobs": [JOB], "cronjobs": [CRONJOB], "horizontalpodautoscalers": [HPA]}


class Api(BaseHTTPRequestHandler):
    """The few API lists podbeat reads through `kubectl proxy`."""

    def log_message(self, *_args):
        pass

    def address_string(self):
        return "unix"

    def do_GET(self):
        url = urlparse(self.path)
        kind = url.path.rsplit("/", 1)[-1]
        if os.path.exists(os.environ.get("FAKE_EXPIRED", "")):
            return self.send(500, b"getting credentials: exec: executable aws failed with exit code 255")
        if kind == "events":
            return self.send(403, json.dumps({"kind": "Status", "message": "events is forbidden"}).encode())
        if "metrics.k8s.io" in self.path:
            return self.send(200, json.dumps({"items": NODE_METRICS if kind == "nodes" else POD_METRICS}).encode())
        if self.path.endswith("/deployments/web"):
            return self.send(200, json.dumps(WEB).encode())
        selector = parse_qs(url.query).get("labelSelector")
        if selector:
            return self.send(200, json.dumps({"items": [p for p in PODS if f"app={p['metadata']['name']}" in selector]}).encode())
        self.send(200, json.dumps({"items": LISTS.get(kind, [])}).encode())

    def send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(path):
    server = socketserver.ThreadingUnixStreamServer(path, Api)
    print(f"Starting to serve on {path}", flush=True)
    server.serve_forever()


NODE_METRICS = [{"metadata": {"name": "node-1.example"}, "usage": {"cpu": "100m", "memory": "1Gi"}}]


def main(args):
    if "current-context" in args:
        print("qa")
    elif "config" in args:
        reply({"current-context": "qa", "contexts": [{"name": "qa", "context": {}}, {"name": "prod", "context": {}}]})
    elif "logs" in args:
        if "--selector=app=steady" in args:
            print("[pod/steady/app] all good\n[pod/steady/app] ERROR it broke", flush=True)
        else:
            print("hello", flush=True)
        if "--follow" in args:
            time.sleep(HANG)
    elif "port-forward" in args:
        if "9999:80" in args:
            fail("Unable to listen on port 9999: Listeners failed to create with the following errors: "
                 "[unable to create listener: Error listen tcp4 127.0.0.1:9999: bind: address already in use]\n"
                 "error: unable to listen on any of the requested ports: [{9999 80}]")
        print("Forwarding from 127.0.0.1:8080 -> 80", flush=True)
        time.sleep(HANG)
    elif "exec" in args:
        print("partial output")
        fail("ls: /nope: No such file or directory")
    elif {"delete", "rollout", "scale"} & set(args):
        fail('Error from server (Forbidden): pods is forbidden: User "dev" cannot do that')
    elif "proxy" in args:
        serve(next(a.split("=", 1)[1] for a in args if a.startswith("--unix-socket=")))
    elif "deployments" in args:
        reply(WEB)
    elif "configmaps" in args:
        reply(CONFIGMAP)
    elif "secrets" in args:
        reply(SECRET)
    else:
        fail(f"fake kubectl does not know: {' '.join(args)}")


main(sys.argv[1:])
