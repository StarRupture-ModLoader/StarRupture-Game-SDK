"""Offline native enum evidence, qualification, and SDK source repair CLI."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from native_manifest import (_generated_type_candidates, build_native_manifest,
                             validate_native_manifest)
from pe_identity import sha256
from qualification import PLAN_FORMAT, PLAN_VERSION, qualify_sdk
from repair import apply_plan, current_file_hashes
from use_site_evidence import build_use_site_evidence, generated_field_owner_members


def _read_json(path: Path) -> dict[str, Any]:
    """Load a UTF-8 JSON object and reject non-object roots."""
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict): raise ValueError(f"expected JSON object in {path}")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    """Write stable, human-readable UTF-8 JSON without altering SDK sources."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path.write_text(data, encoding="utf-8", newline="\n")


def _plan_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """Summarize proven actions and unresolved/deferred evidence."""
    actions: dict[str, int] = {}
    for action in plan.get("actions", []):
        key = action["kind"]
        actions[key] = actions.get(key, 0) + 1
    classes: dict[str, int] = {}
    declarations = plan.get("declarations", [])
    enumerators = 0
    for declaration in declarations:
        for member in declaration.get("members", []):
            classes[member["classification"]] = classes.get(member["classification"], 0) + 1
            enumerators += 1
    deferred: dict[str, int] = {}
    for item in plan.get("deferred", []):
        key = item["kind"]
        deferred[key] = deferred.get(key, 0) + 1
    datatype_group_status = {"applied": 0, "deferred": 0}
    for group in plan.get("datatypeGroups", []):
        datatype_group_status[group["status"]] = datatype_group_status.get(group["status"], 0) + 1
    name_diagnostics = {"acceptedPrefixWithoutSharedName": 0,
                        "rejectedWithoutSharedMemberNames": 0,
                        "rejectedNameOnlyAgreementWithoutExactPair": 0}
    for item in plan.get("matchDiagnostics", []):
        key = {"accepted-prefix-relationship": "acceptedPrefixWithoutSharedName",
               "rejected-no-agreeing-member-names": "rejectedWithoutSharedMemberNames",
               "rejected-name-only-agreement": "rejectedNameOnlyAgreementWithoutExactPair"}[item["status"]]
        name_diagnostics[key] += 1
    return {"target": plan["target"], "gameBuildId": plan["gameBuildId"],
            "sourceFiles": plan["sourceFileCount"], "enumDeclarations": len(declarations),
            "generatedEnumerators": enumerators, "matchStatus": {
                "matched": sum(row["matchStatus"] == "matched-complete-unique" for row in declarations),
                "ambiguous": sum(row["matchStatus"] == "ambiguous" for row in declarations),
                "unmatched": sum(row["matchStatus"] == "unmatched" for row in declarations)},
            "memberClassifications": classes, "proposedActions": actions,
            "memberNameDiagnostics": name_diagnostics,
            "datatypeGroups": datatype_group_status,
            "byteBackedStorageRepairs": len(plan.get("fieldStorageEdits", [])),
            "deferred": deferred, "sourceTreeSha256": plan["sourceTreeSha256"],
            "sourceTreeSha256After": plan.get("sourceTreeSha256After")}


def _validate_sdk_build(args: argparse.Namespace) -> None:
    """Require the requested CL identifier to match the selected SDK's build stamp."""
    build_file = args.sdk_root / "build_cl.txt"
    if not build_file.is_file():
        raise ValueError(f"SDK build stamp is missing: {build_file}")
    stamped = build_file.read_text(encoding="utf-8-sig").strip()
    match = re.search(r"(?:^|[-+])CL-(\d+)$", args.build_id)
    requested_cl = match.group(1) if match else args.build_id if args.build_id.isdecimal() else None
    if requested_cl is None or stamped != requested_cl:
        raise ValueError(f"requested build {args.build_id!r} does not match SDK build_cl.txt value {stamped!r}")


