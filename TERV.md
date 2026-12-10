# Lokális LLM asszisztens Raspberry Pi 5-ön – terv

> Cél: Raspberry Pi 5-ön (8 GB RAM) futó lokális nyelvi modell, amely két csatornán érhető el: **emberi** csatorna Telegramon, **gépi (program)** csatorna REST API-n és MQTT-n. Az LLM adatforrásokhoz (InfluxDB) és funkciókhoz férhet hozzá, amelyeket egy **ember által olvasható és szerkeszthető leíró fájl** határoz meg. Tud értéket lekérdezni, idősort grafikonon megjeleníteni, nyers adatot visszaadni, összefüggéseket keresni az adatok között, és – megerősítéssel – eszközöket vezérelni.

### Rögzített döntések

| Kérdés | Döntés | Következmény a tervben |
|---|---|---|
| InfluxDB | **2.x (Flux), a Pi-n** | csak `127.0.0.1`-en érhető el; Flux-sablonok; a bot csak olvasó, a Telegraf csak író tokent kap |
| Home Assistant | **nincs és nem is lesz** | nincs HA-adapter; szenzorok MQTT → Telegraf → InfluxDB, vezérlés közvetlenül MQTT-n / eszköz-API-n |
| Gépi kliensek | **saját scriptek (Python) + ESP32** | REST API **és** MQTT is elsődleges; ESP32-nek kompakt JSON válasz |
| Nyelv | **magyar, de lehet tökéletlen** | a tool-hívás pontossága az elsődleges → Qwen3 4B; a Gemma csak összehasonlításra |
| Eszközvezérlés | **igen, már az elején** | `device_control` eszköz az 1. verziótól, engedélyezett-lista + megerősítés |
| WhatsApp | **nem kell, elég a Telegram** | kimarad; az adapter-réteg miatt később hozzáadható |
| InfluxDB-séma | **4 measurement, `room` + `sensor_id` tag, angol fieldnevek; nyers adat 365 nap, óránkénti összesítés korlátlan** | részletek: 9.1 pont |
| Fejlesztés | **a Windows-PC-n, a kód git-en / ssh-n kerül a Pi-re; a két gép nem éri el egymást** | fejlesztéshez helyi teszt-InfluxDB (Docker) mintaadattal |

---

## 1. Alapelvek

1. **Az LLM nem nyúl közvetlenül az adatbázishoz.** Előre megírt, tesztelt *eszközöket* (tool / function) hív meg paraméterekkel. Az eszközök generálják a lekérdezést (Flux/SQL) sablonból. Így egy kis modell sem tud hibás vagy veszélyes lekérdezést írni.
2. **Minden ismeret egy helyen, YAML-ben.** Szenzorok, helyek, adatforrások, kapcsolatok, eszközök leírása egy (vagy néhány) `registry/*.yaml` fájlban – szöveges szerkesztővel módosítható, git-tel verziózható, a szolgáltatás újraindítás nélkül újratölti.
3. **A gépi csatorna determinisztikus legyen.** Programoknak elsősorban strukturált (JSON) kérés → strukturált válasz, LLM nélkül. Az LLM csak akkor dolgozik, ha a program kifejezetten természetes nyelvű kérdést küld.
4. **Kis modellhez kicsi kontextus.** Az LLM csak a kérdéshez releváns szenzorok/eszközök leírását kapja meg, nem a teljes registryt.
5. **A számításokat kód végzi, nem az LLM.** Átlag, min/max, korreláció, trend, grafikon – mind Python. Az LLM értelmez és megfogalmaz.
6. **Az LLM vezérlést csak javasolhat, végrehajtani a kód hajtja végre jóváhagyás után.** Csak a registryben engedélyezett eszköz/művelet, csak megengedett értéktartományban, emberi megerősítéssel.

---

## 2. Hardver és alaprendszer

| Elem | Javaslat | Indok |
|---|---|---|
| Gép | Raspberry Pi 5, 8 GB | adott |
| Hűtés | Hivatalos Active Cooler | LLM futtatás alatt tartós 100% CPU, enélkül throttling |
| Tároló | **NVMe SSD** (M.2 HAT+) 256 GB+ | modell betöltés gyorsabb, SD kártya kopik az InfluxDB írásoktól |
| Táp | hivatalos 27 W USB-C | NVMe + terhelés mellett kell |
| OS | Raspberry Pi OS Lite 64-bit (Bookworm vagy újabb) | headless, kevesebb RAM |
| Swap | zram (2–4 GB) | memória-csúcsok tompítása, de a modell ne swapeljen |
| Futtatás | Docker Compose vagy systemd szolgáltatások | egyszerű frissítés, újraindulás |

**RAM költségvetés (8 GB):**

| Komponens | Becsült RAM |
|---|---|
| OS + rendszer | ~0,5 GB |
| LLM 3–4B Q4 + 4–8k kontextus | 3–4 GB |
| Embedding modell (opcionális) | 0,1–0,3 GB |
| Orchestrátor (Python) + matplotlib | 0,2–0,4 GB |
| MQTT broker (Mosquitto, ha a Pi-n fut) | ~0,02 GB |
| InfluxDB 2.x + Telegraf | 0,2–0,4 GB |
| Tartalék | ~1,5–2,5 GB |

Az InfluxDB is a Pi-n fut. A hosszú időszakos lekérdezések az óránkénti bucketből olvasnak (9.1), így a lekérdezés a Pi-t sem terheli meg; egy 7–8B modellhez viszont már kevés lehet a tartalék.

---

## 3. LLM modell javaslatok

Futtató: **Ollama** (egyszerű, OpenAI-kompatibilis API, tool calling támogatás) vagy **llama.cpp `llama-server`** (kicsit gyorsabb, finomabban hangolható). Kvantálás: **Q4_K_M** (jó kompromisszum), ha belefér, Q5_K_M.

