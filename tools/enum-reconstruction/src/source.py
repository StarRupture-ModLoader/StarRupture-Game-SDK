"""Parse generated C++ enum declarations while retaining exact source spans."""
from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

SOURCE_EXTENSIONS = {".hpp", ".h", ".cpp", ".inl", ".cc", ".cxx"}
ENUM_PATTERN = re.compile(
    r"\benum\s+(?:(class|struct)\s+)?([A-Za-z_]\w*)\s*(?::\s*([^{};]+?))?\s*\{",
    re.DOTALL,
)
MEMBER_PATTERN = re.compile(r"^\s*([A-Za-z_]\w*)\s*(?:=\s*(.*?))?\s*$", re.DOTALL)
ANNOTATION_PATTERN = re.compile(r"//\s*Enum\s+([^\s]+)")
NUM_VALUES_PATTERN = re.compile(r"//\s*NumValues\s*:\s*(0[xX][0-9A-Fa-f]+|\d+)")
TYPE_ALIASES = {
    "signed char": "int8", "unsigned char": "uint8", "char": "char",
    "short": "int16", "short int": "int16", "unsigned short": "uint16",
    "unsigned short int": "uint16", "int": "int32", "signed int": "int32",
    "unsigned": "uint32", "unsigned int": "uint32", "long": "int32",
    "unsigned long": "uint32", "long long": "int64", "unsigned long long": "uint64",
}
TYPE_WIDTHS = {
    "int8": (8, True), "uint8": (8, False), "char": (8, True),
    "int16": (16, True), "uint16": (16, False),
    "int32": (32, True), "uint32": (32, False),
    "int64": (64, True), "uint64": (64, False),
}
NON_CODE_PATTERN = re.compile(
    r'R"([^\s()\\]{0,16})\([\s\S]*?\)\1"'
    r'|//[^\r\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''
)


@dataclass(frozen=True)
class Enumerator:
    """One enumerator and the source coordinates needed for a local edit."""

    name: str
    value: int | None
    segment_index: int
    name_start: int
    name_end: int
    value_start: int | None
    value_end: int | None


@dataclass(frozen=True)
class EnumDeclaration:
    """A generated enum declaration with source-preserving member spans."""

    path: str
    name: str
    identity: str
    underlying: str
    underlying_span: tuple[int, int]
    name_span: tuple[int, int]
    scope: str
    start: int
    body_open: int
    body_close: int
    members: tuple[Enumerator, ...]
    segments: tuple[tuple[int, int], ...]
    commas: tuple[int, ...]
    annotation_span: tuple[int, int] | None
    annotation_value: int | None
    file_sha256: str


def mask_non_code(text: str) -> str:
    """Blank comments and literals without changing offsets or line endings."""
    def blank(match: re.Match[str]) -> str:
        return "".join(character if character in "\r\n" else " " for character in match.group(0))
    return NON_CODE_PATTERN.sub(blank, text)


def evaluate_integer(expression: str | None) -> int | None:
    """Evaluate literal integer expressions without executing arbitrary C++."""
    if expression is None:
        return None
    cleaned = re.sub(r"(?i)(ull|llu|ul|lu|ll|u|l)\b", "", expression.replace("'", ""))
    try:
        tree = ast.parse(cleaned.strip(), mode="eval")
        return _evaluate_node(tree.body)
    except (SyntaxError, ValueError, TypeError, OverflowError):
        return None


def _evaluate_node(node: ast.AST) -> int:
    """Evaluate one whitelisted integer AST node."""
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Invert)):
        value = _evaluate_node(node.operand)
        return value if isinstance(node.op, ast.UAdd) else -value if isinstance(node.op, ast.USub) else ~value
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.LShift, ast.RShift, ast.BitOr, ast.BitAnd, ast.BitXor)):
        left = _evaluate_node(node.left)
        right = _evaluate_node(node.right)
        operations = {
            ast.Add: lambda: left + right, ast.Sub: lambda: left - right,
            ast.LShift: lambda: left << right, ast.RShift: lambda: left >> right,
            ast.BitOr: lambda: left | right, ast.BitAnd: lambda: left & right,
            ast.BitXor: lambda: left ^ right,
        }
        return operations[type(node.op)]()
    raise ValueError("unsupported integer expression")


def normalize_type(raw_type: str | None) -> str:
    """Normalize common C++ integer aliases to the inventory spellings."""
    if not raw_type:
        return "int32"
    cleaned = re.sub(r"\b(const|volatile|class|enum)\b", "", raw_type).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.replace("std::", "")
    return TYPE_ALIASES.get(cleaned, cleaned.replace("_t", ""))


