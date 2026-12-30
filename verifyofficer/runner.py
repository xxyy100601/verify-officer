# -*- coding: utf-8 -*-
"""串联一次完整验收：起服务 → 开浏览器 → 逐条验收 → 写报告 → 收尾。"""
from __future__ import annotations

import importlib.metadata
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import sync_playwright

from . import __version__
from .config import Check, ConfigError, RunConfig, load_config
from .engine import CheckResult, CheckSession
from .report import write_reports
from .server import ensure_server


class RunError(Exception):
    pass


@dataclass
class RunOutcome:
    run_dir: Path
    report_html: Path
    report_json: Path
    fix_prompt: Path | None
    verdict: str
    passed: int
    failed: int
    total: int
    results: list[CheckResult]
    url: str
    duration_ms: int
    baseline: dict[str, Any] | None = None
    regressed_ids: list[str] = field(default_factory=list)


def launch_browser(playwright_obj, headed: bool = False):
    """按 chrome -> msedge -> None（Playwright 自带 Chromium）顺序尝试启动浏览器。"""
    errs: list[str] = []
    attempts: tuple[tuple[str | None, str, str], ...] = (
        ("chrome", "Chrome", "chrome"),
        ("msedge", "Edge", "msedge"),
        (None, "Chromium", "chromium"),
    )
    for channel, name, label in attempts:
        try:
            kwargs: dict = {"headless": not headed}
            if channel is not None:
                kwargs["channel"] = channel
            b = playwright_obj.chromium.launch(**kwargs)
            return b, name, label
        except Exception as e:  # noqa: BLE001
            first = (str(e).splitlines() or [type(e).__name__])[0]
            errs.append(f"{label}: {first[:180]}")
    raise RunError(
        "启动浏览器失败（已依次尝试 Chrome、Edge 和 Playwright 自带 Chromium）：\n  "
        + "\n  ".join(errs)
        + "\n请确认本机装有 Chrome 或 Edge；或执行 `python -m playwright install chromium` 后重试。"
    )


def select_checks(
    cfg: RunConfig,
    only_ids: list[str] | None = None,
    tags: list[str] | None = None,
) -> list[Check]:
    """按 only_ids 或 tags 过滤要执行的验收点；不合法或无匹配时抛出 ConfigError。"""
    if only_ids is not None and tags is not None:
        raise ConfigError("--only 和 --tag 不能同时使用，请二选一")

    if only_ids is not None:
        cleaned = [cid.strip() for cid in only_ids if cid and cid.strip()]
        if not cleaned:
            raise ConfigError("--only 不能为空，请提供至少一个验收点 id")
        valid_ids = {c.id for c in cfg.checks}
        unknown = [cid for cid in dict.fromkeys(cleaned) if cid not in valid_ids]
        if unknown:
            avail = ", ".join(c.id for c in cfg.checks)
            raise ConfigError(
                f"--only 包含不存在的验收点 id：{', '.join(unknown)}；可用 id：{avail}"
            )
        wanted = set(cleaned)
        return [c for c in cfg.checks if c.id in wanted]

    if tags is not None:
        cleaned_tags = [t.strip() for t in tags if t and t.strip()]
        if not cleaned_tags:
            raise ConfigError("--tag 不能为空，请提供至少一个标签名")
        wanted_tags = set(cleaned_tags)
        matched = [c for c in cfg.checks if any(t in wanted_tags for t in c.tags)]
        if not matched:
            avail_tags = sorted({t for c in cfg.checks for t in c.tags})
            tip = (
                f"；当前配置可用标签：{', '.join(avail_tags)}"
                if avail_tags
                else "（当前配置未给验收点设置任何 tags）"
            )
            raise ConfigError(f"没有任何验收点匹配标签：{', '.join(cleaned_tags)}{tip}")
        return matched

    return list(cfg.checks)


_RUN_DIR_RE = re.compile(r"^(\d{8}-\d{6})(?:-(\d+))?$")


def _run_dir_sort_key(report_json: Path) -> tuple[int, str, int]:
    try:
        mtime_ns = report_json.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    dname = report_json.parent.name
    m = _RUN_DIR_RE.match(dname)
    if m:
        return (mtime_ns, m.group(1), int(m.group(2) or 1))
    return (mtime_ns, dname, 0)


