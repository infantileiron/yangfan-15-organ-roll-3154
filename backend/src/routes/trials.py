"""试打选曲流程的 HTTP 接口。

- /api/trial-plans：创建/查询试打计划、提交回单、发起重拟合、确认计划。
- /api/trial-fits：查询拟合任务、失败后重试。
所有接口需要登录；写操作仅分析员（analyst）角色。
"""

from fastapi import APIRouter, Depends, Request

from src.routes.dependencies import analyst, current_account
from src.schemas.requests import TrialPlanRequest, TrialReceiptRequest, TrialRefitRequest
from src.services import trials as trial_service

router = APIRouter(
    prefix="/trial-plans",
    tags=["试打选曲"],
    dependencies=[Depends(current_account)],
)

fits_router = APIRouter(
    prefix="/trial-fits",
    tags=["试打拟合"],
    dependencies=[Depends(current_account)],
)


@router.post("", status_code=201)
def create_trial_plan(body: TrialPlanRequest, account=Depends(analyst)):
    return trial_service.create_plan(body, account.email)


@router.get("")
def list_trial_plans():
    return trial_service.list_plans()


@router.get("/{plan_id}")
def get_trial_plan(plan_id: str):
    return trial_service.get_plan_detail(plan_id)


@router.post("/{plan_id}/confirm")
def confirm_trial_plan(plan_id: str, account=Depends(analyst)):
    return trial_service.confirm_plan(plan_id, account.email)


@router.post("/{plan_id}/receipts", status_code=201)
def post_trial_receipt(
    plan_id: str,
    body: TrialReceiptRequest,
    request: Request,
    account=Depends(analyst),
):
    header_key = request.headers.get("idempotency-key") or request.headers.get("x-idempotency-key")
    return trial_service.post_receipt(plan_id, body, account.email, header_key=header_key)


@router.get("/{plan_id}/receipts")
def list_trial_receipts(plan_id: str):
    return trial_service.list_receipts(plan_id)


@router.post("/{plan_id}/refit")
def refit_trial_plan(
    plan_id: str, body: TrialRefitRequest, account=Depends(analyst)
):
    return trial_service.request_refit(plan_id, body, account.email)


@fits_router.get("/{fit_id}")
def get_trial_fit(fit_id: str):
    return trial_service.get_fit_detail(fit_id)


@fits_router.post("/{fit_id}/retry")
def retry_trial_fit(fit_id: str, account=Depends(analyst)):
    return trial_service.retry_fit(fit_id, account.email)
