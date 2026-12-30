from __future__ import annotations

import json
import shutil
import urllib.error
from pathlib import Path
from threading import Event
from typing import Any

from PySide6.QtCore import QThread, Signal

from .archives import ARCHIVE_SUFFIXES
from .diagnostics import write_failure_log
from .quality import MEMORY_DB_FILENAME
from .translator import fetch_available_models


def run_translation(*args, **kwargs):
    from .pipeline import run_translation as _run_translation

    return _run_translation(*args, **kwargs)


def scan(*args, **kwargs):
    from .pipeline import scan as _scan

    return _scan(*args, **kwargs)


def copy_input(*args, **kwargs):
    from .pipeline import copy_input as _copy_input

    return _copy_input(*args, **kwargs)


def translate_archive_to_file(*args, **kwargs):
    from .pipeline import translate_archive_to_file as _translate_archive_to_file

    return _translate_archive_to_file(*args, **kwargs)


def run_modpack_resourcepack(*args, **kwargs):
    from .modpack import run_modpack_resourcepack as _run_modpack_resourcepack

    return _run_modpack_resourcepack(*args, **kwargs)


def scan_modpack_languages(*args, **kwargs):
    from .modpack import scan_modpack_languages as _scan_modpack_languages

    return _scan_modpack_languages(*args, **kwargs)


