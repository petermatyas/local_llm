"""Terminálos felület a lokális Ollama modellhez."""
import asyncio
import logging

import httpx
import llm_chat
from llm_chat import (
    MAX_TOKENS,
    MODEL,
    OLLAMA_URL,
    THINK,
    ask_llm,
    history,
    http,
)

log = logging.getLogger("bot")
CHAT_ID = 0


class ConsoleStreamer:
    def __init__(self) -> None:
        self.last_text = ""

    async def update(self, text: str, final: bool = False) -> None:
        if text.startswith("🤔 gondolkodik…"):
            print(f"\r{text}", end="", flush=True)
            self.last_text = text
            return

        if self.last_text.startswith("🤔 gondolkodik…"):
            print("\r" + " " * len(self.last_text) + "\r", end="", flush=True)
            self.last_text = ""

        if text.startswith(self.last_text):
            print(text[len(self.last_text):], end="", flush=True)
        elif not self.last_text.startswith(text):
            print(f"\n{text}", end="", flush=True)

        self.last_text = text
        if final:
            print()


async def show_info() -> None:
    try:
        response = await http.get(f"{OLLAMA_URL}/api/ps")
        response.raise_for_status()
        models = response.json().get("models", [])
        loaded = ", ".join(model["name"] for model in models) or "nincs betöltve"
    except (httpx.HTTPError, ValueError) as error:
        loaded = f"Ollama nem elérhető ({error})"

    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as temp_file:
            temperature = f"{int(temp_file.read()) / 1000:.1f} °C"
    except OSError:
        temperature = "ismeretlen"

    print(
        f"Modell: {MODEL} (THINK={THINK or 'nincs megadva'})\n"
        f"Memóriában: {loaded}\n"
        f"CPU hőmérséklet: {temperature}\n"
        f"Max. válaszhossz: {MAX_TOKENS} token\n"
        f"Előzmény: {len(history[CHAT_ID])} üzenet\n\n"
        f"Utolsó válasz:\n{llm_chat.last_stats}"
    )


async def main() -> None:
    print(
        f"Terminálos Ollama chat – modell: {MODEL}\n"
        "Parancsok: /uj (előzmények törlése), /info, /kilep"
    )
    try:
        while True:
            try:
                user_text = input("\nTe> ").strip()
            except EOFError:
                break

            if not user_text:
                continue
            if user_text in ("/kilep", "/exit", "/quit"):
                break
            if user_text == "/uj":
                history[CHAT_ID].clear()
                print("Előzmények törölve, kezdhetünk tiszta lappal.")
                continue
            if user_text == "/info":
                await show_info()
                continue
            if user_text == "/help":
                print("Parancsok: /uj, /info, /kilep")
                continue

            streamer = ConsoleStreamer()
            try:
                answer = await ask_llm(CHAT_ID, user_text, streamer)
            except (httpx.HTTPError, RuntimeError) as error:
                log.exception("LLM hiba")
                print(f"Hiba a nyelvi modell elérésekor: {type(error).__name__} {error}")
                continue
            await streamer.update(answer, final=True)
    except KeyboardInterrupt:
        print("\nKilépés.")
    finally:
        await http.aclose()


if __name__ == "__main__":
    asyncio.run(main())