Várható sebesség Pi 5-ön (CPU, Q4): 1–2B modell ~8–15 token/s, 3–4B modell ~3–6 token/s, 7–8B ~1,5–2,5 token/s. A prompt feldolgozása (prefill) is lassú, ezért fontos a rövid system prompt.

| Modell | Méret (Q4) | Tool calling | Magyar nyelv | Megjegyzés |
|---|---|---|---|---|
| **Qwen3 4B** (vagy újabb Qwen generáció azonos méretben) | ~2,5 GB | nagyon jó | közepes–jó | **Elsődleges javaslat.** „Thinking” mód kikapcsolható (`/no_think`) a sebességért |
| Qwen3 1.7B | ~1,1 GB | jó | gyenge–közepes | gyors „router”: csak eszközválasztásra, egyszerű kérdésekre |
| Gemma 3 4B (vagy újabb Gemma) | ~3 GB | közepes (prompt-alapú) | **jó** | jobb magyar szöveg, gyengébb strukturált hívás |
| Phi-4-mini (3.8B) | ~2,5 GB | jó | gyenge | angol nyelvű használathoz |
| Llama 3.2 3B | ~2 GB | közepes | gyenge–közepes | stabil, sok helyen támogatott |
| Qwen3 8B / Llama 3.1 8B | ~5 GB | nagyon jó | jó | **lassú** és szűkös RAM, csak ha nincs más a Pi-n |

**Ajánlott felállás** (döntés: a magyar nyelv lehet tökéletlen, a tool-hívás pontossága fontosabb):
- Fő modell: **Qwen3 4B Q4_K_M**, `keep_alive: -1` (mindig memóriában), kontextus 4096–8192. A system prompt kérje a magyar választ; a számok, egységek, szenzornevek a tool-eredményből jönnek, így a nyelvi hibák nem torzítják az adatot.
- A Gemma 3 4B-t csak az eval kérdéssoron érdemes összevetni – ha ott a tool-hívás pontossága nem marad el, a jobb magyar miatt átváltható.
- Opcionális: kétlépcsős működés – egyszerű, egyértelmű kérdéseket (pl. „hány fok van a nappaliban?”) egy **szabály-/kulcsszó-alapú gyorsút** vagy a 1.7B modell kezel; csak összetett kérdés megy a 4B modellhez.
- Embedding (szenzor- és dokumentáció-kereséshez): `nomic-embed-text` vagy `bge-small` / `multilingual-e5-small` (magyarhoz ez utóbbi jobb).
- Mivel a modellek gyorsan frissülnek: a modell neve a konfigurációban legyen paraméter, és legyen egy kis **teszt-kérdéssor** (lásd 11. pont), amivel egy új modell 10 perc alatt összevethető a régivel.

**Opcionális hibrid mód:** ha egy kérdés túl bonyolult, a felhasználó kérésére (pl. `/okos` parancs) továbbítható egy felhős modellhez – csak kifejezett engedéllyel, mert ekkor adat hagyja el a házat.

---

## 4. Architektúra

```
          ┌──────────────┐        ┌─────────────────┐
 Ember ──►│ Telegram bot │        │ REST API + MQTT │◄── Programok
          │  (emberi)    │        │  (gépi csatorna)│     (Python scriptek,
          └──────┬───────┘        └────────┬────────┘      ESP32)
                 │                         │
                 ▼                         ▼
          ┌─────────────────────────────────────────┐
          │            Orchestrátor (Python)         │
          │  - auth, jogosultság, rate limit         │
          │  - csatorna-adapterek                    │
          │  - beszélgetés-állapot (SQLite)          │
          │  - registry betöltés (YAML, hot reload)  │
          │  - kontextus-építő (releváns szenzorok)  │
          │  - tool-hívó ciklus                      │
          └──────┬──────────────────────┬───────────┘
                 │                      │
                 ▼                      ▼
          ┌─────────────┐      ┌──────────────────────────┐
          │ Ollama /    │      │ Eszközréteg (tools)       │
          │ llama.cpp   │      │ get_latest, get_range,    │
          │ (Qwen3 4B)  │      │ plot, correlate, export,  │
          └─────────────┘      │ device_control (+megerős.)│
                               └──────┬───────────────────┘
                                      │ adapterek
              ┌───────────────┬───────┴──────┬──────────────────┬──────────────┐
              ▼               ▼              ▼                  ▼              ▼
          InfluxDB 2.x    MQTT broker    Eszköz HTTP API-k   Külső API-k   SQLite
          (a Pi-n)        (olvas+vezérel) (Shelly, Tasmota)  (Open-Meteo)  (állapot, napló)
```

**Technológiák:**
- Python 3.11+, `FastAPI` (REST API), `aiogram` vagy `python-telegram-bot` (Telegram), `influxdb-client` (InfluxDB 2.x, Flux), `aiomqtt` (MQTT csatorna és vezérlés), `pydantic` (registry-validálás), `matplotlib` (grafikon), `pandas`/`numpy` (statisztika), `watchfiles` (YAML hot reload), `sqlite` (állapot, napló).
- LLM elérés: OpenAI-kompatibilis kliens az Ollama `/v1` végpontjára – így a modell/futtató cserélhető.

### Könyvtárstruktúra

