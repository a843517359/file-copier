"""
Quick verification: scan -> hash -> dedup grouping logic
"""
import os, sys
import xxhash

TEST_SOURCE = r"C:\ClaudeWork\file-copier\test_source"


def compute_file_hash(filepath):
    h = xxhash.xxh128()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# 1. Mock scan
files = []
for root, dirs, fnames in os.walk(TEST_SOURCE):
    for f in fnames:
        fp = os.path.join(root, f)
        files.append((fp, os.path.getsize(fp)))
files.sort(key=lambda x: x[1], reverse=True)

print(f"Scanned: {len(files)} files\n")

# 2. Hash and group
hash_map = {}
for i, (path, _) in enumerate(files):
    h = compute_file_hash(path)
    hash_map.setdefault(h, []).append(i)

groups = []
dup_indices = set()
for h, indices in hash_map.items():
    if len(indices) < 2:
        continue
    group_files = []
    for idx in indices:
        path, size = files[idx]
        rel = os.path.relpath(path, TEST_SOURCE)
        group_files.append((idx, rel, size))
    for idx in indices[1:]:
        dup_indices.add(idx)
    groups.append({
        "hash": h,
        "files": sorted(group_files, key=lambda x: x[1]),
    })

groups.sort(key=lambda g: sum(s for _, _, s in g["files"]), reverse=True)

# 3. Validate
total_check = 0
for gi, g in enumerate(groups):
    total_check += len(g["files"])
    print(f"Group {gi+1} (Hash: {g['hash'][:12]}...) -- {len(g['files'])} files:")
    for idx_in_group, (row_idx, rel, sz) in enumerate(g["files"]):
        marker = "KEEP" if row_idx not in dup_indices else "SKIP"
        print(f"  [{marker:4s}] row={row_idx:2d}  {rel:45s} {sz:>8,} B")

print(f"\nTotal: {len(groups)} groups, {len(dup_indices)} duplicates, {total_check} files in groups")
print(f"Unique files: {len(files) - total_check}")

assert len(groups) == 3, f"Expected 3 groups, got {len(groups)}"
assert len(dup_indices) == 6, f"Expected 6 duplicates, got {len(dup_indices)}"
assert total_check == 9, f"Expected 9 files in groups, got {total_check}"
assert len(files) == 11, f"Expected 11 files, got {len(files)}"

print("\n=== ALL VERIFICATION PASSED ===")
