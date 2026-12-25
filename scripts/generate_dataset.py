"""Generate synthetic PDFs and their expected extraction results."""

import argparse
import json
from io import BytesIO
from pathlib import Path
from random import Random

from PIL import Image, ImageDraw, ImageFont

from docustruct.schemas.document import (
    CENSORED_SENTINEL,
    BlockType,
    DocumentBlock,
    DocumentExtractionResult,
    IdentityCredentialPayload,
    PageExtraction,
    StampSignaturePayload,
    TableJoin,
    TableJoinReason,
    TablePayload,
    TableSplitMetadata,
    TableSplitType,
    UnifiedTable,
)


def table(name: str, headers: list[str], rows: list[list[str | None]]) -> TablePayload:
    return TablePayload(caption=name, headers=headers, rows=rows, split_metadata=TableSplitMetadata(table_id=name))


def table_page(number: int, *tables: TablePayload) -> PageExtraction:
    return PageExtraction(
        page_number=number,
        blocks=[
            DocumentBlock(reading_order_index=i, block_type=BlockType.TABLE, table_data=data)
            for i, data in enumerate(tables, 1)
        ],
    )


def cases() -> list[DocumentExtractionResult]:
    inventory = table(
        "Inventory",
        ["Code", "Item", "Units"],
        [
            [f"A{i:02}", item, str(i * 3)]
            for i, item in enumerate(
                ["Lamp", "Tray", "Desk", "Shelf", "Chair", "Clock", "Bench", "Box", "Rack", "Mat", "Mirror", "Fan"], 1
            )
        ],
    )
    first = inventory.model_copy(deep=True)
    first.rows = first.rows[:9]
    first.split_metadata.has_subsequent_continuation = True
    rest = table("Inventory continued", inventory.headers, inventory.rows[9:])
    rest.split_metadata = TableSplitMetadata(
        table_id="inventory_end",
        is_continuation=True,
        continuation_of_id="Inventory",
        split_type=TableSplitType.VERTICAL_CONTINUATION,
    )

    scores = table(
        "Scores",
        ["Team", "Jan", "Feb", "Mar", "Apr", "May", "Jun"],
        [
            ["Blue", "18", "23", "31", "24", "21", "34"],
            ["Gold", "22", "30", "29", "27", "19", "25"],
        ],
    )
    left = table("Scores", scores.headers[:4], [r[:4] for r in scores.rows])
    right = table("Scores continued", ["Team", *scores.headers[4:]], [[r[0], *r[4:]] for r in scores.rows])
    right.split_metadata = TableSplitMetadata(
        table_id="scores_end",
        is_continuation=True,
        continuation_of_id="Scores",
        split_type=TableSplitType.HORIZONTAL_CONTINUATION,
    )
    adjacent = [
        table("Orders", ["Item", "Count"], [["Pens", "4"], ["Pads", "3"]]),
        table("Returns", ["Item", "Count"], [["Bags", "2"], ["Clips", "8"]]),
    ]
    redacted = table("Dispatch", ["Route", "Code", "Boxes"], [["North", CENSORED_SENTINEL, "6"], ["West", "R8", "9"]])
    card = IdentityCredentialPayload(
        credential_type="Sample ID card",
        full_name="Robin Example",
        id_number="TEST-042",
        expiry_date="2030-01-01",
    )
    card.raw_ocr_text = (
        f"{card.credential_type}\nName: {card.full_name}\nID: {card.id_number}\nExpires: {card.expiry_date}"
    )
    signature = StampSignaturePayload(
        signer_name="Alex Sample",
        signer_role_or_title="Inspector",
        has_physical_signature=True,
        has_stamp_or_seal=True,
        stamp_text="APPROVED",
    )
    return [
        DocumentExtractionResult(
            document_id="split",
            filename="split.pdf",
            total_pages=2,
            pages=[table_page(1, first), table_page(2, rest)],
            unified_tables=[
                UnifiedTable(
                    **inventory.model_dump(),
                    source_pages=[1, 2],
                    joins=[TableJoin(from_page=1, to_page=2, reason=TableJoinReason.MATCHING_HEADERS)],
                )
            ],
        ),
        DocumentExtractionResult(
            document_id="wide",
            filename="wide.pdf",
            total_pages=1,
            pages=[table_page(1, left, right)],
            unified_tables=[
                UnifiedTable(
                    **scores.model_dump(),
                    source_pages=[1],
                    joins=[TableJoin(from_page=1, to_page=1, reason=TableJoinReason.HORIZONTAL_EQUAL_ROW_COUNT)],
                )
            ],
        ),
        DocumentExtractionResult(
            document_id="adjacent",
            filename="adjacent.pdf",
            total_pages=1,
            pages=[table_page(1, *adjacent)],
            unified_tables=[UnifiedTable(**item.model_dump(), source_pages=[1]) for item in adjacent],
        ),
        DocumentExtractionResult(
            document_id="redacted",
            filename="redacted.pdf",
            total_pages=1,
            pages=[table_page(1, redacted)],
            unified_tables=[UnifiedTable(**redacted.model_dump(), source_pages=[1])],
            has_censored_content=True,
        ),
        DocumentExtractionResult(
            document_id="credential",
            filename="credential.pdf",
            total_pages=1,
            pages=[
                PageExtraction(
                    page_number=1,
                    blocks=[
                        DocumentBlock(
                            reading_order_index=1,
                            block_type=BlockType.IDENTITY_CREDENTIAL,
                            credential_data=card,
                        )
                    ],
                )
            ],
            extracted_credentials=[card],
        ),
        DocumentExtractionResult(
            document_id="signed",
            filename="signed.pdf",
            total_pages=1,
            pages=[
                PageExtraction(
                    page_number=1,
                    blocks=[
                        DocumentBlock(
                            reading_order_index=1,
                            block_type=BlockType.STAMP_SIGNATURE,
                            signature_data=signature,
                        )
                    ],
                )
            ],
            extracted_signatures=[signature],
        ),
    ]