def _change_report(plans: list[dict[str, Any]]) -> dict[str, Any]:
    """Return every removed and renamed enumerator from Client and Server plans."""
    targets = {}
    build_ids = set()
    for plan in plans:
        target = plan.get("target")
        if target not in {"Client", "Server"} or target in targets:
            raise ValueError("reports require exactly one Client plan and one Server plan")
        build_ids.add(plan.get("gameBuildId"))
        declarations = {row["declarationId"]: row for row in plan.get("declarations", [])}
        removed = []
        renamed = []
        for action in plan.get("actions", []):
            if action.get("deferred"):
                continue
            declaration = declarations.get(action.get("declarationId"), {})
            detail = {"identity": declaration.get("identity"),
                      "sourceFile": declaration.get("file", declaration.get("sourceFile")),
                      "generatedName": action.get("generatedName"),
                      "nativeName": action.get("nativeName"),
                      "generatedValue": action.get("generatedValue"),
                      "nativeValue": action.get("nativeValue")}
            if action.get("kind") == "remove-member":
                removed.append(detail)
            elif (action.get("kind") == "correct-member"
                  and action.get("generatedName") != action.get("nativeName")):
                renamed.append(detail)
        targets[target] = {"removed": removed, "renamed": renamed}
    if set(targets) != {"Client", "Server"} or len(build_ids) != 1:
        raise ValueError("Client and Server plans must describe the same game build")
    return {"format": "starrupture.enum-reconstruction-change-report", "schemaVersion": 1,
            "gameBuildId": next(iter(build_ids)), "targets": targets,
            "counts": {target: {"removed": len(data["removed"]), "renamed": len(data["renamed"])}
                       for target, data in targets.items()}}


def _report(args: argparse.Namespace) -> dict[str, Any]:
    """Write a combined dependent-plugin review report from Client and Server plans."""
    report = _change_report([_read_json(args.client_plan), _read_json(args.server_plan)])
    _write_json(args.output, report)
    return {"status": "report-created", "gameBuildId": report["gameBuildId"],
            "counts": report["counts"], "output": str(args.output)}


def _extract(args: argparse.Namespace) -> dict[str, Any]:
    """Create a native manifest after strict PE/PDB and DIA identity checks."""
    manifest = build_native_manifest(args.target, args.build_id, args.executable,
                                     args.pdb, args.dia_extractor, args.dia_dll, args.sdk_root)
    _write_json(args.output, manifest)
    return {"status": "extracted", "target": args.target, "gameBuildId": args.build_id,
            "nativeEnumRecords": len(manifest["nativeEnums"]),
            "completeNativeEnumRecords": manifest["provenance"]["completeRecordCount"],
            "contentSha256": manifest["contentSha256"], "output": str(args.output)}


