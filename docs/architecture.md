# Architecture

Dynocel turns the rows of a relational database into an **OCEL 2.0** event log. What to extract is written in a YAML
file (the *spec*), not in code. When the database schema changes, Dynocel finds the affected rules, proposes a fix,
tests it on the data, and applies it only after a person approves.

## Context

```mermaid
flowchart LR
    analyst([Process analyst]) -->|writes the spec, reviews proposals| dynocel
    spec[/YAML spec/] --> dynocel
    db[(PostgreSQL<br/>one or more databases)] -->|SELECT only| dynocel[Dynocel CLI]
    dynocel --> log[(OCEL 2.0 log<br/>SQLite or JSON)]
    log --> pm[Process mining tools<br/>such as pm4py]
    app[Web application] -.->|optional: calls the CLI,<br/>reads its JSON output| dynocel
```

Dynocel is a command-line program and a Python package. It has no server and no user interface. It never writes to
the source database.

## Framework and application

| Dynocel provides (this repository) | The application provides |
|---|---|
| Reading PostgreSQL, running the rules, validation, export | The spec: which tables become objects and events |
| Pull history, schema change detection, proposals, review | Database URLs with read access |
| Command line and exit codes | The reviewer's decisions, and the schedule for `--pull` |

The package contains no table names or rules of any application. If a new application needs a change in `dynocel/`,
the change must be useful to other applications too.

## Components

```mermaid
flowchart TB
    cli[cli] --> run & check[schema_check] & review & trace

    subgraph extraction [Extraction]
        run --> engine
        run --> history
        run --> validate[validate_ocel]
        run --> build[build_ocel]
        engine <--> history
    end

    subgraph change [Schema changes]
        check --> review
        check --> impact
        review --> snapshot
        review --> diff
        review --> impact
    end

    run -->|active spec| review
    review --> engine
    review --> validate
    snapshot --> engine
```

| Module | Responsibility |
|---|---|
| `cli` | Entry point; picks the command and prints errors |
| `engine` | Checks the spec, reads the source tables, runs the rules in SQLite, records lineage, builds the log tables |
| `history` | Stores row versions at every `--pull` and exposes them to rules as `<table>__hist` |
| `validate_ocel` | Checks the OCEL 2.0 constraints; an invalid log is never exported |
| `build_ocel` | Writes the log with pm4py, reads it back, and fails if the two differ |
| `run` | The `run` command: connects the steps above |
| `snapshot` | Describes a schema as JSON with a hash, from PostgreSQL, DDL files or demo data |
| `diff` | Compares two snapshots and lists typed changes |
| `impact` | Combines changes with lineage and gives each change a class |
| `schema_check` | The `check` command: baseline and report |
| `review` | Finds the active spec, creates proposals, verifies them, records approvals and rejections |
| `trace` | The `trace` command: shows the events of one object |

`pm4py` is only imported by `build_ocel`. Everything else needs pandas, PyYAML and psycopg2.

## Extraction

```mermaid
sequenceDiagram
    participant U as User
    participant R as run
    participant P as PostgreSQL
    participant W as In-memory SQLite
    participant L as Log file
    U->>R: dynocel run --spec app.yaml
    R->>R: load spec + approved patches
    R->>P: read all tables (read-only transaction)
    opt --pull
        R->>R: store new row versions in history.sqlite
    end
    R->>W: load tables, normalize types,<br/>apply renames, optional columns, tenant filter
    R->>W: run one query per rule, record the columns it reads
    R->>R: build the log tables in a fixed order
    R->>R: validate OCEL 2.0 constraints
    R->>L: export
    R->>L: read back and compare
```

The rules run in SQLite rather than in PostgreSQL. This gives the same result for live data, demo data and pull
history, and lets one rule join tables from different databases. SQLite also reports which columns each query reads;
that **lineage** is what connects a schema change to the rules it affects.

## Schema changes

