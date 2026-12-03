"""持久化合成账单和退款核验单。沙盒没有支付渠道连接。"""

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


DEMO_USER_ID = "u1001"
DEMO_ORDER_ID = "ORD-20261024"


class ReviewAlreadyDecided(Exception):
    """A different final decision has already been recorded."""


_REVIEW_FROM = """
    FROM refund_reviews r
    JOIN orders o ON o.order_id = r.order_id
    LEFT JOIN refund_review_decisions d ON d.review_id = r.review_id
"""
_REVIEW_SELECT = """
    SELECT r.review_id, r.order_id, o.user_id, r.created_at,
           COALESCE(d.decision, r.status) AS status, d.reason, d.decided_at, d.reviewer_id
""" + _REVIEW_FROM


class SandboxStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=3)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode = WAL").fetchone()
            db.executescript("""
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    product TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    total_cents INTEGER NOT NULL CHECK (total_cents > 0)
                );
                CREATE TABLE IF NOT EXISTS billing_ledger (
                    entry_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL REFERENCES orders(order_id),
                    status TEXT NOT NULL CHECK (status IN ('settled', 'authorization_hold')),
                    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0)
                );
                CREATE TABLE IF NOT EXISTS refund_reviews (
                    review_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
                    status TEXT NOT NULL CHECK (status = 'pending_manual_review'),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS refund_review_decisions (
                    review_id TEXT PRIMARY KEY REFERENCES refund_reviews(review_id),
                    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
                    reason TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 500),
                    reviewer_id TEXT NOT NULL,
                    decided_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_refund_reviews_queue
                    ON refund_reviews(created_at, review_id);
            """)
            with db:
                db.execute("""
                    INSERT INTO orders VALUES (?, ?, 'ServicePilot Pro 月度订阅', 'CNY', 19900)
                    ON CONFLICT(order_id) DO NOTHING
                """, (DEMO_ORDER_ID, DEMO_USER_ID))
                db.executemany("""
                    INSERT INTO billing_ledger VALUES (?, ?, ?, 19900)
                    ON CONFLICT(entry_id) DO NOTHING
                """, [("CHG-DEMO-01", DEMO_ORDER_ID, "settled"),
                      ("CHG-DEMO-02", DEMO_ORDER_ID, "authorization_hold")])

    def order_ledger(self, user_id: str, order_id: str) -> dict | None:
        with closing(self._connect()) as db:
            return self._order_ledger(db, user_id, order_id)

    @staticmethod
    def _order_ledger(db, user_id, order_id) -> dict | None:
        order = db.execute("""
            SELECT order_id, product, currency, total_cents FROM orders
            WHERE user_id = ? AND order_id = ?
        """, (user_id, order_id)).fetchone()
        if order is None:
            return None
        entries = db.execute("""
            SELECT entry_id, status, amount_cents FROM billing_ledger
            WHERE order_id = ? ORDER BY entry_id
        """, (order_id,)).fetchall()
        return {**dict(order), "entries": [dict(entry) for entry in entries]}

    def submit_refund_review(self, user_id: str, order_id: str) -> dict | None:
        """当前沙盒每个订单对应一张核验单，跨会话与进程重试复用原单。"""
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT INTO refund_reviews (review_id, order_id, status, created_at)
                SELECT ?, order_id, 'pending_manual_review', ? FROM orders
                WHERE user_id = ? AND order_id = ?
                ON CONFLICT(order_id) DO NOTHING
            """, (f"RFD-{uuid4().hex.upper()}", datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  user_id, order_id))
            row = db.execute(_REVIEW_SELECT + " WHERE o.user_id = ? AND r.order_id = ?",
                             (user_id, order_id)).fetchone()
            return self._customer_fields(dict(row)) if row is not None else None

    def refund_review(self, user_id: str, review_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute(_REVIEW_SELECT + " WHERE o.user_id = ? AND r.review_id = ?",
                             (user_id, review_id)).fetchone()
            return self._customer_fields(self._detail(db, row)) if row is not None else None

    def refund_review_for_order(self, user_id: str, order_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute(_REVIEW_SELECT + " WHERE o.user_id = ? AND r.order_id = ?",
                             (user_id, order_id)).fetchone()
            return self._customer_fields(dict(row)) if row is not None else None

    @staticmethod
    def _customer_fields(review):
        return {key: value for key, value in review.items() if key not in {"user_id", "reviewer_id"}}

    def _detail(self, db, row):
        return {**dict(row), "ledger": self._order_ledger(db, row["user_id"], row["order_id"])}

    def review_queue(self, status: str, limit: int, offset: int) -> dict:
        condition = "" if status == "all" else " WHERE COALESCE(d.decision, r.status) = ?"
        params = () if status == "all" else (status,)
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) " + _REVIEW_FROM + condition, params).fetchone()[0]
            rows = db.execute(_REVIEW_SELECT + condition + " ORDER BY r.created_at, r.review_id LIMIT ? OFFSET ?",
                              (*params, limit, offset)).fetchall()
        return {"items": [dict(row) for row in rows], "total": total, "limit": limit, "offset": offset}

    def admin_review(self, review_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute(_REVIEW_SELECT + " WHERE r.review_id = ?", (review_id,)).fetchone()
            return self._detail(db, row) if row is not None else None

    def decide_review(self, review_id: str, reviewer_id: str, decision: str, reason: str) -> dict | None:
        # The old schema and its pending rows stay intact. An immutable row stores
        # the sole final decision, including who made it and what the customer sees.
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT INTO refund_review_decisions (review_id, decision, reason, reviewer_id, decided_at)
                SELECT review_id, ?, ?, ?, ? FROM refund_reviews WHERE review_id = ?
                ON CONFLICT(review_id) DO NOTHING
            """, (decision, reason, reviewer_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), review_id))
            row = db.execute(_REVIEW_SELECT + " WHERE r.review_id = ?", (review_id,)).fetchone()
            if row is None:
                return None
            if (row["status"], row["reason"], row["reviewer_id"]) != (decision, reason, reviewer_id):
                raise ReviewAlreadyDecided
            return self._detail(db, row)
