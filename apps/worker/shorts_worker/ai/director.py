"""Dirección con IA: Claude (con visión) mira el material, arma el montaje y escribe el guion.

Dos llamadas:
1. `plan_edit`: ve fotogramas de todos los videos (con su minuto), la transcripción
   y los picos de volumen, y devuelve los cortes en el orden en que se verán.
2. `write_script`: ve fotogramas más densos de los cortes elegidos, ya en tiempo
   del Short, y escribe la narración frase por frase, sincronizada con lo que
   pasa en pantalla. También propone título, descripción y hashtags.

`FakeDirector` sirve para pruebas y para correr sin clave.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from ..config import Settings
from ..errors import PipelineError, TransientError

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Velocidad de habla natural para narración en español (palabras por segundo).
WORDS_PER_SECOND = 2.6

STYLES = [
    "narrador de documental de naturaleza, pero sobre el caos de GTA: serio y con remate gracioso",
    "amigo que comenta la jugada en el sillón: cercano, exagerado, con reacciones",
    "relator deportivo: ritmo alto, suspenso y festejo",
    "explicador: cuenta qué pasa y por qué es increíble, como un dato curioso",
]


# ------------------------------------------------------------------ entradas


@dataclass(frozen=True)
class Frame:
    """Un fotograma que ve la IA. `time` está en el tiempo de su video (o del Short)."""

    source: int
    time: float
    path: Path


@dataclass(frozen=True)
class SourceBrief:
    """Lo que la IA sabe de cada video fuente."""

    index: int
    duration: float
    creator: str = ""
    own: bool = True
    transcript: str = ""  # "[12.3] palabra palabra ..."
    peaks: Sequence[float] = ()
    scene_cuts: Sequence[float] = ()


@dataclass(frozen=True)
class EditRequest:
    sources: Sequence[SourceBrief]
    frames: Sequence[Frame]
    min_seconds: float
    max_seconds: float
    target_seconds: float
    max_cut_seconds: float
    prompt: str = ""
    language: str = "es"


@dataclass(frozen=True)
class CutBrief:
    """Un corte ya elegido, en tiempo del Short."""

    clip_start: float
    clip_end: float
    source: int
    creator: str = ""
    note: str = ""
    original_speech: str = ""


@dataclass(frozen=True)
class ScriptRequest:
    cuts: Sequence[CutBrief]
    frames: Sequence[Frame]  # `time` en tiempo del Short
    duration: float
    language: str = "es"
    prompt: str = ""
    style: str = ""
    summary: str = ""
    recent_hooks: Sequence[str] = field(default_factory=tuple)


# ------------------------------------------------------------------ salidas (JSON validado)


class PlannedCut(BaseModel):
    source: int
    start: float
    end: float
    what_happens: str


class EditPlan(BaseModel):
    summary: str
    tags: list[str]
    graphic_violence_times: list[float]
    cuts: list[PlannedCut]


class PlannedLine(BaseModel):
    start: float
    end: float
    text: str
    emotion: str


class ScriptPlan(BaseModel):
    lines: list[PlannedLine]
    title: str
    description: str
    hashtags: list[str]


class Director(Protocol):
    name: str

    def plan_edit(self, request: EditRequest) -> EditPlan: ...

    def write_script(self, request: ScriptRequest) -> ScriptPlan: ...


# ------------------------------------------------------------------ prompts


EDIT_SYSTEM = """Eres editor de YouTube Shorts de videojuegos (sobre todo GTA). Recibes \
fotogramas numerados de uno o varios videos, con el minuto exacto de cada uno, la \
transcripción de lo que se habla y los picos de volumen (explosiones, choques, gritos).

Tu trabajo es armar el montaje: elegir los tramos y su orden para el Short más \
entretenido posible, que después una voz va a narrar y explicar.

Reglas del montaje:
- Los primeros 2 segundos son el gancho: abre con lo más llamativo o con la pregunta \
que engancha (el "¿qué está pasando?").
- Cuenta una mini historia: gancho → contexto → momento clave → remate.
- Corta lo aburrido: menús, cargas, caminar sin pasar nada, pantallas negras.
- Cada corte empieza y termina en un punto limpio (no en medio de una frase hablada).
- Nada de violencia gráfica (sangre, gore) en los primeros 7 segundos del Short.
- Usa solo tiempos que existen en cada video. Los tiempos van en segundos, con decimales.
- Si hay varios videos de otros creadores, usa tramos cortos de cada uno y mézclalos: \
el valor del Short es tu edición y tu comentario, no el clip original entero."""

SCRIPT_SYSTEM = """Eres guionista y narrador de YouTube Shorts de videojuegos. Escribes la \
voz en off que explica lo que pasa en pantalla, como alguien que le cuenta a un amigo \
el clip mientras lo ven. Suena humano: frases cortas, ritmo hablado, muletillas con \
moderación, nada de lenguaje de robot ni de listas.

