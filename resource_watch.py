"""Read Linux resource counters over the existing SSH connection."""

INTERVAL = 300
THRESHOLD = 85
COMMAND = r"""
set -eu
head -n 1 /proc/stat
sleep 1
head -n 1 /proc/stat
grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
"""


def init(db):
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS server_resource_watches (
                server_id INTEGER PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
                next_at INTEGER NOT NULL,
                alerted INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT ''
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS server_activity (
                server_id INTEGER REFERENCES server_resource_watches(server_id) ON DELETE CASCADE,
                stamp INTEGER, boot TEXT, ticks INTEGER, idle INTEGER, traffic INTEGER,
                PRIMARY KEY(server_id, stamp)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS resource_watches_due ON server_resource_watches(next_at)")


def parse(output):
    before, after, *memory_lines = output.splitlines()

    def cpu_ticks(line):
        fields = line.split()
        if len(fields) < 9 or fields[0] != "cpu":
            raise ValueError("Invalid CPU counters")
        ticks = [int(value) for value in fields[1:9]]
        return sum(ticks), ticks[3] + ticks[4]

    total_before, idle_before = cpu_ticks(before)
    total_after, idle_after = cpu_ticks(after)
    elapsed = total_after - total_before
    if elapsed <= 0:
        raise ValueError("CPU counters did not advance")
    cpu = min(100, max(0, 100 * (1 - (idle_after - idle_before) / elapsed)))
    memory = {key: int(rest.split()[0]) for key, rest in (line.split(":", 1) for line in memory_lines)}
    total, available = memory["MemTotal"], memory["MemAvailable"]
    if not 0 <= available <= total or total <= 0:
        raise ValueError("Invalid memory counters")
    return cpu, 100 * (total - available) / total


def high_metrics(cpu, ram):
    return int(cpu >= THRESHOLD) | (2 * int(ram >= THRESHOLD))


ACTIVITY_COMMAND = COMMAND + r"""
cat /proc/sys/kernel/random/boot_id
cat /proc/net/dev
"""


def activity(output):
    lines = output.splitlines()
    ticks = [int(value) for value in lines[1].split()[1:9]]
    traffic = 0
    interfaces = []
    for line in lines[7:]:
        name, fields = line.split(":", 1)
        if name.strip() == "lo":
            continue
        counters = fields.split()
        if len(counters) < 16:
            raise ValueError("Missing network counters")
        interfaces.append(name.strip())
        traffic += int(counters[0]) + int(counters[8])
    if not interfaces or len(ticks) != 8:
        raise ValueError("Incomplete activity sample")
    return lines[4] + ":" + ",".join(sorted(interfaces)), sum(ticks), ticks[3] + ticks[4], traffic


def record_activity(db, server_id, now, sample):
    previous = db.execute("""
        SELECT stamp, boot, ticks, idle, traffic FROM server_activity
        WHERE server_id=? ORDER BY stamp DESC LIMIT 1
    """, (server_id,)).fetchone()
    if previous:
        stamp, boot, ticks, idle, traffic = previous
        if boot != sample[0] or sample[1] <= ticks or sample[2] < idle or sample[3] < traffic:
            db.execute("DELETE FROM server_activity WHERE server_id=?", (server_id,))
        elif now - stamp < 900:
            return
    db.execute("INSERT INTO server_activity VALUES (?,?,?,?,?,?)", (server_id, now, *sample))
    db.execute("DELETE FROM server_activity WHERE server_id=? AND stamp<?", (server_id, now - 90000))


def daily_activity(db, server_id, now):
    current = db.execute("""
        SELECT stamp, ticks, idle, traffic FROM server_activity
        WHERE server_id=? ORDER BY stamp DESC LIMIT 1
    """, (server_id,)).fetchone()
    if not current or current[0] < now - 1800:
        return None
    start = db.execute("""
        SELECT stamp, ticks, idle, traffic FROM server_activity
        WHERE server_id=? AND stamp<=? ORDER BY stamp DESC LIMIT 1
    """, (server_id, current[0] - 86400)).fetchone()
    if not start or current[0] - start[0] > 88200:
        return None
    elapsed = current[1] - start[1]
    idle = current[2] - start[2]
    if elapsed <= 0 or not 0 <= idle <= elapsed:
        return None
    return 100 * (elapsed - idle) / elapsed, current[3] - start[3]
