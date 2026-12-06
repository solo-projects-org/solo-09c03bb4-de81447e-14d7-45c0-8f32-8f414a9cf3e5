"""对开旧报页缝登记与 OCR 框归页服务。

模块划分：
- ``db``：SQLite 连接、建表与事务辅助；
- ``schemas``：FastAPI/Pydantic 请求模型；
- ``service``：领域逻辑（改缝一次、框坐标还原/归页/换算、现行两页快照装配）；
- ``main``：FastAPI 路由与异常处理。
"""

__version__ = "1.0.0"
