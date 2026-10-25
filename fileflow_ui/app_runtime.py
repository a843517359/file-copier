"""Runtime services shared by the packaged application."""

import atexit
import faulthandler
import logging
from logging.handlers import RotatingFileHandler
import os
import platform
import sys
import tempfile
import threading

from PyQt6.QtCore import QCoreApplication, QEventLoop


APP_NAME = "FileCopyTool"
_DATA_DIR_ENV = "FILE_COPY_TOOL_DATA_DIR"
_fatal_log_stream = None
_hooks_installed = False


def _close_fatal_log() -> None:
    global _fatal_log_stream
    if _fatal_log_stream is None:
        return
    try:
        faulthandler.disable()
        _fatal_log_stream.close()
    except (OSError, RuntimeError):
        pass
    _fatal_log_stream = None


def get_app_data_dir() -> str:
    """Return a writable per-user data directory for source and EXE runs."""
    override = os.environ.get(_DATA_DIR_ENV, "").strip()
    if override:
        candidates = [override]
    else:
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        candidates = []
        if local_app_data:
            candidates.append(os.path.join(local_app_data, APP_NAME))
        candidates.append(os.path.join(tempfile.gettempdir(), APP_NAME))

    for path in candidates:
        try:
            path = os.path.normpath(os.path.abspath(path))
            os.makedirs(path, exist_ok=True)
            return path
        except OSError:
            continue
    raise OSError("无法保存应用设置和记录，请检查用户文件夹的写入权限。")


def get_log_dir() -> str:
    path = os.path.join(get_app_data_dir(), "logs")
    os.makedirs(path, exist_ok=True)
    return path


def install_crash_logging(log_dir: str = None,
                          install_hooks: bool = True,
                          enable_faulthandler: bool = True) -> str:
    """Install rotating Python/native crash logs and return the log path."""
    global _fatal_log_stream, _hooks_installed

    try:
        target_dir = log_dir or get_log_dir()
        os.makedirs(target_dir, exist_ok=True)
        log_path = os.path.join(target_dir, "file-copier.log")
        fatal_path = os.path.join(target_dir, "fatal.log")

        logger = logging.getLogger(APP_NAME)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        absolute_log_path = os.path.normcase(os.path.abspath(log_path))
        has_handler = any(
            isinstance(handler, RotatingFileHandler)
            and os.path.normcase(os.path.abspath(handler.baseFilename))
            == absolute_log_path
            for handler in logger.handlers
        )
        if not has_handler:
            handler = RotatingFileHandler(
                log_path,
                maxBytes=2 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(threadName)s %(message)s"
            ))
            logger.addHandler(handler)

        if enable_faulthandler and _fatal_log_stream is None:
            _fatal_log_stream = open(fatal_path, "a", encoding="utf-8")
            atexit.register(_close_fatal_log)
            try:
                faulthandler.enable(file=_fatal_log_stream, all_threads=True)
            except (OSError, RuntimeError):
                logger.exception("无法启用 native 崩溃追踪")

        if install_hooks and not _hooks_installed:
            def exception_hook(exc_type, exc_value, traceback):
                logger.critical(
                    "未捕获异常",
                    exc_info=(exc_type, exc_value, traceback),
                )

            def thread_exception_hook(args):
                logger.critical(
                    "后台 Python 线程发生未捕获异常: %s",
                    args.thread.name if args.thread else "unknown",
                    exc_info=(args.exc_type, args.exc_value,
                              args.exc_traceback),
                )

            sys.excepthook = exception_hook
            if hasattr(threading, "excepthook"):
                threading.excepthook = thread_exception_hook
            _hooks_installed = True

        logger.info(
            "应用启动 frozen=%s python=%s os=%s",
            getattr(sys, "frozen", False),
            platform.python_version(),
            platform.platform(),
        )
        return log_path
    except Exception:
        # 日志系统自身失败不能阻止文件工具启动。
        return ""


def cancel_and_wait_for_threads(threads, status_callback=None) -> int:
    """Cooperatively cancel QThreads and wait until every one has stopped."""
    unique_threads = []
    seen = set()
    for thread in threads:
        if thread is None or id(thread) in seen:
            continue
        seen.add(id(thread))
        if thread.isRunning():
            unique_threads.append(thread)

    if not unique_threads:
        return 0

    if status_callback:
        status_callback("正在停止任务，等待当前文件处理结束，请稍候…")

    logger = logging.getLogger(APP_NAME)
    for thread in unique_threads:
        try:
            thread.cancel()
        except Exception:
            logger.exception("取消后台任务失败: %s", type(thread).__name__)

    waiting = list(unique_threads)
    while waiting:
        for thread in tuple(waiting):
            if thread.wait(100):
                waiting.remove(thread)
        app = QCoreApplication.instance()
        if app is not None:
            QCoreApplication.processEvents(
                QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents,
                50,
            )

    return len(unique_threads)