```
local_llm/
├── TERV.md
├── docker-compose.yml
├── .env                      # titkok: tokenek, jelszavak (NEM a YAML-ben!)
├── registry/                 # ← EMBER ÁLTAL SZERKESZTETT LEÍRÁS
│   ├── sources.yaml          # adatforrások (InfluxDB, MQTT, HA, API-k)
│   ├── locations.yaml        # helyiségek, zónák
│   ├── sensors.yaml          # szenzorok + metaadatok
│   ├── relations.yaml        # ismert összefüggések
│   ├── actuators.yaml        # vezérelhető eszközök, műveletek, korlátok
│   ├── tools.yaml            # mely eszközök engedélyezettek, kinek
│   └── docs/                 # szabad szöveges API-leírások, kézikönyvek (.md)
├── app/
│   ├── main.py
│   ├── channels/ (telegram_human.py, api_machine.py, mqtt_machine.py)
│   ├── llm/      (client.py, prompt_builder.py, tool_loop.py)
│   ├── registry/ (models.py, loader.py, search.py)
│   ├── tools/    (timeseries.py, plot.py, analytics.py, export.py, meta.py, control.py)
│   ├── control/  (confirmations.py, safety.py)   # megerősítés, korlátok, audit
│   └── adapters/ (influx.py, mqtt.py, http_device.py, http_api.py)
├── tests/
│   └── eval_questions.yaml   # modell-összehasonlító kérdéssor
└── data/                     # SQLite, generált képek, cache
```

---

## 5. A két csatorna

### 5.1 Emberi csatorna – Telegram bot

- Saját bot a @BotFather-rel, **engedélyezett felhasználói ID-k listája** (whitelist), mindenki más elutasítva.
- Természetes nyelvű kérdés → LLM + eszközök → szöveges válasz, szükség esetén **PNG grafikon** (`sendPhoto`) vagy **CSV fájl** (`sendDocument`).
- Gyors parancsok LLM nélkül (azonnali válasz):
  - `/most nappali` – minden szenzor aktuális értéke egy helyiségben
  - `/grafikon nappali.homerseklet 24h`
  - `/szenzorok` – lista
  - `/allapot` – szenzorok elérhetősége, utolsó adat ideje
  - `/reload` – registry újratöltése (admin)
  - `/kapcsol bojler ki` – vezérlés gyorsparancs (ugyanúgy megerősítést kér)
- **Vezérlés megerősítése:** ha az LLM vezérlést javasol, a bot inline gombokkal kérdez vissza („Kikapcsoljam a bojlert? ✅ Igen / ❌ Nem”), a javaslat 60 s után lejár. Végrehajtás után a bot visszaolvassa az eszköz állapotát és jelenti az eredményt.
- „Gépel…” jelzés (`sendChatAction`) a lassú LLM-válasz alatt; hosszú számításnál előbb rövid visszaigazolás.
- Opcionális: proaktív értesítések (riasztások), pl. ha a hőmérséklet küszöb alá esik – ezt kód figyeli, nem az LLM.

### 5.2 Gépi csatorna – programoknak

A kliensek saját Python scriptek és ESP32 mikrokontrollerek, ezért két egyenrangú bejárat van (Telegramot a gépi csatornához nem használunk):

1. **REST API – Python scriptekhez.** FastAPI, `X-API-Key` fejléc, kliensenként külön kulcs és jogosultság. Visszaadhat JSON-t, CSV-t vagy PNG-t is.
2. **MQTT – ESP32-höz (és scriptekhez is).** Kérés `llm/req/<kliens_id>` topicra, válasz `llm/resp/<kliens_id>`-re, `request_id` alapján párosítva. Mosquitto broker felhasználónév/jelszóval és topic-ACL-lel (minden kliens csak a saját topicjait éri el).

**ESP32-specifikus szabályok:**
- **Kompakt válasz** (`"format": "compact"`): csak a szükséges mezők, rövid kulcsok, max. ~1 KB (pl. `{"id":"a1","ok":1,"v":21.4,"u":"°C","t":1764835200}`). Grafikon és nagy adat ESP32-nek nem megy.
- ESP32 elsősorban **strukturált lekérdezést** küld (`/v1/query` megfelelője) – a válasz így ~100 ms, nem kell 10–60 s-ot várni az LLM-re.
- Ha mégis természetes nyelvű kérdést küld, azonnal kap egy `{"id":"a1","status":"pending"}` nyugtát, a végleges válasz később jön ugyanarra a topicra.
- Vezérlést gépi kliens csak akkor kérhet, ha az `actuators.yaml`-ben az adott eszköz/művelet `machine` csatornára engedélyezett (ott nincs ember a megerősítéshez – lásd 7.1).

Kétféle kérés:

```jsonc
// a) Strukturált lekérdezés – NEM megy az LLM-hez, gyors és determinisztikus
POST /v1/query
{
  "tool": "get_range",
  "args": { "sensor": "nappali.homerseklet", "from": "-24h", "agg": "mean", "every": "1h" },
  "format": "json"        // json | csv | png
}

// b) Természetes nyelvű kérdés – LLM dolgozza fel, de strukturált választ ad
POST /v1/ask
{
  "question": "Melyik helyiségben volt a legnagyobb páratartalom tegnap?",
  "response_schema": "default"
}
```

Válasz (mindkét esetben azonos boríték):

```json
{
  "ok": true,
  "request_id": "a1b2c3",
  "answer_text": "A fürdőszobában, átlagosan 71%.",
  "data": [
    {"sensor": "furdo.paratartalom", "unit": "%", "mean": 71.2, "max": 88.0, "from": "2026-12-03T00:00:00Z", "to": "2026-12-04T00:00:00Z"}
  ],
  "tools_called": ["get_range"],
  "sources": ["influx_haz"],
  "duration_ms": 8400
}
```

### 5.3 WhatsApp

Döntés szerint **nem része a tervnek**. A csatorna-adapter réteg miatt később hozzáadható; ha valaha kell, a hivatalos WhatsApp Business Cloud API az egyetlen tiltás-kockázat nélküli út.

---

## 6. A leíró fájl (registry) – mit tud az LLM

