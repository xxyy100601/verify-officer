# -*- coding: utf-8 -*-
"""把被测项目的服务跑起来：能复用就复用，要启动就启动，结束后只关自己启的。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import ServeConfig


class ServerError(Exception):
    pass


def _url_ok(url: str) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "verify-officer"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        return False


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """终止进程及其整个子进程树（兼容 Windows 与类 Unix）。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=4)
        except Exception:
            pass
    else:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=4)
            except Exception:
                pass


@dataclass
class ServerHandle:
    url: str
    reused: bool
    started: bool
    desc: str
    proc: subprocess.Popen | None = None
    log_path: Path | None = None
    _stopped: bool = False

    def stop(self) -> None:
        if self._stopped or not self.started or self.proc is None:
            return
        self._stopped = True
        try:
            _kill_process_tree(self.proc)
        except Exception:
            pass


def _log_tail(path: Path | None, n: int = 12) -> str:
    if not path or not path.exists():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except Exception:
        return ""


def ensure_server(serve: ServeConfig, project_dir: Path, run_dir: Path) -> ServerHandle:
    url = serve.url
    if _url_ok(url):
        return ServerHandle(
            url=url, reused=True, started=False, proc=None,
            desc="检测到该地址已有服务在运行，直接复用（验收结束后不关闭它）",
        )

    cwd = str(project_dir) if project_dir.exists() else None
    popen_kwargs: dict = {"cwd": cwd, "stdin": subprocess.DEVNULL}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    if serve.dir:
        target = (project_dir / serve.dir).resolve()
        if not target.is_dir():
            raise ServerError(
                f"serve.dir 指向的目录不存在：{target}\n"
                f"先构建出静态产物（例如 flutter build web --profile），再重新运行。"
            )
        cmd: list[str] | str = [
            sys.executable, "-m", "http.server", str(serve.port),
            "--bind", serve.host, "--directory", str(target),
        ]
        use_shell = False
        desc = f"已启动本地静态服务 {url}（目录 {target}）"
    elif serve.command:
        cmd = serve.command
        use_shell = True
        desc = f"已启动服务命令：{serve.command}"
    else:
        raise ServerError("serve 里既没有 dir 也没有 command，无法启动服务")

    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "service.log"
    # 子进程继承句柄后，父进程立即关闭文件句柄，避免 Windows 下锁住 service.log
    with open(log_path, "w", encoding="utf-8", errors="replace") as log_file:
        proc = subprocess.Popen(
            cmd,
            shell=use_shell,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )

    deadline = time.time() + max(1.0, serve.ready_timeout)
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = _log_tail(log_path)
            raise ServerError(f"服务启动后立刻退出了（退出码 {proc.returncode}）。日志：\n{tail}")
        if _url_ok(url):
            return ServerHandle(url=url, reused=False, started=True, desc=desc, proc=proc, log_path=log_path)
        time.sleep(0.3)

    # 超时：清理整棵进程树
    _kill_process_tree(proc)
    tail = _log_tail(log_path)
    raise ServerError(
        f"等了 {serve.ready_timeout:.0f} 秒，服务还没就绪：{url}\n"
        + (f"服务日志：\n{tail}" if tail else "")
    )
