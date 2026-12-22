# Getting started

You will extract a log from a small sample shop, change its database schema, and let Dynocel repair the mapping.
You only need [Docker](https://docs.docker.com/get-docker/) with Compose. The commands are the same on Windows
(PowerShell), macOS and Linux. Run them from the root of this repository.

## 1. Extract a log

```bash
docker compose run --rm dynocel run --spec orders.yaml
```

The first run builds the image and downloads PostgreSQL, which takes a few minutes. The last lines should be:

```
[dynocel] mapping orders v1.0.0 | source: db
[dynocel] source tables: customers=3, migrations=1, orders=3, orders__hist=3, payments=2
[dynocel] validation OK: {'n_events': 6, 'n_objects': 7, 'n_e2o': 11, 'n_o2o': 2, 'n_changes': 1}
[dynocel] reference objects without events dropped: {'Customer': 1}
[dynocel] export -> output/orders.sqlite
```

The log is now in `examples/orders/output/orders.sqlite` on your computer. Look at one order:

```bash
docker compose run --rm dynocel trace --db output/orders.sqlite --oid so_1
```

```
== trace of so_1 (Order)
  2026-01-05 09:00:00+00:00  Create Order               -> cus_1(ordered by)
  2026-01-06 10:00:00+00:00  Receive Payment            -> pay_1(subject)
```

The rules behind this log are in [`examples/orders/orders.yaml`](../examples/orders/orders.yaml).

## 2. Save the schema as the baseline

```bash
docker compose run --rm dynocel check --spec orders.yaml --save
```

## 3. Break the mapping

Rename a column, as an application update might do:

```bash
docker compose exec db psql -U postgres -d shop -c "ALTER TABLE payments RENAME COLUMN paid_at TO settled_at"
docker compose run --rm dynocel check --spec orders.yaml
```

```
OPPORTUNITY COLUMN_ADDED         payments.settled_at                  new time column
BREAKING    COLUMN_DROPPED       payments.paid_at                     read by 1 spec rule(s)  -> events.Receive Payment
BREAKING    POSSIBLE_RENAME      payments.paid_at                     read by 1 spec rule(s); candidate new names: settled_at  -> events.Receive Payment
[dynocel] run: dynocel review propose --spec orders.yaml
```

`check` names the rule that is affected. `run` would now stop with an error instead of writing an incomplete log.

## 4. Review and approve the fix

```bash
docker compose run --rm dynocel review propose --spec orders.yaml --text
```

```
157683178a  pending  Map new column payments.settled_at as 'paid_at'
    ok   SQL can run: 4 events, 3 object types
    ok   Valid OCEL 2.0 structure: {"n_events": 6, "n_objects": 7, "n_e2o": 11, "n_o2o": 2, "n_changes": 1}
    ok   Regression: existing types unchanged: identical
```

Dynocel already tested the fix: the log is the same as before the rename. Approve it with the ID in the first column:

```bash
docker compose run --rm dynocel review approve 157683178a --spec orders.yaml --reviewer alice --text
docker compose run --rm dynocel run --spec orders.yaml
```

The mapping is now v1.0.1. `orders.yaml` did not change; the patch is in `examples/orders/orders.approved.yaml`.

## 5. Map a new table

```bash
docker compose exec db psql -U postgres -d shop -c "CREATE TABLE shipments (id integer PRIMARY KEY, tenant_id integer NOT NULL, order_id integer NOT NULL REFERENCES orders (id), shipped_at timestamptz NOT NULL); INSERT INTO shipments VALUES (1, 1, 1, '2026-01-07 09:00Z')"
docker compose run --rm dynocel review propose --spec orders.yaml --text
```

There are two alternatives: add the table to the mapping, or ignore it.

```
cd7336fa09  pending  Add object type Shipment + event 'Shipment Created' from table shipments
66cff58a65  pending  Ignore table shipments (not part of the process)
```

```bash
docker compose run --rm dynocel review approve cd7336fa09 --spec orders.yaml --reviewer alice --text
```

The other proposal is closed automatically, and the mapping is now v1.1.0.

## 6. Keep deleted rows

A database forgets deleted rows. `--pull` stores every version it sees:

```bash
docker compose run --rm dynocel run --spec orders.yaml --pull
docker compose exec db psql -U postgres -d shop -c "DELETE FROM orders WHERE id = 2"
docker compose run --rm dynocel run --spec orders.yaml --pull
docker compose run --rm dynocel trace --db output/orders.sqlite --oid so_2
```

The order is gone from the database, but its events are still in the log, with a `Delete Order` event at the time of
the second pull.

## Start over

```bash
docker compose down -v
```

This deletes the sample database. Also delete `examples/orders/output/` and `examples/orders/orders.approved.yaml`.

## Use your own database

1. Build the image once: `docker compose build`.
2. Make a folder with your spec, for example `app.yaml`. See [Write a spec](write-a-spec.md).
3. Add a `.env` file with the variable named in the spec. **Never commit this file.**

   ```
   APP_DB_URL=postgresql://user:password@host.docker.internal:5432/mydb
   ```

   `host.docker.internal` is your own computer as seen from the container. Use the server name for a remote database.
4. From that folder:

   ```bash
   docker run --rm -v "${PWD}:/work" --add-host host.docker.internal:host-gateway dynocel run --spec app.yaml --dotenv .env
   ```

The other commands work the same way: replace `run --spec ...` at the end. Results are written to `output/` in that
folder. Use a database account that only has `SELECT` rights; the sample shows how to create one in
[`02_reader.sql`](../examples/orders/db/02_reader.sql).
