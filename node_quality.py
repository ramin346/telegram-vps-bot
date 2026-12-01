"""Store periodic TCP measurements and summarize the latest day."""

import asyncio
import math
import time

import host_checks

INTERVAL = 15 * 60
WINDOW = 24 * 60 * 60
PROBE_LIMIT = asyncio.Semaphore(3)


def init(db):
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS quality_targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                host TEXT NOT NULL, port INTEGER NOT NULL, due_at INTEGER NOT NULL,
                UNIQUE (user_id, host, port)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS quality_samples (
                target_id INTEGER NOT NULL REFERENCES quality_targets(id) ON DELETE CASCADE,
                measured_at INTEGER NOT NULL, successful INTEGER NOT NULL, failed INTEGER NOT NULL,
                latency_sum REAL NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY (target_id, measured_at)
            )
        """)


def targets(db, user_id):
    return db.execute(
        "SELECT id, host, port FROM quality_targets WHERE user_id = ? ORDER BY id", (user_id,),
    ).fetchall()


def add(db, user_id, host, port):
    with db:
        db.execute("INSERT INTO quality_targets(user_id, host, port, due_at) VALUES (?, ?, ?, ?)",
                   (user_id, host, port, int(time.time())))


def remove(db, user_id, target_id):
    with db:
        db.execute("DELETE FROM quality_targets WHERE user_id = ? AND id = ?", (user_id, target_id))


def due(db, now):
    with db:
        db.execute("DELETE FROM quality_samples WHERE measured_at <= ?", (now - WINDOW,))
    return db.execute(
        "SELECT id, user_id, host, port, due_at FROM quality_targets WHERE due_at <= ? ORDER BY due_at, id LIMIT 6",
        (now,),
    ).fetchall()


def save_sample(db, row, sample, now):
    target_id, user_id, _, _, due_at = row
    next_at = due_at + (max(0, now - due_at) // INTERVAL + 1) * INTERVAL
    with db:
        changed = db.execute(
            "UPDATE quality_targets SET due_at = ? WHERE id = ? AND user_id = ? AND due_at = ?",
            (next_at, target_id, user_id, due_at),
        ).rowcount
        if changed and sample is not None:
            db.execute("INSERT OR REPLACE INTO quality_samples VALUES (?, ?, ?, ?, ?, ?)",
                       (target_id, now, *sample))


def summarize_check(nodes, results):
    times = []
    failed = 0
    for node in nodes:
        values = results.get(node)
        if not isinstance(values, list) or not values or not isinstance(values[0], dict):
            continue
        result = values[0]
        latency = result.get("time")
        if type(latency) in (float, int) and math.isfinite(latency) and 0 <= latency <= 3600:
            times.append(latency * 1000)
        elif isinstance(result.get("error"), str) and result["error"].strip():
            failed += 1
    state = "up" if times else "down" if failed and failed == len(nodes) else "unknown"
    return len(times), failed, sum(times), state


async def probe(host, port):
    async with PROBE_LIMIT:
        try:
            if not await host_checks.public_ips(host):
                return 0, 0, 0, "unknown"
            nodes, results = await host_checks.tcp_iran(host, port)
        except host_checks.CheckError:
            return 0, 0, 0, "unknown"
    return summarize_check(nodes, results)


def summary(db, target_id, now):
    rows = db.execute("""
        SELECT successful, failed, latency_sum, state FROM quality_samples
        WHERE target_id = ? AND measured_at > ? AND measured_at <= ? ORDER BY measured_at
    """, (target_id, now - WINDOW, now)).fetchall()
    successful = sum(row[0] for row in rows)
    failed = sum(row[1] for row in rows)
    latency = sum(row[2] for row in rows) / successful if successful else None
    outages = unknown = 0
    previous = None
    for _, _, _, state in rows:
        if state == "unknown":
            unknown += 1
            continue
        if state == "down" and previous != "down":
            outages += 1
        previous = state
    return successful, failed, latency, outages, unknown, len(rows)
