"""Evaluate the synthetic dataset. Default to the offline postprocessing control."""

import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, HttpUrl, TypeAdapter, ValidationError

from docustruct.core.config import Settings, settings
from docustruct.schemas.document import DocumentExtractionResult, PageExtraction
from docustruct.services.pdf_converter import PDFConverterService
from docustruct.services.postprocessor import DocumentPostprocessor
from docustruct.services.vision_extractor import (
    SYSTEM_INSTRUCTION_PROMPT,
    OpenAIConfigurationError,
    VisionExtractionError,
    VisionExtractorService,
)
from scripts.evaluation import score_case, score_control
from scripts.generate_dataset import cases, pdf_bytes


class Checkpoint(BaseModel):
    identity: dict[str, object]
    endpoint: str
    attempts: list[str]
    pages: dict[str, PageExtraction]


def save(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    temp.replace(path)


def metrics(counts: dict[str, int]) -> dict[str, int | float | None]:
    result: dict[str, int | float | None] = dict(counts)
    for key in ("cells", "fields"):
        total = counts[f"{key}_total"]
        result[f"{key}_accuracy"] = counts[f"{key}_correct"] / total if total else None
    for key in ("redactions", "joins"):
        if f"{key}_expected" in counts:
            correct = counts[f"{key}_correct"]
            expected = counts[f"{key}_expected"]
            found = correct + counts[f"{key}_false"]
            result[f"{key}_recall"] = correct / expected if expected else None
            result[f"{key}_precision"] = correct / found if found else None
    return result


def report(documents: list[DocumentExtractionResult], state: Checkpoint, limit: int) -> dict[str, object]:
    summaries = {}
    totals: dict[str, Counter[str]] = {}
    complete = 0
    for case in documents:
        pages = []
        failed = []
        pending = []
        if limit:
            for page in case.pages:
                key = f"{case.document_id}/{page.page_number}"
                if key in state.pages:
                    pages.append(state.pages[key])
                elif key in state.attempts:
                    failed.append(page.page_number)
                else:
                    pending.append(page.page_number)
        if pages and not failed and not pending:
            actual = DocumentPostprocessor().process(case.document_id, case.filename, pages)
            scores = score_case(case, actual)
            complete += 1
        else:
            scores = {"joiner": score_control(case)}
        for stage, counts in scores.items():
            totals.setdefault(stage, Counter()).update(counts)
        summaries[case.document_id] = {
            "status": "control_only" if not limit else "failed" if failed else "pending" if pending else "complete",
            "failed_pages": failed,
            "pending_pages": pending,
            "successful_pages": len(pages),
            "total_pages": case.total_pages,
            "scores": {stage: metrics(counts) for stage, counts in scores.items()},
        }
    return {
        **state.identity,
        "max_calls": limit,
        "calls": len(state.attempts),
        "failed_attempts": len(state.attempts) - len(state.pages),
        "status": "control_only" if not limit else "complete" if complete == len(documents) else "incomplete",
        "coverage": {
            "successful_pages": len(state.pages),
            "total_pages": sum(case.total_pages for case in documents),
            "successful_documents": complete,
            "control_documents": len(documents),
            "total_documents": len(documents),
        },
        "cases": summaries,
        "totals": {stage: metrics(counts) for stage, counts in totals.items()},
    }


def valid_model_id(model: str) -> bool:
    return bool(model) and model.isprintable() and not any(char.isspace() for char in model)


def model_settings(extractor: VisionExtractorService) -> dict[str, object]:
    model = extractor.model_name
    provider = settings.get_provider_for_model(model)
    available = settings.is_gemini_configured if provider == "google" else settings.is_openai_configured
    if not valid_model_id(model) or provider not in {"google", "openai"} or not available:
        raise OpenAIConfigurationError("Missing or invalid model configuration.")
    url = settings.OPENAI_BASE_URL
    if provider == "openai" and url:
        try:
            if not url.lower().startswith(("http://", "https://")) or re.search(r"[\s\x00-\x1f\x7f\\]", url):
                raise ValueError
            endpoint = urlsplit(url)
            if not endpoint.hostname or endpoint.port == 0:
                raise ValueError
            HttpUrl(url)
        except ValueError:
            raise OpenAIConfigurationError("Invalid provider endpoint.") from None

    configured = {
        "temperature": extractor.temperature,
        "reasoning_effort": extractor.reasoning_effort,
        "timeout_seconds": settings.MODEL_TIMEOUT_SECONDS,
    }
    requested = configured.copy()
    requested["timeout_seconds"] = min(settings.MODEL_TIMEOUT_SECONDS, settings.DOCUMENT_TIMEOUT_SECONDS)
    if provider == "openai" and model.lower().startswith(("gpt-5", "o1", "o3", "o4")) and extractor.reasoning_effort:
        requested["temperature"] = None
    else:
        requested["reasoning_effort"] = None
    return {"model": model, "provider": provider, "configured": configured, "requested": requested}


async def extract(
    extractor: VisionExtractorService,
    converter: PDFConverterService,
    documents: list[DocumentExtractionResult],
    pdfs: dict[str, bytes],
    state: Checkpoint,
    path: Path,
    limit: int,
) -> None:
    for case in documents:
        if len(state.attempts) >= limit:
            return
        rendered = converter.convert(pdfs[case.document_id])
        for page in rendered.pages:
            if len(state.attempts) >= limit:
                return
            key = f"{case.document_id}/{page.page_number}"
            if key in state.pages:
                continue
            state.attempts.append(key)
            save(path, state.model_dump(mode="json"))
            try:
                state.pages[key] = await extractor.aextract_page(
                    image_base64_uri=page.image_base64_uri,
                    page_number=page.page_number,
                    total_pages=rendered.total_pages,
                    max_attempts=1,
                )
            except OpenAIConfigurationError:
                state.attempts.pop()
                save(path, state.model_dump(mode="json"))
                raise
            except VisionExtractionError:
                # Provider errors can contain input or response text.
                continue
            save(path, state.model_dump(mode="json"))


async def evaluate(
    run: str,
    scan: bool,
    limit: int,
    *,
    model: str | None = None,
    dpi: int | None = None,
    case_id: str | None = None,
) -> Path:
    documents = cases()
    output = Path("docs/results") / f"{run}.json"
    identity: dict[str, object] = {
        "run": run,
        "dataset_version": 1,
        "scan": scan,
        "mode": "live" if limit else "control",
    }
    if model is not None and not valid_model_id(model):
        raise argparse.ArgumentTypeError(
            "--model requires a nonempty model ID without whitespace or control characters."
        )
    if case_id is not None:
        by_id = {case.document_id: case for case in documents}
        if case_id not in by_id:
            raise argparse.ArgumentTypeError(f"--case must be one of {', '.join(by_id)}.")
        documents = [by_id[case_id]]
        identity["case"] = case_id
    if dpi is not None:
        try:
            dpi = TypeAdapter(Settings.model_fields["PDF_RENDER_DPI"].rebuild_annotation()).validate_python(dpi)
        except ValidationError:
            raise argparse.ArgumentTypeError("--dpi must be between 72 and 300.") from None
    path = Path("tmp/evaluation") / f"{run}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    lock.touch(exist_ok=False)
    try:
        if not limit:
            if path.exists() or (
                output.exists() and json.loads(output.read_text(encoding="utf-8")).get("mode") != "control"
            ):
                raise ValueError("Choose a different name for the control.")
            save(output, report(documents, Checkpoint(identity=identity, endpoint="", attempts=[], pages={}), limit))
            return output

        converter = PDFConverterService(dpi=dpi)
        extractor = VisionExtractorService(model_name=model)
        identity.update(model_settings(extractor))
        pdfs = {case.document_id: pdf_bytes(case, scan) for case in documents}
        digest = hashlib.sha256()
        for case in documents:
            # Dataset v1 hashed the default confidence after block_type and had no table provenance.
            legacy = case.model_dump(mode="json", exclude={"unified_tables": {"__all__": {"source_pages", "joins"}}})
            for page in legacy["pages"]:
                for index, block in enumerate(page["blocks"]):
                    page["blocks"][index] = {
                        "reading_order_index": block["reading_order_index"],
                        "block_type": block["block_type"],
                        "confidence": 1.0,
                        **block,
                    }
            case_json = json.dumps(legacy, ensure_ascii=False, separators=(",", ":"))
            digest.update(case_json.encode())
            digest.update(pdfs[case.document_id])
        identity.update(
            dataset_sha256=digest.hexdigest(),
            dpi=converter.dpi,
            previous_page=False,
            max_pages=settings.MAX_PAGES_PER_DOCUMENT,
            max_dimension=settings.MAX_PAGE_DIMENSION_POINTS,
            max_attempts=1,
            prompt_sha256=hashlib.sha256(SYSTEM_INSTRUCTION_PROMPT.encode()).hexdigest(),
        )
        endpoint = hashlib.sha256((settings.OPENAI_BASE_URL or "").encode()).hexdigest()
        if path.exists():
            state = Checkpoint.model_validate_json(path.read_bytes())
            state.identity.setdefault("previous_page", False)
            keys = {f"{case.document_id}/{page.page_number}" for case in documents for page in case.pages}
            if not state.pages.keys() <= set(state.attempts) <= keys:
                raise ValueError("Invalid checkpoint page history.")
            if any(key.rsplit("/", 1)[1] != str(page.page_number) for key, page in state.pages.items()):
                raise ValueError("Checkpoint page number does not match its key.")
            if state.identity != identity or state.endpoint != endpoint or len(state.attempts) > limit:
                raise ValueError("Checkpoint settings differ or the budget is below the calls already spent.")
        elif output.exists():
            raise ValueError("Report exists without a checkpoint. Choose a new run name.")
        else:
            state = Checkpoint(identity=identity, endpoint=endpoint, attempts=[], pages={})
        save(path, state.model_dump(mode="json"))
        try:
            await extract(extractor, converter, documents, pdfs, state, path, limit)
        finally:
            save(output, report(documents, state, limit))
    finally:
        lock.unlink()
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--control-only", action="store_true", help="Score only known pages, without a model")
    mode.add_argument("--max-calls", type=int, help="Enable live extraction with a cumulative page attempt limit")
    parser.add_argument("--scan", action="store_true", help="Use synthetic scans")
    parser.add_argument("--case", help="Evaluate only this synthetic document ID")
    parser.add_argument("--model", help="Override the extraction model for this run")
    parser.add_argument("--dpi", type=int, help="Override the rendering resolution for this run")
    parser.add_argument("--run", help="Report and checkpoint name")
    args = parser.parse_args()
    run = args.run if args.run is not None else "live" if args.max_calls else "control"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", run):
        parser.error("Use a short lowercase run name with letters, numbers, hyphens or underscores.")
    if args.max_calls is not None and args.max_calls <= 0:
        parser.error("--max-calls must be positive.")
    if not args.max_calls and (args.model is not None or args.dpi is not None):
        parser.error("--model and --dpi require --max-calls.")
    try:
        output = asyncio.run(
            evaluate(
                run,
                args.scan,
                args.max_calls or 0,
                model=args.model,
                dpi=args.dpi,
                case_id=args.case,
            )
        )
    except argparse.ArgumentTypeError as error:
        parser.error(str(error))
    except OpenAIConfigurationError:
        parser.error("Check the model, provider, endpoint and API key before running live extraction.")
    except (ValidationError, json.JSONDecodeError):
        parser.error("Invalid checkpoint or report.")
    except FileExistsError:
        parser.error("Run locked. Check for another process before removing the lock.")
    except ValueError:
        parser.error("Run name, checkpoint, settings or call budget conflict. Check the run or choose a new name.")
    print(output)


if __name__ == "__main__":
    main()
