# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['C:/cc/file-copier/main.py'],
    pathex=['C:\\cc\\file-copier'],
    binaries=[],
    datas=[],
    hiddenimports=['send2trash', 'PIL', 'PIL.Image', 'PIL.ExifTags',
                   'dedup', 'rename', 'utils', 'diff', 'recent_dirs',
                   'app_runtime', 'theme', 'disk_utils'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='FileCopyTool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
