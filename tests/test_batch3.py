# -*- coding: utf-8 -*-
"""v0.3 Batch 1 单元测试与端到端测试：
覆盖 partial 局部基线过滤、${VAR}/${VAR:-default} 环境变量替换与缺失报错、
macros 展开/嵌套/循环引用检测、expect_url（通过与超时失败）、upload 真实文件上传、
以及 init 一键初始化（多项目类型探测、--url、防覆盖与 --force）。
"""
from __future__ import annotations

import http.server
import io
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verifyofficer.cli import main as cli_main  # noqa: E402
from verifyofficer.config import ConfigError, load_config  # noqa: E402
from verifyofficer.init_cmd import init_project  # noqa: E402
from verifyofficer.runner import run_config  # noqa: E402

LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>登录页</title></head>
<body>
  <h1>系统登录</h1>
  <input id="u" type="text" placeholder="请输入账号">
  <input id="p" type="password" placeholder="请输入密码">
  <button onclick="doLogin()">登录</button>
  <div id="err"></div>
  <script>
    function doLogin() {
      var u = document.getElementById('u').value;
      var p = document.getElementById('p').value;
      if (u === 'alice' && p === 's3cr3t') {
        window.location.href = '/dashboard?user=' + encodeURIComponent(u);
      } else {
        document.getElementById('err').textContent = '账号或密码错误';
      }
    }
  </script>
</body>
</html>
"""

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>工作台</title></head>
<body>
  <h1>欢迎进入工作台</h1>
  <div>
    <input id="file1" type="file" onchange="document.getElementById('out1').textContent='已选文件1：' + (this.files[0] ? this.files[0].name : '')">
    <div id="out1">未选文件1</div>
  </div>
  <div>
    <input id="file2" type="file" style="display:none" onchange="document.getElementById('out2').textContent='已选文件2：' + (this.files[0] ? this.files[0].name : '')">
    <div id="out2">未选文件2</div>
  </div>
</body>
</html>
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Batch3Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/dashboard"):
            body = DASHBOARD_HTML.encode("utf-8")
        else:
            body = LOGIN_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestBatch3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.httpd = socketserver.TCPServer(("127.0.0.1", cls.port), _Batch3Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}/"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_01_env_substitution_and_missing_error(self):
        """验证 ${VAR}、${VAR:-default} 环境变量替换与未设置变量报错。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "verify.yaml"
            cfg_path.write_text(
                f"""# 注释里的 ${{IGNORED_COMMENT_VAR}} 不应触发报错
project: "${{VO_PROJ:-默认项目}}"
project_dir: .
serve:
  url: {self.base_url}
  dir: .
checks:
  - id: env-check
    title: 环境变量测试
    steps:
      - action: goto
      - action: fill
        text: 请输入账号
        value: "${{VO_TEST_USER}}"
      - action: fill
        text: 请输入密码
        value: "${{VO_TEST_PASS:-fallback-pass}}"
""",
                encoding="utf-8",
            )

            # 未设置 VO_TEST_USER 时，load_config 立即抛出清晰中文 ConfigError
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("VO_")}
            with patch.dict(os.environ, clean_env, clear=True):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(cfg_path)
                self.assertIn("VO_TEST_USER", str(ctx.exception))
                self.assertNotIn("IGNORED_COMMENT_VAR", str(ctx.exception))

            # 设置后正确展开（含默认值生效与环境变量覆盖）
            with patch.dict(
                os.environ,
                {"VO_TEST_USER": "alice", "VO_PROJ": "全栈系统"},
                clear=False,
            ):
                os.environ.pop("VO_TEST_PASS", None)
                cfg = load_config(cfg_path)
                self.assertEqual(cfg.project, "全栈系统")
                self.assertEqual(cfg.checks[0].steps[1]["value"], "alice")
                self.assertEqual(cfg.checks[0].steps[2]["value"], "fallback-pass")

    def test_02_macros_expand_nested_and_cycle_detection(self):
        """验证 macros 展开、多层嵌套展开、不存在宏报错与循环引用报错。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # 1) 多层嵌套正常展开
            cfg_ok = td_path / "macros-ok.yaml"
            cfg_ok.write_text(
                f"""project: Macro测试
project_dir: .
serve:
  url: {self.base_url}
  dir: .