class TranslationWorker(QThread):
    progress = Signal(object)
    completed = Signal(object)
    records_loaded = Signal(object)
    paused = Signal(str, str)
    failed = Signal(str, str)

    def __init__(
        self,
        input_path: Path,
        output_path: Path,
        translator: Any,
        max_ai: int | None,
        *,
        options: dict | None = None,
        resume: bool = False,
    ) -> None:
        super().__init__()
        self.input_path = input_path
        self.output_path = output_path
        self.translator = translator
        self.max_ai = max_ai
        self.options = options or {}
        self.resume = resume
        self.manifest = None
        self.manifest_path = None
        self._cancel_event = Event()

    def request_stop(self) -> None:
        # The pipeline-level event stops copy/scan/write/repack stages even
        # when no AI translator is configured.
        self._cancel_event.set()
        if self.translator is not None:
            self.translator.request_cancel()

    def run(self) -> None:
        try:
            task_kind = str(self.options.pop("task_kind", "") or "")
            if self.input_path.exists():
                from datetime import UTC, datetime

                from .task_records import (
                    TaskManifest,
                    input_fingerprint_for_kind,
                    load_manifest,
                    save_manifest,
                )
                if self.input_path.is_dir():
                    # A04: refuse before any workspace directory is created.
                    from .pipeline import reject_output_inside_input

                    reject_output_inside_input(self.input_path, self.output_path)
                self.manifest_path = self.output_path.parent / ".mc-hanhua" / (self.output_path.name + ".task.json")
                if self.manifest_path.exists() and not self.resume:
                    previous = load_manifest(self.manifest_path)
                    self.resume = previous.state == "paused"
                if self.resume:
                    old = load_manifest(self.manifest_path)
                    if not task_kind and old.task_kind:
                        task_kind = old.task_kind
                    elif task_kind and old.task_kind and task_kind != old.task_kind:
                        raise ValueError("任务模式与已暂停记录不一致，请更换输出路径或重新选择输入。")
                    if self.options.get("retry") and self.options["retry"] != old.retry:
                        raise ValueError("已有暂停任务，请先恢复该任务或更换输出路径。")
                    if old.retry:
                        self.options["retry"] = old.retry
                    fingerprint = input_fingerprint_for_kind(self.input_path, task_kind)
                    if old.input_fingerprint != fingerprint or old.input_path != str(self.input_path.resolve()):
                        raise ValueError("输入已变化，不能继续旧任务；请重新选择输入开始新任务。")
                else:
                    fingerprint = input_fingerprint_for_kind(self.input_path, task_kind)
                if task_kind == "modpack_resourcepack" and self.output_path.suffix.lower() != ".zip":
                    raise ValueError("整合包汉化资源包输出路径必须以 .zip 结尾。")
                expected = self.options.pop("expected_fingerprint", None)
                if expected is not None and expected != fingerprint:
                    raise ValueError("输入已变化，修订不能应用于不同资源。")
                now = datetime.now(UTC).isoformat()
                self.manifest = TaskManifest(
                    self.output_path.name,
                    str(self.input_path.resolve()),
                    fingerprint,
                    str(self.output_path.resolve()),
                    "running",
                    now,
                    now,
                    retry=self.options.get("retry", {}),
                    task_kind=task_kind,
                )
                save_manifest(self.manifest_path, self.manifest)
            callback = self.progress.emit
            if task_kind == "modpack_resourcepack":
                report = run_modpack_resourcepack(
                    self.input_path,
                    self.output_path,
                    translator=self.translator,
                    max_ai=self.max_ai,
                    progress_callback=callback,
                    cancel_event=self._cancel_event,
                    **self.options,
                )
            elif self.input_path.is_file() and self.output_path.suffix.lower() in ARCHIVE_SUFFIXES:
                report = translate_archive_to_file(
                    self.input_path,
                    self.output_path,
                    translator=self.translator,
                    max_ai=self.max_ai,
                    progress_callback=callback,
                    cancel_event=self._cancel_event,
                    **self.options,
                )
            else:
                report = self._run_directory(callback)

            self._save_state("completed")
            self._emit_saved_records(getattr(report, "report_path", ""))
            self.completed.emit(report)
        except Exception as raw_exc:
            from .translator import TranslationPaused

            if isinstance(raw_exc, TranslationPaused):
                self._save_state("paused")
                self._emit_saved_records(str(getattr(raw_exc, "report_path", "") or ""))
                log_path = str(getattr(raw_exc, "diagnostic_log_path", ""))
                self.paused.emit(str(raw_exc), log_path)
                return
            self._save_state("failed")
            report_note = self._emit_saved_records(str(getattr(raw_exc, "report_path", "") or ""))
            log_path = str(getattr(raw_exc, "diagnostic_log_path", ""))
            if not log_path:
                logged = write_failure_log(
                    raw_exc,
                    operation="gui-translation",
                    input_path=self.input_path,
                    output_path=self.output_path,
                )
                log_path = str(logged or "")
            message = str(raw_exc)
            if report_note:
                message = f"{message}\n{report_note}"
            self.failed.emit(message, log_path)

    def _run_directory(self, callback):
        import tempfile

        runtime = self.output_path.parent / ".mc-hanhua"
        runtime.mkdir(parents=True, exist_ok=True)
        work_dir = runtime / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        job_dir = Path(tempfile.mkdtemp(prefix="directory-job-", dir=work_dir))
        stage = job_dir / "output"
        options = dict(self.options)
        options.setdefault("memory_path", runtime / "cache" / MEMORY_DB_FILENAME)
        options.setdefault("task_root", job_dir)
        options.setdefault("task_id", job_dir.name)
        try:
            report = run_translation(self.input_path, stage, translator=self.translator, max_ai=self.max_ai,
                                     display_output_path=self.output_path, progress_callback=callback,
                                     cancel_event=self._cancel_event, **options)
            if stage.exists():
                stage.rename(self.output_path)
            report.output_path = self.output_path
            # The job dir is removed below; the report moved with the output (A11).
            report.report_path = str(self.output_path / ".mc-hanhua" / "translation-report.json")
            report.workspace_path = str(self.output_path / ".mc-hanhua")
            shutil.rmtree(job_dir, ignore_errors=True)
            return report
        except Exception as cop:
            setattr(cop, "workspace_path", str(job_dir))
            candidate = job_dir / "translation-report.json"
            nested = stage / ".mc-hanhua" / "translation-report.json"
            if not candidate.is_file() and nested.is_file():
                candidate = nested
            setattr(cop, "report_path", str(candidate))
            setattr(cop, "recoverable", True)
            raise

    def _save_state(self, state: str) -> None:
        if self.manifest is not None and self.manifest_path is not None:
            from .task_records import save_manifest
            self.manifest.state = state
            save_manifest(self.manifest_path, self.manifest)

    def _candidate_report_paths(self, preferred: str = "") -> list[Path]:
        paths: list[Path] = []
        if preferred:
            paths.append(Path(preferred))
        runtime = self.output_path.parent / ".mc-hanhua"
        is_archive = self.output_path.suffix.lower() in ARCHIVE_SUFFIXES
        if is_archive:
            paths.append(runtime / "reports" / f"{self.output_path.stem}-translation-report.json")
            work = runtime / "work"
            if work.is_dir():
                newest = sorted(work.glob("job-*/translation-report.json"), key=lambda item: item.stat().st_mtime, reverse=True)
                paths.extend(newest[:3])
        else:
            paths.append(self.output_path / ".mc-hanhua" / "translation-report.json")
            paths.append(runtime / "work")
        if not is_archive:
            # A directory task may legitimately produce an archive-named
            # output (and vice versa); keep both lookup orders (A11).
            paths.append(runtime / "reports" / f"{self.output_path.stem}-translation-report.json")
        else:
            paths.append(self.output_path / ".mc-hanhua" / "translation-report.json")
        return paths

    def _emit_saved_records(self, preferred: str = "") -> str:
        for path in self._candidate_report_paths(preferred):
            if not path.is_file():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                return f"报告读取失败：{path}"
            report = payload.get("report") if isinstance(payload, dict) else {}
            if not isinstance(report, dict):
                continue
            input_value = str(report.get("input_path") or "")
            if input_value and Path(input_value).resolve() != self.input_path.resolve():
                continue
            self.records_loaded.emit(payload)
            return ""
        if preferred and Path(preferred).is_file():
            # Only a file that exists but cannot be read is a read failure. A
            # run that failed during scanning never wrote a report; saying
            # "报告读取失败：…work\" then just adds noise to the real error.
            return f"报告读取失败：{preferred}"
        return ""


