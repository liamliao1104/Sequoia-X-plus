"""同花顺 Fuyao API 客户端：Sequoia-X 的行情数据源（替代 baostock）。

接口约定（2026-12 实测）：
  - 鉴权：Header X-api-key，Key 从环境变量 HITHINK_FINANCE_API_KEY 读取
  - 全市场快照（不带参数）返回 ~5226 只 .SH/.SZ 股票，可作股票列表来源
  - 历史 K 线：/api/a-share/prices/historical（单只）、historical-batch（批量，10 只/次）
  - 成交额与 baostock 完全一致；后复权算法与 baostock 不同（不能混库）
  - 后复权 volume 为复权口径（原始股数 ÷ 因子），库内自洽即可
  - 无换手率字段（turn），流通市值类指标不可用
  - 北交所（.BJ）无历史 K 线，本系统沿用仅覆盖沪深主板的口径

ETF 接口与股票不同（2026-12 文档）：
  - 代码表：/api/meta/tickers/list?asset_type=fund-etf（分页，单页最多 10000 条）
  - 历史日 K：/api/fund/market/historical-batch（10 只/次），仅 1d、仅 ETF（LOF 无历史）
  - 历史行情固定前复权且无 adjust 参数，单次查询窗口最长 5 个自然年
  - 与股票后复权口径不同，因此 ETF 单独入库，绝不与 stock_daily 混表
"""

import os
import time
from datetime import date, datetime, timedelta

import requests

BASE_URL = "https://fuyao.aicubes.cn"
BATCH_SIZE = 10  # historical-batch 单次上限（实测 10 只/次稳定）
_MAX_RETRIES = 3
_TICKER_PAGE_SIZE = 10000  # /api/meta/tickers/list 单页上限
_ETF_LOOKBACK_YEARS = 5  # 服务端 ETF 历史数据保留时长（自然年）


class FuyaoError(RuntimeError):
    """Fuyao API 请求失败。"""


def to_thscode(symbol: str) -> str:
    """纯数字代码 -> 同花顺 thscode。

    股票：6/9 开头 -> .SH，其余 -> .SZ。
    ETF：5 开头 -> .SH（510300 等），1 开头 -> .SZ（159915 等）。
    A 股没有 1/5 开头的代码，两条规则不会冲突。
    """
    return f"{symbol}.SH" if symbol.startswith(("6", "9", "5")) else f"{symbol}.SZ"


