Francis combines participant CSV files and calculates summaries by condition, such as mean RTs, error rates and counts. Try the example below, then use the rest of this guide as a reference.

## Getting Started

Download these two example files:

<a href="static/distance_flanker_data.zip" download><strong>⬇ Download example data (.zip)</strong></a><br>
<a href="static/distance_flanker.json" download><strong>⬇ Download example settings (.json)</strong></a>

1. In the sidebar, use **Upload Data** to select the example ZIP. Keep it zipped.
2. Expand **Load Configuration**, select the example settings JSON, and click **Apply Settings**. Look for **Settings applied successfully.** below the button.
3. Click **Run Analysis & Prepare Downloads** in the sidebar.
4. When the ready message appears, click **Download Analysis (.zip)**. Open the extracted folder to find `results.csv`, `settings_report.md`, and `run_configuration.json`.

**What to expect:** the results contain **nine participants**, with mean RTs in milliseconds and percentage accuracies for four conditions. The example settings exclude one incomplete participant file. See [Example dataset](#example-dataset) for the task and analysis details.

To try your own data next, select your CSV or ZIP and configure the analysis tabs. RT, accuracy and condition columns are available automatically; the optional metadata field only adds extra columns to the results.

---

## Files, Limits and Privacy

### Supported Files

Francis accepts:

- **A single CSV file** — select it directly. File size limit: 200 MB
- **A ZIP archive containing multiple CSV files** — the most common case. Compress the participant files into one ZIP and upload it. The selected ZIP can be up to 200 MB; its CSV data can total up to 200 MB uncompressed, with a 50 MB limit per individual uncompressed CSV. Files inside subfolders are included automatically; macOS metadata files (`__MACOSX`) are ignored.

Unique filenames stay unchanged. If files in different folders share a filename, Francis uses their full ZIP paths to keep them distinct. A ZIP containing repeated CSV entries at exactly the same path is rejected; recreate the archive with one entry per CSV path.

If a CSV cannot be read, Francis skips it and shows a warning naming the file and the reason. Readable files still load; the skipped file's data are excluded. Review these warnings before analysing or exporting. The warnings remain visible while that dataset is selected. If no CSV can be read, no dataset is loaded.

### File Sizes and Memory

These limits help control browser memory use. A CSV can take considerably more memory after loading, and analysis and export need additional working memory. A file within the size limits can still be too large for a particular computer; Francis also checks the loaded dataset's memory use.

### Privacy Notice

Your files stay on your computer. Francis runs entirely inside your web browser, so the files you select are processed locally and are never uploaded to a server.

The browser loads the app files from the Francis website, or from your own computer if you run Francis locally (see the **About** tab). It downloads the pinned runtime from jsDelivr and Python Package Index file servers, which may keep ordinary access logs. Francis processes your selected files inside the tab.

### Startup and Saving Your Work

The first visit downloads the app and its runtime; allow extra loading time and an internet connection for startup.

**University of Nottingham VPN:** on at least some Macs connected to the University of Nottingham VPN, Francis does not load in Firefox: the page stays at "Connecting to…". The VPN's network settings give Firefox an address for the Francis website that cannot be reached through the VPN. Safari, Chrome and Brave were not affected in our tests. If this happens, open Francis in Safari or a Chromium-based browser such as Chrome or Brave, or disconnect from the VPN while you use Francis and reconnect afterwards. Francis is publicly available, so it works without the VPN.

Francis keeps your data, settings and prepared downloads in the browser tab. Closing or reloading the tab ends that working session. Your browser can unload an inactive tab to free memory and reload it when you return. The timing depends on your browser settings and available memory.

Before stepping away, click **Save Current Configuration (.json)** in the sidebar and download any results you want to keep. To resume after a reload, upload the same data and apply the saved JSON under **Load Configuration**.

---

## Working with Your Data

The sidebar handles global settings and export; the tabs define preprocessing and analysis. All five tabs are visible immediately. Before data are loaded, the processing tabs explain how to begin.

### Loading a Configuration

Load configuration files saved by Francis from sources you trust. After loading, review the filters, preprocessing and analysis settings before running an analysis.

Files that fail validation are not applied. Obtain a fresh copy saved by Francis. Review any missing-column warnings before applying a partial match to your dataset.

Settings files saved before Sums and Counts had their own tabs load as well: their Sum and Count blocks move to the Sums and Counts tabs, with the same output column names, and a note lists each moved block. The Counts tab has no outlier rejection, so a Count block that used it loads without it, and the note says so.

Selecting a settings file validates it but does not apply it. Click **Apply Settings**; **Settings applied successfully.** then appears below the button. For a partial match, missing columns are removed from the selections that use them. Check grouping columns in particular: a block may then be calculated over fewer conditions (e.g. by `choice` alone instead of `choice` × `site`). The one exception is a Counts block's **Count only trials with a value in** column: it is kept, and the block waits until the column is available or you choose another. Choosing another settings file clears the previous confirmation.

### Replacing a Dataset

The first upload, or replacing data before changing any settings, starts a fresh analysis without an extra question.

If you have changed the setup, selecting a replacement dataset asks whether to **Reset settings** or **Keep settings**. Your setup is preserved until you choose; the new data are not loaded or analysed while the choice is pending. Reset clears preprocessing and analysis blocks and global filters, including the minimum-row setting. Keep reuses your setup when the new data have the same columns; a different column layout causes a reset with an explanation.

The choice applies to that replacement only. Your setup is also preserved if you remove the current file before choosing another, cancel an upload and retry, or select another file while a kept-settings upload is being read. Previous results and the configuration-file selection are cleared when the new dataset is loaded. Use **Save Current Configuration** for a reusable copy, or explicitly load a saved configuration and review any reported mismatches.

### Progress and Cancellation

Reading an upload and preparing preprocessed CSV data show a progress bar with **Cancel** below it. Quick previews and analyses show their result directly. Longer previews or **Run Analysis** operations show a stable **Preparing…** message with **Cancel** beneath it, rather than percentages that restart between internal steps.

Cancellation takes effect at the next processing checkpoint; a single CSV parse or calculation may need to finish first.

Uploading uses one continuous progress bar. It stays full during the brief final collation step instead of restarting for a separate phase.

- Cancelling an upload clears that selection and its incomplete data. Choose the file again to retry.
- Cancelling an analysis or preview keeps your data and settings. No incomplete result is offered for download. A previous completed export may remain available with its existing generation time and settings-change warning.
- Cancelling preparation of preprocessed data keeps the dataset and lets you prepare the CSV again.

Completed exports display a ready message and a check mark in the browser-tab title. Save the files using the download buttons.

### How Column Names Are Handled

Francis modifies column names on load: any character that is not a letter, digit, or underscore is replaced with an underscore. In practice this means dots become underscores — so PsychoPy's `key_resp.rt` becomes `key_resp_rt` and `key_resp.corr` becomes `key_resp_corr` everywhere in the app. Keep this in mind when writing filter expressions.

If a column mixes text and numeric values, the upload warning identifies the column and example source files. A value read as text, such as `'1'`, can form a separate condition from numeric `1` or be missed by a numeric accuracy filter. Check the values in the named CSVs and reload the corrected data before interpreting results.

CSV parsing can read `007` and `7` as the same number and treat labels such as `NA`, `None` and `null` as missing. Francis warns when it detects these changes and shows example values and files. If the affected values are meaningful IDs or condition labels, give them distinct text codes in the source CSVs, such as `id_007` and `condition_none`, then reload. Quoting the values in the CSV still allows type inference. Missing-value markers in measurement columns continue to be treated as missing.

---

## Example Dataset

The example files linked in [Getting Started](#getting-started) demonstrate the following task and analysis.

### The Task

The example data come from an **arrow flanker task**. Participants responded to a central arrow flanked by four additional arrows. The flankers could be pointing in the same direction as the target (congruent) or the opposite direction (incongruent), and they were presented either close to the target (near) or further away from it (far). This gives a 2 × 2 design with two within-subjects factors:

- **Congruency:** congruent vs. incongruent
- **Distance:** near vs. far

Each participant completed 16 practice trials followed by 72 experimental trials. Responses and reaction times were recorded in the columns `response_corr` and `response_rt`.

### The Files

The ZIP archive contains 10 PsychoPy output files — one per participant. One participant's file is incomplete (69 rows), having fewer rows than a full session (89 rows including the header). This participant is excluded automatically by the minimum row number filter configured in the example settings.

### Using the Example Settings

After uploading the ZIP archive, load the example `.json` settings file using **Load Configuration** in the sidebar, then click **Apply Settings**. The configuration sets up the following pipeline:

1. **Preprocessing** — an Extreme Value Rejection block discards trials with an RT below 0.15 s or above 2.0 s.
2. **Averages** — mean correct-trial RT per condition (congruency × distance), using **Exclude error trials**, with MAD-based outlier rejection (3 MADs), converted to milliseconds.
3. **Proportions** — percentage accuracy per condition (congruency × distance).

Click **Run Analysis & Prepare Downloads** to produce the output CSV.

---

## Sidebar

### 1. Input Data

**Participant ID Column**
Choose the column that identifies each participant (usually `participant` in PsychoPy files). Shift uses this column to keep trials from different participants separate within each file. If your files do not have a participant column, choose `(None)` to use the source file name.

**One results row per**
This controls what makes up one row in the results. With one file per participant — the usual case for PsychoPy data — both options give one row per participant; only the label of the row differs.

| Option | When to use |
|---|---|
| *Uploaded file* | Default. Each uploaded file becomes one row. Safest: two participants with the same ID remain separate. |
| *Participant (files with the same ID combined)* | Use for multi-session studies where you want a single row per participant across sessions. All files with the same participant ID are combined before analysis. |

Below the choice, Francis notes when it makes a difference for your data: when some participants have more than one file (for example several sessions), and — with one row per uploaded file — when a file contains more than one participant ID, so that everyone in it would share one row. Francis can't tell whether the same ID in two files belongs to the same person; if different people share an ID, keep *Uploaded file*.

> ⚠️ If you select *Participant* but the Participant ID Column is set to `(None)`, Francis falls back to one row per file.

**Metadata Columns in Results (optional)**
Use this only to copy participant-level metadata (e.g. `gender`, `age`, `group`) into the results CSV alongside the participant ID. The columns appear in the order you select them. Each selected column contributes the first row's value for that participant/group, so choose values that are constant within that group. If a selected column has more than one value within a participant or file (for example `age` entered differently in two sessions, or a per-trial column chosen by mistake), Francis names the column and an example below the field and in the settings report; the results still show the first row's value.

You can export metadata without any analysis: choose the columns here and click **Run Analysis & Prepare Downloads** with no analysis blocks set up. The results then list each participant (or file) with its metadata — and with the global trial counts if *Include trial counts* is checked.

**All input columns are available for analysis automatically.** You do not need to add RT, accuracy, condition or filter columns here. Choose the RT and accuracy columns in their analysis tabs and use condition/filter columns where needed. Leaving this field empty does not remove any columns from the dataset or the preprocessed-data export.

This field was previously called **Additional Columns to Keep**. Existing saved configurations still work.

---

### 2. Global Filters

Global filters remove entire rows from the dataset before any analysis runs. They are applied first — before the preprocessing blocks in the Preprocessing tab.

**2.1 Minimum Row Number Filter**
Enable this if a completed experiment always produces a fixed number of rows. Any file with fewer rows than the threshold is excluded entirely — a quick way to drop participants who quit early.

The count includes the header row, so it matches the last row number shown when the file is open in Excel (where row 1 is the header). The easiest way to find the right threshold is to open a complete participant file in Excel and note the row number of the last row — enter that number here.

*Example:* A complete file has a header plus 350 rows of data (instructions, practice trials, and experimental trials combined). In Excel the last row is row 351. Set the minimum to 351. Any file where the last row is earlier than 351 — such as a participant who quit during the experiment — will be excluded.

> The threshold is checked against each **file** individually — even with one results row per **Participant**. Rows are never summed across a participant's files before the check, so a participant whose session is split into several individually short files could be excluded. Choose a threshold that matches one complete file.

**2.2 Main Loop(s) Filter** *(PsychoPy only)*
PsychoPy writes a column called `<loopName>.thisN` for every active loop. Rows where this counter is `NaN` are not part of that loop — e.g., they might correspond to instructions, practice phases, or inter-block screens.

Select the loop(s) that correspond to your main experimental trials. Rows where none of the selected loops are active are discarded. If your data contains no `thisN` columns (e.g. non-PsychoPy files), this section will show no options and can be ignored.

*Example:* If your main trial loop is called `trials`, select `trials`. Rows from a practice loop called `practice` will be excluded.

> If you select multiple loops, a row is kept if *any* of the selected loops is active — useful for designs split across several loops that all contribute to the same analysis.

Francis names header-only CSVs in the upload warnings and identifies files that lose all their trials at each filter or preprocessing stage. When you group by participant ID, it also identifies IDs that lose all their trials across their files. The settings report records these exclusions with the results.

---

### 3. Reporting

**Include trial counts and outlier limits**
When checked, Francis adds diagnostic columns to the output. These are useful for checking that filtering and outlier rejection behaved as expected:

- `_trls_pre_filter` — trials matching the condition before the trial filter was applied.
- `_trls_rejected_by_filter` — trials removed by the trial filter.
- `_trls_post_filter` — trials remaining after the trial filter.
- `_trls_excluded_dv` — trials dropped because the dependent variable was missing (and, for Mean/Median with *Exclude trials where the DV is 0* enabled, zero), or, in the Counts tab, because the trial had no value in the column chosen under *Trials to Count*. Averages, Sums and Counts blocks only.
- `_lower` / `_upper` — the computed outlier boundaries.
- `_trls_outlier` — trials removed as outliers (Averages and Sums blocks only).
- `_trls_final` — trials used to compute the final value.

A count column is left empty, never 0, when the filter step it describes couldn't be applied to that participant's trials (see [How Francis applies a filter](#how-francis-applies-a-filter)). For Proportions, `_denom` is kept when only the numerator step fails.

For Averages, Sums and Counts blocks these reconcile: `_trls_pre_filter − _trls_rejected_by_filter = _trls_post_filter`, and `_trls_post_filter − _trls_excluded_dv − _trls_outlier = _trls_final`. Where `_trls_outlier` is absent or empty — in the Counts tab, with outlier rejection off, or for a condition with fewer than 4 trials — count it as 0.

Global counts are also added once per participant: `trls_total`, `trls_missing`, `trls_extreme_global` and `trls_valid_global`, whichever tabs the analysis uses.

---

### 4. Export

**Save Current Configuration (.json)**
Downloads all current settings — filter choices, analysis blocks, grouping options — as a JSON file. Load it in a future session to restore your exact configuration without re-entering everything by hand.

**Run Analysis & Prepare Downloads**
Runs the active analysis blocks of all four analysis tabs (Averages, Proportions, Sums, Counts) and prepares one ZIP. With no analysis blocks, it exports the Metadata Columns in Results and/or the global trial counts on their own. For example, `francis_analysis_2026-11-12_14-35-09.zip` extracts to `francis_analysis_2026-11-12_14-35-09/` with three files.

- `results.csv` contains one row per participant (or file) and one column per condition.
- `settings_report.md` describes the analysis and records the upload name, SHA-256, row counts, build, and runtime.
- `run_configuration.json` contains the settings captured for that run. Load it to restore the setup that produced the paired results.

**Download Analysis (.zip)** appears after the run completes. If you edit the settings, Francis keeps the completed ZIP and shows a warning. Click **Run Analysis & Prepare Downloads** again to generate a ZIP for the updated settings.

If a preprocessing edit makes a selected column unavailable, Francis keeps the selection and lists the affected blocks beside **Run Analysis & Prepare Downloads**. Restore the column or change the selection to prepare new results. Any earlier downloads still belong to the last successful run.

> The **Preview Results** button within each analysis tab (see below) lets you inspect results for that tab only, without preparing the full export.

---

## Preprocessing Tab

Preprocessing blocks remove unwanted rows or create new columns. They run in the order you define them, after the Global Filters in the sidebar. Add as many blocks as needed using the **(+) Add New Block** button. The buttons at the right end of a block's header move it up (▲) or down (▼), or delete it (✕, after a confirmation). Deleting the only block resets it to an empty block instead. Analysis blocks in the other tabs have the same ✕.

Use a new name for derived columns. Francis protects its source filename column and the selected participant ID column. If a block uses either name, choose a different name before preparing results.

Six block types are available:

---

### New Column — Arithmetic

Derives a new variable from one or two existing columns using arithmetic or logarithm operations. The new column is immediately available in later blocks and in the analysis tabs.

Francis trims leading and trailing whitespace when you edit an Arithmetic output name. Older configurations keep the exact saved name so their column references still work. If you rename a column, update any settings or formulas that refer to its old name.

| Operator | Inputs needed | Notes |
|---|---|---|
| **Concatenate (A_B)** | Column A, Column B | Joins the values from two columns into a single text label, separated by an underscore. Text is kept exactly (`001` stays `001`, so `001` and `1` stay different labels); numbers are written without a trailing `.0` (`1.0` is written `1`). |
| **Ratio (A / B)** | Column A, Column B | Divides A by B. |
| **Multiplication (A × B)** | Column A, Column B | Multiplies A by B. |
| **Sum (A + B)** | Column A, Column B | Adds A and B. |
| **Difference (A − B)** | Column A, Column B | Subtracts B from A. |
| **Log (ln A)** | Column A | Natural logarithm. `ln(0)` becomes `NaN`. |
| **Log (log10 A)** | Column A | Base-10 logarithm. `log10(0)` becomes `NaN`. |
| **Square Root (√A)** | Column A | |
| **Inverse (1/A)** | Column A | `1/0` becomes `NaN`. |
| **Absolute Value (\|A\|)** | Column A | |

**Common uses:**

- *Task-switching and N-back studies:* Use a **New Column — Shift Values** block to bring the previous trial's condition into the current row (e.g. `prev_task`), then use **Concatenate** on `task` and `prev_task` to create a combined label such as `A_A` or `A_B`. Use this new column as a grouping variable in the analysis tabs to obtain separate condition means for switch and repeat trials.
- *Log-transforming RT:* Use **Log (ln A)** on your RT column before computing means, to reduce the skew typical of RT distributions.
- *Speed (1/RT):* Use **Inverse (1/A)** to work with response speed instead of response time.

---

### New Column — Recode Values

Creates a new column by assigning values based on conditions. Each rule reads **If** (a filter expression) → **Then** (what the new column gets). Rules are evaluated top to bottom — the first matching rule wins. Rows that do not match any rule get the **Otherwise** value. If a rule can't be applied (for example because it names a column that doesn't exist, or uses a method call), the block says so and the analysis waits until the rule is corrected, so the column never holds only default values by mistake.

**Setting up a New Column — Recode Values block:**

1. Enter a name for the new column (e.g. `switch_rep`).
2. Choose how Francis reads the **Output values** (the *Then* and *Otherwise* fields):
   - **Labels (used exactly as typed)** — every output is stored as text, character for character. `001` stays `001`, and `incongruent` is the word incongruent even if a column has that name. Use this for condition labels and codes. To filter the new column, put the label in quotes: `switch_rep == 'repeat'`, `code == '001'`.
   - **Numbers and calculations** — outputs are numbers, or are worked out from columns (see below). To filter the new column, compare with a number: `score == 1`.
3. Click **＋ Add Rule** to add a rule. Each rule has two fields:
   - **If** — a filter expression using the same syntax as the Trial Filter (e.g. `task == prev_task`). Multiple conditions can be combined with `and` / `or` and parentheses.
   - **Then** — what rows matching this condition get (e.g. `repeat` with Labels, or `5 - score` with Numbers and calculations).
4. Add as many rules as needed.
5. Enter an **Otherwise** value for rows that match none of the rules (e.g. `switch`, or `score`).

**Numbers and calculations.** With this setting, each *Then* value and the *Otherwise* value can be:

| Output | Example | Gives |
|---|---|---|
| A number, or blank | `1`, `0.5`, *(blank)* | that number; blank is a missing value |
| A column name | `score` | the value of that column in the same trial |
| A calculation | `5 - score`, `rt * 1000`, `log(rt)` | numbers, using the same syntax and maths functions as **Custom Formula** |
| `concat(...)` | `concat(C, D)` | text: the values joined with `_`, as in the Arithmetic block's Concatenate: text is kept exactly (`001` stays `001`); numbers are written without a trailing `.0` (`1.0` is written `1`) |
| Text in quotes | `'none'` | that text |

Each output is worked out only on the trials its rule assigns (the first matching rule still wins), so `log(rt)` on a rule such as `rt > 0` never sees the other trials. Column copies, `concat` and calculations such as `5 - score` give a blank where an input is blank: `5 - score` is blank where `score` is blank, and `concat(C, D)` is blank where `C` or `D` is. (A few calculations give a value even then, e.g. a power of zero, `score ** 0`, is always 1.) Here, a word without quotes is always a column name, so `repeat` on its own names a column; write `'repeat'` or choose Labels instead. A column holds either numbers or text, so all outputs in a block must give numbers (numbers, column names with numbers, calculations), or all must give text (`concat`, quoted text, column names with text); blanks fit either. If a calculation produces infinite values, the block and settings report show how many. `concat` must be the whole output (not part of a calculation). Because it joins with `_`, values that already contain `_` can give the same label for different pairs (`A_B` + `C` and `A` + `B_C` both give `A_B_C`).

Calculations need columns of numbers. If some trials in a column hold text (e.g. `timeout`), Francis reads the whole column as text, and on text `+` would join the values (`120` and `5` would give `1205`). Francis therefore stops a calculation that gives text; use a **New Column — Arithmetic** block to add or subtract such columns (it reads the numbers and leaves the text blank).

If an output names a column that doesn't exist, uses something Francis doesn't allow (such as a method call), gives True/False (put comparisons in the condition instead), is a calculation that gives text, or mixes numbers and text with the other outputs, the block says so and the analysis waits until it is corrected. Francis checks every output, including those of rules that match no trials in the current data (the message then says so), so the settings also work with other files.

The resulting column is immediately available as a grouping variable in the analysis tabs, or as an input to later preprocessing blocks.

*Example — task-switching:*

| If | Then |
|---|---|
| `prev_task != prev_task` | `first_trial` |
| `task == prev_task` | `repeat` |
| *Otherwise* | `switch` |

Using `task` and a **Shift** block to create `prev_task` first, this produces a `switch_rep` column. The first rule catches trials with no preceding trial (the first trial in each participant's file, where `prev_task` is empty). The expression `prev_task != prev_task` is the standard way to test for an empty (missing) value: a missing value is the only thing that is not equal to itself. You can then group by `switch_rep` in the analysis tabs, and use a Trial Filter such as `switch_rep != 'first_trial'` to exclude those trials from the analysis.

*Example — response type classification:*

| If | Then |
|---|---|
| `response_corr == 1` | `correct` |
| `response_corr == 0 and response_rt > 0` | `error` |
| *Otherwise* | `omission` |

*Example — RT binning:*

| If | Then |
|---|---|
| `response_rt == 0` | `no_response` |
| `response_rt < 0.3` | `fast` |
| `response_rt < 0.6` | `medium` |
| `response_rt >= 0.6` | `slow` |
| *Otherwise* | `no_response` |

Because rules are evaluated in order, a trial with RT = 0.25 matches the `fast` rule, never reaching the `medium` one. A trial without an RT (a blank cell: no response) matches none of the comparisons, so it is labelled `no_response` by the Otherwise value rather than `slow`. The first rule is for experiments that record a missing response as an RT of `0`: without it those trials would be labelled `fast`. If the new column is called `rt_bin`, exclude those trials with a Trial Filter such as `rt_bin != 'no_response'`.

*Example — reverse-scoring questionnaire items (Numbers and calculations):*

With item scores of 1–4 in `score` and a `reverse` column that is `1` for reverse-scored items and `0` otherwise:

| If | Then |
|---|---|
| `reverse == 0` | `score` |
| `reverse == 1` | `5 - score` |
| *Otherwise* | *(blank)* |

Reverse-scored items become `5 - score` (1↔4, 2↔3); all other items keep their score. An item whose `reverse` value is missing or anything other than 0 or 1 is left blank, so a mistake in the flags shows up as a missing score instead of a wrong one. If you have checked that every item is flagged 0 or 1, one rule, `reverse == 1` → `5 - score` with Otherwise `score`, gives the same scores. Use the new column as the dependent variable in **Sums** or **Averages**.

*Example — one RT column from two response types (Numbers and calculations):*

| If | Then |
|---|---|
| `resp_type == 'key'` | `key_resp_rt` |
| `resp_type == 'mouse'` | `mouse_rt` |
| *Otherwise* | *(blank)* |

Each trial takes its RT from the column that recorded it; trials of any other type are left blank.

> The condition syntax is identical to the Trial Filter — see the **Trial Filter — Syntax Reference** section for full details, including how to combine conditions with `and`, `or`, and parentheses.

---

### New Column — Shift Values

Brings the value from a neighbouring trial into the current row, creating a new column. This is useful for task-switching and N-back studies where you need the *previous* trial's condition in the current row.

| Setting | Description |
|---|---|
| **New Column Name** | Name for the derived column (e.g. `prev_task`). |
| **Column to Shift** | The column whose values are shifted. |
| **Shift Amount** | How many rows to look back or forward. **+1** = previous trial; **−1** = next trial. |

Shift keeps the current trial order within each source file and the selected participant ID. A shift of **+1** leaves the first trial for each participant in each file blank. A shift of **−1** leaves the last trial blank. When the same participant appears in multiple files, Shift starts over in each file even if results are grouped by participant ID.

With the **Participant ID Column** set to `(None)`, Shift uses file boundaries alone. If a participant ID column is selected, a nonzero shift leaves the new value blank on trials whose ID is missing. Francis reports these trials in the block and the settings download.

> ⚠️ **Shift and row-removal blocks:** If a **Missing Data Removal** or **Extreme Value Rejection** block appears *before* a Shift block, the shift is computed on already-filtered data. This may cause incorrect N-1 adjacency. Francis warns you if this is the case. To avoid it, place all Shift blocks *above* any row-removal blocks.

---

### New Column — Custom Formula

Derives a new column using a free-form arithmetic expression you write yourself. Use this when the built-in Arithmetic operators are not flexible enough — for example when a formula combines more than two columns or mixes columns with fixed constants in a single expression.

**How to set it up:**

1. Enter a name for the new column (e.g. `harmonic_mean`).
2. Type an arithmetic formula using column names and numbers, e.g.:

   ```
   (2 * col_a * col_b) / (col_a + col_b)
   ```

The new column is immediately available in later preprocessing blocks and in the analysis tabs.

**Supported syntax:**

| Element | Examples |
|---|---|
| Column names | `response_rt`, `col_a` |
| Numbers | `45`, `0.5`, `72` |
| Arithmetic operators | `+`, `-`, `*`, `/`, `//` (floor division), `%` (modulo), `**` (power) |
| Parentheses | `(col_a + col_b) / 2` |
| Numeric comparisons | `response_rt > 0.5` produces a column of `True` and `False` values. |
| Maths functions (one argument) | `sqrt(x)`, `abs(x)`, `log(x)` (natural log), `log10(x)`, `exp(x)` |
| Rounding down or up | `floor(x)` rounds toward −∞. `ceil(x)` rounds toward +∞. |
| Maths functions for values near zero | `log1p(x)` computes `log(1 + x)`. `expm1(x)` computes `exp(x) - 1`. Both retain precision when `x` is close to zero. |

Every name in a formula must be a column of your data (`inf` is infinity). A formula calculates numbers or `True`/`False`; a calculation that gives text stops the block. This matters when a column holds text in some trials (e.g. `timeout`): Francis then reads the whole column as text, and on text `+` would join `120` and `5` into `1205`. Use a **New Column — Arithmetic** block to add such columns (it reads the numbers and leaves the text blank), or its **Concatenate** to join text. A formula that is just a column name copies the column, text included. Comparing a column read as text with `<`, `>`, `<=` or `>=` stops too (see the Trial Filter section).

In Custom Formula, `log(x)` and `log10(x)` produce negative infinity (`-inf`) for zero inputs and a missing value (`NaN`) for negative inputs. The Arithmetic log operators leave zero inputs blank. Custom Formula keeps infinite values as calculated and shows a count of positive and negative infinities in the block and settings report. These values can carry through to analysis results.

> **Column names with dots:** Francis converts all dots in PsychoPy column names to underscores when loading your files. So `resp.rt` becomes `resp_rt`, and `key_resp.corr` becomes `key_resp_corr`. Use the underscore form in your formula. The block displays a reminder of this.

> Use **New Column — Recode Values** to assign different values based on conditions. The maths functions above are available in Custom Formula and in Recode's calculated Number outputs. Trial Filters and Recode conditions use comparisons and arithmetic.

**Example:**

- *Harmonic mean of two RT columns:* `(2 * col_a * col_b) / (col_a + col_b)`

---

### Missing Data Removal

Removes entire trials (rows) where a selected column contains an unwanted value. You choose which columns to check and which values count as "missing":

- **NaN (missing):** Removes rows where the column has no value. In PsychoPy, trials where the participant gave no response within the time limit leave `NaN` in the RT column.
- **Zero (0):** Removes rows where the column value is exactly 0. Useful for RT columns — an RT of 0 is physically impossible and usually indicates a recording error.
- **Other value(s):** Enter any additional values to treat as missing, separated by commas (e.g. `999, -1`). Numbers are matched numerically; text is matched exactly.

A trial is removed if *any* of the selected conditions is met in *any* of the selected columns.

> **Tip — accuracy analyses:** Trials removed here are absent from *all* subsequent analyses, including error rate denominators. If you want no-response trials to remain in error rate calculations (so they can be counted as errors or excluded selectively), use the **Exclude trials with no response** option in the Proportions tab instead of removing them here.

---

### Extreme Value Rejection

Removes trials where a numeric column (typically RT) falls outside a defined range.

| Setting | Meaning |
|---|---|
| RT Column | The column to apply the bounds to. |
| Min RT | Trials *faster* than this value are discarded. |
| Max RT | Trials *slower* than this value are discarded. |

Both endpoints are included. A range from `0.15` to `2.0` seconds keeps trials at exactly `0.15` or `2.0` seconds.

Rows where the selected column is `NaN` — or holds a non-numeric value, which is treated as `NaN` — are **not** removed by this block. Only numeric values that fall outside the range are discarded; missing values are handled by a Missing Data Removal block, not here.

*Example:* Set Min RT to `0.15` and Max RT to `4.0` to discard implausibly fast responses and trials where the participant was very slow (assuming your data are in seconds).

> **Units:** Francis does not convert units during preprocessing. If your data are in seconds, set Min and Max in seconds. If they are in milliseconds, set them in milliseconds.

> **Scope:** Extreme value rejection is a global preprocessing step — it removes rows from the dataset for *all* subsequent analyses, in every analysis tab. This means those trials are also absent from error rate denominators. For example, a very slow correct response that exceeds Max RT will not be counted in the error rate denominator. To keep those trials in a particular Proportions block, tick **Include trials removed by Extreme Value Rejection** in that block. To keep them in every other analysis instead, omit this block and apply the bounds within specific Averages or Sums blocks using the **Trial Filter** field (e.g. `key_resp_rt >= 0.15 and key_resp_rt <= 4.0`).

**Block ordering matters:** Place Extreme Value Rejection blocks after any New Column — Arithmetic blocks whose output you still want to be available (columns created before a row-removal block survive into subsequent blocks). Place them before the analysis tabs run.

---

### Downloading the Preprocessed Dataset

At the bottom of the tab, **Prepare Preprocessed Data (.csv)** builds a CSV of the full trial-level dataset after all global filters and preprocessing blocks have been applied — useful for checking what your pipeline actually did, or for continuing in another tool. Click it, and a download button appears in its place, with a caption showing when the file was prepared. If you change the data or any preprocessing setting afterwards, the prepared file is discarded and the button reverts to **Prepare** — so the file you download always matches the current pipeline.

---

## Averages Tab

Each **Analysis Block** computes the mean or median of a column — typically an RT column — for each combination of condition values. Add additional blocks using **(+) Add New Analysis Block** if you need to analyse the same or different variables with different settings. The ✕ at the right end of a block's header deletes the block after a confirmation; for the only block, it resets the block's settings instead.

The analysis tabs are organised by what they compute: **Averages** (mean, median), **Proportions** (e.g. error rates), **[Sums](#sums-tab)** and **[Counts](#counts-tab)**. In earlier versions, Sums and Counts were part of this tab (then called *Reaction Times*). Settings files from those versions move such blocks to their new tabs when loaded, and the output column names stay the same.

Each block has five sections:

---

### Define Conditions

**Select columns to split the summary measure into separate conditions**
Choose one or more columns whose unique values define your experimental conditions. Francis produces one output column per unique value (or combination of values).

*Example:* Select `congruency` with values `congruent` and `incongruent`. Francis produces two output columns — one mean RT per condition.

Select `(None)` to compute a single summary across all trials, without splitting by condition. `(None)` can't be combined with columns: choosing it clears the selected columns, and choosing a column clears `(None)`.

**Include column names in output**
When condition values are numbers, they can be hard to identify in the output. Ticking this adds the column name as a prefix.

*Example:* Assume your goal is to get per-block mean RTs. The relevant column is called `block`, the values are 1 to N. Without this option, the first block produces a column called `1_key_resp_rt_mean` — not very useful. With it, the column is called `block1_key_resp_rt_mean`.

---

### Select Dependent Variable

Choose the column to summarise (typically an RT column). The **Show only RT columns** toggle shortens the list to columns ending in `_rt` or `.rt`. Uncheck it to see all columns.

---

### Exclude Trials from Analysis

**Exclude Error Trials**
Tick this to analyse correct trials only. Francis removes trials whose value in the accuracy column is 0, using the PsychoPy accuracy column that matches the dependent variable (for example `key_resp_corr` for `key_resp_rt`). This is the same as adding `key_resp_corr != 0` to the trial filter, except that a 0 stored as text (e.g. `0` or `0.0`) is removed too (when some trials hold text in the accuracy column, e.g. on practice trials, Francis reads the column as text). It is a shortcut for PsychoPy data, available when the dependent variable ends in `_rt` and a matching `_corr` column exists. For data from other software, use the trial filter instead, e.g. `accuracy == 1` (with your accuracy column's name). It is off by default, and configurations saved before it existed load with it off.

**Trial Filter**
A pandas query expression applied within each condition, after all global and preprocessing filters. Use this to restrict the analysis to specific trials. If **Exclude Error Trials** is ticked, a trial must pass both. Francis applies the filter to each participant's trials separately (to each file's when files aren't merged), so one participant's data never changes another's result — see [How Francis applies a filter](#how-francis-applies-a-filter).

*Examples:*
- `key_resp_corr == 1` — include only correct trials (for this common case, you can tick **Exclude Error Trials** instead).
- `trials_thisN >= 4` — skip the first four trials of the loop (remember that the first trial in the block will be number 0).

See the **Trial Filter — Syntax Reference** section below for full details.

Below the filter, Francis shows how many trials it removes, for example *The trial filter removes 1,448 of 5,760 trials (25.1%). Removed per participant: 8.0–61.0% (highest: participant 7).* The range is given per row of the results: per participant when files are merged by participant ID, otherwise per file. It is left out when there is only one. The counts include only trials the block can use (trials with a value in every grouping column). With **Exclude Error Trials** ticked, the summary shows both steps, for example *Excluding error trials removes 412 of 5,760 trials (7.2%). The trial filter then removes 1,036 more (19.4%).* The filter's share is of the trials left after excluding errors. "The trial filter then removes no further trials" means the filter repeats what the checkbox already does. A filter that removes every trial is reported as a problem, and the analysis will not run until it is fixed. A filter that can't be applied to anyone's trials (for example because it names a column that doesn't exist) is reported in the same way, with pandas' error message. If it can't be applied to some participants only, the block says so; their results for the block are left empty and listed when you run the analysis.

**Outlier Rejection**
Enable with the **Enable outlier rejection** checkbox. Two settings appear:

*Scope:*
- **Per Condition** — outlier bounds are calculated from the data within each condition separately.
- **Global (Participant Level)** — bounds are calculated from all of a participant's valid trials for the dependent variable (or from trials matching the Trial Filter, if one is set). The same bounds are then applied to every condition. Use this when you want a single, stable reference per participant regardless of condition. If the Trial Filter can't be applied to a participant's trials, the bounds are never calculated from all trials instead: that participant's result is left empty and listed as a failed filter. If this happens for every participant, no new ZIP is prepared.

*Method:*
| Method | Threshold parameter | Notes |
|---|---|---|
| Standard Deviation (SD) | Number of SDs from the mean |  |
| Median Absolute Deviation (MAD) | Number of MADs from the median | More robust to extreme values in the distribution itself. |
| Double MAD | Number of MADs (asymmetric) | Separate upper and lower bounds. Well-suited to skewed RT distributions. |
| Percentage Trimming | Percentile cutoff at each end | Removes trials strictly below the lower cutoff or strictly above the upper cutoff. |

For example, 20% trimming uses the 20th and 80th percentiles. With six distinct values and **Per Condition** scope, this removes one trial at each end. Trials exactly at a cutoff are kept, so sample size and ties affect how many trials are removed. To see the actual number removed for each condition, enable **Include trial counts and outlier limits** in the sidebar and look for `_trls_outlier` in the results.

> Outlier rejection is skipped for any condition with fewer than 4 valid trials. These are listed in a warning after the analysis runs.

**Condition Name Suffix**
An optional short label appended to every output column name for this block. Useful to distinguish two blocks that analyse the same conditions differently.

*Example:* If you have one block for all trials and one for correct trials only, add `_correct` as the suffix for the second block, giving output columns like `congruent_key_resp_rt_mean_correct`.

---

### Summary Measure

**Measures:**

| Measure | Description |
|---|---|
| Mean | Arithmetic mean. Trials with `NaN` are excluded; trials with a value of 0 are excluded by default (see below). |
| Median | Median. Trials with `NaN` are excluded; trials with a value of 0 are excluded by default (see below). |

> Mean and Median need numbers. If the DV column has no numeric values at all, or is empty, Francis warns in the block as soon as you select it; the results would be empty. To count responses in such a column, use the [Counts](#counts-tab) tab.

> Negative values are always included, for all measures. Log-transformed RTs and difference scores are legitimately negative, so they enter the summary like any other value.

> If there is only a single observation per condition, Mean and Median return that value directly.

**Exclude trials where the DV is 0** *(Mean and Median only)*
Ticked by default. For raw RT columns, an RT of 0 is physically impossible and usually indicates a recording error, so such trials are excluded before the summary measure and the outlier bounds are computed. Untick this if 0 is a meaningful value for your dependent variable — for example difference scores, or log-transformed values (ln of an RT of exactly 1 s is 0). The Sums and Counts tabs always include zeros, where 0 is often a valid data point (e.g. a Likert scale item scored 0).

**Convert s to ms**
If your RT column is in seconds (PsychoPy's default), tick this to convert the final mean or median to milliseconds. Francis computes the summary in seconds, multiplies it by 1,000, then rounds once to the nearest millisecond. Exact halfway values round to the even integer. For example, 450.5 ms rounds to 450 ms and 451.5 ms rounds to 452 ms. Reported outlier bounds are also converted to milliseconds.

**Minimum trials per condition**
If the number of valid trials in a condition — after all filtering and outlier rejection — falls below this value, the result is set to `NaN` rather than computing a potentially unreliable summary. Default is 1 (no minimum enforced).

### Conditions Preview

Once you have selected at least one grouping column and a dependent variable, a preview table appears showing the output column names Francis will produce and the filter logic used for each condition. Use this to verify that conditions are defined as intended before running the analysis.

**▶ Preview Results** — runs the analysis in this tab and displays the results in a table below the blocks. Use this to check your analysis interactively. The preview stays while you work in other tabs, and disappears when you change something that affects it (the data, preprocessing, sidebar settings or this tab's blocks); click the button again for up-to-date results. The full export (combined with the other analysis tabs) is prepared by clicking on the **Run Analysis & Prepare Downloads** button in the sidebar.

Below the table, a summary for each block shows how many trials each step removed, for example *12,000 trials → error trials −840 (7.0%) → trial filter −608 (5.4%) → missing values −12 (0.1%) → outliers −212 (2.0%) → 10,328 analysed*, followed by the range per participant or file. Each percentage refers to the trials remaining before that step. For the counts per participant and condition, tick **Include trial counts and outlier limits** in the sidebar.

---

## Proportions Tab

Each **Analysis Block** computes a ratio: the number of trials matching a numerator criterion divided by the number of trials matching a denominator criterion. The result can represent error rates, accuracy rates, or any other proportion. (Earlier versions called this tab *Error Rates*.)

Each block has five sections:

---

### Define Conditions

Works identically to the Averages tab. Select the column(s) whose values define your conditions, or select `(None)` for an overall rate across all trials.

**Include column names in output** also works the same way as in the Averages tab.

---

### Select Target Column

Choose the column whose values classify each trial. In PsychoPy this is typically the `.corr` column (e.g. `key_resp_corr`), which records `1` for a correct response and `0` for an incorrect one. The **Show only accuracy columns** toggle shortens the list to columns ending in `_corr` or `.corr`.

You can use any column here — Francis is not limited to PsychoPy accuracy columns. For example, you could use a condition column to compute what proportion of trials were in a given condition.

---

### Define Ratio

Specify which values in the target column count as the event you are measuring (numerator) and which values define the pool of relevant trials (denominator). Separate multiple values with commas.

**Numerator values** — the value(s) that represent the event of interest.
**Denominator values** — the value(s) that define the total pool.

*Common PsychoPy examples:*

| Goal | Numerator | Denominator |
|---|---|---|
| Error rate | `0` | `0, 1` |
| Accuracy rate | `1` | `0, 1` |

> String values do not need quotes — Francis handles quoting automatically. So to match a column containing the text `error`, simply enter `error`.

**Exclude trials with no response** *(PsychoPy only)*
In PsychoPy, when a participant does not respond within the time limit, the accuracy column records `0` — identical to an incorrect response. To distinguish non-responses from errors, Francis looks at the paired RT column (e.g. `key_resp_rt` for `key_resp_corr`): a trial with `NaN` in the RT column but `0` in the accuracy column is a non-response.

When this option is ticked, those non-response trials are excluded from both the numerator and the denominator. This is appropriate when you want to measure *error rate on trials where a response was given*, not counting failures to respond as errors.

When unticked (default), all trials with the target column values you specified are included, regardless of whether a response was recorded.

> This option relies on PsychoPy's naming convention (`_corr` and `_rt` suffixes on the same response component). If the paired RT column cannot be found, a warning appears and the option has no effect.

**Include trials removed by Extreme Value Rejection** *(appears only when an Extreme Value Rejection block is applied)*
Calculates this block as if the Extreme Value Rejection blocks in the Preprocessing tab weren't there. Use it, for example, for overall accuracy across all trials as a sanity check, while the RT analyses still leave out the extreme trials. Everything else in preprocessing still applies to this block: new columns, Missing Data Removal and the sidebar filters. Other blocks and tabs are unaffected. Below the option, Francis shows how many trials it adds back. The settings report notes the blocks that include extreme trials. The global trial counts (`trls_extreme_global`, `trls_valid_global`, …) always describe the preprocessing with Extreme Value Rejection.

> Shift blocks placed after an Extreme Value Rejection block see the extreme trials as neighbouring trials in this block's calculation, since those trials are present.

---

### Exclude Trials from Analysis

An optional pandas query expression applied before counting, equivalent to the Trial Filter in the Averages tab.

*Example:* `block == 2` — only count trials from block 2

See the **Trial Filter — Syntax Reference** section below.

As in the Averages tab, Francis shows below the filter how many trials it removes. When **Exclude trials with no response** is ticked, these counts start after the no-response trials have been removed, and the filter is applied to the remaining trials only (for each participant separately, as in the calculation).

---

### Output

**Condition Name Suffix** — an optional label appended to all output column names for this block (e.g. `_err` or `_acc`).

**Convert to %** — when checked, the ratio is multiplied by 100. So 0.125 becomes 12.5.

**Minimum trials per condition** — if the number of trials in the denominator for a condition falls below this value, the result is set to `NaN`. This is the denominator count (all trials with values matching your denominator specification), not the numerator count.

---

### Conditions Preview

Appears once you have selected at least one grouping column and a target column. Shows the output column names and the filter logic for each condition.

**▶ Preview Results** — runs the analysis in this tab and displays results below the blocks. As in the Averages tab, a summary for each block follows the table: trials without a response (when excluded), trials removed by the trial filter, trials whose value is not one of the denominator values, and the number of trials in the denominator.

---

## Sums Tab

Each **Analysis Block** adds up the values of a column for each combination of condition values — for example points won, or the items of a questionnaire. The block works like an [Averages](#averages-tab) block, with the same Define Conditions, Select Dependent Variable and Exclude Trials from Analysis sections (including **Exclude Error Trials** and outlier rejection), with these differences:

- The measure is always Sum. Output columns end in `_sum`, e.g. `congruent_points_sum`.
- **Zeros are included**, since 0 is often a valid score. Trials with `NaN` are skipped.
- There is no conversion to milliseconds.
- **Show only RT columns** starts unticked, so all columns are listed.
- **Minimum trials per condition** works as in the Averages tab: below the minimum, the result is `NaN`. A condition with no trials and a minimum of 1 is therefore `NaN`, not 0.

Sum needs numbers. If the column has no numeric values at all, or is empty, Francis warns in the block as soon as you select it; the results would be empty.

---

## Counts Tab

Each **Analysis Block** counts the trials in each combination of condition values. The values can be numbers or text, so the tab can count, for example, how often each participant chose each response option.

### Counting Responses and Other Values

To count how often each value of a column occurs, for example how often each participant chose each of eight response options:

1. Under **Define Conditions**, select the column whose values you want to count (e.g. `choice`).
2. Click **▶ Preview Results**.

Francis produces one column per value found in the data, for example `a_count`, `b_count`, … `h_count`, or `choiceA_count` and so on with **Include column names in output** ticked. A participant who never chose an option gets 0 for it.

*Variations:*

- **Count per block or condition:** select a second column under Define Conditions, e.g. `block` and `choice` for one count per block and option.
- **Count only some trials:** use the trial filter, e.g. `key_resp_corr == 1` to count correct trials only, or `key_resp_rt <= 2` to count responses given within 2 seconds.
- **Count only trials with a value in a column:** see *Trials to Count* below.

*Proportions instead of counts:* first decide what the percentage should be of.

- **Share of all trials** (including trials without a choice, e.g. no response): divide each count by the participant's number of trials. Tick **Include trial counts and outlier limits** in the sidebar to add this number (`trls_valid_global`) to the results.
- **Share of the choices made**: divide each count by the sum of the option counts (`a_count + b_count + …`). Trials without a choice are then left out.

For example, a participant with two trials, one choice `a` and one blank, has 50% `a` among all trials but 100% `a` among the choices made. The [Proportions](#proportions-tab) tab computes the share of the choices made directly: set the target column to `choice`, the numerator to the option (e.g. `a`), and the denominator to all options (e.g. `a, b, c, d, e, f, g, h`). That tab needs one block per option, so for many options counting them here is quicker. Use the same trial filter in both routes so they count the same trials.

### Define Conditions

Works as in the Averages tab. Select `(None)` to count all trials of each participant (or file) in one column.

### Trials to Count

**Count only trials with a value in** — leave this at `(None)` to count every trial. Choose a column to count only the trials with a value in it: trials whose value is empty, `NaN` or `None` are not counted (ignoring upper/lower case and spaces). A response option that is literally called `None` or `NaN` is therefore treated as missing — give such options different codes. For example, choose `key_resp_rt` to count the trials with a response. The column's name is then part of the output names, e.g. `a_key_resp_rt_count`.

### Exclude Trials from Analysis

**Trial Filter** and **Condition Name Suffix** work as in the Averages tab. To count correct trials only, use a filter such as `key_resp_corr == 1`. The tab has no outlier rejection.

### Output

A condition without trials is reported as **0**, not `NaN` — for example a response option that one participant never chose. Conditions are the value combinations that occur in the data after the trial filter, so a value that never occurs for anyone gets no column at all. There is no minimum number of trials, since the count is itself the number of trials. For the conditions preview and **▶ Preview Results**, see the Averages tab.

---

## Trial Filter — Syntax Reference

The Trial Filter and Exclude Trials fields accept a **pandas query expression** — a concise way to select rows using column names and comparison operators. Here are the most useful patterns:

> For safety, these fields accept only column names, numbers, text values, comparisons (`==`, `!=`, `<`, `>`, `<=`, `>=`), membership tests (`in [...]`), arithmetic, and the connectors `and` / `or` / `not` with parentheses. Method calls (e.g. `.str.contains(...)`) and attribute access are not permitted.

### Basic Examples

| Expression | Effect |
|---|---|
| `key_resp_corr == 1` | Keep only correct trials |
| `key_resp_corr == 0` | Keep only error trials |
| `block == 2` | Keep only rows where `block` equals 2 |
| `block in [1, 2, 3]` | Keep rows where `block` is 1, 2, or 3 |
| `condition == 'incongruent'` | Keep rows where `condition` is the string `incongruent` |
| `key_resp_rt >= 0.2` | Keep rows with RT ≥ 0.2 s |
| `trials_thisN >= 4` | Skip the first four trials in the loop (PsychoPy; 0-indexed) |

### Combining Conditions

Use `and` and `or` with parentheses:

```
(block == 2) and (key_resp_corr == 1)
```

```
(condition == 'switch') or (condition == 'repeat')
```

### How Francis applies a filter

**Per participant or file.** Francis applies the filter to each participant's trials on their own (to each file's trials when files aren't merged, following the sidebar's grouping setting), exactly as if each participant were analysed separately. This matters for a few kinds of expression whose answer depends on which trials pandas sees:

- **A comparison with a list**, such as `key_resp_rt > [0.3, 0.5]`, compares trial by trial with the list, so it only works for a participant with exactly two trials. Use `key_resp_rt > 0.3` or `key_resp_rt in [0.3, 0.5]` instead.
- **Membership in another column**, such as `choice not in excluded_choices`, uses the participant's own values of the other column.

The condition list, the "matches no trials" check, the summary below the filter, the preview and the export all use the same per-participant selection.

**Checked before the calculation.** Only two things are checked as you type: that the filter is a valid expression (e.g. no `rt >` or `rt = 1`), and that it uses only the allowed elements listed above. Francis follows Python's grammar, which is slightly stricter than pandas': write `(score > 0) and not flag`, not `(score > 0) & not flag`. Comments (`#` and what follows) are not allowed; a `#` inside quoted text, as in `label == "#1"`, is fine. Everything else — whether the columns exist, whether the values can be compared — is decided by applying the filter to the data.

**Names are columns.** Every name in a filter must be a column of your data; `inf` means infinity. Names that pandas itself provides, such as `index` (the row numbers after Francis combines the files, which run on across participants) or `columns`, are not available. A filter must give `True` or `False` for each trial: write `key_resp_corr == 1`, not just `key_resp_corr`.

**Numbers stored as text.** If a column holds text in some trials (e.g. `timeout`), Francis reads the whole column as text. Text is compared alphabetically, so `rt_ms > limit` would find `'1000'` smaller than `'250'`. A filter that compares such text values with `<`, `>`, `<=` or `>=` (including numbers written with separators, such as `10,000` or `9,5`) therefore can't be applied, and the block names the columns. Equality (`==`, `!=`) and `in` work as before, and words or dates (`session_date >= '2026-01-01'`) still compare alphabetically. To compare the numbers, make a numeric column with a **New Column — Arithmetic** block, which reads the numbers and leaves the text blank (for two columns, **Difference (A − B)**, then filter the new column with `> 0`). Recode conditions and Custom Formula follow the same rules.

**When nothing is selected.** A filter that selects no trials for anyone stops the analysis, and so does a grouped block that ends up with no conditions at all, so a block never silently drops out of the results. For a block without grouping, a participant whose trials the filter selects none of simply gets a 0 (Counts) or a blank result. If **Exclude trials with no response** leaves no trials at all, the block says so and its results are blank; that doesn't stop the analysis.

**When a filter can't be applied.** If a filter can't be applied to the trials of any participant who has trials for a condition, Francis doesn't prepare a new ZIP: the block or the sidebar names the tab, block, condition, filter and pandas' error message. The previous ZIP, if any, stays available and is labelled as coming from the earlier run. If the filter fails for some participants only, the other results are calculated as usual; the affected cells are left empty, the sidebar lists the participants, and `settings_report.md` gets a section **Filter Evaluations That Failed** with each participant's error. This also applies to the filter used for Global outlier bounds and to the numerator of a proportion. The trial summary after a preview leaves out participants whose filter failed and says how many.

### Column Name Rules

- Dots in original column names are replaced with underscores on load — use `key_resp_rt`, not `key_resp.rt`.
- Column names with spaces are also converted to underscores.

### Common Mistakes

| Mistake | Correct form |
|---|---|
| `condition = 'switch'` (one `=`) | `condition == 'switch'` (two `==`) |
| `block = 1 or 2` | `block == 1 or block == 2` or `block in [1, 2]` |
| `key_resp_corr` (a column of 0 and 1) | `key_resp_corr == 1` |
| `participant >= '10'` (a quoted number) | a number without quotes, on a numeric column: `participant >= 10` |

---

## Saving and Reusing Settings

Click **Save Current Configuration** to save your current setup. To reproduce a completed run, use `run_configuration.json` from that run’s timestamped analysis ZIP.

To reload a configuration in a future session:

1. Upload your data as usual.
2. Expand **Load Configuration** in the sidebar (visible after data is uploaded).
3. Upload the `.json` file.
4. Click **Apply Settings** and look for **Settings applied successfully.** below the button. For a partial match, the confirmation repeats that missing columns were removed from the selections that use them (check grouping columns), and that a Counts block missing its **Count only trials with a value in** column waits for it.

> If columns referenced in the configuration are missing from the current dataset (e.g. a different experiment version), Francis lists them and loads the rest, as described in step 4.

---

## Output File Structure

The downloaded CSV has this column order:

1. **Participant ID and file name** — the participant ID if a Participant ID Column is selected, then the source file name in either grouping mode. With one row per participant, the file name lists all of that participant's files, separated by ` | `.
2. **Metadata** — any Metadata Columns in Results, in the order you selected them. Each column appears once.
3. **Global trial counts** — `trls_total`, `trls_missing`, `trls_extreme_global`, `trls_valid_global` (only if *Include trial counts* is checked).
4. **Analysis results** — one column per condition per analysis block, in tab order: Averages, Proportions, Sums, Counts.
5. **Diagnostic counts** — per-condition counts and outlier bounds (only if *Include trial counts* is checked), grouped by result in the same order as the results.

Rows are sorted by participant ID (if selected), then by file name. Numbers within IDs and file names are compared as numbers, so `P2` comes before `P10` and `1_9_….csv` before `1_10_….csv`. Missing IDs come last. The previews in the analysis tabs use the same order.

---

## Frequently Asked Questions

**Do I need to add my RT or accuracy columns to Metadata Columns in Results?**

No. All input columns are available in the analysis tabs and filters automatically. This optional field adds extra participant metadata to the results CSV; it does not control which columns can be analysed.

**A message says "Francis is not responding".**

Francis runs inside a background process of your browser tab. If the browser pauses or ends that process (for example after the tab spent a long time in the background, or the computer slept), the page still reacts to clicks, but nothing happens. Francis checks regularly whether it still responds and shows this message after 30 seconds without an answer. If Francis was in the middle of a long calculation, the message disappears once it finishes. Otherwise, click **Reload page**; settings you haven't saved with **Save Current Configuration** are lost, so save them regularly during long sessions.

**Run Analysis says "No new ZIP was prepared".**

A filter couldn't be applied to the trials of any participant who has trials for one of the conditions. The message names the block, the condition and pandas' error; correct the filter and run the analysis again. See [How Francis applies a filter](#how-francis-applies-a-filter).

**My filter expression doesn't work — the column name looks right.**

Check for dots. Francis converts dots to underscores on load, so `key_resp.rt` in your original file becomes `key_resp_rt` in the app. Use underscores in all filter expressions.

**The output has `NaN` for some participants in a condition.**

Either (a) the participant had no trials matching that condition after filtering, or (b) the number of valid trials fell below the **Minimum trials per condition** threshold. (Count is the exception: a condition without trials is reported as 0.) Enable *Include trial counts* in the sidebar and re-run to see the `_trls_final` column, which shows exactly how many trials were used.

**My error rate denominator is lower than expected.**

Check whether a **Missing Data Removal** block is removing no-response trials. If non-responses should enter the denominator (so they can be counted as errors), remove the RT column from the Missing Data Removal block. Then use the **Exclude trials with no response** option in the Proportions tab to handle non-responses selectively: untick it to count them as errors, or tick it to exclude them from both numerator and denominator.

**Outlier rejection was skipped for some conditions.**

Francis requires at least 4 valid trials to compute reliable outlier bounds. Conditions below this threshold are listed in a warning after the analysis runs.

**I want to apply extreme-value bounds to RT analyses only, not to error rate denominators.**

Keep the Extreme Value Rejection block and tick **Include trials removed by Extreme Value Rejection** in the Proportions blocks that should count all trials. Alternatively, omit the Extreme Value Rejection block and add a Trial Filter expression inside each Averages block (e.g. `key_resp_rt >= 0.15 and key_resp_rt <= 4.0`), so the bounds apply only to those RT analyses.

**Can I compute something other than error rates in the Proportions tab?**

Yes. The tab computes any ratio of the form *numerator trials ÷ denominator trials*. For example, to compute the proportion of trials that were incongruent, set the target column to `congruency`, numerator to `incongruent`, and denominator to `congruent, incongruent`.
