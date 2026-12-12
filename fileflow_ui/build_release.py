"""Build and stage both Windows packages under dist/<VERSION>."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


def release_version():
    value = (ROOT / 'VERSION').read_text(encoding='ascii').strip()
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+){2,3}', value) or any(int(n) > 65535 for n in value.split('.')):
        raise ValueError('VERSION must contain three or four Windows version numbers.')
    return value


def windows_resource():
    from PyInstaller.utils.win32 import versioninfo as vi
    version = release_version()
    numeric = tuple(map(int, version.split('.')))
    numeric += (0,) * (4 - len(numeric))
    fields = {'FileDescription': 'FileFlow', 'ProductName': 'FileFlow',
              'OriginalFilename': 'FileFlow.exe', 'InternalName': 'FileFlow',
              'FileVersion': version, 'ProductVersion': version}
    return vi.VSVersionInfo(vi.FixedFileInfo(filevers=numeric, prodvers=numeric),
        [vi.StringFileInfo([vi.StringTable('080404B0', [vi.StringStruct(k, v) for k, v in fields.items()])]),
         vi.VarFileInfo([vi.VarStruct('Translation', [2052, 1200])])])


def main():
    if sys.platform != 'win32':
        raise SystemExit('Run this build on Windows.')
    version = release_version()
    dist = ROOT / 'dist'
    dist.mkdir(exist_ok=True)
    destination = dist / version
    if destination.exists():
        raise SystemExit(f'{destination} already exists. Choose a new VERSION before publishing.')
    with tempfile.TemporaryDirectory(prefix='.release-', dir=dist) as stage:
        output = Path(stage) / 'packages'
        for spec in ('FileFlowOneFile.spec', 'FileFlow.spec'):
            subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm',
                            '--distpath', str(output), '--workpath', str(ROOT / 'build' / version),
                            str(ROOT / spec)], check=True, cwd=ROOT)
        checksums = []
        for file in sorted(output.rglob('*')):
            if file.is_file():
                digest = hashlib.sha256()
                with file.open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(block)
                checksums.append(f'{digest.hexdigest()}  {file.relative_to(output).as_posix()}')
        (output / 'SHA256SUMS.txt').write_text('\n'.join(checksums) + '\n', encoding='utf-8')
        output.rename(destination)
    print(destination)


if __name__ == '__main__':
    main()
