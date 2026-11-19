# Plan por fases: App de Shorts de GTA 6

Basado en `contexto_proyecto_gta6_shorts.md`. Sin código: esto es la arquitectura, el modelo de datos, los endpoints y lo que tienes que crear tú. Nada se construye hasta que lo apruebes.

---

## 1. Arquitectura

```
 iPhone (PWA / Atajo iOS)        PC (navegador)
            \                     /
             v                   v
     ┌──────────────────────────────────┐
     │  Web: Next.js 15 + TS + Tailwind │  (Vercel)
     │  shadcn/ui, Framer Motion, PWA   │
     │  Route handlers /api/*           │  ← auth, CRUD, OAuth YouTube, push, atajo
     └───────┬───────────────┬──────────┘
             │ HTTP interno  │ Supabase JS (lectura + Realtime)
             v               v
     ┌───────────────┐   ┌─────────────────────────────┐
     │ Engine API    │   │ Supabase                    │
     │ FastAPI (Py)  │──>│ Postgres · Storage · Auth   │
     │ encola tareas │   │ Realtime (progreso en vivo) │
     └──────┬────────┘   └─────────────────────────────┘
            │ Redis (RQ)          ^
            v                     │ estado, archivos
     ┌───────────────────────────────────────────┐
     │ Worker Python (Railway / Fly.io)          │
     │ ffmpeg · faster-whisper · PySceneDetect   │
     │ Claude · ElevenLabs · OpenRouter/Ollama   │
     │ router de modelos · YouTube upload · push │
     └───────────────────────────────────────────┘
```

**Decisiones clave**

- **Next.js para todo lo que es "app"** (sesión, pantallas, CRUD, OAuth, push, atajo) y **Python para todo lo pesado** (video, audio, IA). Así el front se despliega gratis en Vercel y el worker vive donde haya CPU y disco.
- **Cola: Redis + RQ.** RQ es más simple que Celery y basta para 2-3 shorts al día. Como RQ serializa en Python, Next.js no encola directo: llama a un pequeño **Engine API (FastAPI)** con un token interno, y este encola. Engine API y worker son el mismo código Python, dos procesos.
- **Progreso en vivo:** el worker escribe en la tabla `jobs`; la pantalla "Procesando" se suscribe con Supabase Realtime. Sin polling.
- **Pipeline por etapas reanudables:** `ingest → analyze → select → script → voice → render → notify`. Cada etapa guarda su resultado; un cambio por prompt ("más corto") solo repite las etapas necesarias, no todo.
- **Almacenamiento con adaptador** (`STORAGE_DRIVER=local|supabase`): en local se usan carpetas, en producción Supabase Storage. Igual para la IA: si falta una clave, ese proveedor se marca como no disponible y el router salta al siguiente.
- **Subidas grandes:** el navegador sube directo a Supabase Storage con subida reanudable (TUS) y URL firmada; el video nunca pasa por Vercel (límite de 4,5 MB por petición).

---

## 2. Estructura de carpetas (monorepo)

```
gta6-shorts/
├── apps/
│   ├── web/                      # Next.js (fases 3, 4, 6)
│   │   ├── app/
│   │   │   ├── (app)/            # pantallas con sesión
│   │   │   │   ├── page.tsx              # Inicio
│   │   │   │   ├── crear/  procesando/[id]/  preview/[id]/  publicar/[id]/
│   │   │   │   ├── biblioteca/  creadores/  voces/  ajustes/
│   │   │   ├── login/
│   │   │   └── api/              # route handlers (ver §4)
│   │   ├── components/ (ui/ = shadcn, shorts/, voces/, layout/)
│   │   ├── lib/ (supabase/, engine-client.ts, youtube.ts, push.ts, crypto.ts)
│   │   ├── public/ (manifest.webmanifest, icons/, splash/, sw.js)
│   │   └── .env.example
│   └── worker/                   # Python (fases 1, 2, 5, 6)
│       ├── shorts_worker/
│       │   ├── api.py            # Engine API (FastAPI)
│       │   ├── queue.py          # RQ: encolar y definir etapas
│       │   ├── pipeline/         # ingest, analyze, select, script, voice, render, notify
│       │   ├── media/            # ffmpeg, scenes, peaks, crop 9:16, subtitulos_ass, mezcla
│       │   ├── ai/               # claude, elevenlabs, openrouter, ollama, whisper
│       │   ├── router/           # router de modelos, capacidades, fallback, registro
│       │   ├── publish/          # youtube upload/programación
│       │   ├── storage.py  db.py  config.py  errors.py
│       │   └── cli.py            # procesar un video desde la terminal (pruebas)
│       ├── tests/  (con video de prueba generado por ffmpeg)
│       ├── pyproject.toml  Dockerfile  .env.example
├── packages/shared/              # tipos TS generados del esquema + JSON Schemas compartidos
├── supabase/
│   ├── migrations/               # SQL versionado (tablas, RLS, buckets, seeds)
│   └── seed.sql                  # tabla de capacidades inicial, música de ejemplo
├── docker-compose.yml            # Redis + worker + engine para desarrollo local
├── docs/ (PLAN.md, ATAJO_IOS.md, DEPLOY.md)
└── README.md                     # en español (al final)
```

