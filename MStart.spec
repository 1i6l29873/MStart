# -*- mode: python ; coding: utf-8 -*-
import os
import sys

from PyInstaller.utils.hooks import collect_submodules

# 万年历插件的农历/黄历算法包（plugins 是数据目录，PyInstaller 不会自己追 import）
# collect_submodules 是按当前 sys.path 找包的，所以得先把 py310libs 挂上去
_LIB = os.path.join(os.path.abspath(SPECPATH), 'py310libs')
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
LUNAR_IMPORTS = collect_submodules('lunar_python')

# 全部路径相对 spec 所在目录，换机器 / 换盘符都能直接用
ROOT = os.path.abspath(SPECPATH)


a = Analysis(
    [os.path.join(ROOT, 'src', 'vstart_clone.py')],
    pathex=[os.path.join(ROOT, 'py310libs')],
    binaries=[],
    datas=[(os.path.join(ROOT, 'assets'), 'assets'),
           (os.path.join(ROOT, 'Skin'), 'Skin'),
           # 注意：src/plugins 是作为“数据文件”整体打包进 plugins/ 目录的，
           # 不是 Python 包。PyInstaller 不会分析这些插件里的 import，
           # 所以插件自身依赖的第三方模块必须在下面的 hiddenimports 里显式列出；
           # 新增插件/新增 import 时记得同步（否则运行时会 ModuleNotFoundError）。
           (os.path.join(ROOT, 'src', 'plugins'), 'plugins')],
    hiddenimports=["vbak_import", 'tkinter', 'tkinter.ttk', 'tkinter.colorchooser',
                   'tkinter.filedialog', 'tkinter.messagebox', 'tkinter.simpledialog',
                   'tkinter.font', 'urllib.request', 'urllib.parse', 'urllib.error', 'json', 'threading',
                   'html', 'html.parser', 'html.entities', 'atexit', 'shutil',
                   'hashlib', 'socket', 'struct', 'webbrowser', 'queue', 'pathlib',
                   'pypinyin', 'psutil', 'http.server', 'sqlite3', 'base64', 'ast',
                   'socketserver', 'qrcode', 'qrcode.image', 'qrcode.image.base',
                   'qrcode.image.pil', 'qrcode.image.pure', 'qrcode.constants',
                   'PIL.ImageTk', 'PIL.ImageDraw', 'PIL.ImageGrab', 'PIL.ImageChops',
                   'PIL.ImageStat', 'PIL.ImageFont', 'PIL.ImageFilter', 'queue',
                   'web_link', 'concurrent.futures', 'vault',
                   'cryptography', 'cryptography.hazmat',
                   'cryptography.hazmat.primitives.ciphers',
                   'cryptography.hazmat.primitives.ciphers.aead',
                   'cryptography.hazmat.primitives.kdf.scrypt',
                   'cryptography.hazmat.bindings._rust'] + LUNAR_IMPORTS,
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
    [],
    exclude_binaries=True,
    name='MStart',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(ROOT, 'assets', 'icons', 'app.ico')],
)

# onedir（目录模式）而不是 onefile：onefile 每次启动都要把 28MB 解压到
# %TEMP%\_MEIxxxxx，而且同一个 exe 文件名会一直复用同一个解压目录——
# 换新版本覆盖旧 exe 时，跑的还是旧目录里的旧代码，改了什么都不生效。
# 目录模式没有这个坑，启动也快得多。
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='MStart',
)