macros:
  open_login:
    - action: goto
      url: /login
  do_login:
    - use: open_login
    - action: fill
      text: 请输入账号
      value: alice
    - action: fill
      text: 请输入密码
      value: s3cr3t
    - action: click
      text: 登录
checks:
  - id: nested
    title: 嵌套宏展开
    steps:
      - use: do_login
      - action: expect_url
        contains: /dashboard
""",
                encoding="utf-8",
            )
            cfg = load_config(cfg_ok)
            actions = [s["action"] for s in cfg.checks[0].steps]
            self.assertEqual(actions, ["goto", "fill", "fill", "click", "expect_url"])

            # 2) 引用不存在的宏
            cfg_missing = td_path / "macros-missing.yaml"
            cfg_missing.write_text(
                f"""project: MissingMacro
project_dir: .
serve:
  url: {self.base_url}
  dir: .
checks:
  - id: bad
    title: 不存在的宏
    steps:
      - use: not_defined_macro
""",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError) as ctx1:
                load_config(cfg_missing)
            self.assertIn("not_defined_macro", str(ctx1.exception))

            # 3) 循环引用检测
            cfg_cycle = td_path / "macros-cycle.yaml"
            cfg_cycle.write_text(
                f"""project: CycleMacro
project_dir: .
serve:
  url: {self.base_url}
  dir: .
macros:
  a:
    - use: b
  b:
    - use: a
checks:
  - id: cyc
    title: 循环宏
    steps:
      - use: a
