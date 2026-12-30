# -*- coding: utf-8 -*-
"""v0.2 Batch 1 端到端与单元测试：
覆盖 fill / press / nth / 自动滚动 / expect_absent 异步延迟拦截 / 404 & 500 网络报错记录 /
截图文件名清洗 / fix-prompt 绝对路径与重跑命令 / Lightbox / --only & --failed-only /
server.py 进程树清理与日志句柄释放 / 浏览器兜底顺序 / Flutter 纯 aria-label 就绪检测。
"""
from __future__ import annotations

import http.server
import json
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verifyofficer.cli import main as cli_main  # noqa: E402
from verifyofficer.config import ServeConfig, load_config  # noqa: E402
from verifyofficer.engine import _sanitize_filename_part  # noqa: E402
from verifyofficer.runner import RunError, launch_browser, run_config  # noqa: E402
from verifyofficer.server import _url_ok, ensure_server  # noqa: E402

TEST_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>Batch 1 自测页</title>
<style>
  body { font-family: sans-serif; margin: 20px; }
  .row { margin: 8px 0; }
  .spacer { height: 1500px; background: linear-gradient(#f8fafc, #e2e8f0); margin: 20px 0; }
</style>
</head>
<body>
  <h1>Batch 1 能力验证页</h1>

  <div class="row">
    <label for="user-input">用户名</label>
    <input id="user-input" type="text" placeholder="请输入用户名" value="旧内容">
  </div>
  <div class="row">
    <input id="note-input" type="text" aria-label="备注信息" value="前缀-">
  </div>
  <div id="submit-status">等待提交</div>
  <div id="key-status">未按键</div>

  <div class="row">
    <button class="dup-btn" onclick="document.getElementById('dup-out').textContent='命中第1个删除'">删除</button>
    <button class="dup-btn" onclick="document.getElementById('dup-out').textContent='命中第2个删除'">删除</button>
    <button class="dup-btn" onclick="document.getElementById('dup-out').textContent='命中第3个删除'">删除</button>
  </div>
  <div id="dup-out">尚未点击删除</div>

  <div class="row">
    <button id="btn-async-err" onclick="setTimeout(function(){ document.getElementById('toast').textContent='异步错误弹窗已出现'; }, 450)">触发延迟报错</button>
    <div id="toast"></div>
  </div>

  <div class="row">
    <button id="btn-net-err" onclick="triggerNetErrors()">触发404与500请求</button>
    <div id="net-out"></div>
  </div>

  <div class="spacer">向下滚动区域</div>

  <div class="row">
    <button id="far-btn" onclick="document.getElementById('far-out').textContent='底部按钮已点击'">底部提交按钮</button>
    <div id="far-out">未滚动点击</div>
  </div>

<script>
  document.getElementById('user-input').addEventListener('keydown', function (e) {
    if (e.key === 'Enter') {
      document.getElementById('submit-status').textContent = '已提交：' + e.target.value;
    }
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      document.getElementById('key-status').textContent = '已按下Escape';
    }
  });
  document.getElementById('note-input').addEventListener('input', function (e) {
    document.getElementById('key-status').textContent = '备注：' + e.target.value;
  });
  async function triggerNetErrors() {
    const r1 = await fetch('/api/missing-404');
    const r2 = await fetch('/api/boom-500');
    document.getElementById('net-out').textContent = '网络状态：' + r1.status + ' / ' + r2.status;
  }
</script>
</body>
</html>
"""

FLUTTER_ARIA_ONLY_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>Flutter Aria-Only Mock</title></head>
<body>
  <flutter-view></flutter-view>
  <flt-semantics-placeholder onclick="enableSem()"></flt-semantics-placeholder>
  <flt-semantics-host id="host"></flt-semantics-host>
  <script>
    function enableSem() {
      var h = document.getElementById('host');
      if (!h.querySelector('[aria-label]')) {
        var s = document.createElement('flt-semantics');
        s.setAttribute('role', 'button');
        s.setAttribute('aria-label', '纯语义标签首屏按钮');
        s.setAttribute('flt-tappable', '');
        s.style.cssText = 'position:fixed;left:20px;top:20px;width:160px;height:44px;display:block;';
        h.appendChild(s);
      }
    }
  </script>
</body>
</html>
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _TestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/" or self.path.startswith("/?"):
            body = TEST_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/flutter-aria":
            body = FLUTTER_ARIA_ONLY_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/missing-404":
            body = b'{"error":"not found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/boom-500":
            body = b'{"error":"internal server error"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class TestBatch1(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.httpd = socketserver.TCPServer(("127.0.0.1", cls.port), _TestHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}/"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_01_browser_fallback_order(self):
        """验证浏览器兜底顺序：chrome -> msedge -> None（Playwright 自带 Chromium）。"""
        calls = []
        fake_browser = MagicMock(version="120.0-bundled")

        def fake_launch(**kwargs):
            calls.append(kwargs.get("channel"))
            if kwargs.get("channel") in ("chrome", "msedge"):
                raise RuntimeError(f"missing {kwargs.get('channel')}")
            return fake_browser

        pw = MagicMock()
        pw.chromium.launch.side_effect = fake_launch

        b, name, label = launch_browser(pw, headed=False)
        self.assertIs(b, fake_browser)
        self.assertEqual(name, "Chromium")
        self.assertEqual(label, "chromium")
        self.assertEqual(calls, ["chrome", "msedge", None])

        pw.chromium.launch.side_effect = RuntimeError("not installed")
        with self.assertRaises(RunError) as ctx:
            launch_browser(pw, headed=False)
        self.assertIn("Playwright", str(ctx.exception))

    def test_02_sanitize_filename(self):
        """验证截图文件名清洗去除 Windows 非法字符与空白。"""
        cleaned = _sanitize_filename_part('step 1: login/home?*<>|"\\tab\t')
        for ch in r'/\:*?"<>| ':
            self.assertNotIn(ch, cleaned)
        self.assertTrue(len(cleaned) > 0)

    def test_03_server_command_process_tree_and_log_handle(self):
        """验证 serve.command 停止时清理整棵进程树，且父进程不锁住 service.log。"""
        port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            run_dir = td_path / "run"
            cmd = f'"{sys.executable}" -m http.server {port} --bind 127.0.0.1'
            serve_cfg = ServeConfig(
                url=f"http://127.0.0.1:{port}/",
                command=cmd,
                host="127.0.0.1",
                port=port,
                ready_timeout=10.0,
            )
            handle = ensure_server(serve_cfg, td_path, run_dir)
            try:
                self.assertTrue(handle.started)
                self.assertTrue(_url_ok(serve_cfg.url))
                self.assertTrue((run_dir / "service.log").exists())
            finally:
                handle.stop()

            deadline = time.time() + 3.0
            while time.time() < deadline and _url_ok(serve_cfg.url):
                time.sleep(0.1)
            self.assertFalse(_url_ok(serve_cfg.url), "停止服务后子进程仍残留占用端口")

            log_file = run_dir / "service.log"
            log_file.unlink()
            self.assertFalse(log_file.exists())

    def test_04_end_to_end_new_capabilities_and_failed_only(self):
        """端到端验证 fill/press/nth/自动滚动/expect_absent 异步拦截/404&500记录/截图清洗/Lightbox/--failed-only。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "runs"
            cfg_path = td_path / "verify.yaml"
            cfg_path.write_text(
                f"""project: Batch1 自测项目
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 480
  height: 700
  headed: false
  step_delay_ms: 150
  action_timeout: 4
checks:
  - id: form-and-keys
    title: fill 清空/追加 + press 按键 + 截图文件名清洗
    steps:
      - action: goto
      - action: fill
        text: 请输入用户名
        value: 张三
      - action: press
        key: Enter
      - action: expect_text
        text: 已提交：张三
      - action: fill
        text: 备注信息
        value: 追加内容
        clear: false
      - action: expect_text
        text: 备注：前缀-追加内容
      - action: press
        key: Escape
      - action: expect_text
        text: 已按下Escape
      - action: screenshot
        name: "表单/提交:结果?*<>| "

  - id: nth-and-scroll
    title: nth 同名按钮区分 + 视口外自动滚动点击
    steps:
      - action: goto
      - action: click
        text: 删除
        nth: 2
      - action: expect_text
        text: 命中第2个删除
      - action: click
        text: 底部提交按钮
      - action: expect_text
        text: 底部按钮已点击

  - id: net-errors-and-absent-ok
    title: 404/500 网络报错采集（不判失败）+ expect_absent 正常持续确认
    steps:
      - action: goto
      - action: click
        text: 触发404与500请求
      - action: expect_text
        text: 网络状态：404 / 500
      - action: expect_absent
        text: 永远不会出现的文案
        for_ms: 800

  - id: async-absent-catch
    title: expect_absent 拦截 450ms 后异步出现的错误弹窗
    steps:
      - action: goto
      - action: click
        text: 触发404与500请求
      - action: expect_text
        text: 网络状态：404 / 500
      - action: click
        text: 触发延迟报错
      - action: expect_absent
        text: 异步错误弹窗已出现
        for_ms: 1500

  - id: flutter-aria-ready
    title: Flutter 纯 aria-label 首屏就绪检测
    steps:
      - action: goto
        url: /flutter-aria
      - action: expect_text
        text: 纯语义标签首屏按钮
""",
                encoding="utf-8",
            )

            cfg = load_config(cfg_path)
            outcome = run_config(cfg, log=lambda _: None)

            self.assertEqual(outcome.total, 5)
            self.assertEqual(outcome.passed, 4)
            self.assertEqual(outcome.failed, 1)

            by_id = {r.id: r for r in outcome.results}
            self.assertEqual(by_id["form-and-keys"].status, "passed")
            self.assertEqual(by_id["nth-and-scroll"].status, "passed")
            self.assertEqual(by_id["net-errors-and-absent-ok"].status, "passed")
            self.assertEqual(by_id["flutter-aria-ready"].status, "passed")
            self.assertEqual(by_id["async-absent-catch"].status, "failed")
            self.assertIn("不应该出现", by_id["async-absent-catch"].failure["message"])

            custom_shots = [s for s in by_id["form-and-keys"].shots if s.step_index == 9]
            self.assertEqual(len(custom_shots), 1)
            self.assertTrue((outcome.run_dir / custom_shots[0].path).is_file())

            net_errs = by_id["net-errors-and-absent-ok"].network_errors
            self.assertTrue(any("404" in e and "/api/missing-404" in e for e in net_errs), net_errs)
            self.assertTrue(any("500" in e and "/api/boom-500" in e for e in net_errs), net_errs)

            report_data = json.loads(outcome.report_json.read_text(encoding="utf-8"))
            json_by_id = {c["id"]: c for c in report_data["checks"]}
            self.assertEqual(json_by_id["net-errors-and-absent-ok"]["network_errors"], net_errs)

            html_text = outcome.report_html.read_text(encoding="utf-8")
            self.assertIn("网络请求报错", html_text)
            self.assertIn("/api/missing-404", html_text)
            self.assertIn("/api/boom-500", html_text)
            self.assertIn("vo-lightbox", html_text)

            self.assertIsNotNone(outcome.fix_prompt)
            prompt_text = outcome.fix_prompt.read_text(encoding="utf-8")
            self.assertIn("网络请求报错", prompt_text)
            self.assertIn("/api/boom-500", prompt_text)
            fail_shot_rel = by_id["async-absent-catch"].failure["shot"]
            fail_shot_abs = str((outcome.run_dir / fail_shot_rel).resolve())
            self.assertIn(fail_shot_abs, prompt_text)
            self.assertIn("--only async-absent-catch", prompt_text)

            rc_bad = cli_main(["run", "-c", str(cfg_path), "--only", "nonexistent-id"])
            self.assertEqual(rc_bad, 2)

            rc_failed_only = cli_main(["run", "-c", str(cfg_path), "--failed-only"])
            self.assertEqual(rc_failed_only, 1)
            run_dirs = sorted(out_dir.iterdir(), key=lambda p: p.stat().st_mtime_ns)
            latest_json = json.loads((run_dirs[-1] / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(latest_json["total"], 1)
            self.assertEqual(latest_json["checks"][0]["id"], "async-absent-catch")

            rc_pass_only = cli_main(["run", "-c", str(cfg_path), "--only", "nth-and-scroll"])
            self.assertEqual(rc_pass_only, 0)
            rc_no_failed = cli_main(["run", "-c", str(cfg_path), "--failed-only"])
            self.assertEqual(rc_no_failed, 0)

            empty_out = td_path / "empty-runs"
            rc_empty = cli_main(["run", "-c", str(cfg_path), "--out", str(empty_out), "--failed-only"])
            self.assertEqual(rc_empty, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
