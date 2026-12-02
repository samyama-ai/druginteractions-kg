"""Download all required data files for druginteractions-kg.

Fetches DrugBank CC0, DGIdb, SIDER, ChEMBL, TTD, and OpenFDA datasets.
Supports resume (skips files that already exist).

A download that returns a web page, or nothing, is an error naming its source,
not a data file (#8): a sign-in page or a site's home page saved as `.tsv`
otherwise parses to zero rows and the loader builds an empty graph.

Usage:
    python -m etl.download_data --data-dir data
    python -m etl.download_data --data-dir data --sources drugbank dgidb sider
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sys
import time
from pathlib import Path

import re

import requests


# ---------------------------------------------------------------------------
# Source definitions
# ---------------------------------------------------------------------------

DRUGBANK_FILES = {
    "drugbank_vocabulary.csv": (
        "https://go.drugbank.com/releases/latest/downloads/all-drugbank-vocabulary"
    ),
}

# DGIdb's monthly TSV links stopped serving files in 2025 (they return the
# site's home page). The same three TSVs come from its GraphQL API instead:
# see `download_dgidb` and etl/download_dgidb_graphql.py.
DGIDB_FILES: dict[str, str] = {}

SIDER_FILES = {
    "meddra_all_se.tsv.gz": "http://sideeffects.embl.de/media/download/meddra_all_se.tsv.gz",
    "meddra_all_indications.tsv.gz": (
        "http://sideeffects.embl.de/media/download/meddra_all_indications.tsv.gz"
    ),
    "drug_names.tsv": "http://sideeffects.embl.de/media/download/drug_names.tsv",
}

# `latest/` holds only the current release (chembl_37 on 2 Dec 2026), so the
# file name is read from the listing rather than hard-coded: see
# `chembl_files`.
CHEMBL_LATEST = "https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/"
CHEMBL_FILES: dict[str, str] = {}

TTD_FILES = {
    "P1-01-TTD_target_download.txt": (
        "https://db.idrblab.net/ttd/sites/default/files/ttd_database/"
        "P1-01-TTD_target_download.txt"
    ),
    "P1-05-Drug_disease.txt": (
        "https://db.idrblab.net/ttd/sites/default/files/ttd_database/"
        "P1-05-Drug_disease.txt"
    ),
}

SOURCES = {
    "drugbank": (DRUGBANK_FILES, "drugbank"),
    "dgidb": (DGIDB_FILES, "dgidb"),
    "sider": (SIDER_FILES, "sider"),
    "chembl": (CHEMBL_FILES, "chembl"),
    "ttd": (TTD_FILES, "ttd"),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class NotDataError(Exception):
    """A download that returned something other than the data file."""


def check_is_data(path: Path) -> None:
    """Raise NotDataError if `path` is empty or an HTML page.

    Every source here is TSV, CSV, gzip or tar, none of which starts with
    an HTML tag; a sign-in page or a site's home page does.
    """
    if not path.exists() or path.stat().st_size == 0:
        raise NotDataError(f"{path.name}: the download is empty")
    with open(path, "rb") as fh:
        head = fh.read(512).lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html", b"<head", b"<?xml")):
        raise NotDataError(
            f"{path.name}: the server sent a web page, not the data file "
            "(the link has moved or now needs a sign-in)"
        )


def chembl_files(listing_url: str = CHEMBL_LATEST, timeout: int = 60) -> dict[str, str]:
    """The current release's SQLite archive, read from the `latest/` listing."""
    resp = requests.get(listing_url, timeout=timeout)
    resp.raise_for_status()
    names = sorted(set(re.findall(r"chembl_(\d+)_sqlite\.tar\.gz", resp.text)), key=int)
    if not names:
        raise NotDataError(f"no chembl_<N>_sqlite.tar.gz listed at {listing_url}")
    fname = f"chembl_{names[-1]}_sqlite.tar.gz"
    return {fname: listing_url + fname}


def _fmt_size(nbytes: int) -> str:
    if nbytes < 1024:
        return f"{nbytes} B"
    elif nbytes < 1024 ** 2:
        return f"{nbytes / 1024:.1f} KB"
    elif nbytes < 1024 ** 3:
        return f"{nbytes / 1024**2:.1f} MB"
    else:
        return f"{nbytes / 1024**3:.2f} GB"


def _should_skip(path: Path, expected_size: int | None) -> bool:
    if not path.exists():
        return False
    if expected_size is None or expected_size <= 0:
        return path.stat().st_size > 0
    return path.stat().st_size == expected_size


def _remote_size(url: str, timeout: int = 15) -> int | None:
    try:
        resp = requests.head(url, allow_redirects=True, timeout=timeout)
        cl = resp.headers.get("Content-Length")
        if cl and cl.isdigit():
            return int(cl)
    except requests.RequestException:
        pass
    return None


