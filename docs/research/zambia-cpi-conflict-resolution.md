# Zambia CPI: conflict-resolution research (ten unresolved source observations)

Status: **research and documentation only.** No parser, manifest, storage, migration, API or UI code was changed, no data was imported and no conflict is resolved in code. Base: `main` at `fc46bc1` (CPI foundation merged). Normative context: `docs/research/zambia-cpi-inflation.md`, `docs/design/zambia-cpi-phase1-manifest.md` and the `zamstats_cpi_*` modules. The ten observations are exactly `KNOWN_CONFLICTS` in `apps/api/tests/test_zamstats_cpi_real_source.py`.

Research passes (section 2 has the detail):

- **Earlier research pass** (2026-11-22): 59 bulletins searched. Citations that come only from this pass (for example Vol 119 to 121, 192, 201, 213, 246, 249, 250, 271, 273, 282 and 283) are recorded as first-pass evidence. They were not re-fetched or re-read in the final pass.
- **Final verification pass** (2026-12-05): 17 named official PDFs were fetched again and their SHA-256 hashes re-checked; specific evidence items in them were re-read, together with the BoZ feed. Only the evidence rows actually re-read carry ✓ (convention below). This pass found new evidence for 2014-12 and changed the 2014-08 status (section 5.3).
- **Review remediation check** (2026-12-05): one further manifest PDF, Vol 177 (`zam-cpi-2018-01`), was fetched, hash-checked against its manifest pin, and its p3 chart and March 2017 table rows re-read, so that every decisive citation for 2017-03 is pinned (section 5.4).

**Marker convention.** `✓` is used only on individual evidence rows (and on evidence items named in the section 6 matrix). `✓` means this exact cited evidence item (its publication, page, series, month and value, or its quoted statement) was re-read during the final verification pass or the review-fix pass, against a re-fetched, hash-checked official file. An unmarked row is earlier-research-pass evidence that was not individually re-read in those passes, even if another page or another item on the same page of the same PDF was. The marker never applies to a whole publication or a whole page: a file being in the 17-PDF set, or a page being inspected, does not mark every citation from it.

## 1. Result

| | count |
|---|---|
| resolved by evidence (per-observation reviewed exceptions, **pending independent review and implementation**) | **6** |
| remain unresolved | **4** |
| total | **10** |

- Proposed exceptions: `index_all_items` 2013-02 = 127.32, 2014-02 = 136.96, 2017-03 = 193.78, 2018-05 = 209.83, 2019-02 = 220.87; `monthly_inflation_all_items` 2022-12 = 0.8.
- Unresolved: `index_all_items` 2014-08 and 2022-10; `index_food` 2023-08; `monthly_inflation_all_items` 2014-12.
- **No explicit revision marker exists for any of the ten.** The publisher does use `(®) Revised`, `(R) Revised` and `(*) Provisional` markers, but in the 17 re-verified bulletins they appear only on trade and national-accounts tables, never on a CPI cell (the two CPI pages that carry a marker, Vol 130 p27 and Vol 136 p22, carry it under a trade table printed on the same page). Nothing is resolvable under an explicit revision rule (Policy B).
- **No table is declared authoritative.** Which table carries the odd value changes by month (the Food/Non-Food table in 2014-02, 2014-08, 2019-02 and 2022-10; the annual table in 2013-02, 2017-03 and 2018-05). A global table-precedence rule (Policy A) is not justified.
- The six exceptions do **not** share one identical basis. Each is decided on its own evidence:
  - **Five index exceptions** (2013-02, 2014-02, 2017-03, 2018-05, 2019-02): a ZamStats release statement of the value agrees with the division composite table (C) in a pinned bulletin. The release statement is either a narrative sentence (2013-02, 2014-02) or clearly identified CPI-trend chart labels (2017-03, 2018-05, 2019-02). No printed release statement supports the competing value, and the competing source cells are preserved. Which index table carries the accepted cell differs from case to case.
  - **One monthly-inflation exception** (2022-12): the narrative of Vol 237 and the narrative of Vol 238 both state 0.8, and the later Vol 249 Table 8 prints `Dec-22 0.8`. This decision does not use the division composite index table. BoZ's 0.80 is a secondary cross-check only.
- Where a release statement is missing, or the release statements themselves disagree, the observation stays unresolved.
- **Evidence standard:** official narrative statements **or** clearly identified official chart labels may support a reviewed per-observation exception. A chart qualifies when its publication identity is known, its series identity is clear (titled CPI, `2009=100`), the month is unambiguous on its axis, the exact value is readable, and provenance (URL, hash, page) is recorded. Charts are **not** globally superior to tables, repeated charts in later bulletins are not independent measurements, and how ZamStats produces charts from tables is unknown.
- A resolution here is **a research classification with a stated basis, not permission to overwrite**. It needs independent review, an implemented registry and tests before any value is served. Source cells always stay.

## 2. Method and limits

