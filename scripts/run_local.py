#!/usr/bin/env python3
"""本地直接启动服务（无需 Docker）：

    pip install -r requirements.txt
    python scripts/run_local.py
    # 自定义：PORT=9000 DB_PATH=/path/to.db python scripts/run_local.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DB_PATH", str(ROOT / "data" / "newspaper.db"))

import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        reload=False,
    )
