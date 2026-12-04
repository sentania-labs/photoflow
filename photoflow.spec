# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_submodules, collect_data_files
import os

# The thumbnail cache (slice 9) decodes with Pillow and, for HEIC, with
# pi-heif (the decode-only build, no x265 encoder), whose wheel carries its
# own libheif and libde265. `collect_all` gathers
# that package's binaries and data so the onefile exe can decode a HEIC;
# a build where the package is absent still builds (HEIC then gets a
# placeholder, and the self-test report says `heic_decoder: false`).
try:
    from PyInstaller.utils.hooks import collect_all

    heif_datas, heif_binaries, heif_hiddenimports = collect_all('pi_heif')
except Exception:  # noqa: BLE001 - absent package, older PyInstaller
    heif_datas, heif_binaries, heif_hiddenimports = [], [], []

# Slice 18: the face pass runs YuNet and SFace through onnxruntime, whose
# wheel carries its own native library and capi package. `collect_all`
# gathers them (and numpy's) so the onefile exe can run the models the
# owner downloads; a build where the package is absent still builds, the
# face pass then refuses with the reason and the self-test report says
# `face_runtime: null`. The models themselves are never bundled.
try:
    ort_datas, ort_binaries, ort_hiddenimports = collect_all('onnxruntime')
except Exception:  # noqa: BLE001 - absent package
    ort_datas, ort_binaries, ort_hiddenimports = [], [], []
try:
    numpy_datas, numpy_binaries, numpy_hiddenimports = collect_all('numpy')
except Exception:  # noqa: BLE001 - absent package
    numpy_datas, numpy_binaries, numpy_hiddenimports = [], [], []

# Ensure third_party is in the path for analysis so PyInstaller can find the vendored packages
pathex = [os.path.abspath('third_party'), os.path.abspath('src')]

hiddenimports = []
# The packaging self-test imports core modules dynamically. Include the full
# first-party package closure so those imports are present in the frozen app.
hiddenimports += collect_submodules('photoflow')
hiddenimports += collect_submodules('pyicloud_ipd')
hiddenimports += collect_submodules('foundation')
hiddenimports += collect_submodules('icloudpd')
hiddenimports += heif_hiddenimports
hiddenimports += ort_hiddenimports
hiddenimports += numpy_hiddenimports
# Slice 17: the AI credential store resolves the keyring backend at run
# time (`keyring.get_keyring()`), which imports `keyring.backends.*` by
# name; on the target machine that is `keyring.backends.Windows`, which
# nothing imports statically. Collected whole so the frozen exe finds
# Credential Manager and never falls back to the encrypted file for want
# of a module.
hiddenimports += collect_submodules('keyring')
hiddenimports += collect_submodules('keyrings.alt')
# Slice 19: numpy ranks the semantic search. PyInstaller's own hook
# collects it; named here so a build without it is a visible failure of
# the analysis rather than a silent fall back to the slow ranking.
hiddenimports += ['numpy', 'tzfpy']
# ZoneInfo loads tzdata's regional packages by name on Windows.
hiddenimports += collect_submodules('tzdata')
hiddenimports += [
    'PySide6.QtCore',
    'PySide6.QtGui',
    'PySide6.QtWidgets',
    'PIL',
    'PIL.Image',
    'PIL.ImageOps',
    'PIL.JpegImagePlugin',
    'PIL.PngImagePlugin',
    'certifi',
    'requests',
    'urllib3',
    'keyring',
    'keyrings.alt',
    'pytz',
    'tzlocal',
]

a = Analysis(
    ['src/photoflow/gui/app.py'],
    pathex=pathex,
    binaries=heif_binaries + ort_binaries + numpy_binaries,
    datas=heif_datas + ort_datas + numpy_datas + collect_data_files("tzdata") + [
        ("src/photoflow/gui/resources", "photoflow/gui/resources"),
        ("src/photoflow/data", "photoflow/data"),
        ('third_party', 'third_party'),
        ('config/config.example.toml', 'config'),
        ('NOTICE.md', '.'),
        ('LICENSE', '.'),
        # The full LGPL v3 (and incorporated GPL v3) texts, resolved at runtime
        # from sys._MEIPASS/licenses/. Required by read_license_notice(); a build
        # without them fails the licenses_present self-test (finding 6).
        ('licenses', 'licenses'),
    ],
    hiddenimports=hiddenimports,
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
    exclude_binaries=False,
    name='PhotoFlow',
    icon='src/photoflow/gui/resources/photoflow.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX is disabled to reduce antivirus false-positive risk and runner drift.
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
