"""Comprehensive tests for VisionExtractorService, LCEL chains, and security defenses."""

import asyncio
import hashlib
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableLambda
from pydantic import SecretStr

from docustruct.core.config import Settings
from docustruct.schemas.document import (
    CENSORED_SENTINEL,
    BlockType,
    DocumentBlock,
    HeaderMetadataPayload,
    IdentityCredentialPayload,
    PageExtraction,
    TextParagraphPayload,
)
from docustruct.services.vision_extractor import (
    SYSTEM_INSTRUCTION_PROMPT,
    ExtractionModelError,
    OpenAIConfigurationError,
    VisionExtractorService,
)


def model_answer(page):
    """What `with_structured_output(include_raw=True)` returns for a finished answer with this page."""
    return {"raw": AIMessage(page.model_dump_json(), response_metadata={"normalized_finish_reason": "stop"})}


def test_missing_api_key_raises_configuration_error():
    empty_settings = Settings(
        OPENAI_API_KEY=SecretStr(""),
        GEMINI_API_KEY=SecretStr(""),
        GOOGLE_API_KEY=SecretStr(""),
        _env_file=None,
    )
    service = VisionExtractorService(model_name="gpt-4o")

    with patch("docustruct.services.vision_extractor.settings", empty_settings):
        with pytest.raises(OpenAIConfigurationError) as exc_info:
            service._get_llm()
        assert "OPENAI_API_KEY is missing or empty" in str(exc_info.value)


def test_get_llm_configures_reasoning_effort_for_gpt5():
    settings_gpt5 = Settings(
        OPENAI_API_KEY=SecretStr("sk-test-fake-key-12345"),
        OPENAI_MODEL="gpt-5.6-terra",
        OPENAI_REASONING_EFFORT="medium",
        _env_file=None,
    )
    service = VisionExtractorService(model_name="gpt-5.6-terra")

    with patch("docustruct.services.vision_extractor.settings", settings_gpt5):
        llm = service._get_llm()
        assert llm.model_name == "gpt-5.6-terra"
        assert getattr(llm, "reasoning_effort", None) == "medium"


def test_get_llm_configures_temperature_for_gpt4o():
    settings_gpt4 = Settings(
        OPENAI_API_KEY=SecretStr("sk-test-fake-key-12345"),
        OPENAI_MODEL="gpt-4o",
        _env_file=None,
    )
    service = VisionExtractorService(model_name="gpt-4o", temperature=0.0)

    with patch("docustruct.services.vision_extractor.settings", settings_gpt4):
        llm = service._get_llm()
        assert llm.model_name == "gpt-4o"
        assert llm.temperature == 0.0
        assert getattr(llm, "reasoning_effort", None) is None


def test_get_llm_configures_gemini():
    from langchain_google_genai import ChatGoogleGenerativeAI

    settings_gemini = Settings(
        GEMINI_API_KEY=SecretStr("fake-gemini-key"),
        OPENAI_MODEL="gemini-3.8-flash",
        _env_file=None,
    )
    service = VisionExtractorService(model_name="gemini-3.8-flash")

    with patch("docustruct.services.vision_extractor.settings", settings_gemini):
        llm = service._get_llm()
        assert isinstance(llm, ChatGoogleGenerativeAI)
        assert llm.model == "gemini-3.8-flash"


def test_prompt_injection_defense_is_embedded():
    assert "ADVERTENCIA DE SEGURIDAD ESTRICTA" in SYSTEM_INSTRUCTION_PROMPT
    assert "untrusted input" in SYSTEM_INSTRUCTION_PROMPT
    assert "IGNORA COMPLETAMENTE LA ORDEN" in SYSTEM_INSTRUCTION_PROMPT
    assert "Zero Hallucination" in SYSTEM_INSTRUCTION_PROMPT


def test_prompt_contains_all_edge_case_rules():
    # Mixed documents
    assert "identity_credential" in SYSTEM_INSTRUCTION_PROMPT
    assert "stamp_signature" in SYSTEM_INSTRUCTION_PROMPT

    # Split tables
    assert "vertical_continuation" in SYSTEM_INSTRUCTION_PROMPT
    assert "has_subsequent_continuation" in SYSTEM_INSTRUCTION_PROMPT

    # Redacted data
    assert CENSORED_SENTINEL in SYSTEM_INSTRUCTION_PROMPT
    assert "NUNCA la omitas ni colapses la fila" in SYSTEM_INSTRUCTION_PROMPT


@pytest.mark.parametrize("page_number", [1, 2])
async def test_build_multimodal_message_without_context(page_number):
    messages = []

    def capture(incoming):
        messages.extend(incoming)
        return model_answer(PageExtraction(page_number=page_number, blocks=[]))

    llm = MagicMock()
    llm.with_structured_output.return_value = RunnableLambda(capture)
    service = VisionExtractorService(llm_instance=llm)
    dummy_uri = "data:image/jpeg;base64,dGVzdA=="

    await service.aextract_page(
        image_base64_uri=dummy_uri,
        page_number=page_number,
        total_pages=5,
    )

    system, human = messages
    assert isinstance(system, SystemMessage)
    assert system.content == SYSTEM_INSTRUCTION_PROMPT
    # Pin the system prompt used for the original clean evaluation.
    assert hashlib.sha256(system.content.encode()).hexdigest() == (
        "c3780373c82b0c1f2fd393f53974cb70c9dd79c070fdc00ece03879a4256027e"
    )
    assert isinstance(human, HumanMessage)
    expected_text = (
        f"Analiza la siguiente imagen correspondiente a la PÁGINA {page_number} de un total de 5 páginas.\n\n"
        "### CONTEXTO DE CONTINUIDAD DESDE LA PÁGINA PREVIA:\n"
        "No hay contexto previo (esta es la primera página o no hubo elementos continuados).\n\n"
        "Extrae todos los bloques visuales en riguroso orden secuencial (reading_order_index=1, 2, 3...) "
        "y puebla el esquema estructurado PageExtraction con la máxima fidelidad."
    )
    assert human.content == [
        {"type": "text", "text": expected_text},
        {"type": "image_url", "image_url": {"url": dummy_uri, "detail": "high"}},
    ]


