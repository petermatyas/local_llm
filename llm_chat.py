"""Shared Ollama chat logic for the Telegram and terminal interfaces."""
import asyncio
import json
import logging
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Protocol

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"), override=True)

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b-instruct")
HISTORY = int(os.getenv("HISTORY_MESSAGES", "10"))
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "512"))
THINK = os.getenv("THINK", "").strip().lower()

SYSTEM_PROMPT = (
    "Te egy otthoni asszisztens vagy, ami egy Raspberry Pi-n fut. "
    "Mindig magyarul válaszolj, röviden és lényegre törően, "
    "legfeljebb néhány mondatban, hacsak a felhasználó nem kér részletes választ. "
    "Ha nem tudsz valamit, mondd meg őszintén, ne találj ki adatot."
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

http = httpx.AsyncClient(
    timeout=httpx.Timeout(connect=10.0, read=300.0, write=10.0, pool=10.0)
)
history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY))
llm_lock = asyncio.Lock()
last_stats = "még nem volt kérdés"


class Streamer(Protocol):
    async def update(self, text: str, final: bool = False) -> None: ...


def clean(text: str) -> str:
    """Gondolkodási blokk eltávolítása, ha mégis gondolkodó modell futna."""
    think_start = text.rfind("<think>")
    think_end = text.rfind("</think>")
    if think_start > think_end:
        text = text[:think_start]
    if "</think>" in text:
        text = text.split("</think>")[-1]
    return text.replace("<think>", "")


async def ask_llm(chat_id: int, user_text: str, streamer: Streamer) -> str:
    global last_stats
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages += list(history[chat_id])
    messages.append({"role": "user", "content": user_text})

    payload = {
        "model": MODEL,
        "messages": messages,
        "stream": True,
        "options": {"num_predict": MAX_TOKENS},
    }
    if THINK in ("true", "false"):
        payload["think"] = THINK == "true"
    show_thinking = THINK == "true"
    start = time.monotonic()
    first_token_at = None
    buf = ""
    thinking_tokens = 0
    final: dict = {}

    async with llm_lock:
        async with http.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as r:
            if r.status_code == 404:
                return (
                    f"A '{MODEL}' modell nincs letöltve az Ollamában.\n"
                    f"A gépen: ollama list  /  ollama pull {MODEL}\n"
                    "vagy javítsd az OLLAMA_MODEL nevet a .env fájlban."
                )
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if "error" in chunk:
                    raise RuntimeError(chunk["error"])
                msg = chunk.get("message", {})
                if show_thinking and msg.get("thinking"):
                    thinking_tokens += 1
                    if not buf:
                        await streamer.update(f"🤔 gondolkodik… ({thinking_tokens} token)")
                piece = msg.get("content", "")
                if piece:
                    if first_token_at is None:
                        first_token_at = time.monotonic()
                    buf += piece
                    await streamer.update(clean(buf))
                if chunk.get("done"):
                    final = chunk

    answer = clean(buf).strip()
    raw_has_thinking = thinking_tokens > 0 or "</think>" in buf or (buf and not answer)
    if final.get("done_reason") == "length":
        if raw_has_thinking and len(answer) < 50:
            answer += (
                f"\n\n(A modell a {MAX_TOKENS} tokenes keret nagy részét gondolkodásra "
                "használta, a válaszra nem maradt hely. Használj instruct modellt, "
                "vagy a .env-ben állítsd be: THINK=false)"
            )
        else:
            answer += (
                f"\n\n(a válasz a {MAX_TOKENS} tokenes hosszkorlát miatt megszakadt – "
                "kérj rövidebb választ, vagy növeld a MAX_TOKENS értékét a .env-ben)"
            )

    history[chat_id].append({"role": "user", "content": user_text})
    history[chat_id].append({"role": "assistant", "content": answer})

    total = time.monotonic() - start
    wait = (first_token_at or time.monotonic()) - start
    p_cnt = final.get("prompt_eval_count", 0)
    p_dur = final.get("prompt_eval_duration", 0) / 1e9
    e_cnt = final.get("eval_count", 0)
    e_dur = final.get("eval_duration", 0) / 1e9
    last_stats = (
        f"összesen {total:.1f} s, első szóig {wait:.1f} s\n"
        f"kérdés feldolgozása: {p_cnt} token, {p_dur:.1f} s"
        f" ({p_cnt / p_dur if p_dur else 0:.1f} token/s)\n"
        f"válasz generálása: {e_cnt} token, {e_dur:.1f} s"
        f" ({e_cnt / e_dur if e_dur else 0:.1f} token/s)\n"
        f"ebből gondolkodás: {'igen' if raw_has_thinking else 'nem'}"
        f"{f' ({thinking_tokens} token)' if thinking_tokens else ''}, "
        f"leállás oka: {final.get('done_reason', '?')}"
    )
    log.info("válasz kész: %s", last_stats.replace("\n", " | "))
    return answer or "(üres válasz)"
