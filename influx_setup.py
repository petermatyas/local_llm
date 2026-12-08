"""Az InfluxDB előkészítése a bothoz (TERV.md 9.1) – fejlesztői és éles gépen is.

Amit megcsinál (többször futtatható, ami már megvan, azt nem hozza létre újra):
    1. a `szenzorok` bucket (365 nap) és a `szenzorok_1h` bucket (korlátlan)
    2. az óránkénti összesítő task: mean / min / max → szenzorok_1h, `agg` taggel
    3. a botnak egy CSAK OLVASÁSI jogú token a két bucketre
    4. a Telegrafnak egy CSAK ÍRÁSI jogú token a `szenzorok` bucketre

Beállítások a .env-ből:
    INFLUX_URL          pl. http://localhost:8086
    INFLUX_ORG          pl. otthon
    INFLUX_ADMIN_TOKEN  admin (all-access) token – csak ehhez a szkripthez kell,
                        a bot NEM ezt használja

Futtatás:  python influx_setup.py
A kiírt olvasási tokent írd a bot .env fájljába (INFLUX_TOKEN=...),
az írási tokent a Telegraf beállításai közé (INFLUX_WRITE_TOKEN=..., TELEPITES.md 10.).
"""
import os
import sys
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

RAW_BUCKET = "szenzorok"
RAW_RETENTION_S = 365 * 24 * 3600
HOURLY_BUCKET = "szenzorok_1h"
TASK_NAME = "szenzorok_1h"
READ_TOKEN = "local_llm bot (csak olvasás)"
WRITE_TOKEN = "telegraf (csak írás, szenzorok)"
MEASUREMENTS = ["environment", "energy", "state", "device"]


def aggregate_flux(range_expr: str) -> str:
    """Óránkénti mean/min/max a nyers bucketből a szenzorok_1h-ba.

    Az eredmény ugyanazokkal a measurement / field / room / sensor_id értékekkel
    kerül át, plusz egy `agg` taggel (mean | min | max) – így a registry
    lekérdezése mindkét bucketre ugyanaz, csak az `agg` szűrés jön hozzá.
    Az időbélyeg az óra ELEJE (a 10:00-s pont a 10:00–11:00 közötti órát jelenti).
    """
    filt = " or ".join(f'r._measurement == "{m}"' for m in MEASUREMENTS)
    parts = [f'data = from(bucket: "{RAW_BUCKET}")\n'
             f'  |> range({range_expr})\n'
             f'  |> filter(fn: (r) => {filt})\n']
    for fn in ("mean", "min", "max"):
        parts.append(f'data\n'
                     f'  |> aggregateWindow(every: 1h, fn: {fn}, createEmpty: false,'
                     f' timeSrc: "_start")\n'
                     f'  |> set(key: "agg", value: "{fn}")\n'
                     f'  |> to(bucket: "{HOURLY_BUCKET}")\n')
    return "\n".join(parts)


# A task óránként fut, 5 perccel az óra után (a késve érkező adatok miatt).
# A taskban a now() az ütemezett időpont (offset nélkül), így a -1h pont az előző egész óra.
TASK_FLUX = (f'option task = {{name: "{TASK_NAME}", every: 1h, offset: 5m}}\n\n'
             + aggregate_flux("start: -task.every"))


