"""
File Copy Tool — 共享工具函数
"""
# ── 常量 ──────────────────────────────────────────────
SIZE_UNITS = ["B", "KB", "MB", "GB", "TB"]
UNIT_TO_BYTES = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}

# ── 工具函数 ──────────────────────────────────────────
def parse_size(value: float, unit: str) -> int:
    return int(value * UNIT_TO_BYTES[unit])

def format_size(size_bytes: int) -> str:
    if size_bytes == 0:
        return "0 B"
    for unit in SIZE_UNITS:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} PB"

def format_count(n: int, singular: str, plural: str) -> str:
    return f"{n} 个{singular if n == 1 else plural}"
