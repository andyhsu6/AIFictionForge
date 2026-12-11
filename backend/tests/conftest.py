"""pytest 配置：确保 backend 可导入，并固定数据库/模型导入顺序避免循环导入。"""
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# 先完整初始化 app.database -> app.models 链，避免测试模块导入 service 时
# 出现 "cannot import name 'Project' from partially initialized module" 循环导入
import app.database  # noqa: E402,F401


def pytest_configure(config) -> None:
    """在离线 --collect-only 收集闸门下跳过 457MB ONNX 模型权重加载。

    GitHub Actions runner 不包含 gitignored 的 backend/embedding/ 模型目录，
    而 app.services.memory_service 在模块导入期会实例化 MemoryService →
    OnnxEmbeddingModel。仅在 --collect-only 且 ONNX_EMBEDDING_OFFLINE 开启时
    拦截权重加载，使全量测试文件都能走完真实 import 链与 pytest 收集；
    正常执行测试时完全不介入。
    """
    if not getattr(config.option, "collectonly", False):
        return
    if os.getenv("ONNX_EMBEDDING_OFFLINE", "").lower() not in {"1", "true", "yes", "on"}:
        return

    from app.services import onnx_embedding

    def _collect_only_stub_init(self, model_dir=None) -> None:
        self.model_dir = Path("<collect-only-stub>")
        self.max_seq_length = 128
        self.embedding_dimension = 384

    onnx_embedding.OnnxEmbeddingModel.__init__ = _collect_only_stub_init
