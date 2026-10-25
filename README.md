# File Copier / FileFlow

基于 Python 和 PyQt6 的 Windows 文件管理工具，支持多目录文件复制、重复文件识别、批量重命名、目录比对与缺失文件补齐。

项目包含根目录的原版工具，以及 `fileflow_ui/` 中的 FileFlow 界面版本。FileFlow 的功能、界面预览和打包说明见 [详细文档](fileflow_ui/README.md)。

## 运行 FileFlow

需要 Windows 和 Python 3.9 或更高版本。在项目根目录执行：

```powershell
py -m pip install -r fileflow_ui/requirements.txt
py fileflow_ui/main.py
```

运行原版工具：

```powershell
py -m pip install -r requirements.txt
py main.py
```

## 主要功能

- 多源目录复制，支持暂停、继续、取消和同名文件处理。
- 按文件大小、取样与完整内容哈希识别重复文件。
- 批量重命名，支持预览、日期、序号和媒体元数据规则。
- 对比两个目录，查看差异并补齐缺失文件。
- FileFlow 提供目录拖入、操作历史、失败项重试和多窗口任务协调。

## 项目结构

| 路径 | 内容 |
| --- | --- |
| `main.py`、`dedup.py`、`rename.py`、`diff.py` | 原版工具入口及核心模块 |
| `fileflow_ui/` | FileFlow 源码、资源、测试和详细说明 |
| `tests/` | 原版工具回归测试 |
| `docs/` | 模块结构文档 |
| `FileCopyTool.spec` | 原版 PyInstaller 打包配置 |

## 验证与打包

运行原版回归测试：

```powershell
py -m unittest discover -s tests -v
```

运行 FileFlow 回归测试和打包：

```powershell
cd fileflow_ui
py -m unittest discover -s tests -v
py -m pip install pyinstaller
py -m PyInstaller --noconfirm --distpath dist/window-controls FileFlowOneFile.spec
```

打包产物、运行缓存、崩溃日志和生成的测试数据不纳入 Git。界面资源、预览图片和测试源码保留在仓库中。