class ReauditWorker(QThread):
    progress = Signal(object)
    completed = Signal(object)
    records_loaded = Signal(object)
    paused = Signal(str, str)
    failed = Signal(str, str)

    def __init__(self, workspace: Path, output_path: Path) -> None:
        super().__init__()
        self.workspace = workspace
        self.output_path = output_path
        self._cancel_event = Event()

    def request_stop(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        from .translator import TranslationPaused

        try:
            from .pipeline import republish_from_workspace

            report = republish_from_workspace(self.workspace, self.output_path, progress_callback=self.progress.emit, cancel_event=self._cancel_event)
            report_path = Path(report.report_path) if report.report_path else self.workspace / "translation-report.json"
            if report_path.is_file():
                self.records_loaded.emit(json.loads(report_path.read_text(encoding="utf-8")))
            self.completed.emit(report)
        except TranslationPaused as exc:
            # A cancel during re-audit is a pause, not a failure (A12).
            self.paused.emit(str(exc), str(getattr(exc, "diagnostic_log_path", "") or ""))
        except Exception as raw_exc:
            from .audit import AuditBlockedError

            if isinstance(raw_exc, AuditBlockedError):
                report_path = Path(raw_exc.report_path) if raw_exc.report_path else self.workspace / "translation-report.json"
                if report_path.is_file():
                    self.records_loaded.emit(json.loads(report_path.read_text(encoding="utf-8")))
            log_path = str(getattr(raw_exc, "diagnostic_log_path", "") or "")
            if not log_path:
                logged = write_failure_log(raw_exc, operation="reaudit", input_path=self.workspace, output_path=self.output_path)
                log_path = str(logged or "")
            self.failed.emit(str(raw_exc), log_path)


class ScanPreviewWorker(QThread):
    progress = Signal(object)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, input_path: Path, *, task_kind: str = "") -> None:
        super().__init__()
        self.input_path = input_path
        self.task_kind = task_kind
        self._cancel_event = Event()

    def request_stop(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        import tempfile

        from .events import _preview_details

        token = _preview_details.set(True)
        try:
            if self.task_kind == "modpack_resourcepack":
                result, _inventory = scan_modpack_languages(self.input_path, cancel_event=self._cancel_event)
                self.completed.emit(result)
                return
            from .modpack import detect_modpack_input

            detection = detect_modpack_input(self.input_path)
            if detection.kind == "manifest_only_archive":
                self.failed.emit(detection.message)
                return
            with tempfile.TemporaryDirectory(prefix="mc-hanhua-scan-") as tmp:
                working = self.input_path if self.input_path.is_dir() else copy_input(self.input_path, Path(tmp) / "input", cancel_event=self._cancel_event)
                result = scan(working, cancel_event=self._cancel_event)
                self._scan_nested(working, result, "", 0)
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            _preview_details.reset(token)

    def _scan_nested(self, root, result, prefix, depth):
        import tempfile

        from .pipeline import _check_cancel, copy_input, iter_files, scan

        for archive in iter_files(root):
            _check_cancel(self._cancel_event)
            if archive.suffix.lower() not in ARCHIVE_SUFFIXES:
                continue
            if depth >= 3:
                result.warnings.append("嵌套超过三层，预览未展开：" + prefix + archive.name)
                continue
            with tempfile.TemporaryDirectory(prefix="mc-preview-nested-") as tmp:
                nested = copy_input(archive, Path(tmp) / "input", cancel_event=self._cancel_event)
                child = scan(nested, cancel_event=self._cancel_event, allow_new_names=False)
                child_prefix = prefix + archive.relative_to(root).as_posix() + "!/"
                for unit in child.text_units:
                    unit.file_path = child_prefix + unit.file_path
                for detail in child.filtered_details:
                    detail["file"] = child_prefix + str(detail.get("file", ""))
                result.text_units.extend(child.text_units)
                result.filtered_details.extend(child.filtered_details)
                for key, value in child.filtered_counts.items():
                    result.filtered_counts[key] = result.filtered_counts.get(key, 0) + value
                result.warnings.extend(child.warnings)
                if depth:
                    result.warnings.append("深层嵌套内容仅供检查，当前翻译流程不递归写回：" + child_prefix)
                    for unit in child.text_units:
                        unit.policy = "UNKNOWN_REVIEW"
                        unit.policy_reason = "nested_writeback_unsupported"
                self._scan_nested(nested, result, child_prefix, depth + 1)


class ModelListWorker(QThread):
    loaded = Signal(object)
    failed = Signal(str)

    def __init__(self, base_url: str, api_key: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.api_key = api_key

    def run(self) -> None:
        # Delegate to the shared implementation so the Qt dialog, the HTML
        # shell and the translator all normalise endpoints and parse model
        # listings (id/name/model/slug/display_name) identically.
        try:
            models = fetch_available_models(self.base_url, self.api_key)
            self.loaded.emit(models)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            self.failed.emit(str(exc))
