# -*- coding: utf-8 -*-
"""一键初始化 verify.yaml：自动识别项目类型并输出下一步引导与 AI 强制验收规则。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .config import ConfigError


@dataclass
class InitResult:
    project_type: str
    type_label: str
    config_path: Path
    url: str


def detect_project_type(target_dir: Path) -> tuple[str, str]:
    """根据目录结构自动探测项目类型，返回 (类型码, 中文描述)。"""
    if (target_dir / "pubspec.yaml").is_file() or (target_dir / "build" / "web").is_dir():
        return "flutter", "Flutter Web 项目"
    if (target_dir / "package.json").is_file():
        return "frontend", "前端 Node / Web 项目"
    if (target_dir / "pyproject.toml").is_file() or (target_dir / "requirements.txt").is_file():
        return "python", "Python Web 项目"
    return "generic", "通用 Web 项目"


def _detect_frontend_command(target_dir: Path) -> tuple[str, int]:
    pkg_path = target_dir / "package.json"
    if pkg_path.is_file():
        try:
            data = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
            scripts = data.get("scripts") if isinstance(data, dict) else None
            if isinstance(scripts, dict):
                if "dev" in scripts:
                    dev_script = str(scripts["dev"])
                    port = 3000 if "next" in dev_script.lower() else 5173
                    return "npm run dev", port
                if "start" in scripts:
                    return "npm start", 3000
        except Exception:
            pass
    return "npm run dev", 5173


def render_template(
    target_dir: Path,
    project_type: str,
    url_override: str | None = None,
) -> tuple[str, str]:
    """生成带中文注释的 verify.yaml 内容与默认/实际 URL。"""
    project_name = target_dir.name or "我的项目"

    if project_type == "flutter":
        url = url_override or "http://127.0.0.1:8088/"
        serve_block = f"""serve:
  # 直接托管 Flutter Web 构建产物；如该地址已有服务在跑会自动复用
  # 构建示例：flutter build web --profile
  dir: build/web
  host: 127.0.0.1
  port: 8088
  url: {url}
  ready_timeout: 20"""
        browser_block = """browser:
  width: 430
  height: 900
  locale: zh-CN
  headed: false
  step_delay_ms: 300
  action_timeout: 6
  flutter_ready_timeout: 15"""
    elif project_type == "frontend":
        cmd, port = _detect_frontend_command(target_dir)
        url = url_override or f"http://127.0.0.1:{port}/"
        serve_block = f"""serve:
  # 前端开发服务命令（如该地址已有服务在跑会自动复用；也可改为 dir: dist 托管构建产物）
  # 示例：npm run dev / pnpm dev / npx vite --port {port}
  command: {cmd}
  host: 127.0.0.1
  port: {port}
  url: {url}
  ready_timeout: 30"""
        browser_block = """browser:
  width: 1280
  height: 800
  locale: zh-CN
  headed: false
  step_delay_ms: 250
  action_timeout: 6"""
    elif project_type == "python":
        url = url_override or "http://127.0.0.1:8000/"
        serve_block = f"""serve:
  # Python Web 服务启动命令（按实际框架替换为 uvicorn / flask / manage.py runserver）
  # FastAPI 示例：uvicorn app.main:app --host 127.0.0.1 --port 8000
  # Flask 示例：flask run --host 127.0.0.1 --port 8000
  # Django 示例：python manage.py runserver 127.0.0.1:8000
  command: python -m http.server 8000 --bind 127.0.0.1
  host: 127.0.0.1
  port: 8000
  url: {url}
  ready_timeout: 25"""
        browser_block = """browser:
  width: 1280
  height: 800
  locale: zh-CN
  headed: false
  step_delay_ms: 250
  action_timeout: 6"""
    else:
        url = url_override or "http://127.0.0.1:8088/"
        serve_block = f"""serve:
  # 静态目录托管（或改为 command: "你的启动命令"）
  dir: .
  host: 127.0.0.1
  port: 8088
  url: {url}
  ready_timeout: 20"""
        browser_block = """browser:
  width: 1280
  height: 800
  locale: zh-CN
  headed: false
  step_delay_ms: 250
  action_timeout: 6"""

    yaml_text = f"""# 验收官配置（由 verify-officer init 自动生成）
