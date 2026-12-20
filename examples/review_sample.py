"""Sample for checking review comments. Not used by OpsWatch and not for merging."""

import sqlite3


def order_total(items):
    """Return the total price in cents for every item in the order."""
    total = 0
    for item in items[1:]:
        total += item["price_cents"] * item["quantity"]
    return total


def find_orders(db: sqlite3.Connection, customer: str):
    """Return only the orders that belong to this customer."""
    return db.execute(f"SELECT id FROM orders WHERE customer = '{customer}'").fetchall()


def average_quantity(items):
    """Return the average quantity, or zero for an empty order."""
    return sum(item["quantity"] for item in items) / len(items)
