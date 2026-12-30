# -*- coding: utf-8 -*-
"""verify-officer 本地可视化控制台服务端（仅绑定 127.0.0.1，零第三方依赖）。"""
from __future__ import annotations

import json
import mimetypes
import re
import threading
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from . import __version__
from .config import ConfigError, RunConfig, load_config
from .runner import (
    RunError,
    _run_dir_sort_key,
    find_latest_failed_ids,
    run_config,
    select_checks,
)
from .server import ServerError

UI_TEMPLATE_PATH = Path(__file__).parent / "templates" / "ui.html"
_MAX_JOB_LOGS = 2000


def _is_safe_segment(seg: str) -> bool:
    if not seg or seg in (".", ".."):
        return False
    if "/" in seg or "\\" in seg or "\x00" in seg:
        return False
    return True


def _safe_under(root: Path, *segments: str) -> Path | None:
    """严格路径穿越防护：每个路径段均禁止含分隔符/..，且 resolve() 后必须位于 root 内。"""
    root_resolved = root.expanduser().resolve()
    cur = root_resolved
    for seg in segments:
        if not _is_safe_segment(seg):
            return None
        cur = cur / seg
    try:
        resolved = cur.resolve()
        if not resolved.is_relative_to(root_resolved):
            return None
        return resolved
    except Exception:
        return None


