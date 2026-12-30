from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


FAILURE_REASON_LABELS = {
    "map_term_conflict": "地图术语不一致",
    "missing_api_key": "缺少 API Key",
    "network_disconnected": "服务端断开连接",
    "network_error": "网络连接失败",
    "timeout": "请求超时",
    "rate_limited": "接口限流",
    "server_error": "服务端错误",
    "http_error": "API HTTP 错误",
    "response_format": "响应格式无效",
    "no_chinese_output": "未返回中文译文",
    "placeholder_mismatch": "占位符不匹配",
    "low_quality": "质量校验未通过",
    "unexpected_expansion": "出现无来源扩写",
    "structural_token": "新增链接或命令",
    "review_response_format": "审校响应格式无效",
    "review_rejected": "审校未通过",
    "visual_glyph": "视觉字形资源",
    "external_link_label": "外链按钮标签",
    "command_feedback": "命令执行回显",
    "reference_locked": "命令选择器引用锁定",
    "player_name": "玩家名/署名",
    "author_name": "书籍作者名",
    "entity_name_preserved": "实体名保留",
    "entity_display_name": "安全增量显示文本",
    "unknown_identity": "未知身份字段",
    "mechanism_locked": "机制字段锁定",
    "unknown_mechanism_field": "未审计机制字段",
    "unparsed_mechanism": "未解析命令",
    "nbt_parse_error": "NBT 解析失败",
    "newline_structure": "换行结构被破坏",
    "unexpected_error": "未分类错误",
    "meta_response": "模型元回复穿漏",
    "model_scaffolding": "译文含模型输出标记",
    "instruction_quantity": "任务数量或上下限不符",
    "instruction_order": "按钮操作顺序颠倒",
    "instruction_condition": "开门前置条件缺失或颠倒",
    "instruction_exception": "方块破坏规则的例外对象缺失或错误",
    "instruction_negation": "操作指令否定词丢失",
    "book_paragraphs": "书页段落缺失或合并",
    "book_figure": "书页图形或对齐被改动",
    "book_steps": "书页步骤编号被改动",
    "lore_control": "物品操作触发标签被改动",
    "lore_element_color": "着色元素词失去原义",
    "lore_attribute": "只读物品属性数值被重复写入",
    "lore_relation": "物品说明关系未保留",
    "rules_prohibition": "规则禁止范围未保留",
    "semantic_review_failed": "操作步骤或制造关系缺少有效语义审校",
    "puzzle_content": "谜题文本需要保留",
    "cross_id_mismatch": "批翻译 ID 交叉错位",
    "official_term_conflict": "官方术语冲突",
    "family_alignment_failed": "自动术语词族对齐未通过",
    "alignment_failed": "自动术语概念对齐未通过",
    "resolution_failed": "自动术语冲突消解未通过",
    "review_failed": "自动术语复审未通过",
    "definition_failed": "自动术语定译未通过",
    "discovery_failed": "自动术语抽取未通过",
    "coverage_failed": "自动术语查漏未通过",
    "mod_format_token": "模组格式符不匹配",
    "modpack_source_conflict": "多来源原文冲突跳过",
    "patchouli_macro": "Patchouli 手册宏不匹配",
    "ftbquest_format_token": "FTB 任务书格式标记不匹配",
}


def summarize_failure_counts(counts: dict[str, int]) -> str:
    return "，".join(f"{FAILURE_REASON_LABELS.get(reason, reason)} {count}" for reason, count in counts.items() if count)


@dataclass(slots=True)
class TextUnit:
    id: str
    source_text: str
    file_path: str
    format: str
    locator: str
    context: str = ""
    risk_level: RiskLevel = RiskLevel.LOW
    suggested_target: str | None = None
    final_target: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # Conservative field policy. IMMUTABLE_* never go to the AI;
    # UNKNOWN_REVIEW is recorded and kept original; only TRANSLATABLE_DISPLAY is sent.
    policy: str = ""
    policy_reason: str = ""
    reference_sources: list[str] = field(default_factory=list)
    # Mechanism object / display association used by the reference index.
    # Never inferred from source text alone when multiple objects share a word.
    object_key: str = ""
    canonical_key: str = ""


def structured_locator(unit: TextUnit) -> dict[str, Any] | None:
    try:
        parsed = json.loads(unit.locator)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass(slots=True)
