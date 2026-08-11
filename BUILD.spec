# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置: python -m PyInstaller BUILD.spec"""

datas = [
    ("web", "web"),
    ("workflow_default.json", "."),
    (".env.example", "."),
    ("build_system.py", "scripts"),
    ("chain_build.py", "scripts"),
    ("planner.py", "scripts"),
    ("reviewer.py", "scripts"),
    ("merger.py", "scripts"),
]

a = Analysis(
    ["webui.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=["chain_build", "build_system"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "win32", "win32com", "pythoncom", "pywintypes", "_win32sysloader",
        "win32api", "win32con", "win32gui", "win32timezone", "win32file",
        "win32event", "win32clipboard", "win32security", "win32process",
        "win32pipe", "win32net", "pywin32_bootstrap", "pywin32",
        "torch", "torchvision", "torchaudio", "torchtext", "triton",
        "bitsandbytes", "accelerate", "transformers", "tokenizers",
        "diffusers", "datasets", "gradio", "pyarrow", "polars", "nltk",
        "av", "soundfile", "sounddevice", "librosa", "scipy", "sklearn",
        "scikit_learn", "skimage", "aiohttp", "matplotlib", "PIL",
        "huggingface_hub", "safetensors", "pandas", "numpy",
        "keras", "tensorflow", "jax", "cv2", "paddle", "moviepy",
        "easyocr", "ultralytics", "faiss",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="webui",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="BUILD",
)