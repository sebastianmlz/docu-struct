# DocuStruct

A FastAPI service that reads PDFs of 1 to 10 pages and returns their content as JSON.
Each page is turned into an image, a multimodal model (Gemini or OpenAI) extracts its blocks, and Python code joins the tables split across pages.

## Commands

Python 3.12 and [uv](https://docs.astral.sh/uv/). Run them from the repository root.

| Command | What it does |
| --- | --- |
| `uv sync` | Creates `.venv` and installs the service and the development tools |
| `uv run poe dev` | Runs the service at http://localhost:8000 with reload |
| `uv run poe test` | Runs the tests. Add `--cov` for coverage |
| `uv run poe lint` | Lints `src` and `tests`, including the security rules |
| `uv run poe fmt` | Formats `src` and `tests` and applies the safe lint fixes |
| `uv run poe types` | Checks the types of `src` and `tests` with mypy |
| `uv run poe check` | Lints, checks the format and the types, and tests |

A change is done when `uv run poe check` passes.

Add a dependency with `uv add` (`uv add --dev` for a development tool) and commit `uv.lock`.

## Layout

```text
src/docustruct/
  main.py     application, middleware and metrics endpoints
  api/        endpoints
  services/   PDF to images, extraction with the model and table joining
  schemas/    Pydantic models
  core/       configuration, cache, logs, metrics and security
  utils/      image helpers
  web/        web interface
tests/        pytest
scripts/      generators for sample PDFs
docs/         Git workflow
```

## Conventions

- Everything in the repository is in English. When you touch a file, translate its Spanish docstrings, comments and messages.
- Exceptions, because clients or the model depend on that text: the API messages (issue #19 changes them), the model prompt and schema descriptions, and the `[DATO_CENSURADO]` marker.
- Settings come only from `src/docustruct/core/config.py`. Do not read environment variables anywhere else.
- Services raise domain exceptions. The API layer turns them into HTTP errors.
- Lines are up to 120 characters. Ruff is configured in `pyproject.toml`.

## Rules for changing the code

- Process PDFs and page images in memory. Never write them to disk.
- Document content is untrusted and may be personal data. Never log it, including in exception messages. Never commit real documents; use synthetic ones.
- Table joining is deterministic code that does not call the model (`src/docustruct/services/table_joiner.py`). It must never lose or move a value in silence.
- Tests never call real model APIs. Mock `VisionExtractorService.aextract_page` or pass `llm_instance`. The settings load `.env`, so a call that is not mocked can use a real key.
- A bug fix comes with a test that fails without it. Do not weaken, skip or delete a test to make it pass.
- Never commit `.env` or API keys. `.env.example` lists the common variables.

Issues, branches, commits, pull requests and releases: [docs/git.md](docs/git.md).

## Agent sessions

- Start every implementer and evaluator in a fresh session without inherited conversation history.
- Give each agent only the issue, its task, relevant files, decisions, acceptance criteria and technical context it needs.
- For every retry after review, start another fresh implementer session and include only the specific review findings.
- Do not use follow-up tasks to carry accumulated conversation history into an agent's next attempt.