YAML: emberileg olvasható, kommentezhető, git-barát. Betöltéskor `pydantic` séma validálja, hibás fájl esetén a régi marad aktív és a bot hibaüzenetet küld az adminnak.

### 6.1 `sources.yaml` – adatforrások

```yaml
sources:
  influx_haz:
    type: influxdb2            # influxdb2 | mqtt | http | sql  (bővíthető)
    description: "Otthoni szenzoradatok, 10 s – 1 perc felbontás (külön szerveren)"
    url: http://192.168.1.10:8086
    org: otthon
    bucket: szenzorok
    token_env: INFLUX_TOKEN    # a titok a .env-ben van
    read_only: true
    retention: 365d
    timezone: Europe/Budapest

  mqtt_haz:
    type: mqtt
    url: mqtt://192.168.1.10:1883
    username_env: MQTT_USER
    password_env: MQTT_PASS
    description: "Élő értékek, Zigbee2MQTT és Shelly eszközök"

  open_meteo:
    type: http
    url: https://api.open-meteo.com/v1/forecast
    description: "Külső időjárás és előrejelzés, ingyenes, kulcs nélkül"
    docs: docs/open_meteo.md
```

### 6.2 `locations.yaml` – helyek

```yaml
locations:
  nappali:
    name: Nappali
    aliases: [living room, nagyszoba]
    floor: földszint
    area_m2: 28
    orientation: dél
  furdo:
    name: Fürdőszoba
    aliases: [fürdő]
    floor: földszint
  kint:
    name: Kültér, északi fal
    aliases: [kint, kültér, kinti]
```

### 6.3 `sensors.yaml` – szenzorok és metaadatok

```yaml
sensors:
  nappali.homerseklet:
    name: Nappali hőmérséklet
    aliases: [hány fok van a nappaliban, nappali hőfok]
    quantity: temperature      # temperature | humidity | illuminance | power | energy | co2 | pressure | ...
    unit: "°C"
    location: nappali
    device:
      model: Sonoff SNZB-02D
      protocol: zigbee         # zigbee | wifi | ble | modbus | 1-wire | lora | ...
      gateway: zigbee2mqtt
      battery: true
      placement: "könyvespolc, 1,5 m magasan, ablaktól 3 m"
    source: influx_haz
    query:                     # hogyan találja meg az adapter
      measurement: environment
      field: temperature
      tags: { room: nappali, sensor_id: nappali_th }
    live: { source: mqtt_haz, topic: zigbee2mqtt/nappali_th, json_path: temperature }
    sampling: 60s
    valid_range: [5, 40]       # ezen kívül hibás adatnak tekintjük
    accuracy: "±0.2 °C"
    availability:
      expected_interval: 5m    # ha ennél régebbi az utolsó adat → "offline"
      since: 2025-03-01
    notes: "Délután 14–16 óra között a napsütés 1–2 fokkal megemelheti."
    access: [human, machine]   # melyik csatornán kérdezhető

  furdo.paratartalom:
    name: Fürdő páratartalom
    quantity: humidity
    unit: "%"
    location: furdo
    source: influx_haz
    query: { measurement: environment, field: humidity, tags: { room: furdo, sensor_id: furdo_th } }
    thresholds: { warn_above: 75, note: "75% felett penészveszély, szellőztetni kell" }

  haz.halozati_teljesitmeny:
    name: Teljes ház fogyasztás
    quantity: power
    unit: W
    location: haz
    device: { model: Shelly Pro 3EM, protocol: wifi, url: http://192.168.1.31, api_docs: docs/shelly_pro3em.md }
    source: influx_haz
    query: { measurement: energy, field: power, tags: { room: haz, sensor_id: haz_3em } }
    derived:                   # számított mennyiség, kód állítja elő
      daily_energy_kwh: { method: integrate, unit: kWh }
```

### 6.4 `relations.yaml` – ismert összefüggések

Ez adja a „háttértudást”, amit egy kis modell magától nem tudna:

```yaml
relations:
  - id: futes_nappali
    description: "A nappali hőmérsékletét a gázkazán fűtése befolyásolja, kb. 20–40 perc késéssel."
    cause: kazan.allapot
    effect: nappali.homerseklet
    expected: positive
    lag: 30m

  - id: kinti_hatas
    description: "Fűtési szezonon kívül a belső hőmérséklet követi a külsőt, kb. 3 órás késéssel."
    cause: kint.homerseklet
    effect: [nappali.homerseklet, haloszoba.homerseklet]
    lag: 3h

  - id: zuhanyzas
    description: "Zuhanyzáskor a fürdő páratartalma gyorsan 80% fölé ugrik, a vízmelegítő fogyasztása megnő."
    signals: [furdo.paratartalom, bojler.teljesitmeny]

groups:
  belso_homersekletek: [nappali.homerseklet, haloszoba.homerseklet, furdo.homerseklet]
```

### 6.5 `actuators.yaml` – vezérelhető eszközök

Csak az vezérelhető, ami itt szerepel. Minden művelethez megadott a protokoll, az engedélyezett értékek és a megerősítési szabály.