```mermaid
flowchart TB
    base[(baseline<br/>snapshot)] --> diff
    now[(current<br/>schema)] --> diff
    diff --> impact
    lineage[lineage of<br/>the active spec] --> impact
    impact --> kind{class?}
    kind -->|NEUTRAL, DRIFT| report[report only]
    kind -->|BREAKING, OPPORTUNITY| propose[proposal]
    propose --> verify[verify on<br/>current data]
    verify --> person([reviewer])
    person -->|approve: verified again| overlay[/app.approved.yaml/]
    person -->|reject + reason| stored[stored, same proposal<br/>is not repeated]
```

| Class | Meaning |
|---|---|
| `BREAKING` | a rule reads a table or column that was dropped, renamed or changed type |
| `OPPORTUNITY` | new structure that could be mapped: a table with a primary key and time column, a foreign key, a time column |
| `DRIFT` | a new value in a column that rules filter on |
| `NEUTRAL` | no effect on the mapping |

Not every `BREAKING` or `OPPORTUNITY` change gets a proposal. Proposals exist for renamed columns and new tables. For
the rest, `review propose` lists the breaking changes and the spec must be edited by hand.

A proposal passes verification only when its SQL runs, the resulting log is valid, and the events and objects that
already existed are unchanged. Proposals come from fixed rules, not from a language model.

The **active spec** is the hand-written spec plus the approved patches, in order. The hand-written file is never
modified. Removing an entry from `app.approved.yaml` rolls that patch back.

## Files

| File | Written by | Keep it? |
|---|---|---|
| `app.yaml` | you | yes, in version control |
| `app.approved.yaml` | `review approve`, next to the spec | yes, in version control |
| `<state>/app/baseline_snapshot.json` | `check --save` and `review` | yes |
| `<state>/app/last_active_frames.pkl` | `check --save` and `review approve` | yes; reference for verifying a rename |
| `<state>/app/proposals.json` | `review` | yes |
| `<state>/app/history.sqlite` | `run --pull` | **yes, back it up**: it cannot be rebuilt from the database |
| `<state>/<mapping>.sqlite` | `run` | optional: `run` creates it again |

`<state>` is `./output` unless `--state` is given. With `--demo` everything, including approved patches, goes to
`<state>/demo/`, so an experiment cannot change the real mapping. These files contain source data and must be
protected like the database itself.

## Design decisions

| Decision | Reason | Cost |
|---|---|---|
| Declarative spec with SQL | The mapping can be read, reviewed and versioned without knowing Python | Logic that SQL cannot express is not supported |
| Rules run in in-memory SQLite | Same result for every source; joins across databases; lineage without a SQL parser of our own | All tables must fit in memory; rules use the SQLite dialect |
| Read directly from the database | No change to the source application | Values overwritten between two pulls are lost |
| A person approves every patch | A wrong rename guess would silently corrupt the log | Someone must review |
| Patches in a separate file | The hand-written spec keeps its comments; rollback is simple | The active mapping is spread over two files |
| Stop on any invalid result | A missing object is worse than no log | One bad row can block a run |
| pm4py is optional | It is large and licensed under AGPL-3.0 | `run` cannot export without it |

## Security

- Database connections are set to read-only. Use an account that only has `SELECT` rights as a second barrier.
- URLs come from environment variables or a `.env` file, never from the spec.
- A spec with `source.demo` runs a Python file when `--demo` is used. Only use `--demo` with specs you trust.
- `last_active_frames.pkl` is a Python pickle. Do not use a state folder from someone you do not trust.
- `--tenant` filters only the tables listed under `tenant.filters`. A tenant table that is not listed is not filtered.

## Limits

- PostgreSQL only. Every table in the schema is read, including those the spec does not use.
- Not measured yet on large databases. Memory use grows with the size of the schema's data.
- A hard delete is only visible with `--pull`, and gets the time of the first pull without the row.
- Only one process at a time should use a state folder.
