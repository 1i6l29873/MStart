# -*- mode: python ; coding: utf-8 -*-
import os

# 全部路径相对 spec 所在目录，换机器 / 换盘符都能直接用
ROOT = os.path.abspath(SPECPATH)


a = Analysis(
    [os.path.join(ROOT, 'src', 'vstart_clone.py')],
    pathex=[os.path.join(ROOT, 'py310libs')],
    binaries=[],
    datas=[(os.path.join(ROOT, 'assets'), 'assets'),
           (os.path.join(ROOT, 'Skin'), 'Skin'),
           (os.path.join(ROOT, 'src', 'plugins'), 'plugins')],
    hiddenimports=["vbak_import", 'tkinter', 'tkinter.ttk', 'tkinter.colorchooser',
                   'tkinter.filedialog', 'tkinter.messagebox', 'tkinter.simpledialog',
                   'tkinter.font', 'urllib.request', 'json', 'threading',
                   'pypinyin', 'psutil', 'http.server', 'sqlite3', 'base64',
                   'PIL.ImageTk', 'PIL.ImageDraw', 'PIL.ImageGrab', 'PIL.ImageChops',
                   'PIL.ImageStat', 'PIL.ImageFont', 'PIL.ImageFilter', 'queue',
                   'web_link', 'concurrent.futures', 'vault',
                   'cryptography', 'cryptography.hazmat',
                   'cryptography.hazmat.primitives.ciphers',
                   'cryptography.hazmat.primitives.ciphers.aead',
                   'cryptography.hazmat.primitives.kdf.scrypt',
                   'cryptography.hazmat.bindings._rust'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 用不到的测试/开发工具链
        'test', 'unittest', 'doctest', 'pydoc', 'pydoc_data', 'lib2to3',
        'lib2to3.pgen2', 'distutils', 'setuptools', 'pkg_resources',
        'pip', 'ensurepip', 'idlelib', 'turtle', 'turtledemo',
        'tkinter.test', 'sphinx', 'pytest',
        # 调试/性能分析器：只在开发时用，运行时一行都不碰
        'pdb', 'bdb', 'cProfile', 'pstats', 'profile', 'timeit', 'trace',
        'py_compile', 'compileall', 'doctest',
        # 没装/用不上的科学计算栈（装了也别打进来）
        'numpy', 'pandas', 'matplotlib', 'scipy', 'IPython', 'notebook',
    ],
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
    name='VStartClone',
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
    icon=[os.path.join(ROOT, 'assets', 'icons', 'app.ico')],
)