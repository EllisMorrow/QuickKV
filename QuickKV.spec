# -*- mode: python ; coding: utf-8 -*-


from pathlib import Path
from runpy import run_path
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
)

app_version = run_path(str(Path(SPECPATH) / "src/version.py"))["VERSION"]
version_tuple = (*map(int, app_version.split(".")), 0)
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=version_tuple, prodvers=version_tuple, mask=0x3f, flags=0,
                      OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("FileDescription", "QuickKV"),
            StringStruct("FileVersion", app_version),
            StringStruct("ProductName", "QuickKV"),
            StringStruct("ProductVersion", app_version),
        ])]),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ],
)

a = Analysis(
    ['src\\main.py'],
    pathex=['src'],
    binaries=[],
    # Keep bundled data explicit. Runtime libraries and local documentation are outside this list.
    datas=[('src/icon.png', '.'), ('LICENSE', '.')],
    hiddenimports=['app.handlers', 'cli.client', 'mcp.server'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
cli_a = Analysis(
    ['src\\cli_main.py'],
    pathex=['src'],
    binaries=[],
    datas=[],
    hiddenimports=['app.handlers', 'cli.client', 'cli.parser', 'cli.formatter', 'mcp.server'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
MERGE(
    (a, 'QuickKV', 'QuickKV'),
    (cli_a, 'qkv', 'qkv'),
)
pyz = PYZ(a.pure)
cli_pyz = PYZ(cli_a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='QuickKV',
    version=version_info,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['src\\icon.ico'],
)
cli_exe = EXE(
    cli_pyz,
    cli_a.scripts,
    [],
    exclude_binaries=True,
    name='qkv',
    version=version_info,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['src\\icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    cli_exe,
    cli_a.binaries,
    cli_a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='QuickKV',
)
