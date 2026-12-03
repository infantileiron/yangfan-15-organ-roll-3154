import logging
import time
from pathlib import Path

from redis.exceptions import RedisError

from src.config.settings import redis
from src.services.executor import claim, execute
from src.services.runs import WAKE_KEY
from src.services.trials import TRIAL_WAKE_KEY, claim_trial_fit, execute_fit

HEARTBEAT = Path("/tmp/worker-heartbeat")


def work():
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            job = claim()
            HEARTBEAT.touch()
            if job:
                execute(job)
                continue
            fit_id = claim_trial_fit()
            if fit_id:
                HEARTBEAT.touch()
                execute_fit(fit_id, actor="trial-worker")
                continue
            try:
                redis.brpop([WAKE_KEY, TRIAL_WAKE_KEY], timeout=1)
            except RedisError:
                time.sleep(1)
        except Exception:
            logging.exception("Worker loop error")
            time.sleep(2)


if __name__ == "__main__":
    work()
