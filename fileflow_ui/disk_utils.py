"""Windows storage detection and adaptive hashing concurrency."""

import ctypes
from ctypes import wintypes
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
import os
import threading


SSD_HASH_WORKERS = 8
HDD_HASH_WORKERS = 2
GLOBAL_HASH_WORKERS = 16
LARGE_FILE_HASH_THRESHOLD = 1024 ** 3
_WORKER_OVERRIDE_ENV = "FILE_COPY_TOOL_HASH_WORKERS"
_media_cache: dict[str, str] = {}
_media_cache_lock = threading.Lock()
_physical_disk_cache: dict[str, str] = {}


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


class _DiskExtent(ctypes.Structure):
    _fields_ = [("DiskNumber", wintypes.DWORD),
                ("StartingOffset", ctypes.c_longlong),
                ("ExtentLength", ctypes.c_longlong)]


class _VolumeDiskExtents(ctypes.Structure):
    _fields_ = [("NumberOfDiskExtents", wintypes.DWORD),
                ("Extents", _DiskExtent * 1)]


def _query_windows_physical_disk(drive: str) -> str:
    """Resolve a single-extent local volume; ambiguous/multi-disk volumes fall back.

    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS reports physical DiskNumber values.
    A failed, truncated, network, or multi-extent reply is never guessed.
    https://learn.microsoft.com/windows/win32/api/winioctl/ni-winioctl-ioctl_volume_get_volume_disk_extents
    """
    if os.name != "nt" or len(drive) != 2 or drive[1] != ":":
        return ""
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
            wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
            wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        kernel.DeviceIoControl.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW("\\\\.\\" + drive.upper(), 0, 7, None, 3, 0, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            return ""
        try:
            result, returned = _VolumeDiskExtents(), wintypes.DWORD()
            success = kernel.DeviceIoControl(handle, 0x00560000, None, 0,
                ctypes.byref(result), ctypes.sizeof(result), ctypes.byref(returned), None)
            if (not success or returned.value < ctypes.sizeof(result)
                    or result.NumberOfDiskExtents != 1):
                return ""
            return "physical:" + str(result.Extents[0].DiskNumber)
        finally:
            kernel.CloseHandle(handle)
    except (AttributeError, OSError, TypeError, ValueError):
        return ""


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


def _get_path_budget_key(path: str) -> str:
    """Use a verified physical disk when available, otherwise the logical volume."""
    volume = get_path_storage_key(path)
    with _media_cache_lock:
        if volume in _physical_disk_cache:
            return _physical_disk_cache[volume]
    physical = _query_windows_physical_disk(volume)
    key = physical or "volume:" + volume
    with _media_cache_lock:
        return _physical_disk_cache.setdefault(volume, key)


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
            "budget_key": _get_path_budget_key(group["representative"]),
            # An override may reduce the shared budget, but cannot multiply disk
            # pressure across windows or exceed the process safety limits.
            "shared_budget": min(override or GLOBAL_HASH_WORKERS,
                SSD_HASH_WORKERS if media_type == "ssd" else
                (1 if group["has_large_file"] else HDD_HASH_WORKERS)),
        }
    return plan


def describe_hash_worker_plan(plan: dict[str, dict]) -> str:
    """Return a compact label suitable for the hashing progress UI."""
    if not plan:
        return "准备读取文件"
    media_labels = {"ssd": "固态盘", "hdd": "机械硬盘", "unknown": "磁盘"}
    parts = []
    for key, allocation in plan.items():
        label = "其他" if key == "<UNKNOWN>" else key
        media = media_labels.get(allocation["media_type"], "磁盘")
        large_label = " · 大文件" if allocation["has_large_file"] else ""
        parts.append(
            f"{label} {media} · 最多同时读取{allocation['workers']}个文件{large_label}")
    return " + ".join(parts)


def choose_hash_worker_count(paths) -> int:
    """Return total workers across the independent per-disk pools."""
    plan = build_hash_worker_plan(paths)
    return max(1, sum(item["workers"] for item in plan.values()))


class _HashJob:
    def __init__(self, owner, key, function, args, kwargs):
        self.owner, self.key = owner, key
        self.function, self.args, self.kwargs = function, args, kwargs
        self.future = Future()
        self.state = "pending"


