# -*- coding: utf-8 -*-
"""页面探测：打开目标页面（支持普通网页与 Flutter Web），输出可见文本与可交互元素摘要。"""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright

from .config import BrowserConfig, ConfigError, load_config
from .engine import (
    CheckSession,
    JS_INSPECT_FLUTTER,
    JS_INSPECT_HTML,
    annotate_nth,
    collect_interactive_elements,
    normalize_text,
)
from .runner import launch_browser
from .server import ensure_server


def _extract_visible_lines(raw_text: str, max_lines: int = 60) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for part in (raw_text or "").splitlines():
        t = normalize_text(part)
        if not t or t in seen:
            continue
        seen.add(t)
        lines.append(t[:160])
        if len(lines) >= max_lines:
            break
    return lines


def inspect_page(
    *,
    config_path: str | Path | None = None,
    url: str | None = None,
    width: int | None = None,
    height: int | None = None,
    headed: bool = False,
) -> dict[str, Any]:
    """探测页面模式、可见文本片段与可交互元素列表。"""
    if not config_path and not url:
        raise ConfigError("请提供配置文件（-c verify.yaml）或目标地址（--url http://...）")

    cfg = load_config(config_path) if config_path else None
    if cfg is not None:
        bcfg = BrowserConfig(
            width=width if width is not None else cfg.browser.width,
            height=height if height is not None else cfg.browser.height,
            locale=cfg.browser.locale,
            headed=headed or cfg.browser.headed,
            step_delay_ms=cfg.browser.step_delay_ms,
            action_timeout=cfg.browser.action_timeout,
            flutter_ready_timeout=cfg.browser.flutter_ready_timeout,
        )
    else:
        bcfg = BrowserConfig(
            width=width if width is not None else 430,
            height=height if height is not None else 900,
            headed=headed,
        )

    server = None
    temp_dir_obj = tempfile.TemporaryDirectory(prefix="verify-officer-inspect-")
    temp_dir = Path(temp_dir_obj.name)
    try:
        if cfg is not None:
            server = ensure_server(cfg.serve, cfg.project_dir, temp_dir)
            base_url = server.url
            target_url = url or base_url
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", target_url):
                target_url = urljoin(base_url, target_url)
        else:
            target_url = str(url).strip()
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", target_url):
                raise ConfigError(f"--url 需要完整协议地址（如 http://127.0.0.1:8088/），收到：{target_url}")
            base_url = target_url

        with sync_playwright() as p:
            browser, bname, _channel = launch_browser(p, headed=bcfg.headed)
            ctx = browser.new_context(
                viewport={"width": bcfg.width, "height": bcfg.height},
                locale=bcfg.locale,
                device_scale_factor=1,
                ignore_https_errors=True,
            )
            try:
                page = ctx.new_page()
                page.set_default_timeout(10000)
                session = CheckSession(browser, bcfg, base_url, temp_dir)
                mode = session._prepare(page, target_url)
                raw_text = session._page_text(page)
                elements = collect_interactive_elements(page, mode)
                try:
                    title = page.title() or ""
                except Exception:
                    title = ""
                final_url = page.url or target_url
                browser_label = f"{bname} {browser.version}"
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass

        return {
            "url": final_url,
            "mode": mode,
            "title": title,
            "browser": browser_label,
            "viewport": {"width": bcfg.width, "height": bcfg.height},
            "visible_text": _extract_visible_lines(raw_text),
            "elements": elements,
        }
    finally:
        if server is not None:
            server.stop()
        try:
            temp_dir_obj.cleanup()
        except Exception:
            pass


def format_inspect_markdown(data: dict[str, Any]) -> str:
    """将探测结果渲染为简洁 Markdown，方便人看或直接喂给 AI 写 verify.yaml。"""
    vp = data.get("viewport") or {}
    lines: list[str] = [
        "# 页面探测摘要",
        "",
        f"- 地址：{data.get('url', '')}",
        f"- 模式：{data.get('mode', '')}",
        f"- 视口：{vp.get('width', '')}×{vp.get('height', '')}",
    ]
    if data.get("title"):
        lines.append(f"- 标题：{data['title']}")
    if data.get("browser"):
        lines.append(f"- 浏览器：{data['browser']}")

    visible = data.get("visible_text") or []
    lines.append("")
    lines.append(f"## 可见文本片段（共 {len(visible)} 条）")
    lines.append("")
    if visible:
        for t in visible[:30]:
            lines.append(f"- {t}")
        if len(visible) > 30:
            lines.append(f"- ……（其余 {len(visible) - 30} 条已省略，可用 --json 查看完整列表）")
    else:
        lines.append("- （未采集到可见文本）")

    elements = data.get("elements") or []
    lines.append("")
    lines.append(f"## 可交互元素（共 {len(elements)} 个）")
    lines.append("")
    if elements:
        lines.append("| # | 文本 | role / tag | 类型 | 视口内 | 定位提示 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for idx, el in enumerate(elements, start=1):
            text = str(el.get("text") or "").replace("|", "\\|").replace("\n", " ")
            rt = el.get("role") or el.get("tag") or "-"
            if el.get("role") and el.get("tag") and el["role"] != el["tag"]:
                rt = f"{el['role']} ({el['tag']})"
            kind = "输入 (fill)" if el.get("editable") else "点击 (click)"
            vis = "是" if el.get("in_viewport") else "否(需滚动)"
            hints: list[str] = []
            if (el.get("same_text_count") or 1) > 1:
                hints.append(f"nth={el['nth']}")
            if el.get("placeholder"):
                hints.append(f"placeholder={el['placeholder']}")
            if el.get("aria_label") and el.get("aria_label") != el.get("text"):
                hints.append(f"aria-label={el['aria_label']}")
            hint_str = "；".join(hints).replace("|", "\\|") if hints else "-"
            lines.append(f"| {idx} | {text} | {rt} | {kind} | {vis} | {hint_str} |")
    else:
        lines.append("- （未采集到可交互元素）")

    return "\n".join(lines).rstrip() + "\n"


def format_inspect_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