def _matching_brace(code: str, opening: int) -> int:
    """Return the matching closing brace or raise for malformed source."""
    depth = 1
    for index in range(opening + 1, len(code)):
        if code[index] == "{": depth += 1
        elif code[index] == "}":
            depth -= 1
            if depth == 0: return index
    raise ValueError(f"unterminated enum body at offset {opening}")


def _split_segments(code: str, opening: int, closing: int) -> tuple[list[tuple[int, int]], list[int]]:
    """Split an enum body at top-level commas while tracking nested delimiters."""
    segments = []
    commas = []
    start = opening + 1
    depth = 0
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing_stack = []
    for index in range(opening + 1, closing):
        character = code[index]
        if character in pairs:
            closing_stack.append(pairs[character])
        elif closing_stack and character == closing_stack[-1]:
            closing_stack.pop()
        elif character == "," and not closing_stack:
            segments.append((start, index))
            commas.append(index)
            start = index + 1
    segments.append((start, closing))
    return segments, commas


def _parse_members(text: str, code: str, segments: list[tuple[int, int]]) -> tuple[Enumerator, ...]:
    """Parse enumerator identifiers, values, and their exact token positions."""
    members = []
    next_value = 0
    for segment_index, (start, end) in enumerate(segments):
        segment_code = code[start:end]
        if not segment_code.strip(): continue
        match = MEMBER_PATTERN.match(segment_code)
        if not match: raise ValueError(f"unsupported enumerator syntax near offset {start}")
        name = match.group(1)
        local_start = match.start(1)
        local_end = match.end(1)
        expression = match.group(2)
        value = evaluate_integer(expression) if expression is not None else next_value
        eq = segment_code.find("=", local_end)
        value_start = None
        value_end = None
        if expression is not None and eq >= 0:
            value_start = start + match.start(2)
            value_end = start + match.end(2)
            while value_start < value_end and code[value_start].isspace(): value_start += 1
            while value_end > value_start and code[value_end - 1].isspace(): value_end -= 1
        members.append(Enumerator(name, value, segment_index, start + local_start,
                                  start + local_end, value_start, value_end))
        next_value = value + 1 if value is not None else None
    return tuple(members)


def _annotations(text: str, enum_start: int) -> tuple[str, tuple[int, int] | None, int | None]:
    """Read Dumper package and NumValues comments immediately before an enum."""
    prefix_start = max(0, enum_start - 512)
    prefix = text[prefix_start:enum_start]
    annotation_matches = list(ANNOTATION_PATTERN.finditer(prefix))
    identity = ""
    if annotation_matches and not mask_non_code(prefix[annotation_matches[-1].end():]).strip():
        identity = annotation_matches[-1].group(1)
    count_matches = [
        match for match in NUM_VALUES_PATTERN.finditer(prefix)
        if not mask_non_code(prefix[match.end():]).strip()
    ]
    if not count_matches: return identity, None, None
    match = count_matches[-1]
    span = (prefix_start + match.start(1), prefix_start + match.end(1))
    return identity, span, int(match.group(1), 0)


def parse_source(path: Path, root: Path) -> tuple[str, str, list[EnumDeclaration]]:
    """Read one generated source file and return its text, encoding and enums."""
    raw = path.read_bytes()
    encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    text = raw.decode(encoding)
    code = mask_non_code(text)
    declarations = []
    for match in ENUM_PATTERN.finditer(code):
        opening = match.end() - 1
        closing = _matching_brace(code, opening)
        segments, commas = _split_segments(code, opening, closing)
        members = _parse_members(text, code, segments)
        identity, annotation_span, annotation_value = _annotations(text, match.start())
        underlying = normalize_type(match.group(3))
        underlying_raw = match.group(3) or "int32"
        underlying_start = match.start(3) if match.group(3) else match.end(2)
        while underlying_start < len(text) and text[underlying_start].isspace():
            underlying_start += 1
        underlying_end = underlying_start + len(underlying_raw.strip())
        if not identity: identity = match.group(2)
        declarations.append(EnumDeclaration(
            path.relative_to(root).as_posix(), match.group(2), identity, underlying,
            (underlying_start, underlying_end),
            (match.start(2), match.end(2)),
            "scoped" if match.group(1) else "unscoped", match.start(), opening, closing,
            members, tuple(segments), tuple(commas), annotation_span, annotation_value,
            hashlib.sha256(raw).hexdigest(),
        ))
    return text, encoding, declarations


def scan_sdk(root: Path) -> list[tuple[Path, str, str, list[EnumDeclaration]]]:
    """Recursively parse all supported generated C++ files under one SDK root."""
    result = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in SOURCE_EXTENSIONS:
            if path.name.casefold() == "basic.hpp":
                continue
            text, encoding, declarations = parse_source(path, root)
            result.append((path, text, encoding, declarations))
    return result

