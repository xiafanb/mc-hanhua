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


class Glossary:
    def __init__(self, entries: list[GlossaryEntry] | None = None) -> None:
        self.entries = sorted(entries or [], key=lambda entry: entry.priority)
        # Entries are sorted by priority ascending, so for a duplicated source
        # the LATER entry (higher priority) wins in the exact map. This is the
        # observable precedence: user glossary > existing zh_cn pairs > builtin.
        self.exact = {entry.source.lower(): entry.target for entry in self.entries}
        self.font_overrides: FontOverrides | None = None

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
        for unit in units:
            effective = self.for_unit(unit)
            auto = Glossary([e for e in effective.entries if e.note.startswith("auto:")
                             and effective.exact.get(e.source.lower()) == e.target])
            _, mapping = auto._mask_glossary(unit.source_text)
            targets = sorted(set(mapping.values()))
            if targets:
                unit.metadata["required_map_terms"] = targets
                signature = json.dumps([(e.source, e.target) for e in effective.entries], ensure_ascii=False)
                unit.metadata["glossary_context"] = hashlib.sha256(signature.encode()).hexdigest()[:20]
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

        masked, mapping = self._mask_icons_and_terms(text)
        masked, names = mask_names(masked, self.has_entry)
        return masked, {**mapping, **names}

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
        """Replace highest-priority term occurrences with immutable {termN} tokens.

        The tokens match PLACEHOLDER_RE so every downstream guard (placeholder
        preservation, structural token validation) treats them like mandatory
        markers: the model cannot drop, duplicate or rewrite them unnoticed.
        Overlapping terms resolve by priority at each position: the highest
        priority entry that starts at a position wins.
        """

        mapping: dict[str, str] = {}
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
            mapping[token] = entry.target
            cursor = end
            index += 1
        if not mapping:
            return text, mapping
        pieces.append(text[cursor:])
        return "".join(pieces), mapping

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

    def term_spans(self, text: str) -> Iterator[tuple[int, int, GlossaryEntry]]:
        """Yield non-overlapping glossary matches using the masking precedence."""
        if not text or not self.entries:
            return
        branches: list[tuple[GlossaryEntry, str]] = []
        for entry in reversed(self.entries):
            source = entry.source
            if not source or len(source) < 2:
                continue
            if source == "End" and "dimension" in (entry.note or "").lower():
                # Dimension End must not mask ordinary narrative "end".
                continue
            if re.fullmatch(r"[A-Za-z0-9 ]+", source):
                pattern = rf"\b{re.escape(source)}\b"
            else:
                pattern = re.escape(source)
            if entry.note.startswith("auto:"):
                pattern = f"(?i:{pattern})"
            branches.append((entry, pattern))
        if not branches:
            return
        # Highest priority wins at each position; ties resolve to the longest
        # source so a more specific phrase is not shadowed by its prefix.
        # Sort before compiling: match.lastindex indexes the pattern's groups.
        branches.sort(key=lambda item: (-item[0].priority, -len(item[0].source)))
        combined = re.compile("|".join(f"({pattern})" for _entry, pattern in branches))
        for match in combined.finditer(text):
            yield match.start(), match.end(), branches[match.lastindex - 1][0]
