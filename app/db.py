"""PostgreSQL connection wrapper for ai_accounting.

Uses DATABASE_URL from .env or falls back to env vars.
"""

from datetime import date, datetime
from decimal import Decimal

from psycopg import connect, sql
from psycopg.rows import dict_row
from psycopg.types.json import Json

from app.config import settings
from app.mapping_rules import CoaAccount, DraftLines


def get_conn(*, row_factory=dict_row):
    """Get a fresh connection per thread (threadsafety='threaded')."""
    return connect(settings.database_url, row_factory=row_factory)


_HAS_BRANCHES: bool | None = None


def _has_branches_table() -> bool:
    """Detect if branches table exists (cached only after a successful check).

    Kalau DB sedang tidak terjangkau, jangan cache ``False`` — nanti app
    terus jalan di mode "tanpa cabang" sampai restart dan data bisa
    masuk/terfilter ke cabang yang salah.
    """
    global _HAS_BRANCHES
    if _HAS_BRANCHES is None:
        try:
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema = current_schema() AND table_name = 'branches'"
                    )
                    _HAS_BRANCHES = cur.fetchone() is not None
        except Exception:  # noqa: BLE001
            return False
    return _HAS_BRANCHES


# --------------------------------------------------------------------------
# AUDIT LOG & status lifecycle
# --------------------------------------------------------------------------
#: Perpindahan status draft yang boleh. SYNCED = final (sudah di Accurate):
#: koreksi harus lewat jurnal pembalik, bukan dibuka ulang.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"APPROVED", "REJECTED"}),
    "REJECTED": frozenset({"PENDING"}),
    "APPROVED": frozenset({"PENDING", "SYNCED"}),
    "SYNCED": frozenset(),
}
#: Status draft yang isinya tidak boleh berubah lagi (tidak bisa ditimpa ingest
#: ulang / dihitung ulang).
LOCKED_STATUSES = frozenset({"APPROVED", "SYNCED"})
#: Status raw_transactions yang mengikuti status draft-nya.
_RAW_STATUS_FOR_DRAFT = {
    "PENDING": "DRAFTED",
    "APPROVED": "APPROVED",
    "REJECTED": "REJECTED",
    "SYNCED": "SYNCED",
}


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _audit(cur, table: str, record_id, action: str, old=None, new=None, actor: str | None = None) -> None:
    """Catat satu perubahan ke audit_log (dalam transaksi yang sama)."""
    cur.execute(
        """
        INSERT INTO audit_log (table_name, record_id, action, old_values, new_values, actor)
        VALUES (%(t)s, %(id)s, %(a)s, %(old)s, %(new)s, %(actor)s)
        """,
        {
            "t": table,
            "id": record_id,
            "a": action,
            "old": Json(_jsonable(old)) if old is not None else None,
            "new": Json(_jsonable(new)) if new is not None else None,
            "actor": (actor or "system").strip() or "system",
        },
    )


def _load_coa_map(cur) -> dict[str, CoaAccount]:
    cur.execute("SELECT id, account_code, account_name FROM chart_of_accounts WHERE is_active = true")
    return {
        r["account_code"]: CoaAccount(id=r["id"], account_code=r["account_code"], account_name=r["account_name"])
        for r in cur.fetchall()
    }


def _build_lines(cur, payload: dict) -> DraftLines:
    from app.calculator import calculate
    from app.mapping_rules import build_draft

    return build_draft(calculate(payload), _load_coa_map(cur))


def _write_draft_lines(cur, draft_id: int, lines: DraftLines) -> None:
    """Ganti seluruh baris jurnal + total header satu draft."""
    cur.execute("DELETE FROM journal_draft_items WHERE journal_draft_id = %(id)s", {"id": draft_id})
    for item in lines.items:
        cur.execute(
            """
            INSERT INTO journal_draft_items (journal_draft_id, line_no, account_id, debit, credit, description)
            VALUES (%(journal_draft_id)s, %(line_no)s, %(account_id)s, %(debit)s, %(credit)s, %(description)s)
            """,
            {
                "journal_draft_id": draft_id,
                "line_no": item.line_no,
                "account_id": item.account_id,
                "debit": item.debit,
                "credit": item.credit,
                "description": item.description,
            },
        )
    cur.execute(
        """
        UPDATE journal_drafts
           SET total_debit = %(d)s, total_credit = %(c)s,
               ai_model = 'rules-engine-v1', ai_reasoning = %(why)s, confidence = %(conf)s
         WHERE id = %(id)s
        """,
        {
            "d": lines.total_debit,
            "c": lines.total_credit,
            "why": lines.reasoning,
            "conf": lines.confidence,
            "id": draft_id,
        },
    )


