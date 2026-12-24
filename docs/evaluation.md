# Scoring synthetic documents

`score_case` compares two extraction results. It returns counts for three stages.

- `model` compares raw page blocks by page number and by table or card order within the page.
- `joiner` runs the service postprocessor on the expected pages and compares its output with the answer.
- `end_to_end` compares the actual unified tables and collected cards with the answer.

A failing control shows a postprocessing error on known inputs. A passing control cannot rule out a
joiner problem on unexpected model output. Raw scores do not check continuation hints.

## Run from the repository root

Run `uv run python -m scripts.evaluate --control-only` for the offline control. This is also the
default without arguments. It checks postprocessing on the six known answers. It does not render
pages, need a key, or measure model accuracy.

To send synthetic pages to the configured provider, set a positive cumulative call limit explicitly.
The clean dataset has seven pages. For example, these commands start with one page and then
allow up to six more attempts in the same run.

```sh
uv run python -m scripts.evaluate --run clean --max-calls 1
uv run python -m scripts.evaluate --run clean --max-calls 7
```

Use `--scan` with a separate run name for rotated, noisy pages. The runner creates the same PDFs
as the dataset generator in memory and renders them with the service converter. Each attempt
uses one call to the page extractor with retries disabled at the service level. The limit counts
these attempts, including failures and interrupted calls. It does not measure tokens or cost.
A new run name starts a separate budget. Default names are `control` and `live`.

The runner saves the reservation before each call and the extracted page after success. It
replaces the checkpoint atomically in ignored `tmp/evaluation/<run>.json`. Keep that file private.
Resume with the same name and settings. Completed pages are reused. Failed pages can be tried
again if budget remains. A changed dataset, system prompt, model, endpoint or rendering configuration
requires a new name. The runner checks only the system prompt with `prompt_sha256`. Choose a new
run name yourself after changing the page prompt or code. If a hard stop leaves a `.lock` file,
verify that the process has exited before removing that lock. Keep the checkpoint.

Read `docs/results/<run>.json` for the settings, calls, coverage, per-case counts and totals.
Live reports separate configured settings from the arguments requested from the provider client.
A null requested value means the service omitted that argument. The provider can still apply its
own defaults. Local configuration errors stop the run without spending a call. Provider rejections
after a request count as failed attempts.

An incomplete run marks attempted pages without a saved result as failed and unattempted pages
as pending. Only complete documents contribute to model and end-to-end scores. The control covers
every case. Compare coverage before comparing scores. Ratios use null for an empty denominator.

## Clean dataset results

In the [Gemini report](results/gemini-clean.json), `gemini-3.5-flash-lite` processed all seven
pages of six clean synthetic documents in seven attempts. All 87 raw table cells and all 81
unified cells matched, including headers. Joining removed three repeated inventory headers and
the repeated Team column (one header and two team names). All four card fields, one redaction
and two joins matched. There were no extra redactions or joins.

This small run does not measure accuracy on scans or real documents. Signatures were not graded.
To repeat the live evaluation, configure the same model and settings shown in the report and
choose a fresh run name. Results can vary.

```sh
uv run python -m scripts.evaluate --run gemini-clean-repeat --max-calls 7
```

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
