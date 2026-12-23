#!/usr/bin/env python3
"""A stand-in for kubectl: canned pods, and every write fails the way RBAC fails it."""

import json
import sys
import time
from datetime import datetime, timedelta, timezone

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


def main(args):
    line = " ".join(args)
    if "current-context" in args:
        print("qa")
    elif "config" in args:
        reply({"current-context": "qa", "contexts": [{"name": "qa", "context": {}}, {"name": "prod", "context": {}}]})
    elif "logs" in args:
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
    elif "namespaces" in args:
        reply({"items": [{"metadata": {"name": "default"}}, {"metadata": {"name": "other"}}]})
    elif "get pods" in line:
        reply({"items": PODS})
    elif "configmaps" in args:
        reply(CONFIGMAP if "settings" in args else {"items": [CONFIGMAP]})
    elif "secrets" in args:
        reply(SECRET if "token" in args else {"items": [SECRET]})
    else:
        reply({"items": []})


main(sys.argv[1:])
