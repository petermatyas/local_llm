"""Hangüzenet → szöveg (TERV.md 12. pont, 7. fázis) whisper.cpp-vel, helyben.

Beállítás (.env):
    WHISPER_CMD   a whisper.cpp parancssora; a {file} helyére kerül a 16 kHz-es WAV, pl.
                  /home/pi/whisper.cpp/build/bin/whisper-cli -m /home/pi/whisper.cpp/models/ggml-base.bin -l hu -nt -np -f {file}
                  Üresen a hangüzenet nincs bekapcsolva.
A Telegram hangüzenete OGG/Opus; az átalakításhoz ffmpeg kell (sudo apt install ffmpeg).
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import tempfile
from pathlib import Path

TIMEOUT = 120


def enabled() -> bool:
    return bool(os.getenv("WHISPER_CMD", "").strip())


async def _run(args: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("a beszédfelismerés túl sokáig tartott") from None
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


async def transcribe(ogg: bytes) -> str:
    """OGG/Opus hang → szöveg. RuntimeError, ha valami nem sikerül."""
    cmd = os.getenv("WHISPER_CMD", "").strip()
    if not cmd:
        raise RuntimeError("a hangüzenet nincs bekapcsolva (WHISPER_CMD a .env-ben)")
    with tempfile.TemporaryDirectory() as d:
        src, wav = Path(d) / "in.ogg", Path(d) / "in.wav"
        src.write_bytes(ogg)
        code, _, err = await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                   "-i", str(src), "-ar", "16000", "-ac", "1", str(wav)])
        if code != 0:
            raise RuntimeError(f"ffmpeg hiba: {err.strip()[:200]}")
        args = [a.replace("{file}", str(wav)) for a in shlex.split(cmd)]
        code, out, err = await _run(args)
        if code != 0:
            raise RuntimeError(f"whisper hiba: {err.strip()[:200]}")
    # időbélyegek ([00:00:00.000 --> ...]) és üres sorok eltávolítása
    text = " ".join(re.sub(r"^\[[^\]]*\]\s*", "", line).strip() for line in out.splitlines())
    return re.sub(r"\s+", " ", text).strip()
