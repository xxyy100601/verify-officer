# -*- coding: utf-8 -*-
"""把验收结果写成三种产物：report.html（单文件，截图内嵌）、report.json、fix-prompt.md。"""
from __future__ import annotations

import base64
import html
import json
from pathlib import Path
from string import Template
from typing import Any

from . import __version__
from .config import RunConfig
from .engine import CheckResult

TEMPLATE_PATH = Path(__file__).parent / "templates" / "report.html"


def _img_data_uri(run_dir: Path, rel_path: str) -> str:
    p = run_dir / rel_path
    if not p.exists():
        return ""
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _fmt_ms(ms: int) -> str:
    if ms < 1000:
        return f"{ms} ms"
    return f"{ms / 1000:.1f} s"


def _check_html(run_dir: Path, r: CheckResult, regressed: bool = False) -> str:
    e = html.escape
    passed = r.status == "passed"
    cls = "pass" if passed else "fail"
    mark = "✓" if passed else "✗"
    label = "通过" if passed else "未通过"
    reg_badge = '<span class="badge regress">回归</span>' if regressed else ""
    parts: list[str] = []
    parts.append(f'<section class="card {cls}">')
    parts.append(
        f'<div class="card-head"><div class="dot {cls}">{mark}</div>'
        f'<div><div class="ttl">{e(r.title)}<span class="badge {cls}">{label}</span>{reg_badge}</div>'
        f'<div class="cid">{e(r.id)} · 耗时 {_fmt_ms(r.duration_ms)} · '
        f'{len([s for s in r.steps if s.status == "passed"])}/{len(r.steps)} 步完成</div></div></div>'
    )
    if r.failure:
        f = r.failure
        rows = [
            f'<div><b>失败在第 {f["step_index"]} 步</b>：{e(f["desc"])}</div>',
            f'<div class="kv">{e(f["message"])}</div>',
        ]
        if f.get("expected"):
            rows.append(f'<div class="kv"><b>期望</b>：{e(str(f["expected"]))}</div>')
        if f.get("actual"):
            rows.append(f'<div class="kv"><b>当时页面上的文字（截取）</b>：{e(str(f["actual"]))}</div>')
        if f.get("hint"):
            rows.append(f'<div class="kv"><b>建议</b>：{e(str(f["hint"]))}</div>')
        parts.append('<div class="failbox">' + "".join(rows) + "</div>")

    if r.steps:
        parts.append('<ol class="steps">')
        for s in r.steps:
            ok = s.status == "passed"
            sm = "✓" if ok else "✗"
            scls = "ok" if ok else "bad"
            detail = f'<span class="st-detail{" st-fail" if not ok else ""}">{e(s.detail)}</span>' if s.detail else ""
            parts.append(
                f'<li><span class="st-mark {scls}">{sm}</span>'
                f'<span class="st-desc">{e(s.desc)}</span>{detail}</li>'
            )
        parts.append("</ol>")

    shots = list(r.shots)
    if r.final_shot and all(s.path != r.final_shot for s in shots):
        # final_shot 已包含在 shots 里（_snap 会追加），此处仅兜底
        pass
    if shots:
        parts.append('<div class="shots">')
        for s in shots:
            uri = _img_data_uri(run_dir, s.path)
            if not uri:
                continue
            cap = s.label if s.label in ("通过", "失败") else f"截图 · {s.label}"
            parts.append(
                f'<figure><img src="{uri}" alt="{e(cap)}" loading="lazy">'
                f'<figcaption>{e(cap)}</figcaption></figure>'
            )
        parts.append("</div>")
    parts.append("</section>")
    return "".join(parts)


