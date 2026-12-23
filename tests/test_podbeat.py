"""Run with: python3 -m unittest discover tests"""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAKE_KUBECTL = HERE / "fake_kubectl.py"
HOME = tempfile.TemporaryDirectory(prefix="podbeat-test-")  # never the real history
os.environ["PODBEAT_HOME"] = HOME.name
sys.path.insert(0, str(HERE.parent))
import podbeat  # noqa: E402


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def children(pid: int, word: str) -> int:
    out = subprocess.run(["ps", "-o", "args=", "--ppid", str(pid)], capture_output=True, text=True).stdout
    return sum(1 for line in out.splitlines() if word in line)


def eventually(check, timeout=5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = dict(os.environ, PODBEAT_KUBECTL=str(FAKE_KUBECTL), PODBEAT_HOME=self.home.name,
                   PODBEAT_ALLOW_WRITES="1", FAKE_EXPIRED=self.home.name + "/expired")
        self.server = subprocess.Popen([sys.executable, str(HERE.parent / "podbeat.py"), str(self.port)],
                                       env=env, stdout=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        self.token = ""
        self.assertTrue(eventually(self.up), "server did not start")
        self.token = self.call("GET", "/api/health")[1]["token"]

    def up(self) -> bool:
        try:
            return self.call("GET", "/api/health")[0] == 200
        except OSError:
            return False

    def stop(self):
        if self.server.poll() is None:
            self.server.send_signal(signal.SIGTERM)
        self.server.wait(timeout=10)

    def request(self, method, path, body=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, json.dumps(body) if body is not None else None,
                     {"X-Podbeat-Token": token or self.token, "Content-Type": "application/json"})
        return conn, conn.getresponse()

    def call(self, method, path, body=None, token=None):
        conn, res = self.request(method, path, body, token)
        try:
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    def pods(self):
        return {p["name"]: p for p in self.call("GET", "/api/pods?ns=default")[1]["pods"]}

    def test_refused_writes_are_reported_as_errors(self):
        for body in ({"action": "delete-pod", "pod": "steady"},
                     {"action": "rollout-restart", "kind": "deployment", "name": "web"},
                     {"action": "scale", "kind": "deployment", "name": "web", "replicas": "2"}):
            status, reply = self.call("POST", "/api/action", body)
            self.assertEqual(status, 502, body)
            self.assertIn("RBAC", reply["error"])

    def test_scale_rejects_bad_replicas(self):
        status, _ = self.call("POST", "/api/action",
                              {"action": "scale", "kind": "deployment", "name": "web", "replicas": "-1"})
        self.assertEqual(status, 400)

    def test_exec_returns_stderr_and_exit_code(self):
        status, reply = self.call("POST", "/api/action", {"action": "exec", "pod": "steady", "cmd": "ls /nope"})
        self.assertEqual((status, reply["exitCode"]), (200, 1))
        self.assertIn("partial output", reply["output"])
        self.assertIn("No such file", reply["output"])

    def test_forward_to_a_busy_port_fails(self):
        status, reply = self.call("POST", "/api/forwards/start", {"pod": "steady", "ports": "9999:80"})
        self.assertEqual(status, 502)
        self.assertIn("9999", reply["error"])
        self.assertEqual(self.call("GET", "/api/forwards")[1]["forwards"], [])

    def test_closing_a_quiet_log_view_stops_its_kubectl(self):
        conn, res = self.request("GET", "/api/logs?pod=steady&follow=1")
        self.assertEqual(res.read(5), b"hello")
        self.assertEqual(children(self.server.pid, "logs"), 1)
        res.close()
        conn.close()
        self.assertTrue(eventually(lambda: children(self.server.pid, "logs") == 0))

    def test_exit_stops_forwards_and_log_streams(self):
        self.assertEqual(self.call("POST", "/api/forwards/start", {"pod": "steady", "ports": "8080:80"})[0], 200)
        conn, res = self.request("GET", "/api/logs?pod=steady&follow=1")
        res.read(5)
        pids = subprocess.run(["ps", "-o", "pid=", "--ppid", str(self.server.pid)],
                              capture_output=True, text=True).stdout.split()
        self.assertGreaterEqual(len(pids), 2)
        self.server.send_signal(signal.SIGTERM)  # the window and the kernel can both send one
        time.sleep(0.01)
        self.stop()
        conn.close()
        self.assertTrue(eventually(lambda: not any(Path(f"/proc/{pid}").exists() for pid in pids)))

    def test_pod_status_and_uptime(self):
        pods = self.pods()
        self.assertEqual(pods["bad-create"]["status"], "CreateContainerError")
        self.assertEqual(pods["init-crash"]["status"], "Init:CrashLoopBackOff")
        self.assertEqual(pods["init-crash"]["restarts"], 9)
        self.assertLess(pods["with-sidecar"]["upSec"], 400)
        self.assertIsNone(pods["steady"]["lastRestartAgoSec"])

    def test_restarts_are_kept_per_context(self):
        self.pods()
        self.call("GET", "/api/pods?ns=default&ctx=prod")
        for ctx in ("qa", "prod"):
            events = self.call("GET", f"/api/restarts?ctx={ctx}")[1]["events"]
            self.assertEqual({e["ctx"] for e in events}, {ctx})

    def test_polling_reuses_one_kubectl(self):
        for _ in range(5):
            self.assertEqual(len(self.pods()), 4)
        self.assertEqual(children(self.server.pid, "proxy"), 1)

    def test_a_dead_proxy_is_replaced(self):
        self.pods()
        subprocess.run(["pkill", "-P", str(self.server.pid), "-f", " proxy "], check=True)
        self.assertTrue(eventually(lambda: children(self.server.pid, " proxy ") == 0))
        self.assertEqual(len(self.pods()), 4)

    def test_cluster_errors_keep_their_wording(self):
        self.assertIn("RBAC", self.call("GET", "/api/resources?kind=events")[1]["error"])
        expired = Path(self.home.name, "expired")
        expired.touch()
        self.assertIn("expired", self.call("GET", "/api/pods")[1]["error"])
        expired.unlink()
        self.assertEqual(len(self.pods()), 4)

    def test_a_bad_token_is_a_401(self):
        self.assertEqual(self.call("GET", "/api/contexts", token="stale")[0], 401)


class TrackerTest(unittest.TestCase):
    def setUp(self):
        podbeat.HISTORY_FILE.unlink(missing_ok=True)
        self.tracker = podbeat.RestartTracker()

    def see(self, restarts, uid="a", died=""):
        self.tracker.detect("qa", "default", [{
            "name": "web-0", "uid": uid, "node": "", "owner": "", "initContainers": [],
            "containers": [{"name": "app", "restarts": restarts, "lastFinishedAt": died,
                            "lastReason": "Error", "lastExitCode": 1, "ranForSec": 5}]}])

    def totals(self):
        return [e["total"] for e in self.tracker.since(0, 100)]

    def test_a_late_older_poll_does_not_repeat_the_restart(self):
        for count in (3, 4, 3, 4):
            self.see(count)
        self.assertEqual(self.totals(), [4])

    def test_a_recreated_pod_starts_counting_again(self):
        self.see(4)
        self.see(1, uid="b")
        self.assertEqual(self.totals(), [1])

    def test_known_restarts_survive_a_podbeat_restart(self):
        self.see(0)
        self.see(2)
        self.tracker = podbeat.RestartTracker()
        self.see(2)
        self.assertEqual(self.totals(), [2])

    def test_a_restart_is_dated_when_it_happened(self):
        self.see(0)
        self.see(1, died="2026-01-02T03:04:05Z")
        self.assertLess(self.tracker.since(0, 1)[0]["ts"], time.time() - 3600)


if __name__ == "__main__":
    unittest.main()