---

## 3. Modelo de datos (Postgres / Supabase)

Todas las tablas con `user_id` tienen RLS: cada usuario solo ve lo suyo. El worker usa la service role.

| Tabla | Campos principales | Para qué |
|---|---|---|
| `profiles` | id (=auth.users), nombre, `mode` (rapido/calidad), `allow_uncensored`, zona horaria | Ajustes del usuario |
| `user_api_keys` | user_id, proveedor, clave cifrada (AES-GCM), últimos 4 | Claves propias desde Ajustes (si no hay, se usa la del .env) |
| `channels` | user_id, nombre, youtube_channel_id, voz por defecto, estilo | Varios canales por usuario |
| `creators` | user_id, nombre, handle, plataforma, url, plantilla de crédito | Crédito automático en la descripción |
| `voices` | user_id, channel_id, nombre, proveedor, provider_voice_id, muestra, tono por defecto, tipo (clon/stock) | Presets de voz por canal |
| `media_assets` | user_id, tipo (fuente/muestra_voz/grabación/música/render/miniatura), ruta, duración, ancho, alto, metadatos | Todo archivo en Storage |
| `music_tracks` | título, autor, licencia, ánimo, bpm, asset | Biblioteca de música libre de derechos |
| `shorts` | user_id, channel_id, creator_id, fuente, prompt, estado, inicio/fin del fragmento, guion (JSON), voz, música, render actual, título, descripción, hashtags, versión | El Short |
| `short_versions` | short_id, n.º versión, prompt de cambio, guion, render, etapas repetidas | Historial de cambios por prompt |
| `analyses` | asset_id, transcripción por palabra, escenas, picos de volumen, fotogramas clave, etiquetas de visión (violencia, acción) | Resultado del análisis, reutilizable |
| `jobs` | short_id, etapa, estado, progreso 0-100, mensaje, error, intentos, timestamps | Cola visible + Realtime |
| `model_capabilities` | tarea, proveedor, modelo, prioridad, modo (rápido/calidad/ambos), visión, sin_filtro, idiomas, costo por unidad, params (JSON), activo | Tabla editable del router |
| `router_decisions` | short_id, tarea, modelo elegido, prompt mejorado, params, motivo, costo estimado/real, latencia, éxito, fallback desde, aprobado por el usuario | Registro para mejorar la elección |
| `youtube_accounts` | user_id, channel_id, refresh token cifrado, scopes | OAuth |
| `publications` | short_id, plataforma, video_id, privacidad, `publish_at`, estado, error | Publicaciones y programación |
| `push_subscriptions` | user_id, endpoint, p256dh, auth, dispositivo | Push web |
| `api_tokens` | user_id, nombre, hash del token, último uso | Token personal del Atajo de iOS |

Buckets de Storage: `sources`, `voices`, `renders`, `music`, `thumbnails` (privados, con URL firmada).

Formato del guion (JSON): lista de frases con `inicio`, `fin`, `texto`, `emocion`, `zoom` (opcional) y `pausa`. Es lo que se edita en la vista previa y lo que usan TTS, subtítulos y zooms.

---

## 4. Endpoints

**Web (Next.js, `/api`, sesión de Supabase)**

