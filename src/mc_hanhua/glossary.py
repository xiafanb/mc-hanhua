from __future__ import annotations

import csv
import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path

from .font_overrides import FontOverrides
from .models import GlossaryEntry, TextUnit
from .names import mask_names

BUILTIN_ENTRIES = [
    GlossaryEntry("Overworld", "主世界", "Minecraft dimension", 10),
    GlossaryEntry("Nether", "下界", "Minecraft dimension", 10),
    GlossaryEntry("End", "末地", "Minecraft dimension", 10),
    GlossaryEntry("Creeper", "苦力怕", "Minecraft mob", 10),
    GlossaryEntry("Zombie", "僵尸", "Minecraft mob", 10),
    GlossaryEntry("Skeleton", "骷髅", "Minecraft mob", 10),
    GlossaryEntry("Redstone", "红石", "Minecraft system", 10),
    GlossaryEntry("Copper", "铜", "Minecraft material", 20),
    GlossaryEntry("Quest", "任务", "Quest system", 20),
    GlossaryEntry("Reward", "奖励", "Quest system", 20),
]


_ASCII_WORD_TERM_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9 ]*[A-Za-z0-9])?$")
_WORD_TOKEN_RE = re.compile(r"\w+")


def _is_word_char(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


class Glossary:
    def __init__(self, entries: list[GlossaryEntry] | None = None) -> None:
        self.entries = sorted(entries or [], key=lambda entry: entry.priority)
        # Entries are sorted by priority ascending, so for a duplicated source
        # the LATER entry (higher priority) wins in the exact map. This is the
        # observable precedence: user glossary > existing zh_cn pairs > builtin.
        self.exact = {entry.source.lower(): entry.target for entry in self.entries}
        self.font_overrides: FontOverrides | None = None
        self._has_auto_entries = any(entry.note.startswith("auto:") for entry in self.entries)
        self._compiled_spans_ready = False
        self._sorted_candidates: list[GlossaryEntry] = []
        self._word_index: dict[str, list[tuple[int, GlossaryEntry, bool, str, int]]] = {}
        self._fallback_branches: list[tuple[int, GlossaryEntry]] = []
        self._fallback_regex: re.Pattern[str] | None = None
        self._full_regex_ready = False
        self._full_regex: re.Pattern[str] | None = None

    @classmethod
    def builtin(cls) -> Glossary:
        return cls(BUILTIN_ENTRIES)

    @classmethod
    def from_file(cls, path: Path) -> Glossary:
        suffix = path.suffix.lower()
        entries: list[GlossaryEntry] = []
        if suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and isinstance(data.get("entries"), list) and "decisions" in data:
                # An evidence artifact exports global entries only; scoped
                # decisions require their original record IDs and are not global.
                data = data["entries"]
            if isinstance(data, dict):
                data = [{"source": key, "target": value} for key, value in data.items()]
            for item in data:
                entries.append(
                    GlossaryEntry(
                        source=str(item["source"]),
                        target=str(item["target"]),
                        note=str(item.get("note", "")),
                        priority=int(item.get("priority", 100)),
                    )
                )
        elif suffix in {".csv", ".tsv"}:
            delimiter = "\t" if suffix == ".tsv" else ","
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f, delimiter=delimiter):
                    entries.append(
                        GlossaryEntry(
                            source=row["source"],
                            target=row["target"],
                            note=row.get("note", ""),
                            priority=int(row.get("priority") or 100),
                        )
                    )
        else:
            raise ValueError(f"Unsupported glossary format: {path}")
        return cls(entries)

    def merge(self, other: Glossary) -> Glossary:
        return Glossary([*self.entries, *other.entries])

    def for_unit(self, unit: TextUnit) -> Glossary:
        """Scoped map decisions apply only to the display records that cited them."""
        scoped = unit.metadata.get("map_glossary_entries", [])
        if not scoped:
            return self
        result = self.merge(Glossary([GlossaryEntry(**row) for row in scoped]))
        result.font_overrides = self.font_overrides
        return result

    def bind_units(self, units: list[TextUnit]) -> None:
        """Stamp enforceable map terms for the shared reuse gate and cache identity."""
        base_auto: Glossary | None = None
        base_sig = ""
        if self._has_auto_entries:
            base_auto = Glossary(
                [e for e in self.entries if e.note.startswith("auto:") and self.exact.get(e.source.lower()) == e.target]
            )
            base_sig = hashlib.sha256(
                json.dumps([(e.source, e.target) for e in self.entries], ensure_ascii=False).encode()
            ).hexdigest()[:20]

        for unit in units:
            scoped = unit.metadata.get("map_glossary_entries")
            if not scoped:
                if base_auto is None or not base_auto.entries:
                    unit.metadata.pop("required_map_terms", None)
                    unit.metadata.pop("glossary_context", None)
                    continue
                auto = base_auto
                signature = base_sig
            else:
                effective = self.for_unit(unit)
                auto = Glossary(
                    [e for e in effective.entries if e.note.startswith("auto:") and effective.exact.get(e.source.lower()) == e.target]
                )
                signature = hashlib.sha256(
                    json.dumps([(e.source, e.target) for e in effective.entries], ensure_ascii=False).encode()
                ).hexdigest()[:20]
            _, mapping = auto._mask_glossary(unit.source_text)
            targets = sorted(set(mapping.values()))
            if targets:
                unit.metadata["required_map_terms"] = targets
                unit.metadata["glossary_context"] = signature
            else:
                unit.metadata.pop("required_map_terms", None)
                unit.metadata.pop("glossary_context", None)

    def exact_match(self, text: str) -> str | None:
        return self.exact.get(text.strip().lower())

    def has_entry(self, source: str) -> bool:
        """True when the exact (case-insensitive) source is a glossary term."""

        return source.strip().lower() in self.exact

    def mask_terms(self, text: str) -> tuple[str, dict[str, str]]:
        """Mask icons, glossary terms, then player/author names, as {termN} tokens."""

        masked, fixed, lexical, _sources = self.mask_terms_classified(text)
        return masked, {**fixed, **lexical}

    @staticmethod
    def is_movable_lexical_entry(entry: GlossaryEntry) -> bool:
        """True iff an entry is a non-name auto map term eligible to reorder inside a same-style run.

        Manual/builtin glossary entries, character/person names (``:name`` or
        gamertag shape), and icons remain strictly slot-bound.
        """
        if not entry.note.startswith("auto:") or ":name" in entry.note:
            return False
        if mask_names(entry.source, lambda _word: False)[1]:
            return False
        return True

    def mask_terms_classified(self, text: str) -> tuple[str, dict[str, str], dict[str, str], dict[str, str]]:
        """Mask slot-bound tokens separately from movable auto lexical map terms.

        Returns ``(masked, fixed_map, movable_lexical_map, movable_lexical_sources)``
        where ``fixed_map`` holds icons, names, preserved/case-locked terms, and
        manual/builtin terms (all strictly slot-bound), while
        ``movable_lexical_map`` holds ONLY translated auto lexical terms that
        ``run_required_map_terms`` enforces at the movable-run transaction level.
        """

        icons: dict[str, str] = {}
        pattern = self.font_overrides.pattern() if self.font_overrides else None
        working = text
        if pattern is not None and text:
            index = 0

            def swap(match: re.Match[str]) -> str:
                nonlocal index
                token = f"{{term{index}}}"
                while token in text:
                    index += 1
                    token = f"{{term{index}}}"
                icons[token] = match.group(0)
                index += 1
                return token

            working = pattern.sub(swap, text)
        masked, fixed_glossary, movable_lexical, movable_sources = self._mask_glossary_classified(working)
        masked, names = mask_names(masked, self.has_entry)
        return masked, {**icons, **fixed_glossary, **names}, movable_lexical, movable_sources

    def run_term_breakdown(self, text: str) -> tuple[dict[str, str], dict[str, str]]:
        """Return ``(fixed_glossary_map, movable_lexical_map)`` using the exact
        same icon-first masking order as ``mask_terms_classified``."""
        pattern = self.font_overrides.pattern() if self.font_overrides else None
        working = text
        if pattern is not None and text:
            index = 0

            def swap(_match: re.Match[str]) -> str:
                nonlocal index
                token = f"{{term{index}}}"
                while token in text:
                    index += 1
                    token = f"{{term{index}}}"
                index += 1
                return token

            working = pattern.sub(swap, text)
        _masked, fixed_glossary, movable_lexical, _sources = self._mask_glossary_classified(working)
        return fixed_glossary, movable_lexical

    def _mask_icons_and_terms(self, text: str) -> tuple[str, dict[str, str]]:
        """Mask pack-redrawn icon characters, then glossary terms, as {termN} tokens."""

        pattern = self.font_overrides.pattern() if self.font_overrides else None
        if pattern is None or not text:
            return self._mask_glossary(text)
        icons: dict[str, str] = {}
        index = 0

        def swap(match: re.Match[str]) -> str:
            nonlocal index
            token = f"{{term{index}}}"
            while token in text:
                index += 1
                token = f"{{term{index}}}"
            icons[token] = match.group(0)
            index += 1
            return token

        masked = pattern.sub(swap, text)
        if not icons:
            return self._mask_glossary(text)
        masked, mapping = self._mask_glossary(masked)
        return masked, {**icons, **mapping}

    def _mask_glossary(self, text: str) -> tuple[str, dict[str, str]]:
        masked, fixed_map, movable_map, _sources = self._mask_glossary_classified(text)
        return masked, {**fixed_map, **movable_map}

    def _mask_glossary_classified(
        self, text: str
    ) -> tuple[str, dict[str, str], dict[str, str], dict[str, str]]:
        """Replace highest-priority term occurrences with immutable {termN} tokens.

        The tokens match PLACEHOLDER_RE so every downstream guard (placeholder
        preservation, structural token validation) treats them like mandatory
        markers: the model cannot drop, duplicate or rewrite them unnoticed.
        Overlapping terms resolve by priority at each position: the highest
        priority entry that starts at a position wins.
        """

        fixed_mapping: dict[str, str] = {}
        movable_mapping: dict[str, str] = {}
        movable_sources: dict[str, str] = {}
        pieces: list[str] = []
        cursor = 0
        index = 0
        for start, end, entry in self.term_spans(text):
            pieces.append(text[cursor:start])
            token = f"{{term{index}}}"
            while token in text:
                index += 1
                token = f"{{term{index}}}"
            pieces.append(token)
            if self.is_movable_lexical_entry(entry) and self.exact.get(entry.source.lower()) == entry.target:
                movable_mapping[token] = entry.target
                movable_sources[token] = text[start:end]
            else:
                fixed_mapping[token] = entry.target
            cursor = end
            index += 1
        if not fixed_mapping and not movable_mapping:
            return text, fixed_mapping, movable_mapping, movable_sources
        pieces.append(text[cursor:])
        return "".join(pieces), fixed_mapping, movable_mapping, movable_sources

    @staticmethod
    def restore_terms(text: str, mapping: dict[str, str]) -> str:
        """Substitute the immutable tokens back to their glossary targets."""

        restored = text
        for token, target in mapping.items():
            restored = restored.replace(token, target)
        return restored

    def apply_terms(self, text: str) -> str:
        translated = text
        for entry in self.entries:
            if re.fullmatch(r"[A-Za-z0-9 ]+", entry.source):
                pattern = re.compile(rf"\b{re.escape(entry.source)}\b")
                translated = pattern.sub(entry.target, translated)
            else:
                translated = translated.replace(entry.source, entry.target)
        return translated

    def _ensure_span_index(self) -> None:
        if self._compiled_spans_ready:
            return
        if not self.entries:
            self._compiled_spans_ready = True
            return

        candidates: list[GlossaryEntry] = []
        for entry in reversed(self.entries):
            source = entry.source
            if not source or len(source) < 2:
                continue
            if source == "End" and "dimension" in (entry.note or "").lower():
                # Dimension End must not mask ordinary narrative "end".
                continue
            candidates.append(entry)
        if not candidates:
            self._compiled_spans_ready = True
            return

        # Highest priority wins at each position; ties resolve to the longest
        # source so a more specific phrase is not shadowed by its prefix.
        candidates.sort(key=lambda entry: (-entry.priority, -len(entry.source)))

        word_index: dict[str, list[tuple[int, GlossaryEntry, bool, str, int]]] = {}
        fallback_patterns: list[str] = []
        fallback_branches: list[tuple[int, GlossaryEntry]] = []

        for rank, entry in enumerate(candidates):
            source = entry.source
            case_insensitive = entry.note.startswith("auto:") and ":case" not in entry.note
            if _ASCII_WORD_TERM_RE.match(source):
                first_word = source.split(" ", 1)[0].lower()
                cmp_text = source.lower() if case_insensitive else source
                word_index.setdefault(first_word, []).append((rank, entry, case_insensitive, cmp_text, len(source)))
            else:
                if re.fullmatch(r"[A-Za-z0-9 ]+", source):
                    pattern = rf"\b{re.escape(source)}\b"
                else:
                    pattern = re.escape(source)
                if case_insensitive:
                    pattern = f"(?i:{pattern})"
                fallback_patterns.append(f"({pattern})")
                fallback_branches.append((rank, entry))

        self._sorted_candidates = candidates
        self._word_index = word_index
        self._fallback_branches = fallback_branches
        self._fallback_regex = re.compile("|".join(fallback_patterns)) if fallback_patterns else None
        self._compiled_spans_ready = True

    def _ensure_full_regex(self) -> re.Pattern[str] | None:
        if self._full_regex_ready:
            return self._full_regex
        self._ensure_span_index()
        if not self._sorted_candidates:
            self._full_regex_ready = True
            return None
        patterns: list[str] = []
        for entry in self._sorted_candidates:
            source = entry.source
            if re.fullmatch(r"[A-Za-z0-9 ]+", source):
                pattern = rf"\b{re.escape(source)}\b"
            else:
                pattern = re.escape(source)
            if entry.note.startswith("auto:") and ":case" not in entry.note:
                pattern = f"(?i:{pattern})"
            patterns.append(f"({pattern})")
        self._full_regex = re.compile("|".join(patterns))
        self._full_regex_ready = True
        return self._full_regex

    def term_spans(self, text: str) -> Iterator[tuple[int, int, GlossaryEntry]]:
        """Yield non-overlapping glossary matches using the masking precedence."""
        if not text or not self.entries:
            return
        self._ensure_span_index()
        if not self._word_index and self._fallback_regex is None:
            return

        # Non-ASCII inputs may contain Unicode case-folding equivalents (e.g.
        # 'ſ' / 'İ' / 'ı') where str.lower() diverges from Python's (?i:...)
        # engine; use the lazily cached full regex for exact equivalence.
        if not text.isascii():
            full_regex = self._ensure_full_regex()
            if full_regex is None:
                return
            for match in full_regex.finditer(text):
                yield match.start(), match.end(), self._sorted_candidates[match.lastindex - 1]
            return

        matches: list[tuple[int, int, int, GlossaryEntry]] = []
        text_len = len(text)

        if self._word_index:
            for token_match in _WORD_TOKEN_RE.finditer(text):
                bucket = self._word_index.get(token_match.group(0).lower())
                if not bucket:
                    continue
                start = token_match.start()
                for rank, entry, case_insensitive, cmp_text, length in bucket:
                    end = start + length
                    if end > text_len:
                        continue
                    if end < text_len and _is_word_char(text[end]):
                        continue
                    if case_insensitive:
                        if text[start:end].lower() != cmp_text:
                            continue
                    elif text[start:end] != cmp_text:
                        continue
                    matches.append((start, rank, end, entry))
                    # Bucket is ordered by ascending rank: first match at this
                    # start wins over any lower-ranked Bucket-1 match here.
                    break

        if self._fallback_regex is not None:
            pos = 0
            while pos < text_len:
                match = self._fallback_regex.search(text, pos)
                if match is None:
                    break
                rank, entry = self._fallback_branches[match.lastindex - 1]
                matches.append((match.start(), rank, match.end(), entry))
                pos = match.start() + 1

        if not matches:
            return
        matches.sort(key=lambda item: (item[0], item[1]))
        cursor = 0
        for start, _rank, end, entry in matches:
            if start < cursor:
                continue
            yield start, end, entry
            cursor = end
