"""Refuse to run two gateway processes against the same SQLite database.

The single-trial rule is enforced by in-process state, so two gateway
processes (for example gunicorn workers > 1) against the same database would
each keep their own trial.  A non-blocking ``flock`` on ``<db>.instance.lock``
makes that misconfiguration fail at startup instead of silently weakening the
safety invariant.
"""

from __future__ import annotations

import atexit
import os
from pathlib import Path

try:  # pragma: no cover - fcntl exists on the Linux targets we ship
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


class SingleInstanceError(RuntimeError):
    pass


_HELD_FILES: list[object] = []


def acquire_instance_lock(database_path: str | Path) -> None:
    if fcntl is None:  # pragma: no cover - non-POSIX fallback
        return
    lock_path = Path(str(database_path) + ".instance.lock")
    if lock_path.parent and str(lock_path.parent) not in ("", "."):
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    # The handle must outlive this function so the flock stays held; it is
    # closed by _release at process exit.
    handle = open(lock_path, "a+", encoding="utf-8")  # noqa: SIM115
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.seek(0)
        holder = handle.read().strip() or "未知进程"
        handle.close()
        raise SingleInstanceError(
            "同一数据库只允许一个网关进程运行（管理试改状态保存在进程内存中）。"
            f"锁文件 {lock_path} 已被占用：{holder}。"
            "请将 gunicorn 配置为单 worker（本项目的 Dockerfile 已固定为 1）。"
        ) from exc
    handle.seek(0)
    handle.truncate()
    handle.write(f"pid={os.getpid()}\n")
    handle.flush()
    _HELD_FILES.append(handle)
    atexit.register(_release, handle)


def _release(handle) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            handle.close()
        except OSError:
            pass
        if handle in _HELD_FILES:
            _HELD_FILES.remove(handle)
