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
