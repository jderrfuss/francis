# Francis - Advanced Data Preprocessing and Collation
# Copyright (C) 2026 Jan Derrfuss
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU Affero General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option) any
# later version. This program is distributed WITHOUT ANY WARRANTY; without even
# the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/>. Source: https://github.com/jderrfuss/francis

"""Francis — a single-file Streamlit app for preprocessing and collating
PsychoPy CSV output into one analysis-ready spreadsheet.

Execution model: like every Streamlit script, this file runs top to bottom on
every user interaction (a "rerun"). There is no callback graph — widget values
persist in st.session_state across reruns. The browser caches preprocessing
until its data or settings change. Comments throughout flag the places where this model
needs care (e.g. re-asserting multiselect state, caching the parsed upload).

Pipeline order (top to bottom in this file):
  1. Helper / engine functions and the expression-safety allowlist.
  2. Sidebar: upload + global filters (minimum rows, loop filter).
  3. Ordered preprocessing blocks (new columns, missing-data and extreme-value
     removal) applied to the filtered frame.
  4. Analysis tabs (Averages, Proportions, Sums, Counts) that build per-condition
     configs from the preprocessed frame.
  5. Download logic that freezes the results and settings together in a ZIP.

User-supplied filter / recode / formula expressions are evaluated by pandas, so
every one is vetted by _check_expr_safety (an AST allowlist plus a constant-fold
size guard) before it reaches df.query / df.eval.
"""

# stlite: browser prototype. This is a copy of francis_app/app.py (commit
# e738175) adapted to run in the browser via stlite (Pyodide). Every change from
# the server version is marked with a "# stlite:" comment. See README.md here.

import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
import numpy as np
import zipfile
import io
import re
import ast
import unicodedata
import math
import tokenize
import os
import sys
import uuid
import datetime
import json
import warnings  # stlite: concat_files
# stlite: sqlite3 removed with the visit counter (see below).
import hashlib
import time  # stlite: timings for the diagnostics panel
import asyncio  # stlite: cooperative progress / cancellation
import gc  # stlite: release obsolete datasets before another upload
import copy  # stlite: preserve setup while a replacement decision is pending
from analysis_engine import (  # stlite: fast analysis
    NO_DV, analyze_vectorised_steps, AnalysisUnits, FilterOutcomes, select_units_steps, query_unit, unit_keep_values,
    condition_rows, error_text, unit_frame, SELECTED, EMPTY, SKIPPED, FAILED, UNDECIDED, STAGE_LABELS,
    BACKTICK_RE, parse_expression, expression_names, is_infinity, is_text_dtype, text_columns_listed,
    text_ordering_issue, query_frame)

# stlite: shallow frames isolate writes without eagerly copying every column.
# pandas 3 always works this way and deprecates the option.
if int(pd.__version__.split('.')[0]) < 3:
    pd.options.mode.copy_on_write = True
# stlite: keep text in object columns, as in pandas 2. pandas 3's default 'str'
# dtype would change behaviour without an error: with pyarrow installed its
# regular expressions are ASCII-only (a 'réponse.rt' column became
# 'r_ponse_rt'), text columns refuse numbers (e.g. a Recode output), and
# astype(str) keeps blanks as missing instead of 'nan'. User filters and
# formulas run on these columns too, so keep the pandas 2 behaviour throughout.
pd.set_option('future.infer_string', False)
from collections import Counter

_T_RUN0 = time.perf_counter()  # stlite: start of this run, for the diagnostics panel
_DATA_ALIASES = ('_df_raw', '_pipeline', '_pp_snap', '_snap', 'df_main_process',
                 'df_row_filtered', 'df_rt_res', 'df_err_res', 'final_df', 'res_df')  # stlite


def wasm_memory_mb():
    """stlite: current size of Pyodide's WebAssembly heap in MB, or None.

    WebAssembly memory only ever grows, so this is the high-water mark of the
    tab's Python memory use. Shown in the diagnostics panel for testing.
    """
    try:
        import pyodide_js
        return pyodide_js._module.HEAPU8.length / (1024 * 1024)
    except Exception:
        return None

# ==========================================
# 1. HELPER FUNCTIONS
# ==========================================

# stlite: the SQLite visit counter (DB_PATH / track_visit) is removed. In the
# browser the database would live in each visitor's own tab memory, so it could
# never count anything. Page loads can be counted from the web server's log.

# stlite: Paco's yield-before-Streamlit checkpoint, generalised to any unit.
def finish_steps(steps):
    """Run the same calculation synchronously in native/Pyodide harnesses."""
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


async def report_progress(progress, done, total, text):
    for _ in range(3):
        await asyncio.sleep(0)
    # Every checkpoint calls Streamlit to service Cancel. Timed redraws avoid
    # Paco's fixed 50 ms pause for every ten fast conditions.
    progress.progress(min(done / max(total, 1), 1.0),
                      text=f"{text}: {done:,} of {total:,}")
    now = time.perf_counter()
    if now - st.session_state.get('_progress_redraw_at', 0) >= 0.1:
        st.session_state._progress_redraw_at = now
        await asyncio.sleep(0.01)


async def await_steps(steps, progress):
    try:
        while True:
            try:
                done, total, text = next(steps)
            except StopIteration as result:
                # Service a final Cancel/rerun before publishing the result,
                # without replacing useful file/row counts with "1 of 1".
                for _ in range(3):
                    await asyncio.sleep(0)
                if isinstance(progress, DelayedBusyStatus):
                    progress.progress(1., text='Finished')  # internal; never displayed
                else:
                    progress.empty()
                return result.value
            await report_progress(progress, done, total, text)
    finally:
        steps.close()  # cancelled generators release their partial frames/buffers


def progress_with_cancel(slot, key, on_cancel):
    with slot.container():
        # stlite: stack controls so narrow sidebars never split "Cancel".
        bar = st.empty()
        st.button("Cancel", key=key, on_click=on_cancel)
    return bar


# stlite: internal analysis phases use different denominators. Show one stable
# status instead of pretending that their local counts form an overall percent.
class DelayedBusyStatus:
    def __init__(self, slot, key, on_cancel, message, delay=0.35):
        self.slot = slot
        self.key = key
        self.on_cancel = on_cancel
        self.message = message
        self.delay = delay
        self.started = time.perf_counter()
        self.status = None

    def progress(self, value, *, text):
        if self.status is None:
            # Do not flash a working indicator for a result already completed.
            if text == 'Finished' or time.perf_counter() - self.started < self.delay:
                self.slot.empty()  # still a Streamlit cancellation/rerun checkpoint
                return
            with self.slot.container():
                self.status = st.empty()
                st.button('Cancel', key=self.key, on_click=self.on_cancel)
        # Repeating identical text services Cancel without changing the visual
        # status as conditions, participant statistics and CSV stages alternate.
        self.status.info(self.message, icon='⏳')


async def run_with_progress(steps, key, on_cancel, container=None, busy_message=None):
    slot = (container if container is not None else st).empty()
    progress = (DelayedBusyStatus(slot, key, on_cancel, busy_message)
                if busy_message else progress_with_cancel(slot, key, on_cancel))
    try:
        return await await_steps(steps, progress)
    finally:
        slot.empty()


def release_dataset():
    for key in list(st.session_state):
        if key in ('_df_raw', '_name_col', '_load_msgs', '_pipeline_cache',
                   '_raw_file_counts', '_export_snapshot', '_export_attempt', '_preproc_snapshot',
                   '_last_parsed_sig', '_current_upload_transition',
                   '_applied_config_file_id') or key.startswith(('_pp_', '_formula_err_', '_preview_')):
            st.session_state.pop(key, None)
    # stlite: reruns may retain names in the script namespace as well as state.
    # Drop aliases so an old processed frame/export cannot survive a new parse.
    for key in _DATA_ALIASES:
        globals().pop(key, None)
    gc.collect()


def cancel_upload():
    st.session_state._data_uploader_key = st.session_state.get('_data_uploader_key', 0) + 1
    transition = st.session_state.pop('_current_upload_transition', None)
    if transition and transition['settings'] is not None:
        st.session_state._pending_dataset_change = transition
    release_dataset()
    st.session_state._operation_notice = "Reading the upload was cancelled."


def cancel_analysis():
    st.session_state._operation_notice = "Analysis was cancelled; no new results were saved."


def cancel_preprocessed():
    st.session_state.pop('_preproc_snapshot', None)
    st.session_state._operation_notice = "Preparing preprocessed data was cancelled."
    gc.collect()


def write_csv_steps(frame, buffer, batch_rows):
    """stlite: UTF-8 bytes directly, one header, original row/column order."""
    frame.iloc[:0].to_csv(buffer, index=False, encoding='utf-8')
    for start in range(0, len(frame), batch_rows):
        yield start, len(frame), "Preparing CSV rows"
        frame.iloc[start:start + batch_rows].to_csv(
            buffer, index=False, header=False, encoding='utf-8')


def csv_steps(frame, batch_rows=5000):
    with io.BytesIO() as buffer:
        yield from write_csv_steps(frame, buffer, batch_rows)
        return buffer.getvalue()


def analysis_zip_steps(frame, report, configuration, folder, generated_at):
    def entry(filename):
        info = zipfile.ZipInfo(f'{folder}/{filename}', generated_at.timetuple()[:6])
        info.compress_type = zipfile.ZIP_DEFLATED
        info._compresslevel = 1  # ZipInfo's public compress_level needs Python 3.13.
        return info

    with io.BytesIO() as buffer:
        with zipfile.ZipFile(buffer, 'w') as archive:
            # Write batches directly into the archive to avoid buffering a second copy of the CSV.
            with archive.open(entry('results.csv'), 'w', force_zip64=True) as csv_file:
                yield from write_csv_steps(frame, csv_file, 5000)
            archive.writestr(entry('settings_report.md'), report)
            archive.writestr(entry('run_configuration.json'), configuration)
        return buffer.getvalue()


def load_data(uploaded_file):
    # stlite: synchronous adapter for regression tests; UI awaits these steps.
    return finish_steps(load_data_steps(uploaded_file))


# These patterns only decide whether a diagnostic read is worthwhile. Compare
# the actual parsed cells so quoted commas, multiline fields and blanks are
# interpreted by the same CSV parser as the analysis data.
_LEADING_ZERO_INTEGER = r'[ \t]*[+-]?0[0-9]+[ \t]*'
# Nonempty default NA tokens in the pinned pandas runtime.
_CSV_INFERENCE_TOKEN = re.compile(
    rb'[,\r\n]"?(?:(' + _LEADING_ZERO_INTEGER.encode() + rb')'
    rb'|#N/A(?: N/A)?|#NA|-?1\.#(?:IND|QNAN)|-?NaN|-?nan|<NA>|N/A|NA|NULL|None|n/a|null)'
    rb'"?(?=[,\r\n]|\Z)'
)


def csv_inference_hints(source):
    padded = set()
    has_missing = False
    with source.getbuffer() as raw:
        for match in _CSV_INFERENCE_TOKEN.finditer(raw):
            start, stop = match.span(1)
            if start == -1:
                has_missing = True
            elif padded is not None:
                if stop - start <= 64:
                    padded.add(match[1].decode('ascii'))
                if stop - start > 64 or len(padded) > 64:
                    # Bound the hint table. Check spelling directly for this file.
                    padded = None
            if has_missing and padded is None:
                break
    return padded, has_missing


def could_have_padded_integers(values):
    kind = values.dtype.kind
    if kind == 'f':
        numeric = values.to_numpy()
        return bool(np.any(np.isfinite(numeric) & (numeric == np.trunc(numeric))))
    return kind in 'iu' or (kind == 'O' and pd.api.types.infer_dtype(values) in ('mixed', 'mixed-integer'))


