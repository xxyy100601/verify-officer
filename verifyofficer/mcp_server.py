# -*- coding: utf-8 -*-
"""轻量 MCP Server 封装：先暴露可直接单测的纯 Python 工具函数，再按需注册为 MCP stdio 工具。"""
from __future__ import annotations

import sys
from typing import Any

from .config import ConfigError, load_config
from .inspect import inspect_page
from .runner import doctor_check, find_latest_failed_ids, run_config

_MAX_FIX_PROMPT_CHARS = 4000


def verify_run(
    config_path: str,
    only_ids: list[str] | None = None,
    failed_only: bool = False,
    tags: list[str] | None = None,
    baseline: str | None = None,
) -> dict[str, Any]:
    """运行验收并返回结构化结果（供 MCP Tool 或 Python 直接调用）。"""
    selector_count = sum(
        1 for flag in (only_ids is not None, failed_only, tags is not None) if flag
    )
    if selector_count > 1:
        raise ConfigError("only_ids、failed_only 与 tags 不能同时指定，请只选一种过滤方式")

    cfg = load_config(config_path)
    resolved_only: list[str] | None = only_ids

    if failed_only:
        latest_report, failed_ids = find_latest_failed_ids(cfg.out_dir)
        if latest_report is None:
            return {
                "verdict": "skipped",
                "message": f"{cfg.out_dir} 下没有找到历史验收记录（report.json），无需重跑失败项。",
                "passed": 0,
                "failed": 0,
                "total": 0,
                "regressed_ids": [],
                "baseline": None,
                "failures": [],
                "report_html": None,
                "report_json": None,
                "fix_prompt": None,
                "fix_prompt_text": "",
            }
        if not failed_ids:
            return {
                "verdict": "skipped",
                "message": f"最近一次验收（{latest_report.parent.name}）已全部通过，没有需要重跑的失败项。",
                "passed": 0,
                "failed": 0,
                "total": 0,
                "regressed_ids": [],
                "baseline": None,
                "failures": [],
                "report_html": None,
                "report_json": None,
                "fix_prompt": None,
                "fix_prompt_text": "",
            }
        valid_ids = {c.id for c in cfg.checks}
        existing = [cid for cid in failed_ids if cid in valid_ids]
        if not existing:
            return {
                "verdict": "skipped",
                "message": "上次未通过的验收点均已不在当前配置中，无需重跑。",
                "passed": 0,
                "failed": 0,
                "total": 0,
                "regressed_ids": [],
                "baseline": None,
                "failures": [],
                "report_html": None,
                "report_json": None,
                "fix_prompt": None,
                "fix_prompt_text": "",
            }
        resolved_only = existing

    # MCP stdio 模式下严禁向 stdout 打印普通日志，避免污染 JSON-RPC 帧
    outcome = run_config(
        cfg,
        log=lambda _: None,
        only_ids=resolved_only,
        tags=tags,
        baseline=baseline,
    )

    regressed_set = set(outcome.regressed_ids)
    raw_failed = [r for r in outcome.results if r.status != "passed"]
    ordered_failed = [r for r in raw_failed if r.id in regressed_set] + [
        r for r in raw_failed if r.id not in regressed_set
    ]

    failures: list[dict[str, Any]] = []
    for r in ordered_failed:
        f = r.failure or {}
        shot_rel = f.get("shot") or ""
        shot_abs = str((outcome.run_dir / str(shot_rel)).resolve()) if shot_rel else ""
        failures.append({
            "id": r.id,
            "title": r.title,
            "regressed": r.id in regressed_set,
            "step_index": f.get("step_index"),
            "desc": f.get("desc") or "",
            "message": f.get("message") or "",
            "expected": f.get("expected"),
            "actual": f.get("actual"),
            "hint": f.get("hint"),
            "shot_abs": shot_abs,
            "interactive_elements": list(f.get("interactive_elements") or []),
            "console_errors": list(r.console_errors),
            "network_errors": list(r.network_errors),
        })

    fix_prompt_text = ""
    if outcome.fix_prompt and outcome.fix_prompt.is_file():
        raw_prompt = outcome.fix_prompt.read_text(encoding="utf-8", errors="replace")
        if len(raw_prompt) > _MAX_FIX_PROMPT_CHARS:
            fix_prompt_text = raw_prompt[:_MAX_FIX_PROMPT_CHARS] + "\n…（内容已截断，完整版见 fix_prompt 文件）"
        else:
            fix_prompt_text = raw_prompt

    return {
        "verdict": outcome.verdict,
        "passed": outcome.passed,
        "failed": outcome.failed,
        "total": outcome.total,
        "regressed_ids": list(outcome.regressed_ids),
        "baseline": outcome.baseline,
        "failures": failures,
        "report_html": str(outcome.report_html.resolve()),
        "report_json": str(outcome.report_json.resolve()),
        "fix_prompt": str(outcome.fix_prompt.resolve()) if outcome.fix_prompt else None,
        "fix_prompt_text": fix_prompt_text,
        "url": outcome.url,
        "duration_ms": outcome.duration_ms,
    }


def verify_inspect(
    url: str | None = None,
    config_path: str | None = None,
) -> dict[str, Any]:
    """探测目标页面模式、可见文本与可交互元素列表。"""
    return inspect_page(url=url, config_path=config_path)


def verify_doctor(config_path: str | None = None) -> dict[str, Any]:
    """检查运行环境、浏览器与配置文件可用性。"""
    return doctor_check(config_path=config_path)


def run_mcp_server() -> int:
    """以 stdio 模式启动 verify-officer MCP Server（同时兼容 mcp 2.x MCPServer 与 mcp 1.x FastMCP）。"""
    server_cls = None
    try:
        from mcp.server.mcpserver import MCPServer as server_cls  # type: ignore[assignment]
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP as server_cls  # type: ignore[assignment]
        except ImportError:
            server_cls = None

    if server_cls is None:
        print(
            "[缺少可选依赖] 当前环境未安装 mcp 包，无法启动 MCP Server。\n"
            '请先执行：python -m pip install -e ".[mcp]"（或 python -m pip install "mcp>=1.0"）',
            file=sys.stderr,
        )
        return 2

    mcp = server_cls("verify-officer")
    mcp.tool()(verify_run)
    mcp.tool()(verify_inspect)
    mcp.tool()(verify_doctor)
    try:
        mcp.run(transport="stdio")
    except KeyboardInterrupt:
        return 0
    return 0
