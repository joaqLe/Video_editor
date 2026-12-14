# Fase 2: edición y narración con IA

Le pasas uno o varios videos y sale un Short 9:16 listo para subir: la IA mira el material, elige los mejores momentos, hace los cortes, escribe una narración que explica lo que pasa, la graba con una voz muy natural y la subtitula palabra por palabra. Si mezclas clips de otros creadores, cada uno lleva su crédito en pantalla y en la descripción.

## Qué hace

1. **Ingest y análisis** de cada video (igual que la fase 1): transcripción, cortes de escena, picos de volumen y fotogramas.
2. **Montaje con IA (`select`):** Claude (Opus 5.5, con visión) ve ~48 fotogramas repartidos por todo el material, con su minuto exacto, más la transcripción y los picos. Devuelve los cortes en el orden en que se verán: gancho en los primeros 2 s, mini historia, sin partes muertas y sin violencia gráfica en los primeros 7 s. Con varios videos usa tramos cortos de cada uno (8 s como máximo por defecto).
   - Todo lo que devuelve se valida: tiempos que existen, cortes que no parten palabras, largo total entre 20 y 50 s, sin tramos repetidos. Si algo no sirve, se usa la selección automática de la fase 1.
3. **Guion (`script`):** Claude ve fotogramas más seguidos de los cortes elegidos y escribe la narración frase por frase, anclada al segundo exacto en que debe sonar, con un máximo de ~2,6 palabras por segundo. El estilo rota entre cuatro (documental, amigo en el sillón, relator, explicador) para que no suenen todos igual. También propone título, descripción y hashtags.
4. **Voz (`voice`):**
   - **ElevenLabs** (la más natural): modelo `eleven_v4`, con la emoción de cada frase y el texto de la frase anterior y la siguiente para que la entonación siga. Devuelve el tiempo de cada letra, así que los subtítulos siguen la voz exacta. Si tu plan no tiene `eleven_v4`, pasa solo a `eleven_multilingual_v2`.
   - **Edge TTS** (gratis, sin cuenta): voces neuronales de Microsoft, como `es-MX-JorgeNeural`. Es la alternativa si no hay clave de ElevenLabs o si ElevenLabs falla. Ojo: usa un servicio no oficial de Microsoft que puede dejar de funcionar sin aviso, y su uso comercial no está claro; para un canal monetizado conviene ElevenLabs.
   - Si la voz no entra en el Short, junta las frases, la acelera hasta 1,25x sin cambiar el tono y, como último recurso, quita la última frase.
5. **Render:** une los cortes (cada uno con su encuadre: horizontal con fondo desenfocado, vertical a pantalla completa), subtítulos de la narración, rótulo "Clip: @creador" arriba durante cada clip ajeno, y mezcla el audio: el juego baja 14 dB mientras habla la voz y vuelve a subir despacio. Todo queda en -14 LUFS.
6. **Descripción:** junto al MP4 se guarda un `.txt` con el título, la descripción, el bloque "Clips originales de:" con cada creador y su enlace, y los hashtags.

## Claves que tienes que crear