def _sync_raw_status(cur, draft_id: int, draft_status: str) -> None:
    cur.execute(
        """
        UPDATE raw_transactions SET status = %(s)s, error_message = NULL
         WHERE id = (SELECT raw_transaction_id FROM journal_drafts WHERE id = %(id)s)
        """,
        {"s": _RAW_STATUS_FOR_DRAFT[draft_status], "id": draft_id},
    )


def _build_draft_select() -> str:
    """Return DRAFT_SELECT SQL adapted to whether branches table exists."""
    if _has_branches_table():
        return """
    SELECT d.id, d.draft_no, d.status, r.business_date, d.memo, d.ai_reasoning,
           d.ai_model, d.confidence, d.reviewed_by, d.reviewed_at, d.created_at,
           d.total_debit, d.total_credit, d.raw_transaction_id, d.branch_id,
           r.external_id, r.payload,
           b.branch_code, b.branch_name
      FROM journal_drafts d
      LEFT JOIN raw_transactions r ON r.id = d.raw_transaction_id
      LEFT JOIN branches b ON b.id = d.branch_id
"""
    # Legacy DB without branches table
    return """
    SELECT d.id, d.draft_no, d.status, r.business_date, d.memo, d.ai_reasoning,
           d.ai_model, d.confidence, d.reviewed_by, d.reviewed_at, d.created_at,
           d.total_debit, d.total_credit, d.raw_transaction_id, d.branch_id,
           r.external_id, r.payload,
           'PUSAT' AS branch_code, 'Cabang Utama' AS branch_name
      FROM journal_drafts d
      LEFT JOIN raw_transactions r ON r.id = d.raw_transaction_id
"""


