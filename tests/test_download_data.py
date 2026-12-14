"""Tests for etl/download_data.py (#8): a download that is not data fails loudly.

No network: requests is replaced with fakes.
"""

import csv
import gzip
from pathlib import Path

import pytest
import requests

from etl import download_data as dd
from etl import download_dgidb_graphql as dg
from etl.drugbank_dgidb_loader import _load_dgidb_drugs_chembl

HOME_PAGE = b'<!doctype html><html lang="en"><head><title>DGIdb</title></head></html>'
SIGN_IN = b"\n  <!DOCTYPE html>\n<html><title>DrugBank | Log In</title></html>"


class FakeResponse:
    def __init__(self, body: bytes = b"", text: str = "", status: int = 200):
        self._body = body
        self.text = text
        self.status_code = status
        self.headers = {"Content-Length": str(len(body))}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def iter_content(self, chunk_size):
        yield self._body

    def json(self):
        return self._json


# --- check_is_data ---------------------------------------------------------

@pytest.mark.parametrize("body", [HOME_PAGE, SIGN_IN, b"<html><body>moved</body></html>"])
def test_a_web_page_is_not_data(tmp_path, body):
    p = tmp_path / "interactions.tsv"
    p.write_bytes(body)
    with pytest.raises(dd.NotDataError, match="web page"):
        dd.check_is_data(p)


def test_an_empty_file_is_not_data(tmp_path):
    p = tmp_path / "drugs.tsv"
    p.write_bytes(b"")
    with pytest.raises(dd.NotDataError, match="empty"):
        dd.check_is_data(p)


def test_tsv_csv_and_gzip_are_data(tmp_path):
    tsv = tmp_path / "a.tsv"
    tsv.write_text("gene_name\tdrug_name\nRARA\tETRETINATE\n")
    csv_ = tmp_path / "b.csv"
    csv_.write_text("DrugBank ID,Common name\nDB00945,Aspirin\n")
    gz = tmp_path / "c.tsv.gz"
    with gzip.open(gz, "wb") as fh:
        fh.write(b"x\ty\n")
    for p in (tsv, csv_, gz):
        dd.check_is_data(p)


# --- download_file ---------------------------------------------------------

def test_a_downloaded_web_page_is_removed_and_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "_remote_size", lambda url, timeout=15: None)
    monkeypatch.setattr(dd.requests, "get", lambda *a, **k: FakeResponse(SIGN_IN))
    dest = tmp_path / "drugbank" / "drugbank_vocabulary.csv"
    with pytest.raises(dd.NotDataError):
        dd.download_file("https://example.invalid/x", dest)
    assert not dest.exists(), "a web page must not be left behind to be parsed as data"


def test_a_web_page_from_an_earlier_run_is_fetched_again_not_skipped(tmp_path, monkeypatch):
    dest = tmp_path / "drug_names.tsv"
    dest.write_bytes(HOME_PAGE)  # what the old code saved and would now skip
    good = b"CID100000085\tcarnitine\n"
    monkeypatch.setattr(dd, "_remote_size", lambda url, timeout=15: None)
    monkeypatch.setattr(dd.requests, "get", lambda *a, **k: FakeResponse(good))
    dd.download_file("https://example.invalid/x", dest)
    assert dest.read_bytes() == good


def test_a_403_names_its_source_and_the_run_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "_remote_size", lambda url, timeout=15: None)
    monkeypatch.setattr(dd.requests, "get", lambda *a, **k: FakeResponse(SIGN_IN, status=403))
    failures: list[str] = []
    dd.download_all(tmp_path, phases=["drugbank"], failures=failures)
    assert len(failures) == 1 and failures[0].startswith("drugbank:")

    monkeypatch.setattr(dd.sys, "argv", ["download_data", "--data-dir", str(tmp_path),
                                         "--sources", "drugbank"])
    with pytest.raises(SystemExit) as exit_:
        dd.main()
    assert exit_.value.code == 1


# --- ChEMBL: the current release, not a hard-coded one ---------------------

def test_chembl_takes_the_release_listed_under_latest(monkeypatch):
    listing = ('<a href="chembl_37_sqlite.tar.gz">chembl_37_sqlite.tar.gz</a>'
               '<a href="chembl_37_mysql.tar.gz">x</a><a href="chembl_9_sqlite.tar.gz">old</a>')
    monkeypatch.setattr(dd.requests, "get", lambda *a, **k: FakeResponse(text=listing))
    files = dd.chembl_files("https://ftp.example/latest/")
    assert files == {"chembl_37_sqlite.tar.gz": "https://ftp.example/latest/chembl_37_sqlite.tar.gz"}


def test_chembl_with_no_archive_listed_is_an_error(monkeypatch):
    monkeypatch.setattr(dd.requests, "get", lambda *a, **k: FakeResponse(text="<html></html>"))
    with pytest.raises(dd.NotDataError):
        dd.chembl_files("https://ftp.example/latest/")


# --- DGIdb: from the API, in the columns the loader reads -------------------

def _fake_graphql(monkeypatch, nodes_by_root):
    def post(url, json, timeout):
        root = next(r for r in nodes_by_root if f"{r}(" in json["query"])
        r = FakeResponse()
        r._json = {"data": {root: {"totalCount": len(nodes_by_root[root]),
                                   "pageInfo": {"hasNextPage": False, "endCursor": None},
                                   "nodes": nodes_by_root[root]}}}
        return r
    monkeypatch.setattr(dg.requests, "post", post)
    monkeypatch.setattr(dg.time, "sleep", lambda s: None)


def test_dgidb_comes_from_graphql_in_the_loaders_columns(tmp_path, monkeypatch):
    _fake_graphql(monkeypatch, {
        "interactions": [{"drug": {"name": "ETRETINATE", "conceptId": "chembl:CHEMBL464"},
                          "gene": {"name": "RARA", "conceptId": "hgnc:9864"},
                          "interactionScore": 1.5,
                          "interactionTypes": [{"type": "agonist", "directionality": None}],
                          "sources": [{"sourceDbName": "ChEMBL"}]}],
        "genes": [{"name": "RARA", "conceptId": "hgnc:9864", "longName": "x", "geneCategories": []}],
        "drugs": [{"name": "BERGAPTOL", "conceptId": "chembl:CHEMBL242711", "approved": False},
                  {"name": "PIOGLITAZONE", "conceptId": "rxcui:259319", "approved": True}],
    })
    failures: list[str] = []
    files = dd.download_all(tmp_path, phases=["dgidb"], failures=failures)
    assert failures == []
    assert set(files) == {"interactions.tsv", "genes.tsv", "drugs.tsv"}

    with open(tmp_path / "dgidb" / "interactions.tsv") as fh:
        row = next(csv.DictReader(fh, delimiter="\t"))
    assert row["interaction_type"] == "agonist"
    assert row["interaction_source_db_name"] == "ChEMBL"
    assert row["drug_concept_id"] == "chembl:CHEMBL464"

    lookup = _load_dgidb_drugs_chembl(str(tmp_path / "dgidb" / "drugs.tsv"))
    assert lookup == {"BERGAPTOL": "CHEMBL242711"}


def test_dgidb_returning_no_rows_is_a_failure(tmp_path, monkeypatch):
    _fake_graphql(monkeypatch, {"interactions": [], "genes": [], "drugs": []})
    failures: list[str] = []
    dd.download_all(tmp_path, phases=["dgidb"], failures=failures)
    assert len(failures) == 1 and failures[0].startswith("dgidb:")
