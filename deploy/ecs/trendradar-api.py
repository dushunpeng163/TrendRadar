#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
看板的小后端：只做一件事 —— 接收页面上输入的股票代码，触发 DSA 仓库的「单独分析」任务，并回报进度。

  POST /api/analyze          {"code": "600519"}   触发一次分析
  GET  /api/analyze/status                         最近的单独分析任务及其状态

只监听本机，由 nginx 在登录保护之内转发 /api/ 过来。GitHub 令牌只在本进程内使用，不写日志、不返回给浏览器。
配置来自环境变量（setup_cn_api.sh 让 systemd 读取 /etc/dsa-trigger.env）：GH_TOKEN、REPO、BRANCH、GH_API。
只用标准库。安装：sudo bash deploy/ecs/setup_cn_api.sh
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CODE_RE = re.compile(r"^\d{6}$")
TITLE_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
MAX_ACTIVE = 3            # 同时排队 + 在跑的上限：服务器一次只跑一个，排多了只是干等
MIN_GAP_SECONDS = 3       # 两次触发之间的最短间隔
STATUS_CACHE_SECONDS = 8  # 进度查询的缓存，页面轮询再勤也不会打爆 GitHub 接口
PENDING_SECONDS = 90      # 触发后 GitHub 列表里要过几秒才出现这次任务，这段时间用本地记录补上
RECENT_HOURS = 24
MAX_BODY = 1024
# 这些任务和单独分析共用一台机器；它们在跑时，单独分析只能排队
SHARED_RUNNER_NAMES = ("每日股票分析", "选股发现")
ACTIVE = ("queued", "running")


def log(msg):
    sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


def epoch(value):
    if not value:
        return None
    try:
        return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


class GitHubError(Exception):
    def __init__(self, status, message):
        Exception.__init__(self, message)
        self.status = status


class GitHub(object):
    def __init__(self, api, repo, token, timeout=20):
        self.api, self.repo, self.token, self.timeout = api.rstrip("/"), repo, token, timeout

    def request(self, method, path, params=None, body=None):
        url = "%s/repos/%s/%s" % (self.api, self.repo, path)
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "trendradar-api",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            raise GitHubError(exc.code, "GitHub 返回 %d" % exc.code)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise GitHubError(0, "连不上 GitHub（%s）" % exc.__class__.__name__)


def explain(exc):
    if exc.status in (401, 403):
        return "服务器上的 GitHub 令牌失效或权限不够，需要在服务器上重新运行 setup_cn_trigger.sh 换令牌。"
    if exc.status == 404:
        return "找不到「单独分析」任务，分析仓库可能还没更新到带这个功能的版本。"
    if exc.status == 422:
        return "GitHub 没有接受这次请求（422），多半是分析仓库的任务定义变了。"
    return "服务器暂时连不上 GitHub，过一会儿再试。"


