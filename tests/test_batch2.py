# -*- coding: utf-8 -*-
"""v0.2 Batch 2 单元测试：
覆盖 inspect（普通网页与 Flutter 语义树）、基线对比与回归告警（自动基线/手动基线/无基线/--no-baseline/
fix-prompt.md 置顶回归告警/HTML 回归徽章）、以及 MCP 三个纯 Python 工具函数与缺失依赖降级提示。
"""
from __future__ import annotations

import http.server
import json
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
from verifyofficer.config import load_config  # noqa: E402
from verifyofficer.engine import CheckResult  # noqa: E402
from verifyofficer.inspect import format_inspect_markdown, inspect_page  # noqa: E402
from verifyofficer.mcp_server import (  # noqa: E402
    run_mcp_server,
    verify_doctor,
    verify_inspect,
    verify_run,
)
from verifyofficer.runner import compare_with_baseline, run_config  # noqa: E402

INSPECT_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>Batch 2 探测测试页</title>
<style>
  body { font-family: sans-serif; margin: 16px; }
  .spacer { height: 1400px; }
</style>
</head>
<body>
  <h1>工作台首页</h1>
  <p>欢迎回来，今日待办 3 项</p>
  <input type="text" placeholder="搜索任务关键词" aria-label="任务搜索框">
  <button>新建任务</button>
  <button>操作</button>
  <button>操作</button>
  <div class="spacer"></div>
  <button>页脚隐藏按钮</button>