def count_transactions(status: str | None = None) -> int:
    """Get count of raw_transactions by status."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            filters = []
            if status:
                filters.append("status = %(status)s")
            where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(filters) if filters else sql.SQL("")
            cur.execute(
                sql.SQL("SELECT COUNT(*) FROM raw_transactions" + where),
                {"status": status} if status else {},
            )
            return cur.fetchone()["count"]


# --------------------------------------------------------------------------
# CABANG (multi-branch)
# --------------------------------------------------------------------------
def list_branches(active_only: bool = False) -> list[dict]:
    """Daftar cabang kafe. Kosong kalau tabel branches belum ada (DB belum di-migrasi)."""
    query = "SELECT id, branch_code, branch_name, city, is_active FROM branches"
    if active_only:
        query += " WHERE is_active = true"
    query += " ORDER BY branch_code"
    with get_conn() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(query)
                return [dict(r) for r in cur.fetchall()]
            except Exception:  # noqa: BLE001 — DB lama tanpa tabel branches
                return []


def resolve_branch_id(cur, branch_code: str | None) -> int:
    """Kode cabang -> id.

    Kalau `branch_code` kosong: hanya boleh kalau cuma ada SATU cabang aktif.
    Kalau ada beberapa cabang, kode wajib diisi — jangan menebak.
    Kalau `branch_code` diisi tapi tidak dikenal: raise ValueError — supaya data
    tidak diam-diam masuk ke cabang yang salah setelah cabang di-rename.
    """
    if not _has_branches_table():
        # Legacy database without branches table; rely on the column default 1
        return 1
    code = (branch_code or "").strip().upper()
    try:
        if code:
            cur.execute("SELECT id FROM branches WHERE branch_code = %(code)s", {"code": code})
            row = cur.fetchone()
            if row:
                return row["id"]
            cur.execute("SELECT branch_code FROM branches ORDER BY id")
            known = ", ".join(r["branch_code"] for r in cur.fetchall()) or "belum ada"
            raise ValueError(f"Cabang '{code}' tidak dikenal. Pilihan: {known}.")
        # Tanpa kode: hanya aman kalau cabang aktif cuma satu.
        cur.execute("SELECT id, branch_code FROM branches WHERE is_active ORDER BY id")
        active = cur.fetchall()
        if len(active) == 1:
            return active[0]["id"]
        if not active:
            raise ValueError("Belum ada cabang aktif. Tambahkan cabang dulu di menu Cabang.")
        known = ", ".join(r["branch_code"] for r in active)
        raise ValueError(f"Kode cabang wajib diisi (ada {len(active)} cabang aktif: {known}).")
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            "Tabel `branches` belum ada di database ini. "
            "Jalankan sql/003_branches.sql (lokal) atau paste supabase_setup.sql di Supabase SQL Editor."
        ) from exc


_BRANCH_COLS = "id, branch_code, branch_name, city, address, phone, is_active"


def branch_usage(branch_id: int) -> dict:
    """Berapa transaksi & draft yang menempel di satu cabang (buat safety check)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT (SELECT COUNT(*) FROM raw_transactions WHERE branch_id = %(id)s) AS raw_transactions,
                       (SELECT COUNT(*) FROM journal_drafts   WHERE branch_id = %(id)s) AS drafts
                """,
                {"id": branch_id},
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"Cabang id {branch_id} tidak ditemukan.")
            return dict(row)


def create_branch(branch_code: str, branch_name: str, city: str | None = None, actor: str = "system") -> dict:
    """Tambah cabang baru. Kode & nama wajib."""
    code = (branch_code or "").strip().upper().replace(" ", "-")
    name = (branch_name or "").strip()
    if not code or not name:
        raise ValueError("Kode dan nama cabang wajib diisi.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "INSERT INTO branches (branch_code, branch_name, city) "
                    "VALUES (%(code)s, %(name)s, %(city)s) RETURNING " + _BRANCH_COLS
                ),
                {"code": code, "name": name, "city": (city or "").strip() or None},
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError("Gagal membuat cabang (tidak ada row kembali).")
            _audit(cur, "branches", row["id"], "INSERT", None, dict(row), actor)
            return dict(row)


def update_branch(
    branch_id: int,
    *,
    branch_code: str | None = None,
    branch_name: str | None = None,
    city: str | None = None,
    is_active: bool | None = None,
    actor: str = "system",
) -> dict:
    """Edit cabang (rename kode/nama/kota, aktif-nonaktif). Field None = tidak diubah."""
    params = {
        "id": branch_id,
        "code": (branch_code or "").strip().upper().replace(" ", "-") or None,
        "name": (branch_name or "").strip() or None,
        "city": (city or "").strip() or None,
        "active": is_active,
    }
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT " + _BRANCH_COLS + " FROM branches WHERE id = %(id)s FOR UPDATE", {"id": branch_id})
            before = cur.fetchone()
            if before is None:
                raise ValueError(f"Cabang id {branch_id} tidak ditemukan.")
            cur.execute(
                sql.SQL(
                    """
                    UPDATE branches SET
                        branch_code = COALESCE(%(code)s, branch_code),
                        branch_name = COALESCE(%(name)s, branch_name),
                        city        = COALESCE(%(city)s, city),
                        is_active   = COALESCE(%(active)s, is_active)
                    WHERE id = %(id)s
                    RETURNING """
                    + _BRANCH_COLS
                ),
                params,
            )
            row = cur.fetchone()
            _audit(cur, "branches", branch_id, "UPDATE", dict(before), dict(row), actor)
            return dict(row)


def delete_branch(branch_id: int, actor: str = "system") -> None:
    """Hapus cabang — ditolak kalau masih punya transaksi/draft (data historis aman)."""
    usage = branch_usage(branch_id)
    if usage["raw_transactions"] or usage["drafts"]:
        raise ValueError(
            f"Cabang ini masih punya {usage['raw_transactions']} transaksi & "
            f"{usage['drafts']} draft. Nonaktifkan saja daripada dihapus."
        )
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM branches WHERE id = %(id)s RETURNING " + _BRANCH_COLS, {"id": branch_id}
            )
            gone = cur.fetchone()
            if gone:
                _audit(cur, "branches", branch_id, "DELETE", dict(gone), None, actor)


def ingest_transaction(payload: dict, actor: str = "system"):
    """Simpan satu transaksi POS dan buat/perbarui draft jurnalnya.

    Satu invoice per cabang = satu raw_transaction = satu draft.

    - Invoice baru  → raw_transaction + draft baru (PENDING).
    - Invoice sudah ada & draft-nya masih PENDING/REJECTED → payload diganti,
      draft YANG SAMA dihitung ulang dan kembali ke PENDING (tidak ada draft dobel).
    - Invoice sudah ada & draft-nya APPROVED/SYNCED → ditolak (ValueError).
      Jurnal yang sudah disetujui tidak boleh berubah diam-diam.

    Semua langkah dalam satu transaksi DB; kalau ada yang gagal, tidak ada yang tersimpan.

    Returns: (raw_txn_id, draft_id).
    """
    if not isinstance(payload, dict):
        raise ValueError("Payload transaksi harus berupa object JSON")
    invoice_no = str(payload.get("invoice_no") or "").strip()
    if not invoice_no:
        # Tanpa nomor invoice, ingest ulang tidak bisa dikenali sebagai duplikat.
        raise ValueError("invoice_no wajib diisi (dipakai untuk mencegah jurnal dobel)")
    branch_raw = payload.get("branch")
    if isinstance(branch_raw, dict):
        branch_code = branch_raw.get("code") or branch_raw.get("branch_code")
    else:
        branch_code = payload.get("branch_code") or branch_raw

    # Validasi + hitung dulu sebelum menyentuh DB (error input → pesan jelas).
    from app.calculator import calculate

    calculate(payload)

    with get_conn() as conn:
        with conn.cursor() as cur:
            branch_id = resolve_branch_id(cur, branch_code)
            lines = _build_lines(cur, payload)

            cur.execute(
                """
                INSERT INTO raw_transactions (external_id, branch_id, business_date, payload, status)
                VALUES (%(external_id)s, %(branch_id)s, %(business_date)s, %(payload)s, 'DRAFTED')
                ON CONFLICT (branch_id, external_id) DO NOTHING
                RETURNING id
                """,
                {
                    "external_id": invoice_no,
                    "branch_id": branch_id,
                    "business_date": payload.get("business_date"),
                    "payload": Json(payload),
                },
            )
            row = cur.fetchone()

            if row is not None:
                raw_txn_id = row["id"]
                _audit(cur, "raw_transactions", raw_txn_id, "INSERT", None,
                       {"external_id": invoice_no, "branch_id": branch_id}, actor)
                draft_id = None
            else:
                # Invoice sudah pernah masuk: kunci barisnya supaya ingest paralel antre.
                cur.execute(
                    """
                    SELECT id, payload FROM raw_transactions
                     WHERE branch_id = %(branch_id)s AND external_id = %(external_id)s
                     FOR UPDATE
                    """,
                    {"branch_id": branch_id, "external_id": invoice_no},
                )
                existing = cur.fetchone()
                raw_txn_id = existing["id"]
                cur.execute(
                    """
                    SELECT id, draft_no, status FROM journal_drafts
                     WHERE raw_transaction_id = %(id)s
                     ORDER BY id DESC
                     FOR UPDATE
                    """,
                    {"id": raw_txn_id},
                )
                drafts = cur.fetchall()
                locked = [d for d in drafts if d["status"] in LOCKED_STATUSES]
                if locked:
                    d = locked[0]
                    hint = (
                        "Koreksi harus lewat jurnal pembalik di Accurate."
                        if d["status"] == "SYNCED"
                        else "Kembalikan draft ke antrian dulu kalau memang perlu dikoreksi."
                    )
                    raise ValueError(
                        f"Invoice {invoice_no} sudah punya draft {d['draft_no']} berstatus "
                        f"{d['status']} — tidak ditimpa. {hint}"
                    )
                cur.execute(
                    """
                    UPDATE raw_transactions
                       SET payload = %(payload)s, business_date = %(business_date)s,
                           ingested_at = NOW(), status = 'DRAFTED', error_message = NULL
                     WHERE id = %(id)s
                    """,
                    {"payload": Json(payload), "business_date": payload.get("business_date"), "id": raw_txn_id},
                )
                _audit(cur, "raw_transactions", raw_txn_id, "UPDATE",
                       {"payload": existing["payload"]}, {"payload": payload}, actor)
                draft_id = drafts[0]["id"] if drafts else None
                # Bersihkan draft dobel peninggalan versi lama (semuanya belum disetujui).
                for extra in drafts[1:]:
                    cur.execute("DELETE FROM journal_drafts WHERE id = %(id)s", {"id": extra["id"]})
                    _audit(cur, "journal_drafts", extra["id"], "DELETE",
                           {"draft_no": extra["draft_no"], "status": extra["status"]},
                           {"reason": "duplikat untuk invoice yang sama"}, actor)

            if draft_id is None:
                import uuid

                draft_no = f"DRAFT-{invoice_no[:14].upper()}-{uuid.uuid4().hex[:4].upper()}"
                cur.execute(
                    """
                    INSERT INTO journal_drafts (raw_transaction_id, branch_id, draft_no, journal_date, memo, status)
                    VALUES (%(raw)s, %(branch_id)s, %(draft_no)s, %(journal_date)s, %(memo)s, 'PENDING')
                    RETURNING id
                    """,
                    {
                        "raw": raw_txn_id,
                        "branch_id": branch_id,
                        "draft_no": draft_no,
                        "journal_date": payload.get("business_date"),
                        "memo": f"Generated for {invoice_no}",
                    },
                )
                draft_id = cur.fetchone()["id"]
                action = "INSERT"
            else:
                cur.execute(
                    """
                    UPDATE journal_drafts
                       SET status = 'PENDING', reviewed_by = NULL, reviewed_at = NULL,
                           journal_date = %(journal_date)s
                     WHERE id = %(id)s
                    """,
                    {"journal_date": payload.get("business_date"), "id": draft_id},
                )
                action = "UPDATE"

            _write_draft_lines(cur, draft_id, lines)
            _audit(cur, "journal_drafts", draft_id, action, None,
                   {"status": "PENDING", "total_debit": lines.total_debit,
                    "total_credit": lines.total_credit, "via": "ingest"}, actor)

            conn.commit()
            return raw_txn_id, draft_id


# --------------------------------------------------------------------------
# Query helpers untuk dashboard & CLI
# --------------------------------------------------------------------------
DRAFT_SELECT = """
    SELECT d.id, d.draft_no, d.status, r.business_date, d.memo, d.ai_reasoning,
           d.ai_model, d.confidence, d.reviewed_by, d.reviewed_at, d.created_at,
           d.total_debit, d.total_credit, d.raw_transaction_id, d.branch_id,
           r.external_id, r.payload,
           'PUSAT' AS branch_code, 'Cabang Utama' AS branch_name
      FROM journal_drafts d
      LEFT JOIN raw_transactions r ON r.id = d.raw_transaction_id