def _list_runs(out_dir: Path) -> list[dict[str, Any]]:
    root = out_dir.expanduser().resolve()
    if not root.is_dir():
        return []
    candidates: list[Path] = []
    for child in root.iterdir():
        if child.is_dir():
            rp = child / "report.json"
            if rp.is_file():
                candidates.append(rp)
    candidates.sort(key=_run_dir_sort_key, reverse=True)

    runs: list[dict[str, Any]] = []
    for rp in candidates:
        try:
            data = json.loads(rp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        run_dir = rp.parent
        baseline = data.get("baseline") if isinstance(data.get("baseline"), dict) else None
        regressed = (baseline.get("regressed") if baseline else None) or []
        runs.append({
            "id": run_dir.name,
            "started_at": str(data.get("started_at") or ""),
            "verdict": str(data.get("verdict") or "unknown"),
            "passed": int(data.get("passed") or 0),
            "failed": int(data.get("failed") or 0),
            "total": int(data.get("total") or 0),
            "partial": bool(data.get("partial", False)),
            "regressed_count": len(regressed) if isinstance(regressed, list) else 0,
            "duration_ms": int(data.get("duration_ms") or 0),
            "has_fix_prompt": (run_dir / "fix-prompt.md").is_file(),
            "has_report_html": (run_dir / "report.html").is_file(),
        })
    return runs


def _extract_check_shot_name(run_dir: Path, check_dict: dict[str, Any]) -> str | None:
    """提取某条 check 最具代表性的截图文件名（验证在 run_dir/shots 内真实存在）。"""
    candidates: list[str] = []
    if check_dict.get("final_shot"):
        candidates.append(str(check_dict["final_shot"]))
    failure = check_dict.get("failure")
    if isinstance(failure, dict) and failure.get("shot"):
        candidates.append(str(failure["shot"]))
    shots = check_dict.get("shots") or []
    for s in reversed(shots):
        if isinstance(s, dict) and s.get("path"):
            candidates.append(str(s["path"]))
    for rel in candidates:
        fname = Path(rel).name
        fp = _safe_under(run_dir, "shots", fname)
        if fp is not None and fp.is_file():
            return fname
    return None


def _find_baseline_for_run(
    out_dir: Path, cur_rp: Path, cur_data: dict[str, Any]
) -> tuple[str | None, dict[str, Any] | None]:
    """寻找本次 run 对应的基线 run_id 与 report.json 数据（用于基线截图配对）。"""
    root = out_dir.expanduser().resolve()
    baseline = cur_data.get("baseline")
    if isinstance(baseline, dict) and baseline.get("path"):
        try:
            bp = Path(str(baseline["path"])).expanduser().resolve()
            if bp.is_file() and bp.is_relative_to(root):
                bdata = json.loads(bp.read_text(encoding="utf-8"))
                if isinstance(bdata, dict) and isinstance(bdata.get("checks"), list):
                    return bp.parent.name, bdata
        except Exception:
            pass

    # 若该次报告未记录 baseline 字段，则在更早的历史记录中找最近一次全量通过的记录
    cur_key = _run_dir_sort_key(cur_rp)
    earlier: list[Path] = []
    for child in root.iterdir():
        if not child.is_dir() or child.resolve() == cur_rp.parent.resolve():
            continue
        rp = child / "report.json"
        if rp.is_file() and _run_dir_sort_key(rp) < cur_key:
            earlier.append(rp)
    earlier.sort(key=_run_dir_sort_key, reverse=True)
    for rp in earlier:
        try:
            bdata = json.loads(rp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (
            isinstance(bdata, dict)
            and bdata.get("verdict") == "passed"
            and bdata.get("partial") is not True
            and isinstance(bdata.get("checks"), list)
        ):
            return rp.parent.name, bdata
    return None, None


def _get_run_detail(out_dir: Path, run_id: str) -> dict[str, Any] | None:
    run_dir = _safe_under(out_dir, run_id)
    if run_dir is None or not run_dir.is_dir():
        return None
    rp = run_dir / "report.json"
    if not rp.is_file():
        return None
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    base_run_id, base_data = _find_baseline_for_run(out_dir, rp, data)
    base_shots: dict[str, str] = {}
    if base_run_id and base_data:
        base_dir = _safe_under(out_dir, base_run_id)
        if base_dir is not None:
            for bc in base_data.get("checks") or []:
                if not isinstance(bc, dict) or not bc.get("id"):
                    continue
                fname = _extract_check_shot_name(base_dir, bc)
                if fname:
                    base_shots[str(bc["id"])] = (
                        f"/api/runs/{quote(base_run_id, safe='')}/shots/{quote(fname, safe='')}"
                    )

    baseline_obj = data.get("baseline") if isinstance(data.get("baseline"), dict) else None
    regressed_set = set((baseline_obj.get("regressed") if baseline_obj else None) or [])

    enriched_checks: list[dict[str, Any]] = []
    for chk in data.get("checks") or []:
        if not isinstance(chk, dict):
            continue
        item = dict(chk)
        cid = str(item.get("id") or "")
        shot_items: list[dict[str, Any]] = []
        for s in item.get("shots") or []:
            if not isinstance(s, dict) or not s.get("path"):
                continue
            fname = Path(str(s["path"])).name
            fp = _safe_under(run_dir, "shots", fname)
            if fp is not None and fp.is_file():
                s_copy = dict(s)
                s_copy["url"] = (
                    f"/api/runs/{quote(run_id, safe='')}/shots/{quote(fname, safe='')}"
                )
                shot_items.append(s_copy)
        item["shots"] = shot_items

        cur_fname = _extract_check_shot_name(run_dir, item)
        item["current_shot_url"] = (
            f"/api/runs/{quote(run_id, safe='')}/shots/{quote(cur_fname, safe='')}"
            if cur_fname
            else None
        )
        item["baseline_shot_url"] = base_shots.get(cid)
        item["regressed"] = cid in regressed_set
        enriched_checks.append(item)

    result = dict(data)
    result["run_id"] = run_id
    result["checks"] = enriched_checks
    result["has_fix_prompt"] = (run_dir / "fix-prompt.md").is_file()
    result["has_report_html"] = (run_dir / "report.html").is_file()
    result["baseline_run_id"] = base_run_id
    result["baseline_started_at"] = (
        str(base_data.get("started_at") or "") if base_data else ""
    )
    return result


class JobConflictError(Exception):
    pass


class JobManager:
    """单任务并发锁 + 后台执行线程 + 实时日志缓冲。"""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path.expanduser().resolve()
        self._lock = threading.Lock()
        self._status = "idle"
        self._mode = ""
        self._headed = False
        self._started_at = ""
        self._finished_at = ""
        self._finished_run_id: str | None = None
        self._verdict: str | None = None
        self._error: str | None = None
        self._logs: list[str] = []
        self._thread: threading.Thread | None = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status,
                "mode": self._mode,
                "headed": self._headed,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "finished_run_id": self._finished_run_id,
                "verdict": self._verdict,
                "error": self._error,
                "logs": list(self._logs),
            }

    def _append_log(self, msg: str) -> None:
        with self._lock:
            for line in str(msg).splitlines() or [""]:
                self._logs.append(line)
            if len(self._logs) > _MAX_JOB_LOGS:
                self._logs = self._logs[-_MAX_JOB_LOGS:]

    def start(
        self,
        *,
        mode: str = "all",
        only_ids: list[str] | None = None,
        tags: list[str] | None = None,
        headed: bool = False,
    ) -> dict[str, Any]:
        mode = (mode or "all").strip().lower()
        if mode not in ("all", "smoke", "failed", "only"):
            raise ConfigError(f"不支持的运行模式：{mode}（可选：all / smoke / failed / only）")

        cfg = load_config(self.config_path)
        resolved_only: list[str] | None = None
        resolved_tags: list[str] | None = None
        pre_note = ""

        if mode == "smoke":
            resolved_tags = list(tags) if tags else ["smoke"]
            select_checks(cfg, tags=resolved_tags)
        elif mode == "only":
            if not only_ids or not isinstance(only_ids, list):
                raise ConfigError("mode=only 时必须提供非空的 only_ids 列表")
            resolved_only = [str(x).strip() for x in only_ids if str(x).strip()]
            select_checks(cfg, only_ids=resolved_only)
        elif mode == "failed":
            latest_rp, failed_ids = find_latest_failed_ids(cfg.out_dir)
            if latest_rp is None:
                return {
                    "started": False,
                    "message": "暂无历史验收记录，没有需要重跑的失败项。",
                }
            if not failed_ids:
                return {
                    "started": False,
                    "message": f"最近一次验收（{latest_rp.parent.name}）已全部通过，无需重跑失败项。",
                }
            valid_ids = {c.id for c in cfg.checks}
            existing = [cid for cid in failed_ids if cid in valid_ids]
            if not existing:
                return {
                    "started": False,
                    "message": "上次未通过的验收点均已不在当前配置中，无需重跑。",
                }
            resolved_only = existing
            pre_note = (
                f"按上次记录（{latest_rp.parent.name}）重跑未通过的 {len(existing)} 项："
                f"{', '.join(existing)}"
            )
        else:
            if tags:
                resolved_tags = [str(t).strip() for t in tags if str(t).strip()]
                select_checks(cfg, tags=resolved_tags)

        with self._lock:
            if self._status == "running":
                raise JobConflictError("当前已有验收任务正在运行，请等待本次完成后再触发。")
            self._status = "running"
            self._mode = mode
            self._headed = bool(headed)
            self._started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._finished_at = ""
            self._finished_run_id = None
            self._verdict = None
            self._error = None
            self._logs = [pre_note] if pre_note else []

        def _worker() -> None:
            try:
                outcome = run_config(
                    cfg,
                    log=self._append_log,
                    headed=bool(headed),
                    only_ids=resolved_only,
                    tags=resolved_tags,
                )
                with self._lock:
                    self._status = "done"
                    self._finished_run_id = outcome.run_dir.name
                    self._verdict = outcome.verdict
                    self._finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            except (ConfigError, ServerError, RunError, Exception) as e:  # noqa: BLE001
                self._append_log(f"[执行失败] {e}")
                with self._lock:
                    self._status = "error"
                    self._error = str(e)
                    self._finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        t = threading.Thread(target=_worker, name="verify-officer-ui-job", daemon=True)
        with self._lock:
            self._thread = t
        t.start()
        return {"started": True, "job": self.snapshot()}


class UIHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], config_path: Path, cfg: RunConfig) -> None:
        self.config_path = config_path.expanduser().resolve()
        self.initial_cfg = cfg
        self.jobs = JobManager(self.config_path)
        super().__init__(server_address, _UIRequestHandler)

    def current_config(self) -> RunConfig:
        try:
            return load_config(self.config_path)
        except Exception:
            return self.initial_cfg