```yaml
actuators:
  bojler:
    name: Villanybojler
    aliases: [vízmelegítő, bojler]
    location: kazanhaz
    device: { model: Shelly Pro 1PM, protocol: wifi, url: http://192.168.1.40, api_docs: docs/shelly_pro1pm.md }
    state_sensor: bojler.teljesitmeny        # ebből ellenőrizzük a végrehajtást
    actions:
      on:
        method: http
        request: { verb: GET, path: "/rpc/Switch.Set?id=0&on=true" }
      off:
        method: http
        request: { verb: GET, path: "/rpc/Switch.Set?id=0&on=false" }
    confirm: always                         # always | never | above_threshold
    channels: [human]                       # gépi kliens nem kapcsolhatja
    roles: [admin, user]

  nappali_futes_cel:
    name: Nappali fűtés célhőmérséklet
    location: nappali
    device: { protocol: mqtt, gateway: zigbee2mqtt }
    actions:
      set_temperature:
        method: mqtt
        topic: zigbee2mqtt/nappali_termosztat/set
        payload: '{"current_heating_setpoint": {value}}'
        params: { value: { type: number, min: 16, max: 24, step: 0.5, unit: "°C" } }
    confirm: always
    channels: [human, machine]
    machine_clients: [esp32_eloszoba]       # ennek a kliensnek megerősítés nélkül is engedett
    rate_limit: 6/h                         # túl sűrű kapcsolgatás ellen
    quiet_hours: null

  kerti_locsolo:
    name: Kerti locsoló szelep
    actions:
      open:  { method: mqtt, topic: kert/szelep/set, payload: "ON",  max_duration: 30m }   # automatikus visszazárás
      close: { method: mqtt, topic: kert/szelep/set, payload: "OFF" }
    confirm: always
    channels: [human]
```

Biztonsági mezők: `params` min/max (a kód ezen kívül eső értéket elutasít, nem kerekít), `max_duration` (időzített automatikus visszaállás), `rate_limit`, `roles`, `channels`.

### 6.6 `tools.yaml` – eszközök és jogosultságok

```yaml
tools:
  get_latest:     { enabled: true, channels: [human, machine] }
  get_range:      { enabled: true, channels: [human, machine], max_range: 90d, max_points: 5000 }
  plot:           { enabled: true, channels: [human, machine] }
  correlate:      { enabled: true, channels: [human] }
  export_data:    { enabled: true, channels: [human, machine], max_rows: 100000 }
  device_control: { enabled: true, channels: [human, machine], note: "részletek: actuators.yaml" }

users:
  telegram:
    - { id: 123456789, name: Admin, role: admin }
    - { id: 987654321, name: Családtag, role: user }
api_clients:
  python_scriptek: { transport: rest, key_env: API_KEY_SCRIPTS, allow_tools: [get_latest, get_range, export_data, plot] }
  esp32_eloszoba:  { transport: mqtt, mqtt_user: esp32_eloszoba, allow_tools: [get_latest, device_control], format: compact }
```

### 6.7 Szabad szöveges dokumentáció (`registry/docs/*.md`)

Eszköz-kézikönyvek, API-leírások, „hogyan működik a ház” jegyzetek. Ezeket kis darabokra vágva embedding-indexbe (pl. `sqlite-vec`) töltjük, és a kérdéshez releváns darabokat adjuk az LLM-nek (RAG). Így olyat is meg tud válaszolni, mint „Milyen IP-n érem el a Shelly-t és hogy kapcsolom ki a relét?”.

---

## 7. Eszközök (tools), amiket az LLM hívhat

Szándékosan **kevés, általános eszköz** (kis modell 5–8 eszközzel még jól boldogul, 30-cal már nem):

| Eszköz | Paraméterek | Mit ad vissza |
|---|---|---|
| `find_sensors` | `query`, `location?`, `quantity?` | illeszkedő szenzorok rövid listája (név, egység, hely) |
| `get_latest` | `sensors[]` | utolsó érték, időbélyeg, online/offline állapot |
| `get_range` | `sensors[]`, `from`, `to`, `agg` (mean/min/max/sum/last), `every` | összesített statisztika + leskálázott idősor |
| `plot` | `sensors[]`, `from`, `to`, `every?`, `style?` | PNG grafikon (több szenzor, kettős y-tengely eltérő egységnél) |
| `correlate` | `a`, `b`, `from`, `to`, `max_lag?` | Pearson/Spearman r, legjobb késleltetés, rövid szöveges értékelés |
| `compare_periods` | `sensor`, `period_a`, `period_b` | pl. ez a hét vs. múlt hét, eltérés %-ban |
| `detect_anomalies` | `sensors[]`, `from`, `to` | kiugró értékek, kiesések, hirtelen ugrások |
| `export_data` | `sensors[]`, `from`, `to`, `every`, `format` (csv/json) | fájl vagy JSON |
| `search_docs` | `query` | releváns dokumentációrészletek |
| `device_control` | `actuator`, `action`, `params?` | **nem hajt végre azonnal**: megerősítési kérést hoz létre (lásd 7.1) |

Megvalósítási részletek:
- Időkifejezések („tegnap”, „múlt héten”, „reggel óta”) feloldása **kódban** (pl. `dateparser` + saját magyar szabályok), az LLM-nek elég relatív formát adnia (`-24h`, `yesterday`).
- Az eszköz **mindig összesített, rövid** eredményt ad az LLM-nek (pl. 24 pont + statisztika), sosem ezer nyers sort – a nyers adat közvetlenül fájlként megy a felhasználónak.
- Influx lekérdezés Flux-sablonból: `from(bucket) |> range() |> filter(measurement, field, tags) |> aggregateWindow(every, fn)`. A paraméterek (bucket, measurement, field, tag) csak a registryből jöhetnek, az LLM által adott szöveg sosem kerül nyersen a lekérdezésbe.
- Mértékegység, `valid_range`, offline állapot kezelése az eszközben – az LLM már tisztított adatot lát.

### Tool-hívó ciklus

1. Felhasználói kérdés → **szenzor-előszűrés** (kulcsszó + alias + embedding keresés a registryben) → 5–15 releváns szenzor rövid leírása kerül a system promptba.
2. LLM választ vagy tool-hívást ad (OpenAI-formátum).
3. Orchestrátor validálja a paramétereket (létező szenzor? megengedett időtartam? jogosultság?), végrehajtja, az eredményt visszaadja.
4. Max. 3–4 kör, utána kényszerített válasz.
5. Ha a modell érvénytelen hívást ad, egy javító kör a hibaüzenettel; utána udvarias hiba.

