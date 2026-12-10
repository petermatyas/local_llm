# Telepítési útmutató – lokális LLM + Telegram bot Raspberry Pi 5-ön

Ez az útmutató a terv ([TERV.md](TERV.md)) megvalósítását írja le: egy Raspberry Pi 5-ön futó lokális nyelvi modellt, amellyel Telegramon lehet beszélgetni (1–9. pont). Erre épül rá lépésenként: szenzoradatok InfluxDB-ből (10.), MQTT-s Zigbee / ESP32 szenzorok (11.), grafikon, elemzés, riasztások (12.), eszközök vezérlése jóváhagyással (13.), gépi csatornák – REST API és MQTT (14–15.), hangüzenetek (16.). A 10. ponttól minden lépés elhagyható; a bot csak azt kínálja fel, ami be van állítva.

A végeredmény:
- Ollama szolgáltatás a Pi-n, a **Qwen3 4B** modellel, folyamatosan memóriában tartva;
- egy Python Telegram bot, ami csak az engedélyezett felhasználóknak válaszol, emlékszik a beszélgetés előző üzeneteire, és a Pi indulásakor automatikusan elindul.

Becsült idő: 1–2 óra (ebből a modell letöltése kb. 2,5 GB).

---

## 1. Hardver összerakása

Szükséges:
- Raspberry Pi 5, 8 GB
- **Active Cooler** (hűtőborda + ventilátor) – kötelező, az LLM tartósan 100%-on járatja a CPU-t
- hivatalos 27 W-os USB-C táp
- tároló: **NVMe SSD M.2 HAT+-szal** (ajánlott) vagy legalább egy jó minőségű, A2 osztályú 64 GB+ microSD kártya
- első beállításhoz egy másik gép (Windows is jó), amin a Raspberry Pi Imager fut

---

## 2. Operációs rendszer telepítése