Reglas:
- La primera frase (0-2 s) es el gancho: una pregunta o afirmación que obliga a seguir mirando.
- Cada frase va anclada al momento del Short en que debe sonar (start/end en segundos del \
Short) y habla de lo que se ve en ese momento, no de lo que ya pasó.
- Respeta el tiempo: como máximo {wps} palabras por segundo del tramo. Deja respirar \
los momentos fuertes (explosión, choque): ahí calla o di algo muy corto.
- Aporta algo que el clip solo no tiene: contexto, la explicación de la jugada, humor, \
un dato. Eso es lo que hace al Short tuyo.
- Las frases no se pisan y van en orden. La última cierra con remate o con una pregunta \
para comentarios.
- emotion es una palabra: neutral, emocionado, sorprendido, gracioso, tenso, serio.
- Escribe los números y siglas como se dicen ("cinco estrellas", no "5★").
- No menciones a los creadores en la voz; el crédito va en pantalla y en la descripción.
- El título tiene menos de 70 caracteres y sin hashtags. La descripción tiene 1-3 frases. \
Los hashtags van sin #, 3 a 6, en minúsculas."""


def _image_block(path: Path) -> dict[str, Any]:
    data = base64.standard_b64encode(path.read_bytes()).decode("ascii")
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": data}}


def _video_name(i: int) -> str:
    return f"Video {i + 1}"


def build_edit_content(req: EditRequest) -> list[dict[str, Any]]:
    """Contenido del mensaje de usuario para `plan_edit` (texto + imágenes intercaladas)."""
    lines = [
        f"Duración del Short: entre {req.min_seconds:.0f} y {req.max_seconds:.0f} s "
        f"(ideal ~{req.target_seconds:.0f} s).",
    ]
    if len(req.sources) > 1:
        lines.append(f"Cada corte dura como máximo {req.max_cut_seconds:.0f} s. "
                     "Usa material de varios videos.")
    lines.append(f"Idioma del Short: {req.language}.")
    if req.prompt.strip():
        lines.append(f"Pedido del usuario: {req.prompt.strip()}")
    lines.append("")
    for s in req.sources:
        owner = "propio" if s.own else f"de {s.creator or 'otro creador'}"
        lines.append(f"## {_video_name(s.index)} (source={s.index}, {owner}, "
                     f"dura {s.duration:.1f} s)")
        if s.peaks:
            lines.append("Picos de volumen en: " + ", ".join(f"{t:.1f}" for t in s.peaks[:30]))
        if s.scene_cuts:
            lines.append("Cortes de escena en: "
                         + ", ".join(f"{t:.1f}" for t in s.scene_cuts[:60]))
        lines.append("Transcripción: " + (s.transcript[:4000] or "(sin voz)"))
        lines.append("")
    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(lines)}]
    for f in req.frames:
        content.append({"type": "text", "text": f"{_video_name(f.source)} · {f.time:.1f} s"})
        content.append(_image_block(f.path))
    content.append({"type": "text", "text": (
        "Devuelve el montaje: summary (qué pasa, 1-2 frases), tags (acción, humor, "
        "persecución, choque, violencia_grafica, etc.), graphic_violence_times (segundos del "
        "Short donde hay violencia gráfica, vacío si no hay) y cuts en el orden en que se ven, "
        "cada uno con source, start, end y what_happens."
    )})
    return content


def build_script_content(req: ScriptRequest) -> list[dict[str, Any]]:
    lines = [f"El Short dura {req.duration:.1f} s. Idioma de la narración: {req.language}."]
    if req.style:
        lines.append(f"Estilo de esta vez: {req.style}.")
    if req.summary:
        lines.append(f"Resumen del montaje: {req.summary}")
    if req.prompt.strip():
        lines.append(f"Pedido del usuario: {req.prompt.strip()}")
    if req.recent_hooks:
        lines.append("Ganchos usados hace poco (no los repitas): "
                     + " | ".join(req.recent_hooks))
    lines.append("\nCortes (tiempo del Short):")
    for c in req.cuts:
        extra = f" — se oye: \"{c.original_speech[:300]}\"" if c.original_speech else ""
        lines.append(f"- {c.clip_start:.1f}–{c.clip_end:.1f} s: {c.note or 'sin nota'}{extra}")
    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(lines)}]
    for f in req.frames:
        content.append({"type": "text", "text": f"Short · {f.time:.1f} s"})
        content.append(_image_block(f.path))
    content.append({"type": "text", "text": "Escribe la narración completa."})
    return content


# ------------------------------------------------------------------ Claude


