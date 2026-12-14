"""Construcción de dependencias (repositorio, almacenamiento, transcriptor).

Las pruebas pueden reemplazar `context_factory` para usar memoria en vez de Postgres.
"""

from __future__ import annotations

from collections.abc import Callable

from .ai.director import build_director
from .ai.transcribe import build_transcriber
from .config import Settings, get_settings
from .db import PostgresRepository
from .pipeline.runner import PipelineContext
from .storage import build_storage


def default_context(settings: Settings | None = None) -> PipelineContext:
    s = settings or get_settings()
    return PipelineContext(
        settings=s,
        repo=PostgresRepository(s.database_url),
        storage=build_storage(s),
        transcriber=build_transcriber(s),
        director=build_director(s),
    )


_factory: Callable[[], PipelineContext] = default_context


def set_context_factory(factory: Callable[[], PipelineContext]) -> None:
    global _factory
    _factory = factory


def context_factory() -> PipelineContext:
    return _factory()
