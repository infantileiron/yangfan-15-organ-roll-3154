"""试打选曲、区间段收益与回单/拟合口径的纯业务规则。

本模块不依赖数据库与 HTTP，所有函数只处理普通 dict/list，便于在测试中直接验证。

业务口径（对应交接要求）：

1. 换批纸后工坊只留一卷试打纸。先按**备料上限**（条件分位数预测、理论走纸下限，
   再按 0.1 米向上取整）给“已开打的曲子”预留米数。
2. 卷芯余长扣除已开打预留后，剩下的米数才是试打选曲预算；候选试打曲按各自备料上限
   计价，整组不得超预算。
3. 待排批次的用纸预测区间被切分为若干**区间段**。选曲收益按整组覆盖到的区间段
   并集计算：多首试打曲能收窄同一段时，该段收益只计一次，不逐曲重复累加。
4. 回单按实耗扣纸，回单号（幂等键）重复提交不重复扣米；报废同样照扣纸，但其实耗
   不进入重拟合。
5. 重拟合成功后才生成新一代预测区间结果；旧一代晚到的结果只能归档为 superseded，
   不得改写已开打快照或当前版本。
"""

from decimal import Decimal, ROUND_CEILING
from itertools import combinations

import numpy as np

from .estimate import PaperEstimate
from .jobs import features

#: 正常回单（实耗进入拟合）
KIND_NORMAL = "normal"
#: 报废回单（照扣纸，但不进拟合）
KIND_SCRAP = "scrap"

KIND_ALIASES = {
    "normal": KIND_NORMAL, "ok": KIND_NORMAL, "done": KIND_NORMAL,
    "good": KIND_NORMAL, "qualified": KIND_NORMAL, "pass": KIND_NORMAL,
    "正常": KIND_NORMAL, "合格": KIND_NORMAL, "完工": KIND_NORMAL, "成单": KIND_NORMAL,
    "scrap": KIND_SCRAP, "waste": KIND_SCRAP, "wasted": KIND_SCRAP,
    "reject": KIND_SCRAP, "rejected": KIND_SCRAP, "fail": KIND_SCRAP,
    "failed": KIND_SCRAP, "报废": KIND_SCRAP, "废": KIND_SCRAP, "作废": KIND_SCRAP,
    "损耗": KIND_SCRAP,
}

#: 计划状态
PLAN_PLANNED = "planned"
PLAN_ACTIVE = "active"
PLAN_CLOSED = "closed"

#: 拟合任务状态
FIT_QUEUED = "queued"
FIT_RUNNING = "running"
FIT_SUCCEEDED = "succeeded"
FIT_FAILED = "failed"

#: 结果版本状态
VERSION_PUBLISHED = "published"
VERSION_SUPERSEDED = "superseded"

#: 轴向上区间段的默认宽度（米）
DEFAULT_SEGMENT_M = 1.0

#: 候选数不超过该值时穷举所有可行子集，保证整组收益最优
EXHAUSTIVE_LIMIT = 20


def round_up_01(value) -> float:
    """按 0.1 米向上取整（与备料预算口径一致），返回 float。"""
    return float(Decimal(repr(float(value))).quantize(Decimal("0.1"), rounding=ROUND_CEILING))


def normalize_kind(value) -> str:
    if value is None:
        return KIND_NORMAL
    key = str(value).strip().lower()
    if key in KIND_ALIASES:
        return KIND_ALIASES[key]
    raise ValueError(f"回单状态无法识别：{value}（应为 normal/报废 等）")


