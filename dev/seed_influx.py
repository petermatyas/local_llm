"""Élethű mintaadat a helyi teszt-InfluxDB-be (CSAK fejlesztéshez).

A registry/sensors.yaml szenzoraihoz generál adatot az elmúlt DAYS napra, a
registryben megadott measurement / field / tag értékekkel és mintavételezéssel.
Utána kiszámolja az óránkénti összesítést (szenzorok_1h) is, mintha a task
végig futott volna.

Többször futtatható: a szenzor korábbi adatait előbb törli a két bucketből.

Futtatás (előtte: docker compose … up -d  és  python influx_setup.py):
    python dev/seed_influx.py
"""
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import influx_setup  # noqa: E402  (a .env-et is betölti)
import registry_loader  # noqa: E402

DAYS = 7
SEED = 42  # ugyanaz az adat minden futáskor


def pi_cpu_temperature(times: list[datetime], rnd: random.Random) -> list[float]:
    """Raspberry Pi 5 CPU-hőmérséklet Active Coolerrel.

    Üresjáratban a szobahőmérséklet + kb. 26 °C (napi ingadozással), LLM-válasz
    közben (100% CPU) 15–22 °C-os emelkedés kb. 40 s-os időállandóval, utána
    lassabb (kb. 90 s) visszahűlés. Napközben néhány rövid kérdés-csúcs, ritkán
    hosszabb, 5–15 perces terhelés (pl. benchmark).
    """
    busy = [False] * len(times)
    step = (times[1] - times[0]).total_seconds()
    day = times[0].date()
    while day <= times[-1].date():
        start_of_day = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        sessions = [(rnd.uniform(7, 23), rnd.uniform(20, 120)) for _ in range(rnd.randint(4, 12))]
        if rnd.random() < 0.3:
            sessions.append((rnd.uniform(9, 22), rnd.uniform(300, 900)))
        for hour, duration in sessions:
            t0 = start_of_day + timedelta(hours=hour)
            for i, t in enumerate(times):
                if t0 <= t < t0 + timedelta(seconds=duration):
                    busy[i] = True
        day += timedelta(days=1)

    values = []
    temp = None
    for t, is_busy in zip(times, busy):
        local_hour = (t.hour + 1) % 24  # kb. Europe/Budapest (télen UTC+1)
        room = 22.0 + 1.5 * math.sin((local_hour - 9) / 24 * 2 * math.pi)
        target = room + 26.0 + (rnd.uniform(15, 22) if is_busy else 0.0)
        if temp is None:
            temp = target
        tau = 40.0 if target > temp else 90.0
        temp += (target - temp) * (1 - math.exp(-step / tau))
        values.append(round(temp + rnd.gauss(0, 0.4), 1))
    return values


GENERATORS = {"cpu_temperature": pi_cpu_temperature}


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    reg = registry_loader.load()
    db = influx_setup.connect()
    rnd = random.Random(SEED)

    # rácsra igazított időpontok: újrafuttatáskor ugyanazokra az időpontokra ír
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = now - timedelta(days=DAYS)
    for key, sensor in reg.sensors.items():
        gen = GENERATORS.get(sensor.quantity)
        if gen is None:
            print(f"  {key}: nincs hozzá mintaadat-generátor ({sensor.quantity}), kihagyva")
            continue
        step = sensor.sampling or timedelta(seconds=60)
        n = int((now - start) / step)
        times = [start + i * step for i in range(n + 1)]
        values = gen(times, rnd)

        q = sensor.query
        tags = ",".join(f"{k}={v}" for k, v in sorted(q.tags.items()))
        predicate = (f'_measurement="{q.measurement}" AND sensor_id="{q.tags["sensor_id"]}"')
        for bucket in (influx_setup.RAW_BUCKET, influx_setup.HOURLY_BUCKET):
            db.delete(bucket, start - timedelta(days=1), now + timedelta(days=1), predicate)
        lines = [f"{q.measurement},{tags} {q.field}={v:.1f} {int(t.timestamp())}"
                 for t, v in zip(times, values)]
        db.write(influx_setup.RAW_BUCKET, lines)
        print(f"  {key}: {len(lines)} pont, {min(values):.1f}–{max(values):.1f} {sensor.unit}")

    db.backfill_hourly(start.replace(minute=0), now)
    print(f"Óránkénti összesítés kész ({influx_setup.HOURLY_BUCKET}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
