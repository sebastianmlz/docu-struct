"""Exercise the evaluation CLI with real PDF conversion and mocked page extraction."""

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from docustruct.services.vision_extractor import ExtractionModelError, OpenAIConfigurationError, VisionExtractorService
from scripts import evaluate
from scripts.generate_dataset import cases


@pytest.fixture(autouse=True)
def extractor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncMock:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(evaluate.settings, "LLM_PROVIDER", "auto")
    for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setattr(evaluate.settings, name, SecretStr(""))
    monkeypatch.setattr(evaluate.settings, "PDF_RENDER_DPI", 72)
    monkeypatch.setattr(evaluate.settings, "OPENAI_MODEL", "test-model")
    monkeypatch.setattr(evaluate.settings, "OPENAI_BASE_URL", "https://private.invalid")
    mock = AsyncMock(side_effect=[page for case in cases() for page in case.pages])
    monkeypatch.setattr(VisionExtractorService, "aextract_page", mock)
    return mock


def run(*args: str) -> dict:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", ["evaluate", "--run", "test", *args])
        evaluate.main()
    return json.loads(Path("docs/results/test.json").read_text(encoding="utf-8"))


def test_offline_default_and_explicit_control(extractor: AsyncMock) -> None:
    result = run()
    assert run("--control-only") == result
    extractor.assert_not_called()
    assert not Path("tmp/evaluation/test.json").exists()
    assert result["status"] == "control_only"
    assert result["calls"] == 0
    assert result["coverage"]["successful_documents"] == 0
    assert result["coverage"]["control_documents"] == 6
    assert set(result["totals"]) == {"joiner"}
    assert result["totals"]["joiner"]["joins_correct"] == 2
    assert all(set(case["scores"]) == {"joiner"} for case in result["cases"].values())


def test_resume_and_report(extractor: AsyncMock) -> None:
    partial = run("--max-calls", "1")
    assert partial["status"] == "incomplete"
    assert partial["cases"]["split"]["pending_pages"] == [2]
    assert set(partial["totals"]) == {"joiner"}
    assert run("--max-calls", "1") == partial
    assert extractor.await_count == 1
    result = run("--max-calls", "7")
    assert result["status"] == "complete"
    assert result["calls"] == extractor.await_count == 7
    assert result["model"] == "test-model"
    assert result["dpi"] == 72
    assert result["previous_page"] is False
    assert result["coverage"] == {
        "successful_pages": 7,
        "total_pages": 7,
        "successful_documents": 6,
        "total_documents": 6,
        "control_documents": 6,
    }
    for call in extractor.await_args_list:
        assert call.kwargs["max_attempts"] == 1
        assert set(call.kwargs) == {"image_base64_uri", "page_number", "total_pages", "max_attempts"}
        assert call.kwargs["image_base64_uri"].startswith("data:image/jpeg;base64,")
    assert result["totals"]["model"]["cells_total"] == 87
    assert result["totals"]["end_to_end"]["cells_total"] == 81
    assert result["totals"]["end_to_end"]["cells_accuracy"] == 1
    assert result["cases"]["signed"]["scores"]["model"]["fields_accuracy"] is None
    assert result["totals"]["end_to_end"]["redactions_recall"] == 1
    for text in ("Robin Example", "private.invalid", "Inventory", "base64"):
        assert text not in json.dumps(result)
    assert run("--max-calls", "7") == result


def test_single_case_limits_coverage_and_resume(extractor: AsyncMock) -> None:
    result = run("--case", "split", "--max-calls", "7")
    assert result["case"] == "split"
    assert list(result["cases"]) == ["split"]
    assert result["status"] == "complete"
    assert result["coverage"]["total_documents"] == 1
    assert result["coverage"]["total_pages"] == 2
    with pytest.raises(SystemExit):
        run("--max-calls", "7")
    assert extractor.await_count == 2


def test_select_wide_case_sends_its_image_and_scores_its_answer(extractor: AsyncMock) -> None:
    wide = next(case for case in cases() if case.document_id == "wide")
    extractor.side_effect = wide.pages
    expected = evaluate.PDFConverterService(dpi=72).convert(evaluate.pdf_bytes(wide, False))
    result = run("--case", "wide", "--max-calls", "7")
    extractor.assert_awaited_once()
    assert extractor.await_args is not None
    assert extractor.await_args.kwargs["image_base64_uri"] == expected.pages[0].image_base64_uri
    assert result["case"] == "wide"
    assert list(result["cases"]) == ["wide"]
    assert result["status"] == "complete"
    assert result["totals"]["end_to_end"]["cells_accuracy"] == 1


