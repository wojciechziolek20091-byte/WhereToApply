"""The TikTok caption (brief 4.7).

    {hook}

    {summary}

    #tag1 #tag2 #tag3

    Source: {channel} {youtube url} (CC BY)

The source line is mandatory unless the content is your own. Credit to the
original creator goes here, in text, never as an overlay on the video.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from clipbot.config import PostSettings, Source

MAX_CAPTION = 2200

# The credit line's first word, per caption language (brief 4.7: always present).
CREDIT_WORD = {
    "pl": "Źródło:",
    "de": "Quelle:",
    "es": "Fuente:",
    "fr": "Source :",
    "it": "Fonte:",
    "uk": "Джерело:",
}
PERMISSION_LABEL = {
    "pl": "za zgodą autora",
    "de": "mit Erlaubnis",
    "es": "con permiso",
    "fr": "avec permission",
    "it": "con permesso",
    "uk": "з дозволу автора",
}


def credit_word(language: str) -> str:
    return CREDIT_WORD.get(language, "Source:")


def youtube_url(video_id: str, license_: str | None) -> str | None:
    """Link to the original, or None for a local file (it has no YouTube page)."""
    if license_ == "local_file":
        return None
    return f"https://www.youtube.com/watch?v={video_id}"


# Tags that say nothing about the clip. The evidence that they help is too thin to
# act on, while 2-3 specific tags (the show, the person, the topic) tell TikTok
# who to show it to and give search something to match (study 4.6, 5.7). Your own
# extra_hashtags are always kept.
GENERIC_TAGS = frozenset({
    "fyp", "foryou", "foryoupage", "fy", "fypage", "fypシ", "viral", "viralvideo",
    "trending", "trend", "tiktok", "explore", "xyzbca", "dlaciebie", "dc", "dlaciebiee",
    "polska", "wow", "funny", "shorts", "reels", "follow", "like",
})  # fmt: skip

# Asking for likes, follows or gifts gets a post kept off the For You feed, and
# asking for likes cut interactions in Metricool's data (study 4.8). Asking a
# question is fine. Sentences like these are removed from the AI's text.
_BAIT = re.compile(
    r"(?i)\b(follow\s+(for|me|us)|like\s+(if|and|for)|smash\s+(that|the)\s+like|"
    r"(za)?obserwuj|polub(cie)?\b|zostaw\s+(lajka|serduszko)|daj\s+(lajka|serduszko|follow)|"
    r"udostępnij|subskrybuj|subscribe|part\s*2|część\s*(2|druga|ii)\b|cz\.\s*2)"
)


def strip_bait(text: str) -> str:
    """Remove sentences that ask for likes, follows, shares or a part 2."""
    parts = re.split(r"(?<=[.!?…])\s+", text.strip())
    kept = [p for p in parts if not _BAIT.search(p)]
    return " ".join(kept).strip()


def hashtags(model_tags: Sequence[str], ps: PostSettings, keep_all: bool = False) -> list[str]:
    def clean(t: str) -> str:
        return "".join(ch for ch in t.strip().lstrip("#").lower() if ch.isalnum() or ch == "_")

    own = [clean(t) for t in ps.extra_hashtags]
    out: list[str] = []
    for t in own:
        if t and t not in out:
            out.append(t)
    for t in model_tags:
        t = clean(t)
        if t and t not in out and (keep_all or t not in GENERIC_TAGS):
            out.append(t)
    if keep_all:
        return out[:8]
    return out[: max(ps.max_hashtags, len([t for t in own if t]))]


def source_line(
    source: Source, channel_title: str, video_url: str | None, ps: PostSettings
) -> str | None:
    if source.rights == "own":
        return None
    name = source.attribution or channel_title or source.name
    label = ps.license_labels.get(source.rights or "", "")
    if label == "used with permission":
        label = PERMISSION_LABEL.get(ps.language, label)
    parts = [credit_word(ps.language), name]
    if video_url:
        parts.append(video_url)
    if label:
        parts.append(f"({label})")
    return " ".join(parts)


def build_post_text(
    *,
    hook: str,
    summary: str,
    model_tags: Sequence[str],
    source: Source,
    channel_title: str,
    video_url: str | None,
    ps: PostSettings,
    written_by_you: bool = False,
) -> str:
    """`written_by_you`: the caption was typed in the editor, so it is used as it
    is (no tags or sentences are removed)."""
    tags = " ".join(f"#{t}" for t in hashtags(model_tags, ps, keep_all=written_by_you))
    if not written_by_you:
        hook, summary = strip_bait(hook) or hook.strip(), strip_bait(summary)
    credit = source_line(source, channel_title, video_url, ps)
    if source.tiktok_mention:
        credit = f"{credit} @{source.tiktok_mention}" if credit else f"@{source.tiktok_mention}"
    blocks = [hook.strip(), summary.strip(), tags]
    tail = [credit] if credit else []
    text = "\n\n".join(b for b in [*blocks, *tail] if b)
    if len(text) > MAX_CAPTION:
        # Shorten the summary, never the credit.
        over = len(text) - MAX_CAPTION
        short = summary.strip()[: max(0, len(summary.strip()) - over - 1)].rstrip() + "…"
        text = "\n\n".join(b for b in [hook.strip(), short, tags, *tail] if b)
    return text[:MAX_CAPTION]