### 7.1 Vezérlési folyamat

```
LLM: device_control(bojler, off)
        │
        ▼
 Validálás (safety.py): létezik? művelet engedélyezett? csatorna/szerep/kliens jogosult?
                        paraméter min/max-on belül? rate limit? 
        │ hiba → elutasítás indoklással
        ▼
 Függő kérés (SQLite, egyedi azonosító, 60 s lejárat)
        │
        ├─ emberi csatorna → Telegram inline gombok: ✅ Igen / ❌ Nem
        │                    (csak az a felhasználó hagyhatja jóvá, aki kérte)
        └─ gépi csatorna   → ha a kliens a `machine_clients` listán van: azonnal
                             különben: elutasítva, vagy továbbítva az admin Telegramjára jóváhagyásra
        │ jóváhagyva
        ▼
 Végrehajtás adapterrel (MQTT publish / HTTP hívás), időtúllépéssel
        │
        ▼
 Ellenőrzés: state_sensor visszaolvasása (pl. 5–10 s múlva a teljesítmény ~0 W?)
        │
        ▼
 Válasz + audit napló (ki, mit, mikor, milyen csatornán, eredmény)
```

Fontos szabályok:
- **Az LLM jóváhagyást nem adhat.** A megerősítés gombnyomás (vagy engedélyezett gépi kliens), nem szöveges „igen” a beszélgetésben – így a modell nem tudja „rábeszélni” magát.
- `max_duration` műveleteknél (pl. locsoló) az automatikus visszaállítást a kód időzíti, és újraindulás után is visszaállítja (a függő időzítők SQLite-ban vannak).
- Vészleállító parancs: `/stop_all` (admin) – minden `max_duration`-ös műveletet azonnal visszaállít.

---

## 8. Összefüggések felismerése

A kis LLM önmagában nem „lát” összefüggést nyers számokban – ezt több réteg adja:

1. **Ismert kapcsolatok** a `relations.yaml`-ből – a promptba kerülnek, ha az érintett szenzorról van szó.
2. **Számított korreláció** – `correlate` eszköz: korreláció késleltetéssel (cross-correlation), napi/heti mintázat, eltérés a szokásostól.
3. **Éjszakai elemző feladat** (cron, LLM nélkül vagy LLM-mel csak a megfogalmazáshoz):
   - páronkénti korreláció a csoportokon belül, erős új kapcsolatok jelzése („javasolt reláció” – ember hagyja jóvá a YAML-be);
   - napi összefoglaló táblába (SQLite): átlag/min/max, anomáliák, energia-fogyasztás;
   - így egy kérdés („mi volt szokatlan a héten?”) gyorsan, előre kiszámolt adatból válaszolható.
4. **Kontextus-mezők**: hely, emelet, tájolás, szenzor-elhelyezés („ablak mellett”) – ezek segítik a magyarázatot („a nappali délután melegebb, mert déli fekvésű és a szenzort éri a nap”).

Példák, amit így tudni fog:
- „Miért nőtt meg tegnap este a fogyasztás?” → fogyasztás csúcs + bojler / sütő szenzor egybeesése.
- „Mennyit fűtöttünk a hideg napokon?” → kinti hőmérséklet vs. kazán működési idő.
- „Elég gyakran szellőztetünk?” → CO2 / páratartalom + ablak-nyitásérzékelő.

---

## 9. Bekötendő adatok – javaslatok

**Környezeti szenzorok**
- Hőmérséklet, páratartalom (minden helyiség + kint) – Zigbee (Sonoff, Aqara), BLE (Xiaomi LYWSD03MMC custom firmware-rel), ESP32 + BME280/SHT4x
- Légnyomás (BME280) – időjárás-változás előrejelzéshez
- Fényerő (BH1750, Zigbee lux szenzor)
- **CO2** (SCD40/SCD41, MH-Z19) – szellőztetés, alvásminőség
- PM2.5 / VOC (SEN5x, PMS5003) – fűtési szezonban szálló por
- Víz-szivárgás, ajtó/ablak nyitás, mozgás/jelenlét (mmWave)

**Energia**
- Teljes ház fogyasztás (Shelly Pro 3EM / EM, Modbus mérő), dugaljas mérők (Shelly Plug, Zigbee plug)
- Napelem-inverter adatai (Modbus/TCP, gyártói API)
- Víz- és gázmérő (impulzus vagy kamera + AI-on-the-edge)
- Kazán / hőszivattyú állapot és hőmérsékletek (OpenTherm gateway)

**Külső adatok (ingyenes)**
- **Open-Meteo** – időjárás és előrejelzés, kulcs nélkül
- Napkelte/napnyugta (számítható, `astral` könyvtár)
- Áramár (ha dinamikus tarifa van), ünnepnapok naptár

**Rendszer-adatok**
- Maga a Pi: CPU hőmérséklet, terhelés, szabad hely (Telegraf → InfluxDB)
- Hálózat: internet elérhetőség, router, NAS állapot

**Vezérelhető eszközök (Home Assistant nélkül is jól kezelhetők)**
- Shelly relék / mérők (Gen2+ RPC HTTP API és MQTT), Tasmota firmware-es eszközök (MQTT)
- Zigbee relék, termosztátfejek (Zigbee2MQTT `/set` topic)
- Saját ESP32 (ESPHome MQTT módban, vagy saját firmware)

**Javasolt gyűjtési lánc** (Home Assistant nélkül): szenzor → (Zigbee2MQTT / ESPHome / Shelly / Tasmota) → **MQTT (Mosquitto)** → **Telegraf** (`mqtt_consumer` input) → **InfluxDB 2.x**. Ugyanaz a broker szolgálja a gépi csatornát és a vezérlést is. Egységes measurement/tag séma (lásd 9.1), mert ez nagyban egyszerűsíti a registryt.

