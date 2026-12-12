# Single-file distribution. All application resources are embedded in the EXE.
import os
import runpy

project = SPECPATH
a = Analysis(
    [os.path.join(project, 'main.py')],
    pathex=[project],
    binaries=[],
    datas=[(os.path.join(project, 'assets'), 'assets')],
    hiddenimports=['send2trash', 'PIL', 'PIL.Image', 'PIL.ExifTags',
                   'copy_list', 'task_center', 'transfer_journal', 'photo_preview', 'win32file',
                   'dedup', 'rename', 'utils', 'diff', 'recent_dirs',
                   'app_runtime', 'theme', 'main_ui', 'disk_utils', 'PyQt6.QtSvg',
                   'operation_results', 'copy_preflight', 'directory_widgets',
                   'operation_history', 'history_window', 'fill', 'diff_fill',
                   'task_guard', 'file_identity', 'cleanup_safety', 'ui_text'],
    hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=[],
    noarchive=False, optimize=0,
)
# Use the Windows ICU API, rather than the incompatible Poppler DLL on PATH.
a.binaries = [entry for entry in a.binaries
              if os.path.basename(entry[0]).lower() not in {'icuuc.dll', 'icudt78.dll'}]
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name='FileFlow', icon=os.path.join(project, 'assets', 'fileflow.ico'),
    version=runpy.run_path(os.path.join(project, 'build_release.py'))['windows_resource'](),
    debug=False, bootloader_ignore_signals=False, strip=False,
    upx=False, upx_exclude=[], runtime_tmpdir=None, console=False,
    disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
