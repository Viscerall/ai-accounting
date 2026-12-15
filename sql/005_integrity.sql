-- --------------------------------------------------
-- AI ACCOUNTING MIGRATION 005 — integritas jurnal
--
--  1. Hapus DEFAULT branch_id. Default lama menunjuk ke cabang PUSAT yang
--     sudah dihapus migrasi 004 (id menggantung), dan default apa pun bikin
--     data tanpa kode cabang diam-diam masuk ke cabang tertentu.
--  2. Satu transaksi = satu draft jurnal (unique index). Kalau di DB masih ada
--     invoice yang punya >1 draft, index TIDAK dibuat dan daftarnya
--     ditampilkan — bereskan dulu (lihat query di bawah), lalu jalankan ulang.
--  3. Index audit_log per record, buat riwayat draft di dashboard.
--
-- Jalankan:
--   psql -U postgres -d ai_accounting -f sql/005_integrity.sql
--   Supabase: SQL Editor -> paste file ini -> Run
--
-- Idempotent: aman dijalankan berulang kali.
-- --------------------------------------------------

do $$
declare
  tbl text;
  dup_count int;
begin
  -- 1. Tanpa default cabang
  foreach tbl in array array['raw_transactions','journal_drafts','raw_bank_statements','daily_cash_counts'] loop
    if exists (
      select 1 from information_schema.columns
       where table_schema = current_schema() and table_name = tbl and column_name = 'branch_id'
    ) then
      execute format('alter table %I alter column branch_id drop default', tbl);
    end if;
  end loop;

  -- 2. Satu draft per transaksi
  select count(*) into dup_count from (
    select raw_transaction_id from journal_drafts
     group by raw_transaction_id having count(*) > 1
  ) d;

  if dup_count = 0 then
    create unique index if not exists uq_journal_drafts_raw_transaction_id
      on journal_drafts (raw_transaction_id);
  else
    raise warning
      '% transaksi punya lebih dari satu draft — unique index BELUM dibuat. '
      'Cek dengan query "draft dobel" di bawah, tolak/hapus draft yang salah, lalu jalankan ulang file ini.',
      dup_count;
  end if;
end $$;

-- 3. Riwayat per record
create index if not exists idx_audit_log_record on audit_log (table_name, record_id);

-- Query "draft dobel" (kosong = aman):
select r.branch_id, r.external_id, d.raw_transaction_id,
       array_agg(d.id || ':' || d.status order by d.id) as drafts
  from journal_drafts d
  join raw_transactions r on r.id = d.raw_transaction_id
 group by r.branch_id, r.external_id, d.raw_transaction_id
having count(*) > 1;