1. Töltsd le és indítsd el a **Raspberry Pi Imager**-t (https://www.raspberrypi.com/software/).
2. Eszköz: *Raspberry Pi 5*. Operációs rendszer: *Raspberry Pi OS (other) → Raspberry Pi OS Lite (64-bit)* (asztali környezet nem kell, így több RAM marad).
3. Tároló: az SD kártya, vagy USB-s NVMe adapterrel közvetlenül az SSD.
4. A beállításoknál (fogaskerék / „Edit settings”) add meg:
   - hostname: pl. `llmpi`
   - felhasználónév és jelszó (a példákban: `pi`)
   - Wi-Fi (ha nem kábellel lesz), időzóna: `Europe/Budapest`
   - **Services → Enable SSH** (jelszóval vagy kulccsal)
5. Írd ki, tedd a Pi-be, indítsd el. Pár perc múlva a saját gépedről:

```bash
ssh pi@llmpi.local
```

(Ha a `.local` név nem működik, keresd meg a Pi IP-címét a routerben.)

### Frissítés

```bash
sudo apt update && sudo apt full-upgrade -y
sudo rpi-eeprom-update -a      # firmware frissítés (NVMe bootoláshoz is kell)
sudo reboot
```

### NVMe-ről bootolás (ha SD-ről indultál, de van SSD)

```bash
sudo raspi-config
# Advanced Options → Boot Order → NVMe/USB Boot
```

Ezután a Raspberry Pi Imagerrel írd ki a rendszert az SSD-re is (vagy a Pi-n az `rpi-clone` / „SD Card Copier” eszközzel másold át), majd vedd ki az SD kártyát.

### Hőmérséklet és stabilitás ellenőrzése

```bash
vcgencmd measure_temp      # terhelés nélkül ~40–50 °C a jó
vcgencmd get_throttled     # 0x0 = nem volt alulfeszültség és túlmelegedés
```

### Swap: zram

A modell ne swapeljen SSD-re, de egy kis tömörített RAM-swap segít a memória-csúcsoknál.

```bash
swapon --show                       # mi van most
```

Ha a kimenetben `/var/swap` (fájl alapú swap) szerepel és nincs `zram`:

```bash
sudo dphys-swapfile swapoff
sudo systemctl disable dphys-swapfile
sudo apt install -y zram-tools
echo -e "ALGO=zstd\nPERCENT=50" | sudo tee /etc/default/zramswap
sudo systemctl restart zramswap
swapon --show                       # most egy /dev/zram0 sor látszik
```

(Ha a rendszer már alapból zram-ot használ, ezt a lépést kihagyhatod.)

---

## 3. Ollama és a modell telepítése

### Telepítés

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

A telepítő létrehozza az `ollama` systemd szolgáltatást, ami a `127.0.0.1:11434` címen figyel (csak a Pi-n belülről érhető el – így is maradjon).

```bash
systemctl status ollama     # active (running)
ollama --version
```

### Beállítások: mindig memóriában, megfelelő kontextus

Alapból az Ollama 5 perc tétlenség után kiüríti a modellt a memóriából, és a következő kérdésnél újra be kell töltenie (ez 10–30 s). Ezt kapcsoljuk ki:

```bash
sudo systemctl edit ollama
```

A megnyíló szerkesztőben a megjegyzések közé (a jelzett helyre) írd be:

```ini
[Service]
Environment="OLLAMA_KEEP_ALIVE=-1"
Environment="OLLAMA_CONTEXT_LENGTH=8192"
Environment="OLLAMA_NUM_PARALLEL=1"
Environment="OLLAMA_MAX_LOADED_MODELS=1"
```

Mentés, majd:

```bash
sudo systemctl daemon-reload
sudo systemctl restart ollama
```

### Modell letöltése és kipróbálása

```bash
ollama pull qwen3:4b-instruct
ollama run qwen3:4b-instruct --verbose
```

Írj be egy kérdést, pl. `Mi Magyarország fővárosa? Válaszolj röviden.` A `--verbose` miatt a válasz végén látszik a sebesség:
- `prompt eval rate` – a kérdés feldolgozása (token/s)
- `eval rate` – a válasz generálása; Pi 5-ön 4B modellnél **kb. 3–6 token/s** várható

Kilépés: `/bye`.

> **Fontos: az `-instruct` változatot töltsd le, ne a sima `qwen3:4b`-t.** Az Ollama `qwen3:4b` neve a Qwen3 frissebb, **mindig gondolkodó** („Thinking”) változatára mutat: minden válasz előtt több száz–ezer token belső mérlegelést ír, amit nem lehet kikapcsolni (a `"think": false` és a `/no_think` sem hat rá). Pi-n ez egy egyszavas válasznál is ~5 perc. Az `-instruct` változat azonnal válaszol. Ha egy névvel nem találja, nézd meg az elérhető neveket: https://ollama.com/library/qwen3/tags (olyat keress, amiben `instruct` szerepel).
>
> Ellenőrzés: a válasz ne tartalmazzon `</think>` szöveget, és egy rövid kérdésnél az `eval count` legyen néhány tucat token, ne több száz.

Ha túl lassú, próbáld ki a kisebb modellt is: `ollama pull qwen3:1.7b` (kb. kétszer gyorsabb, de gyengébb magyarul). A botban a modell neve egy beállítás, bármikor cserélhető.

### Ellenőrzés az API-n keresztül (ezt fogja használni a bot)

```bash
curl -s http://127.0.0.1:11434/api/chat -d '{
  "model": "qwen3:4b-instruct",
  "stream": false,
  "messages": [{"role": "user", "content": "Köszönj magyarul egy mondatban."}]
}' | python3 -c "import sys,json; print(json.load(sys.stdin)['message']['content'])"
```

---

## 4. Telegram bot létrehozása

1. Telegramban nyisd meg a **@BotFather** nevű hivatalos botot (kék pipás).
2. Küldd neki: `/newbot`
3. Adj meg egy megjelenített nevet (pl. `Otthoni asszisztens`), majd egy egyedi felhasználónevet, ami `bot`-ra végződik (pl. `otthon_llm_bot`).
4. A BotFather válaszában kapsz egy **tokent**, pl. `7123456789:AAH...`. Ez a bot jelszava – **senkinek ne add ki, ne tedd gitbe**.
5. Ajánlott további beállítások a BotFather-nél:
   - `/setjoingroups` → *Disable* (ne lehessen csoportba felvenni)
   - `/setcommands` → válaszd ki a botot, majd küldd el:
     ```
     start - Bemutatkozás
     stop - A folyamatban lévő válasz megállítása
     uj - Új beszélgetés (előzmények törlése)
     info - Modell és rendszer adatai
     ```

A saját Telegram felhasználói azonosítódat (szám) nem kell külön kideríteni: a bot első indításakor írj neki, és mivel még nem vagy engedélyezve, visszaírja az azonosítódat (lásd 6. lépés).

---

## 5. A bot telepítése a Pi-re

A program Python fájljai a repó gyökerében vannak:

| Fájl | Szerepe |
|---|---|
| `llm_chat.py` | közös rész: `.env` betöltése, Ollama-hívás folyamatos (streaming) válasszal, eszközhívások, előzmények, megállítás, bemelegítés, `/info` adatai |
| `tools.py` | a modell által hívható eszközök keretrendszere, jogosultságok; dátum/idő, időjárás – lásd 5.1 |
| `sensor_tools.py`, `influx_reader.py` | szenzor-lekérdező eszközök (aktuális érték, időszak, keresés, grafikon, export) és az InfluxDB-olvasó – lásd 10. és 12. pont |
| `analytics.py` | korreláció, időszak-összehasonlítás, anomáliák, éjszakai elemzés (12.) |
| `plot.py` | grafikonrajzolás (matplotlib) |
| `docs.py` | keresés a `registry/docs/*.md` leírásokban (ha vannak) |
| `control.py`, `mqtt_util.py` | eszközök vezérlése: ellenőrzés, jóváhagyás, végrehajtás, időzítők (13.) |
| `alerts.py` | küszöb- és offline-riasztások (12.3) |
| `db.py` | SQLite-adatbázis (`data/local_llm.db`): napló, időzítők, riasztások, elemzések |
| `machine.py`, `api_server.py`, `mqtt_gateway.py` | gépi csatornák: REST API (14.) és MQTT (15.) |
| `voice.py` | hangüzenet átírása whisper.cpp-vel (16.) |
| `registry_loader.py`, `registry/*.yaml` | a szenzorok, összefüggések, vezérelhető eszközök, jogosultságok leírása és ellenőrzése |
| `influx_setup.py` | az InfluxDB egyszeri előkészítése (10.3) |
| `tlgrm_bot.py` | Telegram-felület |
| `terminal_bot.py` | terminálos felület (próbához, hibakereséshez) |
| `eval.py`, `tests/` | modell-összehasonlító kérdéssor (17.) és tesztek |

### Letöltés és Python környezet

```bash
sudo apt install -y git python3-venv
cd ~
git clone https://github.com/petermatyas/local_llm.git
cd ~/local_llm
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

Ha a repó privát, vagy nincs a Pi-n git hozzáférés, a fájlokat a saját gépedről is átmásolhatod (Windows PowerShellből):

```powershell
scp -r *.py registry deploy tests requirements.txt .env.example <felhasznalo>@raspberrypi.local:~/local_llm/
```

Frissítés később: `cd ~/local_llm && git pull && .venv/bin/pip install -r requirements.txt`, majd a bot újraindítása (lásd 7. pont).

### Beállítások: `.env`

```bash
cd ~/local_llm
cp .env.example .env
chmod 600 .env          # csak te olvashatod
nano .env
```

| Beállítás | Jelentése |
|---|---|
| `TELEGRAM_TOKEN` | a BotFather-től kapott token |
| `ALLOWED_USER_IDS` | vesszővel elválasztott Telegram felhasználói azonosítók; elsőre maradhat üresen (lásd 6. pont) |
| `OLLAMA_URL` | alapból `http://127.0.0.1:11434` |
| `OLLAMA_MODEL` | pl. `qwen3:4b-instruct` – pontosan úgy, ahogy az `ollama list` mutatja |
| `HISTORY_MESSAGES` | hány korábbi üzenetet kapjon meg a modell (kérdés és válasz külön számít) |
| `MAX_TOKENS` | a válasz maximális hossza tokenben; ~4 token/s mellett 512 ≈ 2 perc |
| `THINK` | üres: instruct modellekhez; `false`: gondolkodó modellnél (pl. `qwen3:1.7b`) kikapcsolja a gondolkodást; `true`: bekapcsolja (lassú) |
| `EDIT_INTERVAL` | milyen gyakran frissüljön a Telegram-üzenet válaszírás közben (másodperc) |
| `TOOLS_ENABLED` | `true` (alap): a modell hívhat eszközöket; `false`: kikapcsolva (lásd 5.1) |
| `TIMEZONE` | időzóna a dátumhoz és az időjáráshoz, alapból `Europe/Budapest` |
| `LOCATION_NAME`, `LATITUDE`, `LONGITUDE` | az időjárás alapértelmezett helye (otthon); a koordinátát pl. a Google Térképen jobb kattintással lehet kimásolni |
| `INFLUX_URL`, `INFLUX_ORG` | az InfluxDB címe (a Pi-n `http://127.0.0.1:8086`) és szervezete (10.3); üres `INFLUX_TOKEN` mellett a szenzoreszközök ki vannak kapcsolva |
| `INFLUX_TOKEN` | **csak olvasási** jogú InfluxDB-token, az `influx_setup.py` írja ki (10.3) |
| `INFLUX_ADMIN_TOKEN` | a Pi-n hagyd üresen – csak az `influx_setup.py` egyszeri futtatásához kell, parancssorban megadva |
| `NUM_CTX` | a modell kontextusmérete; üresen az Ollama `OLLAMA_CONTEXT_LENGTH`-ja (3. pont: 8192) érvényes. Az eszközleírások kb. 4700 tokent foglalnak, 4096 már kevés |
| `REGISTRY_DIR`, `DB_PATH` | a registry mappa (alapból `registry/`) és az SQLite-adatbázis (alapból `data/local_llm.db`) |
| `MQTT_URL`, `MQTT_USER`, `MQTT_PASSWORD` | a Mosquitto elérése (11. pont) |
| `ALERTS_ENABLED`, `ALERT_INTERVAL`, `NIGHTLY_AT`, `NIGHTLY_REPORT` | riasztások és éjszakai elemzés (12.3) |
| `API_ENABLED`, `API_HOST`, `API_PORT`, `API_KEY_…` | REST API (14. pont) |
| `MQTT_GATEWAY_ENABLED`, `GATEWAY_MQTT_SOURCE` | MQTT gépi csatorna (15. pont) |
| `WHISPER_CMD` | hangüzenetek (16. pont); üresen kikapcsolva |

A `.env` fájlt a `llm_chat.py` a saját mappájából tölti be, ezért mindegy, honnan indítod a programot. A fájl beállításai felülírják az azonos nevű, máshol (pl. systemd-ben) megadott környezeti változókat.

### Mit tud a bot

- **long polling**-gal kérdezi le a Telegramot, így nem kell portot nyitni a routeren, nem kell domain és HTTPS;
- csak az `ALLOWED_USER_IDS`-ben szereplőknek válaszol, mindenki másnak megírja az azonosítóját és naplózza a próbálkozást;
- **induláskor betölti a modellt** (bemelegítés), így az első kérdés sem lassú;
- a válasz **írás közben jelenik meg**: előbb egy `⏳ …` üzenet, ami kb. 1,5 másodpercenként bővül; a 4000 karakternél hosszabb válasz több üzenetre bomlik;
- a **`/stop`** paranccsal a folyamatban lévő válasz megállítható – az Ollama is abbahagyja a generálást, a Pi felszabadul;
- hiba esetén a `⏳ …` üzenet helyére a hibaüzenet kerül;
- chatenként megjegyzi az utolsó `HISTORY_MESSAGES` üzenetet (csak memóriában – újraindításkor törlődik); a megállított válaszok és a bot saját megjegyzései (pl. „hosszkorlát miatt megszakadt”) nem kerülnek az előzmények közé;
- egyszerre csak egy kérést küld a modellnek, a többi sorban áll;
- a választ sima szövegként küldi (nem Markdownként), hogy a modell formázási hibái ne okozzanak küldési hibát.

Parancsok:

| Parancs | Mit csinál |
|---|---|
| `/start` | bemutatkozás |
| `/stop` | a folyamatban lévő válasz megállítása |
| `/uj` | előzmények törlése, új beszélgetés |
| `/info` | modell, memória, CPU hőmérséklet, elérhető eszközök, és az utolsó válasz adatai (hol ment el az idő, milyen eszközt hívott) |
| `/sugo` | az összes parancs; a szenzoros és vezérlő parancsok a 12.1 pontban |

### 5.1 Eszközök: dátum, idő, időjárás

A modell magától nem tudja, milyen nap van, és nem lát ki az internetre. Ehhez **eszközöket** (function calling) kap: a kérdés alapján eldönti, hogy meghív-e egyet, a program végrehajtja, és az eredményből fogalmazza meg a választ.

| Eszköz | Mit ad vissza | Honnan | Példakérdések |
|---|---|---|---|
| `get_current_datetime` | dátum, a hét napja, pontos idő, hét száma | a Pi órája (internet nem kell) | „Milyen nap van ma?”, „Hány óra van?”, „Hányadika van?” |
| `get_latest` | egy vagy több szenzor legutóbbi értéke, mikori, elérhető-e (online/offline), figyelmeztetés a küszöb felett | InfluxDB (10. pont) | „Milyen meleg most a Pi?”, „Mennyi most a CPU-hőmérséklet?” |
| `get_range` | egy időszak átlaga, minimuma és maximuma (időponttal), rövid idősor | InfluxDB (10. pont) | „Mennyi volt tegnap a maximum, és mikor?”, „Hogyan alakult az elmúlt héten?” |
| `get_weather` | ma: jelenlegi idő + napi előrejelzés; 1–6 nap múlva: napi előrejelzés; mindkettő 3 óránkénti bontással (min/max hőmérséklet, csapadék és valószínűsége, szél, napkelte/napnyugta) | [Open-Meteo](https://open-meteo.com) – ingyenes, regisztráció és API-kulcs nélkül | „Milyen idő van most?”, „Milyen idő lesz holnap?”, „Esni fog szombaton?”, „Milyen idő lesz holnap Debrecenben?” |

Működés közben a Telegram-üzenetben (és a terminálban) rövid ideig látszik, mit csinál: `🕒 dátum és idő lekérdezése…`, `🌦 időjárás lekérdezése…`.

Tudnivalók:
- **Hely:** ha a kérdésben nincs település, az időjárás a `.env`-ben megadott otthoni helyre (`LOCATION_NAME`, `LATITUDE`, `LONGITUDE`) vonatkozik. Település megnevezésekor az Open-Meteo településkeresőjét használja.
- **Adatvédelem:** az időjárás-lekérdezéskor a koordináták (illetve a megnevezett település neve) az Open-Meteo szerveréhez kerülnek. A kérdés szövege nem.
- **Gyorsítótár:** ugyanarra a helyre 10 percig nem kérdez újra, így egymás utáni kérdések gyorsabbak.
- **Sebesség:** egy eszközhívásos kérdés két kört jelent a modellnek (eszköz kiválasztása, majd a válasz), ezért lassabb egy sima kérdésnél. Az eszközök leírása kb. 300 token pluszt jelent minden kérdésnél; ezt az Ollama a második kérdéstől gyorsítótárból veszi.
- Ha a modell mégsem hív eszközt (pl. kitalál egy dátumot), fogalmazz egyértelműbben („Nézd meg, milyen idő lesz holnap”). Kis modelleknél ez előfordul; a `/info` kimenetében látszik, hívott-e eszközt.
- `TOOLS_ENABLED=false` mellett a modell eszközök nélkül, a korábbi módon válaszol.

Új eszköz hozzáadása: a [tools.py](tools.py)-ban egy `async` függvény a `@tool(...)` dekorátorral (név, leírás, paraméterek JSON-sémája, állapotfelirat). A modell a leírás alapján dönti el, mikor hívja, ezért az legyen rövid és egyértelmű. A szenzoreszközök ([sensor_tools.py](sensor_tools.py)) is így készültek; a leírásukba a registry szenzorlistája kerül, és csak akkor jelennek meg, ha van `INFLUX_TOKEN` és a registry hibátlan.

---

## 6. Első indítás és engedélyezés

```bash
cd ~/local_llm
source .venv/bin/activate
python tlgrm_bot.py
```

Induláskor a naplóban ezek a sorok jelennek meg:

```
... INFO indul: modell=qwen3:4b-instruct, engedélyezett felhasználók=nincs
... INFO bemelegítés kész: qwen3:4b-instruct betöltve, 12.3 s
... INFO Run polling for bot @..._bot ...
```

(Ha a bemelegítésnél `nincs letöltve` hiba látszik, az `OLLAMA_MODEL` név nem egyezik az `ollama list` kimenetével.)

1. Telegramban nyisd meg a botot: a BotFather üzenetében lévő `t.me/..._bot` linkkel, vagy keresd a felhasználóneve alapján, és nyomd meg a *Start* gombot. (A bot nem írhat elsőként – neked kell megnyitnod.)
2. A bot visszaírja: `Nincs jogosultságod… A Telegram azonosítód: 123456789`.
3. Állítsd le a botot (`Ctrl+C`), és írd be az azonosítót a `.env`-be:
   ```ini
   ALLOWED_USER_IDS=123456789
   ```
   (Több felhasználónál vesszővel: `123456789,987654321`.)
4. Indítsd újra: `python tlgrm_bot.py`, majd írj neki egy kérdést.

### Terminálos használat

A Telegram bot helyett közvetlenül a terminálból is kérdezheted a modellt. Ugyanazt a `.env` beállítást, modellt, előzménykezelést és folyamatos válaszmegjelenítést használja:

```bash
cd ~/local_llm
source .venv/bin/activate
python terminal_bot.py
```

Írd be a kérdést, majd nyomj Entert.

| Parancs / billentyű | Mit csinál |
|---|---|
| `Ctrl+C` válaszírás közben | megállítja a választ |
| `Ctrl+C` a `Te>` promptnál, vagy `/kilep` | kilépés |
| `/uj` | előzmények törlése |
| `/info` | modell és az utolsó válasz adatai |

A terminálos felület és a Telegram bot egyszerre is futhat, de ugyanazt az Ollamát használják, így egymást lassítják.

---

## 7. Automatikus indulás (systemd szolgáltatás)

Az alábbi példában a felhasználónév `ha1mp` – ha nálad más, a három helyen írd át.

```bash
sudo nano /etc/systemd/system/llm-bot.service
```

```ini
[Unit]
Description=Lokális LLM Telegram bot
After=network-online.target ollama.service
Wants=network-online.target ollama.service

[Service]
User=ha1mp
WorkingDirectory=/home/ha1mp/local_llm
ExecStart=/home/ha1mp/local_llm/.venv/bin/python tlgrm_bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Ha a botot előtte kézzel indítottad, állítsd le (`Ctrl+C`), mert két példány nem futhat egyszerre ugyanazzal a tokennel (`Conflict: terminated by other getUpdates request` hiba).

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now llm-bot
systemctl status llm-bot          # active (running)
journalctl -u llm-bot -f          # élő napló, kilépés: Ctrl+C
```

Indítsd újra a Pi-t (`sudo reboot`), és ellenőrizd, hogy a bot magától válaszol.

Gyakori műveletek:

| Mit | Parancs |
|---|---|
| bot újraindítása (pl. `.env` módosítás vagy `git pull` után) | `sudo systemctl restart llm-bot` |
| bot napló | `journalctl -u llm-bot -n 100` |
| Ollama napló | `journalctl -u ollama -n 100` |
| betöltött modell, memóriahasználat | `ollama ps`, `free -h` |
| modellcsere | `ollama pull <modell>`, majd `OLLAMA_MODEL` a `.env`-ben, és bot újraindítás |

---

## 8. Hibaelhárítás

| Tünet | Ok / megoldás |
|---|---|
| A bot nem válaszol semmit | `journalctl -u llm-bot -n 50` – rossz token esetén `Unauthorized` hiba; ellenőrizd a `.env`-et |
| „Nincs jogosultságod” a saját fiókodra | az azonosító hiányzik vagy elírva az `ALLOWED_USER_IDS`-ben; módosítás után újraindítás kell |
| „Hiba a nyelvi modell elérésekor” | `systemctl status ollama`; fut-e, és le van-e töltve a modell (`ollama list`) |
| Nagyon lassú (< 2 token/s) | `vcgencmd get_throttled` ≠ `0x0` → hűtés vagy táp gond; vagy a gondolkodás nincs kikapcsolva; próbáld a `qwen3:1.7b`-t |
| Minden kérdés előtt 10–30 s szünet | a modell kikerült a memóriából: ellenőrizd az `OLLAMA_KEEP_ALIVE=-1` beállítást (`systemctl show ollama | grep Environment`) |
| Elfogy a memória / a Pi lefagy | `free -h`; csökkentsd az `OLLAMA_CONTEXT_LENGTH`-ot 4096-ra, vagy használj kisebb modellt |
| Egy rövid kérdésre is percekig tart, a válaszban angol „gondolkodás” és `</think>` látszik | gondolkodó modellváltozat fut (pl. sima `qwen3:4b`) → töltsd le az `-instruct` változatot, és állítsd be az `OLLAMA_MODEL`-ben |
| Hosszú beszélgetés után lassul | a sok előzmény növeli a feldolgozandó szöveget: `/uj` parancs, vagy kisebb `HISTORY_MESSAGES` |
| A modell elkezdett egy nagyon hosszú vagy ismétlődő választ | `/stop` (terminálban `Ctrl+C`) – a Pi azonnal felszabadul |
| „a válasz a … tokenes hosszkorlát miatt megszakadt” | kérj rövidebb választ, vagy növeld a `MAX_TOKENS` értékét; ha közben „gondolkodás” is volt, lásd a `THINK` beállítást |
| `Conflict: terminated by other getUpdates request` | két példány fut ugyanazzal a tokennel (pl. kézzel indított és systemd-s) – az egyiket állítsd le |
| Induláskor „bemelegítés sikertelen” a naplóban | az Ollama még nem indult el (a bot ettől még működik, csak az első kérdés lassabb), vagy `nincs letöltve` esetén rossz az `OLLAMA_MODEL` név |
| Dátumot / időjárást kitalál ahelyett, hogy lekérdezné | a `/info`-ban nézd meg, volt-e eszközhívás; ellenőrizd, hogy `TOOLS_ENABLED` nem `false`; fogalmazz egyértelműbben; instruct modell kell (a gondolkodó és a régebbi kis modellek gyengébbek az eszközhívásban) |
| „időjárás lekérdezése…” után hiba (`ConnectError`, `ReadTimeout`) | nincs internet a Pi-n, vagy az Open-Meteo nem elérhető: `curl -s "https://api.open-meteo.com/v1/forecast?latitude=47.5&longitude=19.04&current=temperature_2m"` |
| A `/info` eszközei között nincs `get_latest` / `get_range` | üres az `INFLUX_TOKEN` a `.env`-ben, vagy hibás a registry: `.venv/bin/python registry_loader.py` megmondja, melyik fájl melyik sora |
| Szenzor-lekérdezésnél `ConnectError` / `ReadTimeout` | nem fut az InfluxDB: `systemctl status influxdb`, `journalctl -u influxdb -n 30`; `curl -s http://127.0.0.1:8086/health`; az `INFLUX_URL` a `.env`-ben `http://127.0.0.1:8086` legyen |
| Szenzor-lekérdezésnél `401 Unauthorized` | rossz vagy törölt `INFLUX_TOKEN` – futtasd újra az `influx_setup.py`-t (10.3) |
| A Pi CPU-hőmérséklete „offline”, régi értékkel | a Telegraf nem ír: `systemctl status telegraf`, `journalctl -u telegraf -n 30`; `401` a naplóban → rossz `INFLUX_WRITE_TOKEN` az `/etc/default/telegraf`-ban |
| A `telegraf --test` semmit nem ír ki | az érzékelő neve nem `cpu_thermal…`: `printf '[[inputs.temp]]
' > /tmp/t.conf && telegraf --config /tmp/t.conf --test` kilistázza a neveket; a helyeset írd a `telegraf.conf` `tagpass` sorába |
| Minden kérdésre azonnal hiba, a naplóban `exceeds the available context size` | kicsi a kontextus: `OLLAMA_CONTEXT_LENGTH=8192` (3. pont) vagy `NUM_CTX=8192` a `.env`-ben |
| A modell kapcsolás helyett visszakérdez / nem jelenik meg a jóváhagyó gomb | `/info`: volt-e `device_control` hívás; ha nincs a `/info` eszközei között, üres vagy hibás a `registry/actuators.yaml` (`registry_loader.py`); gyenge modellnél a `/kapcsol` parancs modell nélkül is működik |
| Vezérlésnél „Nem sikerült” / „nem igazolható” | az eszköz nem érhető el (HTTP-cím, MQTT-topic), vagy a `state_sensor` nem változott `verify_delay` alatt – `audit` tábla (13. pont), `journalctl -u llm-bot` |
| MQTT: `Not authorized` / `Connection refused: not authorised` | rossz felhasználó / jelszó, vagy az ACL nem engedi a topicot: `/etc/mosquitto/acl`, utána `sudo systemctl reload mosquitto`; `journalctl -u mosquitto -n 30` |
| Az MQTT-s szenzor adata nem jelenik meg | `mosquitto_sub -u telegraf -P '<jelszó>' -t '#' -v` – jön-e üzenet, `<forrás>/<hely>/<szenzor>` alakú-e a topic; `journalctl -u telegraf -n 30` |
| A REST API `401` | rossz `X-API-Key`, vagy a kulcs környezeti változója (`key_env`) nincs a `.env`-ben |
| A hangüzenetre „Nem sikerült a hangüzenet feldolgozása” | `ffmpeg -version`; a `WHISPER_CMD` kézzel futtatva egy WAV-fájlra működik-e |
| `ModuleNotFoundError` induláskor | nem a virtuális környezet Pythonja fut: `source .venv/bin/activate`, majd `pip install -r requirements.txt` |

---

## 9. Biztonsági megjegyzések

- A token és a felhasználói lista csak a `.env`-ben van, `chmod 600` joggal. Ha a token kiszivárogna: BotFather → `/revoke`, majd új token a `.env`-be.
- Az Ollama API csak a Pi-n belülről érhető el (`127.0.0.1`). Ne állítsd `OLLAMA_HOST=0.0.0.0`-ra, mert akkor a hálózatról bárki használhatná.
- Az InfluxDB tokenjei (10. pont) szűk jogúak: a bot csak olvasni, a Telegraf csak a nyers bucketbe írni tud. Az admin token nincs a Pi-n. Az InfluxDB csak a `127.0.0.1` címen figyel, a hálózatról nem érhető el (a webes felület ssh-alagúton, 10.5).
- A modell által adott szöveg (pl. szenzornév, időpont) sosem kerül közvetlenül az InfluxDB-lekérdezésbe: a lekérdezés minden része a registryből jön.
- Vezérlés (13. pont): a modell csak a `registry/actuators.yaml`-ben felsorolt eszközöket és műveleteket kérheti; az értéktartományt, a jogosultságot, a gyakoriságot a kód ellenőrzi, emberi csatornán gombos jóváhagyás kell, és minden lépés naplózva van. A HTTP-címek és MQTT-topicok a registryből jönnek, a modelltől csak a paraméter értéke (ellenőrizve).
- A Mosquitto csak jelszóval érhető el, és minden felhasználó csak a saját topicjait látja (ACL). A REST API alapból csak a Pi-n belülről érhető el (`API_HOST=127.0.0.1`); ha a hálózatra nyitod, a kulcsok legyenek hosszúak (`openssl rand -hex 32`), és a routeren ne továbbítsd a portot.
- A Telegram-üzenetek a Telegram szerverein mennek át (a botokkal folytatott beszélgetés nem végponttól végpontig titkosított). A modell maga lokálisan fut, de a kérdések és válaszok szövege áthalad a Telegramon.

---

## 10. Szenzoradatok: InfluxDB és Telegraf

A bot a szenzoradatokat egy InfluxDB 2.x adatbázisból olvassa, amely **szintén a Pi-n** fut, és csak a Pi-n belülről érhető el (`127.0.0.1:8086`). Az első szenzor maga a Pi: a CPU-hőmérsékletét a **Telegraf** írja az adatbázisba 30 másodpercenként. A séma (bucketek, measurementek, tagek) a [TERV.md](TERV.md) 9.1 pontjában van.

```
Telegraf ──írás (írási token)──▶ InfluxDB ◀──olvasás (olvasási token)── bot      (mind a Pi-n)
```

Három token van, mindegyiknek csak a feladatához szükséges joga:

| Token | Jog | Hol van |
|---|---|---|
| admin | minden | sehol a Pi-n – jelszókezelőben; csak az előkészítéshez (10.3) és karbantartáshoz kell |
| `telegraf (csak írás, szenzorok)` | írás a `szenzorok` bucketbe | `/etc/default/telegraf` |
| `local_llm bot (csak olvasás)` | olvasás a két bucketből | a bot `.env` fájljában (`INFLUX_TOKEN`) |

Így ha a bot (vagy a modell) bármit rosszul csinálna, akkor sem tud adatot írni vagy törölni.

**Erőforrás:** az InfluxDB ennyi adattal kb. 200–400 MB memóriát használ, a lemezen évente néhány száz MB-ot szenzoronként (a nyers adat 365 nap után törlődik). Az írások miatt NVMe SSD-n legyen (2. pont), ne SD-kártyán.

### 10.1 Telepítés: InfluxDB és Telegraf

Mindkettő az InfluxData csomagtárából jön. A tároló és az aláíró kulcs hozzáadása pontosan a hivatalos leírás szerint: <https://docs.influxdata.com/telegraf/v1/install/> (*Debian / Ubuntu* fül; ugyanez a tároló az InfluxDB-é is). Utána:

```bash
sudo apt update
sudo apt install -y influxdb2 telegraf
```

Az InfluxDB csak a Pi-n belülről legyen elérhető, és ne küldjön használati statisztikát az InfluxDatának:

```bash
echo 'http-bind-address = "127.0.0.1:8086"' | sudo tee -a /etc/influxdb/config.toml
echo 'reporting-disabled = true' | sudo tee -a /etc/influxdb/config.toml
sudo systemctl enable influxdb
sudo systemctl restart influxdb
curl -s http://127.0.0.1:8086/health        # → "status": "pass"
```

Az adat a `/var/lib/influxdb` mappába kerül.

### 10.2 Első beállítás: admin felhasználó, szervezet, bucket

Egyszer kell, a még üres adatbázison. A jelszót a `read` kérdezi be, így nem kerül a parancselőzmények közé (ne legyen benne `"` és `\`); az admin tokent az `openssl` generálja:

```bash
read -rsp "InfluxDB admin jelszó (min. 8 karakter): " PW; echo
ADMIN=$(openssl rand -hex 32)
curl -s http://127.0.0.1:8086/api/v2/setup -H 'Content-Type: application/json' \
  -d "{\"username\":\"admin\",\"password\":\"$PW\",\"org\":\"otthon\",\"bucket\":\"szenzorok\",\"retentionPeriodSeconds\":31536000,\"token\":\"$ADMIN\"}" \
  | grep -q '"auth"' && echo "kész" || echo "HIBA – már be van állítva?"
echo "admin token: $ADMIN"
```

A jelszót és az admin tokent **mentsd el jelszókezelőbe**: a Pi-n nem tároljuk őket. A terminált még ne zárd be, a következő lépés is az `$ADMIN` változót használja.

### 10.3 Előkészítés: óránkénti összesítés és tokenek

```bash
cd ~/local_llm
INFLUX_ADMIN_TOKEN=$ADMIN .venv/bin/python influx_setup.py
unset PW ADMIN
```

Kimenet:

```
InfluxDB: http://127.0.0.1:8086, szervezet: otthon
  bucket megvan: szenzorok
  bucket létrehozva: szenzorok_1h
  task létrehozva: szenzorok_1h
  token létrehozva: local_llm bot (csak olvasás)
  token létrehozva: telegraf (csak írás, szenzorok)

A bot .env fájljába (a Pi-n):
INFLUX_TOKEN=...

A Telegraf beállításai közé (/etc/default/telegraf):
INFLUX_WRITE_TOKEN=...
```

A bot `.env` fájljába (`nano ~/local_llm/.env`) ez kerüljön (az `INFLUX_ADMIN_TOKEN` maradjon üres):

```
INFLUX_URL=http://127.0.0.1:8086
INFLUX_ORG=otthon
INFLUX_TOKEN=<a kiírt olvasási token>
```

Az `INFLUX_WRITE_TOKEN=...` sort a következő lépéshez jegyezd fel. A szkript később is futtatható (pl. ha egy token elveszett): ami már megvan, azt nem hozza létre újra; az admin tokent ilyenkor a jelszókezelőből add meg (` INFLUX_ADMIN_TOKEN=... .venv/bin/python influx_setup.py` – a sor eleji szóköz miatt nem kerül az előzmények közé).

Amit létrehoz:
- `szenzorok_1h` bucket – óránkénti átlag / minimum / maximum, korlátlan ideig (a hosszabb időszakra vonatkozó kérdések innen olvasnak, hogy ne kelljen milliós pontszámot feldolgozni);
- `szenzorok_1h` task – óránként, 5 perccel az óra után számolja az előző órát;
- a két token (lásd fent).

### 10.4 Telegraf

A beállítás a repóban van ([deploy/telegraf/telegraf.conf](deploy/telegraf/telegraf.conf)); a csomag hosszú mintakonfigja helyére kerül:

```bash
sudo mv /etc/telegraf/telegraf.conf /etc/telegraf/telegraf.conf.eredeti
sudo cp ~/local_llm/deploy/telegraf/telegraf.conf /etc/telegraf/telegraf.conf
echo 'INFLUX_WRITE_TOKEN=<a kiírt írási token>' | sudo tee /etc/default/telegraf
sudo chmod 600 /etc/default/telegraf
telegraf --config /etc/telegraf/telegraf.conf --test 2>/dev/null
```

A próba egyetlen sort írjon ki (az adatbázisba ilyenkor még nem ír):

```
> device,room=haz,sensor_id=raspberrypi cpu_temperature=52.1 1796740832000000000
```

Ha rendben van, indítás:

```bash
sudo systemctl enable telegraf
sudo systemctl restart telegraf
journalctl -u telegraf -n 20          # ne legyen benne E! (hiba) sor
```

A Telegraf és az InfluxDB a Pi indulásakor magától elindul. Ha az InfluxDB épp nem fut (pl. frissítés közben), a Telegraf a pontokat memóriában gyűjti (kb. 7 napnyit), és utólag beírja.

### 10.5 Ellenőrzés és a bot újraindítása

A registry ellenőrzése, majd egy lekérdezés a bot saját eszközével, LLM nélkül (fél perccel a Telegraf indítása után):

```bash
cd ~/local_llm
.venv/bin/python registry_loader.py
.venv/bin/python -c "
import asyncio, llm_chat, tools
async def main():
    print(await tools.call('get_latest', {'sensors': 'haz.pi_cpu_homerseklet'}))
    await tools.aclose()
asyncio.run(main())"
```

Az eredményben `"status": "online"` és egy friss `"time"` legyen. Ezután:

```bash
sudo systemctl restart llm-bot
```

A `/info` parancs „eszközök” sorában megjelenik a `get_latest` és a `get_range`, és már kérdezhetsz: „Milyen meleg most a Pi?”, „Mennyi volt tegnap a Pi legmagasabb hőmérséklete, és mikor?”, „Hogyan alakult a Pi hőmérséklete az elmúlt héten?”.

**Webes felület** (adatböngésző, grafikonok): mivel csak a Pi-n belülről érhető el, a saját gépedről ssh-alagúttal nyisd meg:

```powershell
ssh -L 18086:127.0.0.1:8086 <felhasznalo>@raspberrypi.local
```

Amíg ez a kapcsolat él, a böngészőben: `http://localhost:18086` (felhasználó: `admin`, a jelszó a jelszókezelőből).

Új szenzor hozzáadásakor a `registry/sensors.yaml`-t kell bővíteni (a bot magától újratölti, nem kell újraindítani), az adatot pedig a Telegraf írja be a 9.1 pont szerinti measurementtel és tagekkel.

---

## 11. MQTT: Mosquitto és a Zigbee / ESP32 szenzorok

A Zigbee-eszközök (Zigbee2MQTT-n keresztül) és a saját ESP32-k MQTT-n küldik a méréseiket. A **Mosquitto** bróker a Pi-n fut; a Telegraf innen olvassa a méréseket és írja az InfluxDB-be, a bot pedig ezen keresztül vezérel (13. pont) és fogadja a gépi kérdéseket (15. pont).

```
Zigbee2MQTT, ESP32 ──▶ Mosquitto ──▶ Telegraf ──▶ InfluxDB ◀── bot
                          ▲                                   │
                          └──── vezérlés, gépi válaszok ──────┘
```

### 11.1 Telepítés és felhasználók

```bash
sudo apt install -y mosquitto mosquitto-clients
sudo cp ~/local_llm/deploy/mosquitto/local_llm.conf /etc/mosquitto/conf.d/
sudo cp ~/local_llm/deploy/mosquitto/acl /etc/mosquitto/acl
# felhasználók – mindegyiknél jelszót kér; az elsőnél -c hozza létre a fájlt
sudo mosquitto_passwd -c /etc/mosquitto/passwd local_llm
sudo mosquitto_passwd /etc/mosquitto/passwd telegraf
sudo mosquitto_passwd /etc/mosquitto/passwd zigbee2mqtt
sudo mosquitto_passwd /etc/mosquitto/passwd esp_szenzor
sudo chown root:mosquitto /etc/mosquitto/passwd /etc/mosquitto/acl
sudo chmod 640 /etc/mosquitto/passwd /etc/mosquitto/acl
sudo systemctl enable mosquitto
sudo systemctl restart mosquitto
journalctl -u mosquitto -n 20
```

Minden felhasználó csak az ACL-ben ([deploy/mosquitto/acl](deploy/mosquitto/acl)) neki engedett topicokat éri el: a szenzorok csak mérést küldhetnek, a Telegraf csak olvas, a bot csak a vezérlő (`.../set`) és a gépi válasz topicokra írhat. Új MQTT-s vezérelhető eszköznél az ACL-t is bővíteni kell, utána `sudo systemctl reload mosquitto`.

A bot `.env`-jébe (5. pont):

```
MQTT_URL=mqtt://127.0.0.1:1883
MQTT_USER=local_llm
MQTT_PASSWORD=<a local_llm jelszava>
```

és a `registry/sources.yaml` végén töröld a `# ` jeleket az `mqtt_haz` forrás elől.

### 11.2 Telegraf MQTT-bemenet

```bash
sudo cp ~/local_llm/deploy/telegraf/telegraf.d/mqtt.conf /etc/telegraf/telegraf.d/
echo 'MQTT_TELEGRAF_PASSWORD=<a telegraf MQTT-jelszava>' | sudo tee -a /etc/default/telegraf
sudo systemctl restart telegraf
journalctl -u telegraf -n 20
```

A topic formája `zigbee2mqtt/<hely>/<szenzor_id>` vagy `otthon/<hely>/<szenzor_id>`, a tartalma JSON. A Telegraf a topicból veszi a `room` és a `sensor_id` taget, a mezőket pedig a TERV 9.1 szerinti measurementekre osztja (`environment`: hőmérséklet, pára, CO2…; `energy`: teljesítmény, fogyasztás; `state`: ablak, mozgás, relé; `device`: elem, jelerősség).

- **Zigbee2MQTT:** az eszköz `friendly_name`-je legyen `<hely>/<szenzor_id>` alakú, pl. `nappali/nappali_th`; a Zigbee2MQTT az `mqtt` beállításainál a `zigbee2mqtt` felhasználóval csatlakozzon.
- **ESP32 / ESPHome:** `otthon/<hely>/<szenzor_id>` topicra küldjön JSON-t, pl. `{"temperature": 21.4, "humidity": 48}`, az `esp_szenzor` felhasználóval.

Próba a Pi-n (fél perc múlva az InfluxDB-ben is megjelenik):

```bash
mosquitto_pub -u esp_szenzor -P '<jelszó>' -t otthon/nappali/proba -m '{"temperature": 21.5}'
```

Ezután a szenzort fel kell venni a `registry/sensors.yaml`-be (`measurement: environment`, `field: temperature`, `tags: { room: nappali, sensor_id: proba }`), és a bot már kérdezhető róla.

---

## 12. A bot funkciói: parancsok, grafikon, elemzés, riasztások

### 12.1 Parancsok

A gyors parancsok nem használják a nyelvi modellt, azonnal válaszolnak.

| Parancs | Mit csinál |
|---|---|
| `/most [hely]` | a szenzorok aktuális értéke (pl. `/most nappali`) |
| `/grafikon <szenzor> [időszak]` | grafikon képként, pl. `/grafikon nappali.homerseklet 24h`, `/grafikon kint.homerseklet,nappali.homerseklet 7d` |
| `/szenzorok` | a szenzorok listája helyenként |
| `/allapot` | melyik szenzor elérhető, mikor jött az utolsó adat |
| `/napi [nap]` | az éjszakai elemzés összesítője (alapból a tegnapi), pl. `/napi 2026-12-08` |
| `/eszkozok` | vezérelhető eszközök és futó időzítők |
| `/kapcsol <eszköz> <művelet> [érték]` | vezérlés a modell nélkül, pl. `/kapcsol bojler ki`, `/kapcsol termosztát set_temperature 21` – ugyanúgy gombbal kell jóváhagyni |
| `/reload` | (admin) a registry újratöltése és ellenőrzése |
| `/stop_all` | (admin) vészleállító: minden időzített művelet azonnali visszaállítása (pl. locsoló zárása) |
| `/start`, `/sugo`, `/stop`, `/uj`, `/info` | mint az 5. pontban |

### 12.2 Amit a modelltől kérdezhetsz

A modell a kérdés alapján maga választ eszközt:

| Kérdés például | Eszköz |
|---|---|
| „Mutasd a fürdő páratartalmát az elmúlt 3 napban” | `plot` – grafikon képként |
| „Küldd el CSV-ben a fogyasztást a múlt hétről” | `export_data` – CSV-fájl (Excelben megnyitható, `;` elválasztóval) |
| „Összefügg a kinti hőmérséklet a nappaliéval?” | `correlate` – korreláció késleltetéssel, az ismert összefüggésekkel (`registry/relations.yaml`) összevetve |
| „Melegebb volt ezen a héten, mint a múlt héten?” | `compare_periods` – két időszak átlaga, min/max |
| „Volt valami szokatlan a héten?” | `detect_anomalies` – kiugró értékek, hirtelen ugrások, adatkimaradások |
| „Milyen szenzorok vannak a hálóban?” | `find_sensors` |

Sok szenzornál a bot a kérdés szavai alapján előszűri a szenzorlistát (legfeljebb 15 szenzor jut a modell elé), így a kis modell sem téved el.

### 12.3 Riasztások és éjszakai elemzés

- **Riasztás** (`ALERTS_ENABLED=true`, `ALERT_INTERVAL=300`): a bot 5 percenként megnézi azokat a szenzorokat, amelyeknek a `sensors.yaml`-ben küszöbe (`thresholds: warn_above / warn_below`) vagy várható adatgyakorisága (`availability: expected_interval`) van. Ha az érték a küszöbön kívül esik, vagy a szenzor az `expected_interval` háromszorosáig nem küld adatot, az adminok Telegram-üzenetet kapnak – egyszer a kezdetekor és egyszer a megszűnésekor. Ezt a kód figyeli, nem a modell.
- **Éjszakai elemzés** (`NIGHTLY_AT=03:15`): az előző nap szenzoronkénti átlaga, minimuma, maximuma, az anomáliák és a lehetséges új összefüggések az adatbázisba kerülnek (`data/local_llm.db`). Megnézni a `/napi` paranccsal lehet; `NIGHTLY_REPORT=true` esetén az adminok reggel üzenetben is megkapják. Kézzel: `.venv/bin/python analytics.py 2026-12-09`.

---

## 13. Vezérlés: kapcsolható eszközök

A vezérelhető eszközöket a `registry/actuators.yaml` írja le; a fájl elején minden mező magyarázata és két példa (Shelly-relé HTTP-n, Zigbee-termosztát MQTT-n) van. Üresen hagyva nincs vezérlés, és a modell nem is kapja meg a `device_control` eszközt.

Egy kapcsolás menete:

1. „Kapcsold ki a bojlert” → a modell meghívja a `device_control`-t;
2. a bot ellenőrzi: létezik-e az eszköz és a művelet, tartományon belül van-e az érték (pl. 16–24 °C, 0,5-ös lépésben – a tartományon kívüli értéket **elutasítja, nem kerekíti**), van-e jogod hozzá (`roles`), nem lépted-e túl a `rate_limit`-et, nincs-e csendes időszak (`quiet_hours`);
3. **Jóváhagy / Mégse** gomb jelenik meg; 60 másodpercig érvényes, és csak a kérő nyomhatja meg;
4. jóváhagyás után a bot végrehajtja (HTTP-kérés vagy MQTT-üzenet), majd `verify_delay` múlva a `state_sensor`-ral ellenőrzi, hogy tényleg megtörtént-e;
5. ha a műveletnek `max_duration`-je van (pl. locsoló: 30 perc), a bot időzítőt állít, és lejáratkor magától visszaállítja (`revert`) – újraindulás után is, mert az időzítők az adatbázisban vannak. `/stop_all` mindet azonnal visszaállítja.

Minden kérés, jóváhagyás, elutasítás és végrehajtás naplózva van (`data/local_llm.db`, `audit` tábla):

```bash
sqlite3 ~/local_llm/data/local_llm.db "SELECT datetime(ts,'unixepoch','localtime'), status, actuator, action, params, coalesce(user_name, client_id), detail FROM audit ORDER BY ts DESC LIMIT 20"
```

(Az `sqlite3` parancs: `sudo apt install sqlite3`.)

Szerepek: a `registry/tools.yaml` `users` részében adható meg, ki admin és ki sima felhasználó; ha üres, az `ALLOWED_USER_IDS` mindenkije admin.

---

## 14. REST API (Python-szkriptekhez)

A gépek a modell nélkül, közvetlenül is lekérdezhetik a szenzoreszközöket, és ha kell, a modellt is kérdezhetik. A kliensek a `registry/tools.yaml` `api_clients` részében vannak felsorolva, mindegyik csak az `allow_tools`-ban megadott eszközöket hívhatja.

1. Kulcs generálása és felvétele: `openssl rand -hex 32` → a bot `.env`-jébe `API_KEY_SCRIPTS=<kulcs>`, a `tools.yaml`-be a kliens `key_env: API_KEY_SCRIPTS` sorral (példa a fájlban).
2. A `.env`-ben `API_ENABLED=true`; `API_HOST=127.0.0.1` esetén csak a Pi-ről érhető el, a helyi hálózatról `API_HOST=0.0.0.0` kell. Újraindítás: `sudo systemctl restart llm-bot`.

```bash
KEY=<kulcs>
curl -s http://127.0.0.1:8080/v1/health
# strukturált lekérdezés (modell nélkül, gyors)
curl -s -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"tool": "get_latest", "args": {"sensors": ["haz.pi_cpu_homerseklet"]}}' http://127.0.0.1:8080/v1/query
# CSV / grafikon fájlként
curl -s -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -o pi.csv \
  -d '{"tool": "get_range", "args": {"sensors": ["haz.pi_cpu_homerseklet"], "start": "-7d"}, "format": "csv"}' http://127.0.0.1:8080/v1/query
curl -s -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -o pi.png \
  -d '{"tool": "plot", "args": {"sensors": ["haz.pi_cpu_homerseklet"], "start": "-24h"}, "format": "png"}' http://127.0.0.1:8080/v1/query
# kérdés a modellnek (lassú: a Pi-n 10–60 s)
curl -s -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "Milyen meleg volt tegnap a Pi?"}' http://127.0.0.1:8080/v1/ask
```

A gépi kérésre a bot nem kér gombos jóváhagyást: vezérelni csak az a kliens tud, amelyik az eszköz `machine_clients` listájában szerepel, vagy ha az eszköz `confirm: never`. A gépi kérések is naplózva vannak (`requests` tábla).

---

## 15. MQTT gépi csatorna (ESP32-höz)

Kis eszközök (pl. egy ESP32-es kijelző az előszobában) MQTT-n kérdezhetnek: a `llm/req/<kliens>` topicra küldik a kérést, a választ a `llm/resp/<kliens>` topicon kapják. A Mosquitto ACL-je miatt minden kliens csak a saját topicjait éri el.

1. Kliens felvétele a `registry/tools.yaml`-be (`transport: mqtt`, `mqtt_user` = a kliens neve, `format: compact`), és Mosquitto-felhasználó ugyanazzal a névvel: `sudo mosquitto_passwd /etc/mosquitto/passwd esp32_eloszoba`, `sudo systemctl reload mosquitto`.
2. A `.env`-ben `MQTT_GATEWAY_ENABLED=true`, majd `sudo systemctl restart llm-bot`.

```bash
# válasz figyelése (egy másik terminálban)
mosquitto_sub -u esp32_eloszoba -P '<jelszó>' -t llm/resp/esp32_eloszoba
# kérés
mosquitto_pub -u esp32_eloszoba -P '<jelszó>' -t llm/req/esp32_eloszoba \
  -m '{"id": "a1", "tool": "get_latest", "args": {"sensor": "haz.pi_cpu_homerseklet"}}'
```

A `compact` válasz rövid (legfeljebb 1 KB), mikrovezérlőn is könnyen feldolgozható: `{"id":"a1","ok":1,"v":52.1,"u":"°C","t":1796740832}`. Modellnek szóló kérdés is küldhető (`{"id": "a2", "question": "…"}`): erre előbb azonnal `{"id":"a2","status":"pending"}` jön, a válasz később.

---

## 16. Hangüzenetek (whisper.cpp)

A Telegram-hangüzenetet (legfeljebb 1 perc) a Pi helyben alakítja szöveggé: előbb visszaírja, mit értett (🎤 „…”), majd ugyanúgy válaszol, mint a beírt kérdésre.

```bash
sudo apt install -y ffmpeg cmake build-essential
cd ~
git clone https://github.com/ggml-org/whisper.cpp.git
cd whisper.cpp
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j4
sh ./models/download-ggml-model.sh base
./build/bin/whisper-cli -m models/ggml-base.bin -l hu -f samples/jfk.wav     # próba
```

A `.env`-be:

```
WHISPER_CMD=/home/<felhasznalo>/whisper.cpp/build/bin/whisper-cli -m /home/<felhasznalo>/whisper.cpp/models/ggml-base.bin -l hu -nt -np -f {file}
```

A `base` modell (~150 MB) gyors és kevés memóriát használ; a `small` pontosabb magyarul, de többszörösen lassabb, és több memória kell hozzá az LLM mellett.

---

## 17. Modellek összehasonlítása (eval)

Új modell vagy prompt-módosítás előtt érdemes lefuttatni a kérdéssort ([tests/eval_questions.yaml](tests/eval_questions.yaml)): 26 kérdés a teszt-registry szenzoraival, és megnézi, hogy a modell a helyes eszközt hívja-e a helyes paraméterekkel, és hogy a tiltott vezérlést (tartományon kívüli érték, ismeretlen eszköz) elutasítja-e. Az eszközök nem futnak le, így InfluxDB nem kell hozzá, csak Ollama.

```bash
.venv/bin/python eval.py
```

A modellek listája a kérdésfájl elején van; az eredmény a `benchmark_results/eval_<dátum>.md` fájlba kerül. Egy PC-s mérés (2026-12-10):

| Modell | Helyes eszköz | Teljesen helyes (eszköz + paraméter) |
|---|---|---|
| qwen3:4b-instruct | 88% | 88% |
| ministral-3:3b | 88% | 77% |
| gemma4:e2b | 27% | 27% |

---

## 18. Következő lépések

A [TERV.md](TERV.md) összes fázisa megvalósult. Ami még hátravan, az a valódi eszközökön múlik:
1. a Zigbee2MQTT és az első Zigbee / ESP32 szenzorok bekötése (11. pont), és felvételük a `registry/sensors.yaml`-be;
2. a valódi vezérelhető eszközök felvétele (`registry/actuators.yaml`, 13. pont), először `confirm: always`-szel;
3. az eval időnkénti lefuttatása a valódi registryvel is, és új modellek kipróbálása.
