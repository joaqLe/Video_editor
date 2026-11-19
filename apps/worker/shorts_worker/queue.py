"""Cola de tareas con Redis + RQ.

El Engine API encola; el proceso `rq worker` ejecuta `pipeline_task`.
"""

from __future__ import annotations

import logging

from redis import Redis
from rq import Queue, Retry
from rq.job import Job as RQJob

from .config import Settings, get_settings
from .models import Stage
from .pipeline.runner import run_pipeline
from .services import context_factory

log = logging.getLogger(__name__)

JOB_TIMEOUT = 3 * 60 * 60  # 3 horas por pipeline


def get_redis(settings: Settings | None = None) -> Redis:
    s = settings or get_settings()
    return Redis.from_url(s.redis_url)


def get_queue(settings: Settings | None = None, connection: Redis | None = None,
              is_async: bool = True) -> Queue:
    s = settings or get_settings()
    return Queue(s.queue_name, connection=connection or get_redis(s), is_async=is_async)


def pipeline_task(short_id: str, job_id: str, from_stage: str | None = None) -> str:
    """Tarea que ejecuta RQ. Devuelve el estado final del Short."""
    ctx = context_factory()
    stage = Stage(from_stage) if from_stage else None
    short = run_pipeline(ctx, short_id, job_id, stage)
    return short.status.value


def enqueue_pipeline(queue: Queue, short_id: str, job_id: str,
                     from_stage: Stage | None = None) -> RQJob:
    job = queue.enqueue(
        pipeline_task,
        short_id,
        job_id,
        from_stage.value if from_stage else None,
        job_timeout=JOB_TIMEOUT,
        retry=Retry(max=2, interval=[30, 120]),
        result_ttl=24 * 3600,
        failure_ttl=7 * 24 * 3600,
        description=f"pipeline short={short_id}",
    )
    log.info("Encolado pipeline %s (rq=%s)", short_id, job.id)
    return job
