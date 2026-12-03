from pydantic import AliasChoices, BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints
from typing import Annotated, Any

from src.constants.workflow import Decision

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Request):
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class Import(Request):
    name: Name
    csv: Annotated[str, StringConstraints(min_length=1, max_length=1_000_000)]


class RunRequest(Request):
    dataset_id: Annotated[str, StringConstraints(min_length=36, max_length=36)]
    label: Name
    parameter: FiniteFloat


class ReviewRequest(Request):
    decision: Decision
    samples: Annotated[list[Annotated[str, StringConstraints(min_length=1, max_length=120)]], Field(max_length=500)]
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=1000)]


class LenientRequest(BaseModel):
    """试打流程的请求模型：容忍同一字段的常见命名，未声明字段忽略。"""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class TrialRollRequest(LenientRequest):
    roll_id: str = Field(
        default="TRIAL-ROLL",
        validation_alias=AliasChoices("roll_id", "roll_code", "roll_no", "id"),
    )
    roll_width: float | None = Field(
        default=None, validation_alias=AliasChoices("roll_width", "width_mm", "width", "paper_width")
    )
    remaining_m: float = Field(
        validation_alias=AliasChoices("remaining_m", "total_m", "roll_m", "remaining", "remaining_length_m")
    )


class TrialPlanRequest(LenientRequest):
    dataset_id: str | None = Field(default=None, min_length=1, max_length=36)
    label: str = Field(
        default="试打选曲计划",
        validation_alias=AliasChoices("label", "name", "title"),
    )
    parameter: FiniteFloat = Field(default=0.9)
    segment_m: FiniteFloat = Field(
        default=1.0, validation_alias=AliasChoices("segment_m", "segment_width_m", "segment_width")
    )
    # 内联数据：完整 CSV 字符串或已规范化的行列表（与数据集 CSV 同构）
    csv: str | None = Field(default=None, max_length=1_000_000)
    rows: list[dict[str, Any]] | None = None

    roll: TrialRollRequest | None = None
    roll_id: str | None = Field(
        default=None, validation_alias=AliasChoices("roll_id", "roll_code")
    )
    roll_width: float | None = Field(
        default=None, validation_alias=AliasChoices("roll_width", "width_mm", "width")
    )
    remaining_m: float | None = Field(
        default=None,
        validation_alias=AliasChoices("remaining_m", "total_m", "roll_m", "remaining"),
    )

    # 已开打 / 候选 / 目标批次：样本编号字符串或完整工单对象
    started: list[Any] | None = None
    candidates: list[Any] | None = None
    targets: list[Any] | None = None

    # 显式区间段与覆盖关系（可选；缺省由预测区间按米段切分推导）
    segments: list[dict[str, Any]] | None = None
    coverage: dict[str, list[Any]] | None = None

    # 创建后立即置为 active（默认创建即锁定快照，状态 planned 也可回单）
    activate: bool = False


class TrialReceiptRequest(LenientRequest):
    sample_id: str = Field(
        validation_alias=AliasChoices("sample_id", "sample", "job_id", "track_id", "song_id")
    )
    actual_m: FiniteFloat = Field(
        validation_alias=AliasChoices(
            "actual_m", "actual", "actual_consumption_m", "consumption_m", "used_m"
        )
    )
    kind: str = Field(
        default="normal",
        validation_alias=AliasChoices("kind", "status", "result", "type", "state", "receipt_status"),
    )
    receipt_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "receipt_key", "receipt_id", "idempotency_key", "key", "receipt_no", "回单号"
        ),
    )
    note: str | None = Field(default=None, max_length=1000)


class TrialRefitRequest(LenientRequest):
    parameter: FiniteFloat | None = None
    segment_m: FiniteFloat | None = None
