# 文件拷贝工具 (File Copy Tool)

PyQt6 桌面应用，集文件拷贝、重复识别、批量重命名、目录 Diff 比对于一体。
v10 新增：多源目录拷贝、拷贝暂停/继续、表格实时状态显示、拷贝时可打开独立窗口、哈希缓存线程锁、中断后不再卡死。
v9 新增：哈希缓存扩容至 100 万条（pickle 格式）、全窗口全屏切换、Diff 扩展名过滤、取消稳定性修复。
v8 新增：文件 Diff 比对（二级窗口），对比两个目录的文件差异，支持文件夹筛选、勾选批量操作。
v7 新增：多目录重复比对支持排除目录。
v6-v2：冲突检测、视频元数据、模块拆分、xxHash 三级去重、多目录比对。

## 快速命令

```bash
py -3 main.py              # 运行
py -3 diff.py              # Diff 窗口独立调试
py -3 -m PyInstaller FileCopyTool.spec --noconfirm  # 打包
py -3 generate_test_files.py   # 生成测试文件
py -3 verify_dedup.py          # 验证去重逻辑
```

## 项目结构

```
file-copier/
├── main.py                # 主窗口 + 多源拷贝 + 暂停/继续 + 去重 + 冲突处理
├── utils.py               # parse_size / format_size / format_count
├── dedup.py               # 重复文件识别 + 多目录比对 + 哈希缓存
├── rename.py              # 文件批量重命名 + EXIF/视频元数据
├── diff.py                # 文件 Diff 比对 ★ v8
├── FileCopyTool.spec      # PyInstaller 配置 ★ 注意 pathex 和 hiddenimports
├── requirements.txt       # PyQt6, send2trash, xxhash, Pillow, pywin32
├── generate_test_files.py
├── verify_dedup.py
├── test_dir_a/b/c/        # 多目录测试源
├── test_source/           # 单目录测试源
└── dist/FileCopyTool.exe
```

## 模块依赖

```
utils.py  ← 无
dedup.py  ← utils.py
rename.py ← utils.py
diff.py   ← utils.py, dedup.py (compute_file_hash, DeleteThread, MoveThread)
main.py   ← utils.py, dedup.py, rename.py, diff.py
```

## 核心模块

### 多源目录拷贝 ★ v10

| 特性 | 详情 |
|------|------|
| 源目录 | QListWidget 多选列表，支持拖拽排序、添加/移除/清空 |
| 扫描 | ScanThread 遍历多个源目录，返回 3-tuple `(path, size, src_dir)` |
| 拷贝 | 目标目录下为每个源文件夹创建同名子目录（已存在则合并），文件保留源目录内的相对路径结构 |
| 表格 | 6 列：勾选/文件名/大小/相对路径/状态/源目录 |

### 拷贝暂停/继续 ★ v10

| 特性 | 详情 |
|------|------|
| 机制 | `threading.Condition` 暂停锁，对标 HashThread 模式 |
| 检测点 | 冲突检测前 + 16MB chunk 循环中 + as_completed 主循环中 |
| 表格状态 | 实时显示 "已拷贝"(绿) / "失败"(红) / "冲突"(橙) |
| 取消安全 | `cancel()` 自动调用 `resume()`，暂停时取消不会死锁 |
| 冲突进度 | 冲突文件也推动进度条（`_bytes_conflict`），不再假死 |

### 拷贝时 UI 优化 ★ v10

| 特性 | 详情 |
|------|------|
| 表格 | 拷贝中可滑动查看文件列表和实时状态，不再禁用 |
| 独立窗口 | 拷贝中可打开多目录比对、重命名、Diff 等独立窗口 |
| 禁止操作 | 源/目标目录、大小过滤、全选等修改拷贝参数的操作仍锁定 |

### 线程隔离 ★ v10

| 特性 | 详情 |
|------|------|
| 哈希缓存锁 | `_cache_lock`（`threading.Lock`）保护 `_hash_cache` 并发读写 |
| 信号防护 | 拷贝线程所有信号处理器 try/except 包裹，独立窗口异常不中断拷贝 |
| UI 恢复 | `_on_copy_finished` / `_on_conflict_resolved` 即使中途异常也强制恢复 UI 状态 |

### 哈希缓存（`dedup.py`）