class FuyaoClient:
    """Fuyao REST 客户端（线程安全性与 baostock 相同：单线程使用）。"""

    def __init__(self, timeout: int = 30) -> None:
        self.api_key: str = os.environ.get("HITHINK_FINANCE_API_KEY", "")
        if not self.api_key:
            raise FuyaoError("HITHINK_FINANCE_API_KEY 未配置（.env）")
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"X-api-key": self.api_key})

    def _get(self, path: str, params: dict | None = None) -> dict:
        """GET 请求，带 3 次重试（间隔 2s/4s）。"""
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES):
            try:
                r = self._session.get(
                    f"{BASE_URL}{path}", params=params, timeout=self.timeout
                )
                body = r.json()
                if r.status_code == 200 and body.get("code") == 0:
                    return body.get("data") or {}
                raise FuyaoError(
                    f"HTTP {r.status_code}: {body.get('message', str(body)[:120])}"
                )
            except (requests.RequestException, FuyaoError, ValueError) as exc:
                last_exc = exc
                if attempt < _MAX_RETRIES - 1:
                    time.sleep(2 ** (attempt + 1))
        raise FuyaoError(f"{path} 请求失败（重试 {_MAX_RETRIES} 次）：{last_exc}")

    # ── 股票列表 ──

    def get_all_symbols(self) -> list[str]:
        """全市场 A 股代码（仅沪深，与 baostock 时代口径一致）。"""
        data = self._get("/api/a-share/prices/snapshot")
        symbols: list[str] = []
        for item in data.get("item", []):
            thscode = item.get("thscode", "")
            if not thscode.endswith((".SH", ".SZ")):
                continue
            code = thscode.split(".")[0]
            if len(code) == 6 and code.isdigit():
                symbols.append(code)
        return symbols

    def _iter_etf_tickers(self):
        """分页遍历 ETF 代码表条目（ticker/name/thscode 等）。"""
        offset = 0
        while True:
            data = self._get(
                "/api/meta/tickers/list",
                {
                    "asset_type": "fund-etf",
                    "limit": _TICKER_PAGE_SIZE,
                    "offset": offset,
                },
            )
            items = data.get("item", [])
            yield from items
            if len(items) < _TICKER_PAGE_SIZE:
                break
            offset += _TICKER_PAGE_SIZE

    def get_etf_symbols(self) -> list[str]:
        """全市场 ETF 代码（纯 6 位数字，不含 LOF/场外基金）。"""
        symbols: list[str] = []
        for item in self._iter_etf_tickers():
            ticker = item.get("ticker", "")
            if len(ticker) == 6 and ticker.isdigit():
                symbols.append(ticker)
        return symbols

    # ── 历史K线 ──

    def fetch_daily(
        self,
        symbols: list[str],
        start: str,
        end: str,
        adjust: str = "backward",
    ) -> list[list]:
        """拉取日 K 线（默认后复权），返回 [symbol, date, open, high, low, close, volume, turnover] 行。

        单只走 historical，多只按 10 只/批走 historical-batch。
        """
        if not symbols:
            return []
        start_ms = int(datetime.strptime(start, "%Y-%m-%d").timestamp() * 1000)
        end_ms = int(datetime.strptime(end, "%Y-%m-%d").timestamp() * 1000)

        rows: list[list] = []
        if len(symbols) == 1:
            batches = [symbols]
        else:
            batches = [
                symbols[i : i + BATCH_SIZE] for i in range(0, len(symbols), BATCH_SIZE)
            ]

        for batch in batches:
            params = {
                "interval": "1d",
                "start": start_ms,
                "end": end_ms,
                "adjust": adjust,
            }
            if len(batch) == 1:
                params["thscode"] = to_thscode(batch[0])
                data = self._get("/api/a-share/prices/historical", params)
                groups = [{"thscode": to_thscode(batch[0]), "item": data.get("item", [])}]
            else:
                params["thscodes"] = ",".join(to_thscode(x) for x in batch)
                data = self._get("/api/a-share/prices/historical-batch", params)
                groups = data.get("item", [])

            for grp in groups:
                symbol = grp.get("thscode", "").split(".")[0]
                for bar in grp.get("item", []):
                    rows.append(self._to_row(symbol, bar))
        return rows

    def fetch_etf_daily(self, symbols: list[str], start: str, end: str) -> list[list]:
        """拉取 ETF 日 K 线（前复权，接口无 adjust 参数），行结构与 fetch_daily 一致。

        批量 10 只/次；start 会先截断到服务端保留下限（最近 5 个自然年）。

        实测：start 早于保留下限时接口不报错，但只返回空或极少数据，
        因此必须在客户端截断；配置起点落在保留期内时原样生效。
        """
        if not symbols:
            return []
        effective_start = max(start, self._etf_retention_floor())
        start_ms = int(
            datetime.strptime(effective_start, "%Y-%m-%d").timestamp() * 1000
        )
        end_ms = int(datetime.strptime(end, "%Y-%m-%d").timestamp() * 1000)

        rows: list[list] = []
        for i in range(0, len(symbols), BATCH_SIZE):
            batch = symbols[i : i + BATCH_SIZE]
            data = self._get(
                "/api/fund/market/historical-batch",
                {
                    "thscodes": ",".join(to_thscode(x) for x in batch),
                    "interval": "1d",
                    "start": start_ms,
                    "end": end_ms,
                },
            )
            for grp in data.get("item", []):
                symbol = grp.get("thscode", "").split(".")[0]
                for bar in grp.get("item", []):
                    rows.append(self._to_row(symbol, bar))
        return rows

    @staticmethod
    def _etf_retention_floor() -> str:
        """服务端 ETF 历史数据保留下限：今天往前 5 个自然年 +1 天（含闰日兜底）。"""
        today = date.today()
        try:
            floor = today.replace(year=today.year - _ETF_LOOKBACK_YEARS)
        except ValueError:  # 2/29 在目标年份不存在
            floor = today.replace(year=today.year - _ETF_LOOKBACK_YEARS, day=28)
        return (floor + timedelta(days=1)).strftime("%Y-%m-%d")

    @staticmethod
    def _to_row(symbol: str, bar: dict) -> list:
        date_str = datetime.fromtimestamp(bar["date_ms"] / 1000).strftime("%Y-%m-%d")
        return [
            symbol,
            date_str,
            bar.get("open_price"),
            bar.get("high_price"),
            bar.get("low_price"),
            bar.get("close_price"),
            bar.get("volume"),
            bar.get("turnover"),
        ]

    # ── 名称查询（供飞书推送） ──

    def get_names(self, symbols: list[str]) -> dict[str, str]:
        """按代码精确查股票名称，返回 {code: name}。"""
        mapping: dict[str, str] = {}
        for symbol in symbols:
            try:
                data = self._get("/api/meta/tickers/search", {"q": symbol})
            except FuyaoError:
                continue
            for hit in data.get("item", []):
                thscode = hit.get("thscode", "")
                if thscode == to_thscode(symbol):
                    name = hit.get("name") or hit.get("short_name")
                    if name:
                        mapping[symbol] = name
                    break
        return mapping

    def get_etf_names(self, symbols: list[str]) -> dict[str, str]:
        """从 ETF 代码表批量取名称，避免逐只调用 search 接口。"""
        wanted = set(symbols)
        mapping: dict[str, str] = {}
        if not wanted:
            return mapping
        for item in self._iter_etf_tickers():
            ticker = item.get("ticker", "")
            name = item.get("name")
            if ticker in wanted and name:
                mapping[ticker] = name
                if len(mapping) == len(wanted):
                    break
        return mapping
