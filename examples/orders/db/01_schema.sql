-- Same data as ../demo.py; tests/test_pg_live.py checks that both give the same log.
CREATE TABLE customers (
    id        integer PRIMARY KEY,
    tenant_id integer NOT NULL,
    name      text NOT NULL
);
CREATE TABLE orders (
    id          integer PRIMARY KEY,
    tenant_id   integer NOT NULL,
    customer_id integer NOT NULL REFERENCES customers (id),
    code        text NOT NULL,
    status      text NOT NULL,
    created_at  timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL
);
CREATE TABLE payments (
    id         integer PRIMARY KEY,
    tenant_id  integer NOT NULL,
    order_code text NOT NULL,
    amount     integer NOT NULL,
    paid_at    timestamptz NOT NULL
);
CREATE TABLE migrations (
    id       integer PRIMARY KEY,
    filename text NOT NULL
);

INSERT INTO customers VALUES
    (1, 1, 'Ani'),
    (2, 2, 'Budi'),
    (3, 1, 'Never ordered');
INSERT INTO orders VALUES
    (1, 1, 1, 'SO-001', 'Paid',      '2026-01-05 09:00Z', '2026-01-06 10:00Z'),
    (2, 1, 1, 'SO-002', 'Cancelled', '2026-01-05 11:00Z', '2026-01-07 08:00Z'),
    (3, 2, 2, 'SO-001', 'Paid',      '2026-01-08 09:00Z', '2026-01-08 09:30Z');
INSERT INTO payments VALUES
    (1, 1, 'SO-001', 150000, '2026-01-06 10:00Z'),
    (2, 2, 'SO-001', 90000,  '2026-01-08 09:30Z');
INSERT INTO migrations VALUES (1, '001_init.sql');
