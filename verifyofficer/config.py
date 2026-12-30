# -*- coding: utf-8 -*-
"""读取并校验 verify.yaml。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigError(Exception):
    """配置有问题，消息直接给用户看。"""


VALID_ACTIONS = {
    "goto", "click", "click_at", "fill", "press",
    "expect_text", "expect_absent", "expect_url", "upload",
    "wait", "screenshot",
}

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


@dataclass
class ServeConfig:
    url: str = ""
    dir: str | None = None
    port: int = 8088
    host: str = "127.0.0.1"
    command: str | None = None
    ready_timeout: float = 30.0


@dataclass
class BrowserConfig:
    width: int = 430
    height: int = 900
    locale: str = "zh-CN"
    headed: bool = False
    step_delay_ms: int = 250
    action_timeout: float = 6.0
    flutter_ready_timeout: float = 15.0


@dataclass
class AuthConfig:
    steps: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Check:
    id: str
    title: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    use_auth: bool = False


@dataclass
class RunConfig:
    path: Path
    project: str
    project_dir: Path
    serve: ServeConfig
    browser: BrowserConfig
    checks: list[Check]
    out_dir: Path
    auth: AuthConfig | None = None


def _to_float(v: Any, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _to_int(v: Any, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _require_text(step: dict, key: str, errs: list[str], where: str) -> None:
    val = step.get(key)
    if not isinstance(val, str) or not val.strip():
        errs.append(f"{where}：缺少非空的 {key}")


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _validate_optional_nth(step: dict, errs: list[str], where: str) -> None:
    if "nth" in step and step["nth"] is not None:
        nth = step["nth"]
        if isinstance(nth, bool) or not isinstance(nth, int) or nth < 1:
            errs.append(f"{where}：nth 必须是从 1 开始的整数")


def _substitute_env_value(value: Any, missing: list[str]) -> Any:
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            name = match.group(1)
            default = match.group(2)
            env_val = os.environ.get(name)
            if default is not None:
                return default if (env_val is None or env_val == "") else env_val
            if env_val is None:
                if name not in missing:
                    missing.append(name)
                return match.group(0)
            return env_val

        return _ENV_VAR_RE.sub(_repl, value)
    if isinstance(value, list):
        return [_substitute_env_value(item, missing) for item in value]
    if isinstance(value, dict):
        return {k: _substitute_env_value(v, missing) for k, v in value.items()}
    return value


def _expand_steps(
    steps: list[Any],
    macros: dict[str, list[dict[str, Any]]],
    errs: list[str],
    where: str,
    stack: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    for idx, st in enumerate(steps, start=1):
        sw = f"{where} 第 {idx} 步"
        if not isinstance(st, dict):
            errs.append(f"{sw}：必须是字典")
            continue
        if "use" in st:
            if st.get("action") is not None:
                errs.append(f"{sw}：不能同时指定 use 和 action")
                continue
            macro_name = st.get("use")
            if not isinstance(macro_name, str) or not macro_name.strip():
                errs.append(f"{sw}：use 必须是非空的宏名称")
                continue
            macro_name = macro_name.strip()
            if macro_name not in macros:
                avail = f"（可用宏：{', '.join(macros.keys())}）" if macros else "（当前未定义任何 macros）"
                errs.append(f"{sw}：引用了不存在的宏「{macro_name}」{avail}")
                continue
            if macro_name in stack:
                cycle = " -> ".join([*stack, macro_name])
                errs.append(f"{sw}：宏定义存在循环引用（{cycle}）")
                continue
            sub = _expand_steps(
                macros[macro_name],
                macros,
                errs,
                where=f"宏 {macro_name}",
                stack=(*stack, macro_name),
            )
            expanded.extend(sub)
        else:
            expanded.append(dict(st))
    return expanded


def _validate_step(
    st: dict[str, Any],
    errs: list[str],
    sw: str,
    project_dir: Path,
) -> None:
    action = st.get("action")
    if action not in VALID_ACTIONS:
        errs.append(
            f"{sw}：不支持的 action「{action}」，可用：{', '.join(sorted(VALID_ACTIONS))}"
        )
        return
    if action == "click":
        _require_text(st, "text", errs, sw)
        _validate_optional_nth(st, errs, sw)
    elif action == "fill":
        _require_text(st, "text", errs, sw)
        val = st.get("value")
        if "value" not in st or val is None or isinstance(val, bool) or not isinstance(val, (str, int, float)):
            errs.append(f"{sw}：fill 需要字符串 value")
        if "clear" in st and st["clear"] is not None and not isinstance(st["clear"], bool):
            errs.append(f"{sw}：clear 必须是布尔值")
        _validate_optional_nth(st, errs, sw)
    elif action == "press":
        _require_text(st, "key", errs, sw)
    elif action == "expect_text":
        _require_text(st, "text", errs, sw)
    elif action == "expect_absent":
        _require_text(st, "text", errs, sw)
        if "for_ms" in st and st["for_ms"] is not None:
            if not _is_number(st["for_ms"]) or st["for_ms"] < 0:
                errs.append(f"{sw}：for_ms 必须是非负数字")
    elif action == "expect_url":
        has_contains = "contains" in st and st["contains"] is not None
        has_equals = "equals" in st and st["equals"] is not None
        if not has_contains and not has_equals:
            errs.append(f"{sw}：expect_url 需要非空的 contains 或 equals")
        if has_contains:
            _require_text(st, "contains", errs, sw)
        if has_equals:
            _require_text(st, "equals", errs, sw)
        if "timeout" in st and st["timeout"] is not None:
            if not _is_number(st["timeout"]) or st["timeout"] < 0:
                errs.append(f"{sw}：timeout 必须是非负数字")
    elif action == "upload":
        _require_text(st, "file", errs, sw)
        file_val = st.get("file")
        if isinstance(file_val, str) and file_val.strip():
            fp = Path(file_val.strip()).expanduser()
            if not fp.is_absolute():
                fp = (project_dir / fp).resolve()
            else:
                fp = fp.resolve()
            if not fp.is_file():
                errs.append(f"{sw}：upload 指定的文件不存在：{fp}")
        if "selector" in st and st["selector"] is not None:
            _require_text(st, "selector", errs, sw)
        _validate_optional_nth(st, errs, sw)
    elif action == "click_at":
        if not _is_number(st.get("x")) or not _is_number(st.get("y")):
            errs.append(f"{sw}：click_at 需要数字 x 和 y")
    elif action == "wait":
        if not _is_number(st.get("ms")) or st.get("ms") < 0:
            errs.append(f"{sw}：wait 需要非负数字 ms")


def load_config(path: str | Path) -> RunConfig:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise ConfigError(f"找不到配置文件：{p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"YAML 格式错误：{e}") from e
    if not isinstance(raw, dict):
        raise ConfigError("配置文件内容必须是一个 YAML 字典（至少包含 serve 和 checks）")

    missing_env: list[str] = []
    raw = _substitute_env_value(raw, missing_env)
    if missing_env:
        raise ConfigError(
            f"配置引用了未设置的环境变量：{', '.join(missing_env)}"
            "（请在运行前设置环境变量，或使用 ${VAR:-默认值} 语法）"
        )

    errs: list[str] = []

    cfg_dir = p.parent
    project_dir_raw = raw.get("project_dir") or "."
    project_dir = Path(str(project_dir_raw)).expanduser()
    if not project_dir.is_absolute():
        project_dir = (cfg_dir / project_dir).resolve()
    project = str(raw.get("project") or project_dir.name)

    # ---- serve ----
    serve_raw = raw.get("serve")
    if not isinstance(serve_raw, dict):
        errs.append("缺少 serve 段（需要 dir 或 command 指定怎么把项目跑起来）")
        serve = ServeConfig()
    else:
        host = str(serve_raw.get("host") or "127.0.0.1")
        port = _to_int(serve_raw.get("port"), 8088)
        sdir = serve_raw.get("dir")
        command = serve_raw.get("command")
        if not sdir and not command:
            errs.append("serve 里至少要有 dir（静态目录）或 command（启动命令）之一")
        url = str(serve_raw.get("url") or f"http://{host}:{port}/")
        serve = ServeConfig(
            url=url,
            dir=str(sdir) if sdir else None,
            port=port,
            host=host,
            command=str(command) if command else None,
            ready_timeout=_to_float(serve_raw.get("ready_timeout"), 30.0),
        )

    # ---- browser ----
    b = raw.get("browser") or {}
    if not isinstance(b, dict):
        errs.append("browser 段必须是字典")
        b = {}
    browser = BrowserConfig(
        width=_to_int(b.get("width"), 430),
        height=_to_int(b.get("height"), 900),
        locale=str(b.get("locale") or "zh-CN"),
        headed=bool(b.get("headed", False)),
        step_delay_ms=_to_int(b.get("step_delay_ms"), 250),
        action_timeout=_to_float(b.get("action_timeout"), 6.0),
        flutter_ready_timeout=_to_float(b.get("flutter_ready_timeout"), 15.0),
    )

    # ---- macros ----
    macros_raw = raw.get("macros")
    macros: dict[str, list[dict[str, Any]]] = {}
    if macros_raw is not None:
        if not isinstance(macros_raw, dict):
            errs.append("macros 段必须是字典（键为宏名称，值为步骤列表）")
        else:
            for mname, msteps in macros_raw.items():
                if not isinstance(mname, str) or not mname.strip():
                    errs.append("macros 中存在非法的空宏名称")
                    continue
                if not isinstance(msteps, list) or not msteps:
                    errs.append(f"宏「{mname}」：步骤列表不能为空")
                    continue
                valid_list: list[dict[str, Any]] = []
                for idx, st in enumerate(msteps, start=1):
                    if not isinstance(st, dict):
                        errs.append(f"宏「{mname}」第 {idx} 步：必须是字典")
                    else:
                        valid_list.append(dict(st))
                macros[mname.strip()] = valid_list

    # ---- auth ----
    auth_cfg: AuthConfig | None = None
    auth_raw = raw.get("auth")
    if auth_raw is not None:
        if not isinstance(auth_raw, dict):
            errs.append("auth 段必须是字典（至少包含 steps 步骤列表）")
        else:
            auth_steps = auth_raw.get("steps")
            if not isinstance(auth_steps, list) or not auth_steps:
                errs.append("auth.steps 必须是非空步骤列表")
            else:
                expanded_auth = _expand_steps(auth_steps, macros, errs, where="auth")
                for j, st in enumerate(expanded_auth, start=1):
                    _validate_step(st, errs, sw=f"auth 第 {j} 步", project_dir=project_dir)
                auth_cfg = AuthConfig(steps=expanded_auth)

    # ---- checks ----
    checks_raw = raw.get("checks")
    checks: list[Check] = []
    if not isinstance(checks_raw, list) or not checks_raw:
        errs.append("checks 必须是非空列表：至少写一条验收点")
    else:
        seen: set[str] = set()
        for i, c in enumerate(checks_raw, start=1):
            where = f"第 {i} 条验收点"
            if not isinstance(c, dict):
                errs.append(f"{where} 必须是字典")
                continue
            cid = str(c.get("id") or f"check-{i}").strip()
            if cid in seen:
                errs.append(f"{where}：id 重复（{cid}）")
            seen.add(cid)
            title = str(c.get("title") or cid).strip()

            # tags
            tags_raw = c.get("tags")
            tags: list[str] = []
            if tags_raw is not None:
                if not isinstance(tags_raw, list):
                    errs.append(f"验收点 {cid}：tags 必须是字符串列表")
                else:
                    for t in tags_raw:
                        if not isinstance(t, str) or not t.strip():
                            errs.append(f"验收点 {cid}：tags 中的每个元素必须是非空字符串")
                        else:
                            ts = t.strip()
                            if ts not in tags:
                                tags.append(ts)

            # use_auth
            use_auth_raw = c.get("use_auth", False)
            if not isinstance(use_auth_raw, bool):
                errs.append(f"验收点 {cid}：use_auth 必须是布尔值（true/false）")
                use_auth = False
            else:
                use_auth = use_auth_raw
            if use_auth and auth_cfg is None and auth_raw is None:
                errs.append(f"验收点 {cid}：设置了 use_auth: true，但配置顶层未定义 auth 段")

            steps = c.get("steps")
            if not isinstance(steps, list) or not steps:
                errs.append(f"验收点 {cid}：steps 不能为空")
                continue
            expanded_steps = _expand_steps(steps, macros, errs, where=f"验收点 {cid}")
            for j, st in enumerate(expanded_steps, start=1):
                _validate_step(st, errs, sw=f"验收点 {cid} 第 {j} 步", project_dir=project_dir)
            checks.append(
                Check(
                    id=cid,
                    title=title,
                    steps=expanded_steps,
                    tags=tags,
                    use_auth=use_auth,
                )
            )

    if errs:
        raise ConfigError("配置有误：\n" + "\n".join(f"  - {e}" for e in errs))

    out_raw = raw.get("out_dir") or ".verify/runs"
    out_dir = Path(str(out_raw)).expanduser()
    if not out_dir.is_absolute():
        out_dir = (project_dir / out_dir).resolve()

    return RunConfig(
        path=p,
        project=project,
        project_dir=project_dir,
        serve=serve,
        browser=browser,
        checks=checks,
        out_dir=out_dir,
        auth=auth_cfg,
    )
