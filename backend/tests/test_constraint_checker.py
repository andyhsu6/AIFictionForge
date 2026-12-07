"""TDD 回归测试：独立只读章节约束体检模块（跨题材词汇 + 战力尺度膨胀）。"""
from __future__ import annotations

import json
import shutil

import pytest

from app.services.constraint_checker import (
    check_chapter_text,
    format_check_report,
)


def test_clean_wuxia_prose_has_zero_hits():
    text = (
        "暮色沉下来，甲某收刀入鞘，沿青石巷缓步前行。"
        "他想起千里之外的京城旧事，又望向山崖下百丈深谷，只觉掌心微凉。"
        "方才那一记快刀虽只逼退对手半步，却已让他试出对方内劲虚实。"
    )
    result = check_chapter_text(text, label="第1章 测试")
    assert result.passed is True
    assert result.hits == []
    assert result.char_count == len(text)


def test_detects_cross_genre_xianxia_terms_with_snippets():
    text = (
        "他盘膝坐于石台，运转功法吸纳天地灵气，试图一举冲破筑基瓶颈，"
        "同时放出神识探查院外动静。"
    )
    result = check_chapter_text(text, label="第2章 越界样本")
    assert result.passed is False
    matched_terms = {hit.match for hit in result.hits}
    assert {"灵气", "筑基", "神识"}.issubset(matched_terms)
    for hit in result.hits:
        assert hit.category == "cross_genre_term"
        assert hit.severity == "high"
        assert hit.match in hit.snippet
        assert hit.offset >= 0


def test_detects_scale_inflation_and_non_wuxia_flight():
    text = (
        "来人冷笑一声，抬手挥出一道剑气横扫十丈开外的青石碑，"
        "随后足尖一点竟凌空而立，转眼便施展缩地成寸消失在夜色中。"
    )
    result = check_chapter_text(text, label="第3章 尺度膨胀样本")
    assert result.passed is False
    categories = {hit.category for hit in result.hits}
    assert "scale_inflation" in categories
    matches = " ".join(hit.match for hit in result.hits)
    assert "剑气" in matches
    assert "凌空而立" in matches
    assert "缩地成寸" in matches


def test_supports_extra_forbidden_terms_and_report_formatting():
    text = "他在案头翻开一本残卷，上面赫然写着禁忌秘法四字。"
    result = check_chapter_text(
        text,
        label="第4章 自定义词样本",
        extra_forbidden_terms=["禁忌秘法"],
    )
    assert result.passed is False
    assert len(result.hits) == 1
    assert result.hits[0].category == "custom_forbidden_term"
    assert result.hits[0].match == "禁忌秘法"

    report = format_check_report([result])
    assert "第4章 自定义词样本" in report
    assert "禁忌秘法" in report
    assert "1 处命中" in report


# ---------------------------------------------------------------------------
# cfl 词库快照通道
# ---------------------------------------------------------------------------

from app.services.constraint_checker import (  # noqa: E402
    DEFAULT_LEXICON_ROOT,
    format_scan_report,
    get_compiled_scanner,
    main,
    scan_chapter_with_cfl,
)


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_scanner_uses_explicit_snapshot_and_hits_lru_cache():
    get_compiled_scanner.cache_clear()

    first = get_compiled_scanner(genre="武侠")
    second = get_compiled_scanner(genre="武侠")

    assert first is second
    assert get_compiled_scanner.cache_info().hits >= 1
    assert first.applied_rules == ("rule:wuxia",)


def test_mixed_genre_resolves_priority_and_blocks_remaining():
    scanner = get_compiled_scanner(genre="都市修仙")
    assert set(scanner.applied_rules) == {"rule:urban", "rule:xianxia"}

    text = (
        "他一边用智能手机查看消息，一边放出神识吸纳灵气。"
        "远处星舰悬停，敌人斗气汹涌。"
    )
    report = scanner.scan_text(text, label="混合题材")

    banned = {hit.term for hit in report.hits}
    assert {"星舰", "斗气"}.issubset(banned)
    assert {"灵气", "神识", "智能手机"}.isdisjoint(banned)


def test_empty_or_unknown_genre_has_no_rules_and_no_false_positive():
    for genre in ("", "未知小众题材"):
        scanner = get_compiled_scanner(genre=genre)
        assert scanner.applied_rules == ()

        report = scanner.scan_text("他放出神识观察四周。", label="未匹配")
        assert report.hits == []


