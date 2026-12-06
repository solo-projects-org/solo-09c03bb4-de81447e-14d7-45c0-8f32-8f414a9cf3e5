"""交付物核对：Dockerfile / docker-compose.yml / 演示脚本齐备且关键配置正确。"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_uses_fastapi_and_healthcheck():
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.11" in df
    assert "requirements.txt" in df
    assert "uvicorn" in df and "app.main:app" in df
    assert "EXPOSE 8000" in df
    assert "HEALTHCHECK" in df
    assert "DB_PATH=/data/newspaper.db" in df


def test_compose_services_and_demo_profile():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "api" in services
    api = services["api"]
    assert api["ports"] == ["8000:8000"]
    assert api["environment"]["DB_PATH"] == "/data/newspaper.db"
    assert "newspaper-data" in api["volumes"][0] or any(
        "newspaper-data" in str(v) for v in api["volumes"])
    assert api.get("healthcheck")
    # 演示服务：用同一镜像运行标准库演示脚本，依赖 api 健康
    assert "demo" in services
    demo = services["demo"]
    assert demo["command"] == ["python", "scripts/demo.py"]
    assert "demo" in demo.get("profiles", [])
    assert demo["depends_on"]["api"]["condition"] == "service_healthy"
    # 顶层声明了名为 newspaper-data 的命名卷（裸声明在 YAML 中解析为 None，合法）
    assert "newspaper-data" in compose.get("volumes", {})


def test_demo_scripts_cover_required_requests():
    sh = (ROOT / "scripts" / "demo.sh").read_text(encoding="utf-8")
    py = (ROOT / "scripts" / "demo.py").read_text(encoding="utf-8")
    # 改缝
    assert "/seam" in sh and "SEAM" in sh.upper() or "seam_x" in sh
    # 一页复扫与旧结果迟到（脚本中有明确阶段标记）
    for marker in ("改缝", "复扫", "迟到"):
        assert marker in sh, f"demo.sh 缺少阶段标记 {marker}"
        assert marker in py, f"demo.py 缺少阶段标记 {marker}"
    assert "/api/ocr-results" in sh and "/api/ocr-results" in py
