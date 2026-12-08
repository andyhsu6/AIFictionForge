"""静态前端资源的 MIME 类型显式注册与解析（issue #367）。

Windows 注册表可能把 ``.js`` / ``.mjs`` 关联成 ``text/plain``，导致浏览器拒绝以
ESM 方式加载前端产物而白屏。这里维护一份权威映射，注册进 ``mimetypes`` 全局表，
并在返回 ``FileResponse`` 时显式指定 ``media_type``，不依赖系统猜测。

独立轻量模块（仅依赖标准库）以便单测导入时不拉起 ``app.main`` 的 ONNX 依赖。
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

STATIC_MIME_TYPES: dict[str, str] = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".html": "text/html",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".wasm": "application/wasm",
}


def register_static_mime_types() -> None:
    """把标准 MIME 类型注册进 ``mimetypes`` 全局表（覆盖系统注册表推断）。"""
    for suffix, media_type in STATIC_MIME_TYPES.items():
        mimetypes.add_type(media_type, suffix, strict=True)


def get_static_media_type(path: Path) -> str:
    """返回静态资源应使用的 MIME 类型。

    先查本地权威映射，再回退 ``mimetypes.guess_type``，最后兜底二进制流。
    """
    return (
        STATIC_MIME_TYPES.get(path.suffix.lower())
        or mimetypes.guess_type(path.name)[0]
        or "application/octet-stream"
    )
