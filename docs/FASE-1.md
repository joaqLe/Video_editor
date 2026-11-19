# Fase 1: núcleo de video

Convierte un video largo en un Short 9:16 de 20-50 s con subtítulos animados palabra por palabra, sin ninguna clave externa.

## Qué hace

1. **Ingest:** lee el video (ffprobe), respeta la rotación de los videos de iPhone, crea un proxy liviano y extrae el audio a 16 kHz.
2. **Análisis:** faster-whisper transcribe con marcas por palabra; PySceneDetect detecta los cortes; la energía del audio marca los picos (explosiones, gritos); se guarda un fotograma clave por escena (los usará la IA con visión en la fase 2).
3. **Selección:** puntúa ventanas de 20-50 s por acción, picos, ritmo de cortes, habla y fuerza de los primeros 2 s (gancho). Ajusta los bordes a cortes de escena o pausas y nunca corta una palabra a la mitad.
4. **Render:** 1080x1920 a 30 fps con fondo desenfocado y primer plano ampliado, zooms suaves en los picos, subtítulos neón (palabra activa en cian con "pop") y audio normalizado a -14 LUFS en dos pasadas.

Todo pasa por una cola (Redis + RQ) y el progreso queda en la tabla `jobs`. Cada etapa se puede repetir sola: cambiar el encuadre solo vuelve a renderizar, sin transcribir de nuevo.

## Cómo probarlo (Windows, con Docker Desktop)

```bash
git clone https://github.com/joaqLe/video_editor
cd video_editor
copy apps\worker\.env.example apps\worker\.env     # en Mac/Linux: cp
docker compose up --build
```

El primer build tarda unos minutos porque descarga el modelo `small` de Whisper.

**Opción A, desde el navegador:** abre http://localhost:8000/docs. En cada ruta escribe el token en el campo `x-internal-token` (es el valor de `ENGINE_INTERNAL_TOKEN` en tu `.env`).
1. `POST /uploads`: sube tu video. Copia el `id` de la respuesta.
2. `POST /jobs/pipeline` con `{"source_asset_id": "<id>"}`. Copia el `short_id`.
3. `GET /shorts/{short_id}`: repite hasta que `status` sea `ready`. Abre `http://localhost:8000<render_url>?token=<tu token>` para ver el Short.
4. Para otro encuadre sin volver a analizar: `POST /jobs/pipeline` con `{"short_id": "<id>", "from_stage": "render", "options": {"render": {"framing": "crop"}}}`.

**Opción B, un solo comando** (pon tu video en la carpeta actual):

```bash
docker compose run --rm -v "%cd%:/videos" worker shorts-worker procesar /videos/mi_partida.mp4 --salida /videos/mi_short.mp4
```

En Mac/Linux cambia `%cd%` por `$PWD`. Opciones útiles: `--encuadre crop|blur|blur_zoom`, `--duracion 30`, `--inicio 75 --duracion 30` (fragmento a mano), `--idioma es`, `--silenciar-juego`, `--estilo clean`.

## Sin Docker (Python 3.11+, ffmpeg, Redis y Postgres instalados)

```bash
cd apps/worker
python -m venv .venv && .venv\Scripts\activate      # Mac/Linux: source .venv/bin/activate
pip install -e ".[dev]"
shorts-worker procesar C:\ruta\mi_partida.mp4       # la CLI no necesita Redis ni Postgres
pytest                                               # 23 pruebas con videos sintéticos
```

Para la prueba contra Postgres: aplica `supabase/local/00_auth_shim.sql`, la migración y `supabase/local/99_dev_user.sql`, y ejecuta `TEST_DATABASE_URL=postgresql://... pytest tests/test_postgres.py`.

## Límites conocidos

- La selección es heurística: no entiende *qué* pasa en la escena. En la fase 2 la reemplaza el LLM con visión (la heurística queda de respaldo).
- No se separa la radio del juego del resto del audio; `--silenciar-juego` deja solo silencio (la música llega en la fase 2).
- Los zooms usan `zoompan`, que puede verse levemente escalonado en tomas muy detalladas.
