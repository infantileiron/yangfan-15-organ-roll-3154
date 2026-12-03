"""试打选曲计划、回单扣料与重拟合版本发布的服务层。

所有写操作都在数据库事务内完成；回单以 (plan_id, receipt_key) 唯一约束保证
重试不重复扣米；重拟合结果按代次做 CAS 栅栏，旧代晚到只能归档，不能覆盖当前
计划的已开打快照与当前结果版本。
"""

import json
import logging
import os
from datetime import timedelta

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from src.business import trial
from src.business.profile import PROFILE
from src.config.settings import Session, redis
from src.models.base import new_id, utcnow
from src.models.dataset import Dataset
from src.models.trial import TrialFit, TrialPlan, TrialReceipt, TrialResultVersion
from src.schemas.resources import utc
from src.services import datasets
from src.services.audit import record
from src.utils.csv_data import parse_csv

log = logging.getLogger(__name__)

TRIAL_WAKE_KEY = "workbench:trial-wake"
MAX_FIT_ATTEMPTS = 3
FIT_LEASE_MINUTES = 10


# --------------------------------------------------------------------------- #
# 视图序列化
# --------------------------------------------------------------------------- #

def receipt_view(row: TrialReceipt) -> dict:
    return {
        "id": row.id,
        "plan_id": row.plan_id,
        "receipt_key": row.receipt_key,
        "sample_id": row.sample_id,
        "actual_m": row.actual_m,
        "kind": row.kind,
        "note": row.note,
        "actor": row.actor,
        "created_at": utc(row.created_at),
    }


def _receipt_as_dict(row: TrialReceipt) -> dict:
    return {
        "id": row.id,
        "receipt_key": row.receipt_key,
        "sample_id": row.sample_id,
        "actual_m": row.actual_m,
        "kind": row.kind,
    }


def fit_view(row: TrialFit) -> dict:
    return {
        "id": row.id,
        "plan_id": row.plan_id,
        "generation": row.generation,
        "base_generation": row.base_generation,
        "parameter": row.parameter,
        "status": row.status,
        "attempts": row.attempts,
        "error": row.error,
        "version_id": row.version_id,
        "created_at": utc(row.created_at),
        "started_at": utc(row.started_at),
        "finished_at": utc(row.finished_at),
    }


def version_view(row: TrialResultVersion) -> dict:
    return {
        "id": row.id,
        "plan_id": row.plan_id,
        "fit_id": row.fit_id,
        "generation": row.generation,
        "status": row.status,
        "published": bool(row.published),
        "result": row.result,
        "created_at": utc(row.created_at),
    }


def serialize_plan(db, plan: TrialPlan) -> dict:
    receipts = list(db.scalars(
        select(TrialReceipt).where(TrialReceipt.plan_id == plan.id)
        .order_by(TrialReceipt.created_at, TrialReceipt.id)
    ))
    fits = list(db.scalars(
        select(TrialFit).where(TrialFit.plan_id == plan.id).order_by(TrialFit.generation)
    ))
    version = db.get(TrialResultVersion, plan.current_version_id) if plan.current_version_id else None
    balance = trial.receipt_balance(plan.plan or {}, [_receipt_as_dict(r) for r in receipts])
    return {
        "id": plan.id,
        "dataset_id": plan.dataset_id,
        "label": plan.label,
        "actor": plan.actor,
        "parameter": plan.parameter,
        "segment_m": plan.segment_m,
        "status": plan.status,
        "published_generation": plan.published_generation,
        "created_at": utc(plan.created_at),
        "updated_at": utc(plan.updated_at),
        "plan": plan.plan,
        "roll_balance": balance,
        "receipts": [receipt_view(r) for r in receipts],
        "fits": [fit_view(f) for f in fits],
        "current_version": version_view(version) if version else None,
    }


def get_plan_detail(plan_id: str) -> dict:
    with Session() as db:
        plan = db.get(TrialPlan, plan_id)
        if plan is None:
            raise HTTPException(404, "试打计划不存在。")
        return serialize_plan(db, plan)


