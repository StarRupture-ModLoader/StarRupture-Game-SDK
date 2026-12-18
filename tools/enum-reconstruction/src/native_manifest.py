"""Build and validate compact native enum evidence manifests."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from codeview import MsfPdb
from pe_identity import pe_identity, sha256
from source import scan_sdk

FORMAT_NAME = "starrupture.native-enum-evidence"
SCHEMA_VERSION = 1
USE_SITE_FORMAT = "starrupture.native-enum-use-site-evidence"
USE_SITE_SCHEMA_VERSION = 1


def canonical_hash(value: Any) -> str:
    """Hash deterministic UTF-8 JSON while preserving large integer strings."""
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _generated_type_candidates(sdk_root: Path) -> set[str]:
    """Collect generated short names and established E-prefix variants."""
    names = set()
    for _, _, _, declarations in scan_sdk(sdk_root):
        for declaration in declarations:
            names.add(declaration.name)
            names.add(declaration.identity.split(".")[-1])
    for name in tuple(names):
        if len(name) > 1 and name[0] == "E" and name[1].isupper():
            names.add(name[1:])
    return names


def _read_codeview_records(pdb_path: Path, include_names: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]], int, int]:
    """Extract matching TPI enum records and counts without retaining unrelated types."""
    pdb = MsfPdb(pdb_path)
    try:
        records = []
        total = complete = 0
        for record in pdb.enums():
            total += 1
            complete += bool(record.get("complete"))
            if record["name"].split("::")[-1] in include_names:
                records.append(record)
        return pdb.identity, records, total, complete
    finally:
        pdb.close()


def _deduplicate_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse identical type records while retaining every CodeView record index."""
    grouped: dict[str, dict[str, Any]] = {}
    for record in records:
        excluded = {"recordTypeIndex", "underlyingTypeIndex", "fieldListTypeIndex"}
        semantic = {key: value for key, value in record.items() if key not in excluded}
        key = canonical_hash(semantic)
        grouped.setdefault(key, {**semantic, "recordTypeIndices": []})["recordTypeIndices"].append(record["recordTypeIndex"])
    result = list(grouped.values())
    for record in result:
        record["recordTypeIndices"].sort()
    return sorted(result, key=lambda item: (item.get("name", ""), item["recordTypeIndices"][0]))


def _validate_pe_pair(pe: dict[str, Any], pdb_identity: dict[str, Any]) -> dict[str, Any]:
    """Require one PE RSDS identity to match the supplied PDB GUID and age."""
    matches = [
        item for item in pe["codeview"]
        if item["guid"].lower() == pdb_identity["guid"].lower()
        and int(item["age"]) == int(pdb_identity["age"])
    ]
    if not matches:
        raise ValueError("PE RSDS GUID/age does not match the PDB identity")
    if len(matches) != 1:
        raise ValueError("PE contains multiple RSDS entries matching the PDB")
    # Keep only identity fields. CodeView records also carry an embedded local PDB path.
    return {"guid": matches[0]["guid"], "age": int(matches[0]["age"])}


def _run_dia(extractor: Path, dia_dll: Path, pdb_path: Path, identity: dict[str, Any],
             field_enum_names: Path | None = None, field_owner_members: Path | None = None,
             field_output: Path | None = None) -> None:
    """Run the standalone DIA extractor to validate PDB identity and symbols."""
    field_arguments = (field_enum_names, field_owner_members, field_output)
    if any(argument is None for argument in field_arguments) and any(argument is not None for argument in field_arguments):
        raise ValueError("field enum names, owner/member candidates, and output must be supplied together")
    guid = "{" + identity["guid"] + "}"
    command = [str(extractor), str(dia_dll), str(pdb_path), guid, str(identity["age"])]
    if field_enum_names is not None:
        command.extend((str(field_enum_names), str(field_owner_members), str(field_output)))
    result = subprocess.run(
        command,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", check=False,
    )
    if result.returncode:
        message = result.stderr.strip() or f"exit status {result.returncode}"
        raise ValueError(f"DIA extraction failed: {message}")


