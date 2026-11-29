"""版本单一真源：app.config 的 APP_VERSION 解析链回归测试。

只导入 app.config（不建引擎、不导模型），覆盖纯本机 3 级优先级链：
非空 env APP_VERSION > frontend/package.json > "dev"，
外加"任何文件缺失/损坏都不许在导入期抛异常"。
"""
import json

from app import config


def _wire_sources(monkeypatch, tmp_path, *, package_version=None):
    """把 package.json 源指向 tmp_path，避免依赖真实仓库 package.json。

    package_version=None 表示该文件不存在。
    """
    pj = tmp_path / "missing-package.json"
    if package_version is not None:
        pj = tmp_path / "package.json"
        pj.write_text(json.dumps({"name": "fe", "version": package_version}), encoding="utf-8")
    monkeypatch.setattr(config, "APP_VERSION_PACKAGE_JSON", pj)
    monkeypatch.delenv("APP_VERSION", raising=False)


def test_explicit_env_version_wins(monkeypatch, tmp_path):
    _wire_sources(monkeypatch, tmp_path, package_version="3.0.0")
    monkeypatch.setenv("APP_VERSION", "9.9.9")
    assert config.resolve_app_version() == "9.9.9"


def test_empty_or_whitespace_env_falls_through_to_package_json(monkeypatch, tmp_path):
    _wire_sources(monkeypatch, tmp_path, package_version="3.0.0")
    for raw in ("", "   ", "\t\n"):
        monkeypatch.setenv("APP_VERSION", raw)
        assert config.resolve_app_version() == "3.0.0"


def test_missing_env_reads_package_json(monkeypatch, tmp_path):
    _wire_sources(monkeypatch, tmp_path, package_version="3.0.0")
    assert config.resolve_app_version() == "3.0.0"


def test_missing_package_json_gives_dev(monkeypatch, tmp_path):
    _wire_sources(monkeypatch, tmp_path, package_version=None)
    assert config.resolve_app_version() == "dev"


def test_broken_or_dir_package_json_never_raises(monkeypatch, tmp_path):
    # 真源文件坏掉、字段非字符串或路径是目录时只能回落 "dev"，导入期抛异常会打断每次后端导入
    _wire_sources(monkeypatch, tmp_path, package_version=None)

    broken = tmp_path / "package.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(config, "APP_VERSION_PACKAGE_JSON", broken)
    assert config.resolve_app_version() == "dev"

    non_str = tmp_path / "non-str-package.json"
    non_str.write_text(json.dumps({"name": "fe", "version": 123}), encoding="utf-8")
    monkeypatch.setattr(config, "APP_VERSION_PACKAGE_JSON", non_str)
    assert config.resolve_app_version() == "dev"

    blank_ver = tmp_path / "blank-ver-package.json"
    blank_ver.write_text(json.dumps({"name": "fe", "version": "   "}), encoding="utf-8")
    monkeypatch.setattr(config, "APP_VERSION_PACKAGE_JSON", blank_ver)
    assert config.resolve_app_version() == "dev"

    list_root = tmp_path / "list-package.json"
    list_root.write_text(json.dumps(["1.0.0"]), encoding="utf-8")
    monkeypatch.setattr(config, "APP_VERSION_PACKAGE_JSON", list_root)
    assert config.resolve_app_version() == "dev"

    monkeypatch.setattr(config, "APP_VERSION_PACKAGE_JSON", tmp_path)
    assert config.resolve_app_version() == "dev"


def test_settings_default_comes_from_resolver(monkeypatch, tmp_path):
    _wire_sources(monkeypatch, tmp_path, package_version="3.0.0")
    monkeypatch.delenv("APP_VERSION", raising=False)
    assert config.Settings(_env_file=None).app_version == "3.0.0"


def test_settings_empty_or_whitespace_env_does_not_report_empty_version(monkeypatch, tmp_path):
    # 这一条钉住被修的故障本身：/docs 与 /openapi.json 不许因为空串或纯空白显示空版本
    _wire_sources(monkeypatch, tmp_path, package_version="3.0.0")
    for raw in ("", "   "):
        monkeypatch.setenv("APP_VERSION", raw)
        assert config.Settings(_env_file=None).app_version == "3.0.0"
