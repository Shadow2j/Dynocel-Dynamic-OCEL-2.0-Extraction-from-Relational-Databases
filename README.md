# Dynocel: Dynamic OCEL 2.0 Extraction from Relational Databases

Dynocel builds **OCEL 2.0** event logs from activities that applications send to its REST API, or directly from
PostgreSQL. A declarative mapping, one SQL query per element written in YAML, decides what becomes an object or event. When the database schema changes, it shows which mapping rules are affected and proposes fixes for a
person to approve.

Status: 0.1.0, not stable yet. Tested on two systems with different shapes: a point-of-sale application with one
database, and a microservice ERP with 8 databases (3 process flows).

## Quick start

With [Docker](https://docs.docker.com/get-docker/), from the root of this repository.

As a service with a **REST API**, for applications in any language:

```bash
docker compose up -d --wait api      # then open http://localhost:8080/docs, key: example-only-secret
```

[REST API](docs/rest-api.md) shows how to send activities and get the log back.

From the **command line**, reading a database:

```bash
docker compose run --rm dynocel run --spec orders.yaml
docker compose run --rm dynocel trace --db output/orders.sqlite --oid so_1
```

This starts a sample PostgreSQL database, extracts its log to `examples/orders/output/orders.sqlite`, and prints the
events of one order.

## Documentation

| Document | Content |
|---|---|
| [Getting started](docs/getting-started.md) | Tutorial: extract a log, change the schema, approve a fix, use your own database |
| [REST API](docs/rest-api.md) | Run the service, send activities from any language, endpoints, API keys |
| [Write a spec](docs/write-a-spec.md) | Map your own tables step by step |
| [Architecture](docs/architecture.md) | Components, data flow, files, design decisions, limits |
| [Troubleshooting](docs/troubleshooting.md) | Error messages and exit codes |

## Install without Docker

Requires Python 3.10 or newer.

```bash
pip install -e ".[server]"     # or ".[export]" for the command line only
cd examples/orders
dynocel run --spec orders.yaml --demo     # sample data, no database needed
```

The Docker image uses the exact versions in `requirements.lock`; `pip` installs the newest compatible ones.

## Commands

Put the variables named in the spec in a `.env` file, for example `APP_DB_URL=postgresql://user:pass@host:5432/db`.
A user with `SELECT` rights is enough; connections are always opened read-only.

| Command | Purpose |
|---|---|
| `dynocel run --spec app.yaml --dotenv .env [--tenant 1]` | extract, validate and write a SQLite log (`--json` for JSON) |
| `dynocel run ... --pull` | store row versions in the history, then extract; run it regularly |
| `dynocel check --spec app.yaml --dotenv .env --save` | save the current schema as the baseline |
| `dynocel check ...` | compare the schema with the baseline; exit code 1 when something is BREAKING |
| `dynocel review propose --spec app.yaml --dotenv .env` | propose mapping fixes and test them on the data |
| `dynocel review approve <id> ... --reviewer name` | write the patch to `app.approved.yaml` |
| `dynocel review reject <id> ... --reason "..."` | reject a proposal |
| `dynocel trace --db log.sqlite [--oid so_1]` | trace of one object |
| `dynocel serve --specs . --host 0.0.0.0` | REST API for every spec in the folder; needs `DYNOCEL_API_KEYS`, see [REST API](docs/rest-api.md) |

`--state DIR` sets the folder for the baseline, proposals, history and logs (default `./output`). With `--demo`,
everything is kept apart in `<state>/demo/`. Add `--text` to `review` for readable output instead of JSON.

**Do not delete `history.sqlite`.** Rows that were deleted or overwritten in the source database survive only there.

## Spec reference

Full example: [`examples/orders/orders.yaml`](examples/orders/orders.yaml).

| Key | Content |
|---|---|
| `spec_format` | version of the spec format, currently `1` |
| `mapping`, `version` | name and version of the mapping |
| `source.database` | application with one database: name of the env var holding its URL. Table names are used as they are |
| `source.databases` | application with several databases: alias → env var name. Tables are read as `<alias>__<table>` |
| `source.activities` | application that sends activities: activity type → required fields. See [REST API](docs/rest-api.md) |
| `source.schema` | PostgreSQL schema, default `public` |
| `source.demo` | optional, `<file>:<function>` returning `{table: DataFrame}`; the path is relative to the spec |
| `source.optional` | tables/columns that may be missing; filled with empty tables/NULL |
| `objects` | the query returns `oid` + attributes. `reference: true` marks master data that may have no events |
| `events` | the query returns `eid`, `time`, attributes, and one column per object listed in `e2o` |
| `o2o` | the query returns `src` and `tgt` |
| `object_changes` | object attribute changes, from an event or a query |
| `tenant` | parameter name and per-table filters, used by `--tenant` |
| `history` | table → primary key; versions are read as `<table>__hist` (`_ver`, `_op`, `_pulled_at`, `_last`) |
| `ignore` | tables left out on purpose, with the reason |

- Queries use the SQLite dialect, not PostgreSQL, because source tables are first loaded into in-memory SQLite.
- Extra functions: `oid('so', id)` builds an object ID, `ts_add(time, seconds)` shifts a timestamp.
- `SELECT *` is rejected, so lineage only records columns that are really used.

## Limitations

- PostgreSQL is the only database it reads itself; other systems can send activities. All data is loaded into memory.
- Changes between two `--pull` runs are not visible. A hard delete gets the time of the first pull without the row.
- Automatic proposals cover renamed columns and new tables, not changes in process logic.

## Tests

```bash
pip install -e ".[test]"
pytest                              # PostgreSQL tests are skipped unless DYNOCEL_TEST_PG_URL is set
```

`DYNOCEL_TEST_PG_URL` must point to a localhost server; the tests create and then drop a temporary database.

## License

Not decided yet. pm4py, the optional export dependency, is licensed under AGPL-3.0.