- Sources: official ZamStats Monthly Bulletin PDFs from `www.zamstats.gov.zm` only, fetched one at a time, with no archive crawl, no OCR (every file has a text layer, read with `pdftotext -layout`), no Cloudflare bypass and no protected portal. Page numbers are 1-based PDF page numbers of the downloaded files. PDFs are not committed.
- First pass: 59 bulletins (the 14 manifest PDFs, 26 earlier research PDFs and 19 targeted additions around the disputed months). "N sampled bulletins" counts in section 5 come from that pass and describe the sample, not the 283-bulletin archive.
- Final verification pass: exactly 17 bulletins (Vol 130, 136, 140, 141, 152, 164, 167, 181, 182, 191, 235, 236, 237, 238, 245, 255, 261), fetched again and hash-checked, with specific evidence items re-read, plus the BoZ inflation feed, all on 2026-12-05. The other 42 bulletins of the first pass were **not** re-fetched; rows that cite them carry no ✓ and are first-pass evidence (pinned in appendix A or in the manifest). Rows from the 17 files that were not individually re-read also carry no ✓ (for example the Vol 237 Figure 4 labels, and the Vol 152 p24 rows for February 2013, February 2014 and August 2014).
- Review remediation check: Vol 177 (manifest `zam-cpi-2018-01`) fetched, hash-checked against the manifest pin and with the March 2017 chart point (p3) and table rows (p24, 25, 27) re-read; those evidence rows carry ✓ in 5.4.
- Table families: **A** = Food/Non-Food national index table (Total, Food CPI, Non-Food CPI; Annex 1.1 in later layouts; manifest family `vertical_labelled`); **B** = annual table (Annual CPI and Annual Inflation Rate; Annex 1.3; `annual_rows`); **C** = division composite table ("Index Numbers of Consumer Prices: Composite (2009 Weights)", later "Consumer Price Index by Division", Annex 1.2), All Items column; **P** = provincial index table (national total column); **S** = headline summary table (weight, latest three months' index, monthly and annual rates); **H** = release statements: the narrative sentence and the CPI-trend chart labels. Only A, B and the monthly tables are in the current manifest; C, P, S and H are corroborating evidence outside it.
- Parsed Decimal: every cited cell is a plain unsigned decimal printed to two places (indices) or one place (rates). The parsed `Decimal` is the printed string exactly (`"127.32"` -> `Decimal("127.32")`), so it is not repeated per row.
- Diagnostic arithmetic `((index_t / index_ref) - 1) x 100` on printed indices is reported but is **not** a resolution rule. Each bulletin notes "Inflation rates are computed using unrounded consumer price indices" (confirmed in Vol 130, 136, 140, 141, 152, 164 and 167).
- BoZ (`https://www.boz.zm/api/v1/views/inflation_rates`, fetched 2026-12-05, 201 rows, 99,359 bytes, SHA-256 `c54c80d43d6e8f5331d137ecbcbc4393101aaa4248f14d3111e1136f2f13e990`) carries rates only, with no index levels. It cannot cross-check an index conflict and never resolves a ZamStats conflict by itself.

## 3. Same-publication table roles (what the bulletins say about A, B, C and S)

- A is titled "Consumer Index Numbers of Consumer Prices - Food and Non-Food (National)" (Annex 1.1 later). B is "Consumer Price Indices (2009=100)" / "Consumer Price Indices and Annual Inflation" (Annex 1.3), with columns "Annual CPI" and "Annual Inflation Rate". C is "Index Numbers of Consumer Prices: Composite (2009 Weights)" / "Consumer Price Index by Division" (Annex 1.2).
- **No glossary entry, footnote, methodology note or cross-reference states that one of these tables is the authoritative All Items CPI.** The only methodological statement found is the unrounded-indices note. The tables are not described as copies of each other, and nothing explains why they differ, by 0.01 to 0.06 (or 0.80 in May 2018).
- A and B both print an "All Items" index, come from the same office and are republished unchanged for years, so repetition cannot show which is right. A's 136.92 for February 2014 appears in 19 sampled bulletins and B's 136.96 in 20.
- **Release statements (H) are different evidence**: "The overall index went up to X in <month>" and the CPI-trend chart labels state the month's CPI in the bulletin's headline section. In every **index** case below where an H statement exists, it equals the composite table (C) All Items value, whichever of A or B differs. (The 2022-12 monthly-rate exception has a different basis; see 5.10.) That is corroboration from two printed locations, not a declared precedence.
- **The headline summary table (S) is not treated as a release statement.** It usually matches A, B and C (checked: Dec 2013, Jun, Jul and Oct 2014, Jan 2015). But for December 2014 it prints 145.74 in two consecutive bulletins (Vol 140 p6, Vol 141 p5), while A, B and C print 145.70 in Vol 140, Vol 141 and Vol 152. So S can be the odd value out against all three structural tables, and it gives no basis on its own (see 5.3 and 5.9).
- **Chart labels**: in Vol 167, 181, 182 and 191, every CPI-trend chart label was checked against the same bulletin's tables. All of them appear there, except one 2015 point in Vol 167 (152.62) that predates the tables' range. No disagreement between a chart label and C was found. This shows consistency, not independence: whether the charts are drawn from the same tables is unknown.
- Table A is unstable over time: for October 2022 it prints 364.29 (Vol 235), 364.26 (Vol 236), then 364.29 (Vol 238 and later); for May 2018 it printed 209.08 in the month's bulletin (Vol 181) and 209.83 from Vol 182 on; its Food cell for August 2023 printed 440.45 through Vol 255 (Jun 2024) and 440.19 from Vol 261 (Dec 2024).

## 4. Classification vocabulary

- `explicit_revision`: the publisher marks or states that the earlier value was revised. None found.
- `silent_restatement`: a later publication prints a different value with no revision notice.
- `intra_publication_conflict`: two tables, or a table and a release statement, in one publication disagree.
- `isolated_transcription_candidate`: one value appears once or briefly, while release statements and other locations print another, with no correction notice.
- `unresolved`: evidence is insufficient to select a canonical value.
- Separate descriptive term, not a conflict class: **cross-structure discrepancy with unproven semantic equivalence**, a difference between a logical series and a different published structure (such as the Food aggregate vs the Food and Non-alcoholic Beverages division) that no source states to be the same statistic.

These classify evidence; none of them is a licence to overwrite.

## 5. Evidence matrices

"Role" is the cell's role in the current manifest (owner = canonical window, validation, or n/a = outside the manifest). "Chronology" orders the sampled bulletins. `✓` follows the evidence-row convention in section 1: the exact item on that row was re-read in the final or review-fix pass from a re-fetched, hash-checked file; an unmarked row was not individually re-read, even where the same PDF or page was.

### 5.1 `index_all_items` 2013-02: 127.32 (A, C) vs 127.30 (B): resolved 127.32

| publication (ref. month) | table / family | page | raw source text | role | note |
|---|---|---|---|---|---|
| Vol 119 (Feb 2013) | provincial summary | 6 | national total `127.3` (one decimal) | n/a | month's own bulletin prints one decimal only |
| Vol 120 (Mar 2013) | B | 34 | `2013 February 127.30 6.9` | n/a | first sampled appearance of 127.30 |
| Vol 121 (May 2013) | C / A | 27 / 28 | `February 127.32 123.13 117.33 ...` / `February 127.32 123.13 132.13` | n/a | first sampled appearance of 127.32 |
| Vol 130 (Feb 2014) ✓ | H narrative | 2 | "The overall index went up to 136.96 in February, 2014 from **127.32** in February, ..." | n/a | release statement of the year-ago index |
| Vol 130 ✓ | A / C / B | 20 / 21 / 26 | `127.32` / `127.32` / `2013 February 127.30 6.9` | n/a | same-publication conflict |
| Vol 152 (Dec 2015) | A `vertical_labelled` | 24 | `February 127.32 123.13 132.13` | **owner** | |
| Vol 164 (Dec 2016) ✓ | A / B `annual_rows` | 29 / 31 | `February 127.32 123.13 132.13` / `2013 February 127.30 6.9` | validation / validation | the manifest's same-publication conflict |

Repetition: A in 15 sampled bulletins, C in 12, B in 22, the narrative baseline once. BoZ: no index. Diagnostic: the 6.9 annual rate reproduces with either value. **Classification:** `intra_publication_conflict`; B is the odd table. **Status: resolved by reviewed exception, 127.32.** Basis: a later narrative states 127.32 as the February 2013 index, and C agrees. No printed statement supports 127.30. Accepted cell: `zam-cpi-2015-12` table A, `February 127.32 123.13 132.13`.

### 5.2 `index_all_items` 2014-02: 136.96 (B, C, H, S) vs 136.92 (A): resolved 136.96

| publication | table | page | raw source text | role | note |
|---|---|---|---|---|---|
| Vol 130 (Feb 2014) ✓ | H narrative | 2 | "The overall index went up to **136.96** in February, 2014 from 127.32 in February, 2013" | n/a | the month's own release statement |
| Vol 130 ✓ | S | 5 | `1000 135.08 136.32 136.96 0.9 0.9 0.5 7.1 7.3 7.6` | n/a | |
| Vol 130 ✓ | A | 20 | `February 136.92 132.36 142.24` | n/a | first appearance of 136.92 |
| Vol 130 ✓ | C / B | 21 / 27 | `February 136.96 132.36 131.65 ...` / `2014 February 136.96 7.6` | n/a | |
| Vol 152 (Dec 2015) | A | 24 | `February 136.92 ...` | **owner** | |
| Vol 164 (Dec 2016) ✓ | A / C / B | 29 / 30 / 31 | `136.92` / `136.96` / `136.96` | validation | same-publication conflict |

Repetition: A in 19 sampled bulletins (Vol 130 to Vol 191), B in 20, C in 13; A never changed. Diagnostic: 7.6 reproduces with either value. **Classification:** `intra_publication_conflict`, persistent across vintages. **Status: resolved by reviewed exception, 136.96.** Basis: the month's own narrative states 136.96 and C agrees. Accepted cell: `zam-cpi-2016-12` table B, `2014 February 136.96 7.6`.

### 5.3 `index_all_items` 2014-08: 143.46 (B, C, S) vs 143.52 (A): **unresolved**

| publication | table | page | raw | role |
|---|---|---|---|---|
| Vol 136 (Aug 2014) ✓ | S | 5 | `1000 141.48 142.57 143.46 0.4 0.8 0.6 7.9 8.0 8.0` | n/a |
| Vol 136 ✓ | A | 16 | `August 143.52 137.50 150.44` | n/a (first appearance) |
| Vol 136 ✓ | C / B | 17 / 22 | `August 143.46 137.39 137.53 ...` / `2014 August 143.46 8.0` | n/a |
| Vol 152 (Dec 2015) | A | 24 | `August 143.52 ...` | **owner** |
| Vol 164 (Dec 2016) ✓ | A / C / B | 29 / 30 / 31 | `143.52` / `143.46` / `143.46` | validation |

Vol 136 has no narrative sentence and no CPI-trend chart for the index (no "overall index" sentence was found anywhere in the file). A appears in 16 sampled bulletins, B in 17, C in 10. A's food and non-food columns weight to its own 143.52, which is not probative for chained indices.

**Status changed in the verification pass: unresolved** (the first pass proposed 143.46). The only headline element is S, and S demonstrably prints a value against all three structural tables (December 2014, section 3). Without a release statement, the remaining support for 143.46 is that B, C and S outnumber A. That is choosing by agreement count, the same reason 2022-10 stays unresolved. **Classification:** `intra_publication_conflict`. Missing: a narrative or chart statement of the August 2014 index, or an official note on A versus B/C.

### 5.4 `index_all_items` 2017-03: 193.78 (A, C, H, P) vs 193.74 (B): resolved 193.78

| publication | table | page | raw | role |
|---|---|---|---|---|
| Vol 167 (Mar 2017) ✓ | H chart "CONSUMER PRICE INDEX : March 2015 ‐ March 2017" | 2 | series `CPI ... 189.64 191.28 193.12 193.78`, last point on axis `Mar‐17`; axis label `193.78` | n/a |
| Vol 167 ✓ | A | 22 | `March 193.78 193.74 193.83` (Total, Food, Non-Food) | n/a |
| Vol 167 ✓ | C | 23 | `March 193.78 193.74 180.27 ...` (All Items, Food division, ...) | n/a |
| Vol 167 ✓ | B | 24 | `2017 March 193.74 6.7` | n/a |
| Vol 177 (Jan 2018) ✓ | H chart "Consumer Price Indices (CPI) and Annual Inflation Rates, January 2017- January 2018 (2009=100)" | 3 | `CPI 191.28 193.12 193.78 194.48 ...` under axis `Jan-17 Feb-17 Mar-17 ...` | n/a |
| Vol 177 ✓ | A / C / B | 24 / 25 / 27 | `March 193.78 193.74 193.83` / `March 193.78 193.74 180.27 ...` / `2017 March 193.74 6.7` | n/a |
| Vol 201 (Dec 2019) | B `annual_rows` | 32 | `2017 March 193.74 6.7` | validation |
| Vol 213 (Dec 2020) | A (Annex 1.1) `vertical_labelled` | 42 | `March 193.78 ...` | **owner** |

New in the verification pass: B's 193.74 is exactly the **Food** cell of the same month in A and C (Vol 167 p22, p23), which is consistent with a possible copying or column-shift error. This is a possible mechanism only, recorded as context and not as the basis. The source does not say how 193.74 arose. Diagnostic: 193.78 / 181.68 reproduces the printed 6.7; 193.74 gives 6.6 (non-probative). B prints 193.74 in 11 sampled bulletins and A prints 193.78 in 11; the provincial national total is 193.78 in Vol 189 to Vol 213. **Classification:** `intra_publication_conflict` in the month's own bulletin, persisting; the cross-publication view in the manifest (Vol 201 B vs Vol 213 A) is a symptom of it. **Status: resolved by reviewed exception, 193.78.** Decisive basis (all pinned and re-read): the Vol 167 chart (p2) and the Vol 177 chart (p3) label March 2017 as 193.78, and C in Vol 167 (p23) agrees; no printed release statement supports 193.74, which only B prints. Earlier-pass, non-decisive mention: the first pass also noted the same chart series in Vol 176 (Dec 2017). Vol 176's URL, size and hash were not recorded, so it is **not** part of the adjudication basis. Accepted cell: `zam-cpi-2020-12` Annex 1.1, `March 193.78`.

### 5.5 `index_all_items` 2018-05: 209.83 (C, H, A from Vol 182) vs 209.03 (B), plus 209.08 (A in Vol 181): resolved 209.83

| publication | table | page | raw | role |
|---|---|---|---|---|
| Vol 181 (May 2018) ✓ | H chart | 3 | `CPI 194.62 195.82 ... 207.62 208.93 209.83` | n/a |
| Vol 181 ✓ | A | 30 | `May 209.08 207.61 212.39` | n/a: a third value |
| Vol 181 ✓ | C / B | 31 / 32 | `May 209.83 207.61 188.47 ...` / `2018 May 209.03 7.8` | n/a |
| Vol 182 (Jun 2018) ✓ | H chart / A / C / B | 2 / 23 / 24 / 25 | `209.83` / `May 209.83 207.61 212.39` / `209.83` / `2018 May 209.03 7.8` | n/a (A now prints 209.83) |
| Vol 201 (Dec 2019) | B | 32 | `2018 May 209.03 7.8` | validation |
| Vol 213 (Dec 2020) | A (Annex 1.1) | 42 | `May 209.83 ...` | **owner** |

Diagnostic: 209.83 / 194.62 reproduces the printed 7.8; 209.03 gives 7.4, and the following year's printed 8.1 also reproduces only with 209.83 (non-probative). B kept 209.03 in 9 sampled bulletins (to Vol 236) and never changed; A changed once (209.08 to 209.83, with no notice) and kept the new value. **Classification:** `intra_publication_conflict`. Within it, the A cell is a `silent_restatement` of an `isolated_transcription_candidate` (209.08), and the B cell is an uncorrected persistent outlier. **Status: resolved by reviewed exception, 209.83.** Basis: the month's own chart labels (Vol 181 p3 ✓) and C (Vol 181 p31 ✓) state 209.83, and A has printed it from the next bulletin on (Vol 182 p23 ✓); only B prints 209.03. Accepted cell: `zam-cpi-2020-12` Annex 1.1, `May 209.83`.

### 5.6 `index_all_items` 2019-02: 220.87 (B, C, H, P) vs 220.88 (A): resolved 220.87

| publication | table | page | raw | role |
|---|---|---|---|---|
| Vol 191 (Feb 2019) ✓ | H chart | 3 | `CPI 204.91 ... 216.99 219.27 220.87` | n/a |
| Vol 191 ✓ | A / C / B | 25 / 26 / 27 | `February 220.88 217.70 224.53` / `February 220.87 217.70 ...` / `2019 February 220.87 7.8` | n/a |
| Vol 191 ✓ | P | 28 | `Feb-19 220.87 214.93 ...` | n/a |
| Vol 192 (Mar 2019), Vol 201 (Dec 2019) | H chart | 3 | `... 219.27 220.87 223.29 ...` | n/a |
| Vol 201 | B | 32 | `2019 February 220.87 7.8` | validation |
| Vol 213 (Dec 2020) | A (Annex 1.1) | 42 | `February 220.88 ...` | **owner** |

A prints 220.88 in 9 sampled bulletins (to Vol 238); B prints 220.87 in 11 (to Vol 246). Diagnostic: both reproduce 7.8. **Classification:** `intra_publication_conflict`, persistent; the difference is 0.01. **Status: resolved by reviewed exception, 220.87.** Decisive basis: the month's own chart labels (Vol 191 p3 ✓) agree with C (Vol 191 p26 ✓), with P and B also at 220.87; only A prints 220.88. The same chart value in Vol 192 and Vol 201 is first-pass evidence (pinned) and repeats the series; it is not counted as independent. Accepted cell: `zam-cpi-2019-12` table B, `2019 February 220.87 7.8`.

### 5.7 `index_all_items` 2022-10: 364.26 (B, C, P; A in Vol 236) vs 364.29 (A elsewhere): **unresolved**

| publication | table | page | raw | role |
|---|---|---|---|---|
| Vol 235 (Oct 2022) ✓ | A / C / B / P | 36 / 37 / 38 / 39 | `October 364.29 391.96 332.42` / `364.26` / `2022 October 364.26 9.7` / `Oct-22 364.26` | n/a |
| Vol 236 (Nov 2022) ✓ | A / C / B / P | 26 / 27 / 28 / 29 | `October 364.26 391.96 332.42` / `364.26` / `364.26` / `364.26` | n/a (A prints 364.26 here) |
| Vol 238 (Jan 2023) ✓ | A / C / B / P | 24 / 25 / 26 / 27 | `October 364.29 391.96 332.42` / `364.26` / `364.26` / `364.26` | n/a |
| Vol 249 (Dec 2023) | A / B | 50 / 52 | `364.29` / `364.26` | **owner** / validation |
| Vol 273 (Dec 2025) | A / B | 25 / 27 | `364.29` / `364.26` | validation |
| Vol 282, Vol 283 (2026) | B (Annex 1.3) | 30 / 25 | `364.26` | validation |

The 2022 layout has no CPI-trend chart, and no narrative sentence or summary table states the October 2022 index in Vol 235 or Vol 236 (the only `364.2x` strings in either file are the table rows above). A prints 364.29 in 9 sampled bulletins but 364.26 once, so A is not stable even against itself. Diagnostic: both reproduce 9.7. **Classification:** `intra_publication_conflict`, with a vintage-unstable A cell. **Status: unresolved.** Missing: a release statement of the October 2022 index, or an official note on A versus B/C. The structural tables alone (C, B and P all at 364.26) would amount to choosing by agreement count.

### 5.8 `index_food` 2023-08: 440.45 vs 440.19 (both Food aggregate cells, different vintages): **unresolved**

| publication (ref. month) | table | page | raw | role |
|---|---|---|---|---|
| Vol 245 (Aug 2023) ✓ | A (Food CPI column) | 22 | `August 404.45 440.45 363.37` | n/a |
| Vol 245 ✓ | C (division 1, Food and Non-alcoholic Beverages; a different structure, **not** an observation of `index_food`) | 23 | `August 404.45 440.19 292.65 ...` | n/a |
| Vol 246, 249, 250 | A / C | 32-33, 50-51, 23-24 | A `440.45`; C `440.19` | Vol 249 A **owner** |
| Vol 255 (Jun 2024) ✓ | A / C | 24 / 25 | `August 404.45 440.45 363.37` / `Aug 404.45 440.19 ...` | n/a |
| Vol 261 (Dec 2024) ✓ | A / C | 26 / 27 | `August 404.45 440.19 363.37` / `Aug 404.45 440.19 ...` | n/a |
| Vol 271, 273, 282, 283 | A / C | | A `440.19`; C `440.19` | Vol 273, 283 A validation |

The A Food cell changed **once**, between Vol 255 (Jun 2024) and Vol 261 (Dec 2024), and has printed 440.19 since; no notice accompanies the change. C never printed 440.45. No narrative or chart states a Food index.

New in the verification pass: in every other month checked, A's Food cell equals C's division-1 cell in the same bulletin (Feb 2014 132.36, Mar 2017 193.74, May 2018 207.61, Feb 2019 217.70, Oct 2022 391.96). The two cells coincide in every month checked, but coincidence is not equivalence. But no source states that the aggregate Food index *is* the Food and Non-alcoholic Beverages division (the research keeps them apart, and the weights, 534.85, match without that being stated), so the identity is an empirical pattern, not publication semantics. Diagnostic: 440.19 weights with Non-Food to 404.46 and 440.45 to 404.60, against a printed total of 404.45 (non-probative). **Classification:** the established conflict is a **cross-publication disagreement between Food aggregate source cells**: A prints 440.45 from Vol 245 to Vol 255 and 440.19 from Vol 261 on, with no notice (`silent_restatement`). The A-vs-C difference inside Vol 245 to Vol 255 is recorded separately as a **cross-structure discrepancy with unproven semantic equivalence**. It is not an `intra_publication_conflict`, because the division series is not treated as another observation of the logical Food index unless ZamStats establishes that equivalence. **Status: unresolved.** Missing: an official statement that the aggregate Food index equals the division index, or a correction notice. If reviewers accept the empirical identity as publication semantics, this becomes the strongest candidate for a reviewed exception (440.19).

### 5.9 `monthly_inflation_all_items` 2014-12: 0.7 vs 0.8: **unresolved**

| publication | table / family | page | raw source text | role |
|---|---|---|---|---|
| Vol 140 (Dec 2014) ✓ | H narrative | 4 | total monthly inflation "...in December, 2014 increased to **0.7**" | n/a |
| Vol 140 ✓ | monthly table `vertical_labelled` | 5 | `December 0.7 1.3 0.2` | **owner** |
| Vol 140 ✓ | **S** | 6 | `1000.00 144.00 144.63 145.74 0.1 0.4 **0.8** 7.9 8.1 7.9` | n/a |
| Vol 140 ✓ | A / C / B | 20 / 21 / 27 | `December 145.70 140.30 151.92` / `December 145.70 ...` / `2014 December 145.70 7.9` | n/a |
| Vol 141 (Jan 2015) ✓ | H narrative | 4 | "...in January 2015 decreased to 0.7 percent compared to **0.8** percent recorded in December, 2014" | n/a |
| Vol 141 ✓ | monthly table / S | 4 / 5 | `December 0.8 1.3 0.2` / `1000.00 144.63 145.74 146.76 0.4 0.8 0.7 ...` | n/a |
| Vol 141 ✓ | A / C / B | 19 / 20 / 26 | `145.70` in all three | n/a |
| Vol 152 (Dec 2015) ✓ | monthly table `horizontal_13` / headline table | 5 / 6 | `Dec-14 ... Total 0.8, Food 1.3, Non-Food 0.2` / `All items 0.8 0.7 0.3 ...` | validation |
| Vol 152 ✓ | A / C / B | 24 / 25 / 31 | `December 145.70 140.30 151.92` / `145.70` / `2014 December 145.70 7.9` | n/a |

New in the verification pass: **Vol 140 already contradicts itself.** Its narrative and monthly table print 0.7, while its own summary table prints 0.8, next to a December index of 145.74 that no structural table prints (A, B and C print 145.70 in Vol 140, 141 and 152). From Vol 141 on, every location prints 0.8, and the Vol 141 narrative restates it explicitly. Food (1.3) and Non-Food (0.2) are identical everywhere; only the Total differs.

Diagnostic only: 145.74 / 144.63 gives +0.77% (rounds to 0.8) and 145.70 / 144.63 gives +0.74% (rounds to 0.7), so each printed rate is consistent with one of the two printed indices. The rates are computed from unrounded indices, so this does not decide anything.

BoZ: December 2014 monthly `0.70` (row "Inflation Rates - December 2014"); January 2015 `0.70`. BoZ agrees with the first-printed value; it is recorded but cannot decide.

**Classification:** `intra_publication_conflict` (Vol 140: narrative and monthly table vs summary table), then `silent_restatement` (Vol 141 onward, with a narrative restatement but no revision notice). **Status: unresolved.** The release statements themselves disagree (Vol 140 narrative 0.7, Vol 141 narrative 0.8), so the H basis cannot apply. Missing: a revision notice, the unrounded indices, or an explanation of 145.70 vs 145.74.

Side finding: the December 2014 **index** also has two printed values (145.70 in A/B/C; 145.74 in S). It is not among the ten because S is not parsed by the manifest. If S is ever parsed, an eleventh conflict appears.

### 5.10 `monthly_inflation_all_items` 2022-12: 1.1 vs 0.8: resolved 0.8

| publication | table / family | page | raw | role |
|---|---|---|---|---|
| Vol 237 (Dec 2022) ✓ | H narrative | 12 | "Overall Monthly Inflation Rate Increased to **0.8** Percent"; "The overall monthly inflation for December 2022 was recorded at 0.8 percent compared with 0.7 ..." | n/a |
| Vol 237 | H Figure 4 data labels | 12 | `... 0.8 0.8 0.8 ...` (no 1.1) | n/a |
| Vol 237 ✓ | Table 8 `horizontal_13` | 13 | `Total 1,000.00 0.6 2.6 1.7 0.8 0.7 0.8 0.9 0.4 0.3 -0.4 0.2 0.7 1.1` | **owner** |
| Vol 237 ✓ | Table 8 Food row | 13 | `Food 534.85 0.7 3.1 1.9 0.9 1.1 0.9 1.2 0.3 0.4 -0.2 0.4 0.9 0.5` | n/a |
| Vol 238 (Jan 2023) ✓ | H narrative | 8 | "The overall monthly inflation for January 2023 was recorded at 2.1 percent compared with **0.8** percent the previous month." | n/a |
| Vol 238 ✓ | Table 5 | 8 | `Total 1,000.00 2.6 1.7 0.8 0.7 0.8 0.9 0.4 0.3 -0.4 0.2 0.7 1.1 2.1` | n/a |
| Vol 249 (Dec 2023) | Table 8 | 12 | `Dec-22 0.8` | validation |

BoZ: December 2022 monthly `0.80`, with Food `0.50` and Non-Food `1.10` (matching ZamStats' component cells). Diagnostic: printed indices Nov 366.79 and Dec 369.60 (Vol 237 p29 to p32) give +0.77%. In Vol 237 the Food cell is 0.5 and the Non-Food cell 1.1, so the Total cell of 1.1 repeats the Non-Food value. The narrative in both bulletins that print the table, and the chart, state 0.8; the two tables print 1.1; the later table and BoZ print 0.8. **Classification:** `intra_publication_conflict` (narrative vs table, in Vol 237 and in Vol 238) and `isolated_transcription_candidate` (the Total cell). **Status: resolved by reviewed exception, 0.8.** Basis (monthly-rate exception, distinct from the index exceptions): the Vol 237 narrative (p12 ✓) and the Vol 238 narrative (p8 ✓) state 0.8, and the later Vol 249 Table 8 (first-pass evidence; manifest-pinned `zam-cpi-2023-12`) prints `Dec-22 0.8`. The decision does not use the division composite index table. The Vol 237 Figure 4 labels (first pass) and BoZ's 0.80 are recorded as secondary only; neither is relied on. Accepted cell: `zam-cpi-2023-12` Table 8, `Dec-22 0.8`. This preserves the known 1.1 / 0.8 disagreement as source evidence; the 1.1 cells are not deleted.

## 6. Consolidated matrix

| series | month | manifest cells in conflict (role, family) | candidates (where printed) | release statement (H) | BoZ | classification | status | basis |
|---|---|---|---|---|---|---|---|---|
| index_all_items | 2013-02 | z2016-12 A 127.32 vs B 127.30 (validation; `vertical_labelled` / `annual_rows`); z2015-12 A owner | 127.32 (A, C, H) / 127.30 (B) | Vol 130 narrative 127.32 | n/a | intra | **resolved 127.32** | H narrative + C |
| index_all_items | 2014-02 | z2016-12 A 136.92 vs B 136.96; z2015-12 A owner | 136.96 (B, C, S, H) / 136.92 (A) | Vol 130 narrative 136.96 | n/a | intra | **resolved 136.96** | H narrative + C |
| index_all_items | 2014-08 | z2016-12 A 143.52 vs B 143.46; z2015-12 A owner | 143.46 (B, C, S) / 143.52 (A) | none | n/a | intra | unresolved | only S, shown unreliable |
| index_all_items | 2017-03 | z2019-12 B 193.74 (validation) vs z2020-12 A 193.78 (owner) | 193.78 (A, C, P, H) / 193.74 (B = Food cell) | charts Vol 167 ✓, 177 ✓ | n/a | intra (persisting) | **resolved 193.78** | H chart + C (Vol 167) |
| index_all_items | 2018-05 | z2019-12 B 209.03 vs z2020-12 A 209.83 | 209.83 (C, H, A from Vol 182) / 209.03 (B) / 209.08 (A, Vol 181) | chart Vol 181, 182 | n/a | intra + A silent_restatement | **resolved 209.83** | H chart + C |
| index_all_items | 2019-02 | z2019-12 B 220.87 vs z2020-12 A 220.88 | 220.87 (B, C, P, H) / 220.88 (A) | chart Vol 191 ✓ (repeated in 192, 201, first pass) | n/a | intra | **resolved 220.87** | H chart + C (Vol 191) |
| index_all_items | 2022-10 | z2023-12 A 364.29 (owner) vs B 364.26; z2025-12 same | 364.26 (B, C, P, A in Vol 236) / 364.29 (A) | none | n/a | intra, A unstable | unresolved | no H |
| index_food | 2023-08 | z2023-12 A 440.45 (owner) vs z2025-12, z2026-10 A 440.19 | Food aggregate (A): 440.45 to Vol 255, 440.19 from Vol 261 (C division 440.19 is a separate structure) | none | n/a | cross-publication disagreement of aggregate cells (silent_restatement); A-vs-C cross-structure discrepancy, equivalence unproven | unresolved | no H; A = C equivalence not stated |
| monthly_inflation | 2014-12 | z2014-12 0.7 (owner, `vertical_labelled`) vs z2015-12 0.8 (`horizontal_13`) | 0.7 (Vol 140 narrative, table) / 0.8 (Vol 140 S, Vol 141 all, Vol 152) | narratives disagree | 0.70 | intra + silent_restatement | unresolved | H conflicts with itself |
| monthly_inflation | 2022-12 | z2022-12 Table 8 1.1 (owner) vs z2023-12 0.8 | 0.8 (narratives, chart, later table) / 1.1 (Tables, Vol 237, 238) | narratives 0.8 in Vol 237 ✓ and Vol 238 ✓ | 0.80 (cross-check only) | intra + isolated_transcription_candidate | **resolved 0.8** | two narratives + Vol 249 Table 8 (no C) |

Explicit revision marker: none for any row.

## 7. Policy assessment

- **Policy A (explicit source hierarchy): not justified.** No source declares a table authoritative, the odd table changes from month to month, A is itself unstable, and S (the most "headline" table) is demonstrably fallible.
- **Global latest-publication / revision rule: not justified.** Later vintages sometimes keep a disputed value (2014-02 A, 2018-05 B) and sometimes change it silently (2014-12, 2023-08), so "latest wins" would be choosing by recency.
- **Policy B (explicit revision rule): not applicable.** No explicit revision marker exists for any of the ten. The later restatements (2014-12, 2023-08 food, 2018-05 A cell) are silent.
- **Policy C (per-observation reviewed exceptions): justified for six**, each only on its own basis in section 5. For the five index exceptions, a release statement (narrative sentence or clearly identified chart labels) agrees with C, and no printed release statement supports the alternative. For 2022-12 monthly inflation, two bulletins' narratives and the later Vol 249 Table 8 agree; C plays no part. This is deliberately not a global rule. Release statements exist only for some months (narrative index sentences only in some layouts; CPI-trend charts roughly Vol 167 to Vol 201, not in the 2022 layout), and they can disagree with each other (2014-12). Each exception names its accepted cell.
- **Policy D (remain unresolved): the right outcome for four** (2014-08 index, 2022-10 index, 2023-08 food index, 2014-12 monthly inflation). Each would be "resolved" by one of the rules ruled out (newer value, more frequent value, recomputation, agreement with another table, BoZ agreement); none of those is used.
- **A global rule is not justified; per-observation exceptions are safer.** The six exceptions do not share a direction (three accept A, two accept B, one accepts the later bulletin), so any table-based or vintage-based global rule would be wrong for some of them, and it would also silently decide the four unresolved ones.

## 8. Conceptual resolution registry (documentation only; not implemented)

One reviewed record per logical key, kept separate from the immutable source evidence:

```text
metric, category, reference_month                  (logical key)
resolution_kind                                    reviewed_exception | explicit_revision | unresolved
accepted_manifest_key, accepted_table_id           the accepted source cell (source evidence untouched)
accepted_source_text                               exact printed text of the accepted cell, e.g. "2014 February 136.96 7.6"
accepted_value                                     Decimal parsed from accepted_source_text (derived, never stored alone)
rejected_cells                                     the disagreeing cells it does not accept (manifest key, table, source text)
evidence_summary                                   supporting statements (publication, page, raw text) and diagnostic notes
evidence_publication_hashes                        SHA-256 of every publication cited, so references stay verifiable
reviewer, reviewed_at, review_note
supersedes_id                                      a later reviewed decision may replace this one; history is kept
```

Requirements: resolutions never delete or overwrite a source cell; every decision is auditable and replaceable by a later reviewed decision; an `unresolved` key is never served as a value; the registry stores the accepted source text and evidence, never only a number. A resolution that points at a cell outside the manifest (none of the six do) would need that publication added to the manifest first.

## 9. Storage-design implications (for the later storage slice; no schema here)

The schema must support:

- immutable source observations (exact source text, `Decimal`, sign notation and the negative-zero flag, such as a printed `(0.0)` or `-0.4`);
- several observations for one logical key;
- publication vintage, and source table and page identity;
- a canonical-resolution record with a status (`resolved` / `unresolved`), the accepted-evidence reference, the resolution method, the reviewer and a review note;
- an unresolved key exposed as "unresolved" rather than as a value.

Evidence that is not a parsed cell (narrative, chart, summary table) can only be cited by publication hash, page and quoted text, so the registry's evidence field must be free text plus verifiable references.

## 10. Real-import gate

Three separate concerns:

- **Immutable source-evidence persistence**: storing every parsed source cell, including all conflicting cells, may be possible in a later storage slice even while conflicts remain, because it selects nothing.
- **Canonical resolution / materialization**: must not select a value for an unresolved logical key. Only reviewed registry decisions may designate an accepted cell.
- **API serving**: must never silently serve one conflicting source value as canonical; an unresolved key is shown as unresolved or "—".

No real import is authorized by this research branch.

- **Four observations remain unresolved**, so a controlled full Phase 1 real import stays **blocked for canonical storage**, unless the storage design preserves the unresolved canonical state and never serves or selects a value for those four keys.
- Even for the six proposed exceptions, real import is **not** approved: the policy must first pass independent review and be implemented and tested (registry, accepted-cell references, completeness and readiness gates).
- No conflicting source cell may be deleted or overwritten by any implementation of this research.

## 11. Open evidence that would settle the unresolved four

- 2014-08: a narrative or chart statement of the August 2014 index (for example in a 2014 or 2015 bulletin's text), or a ZamStats note on the Food/Non-Food table versus the annual and division tables.
- 2022-10: a release statement of the October 2022 index in another ZamStats publication, or a ZamStats note on the Annex 1.1 versus 1.2/1.3 difference.
- 2023-08 food: an official statement that the aggregate Food index equals the Food and Non-alcoholic Beverages division, or a correction notice for the Annex 1.1 change between the June and December 2024 bulletins.
- 2014-12 monthly: a revision notice, the unrounded indices, or an explanation of the December 2014 index printed as both 145.70 and 145.74.

A written clarification from ZamStats would settle all four at once.

## Appendix A. Official bulletins inspected (PDFs not committed)

Official public URLs on `www.zamstats.gov.zm`, fetched sequentially with an anonymous research User-Agent. All have a text layer.

This appendix records **file and page verification**, not evidence-item verification. "Re-fetched" = the file was downloaded again on 2026-12-05 and its SHA-256 matched (final pass or review-fix pass). "Pages inspected" = pages opened for the cited evidence, in the final pass for re-fetched files and in the first pass otherwise. Inspecting a page does **not** mean every evidence item on it was re-read. Evidence-item verification is shown only by `✓` on the evidence rows in section 5. Notable cases: on Vol 152 p24 only the December 2014 row (`December 145.70 140.30 151.92`, 5.9) was re-read; the February 2013, February 2014 and August 2014 rows cited in 5.1 to 5.3 are first-pass evidence. On Vol 237 p12 the narrative was re-read; the Figure 4 labels are first-pass evidence.

Additional to the manifest:

| reference | URL | size (bytes) | SHA-256 | re-fetched | pages inspected |
|---|---|---|---|---|---|
| 2013 February | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-119-2013-The-Monthly-February.pdf` | 1,808,798 | `796d75400c10078f5f4eac1b2d84d274c245b42f799dad02052e2ac7f6e56bc5` | no (first pass) | 6 |
| 2013 March | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-120-2013-The-Monthly-March.pdf` | 748,413 | `3522d5374c58434ca8579c0e1479bc9d3809d6781048a31ba2acceef889479f3` | no (first pass) | 34 |
| 2014 February | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-130-2014-The-Monthly-February-final.pdf` | 750,948 | `5ff7c6d9788f9794756a8b7786e958873134281d5f3cf753e9b6695a724826e6` | yes | 2, 5, 20, 21, 26, 27 |
| 2014 March | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-131-2014-The-Monthly-March.pdf` | 1,274,659 | `d6484d5d9fa14d88c68c6fb1a6874820b872315c7fbc1082c0aabcd12cfb9d60` | no (first pass) | none cited |
| 2014 August | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-136-2014-The-Monthly-August.pdf` | 1,899,828 | `81d7f9825c7b2d764491574d3ee34c0befae0340665113c7e931f6cd1479c414` | yes | 5, 16, 17, 22 |
| 2014 September | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-137-2014-The-Monthly-September.pdf` | 1,987,701 | `40771d9c7eff0ebc713ab9d5a7752ececf35b27790841aaf3344d47fc1f9bea8` | no (first pass) | none cited |
| 2015 January | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-141-2015-The-Monthly-January.pdf` | 626,837 | `d631e7a20159a35a6f911be88cead06e0d67f86907a7c6d844968a3d82f7b5e7` | yes | 4, 5, 19, 20, 26 |
| 2017 March | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-167-2017-The-Monthly-March.pdf` | 514,965 | `8b3ec65b46235ad3f9d23ab06b314137b7442cd3a107fd8864b2f2035f3ca08e` | yes | 2, 22, 23, 24 |
| 2017 April | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-168-2017-The-Monthly-April.pdf` | 2,140,184 | `87bd8b1d5b68b3726fe677267df842b837d4513abe5c9e1ecddbdad43afcc11b` | no (first pass) | none cited |
| 2018 May | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-181-2018-The-Monthly-May.pdf` | 2,449,025 | `5d725be80372964636db71739f858ae4ff2edbc18a7b41325fb27597350566d0` | yes | 3, 30, 31, 32 |
| 2018 June | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-182-2018-The-Monthly-June.pdf` | 1,941,147 | `decec65182e01c1e46adeda0f475d7fa0a6b4989d7a801692f56b21bc2a2e85a` | yes | 2, 23, 24, 25 |
| 2019 February | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-191-2019-The-Monthly-February.pdf` | 594,105 | `172312bae995781305b253e517f9cc48f995e86488cbde985b2c4be7d4ced620` | yes | 3, 25, 26, 27, 28 |
| 2019 March | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-192-2019-The-Monthly-March.pdf` | 550,711 | `0c2d75c93f4465f383c183f2fa592596cc727df558d1c2abb9d595fef2e6801a` | no (first pass) | 3 |
| 2022 October | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-235-of-2022-The-Monthly-October.pdf` | 2,254,992 | `e10e4eb622c37267943c49edaa83cf0d6a874f743f7b55f0a9cfb59ce592f0f0` | yes | 36 to 39 |
| 2022 November | `https://www.zamstats.gov.zm/wp-content/uploads/2023/12/Vol-236-of-2022-The-Monthly-November.pdf` | 3,845,912 | `d44a10c7a1c0f5e8e3865509baf3f6be402f4290540ab17de41399eb66f6ab06` | yes | 26 to 29 |
| 2023 January | `https://www.zamstats.gov.zm/wp-content/uploads/2023/11/Vol-238-of-2023-The-Monthly-January.pdf` | 2,470,351 | `91ef5cbbdb976279d96aa9cef4171f880332ecc5ce9103885594270a9fc3cecb` | yes | 8, 24 to 27 |
| 2023 August | `https://www.zamstats.gov.zm/wp-content/uploads/2023/11/Vol-245-of-2023-The-Monthly-August.pdf` | 1,644,750 | `612cfc276b99693cd97d22f71e62e4928775f0aaf22af0b68207278d6502d84d` | yes | 22, 23, 24 |
| 2023 September | `https://www.zamstats.gov.zm/wp-content/uploads/2023/11/Vol-246-of-2023-The-Monthly-September-1.pdf` | 1,165,793 | `b4c41d2a0ba0f52345db72575c8066e4db6f8b336755799e87f1e1ea09effa76` | no (first pass) | 32, 33 |
| 2024 January | `https://www.zamstats.gov.zm/wp-content/uploads/2024/07/Vol_250_of_2024_The_Monthly_January.pdf` | 2,308,667 | `9c4bd7902bcb84bf47ce50324669afb14a155a8adccff5ef0271466099149740` | no (first pass) | 23, 24 |
| 2024 June | `https://www.zamstats.gov.zm/wp-content/uploads/2024/07/Vol_255_of_2024_The_Monthly_June.pdf` | 2,681,602 | `7f53591aedf790b586ba4d1d6c3510d58ee4440f5a9aef951681e963be519ccc` | yes | 24, 25 |

Manifest PDFs re-fetched and hash-checked (file check only; URLs, sizes and hashes pinned in `zamstats_cpi_source.py`), with the pages inspected: Vol 177 (`zam-cpi-2018-01`, 2,231,554 bytes, `e3ebbcf7a87020f2df0b79b60fe96262580187054388a3dabdbcbe5a23f0407e`, pages 3, 24, 25, 27; review remediation check), Vol 140 (`zam-cpi-2014-12`, pages 4 to 6, 20, 21, 27), Vol 152 (`zam-cpi-2015-12`, pages 5, 6, 24, 25, 31), Vol 164 (`zam-cpi-2016-12`, pages 29 to 31), Vol 237 (`zam-cpi-2022-12`, pages 12, 13, 29 to 32), Vol 261 (`zam-cpi-2024-12`, pages 26, 27). The other manifest PDFs and the 26 earlier research PDFs were searched in the first pass only. Vol 176 (Dec 2017) was seen in the first pass but its URL, size and hash were not recorded; it is not used as decisive evidence anywhere.