def build_native_manifest(
    target: str, build_id: str, executable: Path, pdb_path: Path,
    dia_extractor: Path, dia_dll: Path, sdk_root: Path,
    field_enum_names: Path | None = None, field_owner_members: Path | None = None,
    field_output: Path | None = None,
) -> dict[str, Any]:
    """Validate the executable/PDB pair and return versioned native enum evidence."""
    if target not in {"Client", "Server"}:
        raise ValueError("target must be Client or Server")
    if not build_id.strip():
        raise ValueError("game build identity must be supplied")
    pe = pe_identity(executable)
    include_names = _generated_type_candidates(sdk_root)
    pdb_identity, enums, total_records, total_complete = _read_codeview_records(pdb_path, include_names)
    rsds = _validate_pe_pair(pe, pdb_identity)
    _run_dia(dia_extractor, dia_dll, pdb_path, pdb_identity,
             field_enum_names, field_owner_members, field_output)
    original_record_count = len(enums)
    enums = _deduplicate_records(enums)
    provenance = {
        "executableName": executable.name,
        "executableSha256": pe["sha256"],
        "peMachine": pe["machine"],
        "peTimestamp": pe["peTimestamp"],
        "rsds": rsds,
        "pdbName": pdb_path.name,
        "pdbSha256": sha256(pdb_path),
        "pdbIdentity": pdb_identity,
        "diaValidated": True,
        "diaExtractor": ("NoRegCoCreate + IDiaDataSource::loadAndValidateDataFromPdb + native field inventory"
                         if field_enum_names is not None else
                         "NoRegCoCreate + IDiaDataSource::loadAndValidateDataFromPdb"),
        "enumRecordCount": original_record_count,
        "sourceEnumRecordCount": total_records,
        "sourceCompleteEnumRecordCount": total_complete,
        "uniqueEnumRecordCount": len(enums),
        "completeRecordCount": sum(1 for item in enums if item["complete"]),
        "scopeFilter": "native enum short name among generated SDK declaration candidates",
    }
    manifest = {
        "format": FORMAT_NAME,
        "schemaVersion": SCHEMA_VERSION,
        "target": target,
        "gameBuildId": build_id,
        "provenance": provenance,
        "nativeEnums": enums,
    }
    manifest["contentSha256"] = canonical_hash({key: value for key, value in manifest.items() if key != "contentSha256"})
    return manifest


def import_validated_research_manifest(
    target: str, build_id: str, identity_path: Path, codeview_jsonl: Path,
    dia_jsonl: Path, sdk_root: Path,
) -> dict[str, Any]:
    """Filter validated Phase 2 records for one SDK without reopening its PDB."""
    identity_data = json.loads(identity_path.read_text(encoding="utf-8-sig"))
    pe_records = identity_data.get("codeview", [])
    include_names = _generated_type_candidates(sdk_root)
    selected = []
    total_records = total_complete = 0
    with codeview_jsonl.open(encoding="utf-8-sig") as stream:
        header = json.loads(next(stream))
        pdb_identity = header["identity"]
        for line in stream:
            record = json.loads(line)
            if record.get("kind") != "enum":
                continue
            total_records += 1
            total_complete += bool(record.get("complete"))
            if record["name"].split("::")[-1] in include_names:
                selected.append(record)
    _validate_pe_pair({"codeview": pe_records}, pdb_identity)
    with dia_jsonl.open(encoding="utf-8-sig") as stream:
        dia_header = json.loads(next(stream))
    if dia_header.get("validation") != "DIA loadAndValidateDataFromPdb succeeded":
        raise ValueError("Phase 2 DIA manifest lacks successful PDB validation")
    if dia_header.get("guid", "").strip("{}").lower() != pdb_identity["guid"].lower():
        raise ValueError("Phase 2 DIA and CodeView PDB GUIDs differ")
    if int(dia_header.get("age", -1)) != int(pdb_identity["age"]):
        raise ValueError("Phase 2 DIA and CodeView PDB ages differ")
    enums = _deduplicate_records(selected)
    provenance = {
        "executableName": identity_data.get("executableName") or Path(identity_data.get("path", "executable")).name,
        "executableSha256": identity_data["sha256"],
        "peMachine": identity_data["machine"],
        "peTimestamp": identity_data["peTimestamp"],
        "rsds": next(item for item in pe_records if item["guid"].lower() == pdb_identity["guid"].lower()),
        "pdbName": identity_data["pdb"].get("name") or Path(identity_data["pdb"].get("path", "symbols.pdb")).name,
        "pdbSha256": identity_data["pdb"]["sha256"],
        "pdbIdentity": pdb_identity,
        "diaValidated": True,
        "diaExtractor": "Phase 2 registration-free DIA validation",
        "enumRecordCount": len(selected),
        "sourceEnumRecordCount": total_records,
        "sourceCompleteEnumRecordCount": total_complete,
        "uniqueEnumRecordCount": len(enums),
        "completeRecordCount": sum(1 for item in enums if item.get("complete")),
        "scopeFilter": "native enum short name among generated SDK declaration candidates",
    }
    manifest = {"format": FORMAT_NAME, "schemaVersion": SCHEMA_VERSION,
                "target": target, "gameBuildId": build_id, "provenance": provenance,
                "nativeEnums": enums}
    manifest["contentSha256"] = canonical_hash({key: value for key, value in manifest.items() if key != "contentSha256"})
    return manifest

