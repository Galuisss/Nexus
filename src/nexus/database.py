"""Shared SQLite storage, serialized background work and slow-operation diagnostics."""

import asyncio
import contextvars
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logger = logging.getLogger(__name__)
operation_name = contextvars.ContextVar("database_operation", default="direct")


def timed(phase, started, detail=""):
    elapsed = time.monotonic() - started
    if elapsed >= 0.1:
        logger.warning(
            "SQLite slow operation=%s phase=%s seconds=%.3f thread=%s %s",
            operation_name.get(),
            phase,
            elapsed,
            threading.current_thread().name,
            detail,
        )


class Cursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        started = time.monotonic()
        try:
            return super().execute(sql, parameters)
        finally:
            timed("execute", started, " ".join(sql.split())[:160])

    def executemany(self, sql, parameters):
        started = time.monotonic()
        try:
            return super().executemany(sql, parameters)
        finally:
            timed("executemany", started)

    def fetchone(self):
        started = time.monotonic()
        try:
            return super().fetchone()
        finally:
            timed("fetch", started)

    def fetchall(self):
        started = time.monotonic()
        try:
            return super().fetchall()
        finally:
            timed("fetch", started)


class Connection(sqlite3.Connection):
    depth = 0

    def execute(self, sql, parameters=()):
        return self.cursor(Cursor).execute(sql, parameters)

    def executemany(self, sql, parameters):
        return self.cursor(Cursor).executemany(sql, parameters)

    def __enter__(self):
        self.depth += 1
        return self

    def __exit__(self, *error):
        self.depth -= 1
        if self.depth:
            return False
        started = time.monotonic()
        try:
            return super().__exit__(*error)
        finally:
            timed("commit" if error[0] is None else "rollback", started)


class Database:
    def __init__(self, directory: Path):
        self.path = directory / "search.sqlite"
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nexus-db")
        self.connection = sqlite3.connect(self.path, check_same_thread=False, factory=Connection)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            "PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA wal_autocheckpoint=0;"
        )
        self.stopped = threading.Event()
        self.checkpointer = None

    def start(self):
        self.checkpointer = threading.Thread(
            target=self._checkpoints, name="nexus-checkpoint", daemon=True
        )
        self.checkpointer.start()

    def _checkpoints(self):
        with sqlite3.connect(self.path, timeout=1) as connection:
            while not self.stopped.wait(10):
                started = time.monotonic()
                try:
                    result = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    timed("checkpoint", started, f"pages={result}")
                except sqlite3.Error:
                    logger.exception("SQLite checkpoint failed")
        connection.close()

    def _call(self, function, args, kwargs, queued):
        token = operation_name.set(getattr(function, "__qualname__", type(function).__name__))
        timed("queue_wait", queued)
        started = time.monotonic()
        try:
            with self.lock:
                timed("lock_wait", started)
                started = time.monotonic()
                return function(*args, **kwargs)
        finally:
            timed("operation", started)
            operation_name.reset(token)

    async def run(self, function, *args, **kwargs):
        context = contextvars.copy_context()
        future = asyncio.wrap_future(
            self.executor.submit(context.run, self._call, function, args, kwargs, time.monotonic())
        )
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # Finish the storage unit before its caller releases a serving lock.
            await future
            raise

    async def execute(self, sql, parameters=()):
        def write():
            with self.connection:
                self.connection.execute(sql, parameters)

        await self.run(write)

    async def fetchone(self, sql, parameters=()):
        return await self.run(lambda: self.connection.execute(sql, parameters).fetchone())

    async def executemany(self, sql, parameters):
        def write():
            with self.connection:
                self.connection.executemany(sql, parameters)

        await self.run(write)

    def close(self) -> None:
        self.stopped.set()
        if self.checkpointer:
            self.checkpointer.join()
        self.executor.shutdown(wait=True)
        with self.lock:
            self.connection.close()
