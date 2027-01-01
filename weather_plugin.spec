# -*- mode: python ; coding: utf-8 -*-
"""把 src/plugins/weather.py 打成独立的「天气预报」小程序。

产物：Plugins/MyWeather/MyWeather.exe（替换插件目录里的同名程序）

打包命令（需要 tkinter 与 PIL 所在的环境）：
    python -m PyInstaller --clean --noconfirm weather_plugin.spec
"""
import os

ROOT = os.path.abspath(SPECPATH)


a = Analysis(
    [os.path.join(ROOT, 'src', 'plugins', 'weather.py')],
    pathex=[os.path.join(ROOT, 'src', 'plugins')],
    binaries=[],
    datas=[(os.path.join(ROOT, 'src', 'plugins', 'cities.json'), '.')],
    hiddenimports=['tkinter', 'tkinter.ttk', 'urllib.request', 'json', 'threading'],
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
    name='MyWeather',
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
    icon=[os.path.join(ROOT, 'Plugins', 'MyWeather', 'Main1.ico')],
)