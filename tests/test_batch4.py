# -*- coding: utf-8 -*-
"""v0.3 Batch 2 单元测试与端到端测试：
覆盖失败现场可交互元素快照（≤25 个、写入 report.json / fix-prompt.md / MCP verify_run）、
tags / --tag 分组过滤与 partial 基线防污染、以及 auth 登录态复用（Cookie + localStorage、
单次登录多条复用、use_auth: false 隔离、auth 失败中止留证）。
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verifyofficer.cli import main as cli_main  # noqa: E402
from verifyofficer.config import ConfigError, load_config  # noqa: E402
from verifyofficer.mcp_server import verify_run  # noqa: E402
from verifyofficer.runner import run_config  # noqa: E402


def _build_many_buttons_html() -> str:
    btns = "\n".join(f'  <button>按钮{i}</button>' for i in range(1, 31))
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>元素快照页</title></head>
<body>
  <h1>控制台页面</h1>
  <input type="text" placeholder="搜索项目">
{btns}
</body>
</html>
"""


AUTH_LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>登录页</title></head>
<body>
  <h1>账号登录</h1>
  <input id="acc" type="text" placeholder="账号">
  <input id="pwd" type="password" placeholder="密码">
  <button onclick="submitLogin()">确认登录</button>
  <div id="msg"></div>
  <script>
    async function submitLogin() {
      const acc = document.getElementById('acc').value;
      const pwd = document.getElementById('pwd').value;
      const resp = await fetch('/api/login?acc=' + encodeURIComponent(acc) + '&pwd=' + encodeURIComponent(pwd));
      if (resp.ok) {
        localStorage.setItem('vo_user', acc);
        window.location.href = '/profile';
      } else {
        document.getElementById('msg').textContent = '登录失败：密码错误';
      }
    }
  </script>
</body>
</html>
"""

AUTH_PROTECTED_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>受保护页面</title></head>
<body>
  <h1 id="page-title">PAGE_TITLE</h1>
  <div id="auth-state">检测中...</div>
  <script>
    const hasCookie = document.cookie.indexOf('vo_sid=valid-session') !== -1;
    const lsUser = localStorage.getItem('vo_user') || '';
    if (hasCookie && lsUser) {
      document.getElementById('auth-state').textContent = '已登录：' + lsUser;
    } else {
      document.getElementById('auth-state').textContent = '未登录访客';
    }
  </script>
</body>
</html>
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestBatch4(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.login_hits = 0
        many_html = _build_many_buttons_html()

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                if self.path == "/many":
                    body = many_html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/login" or self.path == "/":
                    body = AUTH_LOGIN_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/api/login"):
                    cls.login_hits += 1
                    if "acc=alice" in self.path and "pwd=okpass" in self.path:
                        body = b'{"ok":true}'
                        self.send_response(200)
                        self.send_header("Set-Cookie", "vo_sid=valid-session; Path=/")
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        body = b'{"ok":false}'
                        self.send_response(401)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                elif self.path == "/profile":
                    body = AUTH_PROTECTED_HTML.replace("PAGE_TITLE", "个人中心").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/settings":
                    body = AUTH_PROTECTED_HTML.replace("PAGE_TITLE", "账号设置").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        cls.port = _free_port()
        cls.httpd = socketserver.TCPServer(("127.0.0.1", cls.port), _Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}/"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_01_failure_interactive_elements_snapshot(self):
        """验证失败现场自动采集最多 25 个可交互元素，写入 report.json、fix-prompt.md 与 MCP verify_run。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "verify.yaml"
            cfg_path.write_text(
                f"""project: 失败快照测试
project_dir: {td_path.as_posix()}
out_dir: {(td_path / 'runs').as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 600
  height: 700
  action_timeout: 1
checks:
  - id: missing-btn
    title: 点击不存在按钮触发快照
    steps:
      - action: goto
        url: /many
      - action: click
        text: 不存在的提交按钮
""",
                encoding="utf-8",
            )

            mcp_res = verify_run(config_path=str(cfg_path))
            self.assertEqual(mcp_res["verdict"], "failed")
            self.assertEqual(len(mcp_res["failures"]), 1)

            fail_entry = mcp_res["failures"][0]
            elems = fail_entry["interactive_elements"]
            self.assertTrue(len(elems) > 0)
            self.assertLessEqual(len(elems), 25)
            self.assertTrue(any(e["text"] == "搜索项目" for e in elems))
            self.assertTrue(any(e["text"] == "按钮1" for e in elems))
            for e in elems:
                self.assertIn("text", e)
                self.assertIn("in_viewport", e)
                self.assertTrue("role" in e and "tag" in e)

            # 校验 report.json 与 fix-prompt.md
            rj = json.loads(Path(mcp_res["report_json"]).read_text(encoding="utf-8"))
            json_elems = rj["checks"][0]["failure"]["interactive_elements"]
            self.assertEqual(len(json_elems), len(elems))

            prompt_text = Path(mcp_res["fix_prompt"]).read_text(encoding="utf-8")
            self.assertIn("当前页面可交互元素（供对照", prompt_text)
            self.assertIn("搜索项目", prompt_text)
            self.assertIn("按钮1", prompt_text)

    def test_02_tags_filtering_partial_baseline_and_mcp(self):
        """验证 tags / --tag 过滤、无匹配报错、MCP tags 参数及 --tag 记为 partial: true 不污染基线。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "runs"
            cfg_path = td_path / "verify.yaml"
            cfg_path.write_text(
                f"""project: Tags分组测试
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 600
  height: 700
  action_timeout: 2
