import asyncio
import tempfile
import threading
import unittest
from pathlib import Path

from nexus.context_records import ContextRecords
from nexus.database import Database


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.directory.name))

    async def asyncTearDown(self):
        await asyncio.to_thread(self.database.close)
        self.directory.cleanup()

    async def test_waiting_storage_keeps_loop_running_and_finishes_before_cancellation(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def storage():
            entered.set()
            release.wait(2)
            finished.set()

        task = asyncio.create_task(self.database.run(storage))
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertFalse(finished.is_set())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(finished.is_set())

    async def test_nested_storage_units_commit_once_and_roll_back_together(self):
        db = self.database.connection
        db.execute("CREATE TABLE entries (value INTEGER)")
        statements = []
        db.set_trace_callback(statements.append)

        def insert(fail=False):
            with self.database.lock, db:
                db.execute("INSERT INTO entries VALUES (1)")
                with self.database.lock, db:
                    db.execute("INSERT INTO entries VALUES (2)")
                if fail:
                    raise ValueError("rollback")

        await self.database.run(insert)
        self.assertEqual(statements.count("COMMIT"), 1)
        with self.assertRaises(ValueError):
            await self.database.run(insert, True)
        self.assertEqual([row[0] for row in db.execute("SELECT * FROM entries")], [1, 2])

    async def test_context_items_batch_and_skip_unchanged_history(self):
        records = ContextRecords(self.database)
        items = [{"id": "a", "type": "message"}, {"id": "b", "type": "reasoning"}]
        statements = []
        db = self.database.connection
        db.set_trace_callback(statements.append)
        await self.database.run(records.record_items, "local", items)
        self.assertEqual(statements.count("COMMIT"), 1)
        changes = db.total_changes
        await self.database.run(records.record_items, "local", items)
        self.assertEqual(db.total_changes, changes)
        await self.database.run(records.record_item, "local", {**items[0], "text": "updated"})
        self.assertEqual(db.total_changes, changes + 1)