class _UIRequestHandler(BaseHTTPRequestHandler):
    server: UIHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # 控制台静默常规访问日志，保持终端清爽
        pass

    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, raw, "application/json; charset=utf-8")

    def _send_text(self, code: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        self._send_bytes(code, text.encode("utf-8"), content_type)

    def _has_traversal_attempt(self, raw_path: str) -> bool:
        decoded = unquote(raw_path)
        if "\x00" in raw_path or "\x00" in decoded or "\\" in raw_path or "\\" in decoded:
            return True
        if re.search(r"(^|/)\.\.(/|$)", raw_path) or re.search(r"(^|/)\.\.(/|$)", decoded):
            return True
        return False

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        raw_path = parsed.path or "/"
        if self._has_traversal_attempt(raw_path):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "非法路径请求"})
            return

        if raw_path == "/" or raw_path == "/index.html":
            html_bytes = UI_TEMPLATE_PATH.read_bytes()
            self._send_bytes(HTTPStatus.OK, html_bytes, "text/html; charset=utf-8")
            return

        if raw_path == "/favicon.ico":
            self._send_bytes(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
            return

        cfg = self.server.current_config()

        if raw_path == "/api/overview":
            runs = _list_runs(cfg.out_dir)
            checks_meta = [
                {
                    "id": c.id,
                    "title": c.title,
                    "tags": list(c.tags),
                    "use_auth": bool(c.use_auth),
                }
                for c in cfg.checks
            ]
            has_smoke = any("smoke" in c.tags for c in cfg.checks)
            self._send_json(
                HTTPStatus.OK,
                {
                    "version": __version__,
                    "project": cfg.project,
                    "config_path": str(cfg.path),
                    "project_dir": str(cfg.project_dir),
                    "url": cfg.serve.url,
                    "out_dir": str(cfg.out_dir),
                    "has_smoke": has_smoke,
                    "checks": checks_meta,
                    "runs": runs,
                    "job": self.server.jobs.snapshot(),
                },
            )
            return

        if raw_path == "/api/job":
            self._send_json(HTTPStatus.OK, self.server.jobs.snapshot())
            return

        if raw_path.startswith("/api/runs/"):
            rest = raw_path[len("/api/runs/"):]
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if not parts or not _is_safe_segment(parts[0]):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的 run_id"})
                return
            run_id = parts[0]

            # GET /api/runs/<run_id>
            if len(parts) == 1:
                detail = _get_run_detail(cfg.out_dir, run_id)
                if detail is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"找不到运行记录：{run_id}"})
                    return
                self._send_json(HTTPStatus.OK, detail)
                return

            # GET /api/runs/<run_id>/fix-prompt
            if len(parts) == 2 and parts[1] == "fix-prompt":
                fp = _safe_under(cfg.out_dir, run_id, "fix-prompt.md")
                if fp is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "非法路径"})
                    return
                if not fp.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "该次运行没有 fix-prompt.md"})
                    return
                self._send_text(HTTPStatus.OK, fp.read_text(encoding="utf-8", errors="replace"))
                return

            # GET /api/runs/<run_id>/report.html
            if len(parts) == 2 and parts[1] == "report.html":
                fp = _safe_under(cfg.out_dir, run_id, "report.html")
                if fp is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "非法路径"})
                    return
                if not fp.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "该次运行没有 report.html"})
                    return
                self._send_bytes(HTTPStatus.OK, fp.read_bytes(), "text/html; charset=utf-8")
                return

            # GET /api/runs/<run_id>/shots/<filename>
            if len(parts) == 3 and parts[1] == "shots":
                fname = parts[2]
                fp = _safe_under(cfg.out_dir, run_id, "shots", fname)
                if fp is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "非法截图文件名"})
                    return
                if not fp.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"找不到截图：{fname}"})
                    return
                mime, _ = mimetypes.guess_type(str(fp))
                self._send_bytes(HTTPStatus.OK, fp.read_bytes(), mime or "image/jpeg")
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "页面或接口不存在"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        raw_path = parsed.path or "/"
        if raw_path != "/api/run":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        raw_body = self.rfile.read(min(max(length, 0), 1024 * 1024)) if length > 0 else b"{}"
        try:
            body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
        except Exception:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请求体不是合法 JSON"})
            return
        if not isinstance(body, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请求体必须是 JSON 对象"})
            return

        mode = str(body.get("mode") or "all")
        only_ids = body.get("only_ids")
        tags = body.get("tags")
        headed = bool(body.get("headed", False))

        try:
            res = self.server.jobs.start(
                mode=mode,
                only_ids=only_ids,
                tags=tags,
                headed=headed,
            )
        except JobConflictError as e:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(e)})
            return
        except ConfigError as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            return

        code = HTTPStatus.ACCEPTED if res.get("started") else HTTPStatus.OK
        self._send_json(code, res)


