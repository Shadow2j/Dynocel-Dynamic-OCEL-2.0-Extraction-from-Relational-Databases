"""Data contoh: 2 tenant, 3 order, 2 pembayaran. Kode order sama antar-tenant dengan sengaja."""
import pandas as pd


def ts(text):
    return pd.Timestamp(text, tz="UTC")


def build():
    return {
        "customers": pd.DataFrame([
            {"id": 1, "tenant_id": 1, "name": "Ani"},
            {"id": 2, "tenant_id": 2, "name": "Budi"},
            {"id": 3, "tenant_id": 1, "name": "Belum pernah order"},
        ]),
        "orders": pd.DataFrame([
            {"id": 1, "tenant_id": 1, "customer_id": 1, "code": "SO-001", "status": "Paid",
             "created_at": ts("2026-01-05 09:00"), "updated_at": ts("2026-01-06 10:00")},
            {"id": 2, "tenant_id": 1, "customer_id": 1, "code": "SO-002", "status": "Cancelled",
             "created_at": ts("2026-01-05 11:00"), "updated_at": ts("2026-01-07 08:00")},
            {"id": 3, "tenant_id": 2, "customer_id": 2, "code": "SO-001", "status": "Paid",
             "created_at": ts("2026-01-08 09:00"), "updated_at": ts("2026-01-08 09:30")},
        ]),
        "payments": pd.DataFrame([
            {"id": 1, "tenant_id": 1, "order_code": "SO-001", "amount": 150000, "paid_at": ts("2026-01-06 10:00")},
            {"id": 2, "tenant_id": 2, "order_code": "SO-001", "amount": 90000, "paid_at": ts("2026-01-08 09:30")},
        ]),
        "migrations": pd.DataFrame([{"id": 1, "filename": "001_init.sql"}]),
    }
