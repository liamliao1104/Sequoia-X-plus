"""数据引擎模块：负责 SQLite 行情数据存储与同花顺 Fuyao 增量同步。"""

import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from sequoia_x.core.config import Settings
from sequoia_x.core.logger import get_logger
from sequoia_x.data.fuyao import FuyaoClient, FuyaoError

logger = get_logger(__name__)


_COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume", "turnover"]

# 股票（后复权）与 ETF（前复权）复权口径不同，分表存储，互不混用
_TABLES = {"stock": "stock_daily", "etf": "etf_daily"}


def _create_table_sql(table: str) -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {table} (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol   TEXT    NOT NULL,
    date     TEXT    NOT NULL,
    open     REAL,
    high     REAL,
    low      REAL,
    close    REAL,
    volume   REAL,
    turnover REAL,
    UNIQUE (symbol, date)
);
"""


def _create_index_sql(table: str) -> str:
    return (
        f"CREATE INDEX IF NOT EXISTS idx_{table}_symbol_date "
        f"ON {table} (symbol, date);"
    )


def _table_of(asset_type: str) -> str:
    try:
        return _TABLES[asset_type]
    except KeyError:
        raise ValueError(f"未知资产类型：{asset_type}") from None


class DataEngine:
    """行情数据引擎，负责 SQLite 存储和同花顺 Fuyao 数据同步。"""

    def __init__(self, settings: Settings) -> None:
        self.db_path: str = settings.db_path
        self.start_date: str = settings.start_date
        self.etf_start_date: str = settings.etf_start_date
        self.etf_refresh_days: int = settings.etf_refresh_days
        self.stock_refresh_days: int = settings.stock_refresh_days
        self._init_db()

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path, timeout=60) as conn:
            for table in _TABLES.values():
                conn.execute(_create_table_sql(table))
                conn.execute(_create_index_sql(table))
            conn.commit()
        logger.info(f"数据库初始化完成：{self.db_path}")

    def _client(self) -> FuyaoClient:
        return FuyaoClient()

    def _get_last_date(self, symbol: str, asset_type: str = "stock") -> str | None:
        table = _table_of(asset_type)
        with sqlite3.connect(self.db_path, timeout=60) as conn:
            row = conn.execute(
                f"SELECT MAX(date) FROM {table} WHERE symbol = ?",
                (symbol,),
            ).fetchone()
        return row[0] if row and row[0] else None

    def get_ohlcv(self, symbol: str, asset_type: str = "stock") -> pd.DataFrame:
        table = _table_of(asset_type)
        with sqlite3.connect(self.db_path, timeout=60) as conn:
            df = pd.read_sql(
                f"SELECT * FROM {table} WHERE symbol = ? ORDER BY date",
                conn,
                params=(symbol,),
            )
        return df

    # ── 数据同步 ──

    def _fetch_and_upsert(
        self,
        symbols: list[str],
        starts: dict[str, str],
        end: str,
        tag: str,
        asset_type: str = "stock",
    ) -> int:
        """按 10 只/批拉取并入库，只保留每只标的 start 之后的行。

        FuyaoClient 自带单请求重试；这里对整批失败再重试一次（指数退避）。
        """
        if not symbols:
            return 0
        table = _table_of(asset_type)
        client = self._client()
        fetch = client.fetch_etf_daily if asset_type == "etf" else client.fetch_daily

        total_rows = 0
        batch = 10
        for i in range(0, len(symbols), batch):
            chunk = symbols[i : i + batch]
            chunk_start = min(starts[s] for s in chunk)
            rows: list[list] | None = None
            for attempt in range(2):
                try:
                    rows = fetch(chunk, chunk_start, end)
                    break
                except FuyaoError as exc:
                    if attempt == 0:
                        logger.warning(f"{tag}: 批次 {chunk[:2]}... 失败: {exc}，60s 后整批重试")
                        time.sleep(60)
                    else:
                        logger.warning(f"{tag}: 批次 {chunk[:2]}... 重试仍失败，跳过: {exc}")
            if not rows:
                continue

            df = pd.DataFrame(rows, columns=_COLUMNS)
            for col in _COLUMNS[2:]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna(subset=["close"])
            df = df[df["volume"] > 0]
            # 只保留该标的实际缺失区间内的行
            keep = [
                r for r in df.itertuples(index=False)
                if not starts[r.symbol] or r.date >= starts[r.symbol]
            ]
            df = pd.DataFrame(keep, columns=_COLUMNS)

            if df.empty:
                continue

            count = len(df)
            placeholders = ",".join("?" * len(chunk))
            with sqlite3.connect(self.db_path, timeout=60) as conn:
                for d in df["date"].unique().tolist():
                    conn.execute(
                        f"DELETE FROM {table} WHERE symbol IN ({placeholders}) AND date = ?",
                        (*chunk, d),
                    )
                df.to_sql(
                    table, conn, if_exists="append",
                    index=False, method="multi", chunksize=500,
                )
                conn.commit()
            total_rows += count

            done = min(i + batch, len(symbols))
            if done % 500 == 0 or done == len(symbols):
                logger.info(f"{tag}: 已处理 {done}/{len(symbols)}，累计写入 {total_rows} 行")
        return total_rows

    def sync_today_bulk(self, asset_types: tuple[str, ...] = ("stock", "etf")) -> int:
        """通过 Fuyao 拉取增量数据（股票后复权 / ETF 前复权），写入各自数据表。

        单请求约 0.3s、批量 10 只/次、无并发限制，全市场增量约 2~4 分钟。
        FuyaoClient 内置 3 次重试，整批失败再退避重试一次。
        """
        total = 0
        for asset_type in asset_types:
            total += self._sync_asset(asset_type)
        return total

    def _sync_asset(self, asset_type: str) -> int:
        """同步单一资产类型；ETF 因前复权会被上游追溯改写，按滚动窗口覆盖写。"""
        today_str = date.today().strftime("%Y-%m-%d")
        table = _table_of(asset_type)

        with sqlite3.connect(self.db_path, timeout=60) as conn:
            rows = conn.execute(
                f"SELECT symbol, MAX(date) FROM {table} GROUP BY symbol"
            ).fetchall()

        if not rows:
            if asset_type == "stock":
                logger.warning("本地无股票数据，请先执行 --backfill")
            else:
                logger.info(
                    "本地无 ETF 数据，跳过同步（先执行 python main.py --backfill --asset etf）"
                )
            return 0

        refresh_days = (
            self.etf_refresh_days if asset_type == "etf" else self.stock_refresh_days
        )
        refresh_start = (date.today() - timedelta(days=refresh_days)).strftime("%Y-%m-%d")

        symbols: list[str] = []
        starts: dict[str, str] = {}
        for symbol, last_date in rows:
            start = (
                (date.fromisoformat(last_date) + timedelta(days=1)).strftime("%Y-%m-%d")
                if last_date
                else today_str
            )
            # 每次同步都回刷最近 N 天：覆盖盘中半成品（盘后重跑即修正当日收盘价），
            # 以及后复权 / 前复权被上游追溯改写的历史行。
            start = min(start, refresh_start)
            symbols.append(symbol)
            starts[symbol] = start

        if not symbols:
            logger.info(f"{asset_type} 已是最新，无需更新")
            return 0

        logger.info(f"{asset_type} 需要更新 {len(symbols)} 只，Fuyao 批量拉取...")
        count = self._fetch_and_upsert(
            symbols, starts, today_str, f"sync-{asset_type}", asset_type
        )
        if count == 0:
            logger.info(f"{asset_type} 无新数据（可能非交易日）")
        else:
            logger.info(f"{asset_type} 同步写入 {count} 行数据")
        return count

    def backfill(self, symbols: list[str], asset_type: str = "stock") -> None:
        """通过 Fuyao 批量回填历史日 K 线数据（股票后复权 / ETF 前复权）。

        - 已入库的自动 skip（只补缺失区间），中断后可重跑续传
        - 批量 10 只/次 + 请求级重试 + 整批退避重试
        """
        today_str = date.today().strftime("%Y-%m-%d")
        base_start = self.start_date if asset_type == "stock" else self.etf_start_date

        symbols = [
            s for s in symbols if not self._is_uptodate(s, today_str, asset_type)
        ]
        logger.info(f"回填 {len(symbols)} 只 {asset_type}（已最新的跳过）")

        starts: dict[str, str] = {}
        for symbol in symbols:
            last_date = self._get_last_date(symbol, asset_type)
            if last_date:
                starts[symbol] = (
                    (date.fromisoformat(last_date) + timedelta(days=1)).strftime("%Y-%m-%d")
                )
            else:
                starts[symbol] = base_start

        count = self._fetch_and_upsert(
            symbols, starts, today_str, f"backfill-{asset_type}", asset_type
        )
        logger.info(f"{asset_type} 回填完成 — 写入 {count} 行")

    def _is_uptodate(self, symbol: str, today_str: str, asset_type: str = "stock") -> bool:
        last_date = self._get_last_date(symbol, asset_type)
        return bool(last_date and last_date >= today_str)

    # ── 股票 / ETF 列表 ──

    def get_all_symbols(self) -> list[str]:
        """通过 Fuyao 全市场快照获取 A 股代码列表（仅沪深）。"""
        try:
            symbols = self._client().get_all_symbols()
            logger.info(f"获取股票列表完成，共 {len(symbols)} 只")
            return symbols
        except FuyaoError as e:
            logger.error(f"获取股票列表失败: {e}")
            return []

    def get_etf_symbols(self) -> list[str]:
        """通过 Fuyao 标的目录获取 ETF 代码列表（不含 LOF/场外基金）。"""
        try:
            symbols = self._client().get_etf_symbols()
            logger.info(f"获取 ETF 列表完成，共 {len(symbols)} 只")
            return symbols
        except FuyaoError as e:
            logger.error(f"获取 ETF 列表失败: {e}")
            return []

    def get_local_symbols(self, asset_type: str = "stock") -> list[str]:
        table = _table_of(asset_type)
        with sqlite3.connect(self.db_path, timeout=60) as conn:
            rows = conn.execute(
                f"SELECT DISTINCT symbol FROM {table}"
            ).fetchall()
        return [row[0] for row in rows]