@pytest.mark.parametrize("model", ["", " gpt-4o", "gpt-4o ", "gpt 4o", "gpt-4o\n", "gpt\t4o"])
def test_invalid_model_override_reserves_no_calls(model, capsys, extractor):
    with pytest.raises(SystemExit):
        run("--max-calls", "1", "--model", model)
    assert "--model" in capsys.readouterr().err.split("error: ")[-1]
    extractor.assert_not_called()
    assert not Path("tmp/evaluation/test.json").exists()
    assert not Path("docs/results/test.json").exists()


@pytest.mark.parametrize("model", ["gpt-4o ", "gpt\t4o", "gpt\x004o"])
def test_invalid_configured_model_reserves_no_calls(model, monkeypatch, extractor):
    monkeypatch.setattr(evaluate.settings, "OPENAI_MODEL", model)
    with pytest.raises(SystemExit):
        run("--max-calls", "1")
    extractor.assert_not_called()
    assert not Path("tmp/evaluation/test.json").exists()
    assert not Path("docs/results/test.json").exists()


def test_reject_checkpoint_with_previous_image(extractor: AsyncMock) -> None:
    run("--max-calls", "1")
    path = Path("tmp/evaluation/test.json")
    checkpoint = json.loads(path.read_text(encoding="utf-8"))
    checkpoint["identity"]["previous_page"] = True
    path.write_text(json.dumps(checkpoint), encoding="utf-8")
    with pytest.raises(SystemExit):
        run("--max-calls", "2")
    assert extractor.await_count == 1
    assert json.loads(path.read_text(encoding="utf-8")) == checkpoint


def test_resume_after_failed_extraction_uses_current_image(extractor: AsyncMock) -> None:
    extractor.side_effect = [ExtractionModelError(), ExtractionModelError(), cases()[0].pages[1]]
    run("--max-calls", "1")
    result = run("--max-calls", "3")
    first, retry, second = extractor.await_args_list
    assert first.kwargs == retry.kwargs
    assert second.kwargs["page_number"] == 2
    assert second.kwargs["image_base64_uri"] != first.kwargs["image_base64_uri"]
    assert "base64" not in Path("tmp/evaluation/test.json").read_text(encoding="utf-8")
    assert result["cases"]["split"]["failed_pages"] == [1]
    assert result["cases"]["split"]["successful_pages"] == 1


def test_resume_checkpoint_before_table_provenance(extractor: AsyncMock) -> None:
    run("--max-calls", "1")
    path = Path("tmp/evaluation/test.json")
    checkpoint = json.loads(path.read_text(encoding="utf-8"))
    digest = hashlib.sha256()
    for case in cases():
        legacy = case.model_dump(mode="json")
        for page in legacy["pages"]:
            for index, block in enumerate(page["blocks"]):
                fields = list(block.items())
                fields.insert(2, ("confidence", 1.0))
                page["blocks"][index] = dict(fields)
        for table in legacy["unified_tables"]:
            del table["source_pages"], table["joins"]
        digest.update(json.dumps(legacy, ensure_ascii=False, separators=(",", ":")).encode())
        digest.update(evaluate.pdf_bytes(case, False))
    checkpoint["identity"]["dataset_sha256"] = digest.hexdigest()
    checkpoint["pages"]["split/1"]["blocks"][0]["confidence"] = 0.95
    path.write_text(json.dumps(checkpoint), encoding="utf-8")

    result = run("--max-calls", "2")
    assert result["calls"] == extractor.await_count == 2
    assert result["cases"]["split"]["status"] == "complete"


def test_legacy_checkpoint_only_resumes_without_context(extractor: AsyncMock) -> None:
    run("--max-calls", "1")
    path = Path("tmp/evaluation/test.json")
    checkpoint = json.loads(path.read_text(encoding="utf-8"))
    del checkpoint["identity"]["previous_page"]
    path.write_text(json.dumps(checkpoint), encoding="utf-8")
    with pytest.raises(SystemExit):
        run("--max-calls", "2", "--previous-page")
    assert run("--max-calls", "2")["previous_page"] is False
    assert extractor.await_count == 2


def test_live_overrides_use_selected_provider_and_resolution(monkeypatch, extractor) -> None:
    with pytest.raises(SystemExit):
        run("--max-calls", "1", "--model", "gemini-test")
    extractor.assert_not_called()
    monkeypatch.setattr(evaluate.settings, "GEMINI_API_KEY", SecretStr("dummy"))
    result = run("--max-calls", "1", "--model", "gemini-test", "--dpi", "100")
    assert result["provider"] == "google"
    assert result["model"] == "gemini-test"
    assert result["dpi"] == 100
    expected = evaluate.PDFConverterService(dpi=100).convert(evaluate.pdf_bytes(cases()[0], False))
    assert extractor.await_args.kwargs["image_base64_uri"] == expected.pages[0].image_base64_uri
    assert evaluate.settings.PDF_RENDER_DPI == 72
    assert evaluate.settings.OPENAI_MODEL == "test-model"
    with pytest.raises(SystemExit):
        run("--max-calls", "2", "--model", "gemini-test")
    assert extractor.await_count == 1


