"""订单、工单与退款操作共用一个 SQLite 数据库。JSON 仅用于首次导入。"""
import json
import sqlite3
from contextlib import closing, contextmanager

from ..telemetry import operation


@contextmanager
def transaction(directory, *collections):
    with operation("sqlite.transaction", "storage"), closing(sqlite3.connect(directory / "business.sqlite3", timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS records (collection TEXT, id TEXT, data TEXT NOT NULL,"
                   " PRIMARY KEY (collection, id))")
        db.execute("CREATE TABLE IF NOT EXISTS imported (collection TEXT PRIMARY KEY)")
        for collection, key in collections:
            if db.execute("SELECT 1 FROM imported WHERE collection=?", (collection,)).fetchone():
                continue
            for row in json.loads((directory / collection).read_text(encoding="utf-8-sig")):
                insert(db, collection, row[key], row)
            db.execute("INSERT INTO imported VALUES (?)", (collection,))
        yield db


def insert(db, collection, key, record):
    db.execute("INSERT INTO records VALUES (?, ?, ?)",
               (collection, key, json.dumps(record, ensure_ascii=False)))


def get(db, collection, key):
    row = db.execute("SELECT data FROM records WHERE collection=? AND id=?",
                     (collection, key)).fetchone()
    return json.loads(row[0]) if row else None


def save(db, collection, key, record):
    db.execute("UPDATE records SET data=? WHERE collection=? AND id=?",
               (json.dumps(record, ensure_ascii=False), collection, key))


def all_records(directory, collection, key):
    with transaction(directory, (collection, key)) as db:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT data FROM records WHERE collection=? ORDER BY rowid", (collection,))]


def add_record(directory, collection, key, record):
    with transaction(directory, (collection, key)) as db:
        insert(db, collection, record[key], record)


def update(directory, collection, key, identifier, fields, expected):
    with transaction(directory, (collection, key)) as db:
        record = get(db, collection, identifier)
        if record is None or any(record.get(k) != v for k, v in expected.items()):
            return None
        record.update(fields)
        save(db, collection, identifier, record)
        return record
