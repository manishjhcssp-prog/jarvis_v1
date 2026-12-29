# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir multi-target spec for J.A.R.V.I.S.

Builds two executables sharing a single _internal/ runtime folder:
  - dist/JARVIS/JARVIS.exe      (console=False, windowed HUD launcher)
  - dist/JARVIS/jarvis-mcp.exe  (console=True, untouched stdio MCP server)

Includes CUDA (nvidia-cublas-cu12 / nvidia-cudnn-cu12) for GPU Whisper and
Kokoro language dependencies (misaki, spacy, en_core_web_sm, espeakng_loader,
phonemizer, num2words, curated_transformers).
Does NOT pre-bundle Whisper/Kokoro model weights, data/, captures/, or secrets.
"""

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

block_cipher = None

# Data files & binaries collected carefully from AI/voice/UI dependencies
datas = [
    ("static", "static"),
    ("models", "models"),
]
binaries = []
hiddenimports = [
    "live_voice",
    "google.genai",
    "google.genai.types",
    "adapters",
    "adapters.games",
    "adapters.spotify",
    "adapters.vscode",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "win32com.client",
    "pynput.keyboard._win32",
    "pynput.mouse._win32",
]

# Collect voice/model-loader packages (data + binaries + submodules)
for pkg in (
    "openwakeword",
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "piper",
    "kokoro",
    "misaki",
    "espeakng_loader",
    "phonemizer",
    "en_core_web_sm",
    "num2words",
    "curated_transformers",
    "google.genai",
):
    try:
        d, b, h = collect_all(pkg)
        datas.extend(d)
        binaries.extend(b)
        hiddenimports.extend(h)
    except Exception:
        pass

# Include spaCy data & language submodules (avoid pulling unused dev tests)
try:
    datas.extend(collect_data_files("spacy"))
    hiddenimports.extend(collect_submodules("spacy"))
except Exception:
    pass

# Include NVIDIA CUDA 12 runtime DLLs for GPU Whisper (ctranslate2)
for nv_pkg in ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_runtime", "nvidia.cuda_nvrtc"):
    try:
        d, b, h = collect_all(nv_pkg)
        datas.extend(d)
        binaries.extend(b)
        hiddenimports.extend(h)
    except Exception:
        pass

excludes = [
    "tkinter.test",
    "pytest",
    "IPython",
    "matplotlib",
    "PyInstaller",
]

# Target 1: Windowed HUD app (JARVIS.exe)
a_main = Analysis(
    ["jarvis.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz_main = PYZ(a_main.pure, a_main.zipped_data, cipher=block_cipher)
exe_main = EXE(
    pyz_main,
    a_main.scripts,
    [],
    exclude_binaries=True,
    name="JARVIS",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# Target 2: Console stdio MCP server (jarvis-mcp.exe) — NEVER redirect stdin/stdout
a_mcp = Analysis(
    ["jarvis_mcp.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=[
        "config",
        "system_actions",
        "ui_control",
        "desktop_control",
        "adapters",
        "adapters.games",
        "adapters.spotify",
        "adapters.vscode",
        "win32com.client",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz_mcp = PYZ(a_mcp.pure, a_mcp.zipped_data, cipher=block_cipher)
exe_mcp = EXE(
    pyz_mcp,
    a_mcp.scripts,
    [],
    exclude_binaries=True,
    name="jarvis-mcp",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe_main,
    a_main.binaries,
    a_main.zipfiles,
    a_main.datas,
    exe_mcp,
    a_mcp.binaries,
    a_mcp.zipfiles,
    a_mcp.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="JARVIS",
)
