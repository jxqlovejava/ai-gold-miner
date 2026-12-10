#!/bin/sh
# adaptive_gold_monitor.py 的串行包装器
#
# 背景（2026-09-18）：
#   crontab 里原本直接每分钟拉起一次本脚本，但脚本会卡住不退出，
#   导致实例线性堆积——实测 10 分钟内从 34 个涨到 69 个，
#   系统 load average 冲到 450+，整机被拖死。
#
# 本包装器做两件事：
#   ① 串行锁：上一实例还活着就跳过本轮，杜绝堆积（持有进程已死则自动接管，不会死锁）
#   ② 硬超时：单次运行超过 MAX_SECONDS 就终止，避免卡死的实例永久占锁
#
# crontab 用法：
#   * * * * * /bin/sh /Users/jiangxiaoqiang/Documents/workspace/ai-gold-miner/scripts/run_adaptive_monitor.sh

set -u

PROJ="/Users/jiangxiaoqiang/Documents/workspace/ai-gold-miner"
LOCK="/tmp/ai-gold-miner.adaptive.lock"
LOG="$PROJ/logs/adaptive_monitor.log"
SKIP_LOG="$PROJ/logs/adaptive_monitor_skips.log"
MAX_SECONDS=240

cd "$PROJ" || exit 1

# ---- ① 串行锁 ----
if [ -f "$LOCK" ]; then
  OLD=$(cat "$LOCK" 2>/dev/null || echo "")
  if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] 上一实例 PID $OLD 仍在运行，本轮跳过" >> "$SKIP_LOG"
    exit 0
  fi
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] 接管陈旧锁（PID ${OLD:-空} 已不存在）" >> "$SKIP_LOG"
fi
echo $$ > "$LOCK"
trap 'rm -f "$LOCK"' EXIT INT TERM

# ---- ② 硬超时 ----
PYTHONPATH=src /opt/homebrew/bin/python3 scripts/adaptive_gold_monitor.py >> "$LOG" 2>&1 &
CHILD=$!

( sleep "$MAX_SECONDS"; kill -TERM "$CHILD" 2>/dev/null ) &
WATCHDOG=$!

wait "$CHILD"
RC=$?

# 收掉看门狗及其 sleep 子进程，避免留残余
pkill -P "$WATCHDOG" 2>/dev/null
kill "$WATCHDOG" 2>/dev/null

if [ "$RC" -ge 128 ]; then
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] ⚠️ 超时终止：单次运行超过 ${MAX_SECONDS}s，已被强制杀掉（exit=$RC）" >> "$LOG"
fi
exit "$RC"