def list_plans() -> list[dict]:
    with Session() as db:
        plans = list(db.scalars(select(TrialPlan).order_by(TrialPlan.created_at.desc(), TrialPlan.id.desc())))
        return [serialize_plan(db, plan) for plan in plans]


def list_receipts(plan_id: str) -> list[dict]:
    with Session() as db:
        plan = db.get(TrialPlan, plan_id)
        if plan is None:
            raise HTTPException(404, "试打计划不存在。")
        rows = db.scalars(
            select(TrialReceipt).where(TrialReceipt.plan_id == plan_id)
            .order_by(TrialReceipt.created_at, TrialReceipt.id)
        )
        return [receipt_view(row) for row in rows]


def get_fit_detail(fit_id: str) -> dict:
    with Session() as db:
        fit = db.get(TrialFit, fit_id)
        if fit is None:
            raise HTTPException(404, "拟合任务不存在。")
        return fit_view(fit)


# --------------------------------------------------------------------------- #
# 计划创建
# --------------------------------------------------------------------------- #

def _resolve_input_rows(body) -> tuple[str | None, list[dict], dict]:
    """返回 (dataset_id, rows, context_extra)。内联 csv/rows 会登记为数据版本。"""
    if body.dataset_id:
        with Session() as db:
            dataset = datasets.require(db, body.dataset_id)
            return dataset.id, list(dataset.rows), {}

    if body.csv:
        try:
            rows = parse_csv(body.csv, PROFILE["columns"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        with Session.begin() as db:
            item, _created = datasets.save_in(db, f"试打内联底稿-{body.label}", rows, "trial-api")
            return item.id, rows, {}

    if body.rows:
        rows = [dict(row) for row in body.rows]
        for row in rows:
            if "sample_id" not in row or "split" not in row:
                raise HTTPException(422, "内联 rows 的每条记录必须包含 sample_id 与 split。")
        checksum_payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        import hashlib
        checksum = hashlib.sha256(checksum_payload.encode()).hexdigest()
        with Session.begin() as db:
            existing = db.scalar(select(Dataset).where(Dataset.checksum == checksum))
            if existing is None:
                item = Dataset(name=f"试打内联底稿-{body.label}", checksum=checksum, rows=rows, author="trial-api")
                db.add(item)
                db.flush()
                record(db, "trial-api", "dataset_imported", item.id)
                dataset_id = item.id
            else:
                dataset_id = existing.id
        return dataset_id, rows, {}

    raise HTTPException(422, "创建试打计划需要 dataset_id，或提供内联 csv / rows 数据。")


def _resolve_roll(body) -> dict:
    if body.roll is not None:
        roll = body.roll.model_dump()
        if roll.get("remaining_m") is None:
            raise HTTPException(422, "试打卷必须登记余长 remaining_m。")
        return roll
    if body.remaining_m is None:
        raise HTTPException(422, "试打计划必须登记唯一一卷纸的余长（remaining_m）。")
    return {
        "roll_id": body.roll_id or "TRIAL-ROLL",
        "roll_width": body.roll_width,
        "remaining_m": body.remaining_m,
    }


def create_plan(body, actor: str) -> dict:
    dataset_id, rows, _extra = _resolve_input_rows(body)
    training_rows = [row for row in rows if row.get("split") == "训练"]
    pending_rows = [row for row in rows if row.get("split") == "待排"]
    roll = _resolve_roll(body)

    try:
        result = trial.build_trial_plan(
            roll=roll,
            parameter=float(body.parameter),
            segment_m=float(body.segment_m),
            training_rows=training_rows,
            pending_rows=pending_rows,
            started=body.started,
            candidates=body.candidates,
            targets=body.targets,
            explicit_segments=body.segments,
            explicit_coverage=body.coverage,
        )
        json.dumps(result, ensure_ascii=False, allow_nan=False)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    context = {
        "parameter": float(body.parameter),
        "segment_m": float(body.segment_m),
        "roll": roll,
        "started": body.started,
        "candidates": body.candidates,
        "targets": body.targets,
        "segments": body.segments,
        "coverage": body.coverage,
    }
    with Session.begin() as db:
        plan = TrialPlan(
            dataset_id=dataset_id,
            label=(body.label or "试打选曲计划")[:100],
            actor=actor,
            parameter=float(body.parameter),
            segment_m=float(body.segment_m),
            roll_id=str(result["roll"]["roll_id"])[:120],
            roll_width=result["roll"]["roll_width"],
            roll_total_m=result["roll"]["total_m"],
            status=trial.PLAN_ACTIVE if body.activate else trial.PLAN_PLANNED,
            context=context,
            plan=result,
        )
        db.add(plan)
        db.flush()
        record(db, actor, "trial_plan_created", plan.id)
        plan_id = plan.id
        detail = serialize_plan(db, plan)
    _wake(TRIAL_WAKE_KEY, plan_id)
    return detail


def confirm_plan(plan_id: str, actor: str) -> dict:
    with Session.begin() as db:
        plan = db.get(TrialPlan, plan_id)
        if plan is None:
            raise HTTPException(404, "试打计划不存在。")
        if plan.status != trial.PLAN_CLOSED:
            plan.status = trial.PLAN_ACTIVE
        record(db, actor, "trial_plan_confirmed", plan.id)
        return serialize_plan(db, plan)


# --------------------------------------------------------------------------- #
# 回单（幂等扣实耗；报废照扣不进拟合）
# --------------------------------------------------------------------------- #

def _find_plan_item(plan_dict: dict, sample_id: str) -> dict | None:
    for group in ("started", "candidates", "targets"):
        for item in plan_dict.get(group, []):
            if str(item.get("sample_id")) == str(sample_id):
                return item
    return None


def _deterministic_receipt_key(plan_id: str, sample_id: str, kind: str, actual_m: float) -> str:
    """无回单号时，按回单内容生成稳定幂等键：同一回单的重试命中同一流水。"""
    import hashlib
    payload = f"{plan_id}|{sample_id}|{kind}|{round(float(actual_m), 6)}"
    return "AUTO-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def post_receipt(plan_id: str, body, actor: str, header_key: str | None = None) -> dict:
    try:
        kind = trial.normalize_kind(body.kind)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    actual_m = float(body.actual_m)
    if not (actual_m > 0):
        raise HTTPException(422, "回单实耗必须为正数。")
    key = (
        body.receipt_key
        or (header_key.strip() if header_key else None)
        or _deterministic_receipt_key(plan_id, body.sample_id, kind, actual_m)
    )

    with Session.begin() as db:
        plan = db.get(TrialPlan, plan_id)
        if plan is None:
            raise HTTPException(404, "试打计划不存在。")

        existing = db.scalar(
            select(TrialReceipt).where(
                TrialReceipt.plan_id == plan_id, TrialReceipt.receipt_key == key
            )
        )
        if existing is not None:
            if existing.sample_id != body.sample_id or abs(existing.actual_m - actual_m) > 1e-9 \
                    or existing.kind != kind:
                raise HTTPException(409, "同一回单号已提交且内容不一致，拒绝重复扣米。")
            receipts = list(db.scalars(
                select(TrialReceipt).where(TrialReceipt.plan_id == plan_id)
                .order_by(TrialReceipt.created_at, TrialReceipt.id)
            ))
            balance = trial.receipt_balance(plan.plan or {}, [_receipt_as_dict(r) for r in receipts])
            return {**receipt_view(existing), "replayed": True, "deducted": False, "balance": balance}

        item = _find_plan_item(plan.plan or {}, body.sample_id)
        if item is None:
            raise HTTPException(422, f"回单曲目 {body.sample_id} 不属于该试打计划。")
        theory = item.get("theory_m")
        if theory is None:
            try:
                theory = trial.theory_meters(item)
            except ValueError:
                theory = None
        if theory is not None and actual_m < float(theory) - 1e-6:
            raise HTTPException(
                422,
                f"回单实耗 {actual_m:g} 米低于理论走纸下限 {float(theory):.3f} 米。",
            )

        receipt = TrialReceipt(
            plan_id=plan_id,
            receipt_key=key[:120],
            sample_id=str(body.sample_id)[:120],
            actual_m=actual_m,
            kind=kind,
            note=body.note,
            item=item,
            actor=actor,
        )
        db.add(receipt)
        try:
            db.flush()
        except IntegrityError as exc:
            raise HTTPException(409, "回单号重复，重试未重复扣米。") from exc
        record(db, actor, "trial_receipt_posted", receipt.id)

        receipts = list(db.scalars(
            select(TrialReceipt).where(TrialReceipt.plan_id == plan_id)
            .order_by(TrialReceipt.created_at, TrialReceipt.id)
        ))
        balance = trial.receipt_balance(plan.plan or {}, [_receipt_as_dict(r) for r in receipts])
        return {**receipt_view(receipt), "replayed": False, "deducted": True, "balance": balance}


# --------------------------------------------------------------------------- #
# 重拟合与代次栅栏
# --------------------------------------------------------------------------- #

def request_refit(plan_id: str, body, actor: str) -> dict:
    with Session.begin() as db:
        plan = db.get(TrialPlan, plan_id)
        if plan is None:
            raise HTTPException(404, "试打计划不存在。")
        max_generation = db.scalar(
            select(func.max(TrialFit.generation)).where(TrialFit.plan_id == plan_id)
        ) or 0
        fit = TrialFit(
            plan_id=plan_id,
            generation=int(max_generation) + 1,
            base_generation=plan.published_generation,
            parameter=float(body.parameter) if body.parameter is not None else plan.parameter,
            status=trial.FIT_QUEUED,
        )
        db.add(fit)
        try:
            db.flush()
        except IntegrityError as exc:
            raise HTTPException(409, "已有同代次拟合任务，请刷新后重试。") from exc
        record(db, actor, "trial_refit_queued", fit.id)
        fit_id = fit.id
    _wake(TRIAL_WAKE_KEY, fit_id)
    if os.getenv("TRIAL_FIT_SYNC", "true").lower() not in ("false", "0", "off"):
        execute_fit(fit_id, actor=actor)
    return {"fit": get_fit_detail(fit_id), "plan": get_plan_detail(plan_id)}


def retry_fit(fit_id: str, actor: str) -> dict:
    with Session.begin() as db:
        fit = db.get(TrialFit, fit_id)
        if fit is None:
            raise HTTPException(404, "拟合任务不存在。")
        if fit.status == trial.FIT_SUCCEEDED:
            raise HTTPException(409, "该拟合已成功，无需重试；需要新结果请提交新的重拟合。")
        if fit.status == trial.FIT_RUNNING:
            raise HTTPException(409, "拟合正在执行中。")
        fit.status = trial.FIT_QUEUED
        fit.error = None
        fit.lease = None
        record(db, actor, "trial_fit_retry", fit.id)
        plan_id = fit.plan_id
    execute_fit(fit_id, actor=actor)
    return {"fit": get_fit_detail(fit_id), "plan": get_plan_detail(plan_id)}


def _claim_fit(db, fit: TrialFit) -> bool:
    """把 queued/failed 的任务置为 running（行锁内 CAS）。"""
    if fit.status == trial.FIT_SUCCEEDED:
        return False
    if fit.status == trial.FIT_RUNNING and fit.lease:
        return False
    fit.status = trial.FIT_RUNNING
    fit.lease = new_id()
    fit.started_at = utcnow()
    fit.attempts += 1
    fit.error = None
    return True


def utcnow_naive():
    return utcnow()


def execute_fit(fit_id: str, actor: str = "trial-worker") -> dict:
    """执行一次拟合并按代次栅栏发布结果。失败落库为 failed，可重试。"""
    with Session.begin() as db:
        fit = db.scalar(select(TrialFit).where(TrialFit.id == fit_id).with_for_update())
        if fit is None:
            raise HTTPException(404, "拟合任务不存在。")
        if fit.status == trial.FIT_SUCCEEDED:
            return fit_view(fit)
        claimed = _claim_fit(db, fit)
        if not claimed:
            return fit_view(fit)
        plan = db.get(TrialPlan, fit.plan_id)
        plan_dict = dict(plan.plan or {})
        if plan.dataset_id:
            dataset = db.get(Dataset, plan.dataset_id)
            rows = list(dataset.rows) if dataset is not None else []
        else:
            rows = list(plan.context.get("rows") or [])
        training_rows = [row for row in rows if row.get("split") == "训练"]
        receipts = list(db.scalars(
            select(TrialReceipt).where(TrialReceipt.plan_id == plan.id)
            .order_by(TrialReceipt.created_at, TrialReceipt.id)
        ))
        receipt_dicts = [_receipt_as_dict(r) for r in receipts]
        fit_parameter = fit.parameter

    # 纯计算放在事务外，避免长事务持锁。
    try:
        result = trial.refit_intervals(
            training_rows=training_rows,
            receipts=receipt_dicts,
            plan=plan_dict,
            parameter=fit_parameter,
        )
        json.dumps(result, ensure_ascii=False, allow_nan=False)
    except Exception as exc:  # 拟合失败：记录原因，允许重试
        log.exception("Trial fit %s failed", fit_id)
        message = str(exc) or "拟合计算失败。"
        with Session.begin() as db:
            failed = db.get(TrialFit, fit_id)
            if failed is not None and failed.status == trial.FIT_RUNNING:
                failed.status = trial.FIT_FAILED
                failed.error = message[:1000]
                failed.finished_at = utcnow_naive()
                record(db, actor, "trial_fit_failed", fit_id)
        return get_fit_detail(fit_id)

    with Session.begin() as db:
        fit = db.get(TrialFit, fit_id)
        plan = db.get(TrialPlan, fit.plan_id)
        version = TrialResultVersion(
            plan_id=plan.id,
            fit_id=fit.id,
            generation=fit.generation,
            result=result,
            status=trial.VERSION_PUBLISHED,
            published=False,
        )
        db.add(version)
        db.flush()

        published = False
        if fit.generation > plan.published_generation:
            version.published = True
            published = True
            plan.current_version_id = version.id
            plan.published_generation = fit.generation
            for older in db.scalars(
                select(TrialResultVersion).where(
                    TrialResultVersion.plan_id == plan.id,
                    TrialResultVersion.generation < fit.generation,
                    TrialResultVersion.status == trial.VERSION_PUBLISHED,
                )
            ):
                older.status = trial.VERSION_SUPERSEDED
            fit.status = trial.FIT_SUCCEEDED
            fit.version_id = version.id
            fit.finished_at = utcnow_naive()
            record(db, actor, "trial_fit_succeeded", fit.id)
        else:
            # 旧代结果晚到：计算有效但不得替换当前版本，更不得改动已开打快照。
            version.status = trial.VERSION_SUPERSEDED
            fit.status = trial.FIT_SUCCEEDED
            fit.version_id = version.id
            fit.finished_at = utcnow_naive()
            record(db, actor, "trial_result_superseded", version.id)

    detail = get_fit_detail(fit_id)
    detail["published"] = published
    return detail


def claim_trial_fit() -> str | None:
    """供 worker 调用：认领一个最旧的 queued 拟合任务；回收租约过期的 running。"""
    stale_before = utcnow() - timedelta(minutes=FIT_LEASE_MINUTES)
    with Session.begin() as db:
        stale = list(db.scalars(
            select(TrialFit)
            .where(TrialFit.status == trial.FIT_RUNNING, TrialFit.started_at < stale_before)
            .with_for_update(skip_locked=True)
        ))
        for fit in stale:
            if fit.attempts >= MAX_FIT_ATTEMPTS:
                fit.status = trial.FIT_FAILED
                fit.error = "后台拟合多次中断，请在该任务上重试或提交新的重拟合。"
                fit.finished_at = utcnow()
                record(db, "worker", "trial_fit_failed", fit.id)
            else:
                fit.status = trial.FIT_QUEUED
                fit.lease = None
        fit = db.scalar(
            select(TrialFit)
            .where(TrialFit.status == trial.FIT_QUEUED)
            .order_by(TrialFit.created_at, TrialFit.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if fit is None:
            return None
        return fit.id


def _wake(key: str, subject: str) -> None:
    try:
        with redis.pipeline() as commands:
            commands.lpush(key, subject)
            commands.ltrim(key, 0, 99)
            commands.execute()
    except RedisError:
        log.warning("Redis wake signal failed for %s; worker will poll the database.", subject)
