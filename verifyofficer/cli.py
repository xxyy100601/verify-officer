# -*- coding: utf-8 -*-
"""命令行入口：verify-officer init / run / ui / inspect / doctor / mcp。"""
from __future__ import annotations

import argparse
import sys
import webbrowser
from pathlib import Path

from . import __version__
from .config import ConfigError, load_config
from .engine import StepFailure
from .init_cmd import format_init_guide, init_project
from .inspect import format_inspect_json, format_inspect_markdown, inspect_page
from .mcp_server import run_mcp_server
from .runner import (
    RunError,
    doctor_check,
    find_latest_failed_ids,
    run_config,
    select_checks,
)
from .server import ServerError
from .ui_server import serve_ui


def _fix_console() -> None:
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(errors="replace")
        except Exception:
            pass


def cmd_run(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"[配置错误] {e}", file=sys.stderr)
        return 2

    selector_count = sum(
        1 for flag in (args.only is not None, args.failed_only, args.tag is not None) if flag
    )
    if selector_count > 1:
        print("[配置错误] --only、--failed-only 和 --tag 不能同时使用，请只选一种过滤方式", file=sys.stderr)
        return 2
    if args.baseline is not None and args.no_baseline:
        print("[配置错误] --baseline 和 --no-baseline 不能同时使用，请二选一", file=sys.stderr)
        return 2

    only_ids: list[str] | None = None
    tags: list[str] | None = None
    if args.only is not None:
        only_ids = [item.strip() for item in args.only.split(",") if item.strip()]
        try:
            select_checks(cfg, only_ids=only_ids)
        except ConfigError as e:
            print(f"[配置错误] {e}", file=sys.stderr)
            return 2
    elif args.tag is not None:
        tags = [item.strip() for item in args.tag.split(",") if item.strip()]
        try:
            select_checks(cfg, tags=tags)
        except ConfigError as e:
            print(f"[配置错误] {e}", file=sys.stderr)
            return 2
    elif args.failed_only:
        root = Path(args.out).expanduser().resolve() if args.out else cfg.out_dir
        latest_report, failed_ids = find_latest_failed_ids(root)
        if latest_report is None:
            print(f"提示：{root} 下没有找到历史验收记录（report.json），无需重跑失败项。")
            return 0
        if not failed_ids:
            print(f"提示：最近一次验收（{latest_report.parent.name}）已全部通过，没有需要重跑的失败项。")
            return 0
        valid_ids = {c.id for c in cfg.checks}
        existing = [cid for cid in failed_ids if cid in valid_ids]
        missing = [cid for cid in failed_ids if cid not in valid_ids]
        if missing:
            print(f"提示：上次失败项中以下 id 已不在当前配置中，已跳过：{', '.join(missing)}")
        if not existing:
            print("提示：上次未通过的验收点均已不在当前配置中，无需重跑。")
            return 0
        print(
            f"按上次验收记录（{latest_report.parent.name}），"
            f"仅重跑未通过的 {len(existing)} 项：{', '.join(existing)}"
        )
        only_ids = existing

    try:
        outcome = run_config(
            cfg,
            out_dir=args.out,
            headed=True if args.headed else None,
            only_ids=only_ids,
            tags=tags,
            baseline=args.baseline,
            no_baseline=args.no_baseline,
        )
    except ConfigError as e:
        print(f"[配置错误] {e}", file=sys.stderr)
        return 2
    except ServerError as e:
        print(f"[服务失败] {e}", file=sys.stderr)
        return 2
    except RunError as e:
        print(f"[运行失败] {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    if args.open:
        try:
            webbrowser.open(outcome.report_html.resolve().as_uri())
        except Exception:
            pass
    return 0 if outcome.failed == 0 else 1


def cmd_inspect(args: argparse.Namespace) -> int:
    try:
        data = inspect_page(
            config_path=args.config,
            url=args.url,
            width=args.width,
            height=args.height,
            headed=args.headed,
        )
    except ConfigError as e:
        print(f"[配置错误] {e}", file=sys.stderr)
        return 2
    except ServerError as e:
        print(f"[服务失败] {e}", file=sys.stderr)
        return 2
    except (RunError, StepFailure) as e:
        print(f"[探测失败] {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130

    text = format_inspect_json(data) if args.as_json else format_inspect_markdown(data)
    if args.out:
        out_path = Path(args.out).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(f"探测结果已保存：{out_path}")
    else:
        print(text, end="")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    info = doctor_check(args.config)
    print(f"验收官 doctor · v{info['version']}")
    py = info["python"]
    print(f"[OK]   Python {py['version']}  ({py['executable']})")

    pw = info["playwright"]
    if not pw["installed"]:
        print("[FAIL] 没装 playwright：python -m pip install playwright")
        return 1
    print(f"[OK]   playwright {pw['version']}")

    br = info["browser"]
    if br["ok"]:
        print(f"[OK]   浏览器可驱动：{br['name']} {br['version']}")
    else:
        print(f"[FAIL] {br['error']}")

    cfg = info["config"]
    if cfg is not None:
        if cfg["ok"]:
            print(
                f"[OK]   配置可读：{cfg['project']}，{cfg['checks_count']} 条验收点，"
                f"项目目录 {cfg['project_dir']}"
            )
        else:
            print(f"[FAIL] 配置有误：{cfg['error']}")
    return 0 if info["ok"] else 1


def cmd_init(args: argparse.Namespace) -> int:
    try:
        res = init_project(args.target, url=args.url, force=args.force)
    except ConfigError as e:
        print(f"[配置错误] {e}", file=sys.stderr)
        return 2
    print(format_init_guide(res), end="")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    try:
        return serve_ui(
            args.config,
            port=args.port,
            open_browser=not args.no_open,
        )
    except ConfigError as e:
        print(f"[配置错误] {e}", file=sys.stderr)
        return 2
    except RunError as e:
        print(f"[启动失败] {e}", file=sys.stderr)
        return 2


def cmd_mcp(_args: argparse.Namespace) -> int:
    return run_mcp_server()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="verify-officer",
        description="验收官：给用 AI 写代码的人用的编码验收工具——只认证据，不认 AI 自述。",
    )
    p.add_argument("--version", action="version", version=f"verify-officer {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    pinit = sub.add_parser("init", help="自动识别项目类型并一键生成 verify.yaml")
    pinit.add_argument("target", nargs="?", default=".", help="目标项目目录（默认当前目录）")
    pinit.add_argument("--url", default=None, help="预设被测服务 URL（例如 http://127.0.0.1:3000/）")
    pinit.add_argument("--force", action="store_true", help="目标目录已有 verify.yaml 时强制覆盖")
    pinit.set_defaults(func=cmd_init)

    pr = sub.add_parser("run", help="按 verify.yaml 跑一遍验收并生成报告")
    pr.add_argument("-c", "--config", default="verify.yaml", help="配置文件路径（默认 ./verify.yaml）")
    pr.add_argument("--out", default=None, help="这次验收产物放哪（默认写到配置里的 out_dir）")
    pr.add_argument("--headed", action="store_true", help="弹出浏览器窗口看着它跑（默认无头）")
    pr.add_argument("--open", action="store_true", help="跑完自动打开 HTML 报告")
    pr.add_argument("--only", default=None, help="只运行指定 id 的验收点，逗号分隔（如 home,stats）")
    pr.add_argument("--tag", default=None, help="只运行命中指定标签的验收点，逗号分隔（如 smoke,auth）")
    pr.add_argument("--failed-only", action="store_true", help="只重跑最近一次报告中未通过的验收点")
    pr.add_argument("--baseline", default=None, help="手动指定基线 report.json 路径用于回归对比")
    pr.add_argument("--no-baseline", action="store_true", help="关闭自动基线对比")
    pr.set_defaults(func=cmd_run)

    pi = sub.add_parser("inspect", help="探测页面模式、可见文本与可交互元素（方便生成 verify.yaml）")
    pi.add_argument("-c", "--config", default=None, help="复用 verify.yaml 中的 serve 与 browser 配置")
    pi.add_argument("--url", default=None, help="直接指定要探测的页面地址（可与 -c 组合覆盖路径）")
    pi.add_argument("--width", type=int, default=None, help="视口宽度（默认复用配置或 430）")
    pi.add_argument("--height", type=int, default=None, help="视口高度（默认复用配置或 900）")
    pi.add_argument("--headed", action="store_true", help="有头模式打开浏览器")
    pi.add_argument("--json", dest="as_json", action="store_true", help="输出 JSON 格式（默认输出 Markdown）")
    pi.add_argument("--out", default=None, help="将探测结果保存到指定文件")
    pi.set_defaults(func=cmd_inspect)

    pd = sub.add_parser("doctor", help="自检环境与配置")
    pd.add_argument("-c", "--config", default=None, help="顺便校验这份配置")
    pd.set_defaults(func=cmd_doctor)

    pu = sub.add_parser("ui", help="启动本地可视化控制台（查看历史趋势、基线截图对比、按钮触发复测）")
    pu.add_argument("-c", "--config", default="verify.yaml", help="配置文件路径（默认 ./verify.yaml）")
    pu.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765，占用时自动顺延）")
    pu.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器，仅打印访问地址")
    pu.set_defaults(func=cmd_ui)

    pm = sub.add_parser("mcp", help="以 stdio 模式启动 MCP Server（需安装可选依赖 mcp）")
    pm.set_defaults(func=cmd_mcp)
    return p


def main(argv: list[str] | None = None) -> int:
    _fix_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
