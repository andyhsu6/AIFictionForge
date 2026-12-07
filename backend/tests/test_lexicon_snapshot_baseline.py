"""Task 1 基线验证：cfl 协议原语、通用词表快照、词边界词典与上游配置项。"""

import json
from pathlib import Path

from app.config import settings
from cfl.manifest import check_manifest, diff_manifest, resolve_safe_path
from cfl.segmenter import get_builtin_segmenter
from cfl.validator import validate_asset_bytes, validate_repository


def test_snapshot_and_cfl_primitives_baseline():
    root = Path(__file__).resolve().parent.parent / "app" / "data" / "lexicons"
    errors, _ = validate_repository(root)
    assert errors == []
    assert check_manifest(root) == []
    common_words = [
        line
        for line in (root / "common" / "common_words_zh.txt").read_text("utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert len(common_words) == 4270
    assert callable(diff_manifest)
    assert callable(resolve_safe_path)
    assert callable(validate_asset_bytes)
    assert settings.lexicon_upstream_base_url.startswith("https://")
    assert settings.lexicon_upstream_dir
    assert settings.lexicon_upstream_timeout > 0


def test_snapshot_includes_tcm_assets_and_zh_boundary_dict():
    root = Path(__file__).resolve().parent.parent / "app" / "data" / "lexicons"
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))

    assert "lexicon:tcm" in manifest["lexicons"]
    assert "rule:tcm" in manifest["rules"]
    assert "zh_boundary_dict" in manifest["common"]
    assert (
        manifest["common"]["zh_boundary_dict"]["path"]
        == "common/zh_boundary_dict.txt"
    )

    boundary_path = root / "common" / "zh_boundary_dict.txt"
    assert boundary_path.is_file()
    boundary_words = [
        line
        for line in boundary_path.read_text("utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    declared_word_count = manifest["common"]["zh_boundary_dict"]["word_count"]
    assert declared_word_count > 0
    assert len(boundary_words) == declared_word_count

    # 显式路径即可正常构建分段器（绝不依赖 cfl 隐式默认路径）。
    segmenter = get_builtin_segmenter(boundary_path)
    assert callable(segmenter)
    spans = list(segmenter("他沿青石巷缓步前行。"))
    assert spans
    assert all(0 <= start < end <= len("他沿青石巷缓步前行。") for start, end in spans)
