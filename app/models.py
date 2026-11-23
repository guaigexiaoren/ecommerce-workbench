from datetime import date, datetime
from typing import Optional

from sqlalchemy import Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class RawSnapshot(Base):
    """罗盘每日快照，一行 = 某天某榜单里的一个商品/店铺/词。"""

    __tablename__ = "raw_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "snapshot_date",
            "market_module",
            "rank_type",
            "period",
            "category_l3",
            "metric_type",
            "item_id",
            name="uq_raw_snapshot",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_date: Mapped[date]  # 数据所属日期，不是采集动作发生的日期
    platform: Mapped[str] = mapped_column(default="douyin")
    market_module: Mapped[str]  # category_overview / market_rank / hot_opportunity / competition
    rank_type: Mapped[str] = mapped_column(default="")  # product / shop / live / video，非榜单为空串
    period: Mapped[str] = mapped_column(default="")  # yesterday / last_7d
    category_l1: Mapped[Optional[str]]
    category_l2: Mapped[Optional[str]]
    category_l3: Mapped[str] = mapped_column(default="")
    item_id: Mapped[str]
    title: Mapped[str]
    shop_name: Mapped[Optional[str]]
    rank_position: Mapped[Optional[int]]
    metric_type: Mapped[str] = mapped_column(default="")  # gmv / sales / search_heat
    metric_value: Mapped[Optional[float]]  # 页面给出精确值时填
    metric_min: Mapped[Optional[float]]  # 页面给出区间时填下限
    metric_max: Mapped[Optional[float]]  # 页面给出区间时填上限
    metric_text: Mapped[Optional[str]]  # 页面原文，如 "1万~2.5万"
    price: Mapped[Optional[float]]
    commission_rate: Mapped[Optional[float]]
    positive_rate: Mapped[Optional[float]]
    image_url: Mapped[Optional[str]]
    image_path: Mapped[Optional[str]]  # 下载到本地后的相对路径
    raw_json: Mapped[str] = mapped_column(Text)
    spu_id: Mapped[Optional[str]]  # 同款聚合后回填


class FetchRun(Base):
    """每次采集一条记录，被拦截/失败时也有记录。"""

    __tablename__ = "fetch_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_date: Mapped[date]
    market_module: Mapped[str]
    rank_type: Mapped[str] = mapped_column(default="")
    period: Mapped[str] = mapped_column(default="")
    category: Mapped[str] = mapped_column(default="")
    status: Mapped[str]  # ok / blocked / partial / error
    row_count: Mapped[int] = mapped_column(default=0)
    message: Mapped[Optional[str]] = mapped_column(Text)
    started_at: Mapped[datetime]
    finished_at: Mapped[Optional[datetime]]


class SpuRegistry(Base):
    """同款聚合结果，一行 = 一个款。"""

    __tablename__ = "spu_registry"

    spu_id: Mapped[str] = mapped_column(primary_key=True)
    canonical_title: Mapped[str]
    image_hash: Mapped[Optional[str]]
    first_seen_date: Mapped[date]
    is_seed: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(default="active")  # active / merged / archived


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    report_date: Mapped[date]
    report_type: Mapped[str] = mapped_column(default="daily")  # daily / weekly
    facts_json: Mapped[str] = mapped_column(Text)
    judgment_md: Mapped[Optional[str]] = mapped_column(Text)
    judgment_json: Mapped[Optional[str]] = mapped_column(Text)  # 结构化候选清单，审核页用
    status: Mapped[str] = mapped_column(default="draft")  # draft / published


class Decision(Base):
    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    spu_id: Mapped[str]
    decision_date: Mapped[date]
    # approve_replicate / approve_variant / approve_modify / reject / watch
    decision_type: Mapped[str]
    reason: Mapped[Optional[str]] = mapped_column(Text)
    reviewer: Mapped[Optional[str]]
    report_id: Mapped[Optional[int]]
