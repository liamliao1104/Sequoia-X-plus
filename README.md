# Sequoia-X: 王者回归 | The King Returns

> A 股量化选股系统 V2 | A-Share Quantitative Stock Selection System V2

---

## 简介 | Introduction

Sequoia-X V2 是面向 A 股市场的量化选股系统，基于现代 Python 工程化标准从零重构。
系统以 OOP 架构、向量化计算和增量数据更新为核心设计原则，每日收盘后自动选股并推送至飞书群。

数据层使用同花顺 Fuyao API（https://fuyao.aicubes.cn，免费、单次查询约 0.3s、不限总量）拉取历史及增量日 K 数据（后复权），
存储于本地 SQLite，彻底规避东方财富反爬问题。

> **数据源变更（2026-12）**：由 baostock 切换为同花顺 Fuyao。两源后复权算法不同（分红处理差异），
> **不能混库**——切换时已整体重灌。Fuyao 无换手率字段，海龟策略排序由流通市值改为当日成交额。
> baostock 不再在运行时使用；如需回退：恢复 `data/sequoia_v2_baostock_backup.db` 为 `data/sequoia_v2.db`，
> 并 `git checkout` 到切换前的代码（约 2026-12-03 的提交）。

---

## 两种运行模式

```bash
python main.py               # 日常模式：Fuyao 增量补数据 + 跑策略 + 飞书推送（2~4分钟）
python main.py --backfill    # 回填模式：全市场历史K线一次性灌入
```

---

## 内置策略 | Strategies

| 策略 | 说明 |
|---|---|
| **TurtleTrade** | 海龟突破：20日新高 + 成交额过亿 + 阳线防诱多，按涨幅排序 |
| **MaVolume** | 均线+放量突破 |
| **HighTightFlag** | 高而窄的旗形整理突破 |
| **LimitUpShakeout** | 涨停洗盘回踩确认 |
| **UptrendLimitDown** | 上升趋势中的跌停反包 |
| **RpsBreakout** | 欧奈尔 RPS 相对强度突破 |

---

## 快速开始 | Quick Start

### 环境要求

- Python >= 3.10

### 1. 安装依赖

```bash
# 推荐使用 uv（快速包管理器）
uv sync

# 或者 pip
pip install .
```

### 2. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env，填写飞书 Webhook URL 和 HITHINK_FINANCE_API_KEY（同花顺 Fuyao 数据源 Key）
```

### 3. 首次回填历史数据

```bash
python main.py --backfill
```

全市场 ~5200 只 A 股历史后复权日 K 数据回填（批量 10 只/次，预计 10~20 分钟）。

### 4. 日常运行

```bash
python main.py
```

服务器定时执行使用 `deploy/` 下的脚本与配置（默认每天 08:00，Asia/Shanghai）：

```bash
# systemd timer（推荐）
sudo cp deploy/sequoia-x.service deploy/sequoia-x.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sequoia-x.timer

# 或 cron
sudo cp deploy/sequoia-x.cron /etc/cron.d/sequoia-x
```

`deploy/run_daily.sh` 会自动加锁防重入、按日期写日志到 `logs/`，日志轮转配置见
`deploy/logrotate.conf`。

---

## 目录结构 | Project Structure

```
Sequoia-X/
├── main.py                      # 入口：argparse 分发日常/回填模式
├── pyproject.toml               # 依赖声明 + ruff/pytest 配置
├── .env.example                 # 环境变量模板
├── data/                        # SQLite 数据库（运行时生成，不入 git）
├── sequoia_x/
│   ├── core/
│   │   ├── config.py            # Pydantic-settings 配置管理
│   │   └── logger.py            # rich 结构化日志
│   ├── data/
│   │   ├── fuyao.py             # 同花顺 Fuyao API 客户端
│   │   └── engine.py            # 数据引擎（Fuyao 回填 + 增量同步 + SQLite）
│   ├── strategy/
│   │   ├── base.py              # 策略抽象基类
│   │   ├── turtle_trade.py      # 海龟交易策略
│   │   ├── ma_volume.py         # 均线放量策略
│   │   ├── high_tight_flag.py   # 高窄旗形策略
│   │   ├── limit_up_shakeout.py # 涨停洗盘策略
│   │   ├── uptrend_limit_down.py # 上升跌停策略
│   │   └── rps_breakout.py      # RPS 突破策略
│   └── notify/
│       └── feishu.py            # 飞书 Webhook 推送
└── tests/                       # 属性测试（hypothesis）
```

---

## 数据说明

- **数据源**：同花顺 Fuyao API（https://fuyao.aicubes.cn，免费、不限总量；Key 为 `HITHINK_FINANCE_API_KEY`）
- **复权方式**：后复权（backward）— 历史价格不变，适合增量存储，避免除权导致数据错乱；注意成交量同为复权口径
- **存储**：本地 SQLite（`data/sequoia_v2.db`），可直接拷贝到其他机器使用
- **日常增量**：Fuyao 批量接口（10 只/次），2~4 分钟完成全市场更新
- **范围**：仅沪深主板/创业板/科创板（与 baostock 时代一致，不含北交所）

---

## 许可证 | License

MIT
