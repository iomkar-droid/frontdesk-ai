"""Small text helpers: tokenising, light stemming, chunking."""
import re

STOP = set("a an the and or but if of to in on at for with from by is are was were be been being do does did can could will would should may might "
           "i you he she it we they me my your our their this that these those what which who whom how when where why not no yes any some all about as "
           "into than then so such there here have has had get got us am please tell want need like just also more most very much many".split())


def stem(word: str) -> str:
    for suffix in ("ing", "es", "s", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def tokens(text: str, keep_stop: bool = False) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [stem(w) for w in words if keep_stop or (w not in STOP and len(w) > 1)]


def chunk_words(text: str, size: int, overlap: int) -> list[str]:
    words, out, i = text.split(), [], 0
    while i < len(words):
        out.append(" ".join(words[i:i + size]))
        if i + size >= len(words):
            break
        i += size - overlap
    return out
