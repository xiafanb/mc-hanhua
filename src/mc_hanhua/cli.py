from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .glossary import Glossary
from .modpack import (
    detect_modpack_input,
    run_modpack_resourcepack,
    scan_modpack_languages,
    suggested_resourcepack_output,
)
from .pipeline import run_translation, scan, translate_archive_to_file
from .translator import TranslationPaused


def _print_summary(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_scan(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve()
    if not root.exists():
        print(f"Input does not exist: {root}", file=sys.stderr)
        return 2
    detection = detect_modpack_input(root)
    if detection.kind == "manifest_only_archive":
        print(detection.message, file=sys.stderr)
        return 2
    if root.is_file():
        print("scan currently expects an extracted directory. Use translate for archives.", file=sys.stderr)
        return 2
    result = scan(root)
    _print_summary(
        {
            "root": str(root),
            "text_units": len(result.text_units),
            "warnings": result.warnings,
            "high_risk": sum(1 for unit in result.text_units if unit.risk_level.value == "high"),
            "files": sorted({unit.file_path for unit in result.text_units}),
        }
    )
    return 0


def cmd_translate(args: argparse.Namespace) -> int:
    input_path = Path(args.path).resolve()
    detection = detect_modpack_input(input_path)
    if detection.kind == "manifest_only_archive":
        print(detection.message, file=sys.stderr)
        return 2
    output_path = Path(args.out).resolve()
    glossary_path = Path(args.glossary).resolve() if args.glossary else None
    memory_path = Path(args.memory).resolve() if args.memory else None
    if input_path.is_file() and output_path.suffix.lower() in {".zip", ".jar", ".mrpack"}:
        report = translate_archive_to_file(
            input_path,
            output_path,
            glossary_path=glossary_path,
            memory_path=memory_path,
            max_ai=args.max_ai,
            max_requests=args.max_requests,
        )
    else:
        report = run_translation(
            input_path,
            output_path,
            glossary_path=glossary_path,
            memory_path=memory_path,
            max_ai=args.max_ai,
            max_requests=args.max_requests,
        )
    _print_summary(
        {
            "input": str(report.input_path),
            "output": str(report.output_path),
            "scanned": report.scanned,
            "translated": report.translated,
            "reused": report.reused,
            "skipped": report.skipped,
            "high_risk": report.high_risk,
            "warnings": report.warnings,
        }
    )
    return 0


def cmd_modpack(args: argparse.Namespace) -> int:
    input_path = Path(args.path).resolve()
    if not input_path.exists():
        print(f"Input does not exist: {input_path}", file=sys.stderr)
        return 2
    detection = detect_modpack_input(input_path)
    if detection.kind == "manifest_only_archive":
        print(detection.message, file=sys.stderr)
        return 2
    if not detection.is_modpack_resourcepack:
        print(f"输入路径不是可识别的整合包实例或 mods 目录：{input_path}", file=sys.stderr)
        return 2

    if args.scan_only:
        scan_result, inventory = scan_modpack_languages(input_path)
        _print_summary(
            {
                "input": str(input_path),
                "kind": detection.kind,
                "mc_version": detection.mc_version,
                "pack_format": detection.pack_format,
                "fingerprint": inventory.fingerprint,
                "top_jars": inventory.top_jars,
                "nested_jars": inventory.nested_jars,
                "signed_jars": len(inventory.signed_jars),
                "modids": len(inventory.mod_en_maps),
                "existing_zh_protected": scan_result.filtered_counts.get("existing_zh_protected", 0),
                "pending_units": len(scan_result.text_units),
                "conflicts": scan_result.filtered_counts.get("modpack_source_conflict", 0),
                "warnings": scan_result.warnings[:20],
                "infos": scan_result.infos[:20],
            }
        )
        return 0

    output_path = Path(args.out).resolve() if args.out else suggested_resourcepack_output(input_path)
    if output_path.suffix.lower() != ".zip":
        print("整合包汉化资源包输出路径必须以 .zip 结尾。", file=sys.stderr)
        return 2
    glossary_path = Path(args.glossary).resolve() if args.glossary else None
    memory_path = Path(args.memory).resolve() if args.memory else None
    mod_assets_path = Path(args.mod_assets).resolve() if args.mod_assets else None
    report = run_modpack_resourcepack(
        input_path,
        output_path,
        glossary_path=glossary_path,
        memory_path=memory_path,
        mod_assets=mod_assets_path,
        max_ai=args.max_ai,
        max_requests=args.max_requests,
    )
    _print_summary(
        {
            "input": str(report.input_path),
            "output": str(report.output_path),
            "input_fingerprint": report.input_fingerprint,
            "scanned": report.scanned,
            "translated": report.translated,
            "reused": report.reused,
            "skipped": report.skipped,
            "unit_outcomes": report.unit_outcomes,
            "mods_covered": len(report.mod_coverage),
            "report_path": report.report_path,
            "warnings": report.warnings[:20],
        }
    )
    return 0


def cmd_glossary_import(args: argparse.Namespace) -> int:
    glossary = Glossary.from_file(Path(args.path).resolve())
    _print_summary({"entries": len(glossary.entries)})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mc-hanhua", description="Minecraft Java localization helper")
    sub = parser.add_subparsers(dest="command", required=True)

    scan_parser = sub.add_parser("scan", help="Scan an extracted pack/map/mod directory")
    scan_parser.add_argument("path")
    scan_parser.set_defaults(func=cmd_scan)

    translate_parser = sub.add_parser("translate", help="Copy, translate, and write a localized output")
    translate_parser.add_argument("path")
    translate_parser.add_argument("--out", required=True)
    translate_parser.add_argument("--glossary")
    translate_parser.add_argument("--memory")
    translate_parser.add_argument("--max-ai", type=int)
    translate_parser.set_defaults(func=cmd_translate)

    build_parser_ = sub.add_parser("build", help="Alias of translate for this MVP")
    build_parser_.add_argument("path")
    build_parser_.add_argument("--out", required=True)
    build_parser_.add_argument("--glossary")
    build_parser_.add_argument("--memory")
    build_parser_.add_argument("--max-ai", type=int)
    build_parser_.set_defaults(func=cmd_translate)

    for command in (translate_parser, build_parser_):
        command.add_argument("--max-requests", type=int, help="Network attempts per run, including retries (0 = offline)")

    modpack_parser = sub.add_parser("modpack", help="Scan a modpack instance and build an incremental zh_cn resource pack")
    modpack_parser.add_argument("path", help="Installed modpack instance directory or mods/ folder")
    modpack_parser.add_argument("--out", help="Output resource pack .zip path (defaults to sibling *_zh_cn_resourcepack.zip)")
    modpack_parser.add_argument("--scan-only", action="store_true", help="Only scan modpack languages and print summary")
    modpack_parser.add_argument("--mod-assets", help="Override mod asset library root directory")
    modpack_parser.add_argument("--glossary")
    modpack_parser.add_argument("--memory")
    modpack_parser.add_argument("--max-ai", type=int)
    modpack_parser.add_argument("--max-requests", type=int, help="Network attempts per run, including retries (0 = offline)")
    modpack_parser.set_defaults(func=cmd_modpack)

    glossary_parser = sub.add_parser("glossary", help="Glossary utilities")
    glossary_sub = glossary_parser.add_subparsers(dest="glossary_command", required=True)
    import_parser = glossary_sub.add_parser("import", help="Validate a glossary file")
    import_parser.add_argument("path")
    import_parser.set_defaults(func=cmd_glossary_import)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "max_requests", None) is not None and args.max_requests < 0:
        parser.error("--max-requests must be non-negative")
    try:
        return int(args.func(args))
    except TranslationPaused as exc:
        print(str(exc), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
