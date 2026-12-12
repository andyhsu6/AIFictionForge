"""提示词模板内容的稳定哈希口径（SHA-256 前 16 位十六进制）。

统一放在 core 层，避免 services 层为了复用哈希而反向依赖 api 模块。
"""
import hashlib


def calculate_content_hash(content: str) -> str:
    """计算模板内容的 SHA-256 哈希（前 16 位十六进制，忽略首尾空白）。"""
    return hashlib.sha256(content.strip().encode("utf-8")).hexdigest()[:16]
