"""Knowledge base: splits policies into sections and ranks them with BM25."""
import math
import re
from collections import Counter
from dataclasses import dataclass

from .config import ROOT

STOP = set("a an and any are as at be by can do does for from has have how i if in is it its me my of on or our "
           "that the their there this to was we what when which who will with you your".split())


@dataclass(frozen=True)
class Section:
    ref: str        # what the agent cites, e.g. "Refund Policy §2"
    heading: str
    effective: str
    text: str


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [_stem(w) for w in words if w not in STOP]


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def load_sections() -> dict[str, Section]:
    sections = {}
    for path in sorted((ROOT / "policies").glob("*.md")):
        head, *parts = re.split(r"^## ", path.read_text(encoding="utf-8"), flags=re.M)
        title = re.search(r"^# (.+)$", head, re.M).group(1).strip()
        effective = re.search(r"^Effective: (.+)$", head, re.M).group(1).strip()
        for part in parts:
            first, body = part.split("\n", 1)
            number, heading = first.split(". ", 1)
            ref = f"{title} §{number}"
            sections[ref] = Section(ref, heading.strip(), effective, body.strip())
    return sections


SECTIONS = load_sections()
_DOCS = {ref: Counter(tokens(f"{ref} {s.heading} {s.text}")) for ref, s in SECTIONS.items()}
_AVG_LEN = sum(sum(c.values()) for c in _DOCS.values()) / len(_DOCS)
_DF = Counter(term for counts in _DOCS.values() for term in counts)


def _amendments() -> dict[str, list[str]]:
    """Map each section to the sections that name it, e.g. "Refund Policy section 2" in the addendum."""
    found = {ref: [] for ref in SECTIONS}
    for ref in SECTIONS:
        phrase = re.compile(re.escape(ref.replace(" §", " section ")) + r"\b")
        found[ref] = [other for other, s in SECTIONS.items() if other != ref and phrase.search(s.text)]
    return found


AMENDED_BY = _amendments()


def search(query: str, limit: int = 6, k1: float = 1.5, b: float = 0.75) -> list[tuple[Section, float]]:
    """BM25 keyword search, plus any section that amends a hit. Returns [] when no query word appears in any policy."""
    scored = []
    for ref, counts in _DOCS.items():
        length = sum(counts.values())
        score = 0.0
        for term in set(tokens(query)):
            tf = counts[term]
            if tf:
                idf = math.log(1 + (len(_DOCS) - _DF[term] + 0.5) / (_DF[term] + 0.5))
                score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / _AVG_LEN))
        if score > 0:
            scored.append((SECTIONS[ref], round(score, 3)))
    hits = sorted(scored, key=lambda pair: -pair[1])[:limit]
    # An old rule must never be returned without the sections that change it.
    refs = [section.ref for section, _ in hits]
    for ref in refs:  # grows while looping, so an amendment to an amendment is found too
        for other in AMENDED_BY[ref]:
            if other not in refs:
                refs.append(other)
                hits.append((SECTIONS[other], 0.0))
    return hits
