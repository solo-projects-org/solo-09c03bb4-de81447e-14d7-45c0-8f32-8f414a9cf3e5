"""pytest 公共夹具：每个测试使用独立临时 SQLite 库与 FastAPI TestClient。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 导入 app.main 会创建模块级 app（读取 DB_PATH）；指到仓库 data 下的测试库，
# 避免在当前工作目录散落文件。
os.environ.setdefault("DB_PATH", str(ROOT / "data" / "pytest-default.db"))

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(tmp_path / "pytest.db")
    with TestClient(app) as c:
        yield c
