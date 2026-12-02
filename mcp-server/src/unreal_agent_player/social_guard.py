"""Refuse a click that would act on REAL social data.

Why: a test client signed in with an account that has real friends shows real friend, party
and crew requests next to whatever the test seeded, and a live refresh can swap a real row in
between two reads. On 2026-12-02 a verifier pressed "Accept all" in such a list and accepted a
real friend request -- a change to a real account that no test can take back.

Rule (`uap click` only, checked on the SAME UI dump the click position comes from):

* the matched element's text is one of Accept / Accept all / Decline all / Remove / Block, and
* the frame is a social screen (some on-screen text names friends, requests, a party, a crew,
  invites or a block list),

then the click is refused unless `--seeded-ids a,b,c` is passed AND that frame shows only the
seeded rows:

* every seeded id is visible in the frame (so the list on screen is the seeded one, not a
  refreshed one), and
* the frame holds no more action rows than seeded ids (so no extra, unseeded row is acted on).
  Rows are counted by the per-row button: for Accept / Remove / Block the number of elements
  with that label, for Accept all / Decline all the number of per-row Accept / Decline buttons.

This is text matching on what the UI dump exposes, not identity proof: it cannot see a row that
shows no per-row button, and it does not cover a press sent by another route (`input mouse
click x y`, `nav accept`, a laser press, a console command). The real protection is a test
account with no real friends; this is the second layer.
"""
from __future__ import annotations

import re

# label -> the per-row label whose count gives the number of rows the click acts on
GUARDED_LABELS = {
    "accept": "accept",
    "accept all": "accept",
    "decline all": "decline",
    "remove": "remove",
    "block": "block",
}

_SOCIAL_RE = re.compile(
    r"\b(friends?|requests?|part(?:y|ies)|crews?|invites?|invitations?|blocked|block list|social)\b",
    re.IGNORECASE)
_TRAILING_COUNT_RE = re.compile(r"\s*[\(\[]\s*\d+\s*[\)\]]\s*$")


def normalize_label(text) -> str:
    """Lower-case, single-spaced, without a trailing count or punctuation: 'Accept All (2)'
    -> 'accept all'."""
    s = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    s = _TRAILING_COUNT_RE.sub("", s)
    return s.strip(" :!.")


def guarded_label(text) -> str | None:
    """The guarded label this element text is, or None."""
    n = normalize_label(text)
    return n if n in GUARDED_LABELS else None


def is_social_screen(elements: list) -> bool:
    """True when some on-screen text other than the guarded buttons names a social list."""
    for e in elements:
        t = str(e.get("text", ""))
        if guarded_label(t) is None and _SOCIAL_RE.search(t):
            return True
    return False


def parse_seeded_ids(raw) -> list[str]:
    """`--seeded-ids a,b,c` -> ['a', 'b', 'c'] (trimmed, empty pieces dropped)."""
    return [p.strip() for p in str(raw or "").split(",") if p.strip()]


def refusal(elements: list, matched_text, seeded_ids: list[str] | None) -> str | None:
    """The reason this click must NOT be sent, or None when it may go out.

    `elements` is the `texts` list of the UI dump the click position was read from.
    """
    label = guarded_label(matched_text)
    if label is None or not is_social_screen(elements):
        return None
    how = ("Pass --seeded-ids <id,id,...> with EVERY fake id your test seeded (the names the "
           "rows show); the click goes out only when this frame shows all of them and no "
           "extra row. Test clients must use a test account with no real friends.")
    seeded = [s for s in (seeded_ids or []) if s]
    if not seeded:
        return (f"REFUSED: {str(matched_text).strip()!r} on a social screen can change a REAL "
                f"account (a real friend request was accepted this way). Nothing was sent. {how}")
    texts = [str(e.get("text", "")) for e in elements]
    plain = [t.lower() for t in texts if guarded_label(t) is None]
    missing = [s for s in seeded if not any(s.lower() in t for t in plain)]
    if missing:
        return (f"REFUSED: seeded id(s) {missing} are not on screen in this frame, so the list "
                f"shown is not the one you seeded (a refresh can swap real rows in). Nothing was "
                f"sent. Re-seed, read the list again, then click. {how}")
    row_label = GUARDED_LABELS[label]
    rows = sum(1 for t in texts if normalize_label(t) == row_label)
    if rows > len(seeded):
        return (f"REFUSED: this frame shows {rows} {row_label!r} row(s) but only {len(seeded)} "
                f"seeded id(s) were given, so at least one row is not yours. Nothing was sent. {how}")
    return None
