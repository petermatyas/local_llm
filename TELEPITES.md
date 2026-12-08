# Telepítési útmutató – lokális LLM + Telegram bot Raspberry Pi 5-ön

Ez az útmutató a terv ([TERV.md](TERV.md)) első lépését írja le: egy Raspberry Pi 5-ön futó lokális nyelvi modellt, amellyel Telegramon lehet beszélgetni. A 10. pont az első szenzoradatot (a Pi CPU-hőmérsékletét) is beköti a szintén a Pi-n futó InfluxDB-n keresztül. Vezérlés **még nincs** benne, az erre épül rá később.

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
| `tools.py` | a modell által hívható eszközök (dátum/idő, időjárás) – lásd 5.1 |
| `sensor_tools.py`, `influx_reader.py` | szenzor-lekérdező eszközök és az InfluxDB-olvasó – lásd 10. pont |
| `registry_loader.py`, `registry/*.yaml` | a szenzorok leírása (mi hol mér, milyen mértékegységben) és annak ellenőrzése |
| `influx_setup.py` | az InfluxDB egyszeri előkészítése (10.3) |
| `tlgrm_bot.py` | Telegram-felület |
| `terminal_bot.py` | terminálos felület (próbához, hibakereséshez) |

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
scp -r llm_chat.py tools.py sensor_tools.py influx_reader.py registry_loader.py influx_setup.py tlgrm_bot.py terminal_bot.py registry deploy requirements.txt .env.example <felhasznalo>@raspberrypi.local:~/local_llm/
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
| `ModuleNotFoundError` induláskor | nem a virtuális környezet Pythonja fut: `source .venv/bin/activate`, majd `pip install -r requirements.txt` |

---

## 9. Biztonsági megjegyzések

- A token és a felhasználói lista csak a `.env`-ben van, `chmod 600` joggal. Ha a token kiszivárogna: BotFather → `/revoke`, majd új token a `.env`-be.
- Az Ollama API csak a Pi-n belülről érhető el (`127.0.0.1`). Ne állítsd `OLLAMA_HOST=0.0.0.0`-ra, mert akkor a hálózatról bárki használhatná.
- Az InfluxDB tokenjei (10. pont) szűk jogúak: a bot csak olvasni, a Telegraf csak a nyers bucketbe írni tud. Az admin token nincs a Pi-n. Az InfluxDB csak a `127.0.0.1` címen figyel, a hálózatról nem érhető el (a webes felület ssh-alagúton, 10.5).
- A modell által adott szöveg (pl. szenzornév, időpont) sosem kerül közvetlenül az InfluxDB-lekérdezésbe: a lekérdezés minden része a registryből jön.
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

## 11. Következő lépések

Ez a bot a [TERV.md](TERV.md) szerinti architektúra első darabja. Az eszközhívó ciklus (5.1 pont: dátum, idő, időjárás) és a szenzor-lekérdezés (10. pont) már kész. Ezután jön:
1. további szenzorok: Mosquitto MQTT-bróker és Telegraf MQTT-bemenet a Zigbee / ESP32 eszközökhöz (TERV 9.1);
2. grafikon-készítés (képként küldve a Telegramba);
3. a vezérlési réteg megerősítő gombokkal, majd a gépi csatorna (REST, MQTT).