def build_fix_prompt(
    cfg: RunConfig,
    results: list[CheckResult],
    report_path: Path,
    baseline: dict[str, Any] | None = None,
) -> str:
    regressed_set = set((baseline or {}).get("regressed") or [])
    raw_failed = [r for r in results if r.status != "passed"]
    # 回归项排在最前面，方便 AI 优先排查
    failed = [r for r in raw_failed if r.id in regressed_set] + [
        r for r in raw_failed if r.id not in regressed_set
    ]
    regressed_count = sum(1 for r in failed if r.id in regressed_set)
    report_abs = report_path.resolve()
    run_dir = report_abs.parent
    lines: list[str] = []
    lines.append(f"# 验收未通过：请修复以下问题（共 {len(failed)} 项）")
    lines.append("")
    lines.append(f"项目：{cfg.project}")
    lines.append(f"完整报告（含截图）：{report_abs}")
    if baseline and regressed_count:
        base_time = f"（{baseline['started_at']}）" if baseline.get("started_at") else ""
        lines.append(f"基线报告：{baseline.get('path', '')}{base_time}")
        lines.append(
            f"回归告警：其中 {regressed_count} 项在基线中原本通过，本次改动引入了回归，已排在最前面，请优先排查。"
        )
    lines.append("")
    lines.append("要求：逐条对照下面的失败证据改代码；改完后重新运行验收命令，")
    lines.append("把新的报告交出来（要能看到全部通过和截图证据）。不要只说“已修复”。")
    lines.append("")
    for i, r in enumerate(failed, start=1):
        is_reg = r.id in regressed_set
        prefix = "[回归] " if is_reg else ""
        lines.append(f"## {i}. {prefix}{r.title}（{r.id}）")
        if is_reg:
            lines.append("- **回归告警**：该项在基线中原本通过，本次改动引入了回归，请优先排查。")
        f = r.failure or {}
        if f:
            lines.append(f"- 失败步骤：第 {f.get('step_index')} 步 —— {f.get('desc')}")
            lines.append(f"- 现象：{f.get('message')}")
            if f.get("expected"):
                lines.append(f"- 期望：{f.get('expected')}")
            if f.get("actual"):
                lines.append(f"- 页面当时文字（截取）：{f.get('actual')}")
            if f.get("shot"):
                shot_abs = (run_dir / str(f["shot"])).resolve()
                lines.append(f"- 失败截图：{shot_abs}")
            elems = f.get("interactive_elements") or []
            if elems:
                lines.append(f"- 当前页面可交互元素（供对照，共 {len(elems)} 个）：")
                for el in elems[:25]:
                    rt = el.get("role") or el.get("tag") or "el"
                    vis = "视口内" if el.get("in_viewport") else "视口外"
                    kind = "输入" if el.get("editable") else "点击"
                    nth_tip = f", nth={el['nth']}" if (el.get("same_text_count") or 1) > 1 else ""
                    lines.append(f"  - 「{el.get('text', '')}」[{rt}, {kind}, {vis}{nth_tip}]")
        if r.console_errors:
            lines.append("- 浏览器控制台报错：")
            for ce in r.console_errors[:5]:
                lines.append(f"  - {ce}")
        if r.network_errors:
            lines.append("- 网络请求报错：")
            for ne in r.network_errors[:5]:
                lines.append(f"  - {ne}")
        lines.append("")
    valid_check_ids = {c.id for c in cfg.checks}
    rerun_ids = [r.id for r in failed if r.id in valid_check_ids]
    cfg_str = str(cfg.path.resolve())
    cfg_arg = f'"{cfg_str}"' if " " in cfg_str else cfg_str
    lines.append("## 失败项重跑命令")
    lines.append("")
    lines.append("```bash")
    if rerun_ids:
        lines.append(f"python -m verifyofficer run -c {cfg_arg} --only {','.join(rerun_ids)}")
    else:
        lines.append(f"python -m verifyofficer run -c {cfg_arg}")
    lines.append("```")
    return "\n".join(lines).rstrip() + "\n"


