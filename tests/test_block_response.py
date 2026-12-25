from unittest.mock import patch

from fastapi.testclient import TestClient

from docustruct.core.cache import document_cache
from docustruct.core.config import settings
from docustruct.main import app
from docustruct.schemas.document import PageExtraction
from docustruct.services.vision_extractor import VisionExtractorService
from tests.test_api import create_synthetic_pdf


def test_fresh_and_cached_blocks_omit_confidence() -> None:
    page = PageExtraction.model_validate(
        {"page_number": 1, "blocks": [{"reading_order_index": 1, "block_type": "footer_note", "confidence": 0.7}]}
    )
    files = {"file": ("sample.pdf", create_synthetic_pdf(), "application/pdf")}
    client = TestClient(app)
    with (
        patch.object(settings, "RATE_LIMIT_PROCESS_PER_MINUTE", 2),
        patch.object(document_cache, "enabled", True),
        patch.object(VisionExtractorService, "aextract_page", return_value=page) as extract,
    ):
        for _ in range(2):
            response = client.post("/api/v1/documents/process", files=files)
            assert response.status_code == 200
            assert "confidence" not in response.json()["data"]["pages"][0]["blocks"][0]
        extract.assert_awaited_once()


def test_openapi_omits_block_confidence() -> None:
    assert "confidence" not in app.openapi()["components"]["schemas"]["DocumentBlock"]["properties"]
