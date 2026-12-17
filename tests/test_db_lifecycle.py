"""Integration test siklus draft jurnal terhadap Postgres sungguhan.

Dilewati kecuali env var ``TEST_DATABASE_URL`` di-set, mis.:

    TEST_DATABASE_URL=postgresql://postgres@localhost:5432/ai_accounting_test \\
        python -m pytest tests/test_db_lifecycle.py -q

Setiap test jalan di schema sementara (``dawend_test_xxxx``) yang dihapus
setelahnya, jadi tabel di schema ``public`` tidak disentuh. Tetap: pakai
database lokal/test, jangan database produksi.
"""

from __future__ import annotations

import copy
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

psycopg = pytest.importorskip("psycopg")

TEST_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL belum di-set")

SETUP_SQL = Path(__file__).resolve().parent.parent / "sql" / "supabase_setup.sql"

SALE = {
    "invoice_no": "INV-T-001",
    "business_date": "2026-12-01",
    "tax": {"pb1_rate": 0.10, "service_charge_rate": 0.05},
    "lines": [{"item_name": "Paket", "qty": 1, "unit_price": 100000}],
    "payments": [{"method": "CASH", "gross_amount": 150000}],
}


def _with_schema(url: str, schema: str) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}options={quote(f'-csearch_path={schema}')}"