def render(page: PageExtraction, scan: bool) -> Image.Image:
    image = Image.new("L", (900, 1100), 255)
    draw = ImageDraw.Draw(image)
    draw.font = ImageFont.load_default(size=29)
    y = 70
    for block in page.blocks:
        if data := block.table_data:
            draw.text((60, y), data.caption or "", fill=0)
            y += 55
            width = 780 // len(data.headers)
            rows: list[list[str | None]] = [[*data.headers], *data.rows]
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    x = 60 + j * width
                    draw.rectangle((x, y, x + width, y + 85), fill=220 if i == 0 else 255, outline=0, width=2)
                    if value == CENSORED_SENTINEL:
                        draw.rectangle((x + 14, y + 20, x + width - 14, y + 65), fill=0)
                    else:
                        draw.text((x + 14, y + 25), value or "", fill=0)
                y += 85
            y += 35
        elif card := block.credential_data:
            draw.rounded_rectangle((80, 150, 820, 590), radius=35, fill=235, outline=0, width=3)
            draw.rectangle((125, 230, 325, 490), fill=200)
            draw.ellipse((175, 260, 275, 370), fill=100)
            draw.pieslice((135, 375, 315, 570), 180, 360, fill=100)
            draw.multiline_text((365, 230), card.raw_ocr_text or "", spacing=38, fill=0)
        elif signature := block.signature_data:
            draw.line(
                [(130, 410), (210, 305), (160, 425), (250, 355), (226, 409), (295, 370), (280, 412), (410, 383)],
                fill=25,
                width=5,
            )
            draw.line((110, 440, 450, 440), fill=0, width=2)
            draw.text((130, 460), f"{signature.signer_name}\n{signature.signer_role_or_title}", fill=0)
            draw.ellipse((530, 290, 780, 540), outline=50, width=7)
            draw.ellipse((543, 303, 767, 527), outline=50, width=2)
            draw.text((655, 415), signature.stamp_text or "", anchor="mm", fill=50)

    if scan:
        image = image.rotate(2, fillcolor=255)
        image = image.point(lambda p: 70 + p // 2)
        rng = Random(page.page_number)  # noqa: S311 - reproducible scan noise
        for _ in range(6000):
            image.putpixel((rng.randrange(image.width), rng.randrange(image.height)), rng.randrange(256))
    return image


def pdf_bytes(case: DocumentExtractionResult, scan: bool) -> bytes:
    output = BytesIO()
    pages = [render(page, scan) for page in case.pages]
    pages[0].save(
        output,
        format="PDF",
        save_all=True,
        append_images=pages[1:],
        resolution=120,
        creationDate=None,
        modDate=None,
        title=case.document_id,
    )
    return output.getvalue()


def generate(output: Path, scan: bool) -> None:
    output.mkdir(parents=True, exist_ok=True)
    documents = []
    for case in cases():
        (output / case.filename).write_bytes(pdf_bytes(case, scan))
        expected = f"{case.document_id}.json"
        (output / expected).write_text(case.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
        documents.append({"id": case.document_id, "pdf": case.filename, "expected": expected})
    manifest = {"version": 1, "scan": scan, "documents": documents}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Directory for the PDFs, expected JSON files and manifest")
    parser.add_argument("--scan", action="store_true", help="Rotate pages, reduce contrast and add seeded noise")
    args = parser.parse_args()
    generate(args.output, args.scan)