def csv_inference_examples(source, frame):
    """Find examples of labels altered by the normal read without changing it."""
    if frame.empty:
        return {}
    padded_tokens, check_missing = csv_inference_hints(source)
    zero_cols = ([col for col in frame if could_have_padded_integers(frame[col])]
                 if padded_tokens or padded_tokens is None else [])
    missing_cols = [col for col in frame if frame[col].hasnans] if check_missing else []
    columns = list(dict.fromkeys(zero_cols + missing_cols))
    if not columns:
        return {}

    # usecols changes field alignment when pandas infers an implicit index.
    usecols = columns if isinstance(frame.index, pd.RangeIndex) else None
    width = len(columns) if usecols is not None else len(frame.columns)
    source.seek(0)
    changes = {}
    offset = 0
    with pd.read_csv(source, dtype=str, keep_default_na=False, usecols=usecols,
                     chunksize=max(1, 100_000 // width)) as reader:
        for original in reader:
            stop = offset + len(original)
            for col in missing_cols:
                key = (col, 'missing')
                if key not in changes:
                    lost = frame[col].iloc[offset:stop].isna().to_numpy()
                    tokens = original[col][lost & original[col].notna() & original[col].ne('')]
                    if not tokens.empty:
                        changes[key] = repr(tokens.iloc[0])
            for col in zero_cols:
                key = (col, 'leading zero')
                if key not in changes:
                    if padded_tokens is None:
                        padded = original[col].str.fullmatch(_LEADING_ZERO_INTEGER, na=False).to_numpy()
                    else:
                        padded = original[col].isin(padded_tokens).to_numpy()
                    if not padded.any():
                        continue
                    tokens = original[col].to_numpy()[padded]
                    values = frame[col].iloc[offset:stop].to_numpy()[padded]
                    for token, value in zip(tokens, values):
                        if not isinstance(value, str):
                            example = token if len(token) <= 64 else token[:64] + '…'
                            changes[key] = f'{example!r} became {value}'
                            break
            if len(changes) == len(zero_cols) + len(missing_cols):
                break
            offset = stop
    return changes


def read_csv_with_diagnostics(source, path, diagnostics, warn):
    frame = pd.read_csv(source)
    try:
        changes = csv_inference_examples(source, frame)
    except (TypeError, ValueError, IndexError):
        warn(f"Could not check {path!r} for leading-zero values or text interpreted as missing.")
    else:
        for key, example in changes.items():
            entry = diagnostics.setdefault(key, {'count': 0, 'examples': []})
            entry['count'] += 1
            if len(entry['examples']) < 3:
                entry['examples'].append(f'{example} in {path!r}')
    return frame


def mixed_csv_type_warnings(frame, file_spans):
    """Describe text mixed with non-text CSV values using the final column names."""
    infer_dtype = pd.api.types.infer_dtype
    for column in frame.select_dtypes(include='object'):
        values = frame[column]
        # Ignore numeric dtype differences and columns containing only text and blanks.
        if infer_dtype(values) not in ('mixed', 'mixed-integer'):
            continue
        if not any(isinstance(value, str) for value in values):
            continue

        files_by_type = {}
        for path, start, stop in file_spans:
            kind = infer_dtype(values.iloc[start:stop])
            if kind != 'empty':
                files_by_type.setdefault(kind, []).append(path)

        details = []
        for kind, paths in files_by_type.items():
            label = {'string': 'text', 'mixed': 'mixed types',
                     'mixed-integer': 'mixed types'}.get(kind, kind)
            examples = ', '.join(repr(path) for path in paths[:3])
            if len(paths) > 3:
                examples += f' and {len(paths) - 3:,} more'
            details.append(f'{label} in {examples}')
        yield (
            f"Column {column!r} mixes text with other value types ({', '.join(details)}). "
            "Conditions can split and filters can omit trials. "
            "Check this column in the source CSVs before interpreting results."
        )


def _pandas2_common_type(dtypes):
    """pandas 2.3's find_common_type for NumPy types."""
    dtypes = list(dict.fromkeys(dtypes))
    if len(dtypes) == 1:
        return dtypes[0]
    if any(d.kind == 'b' for d in dtypes) and any(d.kind in 'iufc' for d in dtypes):
        return np.dtype(object)
    return _numpy_common_type(dtypes)


def _numpy_common_type(dtypes):
    try:
        common = np.result_type(*dtypes)
    except TypeError:
        return np.dtype(object)
    return np.dtype(object) if common.kind in 'mMSU' else common


def _pandas2_concat_column(parts, rows):
    """One combined column as pandas 2.3's concat built it. parts: per file,
    the column's values, or None if the file lacks the column; rows: rows per
    file. (With copy-on-write on, as here, pandas 2's read_csv kept each column
    in its own block, so concat typed every column on its own.)"""
    na = [values is None or (values.dtype.kind not in 'iub' and bool(pd.isna(values).all()))
          for values in parts]
    present = [values.dtype for values in parts if values is not None]
    first = parts[0]
    if first is not None and all(
            values is not None and not missing and (values.dtype == first.dtype or values.dtype.kind in 'iub')
            for values, missing in zip(parts, na)):
        return np.concatenate(parts)  # pandas 2's uniform join units: NumPy's promotion

    has_none = len(present) < len(parts)
    if not has_none and len(set(present)) == 1:
        target = present[0]
    else:
        typed = [values.dtype for values, missing in zip(parts, na) if not missing] or present
        target = _pandas2_common_type(typed)
        if has_none:
            target = (np.dtype(object) if target.kind == 'b' else
                      np.dtype(np.float64) if target.kind in 'iu' else target)
    fill = np.nan if target.kind in 'fcO' or (target.kind in 'iu' and has_none) else None
    filled = []
    for values, missing, n in zip(parts, na, rows):
        if (fill is None and values is not None) or not missing:
            filled.append(values)
        else:
            value = None if values is not None and values.dtype == object and n and values[0] is None else fill
            filled.append(np.full(n, value, dtype=target))
    kinds = {values.dtype.kind for values in filled}
    if len({values.dtype for values in filled}) > 1:
        if any(len(values) for values in filled):
            common = _numpy_common_type({values.dtype for values in filled})
            filled = [values.astype(common, copy=False) for values in filled]
        elif not (kinds <= set('iuf') or kinds <= set('biu')):
            filled = [values.astype(object, copy=False) for values in filled]
            kinds = {'O'}
    result = np.concatenate(filled)
    if 'b' in kinds and result.dtype.kind in 'iuf':
        result = result.astype(object, copy=False)
    return result


def concat_files(frames):
    """pd.concat(frames, ignore_index=True) with the column types of pandas 2.3.

    pandas 3 no longer ignores files without rows (header-only CSVs, whose
    columns are all object) or columns that are blank in a file when it
    chooses a combined column's type. One header-only file in a ZIP then made
    every RT column object, and a True/False column blank in one file kept
    True/False where pandas 2 wrote 1.0/0.0. This reproduces pandas 2.3.3's
    rules (with copy-on-write on, as the released app ran it) for the column
    types read_csv gives (integer, float, true/false, object), so both versions
    give the same frame."""
    if len(frames) < 2:
        return pd.concat(frames, ignore_index=True)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', FutureWarning)
        columns = pd.concat([frame.iloc[:0] for frame in frames]).columns
    takes = [frame.columns.get_indexer(columns) for frame in frames]
    rows = [len(frame) for frame in frames]
    data = {column: _pandas2_concat_column(
                [None if take[j] < 0 else frame.iloc[:, take[j]].to_numpy() for frame, take in zip(frames, takes)],
                rows)
            for j, column in enumerate(columns)}
    # The arrays are new (np.concatenate), so the frame can own them.
    return pd.DataFrame(data, columns=columns, copy=False)


_CSV_INFERENCE_LABELS = {
    'leading_zero': 'Leading zeros removed',
    'text_missing': 'Text read as missing',
}


def load_data_steps(uploaded_file):
    """Handles Zip or CSV uploads, merges them, and adds a filename bookkeeping
    column, with zip-bomb / OOM protection.

    Returns (full_df, name_col, messages). On failure full_df is None.
    `name_col` is normally 'file_name' but falls back to 'file_name_francis'
    (then _1, _2, ...) if the uploaded data already contains a 'file_name'
    column, so the user's own column is never overwritten. Because the whole
    pipeline (grouping, row filter, shifts) keys on this column, it is threaded
    downstream rather than hard-coded.

    `messages` is a list of (kind, text) tuples for upload warnings, errors
    and CSV inference notices. They are collected rather than emitted because the
    parse result is cached by content hash: an st.warning emitted here would
    appear only on the single rerun that parses the upload and vanish on the
    next interaction. The call site caches the list alongside the frame and
    re-displays it on every rerun while the upload is active.
    """
    all_dfs = []                 # list of (source_path, df)
    msgs = []
    inference_diagnostics = {}
    def _warn(text): msgs.append(('warning', text))
    def _error(text): msgs.append(('error', text))

    # --- SECURITY LIMITS ---
    MAX_FILE_MB = 50
    MAX_TOTAL_MB = 200           # uncompressed zip-bomb / OOM guard
    MAX_OUTPUT_MB = 1000         # cap on in-RAM frame footprint after concat
    MAX_SINGLE_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
    MAX_TOTAL_BYTES = MAX_TOTAL_MB * 1024 * 1024
    progress_total, progress_text = 1, "Reading CSV"  # stlite: one continuous bar

    # Streamlit reuses the upload buffer across reruns; rewind defensively so a
    # prior read can never leave us positioned mid-stream.
    try:
        uploaded_file.seek(0)
    except Exception:
        pass

    if uploaded_file.name.lower().endswith('.zip'):
        try:
            with zipfile.ZipFile(uploaded_file) as z:
                total_uncompressed_size = 0

                csv_members = [n for n in z.namelist()
                               if n.lower().endswith('.csv') and not n.startswith('__MACOSX')]
                # stlite: name-based ZIP lookup would read the last repeated
                # entry twice. Reject ambiguous CSV paths before reading any.
                repeated_paths = sorted(n for n, count in Counter(csv_members).items() if count > 1)
                if repeated_paths:
                    listed = ', '.join(repr(n) for n in repeated_paths[:8])
                    extra = f" (and {len(repeated_paths) - 8} more)" if len(repeated_paths) > 8 else ''
                    _error(f"Upload rejected: repeated CSV paths in the ZIP: {listed}{extra}. "
                           "Each CSV must have a unique path.")
                    return None, 'file_name', msgs
                progress_total, progress_text = len(csv_members), "Reading files"
                for file_i, filename in enumerate(csv_members):
                    yield file_i, progress_total, progress_text  # stlite
                    if filename.lower().endswith('.csv') and not filename.startswith('__MACOSX'):

                        # 1. Fast metadata check (header)
                        info = z.getinfo(filename)
                        if info.file_size > MAX_SINGLE_FILE_BYTES:
                            _warn(f"Skipped '{filename}': Header claims it exceeds {MAX_FILE_MB}MB.")
                            continue

                        # 2. Robust stream check. Read the member defensively: an
                        # encrypted entry raises RuntimeError and a bad-CRC entry
                        # raises BadZipFile mid-read. Handle both per file so a
                        # single bad member is skipped rather than crashing the
                        # page or aborting the whole upload (the outer handler
                        # only covers a ZIP broken at the archive level).
                        try:
                            with z.open(filename) as f:
                                raw_bytes = f.read(MAX_SINGLE_FILE_BYTES + 1)
                        except Exception:
                            _warn(f"Skipped '{filename}': could not be read (encrypted or corrupt).")
                            continue

                        if len(raw_bytes) > MAX_SINGLE_FILE_BYTES:
                            _warn(f"Skipped '{filename}': Actual size exceeds {MAX_FILE_MB}MB during decompression.")
                            continue

                        total_uncompressed_size += len(raw_bytes)
                        if total_uncompressed_size > MAX_TOTAL_BYTES:
                            # Refuse outright rather than return a silently truncated dataset.
                            _error(
                                f"Upload rejected: total uncompressed data exceeds the "
                                f"{MAX_TOTAL_MB}MB limit. Please upload a smaller ZIP."
                            )
                            return None, 'file_name', msgs

                        try:
                            df = read_csv_with_diagnostics(io.BytesIO(raw_bytes), filename, inference_diagnostics, _warn)
                            all_dfs.append((filename, df))
                        except Exception as error:
                            # stlite: keep the readable files, with a cached,
                            # filename-specific warning on every later rerun.
                            if isinstance(error, pd.errors.EmptyDataError):
                                reason = "empty CSV (no columns found)"
                            elif isinstance(error, UnicodeError):
                                reason = "unsupported text encoding"
                            elif isinstance(error, pd.errors.ParserError):
                                reason = "invalid CSV format"
                            else:
                                reason = "CSV could not be parsed"
                            _warn(f"Skipped '{filename}': {reason}.")
                            continue
        except zipfile.BadZipFile:
            _error("The uploaded file is not a valid ZIP archive.")
            return None, 'file_name', msgs

    elif uploaded_file.name.lower().endswith('.csv'):
        # Streamlit already limits the initial upload size, so native CSVs are safe
        try:
            yield 0, progress_total, progress_text  # stlite: one parse remains atomic
            df = read_csv_with_diagnostics(uploaded_file, uploaded_file.name, inference_diagnostics, _warn)
        except Exception:
            _error("The uploaded CSV file could not be read.")
            return None, 'file_name', msgs
        all_dfs.append((uploaded_file.name, df))

    if not all_dfs:
        # Report the empty-result case explicitly; otherwise the only feedback
        # would be the generic "Could not read files" message in the sidebar.
        _error("No readable CSV files were found in the upload.")
        return None, 'file_name', msgs

    # Resolve each file's identifier. Use the bare basename when it is unique;
    # for basenames that occur in more than one file (e.g. 's1/data.csv' and
    # 's2/data.csv') use the complete ZIP path so they stay distinct even when
    # different participants have identically named nested session folders.
    # This preserves file identities for grouping, row-count filters and shifts.
    # Build the per-row labels in concat order so the bookkeeping
    # column can be inserted after we know the final (normalised) column set.
    basenames = [os.path.basename(p) for p, _ in all_dfs]
    collided = {b for b, n in Counter(basenames).items() if n > 1}
    name_values = []
    file_spans = []
    for (path, df), base in zip(all_dfs, basenames):
        if df.empty:
            _warn(f"'{path}' has a header but no data rows and contributes no trials.")
        if base in collided:
            label = path
        else:
            label = base
        file_spans.append((path, len(name_values), len(name_values) + len(df)))
        name_values.extend([label] * len(df))

    # Primary guard (pre-concat): heterogeneous column sets make concat union
    # into a wide, NaN-filled frame that can vastly exceed the sum of its
    # inputs — and the allocation happens DURING pd.concat, so the post-concat
    # memory check below would never get the chance to run. Estimate the
    # concatenated footprint from the already-parsed frames (rows x
    # union-of-raw-columns x 8 bytes, the float64/NaN floor) and refuse
    # before allocating it.
    total_rows = sum(len(df) for _, df in all_dfs)
    union_cols = set()
    for _, df in all_dfs:
        union_cols.update(df.columns)
    est_mb = total_rows * len(union_cols) * 8 / (1024 * 1024)
    if est_mb > MAX_OUTPUT_MB:
        _error(
            f"Upload rejected: collating these files would need at least "
            f"~{est_mb:,.0f}MB of memory (limit {MAX_OUTPUT_MB}MB), likely "
            f"because many CSVs have non-overlapping columns."
        )
        return None, 'file_name', msgs

    # stlite: include object/string cells and missing columns in the existing
    # 1000 MB guard before allocating concat. Keep existing upload limits.
    estimated_bytes = sum(int(df.memory_usage(deep=True).sum())
                          + len(df) * (len(union_cols) - len(df.columns)) * 8
                          for _, df in all_dfs)
    estimated_bytes += sum(len(str(label).encode('utf-8')) + 64 for label in name_values)
    if estimated_bytes > MAX_OUTPUT_MB * 1024 * 1024:
        _error(f"Upload rejected: estimated collated data exceeds the {MAX_OUTPUT_MB}MB memory limit.")
        return None, 'file_name', msgs
    # stlite: service Cancel before concat without resetting a completed bar.
    # Collation is brief for typical studies, so it needs no separate UI phase.
    yield progress_total, progress_total, progress_text
    full_df = concat_files([df for _, df in all_dfs])
    all_dfs.clear()  # stlite: release source frames promptly after concat
    source_columns = list(full_df.columns)
    full_df.columns = full_df.columns.str.strip().str.replace(r'\W+', '_', regex=True)

    # Normalising punctuation to '_' can map two distinct source columns onto the
    # same name (e.g. 'key_resp.rt' and 'key_resp_rt' both become 'key_resp_rt').
    # Duplicate labels make df[col] return a DataFrame and break selection
    # downstream, so rename the later occurrence(s) with a numeric suffix and tell
    # the user which names clashed.
    cols = list(full_df.columns)
    if len(set(cols)) < len(cols):
        original = set(cols)
        used, renamed, new_cols = set(), [], []
        for c in cols:
            if c not in used:
                used.add(c)
                new_cols.append(c)
            else:
                i = 2
                cand = f"{c}_{i}"
                while cand in original or cand in used:
                    i += 1
                    cand = f"{c}_{i}"
                used.add(cand)
                new_cols.append(cand)
                renamed.append(c)
        full_df.columns = new_cols
        _warn(
            "After normalising column names, some clashed and were renamed with a "
            f"numeric suffix so they stay distinct: {', '.join(sorted(set(renamed)))}. "
            "This usually means a file mixes dot-style and underscore-style names "
            "(e.g. 'key_resp.rt' and 'key_resp_rt')."
        )

    # Pick the name for the bookkeeping column. Normally 'file_name', but if the
    # data already has its own 'file_name' column we must not clobber it, so fall
    # back to 'file_name_francis' (then _1, _2, ...). Checked against the
    # normalised columns so a user column like 'file name' is also detected.
    name_col = 'file_name'
    if name_col in full_df.columns:
        base_name, suffix = 'file_name_francis', 0
        name_col = base_name
        while name_col in full_df.columns:
            suffix += 1
            name_col = f"{base_name}_{suffix}"
        _warn(
            "Your files already contain a 'file_name' column, so Francis added "
            f"its own filename column as '{name_col}' to avoid overwriting your data."
        )

    normalized_columns = dict(zip(source_columns, full_df.columns))
    full_df.insert(0, name_col, name_values)

    if collided:
        _warn(
            f"{len(collided)} filename(s) occurred in more than one folder. "
            f"Those files use their full ZIP paths in '{name_col}' so they remain distinct."
        )

    # Secondary guard (post-concat): the pre-concat estimate above uses the
    # 8-bytes-per-cell float64 floor, so a frame heavy in Python-object
    # (string) cells can still come out larger than estimated. Re-check the
    # real footprint before handing the frame back.
    output_mb = full_df.memory_usage(deep=True).sum() / (1024 * 1024)
    if output_mb > MAX_OUTPUT_MB:
        _error(
            f"Upload rejected: the collated dataset would use ~{output_mb:.0f}MB "
            f"of memory (limit {MAX_OUTPUT_MB}MB), likely due to many CSVs with "
            f"non-overlapping columns."
        )
        return None, 'file_name', msgs

    for warning in mixed_csv_type_warnings(full_df.drop(columns=name_col), file_spans):
        _warn(warning)

    for (column, kind), entry in inference_diagnostics.items():
        examples = ', '.join(entry['examples'])
        if extra := entry['count'] - len(entry['examples']):
            examples += f' and {extra:,} more file(s)'
        column = normalized_columns[column]
        if kind == 'leading zero':
            msgs.append(('leading_zero', f"Column {column!r} lost leading zeros during CSV parsing ({examples}). "
                         "Distinct IDs or condition labels can merge."))
        else:
            msgs.append(('text_missing', f"Column {column!r} contains text read as missing during CSV parsing ({examples}). "
                         "If these values are IDs or condition labels, they can be omitted from the analysis."))

    return full_df, name_col, msgs

def format_val_for_name(x):
    """Helper to format numbers nicely (1.0 -> '1')."""
    try:
        f = float(x)
        if f.is_integer(): return str(int(f))
        return str(x)
    except (ValueError, TypeError):
        return str(x)

def clean_col_name(col):
    """Removes non-alphanumeric chars (except underscore) for safety."""
    return re.sub(r'\W+', '', col)

def format_col_val_label(col, val):
    clean_col = clean_col_name(col)
    val_str = format_val_for_name(val)
    if val_str and val_str[0].isalpha():
        return f"{clean_col}{val_str.capitalize()}"
    else:
        return f"{clean_col}{val_str}"

def sort_combs(combs, by_cols):
    """Sort condition combinations for the preview/config builders.

    Collation easily produces a condition column that mixes types (file A has
    `block` as numbers, file B has a stray text value in the same column), and
    the natural sort then raises TypeError. Fall back to a string-keyed sort:
    clean numeric columns keep their numeric ordering, mixed columns sort
    lexicographically instead of failing the whole block."""
    try:
        return combs.sort_values(by=by_cols)
    except TypeError:
        return combs.sort_values(by=by_cols, key=lambda s: s.astype(str))

def fmt_query_value(val):
    """Render a data value as a literal for a generated pandas-query string.

    Strings go through repr() so quotes and backslashes in the data (e.g. a
    condition value of don't) are escaped correctly; naive '{val}' quoting
    would produce a SyntaxError for them. str() first because a numpy str_
    subclass would repr as "np.str_('x')" instead of a plain quoted literal.
    Non-strings (numbers, booleans) keep their plain str() rendering."""
    return repr(str(val)) if isinstance(val, str) else str(val)

# Cap on the number of conditions a single analysis block may generate. Each
# distinct combination of the grouping columns' values becomes one condition,
# and analyze_data_blocks runs one df.query PER condition PER participant — so an
# unbounded count (the classic foot-gun: grouping on a continuous reaction-time
# column instead of a categorical factor) turns into a per-request CPU/memory
# blow-up that freezes the single-process app. The expression constant-fold guard
# does not cover this — the generated queries are individually valid. Blocks that
# breach the cap are skipped with a clear message rather than executed.
MAX_CONDITIONS_PER_BLOCK = 500

class _TooManyConditions(Exception):
    """Raised when a block's grouping columns yield more than
    MAX_CONDITIONS_PER_BLOCK conditions (almost always a continuous column picked
    by mistake). Carries the offending count in args[0]."""

# Separate work limit for listing conditions when a trial filter gives no plain
# true/false value per trial: each candidate value combination of each such
# participant is then checked with its own query.
MAX_CANDIDATE_CHECKS = 10_000

class _TooManyCandidates(Exception):
    """Listing conditions would need more than MAX_CANDIDATE_CHECKS queries."""

# --- OUTLIER CALCULATION FUNCTIONS ---

def calculate_mad_bounds(series, threshold):
    median = series.median()
    abs_deviations = (series - median).abs()
    mad = 1.4826 * abs_deviations.median()
    if mad == 0: return (-np.inf, np.inf)
    lower = median - (threshold * mad)
    upper = median + (threshold * mad)
    return lower, upper

def calculate_double_mad_bounds(series, threshold):
    """Calculates asymmetric bounds using Double MAD. Permissive if MAD is 0."""
    median = series.median()
    left_split = series[series <= median]
    right_split = series[series >= median]
    
    mad_left = 1.4826 * (left_split - median).abs().median()
    mad_right = 1.4826 * (right_split - median).abs().median()
    
    if mad_left == 0: lower = -np.inf
    else: lower = median - (threshold * mad_left)

    if mad_right == 0: upper = np.inf
    else: upper = median + (threshold * mad_right)
        
    return lower, upper

def calculate_sd_bounds(series, threshold):
    mean = series.mean()
    sd = series.std()
    if sd == 0: return (-np.inf, np.inf)
    lower = mean - (threshold * sd)
    upper = mean + (threshold * sd)
    return lower, upper

def calculate_trimmed_bounds(series, percent):
    lower = series.quantile(percent / 100.0)
    upper = series.quantile(1 - (percent / 100.0))
    return lower, upper

def parse_values_string(val_str):
    if not val_str.strip(): return []
    parts = [p.strip() for p in val_str.split(',')]
    clean_parts = []
    for p in parts:
        try:
            f = float(p)
            if f.is_integer(): clean_parts.append(int(f))
            else: clean_parts.append(f)
        except ValueError:
            clean_parts.append(p.strip("'").strip('"'))
    return clean_parts

def derive_rt_col(corr_col):
    """Derive the paired RT column name from a PsychoPy accuracy column name.
    Handles both underscore-style (key_resp_corr → key_resp_rt) and
    dot-style (key_resp.corr → key_resp.rt) naming conventions for response components."""
    if corr_col and corr_col.endswith('_corr'):
        return corr_col[:-5] + '_rt'
    if corr_col and corr_col.endswith('.corr'):
        return corr_col[:-5] + '.rt'
    return ''

# Expression nodes permitted in user-supplied filter / recode / formula text.
# This is an ALLOWLIST: only column names, literals, boolean / comparison /
# arithmetic operators and list / tuple literals (for `x in [...]`) are accepted.
# Filters and Recode conditions allow no calls. Custom Formula can opt in to
# the specific direct maths calls below. Attribute access remains outside the
# allowlist so expressions cannot invoke arbitrary methods on columns.
_ALLOWED_EXPR_NODES = (
    ast.Expression,
    ast.BoolOp, ast.And, ast.Or,
    ast.UnaryOp, ast.Not, ast.USub, ast.UAdd, ast.Invert,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv,
    ast.Mod, ast.Pow, ast.BitAnd, ast.BitOr, ast.BitXor,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.Name, ast.Load, ast.Constant, ast.List, ast.Tuple,
)
_FORMULA_MATH_FUNCTIONS = {
    'sqrt': math.sqrt, 'abs': abs, 'log': math.log, 'log10': math.log10, 'exp': math.exp,
    'floor': math.floor, 'ceil': math.ceil, 'log1p': math.log1p, 'expm1': math.expm1,
}

# Backtick-quoted column names (e.g. `2back`) are a pandas extension, not valid
# Python, so they must be removed before ast.parse can run. Their contents are
# only ever looked up as a column label — never evaluated as code — so swapping
# each one for a placeholder identifier is safe and preserves the surrounding
# structure for validation.
# Quote-aware, like pandas' own tokenizer: a backtick inside a quoted text value
# (label == "`go`") is part of the text, not the start of a column name.
_BACKTICK_RE = BACKTICK_RE   # defined in analysis_engine, which checks the names in filters


def _without_backticks(expr):
    """expr with each backticked column name replaced by a placeholder name."""
    return _BACKTICK_RE.sub(lambda m: m.group(1) or '_fg_col_', expr)


def _has_comment(cleaned):
    """True if the expression contains a # comment (not # inside quoted text).
    In a trial filter a comment would swallow what Francis appends to it (e.g.
    the closing bracket of a condition), so trial filters may not contain
    comments. Recode conditions and formulas are used as entered and may."""
    try:
        return any(token.type == tokenize.COMMENT
                   for token in tokenize.generate_tokens(io.StringIO(cleaned).readline))
    except (tokenize.TokenError, SyntaxError):
        return False   # unreadable anyway: ast.parse reports it

# The arithmetic operators allowed above can still exhaust CPU / memory
# when both operands are constants: pandas folds a pure-constant subexpression in
# Python before handing it to numexpr, so `9**9**9**9` builds a 370-million-digit
# integer (CPU/GIL burn) and `'a' * 10**9` allocates a gigabyte string. The AST
# walk cannot see this — `**` and `*` are allowed nodes. So after the node check
# we additionally fold the constant parts of the expression under a size ceiling
# and reject any breach. Column-involving arithmetic is intentionally NOT bounded:
# it runs in numpy/numexpr with fixed-width types and overflows rather than growing
# without limit, so `col**2`, `col*col`, `2*col` and `rt*1000000000` (ns scaling)
# stay valid. String repetition is rejected outright — `'a'*col` would repeat a
# column element-wise on the engine='python' Recode path, which folding can't see.
_MAX_CONST_DIGITS = 100       # ceiling on a folded integer's decimal length (pre-pow estimate)
_MAX_CONST_STRLEN = 100_000   # ceiling on a folded string's length
_MAX_RESULT_BITS = 512        # backstop on any folded integer (~154 digits)

class _ExprTooHeavy(Exception):
    """Raised when folding a constant subexpression would exceed a size cap."""

_VAR_TERM = object()  # marks a subtree that references a column — not a pure constant

_CONST_BINOPS = {
    ast.Add: lambda a, b: a + b,   ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,  ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a ** b,
    ast.BitAnd: lambda a, b: a & b, ast.BitOr: lambda a, b: a | b,
    ast.BitXor: lambda a, b: a ^ b,
}

def _pow_too_big(base, exp):
    """True if base**exp would exceed the digit ceiling, decided WITHOUT computing
    it. Only int**int with a non-negative exponent grows a Python big integer; a
    float operand overflows to inf in O(1) and a negative exponent yields a float."""
    if isinstance(base, bool) or isinstance(exp, bool):
        return False
    if isinstance(base, int) and isinstance(exp, int) and exp >= 0 and abs(base) >= 2:
        # len(str(abs(base))) over-estimates digit growth per unit exponent, so the
        # bound is conservative; base is already folded-and-bounded, so str() is cheap.
        return exp * len(str(abs(base))) > _MAX_CONST_DIGITS
    return False

def _fold_const(node):
    """Fold the constant parts of an allow-listed expression under a size cap.

    Returns the folded Python value for a constant subtree, or `_VAR_TERM` for any
    subtree that references a column. Raises `_ExprTooHeavy` if a `Pow`/`Mult` (or
    a folded literal) would breach a ceiling, or on string repetition. Both
    operands of every BinOp are folded BEFORE the column short-circuit, so a
    dangerous constant subexpression is caught even next to a column (e.g.
    `col + 9**9**9`)."""
    if isinstance(node, ast.Expression):
        return _fold_const(node.body)
    if isinstance(node, ast.Constant):
        # str AND bytes: a long bytes literal is just as expensive to hold, and
        # bytes is not a str, so it would otherwise slip past this cap.
        if isinstance(node.value, (str, bytes)) and len(node.value) > _MAX_CONST_STRLEN:
            raise _ExprTooHeavy
        return node.value
    if isinstance(node, ast.Name):
        return _VAR_TERM
    if isinstance(node, ast.Call):
        # Calls reach the fold only after validation of the name and arguments.
        # Fold their arguments and preserve constant integer results from abs()
        # so they cannot bypass the checks on a surrounding operation.
        argument = _fold_const(node.args[0])
        if argument is _VAR_TERM:
            return _VAR_TERM
        try:
            return _FORMULA_MATH_FUNCTIONS[node.func.id](argument)
        except (TypeError, ValueError, OverflowError):
            return _VAR_TERM
    if isinstance(node, (ast.List, ast.Tuple)):
        for elt in node.elts:
            _fold_const(elt)
        return _VAR_TERM
    if isinstance(node, ast.BoolOp):
        for v in node.values:
            _fold_const(v)
        return _VAR_TERM
    if isinstance(node, ast.Compare):
        _fold_const(node.left)
        for c in node.comparators:
            _fold_const(c)
        return _VAR_TERM
    if isinstance(node, ast.UnaryOp):
        val = _fold_const(node.operand)
        if val is _VAR_TERM:
            return _VAR_TERM
        try:
            if isinstance(node.op, ast.USub):   return -val
            if isinstance(node.op, ast.UAdd):   return +val
            if isinstance(node.op, ast.Invert): return ~val
            if isinstance(node.op, ast.Not):    return not val
        except Exception:
            return _VAR_TERM
        return _VAR_TERM
    if isinstance(node, ast.BinOp):
        left = _fold_const(node.left)
        right = _fold_const(node.right)
        # Reject str/bytes repetition outright: 'a'*1e9, b'a'*1e9, 'a'*col,
        # ('a'+'b')*col. bytes must be included — it is not a str, so without it
        # `b'a' * 10**9` folds to a gigabyte buffer right here inside the check.
        if isinstance(node.op, ast.Mult) and (isinstance(left, (str, bytes)) or isinstance(right, (str, bytes))):
            raise _ExprTooHeavy
        # A column operand → numpy/numexpr, fixed width, cannot explode.
        if left is _VAR_TERM or right is _VAR_TERM:
            return _VAR_TERM
        if isinstance(node.op, ast.Pow) and _pow_too_big(left, right):
            raise _ExprTooHeavy
        fn = _CONST_BINOPS.get(type(node.op))
        if fn is None:
            return _VAR_TERM
        try:
            result = fn(left, right)
        except _ExprTooHeavy:
            raise
        except Exception:
            # ZeroDivisionError, TypeError, etc. — a runtime error, not a safety
            # problem; let pandas raise it at evaluation time.
            return _VAR_TERM
        if isinstance(result, bool):
            return result
        if isinstance(result, int) and result.bit_length() > _MAX_RESULT_BITS:
            raise _ExprTooHeavy
        if isinstance(result, (str, bytes)) and len(result) > _MAX_CONST_STRLEN:
            raise _ExprTooHeavy
        return result
    # Any other allow-listed node: treat as non-constant.
    return _VAR_TERM

def _check_expr_safety(expr, *, allow_math=False):
    """Return True only if `expr` is built solely from allow-listed nodes AND its
    constant subexpressions stay within the folding size caps.

    Vets every user-supplied expression before it reaches df.query / df.eval.
    Attribute access and arbitrary calls are rejected. The constant-fold pass
    also blocks the arithmetic
    resource-exhaustion that the operator allowlist alone permits (`9**9**9**9`,
    `'a'*10**9`). Empty expressions are treated as safe (no-op). Anything that
    fails to parse is rejected: pandas uses the same Python grammar, so it would
    have raised SyntaxError anyway (a too-long integer literal raises ValueError,
    also rejected here)."""
    if not expr or not expr.strip():
        return True
    cleaned = _without_backticks(expr)
    try:
        tree = ast.parse(cleaned, mode='eval')
    except (SyntaxError, ValueError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and allow_math:
            if (not isinstance(node.func, ast.Name) or node.func.id not in _FORMULA_MATH_FUNCTIONS
                    or len(node.args) != 1 or node.keywords):
                return False
        elif not isinstance(node, _ALLOWED_EXPR_NODES):
            return False
    try:
        _fold_const(tree)
    except (_ExprTooHeavy, RecursionError):
        return False
    return True

def organize_final_columns(df, meta_cols, results=()):
    """Order: identity and metadata columns (meta_cols, in that order), global
    counts, results (in calculation order), then detail columns, grouped by
    result in the same order. results: the actual result column names; a result is never
    taken for a detail column, even if its name ends like one (e.g. a
    Proportions result on a column called score_mean_num)."""
    results = set(results)
    cols = list(df.columns)
    present_meta = [c for c in dict.fromkeys(meta_cols) if c in cols]
    metadata = set(present_meta)
    
    glob_list = ["trls_total", "trls_missing", "trls_extreme_global", "trls_valid_global"]
    present_globs = [c for c in glob_list if c in cols and c not in metadata]
    
    # --- SMARTER CHECK ---
    # Only classify as a detail column if the base condition actually exists in the dataframe
    def is_count(c):
        if c in results:
            return False
        # Exact detail endings whose condition column exists: a DV named e.g.
        # n_trls_done must not move its result among the detail columns.
        for suff in ['_trls_pre_filter', '_trls_rejected_by_filter', '_trls_post_filter',
                     '_trls_excluded_dv', '_trls_outlier', '_trls_final',
                     '_denom', '_num', '_lower', '_upper']:
            if c.endswith(suff):
                prefix = c[:-len(suff)]
                if prefix in cols:
                    return True
        return False
    # ---------------------
    
    detail_counts = [c for c in cols if c not in metadata and c not in present_globs and is_count(c)]
    
    reserved = set(present_meta + present_globs + detail_counts)
    values = [c for c in cols if c not in reserved]
    
    # Sort detail columns logically
    def get_count_sort_key(col_name):
        suffix_map = {
            "_trls_pre_filter": 0, "_trls_rejected_by_filter": 1, "_trls_post_filter": 2,
            "_trls_excluded_dv": 3,
            "_lower": 4, "_upper": 5, "_trls_outlier": 6, "_trls_final": 7,
            "_num": 8, "_denom": 9
        }
        best_suffix = ""
        rank = 99
        for suff, r in suffix_map.items():
            if col_name.endswith(suff):
                if len(suff) > len(best_suffix):
                    best_suffix = suff
                    rank = r
        stem = col_name[:-len(best_suffix)] if best_suffix else col_name
        return (result_position.get(stem, len(values)), stem, rank)

    result_position = {c: i for i, c in enumerate(values)}

    detail_counts.sort(key=get_count_sort_key)
    return df[present_meta + present_globs + values + detail_counts]

_DIGIT_RUNS = re.compile(r'([0-9]+)')


def natural_key(value):
    """Sort key for a result row's identity value: numbers by value, text with
    digit runs compared as numbers ('P2' before 'P10', '1_9_…' before
    '1_10_…'), case-insensitive, missing values last."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return (1,)
    if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, (bool, np.bool_)):
        return (0, ((0, value, ''),), '')
    text = str(value)
    parts = tuple((0, int(part), '') if part[0] in '0123456789' else (1, 0, part.casefold())
                  for part in _DIGIT_RUNS.split(text) if part)
    return (0, parts, text)


def sort_result_rows(df, sort_cols):
    """Rows in natural order of sort_cols (participant ID, then file name)."""
    columns = [c for c in sort_cols if c in df.columns]
    if not columns or len(df) < 2:
        return df
    keys = [[natural_key(v) for v in df[c].tolist()] for c in columns]
    order = sorted(range(len(df)), key=lambda i: tuple(k[i] for k in keys))
    return df.iloc[order].reset_index(drop=True)


def identity_table(df, group_col, keep_cols, settings, name_col):
    """The results rows when no analysis is set up: one row per participant or
    file with the identity and metadata columns and, if trial counts are
    included, the global counts (the same values the analyses report)."""
    if not df.index.is_unique:
        df = df.reset_index(drop=True)
    units = AnalysisUnits(df, group_col)
    keep_vals = unit_keep_values(df, units, group_col, keep_cols, name_col)
    pp_missing = st.session_state.get('_pp_missing_removed', {})
    pp_extreme = st.session_state.get('_pp_extreme_removed', {})
    pp_total = st.session_state.get('_pp_total_counts', {})
    rows = []
    for i, sub_id in enumerate(units.ids):
        row = {group_col: sub_id, **{k: values[i] for k, values in keep_vals.items()}}
        # setdefault: an ID or metadata column with a global count's name keeps its values.
        if settings['show_counts']:
            row.setdefault("trls_missing", pp_missing.get(sub_id, 0))
            row.setdefault("trls_extreme_global", pp_extreme.get(sub_id, 0))
            row.setdefault("trls_total", pp_total.get(sub_id, int(units.sizes.iloc[i])))
            row.setdefault("trls_valid_global", int(units.sizes.iloc[i]))
        rows.append(row)
    return pd.DataFrame(rows)


def arrange_results(df, meta_cols, results, sort_cols):
    """The results table as exported and previewed: columns, then rows."""
    return sort_result_rows(organize_final_columns(df, meta_cols, results), sort_cols)


def report_runtime_versions():
    versions = {}
    # The browser entrypoint mounts the build metadata from its source URL version.
    try:
        with open(os.path.join(os.path.dirname(__file__), 'francis-build.json'), encoding='utf-8') as source:
            versions.update(json.load(source))
    except (OSError, ValueError):
        pass  # Native runs and older entrypoints may lack this file.
    versions.update({'Python': sys.version.split()[0], 'pandas': pd.__version__, 'NumPy': np.__version__})
    if streamlit_version := getattr(st, '__version__', None):
        versions['Streamlit'] = streamlit_version
    if sys.platform == 'emscripten':
        import pyodide
        versions['Pyodide'] = pyodide.__version__
    return versions


def formula_infinity_message(positive, negative, source="Formula"):
    return f"{source} produced infinite values ({positive:,} positive, {negative:,} negative)."


RECODE_INFINITY_SOURCE = "Calculated outputs"
RECODE_OUTPUT_MODES = {'Text': 'Labels (used exactly as typed)', 'Number': 'Numbers and calculations'}
RECODE_OUTPUT_CAPTIONS = {
    'Text': "Each output is stored as text exactly as typed: `001` stays `001`, and words are never "
            "read as column names.",
    'Number': "Type a number, a column name to copy its values (`score`), or a calculation such as "
              "`5 - score` or `concat(C, D)`. Put text in quotes (`'none'`): a word without quotes is read as "
              "a column name. Leave a field blank for a missing value.",
}
RECODE_OUTPUT_HELP = (
    "How Francis reads the *Then* and *Otherwise* values.\n\n"
    "**Labels (used exactly as typed)** — every output is stored as text, character for character. "
    "`001` stays `001` and `incongruent` is the word incongruent, even if a column has that name. "
    "Use this for condition labels and codes. Filter the new column with quotes, e.g. `new_col == '001'`.\n\n"
    "**Numbers and calculations** — each output is one of:\n"
    "- a number (`1`, `0.5`), or blank for a missing value\n"
    "- a column name (`score` copies that column's value)\n"
    "- a calculation with Custom Formula syntax (`5 - score`, `rt * 1000`, `log(rt)`)\n"
    "- `concat(C, D)`, which joins columns with `_` (text exactly as it is, numbers as in Arithmetic's "
    "Concatenate: `1.0` → `1`)\n"
    "- text in quotes (`'none'`)\n\n"
    "Each output is worked out only on the rows its rule assigns. Column copies, `concat` and "
    "calculations such as `5 - score` give a blank where an input is blank. "
    "All outputs in a block must give numbers, or all must give text. Filter numbers without quotes, "
    "e.g. `new_col == 1`."
)


def infinity_counts(values):
    """(positive, negative) infinite values in a column, or None if there are none."""
    positive = int(values.isin([np.inf]).sum())
    negative = int(values.isin([-np.inf]).sum())
    return (positive, negative) if positive or negative else None


class DisallowedFormula(ValueError):
    """A Custom Formula (or calculated Recode output) outside the allowlist."""


def evaluate_formula(frame, formula, engine=None):
    """Custom Formula's evaluation, shared by Recode's calculated outputs.
    Recode passes engine='python': the engine the browser always uses (Pyodide
    has no numexpr), so native runs match it, including for text columns."""
    if not _check_expr_safety(formula, allow_math=True):
        raise DisallowedFormula(
            "Formula contains disallowed syntax or an oversized constant expression. "
            "Use column names, operators, and one argument per maths function "
            f"({', '.join(_FORMULA_MATH_FUNCTIONS)})."
        )
    # stlite: engine=None (pandas' default) instead of 'numexpr': Pyodide has no
    # numexpr, so pandas uses its pure-Python engine. Safety never came from
    # the engine but from _check_expr_safety above.
    return frame.eval(formula, engine=engine, local_dict={})


class FormulaError(ValueError):
    """A Custom Formula that can't be applied (its message is shown as it is)."""


def _gives_text(values):
    if isinstance(values, str):
        return True
    if isinstance(values, pd.Series) and is_text_dtype(values.dtype):
        return not isinstance(values.dtype, np.dtype) or any(isinstance(v, str) for v in values)
    return False


def custom_formula_values(frame, formula):
    """Custom Formula's new column. Each name is bound to exactly the column of
    that name, as in Recode's outputs (pandas would also give the row numbers
    for `index` / `ilevel_0`); a bare `inf` / `Inf` stays infinity. Evaluated
    with pandas' Python engine, which the browser always uses. A calculation
    that gives text stops: on columns read as text, `+` joins '120' and '5'
    into '1205', which later reads as the number 1205. A column copy and
    quoted text may give text; a calculation giving numbers in a text column
    (after the text trials were removed) is fine."""
    if not _check_expr_safety(formula, allow_math=True):
        return evaluate_formula(frame, formula)   # raises DisallowedFormula
    tree, placeholders = parse_expression(formula)
    tree = copy.deepcopy(tree)
    internal = {}
    for node, name, backticked in expression_names(tree, placeholders):
        if is_infinity(name, backticked):
            continue
        if name not in frame.columns:
            raise FormulaError(f"there is no column `{name}`.")
        node.id = internal.setdefault(name, f"_fg_value_{len(internal)}_")
    if issue := text_ordering_issue(frame, formula):
        raise FormulaError(issue)
    columns = frame.loc[:, list(internal)].set_axis(list(internal.values()), axis=1)
    values = evaluate_formula(columns, ast.unparse(tree), engine='python')
    body = tree.body
    if _gives_text(values) and not (isinstance(body, ast.Name)
                                    or (isinstance(body, ast.Constant) and isinstance(body.value, str))):
        text = [name for name in internal if is_text_dtype(frame[name].dtype)]
        if not text:
            raise FormulaError("The formula gives text. Custom Formula calculates numbers; to join text, use a "
                               "New Column — Arithmetic block with Concatenate (A_B).")
        raise FormulaError(
            f"The formula gives text instead of numbers: {text_columns_listed(text)}, and on text `+` joins the "
            "values instead of adding them. To add numbers stored this way, use a New Column — Arithmetic "
            "block, which reads the numbers and leaves the text blank. To join text, use Arithmetic's "
            "Concatenate (A_B).")
    return values


def generate_settings_report(settings, rt_configs, err_configs, group_method, part_col, preprocessing_blocks,
                             sum_configs=(), count_configs=()):
    """Generates a Markdown string mirroring the app structure."""
    lines = []
    lines.append(f"# Francis Analysis Log")
    lines.append(f"**Generated:** {settings['timestamp']}")
    lines.append("")

    lines.append("## 1. Input Data")
    if upload := settings.get('upload_signature'):
        filename, size, digest = upload
        lines.append(f"- **Upload** — {filename!r} ({size:,} bytes)")
        lines.append(f"- **Upload SHA-256** — `{digest}`")
    if row_counts := settings.get('row_counts'):
        loaded, preprocessed, results = row_counts
        lines.append(f"- **Rows** — {loaded:,} loaded, {preprocessed:,} after preprocessing, {results:,} in results.")
    lines.append(f"- **Participant Column:** {part_col}")
    lines.append(f"- **One Results Row Per:** {effective_grouping_label(group_method, part_col)}")
    lines.append(f"- **Metadata Columns Kept:** {', '.join(settings.get('keep_cols', [])) if settings.get('keep_cols') else '(None)'}")
    for note in settings.get('metadata_variation', ()):
        lines.append(f"  - ⚠️ {note}")
    if retention := settings.get('data_retention'):
        for kind, count in retention['loaded'].items():
            label = kind[0].upper() + kind[1:]
            lines.append(f"- **{label} with data** — {count:,} at load, "
                         f"{retention['remaining'][kind]:,} after preprocessing.")
        for stage, excluded in retention['excluded'].items():
            lines.extend(f"- {message}" for message in exclusion_messages(stage, excluded))
    for level, message in settings.get('load_messages', []):
        if level == 'warning':
            lines.append(f"- Upload warning — {message}")
        elif level in _CSV_INFERENCE_LABELS:
            lines.append(f"- CSV parsing note — {message}")
    if versions := settings.get('runtime_versions'):
        lines.append(f"- **Build and runtime** — {', '.join(f'{name} {version}' for name, version in versions.items())}.")
    lines.append("")

    lines.append("## 2. Global Filters (Sidebar)")
    lines.append("### Minimum Row Number Filter")
    lines.append(f"- **Enabled:** {settings['use_min_rows']}")
    if settings['use_min_rows']:
        lines.append(f"- **Min Rows:** {settings['min_row_count']}")
    lines.append("### Main Loop(s) Filter")
    lines.append(f"- **Loops Selected:** {', '.join(settings['loop_cols']) if settings['loop_cols'] else '(None)'}")
    lines.append("")

    _next_sec = 3
    lines.append(f"## {_next_sec}. Data Preprocessing (in order)")
    if preprocessing_blocks:
        for i, b in enumerate(preprocessing_blocks, 1):
            btype = b.get('type', 'New Column — Arithmetic')
            if btype == 'New Column — Shift Values':
                grouping = "source file"
                if participant_column := b.get('participant_column'):
                    grouping += f" and participant ID column `{participant_column}`"
                lines.append(f"{i}. **New Column — Shift Values — {b['new_col_name']}**: "
                             f"Shift `{b['col_a']}` by {b['shift_amt']} (grouped by {grouping})")
                if missing_ids := b.get('missing_participant_ids'):
                    lines.append(f"   - Shifted values left blank on {missing_ids:,} trial(s) with missing participant IDs.")
            elif btype == 'New Column — Arithmetic':
                t = b
                op_name = t['operation'].split(" (")[0]
                if t.get('col_b'):
                    lines.append(f"{i}. **New Column — Arithmetic — {t['new_col_name']}**: {op_name} (`{t['col_a']}`, `{t['col_b']}`)")
                else:
                    lines.append(f"{i}. **New Column — Arithmetic — {t['new_col_name']}**: {op_name} (`{t['col_a']}`)")
            elif btype == 'New Column — Recode Values':
                lines.append(f"{i}. **New Column — Recode Values — {b['new_col_name']}**")
                if b.get('output_type') == 'Number':
                    lines.append(f"   - Output values — {RECODE_OUTPUT_MODES['Number']} (blank values are missing)")
                else:
                    lines.append(f"   - Output values — {RECODE_OUTPUT_MODES['Text']}")
                for cond, val in b.get('rules', []):
                    lines.append(f"   - If `{cond}` → `{val}`")
                lines.append(f"   - Otherwise → `{b.get('default', '')}`")
                if counts := b.get('infinity_counts'):
                    lines.append(f"   - {formula_infinity_message(*counts, RECODE_INFINITY_SOURCE)}")
            elif btype == 'New Column — Custom Formula':
                lines.append(f"{i}. **New Column — Custom Formula — {b['new_col_name']}**: `{b['formula']}`")
                if counts := b.get('infinity_counts'):
                    lines.append(f"   - {formula_infinity_message(*counts)}")
            elif btype == 'Missing Data Removal':
                cols     = ', '.join(b.get('cols', [])) or '(None)'
                criteria = ', '.join(b.get('criteria', ['NaN'])) or 'NaN'
                lines.append(f"{i}. **Missing Data Removal** — Columns: {cols} · Remove if: {criteria}")
            elif btype == 'Extreme Value Rejection':
                lines.append(f"{i}. **Extreme Value Rejection** — Column: `{b.get('col', '')}`, Range: {b.get('min_v', 0):g} to {b.get('max_v', 0):g}")
    else:
        lines.append("- (No preprocessing blocks configured)")
    lines.append("")
    _next_sec += 1

    lines.append(f"## {_next_sec}. Analysis Output List")
    lines.append("### Trial Counts & Limits")
    lines.append(f"- **Include Counts:** {settings['show_counts']}")
    if settings['show_counts']:
        lines.append(f"  - *Note: Lower and Upper columns in the output represent the calculated outlier cut-off boundaries.*")
    if not (rt_configs or err_configs or sum_configs or count_configs):
        lines.append("- **Analyses:** None. The results list each participant or file with the identity and "
                     "metadata columns" + (" and trial counts." if settings['show_counts'] else "."))
    lines.append("")

    def _group_by_block(configs):
        """Return (seen_block_nums, {block_num: [configs]}) preserving insertion order."""
        seen, groups = [], {}
        for cfg in configs:
            bn = cfg.get('block_num', 1)
            if bn not in groups:
                groups[bn] = []
                seen.append(bn)
            groups[bn].append(cfg)
        return seen, groups

    def _append_conditions(gcols, block_cfgs):
        """Append **Conditions** tree to lines (mutates lines via closure)."""
        if not gcols:
            lines.append("**Conditions:** (None — all trials combined)")
        else:
            lines.append("**Conditions**")
            col_values = {}
            for cfg in block_cfgs:
                for col in gcols:
                    val = cfg.get('row_values', {}).get(col)
                    if val is not None:
                        col_values.setdefault(col, [])
                        if val not in col_values[col]:
                            col_values[col].append(val)
            for col, vals in col_values.items():
                lines.append(f"- `{col}`")
                for v in vals:
                    lines.append(f"  - `{v}`")

    def _append_output_cols(block_cfgs):
        if len(block_cfgs) == 1:
            lines.append(f"**Output column:** `{block_cfgs[0]['Condition_Name']}`")
        else:
            lines.append("**Output columns:**")
            for cfg in block_cfgs:
                lines.append(f"- `{cfg['Condition_Name']}`")
        lines.append("")

    def _append_summary_section(title, configs):
        """Averages, Sums and Counts blocks."""
        if not configs:
            return
        lines.append(f"### {title} Outputs")
        seen_blocks, block_groups = _group_by_block(configs)
        for bn in seen_blocks:
            block_cfgs = block_groups[bn]
            first = block_cfgs[0]
            counting = first['Measure'] == "Count"
            lines.append(f"#### Block {bn}")
            # 1. Conditions
            _append_conditions(first.get('group_cols', []), block_cfgs)
            lines.append("")
            # 2. Dependent Variable / what is counted
            if counting:
                lines.append("**Counted:** all trials" if first['Dependent_Var'] == NO_DV
                             else f"**Counted:** trials with a value in `{first['Dependent_Var']}`")
            else:
                lines.append(f"**Dependent Variable:** `{first['Dependent_Var']}`")
            lines.append("")
            # 3. Trial Exclusion
            lines.append("**Trial Exclusion**")
            error_filt = first.get('Error_Filter', '')
            filt = first.get('Text_Filter', first.get('Extra_Logic', '')).strip()
            if error_filt:
                corr = (re.fullmatch(r"`(.+)` != 0 and `\1` (?:!= '0'|not in \[.*\])", error_filt)
                        or re.fullmatch(r"`(.+)` != 0", error_filt))
                lines.append(f"- Exclude error trials: Yes (trials where `{corr[1]}` is 0)" if corr
                             else f"- Exclude error trials: Yes ({error_filt})")
            lines.append(f"- Trial Filter: `{filt}`" if filt else "- Trial Filter: (None)")
            if counting:
                pass  # the Counts tab has no outlier rejection
            elif first.get('enable_outliers'):
                method = first['outlier_method']
                thresh = first['outlier_thresh']
                scope = first['outlier_scope']
                thresh_str = f"{thresh}%" if method == "Percentage Trimming" else str(thresh)
                lines.append(f"- Outlier Rejection: {method} ({thresh_str}), {scope}")
                if scope.startswith("Global") and filt and error_filt:
                    lines.append(f"  - *Global bounds restricted to correct trials matching trial filter*")
                elif scope.startswith("Global") and filt:
                    lines.append(f"  - *Global bounds restricted to trials matching trial filter*")
                elif scope.startswith("Global") and error_filt:
                    lines.append(f"  - *Global bounds restricted to correct trials*")
            else:
                lines.append("- Outlier Rejection: Disabled")
            suffix = first.get('suffix', '').strip()
            lines.append(f"- Condition name suffix: `{suffix}`" if suffix else "- Condition name suffix: (None)")
            lines.append("")
            # 4. Summary Measure
            ms_str = " (converted to ms)" if first.get('convert_to_ms') else ""
            lines.append(f"**Summary Measure:** {first['Measure']}{ms_str}")
            if first['Measure'] in ("Mean", "Median"):
                lines.append(f"- Trials with DV = 0 excluded: {'Yes' if first.get('exclude_zero_dv', True) else 'No'}")
            lines.append("")
            # 5. Min Trials
            lines.append("**Minimum Trials per Condition:** Not used for Count (no trials = 0)"
                         if counting
                         else f"**Minimum Trials per Condition:** {first.get('min_trials', 1)}")
            lines.append("")
            _append_output_cols(block_cfgs)

    _append_summary_section("Averages", rt_configs)

    if err_configs:
        lines.append("### Proportions Outputs")
        seen_blocks_e, block_groups_e = _group_by_block(err_configs)
        for bn in seen_blocks_e:
            block_cfgs = block_groups_e[bn]
            first = block_cfgs[0]
            lines.append(f"#### Block {bn}")
            # 1. Conditions
            _append_conditions(first.get('group_cols', []), block_cfgs)
            lines.append("")
            # 2. Target Column
            lines.append(f"**Target Column:** `{first['Target_Column']}`")
            lines.append("")
            # 3. Define Ratio
            lines.append("**Define Ratio**")
            lines.append(f"- Numerator values: {first.get('Numerator_Values', '').strip()}")
            lines.append(f"- Denominator values: {first.get('Denominator_Values', '').strip()}")
            rt_col = first.get('rt_col_for_timeouts', '')
            no_response_status = f"Yes (via `{rt_col}`)" if rt_col else 'No'
            if first.get('no_response_requested') and not rt_col:
                if expected := first.get('expected_rt_col'):
                    no_response_status += f". Exclusion was requested. Paired RT column `{expected}` was unavailable."
                else:
                    no_response_status += ". Exclusion was requested. The target column has no paired RT name."
            lines.append(f"- Exclude trials with no response: {no_response_status}")
            if first.get('include_extremes'):
                lines.append("- Trials removed by Extreme Value Rejection: included (this block uses the "
                             "preprocessed data without the Extreme Value Rejection blocks)")
            lines.append("")
            # 4. Trial Filter
            filt_e = first.get('Extra_Logic', '').strip()
            lines.append(f"**Trial Filter:** `{filt_e}`" if filt_e else "**Trial Filter:** (None)")
            lines.append("")
            # 5. Output
            lines.append("**Output**")
            suffix_e = first.get('suffix', '').strip()
            lines.append(f"- Condition name suffix: `{suffix_e}`" if suffix_e else "- Condition name suffix: (None)")
            lines.append(f"- Format: {'Percentage' if first.get('Scale_To_Pct') else 'Ratio (0–1)'}")
            lines.append(f"- Minimum Trials per Condition (denominator): {first.get('min_trials', 1)}")
            lines.append("")
            _append_output_cols(block_cfgs)

    _append_summary_section("Sums", sum_configs)
    _append_summary_section("Counts", count_configs)

    if failed := settings.get('failed_evaluations'):
        _next_sec += 1
        lines.append(f"## {_next_sec}. Filter Evaluations That Failed")
        lines.extend(failed)
        lines.append("")

    return "\n".join(lines)

# --- TRANSFORMATION ENGINE ---
def arithmetic_column(frame, operation, col_a, col_b):
    """Compute the output before assigning it to the frame."""
    a = frame[col_a]
    if operation == "Concatenate (A_B)":
        b = frame[col_b]
        # Text exactly as it is ('001' and '1' stay apart), numbers as labels
        # (1.0 → '1'). Missing inputs stay missing instead of becoming "nan".
        return (a.astype(object).map(_concat_label) + "_" + b.astype(object).map(_concat_label)).mask(
            a.isna() | b.isna()
        )

    a = pd.to_numeric(a, errors='coerce')
    if operation == "Log (Natural: ln A)":
        return np.log(a.replace(0, np.nan))
    if operation == "Log (Base 10: log10 A)":
        return np.log10(a.replace(0, np.nan))
    if operation == "Square Root (sqrt A)":
        return np.sqrt(a)
    if operation == "Inverse (1 / A)":
        return 1 / a.replace(0, np.nan)
    if operation == "Absolute Value (|A|)":
        return np.abs(a)

    b = pd.to_numeric(frame[col_b], errors='coerce')
    if operation == "Ratio (A / B)":
        return a / b.replace(0, np.nan)
    if operation == "Multiplication (A * B)":
        return a * b
    if operation == "Sum (A + B)":
        return a + b
    if operation == "Difference (A - B)":
        return a - b
    raise ValueError(f"Unknown arithmetic operator {operation!r}.")


def parse_recode_number(value, label):
    text = str(value).strip()
    if not text:
        return np.nan
    try:
        number = pd.to_numeric(text)
    except (ValueError, OverflowError):
        raise ValueError(f"{label} must be a number or blank.") from None
    if not np.isfinite(number):
        raise ValueError(f"{label} must be a finite number or blank.")
    return number


class RecodeCalculation(str):
    """A Numbers-and-calculations output that isn't a number or blank: a column
    name, a calculation (Custom Formula syntax), concat(...) or 'quoted text'."""


def recode_number_output(value, label):
    """A fixed output (a number, or NaN for blank) or, for anything that isn't a
    number, a RecodeCalculation. Settings that worked before calculations
    existed only had numbers and blanks, so they keep their meaning."""
    text = str(value).strip()
    try:
        return parse_recode_number(text, label)
    except ValueError:
        if not text or _is_number(text):
            raise   # 'inf', 'nan': numbers, but not usable ones
        return RecodeCalculation(text)


def _is_number(text):
    try:
        pd.to_numeric(text)
    except (ValueError, OverflowError):
        return False
    return True


class RecodeRuleError(ValueError):
    """A Recode rule that can't be applied: the block stops (never a column of
    default values that looks like a result)."""


_CONCAT_USAGE = ("`concat` joins two or more column names (or 'quoted text') with `_`, "
                 "e.g. `concat(C, D)`.")


def _concat_arguments(formula, where):
    """The argument texts of an output written as concat(...), or None for any
    other output. Raises RecodeRuleError for a concat with unusable arguments."""
    # Each backticked name becomes an identifier with the same UTF-8 length,
    # so the parsed offsets still locate the arguments in the original text.
    cleaned = _BACKTICK_RE.sub(lambda m: m.group(1) or '_' + 'x' * (len(m.group(0).encode()) - 1), formula)
    try:
        call = ast.parse(cleaned, mode='eval').body
    except (SyntaxError, ValueError):
        return None
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'concat'):
        return None
    if call.keywords or len(call.args) < 2 or not all(
            isinstance(arg, ast.Name) or (isinstance(arg, ast.Constant) and isinstance(arg.value, str))
            for arg in call.args):
        raise RecodeRuleError(f"{where}: {_CONCAT_USAGE}")
    return [ast.get_source_segment(formula, arg) for arg in call.args]


_RECODE_NAME_HINT = (" Here a word is read as a column name: put text in quotes (e.g. `'none'`), "
                     "or choose Labels (used exactly as typed).")


def _recode_parts(formula):
    """(parsed output, [(name node, column name)]): the names it uses, bare or
    backticked, not the maths functions it calls. Only for outputs that passed
    _check_expr_safety, so the text parses."""
    backticked = []
    # Each backticked name becomes a placeholder identifier that occurs nowhere
    # in the output, even after Python's NFKC normalisation of names, so a bare
    # name can never be taken for a placeholder (a column called `_fg_col_0_`
    # was once read as the first backticked column).
    prefix, text = '_fg_col_', unicodedata.normalize('NFKC', formula)
    while prefix in text:
        prefix += 'x'

    def placeholder(match):
        if match.group(1):
            return match.group(1)
        backticked.append(match.group(0)[1:-1])
        return f"{prefix}{len(backticked) - 1}_"
    tree = ast.parse(_BACKTICK_RE.sub(placeholder, formula), mode='eval')
    by_placeholder = {f"{prefix}{i}_": name for i, name in enumerate(backticked)}
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    uses = [(node, by_placeholder.get(node.id, node.id)) for node in ast.walk(tree)
            if isinstance(node, ast.Name) and id(node) not in called]
    return tree, uses


def _recode_columns(formula):
    """The column names an output uses, in order of appearance."""
    return list(dict.fromkeys(name for _, name in _recode_parts(formula)[1]))


def _recode_formula(frame, formula, where):
    """A calculated output evaluated on frame. Each name is bound to exactly
    the column of that name: the expression is evaluated on a frame holding
    only those columns, renamed to internal names. frame.eval would otherwise
    also resolve pandas' own names (`index` and `ilevel_0` give row numbers)
    and match backticked names loosely (a fullwidth `ｉｎｄｅｘ` header gave
    row numbers), so a value could come from somewhere other than the column."""
    disallowed = RecodeRuleError(
        f"{where} uses something Francis does not allow. Outputs can use column names, numbers, 'quoted text', "
        "arithmetic, `concat(...)` and these maths functions with one argument each: "
        f"{', '.join(_FORMULA_MATH_FUNCTIONS)}.")
    if not _check_expr_safety(formula, allow_math=True):
        raise disallowed
    tree, uses = _recode_parts(formula)
    internal = {}
    for node, name in uses:
        if name not in frame.columns:
            raise RecodeRuleError(f"{where} can't be calculated: there is no column `{name}`.{_RECODE_NAME_HINT}")
        node.id = internal.setdefault(name, f"_fg_value_{len(internal)}_")
    # e.g. `1 * (rt > limit)` on text; every name here is a column, `inf` too.
    if issue := text_ordering_issue(frame, formula, infinity=False):
        raise RecodeRuleError(f"{where} can't be calculated: {issue}")
    columns = frame.loc[:, list(internal)].set_axis(list(internal.values()), axis=1)
    try:
        return evaluate_formula(columns, ast.unparse(tree), engine='python')
    except DisallowedFormula:
        raise disallowed from None
    except MemoryError:
        raise RecodeRuleError(f"Francis ran out of memory calculating {where}.") from None
    except Exception as e:
        raise RecodeRuleError(f"{where} can't be calculated: {error_text(e)}.") from e


def _concat_label(value):
    """A value as it appears in a joined label (Recode's concat and Arithmetic's
    Concatenate): text exactly as it is ('001' stays '001'), whole numbers
    digit for digit (format_val_for_name goes through float, which turned the
    IDs 1700000000000000001 and …002 into the same label), other numbers as
    format_val_for_name writes them (1.0 → '1')."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, np.integer)) and not isinstance(value, (bool, np.bool_)):
        return str(int(value))
    return format_val_for_name(value)


def _concat_values(frame, arguments, where):
    """Two or more arguments joined with '_': text as it is, numbers as their
    label (1.0 → '1'); missing if any column is missing."""
    joined, missing = None, np.zeros(len(frame), dtype=bool)
    for argument in arguments:
        value = _recode_formula(frame, argument, where)
        if isinstance(value, pd.Series):
            missing |= value.isna().to_numpy()
            value = value.astype(object).map(_concat_label).astype(object)
        elif not isinstance(value, str):
            raise RecodeRuleError(f"{where}: {_CONCAT_USAGE}")
        joined = value if joined is None else joined + '_' + value
    if isinstance(joined, str):
        return joined
    return joined.mask(missing)


def _text_from_calculation(frame, formula, where):
    """The error for a calculation (not a column copy, quoted text or concat)
    that gives text: on columns read as text, `+` joins '120' and '5' into
    '1205', which later reads as the number 1205."""
    text = [name for name in _recode_columns(formula) if frame[name].dtype == object]
    if not text:
        return RecodeRuleError(f"{where} gives text. Use `concat(...)` or 'quoted text' for text outputs.")
    quoted = [f"`{name}`" for name in text]
    listed = quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} and {quoted[-1]}"
    return RecodeRuleError(
        f"{where} gives text instead of numbers: {listed} {'is' if len(text) == 1 else 'are'} read as text "
        "because some trials hold text rather than a number, and on text `+` joins the values instead of "
        "adding them. To add numbers stored this way, use a New Column — Arithmetic block, which reads the "
        "numbers and leaves the text blank. To join text, use `concat(...)`.")


def recode_calculation(frame, formula, label):
    """A calculated output, evaluated on the rows it is assigned to (frame):
    a NumPy array of numbers or of text (object), one value per row."""
    where = f"{label} (`{formula}`)"
    arguments = _concat_arguments(formula, where)
    values = (_recode_formula(frame, formula, where) if arguments is None
              else _concat_values(frame, arguments, where))
    if isinstance(values, (str, int, float, np.integer, np.floating)) and not isinstance(values, (bool, np.bool_)):
        values = pd.Series(values, index=frame.index,     # e.g. `'none'`: the same value on every row
                           dtype=object if isinstance(values, str) else None)
    if isinstance(values, (bool, np.bool_)) or (isinstance(values, pd.Series) and values.dtype.kind == 'b'):
        raise RecodeRuleError(f"{where} gives True/False. Put comparisons in the rule's condition.")
    if not isinstance(values, pd.Series) or values.dtype.kind not in 'iufO' or len(values) != len(frame):
        raise RecodeRuleError(f"{where} doesn't give one number or text value per row.")
    if not isinstance(values.dtype, np.dtype):  # a pandas extension dtype: text ('string', pandas 3's 'str') or e.g. Int64
        values = (values.astype(object).where(values.notna(), np.nan) if values.dtype.kind == 'O'
                  else values.astype('float64'))
    if values.dtype == object and arguments is None:
        body = _recode_parts(formula)[0].body
        if not (isinstance(body, ast.Name) or (isinstance(body, ast.Constant) and isinstance(body.value, str))):
            raise _text_from_calculation(frame, formula, where)
    return values.to_numpy()


def _recode_number_dtype(values):
    dtype = pd.Series(values).dtype
    if dtype.kind not in 'iuf' or (
        dtype.kind == 'f' and any(isinstance(value, np.integer) and int(float(value)) != int(value)
                                 for value in values)
    ):
        raise ValueError("The configured numbers cannot share a column without losing integer precision.")
    return dtype


def apply_conditional_column(df, cfg, warn=None):  # stlite
    """Evaluate ordered rules and assign output values to a new column.
    Rules are (condition_str, output_value) pairs; first match wins.
    Rows matching no rule receive the default (Otherwise) value. With Numbers
    and calculations ('Number'), an output may also be a column name, a
    calculation, concat(...) or 'quoted text', evaluated only on the rows it
    receives; Labels ('Text') are used exactly as typed."""
    warn = warn or st.warning  # stlite: cache/replay preprocessing messages
    new_col  = cfg.get('new_col_name', '').strip()
    rules    = cfg.get('rules', [])
    default  = cfg.get('default', '')

    if not new_col:
        return df

    number = cfg.get('output_type') == 'Number'
    if number:
        default = recode_number_output(default, 'The Otherwise value')
        rules = [(condition, recode_number_output(value, f"The output for `{condition.strip()}`"))
                 for condition, value in rules]
        outputs = [default, *(value for _, value in rules)]
        fixed = [value for value in outputs if not isinstance(value, RecodeCalculation)]
        dtype = _recode_number_dtype(fixed) if fixed else None
    else:
        default = str(default)
        rules = [(condition, str(value)) for condition, value in rules]
        dtype = object

    df_out = df.copy(deep=False)  # stlite: copy-on-write
    unassigned = np.ones(len(df_out), dtype=bool)
    assignments = []   # (row mask, output, label), in rule order
    for cond_str, out_val in rules:
        cond_str = cond_str.strip()
        if not cond_str:
            continue
        if not _check_expr_safety(cond_str):
            raise RecodeRuleError(
                f"The rule `{cond_str}` uses something Francis does not allow. Only column names, numbers, "
                "text, comparisons, arithmetic and lists are allowed; method calls (e.g. `.str.contains`) "
                "and attribute access are not.")
        try:
            matched_idx = query_frame(df_out, cond_str, engine='python').index
        except MemoryError:
            raise RecodeRuleError(f"Francis ran out of memory applying the rule `{cond_str}`.") from None
        except Exception as e:
            raise RecodeRuleError(f"The rule `{cond_str}` can't be applied: {error_text(e)}") from e
        # Every row carrying a matched label (as .loc assignment did), first match wins.
        matched = np.zeros(len(df_out), dtype=bool)
        matched[df_out.index.get_indexer_for(matched_idx)] = True
        rows = matched & unassigned
        unassigned &= ~matched
        assignments.append((rows, out_val, f"The output for `{cond_str}`", matched.any()))
    assignments.append((unassigned, default, 'The Otherwise value', False))

    def unused_note(label, condition_matches):
        # Outputs no trial receives are still checked, so the settings work with other files too.
        if label == 'The Otherwise value':
            what = "No trial gets the Otherwise value in the current data"
        elif condition_matches:
            what = ("No trial gets this rule's output in the current data: the trials matching its condition "
                    "are all taken by earlier rules")
        else:
            what = "This rule matches no trials in the current data"
        return f" {what}, but Francis still checks the output so the settings work with other files."

    pieces, numbers, texts = [], [], []   # numbers / texts: (output as written, whether any row gets it)
    for rows, out_val, label, condition_matches in assignments:
        written = out_val
        if isinstance(out_val, RecodeCalculation):
            try:
                out_val = recode_calculation(df_out[rows], out_val, label)
            except RecodeRuleError as error:
                if rows.any():
                    raise
                raise RecodeRuleError(f"{error}{unused_note(label, condition_matches)}") from error
            (texts if out_val.dtype == object else numbers).append((written, rows.any()))
        elif number and not pd.isna(out_val):
            numbers.append((written, rows.any()))
        pieces.append((rows, out_val))

    calculated = [values for _, values in pieces if isinstance(values, np.ndarray)]
    if numbers and texts:
        (number_out, number_used), (text_out, text_used) = numbers[0], texts[0]
        unused = next((out for out, used in [(text_out, text_used), (number_out, number_used)] if not used), None)
        raise RecodeRuleError(
            f"Its outputs give both numbers (e.g. `{number_out}`) and text (e.g. `{text_out}`), which can't "
            "share a column. Make every output give numbers, or every output give text."
            + ("" if unused is None else f" `{unused}` goes to no trial in the current data, but Francis still "
               "checks it so the settings work with other files."))
    if texts:
        dtype = object
    elif calculated:
        dtype = np.result_type(*([dtype] if dtype is not None else []), *(values.dtype for values in calculated))
        if dtype.kind == 'f' and (any(
                values.dtype.kind in 'iu' and np.any(values.astype(dtype).astype(values.dtype) != values)
                for values in calculated) or any(
                isinstance(value, np.integer) and int(float(value)) != int(value) for value in fixed)):
            raise ValueError("The calculated and configured numbers cannot share a column without losing "
                             "integer precision.")
    # The rules and the default together cover every row.
    values = np.empty(len(df_out), dtype=dtype)
    for rows, out_val in pieces:
        values[rows] = out_val
    df_out[new_col] = pd.Series(values, index=df_out.index, dtype=dtype)
    return df_out

# ==========================================
# 2. ANALYSIS ENGINE (REUSABLE)
# ==========================================
_MISSING_TEXT = ('', 'none', 'nan')


def dv_present(values):
    """Count's valid trials: any value that isn't missing, number or text.
    Blank cells and PsychoPy's 'None' count as missing even when they reach
    this point as text rather than NaN (e.g. from a recoded column)."""
    text = values.astype(str).str.strip().str.lower()
    return values.notna() & ~text.isin(_MISSING_TEXT)


def dv_kind(values):
    """'empty' if no value is present, 'numeric' if every present value is a
    number, 'none' if none is, 'mixed' otherwise."""
    present = values[dv_present(values)]
    if present.empty:
        return 'empty'
    numeric = pd.to_numeric(present, errors='coerce').notna()
    return 'numeric' if numeric.all() else 'none' if not numeric.any() else 'mixed'


class _QueryFailed(Exception):
    """A required filter query failed; its outcome is already recorded."""


def analyze_legacy_steps(df, blocks, group_col, keep_cols, settings, mode="RT", name_col='file_name',
                         outcomes=None):  # stlite: original semantics
    """Each participant (or file) on its own: the reference semantics.

    Filter queries that fail are recorded in outcomes (per condition, unit and
    stage) instead of warning once per participant; their results are blank."""
    if not blocks: return pd.DataFrame()
    if outcomes is None:
        outcomes = FilterOutcomes(mode)

    results = []
    final_configs = []
    exec_name_tracker = {}

    # Store skipped items as strings for detailed reporting
    skipped_items = []
    # DV columns are classified once on the whole data, so every participant
    # is treated alike. Notes are collected here and shown once at the end.
    # (Columns without numeric values are flagged in the block itself.)
    dv_kinds = {}
    text_outlier_notes = {}  # column -> condition names

    for row in blocks:
        row = dict(row)  # copy so we don't mutate the caller's list
        base = row['Condition_Name']
        if base in exec_name_tracker:
            exec_name_tracker[base] += 1
            row['Condition_Name'] = f"{base}_{exec_name_tracker[base]}"
        else:
            exec_name_tracker[base] = 1
        final_configs.append(row)
    
    config_df = pd.DataFrame(final_configs)
    grouped = df.groupby(group_col)
    outcomes.set_units(list(grouped.size().index))

    def run_query(frame, expression, row, stage, sub_i):
        try:
            selected = query_unit(frame, expression, _check_expr_safety)
        except MemoryError:
            raise
        except Exception as error:
            outcomes.record(row, stage, expression, sub_i, FAILED, error_text(error))
            raise _QueryFailed() from error
        outcomes.record(row, stage, expression, sub_i, SELECTED if len(selected) else EMPTY)
        return selected
    
    for sub_i, (sub_id, sub_df) in enumerate(grouped):
        yield sub_i, grouped.ngroups, "Analysing participants (compatibility)"  # stlite
        row_res = {group_col: sub_id}
        for k in keep_cols:
            if k in sub_df.columns and not sub_df[k].empty:
                if k == name_col:
                    # When merging files per participant, list all source files rather
                    # than silently picking an arbitrary one.
                    unique_files = sub_df[k].dropna().unique()
                    row_res[k] = ' | '.join(str(f) for f in unique_files)
                else:
                    row_res[k] = sub_df[k].iloc[0]

        valid_df = sub_df.copy(deep=False)  # stlite
        
        # --- PRE-COMPUTED COUNTS FROM PREPROCESSING PIPELINE ---
        # Missing data and extreme value filtering are done in the preprocessing
        # pipeline before this function is called. Counts are stored in session state.
        # setdefault: an ID or metadata column with a global count's name keeps its values.
        if settings['show_counts']:
            row_res.setdefault("trls_missing", st.session_state.get('_pp_missing_removed', {}).get(sub_id, 0))
            row_res.setdefault("trls_extreme_global", st.session_state.get('_pp_extreme_removed', {}).get(sub_id, 0))
            # trls_total: rows per participant before preprocessing blocks ran.
            # In every tab, so Proportions-only results have all four counts.
            row_res.setdefault("trls_total", st.session_state.get('_pp_total_counts', {}).get(sub_id, len(sub_df)))
            row_res.setdefault("trls_valid_global", len(valid_df))

        for _, row in config_df.iterrows():
            c_name = row['Condition_Name']
            if mode == "RT":
                c_dv = row['Dependent_Var']
                no_dv = c_dv == NO_DV
                c_meas = "Count" if no_dv else row['Measure']

                do_outlier = row.get('enable_outliers', False) and not no_dv
                o_scope = row.get('outlier_scope', 'Per Condition')
                o_method = row.get('outlier_method', 'Standard Deviation (SD)')
                o_thresh = row.get('outlier_thresh', 2.5)
                o_base_logic = row.get('Extra_Logic', '')

                try:
                    group_cols = row.get('group_cols')
                    ungrouped = isinstance(group_cols, list) and not group_cols
                    trial_filter = row['Filter_Logic']
                    if ungrouped and not trial_filter:
                        selected = valid_df
                        outcomes.record(row, "trial filter", '', sub_i, SELECTED)
                    else:
                        selected = run_query(valid_df, trial_filter, row, "trial filter", sub_i)
                    cond_data = selected.copy(deep=False)  # stlite
                    n_post_filter = len(cond_data)
                    if settings['show_counts']:
                        if ungrouped or row.get('Factor_Logic'):
                            try:
                                n_pre = len(valid_df) if ungrouped else len(run_query(
                                    valid_df, row['Factor_Logic'], row, "pre-filter count", sub_i))
                                rejected = n_pre - n_post_filter
                            except _QueryFailed:
                                # Only the count is unknown; the result stands.
                                n_pre = rejected = np.nan
                            row_res[f"{c_name}_trls_pre_filter"] = n_pre
                            row_res[f"{c_name}_trls_rejected_by_filter"] = rejected
                        row_res[f"{c_name}_trls_post_filter"] = n_post_filter

                    # Count only needs to know a trial has a value, so a DV
                    # holding text (choices like "a"/"b", key names) is
                    # counted as it is. Fully numeric DVs keep the numeric
                    # route below, so outlier rejection still works for them.
                    # With no DV, every trial in the condition counts.
                    count_text = False
                    if not no_dv:
                        if c_dv not in dv_kinds:
                            dv_kinds[c_dv] = dv_kind(df[c_dv])
                        count_text = c_meas == "Count" and dv_kinds[c_dv] in ('none', 'mixed')
                    if count_text:
                        cond_data = cond_data[dv_present(cond_data[c_dv])]
                    elif not no_dv:
                        cond_data[c_dv] = pd.to_numeric(cond_data[c_dv], errors='coerce')
                        # NaN DVs (no response / non-numeric) are never valid
                        # observations, for any measure: Sum skips them anyway,
                        # Count is documented as "valid trials", and leaving them
                        # in let the outlier mask drop them and miscount them as
                        # outliers for Sum/Count. Zeros are excluded only when the
                        # block asks for it, and only for Mean/Median (raw RTs:
                        # 0 is a recording artifact; difference / log DVs: 0 is
                        # real data). Negative values are always kept — log RTs
                        # and difference scores are legitimately negative.
                        cond_data = cond_data[cond_data[c_dv].notna()]
                        if c_meas in ["Mean", "Median"] and row.get('exclude_zero_dv', True):
                            cond_data = cond_data[cond_data[c_dv] != 0]
                    n_before = len(cond_data)
                    # Trials dropped between post_filter and here (missing DV
                    # always; zero DV for Mean/Median when enabled) had no count
                    # column, so post_filter - outlier - final did not reconcile.
                    # Surface the difference: post_filter - excluded_dv - outlier
                    # - final == 0.
                    if settings['show_counts']:
                        row_res[f"{c_name}_trls_excluded_dv"] = n_post_filter - n_before
                    
                    # --- OUTLIER REJECTION ---
                    L_disp, U_disp = np.nan, np.nan

                    if do_outlier and count_text:
                        # Text has no SD/MAD: count every trial, report the
                        # bounds as empty (as for a skipped N < 4 condition).
                        names = text_outlier_notes.setdefault(c_dv, [])
                        if c_name not in names:
                            names.append(c_name)
                        if settings['show_counts']:
                            row_res[f"{c_name}_lower"] = np.nan
                            row_res[f"{c_name}_upper"] = np.nan
                    elif do_outlier:
                        if o_scope.startswith("Global"):
                            base_df = valid_df.copy(deep=False)  # stlite
                            if o_base_logic.strip():
                                # No fallback to all trials: bounds from trials the
                                # filter should exclude would change the result. If the
                                # filter can't be applied, the result is left empty.
                                base_df = run_query(valid_df, o_base_logic, row, "outlier base", sub_i)
                            
                            v_base = pd.to_numeric(base_df[c_dv], errors='coerce')
                            # Mirror the condition-level exclusion so global bounds are
                            # computed from the same trial population they are applied to.
                            v_valid_base = v_base.dropna()
                            if c_meas in ["Mean", "Median"] and row.get('exclude_zero_dv', True):
                                v_valid_base = v_valid_base[v_valid_base != 0]
                            
                            if len(v_valid_base) >= 4:
                                if o_method == "Standard Deviation (SD)": L, U = calculate_sd_bounds(v_valid_base, o_thresh)
                                elif o_method == "Median Absolute Deviation (MAD)": L, U = calculate_mad_bounds(v_valid_base, o_thresh)
                                elif o_method == "Double MAD": L, U = calculate_double_mad_bounds(v_valid_base, o_thresh)
                                else: L, U = calculate_trimmed_bounds(v_valid_base, o_thresh)
                                
                                L_disp, U_disp = L, U
                                mask = (cond_data[c_dv] >= L) & (cond_data[c_dv] <= U)
                                cond_data = cond_data[mask]
                                if settings['show_counts']: row_res[f"{c_name}_trls_outlier"] = n_before - len(cond_data)
                            else:
                                skipped_items.append(f"{sub_id}: {c_name} (Global)")

                        elif o_scope.startswith("Per Condition"):
                            if n_before >= 4:
                                if o_method == "Standard Deviation (SD)": L, U = calculate_sd_bounds(cond_data[c_dv], o_thresh)
                                elif o_method == "Median Absolute Deviation (MAD)": L, U = calculate_mad_bounds(cond_data[c_dv], o_thresh)
                                elif o_method == "Double MAD": L, U = calculate_double_mad_bounds(cond_data[c_dv], o_thresh)
                                else: L, U = calculate_trimmed_bounds(cond_data[c_dv], o_thresh)
                                
                                L_disp, U_disp = L, U
                                mask = (cond_data[c_dv] >= L) & (cond_data[c_dv] <= U)
                                cond_data = cond_data[mask]
                                if settings['show_counts']: row_res[f"{c_name}_trls_outlier"] = n_before - len(cond_data)
                            else:
                                skipped_items.append(f"{sub_id}: {c_name}")
                        
                        if settings['show_counts']:
                            if row.get('convert_to_ms', False):
                                if not np.isinf(L_disp) and not np.isnan(L_disp): L_disp = round(L_disp * 1000, 2)
                                if not np.isinf(U_disp) and not np.isnan(U_disp): U_disp = round(U_disp * 1000, 2)
                            else:
                                if not np.isinf(L_disp) and not np.isnan(L_disp): L_disp = round(L_disp, 3)
                                if not np.isinf(U_disp) and not np.isnan(U_disp): U_disp = round(U_disp, 3)
                            if np.isinf(L_disp): L_disp = np.nan
                            if np.isinf(U_disp): U_disp = np.nan
                            row_res[f"{c_name}_lower"] = L_disp
                            row_res[f"{c_name}_upper"] = U_disp
                            
                    n_final = len(cond_data)
                    if settings['show_counts']: row_res[f"{c_name}_trls_final"] = n_final
                    block_min = row.get('min_trials', 1)
                    # A count of 0 is a result, not too little data: the
                    # minimum applies to Mean, Median and Sum only.
                    if c_meas != "Count" and n_final < block_min:
                        val = np.nan
                    else:
                        if c_meas == "Mean": val = cond_data[c_dv].mean()
                        elif c_meas == "Median": val = cond_data[c_dv].median()
                        elif c_meas == "Sum": val = cond_data[c_dv].sum()
                        else: val = n_final
                        
                        if row.get('convert_to_ms', False) and c_meas in ["Mean", "Median"]:
                            val *= 1000
                            val = round(val)
                    row_res[c_name] = val
                except _QueryFailed:
                    row_res[c_name] = np.nan  # recorded in outcomes
                except (pd.errors.UndefinedVariableError, ValueError, SyntaxError):
                    row_res[c_name] = np.nan
                except MemoryError:
                    raise  # a run-level failure, never a blank result
                except Exception as e:
                    row_res[c_name] = np.nan
                    outcomes.notices.append((
                        "warning", f"⚠️ Unexpected error computing '{c_name}' for '{sub_id}': "
                        f"{type(e).__name__}: {e}", None))

            elif mode == "Error":
                try:
                    # Optionally exclude time-out trials (rows where the global RT column is NaN)
                    err_base_df = valid_df
                    rt_col_for_to = row.get('rt_col_for_timeouts', '')
                    if rt_col_for_to and rt_col_for_to in err_base_df.columns:
                        rt_vals = pd.to_numeric(err_base_df[rt_col_for_to], errors='coerce')
                        err_base_df = err_base_df[rt_vals.notna()]

                    denom_df = run_query(err_base_df, row['Filter_Logic_Denominator'], row, "denominator", sub_i)
                    err_min = row.get('min_trials', 1)
                    if len(denom_df) < err_min:
                        outcomes.record(row, "numerator", row['Numerator_Logic'], sub_i, SKIPPED)
                        row_res[c_name] = np.nan
                        if settings['show_counts']:
                            row_res[f"{c_name}_denom"] = len(denom_df)
                            row_res[f"{c_name}_num"] = np.nan
                    else:
                        try:
                            num_df = run_query(denom_df, row['Numerator_Logic'], row, "numerator", sub_i)
                        except _QueryFailed:
                            # The denominator is still known.
                            row_res[c_name] = np.nan
                            if settings['show_counts']:
                                row_res[f"{c_name}_denom"] = len(denom_df)
                                row_res[f"{c_name}_num"] = np.nan
                            continue
                        ratio = len(num_df)/len(denom_df)
                        if row.get('Scale_To_Pct', True):
                            row_res[c_name] = round(ratio * 100, 2)
                        else:
                            row_res[c_name] = round(ratio, 5)
                        if settings['show_counts']:
                            row_res[f"{c_name}_denom"] = len(denom_df)
                            row_res[f"{c_name}_num"] = len(num_df)
                except _QueryFailed:
                    row_res[c_name] = np.nan  # recorded in outcomes
                except (pd.errors.UndefinedVariableError, ValueError, SyntaxError):
                    row_res[c_name] = np.nan
                except MemoryError:
                    raise  # a run-level failure, never a blank result
                except Exception as e:
                    row_res[c_name] = np.nan
                    outcomes.notices.append((
                        "warning", f"⚠️ Unexpected error computing '{c_name}' for '{sub_id}': "
                        f"{type(e).__name__}: {e}", None))

        results.append(row_res)
        
    if skipped_items:
        outcomes.notices.append(("warning", f"⚠️ Outlier rejection skipped for {len(skipped_items)} condition(s) "
                                 "due to insufficient data (N < 4).", skipped_items))
    for col, names in text_outlier_notes.items():
        outcomes.notices.append((
            "info", f"ℹ️ Outlier rejection was skipped for {', '.join(names)}: column `{col}` "
            f"contains text, so all trials with a value were counted.", None))
    outcomes.resolve_applicability(df, AnalysisUnits(df, group_col))

    return pd.DataFrame(results)

# stlite: restart the entire RT/Error call on any speculative error. This
# preserves original name disambiguation, partial counts and per-person warnings.
def analyze_blocks_steps(df, blocks, group_col, keep_cols, settings, mode="RT", name_col='file_name',
                         selection_cache=None):
    """(results, outcomes): the whole-frame calculation, or the per-participant
    one if it can't be used. Outcomes come only from the calculation that
    finished, so a speculative error never reaches the report."""
    st.session_state.pop(f"_trial_funnel_{mode}", None)  # set by the whole-frame path only
    try:
        outcomes = FilterOutcomes(mode)
        result = yield from analyze_vectorised_steps(
            globals(), df, blocks, group_col, keep_cols, settings, mode, name_col,
            outcomes=outcomes, selection_cache=selection_cache)
        st.session_state._diag_analysis_path = 'whole-frame'
    except MemoryError:
        raise  # out of memory: the run fails; no retry, no blank results
    except Exception:
        st.session_state._diag_analysis_path = 'compatibility fallback'
        st.session_state.pop(f"_trial_funnel_{mode}", None)
        outcomes = FilterOutcomes(mode)
        result = yield from analyze_legacy_steps(
            df, blocks, group_col, keep_cols, settings, mode, name_col, outcomes=outcomes)
    return result, outcomes


def analyze_data_blocks_steps(df, blocks, group_col, keep_cols, settings,
                             mode="RT", name_col='file_name'):
    """Results only (outcomes in st.session_state['_filter_outcomes_<mode>'])."""
    result, outcomes = yield from analyze_blocks_steps(
        df, blocks, group_col, keep_cols, settings, mode, name_col)
    st.session_state[f"_filter_outcomes_{mode}"] = outcomes
    show_notices(outcomes)
    return result


def analyze_data_blocks(df, blocks, group_col, keep_cols, settings,
                        mode="RT", name_col='file_name'):
    return finish_steps(analyze_data_blocks_steps(
        df, blocks, group_col, keep_cols, settings, mode, name_col))


# ==========================================
# 3. SESSION STATE MANAGEMENT
# ==========================================
_NEW_COLUMN_TYPES = ("New Column — Arithmetic", "New Column — Recode Values",
                     "New Column — Shift Values", "New Column — Custom Formula")


def output_column_name(block_type, value):
    if block_type not in _NEW_COLUMN_TYPES or not isinstance(value, str):
        return ''
    # Older Arithmetic configurations can refer to the exact padded name.
    # The Arithmetic widget trims fresh edits before the pipeline runs.
    if block_type == "New Column — Arithmetic" and value.strip():
        return value
    return value.strip()


def trim_arithmetic_name(key):
    st.session_state[key] = st.session_state[key].strip()


BLOCK_LISTS = ('rt_blocks', 'err_blocks', 'sum_blocks', 'count_blocks', 'trans_blocks')
for _blocks in BLOCK_LISTS:
    if _blocks not in st.session_state:
        st.session_state[_blocks] = [str(uuid.uuid4())]

def add_err_block(): st.session_state.err_blocks.append(str(uuid.uuid4()))
def remove_block(blocks_key, block_id):
    """Delete a block; the only block is replaced by a fresh one with default
    settings (a reset), so a tab always has a block."""
    blocks = st.session_state[blocks_key]
    if block_id in blocks:
        blocks.remove(block_id)
    if not blocks:
        blocks.append(str(uuid.uuid4()))


def block_actions(blocks_key, block_id, label, delete_key, on_delete, args, moves=()):
    """A block's action buttons: optional move buttons and ✕, which asks
    before deleting the block (the only block is reset instead). The CSS
    above pins this group to the right end of the block's header bar; without
    it, the group is simply the block's first row.
    moves: (label, key, disabled, on_click, help) per move button."""
    with st.container(key=f"fg_actions_{delete_key}", horizontal=True, horizontal_alignment="right",
                      gap="small"):
        for text, key, disabled, on_click, help_text in moves:
            st.button(text, key=key, disabled=disabled, on_click=on_click, args=(block_id,), help=help_text)
        action = "Reset" if len(st.session_state[blocks_key]) == 1 else "Delete"
        with st.popover("✕", help=f"{action} block"):
            st.markdown(f"**{action} {label}?**")
            st.caption("This clears all of its settings." if action == "Reset"
                       else "The block and its settings are removed.")
            st.button(action, key=delete_key, on_click=on_delete, args=args, type="primary")


def remove_err_block(b):
    remove_block('err_blocks', b)

def add_trans_block(): st.session_state.trans_blocks.append(str(uuid.uuid4()))

def move_trans_block_up(b):
    blocks = st.session_state.trans_blocks
    i = blocks.index(b)
    if i > 0:
        blocks[i], blocks[i - 1] = blocks[i - 1], blocks[i]

def move_trans_block_down(b):
    blocks = st.session_state.trans_blocks
    i = blocks.index(b)
    if i < len(blocks) - 1:
        blocks[i], blocks[i + 1] = blocks[i + 1], blocks[i]
def remove_trans_block(b):
    remove_block('trans_blocks', b)
    # Clean up any conditional column rule keys belonging to this block
    rules_key = f"tr_cond_rules_{b}"
    for rule_id in st.session_state.pop(rules_key, []):
        st.session_state.pop(f"tr_cond_cond_{rule_id}", None)
        st.session_state.pop(f"tr_cond_val_{rule_id}", None)

def add_cond_rule(block_id):
    key = f"tr_cond_rules_{block_id}"
    if key not in st.session_state: st.session_state[key] = []
    st.session_state[key].append(str(uuid.uuid4()))

def remove_cond_rule(block_id, rule_id):
    key = f"tr_cond_rules_{block_id}"
    st.session_state[key] = [r for r in st.session_state.get(key, []) if r != rule_id]
    st.session_state.pop(f"tr_cond_cond_{rule_id}", None)
    st.session_state.pop(f"tr_cond_val_{rule_id}", None)

def ensure_choice(key, options, fallback):
    """Make session_state[key] a valid choice before its selectbox renders.

    Keyed selectboxes are rendered without index=: Streamlit warns when a
    widget has a default AND its value was set via session state, which is
    exactly what Load Configuration does. Instead, the default is written to
    session state here when the key is missing, and a stored value that is no
    longer among the options (e.g. a column absent from a new upload) is
    replaced by the fallback."""
    if st.session_state.get(key) not in options:
        st.session_state[key] = fallback


def retain_column_options(key, options, *, multiple=False):
    """Keep selected columns editable when preprocessing changes the options."""
    if key not in st.session_state:
        return options
    saved = st.session_state[key]
    selected = (saved or []) if multiple else ([saved] if saved else [])
    # Streamlit can reset a keyed widget when its options change. Reassert the
    # saved selection before rendering and keep it among the valid options.
    st.session_state[key] = saved
    return list(dict.fromkeys([*options, *selected]))


def exclusive_none(key):
    """On change of a Define Conditions selection: (None) (all trials as one
    condition) and grouping columns exclude each other. The newly added choice
    wins, found by comparing with the selection shown before the change:
    adding (None) alone keeps only (None); adding columns (also with Select
    all) drops (None)."""
    values = st.session_state.get(key) or []
    if "(None)" not in values or len(values) < 2:
        return
    before = st.session_state.get('_condition_selections', {}).get(key)
    added = [v for v in values if v not in before] if before is not None else values[-1:]
    st.session_state[key] = ["(None)"] if added == ["(None)"] else [v for v in values if v != "(None)"]


def condition_options(key, columns):
    """Options for a Define Conditions selection. A saved selection holding
    both (None) and columns (e.g. from an older settings file) is shown as
    (None), which is how it was always calculated."""
    values = st.session_state.get(key)
    if isinstance(values, list) and "(None)" in values and len(values) > 1:
        st.session_state[key] = ["(None)"]
    # The selection as shown, for exclusive_none() to compare with.
    st.session_state.setdefault('_condition_selections', {})[key] = list(st.session_state.get(key) or [])
    return retain_column_options(key, ["(None)"] + columns, multiple=True)


def missing_selected_columns(selected, available):
    return list(dict.fromkeys(col for col in selected if col and col not in available))


def missing_analysis_columns(groups, target, available):
    if not groups or not target:
        return []
    # Selecting (None) requests one analysis across all data.
    factors = [] if "(None)" in groups else groups
    targets = [] if target == NO_DV else [target]
    return missing_selected_columns([*targets, *factors], available)


def unavailable_column_message(block, missing):
    return f"{block} is waiting for {', '.join(repr(col) for col in missing)}."


class _NoConditions(Exception):
    """An active block yields no condition; args[0] is the block's issue."""


def condition_build_issue(block, error):
    if isinstance(error, _NoConditions):
        return error.args[0]
    if isinstance(error, MemoryError):
        return (f"{block} could not list its conditions: Francis ran out of memory. Choose fewer grouping "
                "columns or a smaller upload, or reload the page to free memory.")
    if isinstance(error, _TooManyCandidates):
        return (f"{block} would have to check {error.args[0]:,} value combinations one at a time, above the "
                f"limit of {MAX_CANDIDATE_CHECKS:,}, because its trial filter doesn't give a plain true/false "
                "value per trial (e.g. a text column of True and blanks). Write the filter as a comparison, "
                "e.g. `keep == True`, or choose categorical grouping columns.")
    if isinstance(error, _TooManyConditions):
        return (f"{block} would create {error.args[0]:,} conditions, above the limit of "
                f"{MAX_CONDITIONS_PER_BLOCK}. Choose categorical grouping columns or narrow the trial filter.")
    return f"{block} could not build its conditions: {type(error).__name__}: {error}"


def md_code(text):
    """Inline Markdown code that survives backticks inside the text."""
    return f"`` {text} ``" if '`' in text else f"`{text}`"


def filter_expression_issue(block, expression):
    """The only checks before the calculation: the filter is a Python
    expression (column names in backticks allowed) and passes the safety
    allowlist. Whether pandas can apply it is decided on the data."""
    expression = expression.strip()
    if not expression:
        return None
    try:
        ast.parse(_without_backticks(expression), mode='eval')
    except (SyntaxError, ValueError) as error:
        reason = getattr(error, 'msg', None) or str(error)
        return (f"The trial filter in {block} is not a valid expression ({reason}): {md_code(expression)}. "
                "Check for unfinished comparisons, `=` instead of `==`, and unmatched brackets, "
                "quotes or backticks.")
    if _has_comment(_without_backticks(expression)):
        return (f"The trial filter in {block} contains a comment: {md_code(expression)}. Comments (`#` and "
                "what follows) aren't supported in filters; remove them. A `#` inside quoted text is fine.")
    if not _check_expr_safety(expression):
        return (f"The trial filter in {block} uses something Francis does not allow: {md_code(expression)}. "
                "Only column names, numbers, text, comparisons, arithmetic and lists are allowed; "
                "method calls (e.g. `.str.contains`) and attribute access are not.")
    return None


def unit_filter_cache(store, frame, group_col):
    """Trial-filter selections per analysis unit for frame, kept in the
    preprocessing cache entry (store) so they are reused across reruns until
    the preprocessed data or the grouping changes."""
    cache = store.get('unit_filters')
    if cache is None or cache.get('__frame__') is not frame or cache.get('__group__') != group_col:
        cache = store['unit_filters'] = {'__frame__': frame, '__group__': group_col, '__eligible__': {}}
    return cache


def filter_units(cache):
    if '__units__' not in cache:
        cache['__units__'] = AnalysisUnits(cache['__frame__'], cache['__group__'])
    return cache['__units__']


def eligible_mask(cache, rt_col):
    """Rows with a numeric RT (kept by "Exclude trials with no response"), or None."""
    frame = cache['__frame__']
    if not rt_col or rt_col not in frame.columns:
        return None
    if rt_col not in cache['__eligible__']:
        cache['__eligible__'][rt_col] = pd.to_numeric(frame[rt_col], errors='coerce').notna().to_numpy()
    return cache['__eligible__'][rt_col]


def block_selection(cache, expression, rt_col=''):
    """A block's trial filter evaluated on each unit's own trials, as the
    calculation evaluates it (after excluding no-response trials when rt_col
    is given), or None when there is no filter to apply. Unreadable or
    disallowed filters are reported by filter_expression_issue instead."""
    expression = expression.strip()
    if not expression or not _check_expr_safety(expression):
        return None
    eligible = eligible_mask(cache, rt_col)
    try:
        return finish_steps(select_units_steps(
            cache['__frame__'], filter_units(cache), expression, is_safe=_check_expr_safety, base=eligible,
            cache=cache, key=None if eligible is None else ('eligible', rt_col)))
    except MemoryError:
        return OUT_OF_MEMORY_SELECTION   # reported as the block's issue, never cached


# block_selection() result when applying the filter ran out of memory.
OUT_OF_MEMORY_SELECTION = object()


def units_with_trials(cache, rt_col=''):
    """Units that have trials for the filter to work on."""
    units = filter_units(cache)
    eligible = eligible_mask(cache, rt_col)
    return units.count(np.ones(units.n_rows, dtype=bool) if eligible is None else eligible) > 0


def plural(n, word):
    return f"{n:,} {word}" + ("" if n == 1 else "s")


def unit_list(units, indices, limit=5):
    names = [unit_name(units.ids[i]) for i in indices[:limit]]
    more = f" and {len(indices) - limit:,} more" if len(indices) > limit else ""
    return ", ".join(names) + more


def first_errors(errors, indices):
    """pandas' error for the first unit, noting when units differ."""
    texts = list(dict.fromkeys(errors[i] for i in indices if i in errors))
    if not texts:
        return ""
    # The callers end the sentence; Francis's own messages already end with a full stop.
    return texts[0].removesuffix('.') + (f" (and {len(texts) - 1} other error{'s' if len(texts) > 2 else ''})"
                       if len(texts) > 1 else "")


def selection_issue(block, expression, selection, cache, unit, rt_col='', *, grouped=True, errors=False,
                    text=True):
    """(issue, note) for a block's trial filter from its per-unit selection.

    issue blocks Preview and Run: the filter can't be applied to any unit
    with trials, or it selects no trials anywhere (for a grouped block also
    when the only alternative is failure: no condition could be listed).
    note does not block: the filter can't be applied to some units, whose
    results will be blank, or no unit has trials left for it."""
    if selection is OUT_OF_MEMORY_SELECTION:
        return condition_build_issue(block, MemoryError()), None
    units = filter_units(cache)
    with_rows = units_with_trials(cache, rt_col)
    failed = np.flatnonzero((selection.status == FAILED) & with_rows)
    n_rows = int(with_rows.sum())
    if not n_rows:
        # Nothing to apply the filter to: no data, not a filter problem.
        if rt_col:
            return None, (f"Excluding trials with no response (via `{rt_col}`) leaves no trials in {block}, "
                          "so its results will be blank.")
        return None, None
    if len(failed) == n_rows:
        return all_failed_issue(block, expression, selection.errors, failed, n_rows, unit), None
    found_some = ((selection.status == SELECTED) | (selection.status == UNDECIDED)) & with_rows
    if not found_some.any() and (grouped or not len(failed)):
        issue = no_trials_issue(block, expression, errors=errors, text=text)
        if len(failed):
            issue += (f" It also can't be applied to {plural(len(failed), unit)} "
                      f"({unit_list(units, failed)}): {first_errors(selection.errors, failed)}.")
        return issue, None
    if len(failed):
        return None, (f"The trial filter in {block} can't be applied to the trials of "
                      f"{len(failed):,} of {n_rows:,} {unit}s ({unit_list(units, failed)}): "
                      f"{first_errors(selection.errors, failed)}. Their results for this block will be "
                      f"blank; the other {unit}s' results are calculated as usual.")
    return None, None


def all_failed_issue(block, expression, errors, failed, n_rows, unit):
    return (f"The trial filter in {block} can't be applied to the trials of any {unit} "
            f"({len(failed):,} of {n_rows:,}), so the block would have no results: "
            f"{first_errors(errors, failed)}. Check the column names and values in the filter "
            f"({md_code(expression)}).")


def empty_block_issue(block, expression, selection, fully_failed, cache, unit, group_cols, rt_col='', *,
                      errors=False, text=True):
    """The issue for an active grouped block that yields no condition: it
    must never drop out of the export silently."""
    columns = ", ".join(f"`{c}`" for c in group_cols)
    if not expression or selection is None:
        return (f"{block} has no conditions: no trial has a value in every grouping column ({columns}), "
                "so the block would have no results.")
    with_rows = units_with_trials(cache, rt_col)
    failed = [i for i in sorted(fully_failed) if with_rows[i]]
    if failed and len(failed) == int(with_rows.sum()):
        return all_failed_issue(block, expression, selection.errors, failed, len(failed), unit)
    if selection.mask.any():
        issue = (f"The trial filter in {block} ({md_code(expression)}) keeps some trials, but none of them "
                 f"has a value in every grouping column ({columns}), so the block has no conditions.")
    else:
        issue = no_trials_issue(block, expression, errors=errors, text=text)
    if failed:
        units = filter_units(cache)
        issue += (f" It also can't be applied to {plural(len(failed), unit)} ({unit_list(units, failed)}): "
                  f"{first_errors(selection.errors, failed)}.")
    return issue


def filtered_condition_values(cache, group_cols, expression, selection, rt_col=''):
    """(combinations, failed, fully_failed): grouping-value combinations among
    the trials the filter keeps, unit by unit; units it could not be applied to
    for some or all candidate conditions (index -> error, for the report); and
    the units for which it failed entirely.

    A unit whose filter result is not a plain true/false column decides each
    candidate condition with the condition's full query."""
    frame = cache['__frame__']
    units = filter_units(cache)
    eligible = eligible_mask(cache, rt_col)
    with_rows = units_with_trials(cache, rt_col)
    parts = [frame.loc[selection.mask, group_cols]]
    failed = {i: selection.errors[i] for i in np.flatnonzero((selection.status == FAILED) & with_rows)}
    fully_failed = set(failed)
    undecided = [(i, unit_frame(frame, units.positions(i, eligible)))
                 for i in np.flatnonzero(selection.status == UNDECIDED)]
    undecided = [(i, sub, sub[group_cols].dropna().drop_duplicates()) for i, sub in undecided]
    checks = sum(len(candidates) for _, _, candidates in undecided)
    if checks > MAX_CANDIDATE_CHECKS:
        raise _TooManyCandidates(checks)
    for i, sub, candidates in undecided:
        found, errors = [], []
        for _, values in candidates.iterrows():
            logic = " and ".join(f"`{col}` == {fmt_query_value(values[col])}" for col in group_cols)
            try:
                if len(query_unit(sub, f"({logic}) and ({expression})", _check_expr_safety)):
                    found.append(values)
            except MemoryError:
                raise
            except Exception as error:
                errors.append(error_text(error))
        if found:
            parts.append(pd.DataFrame(found)[group_cols])
        if errors:
            failed[i] = errors[0]
            if not found and len(errors) == len(candidates):
                fully_failed.add(i)
    return pd.concat(parts).drop_duplicates(), failed, fully_failed


def discovery_note(block_num, expression, user_filter, failed, cache):
    """Units whose trials the filter could not be applied to while listing a
    block's conditions; carried into the run's outcomes and report."""
    units = filter_units(cache)
    return {'block': block_num, 'expression': expression, 'filter': user_filter,
            'units': [(units.ids[i], error) for i, error in failed.items()]}


# Extra columns a condition can add to the results (with "Include trial counts
# and outlier limits"). Their names are reserved together with the condition's
# own name, whether or not trial counts are shown, so names never depend on
# that setting and no column can overwrite another.
SUMMARY_DETAIL_SUFFIXES = ('_trls_pre_filter', '_trls_rejected_by_filter', '_trls_post_filter',
                           '_trls_excluded_dv', '_lower', '_upper', '_trls_outlier', '_trls_final')
PROPORTION_DETAIL_SUFFIXES = ('_denom', '_num')
GLOBAL_COUNT_COLS = ("trls_total", "trls_missing", "trls_extreme_global", "trls_valid_global")


def allocate_output_name(names, base, detail_suffixes):
    """The first of base, base_2, base_3, … that is free together with its
    detail columns; reserves all of them in names (shared by all tabs)."""
    def free(candidate):
        return candidate not in names and all(candidate + s not in names for s in detail_suffixes)
    chosen, number = base, 2
    while not free(chosen):
        chosen, number = f"{base}_{number}", number + 1
    names[chosen] = 1
    for suffix in detail_suffixes:
        names[chosen + suffix] = 1
    return chosen


# The sidebar's grouping choice. The stored values are those of saved settings
# files; only the labels changed.
GROUPING_LABELS = {"File Name (1 file = 1 row)": "Uploaded file",
                   "Participant ID (Merge files)": "Participant (files with the same ID combined)"}


def effective_grouping_label(group_method, part_col):
    """What a results row is, as calculated: Participant without an ID column
    falls back to one row per file."""
    if group_method.startswith("Participant") and (not part_col or part_col == "(None)"):
        return "Uploaded file (Participant was chosen, but no participant ID column is selected)"
    return GROUPING_LABELS.get(group_method, group_method)


def grouping_notes(frame, name_col, part_col, by_file):
    """(warnings, notes) on how files and participant IDs pair up, shown only
    where the grouping choice changes the rows: several files for one ID, or
    several IDs in one file."""
    if not part_col or part_col == "(None)" or part_col == name_col or part_col not in frame.columns:
        return [], []
    pairs = frame[[name_col, part_col]].dropna().drop_duplicates()
    files_per_id = pairs.groupby(part_col)[name_col].nunique()
    ids_per_file = pairs.groupby(name_col)[part_col].nunique()
    warnings, notes = [], []
    shared = ids_per_file[ids_per_file > 1]
    if by_file and len(shared):
        example = shared.idxmax()
        warnings.append(
            f"{plural(len(shared), 'file')} {'contains' if len(shared) == 1 else 'contain'} more than one "
            f"participant ID (e.g. `{example}`: {int(shared.max()):,} IDs). With one row per uploaded file, "
            f"everyone in such a file shares one row. Choose *Participant* for one row per person.")
    several = files_per_id[files_per_id > 1]
    if len(several):
        example = several.idxmax()
        who = (f"{plural(len(several), 'participant')} {'has' if len(several) == 1 else 'have'} more than one "
               f"file (e.g. participant {unit_name(example)}: {int(several.max()):,} files)")
        notes.append(f"{who}. They get one row per file; choose *Participant* to combine each person's files."
                     if by_file else
                     f"{who}. Each person's files are combined into one row. If different people share an ID, "
                     "choose *Uploaded file*.")
    return warnings, notes


# --- TRIAL SUMMARIES ---
# "Unit" is one row of the results: a file, or a participant when files are
# merged by participant ID. Summaries follow the sidebar's grouping setting.
def metadata_variation_notes(df, group_col, keep_cols, name_col, unit):
    """Warnings for metadata columns with more than one value within a
    participant or file: the results show the value in its first row."""
    columns = [c for c in dict.fromkeys(keep_cols) if c in df.columns and c not in (group_col, name_col)]
    if not columns or group_col not in df.columns or df.empty:
        return []
    distinct = df.groupby(group_col)[columns].nunique(dropna=True)
    notes = []
    for column in columns:
        varying = sorted(distinct.index[distinct[column] > 1], key=natural_key)
        if varying:
            notes.append(
                f"Metadata column `{column}` has more than one value within {plural(len(varying), unit)} "
                f"(e.g. `{unit_name(varying[0])}`). The results show each {unit}'s value in its first row.")
    return notes


def analysis_unit(group_col, name_col):
    return "file" if group_col == name_col else "participant"


def unit_name(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


def share_range(removed, total, unit, units):
    """'8.0–61.0% (highest: participant 7)' across units, or None for one unit."""
    removed, total = np.asarray(removed), np.asarray(total)
    eligible = np.flatnonzero(total > 0)
    if len(eligible) < 2:
        return None
    shares = removed[eligible] / total[eligible] * 100
    low, high = shares.min(), shares.max()
    if np.isclose(low, high):
        return f"{high:.1f}% for every {unit}"
    worst = units[eligible[int(np.argmax(shares))]]
    return f"{low:.1f}–{high:.1f}% (highest: {unit} {unit_name(worst)})"


def filter_summary(cache, expression, group_cols, unit, rt_col='', error_expr=''):
    """One line on what a block's trial selection removes, or None.

    Steps run in order: excluding error trials (error_expr), then the trial
    filter (expression), each evaluated on every unit's own trials as in the
    calculation. Counts the trials the block can use: rows with a unit and
    values in every grouping column, after excluding no-response trials for
    error-rate blocks (rt_col). Removing everything is reported by the
    no-trials warning, and failures by the block's own warning, instead.
    """
    error_expr, expression = error_expr.strip(), expression.strip()
    stages = [(label, expr) for label, expr in (
        ("error trials", error_expr),
        ("trial filter", combine_filters(error_expr, expression) if expression else ''),
    ) if expr]
    if not stages:
        return None
    frame = cache['__frame__']
    units = filter_units(cache)
    base_mask = units.codes >= 0
    factors = [c for c in group_cols if c != "(None)" and "(None)" not in group_cols]
    if factors:
        base_mask = base_mask & frame[factors].notna().all(axis=1).to_numpy()
    eligible = eligible_mask(cache, rt_col)
    if eligible is not None:
        base_mask = base_mask & eligible
    if not base_mask.any():
        return None
    total = remaining = units.count(base_mask)
    steps = []  # (label, removed per unit, trials entering the step per unit)
    for label, expr in stages:
        selection = block_selection(cache, expr, rt_col)
        if (selection is None or selection is OUT_OF_MEMORY_SELECTION
                or ((selection.status == FAILED) | (selection.status == UNDECIDED)).any()):
            return None
        kept_n = units.count(base_mask & selection.mask)
        steps.append((label, remaining - kept_n, remaining))
        remaining = kept_n
    if int(remaining.sum()) == 0:
        return None
    units = units.ids
    sentences, spreads = [], []
    for i, (label, removed, entering) in enumerate(steps):
        n_removed, n_entering = int(removed.sum()), int(entering.sum())
        share = f"({n_removed / n_entering * 100:.1f}%)"
        if label == "error trials":
            sentences.append(f"Excluding error trials removes {n_removed:,} of {n_entering:,} trials {share}."
                             if n_removed else f"There are no error trials among the {n_entering:,} trials.")
        elif i:  # the trial filter after excluding error trials
            sentences.append(f"The trial filter then removes {n_removed:,} more {share}."
                             if n_removed else "The trial filter then removes no further trials.")
        else:
            sentences.append(f"The trial filter removes {n_removed:,} of {n_entering:,} trials {share}."
                             if n_removed else f"The trial filter keeps all {n_entering:,} trials.")
        spread = share_range(removed, entering, unit, units) if n_removed else None
        if spread:
            spreads.append(f"{label} {spread}" if len(steps) > 1 else spread)
    text = " ".join(sentences)
    if spreads:
        text += f" Removed per {unit}: " + "; ".join(spreads) + "."
    return text


def funnel_summary(funnel, mode, unit, show_counts, label=None):
    """Markdown per block: the trials each step removed, after a preview."""
    units = funnel["units"]
    kind = label or ("Reaction Time block" if mode == "RT" else "Error Rate block")
    texts = []
    for block, fb in sorted(funnel["blocks"].items()):
        # (label, removed per unit, trials entering the step per unit, shown when 0)
        if mode == "RT":
            dv_label = "missing or zero values" if fb["exclude_zero"] else "missing values"
            after_errors = fb["after_errors"]
            steps = [("error trials", fb["base"] - after_errors, fb["base"], fb["error_step"]),
                     ("trial filter", after_errors - fb["post"], after_errors, fb["has_filter"]),
                     (dv_label, fb["post"] - fb["kept_dv"], fb["post"], False),
                     ("outliers", fb["kept_dv"] - fb["final"], fb["kept_dv"], fb["outliers"])]
            end, end_label = fb["final"], "analysed"
        else:
            after_no_resp = fb["base"] - fb["no_resp"]
            steps = [("no-response trials", fb["no_resp"], fb["base"], fb["no_response"]),
                     ("trial filter", after_no_resp - fb["post"], after_no_resp, fb["has_filter"]),
                     ("values outside the denominator", fb["post"] - fb["den"], fb["post"], False)]
            end, end_label = fb["den"], "in the denominator"
        chain, spreads = [f"{int(fb['base'].sum()):,} trials"], []
        for label, removed, entering, always in steps:
            n_removed, n_entering = int(removed.sum()), int(entering.sum())
            if not n_removed and not always:
                continue
            share = f" ({n_removed / n_entering * 100:.1f}%)" if n_removed and n_entering else ""
            chain.append(f"{label} −{n_removed:,}{share}")
            spread = share_range(removed, entering, unit, units) if n_removed else None
            if spread:
                spreads.append(f"{label} {spread}")
        text = f"**{kind} {block}:** " + " → ".join(chain) + f" → **{int(end.sum()):,} {end_label}**."
        if spreads:
            text += f"  \nRemoved per {unit}: " + "; ".join(spreads) + "."
        if fb.get("left_out"):
            text += (f"  \nLeaves out {plural(fb['left_out'], unit)} whose trial filter could not be "
                     "applied (their results are blank).")
        texts.append(text)
    if texts:
        texts.append("Details per " + unit + " and condition: "
                     + ("see the count columns in the results." if show_counts else
                        "tick *Include trial counts and outlier limits* in the sidebar."))
    return "\n\n".join(texts)


# --- FILTER OUTCOMES ---
# The calculation reports, per condition, unit and stage, whether each filter
# query selected trials, selected none, was skipped or failed. A condition whose
# required query failed for every participant/file that had its trials stops a
# new ZIP; other failures leave the affected cells blank and are listed.
def filter_label(item):
    """The filter as the user set it: their text and Exclude error trials."""
    if item['stage'] in ('numerator', 'pre-filter count') or item['stage'] == 'condition list' and not item['filter']:
        return md_code(item['expression'])
    parts = []
    if item.get('errors_filter'):
        parts.append(f"Exclude error trials ({md_code(item['errors_filter'])})")
    if item['filter']:
        parts.append(md_code(item['filter']))
    return " and ".join(parts) or md_code(item['expression'])


def where_label(item):
    return f"{item['tab']} block {item['block']}" if item.get('block') else str(item['tab'])


def name_list(names, limit=5):
    shown = ", ".join(f"`{n}`" for n in names[:limit])
    return shown + (f" and {len(names) - limit:,} more" if len(names) > limit else "")


def unit_names(units, limit=5):
    names = [unit_name(u) for u in units[:limit]]
    return ", ".join(names) + (f" and {len(units) - limit:,} more" if len(units) > limit else "")


def outcome_messages(outcomes_list, unit):
    """(blocking, partial) message lines from the calculation's outcomes."""
    blocking, groups = [], {}
    for outcomes in outcomes_list:
        for item in outcomes.blocking():
            key = (where_label(item), item['stage'], filter_label(item), item['units'][0][1], item['n_reached'])
            groups.setdefault(key, []).append(item)
    for (where, stage, label, error, n), items in groups.items():
        blocking.append(f"**{where}** – {name_list([i['condition'] for i in items])}: the {STAGE_LABELS[stage]} "
                        f"{label} can't be applied for any {unit} with these trials "
                        f"({n:,} of {n:,}): {error}")
    partial, groups = [], {}
    for outcomes in outcomes_list:
        for item in outcomes.failures():
            key = (where_label(item), item['stage'], filter_label(item))
            group = groups.setdefault(key, {'conditions': [], 'units': {}, 'no_trials': True})
            group['conditions'].append(item['condition'])
            group['no_trials'] &= item['n_reached'] == 0
            for name, error in item['units']:
                group['units'].setdefault(name, error)
        listed = {}
        for (where, _, _), group in groups.items():
            listed.setdefault(where, set()).update(group['units'])
        for note in outcomes.discovery:
            where = f"{outcomes.tab} block {note['block']}"
            missing = {u: e for u, e in note['units'] if u not in listed.get(where, set())}
            if missing:
                item = {'stage': 'condition list', 'filter': note['filter'], 'expression': note['expression']}
                key = (where, 'condition list', filter_label(item))
                group = groups.setdefault(key, {'conditions': [], 'units': {}, 'no_trials': False})
                group['units'].update(missing)
    for (where, stage, label), group in groups.items():
        names = list(group['units'])
        errors = list(dict.fromkeys(group['units'].values()))
        error = errors[0] + (f" (and {len(errors) - 1} other error{'s' if len(errors) > 2 else ''})"
                             if len(errors) > 1 else "")
        who = f"{plural(len(names), unit)} ({unit_names(names)})"
        if stage == 'pre-filter count':
            partial.append(f"**{where}** – the {STAGE_LABELS[stage]} {label} can't be calculated for {who} "
                           f"in {name_list(group['conditions'])}, so that count column is blank; the results "
                           f"themselves are unaffected: {error}")
        elif stage == 'condition list':
            partial.append(f"**{where}** – while listing conditions, the trial filter {label} can't be applied "
                           f"to the trials of {who} for some or all conditions, so those results are missing: "
                           f"{error}")
        elif group['no_trials']:
            partial.append(f"**{where}** – {name_list(group['conditions'])} have no eligible trials; the "
                           f"{STAGE_LABELS[stage]} {label} also failed for {who}: {error}")
        else:
            partial.append(f"**{where}** – the {STAGE_LABELS[stage]} {label} can't be applied for {who} in "
                           f"{plural(len(group['conditions']), 'condition')} ({name_list(group['conditions'])}); "
                           f"those results are blank: {error}")
    return blocking, partial


def failed_evaluations_section(outcomes_list, unit):
    """Markdown for settings_report.md: every failed filter query of the run."""
    lines = []
    for outcomes in outcomes_list:
        items = outcomes.failures()
        notes = outcomes.discovery
        if not items and not notes:
            continue
        by_block = {}
        for item in items:
            by_block.setdefault(where_label(item), []).append(item)
        for note in notes:
            by_block.setdefault(f"{outcomes.tab} block {note['block']}", [])
        for where, block_items in by_block.items():
            lines.append(f"### {where}")
            for note in notes:
                if f"{outcomes.tab} block {note['block']}" == where and note['units']:
                    item = {'stage': 'condition list', 'filter': note['filter'], 'expression': note['expression']}
                    lines.append(f"- Listing conditions – trial filter {filter_label(item)} could not be applied "
                                 f"for {plural(len(note['units']), unit)}:")
                    lines.extend(f"  - {unit_name(u)} — {e}" for u, e in note['units'])
            for item in block_items:
                effective = item['expression']
                applied = (f" (applied as {md_code(effective)})"
                           if effective and filter_label(item) != md_code(effective) else "")
                lines.append(f"- `{item['condition']}` – {STAGE_LABELS[item['stage']]} {filter_label(item)}"
                             f"{applied}: failed for {item['n_failed']:,} {unit}(s); "
                             f"{item['n_reached']:,} {unit}(s) had trials for this step")
                lines.extend(f"  - {unit_name(u)} — {e}" for u, e in item['units'])
    if not lines:
        return []
    return ["A filter query could not be applied to the trials of the " + unit + "s below (pandas' error is "
            "given). Where the trial filter, the filter for Global outlier bounds, the denominator or the "
            "numerator failed, that result is blank; where only the condition count before the filter failed, "
            "that count column is blank and the result is kept. All other results were calculated as usual. "
            "Count columns for a failed step are blank, never zero.", ""] + lines


OUT_OF_MEMORY = ("Francis ran out of memory while calculating. Choose fewer conditions or a smaller "
                 "upload, or reload the page to free memory.")


def record_failed_attempt(signature, reason):
    """Remember a Run that prepared no new ZIP, so the previous ZIP (if any)
    is labelled as previous until settings or data change."""
    when = datetime.datetime.now().strftime("%H:%M:%S")
    st.session_state._export_attempt = {
        'signature': signature, 'time': when,
        'message': f"**No new ZIP was prepared** (run at {when}). {reason}"}


def show_notices(outcomes):
    """The calculation's own messages, e.g. outlier rejection skipped."""
    for kind, text, skipped in outcomes.notices:
        getattr(st, kind)(text)
        if skipped:
            with st.expander("See affected conditions (Participant : Condition)"):
                st.dataframe(pd.DataFrame(skipped, columns=["Skipped Conditions"]), hide_index=True)


def show_outcomes(outcomes_list, unit, container=st):
    """Preview: blocking failures as an error, others as a warning."""
    blocking, partial = outcome_messages(outcomes_list, unit)
    if blocking:
        container.error("**Run Analysis can't prepare a new ZIP until this is fixed.** A filter can't be "
                        "applied to any participant or file with the trials it needs:\n\n"
                        + "\n".join(f"- {line}" for line in blocking))
    if partial:
        container.warning("Some results are blank because a filter can't be applied to some trials:\n\n"
                          + "\n".join(f"- {line}" for line in partial))
    return blocking


def no_trials_issue(block, expression, *, errors=False, text=True):
    if errors and text:
        return (f"Excluding error trials and the trial filter in {block} together leave no trials, "
                "so the block has nothing to analyse. Check the column names and values in the filter.")
    if errors:
        return (f"Excluding error trials in {block} leaves no trials, so the block has nothing to "
                "analyse. Check that the accuracy column codes correct trials as 1.")
    return (f"The trial filter in {block} ({expression.strip()}) matches no trials, so the block "
            "has nothing to analyse. Check the column names and values in the filter.")


def paired_corr_name(dv_col):
    """The PsychoPy accuracy column name paired with an RT column, or ''.

    key_resp_rt -> key_resp_corr (and key_resp.rt -> key_resp.corr), the
    reverse of derive_rt_col.
    """
    for rt_suffix, corr_suffix in (('_rt', '_corr'), ('.rt', '.corr')):
        if dv_col and dv_col.endswith(rt_suffix):
            return dv_col[:-len(rt_suffix)] + corr_suffix
    return ''


def matching_corr_col(dv_col, columns):
    """The paired accuracy column if it exists in columns, else ''."""
    candidate = paired_corr_name(dv_col)
    return candidate if candidate in columns else ''


def text_zeros(column):
    """The texts in an accuracy column that read as the number 0 ('0' always,
    and e.g. '0.0', ' 0' when the column holds them), '0' first."""
    found = set()
    if isinstance(column, pd.Series) and column.dtype == object:
        for value in pd.unique(column.to_numpy(dtype=object)):
            if isinstance(value, str):
                try:
                    if float(value) == 0:
                        found.add(value)
                except (ValueError, OverflowError):
                    pass
    return ['0', *sorted(found - {'0'})]


def error_trial_filter(corr_col, column=None):
    """Filter equivalent to 'Exclude error trials': keeps trials not coded 0,
    as a number or as text. An accuracy column with text on some trials (e.g.
    a marker on practice rows) is read as text, and '0' != 0 would keep its
    error trials; column (the data's accuracy column) supplies other spellings
    of 0 such as '0.0'."""
    zeros = text_zeros(column)
    if zeros == ['0']:
        return f"`{corr_col}` != 0 and `{corr_col}` != '0'"
    return f"`{corr_col}` != 0 and `{corr_col}` not in [{', '.join(repr(z) for z in zeros)}]"


def combine_filters(*expressions):
    parts = [e.strip() for e in expressions if e and e.strip()]
    if len(parts) < 2:
        return parts[0] if parts else ''
    return " and ".join(f"({p})" for p in parts)


def subsection_divider():
    """Thin dashed line between the parts of a section (solid lines separate sections)."""
    st.markdown('<hr style="border:none;border-top:1px dashed rgba(128,128,128,0.45);'
                'margin:0.75rem 0 0.5rem 0;">', unsafe_allow_html=True)

# --- CONFIG HELPERS ---
# The settings Francis saves for each block type. Full keys are built from
# these (field + '_' + block ID): imported IDs can be short, so suffix matching
# could capture unrelated state such as _pipeline_cache. Loading restores only
# these keys too, so a settings file cannot write button or other widget state.
CONFIG_GLOBAL_FIELDS = ('glob_part_col', 'glob_group_method', 'glob_keep_cols', 'glob_use_min_rows',
                        'glob_min_row_count', 'glob_loops', 'glob_show_counts')
CONFIG_BLOCK_FIELDS = {
    'rt_blocks': (
        'rt_grp', 'rt_inc_col', 'rt_filt', 'rt_dv', 'rt_filt_txt', 'rt_out_en',
        'rt_out_sc', 'rt_out_mt', 'rt_out_th', 'rt_out_trim', 'rt_suf', 'rt_meas',
        'rt_excl_zero', 'rt_ms', 'rt_min_tr', 'rt_excl_err',
    ),
    'err_blocks': (
        'err_grp', 'err_inc', 'err_filt', 'err_col', 'err_num', 'err_den',
        'err_excl_to', 'err_ex', 'err_suf', 'err_pct', 'err_min_tr', 'err_incl_ext',
    ),
    'sum_blocks': (
        'sum_grp', 'sum_inc_col', 'sum_filt', 'sum_dv', 'sum_filt_txt', 'sum_out_en',
        'sum_out_sc', 'sum_out_mt', 'sum_out_th', 'sum_out_trim', 'sum_suf',
        'sum_min_tr', 'sum_excl_err',
    ),
    'count_blocks': ('count_grp', 'count_inc_col', 'count_dv', 'count_filt_txt', 'count_suf'),
    'trans_blocks': (
        'tr_type', 'tr_name', 'tr_cola', 'tr_shift_amt', 'tr_op', 'tr_b',
        'tr_cond_rules', 'tr_cond_default', 'tr_cond_output_type', 'tr_formula',
        'tr_miss_fm', 'tr_miss_cols', 'tr_miss_nan', 'tr_miss_zero',
        'tr_miss_other_cb', 'tr_miss_other', 'tr_ext_fe', 'tr_ext_col',
        'tr_ext_min', 'tr_ext_max',
    ),
}


def config_keys(cfg):
    """The keys of cfg that Francis itself saves: the global settings plus the
    fields of the listed blocks and recode rules."""
    keys = set(CONFIG_GLOBAL_FIELDS)
    for structure, fields in CONFIG_BLOCK_FIELDS.items():
        for uid in cfg.get(structure, []):
            keys.update(f'{field}_{uid}' for field in fields)
    for uid in cfg.get('trans_blocks', []):
        for rule_id in cfg.get(f'tr_cond_rules_{uid}', []) or []:
            keys.update((f'tr_cond_cond_{rule_id}', f'tr_cond_val_{rule_id}'))
    return keys & set(cfg)


def get_config_dict():
    """Gathers current session state for export."""
    state = st.session_state
    cfg = {key: state[key] for key in CONFIG_GLOBAL_FIELDS if key in state}

    for structure, fields in CONFIG_BLOCK_FIELDS.items():
        if structure not in state:
            continue
        cfg[structure] = state[structure]
        for uid in cfg[structure]:
            for field in fields:
                key = f'{field}_{uid}'
                if key in state:
                    cfg[key] = state[key]

    for uid in cfg.get('trans_blocks', []):
        for rule_id in cfg.get(f'tr_cond_rules_{uid}', []):
            for key in (f'tr_cond_cond_{rule_id}', f'tr_cond_val_{rule_id}'):
                if key in state:
                    cfg[key] = state[key]
    return cfg

# stlite: small, pure guards shared by file validation and direct application.
# Deliberately not a full settings schema: omitted fields and scalar semantics
# retain their existing behaviour. In particular, do not coerce research values.
def check_config_lists(cfg):
    if not isinstance(cfg, dict) or not all(isinstance(key, str) for key in cfg):
        raise ValueError("Configuration must be a JSON object. Settings were not applied.")

    block_labels = {'rt_blocks': 'Averages blocks', 'err_blocks': 'Proportions blocks',
                    'sum_blocks': 'Sums blocks', 'count_blocks': 'Counts blocks',
                    'trans_blocks': 'Preprocessing blocks'}
    column_labels = {'glob_keep_cols': 'Metadata Columns in Results', 'glob_loops': 'Main loops'}
    list_prefixes = {'rt_grp_': 'Averages grouping columns',
                     'err_grp_': 'Proportions grouping columns',
                     'sum_grp_': 'Sums grouping columns',
                     'count_grp_': 'Counts grouping columns',
                     'tr_miss_cols_': 'Missing-data columns',
                     'tr_cond_rules_': 'Recode rule IDs'}
    seen_ids = set()
    for key, values in cfg.items():
        label = block_labels.get(key) or column_labels.get(key)
        if label is None:
            label = next((text for prefix, text in list_prefixes.items() if key.startswith(prefix)), None)
        if label is None:
            continue
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError(f"{label} must be a list of text values. Settings were not applied.")
        if key in block_labels and len(values) > 1000:
            raise ValueError(f"{label} cannot contain more than 1,000 IDs. Settings were not applied.")
        if key in block_labels or key.startswith('tr_cond_rules_'):
            for uid in values:
                if not uid.strip():
                    raise ValueError(f"{label} must contain non-empty IDs. Settings were not applied.")
                if uid in seen_ids:
                    raise ValueError("Configuration contains repeated block or rule IDs. Settings were not applied.")
                seen_ids.add(uid)


# Fields an Averages block shares with a Sums block (all but the measure and the
# Mean/Median-only options).
_SUM_FIELDS = ('grp', 'inc_col', 'filt', 'dv', 'filt_txt', 'out_en', 'out_sc', 'out_mt',
               'out_th', 'out_trim', 'suf', 'min_tr', 'excl_err')
_RT_FIELDS = _SUM_FIELDS + ('meas', 'excl_zero', 'ms')


def upgrade_config(cfg, available_cols):
    """Move Sum and Count blocks of older settings files (before the Sums and
    Counts tabs) from the Averages tab into their own tabs. Returns the
    updated settings and one note per moved block; output names don't change."""
    check_config_lists(cfg)
    if not isinstance(cfg.get('rt_blocks'), list) or ('sum_blocks' in cfg and 'count_blocks' in cfg):
        return cfg, []
    cfg = dict(cfg)
    sums, counts, notes = list(cfg.get('sum_blocks', [])), list(cfg.get('count_blocks', [])), []
    for position, uid in enumerate(list(cfg['rt_blocks']), start=1):
        old = {field: cfg[f'rt_{field}_{uid}'] for field in _RT_FIELDS if f'rt_{field}_{uid}' in cfg}
        dv = old.get('dv')
        measure = 'Count' if dv == NO_DV else old.get('meas', 'Mean')
        if measure not in ('Sum', 'Count'):
            continue
        cfg['rt_blocks'] = [b for b in cfg['rt_blocks'] if b != uid]
        for field in _RT_FIELDS:
            cfg.pop(f'rt_{field}_{uid}', None)
        if measure == 'Sum':
            sums.append(uid)
            cfg.update({f'sum_{field}_{uid}': old[field] for field in _SUM_FIELDS if field in old})
            notes.append(f"Reaction-time block {position} (Sum) moved to the Sums tab.")
            continue
        counts.append(uid)
        # Exclude error trials becomes the same condition in the trial filter,
        # using the accuracy name paired with the RT column whether or not that
        # column exists yet: it may be created in Preprocessing, and a missing
        # column then stops the block instead of silently counting all trials.
        text = old.get('filt_txt') or ''
        corr = paired_corr_name(dv)
        dropped = []
        if old.get('excl_err'):
            if corr:
                text = combine_filters(error_trial_filter(corr), text.strip().replace('\n', ' '))
            else:
                dropped.append("Exclude error trials (the column isn't an RT column)")
        if old.get('out_en'):
            dropped.append("outlier rejection")
        cfg.update({f'count_{field}_{uid}': old[field] for field in ('grp', 'inc_col', 'dv', 'suf')
                    if field in old})
        cfg[f'count_filt_txt_{uid}'] = text
        note = f"Reaction-time block {position} (Count) moved to the Counts tab."
        if dropped:
            note += (f" The Counts tab has no {' or '.join(dropped)}, so it was left out; "
                     "the counts may differ from earlier results.")
        notes.append(note)
    # Every tab gets at least one (empty) block, as in a new session.
    cfg['rt_blocks'] = cfg['rt_blocks'] or [str(uuid.uuid4())]
    cfg['sum_blocks'] = sums or [str(uuid.uuid4())]
    cfg['count_blocks'] = counts or [str(uuid.uuid4())]
    return cfg, notes


def validate_and_load_config(cfg, available_cols):
    """
    Validates config against available columns.
    Returns:
    - cleaned_cfg: A dict safe to load (invalid keys removed).
    - missing_cols: A list of columns that were missing.
    """
    check_config_lists(cfg)  # stlite: reject invalid lists before column lookups
    cleaned_cfg = cfg.copy()
    missing = set()
    available_set = set(available_cols)

    # Columns created by the config's own New Column blocks count as available:
    # the preprocessing pipeline recreates them before any consumer (later
    # blocks, grouping, DV selectors) runs. Validating against the raw columns
    # alone would strip every reference to a derived column (e.g. grouping by
    # prev_task from a Shift block) and mislabel it as missing. Block order
    # is not checked here — a reference that the pipeline cannot satisfy at
    # runtime is skipped with a warning there.
    for uid in cfg.get('trans_blocks', []):
        derived = output_column_name(cfg.get(f"tr_type_{uid}"), cfg.get(f"tr_name_{uid}"))
        if derived:
            available_set.add(derived)

    # Derive valid loop names (clean versions) from the current dataset
    # This matches the sidebar logic: removing .thisN or _thisN
    loop_candidates = [c for c in available_cols if 'thisN' in c]
    valid_loop_names = {c.replace('_thisN', '').replace('.thisN', '') for c in loop_candidates}
    
    # Heuristic: Identify keys that likely hold column names based on naming convention
    keys_to_remove = []
    
    # 1. Global Participant Column
    if 'glob_part_col' in cleaned_cfg:
        v = cleaned_cfg['glob_part_col']
        if v != "(None)" and v not in available_set:
            missing.add(v)
            keys_to_remove.append('glob_part_col')

    # 2. Check Dynamic Keys (Single Strings)
    for k, v in cleaned_cfg.items():
        # Only check string values that are not empty or "(None)"
        if isinstance(v, str) and v and v != "(None)":
            # Check if this key corresponds to a column selector
            is_col_selector = False
            
            # Common patterns in our key naming
            if any(p in k for p in ['_dv_', '_cola_', '_col_']) and not k.startswith('tr_name'):
                is_col_selector = True
            # List-valued keys (glob_keep_cols, rt_grp_/err_grp_,
            # tr_miss_cols_) are validated in step 3 instead.

            if is_col_selector:
                if v not in available_set:
                    missing.add(v)
                    # A Counts block keeps its missing column so the block
                    # waits for it; removing it would fall back to counting
                    # all trials. Other selectors become empty (incomplete).
                    if not k.startswith('count_dv_'):
                        keys_to_remove.append(k)

    # 3. Handle Lists (Multiselects)
    # We need to filter the lists inside the config, not remove the whole key
    list_keys = [k for k in cleaned_cfg.keys() if k.startswith('glob_') or '_grp_' in k or k.startswith('tr_miss_cols_')]
    for k in list_keys:
        val = cleaned_cfg[k]
        if isinstance(val, list):
            # SPECIAL HANDLING FOR LOOPS
            # Config stores "clean" names (e.g., "trials"), so we validate against clean names
            if k == 'glob_loops':
                valid_items = [x for x in val if x in valid_loop_names]
            else:
                # Standard check: config value must match raw column name exactly
                valid_items = [x for x in val if x in available_set or x == "(None)"]
            
            if len(valid_items) < len(val):
                dropped = set(val) - set(valid_items)
                missing.update(dropped)
                cleaned_cfg[k] = valid_items

    # 4. Validate transformation Column B (only for binary ops; unary ops have no Column B)
    _unary_ops_v = {
        "Log (Natural: ln A)", "Log (Base 10: log10 A)",
        "Square Root (sqrt A)", "Inverse (1 / A)", "Absolute Value (|A|)"
    }
    for uid in cleaned_cfg.get('trans_blocks', []):
        b_key = f"tr_b_{uid}"
        op_key = f"tr_op_{uid}"
        if b_key in cleaned_cfg and op_key in cleaned_cfg:
            op = cleaned_cfg[op_key]
            val = cleaned_cfg[b_key]
            if isinstance(val, str) and val and op not in _unary_ops_v:
                if val not in available_set:
                    missing.add(val)
                    keys_to_remove.append(b_key)

    # Remove the invalid single-value keys
    for k in keys_to_remove:
        del cleaned_cfg[k]

    return cleaned_cfg, list(missing)

def apply_config(cfg):
    # stlite: direct kept-settings restoration uses the same pure checks.
    # Finish every check before the first session-state write.
    check_config_lists(cfg)

    # Restore Structures First
    for structure in BLOCK_LISTS:
        if structure in cfg:
            st.session_state[structure] = cfg[structure]
    # Older Recode configurations used Text even if the same block was later
    # switched to Number in this session.
    for uid in st.session_state.get('trans_blocks', []):
        output_key = f'tr_cond_output_type_{uid}'
        if cfg.get(f'tr_type_{uid}') == 'New Column — Recode Values' and output_key not in cfg:
            st.session_state.pop(output_key, None)
    
    # Restore values: only the settings Francis saves (see CONFIG_BLOCK_FIELDS),
    # so a file cannot write button state or unknown widget keys.
    for k in config_keys(cfg):
        st.session_state[k] = cfg[k]

# stlite: a dataset change is a single state transition, rather than letting
# individual widgets drop incompatible values independently during rendering.
def reset_analysis_settings():
    for key in list(st.session_state):
        if (key.startswith(('glob_', 'tr_', 'rt_', 'err_', 'sum_', 'count_', 'config_uploader', '_diag_'))
                or key == 'trans_blocks'):
            st.session_state.pop(key, None)
    for key in BLOCK_LISTS:
        st.session_state[key] = [str(uuid.uuid4())]
    # A new widget key also clears the browser-side configuration-file selection.
    st.session_state._config_uploader_epoch = st.session_state.get('_config_uploader_epoch', 0) + 1


def settings_signature(config):
    """Compare actual choices independently of generated block/rule UUIDs."""
    identifiers = {}
    structures = BLOCK_LISTS
    for structure in structures:
        for index, uid in enumerate(config.get(structure, [])):
            identifiers[uid] = f'{structure}:{index}'
    for block in config.get('trans_blocks', []):
        for index, uid in enumerate(config.get(f'tr_cond_rules_{block}', [])):
            identifiers[uid] = f'{identifiers[block]}:rule:{index}'
    normalized = {}
    for key, value in config.items():
        normalized_key = key
        for uid, replacement in identifiers.items():
            if key.endswith('_' + uid):
                normalized_key = key[:-len(uid)] + replacement
                break
        if key in structures or key.startswith('tr_cond_rules_'):
            value = [identifiers.get(uid, uid) for uid in value]
        normalized[normalized_key] = value
    return json.dumps(normalized, sort_keys=True, default=str)


def remember_settings_baseline():
    # Capture after all first-render widget defaults have been initialised.
    # A kept setup retains the original baseline, so it is not mistaken for
    # an untouched setup on the following replacement.
    if st.session_state.get('_df_raw') is not None and '_settings_baseline' not in st.session_state:
        st.session_state._settings_baseline = settings_signature(get_config_dict())


def snapshot_dataset_settings():
    pending = st.session_state.get('_pending_dataset_change')
    if pending is not None:
        return copy.deepcopy(pending)
    # stlite: uploader reruns can interrupt a read without using Cancel. The
    # old frame and widget settings have already been released at that point.
    current = st.session_state.get('_current_upload_transition')
    if current is not None:
        return copy.deepcopy(current)
    frame = st.session_state.get('_df_raw')
    config = copy.deepcopy(get_config_dict()) if frame is not None else None
    baseline = st.session_state.get('_settings_baseline')
    return dict(replaced=st.session_state.get('_last_parsed_sig') is not None,
                settings=config, columns=sorted(frame.columns) if frame is not None else None,
                baseline=baseline,
                changed=config is not None and (baseline is None or settings_signature(config) != baseline))


def prepare_dataset_change(upload_sig):
    """Ask only for a replacement of a setup that the user has configured.

    Nothing is reset or parsed here. The plain configuration copy survives
    Streamlit cleaning up widgets that are hidden while awaiting a choice.
    """
    request = st.session_state.get('_replacement_request')
    if request is None:
        transition = snapshot_dataset_settings()
        request = dict(signature=upload_sig, transition=transition,
                       choice=None if transition['changed'] else 'reset')
        st.session_state._replacement_request = request
    elif request['signature'] != upload_sig:
        request['signature'] = upload_sig
        request['choice'] = None if request['transition']['changed'] else 'reset'
    return request


def choose_dataset_change(choice):
    if choice not in ('reset', 'keep'):
        raise ValueError('Unknown replacement choice')
    request = st.session_state.get('_replacement_request')
    if request is not None:
        request['choice'] = choice


def stage_removed_dataset():
    request = st.session_state.pop('_replacement_request', None)
    transition = request['transition'] if request is not None else snapshot_dataset_settings()
    # Removing a file frees its data, but preserves the small setup until the
    # replacement is selected and the user has had the opportunity to decide.
    release_dataset()
    st.session_state._pending_dataset_change = transition


def begin_dataset_change(transition=None, keep=False):
    """Apply a resolved choice before replacement controls are rendered."""
    transition = copy.deepcopy(transition if transition is not None else snapshot_dataset_settings())
    if not keep:
        transition.update(settings=None, columns=None, baseline=None, changed=False)
    st.session_state.pop('_replacement_request', None)
    st.session_state.pop('_pending_dataset_change', None)
    release_dataset()
    reset_analysis_settings()
    st.session_state.pop('_settings_baseline', None)
    st.session_state._current_upload_transition = transition
    return transition


def finish_dataset_change(transition, frame):
    """Restore an explicitly kept, compatible setup; never auto-apply a JSON file."""
    st.session_state.pop('_current_upload_transition', None)
    if frame is None:
        if transition['settings'] is not None:
            st.session_state._pending_dataset_change = transition
        return None
    if transition['settings'] is not None:
        if sorted(frame.columns) == transition['columns']:
            apply_config(transition['settings'])
            st.session_state._settings_baseline = transition['baseline']
            return "New data loaded. Your analysis settings were kept; previous results and the configuration-file selection were cleared."
        return "New data loaded with a different column layout. Analysis settings were reset; load a configuration for this dataset if needed."
    if transition['replaced']:
        return "New data loaded. All analysis settings were reset for a fresh analysis."
    return None


# stlite: one cached processed frame, including grouping-dependent counts,
# formula errors and replayable warnings. No pickled cache or historic frames.
def preprocessing_key(source_token, loop_columns, actual_group_col, name_col):
    ignored = ('tr_up_', 'tr_dn_', 'tr_del_', 'tr_cond_add_', 'tr_cond_rm_')
    state = {k: v for k, v in st.session_state.items()
             if k.startswith('tr_') and not k.startswith(ignored)}
    blocks = st.session_state.trans_blocks
    selected_participant_col = (st.session_state.get('glob_part_col')
                                if any(state.get(f'tr_type_{block}') in _NEW_COLUMN_TYPES
                                       for block in blocks) else None)
    return json.dumps([source_token, actual_group_col, name_col, loop_columns,
                       st.session_state.get('glob_use_min_rows', False),
                       st.session_state.get('glob_min_row_count', 100),
                       selected_participant_col, blocks, state], sort_keys=True, default=str)


def _derived_preprocessing_key(key):
    return key.startswith(('_pp_', '_formula_err_'))


_PIPELINE_STATE_KEYS = ('_pipeline_cache', '_diag_pipeline_hit')


def preprocessed_with_extremes(main, df_row_filtered, loop_cols_to_filter, actual_group_col,
                               name_col, source_token, raw_frame):
    """The preprocessed data as if the Extreme Value Rejection blocks weren't
    there (for Proportions blocks that include extreme trials): every other
    step is the same. Prepared once per preprocessing result and kept in its
    cache entry (main); the main run's state is left as it was."""
    entry = main.get('with_extremes')
    if entry is None:
        saved = {k: v for k, v in st.session_state.items()
                 if _derived_preprocessing_key(k) or k in _PIPELINE_STATE_KEYS}
        try:
            st.session_state.pop('_pipeline_cache', None)
            run = preprocess_cached(df_row_filtered, loop_cols_to_filter, actual_group_col, name_col,
                                    source_token, raw_frame=raw_frame, keep_extremes=True)
        finally:
            for key in list(st.session_state):
                if _derived_preprocessing_key(key) or key in _PIPELINE_STATE_KEYS:
                    st.session_state.pop(key, None)
            st.session_state.update(saved)
        entry = main['with_extremes'] = {'frame': run['frame']}
    return entry


def source_groups(frame, name_col, actual_group_col):
    groups = {'files': set(frame[name_col].unique().tolist())}
    if actual_group_col != name_col:
        groups['participant IDs'] = set(frame[actual_group_col].dropna().unique().tolist())
    return groups


def exclusion_messages(stage, excluded, *, limit=None):
    for kind, labels in excluded.items():
        if labels:
            names = ', '.join(repr(label) for label in labels[:limit])
            if limit is not None and len(labels) > limit:
                names += f' and {len(labels) - limit:,} more'
            label_type = kind.removesuffix('s') if len(labels) == 1 else kind
            yield f"{stage} left no trials for {len(labels):,} {label_type} ({names})."


def preprocess_cached(df_row_filtered, loop_cols_to_filter, actual_group_col,
                      name_col, source_token, *, raw_frame=None, keep_extremes=False):
    """The preprocessed data (cached). keep_extremes: as if the Extreme Value
    Rejection blocks weren't there (see preprocessed_with_extremes)."""
    signature = preprocessing_key(source_token, loop_cols_to_filter, actual_group_col, name_col)
    if keep_extremes:
        signature += '|keep-extremes'

    cached = st.session_state.get('_pipeline_cache')
    if cached is not None and cached['signature'] == signature:
        for key in list(st.session_state):
            if _derived_preprocessing_key(key):
                st.session_state.pop(key, None)
        st.session_state.update(cached['state'])
        st.session_state._diag_pipeline_hit = True
        return cached
    st.session_state.pop('_pipeline_cache', None)
    for key in list(st.session_state):
        if _derived_preprocessing_key(key):
            st.session_state.pop(key, None)
    messages = []
    _unary_ops = ["Log (Natural: ln A)", "Log (Base 10: log10 A)", "Square Root (sqrt A)", "Inverse (1 / A)", "Absolute Value (|A|)"]
    # 1. Start from sidebar-filtered base (min-rows already applied)
    current_df = df_row_filtered.copy(deep=False)  # stlite
    if raw_frame is None:
        raw_frame = df_row_filtered
    loaded_groups = source_groups(raw_frame, name_col, actual_group_col)
    minimum_groups = (loaded_groups if len(df_row_filtered) == len(raw_frame)
                      else source_groups(df_row_filtered, name_col, actual_group_col))

    # 2. Apply loop filter first (sidebar Step 2.2)
    if loop_cols_to_filter:
        mask = current_df[loop_cols_to_filter].notna().any(axis=1)
        current_df = current_df[mask]

    loop_rows = len(current_df)
    loop_groups = (minimum_groups if loop_rows == len(df_row_filtered)
                   else source_groups(current_df, name_col, actual_group_col))

    # 3. Capture per-participant totals BEFORE preprocessing blocks run
    st.session_state._pp_total_counts = (
        current_df.groupby(actual_group_col).size().to_dict() if not current_df.empty else {}
    )

    # 4. Run preprocessing blocks in user-defined order
    pp_missing_removed = {}   # {sub_id: rows removed by missing-data blocks}
    pp_extreme_removed = {}   # {sub_id: rows removed by extreme-value blocks}
    preprocessing_report = []  # All blocks in order (for settings report)
    unavailable_inputs = {}
    protected_outputs = {}
    arithmetic_errors = {}
    recode_errors = {}
    formula_infinities = {}
    shift_missing_ids = {}
    participant_col = st.session_state.get('glob_part_col')
    if participant_col in (name_col, '(None)') or participant_col not in df_row_filtered.columns:
        participant_col = None
    protected_columns = {name_col, actual_group_col, participant_col}

    for b_id in st.session_state.trans_blocks:
        block_type = st.session_state.get(f"tr_type_{b_id}")  # None if not yet chosen
        new_col = output_column_name(block_type, st.session_state.get(f'tr_name_{b_id}'))
        if new_col and new_col in protected_columns:
            protected_outputs[b_id] = new_col
            continue
        input_columns = current_df.columns
        selected = ()

        if block_type == "New Column — Shift Values":
            col_a_key = f"tr_cola_{b_id}"
            amt_key   = f"tr_shift_amt_{b_id}"
            col_a   = st.session_state.get(col_a_key, "")
            if new_col:
                selected = (col_a,)
            try: shift_val = int(st.session_state.get(amt_key, 1))
            except: shift_val = 1
            if new_col and col_a and col_a in current_df.columns:
                # Use original labels, aligned by trial index even after row removal.
                # An earlier transformation may have overwritten those columns.
                groupers = [df_row_filtered[name_col]]
                shift_participant_col = participant_col if shift_val else None
                missing_ids = 0
                if shift_participant_col is not None:
                    ids = df_row_filtered[shift_participant_col].reindex(current_df.index)
                    groupers.append(ids)
                    missing_ids = int(ids.isna().sum())
                try:
                    current_df[new_col] = current_df[col_a].groupby(groupers, sort=False).shift(shift_val)
                except Exception as e:
                    messages.append(f"⚠️ Shift block '{new_col}' failed and was skipped: {e}")
                else:
                    preprocessing_report.append({
                        "type": "New Column — Shift Values", "new_col_name": new_col,
                        "col_a": col_a, "shift_amt": shift_val,
                        "participant_column": shift_participant_col, "missing_participant_ids": missing_ids,
                    })
                    if missing_ids:
                        shift_missing_ids[b_id] = missing_ids

        elif block_type == "New Column — Arithmetic" and new_col:
            operation = st.session_state.get(f"tr_op_{b_id}", "Concatenate (A_B)")
            unary = operation in _unary_ops
            col_a = st.session_state.get(f"tr_cola_{b_id}", "")
            col_b = None if unary else st.session_state.get(f"tr_b_{b_id}")
            if missing := missing_selected_columns((col_a, col_b), input_columns):
                unavailable_inputs[b_id] = missing
                continue
            if not col_a or (not unary and not col_b):
                arithmetic_errors[b_id] = "Select all required input columns."
                continue
            try:
                current_df[new_col] = arithmetic_column(current_df, operation, col_a, col_b)
            except Exception as error:
                arithmetic_errors[b_id] = str(error) or type(error).__name__
            else:
                preprocessing_report.append({
                    "type": block_type, "new_col_name": new_col, "operation": operation,
                    "col_a": col_a, "col_b": col_b,
                })

        elif block_type == "New Column — Recode Values":
            rule_ids = st.session_state.get(f"tr_cond_rules_{b_id}", [])
            default  = st.session_state.get(f"tr_cond_default_{b_id}", "")
            rules = [
                (st.session_state.get(f"tr_cond_cond_{rid}", "").strip(),
                 st.session_state.get(f"tr_cond_val_{rid}", ""))
                for rid in rule_ids
                if st.session_state.get(f"tr_cond_cond_{rid}", "").strip()
            ]
            if new_col and rules:
                cfg = {
                    "type": "New Column — Recode Values",
                    "new_col_name": new_col,
                    "rules": rules,
                    "default": default,
                    "output_type": st.session_state.get(f"tr_cond_output_type_{b_id}", 'Text'),
                }
                try:
                    current_df = apply_conditional_column(current_df, cfg, warn=messages.append)
                except RecodeRuleError as error:
                    recode_errors[b_id] = ("rule", str(error))
                except ValueError as error:
                    recode_errors[b_id] = ("number", str(error))
                else:
                    # Fixed Number outputs are finite, so any infinity came from
                    # a calculation, on the rows its rule assigned.
                    if cfg['output_type'] == 'Number' and (counts := infinity_counts(current_df[new_col])):
                        cfg['infinity_counts'] = formula_infinities[b_id] = counts
                    preprocessing_report.append(cfg)

        elif block_type == "New Column — Custom Formula":
            formula_key = f"tr_formula_{b_id}"
            err_key     = f"_formula_err_{b_id}"
            formula = st.session_state.get(formula_key, "").strip()
            if new_col and formula:
                cfg = {
                    "type": "New Column — Custom Formula",
                    "new_col_name": new_col,
                    "formula": formula,
                }
                try:
                    current_df[new_col] = custom_formula_values(current_df, formula)
                except Exception as e:
                    st.session_state[err_key] = str(e) or type(e).__name__
                else:
                    st.session_state[err_key] = None
                    if counts := infinity_counts(current_df[new_col]):
                        cfg['infinity_counts'] = formula_infinities[b_id] = counts
                    preprocessing_report.append(cfg)
            else:
                st.session_state.pop(f"_formula_err_{b_id}", None)

        elif block_type == "Missing Data Removal":
            cols        = st.session_state.get(f"tr_miss_cols_{b_id}", [])
            remove_nan  = st.session_state.get(f"tr_miss_nan_{b_id}", True)
            remove_zero = st.session_state.get(f"tr_miss_zero_{b_id}", False)
            use_other   = st.session_state.get(f"tr_miss_other_cb_{b_id}", False)
            other_text  = st.session_state.get(f"tr_miss_other_{b_id}", "") if use_other else ""

            # Parse comma-separated "other" values into Python scalars
            other_vals = []
            for part in other_text.split(','):
                part = part.strip()
                if not part:
                    continue
                try:
                    try:    other_vals.append(int(part))
                    except ValueError: other_vals.append(float(part))
                except ValueError:
                    other_vals.append(part)  # keep as string; matched exactly

            active = remove_nan or remove_zero or bool(other_vals)
            selected = cols if active else ()
            if selected and not missing_selected_columns(selected, input_columns):
                n_before = current_df.groupby(actual_group_col).size()
                mask = pd.Series([True] * len(current_df), index=current_df.index)
                for col in cols:
                    col_mask = pd.Series([True] * len(current_df), index=current_df.index)
                    numeric  = pd.to_numeric(current_df[col], errors='coerce')
                    if remove_nan:
                        col_mask = col_mask & current_df[col].notna()
                    if remove_zero:
                        col_mask = col_mask & (numeric != 0)
                    for val in other_vals:
                        if isinstance(val, (int, float)):
                            col_mask = col_mask & ~(numeric == val)
                        else:
                            col_mask = col_mask & (current_df[col].astype(str).str.strip() != str(val))
                    mask = mask & col_mask
                current_df = current_df[mask]
                n_after = current_df.groupby(actual_group_col).size()
                # sub(fill_value=0) so a participant whose every row was removed (and is
                # therefore absent from n_after) counts as fully removed instead of
                # becoming NaN. Plain (n_before - n_after) aligns the missing label to
                # NaN, and the later int(cnt) then raises ValueError, crashing the whole
                # top-level pipeline run (the tabs never render, so the offending block
                # can't even be edited). reindex(fill_value=) does NOT fix this: the
                # label already exists with a NaN value, so fill_value never applies.
                removed = n_before.sub(n_after, fill_value=0).astype(int)
                for sid, cnt in removed.items():
                    pp_missing_removed[sid] = pp_missing_removed.get(sid, 0) + int(cnt)
                st.session_state[f"_pp_count_{b_id}"] = (int(n_before.sum()), int(n_after.sum()))
                criteria = (["NaN"] if remove_nan else []) + (["0"] if remove_zero else []) + \
                           ([f"other: {', '.join(str(v) for v in other_vals)}"] if other_vals else [])
                preprocessing_report.append({"type": "Missing Data Removal", "cols": cols, "criteria": criteria})
            else:
                st.session_state.pop(f"_pp_count_{b_id}", None)

        elif block_type == "Extreme Value Rejection" and not keep_extremes:
            col   = st.session_state.get(f"tr_ext_col_{b_id}", "")
            selected = (col,)
            min_v = st.session_state.get(f"tr_ext_min_{b_id}", 0.15)
            max_v = st.session_state.get(f"tr_ext_max_{b_id}", 4.0)
            if col and col in current_df.columns:
                n_before = current_df.groupby(actual_group_col).size()
                v = pd.to_numeric(current_df[col], errors='coerce')
                mask = (v.isna()) | ((v >= min_v) & (v <= max_v))
                current_df = current_df[mask]
                n_after = current_df.groupby(actual_group_col).size()
                # See Missing Data Removal above: sub(fill_value=0) avoids the int(NaN)
                # crash when a participant's every row falls outside the kept range.
                removed = n_before.sub(n_after, fill_value=0).astype(int)
                for sid, cnt in removed.items():
                    pp_extreme_removed[sid] = pp_extreme_removed.get(sid, 0) + int(cnt)
                st.session_state[f"_pp_count_{b_id}"] = (int(n_before.sum()), int(n_after.sum()))
                preprocessing_report.append({"type": "Extreme Value Rejection", "col": col, "min_v": min_v, "max_v": max_v})
            else:
                st.session_state.pop(f"_pp_count_{b_id}", None)

        missing = missing_selected_columns(selected, input_columns)
        if missing:
            unavailable_inputs[b_id] = missing

    st.session_state._pp_missing_removed = pp_missing_removed
    st.session_state._pp_extreme_removed = pp_extreme_removed

    # 5. Update column list so new columns appear in dropdowns
    all_cols = sorted(list(current_df.columns))
    rt_candidates = [c for c in all_cols if c.endswith('_rt') or c.endswith('.rt')]
    corr_candidates = [c for c in all_cols if c.endswith('.corr') or c.endswith('_corr')]

    df_main_process = current_df

    remaining_groups = loop_groups
    if len(current_df) < loop_rows:
        # Row indices still identify the source trials. Read their original
        # labels in case a transformation overwrote a grouping column.
        group_cols = list(dict.fromkeys([name_col, actual_group_col]))
        remaining_groups = source_groups(df_row_filtered.loc[current_df.index, group_cols],
                                         name_col, actual_group_col)
    stages = [('Minimum row filter', loaded_groups, minimum_groups),
              ('Main loop filter', minimum_groups, loop_groups),
              ('Preprocessing blocks', loop_groups, remaining_groups)]
    retention = {
        'loaded': {kind: len(labels) for kind, labels in loaded_groups.items()},
        'remaining': {kind: len(labels) for kind, labels in remaining_groups.items()},
        'excluded': {stage: {kind: sorted(labels - after[kind], key=repr)
                             for kind, labels in before.items()}
                     for stage, before, after in stages},
    }
    cached = dict(signature=signature, frame=df_main_process, report=preprocessing_report,
                  loop_rows=loop_rows, warnings=messages, unavailable_inputs=unavailable_inputs,
                  protected_outputs=protected_outputs,
                  retention=retention, shift_missing_ids=shift_missing_ids,
                  arithmetic_errors=arithmetic_errors, recode_errors=recode_errors,
                  formula_infinities=formula_infinities,
                  state={k: v for k, v in st.session_state.items() if _derived_preprocessing_key(k)})
    st.session_state._pipeline_cache = cached
    st.session_state._diag_pipeline_hit = False
    return cached


# ==========================================
# 4. SIDEBAR CONFIGURATION
# ==========================================
st.set_page_config(layout="wide", page_title="Francis")

st.markdown(
    """
    <style>
        /* Only apply minimum width when the sidebar is OPEN */
        [data-testid="stSidebar"][aria-expanded="true"] {
            min-width: 400px;
        }
        /* A block's action buttons (✕, and ▲ ▼ in Preprocessing; see
           block_actions) sit at the right end of its header bar. Streamlit
           gives a keyed container the class st-key-<key>; if that ever
           changes, the buttons are simply the block's first row. */
        [data-testid="stExpander"] details { position: relative; }
        [data-testid="stExpander"] [class*="st-key-fg_actions_"] {
            position: absolute; top: 0.2rem; right: 0.5rem; z-index: 3; width: auto !important;
        }
        [class*="st-key-fg_actions_"] button { min-height: 1.85rem; min-width: 2.1rem; padding: 0 0.45rem; }
        /* On the red header bar, Streamlit's see-through hover and disabled
           styles blend into the bar: keep these buttons solid white, with a
           red symbol on hover and a dimmed one when disabled. */
        [class*="st-key-fg_actions_"] button,
        [class*="st-key-fg_actions_"] button p {
            background-color: #ffffff !important; color: #31333f !important;
        }
        [class*="st-key-fg_actions_"] button { border: 1px solid rgba(255, 255, 255, 0.9) !important; }
        [class*="st-key-fg_actions_"] button:hover:not(:disabled),
        [class*="st-key-fg_actions_"] button:hover:not(:disabled) p,
        [class*="st-key-fg_actions_"] button:focus-visible,
        [class*="st-key-fg_actions_"] button:focus-visible p { color: #d93636 !important; }
        [class*="st-key-fg_actions_"] button:hover:not(:disabled),
        [class*="st-key-fg_actions_"] button:focus-visible {
            box-shadow: 0 0 0 2px rgba(255, 255, 255, 0.75);
        }
        [class*="st-key-fg_actions_"] button:disabled,
        [class*="st-key-fg_actions_"] button:disabled p {
            background-color: #f6dede !important; color: rgba(49, 51, 63, 0.35) !important;
        }
        /* The popover's dropdown arrow, beside ✕, and the space Streamlit
           keeps for it (which would push ✕ off centre). */
        [class*="st-key-fg_actions_"] [data-testid="stPopoverButton"] div[aria-hidden="true"] { display: none; }
        [class*="st-key-fg_actions_"] [data-testid="stPopoverButton"] > div { margin: 0 !important; }
        /* Preprocessing and analysis blocks (expanders holding the block
           actions): a red header bar and frame, so each block stands out. */
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) { margin-bottom: 1.25rem; }
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) > details {
            border: 1px solid rgba(255, 75, 75, 0.55);
        }
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) > details > summary {
            background: rgba(255, 75, 75, 0.85);
        }
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) > details > summary,
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) > details > summary:hover,
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) > details > summary p,
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) > details > summary span { color: #fff; }
        [data-testid="stExpander"]:has([class*="st-key-fg_actions_"]) > details > summary p {
            font-weight: 700; font-size: 1rem;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

# stlite: track_visit() call removed (see the top of the file).

def _render_about(build):
    # Each build links to its own tag on GitHub, which is pushed before the
    # build is published (release_tools/copy_to_github.py).
    repository = "https://github.com/jderrfuss/francis"
    if build and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", build):
        source = (f"[The source code of this version (build {build})]({repository}/tree/{build}) "
                  "is on GitHub, together with instructions for running Francis on your own computer.")
    else:
        source = (f"[The source code]({repository}) is on GitHub, together with instructions "
                  "for running Francis on your own computer.")
    st.markdown("""
    <div style="max-width:750px;">
    
    Francis is a web app for preprocessing and collating PsychoPy CSV output files into a single, analysis-ready spreadsheet. If you have used pivot tables in Excel to aggregate your data by condition, Francis does the same — but with a full preprocessing pipeline built in: missing data removal, extreme value rejection, outlier exclusion, and flexible accuracy calculations — all without writing a line of code.
                
    Only need to collate data without further preprocessing? Try [Paco](https://paco.streamy.psychology.nottingham.ac.uk/).

    #### How to Cite
    
    If you use this app for your research or coursework, please cite it as follows:

    Derrfuss, J. (2026). *Francis: Advanced data preprocessing and collation* [Computer software]. https://francis.streamy.psychology.nottingham.ac.uk/

    #### Contact & Feedback

    Found a bug? Have a suggestion? [Email Jan](mailto:jan.derrfuss@nottingham.ac.uk)

    #### Source Code

    Francis is free software (AGPL-3.0).

    </div>
    """, unsafe_allow_html=True)
    st.markdown(source)

def _inject_sticky_tabs():
    """
    JS polyfill: sticky tab bar + per-tab scroll-position memory.

    Sticky bar: position:fixed with a ghost placeholder, driven by scroll
    events on section.stMain.  A ResizeObserver on scrollEl recalculates the
    bar's position whenever the sidebar opens/closes (which resizes stMain).

    Scroll memory:
    - Positions are stored in w._fgScrollMem (a plain object on window.parent)
      so they survive iframe reloads caused by the rerun counter.
    - The PRIMARY save+restore happens in the pointerdown handler on document.body,  (stlite: was mousedown)
      which fires before every tab click regardless of Python reruns.
    - savePos() (on scroll) keeps positions current while the user scrolls.
    - applyRestore() sets scrollTop and retries for up to 3 s to counteract
      React silently clamping scrollTop to 0 when DOM height collapses.
    - A generation counter cancels stale retry loops when a new click arrives.
    """
    if '_sticky_rc' not in st.session_state:
        st.session_state._sticky_rc = 0
    st.session_state._sticky_rc += 1
    _rc = st.session_state._sticky_rc
    components.html(f"""<script>
/* rc={_rc} */
(function () {{
    var d = window.parent.document;
    var w = window.parent;

    // ── Scroll over number fields ───────────────────────────────────────
    // Streamlit's number inputs cancel wheel events so that scrolling can't
    // change their value, which also stops the page from scrolling while the
    // pointer is over one. Scroll the nearest scrollable area here instead,
    // only for wheel events already cancelled over a number input (so this
    // does nothing if Streamlit stops cancelling them), never for pinch-zoom.
    if (w._fgNumberWheel) w.removeEventListener('wheel', w._fgNumberWheel);
    w._fgNumberWheel = function (e) {{
        var t = e.target;
        if (!e.defaultPrevented || e.ctrlKey || !t || t.tagName !== 'INPUT' || t.type !== 'number') return;
        var el = t.parentElement;
        while (el && el !== d.body && el !== d.documentElement) {{
            var oy = w.getComputedStyle(el).overflowY;
            if ((oy === 'auto' || oy === 'scroll') && el.scrollHeight > el.clientHeight) break;
            el = el.parentElement;
        }}
        if (!el || el === d.body || el === d.documentElement) el = d.scrollingElement || d.documentElement;
        var unit = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? el.clientHeight : 1);
        el.scrollBy(e.deltaX * unit, e.deltaY * unit);
    }};
    w.addEventListener('wheel', w._fgNumberWheel);
    // stlite: Streamlit 1.62 (bundled with stlite) draws tabs with React Aria
    // instead of BaseWeb, so the data-baseweb attributes are gone. Match both:
    // role="tablist"/"tab" is what React Aria sets.
    var SEL_BAR = '[data-baseweb="tab-list"], [role="tablist"]';
    var SEL_TAB = '[data-baseweb="tab"], [role="tab"]';
    var SEL_ACTIVE = '[data-baseweb="tab"][aria-selected="true"], [role="tab"][aria-selected="true"]';

    // ── Clean up from previous Streamlit re-render ──────────────────────
    if (w._fgListener && w._fgScrollEl)
        w._fgScrollEl.removeEventListener('scroll', w._fgListener);
    if (w._fgScrollSaver && w._fgScrollEl)
        w._fgScrollEl.removeEventListener('scroll', w._fgScrollSaver);
    if (w._fgMouseSaver)
        d.body.removeEventListener('pointerdown', w._fgMouseSaver, true);  // stlite: was mousedown
    if (w._fgKeySaver)
        d.body.removeEventListener('keydown', w._fgKeySaver, true);
    if (w._fgKeyNavTimer) w.clearTimeout(w._fgKeyNavTimer);
    w._fgKeyNav = false;
    if (w._fgResizeObserver)
        w._fgResizeObserver.disconnect();
    if (w._fgThemeObserver)
        w._fgThemeObserver.disconnect();
    if (w._fgSchemeQuery && w._fgSchemeListener)
        w._fgSchemeQuery.removeEventListener('change', w._fgSchemeListener);
    if (w._fgTabTrackInterval)
        clearInterval(w._fgTabTrackInterval);
    // Do NOT disconnect _fgTabResetObserver here — keeping it alive across
    // iframe reloads means it can catch React's aria-selected reset the instant
    // it happens, before the new IIFE has had a chance to set up its own observer.
    // The handler it calls (_fgTabResetHandler) is updated below with fresh closures.
    if (w._fgGhost && w._fgGhost.parentNode)
        w._fgGhost.parentNode.removeChild(w._fgGhost);
    if (w._fgShield && w._fgShield.parentNode)
        w._fgShield.parentNode.removeChild(w._fgShield);
    ['_fgEdgeLeft', '_fgEdgeRight'].forEach(function (name) {{
        if (w[name] && w[name].parentNode) w[name].parentNode.removeChild(w[name]);
        w[name] = null;
    }});
    if (w._fgBarScrollEl && w._fgBarScrollListener)
        w._fgBarScrollEl.removeEventListener('scroll', w._fgBarScrollListener);
    w._fgBarScrollEl = null;
    if (w._fgBarObserver) w._fgBarObserver.disconnect();
    if (w._fgWindowResize) w.removeEventListener('resize', w._fgWindowResize);
    var prevBar = d.querySelector(SEL_BAR);
    if (prevBar) prevBar.removeAttribute('style');

    // ── Scroll container ─────────────────────────────────────────────────
    var scrollEl = d.querySelector('section.stMain') ||
                   d.querySelector('[data-testid="stMain"]');
    if (!scrollEl) return;
    w._fgScrollEl = scrollEl;

    // ── Tab-reset detector ────────────────────────────────────────────────
    // Fires the instant React changes aria-selected (e.g. when new widgets
    // appear in a tab panel and Streamlit resets the active tab to index 0).
    // Re-clicks the user's tab immediately so the flash is imperceptible.
    //
    // The observer is created ONCE and never disconnected across iframe reloads
    // (see cleanup comment above).  The actual handler logic lives in
    // w._fgTabResetHandler so each reload can update the closure (myGen,
    // applyRestore, etc.) without recreating the observer.
    w._fgTabResetHandler = function() {{
        // A tab change right after a navigation key in the tab bar is the
        // user's own choice (left/right arrows, Home/End, Enter, Space): accept it and
        // restore that tab's scroll position, instead of switching back.
        if (w._fgKeyNav) {{
            var navKey = activeTabKey();
            if (navKey && navKey !== w._fgCurrentTab) {{
                w._fgCurrentTab = navKey;
                w._fgPendingKey = navKey;
                w._fgRestoreGen += 1;
                applyRestore((w._fgScrollMem[navKey] != null) ? w._fgScrollMem[navKey] : 0, w._fgRestoreGen);
            }}
            return;
        }}
        if (w._fgSkipMouseSave || !w._fgCurrentTab || w._fgRestoring) return;
        var currentKey = activeTabKey();
        if (!currentKey || currentKey === w._fgCurrentTab) return;
        var targetTab = w._fgCurrentTab;
        var allTabs = d.querySelectorAll(SEL_TAB);
        for (var i = 0; i < allTabs.length; i++) {{
            if ('fsc_' + allTabs[i].textContent.trim().slice(0, 40) === targetTab) {{
                w._fgSkipMouseSave = true;
                allTabs[i].click();
                var capturedGen = myGen;
                setTimeout(function() {{
                    w._fgSkipMouseSave = false;
                    var scrollTarget = (w._fgScrollMem[targetTab] != null) ? w._fgScrollMem[targetTab] : 0;
                    applyRestore(scrollTarget, capturedGen);
                }}, 100);
                break;
            }}
        }}
    }};
    if (!w._fgTabResetObserver) {{
        w._fgTabResetObserver = new MutationObserver(function() {{
            if (w._fgTabResetHandler) w._fgTabResetHandler();
        }});
        w._fgTabResetObserver.observe(scrollEl, {{ subtree: true, attributes: true, attributeFilter: ['aria-selected'] }});
    }}

    // ── Scroll-position memory ────────────────────────────────────────────
    if (!w._fgScrollMem) w._fgScrollMem = {{}};
    w._fgRestoreGen = (w._fgRestoreGen || 0) + 1;
    var myGen = w._fgRestoreGen;
    w._fgRestoring = false;

    function activeTabKey() {{
        var t = d.querySelector(SEL_ACTIVE);
        return t ? 'fsc_' + t.textContent.trim().slice(0, 40) : null;
    }}
    function savePos() {{
        if (w._fgRestoring) return;
        var k = activeTabKey();
        if (k) w._fgScrollMem[k] = scrollEl.scrollTop;
    }}

    // applyRestore: set scrollTop and keep reapplying for a guaranteed window
    // so that late React rendering passes (which silently clamp scrollTop to 0)
    // are caught even after the position first looks stable.
    // Always clears _fgRestoring on exit so savePos is never left blocked.
    function applyRestore(target, gen) {{
        if (w._fgRestoreGen !== gen) {{ w._fgRestoring = false; return; }}
        scrollEl.scrollTop = target;
        if (target === 0) {{
            // Hold _fgRestoring=true for 250 ms so the scroll event produced by
            // setting scrollTop=0 — which arrives while aria-selected still shows
            // the departing tab — cannot overwrite that tab's saved position via
            // savePos.  React typically commits aria-selected within ~150 ms.
            setTimeout(function() {{
                if (w._fgRestoreGen === gen) w._fgRestoring = false;
            }}, 250);
            return;
        }}
        w._fgRestoring = true;
        var start = Date.now();
        function keepAlive() {{
            if (w._fgRestoreGen !== gen) {{ w._fgRestoring = false; return; }}
            if (Date.now() - start > 500) {{ w._fgRestoring = false; return; }}
            if (scrollEl.scrollTop < target - 5) scrollEl.scrollTop = target;
            setTimeout(keepAlive, 80);
        }}
        setTimeout(keepAlive, 80);
    }}

    // restorePos: runs on Streamlit reruns (iframe reload). Tab clicks do
    // NOT trigger reruns so this fires once at initial load; mouseSave
    // handles all subsequent tab navigation.
    // If Streamlit reset the active tab (e.g. new widgets appeared in a panel),
    // we detect the mismatch and re-click the tab the user was on.
    function restorePos() {{
        var k = w._fgPendingKey || w._fgCurrentTab || activeTabKey();
        w._fgPendingKey = null;
        if (!k) return;
        var currentKey = activeTabKey();
        if (currentKey && currentKey !== k) {{
            // Streamlit reset the tab — find and re-click the correct one
            var allTabs = d.querySelectorAll(SEL_TAB);
            for (var i = 0; i < allTabs.length; i++) {{
                if ('fsc_' + allTabs[i].textContent.trim().slice(0, 40) === k) {{
                    w._fgSkipMouseSave = true;
                    allTabs[i].click();
                    var scrollTarget = (w._fgScrollMem[k] != null) ? w._fgScrollMem[k] : 0;
                    var capturedGen = myGen;
                    setTimeout(function() {{
                        w._fgSkipMouseSave = false;
                        applyRestore(scrollTarget, capturedGen);
                    }}, 200);
                    return;
                }}
            }}
        }}
        var target = (w._fgScrollMem[k] != null) ? w._fgScrollMem[k] : 0;
        applyRestore(target, myGen);
    }}

    w._fgScrollSaver = savePos;
    scrollEl.addEventListener('scroll', savePos, {{ passive: true }});
    setTimeout(restorePos, 300);

    // Track active tab continuously so restorePos can detect Streamlit-triggered resets
    w._fgTabTrackInterval = setInterval(function() {{
        if (!w._fgRestoring) {{
            var k = activeTabKey();
            if (k) w._fgCurrentTab = k;
        }}
    }}, 1000);

    // ── Setup: sticky bar + pointerdown save ─────────────────────────────
    function setup() {{
        var bar = d.querySelector(SEL_BAR);
        if (!bar) {{ setTimeout(setup, 200); return; }}

        function mouseSave(e) {{
            if (w._fgSkipMouseSave) return;
            var currentBar = d.querySelector(SEL_BAR);
            if (!currentBar || !currentBar.contains(e.target)) return;
            var k = activeTabKey();
            if (k) w._fgScrollMem[k] = scrollEl.scrollTop;
            var dest = e.target.closest(SEL_TAB);
            if (!dest) return;
            var destKey = 'fsc_' + dest.textContent.trim().slice(0, 40);
            w._fgPendingKey = destKey;
            w._fgCurrentTab = destKey;
            var target = (w._fgScrollMem[destKey] != null) ? w._fgScrollMem[destKey] : 0;
            w._fgRestoring = true;
            w._fgRestoreGen += 1;
            var gen = w._fgRestoreGen;
            setTimeout(function() {{ applyRestore(target, gen); }}, 100);
        }}
        w._fgMouseSaver = mouseSave;

        // Keyboard navigation in the tab bar. React Aria switches tabs on
        // arrow keys, Home/End, Enter and Space; without this, the tab-reset
        // observer took those changes for a Streamlit reset and undid them.
        var NAV_KEYS = ['ArrowLeft', 'ArrowRight', 'Home', 'End', 'Enter', ' '];
        function keySave(e) {{
            if (NAV_KEYS.indexOf(e.key) < 0) return;
            var currentBar = d.querySelector(SEL_BAR);
            if (!currentBar || !currentBar.contains(e.target)) return;
            var k = activeTabKey();
            if (k) w._fgScrollMem[k] = scrollEl.scrollTop;
            w._fgKeyNav = true;
            // Record the destination now: a rerun can start before the tab
            // change is visible (e.g. End, then a click on Run Analysis). React
            // Aria's tab keys are predictable: arrows move by one and wrap,
            // Home/End go to the ends, Enter/Space keep the focused tab.
            var tabs = Array.prototype.slice.call(currentBar.querySelectorAll(SEL_TAB));
            var from = tabs.indexOf(e.target.closest(SEL_TAB));
            if (from >= 0) {{
                var n = tabs.length, to = from;
                if (e.key === 'ArrowRight') to = (from + 1) % n;
                else if (e.key === 'ArrowLeft') to = (from - 1 + n) % n;
                else if (e.key === 'Home') to = 0;
                else if (e.key === 'End') to = n - 1;
                var destKey = 'fsc_' + tabs[to].textContent.trim().slice(0, 40);
                w._fgCurrentTab = destKey;
                w._fgPendingKey = destKey;
            }}
            // Timers run in the main page (w): this script's frame is replaced
            // on every Streamlit rerun, which would cancel its own timers and
            // leave the flag set.
            w.clearTimeout(w._fgKeyNavTimer);
            w._fgKeyNavTimer = w.setTimeout(function() {{
                // Record the tab the key selected as the user's choice, so a
                // later rerun restores it (not the last tab clicked).
                var t = d.querySelector(SEL_ACTIVE);
                if (t) {{
                    var key = 'fsc_' + t.textContent.trim().slice(0, 40);
                    w._fgCurrentTab = key;
                    w._fgPendingKey = key;
                }}
                w._fgKeyNav = false;
            }}, 400);
        }}
        w._fgKeySaver = keySave;
        d.body.addEventListener('keydown', keySave, true);
        // stlite: pointerdown, not mousedown. React Aria tabs (Streamlit 1.62)
        // switch on pointerdown, which comes before mousedown. With mousedown,
        // the tab-reset observer saw the user's own switch first, took it for
        // a Streamlit reset and clicked the previous tab again, so mouse
        // clicks could not change tabs at all. A capture listener on <body>
        // runs before React's own listeners on its root, and pointerdown also
        // precedes BaseWeb's click handling, so this works on 1.50 too.
        d.body.addEventListener('pointerdown', mouseSave, true);

        // The page colours of the active theme (light or dark), read on every
        // update: the theme can change without a reload (system setting or
        // Streamlit's Settings menu). Streamlit 1.62 has no --background-color
        // variable, which made the bar white in dark mode.
        function pageColours() {{
            var app = d.querySelector('[data-testid="stApp"]');
            var cs = app && w.getComputedStyle(app);
            return {{ bg: (cs && cs.backgroundColor) || '#ffffff', fg: (cs && cs.color) || '#31333f' }};
        }}
        var bg = pageColours().bg;

        // Ghost preserves layout space while bar is position:fixed.
        // Insert it first so we can measure the bar's natural document position.
        var ghost = d.createElement('div');
        bar.parentNode.insertBefore(ghost, bar);
        w._fgGhost = ghost;

        // HEADER = bar's natural y-position from viewport when scrollTop = 0.
        // Measured as ghost's current viewport-top + current scrollTop so the
        // result is scroll-independent.  Replaces stHeader.offsetHeight (which
        // was 60 in dev / 0 in deployed and caused a 44px jump in dev plus a
        // visible gap above the bar in deployed).
        var HEADER = ghost.getBoundingClientRect().top + scrollEl.scrollTop;

        // Shield: a fixed element covering viewport 0 → HEADER px.  When the
        // bar is fixed, the shield prevents tab-panel content from scrolling
        // into the empty strip above the bar (the block-container top padding).
        // pointer-events:none so it never blocks clicks.
        var shield = d.createElement('div');
        shield.style.cssText = 'position:fixed;top:0;height:0;z-index:9998;pointer-events:none;background:' + bg;
        d.body.appendChild(shield);
        w._fgShield = shield;

        // Overflow hints: when the window is too narrow for all tabs, the bar
        // scrolls sideways, usually without a visible scrollbar. A fade at
        // each edge with hidden tabs shows that it continues. Fixed elements
        // on the page, placed over the bar's edges, so they follow it whether
        // it is pinned or not; clicks pass through to the tabs underneath.
        function makeEdge(side) {{
            var edge = d.createElement('div');
            edge.className = 'fg-tab-edge fg-tab-edge-' + side;
            edge.setAttribute('aria-hidden', 'true');
            edge.style.cssText = 'position:fixed;display:none;z-index:10000;pointer-events:none;width:72px';
            d.body.appendChild(edge);
            return edge;
        }}
        var edgeLeft = makeEdge('left'), edgeRight = makeEdge('right');
        w._fgEdgeLeft = edgeLeft;
        w._fgEdgeRight = edgeRight;

        function updateEdges(liveBar, colours) {{
            colours = colours || pageColours();
            if (liveBar !== w._fgBarScrollEl) {{
                // React may replace the bar: follow its sideways scrolling.
                if (w._fgBarScrollEl) w._fgBarScrollEl.removeEventListener('scroll', w._fgBarScrollListener);
                w._fgBarScrollListener = function () {{ updateEdges(liveBar); }};
                liveBar.addEventListener('scroll', w._fgBarScrollListener, {{ passive: true }});
                w._fgBarScrollEl = liveBar;
                if (w._fgBarObserver) {{ w._fgBarObserver.disconnect(); w._fgBarObserver.observe(liveBar); }}
            }}
            var r = liveBar.getBoundingClientRect();
            var hidden = liveBar.scrollWidth - liveBar.clientWidth;
            var showLeft = hidden > 1 && liveBar.scrollLeft > 1;
            var showRight = hidden > 1 && liveBar.scrollLeft < hidden - 1;
            [[edgeLeft, showLeft, 'left'], [edgeRight, showRight, 'right']].forEach(function (item) {{
                var edge = item[0], side = item[2];
                if (!item[1] || r.width === 0) {{ edge.style.display = 'none'; return; }}
                edge.style.display = 'block';
                edge.style.top = r.top + 'px';
                edge.style.height = Math.max(0, r.height - 1) + 'px';   // keep the baseline visible
                edge.style.left = (side === 'right' ? r.right - 72 : r.left) + 'px';
                edge.style.background = 'linear-gradient(to ' + (side === 'right' ? 'left' : 'right') +
                    ', ' + colours.bg + ' 15%, transparent)';
            }});
        }}
        w._fgBarObserver = new w.ResizeObserver(function () {{
            var liveBar = d.querySelector(SEL_BAR);
            if (liveBar) updateEdges(liveBar);
        }});
        w._fgBarObserver.observe(bar);
        w._fgWindowResize = function () {{
            var liveBar = d.querySelector(SEL_BAR);
            if (liveBar) updateEdges(liveBar);
        }};
        w.addEventListener('resize', w._fgWindowResize);

        function onScroll() {{
            // Always re-query the live bar — React may have replaced the element
            var liveBar = d.querySelector(SEL_BAR);
            if (!liveBar) return;
            var colours = pageColours();
            bg = colours.bg;
            shield.style.background = bg;
            // The guide's "↑ Contents" button follows the theme the same way.
            var back = d.querySelector('a.guide-back');
            if (back) {{
                back.style.setProperty('background-color', bg, 'important');
                back.style.setProperty('color', colours.fg, 'important');
            }}
            // Re-insert ghost if React detached it
            if (!ghost.isConnected) {{
                liveBar.parentNode.insertBefore(ghost, liveBar);
            }}
            var gRect = ghost.getBoundingClientRect();
            if (gRect.top <= HEADER) {{
                ghost.style.height            = liveBar.offsetHeight + 'px';
                liveBar.style.position        = 'fixed';
                liveBar.style.top             = HEADER + 'px';
                liveBar.style.left            = gRect.left + 'px';
                liveBar.style.width           = ghost.offsetWidth + 'px';
                liveBar.style.zIndex          = '9999';
                liveBar.style.backgroundColor = bg;
                // Shadow only while content scrolls under the bar; at the top
                // the active folder tab joins the content without a line.
                liveBar.style.boxShadow       = scrollEl.scrollTop > 0 ? '0 2px 4px -2px rgba(0,0,0,.12)' : 'none';
                shield.style.left             = gRect.left + 'px';
                shield.style.width            = ghost.offsetWidth + 'px';
                shield.style.height           = HEADER + 'px';
            }} else {{
                ghost.style.height  = '0';
                shield.style.height = '0';
                liveBar.removeAttribute('style');
            }}
            updateEdges(liveBar, colours);
        }}
        w._fgListener = onScroll;
        scrollEl.addEventListener('scroll', onScroll, {{ passive: true }});

        // ResizeObserver fires when stMain resizes (sidebar open/close),
        // keeping the fixed bar's left/width in sync with the new layout.
        var ro = new w.ResizeObserver(function() {{ onScroll(); }});
        ro.observe(scrollEl);
        w._fgResizeObserver = ro;

        // Theme changes: Streamlit restyles stApp (new class) when the theme
        // changes; the system setting also fires a media-query event.
        var themeApp = d.querySelector('[data-testid="stApp"]');
        if (themeApp) {{
            var themeObserver = new w.MutationObserver(function() {{ onScroll(); }});
            themeObserver.observe(themeApp, {{ attributes: true, attributeFilter: ['class', 'style'] }});
            w._fgThemeObserver = themeObserver;
        }}
        var schemeQuery = w.matchMedia('(prefers-color-scheme: dark)');
        var onScheme = function() {{ setTimeout(onScroll, 100); }};
        schemeQuery.addEventListener('change', onScheme);
        w._fgSchemeQuery = schemeQuery;
        w._fgSchemeListener = onScheme;

        onScroll();
    }}
    setTimeout(setup, 150);
}})();
</script>""", height=0)


def _render_guide():
    """Render user_guide.md with a top TOC (top-level sections only) and capped line width."""
    try:
        _guide_path = os.path.join(os.path.dirname(__file__), "user_guide.md")
        with open(_guide_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        st.warning("user_guide.md not found.")
        return

    # Inject anchors for all headings; collect only ## for the TOC
    toc_entries = []
    processed_lines = []
    for line in raw.split('\n'):
        m = re.match(r'^(#{2,3}) (.+)$', line)
        if m:
            level = len(m.group(1))
            heading = m.group(2)
            slug = re.sub(r'[^\w\s-]', '', heading.lower())
            slug = re.sub(r'[\s_]+', '-', slug).strip('-')
            if level == 2:
                toc_entries.append((heading, slug))
            processed_lines.append(f'\n<a id="{slug}"></a>\n\n{line}')
        else:
            processed_lines.append(line)

    # TOC as a compact inline list
    links = ' &nbsp;·&nbsp; '.join(
        f'<a href="#{slug}" style="text-decoration:none;white-space:nowrap;">{heading}</a>'
        for heading, slug in toc_entries
    )
    toc_html = (
        f'<div id="guide-contents" style="max-width:740px;font-size:0.9em;line-height:2;'
        f'border-bottom:1px solid rgba(49,51,63,0.15);padding-bottom:0.75em;margin-bottom:1.5em;">'
        f'<strong>Contents:</strong> &nbsp;{links}</div>'
    )
    # Always-visible way back to the contents. It sits inside the guide tab, so
    # it is hidden whenever another tab is shown.
    back_html = (
        '<a href="#guide-contents" class="guide-back" style="position:fixed;right:28px;bottom:24px;'
        'z-index:1000;padding:6px 14px;border-radius:18px;border:1px solid rgba(128,128,128,.35);'
        'box-shadow:0 2px 6px rgba(0,0,0,.12);font-size:14px;text-decoration:none;">↑ Contents</a>'
    )

    # Cap line width for comfortable reading.
    # scroll-margin-top keeps jump targets below Streamlit's header (48 px) and
    # the pinned tab bar (about 51 px), with some space to spare.
    content_html = (
        '<style>a[id], #guide-contents { scroll-margin-top: 7.5rem; }'
        '.guide-back { background:#ffffff; color:#31333f !important; }'
        '@media (prefers-color-scheme: dark) { .guide-back { background:#262730; color:#fafafa !important; } }'
        '</style>'
        '<div style="max-width:740px;">'
        + '\n'.join(processed_lines)
        + '</div>'
    )

    st.markdown(toc_html + content_html + back_html, unsafe_allow_html=True)

# --- GLOBAL VARIABLES INIT ---
# stlite: session_state owns live datasets; script-local aliases are disposable.
for _data_alias in _DATA_ALIASES:
    globals().pop(_data_alias, None)
df_raw = None
name_col = 'file_name'  # bookkeeping filename column (load_data may pick a fallback)
run_analysis_clicked = False  # set by the sidebar button; consumed by the download logic
_waiting_for_replacement = False  # stlite: no analysis against an undecided selection
df_processed = None # New variable for transformed data
actual_group_col = None
all_cols = [] 
loop_cols = [] # Actual col names selected
keep_cols = []
glob_settings = {}
trans_active_list = [] # List to store active transformations

# --- SIDEBAR PLACEHOLDERS ---
slot_loops_count = None
slot_min_excluded = None
slot_nan_ids = None
slot_metadata_variation = None
runtime_versions = report_runtime_versions()

with st.sidebar:
    st.markdown('<h1 style="color:#FF4B4B;font-size:4.2rem;margin-bottom:0;line-height:1.1;">Francis</h1>', unsafe_allow_html=True)
    st.markdown('<p style="font-size:1.2rem;margin-top:0.1rem;opacity:0.8;">Advanced Data Preprocessing and Collation</p>', unsafe_allow_html=True)
    if build := runtime_versions.get('Francis'):
        st.caption(f"Build {build}")
    st.divider()
    _notice = st.session_state.pop('_operation_notice', None)  # stlite
    if _notice:
        st.info(_notice)
    st.header("1. Input Data")

    # stlite: the "anonymised data only" notice and confirmation checkbox are
    # replaced (Paco's wording), because the file is never sent anywhere: it is
    # read by Python running inside this browser tab.
    st.info(
        "🔒 **Privacy:** Your files stay on your computer. Francis runs entirely inside "
        "your web browser, so the files you select are processed locally and are "
        "never uploaded to a server."
    )
    uploaded_file = st.file_uploader(
        "Upload Data", type=['zip', 'csv'],
        label_visibility="collapsed",
        key=f"data_upload_{st.session_state.get('_data_uploader_key', 0)}",  # stlite
        help="Upload a single CSV file or a ZIP file containing multiple CSV files."
    )
    
    if uploaded_file:
        # Streamlit reruns the whole script on every widget interaction, so
        # re-parsing the (up to 200MB) upload each time would make the tabs
        # sluggish. Identify the upload by a content hash and cache the parsed
        # result in session state, re-parsing only when the bytes change. The
        # hash is recomputed only when file_id changes (a fresh value per
        # uploaded file), not on every rerun.
        if st.session_state.get("_upload_file_id") != uploaded_file.file_id:
            _file_bytes = uploaded_file.getvalue()
            st.session_state._upload_file_id = uploaded_file.file_id
            st.session_state._upload_sig = (
                uploaded_file.name,
                uploaded_file.size,
                hashlib.sha256(_file_bytes).hexdigest(),
            )
        upload_sig = st.session_state._upload_sig

        # Parse only when the signature changes. The result (including a None
        # for a rejected/unreadable upload) is recorded so a failed file is not
        # re-parsed on every rerun.
        if st.session_state.get("_last_parsed_sig") != upload_sig:
            _replacement = prepare_dataset_change(upload_sig)
            if _replacement['choice'] is None:
                st.info("New dataset selected. Keep your current settings?")
                _reset_col, _keep_col = st.columns(2)
                with _reset_col:
                    st.button("Reset settings", key='replacement_reset', type='primary',
                              on_click=choose_dataset_change, args=('reset',))
                with _keep_col:
                    st.button("Keep settings", key='replacement_keep',
                              on_click=choose_dataset_change, args=('keep',))
                _waiting_for_replacement = True
            else:
                _upload_transition = begin_dataset_change(
                    _replacement['transition'], keep=_replacement['choice'] == 'keep')
                _t_parse = time.perf_counter()
                _df_raw, _name_col, _load_msgs = await run_with_progress(
                    load_data_steps(uploaded_file), "cancel_upload", cancel_upload)
                st.session_state._diag_parse = (time.perf_counter() - _t_parse,
                                                uploaded_file.size / (1024 * 1024))
                st.session_state._last_parsed_sig = upload_sig
                st.session_state._df_raw = _df_raw
                st.session_state._name_col = _name_col
                st.session_state._load_msgs = _load_msgs
                _change_notice = finish_dataset_change(_upload_transition, _df_raw)
                if _change_notice:
                    st.info(_change_notice)
        elif '_replacement_request' in st.session_state:
            # The original file was reselected while a replacement was pending.
            _abandoned = st.session_state.pop('_replacement_request')
            if _abandoned['transition']['settings'] is not None:
                apply_config(_abandoned['transition']['settings'])

        df_raw = None if _waiting_for_replacement else st.session_state.get("_df_raw")
        name_col = st.session_state.get("_name_col", "file_name")

        # Keep upload warnings visible across reruns, even when there are many
        # routine inference notices for this upload.
        _load_msgs = [] if _waiting_for_replacement else (st.session_state.get("_load_msgs") or [])
        upload_warnings = []
        inference_notices = {kind: [] for kind in _CSV_INFERENCE_LABELS}
        for kind, message in _load_msgs:
            if kind == 'error':
                st.error(message)
            elif kind in inference_notices:
                inference_notices[kind].append(message)
            else:
                upload_warnings.append(message)
        if upload_warnings:
            st.warning('\n\n'.join(upload_warnings))

        summaries = []
        for kind, notices in inference_notices.items():
            if notices:
                unit = 'column' if len(notices) == 1 else 'columns'
                summaries.append(f"{_CSV_INFERENCE_LABELS[kind]} in {len(notices):,} {unit}.")
        if summaries:
            st.caption(' '.join(summaries))
            with st.expander("CSV parsing details", expanded=False):
                for kind, notices in inference_notices.items():
                    if notices:
                        details = '\n'.join(f'- {notice}' for notice in notices[:200])
                        st.markdown(f"**{_CSV_INFERENCE_LABELS[kind]}**\n\n{details}")
                        if len(notices) > 200:
                            st.caption(f"{len(notices) - 200:,} more in the settings report.")

        if df_raw is not None:
            st.caption(f"Raw rows loaded: {len(df_raw)}")
            raw_cols = sorted(list(df_raw.columns))
            all_cols = raw_cols  # Establish for validation
            rt_candidates = [c for c in raw_cols if c.endswith('_rt') or c.endswith('.rt')]
            has_rt = len(rt_candidates) > 0

            # --- CONFIG MANAGER (only visible once data is loaded) ---
            st.markdown("---")
            # Keep the panel open while a config file is loaded. Dropping a file
            # triggers a rerun, and a hardcoded expanded=False would snap the
            # expander shut before the user can click Apply Settings. Read the
            # uploader's state (via its key) before the expander so we keep it
            # expanded whenever a file is pending.
            _cfg_uploader_key = f"config_uploader_{st.session_state.get('_config_uploader_epoch', 0)}"  # stlite
            _cfg_pending = st.session_state.get(_cfg_uploader_key) is not None
            with st.expander("📂 Load Configuration", expanded=_cfg_pending):
                st.caption("Use a Francis configuration from a source you trust. "
                           "Review the loaded settings before running an analysis.")
                uploaded_config = st.file_uploader("Upload Settings (.json)", type=['json'], key=_cfg_uploader_key)
                if uploaded_config:
                    _cfg_applied = st.session_state.get('_applied_config_file_id') == uploaded_config.file_id
                    try:
                        data, moved = upgrade_config(json.load(uploaded_config), raw_cols)
                        clean_data, missing = validate_and_load_config(data, raw_cols)
                        if moved:
                            st.info("ℹ️ These settings are from an older version of Francis:\n\n"
                                    + "\n".join(f"- {note}" for note in moved))

                        if missing:
                            st.warning(f"⚠️ **Partial match:** These columns used by the settings are missing from your data:\n\n{', '.join(missing)}\n\n"
                                       "They are removed from the selections that use them. Check grouping columns in "
                                       "particular: a block may then be calculated over fewer conditions. Only a Counts "
                                       "block's \"Count only trials with a value in\" column is kept; that block waits for it.")
                        elif not _cfg_applied:
                            st.caption("✓ Settings validated — click Apply Settings to load them.")

                        if st.button("Apply Settings", type="primary"):
                            apply_config(clean_data)
                            # Keep feedback through the rerun, tied to this selected
                            # file so another upload cannot inherit its confirmation.
                            st.session_state._applied_config_file_id = uploaded_config.file_id
                            st.rerun()
                        if _cfg_applied:
                            st.success("Available settings applied. Missing columns were removed from the selections that use them "
                                       "(check grouping columns); a Counts block missing its \"Count only trials with a value in\" "
                                       "column waits for it."
                                       if missing else "Settings applied successfully.")
                            
                    except Exception as e:
                        st.error(f"Error loading config: {e}")
            st.markdown("---")
            
            part_options = ["(None)"] + raw_cols
            default_ix = part_options.index('participant') if 'participant' in part_options else 0
            
            part_key = "glob_part_col"
            ensure_choice(part_key, part_options, part_options[default_ix])
            part_col_select = st.selectbox(
                "Participant ID Column", part_options,
                key=part_key,
                help="Used to label results and keep Shift operations within each participant's trials."
            )
            
            rad_key = "glob_group_method"
            group_method = st.radio(
                "One results row per:",
                list(GROUPING_LABELS),
                format_func=GROUPING_LABELS.get,
                key=rad_key,
                help="With one file per participant (usual for PsychoPy), both give one row per participant.\n"
                     "- Uploaded file: each file is analysed on its own. Safest: two people who share an ID "
                     "stay separate.\n"
                     "- Participant: all files with the same participant ID are combined into one row "
                     "(e.g. several sessions)."
            )
            
            if group_method.startswith("File Name"): actual_group_col = name_col
            else: actual_group_col = name_col if part_col_select == "(None)" else part_col_select
            if group_method.startswith("Participant") and part_col_select == "(None)":
                st.info("No participant ID column is selected, so each file stays its own row. Choose the "
                        "Participant ID Column above to combine each person's files.")

            # Placeholder, filled after the preprocessing pipeline: warns when
            # rows have no value in the grouping column (every groupby in the
            # analysis engine drops them silently). Created here so the message
            # appears next to the grouping choice it relates to.
            slot_nan_ids = st.empty()

            kc_key = "glob_keep_cols"
            if kc_key not in st.session_state: st.session_state[kc_key] = []
            # Re-assert before render: Streamlit 1.50 resets multiselect state
            # when the options list changes (here: when the participant column
            # changes, since it is excluded from the options). Same fix as the
            # RT/Error grouping selectors.
            _kc_opts = [c for c in raw_cols if c != part_col_select]
            _kc_opts_set = set(_kc_opts)
            st.session_state[kc_key] = [v for v in st.session_state[kc_key] if v in _kc_opts_set]
            keep_cols = st.multiselect(
                "Metadata Columns in Results (optional)",
                _kc_opts,
                key=kc_key,
                help="Copy participant-level metadata (e.g., age or group) into the results CSV, in the order "
                     "selected. Each column uses the first row's value per participant/group. To export only "
                     "metadata, choose the columns and run the analysis without any analysis blocks. "
                     "All input columns remain available for preprocessing and analysis."
            )
            st.caption("RT, accuracy and condition columns are available automatically. "
                       "Choose them in the analysis tabs. Use this optional field only "
                       "for extra metadata in the results CSV.")
            # Filled after the pipeline: metadata with several values per participant/file.
            slot_metadata_variation = st.empty()

            # --- 2. GLOBAL FILTERS (INPUTS ONLY) ---
            st.markdown("---")
            st.header("2. Global Filters")
            
            # 2.1 Min Rows
            st.markdown("**2.1 Minimum Row Number Filter**")
            mr_key = "glob_use_min_rows"
            if mr_key not in st.session_state: st.session_state[mr_key] = False
            use_min_rows = st.checkbox(
                "Enable filtering by minimum number of rows",
                key=mr_key,
                help="If completed experiments have a specific number of rows, this option can be used to exclude participants who did not finish the experiment."
            )
            
            mrc_key = "glob_min_row_count"
            if mrc_key not in st.session_state: st.session_state[mrc_key] = 100
            min_row_count = st.number_input(
                "Minimum number of rows per file", min_value=1, 
                disabled=not use_min_rows,
                key=mrc_key,
                help="Exclude files with fewer than this many rows. The count includes the header row, matching the last row number shown in Excel. Open a complete participant file in Excel and enter the row number of the last row."
            )
            
            # Apply Min Rows IMMEDIATELY (Safe before shifts)
            df_row_filtered = df_raw  # stlite: immutable raw frame; pipeline uses CoW
            if use_min_rows:
                # +1 adds the header row so the threshold matches the last
                # row number visible in Excel (header = row 1, data starts row 2).
                # stlite: raw file counts are invariant until the upload changes.
                if '_raw_file_counts' not in st.session_state:
                    st.session_state._raw_file_counts = df_raw[name_col].value_counts() + 1
                file_counts = st.session_state._raw_file_counts
                valid_files = file_counts[file_counts >= min_row_count].index
                df_row_filtered = df_row_filtered[df_row_filtered[name_col].isin(valid_files)]
                st.caption(f"Rows remaining: {len(df_row_filtered)}")
                slot_min_excluded = st.empty()
            
            # 2.2 Loops (INPUTS ONLY - Applied later)
            st.markdown("**2.2 Main Loop(s) Filter**")
            loop_candidates = [c for c in raw_cols if 'thisN' in c]
            loop_map = {c.replace('_thisN', '').replace('.thisN', ''): c for c in loop_candidates}

            lp_key = "glob_loops"
            if lp_key not in st.session_state: st.session_state[lp_key] = []
            selected_loop_names = st.multiselect(
                "Filter by Main Loop(s)", sorted(list(loop_map.keys())),
                key=lp_key,
                help="PsychoPy only. Select the loop(s) corresponding to your main experiment. Loops are detected from columns containing `thisN`. Trials where these loops are not active will be excluded."
            )
            if not loop_candidates:
                st.caption("No loop columns detected (requires PsychoPy `thisN` columns).")
            loop_cols_to_filter = [loop_map[name] for name in selected_loop_names]
            
            # Placeholder for count
            slot_loops_count = st.empty()

            # --- 3. SETTINGS ---
            st.markdown("---")
            st.header("3. Reporting")
            st.markdown("**Trial Counts & Limits**")
            
            sc_key = "glob_show_counts"
            if sc_key not in st.session_state: st.session_state[sc_key] = False
            show_counts = st.checkbox(
                "Include trial counts and outlier limits",
                key=sc_key,
                help="If checked, adds columns including Pre-Filter, Rejected by Filter, Outliers, and the calculated Upper/Lower outlier bounds."
            )
            # A data column with a global count's name keeps its values, so
            # that count column is left out of the results.
            _count_clash = [c for c in GLOBAL_COUNT_COLS
                            if c in (actual_group_col, part_col_select, *keep_cols)]
            if show_counts and _count_clash:
                st.warning(f"Your data has a column named {', '.join(f'`{c}`' for c in _count_clash)}, "
                           "the same as a trial-count column Francis adds. Your column is kept and "
                           "that trial-count column is left out of the results.")
            # Store settings for report
            glob_settings = {
                'use_min_rows': use_min_rows, 'min_row_count': min_row_count, 'loop_cols': selected_loop_names, 'keep_cols': keep_cols,
                'show_counts': show_counts
            }

            st.markdown("---")
            st.header("4. Export")
            
            # Fill after the tabs have rendered every setting for this rerun.
            current_config_slot = st.empty()
            st.write("") # Spacer

            st.caption("Bundles the results CSV, settings report and run configuration in one ZIP.")
            # One-shot: the actual run happens in the download logic at the bottom
            # of the script, after the tabs have built the analysis configs.
            run_analysis_clicked = st.button("🚀 Run Analysis & Prepare Downloads", type="primary")
            analysis_issue_slot = st.empty()
        elif not _waiting_for_replacement:
            # Keep navigation available after a failed upload.
            st.error("Could not read files.")
    else:
        if (st.session_state.get('_last_parsed_sig') is not None
                or '_replacement_request' in st.session_state
                or '_current_upload_transition' in st.session_state):
            stage_removed_dataset()
        st.info("👆 Please upload your CSV or ZIP data to begin.")
        if st.session_state.get('_pending_dataset_change', {}).get('changed'):
            st.caption("Your current settings are preserved for the next dataset.")

# stlite: keep the same five navigation tabs before and after an upload.
# Panels that need data explain the next step until a dataset is ready.
st.markdown("""
    <style>
    /* stlite: [role=...] added for Streamlit 1.62's React Aria tabs. */
    /* stlite: enlarged labels need their own line box and vertical space;
       React Aria clips vertical overflow in its horizontally scrolling list. */
    /* Folder tabs. The baseline is the bar's background image, so the active
       tab (filled with the page colour) paints over it and opens into the
       content; a bottom border would be clipped, since the list scrolls
       sideways. Greys are translucent so they suit light and dark themes. The
       pinned bar's script sets the exact page colour; these are fallbacks. */
    [data-testid="stTabs"] [role="tablist"], div[data-baseweb="tab-list"] {
        padding-top: 0.2rem;
        min-height: 3.2rem;
        gap: 4px !important;
        align-items: flex-end;
        background-color: #ffffff;
        background-image: linear-gradient(rgba(128,128,128,.35), rgba(128,128,128,.35));
        background-size: 100% 1px;
        background-position: left bottom;
        background-repeat: no-repeat;
    }
    @media (prefers-color-scheme: dark) {
        [data-testid="stTabs"] [role="tablist"], div[data-baseweb="tab-list"] {
            background-color: rgb(14, 17, 23);
        }
    }
    /* Tab heights keep the active tab's top edge below Streamlit's header,
       which overlaps the top of the pinned bar (header ends at 60 px, bar
       starts at 48 px). Taller tabs would hide part of the red line. */
    [data-testid="stTabs"] [role="tab"], [data-baseweb="tab"] {
        height: auto;
        min-height: 2.2rem;
        padding: 0 10px !important;
        background-color: rgba(128,128,128,.12);
        border: 1px solid rgba(128,128,128,.35);
        border-radius: 8px 8px 0 0;
    }
    [data-testid="stTabs"] [role="tab"]:hover, [data-baseweb="tab"]:hover {
        background-color: rgba(128,128,128,.2);
    }
    [data-testid="stTabs"] [role="tab"][aria-selected="true"], [data-baseweb="tab"][aria-selected="true"] {
        min-height: 2.35rem;
        background-color: inherit;
        border-top: 3px solid rgb(255, 75, 75);
        border-bottom-color: transparent;
    }
    [data-testid="stTabs"] .react-aria-SelectionIndicator, div[data-baseweb="tab-highlight"] {
        display: none !important;
    }
    div[data-baseweb="tab-list"] p, div[role="tablist"] p {
        font-size: 1.2rem;
        line-height: 1.5;
        margin: 0;
    }
    div.block-container { padding-top: 1rem !important; }
    /* Cap widget width in tab panels so inputs don't stretch across wide screens */
    div[data-baseweb="tab-panel"] div[data-testid="stSelectbox"],
    div[role="tabpanel"] div[data-testid="stSelectbox"],
    div[data-baseweb="tab-panel"] div[data-testid="stMultiSelect"],
    div[role="tabpanel"] div[data-testid="stMultiSelect"],
    div[data-baseweb="tab-panel"] div[data-testid="stTextInput"],
    div[role="tabpanel"] div[data-testid="stTextInput"],
    div[data-baseweb="tab-panel"] div[data-testid="stTextArea"],
    div[role="tabpanel"] div[data-testid="stTextArea"],
    div[data-baseweb="tab-panel"] div[data-testid="stNumberInput"],
    div[role="tabpanel"] div[data-testid="stNumberInput"],
    div[data-baseweb="tab-panel"] div[data-testid="stRadio"],
    div[role="tabpanel"] div[data-testid="stRadio"] {
        max-width: 680px;
    }
    </style>
""", unsafe_allow_html=True)

# stlite: create navigation once, independently of data or privacy gates.
# Plain words, no icons: seven labels fit the tab bar from ~1,175 px wide windows
# with the sidebar open (with icons they needed ~1,335 px).
TAB_LABELS = ["About", "User Guide", "Preprocessing", "Averages", "Proportions", "Sums", "Counts"]
tab_about, tab_guide, tab_trans, tab_rt, tab_err, tab_sum, tab_count = st.tabs(TAB_LABELS)
_inject_sticky_tabs()
with tab_about:
    _render_about(runtime_versions.get('Francis'))
with tab_guide:
    _render_guide()

if df_raw is None:
    for _panel, _title in ((tab_trans, "Preprocessing"), (tab_rt, "Averages"),
                           (tab_err, "Proportions"), (tab_sum, "Sums"), (tab_count, "Counts")):
        with _panel:
            st.subheader(_title)
            st.info("Choose Reset settings or Keep settings in the sidebar to load the new dataset."
                    if _waiting_for_replacement else
                    "Upload a CSV or ZIP file in the sidebar to configure this step.")
    st.stop()

# ==========================================
# 5. DATA PIPELINE: ORDERED PREPROCESSING
# ==========================================

_unary_ops = ["Log (Natural: ln A)", "Log (Base 10: log10 A)", "Square Root (sqrt A)", "Inverse (1 / A)", "Absolute Value (|A|)"]

# stlite: analysis widgets do not invalidate preprocessing.
_pipeline = preprocess_cached(df_row_filtered, loop_cols_to_filter, actual_group_col,
                              name_col, st.session_state.get('_last_parsed_sig', id(df_raw)),
                              raw_frame=df_raw)
df_main_process = _pipeline['frame']
# Trial filters evaluated per participant/file, reused across reruns until the
# preprocessed data or the grouping changes.
_unit_filter_cache = unit_filter_cache(_pipeline, df_main_process, actual_group_col)
summary_unit = analysis_unit(actual_group_col, name_col)
preprocessing_report = _pipeline['report']
# Proportions blocks may include the trials removed by Extreme Value
# Rejection; the option appears only when such a block is applied.
extremes_applied = any(b.get('type') == "Extreme Value Rejection" for b in preprocessing_report)


def with_extremes():
    """(frame, filter cache): the preprocessed data without the Extreme Value
    Rejection blocks, prepared when a Proportions block first asks for it."""
    entry = preprocessed_with_extremes(_pipeline, df_row_filtered, loop_cols_to_filter, actual_group_col,
                                       name_col, st.session_state.get('_last_parsed_sig', id(df_raw)), df_raw)
    return entry['frame'], unit_filter_cache(entry, entry['frame'], actual_group_col)


def proportions_steps(configs, settings, selection_cache):
    """(results, outcomes list, funnels) for Proportions configs. Blocks that
    include extreme trials run on the data without Extreme Value Rejection;
    their result columns are joined by participant/file to the others, whose
    identity, metadata and global counts come from the main data."""
    main = [c for c in configs if not c.get('include_extremes')]
    extended = [c for c in configs if c.get('include_extremes')]
    results, outcomes, funnels = pd.DataFrame(), [], []
    if main:
        results, main_outcomes = yield from analyze_blocks_steps(
            df_main_process, main, actual_group_col, cols_to_export, settings, mode="Error",
            name_col=name_col, selection_cache=selection_cache)
        outcomes.append(main_outcomes)
        funnels.append(st.session_state.get("_trial_funnel_Error"))
    if extended:
        frame, cache = with_extremes()
        extra, extra_outcomes = yield from analyze_blocks_steps(
            frame, extended, actual_group_col, cols_to_export, settings, mode="Error",
            name_col=name_col, selection_cache=cache)
        outcomes.append(extra_outcomes)
        funnels.append(st.session_state.get("_trial_funnel_Error"))
        base = results if not results.empty else identity_table(
            df_main_process, actual_group_col, cols_to_export, settings, name_col)
        shared = (set(cols_to_export) | set(GLOBAL_COUNT_COLS)) - {actual_group_col}
        extra = extra[[c for c in extra.columns if c not in shared]]
        if not extra.empty:
            results = extra if base.empty else pd.merge(base, extra, on=actual_group_col, how='outer')
            # Results in block order again (the arrangement keeps their order).
            names = [c['Condition_Name'] for c in configs if c['Condition_Name'] in results.columns]
            results = results[names + [c for c in results.columns if c not in set(names)]]
    return results, outcomes, [f for f in funnels if f]


data_retention = _pipeline['retention']
unavailable_preprocessing = _pipeline['unavailable_inputs']
preprocessing_issues = []
if slot_min_excluded:
    stage = 'Minimum row filter'
    messages = list(exclusion_messages(stage, data_retention['excluded'][stage], limit=20))
    if messages:
        slot_min_excluded.warning('\n\n'.join(messages))
if slot_loops_count:
    with slot_loops_count.container():
        st.caption(f"Rows remaining: {_pipeline['loop_rows']}")
        stage = 'Main loop filter'
        for message in exclusion_messages(stage, data_retention['excluded'][stage], limit=20):
            st.warning(message)
for _warning in _pipeline['warnings']:
    st.warning(_warning)
all_cols = sorted(list(df_main_process.columns))
rt_candidates = [c for c in all_cols if c.endswith('_rt') or c.endswith('.rt')]
corr_candidates = [c for c in all_cols if c.endswith('.corr') or c.endswith('_corr')]

# Rows with no value in the grouping column are silently dropped by every
# groupby in the analysis engine. Surface the count via the sidebar slot —
# a pipeline-stage st.warning in the main area would render above the tabs
# and trigger the tab-flash bug. With File Name grouping the bookkeeping
# column is never NaN, so this only fires for participant-ID grouping.
if slot_nan_ids is not None and actual_group_col in df_main_process.columns:
    _n_nan_ids = int(df_main_process[actual_group_col].isna().sum())
    # How files and participant IDs pair up, where the grouping choice matters.
    # Cached with the preprocessed data.
    _grouping_key = (part_col_select, group_method)
    if _pipeline.get('grouping_notes_key') != _grouping_key:
        _pipeline['grouping_notes'] = grouping_notes(df_main_process, name_col, part_col_select,
                                                     group_method.startswith("File Name"))
        _pipeline['grouping_notes_key'] = _grouping_key
    _grouping_warnings, _grouping_infos = _pipeline['grouping_notes']
    if _n_nan_ids or _grouping_warnings or _grouping_infos:
        with slot_nan_ids.container():
            for _text in _grouping_warnings:
                st.warning(_text)
            if _n_nan_ids:
                st.warning(
                    f"{_n_nan_ids} row(s) have no value in '{actual_group_col}' and will be "
                    f"excluded from all analyses (rows are grouped by this column)."
                )
            for _text in _grouping_infos:
                st.info(_text)

# Metadata uses each participant's/file's first row; say where a column has
# several values. Cached with the preprocessed data.
metadata_variation = []
if keep_cols:
    _metadata_key = (actual_group_col, tuple(keep_cols))
    if _pipeline.get('metadata_variation_key') != _metadata_key:
        _pipeline['metadata_variation'] = metadata_variation_notes(
            df_main_process, actual_group_col, keep_cols, name_col, analysis_unit(actual_group_col, name_col))
        _pipeline['metadata_variation_key'] = _metadata_key
    metadata_variation = _pipeline['metadata_variation']
    if metadata_variation and slot_metadata_variation is not None:
        with slot_metadata_variation.container():
            for _text in metadata_variation:
                st.warning(_text)

# Defined before the tabs because the analysis tabs consume it.
# Results columns start with the identity columns (participant ID, file name),
# then the metadata in the order selected.
cols_to_export = []
if part_col_select != "(None)": cols_to_export.append(part_col_select)
cols_to_export.append(name_col)
cols_to_export.extend(keep_cols)
# keep_cols may also contain name_col — dedupe (order-preserving) so the
# output cannot carry the same column twice.
cols_to_export = list(dict.fromkeys(cols_to_export))
# Rows: by participant ID (when selected), then file name, in natural order.
result_sort_cols = list(dict.fromkeys(
    ([part_col_select] if part_col_select != "(None)" else []) + [name_col]))

# ==========================================
# 6. MAIN INTERFACE (TABS)
# ==========================================
# stlite: navigation and the two reference panels are already rendered above.

# --- TAB 2: DATA PREPROCESSING ---
with tab_trans:
    st.subheader("Preprocessing")
    st.markdown(
        "Preprocessing blocks run in the order shown, after Global Filters (sidebar). "
        "Use **New Column** blocks to derive new variables, **Missing Data Removal** to drop "
        "trials with NaN or zero values, and **Extreme Value Rejection** to discard trials "
        "outside an RT range."
    )
    st.caption("💡 Global Filters (minimum row count, loop filter) in the sidebar always run before these blocks.")

    _ops = [
        "Concatenate (A_B)",
        "Ratio (A / B)", "Multiplication (A * B)", "Sum (A + B)", "Difference (A - B)",
        "Log (Natural: ln A)", "Log (Base 10: log10 A)", "Square Root (sqrt A)", "Inverse (1 / A)", "Absolute Value (|A|)"
    ]
    _block_types = [*_NEW_COLUMN_TYPES, "Missing Data Removal", "Extreme Value Rejection"]
    _row_removal_types = {"Missing Data Removal", "Extreme Value Rejection"}

    output_names = {
        bid: output_column_name(st.session_state.get(f'tr_type_{bid}'), st.session_state.get(f'tr_name_{bid}'))
        for bid in st.session_state.trans_blocks
    }
    output_name_counts = Counter(output_names.values())
    n_blocks = len(st.session_state.trans_blocks)
    for idx, block_id in enumerate(st.session_state.trans_blocks):
        with st.expander(f"Preprocessing Block {idx + 1}", expanded=True):

            # ── Move up / down, delete ─────────────────────────────────────
            block_actions('trans_blocks', block_id, f"Preprocessing Block {idx + 1}", f"tr_del_{block_id}",
                          remove_trans_block, (block_id,),
                          moves=[("▲", f"tr_up_{block_id}", idx == 0, move_trans_block_up, "Move block up"),
                                 ("▼", f"tr_dn_{block_id}", idx == n_blocks - 1, move_trans_block_down,
                                  "Move block down")] if n_blocks > 1 else ())

            # ── Type selector ──────────────────────────────────────────────
            type_key = f"tr_type_{block_id}"
            block_type = st.selectbox(
                "Block type", _block_types, key=type_key,
                index=None, placeholder="Select block type…"
            )
            if block_id in unavailable_preprocessing:
                issue = unavailable_column_message(f"Preprocessing block {idx + 1}",
                                                   unavailable_preprocessing[block_id])
                preprocessing_issues.append(issue)
                st.warning(issue + " Restore the columns in an earlier block or change the selection.")
            new_name = output_names[block_id]
            if protected_name := _pipeline['protected_outputs'].get(block_id):
                issue = (f"Preprocessing block {idx + 1} targets the protected identity column "
                         f"{protected_name!r}. Choose a different new column name.")
                preprocessing_issues.append(issue)
                st.warning(issue)
            elif new_name and new_name in raw_cols:
                st.warning(f"⚠️ {new_name!r} already exists in the uploaded data. Choose a different name to avoid overwriting it.")
            elif new_name and output_name_counts[new_name] > 1:
                st.warning(f"⚠️ Another block also creates a column called {new_name!r}. Rename one to avoid a conflict.")

            # ── Block-type description ─────────────────────────────────────
            _descriptions = {
                "New Column — Shift Values": (
                    "Bring the value from a neighbouring trial into the current row. "
                    "A shift of +1 fetches the value from the previous trial; −1 fetches from the next. "
                    "Shift stays within each source file and, when a Participant ID Column is selected, within each participant. "
                    "The new column is immediately available in later blocks and in the analysis tabs."
                ),
                "New Column — Arithmetic": (
                    "Derive a new column from one or two existing columns using arithmetic "
                    "or logarithm operations. The new column is immediately available "
                    "in later blocks and in the analysis tabs."
                ),
                "New Column — Recode Values": (
                    "Create a new column by assigning values based on conditions. Each rule reads "
                    "*If* (a filter expression) → *Then* (what the new column gets). Rules are "
                    "evaluated in order and the first matching rule wins. Rows matching no rule "
                    "get the *Otherwise* value. With **Numbers and calculations**, an output can also "
                    "take values from columns, such as `score`, `5 - score` or `concat(C, D)`."
                ),
                "Missing Data Removal": (
                    "Remove entire trials (rows) where a selected column contains a missing "
                    "or unwanted value. Choose which values count as missing using the "
                    "checkboxes below."
                ),
                "New Column — Custom Formula": (
                    "Derive a new column using arithmetic, numeric comparisons, or maths functions. "
                    "For example, use `sqrt(col_a)` to take the square root of a column. "
                    "The new column is immediately available in later blocks and in the analysis tabs."
                ),
                "Extreme Value Rejection": (
                    "Remove entire trials (rows) where a reaction time column falls outside "
                    "a defined minimum–maximum range."
                ),
            }
            if block_type in _descriptions:
                st.caption(_descriptions[block_type])

            # ── SHIFT A COLUMN ─────────────────────────────────────────────
            if block_type == "New Column — Shift Values":
                k_name = f"tr_name_{block_id}"
                k_a    = f"tr_cola_{block_id}"
                k_amt  = f"tr_shift_amt_{block_id}"

                if k_name not in st.session_state: st.session_state[k_name] = ""
                if k_a    not in st.session_state: st.session_state[k_a]    = ""
                if k_amt  not in st.session_state: st.session_state[k_amt]  = 1

                opts_a = [""] + all_cols

                st.text_input("New Column Name", key=k_name, placeholder="e.g. prev_task",
                              help="Name for the new column. Avoid spaces.")

                st.selectbox("Column to Shift", retain_column_options(k_a, opts_a), key=k_a,
                             help="The column whose values will be shifted into the new column.")
                st.number_input("Shift Amount (+1 = previous trial, −1 = next trial)", step=1, key=k_amt,
                                help="Positive values look back. Negative values look forward.")
                if missing_ids := _pipeline['shift_missing_ids'].get(block_id):
                    st.warning(f"Shifted values are blank on {missing_ids:,} trial(s) with a missing participant ID.")


                preceding_types = [
                    st.session_state.get(f"tr_type_{bid}", "")
                    for bid in st.session_state.trans_blocks[:idx]
                ]
                if any(t in _row_removal_types for t in preceding_types):
                    st.warning(
                        "⚠️ A row-removal block precedes this Shift. The shift will be "
                        "computed on already-filtered data, which may alter N-1 trial "
                        "adjacency. Move this block above all Missing Data Removal and "
                        "Extreme Value Rejection blocks to avoid this."
                    )

            # ── CREATE NEW COLUMN ──────────────────────────────────────────
            elif block_type == "New Column — Arithmetic":
                k_name = f"tr_name_{block_id}"
                k_a    = f"tr_cola_{block_id}"
                k_op   = f"tr_op_{block_id}"
                k_b    = f"tr_b_{block_id}"

                if error := _pipeline['arithmetic_errors'].get(block_id):
                    issue = f"Preprocessing block {idx + 1} could not apply Arithmetic: {error}"
                    preprocessing_issues.append(issue)
                    st.warning(issue)

                if k_name not in st.session_state: st.session_state[k_name] = ""
                if k_a    not in st.session_state: st.session_state[k_a]    = ""
                if k_op   not in st.session_state: st.session_state[k_op]   = _ops[0]
                if k_b    not in st.session_state: st.session_state[k_b]    = ""

                opts_a = [""] + all_cols
                ensure_choice(k_op, _ops, _ops[0])
                is_unary = st.session_state[k_op] in _unary_ops

                st.text_input("New Column Name", key=k_name, placeholder="e.g. log_rt",
                              on_change=trim_arithmetic_name, args=(k_name,),
                              help="Francis trims leading and trailing whitespace when you edit this name.")
                if new_name != new_name.strip():
                    st.caption(f"This saved column name includes surrounding whitespace ({new_name!r}).")

                st.selectbox("Column A", retain_column_options(k_a, opts_a), key=k_a,
                             help="The primary column for the operation.")
                st.selectbox("Operator", _ops, key=k_op)

                if not is_unary:
                    opts_b = [""] + all_cols
                    st.selectbox("Column B", retain_column_options(k_b, opts_b), key=k_b,
                                 help="The secondary column for the operation.")


            # ── CONDITIONAL COLUMN ────────────────────────────────────────
            elif block_type == "New Column — Recode Values":
                k_name    = f"tr_name_{block_id}"
                k_rules   = f"tr_cond_rules_{block_id}"
                k_default = f"tr_cond_default_{block_id}"

                if k_rules not in st.session_state:
                    st.session_state[k_rules] = []

                st.text_input("New Column Name", key=k_name, placeholder="e.g. switch_rep",
                              help="Name for the new column. Avoid spaces.")
                output_type_key = f"tr_cond_output_type_{block_id}"
                ensure_choice(output_type_key, ['Text', 'Number'], 'Text')
                # The saved values stay 'Text' / 'Number', so settings files keep working.
                st.selectbox(
                    "Output values", ['Text', 'Number'], key=output_type_key,
                    format_func=RECODE_OUTPUT_MODES.get, help=RECODE_OUTPUT_HELP,
                )
                numbers_mode = st.session_state[output_type_key] == 'Number'
                st.caption(RECODE_OUTPUT_CAPTIONS[st.session_state[output_type_key]])
                if recode_error := _pipeline['recode_errors'].get(block_id):
                    kind, error = recode_error
                    issue = (f"Preprocessing block {idx + 1} has an invalid output. {error}"
                             if kind == "number" else
                             f"Preprocessing block {idx + 1} can't create its column. {error} "
                             "The analysis waits until the rule is corrected.")
                    preprocessing_issues.append(issue)
                    st.warning(issue)
                elif counts := _pipeline['formula_infinities'].get(block_id):
                    st.warning(formula_infinity_message(*counts, RECODE_INFINITY_SOURCE)
                               + " Infinite values can affect later calculations.")

                st.markdown("**Rules** *(evaluated in order — first match wins)*")
                rule_ids = st.session_state[k_rules]
                if rule_ids:
                    hc1, hc2, hc3 = st.columns([4, 3, 1])
                    hc1.caption("If (condition)")
                    hc2.caption("Then (value or calculation)" if numbers_mode else "Then (label)")
                for rule_id in rule_ids:
                    k_cond = f"tr_cond_cond_{rule_id}"
                    k_val  = f"tr_cond_val_{rule_id}"
                    if k_cond not in st.session_state:
                        st.session_state[k_cond] = ""
                    if k_val not in st.session_state:
                        st.session_state[k_val] = ""
                    rc1, rc2, rc3 = st.columns([4, 3, 1])
                    with rc1:
                        st.text_input("If", key=k_cond,
                                      placeholder="e.g. task == prev_task",
                                      label_visibility="collapsed")
                    with rc2:
                        st.text_input("Then", key=k_val,
                                      placeholder="e.g. 5 - score" if numbers_mode else "e.g. repeat",
                                      label_visibility="collapsed")
                    with rc3:
                        st.button("✕", key=f"tr_cond_rm_{rule_id}",
                                  on_click=remove_cond_rule, args=(block_id, rule_id),
                                  help="Remove this rule")

                if not rule_ids:
                    st.caption("No rules yet — add one below.")

                st.button("＋ Add Rule", key=f"tr_cond_add_{block_id}",
                          on_click=add_cond_rule, args=(block_id,))
                st.text_input("Otherwise (if no rule matches)", key=k_default,
                              placeholder="e.g. score" if numbers_mode else "e.g. switch",
                              help="Value assigned to every row that does not match any rule above. "
                                   "With Numbers and calculations it can also come from columns, e.g. `score`.")


            # ── CUSTOM FORMULA ────────────────────────────────────────────
            elif block_type == "New Column — Custom Formula":
                k_name    = f"tr_name_{block_id}"
                k_formula = f"tr_formula_{block_id}"

                if k_name    not in st.session_state: st.session_state[k_name]    = ""
                if k_formula not in st.session_state: st.session_state[k_formula] = ""

                st.text_input("New Column Name", key=k_name, placeholder="e.g. harmonic_mean",
                              help="Name for the new column. Avoid spaces.")

                st.text_input(
                    "Formula",
                    key=k_formula,
                    placeholder="e.g. (2 * col_a * col_b) / (col_a + col_b)",
                    help=(
                        "Use column names, numbers, arithmetic (+, -, *, /, //, %, **), and numeric comparisons. "
                        f"Supported functions take one argument ({', '.join(_FORMULA_MATH_FUNCTIONS)}). "
                        "PsychoPy column names with dots are converted to underscores "
                        "(e.g. resp.rt → resp_rt)."
                    ),
                )
                st.caption("💡 PsychoPy column names with dots become underscores — `resp.rt` is `resp_rt` here.")

                formula_err = st.session_state.get(f"_formula_err_{block_id}")
                if formula_err:
                    issue = f"Preprocessing block {idx + 1} could not apply Custom Formula: {formula_err}"
                    preprocessing_issues.append(issue)
                    st.warning(issue)
                elif counts := _pipeline['formula_infinities'].get(block_id):
                    st.warning(formula_infinity_message(*counts) + " Infinite values can affect later calculations.")


            # ── MISSING DATA REMOVAL ───────────────────────────────────────
            elif block_type == "Missing Data Removal":
                fm_key = f"tr_miss_fm_{block_id}"
                if fm_key not in st.session_state:
                    st.session_state[fm_key] = has_rt
                filter_rt = st.checkbox("Show only RT columns", key=fm_key, disabled=not has_rt,
                                        help="If checked, only columns ending in .rt or _rt are shown.")
                m_opts = rt_candidates if (filter_rt and rt_candidates) else all_cols

                mc_key = f"tr_miss_cols_{block_id}"
                st.multiselect(
                    "Columns to check", retain_column_options(mc_key, m_opts, multiple=True), key=mc_key,
                    help="Select one or more columns. A trial is removed if the condition below is met for ANY of them."
                )

                st.markdown("**Remove trials where the column value is:**")

                nan_key = f"tr_miss_nan_{block_id}"
                if nan_key not in st.session_state: st.session_state[nan_key] = True
                st.checkbox("NaN (missing)", key=nan_key,
                            help="Remove trials where the value is absent (NaN).")

                zero_key = f"tr_miss_zero_{block_id}"
                if zero_key not in st.session_state: st.session_state[zero_key] = False
                st.checkbox("Zero (0)", key=zero_key,
                            help="Remove trials where the value is exactly 0. Useful for RT columns where 0 is physically impossible.")

                other_cb_key = f"tr_miss_other_cb_{block_id}"
                if other_cb_key not in st.session_state: st.session_state[other_cb_key] = False
                use_other = st.checkbox("Other value(s)", key=other_cb_key)

                if use_other:
                    other_key = f"tr_miss_other_{block_id}"
                    if other_key not in st.session_state: st.session_state[other_key] = ""
                    st.text_input(
                        "Values to treat as missing (comma-separated)",
                        key=other_key,
                        placeholder="e.g. 999, -1, missing",
                        help=(
                            "Enter values separated by commas, e.g. `999, -1, missing`. "
                            "Numbers are matched numerically; text is matched exactly as written — "
                            "do not add quotes around text values."
                        )
                    )

                count_info = st.session_state.get(f"_pp_count_{block_id}")
                if count_info:
                    n_before, n_after = count_info
                    st.caption(f"{n_before - n_after:,} trial(s) removed · {n_after:,} remaining")


            # ── EXTREME VALUE REJECTION ────────────────────────────────────
            elif block_type == "Extreme Value Rejection":
                fe_key = f"tr_ext_fe_{block_id}"
                if fe_key not in st.session_state:
                    st.session_state[fe_key] = has_rt
                filter_rt_e = st.checkbox("Show only RT columns", key=fe_key, disabled=not has_rt,
                                          help="If checked, only columns ending in .rt or _rt are shown.")
                ex_opts = rt_candidates if (filter_rt_e and rt_candidates) else all_cols

                ec_key = f"tr_ext_col_{block_id}"
                # index=None: without it the selectbox auto-selects the first
                # column, silently arming the block (with the default 0.15-4.0
                # range) on the next rerun, before the user has chosen anything.
                st.selectbox("RT Column", retain_column_options(ec_key, ex_opts), key=ec_key,
                             index=None, placeholder="Choose option",
                             help="Trials where this column falls outside the Min/Max range will be removed.")

                min_key = f"tr_ext_min_{block_id}"
                max_key = f"tr_ext_max_{block_id}"
                if min_key not in st.session_state: st.session_state[min_key] = 0.15
                if max_key not in st.session_state: st.session_state[max_key] = 4.0
                # Narrow column keeps the number inputs compact (absolute width not possible via CSS)
                c_narrow, _ = st.columns([1, 2])
                c_narrow.number_input("Min RT", step=0.05, key=min_key,
                                      help="Trials faster than this value will be discarded.")
                c_narrow.number_input("Max RT", step=0.1, key=max_key,
                                      help="Trials slower than this value will be discarded.")

                count_info = st.session_state.get(f"_pp_count_{block_id}")
                if count_info:
                    n_before, n_after = count_info
                    st.caption(f"{n_before - n_after:,} trial(s) removed · {n_after:,} remaining")


    st.button("(+) Add New Block", on_click=add_trans_block)

    stage = 'Preprocessing blocks'
    for message in exclusion_messages(stage, data_retention['excluded'][stage], limit=20):
        st.warning(message)

    st.markdown("---")
    # Two-step download: serializing the full preprocessed dataset is expensive,
    # so the CSV is built only when the user asks for it rather than on every
    # rerun. The bytes are frozen together with a signature of everything that
    # determines df_main_process;
    # when the pipeline changes, the snapshot is dropped (freeing the memory)
    # and the button reverts from "Download" to "Prepare". Unlike the analysis
    # export there is no drift warning — a stale intermediate dataset has no
    # archival value, so invalidation is the safer behaviour.
    _pp_sig = json.dumps(
        [st.session_state.get("_last_parsed_sig"), use_min_rows, min_row_count,
         selected_loop_names, preprocessing_report, actual_group_col],  # stlite: counts depend on grouping
        default=str, sort_keys=True,
    )
    _pp_snap = st.session_state.get('_preproc_snapshot')
    if _pp_snap and (preprocessing_issues or _pp_snap['signature'] != _pp_sig):
        st.session_state.pop('_preproc_snapshot', None)
        _pp_snap = None

    if _pp_snap is None:
        # Placeholder so the button can be swapped for the download button
        # within the same rerun after a click.
        _prep_slot = st.empty()
        prepare_clicked = _prep_slot.button(
            "⚙️ Prepare Preprocessed Data (.csv)",
            key="prep_preprocessed",
            disabled=bool(preprocessing_issues),
            help="Builds a CSV of the dataset after all global filters and preprocessing "
                 "blocks have been applied. The download button appears when the file is ready."
        )
        if prepare_clicked and not preprocessing_issues:
            _now = datetime.datetime.now()
            _pp_snap = {
                'csv': await run_with_progress(csv_steps(df_main_process),
                                               "cancel_preprocessed", cancel_preprocessed),  # stlite
                'ts': _now.strftime('%Y-%m-%d_%H-%M-%S'),
                'display_time': _now.strftime('%H:%M:%S'),
                'signature': _pp_sig,
            }
            st.session_state._preproc_snapshot = _pp_snap
            _prep_slot.empty()
            st.success("✅ Preprocessed data is ready to download.")  # stlite
            st.set_page_config(page_title="✅ Data ready · Francis")

    if _pp_snap:
        st.download_button(
            "⬇️ Download Preprocessed Data (.csv)",
            _pp_snap['csv'],
            f"francis_preprocessed_data_{_pp_snap['ts']}.csv",
            "text/csv",
            key="dl_preprocessed", on_click="ignore",  # stlite
            help="Downloads the dataset after all global filters and preprocessing blocks have been applied."
        )
        st.caption(f"Prepared at {_pp_snap['display_time']}")

# --- TAB 2: RT ANALYSIS ---
# --- SUMMARY-MEASURE TABS ---
# One block layout for every tab that summarises a column per condition. A
# spec says which parts a tab shows. Widget keys start with the tab's prefix,
# so the original tab keeps its original keys (rt_…) and saved settings.
AVERAGES_SPEC = {
    'prefix': 'rt', 'blocks': 'rt_blocks', 'title': "Averages",
    'intro': "Mean or median of a column per condition, e.g. mean RT.",
    'block_label': "Averages block", 'busy': "Preparing averages preview…",
    'measures': ["Mean", "Median"], 'counts': False,
    'rt_only': True,   # "Show only RT columns" starts ticked: averages are mostly RTs
}
SUMS_SPEC = {
    'prefix': 'sum', 'blocks': 'sum_blocks', 'title': "Sums",
    'intro': "Sum of a column per condition, e.g. points or questionnaire scores.",
    'block_label': "Sums block", 'busy': "Preparing sums preview…",
    'measures': ["Sum"], 'counts': False,
    'rt_only': False,  # sums are mostly points or scores, not RTs
}
COUNTS_SPEC = {
    'prefix': 'count', 'blocks': 'count_blocks', 'title': "Counts",
    'intro': "Number of trials per condition, e.g. how often each response option was chosen.",
    'block_label': "Counts block", 'busy': "Preparing counts preview…",
    'measures': ["Count"], 'counts': True,
}
SUMMARY_SPECS = (AVERAGES_SPEC, SUMS_SPEC, COUNTS_SPEC)
# Proportions has its own block layout; these are the parts its preview needs.
PROPORTIONS_SPEC = {
    'prefix': 'err', 'title': "Proportions",
    'block_label': "Proportions block", 'busy': "Preparing proportions preview…",
}


def add_summary_block(blocks_key):
    st.session_state[blocks_key].append(str(uuid.uuid4()))


def remove_summary_block(blocks_key, block_id):
    remove_block(blocks_key, block_id)


def summary_block(spec, idx, block_id, name_tracker, configs, issues, notes):
    """Draw one analysis block; append its conditions to configs, any
    problems to issues and units its filter can't be applied to (while listing
    conditions) to notes (all three lists belong to the tab)."""
    p = spec['prefix']
    blocks_key = spec['blocks']
    with st.expander(f"Analysis Block {idx + 1}", expanded=True):
        block_actions(blocks_key, block_id, f"{spec['title']} Analysis Block {idx + 1}", f"{p}_del_{block_id}",
                      remove_summary_block, (blocks_key, block_id))

        # === Define Conditions ===
        st.markdown('##### Define Conditions')
        grp_key = f"{p}_grp_{block_id}"
        group_cols = st.multiselect(
            "Select columns to split the summary measure into separate conditions",
            condition_options(grp_key, all_cols),
            key=grp_key, on_change=exclusive_none, args=(grp_key,),
            help="Select '(None)' to compute a single summary across all data, without splitting by condition. "
                 "(None) and columns can't be combined: choosing one clears the other."
        )
        include_col_names = st.checkbox(
            "Include column names in output",
            key=f"{p}_inc_col_{block_id}",
            help="Useful when condition values are numbers. E.g., 'accuracy0' instead of just '0'."
        )

        dv_key = f"{p}_dv_{block_id}"
        counts = spec['counts']
        if counts:
            # === Trials to Count ===
            st.markdown('---')
            st.markdown('##### Trials to Count')
            dv_col = st.selectbox(
                "Count only trials with a value in",
                retain_column_options(dv_key, [NO_DV, *all_cols]), key=dv_key,
                format_func=lambda c: "(None) – count all trials" if c == NO_DV else c,
                help="Leave at (None) to count every trial. Choose a column to count only the "
                     "trials with a value in it — e.g. an RT column, to count trials with a response.")
            st.caption("To count how often each value of a column occurs (e.g. each response "
                       "option), select that column under Define Conditions.")
        else:
            # === Select Dependent Variable ===
            st.markdown('---')
            st.markdown('##### Select Dependent Variable')
            filt_key = f"{p}_filt_{block_id}"
            if filt_key not in st.session_state:
                st.session_state[filt_key] = spec['rt_only'] and len(rt_candidates) > 0
            filter_dv = st.checkbox(
                "Show only RT columns (`.rt` / `_rt`)",
                key=filt_key,
                disabled=not rt_candidates
            )
            dv_opts = rt_candidates if (filter_dv and rt_candidates) else all_cols
            if st.session_state.get(dv_key) == NO_DV:
                st.session_state.pop(dv_key)  # only the Counts tab counts without a column
            dv_col = st.selectbox("Select column with the dependent variable",
                                  retain_column_options(dv_key, dv_opts), key=dv_key,
                                  index=None, placeholder="Choose option")
            if dv_col and not preprocessing_issues and dv_col in df_main_process.columns:
                if dv_col not in dv_kind_cache:
                    dv_kind_cache[dv_col] = dv_kind(df_main_process[dv_col])
                kind = dv_kind_cache[dv_col]
                if kind in ('none', 'empty'):
                    what = "has no numeric values" if kind == 'none' else "is empty"
                    st.warning(f"Column `{dv_col}` {what}, so the "
                               f"{' or '.join(m.lower() for m in spec['measures'])} will be empty. "
                               "To count trials or responses, use the Counts tab.")
        no_dv = dv_col == NO_DV

        # === Exclude Trials from Analysis ===
        st.markdown('---')
        st.markdown('##### Exclude Trials from Analysis')
        st.markdown(
            '<p style="font-size:0.875rem;opacity:0.85;max-width:680px;margin:0 0 0.4rem 0;">'
            + ('Use the trial filter to count only specific trials, e.g. '
               '<code>key_resp_corr == 1</code> for correct trials. '
               if counts else
               'Use “Exclude error trials”, the trial filter and outlier rejection to remove specific '
               'trials from the analysis. Error trials and the trial filter are always removed before '
               'outlier rejection runs. ')
            + 'Use “Condition Name Suffix” to add a short label to the output column names '
            '(e.g. <code>_no_error_trials</code>).</p>',
            unsafe_allow_html=True
        )
        subsection_divider()
        st.markdown('###### Trial Filter')
        corr_col, exclude_errors, error_filt = '', False, ''
        if not counts:
            corr_col = matching_corr_col(dv_col, all_cols)
            err_key = f"{p}_excl_err_{block_id}"
            if err_key not in st.session_state:
                st.session_state[err_key] = False
            exclude_errors = st.checkbox(
                "Exclude error trials", key=err_key,
                # A ticked box stays editable (e.g. from a loaded configuration)
                # so it can be unticked when no accuracy column matches.
                disabled=not corr_col and not st.session_state[err_key],
                help="Removes trials whose accuracy value is 0, using the PsychoPy accuracy column that "
                     "matches the dependent variable (e.g. `key_resp_corr` for `key_resp_rt`). "
                     "Equivalent to adding `key_resp_corr != 0` to the trial filter; a 0 stored as text "
                     "(when some trials hold text in that column) is removed too."
            )
            if corr_col:
                st.caption(f"Removes trials where `{corr_col}` is 0.")
            elif not exclude_errors:
                st.caption("PsychoPy shortcut: available when the dependent variable ends in `_rt` and a "
                           "matching `_corr` column exists (e.g. `key_resp_rt` and `key_resp_corr`). For "
                           "other data, use the trial filter below, e.g. `accuracy == 1`.")
            error_filt = (error_trial_filter(corr_col, df_main_process.get(corr_col))
                          if exclude_errors and corr_col else '')
        extra_filt = st.text_area(
            "Use Pandas query syntax to filter trials",
            key=f"{p}_filt_txt_{block_id}",
            placeholder="(Optional)",
            height=80,
            help="Apply a pandas query filter before calculating the summary measure. Examples: `key_resp_corr == 1` or `trials_thisN >= 4`."
        )
        extra_filt = extra_filt.strip().replace('\n', ' ')
        # What the analysis applies: identical to typing the error filter into the box.
        block_filt = combine_filters(error_filt, extra_filt)
        if (block_filt and not preprocessing_issues and group_cols
                and not filter_expression_issue('', extra_filt)
                and all(c in df_main_process.columns for c in group_cols if c != "(None)")):
            _summary = filter_summary(_unit_filter_cache, extra_filt, group_cols, summary_unit,
                                      error_expr=error_filt)
            if _summary:
                st.caption(_summary)
        do_outlier = False
        outlier_scope, outlier_method, outlier_thresh = "Per Condition", "Standard Deviation (SD)", 2.5
        if not counts:
            subsection_divider()
            st.markdown('###### Outlier Rejection')
            out_key = f"{p}_out_en_{block_id}"
            if out_key not in st.session_state:
                st.session_state[out_key] = False
            do_outlier = st.checkbox("Enable outlier rejection", key=out_key)

        if do_outlier:
            with st.container(border=True):
                osc_key = f"{p}_out_sc_{block_id}"
                outlier_scope = st.radio(
                    "Scope", ["Per Condition", "Global (Participant Level)"], key=osc_key,
                    help="Per Condition: outliers are identified within each condition separately.\nGlobal: outliers are identified across all of the participant's valid trials for this dependent variable."
                )
                om_key = f"{p}_out_mt_{block_id}"
                outlier_method = st.selectbox("Method", ["Standard Deviation (SD)", "Median Absolute Deviation (MAD)", "Double MAD", "Percentage Trimming"], key=om_key)
                # The deviation-multiplier methods (SD/MAD/Double MAD) share
                # one key — same unit, same bounds. Percentage Trimming uses
                # its own key: its threshold is a percent (1–49.9), and
                # sharing the key crashed when a stored multiplier violated
                # the percent bounds (e.g. SD 0.5 → switch to Trimming,
                # min 1.0). Separate keys also mean each unit family keeps
                # its own setting across method switches.
                ot_key = f"{p}_out_th_{block_id}"
                if ot_key not in st.session_state:
                    st.session_state[ot_key] = 2.5
                if outlier_method == "Standard Deviation (SD)":
                    outlier_thresh = st.number_input("Threshold (SDs)", min_value=0.1, step=0.5, key=ot_key)
                elif outlier_method in ["Median Absolute Deviation (MAD)", "Double MAD"]:
                    outlier_thresh = st.number_input("Threshold (MADs)", min_value=0.1, step=0.5, key=ot_key)
                elif outlier_method == "Percentage Trimming":
                    trim_key = f"{p}_out_trim_{block_id}"
                    if trim_key not in st.session_state:
                        st.session_state[trim_key] = 20.0
                    outlier_thresh = st.number_input("Percent to Trim (each end)", min_value=1.0, max_value=49.9, step=0.5, key=trim_key)
                if outlier_scope.startswith("Global"):
                    if extra_filt and error_filt:
                        st.info(f"ℹ️ Global bounds will be calculated from correct trials matching the Trial Filter (`{extra_filt}`), not from all of the participant's valid trials.")
                    elif extra_filt:
                        st.info(f"ℹ️ Global bounds will be calculated from trials matching the Trial Filter (`{extra_filt}`), not from all of the participant's valid trials.")
                    elif error_filt:
                        st.info("ℹ️ Global bounds will be calculated from the participant's correct trials, not from all of their valid trials.")
                    else:
                        st.info("ℹ️ Global bounds will be calculated from all of the participant's valid trials for this dependent variable.")

        subsection_divider()
        st.markdown('###### Condition Name Suffix')
        suffix_val = st.text_input(
            "Append a short label to all output column names for this analysis block (e.g. `_no_errors`).",
            key=f"{p}_suf_{block_id}",
            placeholder="(Optional)"
        )

        # === Summary Measure ===
        measure = spec['measures'][0]
        if len(spec['measures']) > 1:
            st.markdown('---')
            st.markdown('##### Summary Measure')
            meas_key = f"{p}_meas_{block_id}"
            if st.session_state.get(meas_key) not in (None, *spec['measures']):
                st.session_state.pop(meas_key)  # e.g. Sum or Count from an older session
            measure = st.selectbox(
                "What summary measure should be computed on the values in the DV?",
                spec['measures'], key=meas_key)
        elif not counts:
            st.markdown('---')
            st.markdown('##### Minimum Trials')
        if measure in ("Mean", "Median"):
            z_key = f"{p}_excl_zero_{block_id}"
            if z_key not in st.session_state:
                st.session_state[z_key] = True
            exclude_zero_dv = st.checkbox(
                "Exclude trials where the DV is 0",
                key=z_key,
                help="Runs before outlier rejection. Keep this ticked for raw RT columns, "
                     "where an RT of 0 indicates a recording artifact. Untick it if 0 is a "
                     "meaningful value for your dependent variable (e.g. difference scores, "
                     "or log values — ln of an RT of exactly 1 s is 0). Trials with NaN are "
                     "always excluded; negative values are always included."
            )
            ms_key = f"{p}_ms_{block_id}"
            if ms_key not in st.session_state:
                st.session_state[ms_key] = False
            convert_ms = st.checkbox("Convert s to ms", key=ms_key)
        else:
            exclude_zero_dv = True
            convert_ms = False
        block_min_trials = 1  # not used for Count: a condition without trials is 0
        if not counts:
            min_tr_key = f"{p}_min_tr_{block_id}"
            if min_tr_key not in st.session_state:
                st.session_state[min_tr_key] = 1
            block_min_trials = st.number_input(
                "Minimum trials per condition",
                min_value=1,
                key=min_tr_key,
                help="If the number of valid trials (after filtering and outlier rejection) in a condition falls below this value, the result is set to NaN."
            )


        # === Conditions Preview ===
        block_label = f"{spec['block_label']} {idx + 1}"
        missing = missing_analysis_columns(group_cols, dv_col, all_cols)
        if missing:
            issue = unavailable_column_message(block_label, missing)
            issues.append(issue)
            st.warning(issue + " Restore the columns in preprocessing or change the selection.")
        # A fresh block stays inactive; choosing a column or entering a filter
        # starts it (in every tab), so it can't be left out of the export
        # without a warning.
        elif group_cols or (dv_col and (not counts or dv_col != NO_DV)) or extra_filt:
            if not dv_col or not group_cols:
                selection = ("a dependent variable and grouping columns or (None)" if not dv_col and not group_cols
                             else "a dependent variable" if not dv_col else "grouping columns or (None)")
                issue = f"{block_label} is incomplete. Select {selection}."
                issues.append(issue)
                st.warning(issue)
            elif exclude_errors and not corr_col:
                issue = (f"{block_label} has Exclude error trials ticked, but there is no accuracy "
                         f"column matching `{dv_col}`. Untick it or choose another dependent variable.")
                issues.append(issue)
                st.warning(issue)
            elif expression_issue := filter_expression_issue(block_label, extra_filt):
                issues.append(expression_issue)
                st.warning(expression_issue)
            elif not preprocessing_issues and (selection := block_selection(_unit_filter_cache, block_filt)) \
                    and (selection_problem := selection_issue(
                        block_label, block_filt, selection, _unit_filter_cache, summary_unit,
                        grouped="(None)" not in group_cols, errors=bool(error_filt), text=bool(extra_filt)))[0]:
                issues.append(selection_problem[0])
                st.warning(selection_problem[0])
            elif not preprocessing_issues:
                if block_filt and selection is not None and selection_problem[1]:
                    st.warning(selection_problem[1])
                # Build this block's configs atomically: collect into a local
                # list and commit to the shared list only on success, so a
                # mid-build failure can never leave a partial block in the
                # export. The name-dedup tracker is restored on failure for
                # the same reason.
                block_configs = []
                _tracker_backup = dict(name_tracker)
                try:
                    # Counting all trials: names end in just "_count" (e.g. "a_count").
                    dv_part = [] if no_dv else [clean_col_name(dv_col)]
                    nan_cols_to_show = []

                    def unique_name(base_name):
                        if suffix_val:
                            base_name += suffix_val
                        return allocate_output_name(name_tracker, base_name, SUMMARY_DETAIL_SUFFIXES)

                    shared = {
                        "Dependent_Var": dv_col, "Measure": measure,
                        "Extra_Logic": block_filt,
                        "Text_Filter": extra_filt, "Error_Filter": error_filt,
                        "convert_to_ms": convert_ms, "exclude_zero_dv": exclude_zero_dv,
                        "enable_outliers": do_outlier,
                        "outlier_scope": outlier_scope, "outlier_method": outlier_method, "outlier_thresh": outlier_thresh,
                        "min_trials": block_min_trials, "suffix": suffix_val,
                        "block_num": idx + 1,
                    }
                    if "(None)" in group_cols:
                        block_configs.append({
                            "Condition_Name": unique_name('_'.join([*dv_part, measure.lower()])),
                            "Filter_Logic": block_filt, "Factor_Logic": "", **shared,
                            "group_cols": [], "row_values": {}
                        })
                    else:
                        # The conditions come from the trials the filter keeps, judged
                        # on each participant's (or file's) own trials as in the
                        # calculation. Without a filter, from all trials.
                        if block_filt and selection is not None:
                            values, discovery_failed, fully_failed = filtered_condition_values(
                                _unit_filter_cache, group_cols, block_filt, selection)
                        else:
                            values, discovery_failed, fully_failed = (
                                df_main_process[group_cols].drop_duplicates(), {}, set())
                        combs = sort_combs(values, group_cols)
                        nan_mask = combs.isnull().any(axis=1)
                        nan_combs = combs[nan_mask]
                        combs = combs[~nan_mask]

                        # Refuse before the per-condition work, not after.
                        if len(combs) > MAX_CONDITIONS_PER_BLOCK:
                            raise _TooManyConditions(len(combs))
                        if combs.empty:
                            raise _NoConditions(empty_block_issue(
                                block_label, block_filt, selection if block_filt else None, fully_failed,
                                _unit_filter_cache, summary_unit, group_cols,
                                errors=bool(error_filt), text=bool(extra_filt)))

                        for col in group_cols:
                            if not nan_combs.empty and nan_combs[col].isnull().any():
                                nan_cols_to_show.append(col)

                        for _, row in combs.iterrows():
                            name_parts = [format_col_val_label(c, row[c]) if include_col_names else format_val_for_name(row[c]) for c in group_cols]
                            final_name = unique_name('_'.join([*name_parts, *dv_part, measure.lower()]))
                            # Backtick the column (PsychoPy enforces identifier-safe
                            # names, but other tools' output may not be — e.g. a
                            # column named 2back) and escape the value properly.
                            parts = [f"`{col}` == {fmt_query_value(row[col])}" for col in group_cols]
                            base_logic = " and ".join(parts)
                            final_logic = f"({base_logic}) and ({block_filt})" if block_filt else base_logic
                            block_configs.append({
                                "Condition_Name": final_name, "Filter_Logic": final_logic,
                                "Factor_Logic": base_logic, **shared,
                                "group_cols": group_cols,
                                "row_values": {col: row[col] for col in group_cols}
                            })

                    configs.extend(block_configs)
                    if "(None)" not in group_cols and discovery_failed:
                        notes.append(discovery_note(idx + 1, block_filt, extra_filt, discovery_failed,
                                                    _unit_filter_cache))
                    if block_configs:
                        preview_df = pd.DataFrame(block_configs)[["Condition_Name", "Filter_Logic", "Dependent_Var"]]
                        st.dataframe(
                            preview_df.replace({"Filter_Logic": {"": "All trials"}}),
                            width="stretch", hide_index=True
                        )
                    else:
                        st.caption("No conditions to preview — no value combinations remain (check the trial filter and missing values).")
                    if nan_cols_to_show:
                        nan_labels = [f"`{col} == nan`" for col in nan_cols_to_show]
                        st.caption(f"Conditions not included (column contains missing values): {', '.join(nan_labels)}")
                except Exception as error:
                    name_tracker.clear()
                    name_tracker.update(_tracker_backup)
                    issue = condition_build_issue(block_label, error)
                    issues.append(issue)
                    st.warning(issue)


async def summary_tab(spec, name_tracker):
    """Draw a summary-measure tab; return its conditions and block issues.
    name_tracker is shared by all analysis tabs (see analysis_names)."""
    st.subheader(spec['title'])
    st.markdown(spec['intro'])  # body text: a caption is small and light grey
    configs, issues, notes = [], [], []
    for idx, block_id in enumerate(st.session_state[spec['blocks']]):
        summary_block(spec, idx, block_id, name_tracker, configs, issues, notes)

    st.button(" (+) Add New Analysis Block", key=f"{spec['prefix']}_add_btn",
              on_click=add_summary_block, args=(spec['blocks'],))
    await preview_results(spec, configs, issues, notes, summary_steps)
    return configs, issues, notes


def summary_steps(configs):
    """(results, outcomes list, funnels) for a summary-measure tab, like
    proportions_steps."""
    results, outcomes = yield from analyze_blocks_steps(
        df_main_process, configs, actual_group_col, cols_to_export, glob_settings, mode="RT",
        name_col=name_col, selection_cache=_unit_filter_cache)
    funnel = st.session_state.get("_trial_funnel_RT")
    return results, [outcomes], [funnel] if funnel else []


async def preview_results(spec, configs, issues, notes, steps, mode="RT"):
    """▶ Preview Results, and the tab's latest preview below it.

    Any click that reruns the script (e.g. a preview in another tab) redraws
    the page, so the preview is kept and drawn again until the data, the
    preprocessing, the grouping, the reporting settings or this tab's
    conditions change (output names included: the tabs share them)."""
    st.markdown("---")
    st.caption("Click 'Preview Results' to display the result below. Use 'Run Analysis & Prepare Downloads' in the sidebar to prepare the analysis ZIP.")
    blocked = bool(preprocessing_issues or issues)
    clicked = st.button("▶ Preview Results", key=f"{spec['prefix']}_preview_btn", disabled=blocked)
    key = f"_preview_{spec['prefix']}"
    signature = json.dumps([_pp_sig, cols_to_export, result_sort_cols, glob_settings, configs],
                           default=str, sort_keys=True)
    if clicked or blocked or st.session_state.get(key, {}).get('signature') != signature:
        st.session_state.pop(key, None)
    if clicked and not blocked and configs:
        # stlite: same fast/fallback calculation with Paco-style Cancel.
        try:
            res_df, outcomes, funnels = await run_with_progress(
                steps(configs), f"cancel_{spec['prefix']}_preview", cancel_analysis, busy_message=spec['busy'])
        except MemoryError:
            st.error(OUT_OF_MEMORY)
        else:
            for item in outcomes:
                item.tab = spec['title']
            outcomes[0].add_discovery(notes)
            names = [c['Condition_Name'] for c in configs]
            failed_everywhere = {item['condition'] for o in outcomes for item in o.blocking()}
            st.session_state[key] = {
                'signature': signature, 'outcomes': outcomes, 'funnels': funnels,
                # A table in which every result failed would only show blanks.
                'table': None if failed_everywhere.issuperset(names)
                         else arrange_results(res_df, cols_to_export, names, result_sort_cols)}
    if key in st.session_state:
        show_preview(st.session_state[key], mode, spec['block_label'])


def show_preview(preview, mode, block_label):
    """The tab's results, the calculation's messages and the trial summaries
    (Proportions: one outcomes ledger and trial summary per data set)."""
    for outcomes in preview['outcomes']:
        show_notices(outcomes)
    if preview['table'] is not None:
        st.dataframe(preview['table'], width="stretch")
    if not show_outcomes(preview['outcomes'], summary_unit):
        for funnel in preview['funnels']:
            st.caption(funnel_summary(funnel, mode, summary_unit, glob_settings['show_counts'], label=block_label))


# Output names are unique across the whole analysis: the four tabs share one
# tracker, filled in tab order, and it starts with the columns every results
# row already has (identity, metadata, global trial counts). A condition named
# like one of these gets a numbered name instead of overwriting it, and two tabs
# can't produce the same column (which the merge would rename to _x/_y).
dv_kind_cache = {}  # column -> dv_kind() on the preprocessed data, for this rerun
analysis_names = {name: 1 for name in dict.fromkeys(
    [actual_group_col, name_col, *cols_to_export, *GLOBAL_COUNT_COLS])}

with tab_rt:
    rt_preview_configs, rt_issues, rt_notes = await summary_tab(AVERAGES_SPEC, analysis_names)

# --- TAB 3: ERROR ANALYSIS ---
with tab_err:
    st.subheader("Proportions")
    st.markdown("Percentage of trials per condition, e.g. error rates or accuracy.")
    err_preview_configs = []
    err_name_tracker = analysis_names
    err_issues = []
    err_notes = []  # units the filter can't be applied to while listing conditions

    for idx, block_id in enumerate(st.session_state.err_blocks):
        with st.expander(f"Analysis Block {idx + 1}", expanded=True):
            block_actions('err_blocks', block_id, f"Proportions Analysis Block {idx + 1}", f"err_del_{block_id}",
                          remove_err_block, (block_id,))

            # === Define Conditions ===
            st.markdown('##### Define Conditions')
            grp_key = f"err_grp_{block_id}"
            groups = st.multiselect(
                "Select columns to split the error rate into separate conditions",
                condition_options(grp_key, all_cols),
                key=grp_key, on_change=exclusive_none, args=(grp_key,),
                help="Select '(None)' to compute a single error rate across all data, without splitting by condition. "
                 "(None) and columns can't be combined: choosing one clears the other."
            )
            include_col_names = st.checkbox(
                "Include column names in output",
                key=f"err_inc_{block_id}",
                help="Useful when condition values are numbers. E.g., 'block1' instead of just '1' when analysing accuracies for each block."
            )

            # === Select Target Column ===
            st.markdown('---')
            st.markdown('##### Select Target Column')
            _err_filt_key = f"err_filt_{block_id}"
            if _err_filt_key not in st.session_state:
                st.session_state[_err_filt_key] = (len(corr_candidates) > 0)
            filter_only_corr = st.checkbox(
                "Show only accuracy columns (`.corr` / `_corr`)",
                key=_err_filt_key,
                disabled=not corr_candidates
            )
            tgt_opts = corr_candidates if (filter_only_corr and corr_candidates) else all_cols
            tc_key = f"err_col_{block_id}"
            target_col = st.selectbox(
                "Select column with accuracy values",
                retain_column_options(tc_key, tgt_opts),
                key=tc_key,
                index=None,
                placeholder="Choose option"
            )

            # === Define Ratio ===
            st.markdown('---')
            st.markdown('##### Define Ratio')
            st.markdown(
                '<p style="font-size:0.875rem;opacity:0.85;max-width:680px;margin:0 0 0.4rem 0;">'
                'Specify which values in the target column contribute to the numerator '
                'and which values contribute to the denominator. '
                'Separate multiple values with commas (e.g. <code>0, 1</code>). '
                'When using PsychoPy, to calculate error rates, use <code>0</code> as numerator and '
                '<code>0, 1</code> as denominator. '
                'To calculate accuracy, use <code>1</code> as numerator and '
                '<code>0, 1</code> as denominator. </p>',
                unsafe_allow_html=True
            )
            # init-then-render (no value=): these keys are restored by
            # apply_config, and combining a widget default with a
            # config-written key is the conflict the handover rule forbids.
            _num_key = f"err_num_{block_id}"
            if _num_key not in st.session_state:
                st.session_state[_num_key] = "0"
            num_val_str = st.text_input("Numerator values", key=_num_key)
            _den_key = f"err_den_{block_id}"
            if _den_key not in st.session_state:
                st.session_state[_den_key] = "0, 1"
            den_val_str = st.text_input("Denominator values", key=_den_key)
            excl_to_key = f"err_excl_to_{block_id}"
            exclude_no_response = st.checkbox(
                "Exclude trials with no response",
                key=excl_to_key,
                help="In PsychoPy, trials where no response was recorded receive a score of 0 in the accuracy "
                     "column, making them indistinguishable from incorrect responses. Ticking this option identifies "
                     "no-response trials via the paired RT column (e.g., `key_resp_rt` for `key_resp_corr`) and "
                     "excludes them from both the numerator and denominator. This option relies on PsychoPy's naming "
                     "convention for response component columns (i.e., `.rt` and `.corr`)."
            )
            expected_rt_col = derive_rt_col(target_col) if exclude_no_response else ''
            available_rt_col = expected_rt_col if expected_rt_col in all_cols else ''
            if exclude_no_response:
                if target_col is None:
                    st.caption("Select a target column first.")
                elif available_rt_col:
                    st.caption(f"Detected RT column: `{available_rt_col}`")
                else:
                    expected = expected_rt_col or '(could not derive name)'
                    st.warning(
                        f"Could not find the expected RT column `{expected}` in the data. "
                        f"Trials with no response will not be excluded."
                    )
            no_response_settings = {
                'rt_col_for_timeouts': available_rt_col,
                'no_response_requested': exclude_no_response,
                'expected_rt_col': expected_rt_col,
            }
            # Only offered while an Extreme Value Rejection block is applied.
            include_extremes = extremes_applied and st.checkbox(
                "Include trials removed by Extreme Value Rejection",
                key=f"err_incl_ext_{block_id}",
                help="Calculates this block as if the Extreme Value Rejection blocks in the Preprocessing tab "
                     "weren't there, e.g. for overall accuracy across all trials as a sanity check. All other "
                     "preprocessing (new columns, Missing Data Removal, sidebar filters) still applies. Other "
                     "blocks and tabs are unaffected."
            )
            if include_extremes:
                _restored = sum(st.session_state.get('_pp_extreme_removed', {}).values())
                st.caption(f"Includes the {plural(_restored, 'trial')} removed by Extreme Value Rejection.")
            # The data this block is calculated on, and its filter selections.
            block_df, block_cache = df_main_process, _unit_filter_cache
            if include_extremes and not preprocessing_issues:
                block_df, block_cache = with_extremes()

            # === Exclude Trials from Analysis ===
            st.markdown('---')
            st.markdown('##### Exclude Trials from Analysis')
            extra_filt_err = st.text_area(
                "Use Pandas query syntax to filter trials",
                key=f"err_ex_{block_id}",
                placeholder="(Optional)",
                height=80,
                help="Apply a pandas query filter before calculating the error rate. Examples: `block in [1, 2]` or `trials_thisN >= 4`."
            )
            extra_filt_err = extra_filt_err.strip().replace('\n', ' ')

            # With "Exclude trials with no response", the filter applies to the
            # trials with a response only, as in the calculation (condition list,
            # filter summary and no-trials check alike).
            if (extra_filt_err and not preprocessing_issues and groups
                    and not filter_expression_issue('', extra_filt_err)
                    and all(c in block_df.columns for c in groups if c != "(None)")):
                _summary = filter_summary(block_cache, extra_filt_err, groups, summary_unit,
                                          available_rt_col)
                if _summary:
                    st.caption(_summary)

            # === Output ===
            st.markdown('---')
            st.markdown('##### Output')
            suffix_val = st.text_input(
                "Append a short label to all output column names for this analysis block.",
                key=f"err_suf_{block_id}",
                placeholder="(Optional)"
            )
            _err_pct_key = f"err_pct_{block_id}"
            if _err_pct_key not in st.session_state:
                st.session_state[_err_pct_key] = True
            scale_pct = st.checkbox("Convert to %", key=_err_pct_key)
            err_min_tr_key = f"err_min_tr_{block_id}"
            if err_min_tr_key not in st.session_state:
                st.session_state[err_min_tr_key] = 1
            block_min_trials_err = st.number_input(
                "Minimum trials per condition",
                min_value=1,
                key=err_min_tr_key,
                help="If the number of trials in the denominator falls below this value, the result is set to NaN."
            )


            # === Conditions Preview ===
            block_label = f"Proportions block {idx + 1}"

            missing = missing_analysis_columns(groups, target_col, all_cols)
            if missing:
                issue = unavailable_column_message(block_label, missing)
                err_issues.append(issue)
                st.warning(issue + " Restore the columns in preprocessing or change the selection.")
            elif bool(groups) != bool(target_col) or (extra_filt_err and not groups):
                # An entered filter also starts the block.
                selection = ("grouping columns or (None) and an accuracy column" if not groups and not target_col
                             else "an accuracy column" if not target_col else "grouping columns or (None)")
                issue = f"{block_label} is incomplete. Select {selection}."
                err_issues.append(issue)
                st.warning(issue)
            elif groups and target_col and (expression_issue := filter_expression_issue(block_label, extra_filt_err)):
                err_issues.append(expression_issue)
                st.warning(expression_issue)
            elif (groups and target_col and not preprocessing_issues
                  and (selection := block_selection(block_cache, extra_filt_err, available_rt_col))
                  and (selection_problem := selection_issue(block_label, extra_filt_err, selection,
                                                            block_cache, summary_unit, available_rt_col,
                                                            grouped="(None)" not in groups))[0]):
                err_issues.append(selection_problem[0])
                st.warning(selection_problem[0])
            elif groups and target_col and not preprocessing_issues:
                if extra_filt_err and selection is not None and selection_problem[1]:
                    st.warning(selection_problem[1])
                # Use the same atomic condition build as the RT tab.
                block_configs = []
                _tracker_backup = dict(err_name_tracker)
                try:
                    num_vals, den_vals = parse_values_string(num_val_str), parse_values_string(den_val_str)
                    to_ls = lambda v: "[" + ", ".join(fmt_query_value(x) for x in v) + "]"

                    denom_logic_only = f"`{target_col}` in {to_ls(den_vals)}"
                    num_logic = f"`{target_col}` in {to_ls(num_vals)}"
                    clean_tgt = clean_col_name(target_col)
                    nan_cols_to_show = []

                    if "(None)" not in groups:
                        # Apply the trial filter first so the condition list reflects
                        # the filtered data, as the RT tab does. Otherwise a value the
                        # filter excludes (e.g. cond != 'none') still becomes a
                        # condition and yields an all-NaN output column. Judged on each
                        # participant's (or file's) eligible trials, as in the calculation.
                        # With no trials left after excluding no-response trials, the
                        # conditions come from all trials, as without a filter (the
                        # block's note says its results will be blank).
                        if (extra_filt_err and selection is not None
                                and units_with_trials(block_cache, available_rt_col).any()):
                            values, discovery_failed, fully_failed = filtered_condition_values(
                                block_cache, groups, extra_filt_err, selection, available_rt_col)
                        else:
                            values, discovery_failed, fully_failed = (
                                block_df[groups].drop_duplicates(), {}, set())
                        combs = sort_combs(values, groups)
                        # Drop condition combinations with a missing grouping value, as
                        # the RT tab does. Otherwise a `col == nan` query is generated
                        # for each NaN combo, which raises (or matches nothing) — one
                        # st.warning per participant plus a spurious all-NaN column
                        # named with "nan". The affected columns are surfaced via the
                        # caption below instead.
                        nan_mask = combs.isnull().any(axis=1)
                        nan_combs = combs[nan_mask]
                        combs = combs[~nan_mask]
                        for col in groups:
                            if not nan_combs.empty and nan_combs[col].isnull().any():
                                nan_cols_to_show.append(col)
                        # Refuse before the per-condition work, not after.
                        if len(combs) > MAX_CONDITIONS_PER_BLOCK:
                            raise _TooManyConditions(len(combs))
                        if combs.empty:
                            raise _NoConditions(empty_block_issue(
                                block_label, extra_filt_err, selection if extra_filt_err else None,
                                fully_failed, block_cache, summary_unit, groups, available_rt_col))
                        if discovery_failed:
                            err_notes.append(discovery_note(idx + 1, extra_filt_err, extra_filt_err,
                                                            discovery_failed, block_cache))
                        for _, row in combs.iterrows():
                            if include_col_names:
                                name_parts = [format_col_val_label(c, row[c]) for c in groups]
                            else:
                                name_parts = [format_val_for_name(row[c]) for c in groups]

                            base_name = f"{'_'.join(name_parts)}_{clean_tgt}{suffix_val}"
                            final_name = allocate_output_name(err_name_tracker, base_name, PROPORTION_DETAIL_SUFFIXES)

                            # Same backtick + escape treatment as the RT tab.
                            parts = [f"`{col}` == {fmt_query_value(row[col])}" for col in groups]
                            group_logic = " and ".join(parts)

                            full_denom_calc = f"({group_logic}) and ({denom_logic_only})"
                            if extra_filt_err.strip():
                                full_denom_calc = f"({full_denom_calc}) and ({extra_filt_err})"

                            block_configs.append({
                                "Condition_Name": final_name, "Target_Column": target_col,
                                "Filter_Logic_Denominator": full_denom_calc,
                                "Numerator_Logic": num_logic, "Numerator_Values": num_val_str,
                                "Denominator_Logic": denom_logic_only,
                                "Denominator_Values": den_val_str,
                                "Group_Logic": group_logic,
                                "Extra_Logic": extra_filt_err,
                                "Measure": "Percentage" if scale_pct else "Ratio", "Scale_To_Pct": scale_pct,
                                **no_response_settings,
                                **({"include_extremes": True} if include_extremes else {}),
                                "min_trials": block_min_trials_err, "suffix": suffix_val,
                                "block_num": idx + 1, "group_cols": groups,
                                "row_values": {col: row[col] for col in groups}
                            })
                    else:
                        base_name = f"{clean_tgt}{suffix_val}"
                        final_name = allocate_output_name(err_name_tracker, base_name, PROPORTION_DETAIL_SUFFIXES)

                        full_denom_calc = denom_logic_only
                        if extra_filt_err.strip():
                            full_denom_calc = f"({full_denom_calc}) and ({extra_filt_err})"

                        block_configs.append({
                            "Condition_Name": final_name, "Target_Column": target_col,
                            "Filter_Logic_Denominator": full_denom_calc,
                            "Numerator_Logic": num_logic, "Numerator_Values": num_val_str,
                            "Denominator_Logic": denom_logic_only,
                            "Denominator_Values": den_val_str,
                            "Group_Logic": "All Data",
                            "Extra_Logic": extra_filt_err,
                            "Measure": "Percentage" if scale_pct else "Ratio", "Scale_To_Pct": scale_pct,
                            **no_response_settings,
                            **({"include_extremes": True} if include_extremes else {}),
                            "min_trials": block_min_trials_err, "suffix": suffix_val,
                            "block_num": idx + 1, "group_cols": [], "row_values": {}
                        })

                    err_preview_configs.extend(block_configs)
                    if block_configs:
                        preview_df = pd.DataFrame(block_configs)[["Condition_Name", "Filter_Logic_Denominator", "Numerator_Logic", "Denominator_Logic", "Measure"]]
                        preview_df = preview_df.rename(columns={
                            "Filter_Logic_Denominator": "Trial Selection",
                            "Numerator_Logic": "Error Trials",
                            "Denominator_Logic": "All Valid Trials",
                        })
                        st.dataframe(preview_df, width="stretch", hide_index=True)
                    else:
                        st.caption("No conditions to preview — no value combinations remain.")
                    if nan_cols_to_show:
                        nan_labels = [f"`{col} == nan`" for col in nan_cols_to_show]
                        st.caption(f"Conditions not included (column contains missing values): {', '.join(nan_labels)}")
                except Exception as error:
                    err_name_tracker.clear()
                    err_name_tracker.update(_tracker_backup)
                    issue = condition_build_issue(block_label, error)
                    err_issues.append(issue)
                    st.warning(issue)

    st.button(" (+) Add New Analysis Block", key="err_add_block", on_click=add_err_block)
    await preview_results(PROPORTIONS_SPEC, err_preview_configs, err_issues, err_notes,
                          lambda configs: proportions_steps(configs, glob_settings, _unit_filter_cache), mode="Error")

# --- SUMS AND COUNTS TABS ---
with tab_sum:
    sum_preview_configs, sum_issues, sum_notes = await summary_tab(SUMS_SPEC, analysis_names)
with tab_count:
    count_preview_configs, count_issues, count_notes = await summary_tab(COUNTS_SPEC, analysis_names)

# --- DOWNLOAD LOGIC ---
# Snapshot semantics: clicking "Run Analysis & Prepare Downloads" computes the
# analysis once and freezes a completed ZIP and its signature together. The ZIP
# and its filename stay tied to the run even when live settings change.

# Capture widget values after all tabs render, including defaults set this rerun.
current_config_json = json.dumps(get_config_dict(), indent=2, sort_keys=True)
current_config_slot.download_button(
    "💾 Save Current Configuration (.json)",
    data=current_config_json,
    file_name=f"francis_config_{datetime.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.json",
    mime="application/json", on_click="ignore",  # stlite
    help="Saves your current settings. The analysis ZIP contains the configuration paired with its results."
)

# Everything that determines the export output, serialized for the drift check.
# All inputs are small and rebuilt on every rerun anyway, so this is cheap.
_live_sig = json.dumps(
    [st.session_state.get("_last_parsed_sig"), glob_settings, group_method,
     part_col_select, preprocessing_report, rt_preview_configs, err_preview_configs,
     sum_preview_configs, count_preview_configs, current_config_json],
    default=str, sort_keys=True,
)

export_issues = preprocessing_issues + rt_issues + err_issues + sum_issues + count_issues
if export_issues:
    analysis_issue_slot.warning(
        "Results cannot be prepared until these block warnings are resolved.\n\n"
        + "\n".join(f"- {issue}" for issue in export_issues)
    )

if run_analysis_clicked and not export_issues:
    # stlite: one busy status spans RT, errors and export, with no phase resets.
    _analysis_slot = st.sidebar.empty()
    _analysis_status = DelayedBusyStatus(
        _analysis_slot, 'cancel_analysis', cancel_analysis, 'Preparing results…')
    try:
        _t_analysis = time.perf_counter()  # stlite: diagnostics
        # One calculation per tab, merged in tab order: Averages, Proportions,
        # Sums, Counts.
        tab_results, run_outcomes = [], []
        for _tab, _configs, _mode, _notes in (
                ("Averages", rt_preview_configs, "RT", rt_notes),
                ("Proportions", err_preview_configs, "Error", err_notes),
                ("Sums", sum_preview_configs, "RT", sum_notes),
                ("Counts", count_preview_configs, "RT", count_notes)):
            if _configs:
                if _tab == "Proportions":
                    # Blocks may include extreme trials (a second data set).
                    _result, _outcome_list, _ = await await_steps(proportions_steps(
                        _configs, glob_settings, _unit_filter_cache), _analysis_status)
                else:
                    _result, _outcomes = await await_steps(analyze_blocks_steps(
                        df_main_process, _configs, actual_group_col, cols_to_export,
                        glob_settings, mode=_mode, name_col=name_col,
                        selection_cache=_unit_filter_cache), _analysis_status)  # stlite
                    _outcome_list = [_outcomes]
                for _outcomes in _outcome_list:
                    _outcomes.tab = _tab
                    show_notices(_outcomes)
                _outcome_list[0].add_discovery(_notes)
                tab_results.append(_result)
                run_outcomes.extend(_outcome_list)
        tab_results = [r for r in tab_results if not r.empty]
        _blocking, _partial = outcome_messages(run_outcomes, summary_unit)
        # Without analyses, metadata or trial counts alone are exported: one
        # row per participant or file.
        if not _blocking and not tab_results and (keep_cols or glob_settings['show_counts']) and not (
                rt_preview_configs or err_preview_configs or sum_preview_configs or count_preview_configs):
            _identity = identity_table(df_main_process, actual_group_col, cols_to_export, glob_settings, name_col)
            if not _identity.empty:
                tab_results = [_identity]

        if _blocking:
            # Every requested result must be calculable before a ZIP is
            # published; a condition whose filter failed for everyone is not.
            record_failed_attempt(_live_sig, "A filter can't be applied to any participant or file with the "
                                  "trials it needs:\n\n" + "\n".join(f"- {line}" for line in _blocking)
                                  + "\n\nCorrect the filter, then run the analysis again.")
            tab_results = []
        elif not tab_results:
            st.sidebar.error("No participants or files remain after the filters." if df_main_process.empty else
                             "Nothing to export yet. Set up an analysis in a tab, choose Metadata Columns in "
                             "Results, or include trial counts.")
            # A failed run must not leave stale files on offer.
            st.session_state.pop('_export_snapshot', None)
        else:
            final_df = tab_results[0]
            glob_counts = ["trls_total", "trls_missing", "trls_extreme_global", "trls_valid_global"]
            for other in tab_results[1:]:
                common = list(set(final_df.columns) & set(other.columns))
                merge_on = [actual_group_col] + [c for c in cols_to_export if c in common]
                for gc in glob_counts:
                    if gc in common: merge_on.append(gc)
                merge_on = list(dict.fromkeys(merge_on))
                final_df = pd.merge(final_df, other, on=merge_on, how='outer')

            final_df = arrange_results(final_df, cols_to_export, [c['Condition_Name'] for c in (
                rt_preview_configs + err_preview_configs + sum_preview_configs + count_preview_configs)],
                result_sort_cols)
            _now = datetime.datetime.now()
            _ts = _now.strftime("%Y-%m-%d_%H-%M-%S")
            folder = f'francis_analysis_{_ts}'
            report = generate_settings_report(
                {**glob_settings, 'timestamp': _ts, 'data_retention': data_retention,
                 'load_messages': _load_msgs, 'upload_signature': st.session_state.get('_last_parsed_sig'),
                 'row_counts': (len(df_raw), len(df_main_process), len(final_df)),
                 'runtime_versions': runtime_versions,
                 'failed_evaluations': failed_evaluations_section(run_outcomes, summary_unit),
                 'metadata_variation': metadata_variation},
                rt_preview_configs, err_preview_configs, group_method, part_col_select, preprocessing_report,
                sum_configs=sum_preview_configs, count_configs=count_preview_configs
            )
            st.session_state._export_snapshot = {
                'zip': await await_steps(analysis_zip_steps(final_df, report, current_config_json, folder, _now),
                                         _analysis_status),
                'filename': f'{folder}.zip',
                'display_time': _now.strftime("%H:%M:%S"),
                'signature': _live_sig,
                'partial': _partial,
            }
            st.session_state.pop('_export_attempt', None)
        st.session_state._diag_analysis = time.perf_counter() - _t_analysis  # stlite
        if tab_results:
            st.sidebar.success("✅ Analysis ZIP is ready to download.")
            st.set_page_config(page_title="✅ Results ready · Francis")
    except MemoryError:
        # A run-level failure: no new ZIP, never a ZIP with blank results.
        record_failed_attempt(_live_sig, OUT_OF_MEMORY)
    finally:
        _analysis_slot.empty()
elif run_analysis_clicked:
    # Blocked by the block warnings: say so where the download is.
    record_failed_attempt(_live_sig, "Resolve the block warnings listed above first.")

_snap = st.session_state.get('_export_snapshot')
_attempt = st.session_state.get('_export_attempt')
if _attempt and _attempt['signature'] != _live_sig:
    # Attempt-specific: settings or data have changed since.
    st.session_state.pop('_export_attempt', None)
    _attempt = None
if _attempt:
    st.sidebar.error(_attempt['message'])
if _snap:
    st.sidebar.download_button("⬇️ Download previous ZIP" if _attempt or export_issues
                               else "⬇️ Download Analysis (.zip)",
                               _snap['zip'], _snap['filename'], "application/zip", key='dl_analysis',
                               on_click='ignore')
    st.sidebar.caption(f"Last generated at {_snap['display_time']}")
    if _attempt:
        st.sidebar.warning(f"This ZIP is from the earlier run at {_snap['display_time']}, not from the run at "
                           f"{_attempt['time']}, which could not prepare new results.")
    elif export_issues:
        st.sidebar.warning("This ZIP is from the last successful run. Resolve the block warnings to prepare new results.")
    elif _snap['signature'] != _live_sig:
        st.sidebar.warning(
            "⚠️ Settings or data have changed since this ZIP was generated. "
            "Click **Run Analysis & Prepare Downloads** to refresh them."
        )
    elif _snap.get('partial'):
        st.sidebar.warning("Some results in this ZIP are blank because a filter can't be applied to some "
                           "trials (listed in settings_report.md):\n\n"
                           + "\n".join(f"- {line}" for line in _snap['partial']))

# Timing and memory diagnostics for troubleshooting.
with st.sidebar.expander("Diagnostics"):
    _lines = []
    if "_diag_parse" in st.session_state:
        _s, _mb = st.session_state._diag_parse
        _lines.append(f"- Upload ({_mb:.1f} MB) parsed in **{_s:.1f} s**")
    if df_raw is not None:
        _lines.append(f"- Loaded data: {len(df_raw):,} rows x {df_raw.shape[1]} columns")
    if "_diag_analysis" in st.session_state:
        _lines.append(f"- Last Run Analysis: **{st.session_state._diag_analysis:.1f} s**")
    _lines.append(f"- This run's Python time: **{time.perf_counter() - _T_RUN0:.2f} s**")
    _lines.append(f"- Preprocessing cache: {'hit' if st.session_state.get('_diag_pipeline_hit') else 'rebuilt'}")
    if '_diag_analysis_path' in st.session_state:
        _lines.append(f"- Last analysis path: {st.session_state._diag_analysis_path}")
    _heap = wasm_memory_mb()
    _lines.append(f"- Python (WebAssembly) memory, high-water mark: **{_heap:.0f} MB**"
                  if _heap is not None else "- Python memory: not available")
    st.markdown("\n".join(_lines))

# stlite: record default choices only after every initial widget has rendered.
remember_settings_baseline()
