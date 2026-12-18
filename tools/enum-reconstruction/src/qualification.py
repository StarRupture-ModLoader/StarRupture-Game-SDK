"""Match every generated enumerator against complete native evidence."""
from __future__ import annotations

import collections
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from native_manifest import canonical_hash, validate_native_manifest, validate_use_site_evidence
from source import EnumDeclaration, TYPE_WIDTHS, mask_non_code, scan_sdk

PLAN_FORMAT = "starrupture.enum-reconstruction-plan"
PLAN_VERSION = 1


def native_numeric_value(raw: str, underlying: dict[str, Any]) -> int:
    """Interpret signed CodeView numeric leaves using proven unsigned width when needed."""
    value = int(raw)
    if underlying.get("signed") is False and value < 0:
        size = underlying.get("size")
        if size not in (1, 2, 4, 8): raise ValueError("unsupported unsigned enum storage width")
        return value & ((1 << (size * 8)) - 1)
    return value


def identifier_prefix_map(generated: list[tuple[str, int | None]], native: list[tuple[str, int]]) -> dict[str, str]:
    """Map generated identifiers to prefixes proven by three unique value pairs."""
    generated_by_value: dict[int, list[str]] = collections.defaultdict(list)
    native_by_value: dict[int, list[str]] = collections.defaultdict(list)
    for name, value in generated:
        if value is not None:
            generated_by_value[value].append(name)
    for name, value in native:
        native_by_value[value].append(name)
    pairs = []
    for value, names in generated_by_value.items():
        candidates = native_by_value.get(value, [])
        if len(names) == len(candidates) == 1 and names[0] != candidates[0]:
            generated_name, native_name = names[0], candidates[0]
            if len(native_name) > len(generated_name) and native_name.endswith(generated_name):
                pairs.append((generated_name, native_name[:-len(generated_name)]))
    prefix_counts = collections.Counter(prefix for _, prefix in pairs)
    return {name: prefix for name, prefix in pairs if prefix_counts[prefix] >= 3}


def identifier_prefix(generated: list[tuple[str, int | None]], native: list[tuple[str, int]]) -> str | None:
    """Return one stable prefix when a native/generated pair supports one."""
    prefixes = identifier_prefix_map(generated, native)
    return sorted(set(prefixes.values()))[0] if prefixes else None

def _record_signature(record: dict[str, Any]) -> tuple[Any, ...]:
    """Build the semantic signature used to collapse identical PDB type records."""
    underlying = record.get("underlying") or {}
    members = tuple((item["name"], native_numeric_value(item["value"], underlying)) for item in record["members"])
    return record["name"], underlying.get("size"), underlying.get("signed"), members


