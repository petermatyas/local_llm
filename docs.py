"""Szabad szöveges dokumentáció keresése (TERV.md 6.7 pont): `search_docs` eszköz.

A registry/docs/*.md fájlokat címsorok és bekezdések mentén ~800 karakteres darabokra
vágja, és BM25-tel keres bennük. Embedding-modell nem kell hozzá (a Pi memóriáját az
LLM-nek hagyjuk); a magyar toldalékok miatt a szavakat szótőre (első 6 betű) vágja.
A fájlok módosítását figyeli, nem kell újraindítani.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import registry_loader
from tools import tool

CHUNK_CHARS = 800
TOP_K = 3
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_STOP = {"a", "az", "és", "egy", "is", "de", "hogy", "nem", "van", "meg", "ha", "mit", "mi",
         "the", "and", "or", "to", "of", "in", "is", "for"}


@dataclass
class Chunk:
    file: str
    heading: str
    text: str
    terms: Counter


def docs_dir() -> Path:
    return registry_loader.default_dir() / "docs"


def _terms(text: str) -> list[str]:
    return [w[:6] for w in _WORD_RE.findall(text.casefold()) if w not in _STOP and len(w) > 1]


def split_markdown(name: str, text: str) -> list[Chunk]:
    chunks: list[Chunk] = []
    heading = name
    buf: list[str] = []

    def flush():
        body = "\n".join(buf).strip()
        while body:
            part = body[:CHUNK_CHARS]
            if len(body) > CHUNK_CHARS:
                cut = part.rfind("\n")
                part = part[:cut] if cut > CHUNK_CHARS // 2 else part
            chunks.append(Chunk(name, heading, part.strip(), Counter(_terms(heading + " " + part))))
            body = body[len(part):].strip()
        buf.clear()

    for line in text.splitlines():
        if line.startswith("#"):
            flush()
            heading = line.lstrip("#").strip() or heading
        else:
            buf.append(line)
    flush()
    return chunks


class DocIndex:
    def __init__(self) -> None:
        self._mtimes: tuple = ()
        self.chunks: list[Chunk] = []
        self._df: Counter = Counter()
        self._avg = 1.0

    def _refresh(self) -> None:
        d = docs_dir()
        files = sorted(d.glob("*.md")) if d.is_dir() else []
        mtimes = tuple((f.name, f.stat().st_mtime_ns) for f in files)
        if mtimes == self._mtimes:
            return
        self._mtimes = mtimes
        self.chunks = [c for f in files for c in split_markdown(f.name, f.read_text(encoding="utf-8"))]
        self._df = Counter(t for c in self.chunks for t in c.terms)
        self._avg = sum(sum(c.terms.values()) for c in self.chunks) / max(1, len(self.chunks))

    def search(self, query: str, k: int = TOP_K) -> list[tuple[float, Chunk]]:
        self._refresh()
        q = set(_terms(query))
        n = len(self.chunks)
        scored = []
        for c in self.chunks:
            length = sum(c.terms.values())
            score = 0.0
            for t in q:
                f = c.terms.get(t, 0)
                if not f:
                    continue
                idf = math.log(1 + (n - self._df[t] + 0.5) / (self._df[t] + 0.5))
                score += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * length / self._avg))
            if score > 0:
                scored.append((score, c))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]

    def has_docs(self) -> bool:
        self._refresh()
        return bool(self.chunks)


INDEX = DocIndex()


@tool(
    name="search_docs",
    description=(
        "Keresés az otthon saját dokumentációjában (eszközök kézikönyvei, IP-címek, API-leírások, "
        "'hogyan működik a ház' jegyzetek). Használd, ha a felhasználó egy eszköz használatáról, "
        "beállításáról, eléréséről vagy a ház működéséről kérdez, és ehhez nincs szenzoradat."
    ),
    parameters={
        "type": "object",
        "properties": {"query": {"type": "string", "description": "Mit keressen, pl. 'Shelly IP cím relé'."}},
        "required": ["query"],
    },
    label="📚 dokumentáció keresése",
    available=INDEX.has_docs,
)
async def search_docs(query: str = "") -> dict:
    hits = INDEX.search(query)
    if not hits:
        return {"results": [], "note": "a dokumentációban nincs erről szó"}
    return {"results": [{"file": c.file, "section": c.heading, "text": c.text} for _, c in hits]}