def validate_native_manifest(manifest: dict[str, Any], target: str, build_id: str) -> None:
    """Reject wrong-target, wrong-build, incomplete or tampered native evidence."""
    if manifest.get("format") != FORMAT_NAME or manifest.get("schemaVersion") != SCHEMA_VERSION:
        raise ValueError("unsupported native evidence format or schema version")
    if manifest.get("target") != target:
        raise ValueError(f"evidence target is {manifest.get('target')!r}, requested {target!r}")
    if manifest.get("gameBuildId") != build_id:
        raise ValueError("evidence game build does not match the requested SDK build")
    provenance = manifest.get("provenance", {})
    if not provenance.get("diaValidated"):
        raise ValueError("native evidence has no successful DIA validation")
    expected_hash = canonical_hash({key: value for key, value in manifest.items() if key != "contentSha256"})
    if manifest.get("contentSha256") != expected_hash:
        raise ValueError("native evidence content hash does not match")
    for enum in manifest.get("nativeEnums", []):
        if enum.get("complete") and enum.get("memberCountDeclared") != enum.get("memberCountExtracted"):
            raise ValueError(f"complete native enum has inconsistent member count: {enum.get('name')}")


def validate_use_site_evidence(evidence: dict[str, Any], manifest: dict[str, Any],
                               target: str, build_id: str, source_tree_sha256: str,
                               source_file_count: int) -> None:
    """Bind field evidence to matching native and exact generated source snapshots."""
    if evidence.get("format") != USE_SITE_FORMAT or evidence.get("schemaVersion") != USE_SITE_SCHEMA_VERSION:
        raise ValueError("unsupported native enum use-site evidence format or schema")
    if evidence.get("target") != target or evidence.get("gameBuildId") != build_id:
        raise ValueError("use-site evidence target/build does not match the requested SDK")
    enum_provenance = manifest.get("provenance", {})
    use_provenance = evidence.get("provenance", {})
    expected_pdb = enum_provenance.get("pdbIdentity", {})
    actual_pdb = use_provenance.get("pdbIdentity", {})
    if (actual_pdb.get("guid", "").lower() != expected_pdb.get("guid", "").lower()
            or int(actual_pdb.get("age", -1)) != int(expected_pdb.get("age", -2))):
        raise ValueError("use-site evidence PDB GUID/age differs from native enum evidence")
    for key in ("pdbSha256", "executableSha256"):
        if use_provenance.get(key) != enum_provenance.get(key):
            raise ValueError(f"use-site evidence {key} differs from native enum evidence")
    source_provenance = evidence.get("sourceProvenance", {})
    if (source_provenance.get("sourceTreeSha256") != source_tree_sha256
            or int(source_provenance.get("sourceFileCount", -1)) != source_file_count):
        raise ValueError("use-site evidence source provenance does not match the SDK source snapshot")
    accepted_methods = {"requalified-source-anchors-against-retained-pdb-fields",
                        "fresh-DIA-field-records-reconciled-to-complete-generated-source-tree"}
    if source_provenance.get("qualificationMethod") not in accepted_methods:
        raise ValueError("use-site evidence source anchors were not reconciled against validated native PDB fields")
    expected_hash = canonical_hash({key: value for key, value in evidence.items() if key != "contentSha256"})
    if evidence.get("contentSha256") != expected_hash:
        raise ValueError("use-site evidence content hash does not match")
    for record in evidence.get("fieldUses", []):
        required = ("target", "identity", "sourceFile", "line", "useSiteKind", "typeForm", "pdbAnchorMatch",
                    "containerKind", "arrayDimension", "sourceTypeOrExpression",
                    "containingType", "memberName", "storageOffsetHex",
                    "pdbMatchedTypeForms", "pdbMatchedTypeSizesBytes",
                    "propertyAnnotationSizeBytes", "pdbStorageSizeAgreement")
        if any(key not in record for key in required):
            raise ValueError("use-site evidence field record is missing a required field")
        if record["target"] != target:
            raise ValueError("use-site evidence contains a record for the wrong target")
