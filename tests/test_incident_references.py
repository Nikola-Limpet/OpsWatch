import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from opswatch.config import Config
from opswatch.storage import Store
from opswatch.types import Observation


def record(store, key, *, healthy=False, now=None):
    cfg = Config(recoveries_before_alert=1)
    sample = Observation("web", key, "availability", healthy, "Synthetic probe", immediate=True)
    return store.observe(sample, cfg, now=now)


@pytest.mark.parametrize("retain_first", [True, False])
def test_pruning_the_latest_incident_never_reassigns_its_number(tmp_path, retain_first):
    with closing(Store(str(tmp_path))) as store:
        if retain_first:
            record(store, "persistent")
        old = time.time() - 86400 * 2
        item = record(store, "http", now=old)
        record(store, "http", healthy=True, now=old + 1)
        with store.db:
            store.db.execute("DELETE FROM outbox")
        store.prune(1)
        assert store.incident(item["ref"]) is None
    with closing(Store(str(tmp_path))) as reopened:
        current = record(reopened, "http")
        assert current["id"] == item["id"] + 1
        assert reopened.incident(item["ref"]) is None


@pytest.mark.parametrize(
    "source", ["incidents", "outbox", "notification", "repair_jobs", "studio_jobs", "studio_sessions"]
)
def test_upgrade_reserves_existing_references_from_retained_history(tmp_path, source):
    with closing(Store(str(tmp_path))) as store, store.db as db:
        db.execute("DELETE FROM state WHERE name='last_incident_id'")
        if source == "incidents":
            db.execute("INSERT INTO incidents(id,evidence,status) VALUES (17,'{}','resolved')")
        elif source == "outbox":
            db.execute("INSERT INTO outbox(payload) VALUES (?)", (json.dumps({"id": 17}),))
        elif source == "notification":
            db.execute("INSERT INTO state VALUES ('notification:OW-0017','{}')")
        elif source == "repair_jobs":
            db.execute("CREATE TABLE repair_jobs (incident TEXT)")
            db.execute("INSERT INTO repair_jobs VALUES ('OW-0017')")
        else:
            db.execute(f"CREATE TABLE {source} (document TEXT)")
            db.execute(f"INSERT INTO {source} VALUES (?)", (json.dumps({"incident_ref": "OW-0017"}),))
    with closing(Store(str(tmp_path))) as upgraded:
        upgraded.prune(1)
        assert record(upgraded, "fresh")["ref"] == "OW-0018"
        if source == "incidents":
            assert upgraded.incident("OW-0017")["status"] == "resolved"


def test_failed_insert_rolls_back_the_incident_counter(tmp_path):
    with closing(Store(str(tmp_path))) as store:
        record(store, "previous")
        store.db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON incidents BEGIN SELECT RAISE(ABORT,'test error'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            record(store, "new")
        assert store.get("last_incident_id") == 1
        store.db.execute("DROP TRIGGER fail")
        assert record(store, "new")["ref"] == "OW-0002"


def test_multiple_writers_reserve_different_numbers(tmp_path):
    with closing(Store(str(tmp_path))) as store:
        record(store, "first")

    def writer(key):
        with closing(Store(str(tmp_path))) as other:
            return record(other, f"probe-{key}")["id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(writer, range(20))) == list(range(2, 22))


def test_prune_old_and_orphan_links_and_notifications(tmp_path):
    with closing(Store(tmp_path)) as store:
        now = time.time()
        old = now - 2 * 86400
        for key, timestamp in [("open", old), ("expired", old), ("recent", now)]:
            incident = record(store, key, now=timestamp)
            store.set("notification:" + incident["ref"], True)
            if key != "open":
                record(store, key, healthy=True, now=timestamp + 1)
        store.set("notification:OW-0099", True)
        for prefix, table in [("PR", "pr_reviews"), ("RF", "repair_jobs"), ("FX", "review_fixes")]:
            with store.db as db:
                db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, updated REAL)")
                db.executemany(f"INSERT INTO {table} VALUES (?,?)", [(1, now), (2, old)])
            for number in (1, 2, 3):
                store.set(f"nightly_threads:{prefix}-{number:04d}", True)
        store.prune(1)
        names = {row[0] for row in store.db.execute("SELECT name FROM state")}
        assert {k for k in names if k.startswith("notification:")} == {
            "notification:OW-0001",
            "notification:OW-0003",
        }
        assert {k for k in names if k.startswith("nightly_threads:")} == {
            "nightly_threads:PR-0001",
            "nightly_threads:RF-0001",
            "nightly_threads:FX-0001",
        }
