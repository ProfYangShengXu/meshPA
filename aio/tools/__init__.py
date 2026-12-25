"""离线运维脚本集合。

这里的模块都不进 ``app.main`` 的装配路径，也不被 ``search`` 读取；
``tools.reserve_ingest`` 只写 ``data/reserve/``，永不写 ``data/catalog.jsonl``。
"""