"""


def _draft_select() -> str:
    """SQL draft lengkap; join branches hanya kalau tabelnya ada."""
    if not _has_branches_table():
        return DRAFT_SELECT
    return DRAFT_SELECT.replace(
        "'PUSAT' AS branch_code, 'Cabang Utama' AS branch_name",
        "b.branch_code, b.branch_name",
    ).replace(
        "LEFT JOIN raw_transactions r ON r.id = d.raw_transaction_id\n",
        "LEFT JOIN raw_transactions r ON r.id = d.raw_transaction_id\n      LEFT JOIN branches b ON b.id = d.branch_id\n",
    )


def _hydrate_draft(conn, row: dict) -> dict:
    """Lengkapi satu draft dengan items + payload."""
    draft = dict(row)
    draft["total_debit"] = float(draft["total_debit"] or 0)
    draft["total_credit"] = float(draft["total_credit"] or 0)
    draft["confidence"] = float(draft["confidence"] or 0)
    draft["external_id"] = draft.get("external_id") or "-"
    draft["branch_code"] = draft.get("branch_code") or "PUSAT"
    draft["branch_name"] = draft.get("branch_name") or "Cabang Utama"
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT i.line_no, i.debit, i.credit, i.description,
                   c.account_code, c.account_name
              FROM journal_draft_items i
              LEFT JOIN chart_of_accounts c ON c.id = i.account_id
             WHERE i.journal_draft_id = %(draft_id)s
             ORDER BY i.line_no
            """,
            {"draft_id": draft["id"]},
        )
        draft["items"] = [
            {
                "line_no": r["line_no"],
                "account_code": r["account_code"],
                "account_name": r["account_name"],
                "debit": float(r["debit"] or 0),
                "credit": float(r["credit"] or 0),
                "description": r["description"],
            }
            for r in cur.fetchall()
        ]
    return draft


