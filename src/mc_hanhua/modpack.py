"""Modpack resource-pack localization engine (Phase 1: read-only scan + incremental zh_cn resource pack).

This module deliberately stays decoupled from the map/directory in-place
write-back pipeline:
- Never modifies or repacks input JARs (preserves JAR signatures and avoids
  copying multi-gigabyte modpack instances).
- Streams language files directly from ``mods/*.jar`` (including nested
  Jar-in-Jar ``META-INF/jars/*.jar`` up to depth 2), ``kubejs/assets/*/lang/``,
  and existing Chinese resource packs.
- Aggregates keys across JARs by ``(modid, key)``, protects existing valid
  Chinese, skips conflicting English definitions, and outputs an incremental
  Minecraft Java resource pack ``.zip`` with ``pack.mcmeta``.
- Enforces the shared ``quality.validate_reuse`` gate chained with
  ``validate_mod_format_tokens`` across every candidate source (cache, CFPA,
  AI, manual revisions, retry carry-overs, and final ZIP audit).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any

from .audit import AuditBlockedError
from .cost import SpendingLimit
from .diagnostics import write_failure_log
from .events import EventSink, set_current_sink, user_logs_disabled
from .glossary import Glossary
from .memory import TranslationMemory
from .mod_assets import ModAssetLibrary, sha256_bytes
from .models import (
    GlossaryEntry,
    ModCoverageEntry,
    RiskLevel,
    ScanResult,
    TextUnit,
    TranslationReport,
)
from .modpack_books import (
    FORMAT_FTBQUESTS_SNBT,
    FORMAT_PATCHOULI_JSON,
    GENERATED_PACK_MARKER_FILE,
    PATCHOULI_PATH_RE,
    FtbQuestsInventory,
    FtbRenderedOutputs,
    PatchouliInventory,
    attach_quest_context_hints,
    audit_ftbquests_in_zip,
    audit_patchouli_in_zip,
    build_ftbquests_outputs,
    build_patchouli_zh_json,
    detect_ftbquests_dir,
    is_self_generated_resourcepack_zip,
    scan_ftbquests,
    scan_patchouli_books,
    validate_ftbquest_tokens,
    validate_patchouli_macros,
)
from .official_terms import OfficialTermIndex
from .policy import apply_unit_policy, should_send_to_ai
from .quality import (
    FORMAT_CODE_RE,
    INTENTIONAL_KEEP,
    MEMORY_DB_FILENAME,
    quality_memory_context,
    unit_outcome_status,
    validate_reuse,
)
from .reporting import write_html_report, write_json_report
from .retry import RetryPlan
from .task_records import unit_key
from .translator import (
    GlossaryOnlyTranslator,
    OpenAICompatibleTransport,
    RunCostLedger,
    TranslationPaused,
    TranslatorProvider,
    translator_from_env,
)
from .utils import (
    detect_risk,
    looks_like_chinese_translation,
    looks_translatable,
    stable_id,
)

TASK_KIND_MODPACK_RESOURCEPACK = "modpack_resourcepack"

LANG_JSON_RE = re.compile(r"^assets/([^/]+)/lang/(en_us|zh_cn)\.json$", re.IGNORECASE)
NAMING_KEY_PREFIXES = (
    "item.",
    "block.",
    "entity.",
    "fluid.",
    "fluid_type.",
    "biome.",
    "effect.",
    "enchantment.",
    "material.",
)
# Conservative single-pass left-to-right tokenizer for Java-style format tokens.
# Matches ``%%`` first so ``%%s`` is tokenized as ``%%`` + literal ``s``, never ``%s``.
# Indexed and unindexed branches share the exact same Java argument-consuming
# conversion set ``[bBhHsScCdoxXeEfgGaA]``; space flag is omitted to avoid
# false positives on prose like "100% speed".
_JAVA_CONV_CHARS = "bBhHsScCdoxXeEfgGaA"
_MOD_FMT_TOKEN_RE = re.compile(
    r"%%"
    rf"|%\d+\$[+\-0#(,]*\d*(?:\.\d+)?[{_JAVA_CONV_CHARS}]"
    rf"|%[+\-0#(,]*\d*(?:\.\d+)?[{_JAVA_CONV_CHARS}]"
)

# Conservative modpack technical-value patterns that should never be sent to AI
# (e.g. Create flap-display cycles, unit-only labels like "mB" / "12 RPM" / "%s FE",
# glued single-letter formatters like "%1$sy", pure coordinate templates, slash
# command usage lines, lowerCamelCase code identifiers, and modifier-key combos).
_GLUED_SINGLE_LETTER_FMT_RE = re.compile(
    rf"^%\d*\$?[+\-0#(,]*\d*(?:\.\d+)?[{_JAVA_CONV_CHARS}][A-Za-z]$"
)
_LOWER_CAMEL_IDENT_RE = re.compile(r"^[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+$")
_FILENAME_TEMPLATE_RE = re.compile(
    r"^[A-Za-z0-9_.-]*<[A-Za-z0-9_.-]+>[A-Za-z0-9_.-]*\.[A-Za-z]{2,5}$"
)
_CYCLE_TOKEN_RE = re.compile(r"^[A-Za-z0-9#+-]{1,2}$")
_MODPACK_UNIT_TOKENS = frozenset(
    {
        "rpm",
        "fe",
        "rf",
        "eu",
        "mb",
        "mj",
        "su",
        "b",
        "kb",
        "gb",
        "tb",
        "hz",
        "khz",
        "mhz",
        "fps",
        "tps",
        "l",
        "emc",
    }
)
# Unambiguous keyboard modifiers (non-verbs) vs full modifier set (including "shift"
# which may be an English verb outside explicit keybind/combo contexts).
_UNAMBIGUOUS_MODIFIER_KEYS = frozenset({"ctrl", "alt", "cmd", "meta"})
_MODIFIER_KEY_TOKENS = frozenset({"ctrl", "alt", "shift", "cmd", "meta", "super"})
_KEYBIND_KEY_HINTS = ("keybind", "modifier", ".key.", "hotkey")
_REUSED_ORIGINS = frozenset({"cfpa", "memory", "glossary", "official", "retry", "canonical"})


def _is_non_translatable_mod_lang(key: str, value: str) -> bool:
    """Return True when a mod language entry is purely technical/symbolic."""

    if key.startswith(("argument.id.", "jukebox_song.")) or not looks_translatable(value):
        return True
    stripped = value.strip()
    if not stripped:
        return True
    key_lower = key.lower()

    # 1. Semicolon-delimited display cycles / musical notes / unit cycles
    #    (e.g. " ;A;B;C...;Z", "F#;F;E;D#;...", "mB;B ", " ;K;M").
    #    Require universal unit tokens, >=4 short symbols/notes, or an explicit
    #    ".cycles." key so 2-3 item UI choices like "Yes;No", "On;Off", "OK;No;"
    #    are never misclassified as display cycles.
    if ";" in value and "\n" not in value:
        parts = [part.strip() for part in value.split(";")]
        non_empty = [part for part in parts if part]
        if len(parts) >= 2 and non_empty:
            if all(part.lower() in _MODPACK_UNIT_TOKENS for part in non_empty):
                return True
            if (len(non_empty) >= 4 or (".cycles." in key_lower and len(non_empty) >= 2)) and all(
                _CYCLE_TOKEN_RE.fullmatch(part) for part in non_empty
            ):
                return True

    # 2. Slash-command usage templates (e.g. "/ftbquests export_rewards_to_chest <reward_table>").
    if stripped.startswith("/") and "\n" not in stripped:
        tokens = stripped.split()
        if (
            tokens
            and re.fullmatch(r"/[a-z0-9_.:-]+", tokens[0], re.IGNORECASE)
            and all(re.fullmatch(r"[<>[\]|a-z0-9_.:/-]+", tok, re.IGNORECASE) for tok in tokens[1:])
        ):
            return True

    # 3. Filename patterns containing angle-bracket placeholders with an extension (e.g. "crash-<latest>.txt").
    if _FILENAME_TEMPLATE_RE.fullmatch(stripped):
        return True

    # 4. Strict lowerCamelCase code identifiers (e.g. "tickTime", "modId").
    if len(stripped) >= 4 and _LOWER_CAMEL_IDENT_RE.fullmatch(stripped):
        return True

    # 5. Format token glued directly to a single unit/axis letter (e.g. "%1$sy").
    if _GLUED_SINGLE_LETTER_FMT_RE.fullmatch(stripped):
        return True

    # 6. Inspect remaining ASCII words after removing format tokens and § codes.
    has_fmt = bool(_MOD_FMT_TOKEN_RE.search(stripped))
    no_fmt = FORMAT_CODE_RE.sub("", _MOD_FMT_TOKEN_RE.sub(" ", stripped))
    words = re.findall(r"[A-Za-z]+", no_fmt)
    if not words:
        return True

    # 6a. Pure coordinate / multiplier symbols around placeholders (e.g. "> %1$s x%2$s", "X%s Y%s Z%s ").
    if has_fmt and all(w in {"X", "Y", "Z", "x", "y", "z"} for w in words):
        return True

    # 6b. Pure universal unit expressions (e.g. "mB", "12 RPM", "%s RPM", "%smB", "%s / %s mB", "%s FE", "%s L").
    if not re.search(r"[.?!]", no_fmt) and all(w.lower() in _MODPACK_UNIT_TOKENS for w in words):
        # Do not filter a bare single letter like "L" or "B" unless paired with a number or placeholder.
        if len(words) == 1 and len(words[0]) == 1 and not (has_fmt or any(ch.isdigit() for ch in no_fmt)):
            return False
        return True

    # 6c. Pure modifier-key combo templates with placeholders (e.g. "Alt %s", "Ctrl Shift %s", "ALT + %s").
    #     Ambiguous single words like "Shift %s" require explicit keybind key context or "+" combo syntax.
    if has_fmt and not re.search(r"[.?!]", no_fmt) and all(w.lower() in _MODIFIER_KEY_TOKENS for w in words):
        if (
            len(words) >= 2
            or "+" in no_fmt
            or any(hint in key_lower for hint in _KEYBIND_KEY_HINTS)
            or all(w.lower() in _UNAMBIGUOUS_MODIFIER_KEYS for w in words)
        ):
            return True

    return False


def _modpack_base_glossary() -> Glossary:
    """Builtin MC glossary tailored for modpacks without ambiguous bare ``End``."""

    entries = [e for e in Glossary.builtin().entries if e.source.lower() != "end"]
    entries.append(GlossaryEntry("The End", "末地", "Minecraft dimension", 10))
    return Glossary(entries=entries)

# Official Minecraft Java resource pack_format table (1.18 - 1.21.5).
_MC_PACK_FORMATS: list[tuple[tuple[int, int, int], int]] = [
    ((1, 21, 5), 55),
    ((1, 21, 4), 46),
    ((1, 21, 2), 42),
    ((1, 21, 0), 34),
    ((1, 20, 5), 32),
    ((1, 20, 3), 22),
    ((1, 20, 2), 18),
    ((1, 20, 0), 15),
    ((1, 19, 4), 13),
    ((1, 19, 3), 12),
    ((1, 19, 0), 9),
    ((1, 18, 0), 8),
]

_STOP_GLOSSARY_WORDS = frozenset(
    {
        "air",
        "all",
        "and",
        "any",
        "back",
        "base",
        "block",
        "book",
        "box",
        "button",
        "case",
        "core",
        "default",
        "door",
        "down",
        "drop",
        "dust",
        "empty",
        "end",
        "fire",
        "fluid",
        "frame",
        "fuel",
        "gate",
        "glass",
        "gold",
        "hand",
        "head",
        "help",
        "home",
        "info",
        "input",
        "iron",
        "item",
        "key",
        "left",
        "level",
        "light",
        "line",
        "link",
        "list",
        "lock",
        "log",
        "map",
        "menu",
        "mode",
        "name",
        "next",
        "none",
        "note",
        "off",
        "open",
        "ore",
        "output",
        "pack",
        "page",
        "part",
        "path",
        "pipe",
        "plate",
        "play",
        "point",
        "port",
        "power",
        "red",
        "reset",
        "right",
        "ring",
        "rod",
        "root",
        "sand",
        "save",
        "scale",
        "seed",
        "set",
        "side",
        "sign",
        "slot",
        "slot",
        "snow",
        "sound",
        "speed",
        "start",
        "state",
        "step",
        "stick",
        "stone",
        "stop",
        "tank",
        "table",
        "tag",
        "task",
        "team",
        "text",
        "tile",
        "time",
        "title",
        "tool",
        "top",
        "tree",
        "type",
        "unit",
        "user",
        "value",
        "view",
        "wall",
        "water",
        "wood",
        "wool",
        "work",
        "world",
    }
)


@dataclass(slots=True)
class ModpackDetection:
    kind: str  # "modpack_instance" | "mods_folder" | "manifest_only_archive" | "other"
    mc_version: str = ""
    pack_format: int = 34
    supported_formats: tuple[int, int] | None = None
    mod_count: int = 0
    source_type: str = ""  # "curseforge" | "modrinth" | "instance" | "mods" | ""
    has_ftbquests: bool = False
    message: str = ""

    @property
    def is_modpack_resourcepack(self) -> bool:
        return self.kind in {"modpack_instance", "mods_folder"}


@dataclass(slots=True)
class ModpackLangRecord:
    modid: str
    key: str
    en_text: str
    sources: list[str] = field(default_factory=list)
    nested_only: bool = False
    existing_zh: str = ""
    existing_zh_sources: list[str] = field(default_factory=list)
    zh_ambiguous: bool = False
    state: str = "pending"  # "protected" | "pending" | "same_as_en" | "conflict" | "filtered"
    conflict_detail: str = ""


@dataclass(slots=True)
class ModpackInventory:
    root: Path
    detection: ModpackDetection
    fingerprint: str
    top_jars: int = 0
    nested_jars: int = 0
    signed_jars: list[str] = field(default_factory=list)
    records: dict[tuple[str, str], ModpackLangRecord] = field(default_factory=dict)
    mod_en_maps: dict[str, dict[str, str]] = field(default_factory=dict)
    mod_zh_maps: dict[str, dict[str, str]] = field(default_factory=dict)
    mod_sources: dict[str, list[str]] = field(default_factory=dict)
    cross_mod_key_collisions: list[dict[str, Any]] = field(default_factory=list)
    patchouli: PatchouliInventory = field(default_factory=PatchouliInventory)
    ftbquests: FtbQuestsInventory = field(default_factory=FtbQuestsInventory)
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)


def _parse_mc_version(version: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


_MAX_KNOWN_MC_VERSION = (1, 21, 5)
_MIN_KNOWN_MC_VERSION = (1, 18, 0)


def pack_format_for_version(mc_version: str) -> tuple[int, tuple[int, int] | None]:
    parsed = _parse_mc_version(mc_version)
    if parsed is None:
        return 34, None
    for threshold, fmt in _MC_PACK_FORMATS:
        if parsed >= threshold:
            supported = (fmt, fmt) if fmt >= 18 else None
            return fmt, supported
    return 8, None


def _version_compatibility_note(mc_version: str, pack_format: int) -> str:
    parsed = _parse_mc_version(mc_version)
    if parsed is None:
        return f"未检测到 Minecraft 版本，资源包默认使用 pack_format={pack_format}，跨版本兼容性未实测保证。"
    if parsed > _MAX_KNOWN_MC_VERSION or parsed < _MIN_KNOWN_MC_VERSION:
        return f"检测到 MC {mc_version} 超出已登记版本表（1.18–1.21.5），已回退使用 pack_format={pack_format}，不保证完全兼容。"
    return ""


def _detect_mc_version_in_dir(root: Path) -> str:
    # 1. CurseForge manifest.json in instance root
    manifest = root / "manifest.json"
    if manifest.is_file():
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8-sig"))
            ver = str(((payload.get("minecraft") or {}).get("version")) or "").strip()
            if _parse_mc_version(ver):
                return ver
        except (OSError, ValueError, AttributeError):
            pass

    # 2. HMCL / PCL / vanilla version JSON named <dir>.json
    version_json = root / f"{root.name}.json"
    if version_json.is_file():
        try:
            payload = json.loads(version_json.read_text(encoding="utf-8-sig"))
            for patch in payload.get("patches") or []:
                if isinstance(patch, dict) and patch.get("id") == "game" and patch.get("version"):
                    ver = str(patch["version"]).strip()
                    if _parse_mc_version(ver):
                        return ver
            for key in ("inheritsFrom", "assets", "id"):
                val = str(payload.get(key) or "").strip()
                match = re.search(r"(1\.\d+(?:\.\d+)?)", val)
                if match:
                    return match.group(1)
        except (OSError, ValueError, AttributeError):
            pass

    # 3. Prism / MultiMC mmc-pack.json (same dir or parent dir)
    for candidate in (root / "mmc-pack.json", root.parent / "mmc-pack.json"):
        if candidate.is_file():
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
                for comp in payload.get("components") or []:
                    if isinstance(comp, dict) and comp.get("uid") == "net.minecraft" and comp.get("version"):
                        ver = str(comp["version"]).strip()
                        if _parse_mc_version(ver):
                            return ver
            except (OSError, ValueError, AttributeError):
                pass

    # 4. modpack.cfg / instance.cfg / folder name fallback
    match = re.search(r"(1\.\d+(?:\.\d+)?)", root.name)
    if match:
        return match.group(1)
    return ""


def detect_modpack_input(path: Path) -> ModpackDetection:
    """Classify *path* as a modpack instance, mods folder, manifest-only archive, or other."""

    path = Path(path)
    if not path.exists():
        return ModpackDetection(kind="other")

    if path.is_file():
        if path.suffix.lower() not in {".zip", ".mrpack"} or not zipfile.is_zipfile(path):
            return ModpackDetection(kind="other")
        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                has_mod_jars = any(
                    n.lower().endswith(".jar") and ("mods/" in n.lower() or n.lower().startswith("mods/"))
                    for n in names
                )
                if has_mod_jars:
                    return ModpackDetection(kind="other")
                for name in names:
                    low = name.lower().strip("/")
                    if low == "manifest.json":
                        payload = json.loads(zf.read(name).decode("utf-8-sig"))
                        if isinstance(payload, dict) and payload.get("manifestType") == "minecraftModpack":
                            mc_ver = str(((payload.get("minecraft") or {}).get("version")) or "")
                            files = payload.get("files")
                            mod_count = len(files) if isinstance(files, list) else 0
                            fmt, sup = pack_format_for_version(mc_ver)
                            ver_label = f"（MC {mc_ver}）" if mc_ver else ""
                            return ModpackDetection(
                                kind="manifest_only_archive",
                                mc_version=mc_ver,
                                pack_format=fmt,
                                supported_formats=sup,
                                mod_count=mod_count,
                                source_type="curseforge",
                                message=(
                                    f"检测到这是 CurseForge 清单型整合包{ver_label}，仅包含 {mod_count} 个模组的下载清单，"
                                    "不含模组 .jar 本体。请先用启动器（PCL2 / HMCL / Prism / CurseForge）安装为完整游戏目录，"
                                    "再选择安装后的版本目录（包含 mods 文件夹）。"
                                ),
                            )
                    if low == "modrinth.index.json":
                        payload = json.loads(zf.read(name).decode("utf-8-sig"))
                        if isinstance(payload, dict):
                            deps = payload.get("dependencies") or {}
                            mc_ver = str(deps.get("minecraft") or "") if isinstance(deps, dict) else ""
                            files = payload.get("files")
                            mod_count = len(files) if isinstance(files, list) else 0
                            fmt, sup = pack_format_for_version(mc_ver)
                            ver_label = f"（MC {mc_ver}）" if mc_ver else ""
                            return ModpackDetection(
                                kind="manifest_only_archive",
                                mc_version=mc_ver,
                                pack_format=fmt,
                                supported_formats=sup,
                                mod_count=mod_count,
                                source_type="modrinth",
                                message=(
                                    f"检测到这是 Modrinth 清单型整合包{ver_label}，仅包含 {mod_count} 个资源引用，"
                                    "不含模组 .jar 本体。请先用启动器（PCL2 / HMCL / Prism / Modrinth）安装为完整游戏目录，"
                                    "再选择安装后的版本目录（包含 mods 文件夹）。"
                                ),
                            )
        except (OSError, zipfile.BadZipFile, ValueError, UnicodeDecodeError):
            return ModpackDetection(kind="other")
        return ModpackDetection(kind="other")

    # Directory detection: never hijack a Minecraft world save or resource pack.
    if (path / "level.dat").is_file():
        return ModpackDetection(kind="other")

    mods_dir = path / "mods"
    if mods_dir.is_dir():
        jars = [p for p in mods_dir.iterdir() if p.is_file() and p.suffix.lower() == ".jar"]
        if jars:
            mc_ver = _detect_mc_version_in_dir(path)
            fmt, sup = pack_format_for_version(mc_ver)
            has_ftb = detect_ftbquests_dir(path)
            if has_ftb:
                msg = (
                    f"已识别为整合包实例目录（{len(jars)} 个模组 JAR，含 FTB Quests 任务书"
                    + (f"，MC {mc_ver}" if mc_ver else "")
                    + "），将生成单文件汉化覆盖包 .zip（含 resourcepacks/ 与 config/ftbquests/），不修改原目录。"
                )
            else:
                msg = (
                    f"已识别为整合包实例目录（{len(jars)} 个模组 JAR"
                    + (f"，MC {mc_ver}" if mc_ver else "")
                    + "），将生成独立中文汉化资源包，不修改原 JAR。"
                )
            return ModpackDetection(
                kind="modpack_instance",
                mc_version=mc_ver,
                pack_format=fmt,
                supported_formats=sup,
                mod_count=len(jars),
                source_type="instance",
                has_ftbquests=has_ftb,
                message=msg,
            )

    if path.name.lower() == "mods" and not (path / "pack.mcmeta").is_file() and not (path / "datapacks").is_dir():
        jars = [p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".jar"]
        if jars:
            mc_ver = _detect_mc_version_in_dir(path.parent)
            fmt, sup = pack_format_for_version(mc_ver)
            return ModpackDetection(
                kind="mods_folder",
                mc_version=mc_ver,
                pack_format=fmt,
                supported_formats=sup,
                mod_count=len(jars),
                source_type="mods",
                message=f"已识别为模组目录（{len(jars)} 个模组 JAR" + (f"，MC {mc_ver}" if mc_ver else "") + "），将生成独立中文汉化资源包，不修改原 JAR。",
            )

    return ModpackDetection(kind="other")


def suggested_resourcepack_output(input_path: Path) -> Path:
    """Suggest a sibling resource-pack or overlay ZIP path outside *input_path*."""

    resolved = input_path.resolve()
    name = resolved.parent.name if resolved.name.lower() == "mods" else resolved.name
    clean = re.sub(r'[<>:"/\\|?*]+', "_", name).strip() or "modpack"
    if detect_modpack_input(resolved).has_ftbquests:
        return resolved.parent / f"{clean}_zh_cn_overlay.zip"
    return resolved.parent / f"{clean}_zh_cn_resourcepack.zip"


def _split_format_tokens(text: str) -> tuple[int, list[str], list[tuple[int, str]]]:
    """Tokenize format strings into ``(percent_count, ordered_plain, indexed_pairs)``."""

    percent_count = 0
    plain: list[str] = []
    indexed: list[tuple[int, str]] = []
    for tok in _MOD_FMT_TOKEN_RE.findall(text):
        if tok == "%%":
            percent_count += 1
            continue
        if "$" in tok:
            idx_part, spec = tok[1:].split("$", 1)
            indexed.append((int(idx_part), spec))
        else:
            plain.append(tok)
    return percent_count, plain, indexed


def validate_mod_format_tokens(source: str, target: str) -> str | None:
    """Additive format-token gate for modpack language entries.

    Runs strictly *after* ``quality.validate_reuse`` and only adds rejections
    for Java Formatter sequences not covered by the global ``PLACEHOLDER_RE``
    (e.g. ``%%``, ``%.1f``, ``%1$.2f``, ``%02d``). Never relaxes an existing
    rejection.

    Ordering rules:
    - Escaped literal ``%%`` must match exact count.
    - Unindexed (plain) conversions bind positionally in order: reordering
      ``Count %02d, speed %.1f`` into ``速度 %.1f，数量 %02d`` is REJECTED.
    - Rewriting all-plain conversions into explicit 1..N indexed conversions
      is allowed only when every argument index 1..N appears once with the
      exact same conversion spec (and no plain/indexed mixing).
    - Already-indexed conversions preserve their multiset of ``(index, spec)``
      while any co-occurring plain conversions preserve their exact order.
    """

    src_pct, src_plain, src_idx = _split_format_tokens(source)
    tgt_pct, tgt_plain, tgt_idx = _split_format_tokens(target)
    if not (src_pct or src_plain or src_idx or tgt_pct or tgt_plain or tgt_idx):
        return None

    if src_pct != tgt_pct:
        return "mod_format_token"

    if not src_idx:
        # Source has only plain (positional) conversions.
        if not tgt_idx:
            return None if src_plain == tgt_plain else "mod_format_token"
        if tgt_plain:
            # Mixing plain and indexed conversions in target is unsafe.
            return "mod_format_token"
        if len(tgt_idx) != len(src_plain):
            return "mod_format_token"
        seen: set[int] = set()
        for pos, spec in tgt_idx:
            if pos < 1 or pos > len(src_plain) or pos in seen:
                return "mod_format_token"
            seen.add(pos)
            if spec != src_plain[pos - 1][1:]:
                return "mod_format_token"
        return None

    # Source already uses indexed conversions (possibly mixed with plain).
    if src_plain != tgt_plain:
        return "mod_format_token"
    if Counter(src_idx) != Counter(tgt_idx):
        return "mod_format_token"
    return None


def _load_json_dict(raw: bytes) -> dict[str, str] | None:
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return {str(k): v for k, v in payload.items() if isinstance(v, str)}


def _is_valid_existing_zh(source: str, target: str) -> bool:
    if not target or not target.strip():
        return False
    if target == source:
        return False
    unit = apply_unit_policy(
        TextUnit(
            id="probe",
            source_text=source,
            file_path="assets/probe/lang/en_us.json",
            format="json-lang",
            locator="probe",
            context="probe",
            risk_level=RiskLevel(detect_risk(source, "probe")),
        )
    )
    checked = validate_reuse(unit, target)
    if checked.normalized is None or checked.reason is not None:
        return False
    if validate_mod_format_tokens(source, checked.normalized) is not None:
        return False
    return looks_like_chinese_translation(target)


def _iter_jar_lang_entries(
    zf: zipfile.ZipFile,
    jar_label: str,
    *,
    depth: int,
    max_depth: int,
    out_files: list[tuple[str, str, str, bytes, bool]],
    stats: dict[str, Any],
    cancel_event: Event | None = None,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TranslationPaused("已取消整合包扫描。")

    names = sorted(zf.namelist())
    if depth == 0:
        stats["top_jars"] += 1
    else:
        stats["nested_jars"] += 1

    if any(n.startswith("META-INF/") and n.upper().endswith((".SF", ".RSA", ".DSA", ".EC")) for n in names):
        stats["signed_jars"].append(jar_label)

    for name in names:
        if cancel_event is not None and cancel_event.is_set():
            raise TranslationPaused("已取消整合包扫描。")
        match = LANG_JSON_RE.match(name)
        if match:
            modid, lang = match.group(1), match.group(2).lower()
            try:
                raw = zf.read(name)
            except (OSError, KeyError, zipfile.BadZipFile) as exc:
                stats["warnings"].append(f"读取语言文件失败：{jar_label}!/{name} ({exc})")
                continue
            out_files.append((f"{jar_label}!/{name}", modid, lang, raw, depth > 0))
        elif depth < max_depth and name.lower().startswith("meta-inf/jars/") and name.lower().endswith(".jar"):
            try:
                nested_bytes = zf.read(name)
                with zipfile.ZipFile(io.BytesIO(nested_bytes)) as nested_zf:
                    _iter_jar_lang_entries(
                        nested_zf,
                        f"{jar_label}!/{name}",
                        depth=depth + 1,
                        max_depth=max_depth,
                        out_files=out_files,
                        stats=stats,
                        cancel_event=cancel_event,
                    )
            except (OSError, zipfile.BadZipFile, KeyError) as exc:
                stats["warnings"].append(f"跳过损坏的嵌套 JAR：{jar_label}!/{name} ({exc})")


def _self_generated_rp_names(root: Path, exclude_output: Path | None = None) -> set[str]:
    resolved = root.resolve()
    pack_name = resolved.parent.name if resolved.name.lower() == "mods" else resolved.name
    clean = re.sub(r'[<>:"/\\|?*]+', "_", pack_name).strip() or "modpack"
    names = {f"{clean}_zh_cn.zip", f"{clean}_zh_cn_resourcepack.zip"}
    if exclude_output is not None:
        names.add(exclude_output.name)
    return names


def _recompute_mod_coverage(
    mod_coverage: list[ModCoverageEntry],
    inventory: ModpackInventory,
    units: list[TextUnit],
) -> None:
    """Recompute per-mod coverage strictly from current ``json-lang`` unit states.

    Shared by published, withheld, and paused reports so RetryPlan / manual
    overrides / skips never report stale pre-override CFPA counts.
    """

    ai_written_by_mod: Counter[str] = Counter()
    cfpa_written_by_mod: Counter[str] = Counter()
    ai_failed_by_mod: Counter[str] = Counter()
    for unit in units:
        if unit.format != "json-lang":
            continue
        modid = str(unit.metadata.get("modid") or "")
        origin = str(unit.metadata.get("target_origin") or "")
        if unit.final_target is not None and unit.final_target != unit.source_text:
            if origin == "model":
                ai_written_by_mod[modid] += 1
            elif origin == "cfpa":
                cfpa_written_by_mod[modid] += 1
        elif unit_outcome_status(unit) in {"request_failed", "candidate_rejected", "writeback_failed"}:
            ai_failed_by_mod[modid] += 1

    protected_by_mod = Counter(
        m for (m, _), rec in inventory.records.items() if rec.state == "protected"
    )
    pending_by_mod = Counter(
        str(u.metadata.get("modid") or "") for u in units if u.format == "json-lang"
    )
    for entry in mod_coverage:
        prot = protected_by_mod.get(entry.modid, 0)
        cfpa_n = cfpa_written_by_mod.get(entry.modid, 0)
        pend_n = pending_by_mod.get(entry.modid, 0)
        entry.keys_covered = prot + cfpa_n
        entry.keys_ai = ai_written_by_mod.get(entry.modid, 0)
        entry.ai_failures = ai_failed_by_mod.get(entry.modid, 0)
        if pend_n == 0:
            entry.match_type = "existing"
            entry.source = "existing"
        elif cfpa_n > 0 and cfpa_n == pend_n:
            entry.match_type = "full"
            if not entry.source or entry.source == "existing":
                entry.source = "cfpa"
        elif entry.keys_covered > 0:
            entry.match_type = "partial"
            if cfpa_n == 0:
                entry.source = "existing" if prot > 0 else ""
        else:
            entry.match_type = "none"
            entry.source = ""


def _load_self_generated_carryover(
    root: Path,
    exclude_output: Path | None = None,
) -> tuple[dict[tuple[str, str], str], dict[str, dict[str, Any]]]:
    """Read validated fallback candidates from previously installed self-generated resource packs.

    These entries are NOT marked protected (so fresh translations can improve them
    and fingerprints stay unaffected), but if a later run fails to obtain a new
    translation for a key, carrying over the previously published valid entry
    prevents overwriting the installed pack from losing prior translations.
    """

    lang_carryover: dict[tuple[str, str], str] = {}
    patchouli_carryover: dict[str, dict[str, Any]] = {}
    rp_dir = root.resolve() / "resourcepacks"
    if not rp_dir.is_dir():
        return lang_carryover, patchouli_carryover
    self_names = _self_generated_rp_names(root, exclude_output)
    for rp in sorted(rp_dir.iterdir()):
        if not (rp.is_file() and rp.suffix.lower() == ".zip" and zipfile.is_zipfile(rp)):
            continue
        if not is_self_generated_resourcepack_zip(rp, self_names):
            continue
        try:
            with zipfile.ZipFile(rp, "r") as zf:
                for name in sorted(zf.namelist()):
                    lm = LANG_JSON_RE.match(name)
                    if lm and lm.group(2).lower() == "zh_cn":
                        parsed = _load_json_dict(zf.read(name))
                        if parsed:
                            modid = lm.group(1)
                            for k, v in parsed.items():
                                lang_carryover[(modid, k)] = v
                        continue
                    pm = PATCHOULI_PATH_RE.match(name)
                    if pm and pm.group(3).lower() == "zh_cn":
                        try:
                            obj = json.loads(zf.read(name).decode("utf-8-sig"))
                            if isinstance(obj, dict):
                                patchouli_carryover[name] = obj
                        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
                            continue
        except (OSError, zipfile.BadZipFile):
            continue
    return lang_carryover, patchouli_carryover


def _lookup_patchouli_carryover_value(obj: dict[str, Any] | None, locator: str) -> str | None:
    if not isinstance(obj, dict):
        return None
    parts = [p for p in locator.split("/") if p != ""]
    if len(parts) == 1:
        val = obj.get(parts[0])
        return val if isinstance(val, str) else None
    if len(parts) == 3 and parts[0] == "pages" and parts[1].isdigit():
        pages = obj.get("pages")
        idx = int(parts[1])
        if isinstance(pages, list) and 0 <= idx < len(pages) and isinstance(pages[idx], dict):
            val = pages[idx].get(parts[2])
            return val if isinstance(val, str) else None
    return None


def _collect_language_sources(
    root: Path,
    *,
    exclude_output: Path | None = None,
    cancel_event: Event | None = None,
) -> tuple[list[tuple[str, str, str, bytes, bool]], dict[str, Any]]:
    """Stream all language JSON payloads from a modpack instance without extracting JARs."""

    root = root.resolve()
    detection = detect_modpack_input(root)
    if detection.kind == "manifest_only_archive":
        raise ValueError(detection.message)

    mods_dir = root if detection.kind == "mods_folder" else (root / "mods")
    out_files: list[tuple[str, str, str, bytes, bool]] = []
    stats: dict[str, Any] = {
        "top_jars": 0,
        "nested_jars": 0,
        "signed_jars": [],
        "warnings": [],
        "infos": [],
        "detection": detection,
    }

    if mods_dir.is_dir():
        jar_paths = sorted(p for p in mods_dir.iterdir() if p.is_file() and p.suffix.lower() == ".jar")
        for jar_path in jar_paths:
            if cancel_event is not None and cancel_event.is_set():
                raise TranslationPaused("已取消整合包扫描。")
            rel_label = jar_path.relative_to(root).as_posix() if jar_path.is_relative_to(root) else jar_path.name
            try:
                with zipfile.ZipFile(jar_path) as zf:
                    _iter_jar_lang_entries(
                        zf,
                        rel_label,
                        depth=0,
                        max_depth=2,
                        out_files=out_files,
                        stats=stats,
                        cancel_event=cancel_event,
                    )
            except (OSError, zipfile.BadZipFile) as exc:
                stats["warnings"].append(f"跳过损坏的模组 JAR：{rel_label} ({exc})")

    # Loose kubejs/assets/<modid>/lang/{en_us,zh_cn}.json (instance mode only)
    if detection.kind == "modpack_instance":
        kubejs_assets = root / "kubejs" / "assets"
        if kubejs_assets.is_dir():
            for lang_file in sorted(kubejs_assets.glob("*/lang/*.json")):
                lang_stem = lang_file.stem.lower()
                if lang_stem not in {"en_us", "zh_cn"}:
                    continue
                modid = lang_file.parent.parent.name
                try:
                    raw = lang_file.read_bytes()
                except OSError as exc:
                    stats["warnings"].append(f"读取 KubeJS 语言文件失败：{lang_file.relative_to(root).as_posix()} ({exc})")
                    continue
                out_files.append((lang_file.relative_to(root).as_posix(), modid, lang_stem, raw, False))

        # Existing Chinese resource packs in resourcepacks/ (read zh_cn only, skip our own output & self-generated packs)
        rp_dir = root / "resourcepacks"
        excluded_resolved = exclude_output.resolve() if exclude_output is not None else None
        self_rp_names = _self_generated_rp_names(root, exclude_output)
        if rp_dir.is_dir():
            for rp in sorted(rp_dir.iterdir()):
                if excluded_resolved is not None and rp.resolve() == excluded_resolved:
                    continue
                if rp.is_file() and rp.suffix.lower() == ".zip" and zipfile.is_zipfile(rp):
                    if is_self_generated_resourcepack_zip(rp, self_rp_names):
                        continue
                    rel_rp = rp.relative_to(root).as_posix()
                    try:
                        with zipfile.ZipFile(rp) as zf:
                            for name in sorted(zf.namelist()):
                                match = LANG_JSON_RE.match(name)
                                if match and match.group(2).lower() == "zh_cn":
                                    out_files.append((f"{rel_rp}!/{name}", match.group(1), "zh_cn", zf.read(name), False))
                    except (OSError, zipfile.BadZipFile):
                        continue
                elif rp.is_dir():
                    for lang_file in sorted(rp.glob("assets/*/lang/zh_cn.json")):
                        modid = lang_file.parent.parent.name
                        try:
                            out_files.append((lang_file.relative_to(root).as_posix(), modid, "zh_cn", lang_file.read_bytes(), False))
                        except OSError:
                            continue

    return out_files, stats


def _compute_modpack_fingerprint(
    detection: ModpackDetection,
    out_files: list[tuple[str, str, str, bytes, bool]],
    patchouli_inv: PatchouliInventory,
    ftb_inv: FtbQuestsInventory,
) -> str:
    digest = hashlib.sha256()
    digest.update(b"modpack-resourcepack-fp-v1\n")
    digest.update(f"mc:{detection.mc_version}\n".encode())
    for source_label, modid, lang, raw, nested in sorted(out_files, key=lambda item: (item[0], item[1], item[2])):
        norm = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
        norm = norm.replace(b"\r\n", b"\n")
        digest.update(f"{source_label}\0{modid}\0{lang}\0{int(nested)}\0{sha256_bytes(norm)}\n".encode())
    if patchouli_inv.fingerprint_entries or ftb_inv.present:
        digest.update(b"modpack-books-v1\n")
        digest.update(f"ftb:{int(ftb_inv.present)}:{ftb_inv.mode}\n".encode())
        for label, raw in sorted(
            [*patchouli_inv.fingerprint_entries, *ftb_inv.fingerprint_entries],
            key=lambda item: item[0],
        ):
            norm = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
            norm = norm.replace(b"\r\n", b"\n")
            digest.update(f"{label}\0{sha256_bytes(norm)}\n".encode())
    return digest.hexdigest()


def modpack_input_fingerprint(path: Path, *, exclude_output: Path | None = None) -> str:
    """Stable content fingerprint covering language, Patchouli, and FTB Quests inputs.

    Ignores runtime files like ``logs/``, ``saves/``, ``options.txt``, and
    ``crash-reports/`` so launching Minecraft never invalidates cache or resume.
    Preserves exact Phase 1 SHA-256 when a modpack has no Patchouli books and no
    ``config/ftbquests/quests/`` directory.
    """

    root = Path(path).resolve()
    out_files, stats = _collect_language_sources(root, exclude_output=exclude_output)
    detection: ModpackDetection = stats["detection"]
    is_instance = detection.kind == "modpack_instance"
    self_rp_names = _self_generated_rp_names(root, exclude_output)
    patchouli_inv = scan_patchouli_books(
        root,
        is_instance=is_instance,
        exclude_output=exclude_output,
        exclude_self_generated_names=self_rp_names,
    )
    ftb_inv = scan_ftbquests(root) if is_instance else FtbQuestsInventory()
    return _compute_modpack_fingerprint(detection, out_files, patchouli_inv, ftb_inv)


def scan_modpack_languages(
    path: Path,
    *,
    exclude_output: Path | None = None,
    cancel_event: Event | None = None,
) -> tuple[ScanResult, ModpackInventory]:
    """Read-only streaming scan producing an aggregated resource view and ScanResult."""

    root = Path(path).resolve()
    out_files, stats = _collect_language_sources(root, exclude_output=exclude_output, cancel_event=cancel_event)
    detection: ModpackDetection = stats["detection"]
    is_instance = detection.kind == "modpack_instance"
    self_rp_names = _self_generated_rp_names(root, exclude_output)
    patchouli_inv = scan_patchouli_books(
        root,
        is_instance=is_instance,
        exclude_output=exclude_output,
        exclude_self_generated_names=self_rp_names,
        cancel_event=cancel_event,
    )
    ftb_inv = scan_ftbquests(root, cancel_event=cancel_event) if is_instance else FtbQuestsInventory()
    fingerprint = _compute_modpack_fingerprint(detection, out_files, patchouli_inv, ftb_inv)

    # Aggregate raw values per (modid, key)
    en_entries: dict[tuple[str, str], list[tuple[str, str, bool]]] = defaultdict(list)
    zh_entries: dict[tuple[str, str], list[tuple[str, str, bool]]] = defaultdict(list)
    mod_sources: dict[str, set[str]] = defaultdict(set)

    for source_label, modid, lang, raw, nested in out_files:
        parsed = _load_json_dict(raw)
        if parsed is None:
            stats["warnings"].append(f"语言文件不是有效 JSON 对象，已跳过：{source_label}")
            continue
        mod_sources[modid].add(source_label.split("!/")[0])
        target_bucket = en_entries if lang == "en_us" else zh_entries
        for key, value in parsed.items():
            target_bucket[(modid, key)].append((source_label, value, nested))

    inventory = ModpackInventory(
        root=root,
        detection=detection,
        fingerprint=fingerprint,
        top_jars=stats["top_jars"],
        nested_jars=stats["nested_jars"],
        signed_jars=list(stats["signed_jars"]),
        mod_sources={modid: sorted(srcs) for modid, srcs in mod_sources.items()},
        patchouli=patchouli_inv,
        ftbquests=ftb_inv,
        warnings=[*stats["warnings"], *patchouli_inv.warnings, *ftb_inv.warnings],
        infos=[*stats["infos"], *patchouli_inv.infos, *ftb_inv.infos],
    )
    if inventory.signed_jars:
        inventory.infos.append(
            f"检测到 {len(inventory.signed_jars)} 个带数字签名的模组 JAR（如 {', '.join(inventory.signed_jars[:3])}），"
            "整合包资源包模式保持原 JAR 只读不改动。"
        )
    compat_note = _version_compatibility_note(detection.mc_version, detection.pack_format)
    if compat_note:
        inventory.infos.append(compat_note)

    scan_result = ScanResult(root=root)
    scan_result.warnings.extend(inventory.warnings)
    scan_result.infos.extend(inventory.infos)

    # Track cross-namespace same-key usage for transparency
    key_to_modids: dict[str, set[str]] = defaultdict(set)

    for modid, key in sorted(en_entries.keys()):
        en_list = en_entries[(modid, key)]
        distinct_en = sorted({text for _, text, _ in en_list})
        sources = sorted({src for src, _, _ in en_list})
        nested_only = all(nested for _, _, nested in en_list)

        key_to_modids[key].add(modid)

        # Conservative rule: conflicting English text for the same (modid, key) -> skip & report
        if len(distinct_en) > 1:
            detail = f"{modid}:{key} 存在 {len(distinct_en)} 个不同英文原文（来源：{', '.join(sources[:3])}）"
            inventory.records[(modid, key)] = ModpackLangRecord(
                modid=modid,
                key=key,
                en_text=distinct_en[0],
                sources=sources,
                nested_only=nested_only,
                state="conflict",
                conflict_detail=detail,
            )
            scan_result.filtered_counts["modpack_source_conflict"] = scan_result.filtered_counts.get("modpack_source_conflict", 0) + 1
            scan_result.warnings.append(f"跳过多来源原文冲突键：{detail}")
            continue

        en_text = distinct_en[0]
        inventory.mod_en_maps.setdefault(modid, {})[key] = en_text

        # Evaluate existing zh_cn sources for this (modid, key)
        zh_list = zh_entries.get((modid, key), [])
        valid_zh_values: list[tuple[str, str]] = []
        same_as_en = False
        for z_src, z_val, _ in zh_list:
            if z_val == en_text:
                same_as_en = True
            elif _is_valid_existing_zh(en_text, z_val):
                valid_zh_values.append((z_src, z_val))

        if valid_zh_values:
            distinct_zh = sorted({val for _, val in valid_zh_values})
            z_srcs = sorted({src for src, _ in valid_zh_values})
            chosen_zh = valid_zh_values[0][1]
            zh_ambiguous = len(distinct_zh) > 1
            if zh_ambiguous:
                inventory.infos.append(f"多来源自带中文不一致，保持原样不覆盖：{modid}:{key}")
            inventory.mod_zh_maps.setdefault(modid, {})[key] = chosen_zh
            inventory.records[(modid, key)] = ModpackLangRecord(
                modid=modid,
                key=key,
                en_text=en_text,
                sources=sources,
                nested_only=nested_only,
                existing_zh=chosen_zh,
                existing_zh_sources=z_srcs,
                zh_ambiguous=zh_ambiguous,
                state="protected",
            )
            scan_result.filtered_counts["existing_zh_protected"] = scan_result.filtered_counts.get("existing_zh_protected", 0) + 1
            continue

        # Filter technical / non-translatable keys (extended for modpack cycles/units/key-combos)
        if _is_non_translatable_mod_lang(key, en_text):
            inventory.records[(modid, key)] = ModpackLangRecord(
                modid=modid,
                key=key,
                en_text=en_text,
                sources=sources,
                nested_only=nested_only,
                state="filtered",
            )
            scan_result.filtered_counts["non_translatable_lang"] = scan_result.filtered_counts.get("non_translatable_lang", 0) + 1
            continue

        rec_state = "same_as_en" if same_as_en else "pending"
        inventory.records[(modid, key)] = ModpackLangRecord(
            modid=modid,
            key=key,
            en_text=en_text,
            sources=sources,
            nested_only=nested_only,
            state=rec_state,
        )

        rel_file = f"assets/{modid}/lang/en_us.json"
        prefix = key.split(".", 1)[0] if "." in key else ""
        is_naming = key.startswith(NAMING_KEY_PREFIXES)
        unit = apply_unit_policy(
            TextUnit(
                id=stable_id(rel_file, key, en_text),
                source_text=en_text,
                file_path=rel_file,
                format="json-lang",
                locator=key,
                context=key,
                risk_level=RiskLevel(detect_risk(en_text, key)),
                metadata={
                    "modid": modid,
                    "key_prefix": prefix,
                    "modpack_sources": sources,
                    "nested_only": nested_only,
                    "existing_zh_same": same_as_en,
                    "is_naming_key": is_naming,
                    "is_ponder": (".ponder." in key or key.startswith("ponder.")),
                },
            )
        )
        scan_result.text_units.append(unit)

    # Report cross-namespace same-key collisions
    for key, modids in sorted(key_to_modids.items()):
        if len(modids) > 1:
            sorted_mods = sorted(modids)
            inventory.cross_mod_key_collisions.append({"key": key, "modids": sorted_mods})
    if inventory.cross_mod_key_collisions:
        sample = ", ".join(item["key"] for item in inventory.cross_mod_key_collisions[:5])
        msg = f"检测到 {len(inventory.cross_mod_key_collisions)} 个跨命名空间同名语言键（如 {sample}），输出按各自 modid 隔离并保留提醒。"
        inventory.infos.append(msg)
        scan_result.infos.append(msg)

    # Append Phase 2 Patchouli & FTB Quests units (ordered deterministically)
    for doc in inventory.patchouli.docs.values():
        if not doc.protected:
            scan_result.text_units.extend(doc.units)
    if inventory.patchouli.protected_files:
        scan_result.filtered_counts["patchouli_zh_protected"] = inventory.patchouli.protected_files
    if inventory.ftbquests.units:
        scan_result.text_units.extend(inventory.ftbquests.units)
    if inventory.ftbquests.protected_keys:
        scan_result.filtered_counts["ftbquests_zh_protected"] = inventory.ftbquests.protected_keys

    return scan_result, inventory


def extract_authoritative_mod_glossary(
    inventory: ModpackInventory,
    extra_verified_pairs: list[tuple[str, str, str]] | None = None,
) -> tuple[Glossary, dict[str, Glossary]]:
    """Extract unambiguous naming terms from trusted existing/CFPA Chinese.

    Returns ``(shared_glossary, per_mod_glossaries)`` for prompt-only hints.
    Ambiguous English strings mapping to multiple distinct Chinese names are
    dropped so they never misguide or over-constrain prose translation.
    """

    global_map: dict[str, set[str]] = defaultdict(set)
    per_mod_map: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    def _add_pair(modid: str, key: str, en_text: str, zh_text: str) -> None:
        if not key.startswith(NAMING_KEY_PREFIXES):
            return
        src = en_text.strip()
        tgt = zh_text.strip()
        if not src or not tgt or src == tgt:
            return
        if len(src) < 4 or "\n" in src or "\n" in tgt:
            return
        if _MOD_FMT_TOKEN_RE.search(src) or "§" in src or "{" in src or "}" in src:
            return
        low = src.lower()
        if low in _STOP_GLOSSARY_WORDS:
            return
        # Skip single-word very short common tokens; allow multi-word or >=5-char proper names
        if " " not in src and len(src) < 5:
            return
        if not looks_like_chinese_translation(tgt):
            return
        global_map[src].add(tgt)
        per_mod_map[modid][src].add(tgt)

    for (modid, key), rec in inventory.records.items():
        if rec.state == "protected" and rec.existing_zh and not rec.zh_ambiguous:
            _add_pair(modid, key, rec.en_text, rec.existing_zh)

    for modid, key, zh_text in extra_verified_pairs or []:
        rec = inventory.records.get((modid, key))
        if rec is not None:
            _add_pair(modid, key, rec.en_text, zh_text)

    shared_entries = [
        GlossaryEntry(source=src, target=next(iter(tgts)), note="modpack-existing", priority=70)
        for src, tgts in sorted(global_map.items())
        if len(tgts) == 1
    ]
    per_mod_glossaries: dict[str, Glossary] = {}
    for modid, mapping in per_mod_map.items():
        entries = [
            GlossaryEntry(source=src, target=next(iter(tgts)), note=f"mod:{modid}", priority=90)
            for src, tgts in sorted(mapping.items())
            if len(tgts) == 1
        ]
        if entries:
            per_mod_glossaries[modid] = Glossary(entries=entries)

    return Glossary(entries=shared_entries), per_mod_glossaries


def _validate_modpack_candidate(
    unit: TextUnit,
    candidate: str | None,
    *,
    origin: str,
    official_terms: OfficialTermIndex | None = None,
) -> tuple[str | None, str | None]:
    """Unified validation gate: ``quality.validate_reuse`` + format-specific ordered gate + official terms."""

    from .pipeline import _reuse_conflicts_official

    if candidate is None:
        return None, "empty_candidate"
    checked = validate_reuse(unit, candidate, allow_layout_slot=False)
    normalized, reason = checked.normalized, checked.reason
    if normalized is None or reason is not None:
        unit.metadata["candidate_validation"] = {"origin": origin, "reason": reason or "validation_failed"}
        return None, reason or "validation_failed"

    if unit.format == FORMAT_PATCHOULI_JSON:
        fmt_reason = validate_patchouli_macros(unit.source_text, normalized)
    elif unit.format == FORMAT_FTBQUESTS_SNBT:
        fmt_reason = validate_ftbquest_tokens(unit.source_text, normalized)
    else:
        fmt_reason = validate_mod_format_tokens(unit.source_text, normalized)
    if fmt_reason is not None:
        unit.metadata["candidate_validation"] = {"origin": origin, "reason": fmt_reason}
        return None, fmt_reason

    if _reuse_conflicts_official(unit, normalized, official_terms):
        unit.metadata["candidate_validation"] = {"origin": origin, "reason": "official_term_conflict"}
        return None, "official_term_conflict"

    unit.metadata.pop("candidate_validation", None)
    return normalized, None


def _apply_cfpa_mod_assets(
    inventory: ModpackInventory,
    units: list[TextUnit],
    library: ModAssetLibrary | None,
    *,
    official_terms: OfficialTermIndex | None = None,
) -> tuple[dict[tuple[str, str], str], list[ModCoverageEntry], list[tuple[str, str, str]]]:
    """Apply strict ``(modid, key, en_us)`` matches from ModAssetLibrary.

    Never auto-accepts ``zh_cn`` entries without matching English source text.
    """

    cfpa_targets: dict[tuple[str, str], str] = {}
    verified_pairs: list[tuple[str, str, str]] = []
    coverage_by_mod: dict[str, ModCoverageEntry] = {}

    units_by_mod_key: dict[tuple[str, str], TextUnit] = {
        (str(u.metadata.get("modid") or ""), u.locator): u
        for u in units
        if u.format == "json-lang"
    }

    for modid in sorted(inventory.mod_en_maps.keys()):
        en_map = inventory.mod_en_maps[modid]
        total_keys = len(en_map)
        protected_count = sum(
            1 for (m, _), rec in inventory.records.items() if m == modid and rec.state == "protected"
        )
        pending_for_mod = [u for (m, _), u in units_by_mod_key.items() if m == modid]
        archive_label = ", ".join(inventory.mod_sources.get(modid, [])[:2])

        if not pending_for_mod:
            coverage_by_mod[modid] = ModCoverageEntry(
                archive=archive_label,
                modid=modid,
                source="existing",
                match_type="existing",
                keys_total=total_keys,
                keys_covered=protected_count,
            )
            continue

        if library is None:
            coverage_by_mod[modid] = ModCoverageEntry(
                archive=archive_label,
                modid=modid,
                source="existing" if protected_count else "",
                match_type="partial" if protected_count else "none",
                keys_total=total_keys,
                keys_covered=protected_count,
            )
            continue

        # Build normalized en_us bytes for exact-hash full lookup, then verify key-by-key
        raw_en_bytes = json.dumps(en_map, ensure_ascii=False, sort_keys=True).encode("utf-8")
        full_entry = library.find_full_entry(modid, sha256_bytes(raw_en_bytes))
        partial_seeds = library.find_partial(modid, dict(en_map))

        cfpa_hits = 0
        source_name = full_entry.source if full_entry else ""
        if not source_name and partial_seeds:
            ordered = library._ordered_entries(modid)
            source_name = ordered[0].source if ordered else "cfpa"

        for unit in pending_for_mod:
            seed = partial_seeds.get(unit.locator)
            if not seed:
                continue
            validated, _ = _validate_modpack_candidate(
                unit,
                seed,
                origin="cfpa",
                official_terms=official_terms,
            )
            if validated is not None and validated != unit.source_text:
                cfpa_targets[(modid, unit.locator)] = validated
                verified_pairs.append((modid, unit.locator, validated))
                cfpa_hits += 1

        covered = protected_count + cfpa_hits
        if cfpa_hits == len(pending_for_mod) and pending_for_mod:
            match_type = "full"
        elif covered > 0:
            match_type = "partial"
        else:
            match_type = "none"

        coverage_by_mod[modid] = ModCoverageEntry(
            archive=archive_label,
            modid=modid,
            source=source_name or ("existing" if protected_count else ""),
            match_type=match_type,
            keys_total=total_keys,
            keys_covered=covered,
        )

    return cfpa_targets, [coverage_by_mod[m] for m in sorted(coverage_by_mod.keys())], verified_pairs


def _evict_invalid_memory_entries(
    memory: TranslationMemory,
    units: list[TextUnit],
    official_terms: OfficialTermIndex | None = None,
) -> int:
    """Drop stale memory hits that violate ``validate_mod_format_tokens`` before AI runs."""

    removed = 0
    for unit in units:
        if unit.final_target is not None or not should_send_to_ai(unit.policy):
            continue
        mem_ctx = quality_memory_context(unit)
        cached = memory.get(unit.source_text, mem_ctx)
        if cached is None:
            continue
        validated, _ = _validate_modpack_candidate(unit, cached, origin="memory", official_terms=official_terms)
        if validated is None:
            memory.delete(unit.source_text, mem_ctx)
            unit.metadata.pop("candidate_validation", None)
            removed += 1
    return removed


def build_pack_mcmeta(detection: ModpackDetection, *, pack_name: str = "") -> dict[str, Any]:
    desc = "MC 汉化器整合包中文补丁" + (f" ({pack_name})" if pack_name else "")
    pack_obj: dict[str, Any] = {
        "pack_format": detection.pack_format,
        "description": desc,
    }
    if detection.supported_formats is not None:
        lo, hi = detection.supported_formats
        pack_obj["supported_formats"] = {"min_inclusive": lo, "max_inclusive": hi}
    return {"pack": pack_obj}


_ITEM_KEY_RE = re.compile(r"^(item|block|fluid_type|fluid|entity)\.([^.]+)\.(.+)$")


def _build_item_id_to_zh(inventory: ModpackInventory, units: list[TextUnit]) -> dict[str, str]:
    """Build ``modid:name -> zh_cn`` lookup from verified mod language entries for quest context."""

    out: dict[str, str] = {}
    priority_seen: dict[str, int] = {}
    kind_prio = {"item": 3, "block": 3, "fluid_type": 2, "fluid": 2, "entity": 1}

    def _record(key: str, zh: str) -> None:
        m = _ITEM_KEY_RE.match(key)
        if not m or not zh or not zh.strip():
            return
        kind, ns, path = m.group(1), m.group(2), m.group(3)
        prio = kind_prio.get(kind, 0)
        item_id = f"{ns}:{path}"
        if prio >= priority_seen.get(item_id, -1):
            out[item_id] = zh.strip()
            priority_seen[item_id] = prio

    for (_modid, key), rec in inventory.records.items():
        if rec.state == "protected" and rec.existing_zh and not rec.zh_ambiguous:
            _record(key, rec.existing_zh)
    for unit in units:
        if unit.format == "json-lang" and unit.final_target and unit.final_target != unit.source_text:
            _record(unit.locator, unit.final_target)
    return out


def _build_overlay_readme(pack_name: str, rp_filename: str, ftb_mode: str, ftb_files_count: int) -> str:
    lines = [
        f"MC 汉化器 — 整合包汉化覆盖包 ({pack_name})",
        "=" * 48,
        "",
        "安装步骤：",
        "1. 将本压缩包直接解压到对应整合包的版本根目录（包含 mods/ 与 config/ 的目录）。",
        f"2. 启动游戏 → 选项 → 资源包，启用「{rp_filename}」（含模组语言与 Patchouli 手册汉化）。",
    ]
    if ftb_files_count > 0 and ftb_mode == "lang":
        lines.append(
            f"3. FTB Quests 任务书（1.21+ 原生 lang 模式）：已包含 {ftb_files_count} 个中文语言表文件"
            "（增量保留原有中文键，不覆盖英文原文件），解压后切换游戏语言为简体中文即可生效。"
        )
    elif ftb_files_count > 0:
        lines.append(
            f"3. FTB Quests 任务书（内联模式）：已包含 {ftb_files_count} 个结构保真汉化后的任务书副本，"
            "覆盖前建议备份原 config/ftbquests/ 目录。"
        )
    else:
        lines.append(
            "3. FTB Quests 任务书：本次未生成任务书文件（可能原有任务均已有中文、被跳过或目录内无待译条目），"
            "资源包仍可正常启用。"
        )
    lines.append("")
    return "\n".join(lines)


def _audit_resourcepack_zipfile(
    zf: zipfile.ZipFile,
    expected_entries: dict[str, dict[str, str]],
    units_by_mod_key: dict[tuple[str, str], TextUnit],
    *,
    expected_patchouli: dict[str, dict[str, Any]] | None = None,
    patchouli_docs_by_zh: dict[str, Any] | None = None,
    official_terms: OfficialTermIndex | None = None,
) -> tuple[list[dict[str, str]], int, int, int, int]:
    errors: list[dict[str, str]] = []
    files_checked = 0
    keys_verified = 0
    names = set(zf.namelist())
    if "pack.mcmeta" not in names:
        errors.append({"file": "pack.mcmeta", "category": "metadata", "message": "缺少 pack.mcmeta"})
    else:
        try:
            meta = json.loads(zf.read("pack.mcmeta").decode("utf-8"))
            pack_section = meta.get("pack") if isinstance(meta, dict) else None
            if not isinstance(pack_section, dict) or not isinstance(pack_section.get("pack_format"), int):
                errors.append({"file": "pack.mcmeta", "category": "metadata", "message": "pack.mcmeta 缺少整数 pack_format"})
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            errors.append({"file": "pack.mcmeta", "category": "metadata", "message": f"pack.mcmeta JSON 无效：{exc}"})

    for modid, expected_map in sorted(expected_entries.items()):
        rel = f"assets/{modid}/lang/zh_cn.json"
        if rel not in names:
            errors.append({"file": rel, "category": "writeback", "message": f"缺失预期语言文件：{rel}"})
            continue
        files_checked += 1
        try:
            actual = json.loads(zf.read(rel).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            errors.append({"file": rel, "category": "json", "message": f"输出 JSON 损坏：{exc}"})
            continue
        if not isinstance(actual, dict):
            errors.append({"file": rel, "category": "json", "message": "输出语言文件不是 JSON 对象"})
            continue
        if actual != expected_map:
            errors.append({"file": rel, "category": "writeback", "message": "输出键值集合与预期不一致"})
            continue
        for key, written_text in actual.items():
            unit = units_by_mod_key.get((modid, key))
            if unit is None:
                errors.append({"file": rel, "category": "writeback", "message": f"包含未授权的键：{key}"})
                continue
            validated, reason = _validate_modpack_candidate(
                unit,
                written_text,
                origin="audit",
                official_terms=official_terms,
            )
            if validated != written_text or reason is not None:
                errors.append(
                    {
                        "file": rel,
                        "category": "validation",
                        "message": f"{key} 未通过发布复验：{reason or 'normalized_mismatch'}",
                    }
                )
                continue
            keys_verified += 1

    patch_files = 0
    patch_keys = 0
    if expected_patchouli:
        p_errors, patch_files, patch_keys = audit_patchouli_in_zip(
            zf,
            expected_patchouli,
            patchouli_docs_by_zh or {},
            lambda u, cand: _validate_modpack_candidate(u, cand, origin="audit", official_terms=official_terms),
        )
        errors.extend(p_errors)

    return errors, files_checked, keys_verified, patch_files, patch_keys


def audit_modpack_resourcepack(
    zip_path: Path,
    expected_entries: dict[str, dict[str, str]],
    units_by_mod_key: dict[tuple[str, str], TextUnit],
    *,
    official_terms: OfficialTermIndex | None = None,
    delivery_layout: str = "resourcepack",
    embedded_rp_path: str = "",
    expected_patchouli: dict[str, dict[str, Any]] | None = None,
    patchouli_docs_by_zh: dict[str, Any] | None = None,
    ftb_inv: FtbQuestsInventory | None = None,
    ftb_rendered: FtbRenderedOutputs | None = None,
) -> dict[str, Any]:
    """Read-only pre-publication audit of the generated resource pack or overlay bundle."""

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
        errors.append({"file": str(zip_path), "category": "archive", "message": "输出资源包不是有效 ZIP 文件"})
        return {
            "blocked": True,
            "errors": errors,
            "warnings": warnings,
            "delivery_layout": delivery_layout,
            "files_checked": 0,
            "keys_verified": 0,
        }

    lang_files = 0
    lang_keys = 0
    patch_files = 0
    patch_keys = 0
    ftb_files = 0
    ftb_keys = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if delivery_layout == "overlay_bundle":
                names = set(zf.namelist())
                if not embedded_rp_path or embedded_rp_path not in names:
                    errors.append(
                        {
                            "file": embedded_rp_path or "resourcepacks/",
                            "category": "archive",
                            "message": f"覆盖包缺失内嵌资源包：{embedded_rp_path}",
                        }
                    )
                else:
                    try:
                        with zipfile.ZipFile(io.BytesIO(zf.read(embedded_rp_path)), "r") as inner_zf:
                            rp_errs, lang_files, lang_keys, patch_files, patch_keys = _audit_resourcepack_zipfile(
                                inner_zf,
                                expected_entries,
                                units_by_mod_key,
                                expected_patchouli=expected_patchouli,
                                patchouli_docs_by_zh=patchouli_docs_by_zh,
                                official_terms=official_terms,
                            )
                            errors.extend(rp_errs)
                    except (OSError, zipfile.BadZipFile) as exc:
                        errors.append({"file": embedded_rp_path, "category": "archive", "message": f"内嵌资源包损坏：{exc}"})
                if ftb_inv is not None and ftb_rendered is not None:
                    f_errs, ftb_files, ftb_keys = audit_ftbquests_in_zip(
                        zf,
                        ftb_inv,
                        ftb_rendered,
                        lambda u, cand: _validate_modpack_candidate(u, cand, origin="audit", official_terms=official_terms),
                    )
                    errors.extend(f_errs)
            else:
                rp_errs, lang_files, lang_keys, patch_files, patch_keys = _audit_resourcepack_zipfile(
                    zf,
                    expected_entries,
                    units_by_mod_key,
                    expected_patchouli=expected_patchouli,
                    patchouli_docs_by_zh=patchouli_docs_by_zh,
                    official_terms=official_terms,
                )
                errors.extend(rp_errs)
    except (OSError, zipfile.BadZipFile) as exc:
        errors.append({"file": str(zip_path), "category": "archive", "message": f"读取输出资源包失败：{exc}"})

    return {
        "blocked": bool(errors),
        "errors": errors,
        "warnings": warnings,
        "delivery_layout": delivery_layout,
        "files_checked": lang_files + patch_files + ftb_files,
        "keys_verified": lang_keys + patch_keys + ftb_keys,
        "lang_files_checked": lang_files,
        "lang_keys_verified": lang_keys,
        "patchouli_files_checked": patch_files,
        "patchouli_keys_verified": patch_keys,
        "ftbquests_files_checked": ftb_files,
        "ftbquests_keys_verified": ftb_keys,
        "ftbquests_mode": ftb_inv.mode if ftb_inv is not None else "none",
    }


def run_modpack_resourcepack(
    input_path: Path,
    output_path: Path,
    *,
    glossary_path: Path | None = None,
    memory_path: Path | None = None,
    translator: TranslatorProvider | None = None,
    max_ai: int | None = None,
    progress_callback: Any = None,
    mod_assets: ModAssetLibrary | Path | None = None,
    cancel_event: Event | None = None,
    official_terms: OfficialTermIndex | None = None,
    official_terms_dir: Path | str | None = None,
    official_terms_version: str | None = None,
    skip_unit_keys: set[str] | None = None,
    manual_targets: dict[str, str] | None = None,
    retry: dict[str, str] | None = None,
    task_id: str = "",
    max_requests: int | None = None,
    spending_limit: dict | None = None,
    **ignored_map_options: Any,
) -> TranslationReport:
    """End-to-end read-only modpack scan, translation, audit, and incremental resource pack build."""

    from .pipeline import (
        TaskProgress,
        _check_cancel,
        _emit,
        _evict_unpublished_candidates,
        _report_progress_stats,
        _resolve_mod_assets,
        _resolve_official_terms,
        output_event_log_path,
        reject_output_inside_input,
        translate_units,
    )

    _ = ignored_map_options
    input_path = Path(input_path).resolve()
    output_path = Path(output_path).resolve()
    if output_path.suffix.lower() != ".zip":
        raise ValueError("整合包汉化资源包输出路径必须以 .zip 结尾。")
    if input_path.is_dir():
        reject_output_inside_input(input_path, output_path)
    if input_path == output_path:
        raise ValueError("输出路径不能与输入路径相同。")

    detection = detect_modpack_input(input_path)
    if detection.kind == "manifest_only_archive":
        raise ValueError(detection.message)
    if not detection.is_modpack_resourcepack:
        raise ValueError(f"输入路径不是可识别的整合包实例或 mods 目录：{input_path}")

    runtime_dir = output_path.parent / ".mc-hanhua"
    memory_file = memory_path.resolve() if memory_path is not None else (runtime_dir / "cache" / MEMORY_DB_FILENAME).resolve()
    if input_path.is_dir():
        reject_output_inside_input(input_path, memory_file)

    runtime_dir.mkdir(parents=True, exist_ok=True)
    effective_task_id = task_id or f"modpack-{output_path.stem}"
    report_dir = runtime_dir / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_json_path = report_dir / f"{output_path.stem}-translation-report.json"
    report_html_path = report_dir / f"{output_path.stem}-translation-report.html"
    paused_report_path = runtime_dir / "work" / f"{output_path.stem}-paused-report.json"

    spending = SpendingLimit(**spending_limit) if spending_limit is not None else None
    run_ledger = RunCostLedger(run_id=effective_task_id, max_requests=max_requests, spending=spending)

    event_sink: EventSink | None = None
    sink_token = None
    memory: TranslationMemory | None = None
    bound_ledger_translator: object | None = None
    previous_ledger: object | None = None
    bound_terms_translator: object | None = None
    previous_official_terms: object | None = None
    progress = TaskProgress()

    scan_result: ScanResult | None = None
    inventory: ModpackInventory | None = None
    units: list[TextUnit] = []
    mod_coverage: list[ModCoverageEntry] = []
    fingerprint = ""
    event_log_str = ""
    active_translator: TranslatorProvider | None = None

    try:
        mirror_log_path = output_event_log_path(runtime_dir)
        event_sink = None if user_logs_disabled() else EventSink.create_default()
        if event_sink is not None:
            sink_token = set_current_sink(event_sink)
            event_sink.add_mirror(mirror_log_path)
        event_log_str = str(event_sink.primary or mirror_log_path) if event_sink is not None else ""

        _emit(progress_callback, "prepare", "正在只读扫描整合包语言资源", 5, progress, current_file=str(input_path))
        _check_cancel(cancel_event)

        scan_result, inventory = scan_modpack_languages(
            input_path,
            exclude_output=output_path,
            cancel_event=cancel_event,
        )
        _check_cancel(cancel_event)
        fingerprint = inventory.fingerprint
        units = scan_result.text_units
        progress.begin_scanned(len(units))

        retry_plan: RetryPlan | None = None
        if retry is not None:
            if manual_targets:
                raise ValueError("请单独应用人工修订后再补翻。")
            retry_plan = RetryPlan(retry, fingerprint)

        memory_file.parent.mkdir(parents=True, exist_ok=True)
        memory = TranslationMemory(memory_file, namespace=fingerprint)

        active_translator = translator or translator_from_env()
        if max_requests is not None or spending is not None:
            if not isinstance(active_translator, (GlossaryOnlyTranslator, OpenAICompatibleTransport)):
                raise ValueError("当前翻译器不支持任务请求上限")
        if hasattr(active_translator, "cost_ledger"):
            bound_ledger_translator = active_translator
            previous_ledger = getattr(active_translator, "cost_ledger", None)
            active_translator.cost_ledger = run_ledger

        official_index = _resolve_official_terms(official_terms, official_terms_dir, official_terms_version)
        if official_index is not None and hasattr(active_translator, "official_terms"):
            bound_terms_translator = active_translator
            previous_official_terms = getattr(active_translator, "official_terms", None)
            active_translator.official_terms = official_index

        library = _resolve_mod_assets(mod_assets)
        cfpa_targets, mod_coverage, cfpa_pairs = _apply_cfpa_mod_assets(
            inventory,
            units,
            library,
            official_terms=official_index,
        )

        # Apply CFPA seeds (mod lang units only; unless selective retry clears unselected seeds)
        if retry_plan is None:
            for unit in units:
                if unit.format != "json-lang":
                    continue
                key_pair = (str(unit.metadata.get("modid") or ""), unit.locator)
                target = cfpa_targets.get(key_pair)
                if target is not None:
                    unit.final_target = target
                    unit.metadata["target_origin"] = "cfpa"
                    unit.metadata["translation_status"] = "cfpa_reused"

        # Apply desktop choices (skip keys, manual targets, and RetryPlan carry-overs)
        skip_set = skip_unit_keys or set()
        manual_map = manual_targets or {}
        for unit in units:
            ukey = unit_key([], unit.file_path, unit.format, unit.locator, unit.source_text)
            if retry_plan is not None:
                retry_plan.prepare(unit, ukey)
                if ukey not in retry_plan.selected:
                    row = retry_plan.rows[ukey]
                    if row["outcome"] == "written":
                        prior_target = row["final_target"]
                        validated, _ = _validate_modpack_candidate(
                            unit,
                            prior_target,
                            origin="retry",
                            official_terms=official_index,
                        )
                        if not should_send_to_ai(unit.policy) or prior_target is None or validated != prior_target:
                            raise ValueError("原译文未通过当前复用校验，无法安全补翻。")
                        unit.final_target = validated
                        unit.metadata["target_origin"] = "retry"
                    continue
            if ukey in skip_set:
                unit.final_target = unit.source_text
                unit.metadata["desktop_skip"] = True
                unit.metadata["target_origin"] = "skipped"
            elif ukey in manual_map:
                if not should_send_to_ai(unit.policy):
                    raise ValueError("修订对象已被机制保护，不能应用")
                validated, reason = _validate_modpack_candidate(
                    unit,
                    manual_map[ukey],
                    origin="manual",
                    official_terms=official_index,
                )
                if validated is None or reason is not None:
                    raise ValueError(f"修订校验失败：{reason or '校验未通过'}")
                unit.final_target = validated
                unit.metadata["desktop_revision"] = True
                unit.metadata["target_origin"] = "manual"

        # Build reverse authoritative glossary (prompt hints only; never hard official rejection)
        base_glossary = _modpack_base_glossary()
        if glossary_path is not None:
            base_glossary = base_glossary.merge(Glossary.from_file(glossary_path))
        active_cfpa_pairs = [
            (str(u.metadata.get("modid") or ""), u.locator, u.final_target)
            for u in units
            if u.metadata.get("target_origin") == "cfpa" and u.final_target is not None
        ]
        shared_auth_glossary, per_mod_glossaries = extract_authoritative_mod_glossary(inventory, active_cfpa_pairs)
        working_glossary = base_glossary.merge(shared_auth_glossary)

        # Evict any cached memory entries that fail the mod-specific format token gate
        _evict_invalid_memory_entries(memory, units, official_terms=official_index)
        _check_cancel(cancel_event)

        active_units = [
            u for u in units
            if not u.metadata.get("desktop_skip") and u.final_target is None and should_send_to_ai(u.policy)
        ]
        # Multi-phase ordering:
        #   Phase A: mod lang naming keys (builds authoritative mod glossary)
        #   Phase B: mod lang prose/ponder/GUI (scoped per mod)
        #   Phase C: Patchouli manuals (per mod) + FTB Quests (with full mod glossary + quest graph context)
        naming_units = sorted(
            (u for u in active_units if u.format == "json-lang" and u.metadata.get("is_naming_key")),
            key=lambda u: (str(u.metadata.get("modid") or ""), u.locator),
        )
        prose_units = sorted(
            (u for u in active_units if u.format == "json-lang" and not u.metadata.get("is_naming_key")),
            key=lambda u: (str(u.metadata.get("modid") or ""), str(u.metadata.get("key_prefix") or ""), u.locator),
        )
        patchouli_units = [u for u in active_units if u.format == FORMAT_PATCHOULI_JSON]
        ftbquests_units = [u for u in active_units if u.format == FORMAT_FTBQUESTS_SNBT]

        def _tag_translate_batch(
            batch: list[TextUnit],
            batch_glossary: Glossary,
            p_start: int,
            p_end: int,
            ai_quota: int | None,
        ) -> int | None:
            if not batch:
                return ai_quota
            official_before: set[str] = set()
            memory_before: set[str] = set()
            glossary_before: set[str] = set()
            for u in batch:
                if official_index is not None and official_index.available:
                    if official_index.lookup_exact(u.locator, u.source_text, official_index.game_version or None) is not None:
                        official_before.add(u.id)
                        continue
                cached = memory.get(u.source_text, quality_memory_context(u))
                if cached is not None and cached != u.source_text:
                    memory_before.add(u.id)
                    continue
                if batch_glossary.for_unit(u).exact_match(u.source_text):
                    glossary_before.add(u.id)

            groups_before = int(getattr(active_translator, "groups_completed", 0))
            translate_units(
                batch,
                batch_glossary,
                memory,
                active_translator,
                ai_quota,
                progress_callback=progress_callback,
                progress_start=p_start,
                progress_end=p_end,
                scanned=len(units),
                cancel_event=cancel_event,
                official_terms=official_index,
                progress=progress,
            )
            ai_allowed = (ai_quota is None or ai_quota > 0) and active_translator.name != "glossary-only"
            for u in batch:
                if u.final_target is not None and u.final_target != u.source_text and not u.metadata.get("target_origin"):
                    if u.id in official_before:
                        u.metadata["target_origin"] = "official"
                    elif u.id in memory_before:
                        u.metadata["target_origin"] = "memory"
                    elif u.id in glossary_before:
                        u.metadata["target_origin"] = "glossary"
                    elif u.metadata.get("canonical_role") == "follower" or not ai_allowed:
                        u.metadata["target_origin"] = "canonical"
                    else:
                        u.metadata["target_origin"] = "model"
            if ai_quota is not None:
                consumed = int(getattr(active_translator, "groups_completed", 0)) - groups_before
                return max(0, ai_quota - consumed)
            return None

        cfpa_active = sum(1 for u in units if u.metadata.get("target_origin") == "cfpa")
        progress.observe(units)
        _emit(
            progress_callback,
            "translate",
            f"整合包扫描完成：待补翻 {len(active_units)} 条（自带中文已保护 {scan_result.filtered_counts.get('existing_zh_protected', 0)} 条，CFPA 复用 {cfpa_active} 条）",
            20,
            progress,
        )

        remaining_ai = max_ai
        has_books = bool(patchouli_units or ftbquests_units)
        phase_a_end = 50 if (prose_units or has_books) else 85

        # Phase A: Naming keys (even when remaining_ai == 0, offline memory/glossary hits still resolve)
        if naming_units:
            remaining_ai = _tag_translate_batch(
                naming_units,
                working_glossary,
                22,
                phase_a_end,
                remaining_ai,
            )
            _check_cancel(cancel_event)

            # Enforce mod format gate on Phase A outputs before promoting to glossary
            newly_verified_pairs: list[tuple[str, str, str]] = []
            for unit in naming_units:
                if unit.final_target is not None and unit.final_target != unit.source_text:
                    validated, reason = _validate_modpack_candidate(
                        unit,
                        unit.final_target,
                        origin="model",
                        official_terms=official_index,
                    )
                    if validated is None or reason is not None:
                        unit.final_target = None
                        unit.metadata.pop("target_origin", None)
                        memory.delete(unit.source_text, quality_memory_context(unit))
                    else:
                        unit.final_target = validated
                        newly_verified_pairs.append((str(unit.metadata.get("modid") or ""), unit.locator, validated))
            if newly_verified_pairs:
                shared_auth_glossary, per_mod_glossaries = extract_authoritative_mod_glossary(
                    inventory,
                    active_cfpa_pairs + newly_verified_pairs,
                )
                working_glossary = base_glossary.merge(shared_auth_glossary)

        # Phase B: Prose, Ponder, tooltips, UI, advancements — scoped PER MOD so ambiguous
        # cross-mod terms never leak into sibling mods; ALWAYS run even when remaining_ai == 0
        # so valid cached prose entries still resolve offline.
        phase_b_end = 72 if has_books else 86
        if prose_units:
            prose_by_mod: dict[str, list[TextUnit]] = defaultdict(list)
            for u in prose_units:
                prose_by_mod[str(u.metadata.get("modid") or "")].append(u)
            mod_ids = sorted(prose_by_mod.keys())
            base_start = phase_a_end if naming_units else 22
            span = max(1, phase_b_end - base_start)
            for idx, mid in enumerate(mod_ids):
                _check_cancel(cancel_event)
                mod_batch = prose_by_mod[mid]
                mod_glossary = working_glossary.merge(per_mod_glossaries[mid]) if mid in per_mod_glossaries else working_glossary
                p_start = base_start + int(span * idx / len(mod_ids))
                p_end = base_start + int(span * (idx + 1) / len(mod_ids))
                remaining_ai = _tag_translate_batch(mod_batch, mod_glossary, p_start, p_end, remaining_ai)

        # Phase C: Patchouli manuals + FTB Quests — consume full verified mod glossary & item ID map
        if has_books:
            _check_cancel(cancel_event)
            all_verified_mod_pairs = [
                (str(u.metadata.get("modid") or ""), u.locator, u.final_target)
                for u in units
                if u.format == "json-lang" and u.final_target is not None and u.final_target != u.source_text
            ]
            if all_verified_mod_pairs:
                shared_auth_glossary, per_mod_glossaries = extract_authoritative_mod_glossary(
                    inventory,
                    all_verified_mod_pairs,
                )
                working_glossary = base_glossary.merge(shared_auth_glossary)

            phase_c_start = phase_b_end if prose_units else (phase_a_end if naming_units else 22)
            if patchouli_units:
                patch_by_mod: dict[str, list[TextUnit]] = defaultdict(list)
                for u in patchouli_units:
                    patch_by_mod[str(u.metadata.get("modid") or "")].append(u)
                p_mods = sorted(patch_by_mod.keys())
                p_limit = 80 if ftbquests_units else 88
                p_span = max(1, p_limit - phase_c_start)
                for idx, mid in enumerate(p_mods):
                    _check_cancel(cancel_event)
                    mod_glossary = working_glossary.merge(per_mod_glossaries[mid]) if mid in per_mod_glossaries else working_glossary
                    remaining_ai = _tag_translate_batch(
                        patch_by_mod[mid],
                        mod_glossary,
                        phase_c_start + int(p_span * idx / len(p_mods)),
                        phase_c_start + int(p_span * (idx + 1) / len(p_mods)),
                        remaining_ai,
                    )

            if ftbquests_units:
                _check_cancel(cancel_event)
                item_id_to_zh = _build_item_id_to_zh(inventory, units)
                attach_quest_context_hints(inventory.ftbquests, item_id_to_zh)
                remaining_ai = _tag_translate_batch(
                    ftbquests_units,
                    working_glossary,
                    80 if patchouli_units else phase_c_start,
                    88,
                    remaining_ai,
                )

        _check_cancel(cancel_event)

        # Final strict post-gate sweep across EVERY unit before building ZIP
        for unit in units:
            _check_cancel(cancel_event)
            if unit.final_target is None or unit.final_target == unit.source_text:
                continue
            validated, reason = _validate_modpack_candidate(
                unit,
                unit.final_target,
                origin="modpack_gate",
                official_terms=official_index,
            )
            if validated is None or reason is not None:
                unit.final_target = None
                unit.metadata.pop("target_origin", None)
                memory.delete(unit.source_text, quality_memory_context(unit))
            else:
                unit.final_target = validated

        # Carry over previously published valid entries from an installed self-generated
        # resource pack that this run will replace, so a partial failure with a fresh cache
        # never loses existing translations on reinstall.
        if retry_plan is None and detection.kind == "modpack_instance":
            carry_lang, carry_patchouli = _load_self_generated_carryover(input_path, exclude_output=output_path)
            if carry_lang or carry_patchouli:
                for unit in units:
                    if unit.metadata.get("desktop_skip") or unit.final_target is not None:
                        continue
                    prior: str | None = None
                    if unit.format == "json-lang":
                        prior = carry_lang.get((str(unit.metadata.get("modid") or ""), unit.locator))
                    elif unit.format == FORMAT_PATCHOULI_JSON:
                        zh_path = str(unit.metadata.get("patchouli_zh_path") or "")
                        prior = _lookup_patchouli_carryover_value(carry_patchouli.get(zh_path), unit.locator)
                    if prior and prior != unit.source_text:
                        validated, reason = _validate_modpack_candidate(
                            unit,
                            prior,
                            origin="self_rp_carryover",
                            official_terms=official_index,
                        )
                        if validated is not None and reason is None:
                            unit.final_target = validated
                            unit.metadata["target_origin"] = "retry"

        if retry_plan is not None:
            retry_plan.verify(units)

        progress.observe(units)

        # Compute final counts and incremental output entries strictly from post-gate unit states
        output_entries: dict[str, dict[str, str]] = {}
        written_units: list[TextUnit] = []
        units_by_mod_key: dict[tuple[str, str], TextUnit] = {}
        skipped_total = 0

        for unit in units:
            modid = str(unit.metadata.get("modid") or "")
            is_mod_lang = unit.format == "json-lang"
            if is_mod_lang:
                units_by_mod_key[(modid, unit.locator)] = unit
            if unit.final_target is not None and unit.final_target != unit.source_text:
                if is_mod_lang:
                    written_units.append(unit)
                    output_entries.setdefault(modid, {})[unit.locator] = unit.final_target
            elif unit.metadata.get("desktop_skip"):
                skipped_total += 1

        # Render Patchouli mirrored zh_cn JSONs (written inside resource pack)
        expected_patchouli: dict[str, dict[str, Any]] = {}
        patchouli_docs_by_zh: dict[str, Any] = {}
        for doc in inventory.patchouli.docs.values():
            if doc.protected:
                continue
            built_doc = build_patchouli_zh_json(doc)
            if built_doc is not None:
                zh_rel, zh_obj = built_doc
                expected_patchouli[zh_rel] = zh_obj
                patchouli_docs_by_zh[zh_rel] = doc
                for du in doc.units:
                    if du.final_target is not None and du.final_target != du.source_text:
                        written_units.append(du)

        # Render FTB Quests outputs (written inside overlay bundle)
        ftb_rendered = build_ftbquests_outputs(inventory.ftbquests)
        written_units.extend(ftb_rendered.written_units)

        # Derive translated/reused totals strictly from actually rendered written_units
        translated_total = sum(
            1 for u in written_units if u.metadata.get("target_origin") in {"model", "manual"}
        )
        reused_total = len(written_units) - translated_total
        _recompute_mod_coverage(mod_coverage, inventory, units)

        # Deterministic delivery layout contract: fixed solely by presence of config/ftbquests/quests/
        delivery_layout = "overlay_bundle" if inventory.ftbquests.present else "resourcepack"

        # Build temporary resource pack / overlay ZIP & audit before atomic publish
        _check_cancel(cancel_event)
        pack_label = "正在生成并审计整合包汉化覆盖包" if delivery_layout == "overlay_bundle" else "正在生成并审计增量中文资源包"
        _emit(progress_callback, "pack", pack_label, 90, progress, current_file=str(output_path))
        _check_cancel(cancel_event)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        pack_name = input_path.parent.name if input_path.name.lower() == "mods" else input_path.name
        clean_pack_name = re.sub(r'[<>:"/\\|?*]+', "_", pack_name).strip() or "modpack"
        pack_mcmeta = build_pack_mcmeta(detection, pack_name=pack_name)
        embedded_rp_name = f"{clean_pack_name}_zh_cn.zip"
        embedded_rp_rel = f"resourcepacks/{embedded_rp_name}"

        def _populate_resourcepack(zf: zipfile.ZipFile) -> None:
            zf.writestr("pack.mcmeta", json.dumps(pack_mcmeta, ensure_ascii=False, indent=2) + "\n")
            zf.writestr(
                GENERATED_PACK_MARKER_FILE,
                json.dumps({"generator": "mc-hanhua", "pack_name": pack_name}, ensure_ascii=False, indent=2) + "\n",
            )
            for modid in sorted(output_entries.keys()):
                _check_cancel(cancel_event)
                lang_map = dict(sorted(output_entries[modid].items()))
                rel_zh = f"assets/{modid}/lang/zh_cn.json"
                zf.writestr(rel_zh, json.dumps(lang_map, ensure_ascii=False, indent=2) + "\n")
            for patch_rel in sorted(expected_patchouli.keys()):
                _check_cancel(cancel_event)
                zf.writestr(patch_rel, json.dumps(expected_patchouli[patch_rel], ensure_ascii=False, indent=2) + "\n")

        fd, tmp_name = tempfile.mkstemp(prefix=".mc-hanhua-rp-", suffix=".zip", dir=str(output_path.parent))
        os.close(fd)
        tmp_zip = Path(tmp_name)
        try:
            if delivery_layout == "overlay_bundle":
                inner_buf = io.BytesIO()
                with zipfile.ZipFile(inner_buf, "w", compression=zipfile.ZIP_DEFLATED) as inner_zf:
                    _populate_resourcepack(inner_zf)
                with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr(embedded_rp_rel, inner_buf.getvalue())
                    for rel_snbt in sorted(ftb_rendered.files.keys()):
                        _check_cancel(cancel_event)
                        zf.writestr(rel_snbt, ftb_rendered.files[rel_snbt].encode("utf-8"))
                    readme_txt = _build_overlay_readme(
                        pack_name,
                        embedded_rp_name,
                        inventory.ftbquests.mode,
                        len(ftb_rendered.files),
                    )
                    zf.writestr("README_安装说明.txt", readme_txt.encode("utf-8"))
            else:
                with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    _populate_resourcepack(zf)

            _check_cancel(cancel_event)
            audit_summary = audit_modpack_resourcepack(
                tmp_zip,
                output_entries,
                units_by_mod_key,
                official_terms=official_index,
                delivery_layout=delivery_layout,
                embedded_rp_path=embedded_rp_rel if delivery_layout == "overlay_bundle" else "",
                expected_patchouli=expected_patchouli,
                patchouli_docs_by_zh=patchouli_docs_by_zh,
                ftb_inv=inventory.ftbquests if delivery_layout == "overlay_bundle" else None,
                ftb_rendered=ftb_rendered if delivery_layout == "overlay_bundle" else None,
            )
            if audit_summary["blocked"]:
                tmp_zip.unlink(missing_ok=True)
                _evict_unpublished_candidates(memory, units, blocked=True)
                report = _assemble_modpack_report(
                    input_path=input_path,
                    output_path=output_path,
                    fingerprint=fingerprint,
                    task_id=effective_task_id,
                    units=units,
                    scan_result=scan_result,
                    mod_coverage=mod_coverage,
                    translator=active_translator,
                    run_ledger=run_ledger,
                    translated=translated_total,
                    reused=reused_total,
                    skipped=skipped_total,
                    audit_summary=audit_summary,
                    report_json_path=report_json_path,
                    workspace_path=str(runtime_dir),
                    event_log_path=event_log_str,
                    publication_status="withheld",
                )
                write_json_report(report_json_path, report, units)
                write_html_report(report_html_path, report, units)
                err_msg = "; ".join(item["message"] for item in audit_summary["errors"][:5])
                raise AuditBlockedError(
                    f"资源包发布前审计未通过：{err_msg}",
                    report_path=str(report_json_path),
                    workspace_path=str(runtime_dir),
                )

            # Final cancellation checkpoint immediately before the atomic commit point
            _check_cancel(cancel_event)
            os.replace(tmp_zip, output_path)
            # Mark writeback_status ONLY after the incremental ZIP is atomically published
            # so cancelled or audit-withheld reports never claim unpublished writes.
            for unit in written_units:
                unit.metadata["writeback_status"] = "changed"
        except Exception:
            tmp_zip.unlink(missing_ok=True)
            raise

        report = _assemble_modpack_report(
            input_path=input_path,
            output_path=output_path,
            fingerprint=fingerprint,
            task_id=effective_task_id,
            units=units,
            scan_result=scan_result,
            mod_coverage=mod_coverage,
            translator=active_translator,
            run_ledger=run_ledger,
            translated=translated_total,
            reused=reused_total,
            skipped=skipped_total,
            audit_summary=audit_summary,
            report_json_path=report_json_path,
            workspace_path=str(runtime_dir),
            event_log_path=event_log_str,
            publication_status="published",
        )
        write_json_report(report_json_path, report, units)
        write_html_report(report_html_path, report, units)
        _emit(
            progress_callback,
            "complete",
            f"增量汉化资源包已生成（写入 {audit_summary['keys_verified']} 条，覆盖 {len(output_entries)} 个模组）",
            100,
            progress,
            **_report_progress_stats(report),
        )
        return report
    except TranslationPaused as exc:
        # Never point a paused exception to an uncreated or stale published report.
        if scan_result is not None and active_translator is not None and fingerprint:
            if inventory is not None:
                _recompute_mod_coverage(mod_coverage, inventory, units)
            paused_report = _assemble_modpack_report(
                input_path=input_path,
                output_path=output_path,
                fingerprint=fingerprint,
                task_id=effective_task_id,
                units=units,
                scan_result=scan_result,
                mod_coverage=mod_coverage,
                translator=active_translator,
                run_ledger=run_ledger,
                translated=sum(1 for u in units if u.final_target and u.final_target != u.source_text and u.metadata.get("target_origin") in {"model", "manual"}),
                reused=sum(1 for u in units if u.final_target and u.final_target != u.source_text and u.metadata.get("target_origin") in _REUSED_ORIGINS),
                skipped=sum(1 for u in units if u.metadata.get("desktop_skip")),
                audit_summary={},
                report_json_path=paused_report_path,
                workspace_path=str(runtime_dir),
                event_log_path=event_log_str,
                publication_status="paused",
            )
            write_json_report(paused_report_path, paused_report, units)
            setattr(exc, "report_path", str(paused_report_path))
        else:
            setattr(exc, "report_path", "")
        setattr(exc, "workspace_path", str(runtime_dir))
        raise
    except Exception as exc:
        if not isinstance(exc, AuditBlockedError):
            logged = write_failure_log(
                exc,
                operation="modpack-resourcepack",
                input_path=input_path,
                output_path=output_path,
            )
            if logged:
                setattr(exc, "diagnostic_log_path", str(logged))
        raise
    finally:
        try:
            if bound_ledger_translator is not None:
                setattr(bound_ledger_translator, "cost_ledger", previous_ledger)
        finally:
            try:
                if bound_terms_translator is not None:
                    setattr(bound_terms_translator, "official_terms", previous_official_terms)
            finally:
                try:
                    if memory is not None:
                        memory.close()
                finally:
                    if sink_token is not None:
                        from .events import reset_current_sink

                        reset_current_sink(sink_token)


def _assemble_modpack_report(
    *,
    input_path: Path,
    output_path: Path,
    fingerprint: str,
    task_id: str,
    units: list[TextUnit],
    scan_result: ScanResult,
    mod_coverage: list[ModCoverageEntry],
    translator: TranslatorProvider,
    run_ledger: RunCostLedger,
    translated: int,
    reused: int,
    skipped: int,
    audit_summary: dict[str, Any],
    report_json_path: Path,
    workspace_path: str,
    event_log_path: str,
    publication_status: str,
) -> TranslationReport:
    outcomes = dict(Counter(unit_outcome_status(u) for u in units))
    units_translated = outcomes.get("written", 0)
    units_validation_failed = outcomes.get("candidate_rejected", 0)
    units_writeback_failed = outcomes.get("writeback_failed", 0)
    units_original_preserved = (
        outcomes.get("source_preserved", 0)
        + outcomes.get("mechanism_locked", 0)
        + outcomes.get(INTENTIONAL_KEEP, 0)
    )
    failure_counts = dict(getattr(translator, "failure_counts", {}) or {})
    failure_samples = dict(getattr(translator, "failure_samples", {}) or {})
    for unit in units:
        cv = unit.metadata.get("candidate_validation")
        if isinstance(cv, dict) and cv.get("reason") in {"mod_format_token", "patchouli_macro", "ftbquest_format_token"}:
            reason = str(cv["reason"])
            failure_counts[reason] = failure_counts.get(reason, 0) + 1
            failure_samples.setdefault(reason, f"{unit.locator}: {unit.source_text[:80]}")

    ledger_snap = run_ledger.snapshot()
    spending_summary = run_ledger.spending.summary() if run_ledger.spending is not None else {}
    return TranslationReport(
        input_path=input_path,
        output_path=output_path,
        input_fingerprint=fingerprint,
        scanned=len(units),
        translated=translated,
        reused=reused,
        skipped=skipped,
        high_risk=sum(1 for u in units if u.risk_level == RiskLevel.HIGH),
        warnings=list(scan_result.warnings),
        infos=list(scan_result.infos),
        failure_counts=failure_counts,
        failure_samples=failure_samples,
        retry_counts=dict(getattr(translator, "retry_counts", {}) or {}),
        groups_total=int(getattr(translator, "groups_completed", 0) + getattr(translator, "failed_groups", 0)),
        groups_completed=int(getattr(translator, "groups_completed", 0)),
        failed_groups=int(getattr(translator, "failed_groups", 0)),
        reviewed_groups=int(getattr(translator, "reviewed_groups", 0)),
        review_corrected=int(getattr(translator, "review_corrected", 0)),
        review_pending_groups=int(getattr(translator, "review_pending_groups", 0)),
        api_requests=int(getattr(translator, "api_requests", 0)),
        token_usage=dict(ledger_snap.get("token_usage") or getattr(translator, "token_usage", {}) or {}),
        usage_reported_requests=int(ledger_snap.get("usage_reported_requests") or getattr(translator, "usage_reported_requests", 0)),
        usage_missing_requests=int(ledger_snap.get("usage_missing_requests") or getattr(translator, "usage_missing_requests", 0)),
        usage_run_id=str(ledger_snap.get("usage_run_id") or ""),
        usage_seq=int(ledger_snap.get("usage_seq") or 0),
        usage_breakdown=dict(ledger_snap.get("usage_breakdown") or {}),
        stage_wall_ms=dict(ledger_snap.get("stage_wall_ms") or {}),
        spending_summary=spending_summary,
        filtered_counts=dict(scan_result.filtered_counts),
        mod_coverage=list(mod_coverage),
        units_total=len(units),
        units_translated=units_translated,
        units_original_preserved=units_original_preserved,
        units_validation_failed=units_validation_failed,
        units_writeback_failed=units_writeback_failed,
        unit_outcomes=outcomes,
        used_auto_glossary=False,
        event_log_path=event_log_path,
        audit=audit_summary or None,
        audit_blocked=bool(audit_summary.get("blocked")),
        task_id=task_id,
        publication_status=publication_status,
        workspace_path=workspace_path,
        report_path=str(report_json_path),
        recoverable=(publication_status == "withheld"),
    )