def _finite_float(value, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是数字。") from exc
    if not np.isfinite(number):
        raise ValueError(f"{label}必须是有限数字。")
    return number


def theory_meters(row: dict) -> float:
    """理论走纸长度（米）= 时长(s) × 纸速(mm/s) / 1000。"""
    return _finite_float(row["duration_s"], "走纸时长") * _finite_float(
        row["speed_mm_s"], "纸速"
    ) / 1000.0


def interval_for_row(row: dict, estimate) -> dict:
    """计算单首曲目的预测区间与备料上限。

    区间下端为理论走纸下限，上端为模型分位数预测（不低于理论下限）按 0.1 向上取整。
    """
    values = features([row])
    theory = float(values[0, 0])
    predicted = float(estimate.predict(values)[0])
    budget = round_up_01(max(theory, predicted))
    low = round(theory, 6)
    high = budget
    return {
        "sample_id": str(row["sample_id"]),
        "score": row.get("score", ""),
        "roll_id": row.get("roll_id"),
        "score_width": row.get("score_width"),
        "theory_m": low,
        "predicted_m": round(predicted, 6),
        "lo_m": low,
        "hi_m": high,
        "width_m": round(max(0.0, high - low), 6),
        "budget_m": high,
    }


def build_estimator(training_rows: list[dict], parameter: float) -> PaperEstimate:
    if not training_rows:
        raise ValueError("缺少历史训练工单，无法拟合用纸预测模型。")
    return PaperEstimate(training_rows, parameter)


def axis_segment_index(coord: float, segment_m: float) -> int:
    return int(np.floor(coord / segment_m + 1e-9))


def axis_segments_for_interval(lo_m: float, hi_m: float, segment_m: float) -> list[int]:
    """返回与 [lo, hi] 有正长度交集的轴向段下标（半开区间 [k*w,(k+1)*w)）。"""
    first = axis_segment_index(max(0.0, lo_m), segment_m)
    last = axis_segment_index(max(0.0, hi_m - 1e-9), segment_m)
    return list(range(first, max(first, last) + 1))


def make_axis_segments(target_intervals: list[dict], segment_m: float) -> list[dict]:
    """以目标批次区间覆盖到的轴向米段作为统一的“预测区间段”集合。"""
    indexes = set()
    for interval in target_intervals:
        indexes.update(axis_segments_for_interval(interval["lo_m"], interval["hi_m"], segment_m))
    segments = []
    for index in sorted(indexes):
        lo = round(index * segment_m, 6)
        hi = round((index + 1) * segment_m, 6)
        segments.append({
            "segment_id": f"axis-{index}",
            "axis_index": index,
            "lo_m": lo,
            "hi_m": hi,
            "gain_m": round(hi - lo, 6),
            "source": "axis",
        })
    return segments


def normalize_segments(raw_segments, target_intervals, segment_m: float) -> list[dict]:
    """规范化区间段定义：请求显式给出则用显式段，否则按目标区间轴向切分。"""
    if not raw_segments:
        return make_axis_segments(target_intervals, segment_m)
    segments = []
    seen = set()
    for pos, raw in enumerate(raw_segments):
        if isinstance(raw, str):
            segment_id = raw
            lo = hi = gain = None
        else:
            segment_id = str(raw.get("segment_id") or raw.get("id") or f"seg-{pos}")
            lo = raw.get("lo_m", raw.get("lo"))
            hi = raw.get("hi_m", raw.get("hi"))
            gain = raw.get("gain_m", raw.get("gain"))
        if segment_id in seen:
            raise ValueError(f"区间段编号重复：{segment_id}")
        seen.add(segment_id)
        if lo is None or hi is None:
            if isinstance(raw, dict) and raw.get("range"):
                lo, hi = raw["range"]
            else:
                # 只有编号的段：收益默认一个标准段宽。
                lo, hi = 0.0, segment_m
        lo = _finite_float(lo, f"区间段 {segment_id} 下端")
        hi = _finite_float(hi, f"区间段 {segment_id} 上端")
        if hi < lo:
            raise ValueError(f"区间段 {segment_id} 的上端小于下端。")
        gain = _finite_float(gain, f"区间段 {segment_id} 收益") if gain is not None else round(hi - lo, 6)
        if gain < 0:
            raise ValueError(f"区间段 {segment_id} 的收益不能为负。")
        segments.append({
            "segment_id": segment_id,
            "axis_index": None,
            "lo_m": round(lo, 6),
            "hi_m": round(hi, 6),
            "gain_m": round(gain, 6),
            "source": "explicit",
        })
    return segments


def candidate_segment_ids(candidate_interval: dict, segments: list[dict]) -> list[str]:
    """候选曲的预测区间与哪些区间段相交（用于隐式覆盖）。"""
    lo, hi = candidate_interval["lo_m"], candidate_interval["hi_m"]
    covered = []
    for seg in segments:
        if seg["source"] == "explicit" and seg.get("lo_m") is not None:
            if hi >= seg["lo_m"] - 1e-9 and lo <= seg["hi_m"] + 1e-9:
                covered.append(seg["segment_id"])
        else:
            idx = seg.get("axis_index")
            if idx is None:
                if hi >= seg["lo_m"] - 1e-9 and lo <= seg["hi_m"] + 1e-9:
                    covered.append(seg["segment_id"])
            elif idx in axis_segments_for_interval(lo, hi, _segment_width(seg, segments)):
                covered.append(seg["segment_id"])
    return covered


def _segment_width(seg: dict, segments: list[dict]) -> float:
    if seg.get("axis_index") is not None:
        return round(seg["hi_m"] - seg["lo_m"], 6)
    return DEFAULT_SEGMENT_M


def resolve_coverage(candidates: list[dict], segments: list[dict],
                     explicit_coverage: dict | None) -> dict[str, list[str]]:
    """得到每个候选 sample_id 覆盖的区间段编号集合。

    显式 coverage 支持 {sample_id: [segment_id, ...]}；未显式给出的候选按区间相交推导。
    """
    valid = {seg["segment_id"] for seg in segments}
    coverage = {}
    for cand in candidates:
        cid = cand["sample_id"]
        explicit = None
        if explicit_coverage and cid in explicit_coverage:
            explicit = explicit_coverage[cid]
        elif explicit_coverage and cand.get("score") in explicit_coverage:
            explicit = explicit_coverage[cand["score"]]
        if explicit is None:
            ids = candidate_segment_ids(cand, segments)
        else:
            ids = [str(item) for item in explicit]
        unknown = [item for item in ids if item not in valid]
        if unknown:
            raise ValueError(f"候选 {cid} 覆盖了不存在的区间段：{', '.join(unknown)}")
        # 去重并保持顺序
        coverage[cid] = list(dict.fromkeys(ids))
    return coverage


def _subset_benefit(selected_ids, coverage, gain_by_segment):
    union = set()
    raw = 0.0
    for cid in selected_ids:
        segs = coverage.get(cid, [])
        raw += sum(gain_by_segment[s] for s in segs)
        union.update(segs)
    group = sum(gain_by_segment[s] for s in union)
    return round(raw, 6), round(group, 6), sorted(union)


def select_trial_group(candidates: list[dict], segments: list[dict],
                       coverage: dict[str, list[str]], budget_m: float) -> dict:
    """在米数预算内选择试打曲整组，最大化区间段并集收益。

    收益按整组覆盖段的并集计算；同一段被多首候选覆盖只计一次。
    小规模候选穷举全部可行子集取得全局最优；大规模退化为带并集边际的贪心+局部交换。
    平局按“收益相同 → 耗米更少 → 曲目更少 → 编号字典序”确定性裁决。
    """
    if budget_m < -1e-9:
        raise ValueError("试打预算为负：已开打预留超过卷芯余长。")
    budget_m = max(0.0, float(budget_m))
    gain_by_segment = {seg["segment_id"]: float(seg["gain_m"]) for seg in segments}

    feasible = []
    excluded = []
    for cand in candidates:
        cost = float(cand.get("cost_m", cand.get("budget_m", cand["hi_m"])))
        cand = {**cand, "cost_m": round(cost, 6)}
        if cost > budget_m + 1e-9:
            excluded.append({
                "sample_id": cand["sample_id"], "cost_m": cand["cost_m"],
                "reason": f"单首备料上限 {cost:.1f} 米超过试打预算 {budget_m:.1f} 米。",
            })
        else:
            feasible.append(cand)

    cost_by_id = {cand["sample_id"]: cand["cost_m"] for cand in feasible}

    def evaluate(ids):
        ids = list(ids)
        cost = round(sum(cost_by_id[cid] for cid in ids), 6)
        raw, group, union = _subset_benefit(ids, coverage, gain_by_segment)
        return cost, raw, group, union

    best = None  # (key, ids, cost, raw, group, union)

    def consider(ids):
        nonlocal best
        if not ids:
            cost, raw, group, union = 0.0, 0.0, 0.0, []
        else:
            cost, raw, group, union = evaluate(ids)
        if cost > budget_m + 1e-9:
            return
        record = {
            "ids": tuple(sorted(ids)), "cost": cost, "raw": raw, "group": group, "union": union,
        }
        if best is None or _better(record, best["record"]):
            best = {"record": record}

    if len(feasible) <= EXHAUSTIVE_LIMIT:
        ids_all = [c["sample_id"] for c in feasible]
        for size in range(0, len(ids_all) + 1):
            for combo in combinations(ids_all, size):
                consider(combo)
    else:
        best = {"record": _greedy_group(feasible, coverage, gain_by_segment, budget_m)}

    record = best["record"] if best else {"ids": (), "cost": 0.0, "raw": 0.0, "group": 0.0, "union": []}
    selected_ids = list(record["ids"])
    selected_set = set(selected_ids)

    segment_breakdown = []
    for seg in segments:
        sid = seg["segment_id"]
        coverers = [cid for cid in selected_ids if sid in coverage.get(cid, [])]
        if coverers:
            segment_breakdown.append({
                "segment_id": sid,
                "lo_m": seg["lo_m"], "hi_m": seg["hi_m"], "gain_m": seg["gain_m"],
                "covered_by": coverers,
                "counted_gain_m": seg["gain_m"],  # 整组只计一次
            })

    per_candidate = []
    for cand in candidates:
        cid = cand["sample_id"]
        segs = coverage.get(cid, [])
        own_gain = round(sum(gain_by_segment.get(s, 0.0) for s in segs), 6)
        per_candidate.append({
            "sample_id": cid,
            "score": cand.get("score", ""),
            "cost_m": cand.get("cost_m", cand.get("budget_m", cand["hi_m"])),
            "selected": cid in selected_set,
            "covered_segment_ids": segs,
            "solo_benefit_m": own_gain,
        })

    return {
        "strategy": "exact-union-coverage" if len(feasible) <= EXHAUSTIVE_LIMIT else "greedy-union-coverage",
        "selected_ids": selected_ids,
        "selected_count": len(selected_ids),
        "total_cost_m": round(record["cost"], 6),
        "budget_m": round(budget_m, 6),
        "leftover_m": round(max(0.0, budget_m - record["cost"]), 6),
        "benefit_group_m": record["group"],
        "benefit_raw_m": record["raw"],
        "double_counted_m": round(max(0.0, record["raw"] - record["group"]), 6),
        "covered_segment_ids": record["union"],
        "segment_breakdown": segment_breakdown,
        "candidates": per_candidate,
        "excluded": excluded,
    }


def _better(candidate: dict, incumbent: dict) -> bool:
    """最优裁决：整组收益最大；同收益耗米最少；同耗米曲目最少；再按编号字典序。"""
    if candidate["group"] != incumbent["group"]:
        return candidate["group"] > incumbent["group"]
    if candidate["cost"] != incumbent["cost"]:
        return candidate["cost"] < incumbent["cost"]
    if len(candidate["ids"]) != len(incumbent["ids"]):
        return len(candidate["ids"]) < len(incumbent["ids"])
    return candidate["ids"] < incumbent["ids"]


def _greedy_group(feasible, coverage, gain_by_segment, budget_m):
    """大规模候选的并集边际贪心 + 单换邻域改进，返回 record（与 consider 同构）。"""
    selected = []
    remaining = {c["sample_id"]: c for c in feasible}
    spent = 0.0
    union = set()
    while remaining:
        best_choice = None
        for cid, cand in remaining.items():
            if spent + cand["cost_m"] > budget_m + 1e-9:
                continue
            new_segs = [s for s in coverage.get(cid, []) if s not in union]
            marginal = sum(gain_by_segment[s] for s in new_segs)
            ratio = marginal / max(cand["cost_m"], 1e-9)
            choice = (ratio, marginal, -cand["cost_m"], cid)
            if best_choice is None or choice > best_choice[0]:
                best_choice = (choice, cid, new_segs)
        if best_choice is None:
            break
        _, cid, new_segs = best_choice
        selected.append(cid)
        spent += remaining[cid]["cost_m"]
        union.update(new_segs)
        del remaining[cid]
    ids = tuple(sorted(selected))
    cost = round(spent, 6)
    raw, group, union_sorted = _subset_benefit(ids, coverage, gain_by_segment)
    return {"ids": ids, "cost": cost, "raw": raw, "group": group, "union": union_sorted}


def _as_job(item, pool_by_id: dict) -> dict:
    """把请求中的曲目引用（编号或完整行）规范化为带字段的工单 dict。"""
    if isinstance(item, str):
        if item not in pool_by_id:
            raise ValueError(f"曲目 {item} 不在数据版本的待排工单中。")
        return dict(pool_by_id[item])
    if not isinstance(item, dict):
        raise ValueError("曲目引用必须是样本编号或工单对象。")
    job = dict(item)
    if "sample_id" not in job:
        raise ValueError("曲目对象缺少 sample_id。")
    return job


def _job_with_interval(job: dict, estimate) -> dict:
    interval = interval_for_row(job, estimate)
    merged = dict(job)
    merged.update(interval)
    return merged


def build_trial_plan(*, roll: dict, parameter: float = 0.9, segment_m: float = DEFAULT_SEGMENT_M,
                     training_rows: list[dict] | None = None,
                     pending_rows: list[dict] | None = None,
                     started: list | None = None,
                     candidates: list | None = None,
                     targets: list | None = None,
                     explicit_segments=None, explicit_coverage=None) -> dict:
    """生成完整试打计划（纯函数）。

    参数
    ----
    roll: {"roll_id", "roll_width", "remaining_m"/"total_m"} 唯一试打卷。
    training_rows: 数据版本中 split=训练 的行，用于拟合备料模型。
    pending_rows: 数据版本中 split=待排 的行，作为编号引用的解析池。
    started/candidates/targets: 样本编号列表或完整工单 dict 列表；
        缺省时 started 为空、candidates 与 targets 取全部待排（candidates 自动排除已开打）。
    """
    if not roll or roll.get("remaining_m", roll.get("total_m")) is None:
        raise ValueError("试打计划必须登记唯一一卷纸的卷芯、宽幅与余长。")
    roll_id = str(roll.get("roll_id") or roll.get("id") or "TRIAL-ROLL")
    roll_width = roll.get("roll_width", roll.get("width_mm", roll.get("width")))
    roll_total = _finite_float(roll.get("remaining_m", roll.get("total_m", roll.get("roll_m"))), "试打卷余长")
    if roll_total < 0:
        raise ValueError("试打卷余长不能为负。")
    segment_m = _finite_float(segment_m, "区间段宽度")
    if segment_m <= 0:
        raise ValueError("区间段宽度必须为正数。")
    parameter = _finite_float(parameter, "条件分位数")
    if not 0.5 <= parameter <= 0.99:
        raise ValueError("条件分位数必须在 0.5 至 0.99 之间。")

    pending_rows = list(pending_rows or [])
    pool_by_id = {str(r["sample_id"]): r for r in pending_rows}
    estimate = build_estimator(training_rows or [], parameter)

    started_jobs = [_as_job(item, pool_by_id) for item in (started or [])]
    started_items = [_job_with_interval(job, estimate) for job in started_jobs]
    started_ids = [item["sample_id"] for item in started_items]
    if len(set(started_ids)) != len(started_ids):
        raise ValueError("已开打曲目不能重复登记。")

    if targets is None:
        target_jobs = pending_rows or started_jobs
    else:
        target_jobs = [_as_job(item, pool_by_id) for item in targets]
    target_items = [_job_with_interval(job, estimate) for job in target_jobs]
    target_ids = {item["sample_id"] for item in target_items}

    if candidates is None:
        candidate_jobs = [r for r in pending_rows if str(r["sample_id"]) not in set(started_ids)]
        if not candidate_jobs and started_jobs:
            # 没有数据版本待排池时，允许直接把未开打对象作为候选传入。
            candidate_jobs = []
    else:
        candidate_jobs = [_as_job(item, pool_by_id) for item in candidates]
    candidate_items = [_job_with_interval(job, estimate) for job in candidate_jobs]
    candidate_ids = [item["sample_id"] for item in candidate_items]
    overlap = set(candidate_ids) & set(started_ids)
    if overlap:
        raise ValueError(f"已开打的曲目不能同时选为试打曲：{', '.join(sorted(overlap))}")
    if len(set(candidate_ids)) != len(candidate_ids):
        raise ValueError("试打候选曲目不能重复。")

    reserved_m = round(sum(item["budget_m"] for item in started_items), 6)
    trial_budget_m = round(roll_total - reserved_m, 6)
    if trial_budget_m < -1e-9:
        raise ValueError(
            f"试打卷余长 {roll_total:.1f} 米不足以按备料上限预留已开打曲目 "
            f"{reserved_m:.1f} 米。"
        )
    trial_budget_m = max(0.0, trial_budget_m)

    segments = normalize_segments(explicit_segments, target_items, segment_m)
    coverage = resolve_coverage(candidate_items, segments, explicit_coverage)
    selection = select_trial_group(candidate_items, segments, coverage, trial_budget_m)

    width_before = round(sum(item["width_m"] for item in target_items), 6)
    width_by_id_before = {item["sample_id"]: item["width_m"] for item in target_items}

    width_warnings = []
    roll_width_num = float(roll_width) if roll_width is not None else None
    for item in started_items + candidate_items:
        if roll_width_num is not None and item.get("score_width") is not None:
            if abs(float(item["score_width"]) - roll_width_num) > 1e-9:
                width_warnings.append(
                    f"{item['sample_id']} 目标宽幅 {item['score_width']}mm 与试打卷 "
                    f"{int(roll_width_num)}mm 不符。"
                )

    return {
        "roll": {
            "roll_id": roll_id,
            "roll_width": int(roll_width_num) if roll_width_num is not None else None,
            "total_m": round(roll_total, 6),
            "reserved_started_m": reserved_m,
            "trial_budget_m": trial_budget_m,
        },
        "parameter": parameter,
        "segment_m": segment_m,
        "started": started_items,
        "targets": target_items,
        "candidates": candidate_items,
        "segments": segments,
        "selection": selection,
        "intervals_before": target_items,
        "interval_width_before_m": width_before,
        "interval_width_by_sample_before": width_by_id_before,
        "width_warnings": width_warnings,
        "notes": [
            "已开打曲目按备料上限（0.1 米向上取整）预留，预留后剩余米数才用于试打选曲。",
            "选曲收益按整组覆盖的区间段并集计算，同一段被多首候选覆盖只计一次。",
            "试打回单按实耗扣纸；报废照扣但不参与重拟合；重试凭回单号幂等。",
        ],
    }


def receipt_balance(plan: dict, receipts: list[dict]) -> dict:
    """根据计划快照与回单流水计算卷纸余额。"""
    total = float(plan["roll"]["total_m"])
    deducted = round(sum(float(r["actual_m"]) for r in receipts), 6)
    scrap_deducted = round(
        sum(float(r["actual_m"]) for r in receipts if r.get("kind") == KIND_SCRAP), 6
    )
    normal_deducted = round(deducted - scrap_deducted, 6)
    reserved = float(plan["roll"]["reserved_started_m"])
    return {
        "roll_id": plan["roll"]["roll_id"],
        "total_m": round(total, 6),
        "reserved_started_m": round(reserved, 6),
        "deducted_m": deducted,
        "normal_deducted_m": normal_deducted,
        "scrap_deducted_m": scrap_deducted,
        "remaining_m": round(total - deducted, 6),
        "trial_budget_after_receipts_m": round(total - reserved - normal_deducted, 6),
        "receipt_count": len(receipts),
    }


def build_receipt_observation(receipt: dict, item: dict) -> dict:
    """把正常回单转成一条可参与拟合的训练工单（特征来自试打曲目快照）。"""
    observation = {
        "sample_id": f"TRIAL-{receipt['id'] or receipt['receipt_key']}",
        "split": "训练",
        "score": item.get("score", receipt.get("sample_id")),
        "duration_s": item["duration_s"],
        "speed_mm_s": item["speed_mm_s"],
        "splice_count": item["splice_count"],
        "track_count": item["track_count"],
        "score_width": item.get("score_width"),
        "roll_id": item.get("roll_id"),
        "roll_width": item.get("roll_width"),
        "remaining_m": item.get("remaining_m"),
        "actual_m": float(receipt["actual_m"]),
        "origin": "trial-receipt",
        "receipt_key": receipt["receipt_key"],
    }
    return observation


def refit_intervals(*, training_rows: list[dict], receipts: list[dict], plan: dict,
                    parameter: float | None = None) -> dict:
    """用历史训练行 + 正常试打回单重拟合，并计算目标批次的新区间。

    报废回单只扣纸，不在这里进入训练集。
    """
    parameter = float(plan["parameter"] if parameter is None else parameter)
    target_ids = [item["sample_id"] for item in plan["targets"]]
    snapshot_by_id = {}
    for group in ("started", "candidates", "targets"):
        for item in plan.get(group, []):
            snapshot_by_id.setdefault(item["sample_id"], item)

    observations = []
    scrap_excluded = 0
    used_receipts = []
    for receipt in receipts:
        kind = receipt.get("kind", KIND_NORMAL)
        if kind == KIND_SCRAP:
            scrap_excluded += 1
            continue
        item = snapshot_by_id.get(receipt["sample_id"])
        if item is None:
            raise ValueError(f"回单 {receipt.get('receipt_key')} 对应的曲目不在试打计划中。")
        observations.append(build_receipt_observation(receipt, item))
        used_receipts.append(receipt["receipt_key"])

    combined = list(training_rows or []) + observations
    estimate = build_estimator(combined, parameter)
    segment_m = float(plan.get("segment_m", DEFAULT_SEGMENT_M))
    target_jobs = [snapshot_by_id[sid] for sid in target_ids if sid in snapshot_by_id]
    intervals_after = [interval_for_row(job, estimate) for job in target_jobs]
    segments_after = normalize_segments(None, intervals_after, segment_m)

    before = {item["sample_id"]: item for item in plan.get("intervals_before", plan.get("targets", []))}
    width_before = round(sum(before[sid]["width_m"] for sid in target_ids if sid in before), 6)
    width_after = round(sum(item["width_m"] for item in intervals_after), 6)
    per_sample = []
    for interval in intervals_after:
        old = before.get(interval["sample_id"])
        old_width = float(old["width_m"]) if old else None
        per_sample.append({
            "sample_id": interval["sample_id"],
            "score": interval["score"],
            "width_before_m": old_width,
            "interval_after": interval,
            "narrowed_m": round(old_width - interval["width_m"], 6) if old_width is not None else None,
        })

    return {
        "parameter": parameter,
        "segment_m": segment_m,
        "intervals_after": intervals_after,
        "segments_after": segments_after,
        "metrics": {
            "training_count": len(training_rows or []),
            "trial_observation_count": len(observations),
            "scrap_excluded_count": scrap_excluded,
            "receipt_keys_used": used_receipts,
            "interval_width_before_m": width_before,
            "interval_width_after_m": width_after,
            "narrowed_m": round(width_before - width_after, 6),
            "narrowed_ratio": round((width_before - width_after) / width_before, 6) if width_before > 1e-9 else 0.0,
            "target_count": len(intervals_after),
        },
        "per_sample": per_sample,
    }