class Api(object):
    def __init__(self, gh, workflow, branch, clock=time.time):
        self.gh, self.workflow, self.branch, self.clock = gh, workflow, branch, clock
        self.lock = threading.Lock()
        self.cache = None          # (时间, runs)
        self.pending = []          # [(code, 触发时间)]
        self.last_dispatch = 0.0

    # ---- 读

    def _fetch_runs(self):
        data = self.gh.request("GET", "actions/workflows/%s/runs" % self.workflow, {"per_page": 20})
        now = self.clock()
        runs = []
        for run in data.get("workflow_runs") or []:
            created = epoch(run.get("created_at"))
            if not created or now - created > RECENT_HOURS * 3600:
                continue
            codes = TITLE_CODE_RE.findall(run.get("display_title") or "")
            if not codes:
                continue
            status, conclusion = run.get("status"), run.get("conclusion")
            if status == "completed":
                state = "done" if conclusion == "success" else "failed"
            elif status == "in_progress":
                state = "running"
            else:
                state = "queued"
            started = epoch(run.get("run_started_at")) or created
            for code in codes:
                runs.append({"id": run.get("id"), "code": code, "state": state, "created": created,
                             "started": started, "updated": epoch(run.get("updated_at")) or created})
        return runs

    def _runs(self, fresh=False):
        now = self.clock()
        if not fresh and self.cache and now - self.cache[0] < STATUS_CACHE_SECONDS:
            return self.cache[1]
        runs = self._fetch_runs()
        self.cache = (now, runs)
        return runs

    def _with_pending(self, runs):
        """把刚触发、GitHub 列表里还没出现的任务补成「排队中」。"""
        now = self.clock()
        keep = []
        for code, at in self.pending:
            seen = any(r["code"] == code and r["created"] >= at - 30 for r in runs)
            if not seen and now - at < PENDING_SECONDS:
                keep.append((code, at))
        self.pending = keep
        extra = [{"id": None, "code": code, "state": "queued", "created": int(at), "started": int(at), "updated": int(at)}
                 for code, at in keep]
        return extra + runs

    def _busy_with(self):
        """共用机器上正在跑的其他任务名；查不到就当没有（只影响提示文字）。"""
        try:
            data = self.gh.request("GET", "actions/runs", {"status": "in_progress", "per_page": 10})
        except GitHubError:
            return None
        for run in data.get("workflow_runs") or []:
            name = run.get("name") or ""
            if name.startswith(SHARED_RUNNER_NAMES):
                return name
        return None

    def status(self):
        with self.lock:
            try:
                runs = self._with_pending(self._runs())
            except GitHubError as exc:
                log("status: %s" % exc)
                return 502, {"ok": False, "error": explain(exc)}
            busy = None
            if any(r["state"] == "queued" for r in runs) and not any(r["state"] == "running" for r in runs):
                busy = self._busy_with()
            return 200, {"ok": True, "now": int(self.clock()), "runs": runs, "busy": busy}

    # ---- 写

    def analyze(self, code):
        if not isinstance(code, str) or not CODE_RE.match(code):
            return 400, {"ok": False, "error": "请输入 6 位数字的股票或 ETF 代码，例如 600519。"}
        with self.lock:
            now = self.clock()
            if now - self.last_dispatch < MIN_GAP_SECONDS:
                return 429, {"ok": False, "error": "点得太快了，稍等几秒再试。"}
            try:
                runs = self._with_pending(self._runs(fresh=True))
            except GitHubError as exc:
                log("analyze(list): %s" % exc)
                return 502, {"ok": False, "error": explain(exc)}
            active = [r for r in runs if r["state"] in ACTIVE]
            if any(r["code"] == code for r in active):
                return 409, {"ok": False, "error": "%s 已经在分析中，等它出结果就行。" % code}
            if len(active) >= MAX_ACTIVE:
                return 429, {"ok": False, "error": "已经有 %d 只在排队分析，等前面的出结果再加。" % len(active)}
            try:
                self.gh.request("POST", "actions/workflows/%s/dispatches" % self.workflow,
                                body={"ref": self.branch, "inputs": {"codes": code}})
            except GitHubError as exc:
                log("analyze(dispatch %s): %s" % (code, exc))
                return 502, {"ok": False, "error": explain(exc)}
            self.last_dispatch = now
            self.pending.append((code, now))
            self.cache = None
            log("dispatched %s" % code)
            return 200, {"ok": True, "code": code}


def make_handler(api):
    class Handler(BaseHTTPRequestHandler):
        server_version = "trendradar-api"
        sys_version = ""
        timeout = 15  # 单个连接读请求的超时，防止半开连接占住线程

        def _send(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path.split("?", 1)[0] == "/api/analyze/status":
                self._send(*api.status())
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/api/analyze":
                return self._send(404, {"ok": False, "error": "not found"})
            # 只接受页面自己发出的请求：JSON + 自定义请求头。别的网站没法在用户不知情时带着这两样跨站提交。
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json" or self.headers.get("X-Requested-With") != "511":
                return self._send(403, {"ok": False, "error": "forbidden"})
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                return self._send(413, {"ok": False, "error": "too large"})
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                return self._send(400, {"ok": False, "error": "bad json"})
            code = payload.get("code") if isinstance(payload, dict) else None
            self._send(*api.analyze(code.strip() if isinstance(code, str) else code))

        def log_message(self, fmt, *args):  # 不逐条记访问日志；触发和出错在上面单独记
            return

    return Handler


def main():
    token = (os.getenv("GH_TOKEN") or "").strip()
    repo = (os.getenv("REPO") or "").strip()
    if not token or not repo:
        log("缺少 GH_TOKEN / REPO（应由 /etc/dsa-trigger.env 提供）。先运行 setup_cn_trigger.sh")
        return 1
    host, _, port = (os.getenv("TR_API_ADDR") or "127.0.0.1:8787").rpartition(":")
    gh = GitHub(os.getenv("GH_API") or "https://api.github.com", repo, token)
    api = Api(gh, os.getenv("ANALYZE_WORKFLOW") or "15-analyze-one.yml", os.getenv("BRANCH") or "main")
    server = ThreadingHTTPServer((host or "127.0.0.1", int(port)), make_handler(api))
    server.daemon_threads = True
    log("listening on %s:%s for %s" % (host or "127.0.0.1", port, repo))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
