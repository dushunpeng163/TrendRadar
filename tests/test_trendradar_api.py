# -*- coding: utf-8 -*-
"""看板小后端（deploy/ecs/trendradar-api.py）和它的安装脚本（setup_cn_api.sh）。

后端对着一个假的 GitHub 接口真实地走 HTTP，覆盖：触发、查进度、防重复、防跨站提交、令牌不外泄。
"""
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "fake-token-that-must-never-leak"

spec = importlib.util.spec_from_file_location("trendradar_api", ROOT / "deploy" / "ecs" / "trendradar-api.py")
api_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api_mod)


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub(object):
    """记录收到的请求；按 self.runs / self.in_progress 返回任务列表。"""

    def __init__(self):
        self.runs, self.in_progress, self.dispatched, self.auth_seen = [], [], [], []
        self.fail_with = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status, payload=None):
                body = json.dumps(payload).encode() if payload is not None else b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                fake.auth_seen.append(self.headers.get("Authorization"))
                if fake.fail_with:
                    return self._reply(fake.fail_with, {"message": "nope"})
                if "/actions/workflows/15-analyze-one.yml/runs" in self.path:
                    return self._reply(200, {"workflow_runs": fake.runs})
                if "/actions/runs" in self.path:
                    return self._reply(200, {"workflow_runs": fake.in_progress})
                self._reply(404, {})

            def do_POST(self):  # noqa: N802
                fake.auth_seen.append(self.headers.get("Authorization"))
                if fake.fail_with:
                    return self._reply(fake.fail_with, {"message": "nope"})
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.dispatched.append((self.path, body))
                self._reply(204)

            def log_message(self, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def add_run(self, code, status="queued", conclusion=None, age=60, run_id=1):
        now = time.time()
        self.runs.insert(0, {"id": run_id, "display_title": "单独分析 %s" % code, "status": status,
                             "conclusion": conclusion, "created_at": iso(now - age),
                             "run_started_at": iso(now - age), "updated_at": iso(now - age / 2)})


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.clock = [time.time()]
        self.api = api_mod.Api(api_mod.GitHub(self.gh.url, "o/r", SECRET, timeout=5), "15-analyze-one.yml", "main",
                               clock=lambda: self.clock[0])
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), api_mod.make_handler(self.api))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.gh.server.shutdown)

    def call(self, method, path, body=None, headers=None):
        default = {"Content-Type": "application/json", "X-Requested-With": "511"} if method == "POST" else {}
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers=default if headers is None else headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode()
                return resp.status, json.loads(raw), raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            return exc.code, json.loads(raw), raw

    def tick(self, seconds):
        self.clock[0] += seconds

    # ---- 触发

    def test_dispatches_the_workflow_with_the_code(self):
        status, data, _ = self.call("POST", "/api/analyze", {"code": "600519"})

        self.assertEqual((status, data), (200, {"ok": True, "code": "600519"}))
        self.assertEqual(self.gh.dispatched, [("/repos/o/r/actions/workflows/15-analyze-one.yml/dispatches",
                                               {"ref": "main", "inputs": {"codes": "600519"}})])

    def test_rejects_anything_that_is_not_a_six_digit_code(self):
        for bad in ("60051", "6005190", "AAPL", "600519,000001", "600519; rm -rf /", "", None, 600519, ["600519"]):
            status, data, _ = self.call("POST", "/api/analyze", {"code": bad})
            self.assertEqual(status, 400, bad)
            self.assertIn("6 位数字", data["error"])
        self.assertEqual(self.gh.dispatched, [])

    def test_cross_site_style_requests_are_refused(self):
        # 别的网站能偷偷发出的只有「简单请求」：没有自定义头，或者不是 JSON
        for headers in ({"Content-Type": "text/plain"}, {"Content-Type": "application/json"},
                        {"Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": "511"}):
            status, _, _ = self.call("POST", "/api/analyze", {"code": "600519"}, headers=headers)
            self.assertEqual(status, 403, headers)
        self.assertEqual(self.gh.dispatched, [])

    def test_same_code_is_not_queued_twice(self):
        self.assertEqual(self.call("POST", "/api/analyze", {"code": "600519"})[0], 200)
        self.tick(10)
        status, data, _ = self.call("POST", "/api/analyze", {"code": "600519"})

        self.assertEqual(status, 409)
        self.assertIn("已经在分析中", data["error"])
        self.assertEqual(len(self.gh.dispatched), 1)

    def test_same_code_running_on_github_is_not_queued_again(self):
        self.gh.add_run("600519", status="in_progress")
        self.assertEqual(self.call("POST", "/api/analyze", {"code": "600519"})[0], 409)
        self.assertEqual(self.gh.dispatched, [])

    def test_finished_code_can_be_analyzed_again(self):
        self.gh.add_run("600519", status="completed", conclusion="success", age=600)
        self.assertEqual(self.call("POST", "/api/analyze", {"code": "600519"})[0], 200)

    def test_queue_is_capped(self):
        for i, code in enumerate(("600519", "000001", "510300")):
            self.gh.add_run(code, status="queued", run_id=i)
        status, data, _ = self.call("POST", "/api/analyze", {"code": "159915"})

        self.assertEqual(status, 429)
        self.assertIn("3 只在排队", data["error"])
        self.assertEqual(self.gh.dispatched, [])

    def test_rapid_clicks_are_throttled(self):
        self.assertEqual(self.call("POST", "/api/analyze", {"code": "600519"})[0], 200)
        self.assertEqual(self.call("POST", "/api/analyze", {"code": "000001"})[0], 429)
        self.tick(api_mod.MIN_GAP_SECONDS + 1)
        self.assertEqual(self.call("POST", "/api/analyze", {"code": "000001"})[0], 200)

    # ---- 进度

    def test_status_maps_github_states(self):
        self.gh.add_run("600519", status="completed", conclusion="success", run_id=1)
        self.gh.add_run("000001", status="completed", conclusion="failure", run_id=2)
        self.gh.add_run("510300", status="in_progress", run_id=3)
        self.gh.add_run("159915", status="queued", run_id=4)
        self.gh.add_run("600000", status="completed", conclusion="success", age=30 * 3600, run_id=5)  # 太久以前的不显示

        status, data, _ = self.call("GET", "/api/analyze/status")

        self.assertEqual(status, 200)
        self.assertEqual({r["code"]: r["state"] for r in data["runs"]},
                         {"600519": "done", "000001": "failed", "510300": "running", "159915": "queued"})

    def test_just_dispatched_code_shows_as_queued_until_github_lists_it(self):
        self.call("POST", "/api/analyze", {"code": "600519"})
        _, data, _ = self.call("GET", "/api/analyze/status")
        self.assertEqual([(r["code"], r["state"]) for r in data["runs"]], [("600519", "queued")])

        self.gh.add_run("600519", status="in_progress", age=0)
        self.tick(api_mod.STATUS_CACHE_SECONDS + 1)
        _, data, _ = self.call("GET", "/api/analyze/status")
        self.assertEqual([(r["code"], r["state"]) for r in data["runs"]], [("600519", "running")])

    def test_status_says_what_the_machine_is_busy_with(self):
        self.gh.add_run("600519", status="queued")
        self.gh.in_progress = [{"name": "运行看门狗"}, {"name": "每日股票分析"}]
        _, data, _ = self.call("GET", "/api/analyze/status")
        self.assertEqual(data["busy"], "每日股票分析")

    def test_status_is_cached_between_polls(self):
        for _ in range(5):
            self.call("GET", "/api/analyze/status")
        self.assertEqual(len(self.gh.auth_seen), 1)

    # ---- 出错与保密

    def test_github_errors_are_explained_without_leaking_the_token(self):
        for code, hint in ((401, "令牌失效"), (404, "找不到「单独分析」任务"), (500, "连不上 GitHub")):
            self.gh.fail_with = code
            self.tick(60)
            for method, path, body in (("GET", "/api/analyze/status", None), ("POST", "/api/analyze", {"code": "600519"})):
                status, data, raw = self.call(method, path, body)
                self.assertEqual(status, 502)
                self.assertIn(hint, data["error"])
                self.assertNotIn(SECRET, raw)
        self.assertEqual(self.gh.dispatched, [])

    def test_token_goes_to_github_only(self):
        self.call("POST", "/api/analyze", {"code": "600519"})
        _, _, raw = self.call("GET", "/api/analyze/status")
        self.assertTrue(self.gh.auth_seen and all(a == "Bearer " + SECRET for a in self.gh.auth_seen))
        self.assertNotIn(SECRET, raw)

    def test_unknown_paths_and_oversized_bodies(self):
        self.assertEqual(self.call("GET", "/api/other")[0], 404)
        self.assertEqual(self.call("POST", "/api/other", {})[0], 404)
        self.assertEqual(self.call("POST", "/api/analyze", {"code": "6" * 5000})[0], 413)


