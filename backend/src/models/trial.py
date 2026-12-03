from datetime import datetime

from sqlalchemy import JSON, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, new_id, utcnow


class TrialPlan(Base):
    """一卷试打纸的选曲计划及其锁定的已开打快照。"""

    __tablename__ = "trial_plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    dataset_id: Mapped[str | None] = mapped_column(
        ForeignKey("datasets.id"), nullable=True, index=True
    )
    label: Mapped[str] = mapped_column(String(100))
    actor: Mapped[str] = mapped_column(String(160))
    parameter: Mapped[float] = mapped_column(Float, default=0.9)
    segment_m: Mapped[float] = mapped_column(Float, default=1.0)

    roll_id: Mapped[str] = mapped_column(String(120))
    roll_width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    roll_total_m: Mapped[float] = mapped_column(Float)

    # planned / active / closed
    status: Mapped[str] = mapped_column(String(20), default="planned", index=True)

    # 规范化后的输入上下文（含内联工单快照）
    context: Mapped[dict] = mapped_column(JSON, default=dict)
    # business.trial.build_trial_plan 的完整结果（已开打快照、区间段、整组选择）
    plan: Mapped[dict] = mapped_column(JSON, default=dict)

    current_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    published_generation: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class TrialReceipt(Base):
    """试打回单流水。同一 (plan_id, receipt_key) 唯一，重试不重复扣米。"""

    __tablename__ = "trial_receipts"
    __table_args__ = (
        UniqueConstraint("plan_id", "receipt_key", name="uq_trial_receipt_plan_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("trial_plans.id"), index=True
    )
    receipt_key: Mapped[str] = mapped_column(String(120))
    sample_id: Mapped[str] = mapped_column(String(120), index=True)
    actual_m: Mapped[float] = mapped_column(Float)
    # normal（进拟合）/ scrap（照扣纸，不进拟合）
    kind: Mapped[str] = mapped_column(String(16), default="normal")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 回单对应的曲目快照，保证重拟合时特征可追溯
    item: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    actor: Mapped[str] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class TrialFit(Base):
    """一次重拟合任务（代次），支持失败重试与租约抢占。"""

    __tablename__ = "trial_fits"
    __table_args__ = (
        UniqueConstraint("plan_id", "generation", name="uq_trial_fit_plan_generation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(ForeignKey("trial_plans.id"), index=True)
    generation: Mapped[int] = mapped_column(Integer)
    base_generation: Mapped[int] = mapped_column(Integer, default=0)
    parameter: Mapped[float] = mapped_column(Float, default=0.9)

    # queued / running / succeeded / failed
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease: Mapped[str | None] = mapped_column(String(36), nullable=True)
    version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class TrialResultVersion(Base):
    """重拟合产出的新一代预测区间结果；旧代晚到则标记 superseded。"""

    __tablename__ = "trial_result_versions"
    __table_args__ = (
        UniqueConstraint("plan_id", "generation", name="uq_trial_version_plan_generation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(ForeignKey("trial_plans.id"), index=True)
    fit_id: Mapped[str] = mapped_column(ForeignKey("trial_fits.id"))
    generation: Mapped[int] = mapped_column(Integer)
    # published（成为计划当前结果）/ superseded（晚到的旧代，不得替换已开打快照）
    status: Mapped[str] = mapped_column(String(20), default="published", index=True)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    published: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