# 1. 先跑页面探测，拿到真实文案与可交互元素：
#    python -m verifyofficer inspect -c verify.yaml
# 2. 再执行验收并生成带截图的报告：
#    python -m verifyofficer run -c verify.yaml --open
project: {project_name}
project_dir: .

{serve_block}

{browser_block}

# 可选：步骤宏（在 checks[*].steps 中用 `- use: <宏名>` 复用，例如登录前置步骤）
# 支持 ${{VAR}} 与 ${{VAR:-默认值}} 环境变量替换
macros:
  open_home:
    - action: goto
  # login:
  #   - action: goto
  #     url: /login
  #   - action: fill
  #     text: 用户名
  #     value: "${{TEST_USER:-demo}}"
  #   - action: fill
  #     text: 密码
  #     value: "${{TEST_PASS}}"
  #   - action: click
  #     text: 登录
  #   - action: expect_url
  #     contains: /dashboard

checks:
  - id: home-smoke
    title: 首页可正常打开且无致命报错
    steps:
      - use: open_home
      # 建议运行 `python -m verifyofficer inspect -c verify.yaml` 后，将下面文案替换为页面真实文字
      - action: expect_absent
        text: Application error
        for_ms: 1000
      # 路由跳转校验示例：
      # - action: expect_url
      #   contains: /
      # 文件上传示例：
      # - action: upload
      #   file: tests/fixtures/demo.txt
      #   selector: input[type="file"]
"""
    return yaml_text, url


def init_project(
    target: str | Path = ".",
    *,
    url: str | None = None,
    force: bool = False,
) -> InitResult:
    """在目标目录生成 verify.yaml，已存在且未传 force 时抛出 ConfigError。"""
    target_dir = Path(target).expanduser().resolve()
    if not target_dir.exists() or not target_dir.is_dir():
        raise ConfigError(f"目标目录不存在或不是文件夹：{target_dir}")

    config_path = target_dir / "verify.yaml"
    if config_path.exists() and not force:
        raise ConfigError(
            f"配置文件已存在：{config_path}\n"
            "为防止误覆盖，已中止生成；如需覆盖请加上 --force 参数。"
        )

    ptype, label = detect_project_type(target_dir)
    content, resolved_url = render_template(target_dir, ptype, url_override=url)
    config_path.write_text(content, encoding="utf-8")
    return InitResult(
        project_type=ptype,
        type_label=label,
        config_path=config_path,
        url=resolved_url,
    )


def format_init_guide(res: InitResult) -> str:
    cfg = str(res.config_path)
    cfg_arg = f'"{cfg}"' if " " in cfg else cfg
    return f"""[OK] 已识别为：{res.type_label}
[OK] 已生成配置：{cfg}

下一步引导：
  1. 自检环境与配置：
     python -m verifyofficer doctor -c {cfg_arg}
  2. 探测页面真实文案与按钮（避免瞎编验收步骤）：
     python -m verifyofficer inspect -c {cfg_arg}
  3. 执行验收并查看带截图报告：
     python -m verifyofficer run -c {cfg_arg} --open

--- AI 强制验收规则（可直接复制到 AGENTS.md 或反重力系统提示词） ---
> 【强制编码验收规则】
> 每次完成功能开发或 Bug 修复后，禁止仅凭自述汇报“已完成/已修复”。
> 必须先调用 `verify_run`（或执行 `python -m verifyofficer run -c verify.yaml`）完成端到端真实浏览器验收：
> 1. 若存在未通过项或回归告警（`regressed_ids` 非空），必须按报告证据与截图逐条修复并重新验收；
> 2. 直到全部验收点通过（全绿、零回归）后，才允许向用户交付并附上报告路径。
"""