def list_drafts(status: str | None = None, limit: int = 500, branch_code: str | None = None) -> list[dict]:
    """List draft jurnal (default: semua status, terbaru dulu). branch_code=None -> semua cabang."""
    query = _draft_select()
    params: dict = {"limit": limit}
    filters = []
    if status:
        filters.append("d.status = %(status)s")
        params["status"] = status
    if branch_code and _has_branches_table():
        filters.append("d.branch_id = (SELECT id FROM branches WHERE branch_code = %(branch_code)s)")
        params["branch_code"] = branch_code
    if filters:
        query += " WHERE " + " AND ".join(filters)
    query += " ORDER BY d.id DESC LIMIT %(limit)s"

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
        return [_hydrate_draft(conn, row) for row in rows]


def get_draft_by_id(draft_id: int) -> dict | None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_draft_select() + " WHERE d.id = %(draft_id)s", {"draft_id": draft_id})
            row = cur.fetchone()
        return _hydrate_draft(conn, row) if row else None


def set_draft_status(draft_id: int, status: str, reviewer: str = "Tim Dawend") -> None:
    """Ubah status satu draft, mengikuti ALLOWED_TRANSITIONS.

    - Approve ditolak kalau draft tidak punya baris jurnal atau debit ≠ kredit.
    - SYNCED tidak bisa dibuka lagi.
    - Setiap perubahan dicatat di audit_log (status lama → baru, oleh siapa).
    """
    if status not in ALLOWED_TRANSITIONS:
        raise ValueError(f"Status tidak dikenal: {status}")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, status, draft_no, reviewed_by FROM journal_drafts WHERE id = %(id)s FOR UPDATE",
                {"id": draft_id},
            )
            draft = cur.fetchone()
            if draft is None:
                raise ValueError(f"Draft {draft_id} tidak ditemukan")
            current = draft["status"]
            if status not in ALLOWED_TRANSITIONS.get(current, frozenset()):
                raise ValueError(
                    f"Draft {draft['draft_no']} berstatus {current}; tidak bisa diubah ke {status}."
                )
            if status == "APPROVED":
                cur.execute(
                    """
                    SELECT COUNT(*) AS n, COALESCE(SUM(debit), 0) AS d, COALESCE(SUM(credit), 0) AS c
                      FROM journal_draft_items WHERE journal_draft_id = %(id)s
                    """,
                    {"id": draft_id},
                )
                tot = cur.fetchone()
                if not tot["n"]:
                    raise ValueError(f"Draft {draft['draft_no']} tidak punya baris jurnal; tidak bisa di-approve.")
                if tot["d"] != tot["c"]:
                    raise ValueError(
                        f"Draft {draft['draft_no']} tidak seimbang (debit {tot['d']} ≠ kredit {tot['c']}); "
                        "tidak bisa di-approve."
                    )
            cur.execute(
                """
                UPDATE journal_drafts
                   SET status = %(status)s,
                       reviewed_by = %(reviewer)s,
                       reviewed_at = NOW()
                 WHERE id = %(draft_id)s
                """,
                {"status": status, "reviewer": reviewer, "draft_id": draft_id},
            )
            _sync_raw_status(cur, draft_id, status)
            _audit(cur, "journal_drafts", draft_id, "UPDATE",
                   {"status": current, "reviewed_by": draft["reviewed_by"]},
                   {"status": status, "reviewed_by": reviewer}, reviewer)
        conn.commit()