class SetupScriptTest(unittest.TestCase):
    SITE = """server {
    listen 80 default_server;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl default_server;
    auth_basic "511";
    auth_basic_user_file /etc/nginx/trendradar.htpasswd;

    location = /index.html { add_header Cache-Control "no-cache"; }
    location /assets/ { add_header Cache-Control "private, max-age=604800"; }

    location / { try_files $uri $uri/ /index.html; }
}
"""

    def _run(self, site=SITE, with_token=True):
        dest = tempfile.mkdtemp()
        os.makedirs(dest + "/etc/nginx/sites-available")
        if site is not None:
            Path(dest + "/etc/nginx/sites-available/trendradar").write_text(site, encoding="utf-8")
        if with_token:
            Path(dest + "/etc/dsa-trigger.env").write_text("GH_TOKEN=%s\nREPO=o/r\n" % SECRET, encoding="utf-8")
        proc = subprocess.run(["bash", str(ROOT / "deploy/ecs/setup_cn_api.sh")], capture_output=True, text=True,
                              env=dict(os.environ, DESTDIR=dest, TR_SRC=str(ROOT)))
        return dest, proc

    def test_installs_service_and_proxies_api_inside_the_login_block(self):
        dest, proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)

        site = Path(dest + "/etc/nginx/sites-available/trendradar").read_text(encoding="utf-8")
        https_block = site.split("listen 443 ssl", 1)[1]
        self.assertEqual(site.count("location /api/"), 1)
        self.assertIn("proxy_pass http://127.0.0.1:8787;", https_block)
        self.assertIn('proxy_set_header Authorization "";', https_block)  # 登录密码不传给后端
        self.assertLess(https_block.index("auth_basic_user_file"), https_block.index("location /api/"))
        self.assertLess(https_block.index("location /api/"), https_block.index("location / {"))
        self.assertNotIn("location /api/", site.split("listen 443 ssl", 1)[0])  # 明文端口上没有入口

        unit = Path(dest + "/etc/systemd/system/trendradar-api.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/usr/bin/env python3 /usr/local/bin/trendradar-api", unit)
        self.assertIn("EnvironmentFile=/etc/dsa-trigger.env", unit)
        self.assertIn("DynamicUser=yes", unit)
        self.assertIn("TR_API_ADDR=127.0.0.1:8787", unit)
        self.assertNotIn(SECRET, unit + proc.stdout + proc.stderr)  # 令牌不进服务文件，也不打印
        self.assertTrue(os.access(dest + "/usr/local/bin/trendradar-api", os.X_OK))

    def test_running_twice_does_not_duplicate_the_location(self):
        dest, _ = self._run()
        proc = subprocess.run(["bash", str(ROOT / "deploy/ecs/setup_cn_api.sh")], capture_output=True, text=True,
                              env=dict(os.environ, DESTDIR=dest, TR_SRC=str(ROOT)))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(Path(dest + "/etc/nginx/sites-available/trendradar").read_text(encoding="utf-8").count("location /api/"), 1)

    def test_refuses_to_open_the_entry_on_a_site_without_login(self):
        open_site = self.SITE.replace('    auth_basic "511";\n    auth_basic_user_file /etc/nginx/trendradar.htpasswd;\n', "")
        dest, proc = self._run(site=open_site)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("登录保护", proc.stderr)
        self.assertNotIn("location /api/", Path(dest + "/etc/nginx/sites-available/trendradar").read_text(encoding="utf-8"))
        self.assertFalse(os.path.exists(dest + "/usr/local/bin/trendradar-api"))

    def test_needs_the_trigger_token_first(self):
        _, proc = self._run(with_token=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("setup_cn_trigger.sh", proc.stderr)

    def test_private_site_template_keeps_the_api_location(self):
        text = (ROOT / "deploy/ecs/setup_cn_private.sh").read_text(encoding="utf-8")
        template = text.split('cat > "$SITE" <<EOF', 1)[1].split("\nEOF\n", 1)[0]
        https_block = template.split("ssl default_server", 1)[1]
        self.assertIn("proxy_pass http://127.0.0.1:${API_PORT};", https_block)
        self.assertIn('proxy_set_header Authorization "";', https_block)
        self.assertLess(https_block.index("auth_basic_user_file"), https_block.index("location /api/"))
        self.assertLess(https_block.index("location /api/"), https_block.index("location / {"))


if __name__ == "__main__":
    unittest.main()
