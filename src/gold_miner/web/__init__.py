"""Web 仪表盘."""
from __future__ import annotations

from runpy import run_module

__all__ = ["main"]


def main() -> None:
    """执行 Streamlit 脚本，导入包时不触发数据获取。"""
    run_module("gold_miner.web.app", run_name="__main__")
