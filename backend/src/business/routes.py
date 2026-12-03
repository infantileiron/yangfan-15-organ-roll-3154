from fastapi import APIRouter, HTTPException

from src.config.settings import Session
from src.constants.workflow import Stage
from src.services import runs, trials

from .allocation import roll_manifest

router = APIRouter(prefix="/domain", tags=["卷纸备料"])


@router.get("/roll-allocation/{run_id}")
def roll_allocation(run_id: str):
    with Session() as db:
        run = runs.require(db, run_id)
        if run.status != Stage.SUCCEEDED.value:
            raise HTTPException(409, "备料估算完成后才能生成卷芯分配单。")
        return {"run_id": run_id, **roll_manifest(run.result["rows"])}


@router.get("/trial-plan/{plan_id}")
def trial_plan_manifest(plan_id: str):
    """试打选曲交接摘要：已开打预留、整组选曲、区间段收益与最新拟合版本。"""
    return trials.get_plan_detail(plan_id)