def test_failure_costs_one_attempt_and_can_resume(extractor: AsyncMock) -> None:
    first, second = cases()[0].pages
    extractor.side_effect = [ExtractionModelError("private detail"), second, first]
    partial = run("--max-calls", "2")
    assert partial["calls"] == 2
    assert partial["failed_attempts"] == 1
    assert partial["cases"]["split"]["failed_pages"] == [1]
    assert partial["cases"]["wide"]["pending_pages"] == [1]
    assert "private detail" not in json.dumps(partial)
    result = run("--max-calls", "3")
    assert [call.kwargs["page_number"] for call in extractor.await_args_list] == [1, 2, 1]
    assert result["calls"] == 3
    assert result["failed_attempts"] == 1
    assert result["cases"]["split"]["status"] == "complete"
    assert result["totals"]["model"]["cells_accuracy"] == 1


def test_interrupt_keeps_reservation(extractor: AsyncMock) -> None:
    def stop(**kwargs):
        state = json.loads(Path("tmp/evaluation/test.json").read_text(encoding="utf-8"))
        assert state["attempts"] == ["split/1"]
        raise KeyboardInterrupt

    extractor.side_effect = stop
    with pytest.raises(KeyboardInterrupt):
        run("--max-calls", "1")
    result = run("--max-calls", "1")
    assert result["cases"]["split"]["failed_pages"] == [1]
    assert result["calls"] == extractor.await_count == 1