class ClaudeDirector:
    """Llama a Claude con salida JSON validada (Pydantic) y fallback en el servidor."""

    name = "claude"

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.settings = settings
        if client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover - dependencia obligatoria
                raise PipelineError("Falta el paquete anthropic") from exc
            client = anthropic.Anthropic(api_key=settings.anthropic_api_key or None,
                                         max_retries=3, timeout=300)
        self.client = client

    def _call(self, system: str, content: list[dict[str, Any]],
              schema: type[BaseModel]) -> Any:
        import anthropic

        try:
            response = self.client.beta.messages.parse(
                model=self.settings.director_model,
                max_tokens=16000,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                output_config={"effort": self.settings.director_effort},
                system=system,
                messages=[{"role": "user", "content": content}],  # type: ignore[misc,list-item]
                output_format=schema,
            )
        except anthropic.AuthenticationError as exc:
            raise PipelineError("La clave de Anthropic no es válida (ANTHROPIC_API_KEY)",
                                code="ai_auth") from exc
        except anthropic.PermissionDeniedError as exc:
            raise PipelineError(f"Anthropic rechazó el pedido: {exc.message}",
                                code="ai_denied") from exc
        except anthropic.BadRequestError as exc:
            raise PipelineError(f"Pedido inválido a Claude: {exc.message}",
                                code="ai_bad_request") from exc
        except anthropic.RateLimitError as exc:
            raise TransientError("Claude está saturado; se reintenta en un rato",
                                 code="ai_rate_limit") from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500:
                raise TransientError(f"Claude no respondió ({exc.status_code})",
                                     code="ai_unavailable") from exc
            raise PipelineError(f"Error de Claude: {exc.message}", code="ai_error") from exc
        except anthropic.APIConnectionError as exc:
            raise TransientError("Sin conexión con Claude", code="ai_unavailable") from exc

        if response.stop_reason == "refusal":
            raise PipelineError("Claude no quiso procesar este material", code="ai_refusal")
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            raise PipelineError("Claude devolvió una respuesta incompleta", code="ai_incomplete")
        return response.parsed_output

    def plan_edit(self, request: EditRequest) -> EditPlan:
        plan: EditPlan = self._call(EDIT_SYSTEM, build_edit_content(request), EditPlan)
        return plan

    def write_script(self, request: ScriptRequest) -> ScriptPlan:
        system = SCRIPT_SYSTEM.format(wps=WORDS_PER_SECOND)
        plan: ScriptPlan = self._call(system, build_script_content(request), ScriptPlan)
        return plan


# ------------------------------------------------------------------ falso (pruebas)


class FakeDirector:
    """Sin IA: elige tramos repartidos entre las fuentes y un guion genérico.

    Útil para pruebas automáticas y para probar el montaje sin gastar en la API.
    """

    name = "fake"

    def __init__(self, cuts_per_source: int = 2) -> None:
        self.cuts_per_source = cuts_per_source
        self.edit_requests: list[EditRequest] = []
        self.script_requests: list[ScriptRequest] = []

    def plan_edit(self, request: EditRequest) -> EditPlan:
        self.edit_requests.append(request)
        cuts: list[PlannedCut] = []
        per_cut = min(request.max_cut_seconds,
                      request.target_seconds / max(1, len(request.sources) * self.cuts_per_source))
        for k in range(self.cuts_per_source):
            for s in request.sources:
                start = s.duration * (k + 1) / (self.cuts_per_source + 1) - per_cut / 2
                start = max(0.0, min(start, s.duration - per_cut))
                cuts.append(PlannedCut(source=s.index, start=round(start, 2),
                                       end=round(start + per_cut, 2),
                                       what_happens=f"tramo {k + 1} del video {s.index + 1}"))
        return EditPlan(summary="Montaje de prueba", tags=["accion"],
                        graphic_violence_times=[], cuts=cuts)

    def write_script(self, request: ScriptRequest) -> ScriptPlan:
        self.script_requests.append(request)
        lines = []
        texts = ["¿Viste lo que acaba de pasar acá?", "Mira cómo arranca todo esto.",
                 "Y ahora viene lo mejor.", "Nadie esperaba este final.",
                 "¿Tú qué habrías hecho?"]
        for i, c in enumerate(request.cuts):
            text = texts[min(i, len(texts) - 1)] if i < len(request.cuts) - 1 else texts[-1]
            lines.append(PlannedLine(start=c.clip_start + 0.2,
                                     end=min(c.clip_end, c.clip_start + 2.6),
                                     text=text, emotion="emocionado"))
        return ScriptPlan(lines=lines, title="El final más loco de GTA",
                          description="Un montaje con lo mejor de la partida.",
                          hashtags=["gta6", "gaming", "shorts"])


def build_director(settings: Settings) -> Director | None:
    """Claude si hay clave (o un perfil de `ant auth login`); si no, None."""
    if not settings.anthropic_api_key:
        import os

        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            return None
    return ClaudeDirector(settings)
