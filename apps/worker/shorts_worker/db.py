"""Acceso a datos: Postgres (Supabase) en producción y memoria para la CLI y las pruebas.

El worker se conecta con el rol dueño de las tablas, que se salta RLS; las
políticas RLS protegen el acceso desde el navegador.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .errors import NotFoundError, TransientError
from .models import Analysis, Asset, Job, JobStatus, Short


def new_id() -> str:
    return str(uuid.uuid4())


class Repository(Protocol):
    def create_asset(self, asset: Asset) -> Asset: ...
    def get_asset(self, asset_id: str) -> Asset: ...
    def create_short(self, short: Short) -> Short: ...
    def get_short(self, short_id: str) -> Short: ...
    def update_short(self, short_id: str, **fields: Any) -> Short: ...
    def create_job(self, short_id: str, user_id: str) -> Job: ...
    def get_job(self, job_id: str) -> Job: ...
    def update_job(self, job_id: str, **fields: Any) -> Job: ...
    def list_jobs(self, short_id: str) -> list[Job]: ...
    def save_analysis(self, asset_id: str, analysis: Analysis) -> None: ...
    def get_analysis(self, asset_id: str) -> Analysis | None: ...


# ---------------------------------------------------------------- memoria


class InMemoryRepository:
    """Implementación en memoria, segura entre hilos. Útil para la CLI y los tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.assets: dict[str, Asset] = {}
        self.shorts: dict[str, Short] = {}
        self.jobs: dict[str, Job] = {}
        self.analyses: dict[str, Analysis] = {}

    def create_asset(self, asset: Asset) -> Asset:
        with self._lock:
            self.assets[asset.id] = asset
        return asset

    def get_asset(self, asset_id: str) -> Asset:
        try:
            return self.assets[asset_id]
        except KeyError as exc:
            raise NotFoundError(f"No existe el asset {asset_id}") from exc

    def create_short(self, short: Short) -> Short:
        with self._lock:
            self.shorts[short.id] = short
        return short

    def get_short(self, short_id: str) -> Short:
        try:
            return self.shorts[short_id]
        except KeyError as exc:
            raise NotFoundError(f"No existe el short {short_id}") from exc

    def update_short(self, short_id: str, **fields: Any) -> Short:
        with self._lock:
            short = self.get_short(short_id).model_copy(update=fields)
            self.shorts[short_id] = short
        return short

    def create_job(self, short_id: str, user_id: str) -> Job:
        now = datetime.now(UTC)
        job = Job(id=new_id(), short_id=short_id, created_at=now, updated_at=now)
        with self._lock:
            self.jobs[job.id] = job
        return job

    def get_job(self, job_id: str) -> Job:
        try:
            return self.jobs[job_id]
        except KeyError as exc:
            raise NotFoundError(f"No existe el job {job_id}") from exc

    def update_job(self, job_id: str, **fields: Any) -> Job:
        with self._lock:
            fields["updated_at"] = datetime.now(UTC)
            job = self.get_job(job_id).model_copy(update=fields)
            self.jobs[job_id] = job
        return job

    def list_jobs(self, short_id: str) -> list[Job]:
        jobs = [j for j in self.jobs.values() if j.short_id == short_id]
        return sorted(jobs, key=lambda j: j.created_at or datetime.min.replace(tzinfo=UTC))

    def save_analysis(self, asset_id: str, analysis: Analysis) -> None:
        with self._lock:
            self.analyses[asset_id] = analysis

    def get_analysis(self, asset_id: str) -> Analysis | None:
        return self.analyses.get(asset_id)


# ---------------------------------------------------------------- Postgres

# Columnas JSON de `shorts` y el modelo que las representa.
_SHORT_JSON_FIELDS = {"options", "media_info", "selection", "sources", "script", "narration"}
_SHORT_COLUMNS = {
    "prompt", "status", "options", "media_info", "proxy_asset_id", "audio_asset_id",
    "selection", "render_asset_id", "version", "error", "sources", "script", "narration",
}
_JOB_COLUMNS = {"stage", "status", "progress", "message", "error", "attempts", "rq_job_id"}


def _to_db(value: Any) -> Any:
    """Convierte modelos y enums a tipos que entiende psycopg."""
    if hasattr(value, "model_dump"):
        return Jsonb(value.model_dump(mode="json"))
    if isinstance(value, list) and any(hasattr(v, "model_dump") for v in value):
        return Jsonb([v.model_dump(mode="json") if hasattr(v, "model_dump") else v
                      for v in value])
    if isinstance(value, dict | list):
        return Jsonb(value)
    if hasattr(value, "value"):  # Enum
        return value.value
    return value