@pytest.fixture()
def db(monkeypatch):
    from app import db as db_mod

    schema = f"dawend_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    url = _with_schema(TEST_URL, schema)
    with psycopg.connect(url) as conn:
        conn.execute(SETUP_SQL.read_text(encoding="utf-8"))
    monkeypatch.setattr(db_mod, "settings", SimpleNamespace(database_url=url))
    monkeypatch.setattr(db_mod, "_HAS_BRANCHES", None)
    try:
        yield db_mod
    finally:
        with psycopg.connect(TEST_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def _sale(branch="GALAXY", **kw):
    p = copy.deepcopy(SALE)
    p["branch_code"] = branch
    p.update(kw)
    return p


def _count(db, sql, params=None):
    with db.get_conn() as conn:
        return conn.execute(sql, params or {}).fetchone()["n"]


def test_reingest_same_invoice_reuses_the_same_draft(db):
    raw1, d1 = db.ingest_transaction(_sale())
    raw2, d2 = db.ingest_transaction(_sale(lines=[{"item_name": "Paket", "qty": 2, "unit_price": 100000}],
                                           payments=[{"method": "CASH", "gross_amount": 230000}]))
    assert (raw1, d1) == (raw2, d2)
    assert _count(db, "SELECT COUNT(*) AS n FROM journal_drafts") == 1
    assert db.get_draft_by_id(d1)["total_debit"] == 230000.0  # 200k + SC 10k + PB1 20k


def test_same_invoice_in_other_branch_is_a_separate_transaction(db):
    _, d1 = db.ingest_transaction(_sale("GALAXY"))
    _, d2 = db.ingest_transaction(_sale("MEKARSARI"))
    assert d1 != d2


def test_reingest_cannot_overwrite_an_approved_draft(db):
    _, d1 = db.ingest_transaction(_sale())
    db.set_draft_status(d1, "APPROVED", "Ani")
    with pytest.raises(ValueError, match="APPROVED"):
        db.ingest_transaction(_sale(lines=[{"item_name": "X", "qty": 1, "unit_price": 1}],
                                    payments=[{"method": "CASH", "gross_amount": 10}]))
    draft = db.get_draft_by_id(d1)
    assert draft["status"] == "APPROVED"
    assert draft["total_debit"] == 115000.0
    assert draft["payload"]["lines"][0]["unit_price"] == 100000
    assert _count(db, "SELECT COUNT(*) AS n FROM journal_drafts") == 1


def test_status_transitions_are_enforced(db):
    _, d1 = db.ingest_transaction(_sale())
    with pytest.raises(ValueError):
        db.set_draft_status(d1, "SYNCED", "x")  # PENDING tidak boleh langsung SYNCED
    db.set_draft_status(d1, "APPROVED", "Ani")
    with pytest.raises(ValueError, match="tidak bisa dihitung ulang"):
        db.recompute_draft(d1)
    db.set_draft_status(d1, "SYNCED", "system")
    with pytest.raises(ValueError, match="SYNCED"):
        db.set_draft_status(d1, "PENDING", "Budi")
    with pytest.raises(ValueError):
        db.recompute_draft(d1)
    assert db.get_draft_by_id(d1)["reviewed_by"] == "system"


def test_approve_refuses_unbalanced_draft(db):
    _, d1 = db.ingest_transaction(_sale())
    with db.get_conn() as conn:
        conn.execute("UPDATE journal_draft_items SET debit = debit + 1 WHERE journal_draft_id = %s AND debit > 0", (d1,))
    with pytest.raises(ValueError, match="tidak seimbang"):
        db.set_draft_status(d1, "APPROVED", "Ani")


def test_every_change_is_audited_with_actor(db):
    _, d1 = db.ingest_transaction(_sale(), actor="Kasir")
    db.set_draft_status(d1, "APPROVED", "Ani")
    db.set_draft_status(d1, "PENDING", "Budi")
    db.recompute_draft(d1, actor="Budi")
    hist = db.draft_history(d1)
    assert [(h["actor"], h["new_values"]["status"]) for h in hist] == [
        ("Kasir", "PENDING"),
        ("Ani", "APPROVED"),
        ("Budi", "PENDING"),
        ("Budi", "PENDING"),
    ]
    assert hist[1]["old_values"]["status"] == "PENDING"


def test_raw_transaction_status_follows_draft(db):
    raw, d1 = db.ingest_transaction(_sale())
    q = "SELECT status AS n FROM raw_transactions WHERE id = %(id)s"
    assert _count(db, q, {"id": raw}) == "DRAFTED"
    db.set_draft_status(d1, "APPROVED", "Ani")
    assert _count(db, q, {"id": raw}) == "APPROVED"


def test_branch_code_required_when_several_branches_are_active(db):
    p = _sale()
    p.pop("branch_code")
    with pytest.raises(ValueError, match="Kode cabang wajib"):
        db.ingest_transaction(p)
    db.update_branch(db.list_branches()[0]["id"], is_active=False)  # sisa 1 cabang aktif
    db.ingest_transaction(p)


def test_invoice_number_is_required(db):
    with pytest.raises(ValueError, match="invoice_no"):
        db.ingest_transaction(_sale(invoice_no=""))


def test_turnover_counts_revenue_only_and_includes_synced(db):
    _, d1 = db.ingest_transaction(_sale())
    _, d2 = db.ingest_transaction(_sale(invoice_no="INV-T-002"))
    db.set_draft_status(d1, "APPROVED", "Ani")
    db.set_draft_status(d2, "APPROVED", "Ani")
    db.set_draft_status(d2, "SYNCED", "system")
    # per transaksi: DPP 100k + SC 5k = 105k pendapatan (PB1 10k bukan pendapatan)
    assert db.get_stats()["turnover"] == 210000.0
    assert db.get_stats("MEKARSARI")["turnover"] == 0.0


def test_rerunning_setup_does_not_resurrect_deleted_branches(db):
    galaxy = next(b for b in db.list_branches() if b["branch_code"] == "GALAXY")
    db.delete_branch(galaxy["id"])
    with db.get_conn() as conn:
        conn.execute(SETUP_SQL.read_text(encoding="utf-8"))
    assert [b["branch_code"] for b in db.list_branches()] == ["MEKARSARI"]
    with db.get_conn() as conn:
        defaults = conn.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'branch_id'"
        ).fetchall()
    assert defaults and all(r["column_default"] is None for r in defaults)