""",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError) as ctx2:
                load_config(cfg_cycle)
            self.assertIn("循环引用", str(ctx2.exception))
            self.assertIn("a -> b -> a", str(ctx2.exception))

    def test_03_expect_url_upload_and_partial_baseline_e2e(self):
        """端到端验证 macros 登录 + expect_url（通过与超时失败）+ upload 真实上传 + partial 局部基线过滤。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "runs"
            fixture_dir = td_path / "fixtures"
            fixture_dir.mkdir()
            sample_file1 = fixture_dir / "avatar-demo.txt"
            sample_file2 = fixture_dir / "hidden-doc.txt"
            sample_file1.write_text("hello verify-officer 1", encoding="utf-8")
            sample_file2.write_text("hello verify-officer 2", encoding="utf-8")

            # 校验 upload 指定不存在文件时配置阶段直接报错
            cfg_bad_upload = td_path / "bad-upload.yaml"
            cfg_bad_upload.write_text(
                f"""project: BadUpload
project_dir: {td_path.as_posix()}
serve:
  url: {self.base_url}
  dir: .
checks:
  - id: up-bad
    title: 文件不存在
    steps:
      - action: goto
      - action: upload
        file: fixtures/no-such-file.txt
""",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError) as ctx_up:
                load_config(cfg_bad_upload)
            self.assertIn("不存在", str(ctx_up.exception))

            cfg_full = td_path / "verify-full.yaml"
            cfg_full.write_text(
                f"""project: 全栈能力自测
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 600
  height: 700
  step_delay_ms: 100
  action_timeout: 3
macros:
  login_as_alice:
    - action: goto
      url: /login
    - action: fill
      text: 请输入账号
      value: "${{VO_B3_USER:-alice}}"
    - action: fill
      text: 请输入密码
      value: "${{VO_B3_PASS}}"
    - action: click
      text: 登录
    - action: expect_url
      contains: /dashboard?user=alice
checks:
  - id: login-and-upload
    title: 登录跳转 + 上传普通与隐藏文件控件
    steps:
      - use: login_as_alice
      - action: expect_url
        equals: "{self.base_url}dashboard?user=alice"
      - action: expect_text
        text: 欢迎进入工作台
      - action: upload
        file: fixtures/avatar-demo.txt
      - action: expect_text
        text: 已选文件1：avatar-demo.txt
      - action: upload
        file: fixtures/hidden-doc.txt
        selector: input[type="file"]
        nth: 2
      - action: expect_text
        text: 已选文件2：hidden-doc.txt

  - id: login-page-ok
    title: 登录页 URL 精确校验
    steps:
      - action: goto
        url: /login
      - action: expect_url
        equals: "{self.base_url}login"
""",
                encoding="utf-8",
            )

            with patch.dict(os.environ, {"VO_B3_PASS": "s3cr3t"}, clear=False):
                # 1) 全量运行全部通过（partial == False）
                out_full = run_config(load_config(cfg_full), log=lambda _: None)
                self.assertEqual(out_full.verdict, "passed")
                self.assertEqual(out_full.passed, 2)
                r0 = out_full.results[0]
                upload_steps = [s for s in r0.steps if s.action == "upload"]
                self.assertEqual(len(upload_steps), 2)
                self.assertIn("avatar-demo.txt", upload_steps[0].detail)
                self.assertIn("hidden-doc.txt", upload_steps[1].detail)
                full_json = json.loads(out_full.report_json.read_text(encoding="utf-8"))
                self.assertIs(full_json["partial"], False)

                # 2) --only 局部运行通过（partial == True）
                out_partial = run_config(
                    load_config(cfg_full), log=lambda _: None, only_ids=["login-page-ok"]
                )
                self.assertEqual(out_partial.verdict, "passed")
                part_json = json.loads(out_partial.report_json.read_text(encoding="utf-8"))
                self.assertIs(part_json["partial"], True)

                # 3) 全量运行但 login-and-upload 的 expect_url 超时失败 -> 必须命中 out_full 且标为 regressed
                cfg_url_fail = td_path / "verify-url-fail.yaml"
                cfg_url_fail.write_text(
                    f"""project: 全栈能力自测
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 600
  height: 700
  action_timeout: 1
checks:
  - id: login-and-upload
    title: 期望跳转到不存在的 URL（验证 expect_url 超时失败与回归告警）
    steps:
      - action: goto
        url: /login
      - action: expect_url
        contains: /never-reached-route
        timeout: 0.5
  - id: login-page-ok
    title: 登录页 URL 精确校验
    steps:
      - action: goto
        url: /login
      - action: expect_url
        contains: /login
""",
                    encoding="utf-8",
                )
                out_reg = run_config(load_config(cfg_url_fail), log=lambda _: None)
                self.assertEqual(out_reg.verdict, "failed")
                self.assertIsNotNone(out_reg.baseline)
                self.assertEqual(out_reg.baseline["path"], str(out_full.report_json.resolve()))
                self.assertEqual(out_reg.regressed_ids, ["login-and-upload"])

                fail_info = out_reg.results[0].failure
                self.assertIsNotNone(fail_info)
                self.assertIn("/never-reached-route", fail_info["expected"])
                self.assertIn("/login", fail_info["actual"])

    def test_04_init_project_detection_and_force_guard(self):
        """验证 init 自动识别 Flutter / Frontend / Python / Generic、--url 填入、防覆盖与 --force。"""
        cases = [
            ("flutter", "pubspec.yaml", "name: demo\n", "dir: build/web"),
            ("frontend", "package.json", '{"scripts":{"dev":"vite"}}', "command: npm run dev"),
            ("python", "pyproject.toml", '[project]\nname="demo"\n', "Python Web"),
            ("generic", None, None, "dir: ."),
        ]
        for expected_type, marker_file, marker_content, expected_snippet in cases:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                if marker_file:
                    (td_path / marker_file).write_text(marker_content, encoding="utf-8")

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main([
                        "init", str(td_path), "--url", "http://127.0.0.1:9099/"
                    ])
                self.assertEqual(rc, 0)
                out_text = buf.getvalue()
                self.assertIn("doctor", out_text)
                self.assertIn("inspect", out_text)
                self.assertIn("verify_run", out_text)

                cfg_file = td_path / "verify.yaml"
                self.assertTrue(cfg_file.is_file())
                yaml_content = cfg_file.read_text(encoding="utf-8")
                self.assertIn(expected_snippet, yaml_content)
                self.assertIn("http://127.0.0.1:9099/", yaml_content)

                # 生成的 verify.yaml 必须能直接通过 load_config 校验
                loaded = load_config(cfg_file)
                self.assertEqual(loaded.serve.url, "http://127.0.0.1:9099/")

                # 已存在且未传 --force 时拒绝覆盖，退出码 2
                rc_dup = cli_main(["init", str(td_path)])
                self.assertEqual(rc_dup, 2)

                # 传入 --force 允许覆盖
                res = init_project(td_path, url="http://127.0.0.1:7777/", force=True)
                self.assertEqual(res.project_type, expected_type)
                self.assertIn("http://127.0.0.1:7777/", cfg_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
