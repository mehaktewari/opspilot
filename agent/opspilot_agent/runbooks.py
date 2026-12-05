"""Find the runbook sections that fit an incident (the "R" in RAG).

Runbooks are Markdown files in docs/runbooks. Each "## " section becomes one chunk. Chunks are
ranked with BM25 (classic keyword search; no vector database needed for a handful of runbooks)
against a query built from the diagnosis. The best few go to the AI as reference material,
quoted as data like everything else.
"""
from __future__ import annotations

import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

RUNBOOKS = Path("docs") / "runbooks"


def default_dir() -> Path | None:
    """RUNBOOKS_DIR if set; else docs/runbooks in the repo this code comes from; else in the
    current folder or a parent (an installed agent does not live inside the repo)."""
    if os.environ.get("RUNBOOKS_DIR"):
        return Path(os.environ["RUNBOOKS_DIR"])
    here = Path.cwd().resolve()
    for base in (Path(__file__).resolve().parents[2], here, *here.parents):
        if (base / RUNBOOKS).is_dir():
            return base / RUNBOOKS
    return None

STOP = set("a an and are as at be but by does for from has have if in into is it its of on or "
           "so than that the then this to was were what when which while who will with you your".split())

# Words that describe each verdict the way a runbook would.
VERDICT_WORDS = {
    "bad_deploy": "deploy commit rollback revert git argo release changed fix",
    "dependency_failure": "upstream dependency calls caller root cause fails first",
    "resource_pressure": "restarts restarting pods memory oomkilled limit resources",
    "false_alarm": "confirm traffic requests",
    "unknown": "confirm investigate",
}


@dataclass(frozen=True)
class Chunk:
    file: str          # e.g. high-error-rate.md
    heading: str       # e.g. 4. Fix
    title: str         # the runbook's title
    text: str

    @property
    def ref(self) -> str:
        return f"{self.file} § {self.heading}"


def words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower()):
        if w in STOP or len(w) < 2:
            continue
        for suffix in ("ing", "ed", "es", "s"):          # tiny stemmer: restarts/restarting -> restart
            if len(w) >= len(suffix) + 3 and w.endswith(suffix):
                w = w[: -len(suffix)]
                break
        out.append(w)
    return out


def load(directory: Path | None = None) -> list[Chunk]:
    directory = directory or default_dir()
    chunks = []
    if directory is None:
        return chunks
    for path in sorted(Path(directory).glob("*.md")):
        text = path.read_text(encoding="utf-8")
        title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), path.stem)
        parts = re.split(r"^## +(.+)$", text, flags=re.M)
        intro = parts[0].replace(f"# {title}", "").strip()
        if intro:
            chunks.append(Chunk(path.name, "Overview", title, intro))
        for heading, body in zip(parts[1::2], parts[2::2]):
            chunks.append(Chunk(path.name, heading.strip(), title, body.strip()))
    return chunks


def query_for(diagnosis: dict, alert_name: str) -> str:
    d = diagnosis
    return " ".join([alert_name, VERDICT_WORDS.get(d.get("verdict"), ""),
                     d.get("root_cause_service") or "", (d.get("action") or {}).get("kind", "").replace("_", " ")])


def search(query: str, chunks: list[Chunk], k: int = 3, k1: float = 1.5, b: float = 0.75,
           prefer: str = "") -> list[Chunk]:
    """BM25: score each chunk for the query's words; return the best k with a positive score.
    Chunks from a runbook whose title names `prefer` (the alert that fired) count 1.5x."""
    if not chunks:
        return []
    docs = [words(f"{c.title} {c.heading} {c.text}") for c in chunks]
    avg = sum(map(len, docs)) / len(docs)
    df = Counter(w for d in docs for w in set(d))
    n = len(docs)
    q = set(words(query))
    scored = []
    for c, d in zip(chunks, docs):
        tf = Counter(d)
        s = sum(math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5)) * tf[w] * (k1 + 1)
                / (tf[w] + k1 * (1 - b + b * len(d) / avg)) for w in q if w in tf)
        if s > 0:
            scored.append((s * (1.5 if prefer and prefer in c.title else 1), c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:k]]


def for_incident(diagnosis: dict, alert_name: str, directory: Path | None = None, k: int = 3) -> list[Chunk]:
    # Verdicts with a runbook of their own rank on their words; otherwise prefer the alert's runbook.
    prefer = alert_name if diagnosis.get("verdict") in (None, "unknown", "false_alarm") else ""
    return search(query_for(diagnosis, alert_name), load(directory), k, prefer=prefer)