def write_reports(
    run_dir: Path,
    cfg: RunConfig,
    results: list[CheckResult],
    meta: dict[str, Any],
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """写出 report.json / fix-prompt.md / report.html，返回摘要信息。"""
    total = len(results)
    passed = sum(1 for r in results if r.status == "passed")
    failed = total - passed
    verdict = "passed" if failed == 0 else "failed"
    regressed_ids = list((baseline or {}).get("regressed") or [])
    regressed_set = set(regressed_ids)

    report_path = run_dir / "report.html"
    json_path = run_dir / "report.json"
    prompt_path = run_dir / "fix-prompt.md"

    # ---- JSON ----
    data = {
        "tool": "verify-officer", "version": __version__,
        "project": cfg.project, "url": meta.get("url"),
        "started_at": meta.get("started_at"), "duration_ms": meta.get("duration_ms"),
        "verdict": verdict, "partial": bool(meta.get("partial", False)),
        "total": total, "passed": passed, "failed": failed,
        "browser": meta.get("browser"), "viewport": meta.get("viewport"),
        "service": meta.get("service_desc"), "config": str(cfg.path),
        "baseline": baseline,
        "checks": [r.to_dict() for r in results],
    }
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- fix prompt ----
    fix_prompt = ""
    if failed:
        fix_prompt = build_fix_prompt(cfg, results, report_path, baseline=baseline)
        prompt_path.write_text(fix_prompt, encoding="utf-8")

    # ---- HTML ----
    if failed == 0:
        summary = f"{total} 项验收点全部通过，每一项都有执行步骤和截图作证。"
    elif regressed_ids:
        summary = (
            f"{total} 项验收点中 {passed} 项通过、{failed} 项未通过（其中新增回归 {len(regressed_ids)} 项）—— "
            f"先别交付，请优先排查回归项。"
        )
    else:
        summary = (
            f"{total} 项验收点中 {passed} 项通过、{failed} 项未通过 —— "
            f"先别交付，把失败的项按证据打回重修。"
        )
    vcls = "pass" if failed == 0 else "fail"
    vlabel = "全部通过" if failed == 0 else "未通过"
    dur = _fmt_ms(int(meta.get("duration_ms") or 0))
    subtitle = (
        f"{meta.get('started_at')} · 耗时 {dur} · {meta.get('browser') or ''} · "
        f"视口 {cfg.browser.width}×{cfg.browser.height} · {meta.get('url')}"
    )
    chips = [
        f'<span class="chip ok">通过 {passed}</span>',
        f'<span class="chip {"bad" if failed else ""}">未通过 {failed}</span>',
    ]
    if baseline is not None:
        if regressed_ids:
            chips.append(f'<span class="chip regress">新增回归 {len(regressed_ids)} 项</span>')
        else:
            chips.append('<span class="chip ok">基线对比：无回归</span>')
        fixed_ids = baseline.get("fixed") or []
        if fixed_ids:
            chips.append(f'<span class="chip ok">已修复 {len(fixed_ids)} 项</span>')
    chips.extend([
        f'<span class="chip">共 {total} 项</span>',
        f'<span class="chip">耗时 {dur}</span>',
    ])
    checks_html = "\n".join(_check_html(run_dir, r, regressed=(r.id in regressed_set)) for r in results)

    if failed:
        prompt_html = (
            '<details open><summary>失败项回喂 AI 的修复提示（已同时保存为 fix-prompt.md，可直接整段复制）</summary>'
            f"<pre>{html.escape(fix_prompt)}</pre></details>"
        )
    else:
        prompt_html = ""

    diag_rows = [
        f'<div class="diag-row"><b>项目目录</b>：{html.escape(str(cfg.project_dir))}</div>',
        f'<div class="diag-row"><b>配置文件</b>：{html.escape(str(cfg.path))}</div>',
        f'<div class="diag-row"><b>服务</b>：{html.escape(str(meta.get("service_desc") or ""))}</div>',
        f'<div class="diag-row"><b>浏览器</b>：{html.escape(str(meta.get("browser") or ""))}</div>',
    ]
    if baseline is not None:
        btime = f"（{baseline['started_at']}）" if baseline.get("started_at") else ""
        diag_rows.append(
            f'<div class="diag-row"><b>基线报告</b>：{html.escape(str(baseline.get("path") or ""))}{html.escape(btime)}</div>'
        )
    all_console = [(r.id, ce) for r in results for ce in r.console_errors]
    if all_console:
        diag_rows.append(f'<div class="diag-row"><b>浏览器控制台报错</b>（{len(all_console)} 条，仅作诊断，不单独判失败）</div><ul class="diag">')
        for cid, ce in all_console:
            diag_rows.append(f"<li>[{html.escape(cid)}] {html.escape(ce)}</li>")
        diag_rows.append("</ul>")
    else:
        diag_rows.append('<div class="diag-row"><b>浏览器控制台报错</b>：无</div>')
    all_network = [(r.id, ne) for r in results for ne in r.network_errors]
    if all_network:
        diag_rows.append(f'<div class="diag-row"><b>网络请求报错</b>（{len(all_network)} 条，仅作诊断，不单独判失败）</div><ul class="diag">')
        for cid, ne in all_network:
            diag_rows.append(f"<li>[{html.escape(cid)}] {html.escape(ne)}</li>")
        diag_rows.append("</ul>")
    else:
        diag_rows.append('<div class="diag-row"><b>网络请求报错</b>：无</div>')
    diag_html = "\n".join(diag_rows)

    tpl = Template(TEMPLATE_PATH.read_text(encoding="utf-8"))
    html_text = tpl.substitute(
        project=html.escape(cfg.project),
        subtitle=html.escape(subtitle),
        verdict_class=vcls,
        verdict_label=vlabel,
        summary=html.escape(summary),
        chips="".join(chips),
        checks_html=checks_html,
        prompt_html=prompt_html,
        diag_html=diag_html,
        footer_left=f"验收官 verify-officer v{__version__} · 只认证据，不认 AI 自述",
        footer_right=html.escape(str(run_dir)),
    )
    report_path.write_text(html_text, encoding="utf-8")

    return {
        "report_html": report_path, "report_json": json_path,
        "fix_prompt": prompt_path if failed else None,
        "verdict": verdict, "passed": passed, "failed": failed, "total": total,
    }
