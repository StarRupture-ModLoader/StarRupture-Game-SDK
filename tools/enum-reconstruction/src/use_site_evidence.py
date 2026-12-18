"""Reconcile fresh DIA native field records to exact generated source anchors."""
from __future__ import annotations

import csv
import io
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from native_manifest import (USE_SITE_FORMAT, USE_SITE_SCHEMA_VERSION, canonical_hash,
                             validate_native_manifest)
from qualification import TYPE_WIDTHS, _datatype_use_scan, _match_native, _native_maps, _tree_fingerprint
from repair import current_file_hashes
from source import mask_non_code, scan_sdk

FIELD_ANNOTATION = re.compile(r"//\s*0x([0-9A-Fa-f]+)\s*\(0x([0-9A-Fa-f]+)\)")
DIRECT_FIELD = re.compile(r"([A-Za-z_]\w*)\s+([A-Za-z_]\w*)\s*;\s*")
TARRAY_FIELD = re.compile(r"TArray\s*<\s*([A-Za-z_]\w*)\s*>\s*([A-Za-z_]\w*)\s*;\s*")
IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_]\w*)(?![A-Za-z0-9_])")


def _norm_offset(value: str) -> int:
    """Parse decimal or hexadecimal DIA field offsets consistently."""
    return int(value, 16) if value.lower().startswith("0x") else int(value)


def _read_field_records(data: str) -> list[dict[str, str]]:
    """Read and validate the native field extractor's deterministic TSV output."""
    reader = csv.DictReader(io.StringIO(data), delimiter="\t")
    expected = {"kind", "udt", "member", "offset", "size", "typeTag", "typeName"}
    if reader.fieldnames is None or set(reader.fieldnames) != expected:
        raise ValueError("native field extractor output has an unsupported or incomplete header")
    records = []
    for row in reader:
        if row.get("kind") not in {"member", "incomplete"} or not row.get("udt") or not row.get("member"):
            raise ValueError("native field extractor returned an incomplete field record")
        if row["kind"] == "incomplete":
            if row.get("typeName") or row.get("typeTag") or row.get("size"):
                raise ValueError("incomplete native field marker contains unqualified metadata")
            if row.get("offset"):
                try:
                    if _norm_offset(row["offset"]) < 0:
                        raise ValueError
                except ValueError as exc:
                    raise ValueError("native field extractor returned an invalid incomplete offset") from exc
            records.append(row)
            continue
        if not row.get("typeName"):
            raise ValueError("native field extractor returned an incomplete field record")
        try:
            offset = _norm_offset(row["offset"])
            size = int(row["size"])
            type_tag = int(row["typeTag"])
        except ValueError as exc:
            raise ValueError("native field extractor returned an invalid offset, size, or type tag") from exc
        if offset < 0 or size <= 0 or type_tag <= 0:
            raise ValueError("native field extractor returned unavailable field metadata")
        records.append(row)
    return records


def generated_field_owner_members(root: Path) -> list[tuple[str, str]]:
    """Return owner/member pairs for source fields declared with generated enum types."""
    parsed_files = scan_sdk(root)
    declarations = [declaration for _, _, _, enums in parsed_files for declaration in enums]
    generated_names = {declaration.name for declaration in declarations}
    use_scan = _datatype_use_scan(root, parsed_files, declarations, generated_names)
    owner_members: set[tuple[str, str]] = set()
    for generated_name in sorted(generated_names):
        use_record = use_scan.get(generated_name)
        if use_record is None:
            continue
        for use in use_record["uses"]:
            if not use.get("ownerType") or use.get("ownerTypeAmbiguous"):
                continue
            direct = DIRECT_FIELD.fullmatch(use["codeText"])
            array = TARRAY_FIELD.fullmatch(use["codeText"])
            if direct and direct.group(1) == generated_name:
                owner_members.add((use["ownerType"], direct.group(2)))
            elif array and array.group(1) == generated_name:
                owner_members.add((use["ownerType"], array.group(2)))
    return sorted(owner_members)