| 特性 | 详情 |
|------|------|
| 算法 | xxHash xxh128（比 MD5 快 50-100 倍） |
| 缓存 Key | 完整哈希：`(文件绝对路径, mtime, 文件大小)`；取样哈希另含自适应取样配置标识 |
| 上限 | 1,000,000 条（超出按 mtime 淘汰最旧的） |
| 格式 | **pickle 二进制**（完整哈希 v3、取样哈希 v2） |
| 文件 | `%LOCALAPPDATA%\FileCopyTool\cache\full_hash_cache.pkl` 与 `partial_hash_cache.pkl` |
| 持久化 | 计算期间每 60 秒异步原子写入；各窗口完成后异步写入；退出时同步写入 |
| 迁移 | 新缓存不存在时自动导入旧版 EXE 同目录 `_hash_cache.pkl`，旧文件保留 |
| 崩溃自愈 | 支持 `_hash_crash.txt` 跳过列表（手动排查用） |

### Diff 比对（`diff.py`）★ v8

| 类 | 说明 |
|------|------|
| `DiffScanThread` | 扫描 A、B 两个目录，支持大小 + 扩展名过滤，上限 20 万文件 |
| `DiffCompareThread` | 按相对路径匹配，大小不同直接判定，大小相同后按盘分组并行哈希（每块 HDD/未知盘 2 路、每块 SSD 8 路）。相同内容跳过不展示。进度分段：分类 0-50%，哈希 50-100% |
| `DiffWindow` | QTableWidget 平铺展示 + 文件夹下拉筛选。7 列（勾选/文件名/路径/大小/状态/Dir A/Dir B） |

差异类型：仅A（蓝）/ 仅B（橙）/ 内容不同（红）

DiffWindow 功能：
- 文件夹下拉框带概要 `music (仅A:80, 不同:3, 仅B:45)`
- 状态筛选：全部 / 仅A / 仅B / 内容不同
- 选择操作：全选 / 取消 / 选 Dir A / 选 Dir B，勾选框联动计数
- 移动（MoveThread 保留目录结构）/ 删除（DeleteThread 回收站优先，禁止静默永久删除）
- 右键菜单打开文件/文件夹（区分 A/B），双击打开文件
- **取消优雅**：set cancel_event 让运行中任务自行停止，不暴力丢弃
- 全屏切换 + ESC 退出

### 后台线程

| 类 | 位置 | 并行 |
|------|------|------|
| `ScanThread` | main.py | 单线程（多目录） |
| `HashThread` | dedup.py | 按盘独立自适应线程池 + 暂停/继续/取消 |
| `CopyThread` | main.py | 4 workers, 16MB 缓冲区 + 暂停/继续 |
| `MultiDirScanThread` | dedup.py | 单线程 |
| `MultiDirHashThread` | dedup.py | 按盘独立自适应线程池 + 取消 |
| `DeleteThread` | dedup.py | 单线程（回收站→失败确认→永久删除） |
| `MoveThread` | dedup.py | 单线程（保留目录结构） |
| `RenameScanThread` | rename.py | 单线程 |
| `RenameThread` | rename.py | 单线程（冲突加 _1 后缀） |
| `DiffScanThread` | diff.py | 单线程（上限 20 万文件） |
| `DiffCompareThread` | diff.py | 按盘独立自适应线程池 + 取消（分批提交，不暴力终止） |

### 窗口

| 类 | 位置 | 说明 |
|------|------|------|
| `FileCopierWindow` | main.py | 主窗口 |
| `DuplicateDialog` | dedup.py | 重复管理对话框 |
| `MultiDirDedupWindow` | dedup.py | 多目录比对（支持排除目录、可选超大文件仅按大小匹配） |
| `ConflictDialog` | main.py | 拷贝冲突处理 |
| `RenameWindow` | rename.py | 文件重命名 |
| `RenamePreviewDialog` | rename.py | 重命名预览 |
| `DiffWindow` | diff.py | 文件 Diff 比对 |

所有窗口均已支持「🔲 全屏」按钮 + ESC 退出。

### 主窗口入口按钮

- 「多目录重复比对」→ `MultiDirDedupWindow`
- 「文件重命名」→ `RenameWindow`
- 「文件 Diff 比对」★ → `DiffWindow`

## 关键数据流

