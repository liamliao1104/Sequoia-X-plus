"""ETF 动量加权斜率策略：对固定 ETF 池做 WLS 趋势打分并取前 N 名。"""

import math

from sequoia_x.core.config import Settings
from sequoia_x.core.logger import get_logger
from sequoia_x.data.engine import DataEngine
from sequoia_x.strategy.base import BaseStrategy

logger = get_logger(__name__)


class EtfMomentumStrategy(BaseStrategy):
    """ETF 池动量加权斜率打分排名。

    对每只 ETF 最近 window 个交易日收盘价取对数，按 1→2 线性递增权重做加权最小二乘回归：
    1. 加权斜率 slope（每日对数收益）
    2. 年化收益率 annual = exp(slope * 250) - 1
    3. 加权拟合优度 r2_w
    4. 综合评分 = annual * r2_w，保留 4 位小数

    Attributes:
        webhook_key: 路由到 'etf_momentum' 飞书机器人。
        window: 回归窗口（交易日），默认 10。
        top_n: 推送前 N 名，默认 10。
    """

    webhook_key: str = "etf_momentum"
    window: int = 10
    top_n: int = 10
    _TRADING_DAYS = 250

    # 固定 ETF 池（38 只去掉两只无历史行情的 LOF：161226、501018）
    ETF_POOL: tuple[str, ...] = (
        "159201", "159509", "159529", "159792", "159915", "159920",
        "159967", "159980", "159981", "159985", "510050", "510210",
        "510300", "510500", "511010", "511220", "511380", "512040",
        "512100", "512890", "513030", "513050", "513080", "513100",
        "513130", "513290", "513310", "513400", "513500", "513520",
        "513690", "513730", "518880", "563300", "563360", "588080",
    )

    def __init__(
        self,
        engine: DataEngine,
        settings: Settings,
        window: int | None = None,
        top_n: int | None = None,
    ) -> None:
        super().__init__(engine, settings)
        if window is not None:
            self.window = window
        if top_n is not None:
            self.top_n = top_n
        if self.window < 2:
            raise ValueError("window 至少为 2")

    def run(self) -> list[str]:
        """对 ETF 池逐只打分，返回综合评分最高的 top_n 只代码。"""
        ranked: list[tuple[str, float]] = []

        for symbol in self.ETF_POOL:
            try:
                df = self.engine.get_ohlcv(symbol, "etf")
            except Exception as exc:
                logger.warning(f"[{symbol}] EtfMomentumStrategy 读取失败：{exc}")
                continue

            if len(df) < self.window:
                logger.info(f"[{symbol}] 历史不足 {self.window} 个交易日，跳过")
                continue

            score = self._score(df["close"].tolist())
            if score is None:
                logger.warning(f"[{symbol}] 收盘价异常，跳过打分")
                continue
            ranked.append((symbol, score))

        ranked.sort(key=lambda item: item[1], reverse=True)
        for rank, (symbol, score) in enumerate(ranked, 1):
            logger.info(f"EtfMomentumStrategy 排名 {rank:>2}：{symbol} 评分 {score:.4f}")

        selected = [symbol for symbol, _ in ranked[: self.top_n]]
        logger.info(f"EtfMomentumStrategy 选出 {len(selected)} 只 ETF")
        return selected

    def _score(self, closes: list[float]) -> float | None:
        """计算单只 ETF 的综合评分；数据不足或异常时返回 None。"""
        window = self.window
        if window < 2 or len(closes) < window:
            return None

        prices = [float(c) for c in closes[-window:]]
        if any(price <= 0 for price in prices):
            return None

        x = list(range(window))
        y = [math.log(price) for price in prices]
        # 线性递增权重：第 1 天 1.0，最后 1 天 2.0
        weights = [1.0 + i / (window - 1) for i in x]

        total_w = sum(weights)
        x_mean = sum(w * xi for w, xi in zip(weights, x)) / total_w
        y_mean = sum(w * yi for w, yi in zip(weights, y)) / total_w

        sxx = sum(w * (xi - x_mean) ** 2 for w, xi in zip(weights, x))
        if sxx == 0:
            return None
        sxy = sum(
            w * (xi - x_mean) * (yi - y_mean) for w, xi, yi in zip(weights, x, y)
        )
        slope = sxy / sxx
        intercept = y_mean - slope * x_mean

        ss_res = sum(
            w * (yi - (intercept + slope * xi)) ** 2
            for w, xi, yi in zip(weights, x, y)
        )
        ss_tot = sum(w * (yi - y_mean) ** 2 for w, yi in zip(weights, y))
        r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0

        annual_return = math.exp(slope * self._TRADING_DAYS) - 1.0
        score = round(annual_return * r2, 4)
        return 0.0 if score == 0 else score
