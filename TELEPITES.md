# Telepítési útmutató – lokális LLM + Telegram bot Raspberry Pi 5-ön

Ez az útmutató a terv ([TERV.md](TERV.md)) első lépését írja le: egy Raspberry Pi 5-ön futó lokális nyelvi modellt, amellyel Telegramon lehet beszélgetni. Szenzor-lekérdezés és vezérlés **még nincs** benne, azok erre épülnek rá később.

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
     uj - Új beszélgetés (előzmények törlése)
     info - Modell és rendszer adatai
     ```

A saját Telegram felhasználói azonosítódat (szám) nem kell külön kideríteni: a bot első indításakor írj neki, és mivel még nem vagy engedélyezve, visszaírja az azonosítódat (lásd 6. lépés).

---

## 5. A bot telepítése a Pi-re

### Könyvtár és Python környezet

```bash
sudo apt install -y python3-venv
mkdir -p ~/local_llm/bot && cd ~/local_llm/bot
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install "aiogram>=3.7,<4" httpx python-dotenv
```

### Beállítások: `.env`

```bash
nano ~/local_llm/bot/.env
```

```ini
TELEGRAM_TOKEN=ide_jon_a_botfather_tokenje
# vesszővel elválasztott Telegram felhasználói azonosítók; elsőre maradhat üresen
ALLOWED_USER_IDS=
OLLAMA_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen3:4b-instruct
# a válasz maximális hossza tokenben (végtelen generálás ellen); ~4 token/s mellett 512 ≈ 2 perc
MAX_TOKENS=512
# hány korábbi üzenetet kapjon meg a modell (kérdés+válasz párokban számolva ennek a fele)
HISTORY_MESSAGES=10
```

```bash
chmod 600 ~/local_llm/bot/.env     # csak te olvashatod
```

Az alkalmazás a `.env` fájlt a `llm_chat.py` mellől tölti be, ezért a bot
indítási könyvtára nem számít. A fájl beállításai az azonos nevű, korábban
átadott környezeti változókat is felülírják.

### A bot kódja: `bot.py`

```bash
nano ~/local_llm/bot/bot.py
```

```python
"""Egyszerű Telegram bot, ami a lokális Ollama modellel beszélget.

Később ide kerül a tool-hívás (szenzorok, vezérlés) – lásd TERV.md.
"""
import asyncio
import logging
import os
import time
from collections import defaultdict, deque

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b-instruct")
HISTORY = int(os.getenv("HISTORY_MESSAGES", "10"))
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "512"))

SYSTEM_PROMPT = (
    "Te egy otthoni asszisztens vagy, ami egy Raspberry Pi-n fut. "
    "Mindig magyarul válaszolj, röviden és lényegre törően. "
    "Ha nem tudsz valamit, mondd meg őszintén, ne találj ki adatot."
)

TELEGRAM_MAX = 4000  # a Telegram limit 4096 karakter, hagyunk tartalékot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

bot = Bot(TOKEN)
dp = Dispatcher()
http = httpx.AsyncClient(timeout=httpx.Timeout(300.0))
history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY))
llm_lock = asyncio.Lock()  # a Pi egyszerre egy kérést bír jól


def allowed(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in ALLOWED


def split_text(text: str, size: int = TELEGRAM_MAX) -> list[str]:
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


async def ask_llm(chat_id: int, user_text: str) -> str:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages += list(history[chat_id])
    messages.append({"role": "user", "content": user_text})

    payload = {
        "model": MODEL,
        "messages": messages,
        "stream": False,
        "options": {"num_predict": MAX_TOKENS},  # végtelen generálás ellen
    }
    start = time.monotonic()
    async with llm_lock:
        r = await http.post(f"{OLLAMA_URL}/api/chat", json=payload)
    r.raise_for_status()
    answer = r.json()["message"]["content"]
    # biztonsági tartalék, ha mégis gondolkodó modell futna:
    # a gondolkodás néha nyitó <think> nélkül, csak záró </think>-kel jön
    if "</think>" in answer:
        answer = answer.split("</think>")[-1]
    answer = answer.replace("<think>", "").strip()
    if r.json().get("done_reason") == "length":
        answer += "\n\n(a válasz a hosszkorlát miatt megszakadt)"

    history[chat_id].append({"role": "user", "content": user_text})
    history[chat_id].append({"role": "assistant", "content": answer})
    log.info("válasz %.1f s alatt, %d karakter", time.monotonic() - start, len(answer))
    return answer or "(üres válasz)"


# --- nem engedélyezett felhasználók ---------------------------------------
@dp.message(~F.from_user.id.in_(ALLOWED))
async def not_allowed(message: Message):
    uid = message.from_user.id if message.from_user else "?"
    log.warning("elutasítva: %s (%s)", uid, message.from_user and message.from_user.full_name)
    await message.answer(
        f"Nincs jogosultságod ehhez a bothoz.\nA Telegram azonosítód: {uid}"
    )


# --- parancsok --------------------------------------------------------------
@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Szia! Lokális nyelvi modell vagyok a Raspberry Pi-n.\n"
        "Írj bármit, és válaszolok (ez eltarthat fél percig is).\n"
        "/uj – új beszélgetés\n/info – rendszeradatok"
    )


@dp.message(Command("uj"))
async def cmd_new(message: Message):
    history[message.chat.id].clear()
    await message.answer("Előzmények törölve, kezdhetünk tiszta lappal.")