def download_file(url: str, dest: Path, label: str = "") -> Path:
    """Stream-download a single file with progress."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    display = label or dest.name

    remote_sz = _remote_size(url)
    if _should_skip(dest, remote_sz):
        try:
            check_is_data(dest)
        except NotDataError:
            # A web page kept from an earlier run is not a file to resume.
            dest.unlink()
        else:
            size_str = _fmt_size(dest.stat().st_size)
            print(f"  [skip] {display} ({size_str}, already exists)")
            return dest

    print(f"  [download] {display} ...", end="", flush=True)
    t0 = time.time()

    resp = requests.get(url, stream=True, timeout=120)
    resp.raise_for_status()

    total = int(resp.headers.get("Content-Length", 0))
    downloaded = 0
    last_pct = -1

    with open(dest, "wb") as fh:
        for chunk in resp.iter_content(chunk_size=256 * 1024):
            if chunk:
                fh.write(chunk)
                downloaded += len(chunk)
                if total > 0:
                    pct = int(downloaded * 100 / total)
                    if pct >= last_pct + 10:
                        print(f" {pct}%", end="", flush=True)
                        last_pct = pct

    try:
        check_is_data(dest)
    except NotDataError:
        dest.unlink(missing_ok=True)
        print(" not data")
        raise

    elapsed = time.time() - t0
    final_size = dest.stat().st_size
    rate = final_size / elapsed if elapsed > 0 else 0
    print(f" done ({_fmt_size(final_size)}, {elapsed:.1f}s, {_fmt_size(int(rate))}/s)")
    return dest


def decompress_gzip(gz_path: Path) -> Path:
    """Decompress a .gz file in place, returning path of decompressed file."""
    if not gz_path.name.endswith(".gz"):
        return gz_path

    out_path = gz_path.with_suffix("")
    if out_path.exists() and out_path.stat().st_size > 0:
        print(f"  [skip] decompress {gz_path.name} (already done)")
        return out_path

    print(f"  [decompress] {gz_path.name} -> {out_path.name} ...", end="", flush=True)
    t0 = time.time()
    with gzip.open(gz_path, "rb") as fin, open(out_path, "wb") as fout:
        shutil.copyfileobj(fin, fout)
    elapsed = time.time() - t0
    size = out_path.stat().st_size
    print(f" done ({_fmt_size(size)}, {elapsed:.1f}s)")
    return out_path


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def download_dgidb(subdir: Path, page_size: int = 500) -> dict[str, Path]:
    """DGIdb's interactions, genes and drugs TSVs, from its GraphQL API."""
    from etl import download_dgidb_graphql as dg

    subdir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}
    for fname, fetch in (("interactions.tsv", dg.download_interactions),
                         ("genes.tsv", dg.download_genes),
                         ("drugs.tsv", dg.download_drugs)):
        if fetch(subdir, page_size) == 0:
            raise NotDataError(f"{fname}: DGIdb's API returned no rows")
        result[fname] = subdir / fname
    return result


def download_source(
    source_name: str,
    files: dict[str, str],
    data_dir: Path,
    failures: list[str] | None = None,
) -> dict[str, Path]:
    subdir = data_dir / source_name
    subdir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}
    failures = [] if failures is None else failures

    print(f"\n=== {source_name.upper()} ===")
    try:
        if source_name == "dgidb":
            return download_dgidb(subdir)
        if source_name == "chembl":
            files = chembl_files()
    except (requests.RequestException, NotDataError, KeyError, ValueError) as exc:
        print(f"  [ERROR] {source_name}: {exc}")
        failures.append(f"{source_name}: {exc}")
        return result

    for fname, url in files.items():
        try:
            dest = subdir / fname
            download_file(url, dest, label=fname)
            if fname.endswith(".gz"):
                decompressed = decompress_gzip(dest)
                result[decompressed.name] = decompressed
            else:
                result[fname] = dest
        except (requests.RequestException, NotDataError) as exc:
            print(f"  [ERROR] {fname}: {exc}")
            failures.append(f"{source_name}: {exc}")
        except OSError as exc:
            print(f"  [ERROR] {fname} (I/O): {exc}")
            failures.append(f"{source_name}: {fname} (I/O): {exc}")

    return result


def download_all(
    data_dir: str | Path,
    phases: list[str] | None = None,
    failures: list[str] | None = None,
) -> dict[str, Path]:
    """Download all data files.

    Args:
        data_dir: Root data directory.
        phases: Optional list of source names. Default: all.
        failures: If given, one line per source that did not download is
            appended to it.

    Returns:
        Dict mapping filename to local path.
    """
    data_path = Path(data_dir)
    data_path.mkdir(parents=True, exist_ok=True)

    if phases is None:
        phases = list(SOURCES.keys())

    all_files: dict[str, Path] = {}
    t0 = time.time()

    for phase in phases:
        if phase in SOURCES:
            file_dict, _subdir = SOURCES[phase]
            result = download_source(phase, file_dict, data_path, failures)
            all_files.update(result)
        else:
            print(f"\n[WARN] Unknown source: {phase}, skipping")

    elapsed = time.time() - t0
    print(f"\n--- Download complete: {len(all_files)} files in {elapsed:.0f}s ---")
    for name, path in sorted(all_files.items()):
        size = path.stat().st_size if path.exists() else 0
        print(f"  {name}: {_fmt_size(size)} -> {path}")

    return all_files


def main():
    parser = argparse.ArgumentParser(
        description="Download datasets for druginteractions-kg.",
    )
    parser.add_argument("--data-dir", default="data",
                        help="Root directory for downloaded data (default: data)")
    parser.add_argument("--sources", nargs="*", default=None,
                        help="Specific sources to download. Default: all")
    args = parser.parse_args()

    failures: list[str] = []
    download_all(args.data_dir, phases=args.sources, failures=failures)
    if failures:
        print(f"\n[FAILED] {len(failures)} download(s) did not produce data:", file=sys.stderr)
        for line in failures:
            print(f"  {line}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
