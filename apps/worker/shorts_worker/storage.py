"""Adaptador de almacenamiento: carpetas locales o Supabase Storage.

Las claves tienen la forma `<bucket>/<ruta>`, por ejemplo `sources/<user>/<id>.mp4`.
Los buckets son los mismos en ambos modos: sources, renders, work, voices, music, thumbnails.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from .config import Settings
from .errors import NotFoundError, PipelineError, TransientError

BUCKETS = ("sources", "renders", "work", "voices", "music", "thumbnails")


def split_key(key: str) -> tuple[str, str]:
    """Separa `bucket/ruta` y valida que no haya rutas peligrosas."""
    bucket, _, path = key.partition("/")
    if bucket not in BUCKETS or not path:
        raise PipelineError(f"Clave de almacenamiento inválida: {key!r}", code="bad_key")
    if ".." in Path(path).parts or path.startswith("/"):
        raise PipelineError(f"Ruta no permitida: {key!r}", code="bad_key")
    return bucket, path


class Storage(Protocol):
    def put_file(self, local_path: Path, key: str, content_type: str) -> None: ...
    def download(self, key: str, local_path: Path) -> Path: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> None: ...
    def signed_url(self, key: str, expires_in: int = 3600) -> str: ...


class LocalStorage:
    """Guarda todo bajo `root/<bucket>/<ruta>`. Pensado para desarrollo y pruebas."""

    def __init__(self, root: Path, public_base_url: str = "/files") -> None:
        self.root = root.resolve()
        self.public_base_url = public_base_url.rstrip("/")
        for bucket in BUCKETS:
            (self.root / bucket).mkdir(parents=True, exist_ok=True)

    def path_for(self, key: str) -> Path:
        bucket, path = split_key(key)
        full = (self.root / bucket / path).resolve()
        if not full.is_relative_to(self.root):
            raise PipelineError(f"Ruta fuera del almacenamiento: {key!r}", code="bad_key")
        return full

    def put_file(self, local_path: Path, key: str, content_type: str) -> None:
        dest = self.path_for(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if local_path.resolve() != dest:
            shutil.copyfile(local_path, dest)

    def download(self, key: str, local_path: Path) -> Path:
        src = self.path_for(key)
        if not src.exists():
            raise NotFoundError(f"No existe el archivo {key}")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        if src != local_path.resolve():
            shutil.copyfile(src, local_path)
        return local_path

    def exists(self, key: str) -> bool:
        return self.path_for(key).exists()

    def delete(self, key: str) -> None:
        self.path_for(key).unlink(missing_ok=True)

    def signed_url(self, key: str, expires_in: int = 3600) -> str:
        split_key(key)
        return f"{self.public_base_url}/{quote(key)}"


class SupabaseStorage:
    """Cliente mínimo de la API REST de Supabase Storage (con service role)."""

    def __init__(self, url: str, service_key: str, timeout: float = 600.0) -> None:
        if not url or not service_key:
            raise PipelineError(
                "Faltan SUPABASE_URL o SUPABASE_SERVICE_ROLE_KEY para STORAGE_DRIVER=supabase",
                code="config_error",
            )
        self.base = url.rstrip("/") + "/storage/v1"
        self.client = httpx.Client(
            timeout=timeout,
            headers={"Authorization": f"Bearer {service_key}", "apikey": service_key},
        )

    @staticmethod
    def _check(resp: httpx.Response, key: str) -> None:
        missing = resp.status_code == 400 and "not found" in resp.text.lower()
        if resp.status_code == 404 or missing:
            raise NotFoundError(f"No existe el archivo {key}")
        if resp.status_code >= 500:
            raise TransientError(f"Supabase Storage respondió {resp.status_code} para {key}")
        if resp.status_code >= 400:
            raise PipelineError(
                f"Supabase Storage respondió {resp.status_code}: {resp.text[:300]}",
                code="storage_error",
            )

    def put_file(self, local_path: Path, key: str, content_type: str) -> None:
        bucket, path = split_key(key)
        with local_path.open("rb") as fh:
            try:
                resp = self.client.post(
                    f"{self.base}/object/{bucket}/{quote(path)}",
                    content=fh,
                    headers={"Content-Type": content_type, "x-upsert": "true"},
                )
            except httpx.TransportError as exc:
                raise TransientError(f"No se pudo subir {key}: {exc}") from exc
        self._check(resp, key)

    def download(self, key: str, local_path: Path) -> Path:
        bucket, path = split_key(key)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.client.stream("GET", f"{self.base}/object/{bucket}/{quote(path)}") as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self._check(resp, key)
                with local_path.open("wb") as out:
                    for chunk in resp.iter_bytes(1024 * 1024):
                        out.write(chunk)
        except httpx.TransportError as exc:
            raise TransientError(f"No se pudo descargar {key}: {exc}") from exc
        return local_path

    def exists(self, key: str) -> bool:
        bucket, path = split_key(key)
        resp = self.client.head(f"{self.base}/object/{bucket}/{quote(path)}")
        return resp.status_code == 200

    def delete(self, key: str) -> None:
        bucket, path = split_key(key)
        resp = self.client.request(
            "DELETE", f"{self.base}/object/{bucket}", json={"prefixes": [path]}
        )
        self._check(resp, key)

    def signed_url(self, key: str, expires_in: int = 3600) -> str:
        bucket, path = split_key(key)
        resp = self.client.post(
            f"{self.base}/object/sign/{bucket}/{quote(path)}", json={"expiresIn": expires_in}
        )
        self._check(resp, key)
        signed = resp.json().get("signedURL") or resp.json().get("signedUrl")
        if not signed:
            raise PipelineError("Supabase no devolvió una URL firmada", code="storage_error")
        return self.base + str(signed)


def build_storage(settings: Settings) -> Storage:
    if settings.storage_driver == "supabase":
        return SupabaseStorage(settings.supabase_url, settings.supabase_service_role_key)
    return LocalStorage(settings.local_storage_dir)