@dp.message(Command("info"))
async def cmd_info(message: Message):
    try:
        ps = (await http.get(f"{OLLAMA_URL}/api/ps")).json().get("models", [])
        loaded = ", ".join(m["name"] for m in ps) or "nincs betöltve"
    except Exception as e:  # noqa: BLE001
        loaded = f"Ollama nem elérhető ({e})"
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            temp = f"{int(f.read()) / 1000:.1f} °C"
    except OSError:
        temp = "ismeretlen"
    await message.answer(
        f"Modell: {MODEL}\nMemóriában: {loaded}\nCPU hőmérséklet: {temp}\n"
        f"Előzmény: {len(history[message.chat.id])} üzenet"
    )


# --- szöveges üzenetek → LLM -----------------------------------------------
@dp.message(F.text)
async def on_text(message: Message):
    if llm_lock.locked():
        await message.answer("Épp egy másik kérdésen dolgozom, sorra kerülsz…")
    try:
        async with ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            answer = await ask_llm(message.chat.id, message.text)
    except httpx.HTTPError as e:
        log.exception("LLM hiba")
        await message.answer(f"Hiba a nyelvi modell elérésekor: {e}")
        return
    for part in split_text(answer):
        await message.answer(part)


@dp.message()
async def other(message: Message):
    await message.answer("Egyelőre csak szöveges üzenetet értek.")


async def main():
    log.info("indul: modell=%s, engedélyezett felhasználók=%s", MODEL, ALLOWED or "nincs")
    try:
        await dp.start_polling(bot)
    finally:
        await http.aclose()


if __name__ == "__main__":
    asyncio.run(main())
```

Mit csinál:
- **long polling**-gal kérdezi le a Telegramot, így nem kell portot nyitni a routeren, nem kell domain és HTTPS;
- csak az `ALLOWED_USER_IDS`-ben szereplőknek válaszol, mindenki másnak megírja az azonosítóját és naplózza a próbálkozást;
- chatenként megjegyzi az utolsó `HISTORY_MESSAGES` üzenetet (csak memóriában – újraindításkor törlődik);
- válaszadás közben „gépel…” jelzést mutat;
- egyszerre csak egy kérést küld a modellnek, a többi sorban áll;
- a 4096 karakternél hosszabb válaszokat feldarabolja;
- a választ sima szövegként küldi (nem Markdownként), hogy a modell formázási hibái ne okozzanak küldési hibát.

---

## 6. Első indítás és engedélyezés

```bash
cd ~/local_llm/bot
source .venv/bin/activate
python bot.py
```

1. Telegramban keresd meg a botot a felhasználóneve alapján (pl. `@otthon_llm_bot`), és nyomd meg a *Start* gombot.
2. A bot visszaírja: `Nincs jogosultságod… A Telegram azonosítód: 123456789`.
3. Állítsd le a botot (`Ctrl+C`), és írd be az azonosítót a `.env`-be:
   ```ini
   ALLOWED_USER_IDS=123456789
   ```
   (Több felhasználónál vesszővel: `123456789,987654321`.)
4. Indítsd újra: `python bot.py`, majd írj neki egy kérdést. Az első válasz lassabb lehet, ha a modell még nincs betöltve.

### Terminálos használat

A Telegram bot helyett közvetlenül a terminálból is kérdezheted a modellt. Ugyanazt a `.env` beállítást, modellt, előzménykezelést és válaszstreamelést használja:

```bash
cd ~/local_llm/bot
source .venv/bin/activate
python terminal_bot.py
```

Írd be a kérdést, majd nyomj Entert. Parancsok: `/uj` törli az előzményeket, `/info` megmutatja a modell és az utolsó válasz adatait, `/kilep` kilép.

---

## 7. Automatikus indulás (systemd szolgáltatás)

```bash
sudo nano /etc/systemd/system/llm-bot.service
```

```ini
[Unit]
Description=Lokális LLM Telegram bot
After=network-online.target ollama.service
Wants=network-online.target ollama.service

[Service]
User=pi
WorkingDirectory=/home/pi/local_llm/bot
ExecStart=/home/pi/local_llm/bot/.venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

(Ha nem `pi` a felhasználóneved, a három helyen írd át.)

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
| bot újraindítása (pl. `.env` módosítás után) | `sudo systemctl restart llm-bot` |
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

---

## 9. Biztonsági megjegyzések

- A token és a felhasználói lista csak a `.env`-ben van, `chmod 600` joggal. Ha a token kiszivárogna: BotFather → `/revoke`, majd új token a `.env`-be.
- Az Ollama API csak a Pi-n belülről érhető el (`127.0.0.1`). Ne állítsd `OLLAMA_HOST=0.0.0.0`-ra, mert akkor a hálózatról bárki használhatná.
- A Telegram-üzenetek a Telegram szerverein mennek át (a botokkal folytatott beszélgetés nem végponttól végpontig titkosított). A modell maga lokálisan fut, de a kérdések és válaszok szövege áthalad a Telegramon.

---

## 10. Következő lépések

Ez a bot a [TERV.md](TERV.md) szerinti architektúra első darabja. Ezután jön:
1. a registry (`registry/*.yaml`) és az InfluxDB-adapter – szenzor-lekérdezések;
2. a tool-hívó ciklus: a `ask_llm` függvény bővül eszközleírásokkal (`tools`), és a modell által kért függvényeket a bot hajtja végre;
3. a vezérlési réteg megerősítő gombokkal, majd a gépi csatorna (REST, MQTT).
