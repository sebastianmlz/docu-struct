# DocuStruct

Servicio que lee PDFs de 1 a 10 páginas y devuelve su contenido en JSON: tablas, documentos de identidad, firmas y sellos, encabezados y párrafos, en el orden en que aparecen en la página.

Lo hice pensando en documentos escaneados que mezclan de todo, por ejemplo una resolución con una tabla que sigue en la página siguiente, la fotocopia de un carnet en medio y una firma con sello al final.

## Cómo funciona

1. El PDF se convierte en una imagen por página, a 150 DPI, con `pypdfium2`. Todo se hace en memoria, sin escribir archivos en disco.
2. Cada página se manda a un modelo multimodal (Gemini u OpenAI) a través de LangChain. El modelo devuelve los bloques de la página y la respuesta se valida con modelos de Pydantic. Si la API falla por algo temporal, se reintenta hasta 4 veces.
3. Después, un paso en Python sin LLM une las tablas que quedaron cortadas entre páginas:
   - Si la parte de abajo tiene los mismos encabezados, o no tiene encabezados pero sí la misma cantidad de columnas, sus filas se agregan a la tabla original.
   - Si la tabla era muy ancha y las columnas que faltaban aparecen aparte, se agregan como columnas nuevas.
   - Si la continuación repite el encabezado como primera fila, esa fila se descarta.

Lo que no se puede leer porque está tachado o tapado se marca como `[DATO_CENSURADO]`, sin mover las demás celdas de la fila.

Si subes el mismo PDF dos veces, la segunda respuesta sale de una caché en memoria y no vuelve a llamar al modelo.

## Stack

Python, FastAPI, LangChain, Pydantic, pypdfium2, Docker y GitHub Actions.

## Cómo correrlo

Necesitas Python 3.10 o superior (o Docker) y una clave de Gemini (Google AI Studio) o de OpenAI.

Crea un archivo `.env` en la raíz. Con Gemini basta con esto:

```env
GEMINI_API_KEY=tu_clave
```

Por defecto usa `gemini-3.8-flash`. Para cambiar de modelo usa `OPENAI_MODEL`, que se llama así aunque el modelo sea de Gemini; el proveedor se elige según el nombre del modelo. Para usar OpenAI, pon `OPENAI_API_KEY` y un modelo `gpt-...`. Con `OPENAI_BASE_URL` también puedes apuntar a un servidor compatible con OpenAI, como Ollama o vLLM.

Los límites (tamaño del archivo, páginas, DPI, peticiones por minuto, caché, etc.) también se cambian con variables de entorno. Están todas en `src/core/config.py`.

En local:

```bash
python -m venv venv
source venv/bin/activate        # en Windows: .\venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn src.main:app --reload
```

Con Docker:

```bash
docker compose up -d --build
```

Después abre http://localhost:8000 para usar la interfaz web, o http://localhost:8000/docs para probar la API.

## API

| Método | Ruta | Qué hace |
| --- | --- | --- |
| POST | `/api/v1/documents/process` | Recibe el PDF en el campo `file` y devuelve el JSON |
| GET | `/api/v1/health` | Estado del servicio y modelo configurado |
| GET | `/metrics` | Métricas en formato Prometheus |
| GET | `/api/v1/telemetry` | Las mismas métricas, en JSON |

Ejemplo:

```bash
curl -F "file=@documento.pdf" http://localhost:8000/api/v1/documents/process
```

Dentro de `data`, la respuesta trae:

- `unified_tables`: las tablas ya unidas.
- `extracted_credentials`: los documentos de identidad encontrados, sin repetir.
- `extracted_signatures`: las firmas y sellos.
- `global_metadata`: título, fecha, folio y entidad del documento.
- `pages`: los bloques de cada página, en orden de lectura.

Aparte, `metrics` dice cuántas páginas se procesaron, cuánto tardó y qué modelo se usó.

## Límites y seguridad

Como el servicio recibe archivos de cualquiera:

- Revisa que el archivo sea un PDF de verdad por sus primeros bytes, no solo por la extensión.
- Rechaza páginas con dimensiones exageradas.
- Limita las peticiones por IP, cuántos documentos se procesan a la vez y el tiempo máximo por documento (600 segundos por defecto).

La imagen de Docker corre con un usuario sin privilegios de root.

## Tests y CI

Hay 87 tests con pytest.

```bash
pytest --cov=src
ruff check src/ tests/
bandit -r src/ -ll
```

En cada push o pull request a `main`, GitHub Actions corre Ruff, Bandit y los tests en Python 3.10 y 3.11. Además, levanta la imagen de Docker y comprueba que `/api/v1/health` responda.

Al crear un tag `v*.*.*`, otro workflow construye la imagen, la escanea con Trivy y la publica en GitHub Container Registry.

## Estructura

```text
src/
  api/        endpoints
  services/   PDF a imágenes, extracción con el LLM y unión de tablas
  schemas/    modelos de Pydantic
  core/       configuración, caché, logs, métricas y seguridad
  web/        interfaz web
tests/
docs/         manual técnico (.docx)
```

## Licencia

© 2026 Sebastián Méndez López. Todos los derechos reservados.