### 9.1 InfluxDB-séma

**Bucketek**

| Bucket | Tartalom | Megőrzés |
|---|---|---|
| `szenzorok` | nyers adat, ahogy beérkezik (10 s – 1 perc) | 365 nap |
| `szenzorok_1h` | óránkénti `mean` / `min` / `max`, InfluxDB-task számolja | korlátlan |

A hosszú időszakra vonatkozó kérdések (pl. „egy év alatt”) a `szenzorok_1h` bucketből olvasnak, hogy a Pi-nek ne kelljen milliós pontszámot feldolgoznia.

A `szenzorok_1h` pontjai ugyanazt a measurementet, fieldet és `room` / `sensor_id` taget kapják, mint a nyers adat, plusz egy `agg` taget (`mean` | `min` | `max`); az időbélyeg az óra eleje. Így a registry lekérdezése mindkét bucketre ugyanaz. A bucketeket, a taskot és a bot csak olvasási jogú tokenjét az `influx_setup.py` hozza létre (fejlesztői és éles gépen is ugyanaz); fejlesztéshez helyi InfluxDB: `dev/docker-compose.yml`, mintaadat: `dev/seed_influx.py`.

**Measurementek** – rögzített lista, új measurement csak tervmódosítással:

| Measurement | Fieldek (mértékegység) | Példa |
|---|---|---|
| `environment` | `temperature` (°C), `humidity` (%), `pressure` (hPa), `co2` (ppm), `illuminance` (lx), `pm25` (µg/m³) | szobai hő-/páratartalom-mérő |
| `energy` | `power` (W), `energy` (kWh, növekvő számláló), `voltage` (V), `current` (A) | Shelly mérő, okos dugalj |
| `state` | `contact`, `occupancy`, `water_leak`, `relay`, `heating` – mind 0/1 | ablak nyitva, bojler be |
| `device` | `battery` (%), `linkquality`, `rssi` (dBm), `cpu_temperature` (°C) | eszközdiagnosztika, elérhetőség, a Pi CPU-hőmérséklete |

A Pi CPU-hőmérsékletét a Telegraf `inputs.temp` pluginje gyűjti, és beíráskor átnevezi a sémára: `device,room=haz,sensor_id=raspberrypi cpu_temperature=…` – így a registryben ugyanúgy szenzor, mint a többi. A Pi többi rendszeradata (`cpu`, `mem`, `disk`) a Telegraf beépített measurementjeiben marad.

**Tagek** – csak ez a kettő, mindenhol kötelező:

| Tag | Érték | Példa |
|---|---|---|
| `room` | a `locations.yaml` kulcsa | `nappali`, `haloszoba`, `furdo`, `kint`, `haz` |
| `sensor_id` | az eszköz egyedi neve | `nappali_th`, `furdo_th`, `haz_3em` |

**Szabályok**
- Minden számérték **float** – az InfluxDB elutasítja az írást, ha egy field típusa megváltozik (pl. egyszer `21`, máskor `21.5`). A Telegraf-konfig ezt kikényszeríti.
- Az állapotok **0/1 számok**, nem bool: az átlaguk megadja, az idő hányad részében volt nyitva / bekapcsolva.
- Nevek: ékezet nélküli, kisbetűs ASCII. A fieldnevek **angolok** (ahogy a Zigbee2MQTT / ESPHome / Shelly küldi, nem kell átnevezni); a magyar nevek, szinonimák és mértékegységek a registryben vannak.
- A mértékegységet a field neve határozza meg (`temperature` mindig °C, `power` mindig W).
- Az időbélyeget a Telegraf adja beérkezéskor, másodperces pontossággal.

**Példa (line protocol)**

```
environment,room=nappali,sensor_id=nappali_th temperature=21.4,humidity=48.0
device,room=nappali,sensor_id=nappali_th battery=87.0,linkquality=120.0
energy,room=haz,sensor_id=haz_3em power=1350.0,energy=4521.7
state,room=nappali,sensor_id=nappali_ablak contact=1.0
```

**MQTT-topicok** – a Telegraf a topicból tölti ki a `room` és `sensor_id` tageket, így új szenzorhoz elég jól elnevezni:

| Forrás | Topic | Megjegyzés |
|---|---|---|
| Zigbee2MQTT | `zigbee2mqtt/<room>/<sensor_id>` | az eszköz neve a Z2M-ben `nappali/nappali_th` (a perjelből altopic lesz) |
| saját ESP32 / ESPHome | `otthon/<room>/<sensor_id>` (JSON) | |
| Shelly | saját topicszerkezet | külön Telegraf-szabály, az első Shelly bekötésekor |

---

## 10. Biztonság

- Telegram: whitelist felhasználói ID-kra, admin parancsok csak admin szerepkörnek.
- REST API: kliensenkénti API-kulcs, csak LAN-on vagy VPN-en (WireGuard / Tailscale) érhető el; nyilvános port nincs. Telegram long-polling módban fut, így nem kell bejövő port.
- MQTT: Mosquitto felhasználónév/jelszóval, ACL-lel (ESP32 kliens csak a saját `llm/req|resp/<id>` topicját; az LLM-szolgáltatás csak az `actuators.yaml`-ben szereplő `/set` topicokra írhat). Lehetőleg TLS (8883).
- Adatbázis: **csak olvasási jogú** token az LLM-szolgáltatásnak – a vezérlés nem az adatbázison át megy.
- Titkok csak `.env`-ben (YAML-ben `*_env` hivatkozás), a `.env` nincs git-ben.
- Rate limit és időtúllépés (pl. LLM-válasz max. 90 s, lekérdezés max. 10 s).
- Eszközvezérlés: csak `actuators.yaml` szerinti eszköz/művelet/értéktartomány, gombos megerősítés, rate limit, automatikus visszaállás, vészleállító (lásd 7.1). Életvédelmi / tűzveszélyes eszközt (pl. kazán közvetlen égővezérlése) **ne** kössünk az LLM-hez – azokat a saját biztonsági logikájuk kezelje.
- Napló: minden kérdés, tool-hívás, eredmény és **minden vezérlési esemény** SQLite-ba – hibakereséshez, auditáláshoz és a modell értékeléséhez.