def test_script_purity_zh_hans_detects_traditional_and_suggests():
    scanner = get_compiled_scanner(genre="武侠", script_mode="zh-Hans")
    report = scanner.scan_text("他拔出寶劍，深吸一口真氣。", label="简中混繁")

    found = {hit.char: hit.suggested for hit in report.script_hits}
    assert found.get("劍") == "剑"
    assert found.get("氣") == "气"
    assert report.has_hard_issues is True


def test_script_purity_zh_hant_detects_simplified_and_folds_terms():
    scanner = get_compiled_scanner(genre="武侠", script_mode="zh-Hant")
    report = scanner.scan_text(
        "他收斂神識，吸納天地靈氣，手中长剑泛着气机。",
        label="繁中混简",
    )

    script_chars = {hit.char for hit in report.script_hits}
    assert "剑" in script_chars
    assert "气" in script_chars

    banned = {hit.term for hit in report.hits}
    assert {"神识", "灵气"}.issubset(banned)


def test_script_purity_off_disables_checks():
    scanner = get_compiled_scanner(genre="武侠", script_mode="off")
    report = scanner.scan_text("他拔出寶劍，深吸一口真氣。", label="关闭简繁校验")
    assert report.script_hits == []


def test_exemptions_frequency_threshold_and_style_warning_switch():
    # 武侠题材会硬禁修仙词库，便于验证豁免逻辑
    wuxia = get_compiled_scanner(genre="武侠", script_mode="off")
    # 词条自带豁免「各显神通」不应误报「神通」
    exempted = wuxia.scan_text("众人各显神通，闯过此关。", label="自带豁免")
    assert all(hit.term != "神通" for hit in exempted.hits)

    # 调用方 exempt_terms 放行指定词
    caller_exempt = get_compiled_scanner(
        genre="武侠", script_mode="off", exempt_terms=["灵气"]
    )
    report = caller_exempt.scan_text("他吐纳灵气，运转神识。", label="调用方豁免")
    terms = {hit.term for hit in report.hits}
    assert "灵气" not in terms
    assert "神识" in terms

    # min_occurrences：出现 2 次不触发，3 次触发
    style = get_compiled_scanner(genre="", script_mode="off")
    two = style.scan_text("他淡淡道。她又淡淡道。", label="两次")
    assert all(hit.term != "淡淡道" for hit in two.warnings)
    three = style.scan_text("淡淡道，淡淡道，淡淡道。", label="三次")
    assert any(hit.term == "淡淡道" for hit in three.warnings)

    # include_style_warnings=False 关闭风格预警
    no_style = get_compiled_scanner(
        genre="", script_mode="off", include_style_warnings=False
    )
    silent = no_style.scan_text("淡淡道，淡淡道，淡淡道。", label="关闭预警")
    assert silent.warnings == []


def test_format_scan_report_supports_single_and_sequence():
    scanner = get_compiled_scanner(genre="都市修仙", script_mode="zh-Hans")
    clean = scanner.scan_text("他回到出租屋，打开电脑整理报表。", label="日常")
    dirty = scanner.scan_text("他驾驶星舰，催动斗气。", label="跨题材")
    warned = scanner.scan_text("淡淡道，淡淡道，淡淡道。", label="预警样本")

    single = format_scan_report(dirty)
    assert "跨题材" in single
    assert "星舰" in single
    assert "太空舰" in single  # 替换建议 note

    combined = format_scan_report([clean, dirty, warned])
    assert "共 3 篇" in combined
    assert "太空舰" in combined
    assert "仅供参考" in combined
    assert "合并对话标签" in combined


def test_scan_chapter_with_cfl_reuses_supplied_scanner():
    scanner = get_compiled_scanner(genre="武侠", script_mode="off")
    report = scan_chapter_with_cfl(
        "他收敛神识。", label="复用扫描器", genre="都市", scanner=scanner
    )
    assert report.label == "复用扫描器"
    assert report.genre == "武侠"
    assert any(hit.term == "神识" for hit in report.hits)


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------


def test_cli_clean_file_returns_zero(tmp_path, capsys):
    target = tmp_path / "clean.txt"
    target.write_text("他收刀入鞘，沿青石巷缓步前行。", encoding="utf-8")

    code = main([str(target), "--genre", "武侠"])

    assert code == 0
    assert "词库扫描完成" in capsys.readouterr().out


def test_cli_hard_term_returns_one(tmp_path, capsys):
    target = tmp_path / "dirty.txt"
    target.write_text("他驾驶星舰驶入战场。", encoding="utf-8")

    code = main([str(target), "--genre", "都市"])

    assert code == 1
    assert "星舰" in capsys.readouterr().out


