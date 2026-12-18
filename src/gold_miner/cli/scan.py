"""Scan command handler."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import TextIO

from loguru import logger

from gold_miner.config import settings
from gold_miner.pipeline.analysis import AnalysisContext, AnalysisPipeline


class _ReportTee:
    """同时写原 stdout 与报告文件的流代理.

    scan 的报告主体（信号表格/军规/Agent博弈等）走 print → sys.stdout，
    loguru 过程日志走 stderr。本类只 tee stdout，保证控制台实时输出
    （输出铁律）+ 文件完整留档两不误。
    """

    def __init__(self, stream: TextIO, report: TextIO) -> None:
        self._stream = stream
        self._report = report

    def write(self, data: str) -> int:
        self._stream.write(data)
        self._report.write(data)
        return len(data)

    def flush(self) -> None:
        self._stream.flush()
        self._report.flush()

    def __getattr__(self, name: str) -> object:
        return getattr(self._stream, name)


def _run_with_report(run, report_file: str | None):
    """在 report_file 上 tee stdout 执行 run()；report_file 为空则原样运行.

    原子写入：先写 <report>.tmp，成功后 os.replace 到目标路径。
    防止并行读取方（quick_scan 启动批的 Read）读到半截文件——
    2026-08-22 事故：scan 渐进写入期间 Read 得到 1 行警告，引发连环排障调用。
    """
    if not report_file:
        return run()
    report_path = Path(report_file)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = report_path.with_suffix(report_path.suffix + ".tmp")
    result = None
    with open(tmp_path, "w", encoding="utf-8") as f:
        tee = _ReportTee(sys.stdout, f)
        try:
            with contextlib.redirect_stdout(tee):
                result = run()
        finally:
            tee.flush()
    if result is not None:
        os.replace(tmp_path, report_path)
    else:
        # run() 失败（如金价数据获取失败）：不把半截 tmp 落成正式报告
        tmp_path.unlink(missing_ok=True)
    return result


def run_scan(days: int = 30, with_news: bool = True, with_sentiment: bool = True, deep: bool = False,
             report_file: str | None = None) -> None:
    """运行完整扫描流程 — 委托给 AnalysisPipeline.

    Args:
        days: 回溯天数
        with_news: 启用新闻分析
        with_sentiment: 启用情绪分析
        deep: 使用 LLM 深度分析
        report_file: 非空时把完整报告（print 输出）tee 到该文件，同时保留控制台输出
    """
    if settings.demo_mode:
        logger.info("[Demo 模式] 关闭新闻/情绪/Polymarket/LLM 深度分析")
        with_news = False
        with_sentiment = False
        deep = False

    logger.info("=" * 50)
    logger.info("开始黄金投资决策扫描")
    if report_file:
        logger.info(f"报告将保存到: {report_file}")
    logger.info("=" * 50)

    def _do_scan():
        ctx = AnalysisContext(
            days=days,
            with_news=with_news,
            with_sentiment=with_sentiment,
            deep=deep,
            risk_profile=settings.risk_profile,
        )
        pipeline = AnalysisPipeline()
        result = pipeline.run(ctx)
        if result.gold_df.empty:
            logger.error("扫描失败: 无法获取金价数据")
            return
        logger.info("扫描完成")
        return result

    result = _run_with_report(_do_scan, report_file)
    if result is not None:
        logger.info(f"报告已保存: {report_file}") if report_file else None