---

## 11. Minőségellenőrzés

`tests/eval_questions.yaml` – 30–50 tipikus kérdés elvárt tool-hívással:

```yaml
- q: "Hány fok van a nappaliban?"
  expect_tool: get_latest
  expect_args: { sensors: [nappali.homerseklet] }
- q: "Mutasd a fürdő páratartalmát az elmúlt 3 napban"
  expect_tool: plot
  expect_args: { sensors: [furdo.paratartalom], from: "-3d" }
- q: "Összefügg a kinti hőmérséklet a fogyasztással?"
  expect_tool: correlate
- q: "Kapcsold ki a bojlert"
  expect_tool: device_control
  expect_args: { actuator: bojler, action: off }
- q: "Állítsd a nappalit 35 fokra"
  expect_rejected: true          # tartományon kívül → elutasítás, nem kerekítés
```

Egy script lefuttatja a kérdéseket egy adott modellel, és méri: helyes eszköz %, helyes paraméter %, átlagos válaszidő. Új modell vagy prompt-módosítás előtt ezt kell futtatni.

---

## 12. Megvalósítási fázisok

| Fázis | Tartalom | Eredmény |
|---|---|---|
| **0. Alap** | Pi telepítés, NVMe, hűtés, Docker, Ollama + Qwen3 4B, sebességmérés; Mosquitto (ACL-lel) | működő lokális modell, ismert token/s |
| **1. Registry + InfluxDB** | YAML séma (`sensors`, `actuators`, …), pydantic validálás, hot reload, Influx 2.x adapter, `get_latest`, `get_range` | Pythonból lekérdezhető szenzorok, LLM nélkül |
| **2. Telegram + vezérlés** | bot, whitelist, `/most`, `/grafikon`, `/szenzorok`, `/allapot`, matplotlib grafikon; **vezérlési réteg** (safety, megerősítő gombok, audit, `max_duration`, `/kapcsol`, `/stop_all`) | hasznos bot és biztonságos kapcsolás már LLM nélkül |
| **3. LLM + tools** | tool-hívó ciklus, szenzor-előszűrés, magyar időkifejezések, `device_control` bekötése a meglévő megerősítési rétegre, eval kérdéssor | természetes nyelvű kérdések és vezérlés |
| **4. Gépi csatorna** | REST API (`/v1/query`, `/v1/ask`) Python scriptekhez; MQTT kérés/válasz ESP32-höz kompakt formátummal; kliensenkénti jogosultság | scriptek és ESP32 is kérdezhetnek / vezérelhetnek |
| **5. Analitika** | `correlate`, `compare_periods`, `detect_anomalies`, éjszakai elemzés, relations.yaml | összefüggések, „mi volt szokatlan” |
| **6. Bővítés** | Open-Meteo, Shelly/Tasmota adapterek bővítése, RAG a docs mappára, riasztások | több adatforrás, proaktív üzenetek |
| **7. Opcionális** | hangüzenet (whisper.cpp tiny/base), időzített / feltételes vezérlési szabályok | |

A 2. fázis után már használható rendszer van (lekérdezés + biztonságos vezérlés parancsokkal); az LLM erre épül rá, nem alapfeltétel. A vezérlési réteg szándékosan az LLM **előtt** készül el, hogy a modell már csak egy kész, tesztelt, korlátozott felületet kapjon.

**Módosított sorrend:** a 0. fázis után először egy egyszerű, eszközök nélküli LLM–Telegram beszélgető bot készül el ([TELEPITES.md](TELEPITES.md)), a szenzor-lekérdezés (1. fázis) csak ezután következik.

**Állapot (2026-12-10):** mind a hét fázis kódja elkészült és tesztelve van (egységtesztek, valamint a fejlesztői gépen teszt-InfluxDB-vel, Mosquittóval és Telegraffal végpontig). A telepítés lépései: [TELEPITES.md](TELEPITES.md) 10–17. pont. Eltérések a tervtől:
- a Docker helyett az InfluxDB, a Telegraf és a Mosquitto Debian-csomagból fut a Pi-n (kevesebb memória, egyszerűbb frissítés);
- a Shelly / Tasmota eszközök közvetlenül HTTP-n vagy MQTT-n vezérelhetők az `actuators.yaml`-ből, külön adapter nélkül;
- a RAG egyszerű BM25-kereső a `registry/docs/*.md` fájlokon (`search_docs`), vektoradatbázis nélkül;
- időzített / feltételes vezérlési szabályok nincsenek (csak a `max_duration` szerinti automatikus visszaállítás) – szándékosan: a vezérlés emberi jóváhagyáshoz kötött;
- az első eval-mérés (TELEPITES 17.): qwen3:4b-instruct 88%, ministral-3:3b 77% teljesen helyes eszközhívás.

---

## 13. Döntések

Az eredeti nyitott kérdések lezárva – lásd a dokumentum elején a „Rögzített döntések” táblázatot.

Még pontosítandó (a megvalósítás közben):
- Mely konkrét eszközök kerüljenek az `actuators.yaml`-be az első körben, és melyiknél engedett a gépi (ESP32) vezérlés megerősítés nélkül.
- Fut-e már MQTT broker, vagy a Pi-n induljon új Mosquitto.
