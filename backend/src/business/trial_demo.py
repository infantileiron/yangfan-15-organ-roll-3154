"""“换了批纸，只留一卷做试打”的演示场景。

场景数据与 seed_demo 的 128 行底稿共用同一个训练模型（96 个训练工单），
新增的 HY-T01..HY-T08 是新纸批次的 8 首待排曲目，全部为 128mm 宽幅；
其中 HY-T01/HY-T02 已经开打，其余 6 首是试打候选，目标是收窄整批的
用纸预测区间。
"""

TRIAL_ROLL = {"roll_id": "R-T1", "roll_width": 128, "remaining_m": 100.0}
TRIAL_LABEL = "试打演示·换批一卷"
TRIAL_SEGMENT_M = 2.0


def trial_job(sid, score, duration, speed, splices, tracks, width=128):
    return {
        "sample_id": sid,
        "split": "待排",
        "score": score,
        "duration_s": duration,
        "speed_mm_s": speed,
        "splice_count": splices,
        "track_count": tracks,
        "score_width": width,
        "roll_id": TRIAL_ROLL["roll_id"],
        "roll_width": width,
        "remaining_m": TRIAL_ROLL["remaining_m"],
        "actual_m": None,
    }


def trial_batch():
    return [
        trial_job("HY-T01", "晨露圆舞", 150, 32, 2, 20),
        trial_job("HY-T02", "石桥快板", 260, 43, 4, 26),
        trial_job("HY-T03", "巷口小调", 120, 32, 1, 20),
        trial_job("HY-T04", "长街行板", 520, 54, 5, 32),
        trial_job("HY-T05", "风车序曲", 200, 43, 2, 26),
        trial_job("HY-T06", "夜航船歌", 700, 54, 8, 32),
        trial_job("HY-T07", "市集节奏", 240, 43, 5, 32),
        trial_job("HY-T08", "南门回响", 300, 54, 8, 32),
    ]


def trial_plan_payload(dataset_id: str) -> dict:
    batch = trial_batch()
    return {
        "dataset_id": dataset_id,
        "label": TRIAL_LABEL,
        "parameter": 0.9,
        "segment_m": TRIAL_SEGMENT_M,
        "roll": TRIAL_ROLL,
        "started": batch[:2],
        "candidates": batch[2:],
        "targets": batch,
        "activate": True,
    }


# 演示回单：两首正常（进入拟合）、一首报废（照扣纸但不进拟合）。
TRIAL_RECEIPTS = [
    {"sample_id": "HY-T03", "actual_m": 6.2, "receipt_key": "DEMO-RCP-T03", "kind": "normal",
     "note": "试打回单，纸面正常。"},
    {"sample_id": "HY-T04", "actual_m": 30.0, "receipt_key": "DEMO-RCP-T04-SCRAP", "kind": "报废",
     "note": "接带错位报废，米数照扣。"},
    {"sample_id": "HY-T07", "actual_m": 14.0, "receipt_key": "DEMO-RCP-T07", "kind": "normal",
     "note": "试打回单，孔道正常。"},
]