class _SharedHashScheduler:
    """Queue budget waiters without allocating a worker thread to each waiter.

    Only admitted jobs enter the one process-wide pool. Owners keep independent
    shutdown/cancellation scopes; closing one never shuts down the shared pool.
    """
    def __init__(self):
        self._condition = threading.Condition(threading.RLock())
        self._pool = ThreadPoolExecutor(max_workers=GLOBAL_HASH_WORKERS,
                                        thread_name_prefix="fileflow-hash")
        self._owners = []
        self._cursor = 0
        self._active = 0
        self._disk_active = Counter()
        self._unavailable = False

    def register(self, owner):
        with self._condition:
            self._owners.append(owner)

    def submit(self, owner, key, function, args, kwargs):
        job = _HashJob(owner, key, function, args, kwargs)
        with self._condition:
            if owner._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            if self._unavailable:
                raise RuntimeError("shared hash executor is shutting down")
            owner._futures.add(job.future)
            owner._jobs[job.future] = job
            owner._pending[key].append(job)
            job.future.add_done_callback(lambda future: self._future_done(job))
        self._dispatch()
        return job.future

    def _cleanup_owner_locked(self, owner):
        if owner._shutdown and not owner._futures and not owner._jobs:
            if owner in self._owners:
                self._owners.remove(owner)
            owner._pending.clear()

    def _future_done(self, job):
        notify_cancel = False
        with self._condition:
            owner = job.owner
            owner._futures.discard(job.future)
            if job.future.cancelled() and job.state == "pending":
                job.state = "cancelled"
                owner._jobs.pop(job.future, None)
                notify_cancel = True
            self._cleanup_owner_locked(owner)
            self._condition.notify_all()
        if notify_cancel:
            # concurrent.futures.wait() requires CANCELLED_AND_NOTIFIED, just
            # as a standard executor worker acknowledges a cancelled queue item.
            job.future.set_running_or_notify_cancel()
        self._dispatch()

    def _budget_locked(self, resource):
        limits = [allocation["shared_budget"]
                  for owner in self._owners for allocation in owner.plan.values()
                  if allocation["budget_key"] == resource]
        return min(limits) if limits else HDD_HASH_WORKERS

    def _next_job_locked(self):
        count = len(self._owners)
        for offset in range(count):
            index = (self._cursor + offset) % count
            owner = self._owners[index]
            if owner._cancel_pending:
                continue
            for key, queue in owner._pending.items():
                while queue and queue[0].state != "pending":
                    queue.popleft()
                if not queue:
                    continue
                allocation = owner.plan[key]
                resource = allocation["budget_key"]
                if owner._active[key] >= allocation["workers"]:
                    continue
                if self._disk_active[resource] >= self._budget_locked(resource):
                    continue
                job = queue.popleft()
                job.state = "dispatched"
                self._active += 1
                self._disk_active[resource] += 1
                owner._active[key] += 1
                self._cursor = (index + 1) % count
                return job
        return None

    def _dispatch(self):
        ready = []
        with self._condition:
            if self._unavailable:
                return
            while self._active < GLOBAL_HASH_WORKERS:
                job = self._next_job_locked()
                if job is None:
                    break
                ready.append(job)
        for index, job in enumerate(ready):
            try:
                self._pool.submit(self._run, job)
            except BaseException as error:
                # In particular, interpreter shutdown may reject new pool work.
                # Resolve every unstarted future without recursive resubmission.
                with self._condition:
                    self._unavailable = True
                    pending = [queued.future for owner in self._owners
                               for queued in owner._jobs.values() if queued.state == "pending"]
                for future in pending:
                    future.cancel()
                for unsubmitted in ready[index:]:
                    self._release(unsubmitted)
                    if unsubmitted.future.set_running_or_notify_cancel():
                        unsubmitted.future.set_exception(error)
                return

    def _release(self, job):
        with self._condition:
            owner = job.owner
            resource = owner.plan[job.key]["budget_key"]
            self._active -= 1
            self._disk_active[resource] -= 1
            if not self._disk_active[resource]:
                del self._disk_active[resource]
            owner._active[job.key] -= 1
            owner._jobs.pop(job.future, None)
            job.state = "done"
            self._cleanup_owner_locked(owner)
            self._condition.notify_all()

    def _run(self, job):
        if not job.future.set_running_or_notify_cancel():
            self._release(job)
            self._dispatch()
            return
        try:
            result = job.function(*job.args, **job.kwargs)
        except BaseException as error:
            self._release(job)
            self._dispatch()
            job.future.set_exception(error)
        else:
            self._release(job)
            self._dispatch()
            job.future.set_result(result)

    def shutdown_owner(self, owner, wait=True, cancel_futures=False):
        with self._condition:
            owner._shutdown = True
            if cancel_futures:
                owner._cancel_pending = True
            futures = list(owner._futures) if cancel_futures else []
            self._cleanup_owner_locked(owner)
        # Future callbacks are user code. Never invoke them under our lock.
        for future in futures:
            future.cancel()
        self._dispatch()
        if wait:
            with self._condition:
                while owner._futures or owner._jobs:
                    self._condition.wait()
                self._cleanup_owner_locked(owner)


_shared_scheduler = None
_shared_scheduler_lock = threading.Lock()


def _get_shared_scheduler():
    global _shared_scheduler
    with _shared_scheduler_lock:
        if _shared_scheduler is None:
            _shared_scheduler = _SharedHashScheduler()
        return _shared_scheduler


class StorageAwareHashExecutor:
    """An independently cancellable view of process-wide hash reading budgets."""

    def __init__(self, paths, large_file_paths=None):
        self.plan = build_hash_worker_plan(paths, large_file_paths)
        self.total_workers = max(
            1, sum(item["workers"] for item in self.plan.values()))
        self.description = describe_hash_worker_plan(self.plan) + " · 多个任务会自动排队"
        self._shutdown = False
        self._cancel_pending = False
        self._pending = {key: deque() for key in self.plan}
        self._active = Counter()
        self._futures = set()
        self._jobs = {}
        self._scheduler = _get_shared_scheduler()
        self._scheduler.register(self)

    def submit(self, path: str, function, *args, **kwargs):
        key = get_path_storage_key(path)
        if key not in self.plan:
            raise ValueError(f"此文件未加入本次检查，请重新扫描：{path}")
        return self._scheduler.submit(self, key, function, args, kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False):
        self._scheduler.shutdown_owner(self, wait=wait, cancel_futures=cancel_futures)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.shutdown(wait=True)
        return False


def clear_media_type_cache() -> None:
    """Clear cached detection results; primarily useful for tests."""
    with _media_cache_lock:
        _media_cache.clear()
        _physical_disk_cache.clear()