checks:
  - id: c-smoke
    title: 冒烟检查
    tags: [smoke]
    steps:
      - action: goto
        url: /many
      - action: expect_text
        text: 控制台页面
  - id: c-auth
    title: 登录页检查
    tags: [auth, core]
    steps:
      - action: goto
        url: /login
      - action: expect_text
        text: 账号登录
  - id: c-core
    title: 核心页面检查
    tags: [core]
    steps:
      - action: goto
        url: /profile
      - action: expect_text
        text: 个人中心
""",
                encoding="utf-8",
            )

            # 1) 全量运行（partial == False）
            full_out = run_config(load_config(cfg_path), log=lambda _: None)
            self.assertEqual(full_out.verdict, "passed")
            self.assertEqual(full_out.total, 3)

            # 2) CLI --tag smoke 仅跑 1 条且 partial == True
            rc_smoke = cli_main(["run", "-c", str(cfg_path), "--tag", "smoke"])
            self.assertEqual(rc_smoke, 0)
            run_dirs = sorted(out_dir.iterdir(), key=lambda p: p.stat().st_mtime_ns)
            smoke_json = json.loads((run_dirs[-1] / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(smoke_json["total"], 1)
            self.assertEqual(smoke_json["checks"][0]["id"], "c-smoke")
            self.assertIs(smoke_json["partial"], True)

            # 3) CLI --tag smoke,auth 命中任意一个标签（共 2 条）
            rc_union = cli_main(["run", "-c", str(cfg_path), "--tag", "smoke,auth"])
            self.assertEqual(rc_union, 0)
            run_dirs = sorted(out_dir.iterdir(), key=lambda p: p.stat().st_mtime_ns)
            union_json = json.loads((run_dirs[-1] / "report.json").read_text(encoding="utf-8"))
            self.assertEqual([c["id"] for c in union_json["checks"]], ["c-smoke", "c-auth"])

            # 4) 无匹配标签 / 与 --only 互斥均返回退出码 2
            self.assertEqual(cli_main(["run", "-c", str(cfg_path), "--tag", "nonexistent"]), 2)
            self.assertEqual(
                cli_main(["run", "-c", str(cfg_path), "--tag", "smoke", "--only", "c-smoke"]), 2
            )

            # 5) MCP verify_run(tags=["auth"]) 只跑 c-auth
            mcp_tag = verify_run(config_path=str(cfg_path), tags=["auth"])
            self.assertEqual(mcp_tag["verdict"], "passed")
            self.assertEqual(mcp_tag["total"], 1)

            # 6) 随后全量中 c-core 失败：必须跳过 --tag 局部记录，命中最初全量基线并标为 regressed
            cfg_fail = td_path / "verify-fail.yaml"
            cfg_fail.write_text(
                cfg_path.read_text(encoding="utf-8").replace("text: 个人中心", "text: 坏掉的标题"),
                encoding="utf-8",
            )
            reg_out = run_config(load_config(cfg_fail), log=lambda _: None)
            self.assertEqual(reg_out.verdict, "failed")
            self.assertIsNotNone(reg_out.baseline)
            self.assertEqual(reg_out.baseline["path"], str(full_out.report_json.resolve()))
            self.assertEqual(reg_out.regressed_ids, ["c-core"])

    def test_03_auth_reuse_isolation_and_failure_abort(self):
        """验证 auth 单次登录复用 Cookie + localStorage、use_auth: false 隔离与 auth 失败中止留证。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1) 配置校验：use_auth: true 但未配置 auth 段直接报 ConfigError
            cfg_no_auth = td_path / "no-auth.yaml"
            cfg_no_auth.write_text(
                f"""project: MissingAuth
project_dir: {td_path.as_posix()}
serve:
  url: {self.base_url}
  dir: .
checks:
  - id: need-auth
    title: 需要登录态
    use_auth: true
    steps:
      - action: goto
        url: /profile
""",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError) as ctx:
                load_config(cfg_no_auth)
            self.assertIn("auth", str(ctx.exception))

            # 2) 正常登录态复用（macros + ${ENV}）：2 条 use_auth: true 仅触发 1 次登录，1 条 use_auth: false 保持访客隔离
            cfg_auth = td_path / "verify-auth.yaml"
            cfg_auth.write_text(
                f"""project: 登录态复用测试
project_dir: {td_path.as_posix()}
out_dir: {(td_path / 'runs').as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 600
  height: 700
  step_delay_ms: 100
  action_timeout: 3
macros:
  fill_credentials:
    - action: fill
      text: 账号
      value: "${{VO_AUTH_USER:-alice}}"
    - action: fill
      text: 密码
      value: "${{VO_AUTH_PASS}}"
auth:
  steps:
    - action: goto
      url: /login
    - use: fill_credentials
    - action: click
      text: 确认登录
    - action: expect_url
      contains: /profile
    - action: expect_text
      text: 已登录：alice
checks:
  - id: profile-logged-in
    title: 复用登录态访问个人中心
    use_auth: true
    steps:
      - action: goto
        url: /profile
      - action: expect_text
        text: 个人中心
      - action: expect_text
        text: 已登录：alice

  - id: settings-logged-in
    title: 复用登录态访问账号设置
    use_auth: true
    steps:
      - action: goto
        url: /settings
      - action: expect_text
        text: 账号设置
      - action: expect_text
        text: 已登录：alice

  - id: guest-isolated
    title: use_auth=false 保持干净未登录隔离
    use_auth: false
    steps:
      - action: goto
        url: /profile
      - action: expect_text
        text: 未登录访客
""",
                encoding="utf-8",
            )

            before_hits = TestBatch4.login_hits
            with patch.dict(os.environ, {"VO_AUTH_PASS": "okpass"}, clear=False):
                outcome = run_config(load_config(cfg_auth), log=lambda _: None)

            self.assertEqual(outcome.verdict, "passed")
            self.assertEqual(outcome.passed, 3)
            self.assertEqual(outcome.total, 3)
            self.assertTrue((outcome.run_dir / "auth_state.json").is_file())
            # 两条 use_auth: true 共计只触发了 1 次 /api/login
            self.assertEqual(TestBatch4.login_hits - before_hits, 1)

            # 3) auth 登录失败时直接中止后续验收，并输出失败原因、截图与 fix-prompt.md
            with patch.dict(os.environ, {"VO_AUTH_PASS": "wrongpass"}, clear=False):
                fail_out = run_config(load_config(cfg_auth), log=lambda _: None, no_baseline=True)

            self.assertEqual(fail_out.verdict, "failed")
            self.assertEqual(len(fail_out.results), 1)
            self.assertEqual(fail_out.results[0].id, "auth-setup")
            self.assertTrue(
                (fail_out.run_dir / fail_out.results[0].failure["shot"]).is_file()
            )
            self.assertIsNotNone(fail_out.fix_prompt)
            prompt_text = fail_out.fix_prompt.read_text(encoding="utf-8")
            self.assertIn("前置登录", prompt_text)
            self.assertNotIn("--only auth-setup", prompt_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
