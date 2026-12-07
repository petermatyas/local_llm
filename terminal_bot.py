"""Terminálos felület a lokális Ollama modellhez.

Ctrl+C válaszírás közben: megállítja a választ.
Ctrl+C a „Te>” promptnál (vagy /kilep): kilépés.
"""
import asyncio
import logging
import signal

import llm_chat
from llm_chat import MODEL, STATUS_PREFIXES, ask_llm, history

log = logging.getLogger("bot")
CHAT_ID = 0


class ConsoleStreamer:
    def __init__(self) -> None:
        self.last_text = ""

    async def update(self, text: str, final: bool = False) -> None:
        # Állapotsor (gondolkodik / eszköz fut): ugyanabban a sorban, felülírható.
        if text.startswith(STATUS_PREFIXES):
            if self.last_text.startswith(STATUS_PREFIXES):
                print("\r" + " " * (len(self.last_text) + 2), end="")
            print(f"\r{text}", end="", flush=True)
            self.last_text = text
            return

        if self.last_text.startswith(STATUS_PREFIXES):
            print("\r" + " " * (len(self.last_text) + 2) + "\r", end="", flush=True)
            self.last_text = ""

        if text.startswith(self.last_text):
            print(text[len(self.last_text):], end="", flush=True)
        elif not self.last_text.startswith(text):
            print(f"\n{text}", end="", flush=True)

        self.last_text = text
        if final:
            print()


def install_ctrl_c_handler(loop: asyncio.AbstractEventLoop) -> None:
    """Ctrl+C: generálás közben megállítja a választ, egyébként kilép."""

    def on_sigint(signum, frame):
        if llm_chat.is_running():
            # a jelkezelőből szálbiztosan ütemezzük a megállítást az eseményhurokba
            loop.call_soon_threadsafe(llm_chat.stop)
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_sigint)


async def main() -> None:
    install_ctrl_c_handler(asyncio.get_running_loop())
    print(
        f"Terminálos Ollama chat – modell: {MODEL}\n"
        "Parancsok: /uj (előzmények törlése), /info, /kilep\n"
        "Ctrl+C válaszírás közben: megállítás"
    )
    try:
        print("Modell betöltése…", flush=True)
        await llm_chat.warmup()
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
                print(await llm_chat.system_info(CHAT_ID))
                continue
            if user_text == "/help":
                print("Parancsok: /uj, /info, /kilep – Ctrl+C válaszírás közben: megállítás")
                continue

            streamer = ConsoleStreamer()
            try:
                answer = await ask_llm(CHAT_ID, user_text, streamer)
            except Exception as error:  # noqa: BLE001
                log.exception("LLM hiba")
                print(f"\nHiba a nyelvi modell elérésekor: {type(error).__name__} {error}")
                continue
            await streamer.update(answer, final=True)
    except KeyboardInterrupt:
        print("\nKilépés.")
    finally:
        await llm_chat.aclose()


if __name__ == "__main__":
    asyncio.run(main())
