"""Export the FastAPI OpenAPI document to openapi.json."""

import json
from pathlib import Path

from docustruct.main import app

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENAPI_PATH = REPO_ROOT / "openapi.json"


def export_openapi(output_path: Path = OPENAPI_PATH) -> Path:
    """Serialize the application's OpenAPI schema with deterministic formatting."""
    schema = app.openapi()
    output_path.write_text(json.dumps(schema, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return output_path


if __name__ == "__main__":
    export_openapi()
