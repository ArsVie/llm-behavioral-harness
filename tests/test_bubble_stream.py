"""BubbleStreamer hardening tests: streaming invariants, incremental release, env-flag gating.
Property: char-by-char or random-chunk feeding + ``flush()`` == ``parse_bubbles(text)``."""
from __future__ import annotations

import random

from harness.bubbles import (
    BubbleStreamer,
    parse_bubbles,
)

# Word chars + sentence punctuation + closers + whitespace + CJK/Devanagari
# terminators + em-dash: exercises every _sentence_complete closer.
_ALPHABET = "abc XYZ,.!?\"'”’」』）)]}…।。；;:\n \t" + "\u2014" + "éñ"
_CJK = "。！？"
_CHUNK_CASES = 520
_CHAR_CASES = 400


def _feed_all(streamer: BubbleStreamer, text: str, chunk_sizes: list[int]) -> list[str]:
    out: list[str] = []
    pos = 0
    for k in chunk_sizes:
        if pos >= len(text):
            break
        k = min(k, len(text) - pos)
        out.extend(streamer.feed(text[pos : pos + k]))
        pos += k
    if pos < len(text):
        out.extend(streamer.feed(text[pos:]))
    return out + streamer.flush()


def _stream_all(text: str, mode: str, seed: int) -> list[str]:
    rng = random.Random(seed)
    s = BubbleStreamer()
    if mode == "char":
        out: list[str] = []
        for ch in text:
            out.extend(s.feed(ch))
        return out + s.flush()
    if mode == "chunks":
        return _feed_all(s, text, [rng.randint(1, 7) for _ in range(len(text) + 1)])
    if mode == "one":
        return s.feed(text) + s.flush()
    raise ValueError(mode)


def _assert_single_release(pre: list[str], release: list[str]) -> str | None:
    """One bubble, at most, per feed while a reply is incomplete (never a
    premature split) — empty release is fine (a hold)."""
    if len(release) > 1:
        return f"multi-release without flush: pre={pre!r} release={release!r}"
    return None


# flush == parse property


def _random_text(rng: random.Random) -> str:
    """Random text biased toward boundaries and sentence punctuation."""
    pool = _ALPHABET + _CJK
    n = rng.randint(0, 60)
    text = "".join(rng.choice(pool) for _ in range(n))
    roll = rng.random()
    if roll < 0.55:
        text += "\n" * rng.randint(1, 4)  # trailing boundary
    elif roll < 0.75:
        text += "\n\n"  # blank-line boundary
    if rng.random() < 0.3:
        text = " " * rng.randint(1, 3) + text  # leading whitespace
    return text


def test_flush_after_partial_feed_equals_parse_of_so_far():
    """A caller may flush mid-reply (e.g. to end the turn early): every flush must equal
    parse_bubbles() of exactly the text that stream has consumed since the last flush."""
    rng = random.Random(31337)
    for i in range(300):
        text = _random_text(rng)
        s = BubbleStreamer()
        segment_out: list[str] = []
        segment_fed = ""
        pos = 0
        while pos < len(text):
            k = rng.randint(1, 5)
            chunk = text[pos : pos + k]
            pos += k
            segment_fed += chunk
            segment_out.extend(s.feed(chunk))
            if rng.random() < 0.15:  # mid-stream flush ends this segment
                segment_out.extend(s.flush())
                assert segment_out == parse_bubbles(segment_fed), (
                    f"case {i}: segment {segment_fed!r}"
                )
                s = BubbleStreamer()  # a fresh stream continues the reply
                segment_out = []
                segment_fed = ""
        segment_out.extend(s.flush())
        assert segment_out == parse_bubbles(segment_fed), f"case {i} tail"


# Incremental release + no-mid-sentence-split


# Sentence-completeness helper


# parse_bubbles sanity (independent of the streamer)


# Env flag gating


def _with_env(monkeypatch, bubbles: bool, stream: bool):
    if bubbles:
        monkeypatch.setenv("HARNESS_BUBBLES", "1")
    else:
        monkeypatch.delenv("HARNESS_BUBBLES", raising=False)
    if stream:
        monkeypatch.setenv("HARNESS_BUBBLE_STREAM", "1")
    else:
        monkeypatch.delenv("HARNESS_BUBBLE_STREAM", raising=False)
