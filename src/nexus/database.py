"""Shared SQLite storage, serialized background work and slow-operation diagnostics."""

import asyncio
import contextvars
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
operation_name = contextvars.ContextVar("database_operation", default="direct")
read_connection_var: contextvars.ContextVar[sqlite3.Connection | None] = contextvars.ContextVar(
    "database_read_connection", default=None
)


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
        self.read_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="nexus-db-ro")
        self._read_local = threading.local()
        self._read_connections: list[sqlite3.Connection] = []
        self._read_connections_lock = threading.Lock()
        self.connection = sqlite3.connect(self.path, check_same_thread=False, factory=Connection)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;"
            " PRAGMA wal_autocheckpoint=0; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-65536;"
            " PRAGMA busy_timeout=5000;"
        )
        self.stopped = threading.Event()
        self.checkpointer = None

    def _get_read_connection(self) -> sqlite3.Connection:
        conn = getattr(self._read_local, "connection", None)
        if conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False, factory=Connection)
            conn.row_factory = sqlite3.Row
            conn.executescript(
                "PRAGMA query_only=ON; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-32768;"
                " PRAGMA busy_timeout=5000;"
            )
            self._read_local.connection = conn
            with self._read_connections_lock:
                self._read_connections.append(conn)
        return conn

    @contextmanager
    def reader(self):
        conn = read_connection_var.get()
        if conn is not None:
            yield conn
            return
        with self.lock:
            yield self.connection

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

    def _call_read(self, function, args, kwargs, queued):
        token = operation_name.set(getattr(function, "__qualname__", type(function).__name__))
        timed("queue_wait", queued)
        started = time.monotonic()
        conn_token = read_connection_var.set(self._get_read_connection())
        try:
            return function(*args, **kwargs)
        finally:
            timed("operation", started)
            read_connection_var.reset(conn_token)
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

    async def run_read(self, function, *args, **kwargs):
        context = contextvars.copy_context()
        future = asyncio.wrap_future(
            self.read_executor.submit(
                context.run, self._call_read, function, args, kwargs, time.monotonic()
            )
        )
        return await future

    async def execute(self, sql, parameters=()):
        def write():
            with self.connection:
                self.connection.execute(sql, parameters)

        await self.run(write)

    async def fetchone(self, sql, parameters=()):
        def read():
            with self.reader() as conn:
                return conn.execute(sql, parameters).fetchone()

        return await self.run_read(read)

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
        self.read_executor.shutdown(wait=True)
        with self._read_connections_lock:
            for conn in self._read_connections:
                conn.close()
            self._read_connections.clear()
        with self.lock:
            self.connection.close()
