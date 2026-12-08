"""MemoryService ChromaDB 持久化路径解析单元测试。"""
from __future__ import annotations

import os
from pathlib import Path

from app.services.memory_service import resolve_chroma_db_dir


def test_resolve_chroma_db_dir_is_absolute_and_cwd_independent(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CHROMA_DB_DIR", raising=False)
    expected = (Path(__file__).resolve().parents[2] / "data" / "chroma_db").resolve()

    monkeypatch.chdir(tmp_path)
    resolved_from_tmp = Path(resolve_chroma_db_dir())
    assert resolved_from_tmp.is_absolute()
    assert resolved_from_tmp == expected

    backend_dir = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(backend_dir)
    resolved_from_backend = Path(resolve_chroma_db_dir())
    assert resolved_from_backend == expected


def test_resolve_chroma_db_dir_respects_env_override(tmp_path, monkeypatch) -> None:
    custom_dir = tmp_path / "custom_chroma"
    monkeypatch.setenv("CHROMA_DB_DIR", str(custom_dir))
    assert Path(resolve_chroma_db_dir()) == custom_dir.resolve()
