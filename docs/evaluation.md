# Scoring synthetic documents

`score_case` compares two extraction results. It returns counts for three stages.

- `model` compares raw page blocks by page number and by table or card order within the page.
- `joiner` runs the service postprocessor on the expected pages and compares its output with the answer.
- `end_to_end` compares the actual unified tables and collected cards with the answer.

A failing control shows a postprocessing error on known inputs. A passing control cannot rule out a
joiner problem on unexpected model output. Raw scores do not check continuation hints.

## Counts

Sum counts across documents before dividing. A zero denominator means the metric does not apply.

- Cell accuracy is correct cells divided by all positions in either result. Compare exact values by
  table order, row and column. Headers count as row zero. A missing position differs from a null cell.
  Insertions can shift later matches.
- Card field accuracy uses the same rule by card order and named field. Ignore null fields, raw OCR
  and the card flag. Extra populated fields count as errors.
- Redaction recall is correct markers divided by expected markers. Precision divides correct markers
  by correct plus false markers. Only the exact sentinel in the right cell or card field counts.
  Moving a marker creates a miss and a false detection. The document flag gives no credit.
- Join recall is correct fragment pairs divided by expected pairs. False joins count unexpected pairs.
  For each reference fragment, keep distinct nonempty body values unique to that fragment, excluding
  redactions. A unified table represents the fragment if it contains a strict majority of these values.
  Count each pair represented together once. Apply this rule to both the answer and the output.
  It tolerates a typo and ignores generated IDs. It cannot distinguish fragments with identical values,
  and heavy transcription errors can hide joins. Cell scores cover placement and dropped content.

These metrics target the version 1 dataset. They do not grade signatures, captions or prose.
