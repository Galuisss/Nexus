"""Report model-proxy request body sizes by conversation and request kind."""

import argparse
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("NEXUS_DATA_DIR", Path.home() / ".local/share/nexus")),
    )
    parser.add_argument("--minutes", type=float, default=60)
    parser.add_argument("--machine")
    parser.add_argument("--thread")
    parser.add_argument("--by-turn", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    since = time.time() - args.minutes * 60
    conditions, values = ["r.started_at >= ?"], [since]
    for column in ("machine", "thread"):
        if value := getattr(args, column):
            conditions.append(f"r.{column} = ?")
            values.append(value)
    turn = ", r.turn_id" if args.by_turn else ""
    path = (args.data_dir / "search.sqlite").resolve()
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as database:
        database.row_factory = sqlite3.Row
        rows = [
            dict(row)
            for row in database.execute(
                f"""SELECT r.machine, r.thread{turn}, r.kind,
                json_extract(t.metadata, '$.name') AS name,
                COUNT(*) AS requests,
                COUNT(CASE WHEN r.status_code BETWEEN 200 AND 299 AND r.error IS NULL
                    THEN 1 END) AS successful,
                COUNT(CASE WHEN r.status_code >= 400 OR r.error IS NOT NULL
                    THEN 1 END) AS failed,
                SUM(r.body_bytes) AS body_bytes, SUM(r.encoded_bytes) AS encoded_bytes,
                MAX(r.encoded_bytes) AS largest_bytes
                FROM upstream_requests r LEFT JOIN threads t
                    ON t.machine_id=r.machine AND t.thread_id=r.thread
                WHERE {" AND ".join(conditions)}
                GROUP BY r.machine, r.thread{turn}, r.kind ORDER BY encoded_bytes DESC""",
                values,
            )
        ]
    totals = {
        key: sum(row[key] for row in rows)
        for key in ("requests", "successful", "failed", "body_bytes", "encoded_bytes")
    }
    totals["saved_percent"] = (
        round(100 * (1 - totals["encoded_bytes"] / totals["body_bytes"]), 2)
        if totals["body_bytes"]
        else 0
    )
    report = {
        "since": datetime.fromtimestamp(since, timezone.utc).isoformat(),
        "totals": totals,
        "tasks": rows,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print(
        f"{totals['requests']} requests, {totals['successful']} successful, {totals['failed']} failed; "
        f"JSON {totals['body_bytes'] / 1e6:.2f} MB → "
        f"encoded {totals['encoded_bytes'] / 1e6:.2f} MB "
        f"({totals['saved_percent']:.2f}% saved)"
    )
    print(
        f"{'Requests':>8} {'Failed':>6} {'JSON MB':>9} {'Encoded MB':>10} {'Max MB':>8} Task / kind"
    )
    for row in rows:
        task = f"{row['machine']}/{row['thread']}"
        if args.by_turn:
            task += f"/{row['turn_id']}"
        name = (row["name"] or "").replace("\n", " ")
        print(
            f"{row['requests']:8} {row['failed']:6} {row['body_bytes'] / 1e6:9.2f} "
            f"{row['encoded_bytes'] / 1e6:10.2f} {row['largest_bytes'] / 1e6:8.2f} "
            f"{task} {row['kind']} {name}"
        )


if __name__ == "__main__":
    main()