### 多源目录拷贝 ★ v10
```
[FileCopierWindow] 添加多个源目录 → 设置大小过滤
       ↓
[ScanThread] 遍历每个源目录，返回 (path, size, src_dir) 3-tuple
       ↓
QTableWidget 6 列展示（含源目录列 + 相对路径列）
       ↓
[CopyThread] 4 worker + 暂停/继续
  目标路径 = {dest}/{src_dir_basename}/{rel_path_in_src_dir}
  冲突检测 → 全文件哈希比对
  表格状态列实时更新：已拷贝(绿) / 失败(红) / 冲突(橙)
```

### Diff 比对
```
[DiffWindow] 选目录 A + B → 设置过滤
       ↓
[DiffScanThread] 扫描 A、B（大小 + 扩展名过滤，上限 20 万）
       ↓
[DiffCompareThread] 按相对路径匹配
  ├─ 只在 A → "仅A"    ├─ 只在 B → "仅B"
  ├─ 两边都有大小不同 → "内容不同"（零 I/O）
  └─ 两边都有大小相同 → 按盘分组并行哈希（HDD/未知 2 路，SSD 8 路）
      ├─ 哈希不同 → "内容不同"    └─ 哈希相同 → 跳过 ★
       ↓
QTableWidget 展示 + 文件夹下拉筛选 + 状态按钮筛选
       ↓
勾选 → 移动（保留结构）/ 删除（回收站优先）
```

## 打包注意事项 ★

`FileCopyTool.spec` 必须设置：
```python
pathex=['C:\\cc\\file-copier'],
hiddenimports=['send2trash', 'PIL', 'PIL.Image', 'PIL.ExifTags',
               'dedup', 'rename', 'utils', 'diff'],
```
否则 PyInstaller 找不到项目模块，exe 启动即闪退（不报错）。

**QTreeWidget 在打包后不可用**（缺少 Qt 资源导致渲染崩溃），Diff 窗口已改用 QTableWidget。

## 注意事项

1. 完整哈希与取样哈希使用独立 pickle 缓存，统一存放在 `%LOCALAPPDATA%\FileCopyTool\cache`
2. 旧版 EXE 同目录 `_hash_cache.pkl` 会在首次启动时自动迁移，旧文件不删除
3. 两类缓存各自上限 100 万条，超出按 mtime 淘汰最旧的
4. 计算期间每 60 秒异步原子提交，窗口完成后异步提交，退出时同步写盘
5. 三级去重：精确大小 → 自适应取样 → 完整 xxHash；128MB–1GB 均匀读取 5×512KB，1GB 以上读取 9×1MB
6. 哈希按逻辑盘使用独立线程池：普通文件每块 HDD/未知盘 2 路、每块 SSD 8 路；1GB 以上完整哈希在 HDD/未知盘降为 1 路
7. “仅跨目录对比”会在精确大小和取样哈希两阶段提前剔除只存在于单一目录的分组
8. 可选“超大文件跳过哈希”：严格大于指定 GB 阈值的同大小文件直接分组，结果明确标记为未哈希且默认关闭
9. Diff 扫描上限 20 万文件/目录，分类上限 10 万条，显示上限 2 万条
10. Diff 哈希取消用 cancel_event 优雅停止（不暴力丢弃运行中的任务）
11. Diff 文件夹筛选通过下拉框实现（打包环境 QTreeWidget 不可用）
12. 移动保持目录结构；删除先尝试回收站，失败弹窗确认后永久删除
13. 所有窗口支持全屏切换 + ESC 退出
14. ★ v10 拷贝支持暂停/继续，暂停时可在表格中查看每个文件的拷贝状态
15. ★ v10 支持多源目录，拷贝时目标下自动创建源文件夹同名子目录
16. ★ v10 中断拷贝后重新执行不再卡死（冲突文件也推动进度条 + 显示状态）
17. CopyThread 使用 `isinstance(e[1], int)` 区分普通 3-tuple `(path, size, src_dir)` 和冲突 3-tuple `(src, dest, size)`
18. ★ v10 拷贝中表格可滑动查看，可同时打开多目录比对/Diff/重命名等独立窗口
19. ★ v10 哈希缓存 `_cache_lock` 保证多窗口并发哈希时线程安全
20. ★ v10 拷贝信号处理器全部 try/except 防护，独立窗口崩溃不影响拷贝任务
