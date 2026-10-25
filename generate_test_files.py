"""
生成多目录测试文件，用于验证重复文件识别功能
"""
import os
import shutil

BASE = os.path.dirname(os.path.abspath(__file__))

# 多个测试源目录
SOURCE_DIRS = {
    "test_dir_a": os.path.join(BASE, "test_dir_a"),
    "test_dir_b": os.path.join(BASE, "test_dir_b"),
    "test_dir_c": os.path.join(BASE, "test_dir_c"),
}


def clean_all():
    for d in SOURCE_DIRS.values():
        if os.path.exists(d):
            shutil.rmtree(d)


def make_files(dir_key: str, files: list[tuple[str, str]]):
    """在指定目录下创建文件 (rel_path, content)"""
    base = SOURCE_DIRS[dir_key]
    for rel, content in files:
        full = os.path.join(base, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content)


def main():
    clean_all()

    # ── 跨目录重复组 1：3 份相同内容，分布在 3 个目录中 ──
    content1 = "CONTENT_A_" * 5000  # ~45 KB
    make_files("test_dir_a", [("photos/beach.jpg", content1)])
    make_files("test_dir_b", [("backup/beach.jpg", content1)])
    make_files("test_dir_c", [("archive/beach.jpg", content1)])

    # ── 跨目录重复组 2：2 份相同内容 ──
    content2 = "CONTENT_B_" * 10000  # ~90 KB
    make_files("test_dir_a", [("docs/report.txt", content2)])
    make_files("test_dir_b", [("old/report.txt", content2)])

    # ── 跨目录重复组 3：4 份相同内容，分布在 2 个目录 ──
    content3 = "CONTENT_C_" * 2000  # ~18 KB
    for name in ["readme1.txt", "readme2.txt"]:
        make_files("test_dir_a", [(name, content3)])
    for name in ["readme3.txt", "readme4.txt"]:
        make_files("test_dir_b", [(name, content3)])

    # ── 同目录内重复（仅 dir_a 内）：2 份相同内容 ──
    content4 = "CONTENT_D_" * 3000  # ~27 KB
    make_files("test_dir_a", [
        ("project/v1/notes.txt", content4),
        ("project/v2/notes.txt", content4),
    ])

    # ── 独立文件（不重复） ──
    make_files("test_dir_a", [("unique_a.txt", "Unique A content " * 100)])
    make_files("test_dir_b", [("unique_b.txt", "Unique B content " * 200)])
    make_files("test_dir_c", [("unique_c.txt", "Unique C content " * 50)])

    # ── 打印统计 ──
    for key in ["test_dir_a", "test_dir_b", "test_dir_c"]:
        base = SOURCE_DIRS[key]
        count = 0
        total_size = 0
        for root, dirs, files in os.walk(base):
            for f in files:
                fp = os.path.join(root, f)
                s = os.path.getsize(fp)
                count += 1
                total_size += s
        print(f"[{key}] {count} 个文件, {total_size:,} B ({total_size/1024:.0f} KB)")

    total = sum(1 for d in SOURCE_DIRS.values()
                for _ in os.walk(d) for __ in _[2])
    print(f"\n预期结果:")
    print(f"  全目录对比: 4 组 (3 跨目录 + 1 同目录内)")
    print(f"  仅跨目录对比: 3 组 (只跨目录的)")
    print(f"\n使用说明:")
    print(f"  1. 启动: py -3 main.py")
    print(f"  2. 点击「多目录重复比对」")
    print(f"  3. 添加 test_dir_a, test_dir_b, test_dir_c")
    print(f"  4. 分别测试「全目录对比」和「仅跨目录对比」")


if __name__ == "__main__":
    main()
