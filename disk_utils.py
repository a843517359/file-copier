"""Windows storage detection and adaptive hashing concurrency."""

import ctypes
from ctypes import wintypes
from concurrent.futures import ThreadPoolExecutor
import os
import threading


SSD_HASH_WORKERS = 8
HDD_HASH_WORKERS = 2
LARGE_FILE_HASH_THRESHOLD = 1024 ** 3
_WORKER_OVERRIDE_ENV = "FILE_COPY_TOOL_HASH_WORKERS"
_media_cache: dict[str, str] = {}
_media_cache_lock = threading.Lock()


class _StoragePropertyQuery(ctypes.Structure):
    _fields_ = [
        ("PropertyId", wintypes.DWORD),
        ("QueryType", wintypes.DWORD),
        ("AdditionalParameters", ctypes.c_ubyte * 1),
    ]


class _DeviceSeekPenaltyDescriptor(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.DWORD),
        ("Size", wintypes.DWORD),
        ("IncursSeekPenalty", wintypes.BOOLEAN),
    ]


def _query_windows_media_type(drive: str) -> str:
    """Return 'ssd', 'hdd', or 'unknown' for a drive-letter volume."""
    if os.name != "nt" or len(drive) != 2 or drive[1] != ":":
        return "unknown"
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        device_io_control = kernel32.DeviceIoControl
        device_io_control.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        device_io_control.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        volume_path = f"\\\\.\\{drive.upper()}"
        handle = create_file(
            volume_path,
            0,
            0x00000001 | 0x00000002,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            None,
            3,  # OPEN_EXISTING
            0,
            None,
        )
        invalid_handle = ctypes.c_void_p(-1).value
        if handle == invalid_handle:
            return "unknown"
        try:
            query = _StoragePropertyQuery(7, 0, (ctypes.c_ubyte * 1)(0))
            descriptor = _DeviceSeekPenaltyDescriptor()
            returned = wintypes.DWORD()
            success = device_io_control(
                handle,
                0x002D1400,  # IOCTL_STORAGE_QUERY_PROPERTY
                ctypes.byref(query),
                ctypes.sizeof(query),
                ctypes.byref(descriptor),
                ctypes.sizeof(descriptor),
                ctypes.byref(returned),
                None,
            )
            if not success or returned.value < ctypes.sizeof(descriptor):
                return "unknown"
            return "hdd" if descriptor.IncursSeekPenalty else "ssd"
        finally:
            close_handle(handle)
    except (AttributeError, OSError, TypeError, ValueError):
        return "unknown"


def get_path_media_type(path: str) -> str:
    drive = os.path.splitdrive(os.path.abspath(path))[0].upper()
    if not drive:
        return "unknown"
    with _media_cache_lock:
        cached = _media_cache.get(drive)
    if cached:
        return cached
    media_type = _query_windows_media_type(drive)
    with _media_cache_lock:
        _media_cache[drive] = media_type
    return media_type


def get_path_storage_key(path: str) -> str:
    """Return the logical volume/share used to route one hash task."""
    drive = os.path.splitdrive(os.path.abspath(path))[0].upper()
    return drive or "<UNKNOWN>"


def _worker_override() -> int:
    value = os.environ.get(_WORKER_OVERRIDE_ENV, "").strip()
    if not value:
        return 0
    try:
        return max(1, min(int(value), 16))
    except ValueError:
        return 0


def build_hash_worker_plan(paths, large_file_paths=None) -> dict[str, dict]:
    """Build one independent concurrency allocation per logical disk."""
    large_path_keys = {
        os.path.normcase(os.path.abspath(path))
        for path in (large_file_paths or [])
        if path
    }
    groups: dict[str, dict] = {}
    for path in paths:
        if not path:
            continue
        key = get_path_storage_key(path)
        group = groups.setdefault(
            key,
            {"representative": path, "task_count": 0,
             "has_large_file": False},
        )
        group["task_count"] += 1
        if os.path.normcase(os.path.abspath(path)) in large_path_keys:
            group["has_large_file"] = True

    override = _worker_override()
    plan = {}
    for key, group in groups.items():
        media_type = get_path_media_type(group["representative"])
        if override:
            target = override
        elif media_type == "ssd":
            target = SSD_HASH_WORKERS
        elif group["has_large_file"]:
            target = 1
        else:
            target = HDD_HASH_WORKERS
        plan[key] = {
            "media_type": media_type,
            "task_count": group["task_count"],
            "workers": min(target, group["task_count"]),
            "has_large_file": group["has_large_file"],
        }
    return plan


def describe_hash_worker_plan(plan: dict[str, dict]) -> str:
    """Return a compact label suitable for the hashing progress UI."""
    if not plan:
        return "1 路"
    media_labels = {"ssd": "SSD", "hdd": "HDD", "unknown": "未知"}
    parts = []
    for key, allocation in plan.items():
        label = "其他" if key == "<UNKNOWN>" else key
        media = media_labels.get(allocation["media_type"], "未知")
        large_label = " 大文件" if allocation["has_large_file"] else ""
        parts.append(
            f"{label} {media} {allocation['workers']}路{large_label}")
    return " + ".join(parts)


def choose_hash_worker_count(paths) -> int:
    """Return total workers across the independent per-disk pools."""
    plan = build_hash_worker_plan(paths)
    return max(1, sum(item["workers"] for item in plan.values()))


class StorageAwareHashExecutor:
    """Route hash jobs to an independent adaptive executor for each disk."""

    def __init__(self, paths, large_file_paths=None):
        self.plan = build_hash_worker_plan(paths, large_file_paths)
        self.total_workers = max(
            1, sum(item["workers"] for item in self.plan.values()))
        self.description = describe_hash_worker_plan(self.plan)
        self._executors = {
            key: ThreadPoolExecutor(max_workers=allocation["workers"])
            for key, allocation in self.plan.items()
        }

    def submit(self, path: str, function, *args, **kwargs):
        key = get_path_storage_key(path)
        executor = self._executors.get(key)
        if executor is None:
            raise ValueError(f"哈希任务不在初始磁盘计划中: {path}")
        return executor.submit(function, *args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False):
        for executor in self._executors.values():
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.shutdown(wait=True)
        return False


def clear_media_type_cache() -> None:
    """Clear cached detection results; primarily useful for tests."""
    with _media_cache_lock:
        _media_cache.clear()