| Método y ruta | Qué hace |
|---|---|
| `POST /api/uploads/sign` | URL firmada para subida reanudable a Storage |
| `POST /api/shorts` | Crea el Short (fuente, prompt, voz, creador, canal) y lanza el pipeline |
| `GET /api/shorts` · `GET /api/shorts/:id` · `DELETE /api/shorts/:id` | Biblioteca y detalle |
| `POST /api/shorts/:id/revise` | Cambio por prompt o acción rápida (`otro_tono`, `mas_corto`, `regenerar_voz`) → nueva versión |
| `PATCH /api/shorts/:id/script` | Guarda el guion editado a mano y re-renderiza |
| `POST /api/shorts/:id/metadata` | Genera título, descripción (con crédito) y hashtags |
| `POST /api/shorts/:id/publish` | Publica ya o programa (`publish_at`, privacidad) |
| `GET/POST /api/voices` · `DELETE /api/voices/:id` | Lista / crea clon desde muestra |
| `POST /api/voices/:id/preview` | Frase de prueba con esa voz y tono |
| `POST /api/recordings` | Sube grabación en vivo por frase → limpiar/normalizar o transformar (speech-to-speech) |
| `GET/POST/PATCH/DELETE /api/creators` | Registro de creadores |
| `GET/POST/DELETE /api/music` | Biblioteca de música |
| `GET/PUT /api/settings` · `PUT /api/settings/keys` | Modo, sin filtro, claves propias |
| `GET/PUT /api/router/capabilities` · `GET /api/router/decisions` · `POST /api/router/test` | Editar tabla, ver registro, probar una decisión |
| `GET /api/youtube/connect` · `GET /api/youtube/callback` · `DELETE /api/youtube` | OAuth de YouTube |
| `POST/DELETE /api/push/subscribe` | Suscripción push |
| `GET/POST/DELETE /api/tokens` | Tokens personales para el Atajo |
| `POST /api/shortcut/upload` | **Atajo de iOS:** `Authorization: Bearer <token>`, multipart con video + prompt → crea el Short |

**Engine API (FastAPI, interno, `X-Internal-Token`)**

| Método y ruta | Qué hace |
|---|---|
| `POST /jobs/pipeline` | Encola el pipeline completo o desde una etapa |
| `POST /jobs/voice-clone` · `/jobs/voice-preview` · `/jobs/recording` | Tareas de voz |
| `POST /jobs/metadata` · `/jobs/publish` | IA de publicación y subida a YouTube |
| `POST /router/route` | Decisión del router (para probar desde Ajustes) |
| `GET /health` | Estado de Redis, ffmpeg, modelos y claves disponibles |

Para no chocar con el límite de 4,5 MB de Vercel, `/api/shortcut/upload` recibe el prompt y devuelve una URL firmada y el atajo hace un segundo `PUT` directo a Storage; los pasos del atajo (fase 4) lo reflejan.

---

## 5. Fases

Cada fase termina con: código ejecutado, pruebas pasando, errores corregidos, commit(s) y un resumen corto de cómo probarla. No paso a la siguiente sin tu OK.

### Fase 1: Núcleo de video (Opus 5.5)
- Monorepo, migraciones base de Supabase, `docker-compose` con Redis.
- Worker: Engine API + RQ, adaptador de almacenamiento, tabla `jobs` con progreso.
- `ingest`: ffprobe, normaliza a 30 fps, proxy liviano para análisis.
- `analyze`: faster-whisper con marcas por palabra; PySceneDetect (ContentDetector); picos de volumen (RMS/loudness por ventana con ffmpeg `ebur128`); fotogramas clave por escena.
- `select` (sin LLM en esta fase): puntúa ventanas de 20-50 s por densidad de cortes, picos y habla, y ajusta los bordes a cortes de escena.
- `render`: 9:16 (recorte centrado con fondo desenfocado cuando el sujeto no cabe), zooms suaves en picos, subtítulos animados palabra por palabra en ASS (karaoke, resaltado neón) quemados con libass, loudnorm a -14 LUFS, H.264 1080x1920.
- Pruebas automáticas con un video sintético + CLI `procesar video.mp4`.
- **Cómo lo probarás:** `docker compose up` y un comando de CLI, o `curl` al Engine API, y ver el MP4 resultante.

### Fase 2: IA (Opus 5.5)
- Visión: Claude revisa los fotogramas clave y etiqueta acción, humor y **violencia gráfica**; la selección evita violencia en los primeros 7 s.
- `select` pasa a LLM: elige el fragmento con transcripción + escenas + etiquetas.
- `script`: guion sincronizado con la pantalla (gancho 0-2 s → contenido → cierre), estilo variado por plantillas rotativas y memoria de los últimos guiones del canal para no repetir.
- Voz: clon instantáneo ElevenLabs desde muestra de 10-30 s; TTS con tono y emoción (ajustes de estabilidad/estilo + etiquetas de emoción del modelo v3); Voice Isolator y Voice Changer para grabaciones; alternativa ffmpeg `afftdn` + `loudnorm` sin clave.
- Whisper re-alinea la voz generada para subtítulos exactos.
- Mezcla: audio del juego con ducking (`sidechaincompress`) bajo la voz, opción de silenciar el juego por completo (la radio del juego no se puede separar con fiabilidad; ver Riesgos), música de la biblioteca con fade.
- Cambios por prompt: el LLM traduce "más rápido / otro tono" a qué etapas repetir.