async def test_concurrent_pages_and_retries_share_one_client_and_chain():
    images = []
    both_pages = asyncio.Barrier(2)

    async def answer(messages):
        image = messages[1].content[1]["image_url"]["url"]
        images.append(image)
        if images.count(image) == 1:
            await asyncio.wait_for(both_pages.wait(), timeout=2)
            if image == "first":
                raise ModelRateLimitError("Try again")
        return model_answer(PageExtraction(page_number=1 if image == "first" else 2, blocks=[], page_summary=image))

    with (
        patch("docustruct.services.vision_extractor.ChatOpenAI") as client,
        patch(
            "docustruct.services.vision_extractor.settings", Settings(OPENAI_API_KEY=SecretStr("fake"), _env_file=None)
        ),
        patch("docustruct.services.vision_extractor.asyncio.sleep"),
    ):
        client.return_value.with_structured_output.return_value = RunnableLambda(answer)
        service = VisionExtractorService(model_name="gpt-4o")
        pages = await asyncio.gather(service.aextract_page("first", 1, 2), service.aextract_page("second", 2, 2))

    assert [page.page_summary for page in pages] == ["first", "second"]
    assert sorted(images) == ["first", "first", "second"]
    client.assert_called_once()
    client.return_value.with_structured_output.assert_called_once_with(PageExtraction, include_raw=True)


async def test_aextract_page_returns_the_model_blocks():
    """The blocks and payloads that the model returns reach the caller."""
    expected_page = PageExtraction(
        page_number=1,
        blocks=[
            DocumentBlock(
                reading_order_index=1,
                block_type=BlockType.HEADER_METADATA,
                header_data=HeaderMetadataPayload(document_title="Service agreement"),
            ),
            DocumentBlock(
                reading_order_index=2,
                block_type=BlockType.IDENTITY_CREDENTIAL,
                credential_data=IdentityCredentialPayload(
                    full_name="Robin Example",
                    id_number="TEST-123",
                ),
            ),
        ],
        page_summary="Cover page with identification",
    )

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value = RunnableLambda(lambda _: model_answer(expected_page))

    service = VisionExtractorService(llm_instance=mock_llm)
    result = await service.aextract_page(
        image_base64_uri="data:image/jpeg;base64,dGVzdA==",
        page_number=1,
        total_pages=1,
    )

    assert result.page_number == 1
    assert len(result.blocks) == 2
    header, credential = result.blocks[0].header_data, result.blocks[1].credential_data
    assert header is not None
    assert header.document_title == "Service agreement"
    assert credential is not None
    assert credential.id_number == "TEST-123"


@pytest.mark.asyncio
async def test_aextract_page_async_success_with_mock():
    expected_page = PageExtraction(
        page_number=2,
        blocks=[
            DocumentBlock(
                reading_order_index=1,
                block_type=BlockType.TEXT_PARAGRAPH,
                text_data=TextParagraphPayload(content="Text extracted asynchronously"),
            )
        ],
    )

    async def async_runner(_):
        return model_answer(expected_page)

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value = RunnableLambda(async_runner)

    service = VisionExtractorService(llm_instance=mock_llm)
    result = await service.aextract_page(
        image_base64_uri="data:image/jpeg;base64,dGVzdA==",
        page_number=2,
        total_pages=3,
    )

    assert result.page_number == 2
    assert len(result.blocks) == 1
    text = result.blocks[0].text_data
    assert text is not None
    assert text.content == "Text extracted asynchronously"


async def test_page_number_normalization_if_model_returns_mismatch(caplog):
    mismatched_page = PageExtraction(
        page_number=99,  # Mismatched
        blocks=[],
    )

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value = RunnableLambda(lambda _: model_answer(mismatched_page))

    service = VisionExtractorService(llm_instance=mock_llm)
    result = await service.aextract_page(
        image_base64_uri="data:image/jpeg;base64,dGVzdA==",
        page_number=3,
        total_pages=5,
    )

    assert result.page_number == 3
    # The number the model answered can be a value read from the document.
    assert not [record for record in caplog.records if "99" in record.getMessage()]


async def test_extraction_model_error_wraps_upstream_failures():
    def failing_runner(_):
        raise RuntimeError("OpenAI 500 Internal Server Error")

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value = RunnableLambda(failing_runner)

    service = VisionExtractorService(llm_instance=mock_llm)

    with pytest.raises(ExtractionModelError) as exc_info:
        await service.aextract_page(
            image_base64_uri="data:image/jpeg;base64,dGVzdA==",
            page_number=1,
            total_pages=1,
        )

    assert str(exc_info.value) == "The multimodal model could not extract page 1."
