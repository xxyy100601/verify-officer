# -*- coding: utf-8 -*-
"""v0.4.0 本地可视化控制台（verify-officer ui）单元测试与端到端测试：
覆盖 ui_server 全套 API、基线截图配对、路径穿越拦截、POST /api/run 后台触发与 409 并发锁、
以及 Playwright 真实打开控制台验证渲染与 0 条 JS 报错。
"""
from __future__ import annotations

import http.client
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
from unittest.mock import patch

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verifyofficer.config import load_config  # noqa: E402
from verifyofficer.runner import launch_browser, run_config  # noqa: E402
from verifyofficer.ui_server import create_ui_server  # noqa: E402

DEMO_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>UI 控制台被测页</title></head>
<body>
  <h1>控制台被测应用</h1>
  <button onclick="document.getElementById('out').textContent='已点击操作'">执行操作</button>
  <div id="out">待操作</div>
</body>
</html>
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_req(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers: dict[str, str] = {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


class TestBatch5UI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                body = DEMO_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.app_port = _free_port()
        cls.app_httpd = socketserver.TCPServer(("127.0.0.1", cls.app_port), _Handler)
        cls.app_thread = threading.Thread(target=cls.app_httpd.serve_forever, daemon=True)
        cls.app_thread.start()
        cls.app_url = f"http://127.0.0.1:{cls.app_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.app_httpd.shutdown()
        cls.app_httpd.server_close()

    def test_01_ui_server_apis_security_concurrency_and_browser_render(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "runs"
            cfg_pass = td_path / "verify.yaml"
            cfg_pass.write_text(
                f"""project: UI控制台测试项目
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.app_url}
  dir: .
browser:
  width: 640
  height: 480
  step_delay_ms: 80
  action_timeout: 2
checks:
  - id: smoke-home
    title: 首页可见性
    tags: [smoke]
    steps:
      - action: goto
      - action: expect_text
        text: 控制台被测应用
  - id: click-action
    title: 点击执行操作
    steps:
      - action: goto
      - action: click
        text: 执行操作
      - action: expect_text
        text: 已点击操作
""",
                encoding="utf-8",
            )

            # 1) 先跑一次全量通过基线
            base_out = run_config(load_config(cfg_pass), log=lambda _: None)
            self.assertEqual(base_out.verdict, "passed")

            # 2) 再跑一次制造回归失败（确保生成 fix-prompt.md 与基线截图配对）
            cfg_fail = td_path / "verify-fail.yaml"
            cfg_fail.write_text(
                cfg_pass.read_text(encoding="utf-8").replace("text: 已点击操作", "text: 坏掉的回显"),
                encoding="utf-8",
            )
            fail_out = run_config(load_config(cfg_fail), log=lambda _: None)
            self.assertEqual(fail_out.verdict, "failed")
            self.assertEqual(fail_out.regressed_ids, ["click-action"])

            # 3) 启动 ui_server 到随机本地端口
            httpd, ui_port = create_ui_server(cfg_pass, port=0)
            ui_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            ui_thread.start()
            try:
                # 3.1 GET /
                code, headers, body = _http_req(ui_port, "GET", "/")
                self.assertEqual(code, 200)
                self.assertIn("text/html", headers.get("Content-Type", ""))
                self.assertIn("验收官控制台", body.decode("utf-8"))

                # 3.2 GET /api/overview
                code, _, body = _http_req(ui_port, "GET", "/api/overview")
                self.assertEqual(code, 200)
                ov = json.loads(body.decode("utf-8"))
                self.assertEqual(ov["project"], "UI控制台测试项目")
                self.assertTrue(ov["has_smoke"])
                self.assertEqual(len(ov["runs"]), 2)
                self.assertEqual(ov["runs"][0]["id"], fail_out.run_dir.name)
                self.assertEqual(ov["runs"][0]["regressed_count"], 1)

                # 3.3 GET /api/runs/<id>（含基线截图配对）
                fail_id = fail_out.run_dir.name
                code, _, body = _http_req(ui_port, "GET", f"/api/runs/{fail_id}")
                self.assertEqual(code, 200)
                detail = json.loads(body.decode("utf-8"))
                self.assertEqual(detail["baseline_run_id"], base_out.run_dir.name)
                chk_map = {c["id"]: c for c in detail["checks"]}
                self.assertTrue(chk_map["click-action"]["regressed"])
                self.assertIsNotNone(chk_map["click-action"]["baseline_shot_url"])
                self.assertIsNotNone(chk_map["click-action"]["current_shot_url"])

                # 3.4 读取基线截图、本次截图、fix-prompt.md、report.html
                for asset_url in (
                    chk_map["click-action"]["baseline_shot_url"],
                    chk_map["click-action"]["current_shot_url"],
                    f"/api/runs/{fail_id}/fix-prompt",
                    f"/api/runs/{fail_id}/report.html",
                ):
                    acode, _, abody = _http_req(ui_port, "GET", asset_url)
                    self.assertEqual(acode, 200, asset_url)
                    self.assertTrue(len(abody) > 50, asset_url)

                # 3.5 路径穿越攻击拦截（必须返回 400 或 404，严禁返回 200）
                for bad_path in (
                    "/api/runs/..%2F..%2Fetc/passwd",
                    f"/api/runs/{fail_id}/shots/..%2Freport.json",
                    f"/api/runs/{fail_id}/shots/..%5Creport.json",
                    "/api/runs/../verify.yaml",
                    f"/api/runs/{fail_id}/shots/nonexistent.jpg",
                ):
                    bcode, _, _ = _http_req(ui_port, "GET", bad_path)
                    self.assertIn(bcode, (400, 404), f"路径穿越未拦截：{bad_path} -> {bcode}")

                # 3.6 Playwright 打开控制台首页：断言渲染正常、并排对比可见且 0 条 JS 报错
                with sync_playwright() as p:
                    browser, _, _ = launch_browser(p, headed=False)
                    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                    page = ctx.new_page()
                    js_errors: list[str] = []
                    page.on("console", lambda m: js_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda err: js_errors.append(str(err)))
                    page.goto(f"http://127.0.0.1:{ui_port}/", wait_until="networkidle")
                    page.wait_for_selector(".run-item", timeout=5000)
                    page.wait_for_selector(".compare-grid", timeout=5000)
                    body_text = page.locator("body").inner_text()
                    self.assertIn("UI控制台测试项目", body_text)
                    self.assertIn("新增回归 1 项", body_text)
                    self.assertIn("上次通过（基线）", body_text)
                    self.assertEqual(js_errors, [], f"控制台存在 JS 报错：{js_errors}")
                    # 点击截图验证 Lightbox 弹出
                    page.locator("img.vo-zoomable").first.click()
                    self.assertFalse(page.locator("#vo-lightbox").is_hidden())
                    page.keyboard.press("Escape")
                    self.assertTrue(page.locator("#vo-lightbox").is_hidden())
                    ctx.close()
                    browser.close()

                # 3.7 POST /api/run 并发锁验证（模拟运行中时第二次触发返回 409）
                gate = threading.Event()

                def slow_run_config(cfg, log=print, **kwargs):
                    log("模拟运行中...")
                    gate.wait(timeout=5)
                    return run_config(cfg, log=log, **kwargs)

                with patch("verifyofficer.ui_server.run_config", side_effect=slow_run_config):
                    c1, _, b1 = _http_req(ui_port, "POST", "/api/run", {"mode": "smoke", "headed": False})
                    self.assertEqual(c1, 202, b1.decode("utf-8", errors="replace"))
                    # 立即并发第二次触发，必须返回 409 Conflict
                    c2, _, b2 = _http_req(ui_port, "POST", "/api/run", {"mode": "all", "headed": False})
                    self.assertEqual(c2, 409, b2.decode("utf-8", errors="replace"))
                    gate.set()

                    # 轮询 /api/job 直至完成
                    deadline = time.time() + 20.0
                    job_data = {}
                    while time.time() < deadline:
                        jc, _, jb = _http_req(ui_port, "GET", "/api/job")
                        self.assertEqual(jc, 200)
                        job_data = json.loads(jb.decode("utf-8"))
                        if job_data.get("status") != "running":
                            break
                        time.sleep(0.2)
                    self.assertEqual(job_data.get("status"), "done", job_data)
                    self.assertEqual(job_data.get("verdict"), "passed")
                    self.assertTrue(bool(job_data.get("finished_run_id")))

                # 验证新生成的运行记录已出现在 /api/overview
                _, _, ov_after_body = _http_req(ui_port, "GET", "/api/overview")
                ov_after = json.loads(ov_after_body.decode("utf-8"))
                self.assertEqual(len(ov_after["runs"]), 3)
                self.assertEqual(ov_after["runs"][0]["id"], job_data["finished_run_id"])
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