### Fase 3: Interfaz completa (Sonnet 5.5)
Todas las pantallas de UX/UI: Inicio, Crear, Procesando, Vista previa, Publicar, Biblioteca, Creadores, Voces, Ajustes. Mobile-first, oscuro neón rosa/cian, navegación inferior en móvil y barra lateral en PC, máx. 3 toques por Short, contraste AA y botones de 44 px. Grabación en vivo con MediaRecorder y teleprompter sobre el video en silencio, regrabando por frase. Login con enlace mágico.

### Fase 4: iPhone (Sonnet 5.5)
PWA instalable (manifest, iconos 180x180, splash screens, aviso "Agregar a inicio" solo en iOS Safari), service worker, push web "Tu Short está listo" (VAPID), tokens personales, endpoint del atajo y `docs/ATAJO_IOS.md` con los pasos para crear el Atajo.

### Fase 5: Router de modelos (Opus 5.5)
Haiku 5.5 devuelve `{tarea, modelo, prompt_mejorado, parametros, motivo, costo_estimado}` validado con esquema. Reglas fijas primero (desde `model_capabilities`), Haiku solo reescribe el prompt y afina parámetros. Modo rápido/calidad, "sin filtro" solo si está activado en Ajustes, fallback por prioridad con reintentos, registro en `router_decisions` (incluye si aceptaste o regeneraste el resultado). La fase 2 usa llamadas directas a cada proveedor; aquí se reemplazan por el router.

### Fase 6: Publicación (Sonnet 5.5)
Título, descripción (con crédito del creador) y hashtags con Haiku, evitando términos que afecten anuncios. OAuth de Google, subida resumible con YouTube Data API v3, programación con `publishAt`, miniatura opcional, estado en `publications`.

### Fase 7: Deploy (Sonnet 5.5)
`docs/DEPLOY.md` paso a paso: Supabase (proyecto, migraciones, buckets), Railway o Fly.io (worker + Engine + Redis, Dockerfile), Vercel (web, variables), dominio y redirección OAuth. Luego el README final en español.

---

## 6. Cuentas y claves que tienes que crear

| Servicio | Qué crear | Variables | Cuándo hace falta |
|---|---|---|---|
| **GitHub** | Un repo vacío, por ejemplo `gta6-shorts` | — | Ya, para subir los commits |
| **Supabase** | Proyecto (plan gratis sirve para empezar) | `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `DATABASE_URL` | Fase 3 (las fases 1-2 corren en local sin él) |
| **Anthropic** | Clave de API en console.anthropic.com con saldo | `ANTHROPIC_API_KEY` | Fase 2 |
| **ElevenLabs** | Plan Starter o superior (el clon instantáneo no está en el gratis) | `ELEVENLABS_API_KEY` | Fase 2 |
| **OpenRouter** (opcional) | Clave para modelos abiertos "sin filtro" | `OPENROUTER_API_KEY` | Fase 5 |
| **Ollama** (opcional) | Instalado en tu PC si quieres modelos locales | `OLLAMA_BASE_URL` | Fase 5 |
| **Google Cloud** | Proyecto, activar YouTube Data API v3, pantalla de consentimiento OAuth, cliente OAuth "Aplicación web" | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` | Fase 6 |
| **Vercel** | Cuenta conectada a GitHub | — | Fase 7 |
| **Railway o Fly.io** | Cuenta (el worker necesita ~2 GB de RAM para Whisper) | — | Fase 7 |
| **Redis** | Incluido en Railway, o Upstash | `REDIS_URL` | Fase 7 (en local va en Docker) |

Generadas por la app, sin cuenta: claves VAPID para push, `APP_ENCRYPTION_KEY`, `ENGINE_INTERNAL_TOKEN`. Todo irá en `.env.example` documentado.

---

## 7. Riesgos y avisos

- **YouTube y apps sin verificar:** los videos subidos por un proyecto de Google no auditado quedan **bloqueados como privados**. Para publicar o programar en público hay que pasar la auditoría de la YouTube API (formulario de Google, tarda días o semanas). Conviene pedirla pronto. Cuota por defecto: 10.000 unidades/día y cada subida cuesta 1.600, o sea unas 6 subidas al día, suficiente para 2-3.
- **Radio del juego:** no hay forma fiable de separar la radio del resto del audio del juego sin modelos pesados de separación. El plan es bajar el juego con ducking o silenciarlo entero y usar solo tu música; si quieres, después se puede probar separación con Demucs.
- **Clon de voz:** solo con voces propias o con permiso explícito (lo exige ElevenLabs).
- **Material de terceros:** el crédito automático no sustituye el permiso del creador; la app guarda de quién es cada clip.
- **Costo por Short (estimado):** Claude con visión + guion ≈ 0,02-0,08 USD; ElevenLabs ≈ 500-900 caracteres por Short.