def build_use_site_evidence(root: Path, target: str, build_id: str, manifest: dict[str, Any],
                            native_fields_tsv: str, field_extractor_sha256: str
                            ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build source-bound PDB field anchors from fresh DIA records and the SDK tree."""
    if target not in {"Client", "Server"}:
        raise ValueError("target must be Client or Server")
    validate_native_manifest(manifest, target, build_id)
    records = _read_field_records(native_fields_tsv)
    parsed_files = scan_sdk(root)
    declarations = [declaration for _, _, _, enums in parsed_files for declaration in enums]
    native_map = _native_maps(manifest)
    declaration_counts = Counter(declaration.name for declaration in declarations)
    declaration_by_name = {declaration.name: declaration for declaration in declarations
                           if declaration_counts[declaration.name] == 1}
    native_by_name: dict[str, dict[str, Any]] = {}
    candidates = set()
    aliases_to_names: dict[str, set[str]] = defaultdict(set)
    for declaration in declarations:
        native, _, _ = _match_native(declaration, native_map)
        if not native:
            continue
        native_by_name[declaration.name] = native
        for alias in {declaration.name, declaration.identity.split(".")[-1], native["name"].split("::")[-1]}:
            aliases_to_names[alias].add(declaration.name)
        width, signed = TYPE_WIDTHS.get(declaration.underlying, (None, None))
        underlying = native.get("underlying", {})
        if width is None or width // 8 != underlying.get("size") or signed != underlying.get("signed"):
            candidates.add(declaration.name)

    use_scan = _datatype_use_scan(root, parsed_files, declarations, candidates)
    incomplete_anchors: dict[tuple[str, str], set[int | None]] = defaultdict(set)
    for row in records:
        if row["kind"] == "incomplete":
            key = (row["udt"], row["member"])
            incomplete_anchors[key].add(_norm_offset(row["offset"]) if row.get("offset") else None)
    indexed_records: dict[tuple[str, str, int, str], list[dict[str, str]]] = defaultdict(list)
    unique_native_records = {tuple(row[key] for key in ("udt", "member", "offset", "size", "typeTag", "typeName"))
                             for row in records if row["kind"] == "member"}
    for record_key in sorted(unique_native_records):
        row = dict(zip(("udt", "member", "offset", "size", "typeTag", "typeName"), record_key))
        short_hits = {name for name in IDENTIFIER.findall(row["typeName"])
                      if name in aliases_to_names}
        generated_hits = {generated_name for alias in short_hits
                          for generated_name in aliases_to_names[alias]}
        if len(generated_hits) != 1:
            continue
        generated_name = next(iter(generated_hits))
        declaration = declaration_by_name.get(generated_name)
        if declaration is None or generated_name not in native_by_name:
            continue
        key = (generated_name, row["udt"], row["member"], _norm_offset(row["offset"]))
        indexed_records[key].append(row)

    code_cache: dict[str, tuple[list[str], list[str]]] = {}
    for path, text, _, _ in parsed_files:
        relative = path.relative_to(root).as_posix()
        code = mask_non_code(text)
        raw_lines = text.splitlines()
        code_lines = code.splitlines()
        code_cache[relative] = (code_lines, raw_lines)

    field_uses: list[dict[str, Any]] = []
    use_count = matched_count = ambiguous_count = incomplete_use_count = 0
    for generated_name in sorted(candidates):
        declaration = declaration_by_name.get(generated_name)
        use_record = use_scan.get(generated_name)
        if declaration is None or use_record is None:
            continue
        use_count += len(use_record["uses"])
        for use in use_record["uses"]:
            if not use.get("ownerType") or use.get("ownerTypeAmbiguous"):
                continue
            direct = DIRECT_FIELD.fullmatch(use["codeText"])
            array = TARRAY_FIELD.fullmatch(use["codeText"])
            if direct and direct.group(1) == generated_name:
                member_name = direct.group(2)
                container_kind = "none"
            elif array and array.group(1) == generated_name:
                member_name = array.group(2)
                container_kind = "TArray"
            else:
                continue

            relative = use["relativePath"]
            line_index = use["line"] - 1
            if relative not in code_cache or line_index >= len(code_cache[relative][1]):
                continue
            source_lines = code_cache[relative][1]
            code_lines = code_cache[relative][0]
            source_line = source_lines[line_index]
            code_line = code_lines[line_index].strip()
            annotation = FIELD_ANNOTATION.search(source_line)
            if annotation is None:
                continue
            storage_offset = int(annotation.group(1), 16)
            property_size = int(annotation.group(2), 16)
            incomplete_offsets = incomplete_anchors.get((use["ownerType"], member_name), set())
            if None in incomplete_offsets or storage_offset in incomplete_offsets:
                ambiguous_count += 1
                incomplete_use_count += 1
                continue
            key = (generated_name, use["ownerType"], member_name, storage_offset)
            matched_rows = indexed_records.get(key, [])
            if not matched_rows:
                continue
            matched_count += 1
            forms = sorted({row["typeName"] for row in matched_rows})
            sizes = sorted({row["size"] for row in matched_rows}, key=int)
            exact = len(matched_rows) == 1
            if not exact:
                ambiguous_count += 1
            kind = ("parameter_storage_field" if "_parameters.hpp" in relative.lower()
                    else "aggregate_storage_field")
            agreement = ("container_outer_size_only" if container_kind == "TArray" and sizes == [str(property_size)]
                         else "container_outer_size_mismatch" if container_kind == "TArray"
                         else "yes" if sizes == [str(property_size)] else "no")
            field_uses.append({
                "target": target,
                "identity": declaration.identity,
                "sourceFile": relative,
                "line": str(use["line"]),
                "useSiteKind": kind,
                "typeForm": "direct",
                "pdbAnchorMatch": "exact" if exact else "multiple",
                "containingType": use["ownerType"],
                "memberName": member_name,
                "storageOffsetHex": f"0x{storage_offset:X}",
                "containerKind": container_kind,
                "arrayDimension": "",
                "sourceTypeOrExpression": code_line,
                "pdbMatchedTypeForms": "|".join(forms),
                "pdbMatchedTypeSizesBytes": "|".join(sizes),
                "propertyAnnotationSizeBytes": str(property_size),
                "pdbStorageSizeAgreement": agreement,
            })

    file_hashes = current_file_hashes(root)
    evidence: dict[str, Any] = {
        "format": USE_SITE_FORMAT,
        "schemaVersion": USE_SITE_SCHEMA_VERSION,
        "target": target,
        "gameBuildId": build_id,
        "provenance": {key: manifest["provenance"][key] for key in
                       ("pdbIdentity", "pdbSha256", "executableSha256")},
        "sourceProvenance": {
            "sourceTreeSha256": _tree_fingerprint(file_hashes),
            "sourceFileCount": len(file_hashes),
            "qualificationMethod": "fresh-DIA-field-records-reconciled-to-complete-generated-source-tree",
            "anchorResolution": "unique-owner-member-offset-type-form-and-property-size",
            "fieldExtractorSha256": field_extractor_sha256,
            "nativeFieldRecordCount": len(records),
            "incompleteNativeFieldRecordCount": sum(row["kind"] == "incomplete" for row in records),
            "datatypeCandidateSourceUseCount": use_count,
            "matchedSourceUseCount": matched_count,
            "ambiguousSourceUseCount": ambiguous_count,
            "incompleteNativeFieldUseCount": incomplete_use_count,
        },
        "fieldUses": sorted(field_uses, key=lambda row: (row["identity"], row["sourceFile"], int(row["line"]))),
    }
    evidence["contentSha256"] = canonical_hash(evidence)
    report = {
        "target": target,
        "gameBuildId": build_id,
        "sourceTreeSha256": evidence["sourceProvenance"]["sourceTreeSha256"],
        "sourceFileCount": len(file_hashes),
        "nativeFieldRecordCount": len(records),
        "incompleteNativeFieldRecordCount": sum(row["kind"] == "incomplete" for row in records),
        "datatypeCandidateSourceUseCount": use_count,
        "matchedSourceUseCount": matched_count,
        "ambiguousSourceUseCount": ambiguous_count,
        "incompleteNativeFieldUseCount": incomplete_use_count,
        "emittedFieldAnchorCount": len(field_uses),
        "contentSha256": evidence["contentSha256"],
    }
    return evidence, report

