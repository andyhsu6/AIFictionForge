"""Task 1 基线验证：cfl@6594e32 协议原语、4270 词通用词表快照与上游配置项。"""

from pathlib import Path

from app.config import settings
from cfl.manifest import check_manifest, diff_manifest, resolve_safe_path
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