def create_ui_server(
    config_path: str | Path,
    port: int = 8765,
    max_tries: int = 20,
) -> tuple[UIHTTPServer, int]:
    """创建仅监听 127.0.0.1 的控制台 HTTP 服务；若指定端口被占用则自动顺延寻找可用端口。"""
    cfg = load_config(config_path)
    if port == 0:
        httpd = UIHTTPServer(("127.0.0.1", 0), cfg.path, cfg)
        return httpd, int(httpd.server_address[1])

    last_err: OSError | None = None
    for candidate in range(port, port + max(1, max_tries)):
        try:
            httpd = UIHTTPServer(("127.0.0.1", candidate), cfg.path, cfg)
            return httpd, int(httpd.server_address[1])
        except OSError as e:
            last_err = e
            continue
    raise RunError(
        f"端口 {port}–{port + max(1, max_tries) - 1} 均已被占用，无法启动控制台服务：{last_err}"
    )


def serve_ui(
    config_path: str | Path,
    *,
    port: int = 8765,
    open_browser: bool = True,
) -> int:
    """启动本地可视化控制台，阻塞直至 Ctrl+C 干净退出。"""
    httpd, actual_port = create_ui_server(config_path, port=port)
    url = f"http://127.0.0.1:{actual_port}/"
    cfg = httpd.initial_cfg
    print(f"验收官控制台 verify-officer ui · v{__version__}")
    print(f"项目：{cfg.project}")
    print(f"配置：{cfg.path}")
    print(f"产物目录：{cfg.out_dir}")
    if actual_port != port:
        print(f"提示：端口 {port} 已被占用，已自动顺延至 {actual_port}")
    print(f"访问地址：{url}（仅绑定 127.0.0.1，按 Ctrl+C 退出）", flush=True)

    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n控制台已停止。")
    finally:
        httpd.server_close()
    return 0