def draft_history(draft_id: int) -> list[dict]:
    """Riwayat perubahan satu draft dari audit_log (terlama dulu)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT created_at, action, actor, old_values, new_values
                  FROM audit_log
                 WHERE table_name = 'journal_drafts' AND record_id = %(id)s
                 ORDER BY created_at, id
                """,
                {"id": draft_id},
            )
            return [dict(r) for r in cur.fetchall()]


def list_coa_rows() -> list[dict]:
    """Semua baris COA untuk tabel dashboard."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, account_code, account_name, account_type,
                       normal_balance, is_active, description
                  FROM chart_of_accounts
                 ORDER BY account_code
                """
            )
            return [dict(r) for r in cur.fetchall()]


def get_stats(branch_code: str | None = None) -> dict:
    """Ringkasan KPI per cabang; None berarti seluruh cabang.

    ``turnover`` = pendapatan (akun REVENUE: penjualan + service charge, TANPA
    PB1 karena PB1 itu utang pajak) dari draft APPROVED + SYNCED.
    """
    params: dict = {}
    branch_filter = ""
    if branch_code and _has_branches_table():
        branch_filter = "branch_id = (SELECT id FROM branches WHERE branch_code = %(branch_code)s)"
        params["branch_code"] = branch_code
    where = f" WHERE {branch_filter}" if branch_filter else ""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM raw_transactions" + where, params)
            raw = cur.fetchone()["n"]
            cur.execute(
                "SELECT status, COUNT(*) AS n FROM journal_drafts" + where + " GROUP BY status",
                params,
            )
            per_status = {r["status"]: r["n"] for r in cur.fetchall()}
            cur.execute(
                """
                SELECT COALESCE(SUM(i.credit - i.debit), 0) AS revenue
                  FROM journal_draft_items i
                  JOIN journal_drafts d ON d.id = i.journal_draft_id
                  JOIN chart_of_accounts c ON c.id = i.account_id
                 WHERE d.status IN ('APPROVED', 'SYNCED')
                   AND c.account_type = 'REVENUE'
                """
                + (" AND d." + branch_filter if branch_filter else ""),
                params,
            )
            revenue = cur.fetchone()["revenue"]
    return {
        "raw_transactions": raw,
        "pending": per_status.get("PENDING", 0),
        "approved": per_status.get("APPROVED", 0),
        "rejected": per_status.get("REJECTED", 0),
        "synced": per_status.get("SYNCED", 0),
        "turnover": float(revenue or 0),
    }