class ScanResult:
    root: Path
    text_units: list[TextUnit] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)
    filtered_counts: dict[str, int] = field(default_factory=dict)
    # Cross-file mechanism reference index: values consumed by selectors, NBT
    # predicates or clear/execute-if-items match clauses. A value in this set
    # must never change between input and output.
    mechanism_refs: set[str] = field(default_factory=set)
    # (file_path, command_line) pairs seen during scan, used by the read-only
    # pre-publication resource audit without a second file pass.
    commands: list[tuple[str, str]] = field(default_factory=list)
    # Per-file filtered counts (reason -> count), giving the report file
    # positions for unparsed_mechanism / mechanism_locked diagnostics.
    file_filtered: dict[str, dict[str, int]] = field(default_factory=dict)
    # Bounded, redacted details for every filtered string (not just counts).
    filtered_details: list[dict[str, Any]] = field(default_factory=list)
    filtered_detail_total: int = 0
    # Display leaves a command payload carries but ``looks_translatable`` refuses
    # (a one/two-letter article between two real display leaves).  They are only
    # promoted to units when the reviewed fragment table names them.
    fragment_candidates: list[dict[str, Any]] = field(default_factory=list)
    # Cross-file reference index (definitions / uses / locked / unresolved).
    # Typed as Any so models stays import-cycle free; pipeline stores a ReferenceIndex.
    reference_index: Any = None
    # (rel_path, chunk_index) -> SHA-256 of padded raw chunk bytes that passed
    # full decompression and NBT parsing during scan(). Allows take_baseline()
    # to skip redundant decompression when raw bytes are cryptographically identical.
    verified_mca_chunk_sha: dict[tuple[str, int], str] = field(default_factory=dict)


@dataclass(slots=True)
class TranslationGroup:
    id: str
    file_path: str
    format: str
    context: str
    units: list[TextUnit]
    container_type: str = "generic"
    requires_review: bool = False
    review_only: bool = False
    layout_reflow: bool = False
    spatial_sign_cluster: bool = False


@dataclass(slots=True)
class ModCoverageEntry:
    """Per-mod asset library outcome recorded in the translation report."""

    archive: str
    modid: str
    source: str
    match_type: str  # full | partial | existing | none
    keys_total: int = 0
    keys_covered: int = 0
    keys_ai: int = 0
    ai_failures: int = 0


@dataclass(slots=True)
class ArchiveResult:
    """Per-archive outcome. Survives nested audit failure and old-report loading."""

    archive_id: str
    archive_chain: list[str] = field(default_factory=list)
    status: str = "pending"
    scanned: int = 0
    groups_completed: int = 0
    candidate_count: int = 0
    unit_ids: list[str] = field(default_factory=list)
    filtered_details: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    audit_issues: list[dict[str, Any]] = field(default_factory=list)
    staging_path: str = ""
    report_path: str = ""
    publication_status: str = "unknown"
    translated: int = 0
    reused: int = 0
    skipped: int = 0
    original_fingerprint: str = ""
    error_code: str = ""
    phase: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_id": self.archive_id,
            "archive_chain": list(self.archive_chain),
            "status": self.status,
            "scanned": self.scanned,
            "groups_completed": self.groups_completed,
            "candidate_count": self.candidate_count,
            "unit_ids": list(self.unit_ids),
            "filtered_details": list(self.filtered_details),
            "warnings": list(self.warnings),
            "audit_issues": list(self.audit_issues),
            "staging_path": self.staging_path,
            "report_path": self.report_path,
            "publication_status": self.publication_status,
            "translated": self.translated,
            "reused": self.reused,
            "skipped": self.skipped,
            "original_fingerprint": self.original_fingerprint,
            "error_code": self.error_code,
            "phase": self.phase,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> ArchiveResult:
        data = payload if isinstance(payload, dict) else {}
        known = {key: data[key] for key in cls.__dataclass_fields__ if key in data}
        known.setdefault("archive_id", str(data.get("archive_id") or ""))
        known.setdefault("publication_status", "unknown")
        return cls(**known)


