"""Deterministic postprocessing of the page extractions.

Joins the split tables, collects credentials, signatures and metadata, and looks for censored content.
"""

import logging

from docustruct.schemas.document import (
    CENSORED_SENTINEL,
    BlockType,
    DocumentExtractionResult,
    HeaderMetadataPayload,
    IdentityCredentialPayload,
    PageExtraction,
    StampSignaturePayload,
    TablePayload,
)
from docustruct.services.table_joiner import join_tables

logger = logging.getLogger("docustruct.postprocessor")


class DocumentPostprocessor:
    """Builds the document result from the page extractions, without calling the model."""

    def process(
        self,
        document_id: str,
        filename: str,
        pages: list[PageExtraction],
    ) -> DocumentExtractionResult:
        """Merges the extraction of each page into one result."""
        logger.info("Starting postprocessing (ID: %s, %d pages)", document_id, len(pages))

        # 1. Split tables
        unified_tables, table_warnings = join_tables(pages)

        # 2. Identity credentials
        extracted_credentials = self._extract_credentials(pages)

        # 3. Signatures and stamps
        extracted_signatures = self._extract_signatures(pages)

        # 4. Document metadata
        global_metadata = self._extract_global_metadata(pages)

        # 5. Censored content
        has_censored = self._detect_document_censorship(pages, unified_tables)

        result = DocumentExtractionResult(
            document_id=document_id,
            filename=filename,
            total_pages=len(pages),
            global_metadata=global_metadata,
            pages=pages,
            unified_tables=unified_tables,
            table_warnings=table_warnings,
            extracted_credentials=extracted_credentials,
            extracted_signatures=extracted_signatures,
            has_censored_content=has_censored,
        )

        logger.info(
            "Postprocessing done. Tables: %d, credentials: %d, signatures: %d, censored content: %s",
            len(unified_tables),
            len(extracted_credentials),
            len(extracted_signatures),
            has_censored,
        )

        return result

    @staticmethod
    def _extract_credentials(pages: list[PageExtraction]) -> list[IdentityCredentialPayload]:
        """Collects the credentials of the document, without duplicates.

        A card whose number and name are both missing, blank or covered is always kept.
        """
        credentials: list[IdentityCredentialPayload] = []
        seen_keys: set[tuple[str, str]] = set()

        for page in pages:
            for block in page.blocks:
                if block.block_type == BlockType.IDENTITY_CREDENTIAL and block.credential_data is not None:
                    cred = block.credential_data
                    key = ((cred.id_number or "").strip().lower(), (cred.full_name or "").strip().lower())
                    comparable = any(value and CENSORED_SENTINEL.lower() not in value for value in key)
                    if not comparable or key not in seen_keys:
                        seen_keys.add(key)
                        credentials.append(cred)

        return credentials

    @staticmethod
    def _extract_signatures(pages: list[PageExtraction]) -> list[StampSignaturePayload]:
        """Collects all the signatures and stamps of the document."""
        signatures: list[StampSignaturePayload] = []

        for page in pages:
            for block in page.blocks:
                if block.block_type == BlockType.STAMP_SIGNATURE and block.signature_data is not None:
                    signatures.append(block.signature_data)

        return signatures

    @staticmethod
    def _extract_global_metadata(pages: list[PageExtraction]) -> HeaderMetadataPayload:
        """Returns the metadata of the first page header of the document."""
        for page in pages:
            for block in page.blocks:
                if block.block_type == BlockType.HEADER_METADATA and block.header_data is not None:
                    # The first one found, usually on page 1
                    return block.header_data

        return HeaderMetadataPayload()

    @staticmethod
    def _detect_document_censorship(
        pages: list[PageExtraction],
        tables: list[TablePayload],
    ) -> bool:
        """True if any block or table has censored or crossed out content."""
        # 1. Cells of the joined tables
        for table in tables:
            for row in table.rows:
                for cell in row:
                    if cell is not None and CENSORED_SENTINEL in cell:
                        return True

        # 2. Blocks
        for page in pages:
            for block in page.blocks:
                if block.credential_data and block.credential_data.is_censored:
                    return True
                if block.text_data and block.text_data.contains_censored_content:
                    return True
                # Visual anomalies reported by the model, which writes them in Spanish
                for anomaly in page.visual_anomalies:
                    if any(term in anomaly.lower() for term in ["tachad", "censor", "bloquead"]):
                        return True

        return False
