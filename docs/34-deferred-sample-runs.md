# Deferred sample runs

Live runs of the workbooks in `samples/extra` and `samples/multi_column_tests`,
2026-12-25, on commit `c1b84c7`. No application code was changed.

**Status:** the two large files were run on their first 100 rows and extrapolated;
the full runs wait for the owner's approval. The three multi-column workbooks have
**not been run**: the OpenAI key in `.env` is expired (HTTP 401,
`expired_secret_key`).

## How it was measured

`scripts/experiment_scale.py` builds its own workbook and cannot take an existing
file. A local driver, not committed, did the same steps on the real files: upload,
plan, approval, one run and the report, through the HTTP API in one process, with the
request, wait and time bounds raised through the environment variables of
`run_limits.py`.

- Without a working key the plans were the prepared ones from `demo/`, with the column
  names changed to those of the files. **Model calls: 0.** With a generated plan the
  model is called for planning only, not per row; that was not measured here.
- Mountains used the policy `verified_only`, as the interface does.
- Values were not compared with a reference. "Filled" means that the source confirmed
  a record, not that the value was checked.

## Large files: the first 100 rows

| | `large_city_distances_1000` | `large_mountain_elevations_5000` |
| --- | --- | --- |
| Run time | 5.5 s | 97.3 s |
| Model calls | 0 | 0 |
| Source requests | 53 (Open-Meteo) | 191 (Wikidata) |
| Retries, rate-limit waits | 0, 0 | 0, 0 |
| Rows filled | 55 | 82 |
| **Rows unresolved** | **45 (45 %)** | **18 (18 %)** |
| Reasons | 45 `AMBIGUOUS` (Berlin, Kyiv) | 15 `AMBIGUOUS` (Mount Fuji), 3 `PROVIDER_ERROR` |

**These rows do not represent the files.** The `QA_Guide` sheets show that the first
100 rows lie wholly in the block `repeated_core`. They hold 8 different places in each
file; the whole files hold 157 and 333 different name and country pairs, empty cells
included.

## What drives the cost

A found name is kept for the rest of a run and costs nothing when it repeats. A name
that is ambiguous or not found is not kept (`execution/memoization.py` retains
successes only), so every row that repeats it asks the source again. In the first 100
rows, Berlin and Kyiv took 47 of the 53 city requests.

To extrapolate, each different name of the later blocks was therefore run once: 139
city rows (13.0 s, 156 requests) and 57 mountain rows (291 requests). For the
fictional mountains (8 of 200), the fictional country and the empty cells only a few
examples were taken. The two mountain halves ran side by side, so their times are
less exact. Each row of the full file then got the outcome and cost of its name. For
the first 100 city rows this gives 53 requests, the number observed.

## Extrapolation to the full files

| | Cities, 1,000 rows | Mountains, 5,000 rows |
| --- | --- | --- |
| Linear from the first 100 rows | 55 s, 530 requests, 45 % unresolved | 81 min, 9,550 requests, 18 % unresolved |
| **By name (better estimate)** | **about 1 min, about 610 requests** | **about 1.5 to 2 h, about 11,000 to 13,000 requests** |
| Model calls | 0 with a prepared plan | 0 with a prepared plan |
| Rows already filled, skipped | 20 | 50 |
| **Rows unresolved, of those run** | **533 of 980 (54 %)** | **1,385 of 4,950 (28 %)** |
| of these, unresolved by design (invalid or missing input) | 100 | 450 |

Passing provider errors are not in the estimate and would add unresolved mountain
rows. About a quarter of the estimated mountain time is the single name Mount Fuji,
and about a fifth is Mont Blanc.

Neither full run fits the default bounds: both need more than 400 requests per source,
and the mountains need far more than 300 seconds. A stopped run leaves no partial
result, so a failure late in the mountains run loses all of it.

## Other observations

- **Large, well-known cities stay unresolved.** Berlin, Kyiv, New York, Los Angeles,
  San Francisco, Toronto, Beijing, Shanghai, Delhi, Singapore, Buenos Aires, Lima and
  Milan are all `AMBIGUOUS` with the correct country given. They go to Review, as
  designed; a choice there covers every row with that name.
- **Mount Toubkal is `NOT_FOUND`** in both runs that asked for it. The first result of
  a direct Wikidata search for this name is a hotel, "Mount Toubkal Lodge".
- **Passing Wikidata errors cost a row.** `PROVIDER_ERROR` came for K2, Mount Everest,
  Mount Fuji and two fictional names. All of them except Mount Fuji were asked again
  alone and gave a normal outcome. The run counted no transport failure and no retry,
  which fits an error message inside a successful HTTP answer
  (`_wikidata_api_failure`); the message itself is not in the report, so the cause is
  not confirmed.
- Invalid and missing input behaved as the `QA_Guide` asks: no value was written for
  the fictional names, the fictional country or the empty cells that were run.
  The block `preserve_existing_output` was not run.

## Multi-column workbooks

Not run yet. The files and the expected behaviour are in
[TEST_GUIDE.md](../samples/multi_column_tests/TEST_GUIDE.md).

| File | Result |
| --- | --- |
| `03_b2b_company_public_contacts.xlsx` | not run, key expired |
| `01_phones_multi_attributes.xlsx` | not run, key expired |
| `02_laptops_variant_sensitive.xlsx` | not run, key expired |

## Proposed issues

Text only; none has been created.

1. **`type:enhancement` Keep unresolved lookups for the rest of a run.** An ambiguous
   or not-found name is asked again for every row that repeats it. By the estimate
   above this is most of the time and requests of the mountains file. Keep these two
   outcomes within one job, and never a provider error. Done when a repeated ambiguous
   name costs one lookup per run and its rows still link to the same review item.
2. **`type:bug` Retry a Wikidata error that arrives in a successful answer.** Five
   lookups failed this way without a retry. First record the error code Wikidata
   returned, then retry the passing ones within the existing budget.
3. **`type:enhancement` Large cities are ambiguous although the country is given.**
   Decide whether the interface should offer a "most prominent match" policy for
   cities, marked in the audit, or a bulk choice in Review.
4. **`type:bug` "Mount Toubkal" is not found.** Check which candidates the search
   returns and whether the name without the generic word "Mount" should be tried.
5. **`type:enhancement` Say plainly that the model key has expired.** Planning answers
   `Planning failed after 1 completion attempts: COMPLETION_ERROR`, which does not tell
   the user to replace the key.
6. **`type:chore` Let `experiment_scale.py` take an existing workbook** with a range
   and an output column, so that such files need no separate driver.
