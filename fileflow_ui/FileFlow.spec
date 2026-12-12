# Standalone build rooted in this directory; the original project is untouched.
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
# Qt uses the ICU API supplied by Windows. The host's PATH also contains a
# Poppler ICU build with incompatible, version-suffixed symbols; do not bundle
# that unrelated DLL over the Windows implementation.
a.binaries = [entry for entry in a.binaries
              if os.path.basename(entry[0]).lower() not in {'icuuc.dll', 'icudt78.dll'}]
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name='FileFlow', icon=os.path.join(project, 'assets', 'fileflow.ico'),
    version=runpy.run_path(os.path.join(project, 'build_release.py'))['windows_resource'](),
    debug=False, bootloader_ignore_signals=False, strip=False,
    upx=True, upx_exclude=[], runtime_tmpdir=None, console=False,
    disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
distribution = COLLECT(
    exe, a.binaries, a.datas,
    strip=False, upx=True, upx_exclude=[], name='FileFlow',
)