@dataclass(slots=True)
class TranslationReport:
    input_path: Path
    output_path: Path
    # Identity of the input *content* at the time of this run. A report may only
    # seed a later run when this matches, so replacing a map file with a new
    # version cannot import the previous version's translations (B3).
    input_fingerprint: str = ""
    scanned: int = 0
    translated: int = 0
    reused: int = 0
    skipped: int = 0
    high_risk: int = 0
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)
    failure_counts: dict[str, int] = field(default_factory=dict)
    failure_samples: dict[str, str] = field(default_factory=dict)
    retry_counts: dict[str, int] = field(default_factory=dict)
    groups_total: int = 0
    groups_completed: int = 0
    failed_groups: int = 0
    reviewed_groups: int = 0
    review_corrected: int = 0
    review_pending_groups: int = 0
    planned_draft_calls: int = 0
    planned_review_calls: int = 0
    api_requests: int = 0
    token_usage: dict[str, int] = field(default_factory=dict)
    usage_reported_requests: int = 0
    usage_missing_requests: int = 0
    usage_run_id: str = ""
    usage_seq: int = 0
    usage_breakdown: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)
    glossary_progress: dict = field(default_factory=dict)
    stage_wall_ms: dict[str, int] = field(default_factory=dict)
    rate_limit_cooldowns: int = 0
    checkpointed_groups: int = 0
    seeded_drafts: int = 0
    # Terminology sent through a provider's native term channel and how often
    # its target survived into an accepted translation. Both stay 0 for
    # providers that carry terms in the prompt instead.
    terms_injected: int = 0
    terms_hit: int = 0
    consistency_unified: int = 0
    consistency_conflicts: list[dict[str, object]] = field(default_factory=list)
    # Cross-file reference index snapshot for JSON / HTML / JSONL reports.
    reference_index: dict[str, Any] = field(default_factory=dict)
    canonical_conflicts: list[dict[str, object]] = field(default_factory=list)
    filtered_counts: dict[str, int] = field(default_factory=dict)
    layout_reflow_groups: int = 0
    mod_coverage: list[ModCoverageEntry] = field(default_factory=list)
    spatial_sign_clusters: int = 0
    # Per-unit outcomes. Group completion is not the same as unit success:
    # a group can finish while some units keep the original or fail write-back.
    units_total: int = 0
    units_translated: int = 0
    units_original_preserved: int = 0
    units_validation_failed: int = 0
    units_writeback_failed: int = 0
    unit_outcomes: dict[str, int] = field(default_factory=dict)
    used_auto_glossary: bool = False
    spending_summary: dict[str, str] = field(default_factory=dict)
    # Bounded, redacted filter details (file/path/source/reason).
    filtered_details: list[dict[str, Any]] = field(default_factory=list)
    filtered_detail_total: int = 0
    # Path of the structured JSONL event stream when one was written.
    event_log_path: str = ""
    # Read-only input/output NBT text comparison and same-name structure
    # conflict diagnosis. Never implies a generated world was updated.
    nbt_text_diff: dict[str, Any] | None = None
    structure_conflicts: list[dict[str, Any]] = field(default_factory=list)
    # Read-only pre-publication audit (rescan of the output copy + resource
    # ID / mechanism / book layout checks). audit_blocked means clear
    # structural damage was found and publication must not proceed.
    audit: dict[str, Any] | None = None
    audit_blocked: bool = False
    entity_display_name: int = 0
    unknown_identity: int = 0
    task_id: str = ""
    publication_status: str = "unknown"
    archive_results: list[ArchiveResult] = field(default_factory=list)
    workspace_path: str = ""
    report_path: str = ""
    recoverable: bool = False
    # Passage revisions (§3.12): adopted / rejected / rolled back, with reasons.
    passage_revisions: list[dict[str, Any]] = field(default_factory=list)
    # B v1.4 reflow (§3.13): enabled flag, map wrap width, proposals, refusals, adoptions.
    passage_reflow: dict[str, Any] = field(default_factory=dict)
    passage_sentence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    """A UI-safe snapshot emitted while a translation job is running."""

    stage: str
    message: str
    percent: int
    scanned: int = 0
    translated: int = 0
    reused: int = 0
    skipped: int = 0
    ai_total: int = 0
    ai_done: int = 0
    ai_failed: int = 0
    current_file: str = ""
    last_error: str = ""
    failure_counts: dict[str, int] = field(default_factory=dict)
    retry_counts: dict[str, int] = field(default_factory=dict)
    review_pending_groups: int = 0
    groups_total: int = 0
    groups_done: int = 0
    reviewed_groups: int = 0
    review_corrected: int = 0
    planned_draft_calls: int = 0
    planned_review_calls: int = 0
    api_requests: int = 0
    token_usage: dict[str, int] = field(default_factory=dict)
    usage_reported_requests: int = 0
    usage_missing_requests: int = 0
    usage_run_id: str = ""
    usage_seq: int = 0
    usage_breakdown: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)
    glossary_progress: dict = field(default_factory=dict)
    stage_wall_ms: dict[str, int] = field(default_factory=dict)
    rate_limit_cooldowns: int = 0
    checkpointed_groups: int = 0
    seeded_drafts: int = 0
    terms_injected: int = 0
    terms_hit: int = 0
    filtered_counts: dict[str, int] = field(default_factory=dict)
    units_total: int = 0
    units_translated: int = 0
    units_original_preserved: int = 0
    units_validation_failed: int = 0
    units_writeback_failed: int = 0
    audit_errors: int = 0
    audit_warnings: int = 0
    # Per-HTTP-attempt latency, retry sleeps excluded, so a slow service is
    # distinguishable from long client-side backoff.
    last_attempt_ms: int = 0
    avg_response_ms: int = 0
    responded_requests: int = 0
    # Optional rich HTML payload (e.g. colored per-segment translation
    # results). When non-empty the GUI renders it in place of ``message``;
    # the runtime/text log always uses ``message`` (plain, searchable).
    message_html: str = ""
    elapsed_ms: int = 0
    problem_id: str = ""
    task_id: str = ""
    archive_id: str = ""
    sequence: int = 0
    scanned_total: int = 0
    groups_discovered: int = 0
    units_candidate_passed: int = 0
    units_published: int = 0
    archive_index: int = 0
    archives_discovered: int = 0
    # Per-package figures. They describe the package being processed right now
    # and are reported alongside the task-wide totals, never in place of them.
    local_scanned: int = 0
    local_groups_total: int = 0
    local_groups_completed: int = 0
    requests_started: int = 0
    requests_completed: int = 0
    requests_failed: int = 0
    retries: int = 0
    in_flight: int = 0
    queued: int = 0
    last_response_at: str = ""
    last_tool_progress_at: str = ""
    waiting_reason: str = ""
    next_retry_at: str = ""


@dataclass(frozen=True, slots=True)
class GlossaryEntry:
    source: str
    target: str
    note: str = ""
    priority: int = 100