def _native_maps(manifest: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Index complete native definitions by short name, preserving conflicts."""
    result: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    incomplete_by_name: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    distinct: dict[tuple[Any, ...], dict[str, Any]] = {}
    for record in manifest["nativeEnums"]:
        if not record.get("complete"):
            incomplete_by_name[record["name"].split("::")[-1]].append(record)
            continue
        signature = _record_signature(record)
        if signature not in distinct:
            members = [(item["name"], native_numeric_value(item["value"], record["underlying"])) for item in record["members"]]
            distinct[signature] = {
                "name": record["name"], "members": members,
                "underlying": record["underlying"], "recordTypeIndices": [],
                "uniqueName": record.get("uniqueName", ""),
            }
        distinct[signature]["recordTypeIndices"].extend(record.get("recordTypeIndices", [record.get("recordTypeIndex", "")]))
    for record in distinct.values():
        record["incompleteRecords"] = incomplete_by_name[record["name"].split("::")[-1]]
        record["memberMap"] = collections.defaultdict(list)
        record["memberValueMap"] = collections.defaultdict(list)
        for name, value in record["members"]:
            record["memberMap"][name].append(value)
            record["memberValueMap"][value].append(name)
        result[record["name"].split("::")[-1]].append(record)
    return result


def _empty_enum_has_conflicting_incomplete_record(record: dict[str, Any]) -> bool:
    """Reject empty-definition matching when same-name incomplete evidence conflicts."""
    for incomplete in record.get("incompleteRecords", []):
        if incomplete.get("name") != record["name"]:
            continue
        complete_type = record.get("underlying") or {}
        incomplete_type = incomplete.get("underlying") or {}
        same_identity = bool(record.get("uniqueName") and
                             record.get("uniqueName") == incomplete.get("uniqueName"))
        same_storage = all(complete_type.get(key) == incomplete_type.get(key)
                           for key in ("type", "size", "signed"))
        incomplete_members = incomplete.get("members") or []
        counts_zero = (incomplete.get("memberCountDeclared") == 0 and
                       incomplete.get("memberCountExtracted") == 0)
        # A compatible forward declaration is expected and does not compete
        # with the complete definition. A non-forward incomplete record is
        # harmless only when its identity, storage, and empty membership all
        # corroborate that same complete definition; otherwise it may conflict.
        if not (same_identity and same_storage and not incomplete_members and counts_zero):
            return True
    return False


def _candidate_names(declaration: EnumDeclaration) -> set[str]:
    """List generated and established Unreal E-prefix type-name candidates."""
    names = {declaration.name, declaration.identity.split(".")[-1]}
    for name in tuple(names):
        if len(name) > 1 and name[0] == "E" and name[1].isupper(): names.add(name[1:])
    return names


def _match_native(declaration: EnumDeclaration, native_map: dict[str, list[dict[str, Any]]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Choose a unique complete record using identity, values and member evidence."""
    names = _candidate_names(declaration)
    candidates = []
    for name in names:
        candidates.extend(native_map.get(name, []))
    generated = [(member.name, member.value) for member in declaration.members]
    generated_set = set(generated)
    generated_values = {value for _, value in generated if value is not None}
    unique = {tuple((record["name"], record["underlying"].get("size"), record["underlying"].get("signed"), tuple(record["members"]))): record for record in candidates}
    # Empty native enums have no value/member overlap to score. A complete,
    # unique exact-name PDB record with matching storage still proves their
    # native membership (empty), so reflected entries can be qualified.
    exact_name_records = [record for record in unique.values() if record["name"] == declaration.name]
    if len(exact_name_records) == 1:
        record = exact_name_records[0]
        width, signed = TYPE_WIDTHS.get(declaration.underlying, (None, None))
        underlying = record["underlying"]
        if (not record["members"] and record.get("uniqueName")
                and width is not None and width // 8 == underlying.get("size")
                and signed == underlying.get("signed")
                and not _empty_enum_has_conflicting_incomplete_record(record)):
            return record, [{"record": record, "score": (True, True, 0, 0, 0, True),
                             "exactPairs": 0, "valueOverlap": 0, "prefix": None,
                             "emptyExactIdentity": True}], []
    scored = []
    diagnostics = []
    for record in unique.values():
        exact_pairs = len(generated_set.intersection(record["members"]))
        native_names = {name for name, _ in record["members"]}
        generated_names = {name for name, _ in generated}
        member_name_agreements = sorted(generated_names.intersection(native_names))
        exact_name_value_pairs = sorted({(name, value) for name, value in generated_set.intersection(record["members"])})
        value_overlap = len(generated_values.intersection(record["memberValueMap"]))
        smaller = min(len(generated_values), len(record["memberValueMap"]))
        ratio = value_overlap / smaller if smaller else 0
        leaf_name = record["name"].split("::")[-1]
        type_hit = leaf_name in names
        full_hit = record["name"] in names
        transform = identifier_prefix(generated, record["members"])
        width, signed = TYPE_WIDTHS.get(declaration.underlying, (None, None))
        native_underlying = record["underlying"]
        abi_hit = width is not None and width // 8 == native_underlying.get("size") and signed == native_underlying.get("signed")
        # Type identity and common values are insufficient: 0 and 1 are
        # ubiquitous. Require an exact member name/value pair or a prefix
        # proven by three unique value/name pairs before this record qualifies.
        name_evidence = exact_pairs > 0 or transform is not None
        qualified = name_evidence and (
            (full_hit and value_overlap >= min(2, smaller) and ratio >= 0.5)
            or (exact_pairs >= min(2, smaller) and exact_pairs / smaller >= 0.5 if smaller else False)
            or (type_hit and transform and value_overlap >= min(3, smaller) and ratio >= 0.5)
        )
        candidate = {"record": record, "score": (full_hit, type_hit, exact_pairs, value_overlap, ratio, abi_hit),
                     "exactPairs": exact_pairs, "valueOverlap": value_overlap, "prefix": transform,
                     "memberNameAgreements": member_name_agreements,
                     "exactNameValuePairs": exact_name_value_pairs,
                     "qualified": qualified}
        if qualified:
            scored.append(candidate)
        if exact_pairs == 0:
            if qualified and transform:
                candidate["diagnosticStatus"] = "accepted-prefix-relationship"
            elif member_name_agreements:
                candidate["diagnosticStatus"] = "rejected-name-only-agreement"
            else:
                candidate["diagnosticStatus"] = "rejected-no-agreeing-member-names"
            diagnostics.append(candidate)
    conflicting_names: dict[str, set[tuple[Any, ...]]] = collections.defaultdict(set)
    for candidate in scored:
        candidate_record = candidate["record"]
        conflicting_names[candidate_record["name"]].add(
            (candidate_record["underlying"].get("size"), candidate_record["underlying"].get("signed"), tuple(candidate_record["members"]))
        )
    qualified_candidates = [item for item in scored if item["qualified"]]
    if any(len(signatures) > 1 for signatures in conflicting_names.values()):
        return None, qualified_candidates, diagnostics
    qualified_candidates.sort(key=lambda item: item["score"], reverse=True)
    if not qualified_candidates: return None, [], diagnostics
    best = qualified_candidates[0]
    tied = [item for item in qualified_candidates if item["score"] == best["score"]]
    if len(tied) != 1: return None, qualified_candidates, diagnostics
    return best["record"], qualified_candidates, diagnostics


def _type_bounds(type_name: str) -> tuple[int, int] | None:
    """Return exact C++ integer bounds, or none when signedness is platform-defined."""
    shape = TYPE_WIDTHS.get(type_name)
    if not shape: return None
    width, signed = shape
    return (-(1 << (width - 1)), (1 << (width - 1)) - 1) if signed else (0, (1 << width) - 1)


def _native_type_name(underlying: dict[str, Any]) -> str:
    """Return the SDK's canonical spelling for a PDB-qualified primitive type."""
    from source import normalize_type
    name = normalize_type(underlying.get("type"))
    shape = TYPE_WIDTHS.get(name)
    if not shape or shape != ((underlying.get("size", 0) * 8), underlying.get("signed")):
        raise ValueError(f"unsupported or inconsistent native enum type: {underlying!r}")
    return name


def _declaration_id(declaration: EnumDeclaration) -> str:
    """Create a path and identity key that is independent of line-number shifts."""
    raw = "\0".join((declaration.path, declaration.identity, declaration.name)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _member_rows(declaration: EnumDeclaration, native: dict[str, Any] | None, scored: list[dict[str, Any]],
                 correction_type: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify each generated member and return safe actions and deferred evidence."""
    rows = []
    actions = []
    deferred = []
    if native is None:
        for member in declaration.members:
            rows.append({"generatedName": member.name, "generatedValue": str(member.value) if member.value is not None else None,
                         "classification": "unresolved", "evidence": "no unique complete native enum match"})
        return rows, actions, deferred
    native_members = native["members"]
    native_map: dict[str, list[int]] = native["memberMap"]
    native_values: dict[int, list[str]] = native["memberValueMap"]
    generated_pairs = [(member.name, member.value) for member in declaration.members]
    prefix_by_member = identifier_prefix_map(generated_pairs, native_members)
    proven_prefixes = set(prefix_by_member.values())
    native_root_prefix = native_members[0][0] if native_members else ""
    for native_name, _ in native_members[1:]:
        while native_root_prefix and not native_name.startswith(native_root_prefix):
            native_root_prefix = native_root_prefix[:-1]
    if native_root_prefix.endswith("_"):
        proven_prefixes.add(native_root_prefix)
    else:
        native_root_prefix = None
    common_prefix = None
    if native_members and declaration.members:
        common = native_members[0][0]
        for native_name, _ in native_members[1:]:
            while common and not native_name.startswith(common):
                common = common[:-1]
        if common.endswith("_"):
            already_prefixed = sum(member.name.startswith(common) for member in declaration.members)
            if already_prefixed >= 3 and already_prefixed * 2 >= len(declaration.members):
                common_prefix = common
    generated_names = {member.name for member in declaration.members}
    generated_to_native: dict[str, str] = {}
    native_order = {name: index for index, (name, _) in enumerate(native_members)}
    bounds = _type_bounds(correction_type or declaration.underlying)
    decl_id = _declaration_id(declaration)
    recognized_native_names = set()
    for member in declaration.members:
        prefix = prefix_by_member.get(member.name)
        if not prefix:
            matching_prefixes = [candidate for candidate in proven_prefixes
                                 if candidate + member.name in native_map]
            if len(matching_prefixes) == 1:
                prefix = matching_prefixes[0]
            elif common_prefix:
                prefix = common_prefix
        value = member.value
        native_name = None
        native_value = None
        classification = "unresolved"
        reason = "membership correspondence is ambiguous or generated value is not a literal"
        if value is None:
            pass
        elif (member.name, value) in native_members:
            native_name, native_value = member.name, value
            generated_to_native[member.name] = native_name
            recognized_native_names.add(native_name)
            classification = "genuine-correct"
            reason = "exact native name and value"
        elif member.name in native_map and len(native_map[member.name]) == 1:
            native_name = member.name
            native_value = native_map[native_name][0]
            generated_to_native[member.name] = native_name
            recognized_native_names.add(native_name)
            classification = "genuine-numeric-mismatch"
            reason = "exact native name exists with a different value"
        else:
            same = native_values.get(value, [])
            transformed_name = prefix + member.name if prefix else ""
            if len(same) == 1 and transformed_name and same[0] == transformed_name:
                native_name, native_value = same[0], value
                generated_to_native[member.name] = native_name
                recognized_native_names.add(native_name)
                classification = "genuine-identifier-mismatch"
                reason = f"stable native prefix {prefix!r} maps this unique value"
            elif len(same) == 1:
                native_name, native_value = same[0], value
                recognized_native_names.add(native_name)
                classification = "unresolved"
                reason = "unique native value is present under a different name without a proven identifier transform"
            elif len(same) > 1:
                classification = "unresolved"
                reason = "generated value aliases multiple native enumerators"
            elif transformed_name and transformed_name in native_map and len(native_map[transformed_name]) == 1:
                native_name = transformed_name
                native_value = native_map[native_name][0]
                generated_to_native[member.name] = native_name
                recognized_native_names.add(native_name)
                classification = "genuine-identifier-mismatch"
                reason = f"stable native prefix {prefix!r} maps this member name"
            elif not same:
                classification = "generated-only"
                reason = "complete native enum has neither this name nor this numeric value"
        if native_name:
            recognized_native_names.add(native_name)
            representable = bounds is not None and bounds[0] <= native_value <= bounds[1]
            if classification == "genuine-numeric-mismatch" or (classification == "genuine-identifier-mismatch" and value != native_value):
                if representable:
                    actions.append({"kind": "correct-member", "declarationId": decl_id,
                                    "generatedName": member.name, "generatedValue": str(value),
                                    "nativeName": native_name, "nativeValue": str(native_value),
                                    "correctName": classification == "genuine-identifier-mismatch"})
                else:
                    if classification == "genuine-identifier-mismatch" and native_name not in generated_names:
                        actions.append({"kind": "correct-member", "declarationId": decl_id,
                                        "generatedName": member.name, "generatedValue": str(value),
                                        "nativeName": native_name, "nativeValue": str(native_value),
                                        "correctName": True, "correctValue": False})
                    deferred.append({"kind": "numeric-correction", "declarationId": decl_id,
                                     "generatedName": member.name, "nativeName": native_name,
                                     "nativeValue": str(native_value), "reason": "native value is not representable by the retained generated underlying datatype"})
                    classification = "deferred-genuine-correction"
            elif classification == "genuine-identifier-mismatch":
                if native_name in generated_names and native_name != member.name:
                    deferred.append({"kind": "identifier-correction", "declarationId": decl_id,
                                     "generatedName": member.name, "nativeName": native_name,
                                     "reason": "correct native identifier collides with another generated member"})
                else:
                    actions.append({"kind": "correct-member", "declarationId": decl_id,
                                    "generatedName": member.name, "generatedValue": str(value),
                                    "nativeName": native_name, "nativeValue": str(native_value),
                                    "correctName": True})
        elif classification == "generated-only":
            actions.append({"kind": "remove-member", "declarationId": decl_id,
                            "generatedName": member.name, "generatedValue": str(value)})
        rows.append({"generatedName": member.name, "generatedValue": str(value) if value is not None else None,
                     "nativeName": native_name, "nativeValue": str(native_value) if native_value is not None else None,
                     "classification": classification, "evidence": reason})
    for native_name, native_value in native_members:
        if native_name in recognized_native_names or native_name in native_map and native_name in generated_names:
            continue
        if prefix and native_name in {prefix + name for name in generated_names}:
            continue
        same_value = native_values.get(native_value, [])
        if same_value and (len(same_value) != 1 or same_value[0] != native_name):
            continue
        if native_name in generated_names:
            continue
        if bounds is None or not bounds[0] <= native_value <= bounds[1]:
            deferred.append({"kind": "restore-member", "declarationId": decl_id, "nativeName": native_name,
                             "nativeValue": str(native_value), "reason": "native member value is not representable by the retained generated underlying datatype"})
            continue
        if any(member.name == native_name for member in declaration.members):
            deferred.append({"kind": "restore-member", "declarationId": decl_id, "nativeName": native_name,
                             "nativeValue": str(native_value), "reason": "identifier collision in generated enum"})
            continue
        later = [(native_order[name], generated_name) for generated_name, name in generated_to_native.items()
                 if name in native_order and native_order[name] > native_order[native_name]]
        insert_before = min(later)[1] if later else None
        actions.append({"kind": "restore-member", "declarationId": decl_id,
                        "nativeName": native_name, "nativeValue": str(native_value),
                        "nativeOrder": native_order[native_name], "insertBeforeGeneratedName": insert_before})
    return rows, actions, deferred


def _enum_record(declaration: EnumDeclaration, native: dict[str, Any] | None, scored: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Serialize complete expected declaration details and match provenance."""
    native_members = native["members"] if native else []
    return {
        "declarationId": _declaration_id(declaration), "file": declaration.path,
        "identity": declaration.identity, "name": declaration.name,
        "underlying": declaration.underlying, "scope": declaration.scope,
        "sourceSha256": declaration.file_sha256,
        "generatedMembers": [{"name": member.name, "value": str(member.value) if member.value is not None else None} for member in declaration.members],
        "nativeRecord": ({"name": native["name"], "recordTypeIndices": sorted(native["recordTypeIndices"]),
                          "underlying": native["underlying"],
                          "members": [{"name": name, "value": str(value)} for name, value in native_members],
                          "prefixTransform": identifier_prefix([(member.name, member.value) for member in declaration.members], native_members)} if native else None),
        "matchStatus": "matched-complete-unique" if native else ("ambiguous" if scored else "unmatched"),
        "candidateEvidence": [{"name": item["record"]["name"], "recordTypeIndices": sorted(item["record"]["recordTypeIndices"]),
                               "score": list(item["score"]), "exactPairs": item["exactPairs"],
                               "agreeingMemberNames": item.get("memberNameAgreements", []),
                               "exactNameValuePairs": [{"name": name, "value": str(value)}
                                                        for name, value in item.get("exactNameValuePairs", [])],
                               "valueOverlap": item["valueOverlap"]} for item in scored[:8]],
        "members": rows,
    }


def _datatype_use_scan(root: Path, parsed_files: list[tuple[Path, str, str, list[EnumDeclaration]]],
                       declarations: list[EnumDeclaration], candidates: set[str]) -> dict[str, dict[str, Any]]:
    """Find every source token use beyond a definition or an editable forward declaration."""
    names = sorted(candidates, key=len, reverse=True)
    if not names:
        return {}
    token_pattern = re.compile(r"\b(?:" + "|".join(re.escape(name) for name in names) + r")\b")
    forward_pattern = re.compile(
        r"\benum\s+(?:(?:class|struct)\s+)?(?P<name>(?:" + "|".join(re.escape(name) for name in names) +
        r"))\s*:\s*(?P<base>[A-Za-z_]\w*(?:::\w+)*)\s*;"
    )
    names_per_declaration = collections.Counter(declaration.name for declaration in declarations)
    result = {name: {"uses": [], "forwardDeclarations": [], "ambiguousName": names_per_declaration[name] != 1}
              for name in names}
    scope_map = {}
    owner_name_counts = collections.Counter()
    for path, text, _, _ in parsed_files:
        code = mask_non_code(text)
        scopes = _class_scope_intervals(code)
        scope_map[path] = (code, scopes)
        owner_name_counts.update(scope["name"] for scope in scopes)
    for path, text, _, enums in parsed_files:
        relative_path = path.relative_to(root).as_posix()
        code, scopes = scope_map[path]
        code_lines = code.splitlines()
        raw_lines = text.splitlines()
        forward_spans: dict[str, list[tuple[int, int, int, int, str]]] = collections.defaultdict(list)
        for match in forward_pattern.finditer(code):
            name = match.group("name")
            forward_spans[name].append((match.start(), match.end(), match.start("base"), match.end("base"), match.group("base")))
            result[name]["forwardDeclarations"].append({
                "relativePath": relative_path, "start": match.start("base"), "end": match.end("base"),
                "old": match.group("base"),
            })
        definition_name_spans = {declaration.name_span for declaration in enums}
        for match in token_pattern.finditer(code):
            name = match.group()
            span = (match.start(), match.end())
            if span in definition_name_spans:
                continue
            if any(start <= match.start() < end for start, end, _, _, _ in forward_spans.get(name, [])):
                continue
            line = code.count("\n", 0, match.start()) + 1
            source_text = raw_lines[line - 1] if line <= len(raw_lines) else ""
            code_text = code_lines[line - 1].strip() if line <= len(code_lines) else ""
            owners = [scope for scope in scopes if scope["open"] < match.start() < scope["close"]]
            owner_type = min(owners, key=lambda scope: scope["close"] - scope["open"])["name"] if owners else None
            result[name]["uses"].append({"relativePath": relative_path, "line": line,
                                         "sourceText": source_text, "codeText": code_text,
                                         "sourceOffset": text.rfind("\n", 0, match.start()) + 1,
                                         "ownerType": owner_type,
                                         "ownerTypeAmbiguous": owner_type is not None and owner_name_counts[owner_type] != 1})
    return result


def _class_scope_intervals(code: str) -> list[dict[str, Any]]:
    """Return class and struct body intervals for direct field owner checks."""
    brace_stack = []
    brace_pairs = {}
    for index, character in enumerate(code):
        if character == "{":
            brace_stack.append(index)
        elif character == "}" and brace_stack:
            opening = brace_stack.pop()
            brace_pairs[opening] = index
    scopes = []
    # Match the declaration and opening brace as one form. Searching forward
    # from `class T* field;` can otherwise mistake a later class body for T.
    declaration_pattern = re.compile(
        r"\b(?:class|struct)\s+(?:alignas\s*\([^()]*\)\s+)?([A-Za-z_]\w*)\b[^{};()<>]*\{"
    )
    for match in declaration_pattern.finditer(code):
        if re.search(r"\benum\s+$", code[max(0, match.start() - 16):match.start()]):
            continue
        opening = match.end() - 1
        if opening not in brace_pairs:
            continue
        scopes.append({"name": match.group(1), "open": opening, "close": brace_pairs[opening]})
    return scopes


def _template_arguments(type_form: str, template: str) -> list[str] | None:
    """Split one exact PDB template spelling into its top-level arguments."""
    prefix = template + "<"
    if not type_form.startswith(prefix): return None
    depth = 1
    arguments = []
    start = len(prefix)
    for index in range(start, len(type_form)):
        character = type_form[index]
        if character == "<": depth += 1
        elif character == ">":
            depth -= 1
            if depth == 0:
                if type_form[index + 1:].strip(): return None
                arguments.append(type_form[start:index].strip())
                return arguments if all(arguments) else None
        elif character == "," and depth == 1:
            arguments.append(type_form[start:index].strip())
            start = index + 1
    return None


def _qualified_storage_field_uses(declaration: EnumDeclaration, uses: list[dict[str, Any]],
                                  evidence: dict[str, Any] | None, target: str,
                                  native_size: int, native_enum_name: str
                                  ) -> tuple[bool, list[dict[str, Any]], dict[str, int]]:
    """Accept exact scalar and TArray enum storage anchors, one-to-one."""
    counts = {"directField": 0, "byteField": 0, "directContainer": 0, "byteContainer": 0}
    if not uses:
        return (not any(record.get("target") == target and record.get("identity") == declaration.identity
                        for record in (evidence or {}).get("fieldUses", [])), [], counts)
    if not evidence:
        return False, [], counts
    rows = [record for record in evidence.get("fieldUses", [])
            if record.get("target") == target and record.get("identity") == declaration.identity]
    if len(rows) != len(uses):
        return False, [], counts
    by_location: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = collections.defaultdict(list)
    for index, row in enumerate(rows):
        by_location[(row["sourceFile"], str(row["line"]))].append((index, row))
    consumed = set()
    byte_edits = []
    for use in uses:
        key = (use["relativePath"], str(use["line"]))
        matches = by_location.get(key, [])
        if len(matches) != 1:
            return False, [], {"directField": 0, "byteField": 0, "directContainer": 0, "byteContainer": 0}
        row_index, row = matches[0]
        if row_index in consumed:
            return False, [], {"directField": 0, "byteField": 0, "directContainer": 0, "byteContainer": 0}
        consumed.add(row_index)
        sizes = {value for value in row["pdbMatchedTypeSizesBytes"].split("|") if value}
        property_size = row["propertyAnnotationSizeBytes"]
        matched_forms = {value.strip() for value in row["pdbMatchedTypeForms"].split("|") if value.strip()}
        source_expression = " ".join(row["sourceTypeOrExpression"].split())
        enum_names = {declaration.name, native_enum_name}
        scalar_source = re.fullmatch(rf"{re.escape(declaration.name)}\s+([A-Za-z_]\w*)\s*;", source_expression)
        scalar_code = re.fullmatch(rf"{re.escape(declaration.name)}\s+([A-Za-z_]\w*)\s*;", use["codeText"])
        direct_storage = (row["containerKind"] in ("", "none") and row.get("arrayDimension", "") == ""
                          and row["typeForm"] == "direct" and matched_forms in ({declaration.name}, {native_enum_name})
                          and sizes == {str(native_size)} and property_size == str(native_size)
                          and row["pdbStorageSizeAgreement"] == "yes" and scalar_source and scalar_code)
        byte_scalar_form = next((form for form in matched_forms
                                 if (args := _template_arguments(form, "TEnumAsByte")) is not None
                                 and len(args) == 1 and re.fullmatch(r"enum\s+[A-Za-z_]\w*", args[0])
                                 and args[0].removeprefix("enum ") in enum_names), None)
        byte_storage = (row["containerKind"] in ("", "none") and row.get("arrayDimension", "") == ""
                        and row["typeForm"] == "direct" and matched_forms == {byte_scalar_form}
                        and sizes == {"1"} and property_size == "1"
                        and row["pdbStorageSizeAgreement"] == "yes" and scalar_source and scalar_code)
        container_source = re.fullmatch(rf"TArray\s*<\s*{re.escape(declaration.name)}\s*>\s*([A-Za-z_]\w*)\s*;", source_expression)
        container_code = re.fullmatch(rf"TArray\s*<\s*{re.escape(declaration.name)}\s*>\s*([A-Za-z_]\w*)\s*;", use["codeText"])
        array_form = next(iter(matched_forms)) if len(matched_forms) == 1 else ""
        array_arguments = _template_arguments(array_form, "TArray")
        qualified_allocator = (array_arguments is not None and len(array_arguments) == 2
                               and re.fullmatch(r"TSizedDefaultAllocator\s*<\s*32\s*>", array_arguments[1]))
        direct_array = (qualified_allocator
                        and re.fullmatch(r"enum\s+[A-Za-z_]\w*", array_arguments[0])
                        and array_arguments[0].removeprefix("enum ") in enum_names)
        byte_array = False
        if qualified_allocator:
            element_arguments = _template_arguments(array_arguments[0], "TEnumAsByte")
            byte_array = (element_arguments is not None and len(element_arguments) == 1
                          and re.fullmatch(r"enum\s+[A-Za-z_]\w*", element_arguments[0])
                          and element_arguments[0].removeprefix("enum ") in enum_names)
        array_storage = (row["containerKind"] == "TArray" and row.get("arrayDimension", "") == ""
                         and row["typeForm"] == "direct" and len(matched_forms) == 1
                         and (direct_array or byte_array) and sizes == {"16"}
                         and property_size == "16"
                         and row["pdbStorageSizeAgreement"] == "container_outer_size_only"
                         and row["useSiteKind"] == "aggregate_storage_field"
                         and container_source and container_code)
        supported_storage_kind = (row["useSiteKind"] in {"aggregate_storage_field", "parameter_storage_field"}
                                  if direct_storage else row["useSiteKind"] == "aggregate_storage_field")
        if (row["pdbAnchorMatch"] != "exact" or not supported_storage_kind
                or not (direct_storage or byte_storage or array_storage)
                or (direct_storage or byte_storage) and (scalar_source.group(1) != scalar_code.group(1)
                                                          or scalar_source.group(1) != row["memberName"])
                or array_storage and (container_source.group(1) != container_code.group(1)
                                      or container_source.group(1) != row["memberName"])
                or use["ownerType"] != row["containingType"]
                or use["ownerTypeAmbiguous"]
                or not (direct_storage or byte_storage or array_storage)):
            return False, [], {"directField": 0, "byteField": 0, "directContainer": 0, "byteContainer": 0}
        if byte_storage:
            indent = re.match(r"\s*", use["sourceText"]).group(0)
            start = use["sourceOffset"] + len(indent) + use["codeText"].index(declaration.name)
            byte_edits.append({"kind": "byte-backed-field", "datatypeGroupId": _declaration_id(declaration),
                               "relativePath": use["relativePath"], "start": start,
                               "end": start + len(declaration.name), "old": declaration.name,
                               "new": f"T1ByteEnum<{declaration.name}>",
                               "ownerType": row["containingType"], "memberName": row["memberName"],
                               "storageOffsetHex": row["storageOffsetHex"], "nativeTypeForm": byte_scalar_form})
            counts["byteField"] += 1
        elif direct_storage:
            counts["directField"] += 1
        elif byte_array:
            indent = re.match(r"\s*", use["sourceText"]).group(0)
            start = use["sourceOffset"] + len(indent) + use["codeText"].index(declaration.name)
            byte_edits.append({"kind": "byte-backed-tarray-element", "datatypeGroupId": _declaration_id(declaration),
                               "relativePath": use["relativePath"], "start": start,
                               "end": start + len(declaration.name), "old": declaration.name,
                               "new": f"T1ByteEnum<{declaration.name}>",
                               "ownerType": row["containingType"], "memberName": row["memberName"],
                               "storageOffsetHex": row["storageOffsetHex"], "nativeTypeForm": array_form})
            counts["byteContainer"] += 1
        else:
            counts["directContainer"] += 1
    if len(consumed) != len(rows):
        return False, [], {"directField": 0, "byteField": 0, "directContainer": 0, "byteContainer": 0}
    return True, byte_edits, counts


def _tree_fingerprint(file_hashes: dict[str, str]) -> str:
    """Hash path/hash pairs in stable sorted order."""
    content = "".join(f"{path}\0{file_hashes[path]}\n" for path in sorted(file_hashes)).encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def _typed_reference_edits(root: Path, files: list[tuple[Path, str, str, list[EnumDeclaration]]], actions: list[dict[str, Any]], declarations: list[dict[str, Any]], deferred: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Scan source once for exact qualified uses of affected enum members."""
    affected = [action for action in actions if action.get("kind") in {"correct-member", "remove-member"}]
    declarations_by_id = {row["declarationId"]: row for row in declarations}
    names = collections.defaultdict(set)
    for row in declarations:
        names[row["name"]].add(row["declarationId"])
    lookup = {}
    for action in affected:
        row = declarations_by_id[action["declarationId"]]
        if len(names[row["name"]]) != 1:
            action["deferred"] = True
            deferred.append({"kind": "identifier-reference", "declarationId": row["declarationId"],
                "generatedName": action["generatedName"], "nativeName": action.get("nativeName"),
                "reason": "generated enum short name is not unique for source reference analysis"})
            continue
        key = (row["name"], action["generatedName"])
        lookup.setdefault(key, []).append((action, row))
    if not lookup:
        return []
    expression = re.compile(r"\b([A-Za-z_]\w*)\s*::\s*([A-Za-z_]\w*)\b")
    token_expression = re.compile(r"\b[A-Za-z_]\w*\b")
    unqualified = collections.defaultdict(list)
    spans = collections.defaultdict(dict)
    for action, row in ((action, declarations_by_id[action["declarationId"]]) for action in affected):
        if row.get("scope") == "unscoped":
            unqualified[action["generatedName"]].append((action, row))
    for path, _, _, enums in files:
        relative = path.relative_to(root).as_posix()
        for declaration in enums:
            spans[relative][_declaration_id(declaration)] = (declaration.start, declaration.body_close + 1)
    edits = []
    references = collections.defaultdict(list)
    unqualified_references = collections.defaultdict(list)
    for path, text, _, _ in files:
        code = mask_non_code(text)
        relative = path.relative_to(root).as_posix()
        for match in expression.finditer(code):
            key = (match.group(1), match.group(2))
            for action, row in lookup.get(key, []):
                if action["kind"] == "remove-member":
                    references[id(action)].append(relative)
                elif action.get("correctName"):
                    start = match.end(2) - len(action["generatedName"])
                    edits.append({"relativePath": relative, "start": start, "end": match.end(2),
                        "old": action["generatedName"], "new": action["nativeName"],
                        "declarationId": row["declarationId"]})
        for match in token_expression.finditer(code):
            for action, row in unqualified.get(match.group(0), []):
                span = spans.get(relative, {}).get(row["declarationId"])
                if span and span[0] <= match.start() < span[1]:
                    continue
                if re.search(r"::\s*$", code[max(0, match.start() - 8):match.start()]):
                    continue
                unqualified_references[id(action)].append(relative)
    for action in affected:
        if action["kind"] == "correct-member" and action.get("correctName"):
            paths = unqualified_references.get(id(action), [])
            if paths:
                action["deferred"] = True
                deferred.append({"kind": "unqualified-identifier-reference", "declarationId": action["declarationId"],
                    "generatedName": action["generatedName"], "nativeName": action.get("nativeName"),
                    "references": sorted(paths),
                    "reason": "unscoped identifier use cannot be attributed safely"})
        if action["kind"] != "remove-member":
            continue
        paths = references.get(id(action), [])
        if paths:
            action["deferred"] = True
            deferred.append({"kind": "generated-only-member-reference", "declarationId": action["declarationId"],
                "generatedName": action["generatedName"], "references": sorted(paths),
                "reason": "generated code references a proven non-native member; use-site correction needs separate evidence"})
        paths = unqualified_references.get(id(action), [])
        if paths:
            action["deferred"] = True
            deferred.append({"kind": "unqualified-enum-member-reference", "declarationId": action["declarationId"],
                "generatedName": action["generatedName"], "nativeName": action.get("nativeName"),
                "references": sorted(paths),
                "reason": "unscoped enumerator has unqualified source uses; token intent cannot be proven safely"})
    return edits

def qualify_sdk(root: Path, target: str, build_id: str, manifest: dict[str, Any],
                use_site_evidence: dict[str, Any] | None = None,
                plain_char_mode: str = "unknown") -> dict[str, Any]:
    """Inventory and qualify every enum in a complete generated SDK source tree."""
    if plain_char_mode not in {"unknown", "signed", "unsigned"}:
        raise ValueError("plain_char_mode must be unknown, signed, or unsigned")
    validate_native_manifest(manifest, target, build_id)
    parsed_files = scan_sdk(root)
    file_hashes = {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                   for path, _, _, _ in parsed_files}
    source_tree_sha256 = _tree_fingerprint(file_hashes)
    if use_site_evidence is not None:
        validate_use_site_evidence(use_site_evidence, manifest, target, build_id,
                                   source_tree_sha256, len(file_hashes))
    native_map = _native_maps(manifest)
    all_declarations = [declaration for _, _, _, enums in parsed_files for declaration in enums]
    matched = []
    datatype_candidates = set()
    for path, text, encoding, enums in parsed_files:
        for declaration in enums:
            native, scored, match_diagnostics = _match_native(declaration, native_map)
            matched.append((path, text, encoding, declaration, native, scored, match_diagnostics))
            if native:
                width, signed = TYPE_WIDTHS.get(declaration.underlying, (None, None))
                native_underlying = native["underlying"]
                if width is None or width // 8 != native_underlying.get("size") or signed != native_underlying.get("signed"):
                    datatype_candidates.add(declaration.name)
    use_scan = _datatype_use_scan(root, parsed_files, all_declarations, datatype_candidates)
    declarations = []
    actions = []
    deferred = []
    datatype_groups = []
    forward_declaration_edits = []
    field_storage_edits = []
    for path, text, encoding, declaration, native, scored, match_diagnostics in matched:
        relative = path.relative_to(root).as_posix()
        decl_id = _declaration_id(declaration)
        correction_type = None
        group = None
        if native:
            generated_width, generated_signed = TYPE_WIDTHS.get(declaration.underlying, (None, None))
            native_underlying = native["underlying"]
            mismatch = (generated_width is None or generated_width // 8 != native_underlying.get("size")
                        or generated_signed != native_underlying.get("signed"))
            if mismatch:
                use_record = use_scan.get(declaration.name, {"uses": [], "forwardDeclarations": [], "ambiguousName": True})
                native_type = _native_type_name(native_underlying)
                blockers = []
                if use_record["ambiguousName"]:
                    blockers.append("generated enum short name is not unique")
                if native_type == "char" and plain_char_mode != "signed":
                    blockers.append("native plain char requires an explicit signed-char target contract")
                has_exact_supported_uses, byte_edits, use_counts = _qualified_storage_field_uses(
                    declaration, use_record["uses"], use_site_evidence, target, native_underlying["size"],
                    native["name"].split("::")[-1])
                if use_record["uses"] and not has_exact_supported_uses:
                    blockers.append("generated declarations, expressions, helper uses, or callable/property types remain outside supported forward declarations")
                if not use_record["uses"] and use_site_evidence is not None and not has_exact_supported_uses:
                    blockers.append("use-site evidence contains field anchors absent from this source snapshot")
                candidate_rows, candidate_actions, candidate_deferred = _member_rows(
                    declaration, native, scored, correction_type=native_type)
                if any(member["classification"] == "unresolved" for member in candidate_rows):
                    blockers.append("one or more enumerators have unresolved native membership")
                if candidate_deferred:
                    blockers.append("one or more native member corrections remain unresolved or collide")
                group_status = "applied" if not blockers else "deferred"
                group = {
                    "groupId": decl_id,
                    "declarationId": decl_id,
                    "identity": declaration.identity,
                    "generatedName": declaration.name,
                    "generatedUnderlying": declaration.underlying,
                    "nativeUnderlying": native_type,
                    "status": group_status,
                    "useDisposition": ("unused-in-generated-source" if not use_record["uses"] else
                                       "pdb-qualified-container-and-field-uses" if has_exact_supported_uses and (use_counts["directContainer"] or use_counts["byteContainer"]) else
                                       "pdb-qualified-byte-backed-fields" if has_exact_supported_uses and byte_edits else
                                       "pdb-qualified-direct-fields" if has_exact_supported_uses else "unresolved-source-uses"),
                    "sourceUses": use_record["uses"],
                    "qualifiedFieldUseCount": len(use_record["uses"]) if has_exact_supported_uses else 0,
                    "qualifiedDirectFieldUseCount": use_counts["directField"] if has_exact_supported_uses else 0,
                    "qualifiedByteBackedFieldUseCount": use_counts["byteField"] if has_exact_supported_uses else 0,
                    "qualifiedDirectContainerUseCount": use_counts["directContainer"] if has_exact_supported_uses else 0,
                    "qualifiedByteBackedContainerUseCount": use_counts["byteContainer"] if has_exact_supported_uses else 0,
                    "forwardDeclarationCount": len(use_record["forwardDeclarations"]),
                    "blockers": blockers,
                }
                datatype_groups.append(group)
                if group_status == "applied":
                    correction_type = native_type
                    member_rows, enum_actions, enum_deferred = candidate_rows, candidate_actions, candidate_deferred
                    for action in enum_actions:
                        action["datatypeGroupId"] = decl_id
                    actions.append({"kind": "correct-underlying", "declarationId": decl_id,
                                    "generatedType": declaration.underlying, "nativeType": native_type,
                                    "datatypeGroupId": decl_id})
                    forward_declaration_edits.extend({**edit, "datatypeGroupId": decl_id, "new": native_type}
                                                     for edit in use_record["forwardDeclarations"])
                    field_storage_edits.extend(byte_edits)
                else:
                    member_rows, enum_actions, enum_deferred = _member_rows(declaration, native, scored)
                    deferred.append({"kind": "underlying-datatype", "declarationId": decl_id,
                                     "generatedType": declaration.underlying, "nativeType": native_underlying,
                                     "datatypeGroupId": decl_id, "reason": "; ".join(blockers)})
            else:
                member_rows, enum_actions, enum_deferred = _member_rows(declaration, native, scored)
        else:
            member_rows, enum_actions, enum_deferred = _member_rows(declaration, native, scored)
        row = _enum_record(declaration, native, scored, member_rows)
        declarations.append(row)
        actions.extend(enum_actions)
        deferred.extend(enum_deferred)
    ref_edits = _typed_reference_edits(root, parsed_files, actions, declarations, deferred)
    for group in datatype_groups:
        if group["status"] != "applied":
            continue
        blocked_actions = [action for action in actions
                           if action.get("datatypeGroupId") == group["groupId"] and action.get("deferred")]
        if blocked_actions:
            group["status"] = "deferred"
            group["blockers"].append("a member source reference could not be updated safely")
            for action in actions:
                if action.get("datatypeGroupId") == group["groupId"]:
                    action["deferred"] = True
            deferred.append({"kind": "underlying-datatype", "declarationId": group["declarationId"],
                             "generatedType": group["generatedUnderlying"],
                             "nativeType": group["nativeUnderlying"], "datatypeGroupId": group["groupId"],
                             "reason": group["blockers"][-1]})
    applied_group_ids = {group["groupId"] for group in datatype_groups if group["status"] == "applied"}
    field_storage_edits = [edit for edit in field_storage_edits
                           if edit.get("datatypeGroupId") in applied_group_ids]
    plan = {
        "format": PLAN_FORMAT, "schemaVersion": PLAN_VERSION, "target": target,
        "gameBuildId": build_id, "nativeEvidenceSha256": manifest["contentSha256"],
        "targetConfiguration": {"plainCharMode": plain_char_mode,
                                "plainCharSignedContract": plain_char_mode == "signed"},
        "sdkRootLabel": target, "sourceFileCount": len(file_hashes),
        "sourceTreeSha256": source_tree_sha256, "sourceFileHashes": file_hashes,
        "declarations": declarations, "actions": actions,
        "matchDiagnostics": [
            {"declarationId": _declaration_id(declaration), "identity": declaration.identity,
             "candidateName": candidate["record"]["name"],
             "agreeingMemberNames": candidate["memberNameAgreements"],
             "exactNameValuePairs": [{"name": name, "value": str(value)}
                                     for name, value in candidate["exactNameValuePairs"]],
             "provenPrefix": candidate.get("prefix"), "status": candidate["diagnosticStatus"]}
            for path, text, encoding, declaration, native, candidates, diagnostics in matched
            for candidate in diagnostics
            if candidate["exactPairs"] == 0
            and candidate["record"]["name"].split("::")[-1] in _candidate_names(declaration)
        ],
        "datatypeGroups": datatype_groups,
        "forwardDeclarationEdits": forward_declaration_edits,
        "fieldStorageEdits": field_storage_edits,
        "nativeUseSiteEvidenceSha256": use_site_evidence.get("contentSha256") if use_site_evidence else None,
        "referenceEdits": ref_edits, "deferred": deferred,
    }
    from repair import build_patched_files
    predicted = build_patched_files(root, plan)
    after_hashes = dict(file_hashes)
    for relative, content in predicted.items(): after_hashes[relative] = hashlib.sha256(content).hexdigest()
    plan["sourceFileHashesAfter"] = after_hashes
    plan["sourceTreeSha256After"] = _tree_fingerprint(after_hashes)
    plan["contentSha256"] = canonical_hash({key: value for key, value in plan.items() if key != "contentSha256"})
    return plan

