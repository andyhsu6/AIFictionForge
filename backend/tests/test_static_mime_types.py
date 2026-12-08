"""静态资源 MIME 类型测试（issue #367）。

刻意不导入 ``app.main``：该模块会经 ``memory_service`` 间接加载 457MB ONNX 模型，
离线 CI 环境会卡住。这里只测轻量模块 ``app.core.static_mime``，并用源码守卫
断言 ``main.py`` 确实接了这套逻辑。
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

import pytest

from app.core.static_mime import (
    STATIC_MIME_TYPES,
    get_static_media_type,
    register_static_mime_types,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MAIN_PY = BACKEND_ROOT / "app" / "main.py"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("bundle.js", "text/javascript"),
        ("bundle.JS", "text/javascript"),
        ("bundle.mjs", "text/javascript"),
        ("style.css", "text/css"),
        ("index.html", "text/html"),
        ("logo.svg", "image/svg+xml"),
        ("manifest.json", "application/json"),
        ("module.wasm", "application/wasm"),
    ],
)
def test_get_static_media_type_known_suffixes(name: str, expected: str) -> None:
    assert get_static_media_type(Path(name)) == expected


@pytest.mark.parametrize("name", ["bundle.js", "bundle.mjs", "style.css"])
def test_get_static_media_type_ignores_polluted_registry(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟 Windows 注册表把一切猜成 text/plain，权威映射必须优先。"""
    monkeypatch.setattr(mimetypes, "guess_type", lambda _name: ("text/plain", None))

    assert get_static_media_type(Path(name)) == STATIC_MIME_TYPES[Path(name).suffix]


def test_get_static_media_type_unknown_suffix_falls_back_to_octet_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mimetypes, "guess_type", lambda _name: (None, None))

    assert get_static_media_type(Path("payload.unknown_ext_xyz")) == "application/octet-stream"


def test_register_static_mime_types_updates_global_table() -> None:
    register_static_mime_types()

    assert mimetypes.guess_type("bundle.js")[0] == "text/javascript"
    assert mimetypes.guess_type("bundle.mjs")[0] == "text/javascript"
    assert mimetypes.guess_type("style.css")[0] == "text/css"


def test_main_registers_and_uses_static_media_types() -> None:
    source = MAIN_PY.read_text(encoding="utf-8")

    assert "register_static_mime_types()" in source
    assert "get_static_media_type(resolved_file)" in source
    assert "get_static_media_type(index_file)" in source
