"""【已弃用】8 进程并行回填脚本（baostock 时代产物）。

数据源已切换为同花顺 Fuyao（见 sequoia_x/data/fuyao.py），
本脚本依赖的 _bs_fetch_batch 已随 baostock 移除。
回填请直接使用：python main.py --backfill
"""

import sys

print("本脚本已弃用：数据源已切换为 Fuyao，请改用 python main.py --backfill")
sys.exit(0)

import sqlite3  # noqa: F401
import time  # noqa: F401
from datetime import date  # noqa: F401
from multiprocessing import Pool  # noqa: F401

from dotenv import load_dotenv  # noqa: F401

load_dotenv()

sys.path.insert(0, ".")

import pandas as pd  # noqa: E402,F401

from sequoia_x.core.config import get_settings  # noqa: E402,F401
from sequoia_x.data.engine import DataEngine, _bs_fetch_batch  # noqa: E402,F401

CHUNK_SIZE = 100  # 每块股票数（进度粒度）
N_WORKERS = 8

_INSERT_SQL = (
    "INSERT OR REPLACE INTO stock_daily "
    "(symbol, date, open, high, low, close, volume, turnover) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


def main() -> None:
    settings = get_settings()
    engine = DataEngine(settings)

    today_str = date.today().strftime("%Y-%m-%d")
    all_symbols = engine.get_all_symbols()

    with sqlite3.connect(engine.db_path) as conn:
        done = {
            row[0]
            for row in conn.execute("SELECT DISTINCT symbol FROM stock_daily").fetchall()
        }

    todo = [s for s in all_symbols if s not in done]
    print(f"总股票 {len(all_symbols)}，已完成 {len(done)}，待回填 {len(todo)}")

    if not todo:
        print("全部完成，无需回填")
        return

    tasks = [
        (symbol, engine._to_baostock_code(symbol), engine.start_date, today_str)
        for symbol in todo
    ]
    chunks = [tasks[i : i + CHUNK_SIZE] for i in range(0, len(tasks), CHUNK_SIZE)]

    t0 = time.time()
    total_rows = 0
    with Pool(N_WORKERS) as pool:
        for i, batch in enumerate(pool.imap_unordered(_bs_fetch_batch, chunks), 1):
            if not batch:
                continue
            df = pd.DataFrame(
                batch,
                columns=["symbol", "date", "open", "high", "low", "close", "volume", "turnover"],
            )
            for col in ["open", "high", "low", "close", "volume", "turnover"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna(subset=["close"])
            df = df[df["volume"] > 0]

            records = list(
                df[["symbol", "date", "open", "high", "low", "close", "volume", "turnover"]]
                .itertuples(index=False, name=None)
            )
            with sqlite3.connect(engine.db_path, timeout=60) as conn:
                conn.executemany(_INSERT_SQL, records)
                conn.commit()

            total_rows += len(records)
            elapsed = time.time() - t0
            speed = i * CHUNK_SIZE / elapsed if elapsed > 0 else 0
            remaining = (len(tasks) - i * CHUNK_SIZE) / max(speed, 1e-6) / 60
            print(
                f"[{i * CHUNK_SIZE}/{len(tasks)}] 累计写入 {total_rows} 行，"
                f"速率 {speed:.1f} 只/秒，预计剩余 {remaining:.1f} 分钟",
                flush=True,
            )

    print(f"回填完成：共写入 {total_rows} 行，耗时 {(time.time() - t0) / 60:.1f} 分钟")


if __name__ == "__main__":
    main()