class Influx:
    def __init__(self, url: str, org: str, token: str) -> None:
        self.org = org
        self.http = httpx.Client(base_url=url.rstrip("/"), timeout=60.0,
                                 headers={"Authorization": f"Token {token}"})
        self.org_id = self._org_id()

    def _check(self, r: httpx.Response) -> httpx.Response:
        if r.status_code >= 400:
            raise RuntimeError(f"{r.request.method} {r.request.url.path}: "
                               f"HTTP {r.status_code} {r.text[:300]}")
        return r

    def _org_id(self) -> str:
        orgs = self._check(self.http.get("/api/v2/orgs", params={"org": self.org})).json()["orgs"]
        if not orgs:
            raise RuntimeError(f"nincs ilyen szervezet: {self.org}")
        return orgs[0]["id"]

    def ensure_bucket(self, name: str, retention_s: int) -> str:
        r = self.http.get("/api/v2/buckets", params={"orgID": self.org_id, "name": name})
        # név szerinti keresésnél a „nincs ilyen” 404, nem üres lista
        found = [] if r.status_code == 404 else self._check(r).json()["buckets"]
        if found:
            print(f"  bucket megvan: {name}")
            return found[0]["id"]
        rules = [{"type": "expire", "everySeconds": retention_s}] if retention_s else []
        b = self._check(self.http.post("/api/v2/buckets", json={
            "orgID": self.org_id, "name": name, "retentionRules": rules})).json()
        print(f"  bucket létrehozva: {name}")
        return b["id"]

    def ensure_task(self, name: str, flux: str) -> None:
        found = self._check(self.http.get(
            "/api/v2/tasks", params={"orgID": self.org_id, "name": name})).json()["tasks"]
        if found:
            self._check(self.http.patch(f"/api/v2/tasks/{found[0]['id']}",
                                        json={"flux": flux, "status": "active"}))
            print(f"  task frissítve: {name}")
        else:
            self._check(self.http.post("/api/v2/tasks", json={"orgID": self.org_id, "flux": flux}))
            print(f"  task létrehozva: {name}")

    def ensure_token(self, description: str, action: str, bucket_ids: list[str]) -> str | None:
        """Token a megadott bucketekre, csak `action` ("read" / "write") joggal.

        A leírás alapján ismeri fel a korábban létrehozottat; ha annak az értékét
        az InfluxDB nem adja vissza, None.
        """
        auths = self._check(self.http.get(
            "/api/v2/authorizations", params={"orgID": self.org_id})).json()["authorizations"]
        for a in auths:
            if a.get("description") == description:
                print(f"  token megvan: {description}")
                return a.get("token")
        a = self._check(self.http.post("/api/v2/authorizations", json={
            "orgID": self.org_id,
            "description": description,
            "permissions": [{"action": action,
                             "resource": {"type": "buckets", "id": bid, "orgID": self.org_id}}
                            for bid in bucket_ids],
        })).json()
        print(f"  token létrehozva: {description}")
        return a.get("token")

    def query(self, flux: str) -> str:
        """Flux-lekérdezés; az eredmény CSV szövegként."""
        return self._check(self.http.post(
            "/api/v2/query", params={"org": self.org}, content=flux,
            headers={"Content-Type": "application/vnd.flux", "Accept": "application/csv"})).text

    def write(self, bucket: str, lines: list[str], batch: int = 5000) -> None:
        for i in range(0, len(lines), batch):
            self._check(self.http.post(
                "/api/v2/write", params={"org": self.org, "bucket": bucket, "precision": "s"},
                content="\n".join(lines[i:i + batch]).encode("utf-8")))

    def delete(self, bucket: str, start: datetime, stop: datetime, predicate: str) -> None:
        self._check(self.http.post(
            "/api/v2/delete", params={"org": self.org, "bucket": bucket},
            json={"start": start.isoformat(), "stop": stop.isoformat(), "predicate": predicate}))

    def backfill_hourly(self, start: datetime, stop: datetime) -> None:
        """Az óránkénti összesítés utólagos kiszámítása (pl. régebbi adatokra)."""
        self.query(aggregate_flux(f"start: {start.isoformat()}, stop: {stop.isoformat()}"))


def connect() -> Influx:
    url = os.getenv("INFLUX_URL", "http://localhost:8086")
    org = os.getenv("INFLUX_ORG", "otthon")
    token = os.getenv("INFLUX_ADMIN_TOKEN")
    if not token:
        sys.exit("Hiányzik az INFLUX_ADMIN_TOKEN a .env-ből (admin token, csak ehhez a szkripthez).")
    try:
        return Influx(url, org, token)
    except httpx.HTTPError as e:
        sys.exit(f"Az InfluxDB nem érhető el ({url}): {e}")
    except RuntimeError as e:
        sys.exit(f"InfluxDB-hiba: {e}")


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    db = connect()
    print(f"InfluxDB: {db.http.base_url}, szervezet: {db.org}")
    try:
        raw = db.ensure_bucket(RAW_BUCKET, RAW_RETENTION_S)
        hourly = db.ensure_bucket(HOURLY_BUCKET, 0)
        db.ensure_task(TASK_NAME, TASK_FLUX)
        read = db.ensure_token(READ_TOKEN, "read", [raw, hourly])
        write = db.ensure_token(WRITE_TOKEN, "write", [raw])
    except (RuntimeError, httpx.HTTPError) as e:
        print(f"HIBA: {e}")
        return 1
    for desc, value, where in ((READ_TOKEN, read, "A bot .env fájljába (a Pi-n):\nINFLUX_TOKEN="),
                               (WRITE_TOKEN, write, "A Telegraf beállításai közé (/etc/default/telegraf):\n"
                                                    "INFLUX_WRITE_TOKEN=")):
        print()
        if value:
            print(f"{where}{value}")
        else:
            print(f"A(z) „{desc}” token már korábban elkészült, de az értéke nem kérdezhető le.\n"
                  "Ha nincs meg, töröld a webes felületen (Load Data → API Tokens),\n"
                  "és futtasd újra ezt a szkriptet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
