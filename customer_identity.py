"""Explicitly established customer names; similarity is never identity evidence."""
from matching import text
from datetime import datetime, timezone
import uuid


def add_alias(db, customer_name, alias_name):
    customer_name, alias_name = customer_name.strip(), alias_name.strip()
    customer, alias = text(customer_name), text(alias_name)
    if not customer or not alias:
        raise ValueError('Enter both a customer name and an alias.')
    if db.in_transaction:
        raise ValueError('Finish the current transaction before changing aliases.')
    try:
        db.execute('BEGIN IMMEDIATE')
        for key in {customer, alias}:
            row = db.execute('SELECT customer_key FROM customer_alias WHERE alias_key=?', (key,)).fetchone()
            if row and row['customer_key'] != customer:
                raise ValueError('This name is already assigned to another customer.')
        for key, name in ((customer, customer_name), (alias, alias_name)):
            inserted = db.execute('INSERT OR IGNORE INTO customer_alias VALUES (?,?,?,?)', (key, name, customer, customer_name))
            if inserted.rowcount:
                db.execute('INSERT INTO customer_alias_audit VALUES (?,?,?,?,?,?,?)',
                           (str(uuid.uuid4()), datetime.now(timezone.utc).isoformat(), 'added', key, name, customer, customer_name))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def revoke_alias(db, alias_name):
    """Revoke an explicitly linked alias; existing allocations remain unchanged."""
    key = text(alias_name)
    if db.in_transaction:
        raise ValueError('Finish the current transaction before changing aliases.')
    try:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM customer_alias WHERE alias_key=?', (key,)).fetchone()
        if not row:
            raise ValueError('This alias is no longer available.')
        if row['alias_key'] == row['customer_key']:
            raise ValueError('Revoke individual aliases rather than the customer name.')
        db.execute('DELETE FROM customer_alias WHERE alias_key=?', (key,))
        db.execute('INSERT INTO customer_alias_audit VALUES (?,?,?,?,?,?,?)',
                   (str(uuid.uuid4()), datetime.now(timezone.utc).isoformat(), 'revoked', row['alias_key'],
                    row['alias_name'], row['customer_key'], row['customer_name']))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def identity_key(db, name):
    key = text(name)
    if not key:
        return ''
    row = db.execute('SELECT customer_key FROM customer_alias WHERE alias_key=?', (key,)).fetchone()
    return row['customer_key'] if row else key


def same_customer(db, first, second):
    return bool(first and second and identity_key(db, first) == identity_key(db, second))
