"""Block diff between two page snapshots, and the cosmetic filter.

A change survives only if it is meaningful:
- blocks that only moved (same key, new position) cancel out;
- an edited block counts only the characters that actually changed, so a typo fix in a
  long paragraph is small, not the whole paragraph;
- the total must reach `detect.min_chars` meaningful characters (letters and digits,
  volatile tokens excluded), unless the diff is short but important:
  - a number changed in an edited block, or a whole block with a number was added or
    removed ("$29" -> "$39", "10 seats" -> "25 seats", a removed "Free: $0" plan line);
  - a whole block of at least MIN_BLOCK_CHARS was added or removed (a sentence, not a
    navigation label);
  - an edit added a new name: a capitalized word that is not the first word of a
    sentence ("partners: Atlas, Meridian" -> "partners: Atlas, Meridian, Quayside").
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import StrEnum

from radar.detect.normalize import Block, meaningful_chars

PAIR_SIMILARITY = 0.6  # an old and a new block this similar are one edited block
MIN_BLOCK_CHARS = 20  # a whole block added or removed this long is never cosmetic
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[^\W\d_][\w'&.-]*")
_SENTENCE_END = re.compile(r"[.!?:]$")


class Outcome(StrEnum):
    CHANGED = "changed"
    IDENTICAL = "identical"  # same blocks once volatile tokens are masked
    REORDERED = "reordered"  # same blocks, different order
    COSMETIC = "cosmetic"  # below min_chars and no number changed


@dataclass(frozen=True)
class Edit:
    old: Block
    new: Block


@dataclass
class BlockDiff:
    added: list[Block] = field(default_factory=list)
    removed: list[Block] = field(default_factory=list)
    edited: list[Edit] = field(default_factory=list)

    @property
    def size(self) -> int:
        """Meaningful characters added, removed or changed."""
        pure = sum(b.meaningful_chars for b in (*self.added, *self.removed))
        return pure + sum(_edit_size(e) for e in self.edited)

    @property
    def numbers_changed(self) -> bool:
        if any(_NUMBER.search(b.key) for b in (*self.added, *self.removed)):
            return True
        return any(_NUMBER.findall(e.old.key) != _NUMBER.findall(e.new.key) for e in self.edited)

    @property
    def whole_block(self) -> bool:
        """A whole sentence-sized block was added or removed."""
        return any(b.meaningful_chars >= MIN_BLOCK_CHARS for b in (*self.added, *self.removed))

    @property
    def new_names(self) -> set[str]:
        """Capitalized words an edit added, other than at the start of a sentence."""
        names: set[str] = set()
        for e in self.edited:
            before = {w.casefold() for w in _WORD.findall(e.old.text)}
            names |= {n for n in _names(e.new.text) if n.casefold() not in before}
        return names

    @property
    def added_text(self) -> str:
        """New blocks and the new wording of edited blocks: where evidence quotes come from."""
        return "\n".join([b.text for b in self.added] + [e.new.text for e in self.edited])

    @property
    def removed_text(self) -> str:
        return "\n".join([b.text for b in self.removed] + [e.old.text for e in self.edited])

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.edited)


@dataclass(frozen=True)
class Detection:
    outcome: Outcome
    diff: BlockDiff

    @property
    def changed(self) -> bool:
        return self.outcome is Outcome.CHANGED


def diff_blocks(before: list[Block], after: list[Block]) -> BlockDiff:
    old_keys = [b.key for b in before]
    new_keys = [b.key for b in after]
    result = BlockDiff()
    matcher = SequenceMatcher(None, old_keys, new_keys, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old, new = before[i1:i2], after[j1:j2]
        if tag == "delete":
            result.removed.extend(old)
        elif tag == "insert":
            result.added.extend(new)
        else:
            _pair(old, new, result)
    _cancel_moves(result)
    return result


def detect(before: list[Block], after: list[Block], *, min_chars: int) -> Detection:
    if [b.key for b in before] == [b.key for b in after]:
        return Detection(Outcome.IDENTICAL, BlockDiff())
    if Counter(b.key for b in before) == Counter(b.key for b in after):
        return Detection(Outcome.REORDERED, BlockDiff())
    diff = diff_blocks(before, after)
    if diff.empty:
        return Detection(Outcome.REORDERED, diff)
    if diff.size < min_chars and not (diff.numbers_changed or diff.whole_block or diff.new_names):
        return Detection(Outcome.COSMETIC, diff)
    return Detection(Outcome.CHANGED, diff)


def _pair(old: list[Block], new: list[Block], result: BlockDiff) -> None:
    """Match each new block to the most similar unused old block, if similar enough."""
    used: set[int] = set()
    for n in new:
        best, best_ratio = -1, PAIR_SIMILARITY
        for i, o in enumerate(old):
            if i in used:
                continue
            ratio = SequenceMatcher(None, o.key, n.key, autojunk=False).ratio()
            if ratio >= best_ratio:
                best, best_ratio = i, ratio
        if best >= 0:
            used.add(best)
            result.edited.append(Edit(old=old[best], new=n))
        else:
            result.added.append(n)
    result.removed.extend(o for i, o in enumerate(old) if i not in used)


def _cancel_moves(diff: BlockDiff) -> None:
    """A block removed in one place and added unchanged in another only moved."""
    removed = Counter(b.key for b in diff.removed)
    added = Counter(b.key for b in diff.added)
    moved = removed & added
    if not moved:
        return
    for blocks in (diff.removed, diff.added):
        budget = Counter(moved)
        kept = []
        for b in blocks:
            if budget[b.key] > 0:
                budget[b.key] -= 1
            else:
                kept.append(b)
        blocks[:] = kept


def _edit_size(edit: Edit) -> int:
    """Meaningful characters changed between two versions of a block."""
    matcher = SequenceMatcher(None, edit.old.key, edit.new.key, autojunk=False)
    size = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            size += max(
                meaningful_chars(edit.old.key[i1:i2]), meaningful_chars(edit.new.key[j1:j2])
            )
    return size


def _names(text: str) -> list[str]:
    """Capitalized words not at the start of the text or of a sentence."""
    names = []
    previous = ""
    for i, match in enumerate(_WORD.finditer(text)):
        word = match.group()
        start_of_sentence = i == 0 or bool(_SENTENCE_END.search(previous))
        if word[0].isupper() and not start_of_sentence:
            names.append(word.rstrip(".:"))
        previous = text[: match.end()].rstrip()
    return names