class PostgresRepository:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        try:
            conn = psycopg.connect(self.dsn, row_factory=dict_row, autocommit=True)
        except psycopg.OperationalError as exc:
            raise TransientError(f"No se pudo conectar a la base de datos: {exc}") from exc
        try:
            yield conn
        finally:
            conn.close()

    def _one(self, sql: str, params: tuple[Any, ...], what: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"No existe {what}")
        return row

    # --- assets
    def create_asset(self, asset: Asset) -> Asset:
        self._one(
            """insert into media_assets
               (id, user_id, kind, storage_key, mime_type, duration, width, height, metadata)
               values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
            (asset.id, asset.user_id, asset.kind.value, asset.storage_key, asset.mime_type,
             asset.duration, asset.width, asset.height, Jsonb(asset.metadata)),
            "asset",
        )
        return asset

    def get_asset(self, asset_id: str) -> Asset:
        row = self._one(
            "select * from media_assets where id = %s", (asset_id,), f"el asset {asset_id}"
        )
        return Asset(
            id=str(row["id"]), user_id=str(row["user_id"]), kind=row["kind"],
            storage_key=row["storage_key"], mime_type=row["mime_type"],
            duration=row["duration"], width=row["width"], height=row["height"],
            metadata=row["metadata"] or {},
        )

    # --- shorts
    @staticmethod
    def _row_to_short(row: dict[str, Any]) -> Short:
        data = {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in row.items()}
        data["options"] = data.get("options") or {}
        data["sources"] = data.get("sources") or []
        return Short.model_validate(data)

    def create_short(self, short: Short) -> Short:
        self._one(
            """insert into shorts
               (id, user_id, source_asset_id, prompt, status, options, version, sources)
               values (%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
            (short.id, short.user_id, short.source_asset_id, short.prompt, short.status.value,
             Jsonb(short.options.model_dump(mode="json")), short.version,
             Jsonb([s.model_dump(mode="json") for s in short.sources])),
            "short",
        )
        return short

    def get_short(self, short_id: str) -> Short:
        row = self._one("select * from shorts where id = %s", (short_id,), f"el short {short_id}")
        return self._row_to_short(row)

    def update_short(self, short_id: str, **fields: Any) -> Short:
        unknown = set(fields) - _SHORT_COLUMNS
        if unknown:
            raise ValueError(f"Columnas desconocidas en shorts: {unknown}")
        if not fields:
            return self.get_short(short_id)
        sets = ", ".join(f"{k} = %s" for k in fields)
        values = tuple(_to_db(v) for v in fields.values())
        row = self._one(
            f"update shorts set {sets} where id = %s returning *",
            (*values, short_id),
            f"el short {short_id}",
        )
        return self._row_to_short(row)

    # --- jobs
    @staticmethod
    def _row_to_job(row: dict[str, Any]) -> Job:
        data = {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in row.items()}
        return Job.model_validate(data)

    def create_job(self, short_id: str, user_id: str) -> Job:
        row = self._one(
            """insert into jobs (id, short_id, user_id, status) values (%s,%s,%s,%s)
               returning *""",
            (new_id(), short_id, user_id, JobStatus.QUEUED.value),
            "job",
        )
        return self._row_to_job(row)

    def get_job(self, job_id: str) -> Job:
        return self._row_to_job(
            self._one("select * from jobs where id = %s", (job_id,), f"el job {job_id}")
        )

    def update_job(self, job_id: str, **fields: Any) -> Job:
        unknown = set(fields) - _JOB_COLUMNS
        if unknown:
            raise ValueError(f"Columnas desconocidas en jobs: {unknown}")
        sets = ", ".join(f"{k} = %s" for k in fields)
        values = tuple(_to_db(v) for v in fields.values())
        row = self._one(
            f"update jobs set {sets} where id = %s returning *", (*values, job_id), "job"
        )
        return self._row_to_job(row)

    def list_jobs(self, short_id: str) -> list[Job]:
        with self._conn() as conn:
            rows = conn.execute(
                "select * from jobs where short_id = %s order by created_at", (short_id,)
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    # --- análisis
    def save_analysis(self, asset_id: str, analysis: Analysis) -> None:
        with self._conn() as conn:
            conn.execute(
                """insert into analyses (asset_id, data) values (%s, %s)
                   on conflict (asset_id) do update set data = excluded.data, created_at = now()""",
                (asset_id, Jsonb(analysis.model_dump(mode="json"))),
            )

    def get_analysis(self, asset_id: str) -> Analysis | None:
        with self._conn() as conn:
            row = conn.execute(
                "select data from analyses where asset_id = %s", (asset_id,)
            ).fetchone()
        return Analysis.model_validate(row["data"]) if row else None