| Servicio | Qué crear | Variable | ¿Obligatoria? |
|---|---|---|---|
| Anthropic | Clave de API en [platform.claude.com](https://platform.claude.com) → Settings → API keys, con saldo cargado | `ANTHROPIC_API_KEY` | Sí, para los cortes con IA y la narración |
| ElevenLabs | Cuenta y clave en elevenlabs.io → Developers → API Keys. El plan gratis sirve para probar; para subir videos a un canal con voces de ElevenLabs necesitas un plan pago (Starter o superior), que además incluye la licencia comercial | `ELEVENLABS_API_KEY` y, si quieres otra voz, `ELEVENLABS_VOICE_ID` | No: sin ella se usa Edge TTS (gratis) |

Costo aproximado por Short: Claude ≈ 0,05-0,15 USD (dos llamadas con imágenes); ElevenLabs ≈ 400-700 caracteres.

## Cómo probarlo

```bash
copy apps\worker\.env.example apps\worker\.env     # pon ANTHROPIC_API_KEY y, si tienes, ELEVENLABS_API_KEY
docker compose build
```

**Un video tuyo:**

```bash
docker compose run --rm -v "%cd%:/videos" worker shorts-worker procesar /videos/mi_partida.mp4
```

**Varios clips mezclados, con crédito** (en el mismo orden que los videos; `propio` si es tuyo):

```bash
docker compose run --rm -v "%cd%:/videos" worker shorts-worker procesar ^
  /videos/clip1.mp4 /videos/clip2.mp4 /videos/mio.mp4 ^
  --creador "@CreadorUno" --enlace "https://youtube.com/@CreadorUno" ^
  --creador "@CreadorDos" --enlace "https://youtube.com/@CreadorDos" ^
  --creador propio --plataforma YouTube ^
  --prompt "tono gracioso, explica por qué la jugada es increíble" ^
  --salida /videos/montaje.mp4
```

Sale `montaje.mp4` y `montaje.txt` (título y descripción con créditos para pegar en YouTube). En Mac/Linux cambia `%cd%` por `$PWD` y `^` por `\`.

**Con una lista** (más cómodo si son muchos clips), `clips.json`:

```json
[
  {"archivo": "clip1.mp4", "creador": "@CreadorUno", "enlace": "https://youtube.com/@CreadorUno", "plataforma": "YouTube"},
  {"archivo": "clip2.mp4", "creador": "@CreadorDos", "enlace": "https://www.tiktok.com/@creadordos", "plataforma": "TikTok"},
  {"archivo": "mio.mp4", "creador": "propio"}
]
```

```bash
shorts-worker procesar --lista /videos/clips.json
```

Otras opciones: una carpeta como entrada (toma todos los videos), `--por-separado` (un Short por video), `--voz <id o nombre>`, `--tts edge`, `--sin-narracion`, `--sin-ia`, `--corte-max 6`, `--sin-rotulos`, `--silenciar-juego`.

**Desde el Engine API** (`POST /jobs/pipeline`):

```json
{
  "sources": [
    {"asset_id": "<id 1>", "creator": "@CreadorUno", "url": "https://youtube.com/@CreadorUno", "platform": "YouTube"},
    {"asset_id": "<id 2>", "own": true}
  ],
  "prompt": "explica la jugada"
}
```

`GET /shorts/{id}` devuelve además `title` y `description` (con los créditos).

## Sobre usar clips de otros creadores

Dar crédito es correcto y la app lo hace sola, pero **el crédito no da permiso** y no evita reclamos de Content ID ni strikes: YouTube detecta coincidencias de audio y video aunque el clip sea corto y esté acreditado. Lo que más ayuda es que el Short sea tuyo de verdad (tu narración, tu edición y tu comentario encima, que es justamente lo que agrega esta fase), usar tramos cortos, bajar o quitar la música con derechos (`--silenciar-juego` si el clip trae música) y, sobre todo, pedir permiso al creador. Lo más seguro es usar tus propias partidas o clips con permiso explícito.

La app no descarga videos de YouTube: descargar videos de otros desde YouTube va contra sus términos. Usa archivos que tengas tú (tus grabaciones, tus subidas desde YouTube Studio → Contenido → Descargar, o clips que el creador te pase).

## Pruebas

`pytest` corre 43 pruebas; 20 son nuevas: API y pipeline completo con varios videos, voz (ElevenLabs y Edge simulados), mezcla con ducking, validación del montaje de la IA y créditos. Claude y las voces se reemplazan por dobles, así que no gastan saldo ni necesitan red.

## Límites conocidos

- La radio del juego no se separa del resto del audio: el juego se atenúa bajo la voz o se silencia entero.
- Todavía no hay música de biblioteca ni memoria de los últimos guiones por canal (el estilo rota, pero no recuerda ganchos anteriores); llegan con la interfaz y el router.
- Los cambios por prompt ("más corto", "otro tono") se hacen repitiendo el pipeline desde `script` o `select` con un prompt nuevo; el LLM que decide qué etapas repetir llega con el router (fase 5).