def reset_all(actor: str = "system") -> None:
    """Hapus semua transaksi & draft (COA, cabang, dan audit_log tidak disentuh). Demo helper.

    ID tidak di-reset, supaya catatan lama di audit_log tidak tertukar dengan
    draft baru yang kebetulan dapat ID sama.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT (SELECT COUNT(*) FROM raw_transactions) AS raw, "
                "(SELECT COUNT(*) FROM journal_drafts) AS drafts"
            )
            counts = dict(cur.fetchone())
            cur.execute("TRUNCATE journal_draft_items, journal_drafts, raw_transactions CASCADE")
            _audit(cur, "raw_transactions", None, "DELETE", counts, {"reset_all": True}, actor)
        conn.commit()


def recompute_draft(draft_id: int, actor: str = "system") -> dict:
    """Hitung ulang draft PENDING/REJECTED dari payload-nya; status → PENDING.

    Draft APPROVED/SYNCED ditolak: angka yang sudah disetujui tidak boleh berubah.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT d.status, d.draft_no, d.total_debit, d.total_credit, r.payload
                  FROM journal_drafts d
                  JOIN raw_transactions r ON r.id = d.raw_transaction_id
                 WHERE d.id = %(draft_id)s
                 FOR UPDATE OF d
                """,
                {"draft_id": draft_id},
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Draft {draft_id} tidak ditemukan")
            if row["status"] in LOCKED_STATUSES:
                raise ValueError(
                    f"Draft {row['draft_no']} berstatus {row['status']}; tidak bisa dihitung ulang."
                )
            new_lines = _build_lines(cur, row["payload"])
            cur.execute(
                """
                UPDATE journal_drafts
                   SET status = 'PENDING', reviewed_by = NULL, reviewed_at = NULL
                 WHERE id = %(draft_id)s
                """,
                {"draft_id": draft_id},
            )
            _write_draft_lines(cur, draft_id, new_lines)
            _sync_raw_status(cur, draft_id, "PENDING")
            _audit(cur, "journal_drafts", draft_id, "UPDATE",
                   {"status": row["status"], "total_debit": row["total_debit"], "total_credit": row["total_credit"]},
                   {"status": "PENDING", "total_debit": new_lines.total_debit,
                    "total_credit": new_lines.total_credit, "via": "recompute"}, actor)
        conn.commit()
    return {
        "items": len(new_lines.items),
        "total_debit": float(new_lines.total_debit),
        "total_credit": float(new_lines.total_credit),
    }