def _native_toolchain(args: argparse.Namespace, output_dir: Path) -> tuple[Path, Path]:
    """Find the installed Visual Studio DIA SDK and build the field extractor outside the SDK tree."""
    if os.name != "nt":
        raise ValueError("native evidence production requires Windows, Visual Studio C++, and the DIA SDK")
    program_files = os.environ.get("ProgramFiles(x86)") or os.environ.get("ProgramFiles")
    vswhere = args.vswhere or (Path(program_files) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
                               if program_files else None)
    if vswhere is None or not vswhere.is_file():
        raise ValueError("vswhere.exe was not found; install/enable the Visual Studio C++ x64 toolchain prerequisite")
    query = subprocess.run(
        [str(vswhere), "-latest", "-products", "*", "-requires",
         "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    installation = Path(query.stdout.strip()) if query.returncode == 0 and query.stdout.strip() else None
    if installation is None or not installation.is_dir():
        raise ValueError("vswhere found no Visual Studio installation with the C++ x64 tools component")
    vcvars = installation / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
    dia_root = installation / "DIA SDK"
    include = dia_root / "include"
    library = dia_root / "lib" / "amd64"
    dia_dll = args.dia_dll or (dia_root / "bin" / "amd64" / "msdia140.dll")
    for required, description in ((vcvars, "vcvars64.bat"), (include / "diacreate.h", "DIA SDK headers"),
                                  (library / "diaguids.lib", "amd64 DIA SDK library"),
                                  (dia_dll, "amd64 msdia140.dll")):
        if not required.is_file():
            raise ValueError(f"required {description} is unavailable; verify the Visual Studio DIA SDK component")
    source = Path(__file__).resolve().with_name("NativeFieldUseSiteExtract.cpp")
    if not source.is_file():
        raise ValueError("integrated NativeFieldUseSiteExtract.cpp source is missing")
    tool_dir = output_dir / ".native-tools"
    tool_dir.mkdir(parents=True, exist_ok=True)
    extractor = tool_dir / "NativeFieldUseSiteExtract.exe"
    object_file = tool_dir / "NativeFieldUseSiteExtract.obj"
    command = (f'call "{vcvars}" amd64 >nul && cl /nologo /std:c++17 /EHsc /W4 '
               f'/I"{include}" /Fo"{object_file}" "{source}" /link '
               f'/LIBPATH:"{library}" diaguids.lib advapi32.lib ole32.lib oleaut32.lib /OUT:"{extractor}"')
    result = subprocess.run(command, shell=True, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", check=False)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError("failed to build the DIA field extractor: "
                         + (" | ".join(detail[-3:]) if detail else f"compiler exit status {result.returncode}"))
    return extractor, dia_dll


def _produce(args: argparse.Namespace) -> dict[str, Any]:
    """Extract fresh native evidence, reconcile exact source anchors, and emit a report-only plan."""
    sdk_root = args.sdk_root.resolve()
    output_dir = args.output_dir.resolve()
    repository_root = Path(__file__).resolve().parents[3]
    if output_dir == repository_root or output_dir.is_relative_to(repository_root):
        raise ValueError("evidence output must be outside the contribution repository to protect private provenance")
    if output_dir == sdk_root or output_dir.is_relative_to(sdk_root) or sdk_root.is_relative_to(output_dir):
        raise ValueError("evidence output directory must be separate from the SDK input tree")
    for input_path, description in ((args.executable, "executable"), (args.pdb, "PDB")):
        if not input_path.is_file():
            raise ValueError(f"matching native {description} input does not exist")
    output_dir.mkdir(parents=True, exist_ok=True)
    extractor, dia_dll = _native_toolchain(args, output_dir)
    names = sorted(_generated_type_candidates(sdk_root), key=lambda name: (-len(name), name))
    if not names:
        raise ValueError("SDK scan found no generated enum declarations to scope native evidence")

    with tempfile.TemporaryDirectory(prefix="enum-evidence-", dir=output_dir) as temporary:
        temporary_dir = Path(temporary)
        names_path = temporary_dir / "generated-enum-names.txt"
        candidate_fields_path = temporary_dir / "generated-field-owner-members.tsv"
        field_path = temporary_dir / "native-field-use-sites.tsv"
        names_path.write_text("".join(name + "\n" for name in names), encoding="utf-8", newline="\n")
        field_candidates = generated_field_owner_members(sdk_root)
        candidate_fields_path.write_text(
            "".join(f"{owner}\t{member}\n" for owner, member in field_candidates),
            encoding="utf-8", newline="\n",
        )
        manifest = build_native_manifest(args.target, args.build_id, args.executable, args.pdb,
                                         extractor, dia_dll, sdk_root, names_path,
                                         candidate_fields_path, field_path)
        raw_fields = field_path.read_text(encoding="utf-8")
        sidecar, sidecar_report = build_use_site_evidence(
            sdk_root, args.target, args.build_id, manifest, raw_fields, sha256(
                Path(__file__).resolve().with_name("NativeFieldUseSiteExtract.cpp")))
        plan = qualify_sdk(sdk_root, args.target, args.build_id, manifest, sidecar, args.plain_char_mode)

        prefix = args.target
        manifest_path = output_dir / f"{prefix}-NativeEvidence.v1.json"
        sidecar_path = output_dir / f"{prefix}-UseSiteEvidence.v1.json"
        field_path_out = output_dir / f"{prefix}-NativeFieldUseSites.tsv"
        plan_path = output_dir / f"{prefix}-RepairPlan.v1.json"
        _write_json(manifest_path, manifest)
        _write_json(sidecar_path, sidecar)
        field_path_out.write_text(raw_fields, encoding="utf-8", newline="\n")
        _write_json(plan_path, plan)

    summary = _plan_summary(plan)
    summary.update({
        "status": "evidence-and-plan-created",
        "nativeManifestSha256": manifest["contentSha256"],
        "useSiteEvidenceSha256": sidecar["contentSha256"],
        "useSiteEvidence": sidecar_report,
        "evidenceFiles": [manifest_path.name, sidecar_path.name, field_path_out.name, plan_path.name],
        "diaValidated": manifest["provenance"]["diaValidated"],
        "pePdbIdentity": manifest["provenance"]["pdbIdentity"],
        "nativeEnumRecords": len(manifest["nativeEnums"]),
        "completeNativeEnumRecords": manifest["provenance"]["completeRecordCount"],
    })
    return summary


def _qualify(args: argparse.Namespace) -> dict[str, Any]:
    """Build a report-only, source-snapshot-bound correction plan."""
    manifest = _read_json(args.native_manifest)
    use_site_evidence = _read_json(args.use_site_evidence) if args.use_site_evidence else None
    plan = qualify_sdk(args.sdk_root, args.target, args.build_id, manifest, use_site_evidence,
                       args.plain_char_mode)
    _write_json(args.output, plan)
    summary = _plan_summary(plan)
    summary.update({"status": "plan-created", "output": str(args.output),
                    "planSha256": plan["contentSha256"]})
    return summary


def _repair(args: argparse.Namespace) -> dict[str, Any]:
    """Report proposed changes by default or apply a fully validated plan."""
    plan = _read_json(args.evidence)
    if plan.get("target") != args.target:
        raise ValueError(f"evidence target is {plan.get('target')!r}; requested {args.target!r}")
    if plan.get("gameBuildId") != args.build_id:
        raise ValueError("evidence game build does not match the requested SDK build")
    expected_char_mode = plan.get("targetConfiguration", {}).get("plainCharMode", "unknown")
    if args.plain_char_mode != expected_char_mode:
        raise ValueError("repair plain-char configuration does not match the qualified plan")
    result = apply_plan(args.sdk_root, plan, args.apply, args.plain_char_mode)
    return {**_plan_summary(plan), **result, "evidence": str(args.evidence)}


def _verify(args: argparse.Namespace) -> dict[str, Any]:
    """Check that an SDK tree exactly matches the qualified corrected snapshot."""
    plan = _read_json(args.evidence)
    if plan.get("target") != args.target or plan.get("gameBuildId") != args.build_id:
        raise ValueError("evidence target/build does not match verification request")
    expected_char_mode = plan.get("targetConfiguration", {}).get("plainCharMode", "unknown")
    if args.plain_char_mode != expected_char_mode:
        raise ValueError("verification plain-char configuration does not match the qualified plan")
    if plan.get("format") != PLAN_FORMAT or plan.get("schemaVersion") != PLAN_VERSION:
        raise ValueError("unsupported repair plan format or schema")
    expected_hash = __import__("hashlib").sha256(json.dumps(
        {key: value for key, value in plan.items() if key != "contentSha256"},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    if plan.get("contentSha256") != expected_hash:
        raise ValueError("repair plan content hash does not match")
    actual = current_file_hashes(args.sdk_root)
    if actual != plan.get("sourceFileHashesAfter"):
        raise ValueError("SDK tree does not match the qualified corrected snapshot")
    return {"status": "verified", "target": args.target, "gameBuildId": args.build_id,
            "sourceFiles": len(actual), "sourceTreeSha256": plan["sourceTreeSha256After"]}


def _add_target_args(parser: argparse.ArgumentParser) -> None:
    """Add explicit target and build identifiers to a CLI operation."""
    parser.add_argument("--target", required=True, choices=("Client", "Server"))
    parser.add_argument("--build-id", required=True, help="exact game build identifier from the matching executable")


def create_parser() -> argparse.ArgumentParser:
    """Build the documented standalone command-line interface."""
    parser = argparse.ArgumentParser(description="Qualify and repair generated game SDK enum declarations.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    extract = subparsers.add_parser("extract", help="validate a PE/PDB pair and emit native enum evidence")
    _add_target_args(extract)
    extract.add_argument("--executable", type=Path, required=True)
    extract.add_argument("--pdb", type=Path, required=True)
    extract.add_argument("--dia-extractor", type=Path, required=True)
    extract.add_argument("--dia-dll", type=Path, required=True)
    extract.add_argument("--sdk-root", type=Path, required=True, help="matching generated Client or Server SDK tree to scope evidence")
    extract.add_argument("--output", type=Path, required=True)
    extract.set_defaults(handler=_extract)
    produce = subparsers.add_parser("produce", help="extract fresh native and source-use evidence and create a repair plan")
    _add_target_args(produce)
    produce.add_argument("--sdk-root", type=Path, required=True)
    produce.add_argument("--executable", type=Path, required=True)
    produce.add_argument("--pdb", type=Path, required=True)
    produce.add_argument("--output-dir", type=Path, required=True,
                         help="evidence directory outside the SDK and contribution repository")
    produce.add_argument("--vswhere", type=Path, help="optional path to the installed Visual Studio vswhere.exe")
    produce.add_argument("--dia-dll", type=Path, help="optional path to the installed amd64 msdia140.dll")
    produce.add_argument("--plain-char-mode", choices=("unknown", "signed", "unsigned"), default="unknown",
                         help="explicit target compilation contract; select signed only when plain char is signed")
    produce.set_defaults(handler=_produce)
    qualify = subparsers.add_parser("qualify", help="inventory the full SDK and create a report-only repair plan")
    _add_target_args(qualify)
    qualify.add_argument("--sdk-root", type=Path, required=True)
    qualify.add_argument("--native-manifest", type=Path, required=True)
    qualify.add_argument("--use-site-evidence", type=Path,
                         help="optional PDB-qualified field-use evidence from the matching build")
    qualify.add_argument("--plain-char-mode", choices=("unknown", "signed", "unsigned"), default="unknown",
                         help="explicit target compilation contract; select signed only when plain char is signed")
    qualify.add_argument("--output", type=Path, required=True)
    qualify.set_defaults(handler=_qualify)
    repair = subparsers.add_parser("repair", help="report or apply a previously qualified plan")
    _add_target_args(repair)
    repair.add_argument("--sdk-root", type=Path, required=True)
    repair.add_argument("--evidence", type=Path, required=True)
    repair.add_argument("--plain-char-mode", choices=("unknown", "signed", "unsigned"), default="unknown",
                        help="must match the target configuration recorded by qualification")
    repair.add_argument("--apply", action="store_true", help="apply after whole-tree validation; default is report-only")
    repair.set_defaults(handler=_repair)
    verify = subparsers.add_parser("verify", help="verify the SDK tree against a corrected qualified plan")
    _add_target_args(verify)
    verify.add_argument("--sdk-root", type=Path, required=True)
    verify.add_argument("--evidence", type=Path, required=True)
    verify.add_argument("--plain-char-mode", choices=("unknown", "signed", "unsigned"), default="unknown",
                        help="must match the target configuration recorded by qualification")
    verify.set_defaults(handler=_verify)
    report = subparsers.add_parser("report", help="combine Client and Server removed/renamed enumerator reports")
    report.add_argument("--client-plan", type=Path, required=True)
    report.add_argument("--server-plan", type=Path, required=True)
    report.add_argument("--output", type=Path, required=True)
    report.set_defaults(handler=_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one CLI operation and print deterministic machine-readable JSON."""
    parser = create_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "sdk_root", None) is not None:
            _validate_sdk_build(args)
        result = args.handler(args)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        print(f"enum-reconstruction: error: {error}", file=sys.stderr)
        return 2
    print(f"Enum reconstruction {result.get('status')}: {result.get('target', '')} {result.get('gameBuildId', '')}".strip())
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

