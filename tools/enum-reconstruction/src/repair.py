"""Build and apply source-local edits from a qualified enum repair plan."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from source import EnumDeclaration, mask_non_code, normalize_type, scan_sdk


def _declaration_id(declaration: EnumDeclaration) -> str:
    """Recreate the stable identifier used by the qualification manifest."""
    raw = "\0".join((declaration.path, declaration.identity, declaration.name)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _member_ranges(declaration: EnumDeclaration, removed_names: set[str]) -> list[tuple[int, int]]:
    """Create non-overlapping spans for contiguous removed enumerator groups."""
    if not removed_names: return []
    members = list(declaration.members)
    indexes = [index for index, member in enumerate(members) if member.name in removed_names]
    if not indexes: return []
    groups = []
    group_start = previous = indexes[0]
    for index in indexes[1:]:
        if index != previous + 1:
            groups.append((group_start, previous))
            group_start = index
        previous = index
    groups.append((group_start, previous))
    ranges = []
    for first, last in groups:
        first_segment = members[first].segment_index
        last_segment = members[last].segment_index
        start = declaration.segments[first_segment][0]
        following_comma = last_segment if last_segment < len(declaration.commas) else None
        if following_comma is not None:
            end = declaration.commas[following_comma] + 1
        elif first > 0:
            previous_segment = members[first - 1].segment_index
            start = declaration.commas[previous_segment]
            end = declaration.segments[last_segment][1]
        else:
            end = declaration.segments[last_segment][1]
        ranges.append((start, end))
    return ranges


def _indentation(text: str, declaration: EnumDeclaration) -> tuple[str, str]:
    """Return the file line ending and indentation used for enum members."""
    newline = "\r\n" if "\r\n" in text else "\n"
    if declaration.members:
        member = declaration.members[0]
        line_start = text.rfind("\n", 0, member.name_start) + 1
        indent = re.match(r"[ \t]*", text[line_start:member.name_start]).group(0)
        return newline, indent
    close_line_start = text.rfind("\n", 0, declaration.body_close) + 1
    close_indent = re.match(r"[ \t]*", text[close_line_start:declaration.body_close]).group(0)
    return newline, close_indent + "\t"


def _insertion_position(text: str, declaration: EnumDeclaration) -> tuple[int, str, bool]:
    """Locate the append point and whether the last member already has a comma."""
    newline, indent = _indentation(text, declaration)
    if not declaration.members:
        return declaration.body_open + 1, indent, False
    last_member = declaration.members[-1]
    segment = last_member.segment_index
    has_comma = segment < len(declaration.commas)
    if has_comma:
        return declaration.commas[segment] + 1, indent, True
    return last_member.value_end or last_member.name_end, indent, False


def _declaration_edits(text: str, declaration: EnumDeclaration,
                       actions: list[dict[str, Any]], deferred: list[dict[str, Any]]) -> list[tuple[int, int, str]]:
    """Collect local member changes without reformatting unrelated enum text."""
    decl_id = _declaration_id(declaration)
    relevant = [action for action in actions if action.get("declarationId") == decl_id and not action.get("deferred")]
    deferred_ids = {row.get("actionId") for row in deferred if row.get("actionId")}
    relevant = [action for action in relevant if action.get("actionId") not in deferred_ids]
    removed = {action["generatedName"] for action in relevant if action["kind"] == "remove-member"}
    changes: list[tuple[int, int, str]] = list((start, end, "") for start, end in _member_ranges(declaration, removed))
    underlying_corrections = [action for action in relevant if action["kind"] == "correct-underlying"]
    if underlying_corrections:
        if len(underlying_corrections) != 1:
            raise ValueError(f"multiple underlying datatype actions for {declaration.name}")
        action = underlying_corrections[0]
        start, end = declaration.underlying_span
        if action["generatedType"] != declaration.underlying:
            raise ValueError(f"stale generated enum datatype in {declaration.path}::{declaration.name}")
        if start == end:
            changes.append((declaration.name_span[1], declaration.name_span[1], f": {action['nativeType']}"))
        else:
            if normalize_type(text[start:end]) != action["generatedType"]:
                raise ValueError(f"stale enum datatype source span in {declaration.path}::{declaration.name}")
            changes.append((start, end, action["nativeType"]))
    corrections = {action["generatedName"]: action for action in relevant if action["kind"] == "correct-member"}
    insertions = [action for action in relevant if action["kind"] == "restore-member"]
    removed_before = min((member.segment_index for member in declaration.members if member.name in removed), default=10**9)
    for member in declaration.members:
        if member.name in removed: continue
        action = corrections.get(member.name)
        new_name = action["nativeName"] if action and action.get("correctName") else member.name
        if new_name != member.name:
            changes.append((member.name_start, member.name_end, new_name))
        target_value = int(action["nativeValue"]) if action and action.get("correctValue", True) else member.value
        must_write_value = (target_value != member.value) or (member.segment_index > removed_before and member.value is not None)
        if target_value is not None and must_write_value:
            if member.value_start is not None and member.value_end is not None:
                original_value = text[member.value_start:member.value_end]
                if original_value.strip() != str(target_value):
                    changes.append((member.value_start, member.value_end, str(target_value)))
            elif member.value is not None:
                changes.append((member.name_end, member.name_end, f" = {target_value}"))
    positional = {}
    for action in insertions:
        target = action.get("insertBeforeGeneratedName")
        if target: positional.setdefault(target, []).append(action)
    append_insertions = [action for action in insertions if not action.get("insertBeforeGeneratedName")]
    newline, indent = _indentation(text, declaration)
    member_by_name = {member.name: member for member in declaration.members}
    for target_name, grouped in positional.items():
        target = member_by_name.get(target_name)
        if not target: raise ValueError(f"missing insertion anchor {target_name} in {declaration.name}")
        rendered = [f"{action['nativeName']} = {action['nativeValue']}," for action in sorted(grouped, key=lambda item: item.get("nativeOrder", 0))]
        insertion = (newline + indent).join(rendered) + newline + indent
        changes.append((target.name_start, target.name_start, insertion))
    if append_insertions:
        position, indent, has_comma = _insertion_position(text, declaration)
        newline, _ = _indentation(text, declaration)
        rendered = []
        for action in sorted(append_insertions, key=lambda item: item.get("nativeOrder", 0)):
            rendered.append(f"{action['nativeName']} = {action['nativeValue']},")
        prefix = newline + indent
        insertion = prefix + (newline + indent).join(rendered)
        if not has_comma and declaration.members:
            changes.append((position, position, "," + insertion))
        else:
            changes.append((position, position, insertion))
    final_count = len(declaration.members) - len(removed) + len(insertions)
    if declaration.annotation_span and changes:
        start, end = declaration.annotation_span
        old = text[start:end]
        if old.lower().startswith("0x"):
            width = max(4, len(old) - 2)
            replacement = f"0x{final_count:0{width}X}"
        else:
            replacement = str(final_count)
        changes.append((start, end, replacement))
    return changes


def build_patched_files(root: Path, plan: dict[str, Any]) -> dict[str, bytes]:
    """Create every changed file in memory before any write is attempted."""
    parsed = scan_sdk(root)
    row_by_id = {row["declarationId"]: row for row in plan["declarations"]}
    expected_ids = set(row_by_id)
    found = {}
    file_results: dict[str, str] = {}
    encodings: dict[str, str] = {}
    reference_edits: dict[str, list[dict[str, Any]]] = {}
    for edit in plan.get("referenceEdits", []):
        reference_edits.setdefault(edit["relativePath"], []).append(edit)
    forward_edits: dict[str, list[dict[str, Any]]] = {}
    for edit in plan.get("forwardDeclarationEdits", []):
        forward_edits.setdefault(edit["relativePath"], []).append(edit)
    field_edits: dict[str, list[dict[str, Any]]] = {}
    for edit in plan.get("fieldStorageEdits", []):
        field_edits.setdefault(edit["relativePath"], []).append(edit)
    for path, text, encoding, declarations in parsed:
        relative = path.relative_to(root).as_posix()
        original_text = text
        encodings[relative] = encoding
        changes: list[tuple[int, int, str]] = []
        for declaration in declarations:
            declaration_id = _declaration_id(declaration)
            if declaration_id in expected_ids:
                row = row_by_id[declaration_id]
                if row["file"] != relative or row["name"] != declaration.name or row["identity"] != declaration.identity:
                    raise ValueError(f"declaration identity changed: {relative}::{declaration.name}")
                found[declaration_id] = True
                changes.extend(_declaration_edits(original_text, declaration, plan["actions"], plan.get("deferred", [])))
        for edit in reference_edits.get(relative, []):
            if original_text[edit["start"]:edit["end"]] != edit["old"]:
                raise ValueError(f"stale identifier reference span in {relative}")
            changes.append((edit["start"], edit["end"], edit["new"]))
        for edit in forward_edits.get(relative, []):
            if original_text[edit["start"]:edit["end"]] != edit["old"]:
                raise ValueError(f"stale forward declaration span in {relative}")
            changes.append((edit["start"], edit["end"], edit["new"]))
        for edit in field_edits.get(relative, []):
            if edit.get("kind") not in {"byte-backed-field", "byte-backed-tarray-element"}:
                raise ValueError(f"unsupported field storage edit in {relative}")
            if original_text[edit["start"]:edit["end"]] != edit["old"]:
                raise ValueError(f"stale byte-backed field span in {relative}")
            changes.append((edit["start"], edit["end"], edit["new"]))
        ordered = sorted(changes, key=lambda item: (item[0], item[1]), reverse=True)
        previous_start = len(original_text) + 1
        for start, end, replacement in ordered:
            if end > previous_start:
                raise ValueError(f"overlapping repair edits in {relative}")
            text = text[:start] + replacement + text[end:]
            previous_start = start
        file_results[relative] = text
    missing = expected_ids - found.keys()
    if missing: raise ValueError(f"qualified declarations are missing from SDK tree: {len(missing)}")
    changed = {}
    for relative, text in file_results.items():
        raw = text.encode(encodings[relative])
        before_hash = plan["sourceFileHashes"].get(relative)
        if before_hash is None: raise ValueError(f"unqualified source file appeared: {relative}")
        if hashlib.sha256(raw).hexdigest() != before_hash:
            changed[relative] = raw
    return changed


def patched_tree_hash(root: Path, file_hashes: dict[str, str], changed: dict[str, bytes]) -> str:
    """Hash the predicted complete tree after an in-memory patch set."""
    values = dict(file_hashes)
    for relative, raw in changed.items(): values[relative] = hashlib.sha256(raw).hexdigest()
    payload = "".join(f"{path}\0{values[path]}\n" for path in sorted(values)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def current_file_hashes(root: Path) -> dict[str, str]:
    """Hash all supported SDK files before a plan is written or applied."""
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in {".hpp", ".h", ".cpp", ".inl", ".cc", ".cxx"}:
            if path.name.casefold() == "basic.hpp":
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            result[path.relative_to(root).as_posix()] = digest
    return result


def apply_plan(root: Path, plan: dict[str, Any], apply: bool,
               plain_char_mode: str = "unknown") -> dict[str, Any]:
    """Validate the whole tree and atomically stage all file replacements."""
    expected_char_mode = plan.get("targetConfiguration", {}).get("plainCharMode", "unknown")
    if plain_char_mode != expected_char_mode:
        raise ValueError("repair plain-char configuration does not match the qualified plan")
    if plan.get("format") != "starrupture.enum-reconstruction-plan" or plan.get("schemaVersion") != 1:
        raise ValueError("unsupported repair plan format or schema")
    expected_hash = hashlib.sha256(__import__("json").dumps(
        {key: value for key, value in plan.items() if key != "contentSha256"},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    if plan.get("contentSha256") != expected_hash:
        raise ValueError("repair plan content hash does not match")
    groups = {group["groupId"]: group for group in plan.get("datatypeGroups", [])}
    actions_by_group: dict[str, list[dict[str, Any]]] = {}
    for action in plan.get("actions", []):
        if action.get("kind") == "correct-underlying" and not action.get("deferred"):
            group_id = action.get("datatypeGroupId")
            actions_by_group.setdefault(group_id, []).append(action)
    for group_id, group in groups.items():
        group_actions = actions_by_group.get(group_id, [])
        if group["status"] == "applied" and len(group_actions) != 1:
            raise ValueError(f"incomplete datatype correction group {group_id}")
        if group["status"] != "applied" and group_actions:
            raise ValueError(f"deferred datatype group has an active correction {group_id}")
        field_group_edits = [edit for edit in plan.get("fieldStorageEdits", [])
                             if edit.get("datatypeGroupId") == group_id]
        if field_group_edits and group["status"] != "applied":
            raise ValueError(f"deferred datatype group has active byte-backed field edits {group_id}")
        expected_storage_edits = (group.get("qualifiedByteBackedFieldUseCount", 0)
                                  + group.get("qualifiedByteBackedContainerUseCount", 0))
        if group["status"] == "applied" and expected_storage_edits != len(field_group_edits):
            raise ValueError(f"incomplete byte-backed storage correction group {group_id}")
    if any(group_id not in groups for group_id in actions_by_group):
        raise ValueError("datatype correction action has no validated correction group")
    actual = current_file_hashes(root)
    before = plan.get("sourceFileHashes", {})
    after = plan.get("sourceFileHashesAfter", {})
    tree_hash = plan.get("sourceTreeSha256")
    if actual == after and after:
        return {"status": "already-applied", "changedFiles": 0, "changedMembers": 0}
    if actual != before:
        raise ValueError("SDK tree does not match the evidence-bound source snapshot")
    patched = build_patched_files(root, plan)
    predicted_hash = patched_tree_hash(root, before, patched)
    if predicted_hash != plan.get("sourceTreeSha256After"):
        raise ValueError("predicted patched SDK tree does not match the qualified plan")
    if not apply:
        return {"status": "report-only", "changedFiles": len(patched),
                "changedMembers": sum(1 for action in plan["actions"] if not action.get("deferred"))}
    originals = {relative: (root / Path(relative)).read_bytes() for relative in patched}
    staged = []
    try:
        for relative, content in patched.items():
            path = root / Path(relative)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".enum-repair-", delete=False) as stream:
                stream.write(content)
                staged.append((Path(stream.name), path))
        for temporary, path in staged: os.replace(temporary, path)
    except Exception:
        for temporary, _ in staged:
            if temporary.exists(): temporary.unlink()
        for relative, original in originals.items():
            (root / Path(relative)).write_bytes(original)
        raise
    return {"status": "applied", "changedFiles": len(patched),
            "changedMembers": sum(1 for action in plan["actions"] if not action.get("deferred"))}