def test_reject_mismatched_resume(extractor: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    run("--max-calls", "1")
    with pytest.raises(SystemExit):
        run("--max-calls", "2", "--scan")
    for name, value in (("OPENAI_MODEL", "other"), ("PDF_RENDER_DPI", 100), ("OPENAI_BASE_URL", None)):
        with pytest.MonkeyPatch.context() as patch, pytest.raises(SystemExit):
            patch.setattr(evaluate.settings, name, value)
            run("--max-calls", "2")
    changed = cases()
    changed[0].unified_tables[0].rows[0][0] = "changed"
    monkeypatch.setattr(evaluate, "cases", lambda: changed)
    with pytest.raises(SystemExit):
        run("--max-calls", "2")
    assert extractor.await_count == 1


@pytest.mark.parametrize(
    "args",
    [
        ("--run", "../outside"),
        ("--max-calls", "-1"),
        ("--control-only", "--max-calls", "1"),
        ("--previous-page",),
        ("--max-calls", "1", "--case", "unknown"),
        ("--max-calls", "1", "--model", ""),
        ("--max-calls", "1", "--dpi", "71"),
        ("--max-calls", "1", "--dpi", "301"),
    ],
)
def test_invalid_options_never_call_model(args: tuple[str, ...], extractor: AsyncMock) -> None:
    with pytest.raises(SystemExit):
        run(*args)
    extractor.assert_not_called()


@pytest.mark.parametrize(("option", "value", "hint"), [("--dpi", "301", "72"), ("--case", "missing", "split")])
def test_invalid_experiment_option_explains_allowed_values(option, value, hint, capsys, extractor):
    with pytest.raises(SystemExit):
        run("--max-calls", "1", option, value)
    error = capsys.readouterr().err.split("error: ")[-1]
    assert option in error
    assert hint in error
    extractor.assert_not_called()


def test_reject_wrong_run_or_missing_checkpoint(extractor: AsyncMock) -> None:
    run("--max-calls", "1")
    path = Path("tmp/evaluation/test.json")
    state = json.loads(path.read_text(encoding="utf-8"))
    state["identity"]["run"] = "other"
    path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(SystemExit):
        run("--max-calls", "2")
    path.unlink()
    with pytest.raises(SystemExit):
        run("--max-calls", "2")
    assert extractor.await_count == 1


def test_scan_uses_weighted_totals(extractor: AsyncMock) -> None:
    answers = cases()
    table = answers[1].pages[0].blocks[0].table_data
    assert table is not None
    table.rows[0][1] = "wrong"
    extractor.side_effect = [page for case in answers for page in case.pages]
    result = run("--max-calls", "3", "--scan")
    assert result["scan"] is True
    assert result["coverage"]["successful_documents"] == 2
    assert result["totals"]["model"]["cells_accuracy"] == 65 / 66
    assert result["totals"]["joiner"]["cells_accuracy"] == 1


async def test_control_cannot_take_live_run_name(extractor: AsyncMock) -> None:
    output = Path("docs/results/test.json")
    lock = Path("tmp/evaluation/test.lock")

    async def during_extraction(**kwargs):
        assert lock.exists()
        with pytest.raises(FileExistsError):
            await evaluate.evaluate("test", False, 0)
        assert lock.exists() and not output.exists()
        return cases()[0].pages[0]

    extractor.side_effect = during_extraction
    await evaluate.evaluate("test", False, 1)
    assert not lock.exists()
    assert json.loads(output.read_text(encoding="utf-8"))["mode"] == "live"


def test_control_rejects_live_checkpoint_without_report() -> None:
    run("--max-calls", "1")
    output = Path("docs/results/test.json")
    output.unlink()
    with pytest.raises(SystemExit):
        run("--control-only")
    assert not output.exists()
    assert not Path("tmp/evaluation/test.lock").exists()


@pytest.mark.parametrize(
    ("model", "provider", "effort", "temperature"),
    [
        ("gemini-test", "google", None, 0.0),
        ("gpt-5-test", "openai", "medium", None),
        ("gpt-4o", "openai", None, 0.0),
    ],
)
@pytest.mark.parametrize(("attempt", "timeout"), [(60, 60), (90, 75)])
def test_configured_and_requested_settings(model, provider, effort, temperature, attempt, timeout, monkeypatch) -> None:
    monkeypatch.setattr(evaluate.settings, "MODEL_TIMEOUT_SECONDS", attempt)
    monkeypatch.setattr(evaluate.settings, "OPENAI_MODEL", model)
    monkeypatch.setattr(evaluate.settings, "GEMINI_API_KEY", SecretStr("dummy"))
    monkeypatch.setattr(evaluate.settings, "OPENAI_REASONING_EFFORT", "medium")
    monkeypatch.setattr(evaluate.settings, "DOCUMENT_TIMEOUT_SECONDS", 75)
    result = run("--max-calls", "1")
    assert result["provider"] == provider
    assert result["configured"] == {"reasoning_effort": "medium", "temperature": 0.0, "timeout_seconds": attempt}
    assert result["requested"] == {"reasoning_effort": effort, "temperature": temperature, "timeout_seconds": timeout}


@pytest.mark.parametrize(
    ("model", "provider", "endpoint"),
    [
        ("gemini-test", "auto", None),
        ("gpt-5", "auto", None),
        ("custom", "unknown", "https://local.invalid"),
        ("custom", "openai", "invalid"),
        ("custom", "openai", "https:broken"),
        ("custom", "openai", "https:///v1"),
        ("custom", "openai", "ftp://localhost/v1"),
        ("custom", "openai", " https://localhost:8080/v1"),
        ("custom", "openai", "http://localhost:8080/v\n1"),
        ("custom", "openai", "http://localhost/v\x001"),
        ("custom", "openai", "http://localhost/v\x7f1"),
        ("custom", "openai", r"http://localhost\v1"),
        ("custom", "openai", "http://localhost:bad/v1"),
        ("custom", "openai", "http://localhost:65536/v1"),
        (" ", "auto", "https://local.invalid"),
    ],
)
def test_bad_configuration_never_reserves_attempt(model, provider, endpoint, monkeypatch, extractor) -> None:
    monkeypatch.setattr(evaluate.settings, "OPENAI_MODEL", model)
    monkeypatch.setattr(evaluate.settings, "LLM_PROVIDER", provider)
    monkeypatch.setattr(evaluate.settings, "OPENAI_BASE_URL", endpoint)
    with pytest.raises(SystemExit):
        run("--max-calls", "1")
    extractor.assert_not_called()
    assert not Path("tmp/evaluation/test.json").exists()
    assert run("--control-only")["calls"] == 0


@pytest.mark.parametrize("endpoint", ["http://localhost:8080/v1", "http://[::1]:8080/v1"])
def test_local_endpoint_accepts_http(endpoint: str, monkeypatch: pytest.MonkeyPatch, extractor: AsyncMock) -> None:
    monkeypatch.setattr(evaluate.settings, "OPENAI_BASE_URL", endpoint)
    assert run("--max-calls", "1")["calls"] == extractor.await_count == 1


def test_configuration_error_refunds_reservation(extractor: AsyncMock) -> None:
    extractor.side_effect = OpenAIConfigurationError("private detail")
    with pytest.raises(SystemExit):
        run("--max-calls", "2")
    assert extractor.await_count == 1
    assert json.loads(Path("tmp/evaluation/test.json").read_text(encoding="utf-8"))["attempts"] == []
    extractor.side_effect = [cases()[0].pages[0]]
    assert run("--max-calls", "1")["coverage"]["successful_pages"] == 1


def test_reject_checkpoint_page_number_mismatch(extractor: AsyncMock) -> None:
    run("--max-calls", "1")
    path = Path("tmp/evaluation/test.json")
    state = json.loads(path.read_text(encoding="utf-8"))
    state["pages"]["split/1"]["page_number"] = 2
    path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(SystemExit):
        run("--max-calls", "2")
    assert extractor.await_count == 1
