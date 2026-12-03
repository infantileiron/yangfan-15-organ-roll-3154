"""创建“换批一卷试打”演示计划：选曲、回单（含报废）与一次重拟合。

用法（后端容器或 backend 目录，环境变量与 seed_demo 相同）：

    python -m scripts.seed_trial_demo

重复执行不会重复创建同名演示计划。
"""

import json

from sqlalchemy import select

from migrations.bootstrap import migrate
from src.business.profile import PROFILE
from src.business.trial_demo import TRIAL_LABEL, TRIAL_RECEIPTS, trial_plan_payload
from src.config.settings import Session, engine
from src.models.dataset import Dataset
from src.schemas.requests import TrialPlanRequest, TrialReceiptRequest, TrialRefitRequest
from src.services import trials
from scripts.seed_demo import seed


def main():
    migrate(engine)
    seed()  # 确保账号与标准底稿存在（已有数据保留）

    with Session() as db:
        dataset = db.scalar(select(Dataset).where(Dataset.name == PROFILE["seed_name"]))
        if dataset is None:
            raise RuntimeError("未找到标准种子底稿，请先执行 python -m scripts.seed_demo。")
        dataset_id = dataset.id

    existing = next((p for p in trials.list_plans() if p["label"] == TRIAL_LABEL), None)
    if existing is not None:
        print(json.dumps({"skipped": True, "plan_id": existing["id"], "label": TRIAL_LABEL},
                         ensure_ascii=False, indent=2))
        return

    plan = trials.create_plan(TrialPlanRequest(**trial_plan_payload(dataset_id)), "seed")
    pid = plan["id"]
    for item in TRIAL_RECEIPTS:
        trials.post_receipt(pid, TrialReceiptRequest(**item), "seed")

    refit = trials.request_refit(pid, TrialRefitRequest(), "seed")
    detail = refit["plan"]
    version = detail["current_version"]
    summary = {
        "plan_id": pid,
        "label": TRIAL_LABEL,
        "reserved_started_m": plan["plan"]["roll"]["reserved_started_m"],
        "trial_budget_m": plan["plan"]["roll"]["trial_budget_m"],
        "selected_ids": plan["plan"]["selection"]["selected_ids"],
        "group_benefit_m": plan["plan"]["selection"]["benefit_group_m"],
        "double_counted_m": plan["plan"]["selection"]["double_counted_m"],
        "roll_balance": detail["roll_balance"],
        "fit_status": refit["fit"]["status"],
        "version_generation": detail["published_generation"],
        "refit_metrics": version["result"]["metrics"] if version else None,
        "endpoints": {
            "plan": f"/api/trial-plans/{pid}",
            "domain": f"/api/domain/trial-plan/{pid}",
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
