# Write a spec for your own database

This guide builds a spec step by step on the sample database, so you can run every step. Then apply the same steps to
your own tables. The commands need Docker, as in
[Getting started](getting-started.md). If you followed that guide, start over first, because it changes the database.

## 1. Decide what the objects and events are

- An **object** is a thing the process works on: an order, a payment, a customer. It is usually a table with an ID.
- An **event** is something that happened at a known time: order created, payment received. Look for time columns.

For the sample shop:

| Table | Becomes |
|---|---|
| `orders` | object `Order`; events `Create Order` (`created_at`) and `Cancel Order` (`updated_at` when cancelled) |
| `payments` | object `Payment`; event `Receive Payment` (`paid_at`) |
| `customers` | object `Customer`; it has no time column, so no event of its own |
| `migrations` | nothing: it is a technical table |

A table without a time column cannot produce an event. `updated_at` only shows the **last** change, so use it for an
event only when the status tells you what that change was.

## 2. Start with one object and one event

[`examples/orders/first.yaml`](../examples/orders/first.yaml):

```yaml
spec_format: 1
mapping: first
version: 1.0.0

source:
  database: APP_DB_URL        # name of the variable, not the URL itself

objects:
  Order:
    sql: SELECT oid('so', id) AS oid, code FROM orders

events:
  Create Order:
    sql: SELECT oid('e_order', id) AS eid, created_at AS time, oid('so', id) AS so FROM orders
    e2o:
      - {column: so, type: Order, qualifier: subject}
```

- `oid('so', id)` makes the ID `so_1`. Use the same prefix everywhere for the same object type.
- An event query returns `eid`, `time`, and one column per object it involves. `e2o` names those columns.
- Every event needs at least one object, and every object needs at least one event.

```bash
docker compose run --rm dynocel run --spec first.yaml
```

```
[dynocel] mapping first v1.0.0 | source: db
[dynocel] source tables: customers=3, migrations=1, orders=3, payments=2
[dynocel] WARNING: source tables neither used nor ignored: ['customers', 'migrations', 'payments']
[dynocel] validation OK: {'n_events': 3, 'n_objects': 3, 'n_e2o': 3, 'n_o2o': 0, 'n_changes': 0}
[dynocel] export -> output/first.sqlite
```

The warning lists the tables you have not decided on yet. The next steps make it empty.

## 3. Add the remaining rules

**Another event, with an attribute and two objects.** List the attribute under `attributes`:

```yaml
  Receive Payment:
    sql: |
      SELECT oid('e_pay', p.id) AS eid, p.paid_at AS time, p.amount,
             oid('pay', p.id) AS pay, oid('so', o.id) AS so
      FROM payments p
      JOIN orders o ON o.code = p.order_code AND o.tenant_id = p.tenant_id
    attributes: [amount]
    e2o:
      - {column: pay, type: Payment, qualifier: subject}
      - {column: so, type: Order, qualifier: settles}
```

**An event from a status:**

```yaml
  Cancel Order:
    sql: SELECT oid('e_cancel', id) AS eid, updated_at AS time, oid('so', id) AS so FROM orders WHERE status = 'Cancelled'
    e2o:
      - {column: so, type: Order, qualifier: subject}
```

**Master data.** Customers that never ordered have no event. `reference: true` allows that and leaves them out:

```yaml
  Customer:
    reference: true
    sql: SELECT oid('cus', id) AS oid, name FROM customers
```

**A relation between objects:**

```yaml
o2o:
  - source: Payment
    target: Order
    qualifier: pays
    sql: |
      SELECT oid('pay', p.id) AS src, oid('so', o.id) AS tgt
      FROM payments p
      JOIN orders o ON o.code = p.order_code AND o.tenant_id = p.tenant_id
```

**A table you leave out on purpose.** Write down why:

```yaml
ignore:
  - {table: migrations, reason: "migration log, not a business process"}
```

The finished version is [`orders.yaml`](../examples/orders/orders.yaml). It reads `orders__hist` instead of `orders`, so that
deleted orders stay in the log; see [Common cases](#common-cases).

## 4. Check the result

Run these with `docker compose run --rm dynocel ...` as above.

1. `run` prints no warning about unused tables.
2. Compare a few counts with the database, for example the number of `Create Order` events and `SELECT count(*) FROM orders`.
3. Pick an object you know and read its trace: `dynocel trace --db output/orders.sqlite --oid so_1`.
4. Save the baseline: `dynocel check --spec orders.yaml --save`. From now on `check` reports schema changes.

## Common cases

| Situation | What to do |
|---|---|
| One event involves many objects, such as an order with several lines | Return one row per line with the same `eid` and `time`. Dynocel merges them into one event |
| Rows are deleted or overwritten in the source | List the table under `history`, read `<table>__hist`, and run with `--pull` regularly |
| Several databases, as in microservices | Use `source.databases: {sales: SALES_DB_URL, stock: STOCK_DB_URL}`; tables become `sales__orders`, `stock__items` |
| Several tenants in one database | Add every tenant table to `tenant.filters` and use `--tenant`. Join on the tenant column as well when codes repeat |
| A table or column exists only in some installations | List it under `source.optional`; it is filled with an empty table or NULL |
| An attribute of an object changes over time | Use `object_changes` |

For tables with `history`, `_last` marks the newest version of a row and `_op` is `I`, `U` or `D`:

```sql
SELECT ... FROM orders__hist WHERE _last                  -- latest version, including deleted rows
SELECT ... FROM orders__hist WHERE _op = 'D' AND _last    -- deleted rows; _pulled_at is the time
```

## SQL notes

Queries run in **SQLite**, on a copy of the tables. Differences from PostgreSQL:

| PostgreSQL | In a spec |
|---|---|
| `created_at::date` | `date(created_at)` |
| `created_at + interval '1 second'` | `ts_add(created_at, 1)` |
| `data->>'status'` | `json_extract(data, '$.status')` |
| `is_active = true` | `is_active = 1` |
| `now()` | avoid it: the same data must always give the same log |

Timestamps are stored as UTC text, so comparing and sorting them works. A column without a time zone is read as UTC.
Use `ts_add(created_at, -25200)` if such a column holds UTC+7 local time.
`SELECT *` is not allowed: name the columns, so that Dynocel knows which ones matter to each rule.