def find_latest_failed_ids(out_dir: Path) -> tuple[Path | None, list[str]]:
    """查找 out_dir 下最近一次包含 report.json 的记录，返回 (report_json 路径, 失败的 id 列表)。"""
    root = Path(out_dir).expanduser().resolve()
    if not root.is_dir():
        return None, []
    candidates: list[Path] = []
    for child in root.iterdir():
        if child.is_dir():
            rp = child / "report.json"
            if rp.is_file():
                candidates.append(rp)
    if not candidates:
        return None, []
    candidates.sort(key=_run_dir_sort_key, reverse=True)
    for rp in candidates:
        try:
            data = json.loads(rp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        checks = data.get("checks")
        if not isinstance(checks, list):
            continue
        failed_ids = [
            str(c["id"])
            for c in checks
            if isinstance(c, dict) and c.get("status") != "passed" and c.get("id")
        ]
        return rp, failed_ids
    return None, []


def find_latest_passed_baseline(
    out_dir: Path,
    exclude_dir: Path | None = None,
    expected_total: int | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """查找 out_dir 下最近一次全量通过（verdict == 'passed' 且非 partial）的历史 report.json。

    - 明确带有 partial == True 的局部运行（--only / --failed-only）一律跳过；
    - 明确带有 partial == False 的全量运行直接命中最新一条；
    - 对于没有 partial 字段的旧历史报告：优先选择 checks 数 >= expected_total 的最新一条，
      否则在旧历史报告中兜底选择覆盖验收点数最多（同数取最新）的一条。
    """
    root = Path(out_dir).expanduser().resolve()
    if not root.is_dir():
        return None, None
    excl = exclude_dir.resolve() if exclude_dir is not None else None
    candidates: list[Path] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        if excl is not None and child.resolve() == excl:
            continue
        rp = child / "report.json"
        if rp.is_file():
            candidates.append(rp)
    if not candidates:
        return None, None
    candidates.sort(key=_run_dir_sort_key, reverse=True)

    legacy_fallback: tuple[int, Path, dict[str, Any]] | None = None
    for rp in candidates:
        try:
            data = json.loads(rp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        checks = data.get("checks")
        if data.get("verdict") != "passed" or not isinstance(checks, list):
            continue
        partial = data.get("partial")
        if partial is True:
            continue
        if partial is False:
            return rp, data
        # 兼容无 partial 字段的旧历史报告
        count = len(checks)
        if expected_total is None or count >= expected_total:
            return rp, data
        if legacy_fallback is None or count > legacy_fallback[0]:
            legacy_fallback = (count, rp, data)

    if legacy_fallback is not None:
        return legacy_fallback[1], legacy_fallback[2]
    return None, None


def load_baseline_report(baseline_path: str | Path) -> tuple[Path, dict[str, Any]]:
    """读取并校验手动指定的基线 report.json。"""
    p = Path(baseline_path).expanduser().resolve()
    if not p.is_file():
        raise ConfigError(f"找不到基线报告文件：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        raise ConfigError(f"基线报告 JSON 解析失败：{p}（{e}）") from e
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
        raise ConfigError(f"基线报告格式不正确（缺少 checks 列表）：{p}")
    return p, data


def compare_with_baseline(
    results: list[CheckResult],
    baseline_path: Path,
    baseline_data: dict[str, Any],
) -> dict[str, Any]:
    """按 check.id 对比本轮结果与基线报告，返回分类汇总。"""
    base_status: dict[str, str] = {}
    for c in baseline_data.get("checks") or []:
        if isinstance(c, dict) and c.get("id"):
            base_status[str(c["id"])] = str(c.get("status") or "")

    regressed: list[str] = []
    fixed: list[str] = []
    still_failing: list[str] = []
    unchanged_pass: list[str] = []
    new_ids: list[str] = []

    for r in results:
        if r.id not in base_status:
            new_ids.append(r.id)
            continue
        was_pass = base_status[r.id] == "passed"
        now_pass = r.status == "passed"
        if was_pass and not now_pass:
            regressed.append(r.id)
        elif not was_pass and now_pass:
            fixed.append(r.id)
        elif not was_pass and not now_pass:
            still_failing.append(r.id)
        else:
            unchanged_pass.append(r.id)

    return {
        "path": str(baseline_path.resolve()),
        "started_at": str(baseline_data.get("started_at") or ""),
        "verdict": str(baseline_data.get("verdict") or ""),
        "regressed": regressed,
        "fixed": fixed,
        "still_failing": still_failing,
        "unchanged_pass": unchanged_pass,
        "new": new_ids,
    }


def doctor_check(config_path: str | Path | None = None) -> dict[str, Any]:
    """环境、浏览器与配置自检，返回结构化结果（cli doctor 与 MCP verify_doctor 共用）。"""
    ok = True
    py_info = {"version": sys.version.split()[0], "executable": sys.executable}

    try:
        pw_ver = importlib.metadata.version("playwright")
        pw_info: dict[str, Any] = {"installed": True, "version": pw_ver}
    except Exception:
        return {
            "ok": False,
            "version": __version__,
            "python": py_info,
            "playwright": {"installed": False, "version": None},
            "browser": {"ok": False, "name": None, "version": None, "error": "未安装 playwright"},
            "config": None,
        }

    browser_info: dict[str, Any] = {"ok": False, "name": None, "version": None, "error": None}
    try:
        with sync_playwright() as p:
            try:
                b, name, _channel = launch_browser(p, headed=False)
                ver = b.version
                b.close()
                browser_info = {"ok": True, "name": name, "version": ver, "error": None}
            except RunError as e:
                ok = False
                browser_info["error"] = str(e)
    except Exception as e:  # noqa: BLE001
        ok = False
        browser_info["error"] = f"Playwright 启动出错：{str(e).splitlines()[0][:160]}"

    cfg_info: dict[str, Any] | None = None
    if config_path:
        try:
            cfg = load_config(config_path)
            cfg_info = {
                "ok": True,
                "path": str(cfg.path),
                "project": cfg.project,
                "checks_count": len(cfg.checks),
                "project_dir": str(cfg.project_dir),
                "error": None,
            }
        except ConfigError as e:
            ok = False
            cfg_info = {
                "ok": False,
                "path": str(config_path),
                "project": None,
                "checks_count": 0,
                "project_dir": None,
                "error": str(e),
            }

    return {
        "ok": ok,
        "version": __version__,
        "python": py_info,
        "playwright": pw_info,
        "browser": browser_info,
        "config": cfg_info,
    }


def run_config(
    cfg: RunConfig,
    log: Callable[[str], None] = print,
    out_dir: str | Path | None = None,
    headed: bool | None = None,
    only_ids: list[str] | None = None,
    tags: list[str] | None = None,
    baseline: str | Path | None = None,
    no_baseline: bool = False,
) -> RunOutcome:
    if baseline is not None and no_baseline:
        raise ConfigError("--baseline 和 --no-baseline 不能同时使用，请二选一")

    checks_to_run = select_checks(cfg, only_ids=only_ids, tags=tags)
    is_partial = (only_ids is not None) or (tags is not None)
    needs_auth = any(chk.use_auth for chk in checks_to_run)
    if needs_auth and (cfg.auth is None or not cfg.auth.steps):
        raise ConfigError("存在 use_auth: true 的验收点，但配置中未定义 auth.steps")

    explicit_baseline: tuple[Path, dict[str, Any]] | None = None
    if baseline is not None:
        explicit_baseline = load_baseline_report(baseline)

    started = time.time()
    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    is_headed = cfg.browser.headed if headed is None else headed

    root = Path(out_dir).expanduser().resolve() if out_dir else cfg.out_dir
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = root / stamp
    n = 2
    while run_dir.exists():
        run_dir = root / f"{stamp}-{n}"
        n += 1

    # 在创建本次 run_dir 前/排除 run_dir 解析自动基线（跳过 partial 局部运行记录）
    baseline_pair: tuple[Path, dict[str, Any]] | None = explicit_baseline
    if baseline_pair is None and not no_baseline:
        auto_bp, auto_data = find_latest_passed_baseline(
            root, exclude_dir=run_dir, expected_total=len(cfg.checks)
        )
        if auto_bp is not None and auto_data is not None:
            baseline_pair = (auto_bp, auto_data)

    run_dir.mkdir(parents=True, exist_ok=True)

    log(f"验收官 v{__version__} · {cfg.project}")
    log(f"项目目录：{cfg.project_dir}")

    server = ensure_server(cfg.serve, cfg.project_dir, run_dir)
    log(f"服务：{server.desc}")

    results: list[CheckResult] = []
    browser_label = ""
    auth_failed = False
    auth_state_path: Path | None = None
    try:
        with sync_playwright() as p:
            browser, bname, _channel = launch_browser(p, is_headed)
            browser_label = f"{bname} {browser.version}（{'有头' if is_headed else '无头'}）"
            log(
                f"浏览器：{browser_label} · 视口 {cfg.browser.width}×{cfg.browser.height}"
            )
            log("")

            if needs_auth and cfg.auth is not None:
                auth_state_path = run_dir / "auth_state.json"
                auth_check = Check(
                    id="auth-setup",
                    title="前置登录（auth）",
                    steps=list(cfg.auth.steps),
                )
                auth_session = CheckSession(
                    browser, cfg.browser, server.url, run_dir, project_dir=cfg.project_dir
                )
                auth_res = auth_session.run(auth_check, save_storage_state=auth_state_path)
                if auth_res.status != "passed":
                    auth_failed = True
                    results.append(auth_res)
                    log(
                        f"[AUTH] [FAIL] 前置登录失败，已中止后续验收"
                        f"（{auth_res.duration_ms / 1000:.1f}s）"
                    )
                    if auth_res.failure:
                        f = auth_res.failure
                        log(f"        失败于第 {f['step_index']} 步：{f['desc']}")
                        log(f"        原因：{f['message']}")
                        if f.get("shot"):
                            log(f"        失败截图：{(run_dir / str(f['shot'])).resolve()}")
                else:
                    auth_cnt = sum(1 for c in checks_to_run if c.use_auth)
                    log(
                        f"[AUTH] [OK] 前置登录成功，已保存登录态（供 {auth_cnt} 条 use_auth 验收点复用）"
                        f"（{auth_res.duration_ms / 1000:.1f}s）"
                    )

            if not auth_failed:
                total = len(checks_to_run)
                for i, chk in enumerate(checks_to_run, start=1):
                    session = CheckSession(
                        browser, cfg.browser, server.url, run_dir, project_dir=cfg.project_dir
                    )
                    state_arg = auth_state_path if chk.use_auth else None
                    res = session.run(chk, storage_state=state_arg)
                    results.append(res)
                    mark = "[OK]" if res.status == "passed" else "[FAIL]"
                    log(f"[{i}/{total}] {mark} {chk.title}  （{res.duration_ms / 1000:.1f}s）")
                    if res.status != "passed" and res.failure:
                        f = res.failure
                        log(f"        失败于第 {f['step_index']} 步：{f['desc']}")
                        log(f"        原因：{f['message']}")
                        if f.get("actual"):
                            log(f"        当时页面文字：{f['actual'][:140]}")
                    elif res.console_errors or res.network_errors:
                        tips: list[str] = []
                        if res.console_errors:
                            tips.append(f"控制台报错 {len(res.console_errors)} 条")
                        if res.network_errors:
                            tips.append(f"网络报错 {len(res.network_errors)} 条")
                        log(f"        提示：{'、'.join(tips)}（仅记录，不判失败）")
            try:
                browser.close()
            except Exception:
                pass
    finally:
        server.stop()

    baseline_diff: dict[str, Any] | None = None
    if baseline_pair is not None and not auth_failed:
        baseline_diff = compare_with_baseline(results, baseline_pair[0], baseline_pair[1])

    duration_ms = int((time.time() - started) * 1000)
    meta = {
        "url": server.url,
        "started_at": started_at,
        "duration_ms": duration_ms,
        "browser": browser_label,
        "viewport": f"{cfg.browser.width}x{cfg.browser.height}",
        "service_desc": server.desc,
        "partial": is_partial,
    }
    summary = write_reports(run_dir, cfg, results, meta, baseline=baseline_diff)

    passed, failed, total = summary["passed"], summary["failed"], summary["total"]
    regressed_ids = list((baseline_diff or {}).get("regressed") or [])
    log("")
    if failed == 0:
        log(f"结论：{passed}/{total} 项全部通过 —— 有步骤记录和截图作证。")
    else:
        log(f"结论：{passed} 项通过、{failed} 项未通过 —— 未通过，先别交付。")
    if baseline_diff is not None:
        base_tag = Path(baseline_diff["path"]).parent.name
        if regressed_ids:
            log(
                f"基线对比（{base_tag}）：[回归告警] 新增回归 {len(regressed_ids)} 项"
                f"（{', '.join(regressed_ids)}）！"
            )
        else:
            log(
                f"基线对比（{base_tag}）：无回归（保持通过 {len(baseline_diff['unchanged_pass'])} 项"
                + (f"，修复 {len(baseline_diff['fixed'])} 项" if baseline_diff["fixed"] else "")
                + (f"，新增 {len(baseline_diff['new'])} 项" if baseline_diff["new"] else "")
                + "）。"
            )
    log(f"报告：{summary['report_html']}")
    if summary.get("fix_prompt"):
        log(f"修复提示（可直接发给 AI）：{summary['fix_prompt']}")

    return RunOutcome(
        run_dir=run_dir,
        report_html=summary["report_html"],
        report_json=summary["report_json"],
        fix_prompt=summary.get("fix_prompt"),
        verdict=summary["verdict"],
        passed=passed,
        failed=failed,
        total=total,
        results=results,
        url=server.url,
        duration_ms=duration_ms,
        baseline=baseline_diff,
        regressed_ids=regressed_ids,
    )