</body>
</html>
"""

INSPECT_FLUTTER_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>Flutter Inspect Mock</title></head>
<body>
  <flutter-view></flutter-view>
  <flt-semantics-placeholder onclick="initSem()"></flt-semantics-placeholder>
  <flt-semantics-host id="sem-host"></flt-semantics-host>
  <script>
    function initSem() {
      var h = document.getElementById('sem-host');
      if (h.children.length) return;
      var items = [
        { role: 'button', label: '开始练习', top: 40 },
        { role: 'tab', label: '生词库', top: 120 },
        { role: 'button', label: '开始练习', top: 200 },
        { role: 'textbox', label: '输入单词搜索', top: 280 }
      ];
      items.forEach(function (it) {
        var el = document.createElement('flt-semantics');
        el.setAttribute('role', it.role);
        el.setAttribute('aria-label', it.label);
        el.setAttribute('flt-tappable', '');
        el.style.cssText = 'position:fixed;left:20px;top:' + it.top + 'px;width:180px;height:40px;display:block;';
        h.appendChild(el);
      });
    }
  </script>
</body>
</html>
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Batch2Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/flutter":
            body = INSPECT_FLUTTER_HTML.encode("utf-8")
        else:
            body = INSPECT_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestBatch2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.httpd = socketserver.TCPServer(("127.0.0.1", cls.port), _Batch2Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}/"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_01_inspect_html_and_cli_options(self):
        """验证 inspect 探测普通网页（元素、placeholder、aria-label、in_viewport、nth 及 --json/--out）。"""
        data = inspect_page(url=self.base_url, width=430, height=700)
        self.assertEqual(data["mode"], "html")
        self.assertEqual(data["viewport"], {"width": 430, "height": 700})
        self.assertTrue(any("工作台首页" in t for t in data["visible_text"]))

        elems = data["elements"]
        inputs = [e for e in elems if e["editable"]]
        self.assertEqual(len(inputs), 1)
        self.assertEqual(inputs[0]["placeholder"], "搜索任务关键词")
        self.assertEqual(inputs[0]["aria_label"], "任务搜索框")

        dups = [e for e in elems if e["text"] == "操作"]
        self.assertEqual(len(dups), 2)
        self.assertEqual([d["nth"] for d in dups], [1, 2])
        self.assertEqual([d["same_text_count"] for d in dups], [2, 2])

        footer_btn = next(e for e in elems if e["text"] == "页脚隐藏按钮")
        self.assertFalse(footer_btn["in_viewport"])

        md = format_inspect_markdown(data)
        self.assertIn("nth=2", md)
        self.assertIn("placeholder=搜索任务关键词", md)

        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "inspect.json"
            rc = cli_main([
                "inspect", "--url", self.base_url,
                "--width", "430", "--height", "700",
                "--json", "--out", str(out_file),
            ])
            self.assertEqual(rc, 0)
            loaded = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(loaded["mode"], "html")
            self.assertEqual(len(loaded["elements"]), len(elems))

    def test_02_inspect_flutter_mode(self):
        """验证 inspect 探测 Flutter Web 语义树并识别同名元素与输入框。"""
        data = inspect_page(url=f"{self.base_url}flutter", width=430, height=700)
        self.assertEqual(data["mode"], "flutter")
        elems = data["elements"]
        texts = [e["text"] for e in elems]
        self.assertIn("生词库", texts)
        self.assertIn("输入单词搜索", texts)
        dups = [e for e in elems if e["text"] == "开始练习"]
        self.assertEqual(len(dups), 2)
        self.assertEqual([d["nth"] for d in dups], [1, 2])
        box = next(e for e in elems if e["text"] == "输入单词搜索")
        self.assertTrue(box["editable"])

    def test_03_compare_with_baseline_classification(self):
        """验证基线对比 5 类归类（regressed/fixed/still_failing/unchanged_pass/new）。"""
        baseline_data = {
            "started_at": "2026-12-29 10:00:00",
            "verdict": "failed",
            "checks": [
                {"id": "c-pass-to-fail", "status": "passed"},
                {"id": "c-fail-to-pass", "status": "failed"},
                {"id": "c-still-fail", "status": "failed"},
                {"id": "c-still-pass", "status": "passed"},
            ],
        }
        results = [
            CheckResult(id="c-pass-to-fail", title="A", status="failed"),
            CheckResult(id="c-fail-to-pass", title="B", status="passed"),
            CheckResult(id="c-still-fail", title="C", status="failed"),
            CheckResult(id="c-still-pass", title="D", status="passed"),
            CheckResult(id="c-new", title="E", status="passed"),
        ]
        diff = compare_with_baseline(results, Path("baseline/report.json"), baseline_data)
        self.assertEqual(diff["regressed"], ["c-pass-to-fail"])
        self.assertEqual(diff["fixed"], ["c-fail-to-pass"])
        self.assertEqual(diff["still_failing"], ["c-still-fail"])
        self.assertEqual(diff["unchanged_pass"], ["c-still-pass"])
        self.assertEqual(diff["new"], ["c-new"])

    def test_04_baseline_regression_e2e_and_mcp_tools(self):
        """端到端验证：无基线跳过 -> 自动命中上次通过基线 -> 回归项在 HTML/fix-prompt 置顶告警 -> MCP 三工具函数。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "runs"
            cfg_pass = td_path / "verify-pass.yaml"
            cfg_pass.write_text(
                f"""project: 基线与MCP自测
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 430
  height: 700
  action_timeout: 2
checks:
  - id: home-title
    title: 首页标题可见
    steps:
      - action: goto
      - action: expect_text
        text: 工作台首页
  - id: new-task-btn
    title: 新建任务按钮可见
    steps:
      - action: goto
      - action: expect_text
        text: 新建任务
""",
                encoding="utf-8",
            )

            # 1) 首次运行：无历史基线，静默跳过，不报错
            out1 = run_config(load_config(cfg_pass), log=lambda _: None)
            self.assertEqual(out1.verdict, "passed")
            self.assertIsNone(out1.baseline)
            self.assertEqual(out1.regressed_ids, [])

            # 2) 第二次运行（制造一个普通新失败 + 一个回归失败，且普通新失败写在前面以验证置顶排序）
            cfg_regress = td_path / "verify-regress.yaml"
            cfg_regress.write_text(
                f"""project: 基线与MCP自测
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 430
  height: 700
  action_timeout: 1
checks:
  - id: brand-new-fail
    title: 新增验收点未通过
    steps:
      - action: goto
      - action: expect_text
        text: 不存在的新文案
  - id: home-title
    title: 首页标题可见
    steps:
      - action: goto
      - action: expect_text
        text: 工作台首页
  - id: new-task-btn
    title: 新建任务按钮可见
    steps:
      - action: goto
      - action: expect_text
        text: 被改坏的按钮文案
""",
                encoding="utf-8",
            )

            out2 = run_config(load_config(cfg_regress), log=lambda _: None)
            self.assertEqual(out2.verdict, "failed")
            self.assertIsNotNone(out2.baseline)
            self.assertEqual(out2.baseline["path"], str(out1.report_json.resolve()))
            self.assertEqual(out2.regressed_ids, ["new-task-btn"])
            self.assertEqual(out2.baseline["unchanged_pass"], ["home-title"])
            self.assertEqual(out2.baseline["new"], ["brand-new-fail"])

            # 验证 report.json / report.html / fix-prompt.md
            rj = json.loads(out2.report_json.read_text(encoding="utf-8"))
            self.assertEqual(rj["baseline"]["regressed"], ["new-task-btn"])

            html_text = out2.report_html.read_text(encoding="utf-8")
            self.assertIn("新增回归 1 项", html_text)
            self.assertIn('<span class="badge regress">回归</span>', html_text)

            prompt_text = out2.fix_prompt.read_text(encoding="utf-8")
            self.assertIn("该项在基线中原本通过，本次改动引入了回归，请优先排查", prompt_text)
            # 确认回归项 new-task-btn 排在非回归失败项 brand-new-fail 之前
            pos_regress = prompt_text.index("new-task-btn")
            pos_new_fail = prompt_text.index("brand-new-fail")
            self.assertLess(pos_regress, pos_new_fail)

            # 3) --no-baseline 关闭基线对比
            out_no_base = run_config(load_config(cfg_pass), log=lambda _: None, no_baseline=True)
            self.assertIsNone(out_no_base.baseline)

            # 4) 无效 --baseline 路径报错退出码 2
            rc_bad_base = cli_main([
                "run", "-c", str(cfg_pass),
                "--baseline", str(td_path / "does-not-exist.json"),
            ])
            self.assertEqual(rc_bad_base, 2)

            # 5) MCP 纯 Python 工具函数调用测试
            doc_res = verify_doctor(config_path=str(cfg_pass))
            self.assertTrue(doc_res["ok"])
            self.assertTrue(doc_res["browser"]["ok"])
            self.assertEqual(doc_res["config"]["checks_count"], 2)

            ins_res = verify_inspect(url=self.base_url)
            self.assertEqual(ins_res["mode"], "html")
            self.assertTrue(len(ins_res["elements"]) >= 4)

            run_res = verify_run(
                config_path=str(cfg_regress),
                baseline=str(out1.report_json),
            )
            self.assertEqual(run_res["verdict"], "failed")
            self.assertEqual(run_res["passed"], 1)
            self.assertEqual(run_res["failed"], 2)
            self.assertEqual(run_res["total"], 3)
            self.assertEqual(run_res["regressed_ids"], ["new-task-btn"])
            self.assertEqual(run_res["failures"][0]["id"], "new-task-btn")
            self.assertTrue(run_res["failures"][0]["regressed"])
            self.assertTrue(Path(run_res["failures"][0]["shot_abs"]).is_file())
            self.assertTrue(Path(run_res["report_html"]).is_file())
            self.assertTrue(Path(run_res["fix_prompt"]).is_file())
            self.assertIn("回归告警", run_res["fix_prompt_text"])

            # 6) verify_run failed_only 在上次全通过时返回 skipped
            run_pass_res = verify_run(config_path=str(cfg_pass))
            self.assertEqual(run_pass_res["verdict"], "passed")
            skip_res = verify_run(config_path=str(cfg_pass), failed_only=True)
            self.assertEqual(skip_res["verdict"], "skipped")

    def test_05_mcp_missing_dependency_exits_2(self):
        """验证未安装可选依赖 mcp 时，mcp 子命令打印安装提示并以退出码 2 退出。"""
        with patch.dict(
            sys.modules,
            {
                "mcp": None,
                "mcp.server": None,
                "mcp.server.fastmcp": None,
                "mcp.server.mcpserver": None,
            },
        ):
            rc = run_mcp_server()
            self.assertEqual(rc, 2)

    def test_06_baseline_skips_partial_runs(self):
        """验证：全量通过 -> --only 局部通过 -> 全量某条失败，必须命中最初全量基线并标为 regressed。"""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "runs"
            cfg_ok = td_path / "verify-ok.yaml"
            cfg_ok.write_text(
                f"""project: Partial基线自测
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 430
  height: 700
  action_timeout: 2
checks:
  - id: home-title
    title: 首页标题可见
    steps:
      - action: goto
      - action: expect_text
        text: 工作台首页
  - id: new-task-btn
    title: 新建任务按钮可见
    steps:
      - action: goto
      - action: expect_text
        text: 新建任务
""",
                encoding="utf-8",
            )

            # 1) 全量通过：partial 应为 False
            full_ok = run_config(load_config(cfg_ok), log=lambda _: None)
            self.assertEqual(full_ok.verdict, "passed")
            full_json = json.loads(full_ok.report_json.read_text(encoding="utf-8"))
            self.assertIs(full_json["partial"], False)

            # 2) --only 局部通过（仅跑 home-title）：partial 应为 True
            partial_ok = run_config(load_config(cfg_ok), log=lambda _: None, only_ids=["home-title"])
            self.assertEqual(partial_ok.verdict, "passed")
            partial_json = json.loads(partial_ok.report_json.read_text(encoding="utf-8"))
            self.assertIs(partial_json["partial"], True)

            # 3) 全量运行且 new-task-btn 失败：必须跳过局部运行，命中 full_ok 并标为 regressed
            cfg_fail = td_path / "verify-fail.yaml"
            cfg_fail.write_text(
                f"""project: Partial基线自测
project_dir: {td_path.as_posix()}
out_dir: {out_dir.as_posix()}
serve:
  url: {self.base_url}
  dir: .
browser:
  width: 430
  height: 700
  action_timeout: 1
checks:
  - id: home-title
    title: 首页标题可见
    steps:
      - action: goto
      - action: expect_text
        text: 工作台首页
  - id: new-task-btn
    title: 新建任务按钮可见
    steps:
      - action: goto
      - action: expect_text
        text: 已经不存在的文案
""",
                encoding="utf-8",
            )
            full_fail = run_config(load_config(cfg_fail), log=lambda _: None)
            self.assertEqual(full_fail.verdict, "failed")
            self.assertIsNotNone(full_fail.baseline)
            self.assertEqual(full_fail.baseline["path"], str(full_ok.report_json.resolve()))
            self.assertEqual(full_fail.regressed_ids, ["new-task-btn"])
            self.assertEqual(full_fail.baseline["unchanged_pass"], ["home-title"])

            # 4) 兼容无 partial 字段的旧历史报告：优先跳过局部旧报告、命中覆盖全量数的旧报告
            legacy_out = td_path / "legacy-runs"
            d_full = legacy_out / "20261229-100000"
            d_part = legacy_out / "20261229-100500"
            d_full.mkdir(parents=True)
            d_part.mkdir(parents=True)
            (d_full / "report.json").write_text(
                json.dumps({
                    "verdict": "passed",
                    "started_at": "2026-12-29 10:00:00",
                    "checks": [
                        {"id": "home-title", "status": "passed"},
                        {"id": "new-task-btn", "status": "passed"},
                    ],
                }),
                encoding="utf-8",
            )
            (d_part / "report.json").write_text(
                json.dumps({
                    "verdict": "passed",
                    "started_at": "2026-12-29 10:05:00",
                    "checks": [
                        {"id": "home-title", "status": "passed"},
                    ],
                }),
                encoding="utf-8",
            )
            from verifyofficer.runner import find_latest_passed_baseline
            bp, _ = find_latest_passed_baseline(legacy_out, expected_total=2)
            self.assertEqual(bp, (d_full / "report.json").resolve())


if __name__ == "__main__":
    unittest.main(verbosity=2)
