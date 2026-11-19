"""Errores del pipeline.

`TransientError` se reintenta (red, servicio caído); `PipelineError` es definitivo
(video corrupto, archivo demasiado corto) y se muestra tal cual al usuario.
"""

from __future__ import annotations


class PipelineError(Exception):
    """Error definitivo: no tiene sentido reintentar."""

    def __init__(self, message: str, *, code: str = "pipeline_error") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class TransientError(PipelineError):
    """Error temporal: la cola puede reintentar la tarea."""

    def __init__(self, message: str, *, code: str = "transient_error") -> None:
        super().__init__(message, code=code)


class MediaError(PipelineError):
    """ffmpeg/ffprobe falló o el archivo no es un video válido."""

    def __init__(self, message: str, *, stderr: str = "") -> None:
        super().__init__(message, code="media_error")
        self.stderr = stderr


class NotFoundError(PipelineError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="not_found")