def test_cli_json_output_payload(tmp_path, capsys):
    target = tmp_path / "clean.txt"
    target.write_text("他收刀入鞘。", encoding="utf-8")

    code = main([str(target), "--genre", "武侠", "--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["genre"] == "武侠"
    assert payload["script_mode"] == "zh-Hans"
    assert payload["applied_rules"] == ["rule:wuxia"]
    assert payload["has_hard_issues"] is False
    assert payload["report_count"] == 1
    assert payload["reports"][0]["label"] == "clean.txt"


def test_cli_directory_scan_and_pattern(tmp_path, capsys):
    (tmp_path / "a.txt").write_text("他收刀入鞘。", encoding="utf-8")
    (tmp_path / "b.txt").write_text("星舰跃迁。", encoding="utf-8")
    (tmp_path / "c.md").write_text("星舰跃迁。", encoding="utf-8")

    code = main([str(tmp_path), "--genre", "都市"])

    assert code == 1
    out = capsys.readouterr().out
    assert "共 2 篇" in out

    code_md = main([str(tmp_path), "--genre", "都市", "--pattern", "*.md"])
    assert code_md == 1
    assert "共 1 篇" in capsys.readouterr().out


def test_cli_warning_only_returns_zero_and_no_style_switch(tmp_path, capsys):
    target = tmp_path / "warn.txt"
    target.write_text("淡淡道，淡淡道，淡淡道。", encoding="utf-8")

    code = main([str(target), "--script-mode", "off"])
    assert code == 0
    assert "风格预警" in capsys.readouterr().out

    code_no_style = main(
        [str(target), "--script-mode", "off", "--no-style-warnings"]
    )
    assert code_no_style == 0
    assert "风格预警 0 处" in capsys.readouterr().out


def test_cli_script_mode_mixed_returns_one(tmp_path):
    target = tmp_path / "mixed.txt"
    target.write_text("他拔出寶劍。", encoding="utf-8")

    assert main([str(target), "--script-mode", "zh-Hans"]) == 1


def test_cli_extra_dir_with_custom_lexicon_and_rule(tmp_path, capsys):
    extra = tmp_path / "extra"
    _write_json(
        extra / "lexicons" / "custom.json",
        {
            "schema_version": "1.0",
            "version": "1.0.0",
            "lexicon_key": "lexicon:custom",
            "lexicon_type": "domain",
            "name": "自定义词库",
            "exemptions": [],
            "entries": [
                {
                    "term": "玄铁令",
                    "match_mode": "literal",
                    "category": "自定义",
                    "min_occurrences": 1,
                    "note": "自定义测试词",
                    "exemptions": [],
                    "enabled": True,
                }
            ],
        },
    )
    _write_json(
        extra / "rules" / "custom.json",
        {
            "schema_version": "1.0",
            "version": "1.0.0",
            "rule_key": "rule:custom",
            "name": "自定义规则",
            "match_genres": ["自定义"],
            "ban_refs": [{"lexicon_key": "lexicon:custom", "mode": "hard_ban"}],
            "allow_refs": [],
            "extra_terms": [],
            "scale_patterns": [],
            "exemptions": [],
        },
    )
    target = tmp_path / "custom.txt"
    target.write_text("他亮出玄铁令。", encoding="utf-8")

    code = main(
        [
            str(target),
            "--genre",
            "自定义",
            "--extra-dir",
            str(extra),
            "--json",
        ]
    )

    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied_rules"] == ["rule:custom"]
    assert payload["reports"][0]["hits"][0]["term"] == "玄铁令"


def test_cli_explicit_rule_overrides_genre(tmp_path, capsys):
    target = tmp_path / "rule.txt"
    target.write_text("他登上星舰，启动跃迁引擎。", encoding="utf-8")

    code = main([str(target), "--rule", "rule:scifi", "--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied_rules"] == ["rule:scifi"]


def test_cli_error_cases_return_two(tmp_path, capsys):
    clean = tmp_path / "ok.txt"
    clean.write_text("平静的一天。", encoding="utf-8")

    # 目标不存在
    assert main([str(tmp_path / "missing.txt"), "--genre", "武侠"]) == 2
    # 未知规则
    assert main([str(clean), "--rule", "rule:nope"]) == 2
    # 未匹配题材
    assert main([str(clean), "--genre", "未知题材"]) == 2
    # 根目录不存在
    assert main([str(clean), "--root", str(tmp_path / "no_root")]) == 2
    # 附加目录不存在
    assert main([str(clean), "--extra-dir", str(tmp_path / "no_extra")]) == 2

    stderr = capsys.readouterr().err
    assert stderr.count("错误：") >= 5


def test_cli_non_utf8_file_returns_two(tmp_path):
    target = tmp_path / "bad.txt"
    target.write_bytes(b"\xff\xfe\x00\x00")

    assert main([str(target)]) == 2


# ---------------------------------------------------------------------------
# 独立审核回归测试（MAJOR/MINOR 缺口）
# ---------------------------------------------------------------------------


def test_cli_bad_regex_lexicon_returns_two(tmp_path, capsys):
    extra = tmp_path / "bad_extra"
    _write_json(
        extra / "lexicons" / "bad.json",
        {
            "schema_version": "1.0",
            "version": "1.0.0",
            "lexicon_key": "lexicon:bad",
            "lexicon_type": "domain",
            "name": "坏正则词库",
            "exemptions": [],
            "entries": [
                {
                    "term": "(",
                    "match_mode": "regex",
                    "category": "坏正则",
                    "min_occurrences": 1,
                    "note": "",
                    "exemptions": [],
                    "enabled": True,
                }
            ],
        },
    )
    _write_json(
        extra / "rules" / "bad.json",
        {
            "schema_version": "1.0",
            "version": "1.0.0",
            "rule_key": "rule:bad",
            "name": "坏正则规则",
            "match_genres": ["坏正则"],
            "ban_refs": [{"lexicon_key": "lexicon:bad", "mode": "hard_ban"}],
            "allow_refs": [],
            "extra_terms": [],
            "scale_patterns": [],
            "exemptions": [],
        },
    )
    target = tmp_path / "bad_regex.txt"
    target.write_text("任意文本。", encoding="utf-8")

    code = main(
        [str(target), "--genre", "坏正则", "--extra-dir", str(extra)]
    )

    assert code == 2
    assert "错误：" in capsys.readouterr().err


def test_cli_empty_rule_returns_two(tmp_path, capsys):
    target = tmp_path / "dirty.txt"
    target.write_text("他驾驶星舰驶入战场。", encoding="utf-8")

    for empty_rule in ("", "   "):
        code = main([str(target), "--rule", empty_rule])
        assert code == 2
        assert "错误：" in capsys.readouterr().err


def test_get_compiled_scanner_rejects_missing_paths(tmp_path):
    with pytest.raises(FileNotFoundError):
        get_compiled_scanner(genre="武侠", root_dir=tmp_path / "missing")

    with pytest.raises(FileNotFoundError):
        get_compiled_scanner(
            genre="武侠", extra_dirs=[tmp_path / "missing_extra"]
        )


def test_explicit_root_snapshot_copy_scans_independently(tmp_path, capsys):
    dest = tmp_path / "custom_snapshot"
    shutil.copytree(DEFAULT_LEXICON_ROOT, dest)

    scanner = get_compiled_scanner(genre="都市", root_dir=dest)
    report = scanner.scan_text("他驾驶星舰，拔出寶劍。", label="副本样本")
    assert any(hit.term == "星舰" for hit in report.hits)
    assert any(
        hit.char == "劍" and hit.suggested == "剑"
        for hit in report.script_hits
    )

    target = tmp_path / "sample.txt"
    target.write_text("他驾驶星舰，拔出寶劍。", encoding="utf-8")
    code = main([str(target), "--genre", "都市", "--root", str(dest)])

    assert code == 1
    out = capsys.readouterr().out
    assert "星舰" in out
    assert "劍 -> 剑" in out


# ---------------------------------------------------------------------------
# 中文词边界消歧（默认启用内置 zh_boundary_dict.txt）
# ---------------------------------------------------------------------------


def _build_placeholder_boundary_snapshot(root):
    """构建仅含 2 字占位禁词「老百」的极简快照（无 common/ 子目录）。"""
    _write_json(
        root / "lexicons" / "placeholder.json",
        {
            "schema_version": "1.0",
            "version": "1.0.0",
            "lexicon_key": "lexicon:placeholder",
            "lexicon_type": "domain",
            "name": "占位词库",
            "exemptions": [],
            "entries": [
                {
                    "term": "老百",
                    "match_mode": "literal",
                    "category": "占位",
                    "min_occurrences": 1,
                    "note": "",
                    "exemptions": [],
                    "enabled": True,
                }
            ],
        },
    )
    _write_json(
        root / "rules" / "placeholder.json",
        {
            "schema_version": "1.0",
            "version": "1.0.0",
            "rule_key": "rule:placeholder",
            "name": "占位规则",
            "match_genres": ["占位"],
            "ban_refs": [
                {"lexicon_key": "lexicon:placeholder", "mode": "hard_ban"}
            ],
            "allow_refs": [],
            "extra_terms": [],
            "scale_patterns": [],
            "exemptions": [],
        },
    )


def test_default_scanner_uses_zh_boundary_disambiguation(tmp_path):
    root = tmp_path / "snapshot"
    _build_placeholder_boundary_snapshot(root)

    # 快照缺 common/zh_boundary_dict.txt 时回退内置词边界词典。
    scanner = get_compiled_scanner(
        genre="占位", root_dir=root, script_mode="off"
    )
    assert scanner.applied_rules == ("rule:placeholder",)

    # 「老百」嵌在合法 3 字复合词「老百姓」内，跨边界不误报。
    compound = scanner.scan_text("他遇见老百姓在街边。", label="复合词")
    assert all(hit.term != "老百" for hit in compound.hits)

    # 独立出现该 2 字禁词时必须精准命中。
    standalone = scanner.scan_text("他说老百来了。", label="独立词")
    assert any(hit.term == "老百" for hit in standalone.hits)


def test_corrupt_root_boundary_dict_falls_back_to_default(tmp_path):
    root = tmp_path / "corrupt_snapshot"
    _build_placeholder_boundary_snapshot(root)
    corrupt_path = root / "common" / "zh_boundary_dict.txt"
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"\xff\xfe\x00\x00")

    # 非 UTF-8 的损坏词典不得抛出 UnicodeDecodeError，须安全回退内置词典。
    scanner = get_compiled_scanner(
        genre="占位", root_dir=root, script_mode="off"
    )
    assert scanner.applied_rules == ("rule:placeholder",)

    # 回退后的内置词典仍能正确切词：复合词内跨边界不误报。
    compound = scanner.scan_text("他遇见老百姓在街边。", label="复合词")
    assert all(hit.term != "老百" for hit in compound.hits)

    # 独立出现该 2 字禁词时仍精准命中，证明词边界消歧确实生效。
    standalone = scanner.scan_text("他说老百来了。", label="独立词")
    assert any(hit.term == "老百" for hit in standalone.hits)


@pytest.mark.parametrize(
    "empty_payload",
    [b"", b"# version: 1.0.0\n# comment only\n   \n"],
)
def test_empty_or_comment_only_boundary_dict_falls_back_to_default(
    tmp_path, empty_payload
):
    root = tmp_path / "empty_boundary_snapshot"
    _build_placeholder_boundary_snapshot(root)
    empty_path = root / "common" / "zh_boundary_dict.txt"
    empty_path.parent.mkdir(parents=True, exist_ok=True)
    empty_path.write_bytes(empty_payload)

    # 0 字节或纯注释词典视作不可用，须回退内置词边界词典，不得静默退化放行误报。
    scanner = get_compiled_scanner(
        genre="占位", root_dir=root, script_mode="off"
    )
    compound = scanner.scan_text("他遇见老百姓在街边。", label="复合词")
    assert all(hit.term != "老百" for hit in compound.hits)

    standalone = scanner.scan_text("他说老百来了。", label="独立词")
    assert any(hit.term == "老百" for hit in standalone.hits)


def test_zh_boundary_known_straddle_tradeoff_documented():
    """显式记录上游 cfl@683b423 最大匹配词边界消歧的已知取舍（Issue #361）。

    内置 zh_boundary_dict 含合法词条「出神」，因此「他放出神识。」会被切分为
    ``他 | 放 | 出神 | 识``，2 字禁词「神识」跨边界而被抑制；在无跨词粘连的
    「他收敛神识。」中仍精准命中。该语义由上游 cfl 分词词典决定，后续如需调整
    在上游 chinese-fiction-lexicons 仓库演进。
    """
    scanner = get_compiled_scanner(genre="武侠", script_mode="zh-Hans")
    straddled = scanner.scan_text("他放出神识。", label="已知跨词边界取舍")
    assert all(hit.term != "神识" for hit in straddled.hits)

    clean = scanner.scan_text("他收敛神识。", label="无粘连命中")
    assert any(hit.term == "神识" for hit in clean.hits)
