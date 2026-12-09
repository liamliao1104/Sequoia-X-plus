#!/usr/bin/env bash
# Sequoia-X 每日任务入口，供 systemd timer 或 cron 调用。
# 用法：deploy/run_daily.sh [main.py 的参数，例如 --asset etf]
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

# 统一使用北京时间：服务器系统时区可能是 UTC，否则 date.today() 会偏移
export TZ="${TZ:-Asia/Shanghai}"
# uv 通常安装在 ~/.local/bin，systemd/cron 的 PATH 可能不包含它
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"

# 同一时间只允许一个实例，避免定时任务重叠或手动执行冲突
exec 9>"$LOG_DIR/.run.lock"
if ! flock -n 9; then
    echo "[$(date '+%F %T')] 已有任务在运行，跳过本次" >>"$LOG_DIR/scheduler.log"
    exit 0
fi

LOG_FILE="$LOG_DIR/run-$(date '+%Y-%m-%d').log"

{
    echo "===== $(date '+%F %T') 开始执行 ====="
    set +e
    if command -v uv >/dev/null 2>&1; then
        uv run --frozen python main.py "$@"
    elif [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
        "$PROJECT_DIR/.venv/bin/python" main.py "$@"
    else
        echo "未找到 uv，也未找到 $PROJECT_DIR/.venv/bin/python" >&2
        false
    fi
    rc=$?
    set -e
    echo "===== $(date '+%F %T') 执行结束 (exit=$rc) ====="
    exit "$rc"
} >>"$LOG_FILE" 2>&1
