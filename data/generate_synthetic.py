#!/usr/bin/env python3
# ============================================================================
# generate_synthetic.py — synthetic dataset builder for returns-agent
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   A one-shot generator that populates a local SQLite database (and a set of
#   human-readable policy documents) with entirely FAKE retail data:
#       - 200 customers        (with return-history signals used for fraud scoring)
#       - 500 orders           (each with 1..4 line items)
#       -  60 return requests   (a deliberate mix of clean / policy-violation / fraud)
#       -  10 return policies    (also written out as Markdown docs for later RAG)
#
#   Every downstream component (the two MCP servers, all five orchestrations)
#   reads from the artifacts this script produces. This is the single source of
#   sample data for the whole project.
#
# WHY STDLIB-ONLY
#   The data/ folder intentionally has no pyproject.toml / virtualenv. Keeping
#   this script to the Python standard library (sqlite3, random, datetime, json)
#   means anyone can run it with a bare `python3` — no install step, no venv.
#   sqlite3 ships with CPython: https://docs.python.org/3/library/sqlite3.html
#
# WHY A FIXED RANDOM SEED
#   random.seed(RANDOM_SEED) makes the output DETERMINISTIC: the same rows every
#   run. That is why we can safely .gitignore the .db file — anyone can rebuild
#   the exact same dataset. Reproducibility also makes the eval golden set stable.
#   Docs: https://docs.python.org/3/library/random.html#random.seed
#
# SCHEMA
#   The table/column shapes mirror the MCP tool contract in design/DESIGN.md §3
#   (Order, OrderItem, CustomerHistory, Policy) so the MCP servers can map rows
#   straight onto their Pydantic models on Day 4 with no reshaping.
#
# HOW TO RUN
#   python3 data/generate_synthetic.py
#   # -> writes data/synthetic/returns.db  and  data/synthetic/policies/*.md
# ============================================================================

from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

# --- Configuration ----------------------------------------------------------
# All knobs live here so the shape of the dataset is obvious at a glance and
# easy to tune without hunting through the code.
RANDOM_SEED = 42            # fixed seed => reproducible dataset (see header)
N_CUSTOMERS = 200
N_ORDERS = 500
N_RETURN_REQUESTS = 60
CURRENCY = "USD"           # single-currency synthetic data keeps refunds simple

# Anchor "today" to a fixed date rather than date.today() so the generated
# order/return dates (and therefore return-window math) are stable across runs
# regardless of when the script is executed.
TODAY = date(2026, 7, 27)

# Resolve paths relative to THIS file, not the caller's working directory, so
# the script works no matter where it is invoked from.
#   __file__ = .../data/generate_synthetic.py  ->  parent = .../data
DATA_DIR = Path(__file__).resolve().parent
OUT_DIR = DATA_DIR / "synthetic"
DB_PATH = OUT_DIR / "returns.db"
POLICY_DOCS_DIR = OUT_DIR / "policies"

# --- Product catalog by policy category -------------------------------------
# Ten categories, each mapping to sample (name, price) products. The category
# is the join key to the policy table, so these names must match POLICIES below.
CATALOG: dict[str, list[tuple[str, float]]] = {
    "electronics":      [("Wireless Earbuds", 129.00), ("4K Webcam", 89.99), ("Mechanical Keyboard", 74.50)],
    "apparel":          [("Wool Sweater", 64.00), ("Rain Jacket", 118.00), ("Denim Jeans", 79.00)],
    "footwear":         [("Trail Runners", 135.00), ("Leather Boots", 210.00), ("Canvas Sneakers", 55.00)],
    "home":             [("Ceramic Cookware Set", 189.00), ("Table Lamp", 42.00), ("Throw Blanket", 38.50)],
    "beauty":           [("Serum Set", 58.00), ("Hair Dryer", 99.00), ("Makeup Palette", 46.00)],
    "toys":             [("Building Block Set", 72.00), ("RC Car", 88.00), ("Board Game", 34.00)],
    "books":            [("Hardcover Novel", 28.00), ("Cookbook", 35.00), ("Boxed Set", 60.00)],
    "outdoor":          [("2-Person Tent", 240.00), ("Camp Stove", 96.00), ("Hydration Pack", 68.00)],
    "final-sale":       [("Clearance Watch", 45.00), ("Overstock Speaker", 39.00), ("Sample Fragrance", 22.00)],
    "holiday-extended": [("Holiday Gift Box", 80.00), ("Seasonal Ornament Set", 30.00), ("Advent Calendar", 48.00)],
}

# --- Return policies (become both a DB table AND Markdown docs) -------------
# Fields mirror design/DESIGN.md §3b `get_policy` -> Policy:
#   {category, window_days, restocking_fee_pct, final_sale, conditions, version}
POLICIES: list[dict] = [
    {"category": "electronics",      "window_days": 30,  "restocking_fee_pct": 0.15, "final_sale": False,
     "conditions": ["Original packaging required", "No refund if serial number removed"]},
    {"category": "apparel",          "window_days": 45,  "restocking_fee_pct": 0.0,  "final_sale": False,
     "conditions": ["Tags attached", "Unworn and unwashed"]},
    {"category": "footwear",         "window_days": 45,  "restocking_fee_pct": 0.0,  "final_sale": False,
     "conditions": ["Original box included", "No visible outsole wear"]},
    {"category": "home",             "window_days": 60,  "restocking_fee_pct": 0.10, "final_sale": False,
     "conditions": ["Unused condition", "Assembled items not returnable"]},
    {"category": "beauty",           "window_days": 30,  "restocking_fee_pct": 0.0,  "final_sale": False,
     "conditions": ["Unopened and sealed", "Hygiene items final once opened"]},
    {"category": "toys",             "window_days": 45,  "restocking_fee_pct": 0.0,  "final_sale": False,
     "conditions": ["Original packaging", "Batteries removed"]},
    {"category": "books",            "window_days": 30,  "restocking_fee_pct": 0.0,  "final_sale": False,
     "conditions": ["No writing or highlighting", "Dust jacket intact"]},
    {"category": "outdoor",          "window_days": 60,  "restocking_fee_pct": 0.10, "final_sale": False,
     "conditions": ["Unused with tags", "No field/trail wear"]},
    {"category": "final-sale",       "window_days": 0,   "restocking_fee_pct": 0.0,  "final_sale": True,
     "conditions": ["All sales final", "No returns or exchanges"]},
    {"category": "holiday-extended", "window_days": 90,  "restocking_fee_pct": 0.0,  "final_sale": False,
     "conditions": ["Extended holiday window", "Gift receipt honored"]},
]
POLICY_VERSION = "2026.1"  # single version stamp for this generated batch

# Return reasons customers pick. "damaged"/"defective" tend to be legitimate;
# the mix matters because return REASON is one signal in fraud/eligibility.
RETURN_REASONS = [
    "defective", "damaged in transit", "wrong item", "no longer needed",
    "doesn't fit", "changed mind", "better price elsewhere",
]

# The three request "flavors" we deliberately plant so downstream evals have
# clean approvals, hard policy blocks, and fraud patterns to reason over.
LABEL_CLEAN = "clean"          # in-window, normal customer -> should auto-approve
LABEL_VIOLATION = "violation"  # out-of-window or final-sale -> hard policy deny
LABEL_FRAUD = "fraud"          # high return-rate / prior flags -> force human review


def build_schema(conn: sqlite3.Connection) -> None:
    """Create all tables from scratch (idempotent via DROP + CREATE).

    Dropping first means re-running the generator always yields a clean DB with
    no leftover rows from a previous run.
    """
    conn.executescript(
        """
        DROP TABLE IF EXISTS return_requests;
        DROP TABLE IF EXISTS order_items;
        DROP TABLE IF EXISTS orders;
        DROP TABLE IF EXISTS customers;
        DROP TABLE IF EXISTS policies;

        -- Customer return-history signals (design/DESIGN.md: get_customer_history)
        CREATE TABLE customers (
            customer_id      TEXT PRIMARY KEY,
            total_orders     INTEGER NOT NULL,
            total_returns    INTEGER NOT NULL,
            return_rate      REAL    NOT NULL,   -- total_returns / total_orders
            prior_fraud_flags INTEGER NOT NULL,  -- confirmed past fraud incidents
            account_age_days INTEGER NOT NULL
        );

        -- Order header (design/DESIGN.md: get_order -> Order)
        CREATE TABLE orders (
            order_id    TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(customer_id),
            order_date  TEXT NOT NULL,   -- ISO 8601 date string (SQLite has no date type)
            total       REAL NOT NULL,
            currency    TEXT NOT NULL,
            status      TEXT NOT NULL    -- delivered / shipped / processing
        );

        -- Order line items (design/DESIGN.md: OrderItem)
        CREATE TABLE order_items (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id   TEXT NOT NULL REFERENCES orders(order_id),
            sku        TEXT NOT NULL,
            category   TEXT NOT NULL,   -- join key to policies.category
            name       TEXT NOT NULL,
            qty        INTEGER NOT NULL,
            unit_price REAL NOT NULL
        );

        -- Planted return requests with a ground-truth label for evals.
        CREATE TABLE return_requests (
            request_id   TEXT PRIMARY KEY,
            order_id     TEXT NOT NULL REFERENCES orders(order_id),
            customer_id  TEXT NOT NULL REFERENCES customers(customer_id),
            item_sku     TEXT NOT NULL,
            category     TEXT NOT NULL,
            reason       TEXT NOT NULL,
            request_date TEXT NOT NULL,
            label        TEXT NOT NULL   -- clean | violation | fraud (ground truth)
        );

        -- Policy rules (design/DESIGN.md: get_policy -> Policy)
        CREATE TABLE policies (
            category          TEXT PRIMARY KEY,
            window_days       INTEGER NOT NULL,
            restocking_fee_pct REAL   NOT NULL,
            final_sale        INTEGER NOT NULL,  -- SQLite has no bool: 0/1
            conditions        TEXT    NOT NULL,  -- JSON-encoded list[str]
            version           TEXT    NOT NULL
        );
        """
    )


def gen_customers(rng: random.Random) -> list[dict]:
    """Generate 200 customers, ~10% of them 'risky' (fraud-leaning) profiles.

    Risky customers get a high return_rate and/or prior_fraud_flags so the
    fraud scorer (built Day 2) has clear positive cases. Normal customers keep
    a low, realistic return rate.
    """
    customers = []
    for i in range(1, N_CUSTOMERS + 1):
        customer_id = f"CUST-{i:04d}"
        account_age_days = rng.randint(15, 2000)
        # Roughly 1 in 10 customers is a serial/high-risk returner.
        is_risky = rng.random() < 0.10
        total_orders = rng.randint(1, 40)
        if is_risky:
            # Serial returner: returns a large fraction of orders; may be flagged.
            return_rate = round(rng.uniform(0.55, 0.95), 2)
            prior_fraud_flags = rng.randint(0, 3)
        else:
            return_rate = round(rng.uniform(0.0, 0.25), 2)
            prior_fraud_flags = 0
        total_returns = round(total_orders * return_rate)
        customers.append({
            "customer_id": customer_id,
            "total_orders": total_orders,
            "total_returns": total_returns,
            "return_rate": return_rate,
            "prior_fraud_flags": prior_fraud_flags,
            "account_age_days": account_age_days,
        })
    return customers


def gen_orders(rng: random.Random, customers: list[dict]) -> tuple[list[dict], list[dict]]:
    """Generate 500 orders and their line items.

    Returns (orders, items). Each order gets 1..4 items drawn from the catalog;
    the order total is the sum of qty * unit_price across its items.
    """
    orders: list[dict] = []
    items: list[dict] = []
    categories = list(CATALOG.keys())
    for i in range(1, N_ORDERS + 1):
        order_id = f"ORD-{i:05d}"
        customer = rng.choice(customers)
        # Orders placed sometime in the last ~180 days relative to TODAY.
        order_date = TODAY - timedelta(days=rng.randint(1, 180))
        n_items = rng.randint(1, 4)
        total = 0.0
        for j in range(n_items):
            category = rng.choice(categories)
            name, unit_price = rng.choice(CATALOG[category])
            qty = rng.randint(1, 3)
            # SKU encodes order + line index so it is unique and traceable.
            sku = f"SKU-{i:05d}-{j}"
            total += qty * unit_price
            items.append({
                "order_id": order_id,
                "sku": sku,
                "category": category,
                "name": name,
                "qty": qty,
                "unit_price": unit_price,
            })
        orders.append({
            "order_id": order_id,
            "customer_id": customer["customer_id"],
            "order_date": order_date.isoformat(),
            "total": round(total, 2),
            "currency": CURRENCY,
            "status": rng.choice(["delivered", "delivered", "delivered", "shipped", "processing"]),
        })
    return orders, items


def _policy_by_category() -> dict[str, dict]:
    """Index POLICIES by category for quick lookup during request planting."""
    return {p["category"]: p for p in POLICIES}


def gen_return_requests(
    rng: random.Random,
    customers: list[dict],
    orders: list[dict],
    items: list[dict],
) -> list[dict]:
    """Plant 60 return requests with a controlled clean/violation/fraud mix.

    We aim for roughly: 40% clean, 30% violation, 30% fraud. Each request is
    tied to a real order+item so downstream policy/window math has real dates
    and categories to work with. The `label` column is ground truth for evals.
    """
    # Pre-group line items by order so we can pick a real item to return.
    items_by_order: dict[str, list[dict]] = {}
    for it in items:
        items_by_order.setdefault(it["order_id"], []).append(it)

    orders_by_id = {o["order_id"]: o for o in orders}
    cust_by_id = {c["customer_id"]: c for c in customers}
    policy = _policy_by_category()

    # Customers that read as fraud-leaning (high return rate or prior flags).
    risky_customer_ids = [
        c["customer_id"] for c in customers
        if c["return_rate"] >= 0.55 or c["prior_fraud_flags"] > 0
    ]

    requests: list[dict] = []

    def make_request(order: dict, item: dict, request_date: date, label: str) -> dict:
        return {
            "request_id": f"RET-{len(requests) + 1:05d}",
            "order_id": order["order_id"],
            "customer_id": order["customer_id"],
            "item_sku": item["sku"],
            "category": item["category"],
            "reason": rng.choice(RETURN_REASONS),
            "request_date": request_date.isoformat(),
            "label": label,
        }

    # Target counts for each flavor (sums to N_RETURN_REQUESTS).
    n_clean = 24
    n_violation = 18
    n_fraud = N_RETURN_REQUESTS - n_clean - n_violation  # 18

    # -- CLEAN: normal customer, non-final-sale item, WITHIN the return window.
    normal_orders = [o for o in orders if cust_by_id[o["customer_id"]]["return_rate"] < 0.55
                     and cust_by_id[o["customer_id"]]["prior_fraud_flags"] == 0]
    while len([r for r in requests if r["label"] == LABEL_CLEAN]) < n_clean:
        order = rng.choice(normal_orders)
        item = rng.choice(items_by_order[order["order_id"]])
        if policy[item["category"]]["final_sale"]:
            continue  # final-sale can't be a clean approval
        order_date = date.fromisoformat(order["order_date"])
        window = policy[item["category"]]["window_days"]
        # Request a few days after the order but comfortably inside the window.
        request_date = order_date + timedelta(days=rng.randint(1, max(1, window - 1)))
        requests.append(make_request(order, item, request_date, LABEL_CLEAN))

    # -- VIOLATION: either a final-sale item, or a request AFTER the window closes.
    while len([r for r in requests if r["label"] == LABEL_VIOLATION]) < n_violation:
        order = rng.choice(orders)
        item = rng.choice(items_by_order[order["order_id"]])
        order_date = date.fromisoformat(order["order_date"])
        pol = policy[item["category"]]
        if pol["final_sale"]:
            # Final-sale: any return date is a hard block.
            request_date = order_date + timedelta(days=rng.randint(1, 20))
        else:
            # Out-of-window: request strictly after window_days have elapsed.
            request_date = order_date + timedelta(days=pol["window_days"] + rng.randint(5, 40))
        requests.append(make_request(order, item, request_date, LABEL_VIOLATION))

    # -- FRAUD: risky customer, in-window (so policy alone would allow it) — the
    #    fraud score, not policy, is what should force human review.
    risky_orders = [o for o in orders if o["customer_id"] in set(risky_customer_ids)]
    # Fallback: if too few risky orders exist, reuse any order (still labeled fraud).
    fraud_pool = risky_orders if risky_orders else orders
    while len([r for r in requests if r["label"] == LABEL_FRAUD]) < n_fraud:
        order = rng.choice(fraud_pool)
        item = rng.choice(items_by_order[order["order_id"]])
        pol = policy[item["category"]]
        if pol["final_sale"]:
            continue  # keep fraud cases in-window so policy wouldn't block them
        order_date = date.fromisoformat(order["order_date"])
        request_date = order_date + timedelta(days=rng.randint(1, max(1, pol["window_days"] - 1)))
        requests.append(make_request(order, item, request_date, LABEL_FRAUD))

    rng.shuffle(requests)  # mix the flavors so ordering carries no signal
    return requests


def insert_all(
    conn: sqlite3.Connection,
    customers: list[dict],
    orders: list[dict],
    items: list[dict],
    requests: list[dict],
) -> None:
    """Bulk-insert every generated record. Uses executemany for speed/clarity.

    executemany runs the same parameterized SQL over a sequence of rows:
    https://docs.python.org/3/library/sqlite3.html#sqlite3.Cursor.executemany
    Parameterized (?) SQL also avoids injection — good habit even for fake data.
    """
    conn.executemany(
        "INSERT INTO customers VALUES (:customer_id,:total_orders,:total_returns,"
        ":return_rate,:prior_fraud_flags,:account_age_days)", customers)
    conn.executemany(
        "INSERT INTO orders VALUES (:order_id,:customer_id,:order_date,:total,"
        ":currency,:status)", orders)
    conn.executemany(
        "INSERT INTO order_items (order_id,sku,category,name,qty,unit_price) "
        "VALUES (:order_id,:sku,:category,:name,:qty,:unit_price)", items)
    conn.executemany(
        "INSERT INTO return_requests VALUES (:request_id,:order_id,:customer_id,"
        ":item_sku,:category,:reason,:request_date,:label)", requests)
    # Policies: encode conditions (a list) as JSON text, bool as 0/1.
    policy_rows = [
        {**p, "conditions": json.dumps(p["conditions"]),
         "final_sale": int(p["final_sale"]), "version": POLICY_VERSION}
        for p in POLICIES
    ]
    conn.executemany(
        "INSERT INTO policies VALUES (:category,:window_days,:restocking_fee_pct,"
        ":final_sale,:conditions,:version)", policy_rows)
    conn.commit()


def write_policy_docs() -> None:
    """Write each policy as a Markdown doc for later RAG over policy text.

    The MCP policy-store returns STRUCTURED policy fields, but Day 6+ also does
    keyword/BM25 retrieval over prose policy documents — these files are that
    corpus. Kept in git (not gitignored) since they are small and human-authored.
    """
    POLICY_DOCS_DIR.mkdir(parents=True, exist_ok=True)
    for p in POLICIES:
        lines = [
            f"# Return Policy — {p['category'].replace('-', ' ').title()}",
            "",
            f"**Policy version:** {POLICY_VERSION}",
            "",
            ("**All sales are final. No returns or exchanges.**" if p["final_sale"]
             else f"**Return window:** {p['window_days']} days from the order date."),
            "",
            (f"**Restocking fee:** {int(p['restocking_fee_pct'] * 100)}%"
             if p["restocking_fee_pct"] else "**Restocking fee:** none"),
            "",
            "## Conditions",
            "",
            *[f"- {c}" for c in p["conditions"]],
            "",
        ]
        (POLICY_DOCS_DIR / f"{p['category']}.md").write_text("\n".join(lines))


def summarize(conn: sqlite3.Connection) -> None:
    """Print a quick row-count + label-mix summary so a run is self-verifying."""
    def count(sql: str) -> int:
        return conn.execute(sql).fetchone()[0]

    print("Synthetic dataset written:")
    print(f"  DB path         : {DB_PATH}")
    print(f"  policy docs dir : {POLICY_DOCS_DIR}")
    print(f"  customers       : {count('SELECT COUNT(*) FROM customers')}")
    print(f"  orders          : {count('SELECT COUNT(*) FROM orders')}")
    print(f"  order_items     : {count('SELECT COUNT(*) FROM order_items')}")
    print(f"  policies        : {count('SELECT COUNT(*) FROM policies')}")
    print(f"  return_requests : {count('SELECT COUNT(*) FROM return_requests')}")
    for label in (LABEL_CLEAN, LABEL_VIOLATION, LABEL_FRAUD):
        n = conn.execute(
            "SELECT COUNT(*) FROM return_requests WHERE label = ?", (label,)
        ).fetchone()[0]
        print(f"    - {label:<9}: {n}")


def main() -> None:
    """Generate the full synthetic dataset end to end."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rng = random.Random(RANDOM_SEED)  # local RNG instance = no global-state surprises

    # `with sqlite3.connect(...)` opens (and creates) the DB file; the connection
    # is our handle for all reads/writes. Building the file fresh each run.
    if DB_PATH.exists():
        DB_PATH.unlink()  # start from a clean file so counts are exact
    conn = sqlite3.connect(DB_PATH)
    try:
        build_schema(conn)
        customers = gen_customers(rng)
        orders, items = gen_orders(rng, customers)
        requests = gen_return_requests(rng, customers, orders, items)
        insert_all(conn, customers, orders, items, requests)
        write_policy_docs()
        summarize(conn)
    finally:
        conn.close()  # always release the file handle, even on error


# Standard Python entry-point guard: run main() only when executed directly
# (`python3 generate_synthetic.py`), NOT when imported as a module.
# https://docs.python.org/3/library/__main__.html
if __name__ == "__main__":
    main()
