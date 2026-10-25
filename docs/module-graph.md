# File Copy Tool 模块图

> 依据当前 Python 源码的直接 import 关系和主要公开组件生成。

Pyreverse 原始输出：

- [包依赖图](pyreverse/packages_FileCopyTool.mmd)
- [类关系图](pyreverse/classes_FileCopyTool.mmd)

重新生成：

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python39\Scripts\pyreverse.exe" `
  -o mmd -p FileCopyTool `
  --output-directory docs\pyreverse `
  --source-roots . `
  main.py dedup.py rename.py diff.py utils.py recent_dirs.py app_runtime.py `
  disk_utils.py theme.py
```

```mermaid
flowchart TB
    app["main.py<br/>应用入口与主窗口<br/>FileCopierWindow<br/>ScanThread · CopyThread · ConflictDialog"]
    dedup["dedup.py<br/>重复文件识别与文件操作<br/>HashThread · MultiDirDedupWindow<br/>DeleteThread · MoveThread"]
    rename["rename.py<br/>批量重命名与元数据<br/>RenameWindow · RenameThread<br/>EXIF · MP4/MOV"]
    diff["diff.py<br/>目录差异比对<br/>DiffWindow<br/>DiffScanThread · DiffCompareThread"]
    utils["utils.py<br/>共享大小解析与格式化"]
    recent["recent_dirs.py<br/>最近目录持久化与弹窗侧栏<br/>QSettings · QFileDialog sidebar"]
    runtime["app_runtime.py<br/>安全退出与崩溃诊断<br/>滚动日志 · faulthandler · QThread 收尾"]
    disk["disk_utils.py<br/>按逻辑盘独立线程池<br/>每块 HDD/未知 2 路 · 每块 SSD 8 路"]
    theme["theme.py<br/>统一现代浅色主题<br/>控件、表格、进度条与状态栏"]

    app -->|"调用去重、删除和移动"| dedup
    app -->|"打开重命名窗口"| rename
    app -->|"打开 Diff 窗口"| diff
    app -->|"大小过滤与显示"| utils

    dedup -->|"大小格式化"| utils
    rename -->|"大小格式化"| utils
    diff -->|"大小过滤与显示"| utils
    diff -->|"复用哈希、删除和移动"| dedup

    app -->|"目录选择历史"| recent
    dedup -->|"目录选择历史"| recent
    rename -->|"目录选择历史"| recent
    diff -->|"目录选择历史"| recent

    app -->|"安装崩溃日志并安全退出"| runtime
    dedup -->|"安全退出与应用数据目录"| runtime
    rename -->|"安全退出"| runtime
    diff -->|"安全退出"| runtime

    app -->|"应用全局主题"| theme
    dedup -->|"选择哈希并发度"| disk
    diff -->|"选择哈希并发度"| disk

    spec["FileCopyTool.spec<br/>PyInstaller 打包入口"]
    verify["verify_dedup.py<br/>去重验证脚本"]
    fixtures["generate_test_files.py<br/>测试数据生成"]

    spec -.->|"打包"| app
    verify -.->|"验证等价哈希分组"| dedup
    fixtures -.->|"生成多目录测试夹具"| dedup
```

实线表示运行时模块依赖，虚线表示打包或测试辅助关系。

## 主要运行链路

```mermaid
flowchart LR
    ui["FileCopierWindow"] --> scan["ScanThread<br/>多源目录扫描"]
    scan --> table["QTableWidget<br/>筛选与勾选"]
    table --> hash["HashThread<br/>大小 → 自适应多点取样 → 完整哈希"]
    table --> copy["CopyThread<br/>4 workers · 暂停/继续"]
    copy --> conflict["ConflictDialog<br/>跳过 · 替换 · 加序号"]

    ui --> multi["MultiDirDedupWindow"]
    ui --> rw["RenameWindow"]
    ui --> dw["DiffWindow"]

    multi --> delete["DeleteThread<br/>回收站优先"]
    multi --> move["MoveThread<br/>保留相对路径"]
    dw --> delete
    dw --> move
```
