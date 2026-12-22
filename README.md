# Dynocel: Dynamic OCEL 2.0 Extraction from Relational Databases

Mengekstrak log **OCEL 2.0** dari PostgreSQL dengan mapping deklaratif: satu query SQL per elemen, ditulis di YAML.
Bila skema database berubah, Dynocel menunjukkan aturan mana yang terdampak dan mengusulkan perbaikan mapping
untuk disetujui manusia.

Status: 0.1.0, belum stabil. Diuji pada dua sistem yang berbeda bentuk: aplikasi kasir dengan satu database, dan ERP
microservices dengan 8 database (3 alur proses).

## Pasang

```bash
pip install -e ".[export]"     # pm4py dipakai untuk menulis file log
```

Butuh Python 3.10 atau lebih baru.

## Coba tanpa database

```bash
cd examples/orders
dynocel run   --spec orders.yaml --demo
dynocel trace --db output/demo/orders.sqlite --oid so_1
```

## Pakai dengan PostgreSQL

Isi `.env` dengan variabel yang disebut di spec, misalnya `APP_DB_URL=postgresql://user:pass@host:5432/db`.
User dengan hak `SELECT` cukup; koneksi selalu dibuka read-only.

| Perintah | Fungsi |
|---|---|
| `dynocel run --spec app.yaml --dotenv .env [--tenant 1]` | ekstrak, validasi, dan tulis log SQLite (`--json` untuk JSON) |
| `dynocel run ... --pull` | simpan versi baris ke histori, lalu ekstrak; jalankan berkala |
| `dynocel check --spec app.yaml --dotenv .env --save` | simpan skema sekarang sebagai baseline |
| `dynocel check ...` | bandingkan skema dengan baseline; exit code 1 bila ada yang BREAKING |
| `dynocel review propose --spec app.yaml --dotenv .env` | usulkan perbaikan mapping dan uji pada data |
| `dynocel review approve <id> ... --reviewer nama` | terapkan usulan ke `app.approved.yaml` |
| `dynocel review reject <id> ... --reason "..."` | tolak usulan |
| `dynocel trace --db log.sqlite [--oid so_1]` | jejak satu objek |

`--state DIR` menentukan folder baseline, usulan, histori, dan log (default `./output`). Dengan `--demo`, semuanya
disimpan terpisah di `<state>/demo/`.

**Jangan hapus `history.sqlite`.** Baris yang sudah dihapus atau ditimpa di database sumber hanya tersimpan di sana.

## Menulis spec

Contoh lengkap: [`examples/orders/orders.yaml`](examples/orders/orders.yaml).

| Kunci | Isi |
|---|---|
| `spec_format` | versi format spec, sekarang `1` |
| `mapping`, `version` | nama dan versi mapping |
| `source.database` | aplikasi dengan satu database: nama env var berisi URL. Nama tabel dipakai apa adanya |
| `source.databases` | aplikasi dengan banyak database: alias → nama env var. Tabel dibaca sebagai `<alias>__<tabel>` |
| `source.schema` | skema PostgreSQL, default `public` |
| `source.demo` | opsional, `<file>:<fungsi>` yang mengembalikan `{tabel: DataFrame}`; path relatif terhadap spec |
| `source.optional` | tabel/kolom yang boleh tidak ada; diisi kosong/NULL |
| `objects` | query menghasilkan `oid` + atribut. `reference: true` untuk master data yang boleh tanpa event |
| `events` | query menghasilkan `eid`, `time`, atribut, dan satu kolom per objek di `e2o` |
| `o2o` | query menghasilkan `src` dan `tgt` |
| `object_changes` | perubahan atribut objek, dari event atau query |
| `tenant` | nama parameter dan filter per tabel, dipakai `--tenant` |
| `history` | tabel → primary key; versinya dibaca sebagai `<tabel>__hist` (`_ver`, `_op`, `_pulled_at`, `_last`) |
| `ignore` | tabel yang sengaja tidak dipakai beserta alasannya |

- Query memakai dialek SQLite, bukan PostgreSQL, karena tabel sumber dimuat dulu ke SQLite di memori.
- Fungsi tambahan: `oid('so', id)` membentuk ID objek, `ts_add(waktu, detik)` menggeser waktu.
- `SELECT *` ditolak, supaya lineage hanya mencatat kolom yang benar-benar dipakai.

## Batasan

- Hanya PostgreSQL. Semua tabel di skema dimuat ke memori.
- Perubahan di antara dua `--pull` tidak terlihat. Waktu hard delete adalah waktu pull pertama tanpa baris itu.
- Usulan otomatis mengenal rename kolom dan tabel baru, bukan perubahan logika proses.

## Uji

```bash
pip install -e ".[test]"
pytest                              # uji PostgreSQL dilewati bila DYNOCEL_TEST_PG_URL tidak diisi
```

`DYNOCEL_TEST_PG_URL` harus menunjuk server localhost; uji membuat lalu menghapus database sementara.

## Lisensi

Belum ditentukan. pm4py, dependency opsional untuk export, berlisensi AGPL-3.0.
