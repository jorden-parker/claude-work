from __future__ import annotations

import ast
import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

MAX_DOC_CHARS = 140
MAX_SIGNATURE_CHARS = 180

EXTENSION_LANGUAGES: Dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".rb": "ruby",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
}

BRACE_LANGUAGES: Set[str] = {"typescript", "javascript", "go", "rust", "java", "kotlin"}
NESTED_BLOCK_COMMENT_LANGUAGES: Set[str] = {"rust", "kotlin"}
PYTHON_ROUTE_METHODS: Set[str] = {
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "options",
    "head",
    "route",
    "api_route",
    "websocket",
}
NON_CALL_KEYWORDS: Set[str] = {
    "if",
    "else",
    "elif",
    "for",
    "while",
    "do",
    "switch",
    "case",
    "catch",
    "return",
    "throw",
    "sizeof",
    "typeof",
    "instanceof",
    "match",
    "when",
    "synchronized",
    "assert",
    "new",
    "with",
    "function",
    "fn",
    "func",
    "fun",
    "class",
    "struct",
    "enum",
    "trait",
    "interface",
    "impl",
    "def",
    "await",
    "yield",
    "import",
    "export",
    "from",
    "in",
    "of",
    "let",
    "const",
    "var",
    "mut",
    "pub",
    "try",
    "finally",
    "select",
    "defer",
    "go",
    "chan",
    "package",
    "type",
    "where",
    "super",
    "this",
}
JS_REGEX_PRECEDERS = set("=(,[!&|?:;{}+-*%~^")
JS_REGEX_PRECEDER_WORDS = {
    "return",
    "throw",
    "case",
    "in",
    "of",
    "typeof",
    "void",
    "delete",
    "else",
    "yield",
    "await",
    "export",
    "default",
    "do",
}
ALWAYS_NON_CALL_KEYWORDS: Set[str] = NON_CALL_KEYWORDS - {"new", "match", "delete", "get", "set"}
ROUTE_RECEIVER_NAMES: Set[str] = {"app", "router", "bp", "blueprint", "api", "web", "routes", "server"}
ROUTE_RECEIVER_SUFFIXES: Tuple[str, ...] = ("app", "router", "bp", "api", "routes")
CALL_NAME_RE = re.compile(r"\b([A-Za-z_]\w*)(?:::<[^<>()\n]{1,80}>|<[^<>()\n]{1,80}>)?\s*\(")
COMMENT_STRIP_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/")


def _strip_line_and_block_comments(text: str) -> str:
    return COMMENT_STRIP_RE.sub(" ", text)


def _blank_line_and_block_comments(text: str) -> str:
    return COMMENT_STRIP_RE.sub(lambda m: "".join("\n" if c == "\n" else " " for c in m.group(0)), text)


def _strip_angle_generics(text: str) -> str:
    out: List[str] = []
    depth = 0
    for ch in text:
        if ch == "<":
            depth += 1
        elif ch == ">":
            if depth > 0:
                depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _extract_receiver_before(masked: str, name_start: int) -> Optional[str]:
    pos = name_start
    while pos > 0 and masked[pos - 1] in " \t\r\n":
        pos -= 1
    if pos == 0:
        return None
    parts: List[str] = []
    while pos > 0:
        if pos >= 2 and masked[pos - 2 : pos] == "::":
            pos -= 2
        elif pos >= 2 and masked[pos - 2 : pos] == "?.":
            pos -= 2
        elif masked[pos - 1] == ".":
            pos -= 1
        else:
            break
        while pos > 0 and masked[pos - 1] in " \t\r\n":
            pos -= 1
        ident_end = pos
        while pos > 0 and (masked[pos - 1].isalnum() or masked[pos - 1] in ("_", "$")):
            pos -= 1
        if pos == ident_end:
            break
        parts.append(masked[pos:ident_end])
        while pos > 0 and masked[pos - 1] in " \t\r\n":
            pos -= 1
    if not parts:
        return None
    parts.reverse()
    return ".".join(parts)


@dataclass
class ParsedSymbol:
    name: str
    qualified_name: str
    kind: str
    start_line: int
    end_line: int
    signature: str
    doc: str = ""
    parent_qualified_name: Optional[str] = None
    is_exported: bool = True
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedImport:
    source: str
    imported_name: Optional[str] = None
    alias: Optional[str] = None
    level: int = 0
    line: int = 1


@dataclass
class ParsedEdge:
    source_qualified_name: Optional[str]
    target_name: str
    receiver: Optional[str] = None
    kind: str = "calls"
    line: int = 1


@dataclass
class ParseResult:
    language: str
    symbols: List[ParsedSymbol] = field(default_factory=list)
    imports: List[ParsedImport] = field(default_factory=list)
    edges: List[ParsedEdge] = field(default_factory=list)
    warning: Optional[str] = None


def detect_language(path: Path, first_line: str = "") -> Optional[str]:
    suffix = path.suffix.lower()
    if suffix in EXTENSION_LANGUAGES:
        return EXTENSION_LANGUAGES[suffix]
    if suffix:
        return None
    stripped = first_line.strip()
    if not stripped.startswith("#!"):
        return None
    shebang = stripped[2:].lower()
    if "python" in shebang:
        return "python"
    if any(token in shebang for token in ("node", "deno", "bun")):
        return "javascript"
    if any(token in shebang for token in ("bash", "zsh", "/sh", " sh")):
        return "shell"
    if "ruby" in shebang:
        return "ruby"
    return None


def parse_source(source: str, rel_path: str, language: str) -> ParseResult:
    if language == "python":
        return _parse_python(source, rel_path)
    if language in BRACE_LANGUAGES:
        is_jsx = rel_path.lower().endswith((".tsx", ".jsx"))
        return _parse_brace_language(source, language, is_jsx=is_jsx)
    return _parse_generic(source, language)


def _compact_whitespace(text: str, limit: int = MAX_SIGNATURE_CHARS) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


def _first_doc_line(raw_doc: Optional[str]) -> str:
    if not raw_doc:
        return ""
    for line in raw_doc.splitlines():
        cleaned = line.strip()
        if cleaned:
            if len(cleaned) <= MAX_DOC_CHARS:
                return cleaned
            return cleaned[: MAX_DOC_CHARS - 3].rstrip() + "..."
    return ""


def _build_line_starts(source: str) -> List[int]:
    starts = [0]
    idx = source.find("\n")
    while idx != -1:
        starts.append(idx + 1)
        idx = source.find("\n", idx + 1)
    return starts


def _offset_to_line(line_starts: Sequence[int], offset: int) -> int:
    return bisect.bisect_right(line_starts, offset)


def _extract_leading_comment_doc(lines: Sequence[str], start_line: int) -> str:
    idx = start_line - 2
    if idx < 0:
        return ""
    while idx >= 0 and lines[idx].strip().startswith(("@", "#[")):
        idx -= 1
    if idx < 0:
        return ""
    line = lines[idx].strip()
    if line.startswith("//"):
        block: List[str] = []
        while idx >= 0 and lines[idx].strip().startswith("//"):
            text = lines[idx].strip().lstrip("/").strip()
            if text:
                block.append(text)
            idx -= 1
        if block:
            return _first_doc_line(block[-1])
        return ""
    if line.endswith("*/"):
        collected: List[str] = []
        while idx >= 0:
            raw = lines[idx].strip()
            cleaned = raw.removeprefix("/**").removeprefix("/*").removesuffix("*/").lstrip("*").strip()
            if cleaned:
                collected.append(cleaned)
            if "/*" in raw:
                break
            idx -= 1
        if collected:
            return _first_doc_line(collected[-1])
    return ""


def _format_ast_expr(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{_format_ast_expr(node.value)}.{node.attr}"
        return ""


def _split_dotted_receiver(node: ast.AST) -> Tuple[Optional[str], Optional[str]]:
    if isinstance(node, ast.Name):
        return None, node.id
    if isinstance(node, ast.Attribute):
        if (
            isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "super"
        ):
            return "super", node.attr
        chain = _flatten_attribute_chain(node.value)
        return (chain if chain is not None else "<expr>"), node.attr
    return None, None


def _flatten_attribute_chain(node: ast.AST) -> Optional[str]:
    parts: List[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        parts.reverse()
        return ".".join(parts)
    if (
        isinstance(current, ast.Call)
        and isinstance(current.func, ast.Name)
        and current.func.id == "super"
    ):
        parts.append("super")
        parts.reverse()
        return ".".join(parts)
    return None


def _format_python_function_signature(node: ast.AST) -> str:
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_text = _format_ast_expr(node.args)
    returns_text = f" -> {_format_ast_expr(node.returns)}" if node.returns is not None else ""
    return _compact_whitespace(f"{prefix} {node.name}({args_text}){returns_text}")


def _is_route_receiver(func: ast.AST) -> bool:
    if isinstance(func, ast.Name):
        return True
    if not isinstance(func, ast.Attribute):
        return False
    chain = _flatten_attribute_chain(func.value)
    if not chain:
        return False
    tail = chain.rsplit(".", 1)[-1].lower()
    if tail in ROUTE_RECEIVER_NAMES:
        return True
    return any(tail.endswith(suffix) for suffix in ROUTE_RECEIVER_SUFFIXES)


def _extract_python_route(decorator: ast.AST) -> Optional[str]:
    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    if isinstance(func, ast.Attribute):
        verb = func.attr.lower()
    elif isinstance(func, ast.Name):
        verb = func.id.lower()
    else:
        return None
    if verb not in PYTHON_ROUTE_METHODS:
        return None
    route_path = ""
    if decorator.args and isinstance(decorator.args[0], ast.Constant) and isinstance(decorator.args[0].value, str):
        route_path = decorator.args[0].value
    else:
        for keyword in decorator.keywords:
            if keyword.arg in ("path", "rule", "url") and isinstance(keyword.value, ast.Constant):
                if isinstance(keyword.value.value, str):
                    route_path = keyword.value.value
                    break
    if not _is_route_receiver(func) and not route_path.startswith("/"):
        return None
    label = "ROUTE" if verb in ("route", "api_route") else verb.upper()
    return f"{label} {route_path}".strip()


def _parse_python(source: str, rel_path: str) -> ParseResult:
    try:
        tree = ast.parse(source, filename=rel_path)
    except (SyntaxError, ValueError, RecursionError) as err:
        lineno = getattr(err, "lineno", None) or 1
        detail = f"{type(err).__name__} at line {lineno}: {getattr(err, 'msg', str(err))}"
        return ParseResult(language="python", warning=detail)

    result = ParseResult(language="python")

    def visit_block(
        statements: Sequence[ast.stmt],
        scope: List[str],
        in_class: bool,
        in_function: bool = False,
        enclosing_exported: bool = True,
    ) -> None:
        enclosing = ".".join(scope) if scope else None
        for stmt in statements:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    bound = alias.asname or alias.name
                    result.imports.append(
                        ParsedImport(
                            source=alias.name,
                            imported_name=None,
                            alias=bound,
                            level=0,
                            line=stmt.lineno,
                        )
                    )
            elif isinstance(stmt, ast.ImportFrom):
                module_name = stmt.module or ""
                for alias in stmt.names:
                    result.imports.append(
                        ParsedImport(
                            source=module_name,
                            imported_name=alias.name,
                            alias=alias.asname or alias.name,
                            level=stmt.level or 0,
                            line=stmt.lineno,
                        )
                    )
            elif isinstance(stmt, ast.ClassDef):
                qname = ".".join([*scope, stmt.name])
                base_names: List[str] = []
                for base in stmt.bases:
                    formatted_base = _format_ast_expr(base)
                    if formatted_base:
                        base_names.append(formatted_base)
                    base_target = base.value if isinstance(base, ast.Subscript) else base
                    receiver, target = _split_dotted_receiver(base_target)
                    if target:
                        result.edges.append(
                            ParsedEdge(
                                source_qualified_name=qname,
                                target_name=target,
                                receiver=receiver,
                                kind="inherits",
                                line=stmt.lineno,
                            )
                        )
                    collect_calls_in_expr(base, enclosing)
                for kw in stmt.keywords:
                    collect_calls_in_expr(kw.value, enclosing)
                sig = f"class {stmt.name}({', '.join(base_names)})" if base_names else f"class {stmt.name}"
                class_start = min([stmt.lineno, *(d.lineno for d in stmt.decorator_list)])
                is_cls_exported = (not in_function) and enclosing_exported and (not stmt.name.startswith("_"))
                result.symbols.append(
                    ParsedSymbol(
                        name=stmt.name,
                        qualified_name=qname,
                        kind="class",
                        start_line=class_start,
                        end_line=getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno,
                        signature=_compact_whitespace(sig),
                        doc=_first_doc_line(ast.get_docstring(stmt)),
                        parent_qualified_name=enclosing,
                        is_exported=is_cls_exported,
                        metadata={"bases": base_names} if base_names else {},
                    )
                )
                for dec in stmt.decorator_list:
                    collect_calls_in_expr(dec, enclosing)
                visit_block(
                    stmt.body,
                    [*scope, stmt.name],
                    in_class=True,
                    in_function=in_function,
                    enclosing_exported=is_cls_exported,
                )
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = ".".join([*scope, stmt.name])
                decorators = [_format_ast_expr(dec) for dec in stmt.decorator_list]
                routes = [r for r in (_extract_python_route(dec) for dec in stmt.decorator_list) if r]
                kind = "route" if routes else ("method" if in_class else "function")
                metadata: Dict[str, Any] = {}
                if routes:
                    metadata["route"] = routes[0]
                    metadata["routes"] = routes
                if decorators:
                    metadata["decorators"] = decorators[:6]
                fn_start = min([stmt.lineno, *(d.lineno for d in stmt.decorator_list)])
                is_fn_exported = (not in_function) and enclosing_exported and (not stmt.name.startswith("_"))
                result.symbols.append(
                    ParsedSymbol(
                        name=stmt.name,
                        qualified_name=qname,
                        kind=kind,
                        start_line=fn_start,
                        end_line=getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno,
                        signature=_format_python_function_signature(stmt),
                        doc=_first_doc_line(ast.get_docstring(stmt)),
                        parent_qualified_name=enclosing,
                        is_exported=is_fn_exported,
                        metadata=metadata,
                    )
                )
                for dec in stmt.decorator_list:
                    collect_calls_in_expr(dec, enclosing)
                for default_expr in (*stmt.args.defaults, *(d for d in stmt.args.kw_defaults if d is not None)):
                    collect_calls_in_expr(default_expr, enclosing)
                visit_block(
                    stmt.body,
                    [*scope, stmt.name],
                    in_class=False,
                    in_function=True,
                    enclosing_exported=False,
                )
            else:
                collect_calls_and_nested_defs(stmt, scope, in_class, in_function, enclosing_exported)

    def collect_calls_in_expr(expr: ast.AST, enclosing: Optional[str]) -> None:
        for node in ast.walk(expr):
            if isinstance(node, ast.Call):
                receiver, target = _split_dotted_receiver(node.func)
                if target:
                    result.edges.append(
                        ParsedEdge(
                            source_qualified_name=enclosing,
                            target_name=target,
                            receiver=receiver,
                            kind="calls",
                            line=getattr(node, "lineno", 1),
                        )
                    )

    def collect_calls_and_nested_defs(
        node: ast.AST,
        scope: List[str],
        in_class: bool,
        in_function: bool = False,
        enclosing_exported: bool = True,
    ) -> None:
        enclosing = ".".join(scope) if scope else None
        if isinstance(node, ast.Call):
            receiver, target = _split_dotted_receiver(node.func)
            if target:
                result.edges.append(
                    ParsedEdge(
                        source_qualified_name=enclosing,
                        target_name=target,
                        receiver=receiver,
                        kind="calls",
                        line=getattr(node, "lineno", 1),
                    )
                )
        for _, value in ast.iter_fields(node):
            if isinstance(value, list) and value and all(isinstance(v, ast.stmt) for v in value):
                visit_block(value, scope, in_class=in_class, in_function=in_function, enclosing_exported=enclosing_exported)
            elif isinstance(value, list):
                for entry in value:
                    if isinstance(entry, ast.AST):
                        collect_calls_and_nested_defs(entry, scope, in_class, in_function, enclosing_exported)
            elif isinstance(value, ast.AST):
                collect_calls_and_nested_defs(value, scope, in_class, in_function, enclosing_exported)

    visit_block(tree.body, [], in_class=False, in_function=False, enclosing_exported=True)
    return result


def mask_comments_and_strings(source: str, language: str, is_jsx: bool = False) -> str:
    length = len(source)
    out = list(source)
    i = 0
    template_brace_depths: List[Tuple[int, str]] = []
    brace_depth = 0
    allow_nested_comments = language in NESTED_BLOCK_COMMENT_LANGUAGES
    is_js_like = language in ("javascript", "typescript")
    is_rust = language == "rust"
    is_go = language == "go"
    is_java = language == "java"
    is_kotlin = language == "kotlin"
    is_java_kt = is_java or is_kotlin
    in_jsx_tag = False
    jsx_tag_attr_braces: List[int] = []
    jsx_expr_stack: List[int] = []

    def blank_range(start: int, end: int) -> None:
        clamped_start = max(0, start)
        clamped_end = min(end, length)
        for pos in range(clamped_start, clamped_end):
            if out[pos] != "\n":
                out[pos] = " "

    def _prev_non_ws_out(pos: int) -> int:
        prev = pos - 1
        while prev >= 0 and out[prev] in " \t\r\n":
            prev -= 1
        return prev

    def is_regex_start(pos: int) -> bool:
        prev = _prev_non_ws_out(pos)
        if prev < 0:
            return True
        ch = out[prev]
        if ch in JS_REGEX_PRECEDERS:
            return True
        if ch == ")":
            depth = 0
            p = prev
            while p >= 0:
                c = out[p]
                if c == ")":
                    depth += 1
                elif c == "(":
                    depth -= 1
                    if depth == 0:
                        before_paren = _prev_non_ws_out(p)
                        if before_paren >= 0 and (out[before_paren].isalnum() or out[before_paren] == "_"):
                            ws = before_paren
                            while ws > 0 and (out[ws - 1].isalnum() or out[ws - 1] == "_"):
                                ws -= 1
                            return "".join(out[ws : before_paren + 1]) in ("if", "while", "for", "with")
                        return False
                p -= 1
            return False
        if ch.isalnum() or ch == "_":
            word_start = prev
            while word_start > 0 and (out[word_start - 1].isalnum() or out[word_start - 1] == "_"):
                word_start -= 1
            before_word = _prev_non_ws_out(word_start)
            if before_word >= 0 and out[before_word] == ".":
                return False
            return "".join(out[word_start : prev + 1]) in JS_REGEX_PRECEDER_WORDS
        return False

    def _scan_js_template_tail(start_idx: int, mode: str) -> int:
        pos = start_idx
        seg_start = start_idx
        while pos < length:
            if mode == "js" and source[pos] == "\\":
                pos = min(pos + (3 if source[pos : pos + 3] == "\\\r\n" else 2), length)
            elif mode == "js" and source[pos] == "`":
                pos += 1
                blank_range(seg_start, pos)
                return pos
            elif mode == "kt" and source[pos : pos + 3] == '"""':
                pos += 3
                while pos < length and source[pos] == '"':
                    pos += 1
                blank_range(seg_start, pos)
                return pos
            elif source[pos] == "$" and pos + 1 < length and source[pos + 1] == "{":
                blank_range(seg_start, pos)
                template_brace_depths.append((brace_depth, mode))
                return pos + 2
            else:
                pos += 1
        blank_range(seg_start, length)
        return length

    def _is_jsx_open_start(pos: int) -> bool:
        nxt = source[pos + 1] if pos + 1 < length else ""
        if not (nxt.isalpha() or nxt in ("/", ">", "_")):
            return False
        if nxt.isalpha() or nxt == "_":
            p = pos + 1
            while p < length and (source[p].isalnum() or source[p] in ("_", "$")):
                p += 1
            while p < length and source[p] in " \t\r\n":
                p += 1
            if p < length:
                if source[p] in (",", "="):
                    return False
                if source[p : p + 7] == "extends" and (
                    p + 7 >= length or not (source[p + 7].isalnum() or source[p + 7] == "_")
                ):
                    return False
        prev = _prev_non_ws_out(pos)
        if prev < 0:
            return True
        ch = out[prev]
        if ch in "=(,[!&|?:;>{}\n":
            return True
        if ch.isalnum() or ch == "_":
            ws = prev
            while ws > 0 and (out[ws - 1].isalnum() or out[ws - 1] == "_"):
                ws -= 1
            return "".join(out[ws : prev + 1]) in ("return", "yield", "await", "case", "default")
        return False

    def _skip_jsx_text(start_idx: int) -> int:
        pos = start_idx
        while pos < length:
            ch = source[pos]
            if ch == "<" or ch == "{":
                return pos
            if out[pos] != "\n":
                out[pos] = " "
            pos += 1
        return pos

    while i < length:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < length else ""

        if is_jsx and in_jsx_tag and ch == ">" and (i == 0 or source[i - 1] != "="):
            self_closing = i > 0 and source[i - 1] == "/"
            in_jsx_tag = False
            i += 1
            if not self_closing:
                # Advance across JSX text only if it contains quotes/apostrophes before next < or {
                probe = i
                has_quote = False
                while probe < length and source[probe] not in ("<", "{", ";"):
                    if source[probe] in ('"', "'"):
                        has_quote = True
                    probe += 1
                if has_quote and probe < length and source[probe] in ("<", "{"):
                    i = _skip_jsx_text(i)
            continue

        if is_jsx and not in_jsx_tag and ch == "<" and not jsx_tag_attr_braces and _is_jsx_open_start(i):
            in_jsx_tag = True
            i += 1
            continue

        if ch == "/" and nxt == "/":
            end = source.find("\n", i + 2)
            if end == -1:
                end = length
            blank_range(i, end)
            i = end
            continue

        if ch == "/" and nxt == "*":
            start = i
            i += 2
            depth = 1
            while i < length and depth > 0:
                if allow_nested_comments and source[i] == "/" and i + 1 < length and source[i + 1] == "*":
                    depth += 1
                    i += 2
                elif source[i] == "*" and i + 1 < length and source[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            blank_range(start, i)
            continue

        if is_rust and (
            ch == "r"
            or (ch in ("b", "c") and nxt == "r")
        ):
            probe = i + (2 if ch in ("b", "c") else 1)
            prev_char = source[i - 1] if i > 0 else ""
            if not (prev_char.isalnum() or prev_char == "_"):
                hashes = 0
                while probe < length and source[probe] == "#":
                    hashes += 1
                    probe += 1
                if probe < length and source[probe] == '"':
                    start = i
                    i = probe + 1
                    closing = '"' + ("#" * hashes)
                    end = source.find(closing, i)
                    i = length if end == -1 else end + len(closing)
                    blank_range(start, i)
                    continue

        if is_java_kt and ch == '"' and source[i : i + 3] == '"""':
            if is_kotlin:
                blank_range(i, i + 3)
                next_i = _scan_js_template_tail(i + 3, "kt")
                if template_brace_depths and source[next_i - 2 : next_i] == "${":
                    brace_depth += 1
                i = next_i
                continue
            start = i
            pos = i + 3
            while pos < length:
                if source[pos : pos + 3] == '"""':
                    bs = 0
                    bp = pos - 1
                    while bp >= start + 3 and source[bp] == "\\":
                        bs += 1
                        bp -= 1
                    if bs % 2 == 0:
                        pos += 3
                        break
                    pos += 3
                    continue
                pos += 1
            blank_range(start, pos)
            i = pos
            continue

        if ch == '"':
            start = i
            i += 1
            while i < length:
                if source[i] == "\\":
                    i = min(i + (3 if source[i : i + 3] == "\\\r\n" else 2), length)
                elif source[i] == '"':
                    i += 1
                    break
                elif source[i] == "\n" and not is_rust:
                    break
                else:
                    i += 1
            blank_range(start, i)
            continue

        if ch == "'":
            if is_rust:
                if i + 2 < length and source[i + 1] != "\\" and source[i + 2] == "'":
                    blank_range(i, i + 3)
                    i += 3
                    continue
                if i + 1 < length and source[i + 1] == "\\":
                    start = i
                    i = min(i + 2, length)
                    while i < length and source[i] != "'" and source[i] != "\n":
                        if source[i] == "\\":
                            i = min(i + (3 if source[i : i + 3] == "\\\r\n" else 2), length)
                        else:
                            i += 1
                    if i < length and source[i] == "'":
                        i += 1
                    blank_range(start, i)
                    continue
                i += 1
                continue
            start = i
            i += 1
            while i < length:
                if source[i] == "\\":
                    i = min(i + (3 if source[i : i + 3] == "\\\r\n" else 2), length)
                elif source[i] == "'":
                    i += 1
                    break
                elif source[i] == "\n":
                    break
                else:
                    i += 1
            blank_range(start, i)
            continue

        if ch == "`":
            if is_go:
                start = i
                end = source.find("`", i + 1)
                i = length if end == -1 else end + 1
                blank_range(start, i)
                continue
            if is_js_like:
                blank_range(i, i + 1)
                next_i = _scan_js_template_tail(i + 1, "js")
                if template_brace_depths and source[next_i - 2 : next_i] == "${":
                    brace_depth += 1
                i = next_i
                continue

        if is_js_like and ch == "/" and nxt not in ("/", "*") and is_regex_start(i):
            start = i
            probe = i + 1
            in_char_class = False
            closed = False
            while probe < length and source[probe] != "\n":
                c = source[probe]
                if c == "\\":
                    probe = min(probe + 2, length)
                    continue
                if c == "[":
                    in_char_class = True
                elif c == "]":
                    in_char_class = False
                elif c == "/" and not in_char_class:
                    probe += 1
                    while probe < length and source[probe].isalpha():
                        probe += 1
                    closed = True
                    break
                probe += 1
            if closed:
                blank_range(start, probe)
                i = probe
                continue

        if ch == "{":
            if is_jsx and in_jsx_tag:
                jsx_tag_attr_braces.append(brace_depth)
                in_jsx_tag = False
            elif is_jsx:
                jsx_expr_stack.append(brace_depth)
            brace_depth += 1
            i += 1
            continue

        if ch == "}":
            brace_depth = max(0, brace_depth - 1)
            if is_jsx and jsx_tag_attr_braces and brace_depth == jsx_tag_attr_braces[-1]:
                jsx_tag_attr_braces.pop()
                in_jsx_tag = True
            elif is_jsx and jsx_expr_stack and brace_depth == jsx_expr_stack[-1]:
                jsx_expr_stack.pop()
                if not in_jsx_tag:
                    probe = i + 1
                    has_quote = False
                    while probe < length and source[probe] not in ("<", "{", ";", "\n"):
                        if source[probe] in ('"', "'"):
                            has_quote = True
                        probe += 1
                    if has_quote and probe < length and source[probe] == "<":
                        i = _skip_jsx_text(i + 1)
                        continue
            if template_brace_depths and brace_depth == template_brace_depths[-1][0]:
                _, mode = template_brace_depths.pop()
                next_i = _scan_js_template_tail(i + 1, mode)
                if template_brace_depths and source[next_i - 2 : next_i] == "${":
                    brace_depth += 1
                i = next_i
                continue
            i += 1
            continue

        i += 1

    return "".join(out)


def _match_braces_and_depths(masked: str) -> Tuple[Dict[int, int], List[int]]:
    stack: List[int] = []
    pairs: Dict[int, int] = {}
    depths: List[int] = [0] * (len(masked) + 1)
    depth = 0
    for idx, ch in enumerate(masked):
        depths[idx] = depth
        if ch == "{":
            stack.append(idx)
            depth += 1
        elif ch == "}" and stack:
            open_idx = stack.pop()
            pairs[open_idx] = idx
            depth = max(0, depth - 1)
    depths[len(masked)] = depth
    return pairs, depths


def _find_matching_paren(masked: str, open_idx: int) -> int:
    depth = 0
    for idx in range(open_idx, len(masked)):
        ch = masked[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _find_body_brace(
    masked: str,
    after_params_idx: int,
    brace_pairs: Dict[int, int],
    language: str,
    limit: Optional[int] = None,
    stop_at_semi: bool = True,
) -> int:
    end_limit = len(masked) if limit is None else min(limit, len(masked))
    pos = after_params_idx + 1
    paren_depth = 0
    bracket_depth = 0
    angle_depth = 0
    saw_colon = False
    is_go = language == "go"

    while pos < end_limit:
        ch = masked[pos]
        if not is_go and ch == "=" and pos + 1 < end_limit and masked[pos + 1] == ">":
            pos += 2
            continue
        if not is_go and ch in ("<", ">") and pos + 1 < end_limit and masked[pos + 1] == "=":
            pos += 2
            continue
        if ch == "(":
            paren_depth += 1
            pos += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            pos += 1
            continue
        if ch == "[":
            bracket_depth += 1
            pos += 1
            continue
        if ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
            pos += 1
            continue
        if not is_go and ch == "<":
            angle_depth += 1
            pos += 1
            continue
        if not is_go and ch == ">":
            angle_depth = max(0, angle_depth - 1)
            pos += 1
            continue
        if paren_depth == 0 and bracket_depth == 0 and angle_depth == 0:
            if ch == ":":
                saw_colon = True
            elif ch == ";" and stop_at_semi:
                return -1
            elif ch == "{":
                close_b = brace_pairs.get(pos)
                if close_b is None or close_b >= end_limit:
                    return -1
                if is_go:
                    prev_text = masked[after_params_idx + 1 : pos].rstrip()
                    if re.search(r"\b(?:interface|struct)$", prev_text):
                        pos = close_b + 1
                        continue
                elif saw_colon:
                    probe = close_b + 1
                    while probe < end_limit and masked[probe] in " \t\r\n":
                        probe += 1
                    if probe < end_limit and masked[probe] in ("{", "|", "&", "[", ">", ","):
                        pos = close_b + 1
                        continue
                return pos
        elif ch == "{" and pos in brace_pairs:
            pos = brace_pairs[pos] + 1
            continue
        pos += 1
    return -1


def _find_statement_end(masked: str, start_idx: int) -> int:
    semi = masked.find(";", start_idx)
    newline = masked.find("\n", start_idx)
    if semi != -1 and (newline == -1 or semi < newline + 120):
        return semi
    return newline if newline != -1 else len(masked) - 1


@dataclass
class _ScopeSpan:
    start: int
    end: int
    qualified_name: str
    kind: str
    header_end: int
    receiver_var: Optional[str] = None


def _parse_brace_language(source: str, language: str, is_jsx: bool = False) -> ParseResult:
    masked = mask_comments_and_strings(source, language, is_jsx=is_jsx)
    line_starts = _build_line_starts(source)
    source_lines = [line.rstrip("\r") for line in source.split("\n")]
    brace_pairs, brace_depths = _match_braces_and_depths(masked)
    result = ParseResult(language=language)
    scopes: List[_ScopeSpan] = []

    if language in ("typescript", "javascript"):
        _extract_ts_js(source, masked, source_lines, line_starts, brace_pairs, brace_depths, result, scopes)
    elif language == "go":
        _extract_go(source, masked, source_lines, line_starts, brace_pairs, result, scopes)
    elif language == "rust":
        _extract_rust(source, masked, source_lines, line_starts, brace_pairs, result, scopes)
    elif language in ("java", "kotlin"):
        _extract_java_kotlin(
            source, masked, language, source_lines, line_starts, brace_pairs, brace_depths, result, scopes
        )

    _extract_brace_calls(masked, line_starts, scopes, result)
    return result


def _extract_brace_calls(
    masked: str,
    line_starts: Sequence[int],
    scopes: Sequence[_ScopeSpan],
    result: ParseResult,
) -> None:
    sorted_scopes = sorted(scopes, key=lambda s: (s.start, -(s.end - s.start)))
    scope_idx = 0
    scope_count = len(sorted_scopes)
    active: List[_ScopeSpan] = []

    for match in CALL_NAME_RE.finditer(masked):
        pos = match.start(1)
        while scope_idx < scope_count and sorted_scopes[scope_idx].start <= pos:
            candidate = sorted_scopes[scope_idx]
            if candidate.end >= pos:
                active.append(candidate)
            scope_idx += 1
        if active:
            active = [s for s in active if s.end >= pos]

        if any(s.start <= pos <= s.header_end for s in active):
            continue
        target = match.group(1)
        raw_receiver = _extract_receiver_before(masked, pos)
        if raw_receiver is None:
            if target in NON_CALL_KEYWORDS:
                continue
        elif target in ALWAYS_NON_CALL_KEYWORDS:
            continue
        receiver = raw_receiver.replace("::", ".") if raw_receiver else None
        enclosing: Optional[_ScopeSpan] = None
        if active:
            enclosing = min(active, key=lambda s: s.end - s.start)
        source_qname = enclosing.qualified_name if enclosing else None
        if enclosing and enclosing.receiver_var and receiver == enclosing.receiver_var:
            receiver = "self"
        elif receiver and enclosing and enclosing.receiver_var and receiver.startswith(enclosing.receiver_var + "."):
            receiver = "self." + receiver[len(enclosing.receiver_var) + 1 :]
        result.edges.append(
            ParsedEdge(
                source_qualified_name=source_qname,
                target_name=target,
                receiver=receiver,
                kind="calls",
                line=_offset_to_line(line_starts, pos),
            )
        )


TS_IMPORT_RE = re.compile(
    r"(?:^|[;\n])[ \t]*import[ \t]+(?:type[ \t]+)?(?P<clause>(?:(?!\bimport\b)[^;])+?)[ \t]+from(?=[ \t'\"])",
    re.MULTILINE,
)
TS_REQUIRE_RE = re.compile(
    r"(?:(?:const|let|var)\s+(?P<binding>\{[^}]+\}|[A-Za-z_$]\w*)\s*=\s*)?require\s*\(",
)
TS_CLASS_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<export>export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+(?P<name>[A-Za-z_$]\w*)"
    r"(?:\s*<[^>]*>)?(?:\s+extends\s+(?P<extends>[A-Za-z_$][\w.$]*)(?:<[^>]*>)?)?"
    r"(?:\s+implements\s+(?P<implements>[^{]+))?\s*\{",
    re.MULTILINE,
)
TS_INTERFACE_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<export>export\s+(?:default\s+)?)?interface\s+(?P<name>[A-Za-z_$]\w*)"
    r"(?:\s*<[^>]*>)?(?:\s+extends\s+(?P<extends>[^{]+))?\s*\{",
    re.MULTILINE,
)
TS_ENUM_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<export>export\s+(?:default\s+)?)?(?:const\s+)?enum\s+(?P<name>[A-Za-z_$]\w*)\s*\{",
    re.MULTILINE,
)
TS_TYPE_ALIAS_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<export>export\s+)?type\s+(?P<name>[A-Za-z_$]\w*)(?:\s*<[^>]*>)?\s*=",
    re.MULTILINE,
)
TS_FUNCTION_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<export>export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*(?P<name>[A-Za-z_$]\w*)\s*(?:<[^>]*>)?\s*\(",
    re.MULTILINE,
)
TS_ARROW_DECL_RE = re.compile(
    r"(?:^|[;\n])[ \t]*(?P<export>export[ \t]+)?(?:const|let|var)[ \t]+(?P<name>[A-Za-z_$]\w*)",
    re.MULTILINE,
)


def _scan_ts_arrow_after_name(masked: str, after_name: int) -> int:
    n = len(masked)
    pos = after_name
    while pos < n and masked[pos] in " \t\r\n":
        pos += 1
    if pos >= n:
        return -1

    # Optional variable type annotation before '='
    if masked[pos] == ":":
        pos += 1
        paren = bracket = brace = angle = 0
        while pos < n:
            ch = masked[pos]
            if ch == "=" and pos + 1 < n and masked[pos + 1] == ">":
                pos += 2
                continue
            if ch in ("<", ">") and pos + 1 < n and masked[pos + 1] == "=":
                pos += 2
                continue
            if ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif ch == "[":
                bracket += 1
            elif ch == "]":
                bracket = max(0, bracket - 1)
            elif ch == "{":
                brace += 1
            elif ch == "}":
                brace = max(0, brace - 1)
            elif ch == "<":
                angle += 1
            elif ch == ">":
                angle = max(0, angle - 1)
            elif paren == 0 and bracket == 0 and brace == 0 and angle == 0:
                if ch == "=" and (pos + 1 >= n or masked[pos + 1] not in ("=", ">")):
                    break
                if ch == ";":
                    return -1
            pos += 1
        if pos >= n or masked[pos] != "=":
            return -1
    elif masked[pos] != "=" or (pos + 1 < n and masked[pos + 1] in ("=", ">")):
        return -1

    pos += 1
    while pos < n and masked[pos] in " \t\r\n":
        pos += 1
    if pos >= n:
        return -1

    # Optional 'async'
    if masked[pos : pos + 5] == "async" and (pos + 5 >= n or not (masked[pos + 5].isalnum() or masked[pos + 5] in ("_", "$"))):
        pos += 5
        while pos < n and masked[pos] in " \t\r\n":
            pos += 1
        if pos >= n:
            return -1

    # Optional generic parameter list <...>
    if masked[pos] == "<":
        angle = 1
        paren = bracket = brace = 0
        pos += 1
        while pos < n and angle > 0:
            ch = masked[pos]
            if ch == "=" and pos + 1 < n and masked[pos + 1] == ">":
                pos += 2
                continue
            if ch in ("<", ">") and pos + 1 < n and masked[pos + 1] == "=":
                pos += 2
                continue
            if ch == "<":
                angle += 1
            elif ch == ">":
                angle -= 1
            elif ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif ch == "[":
                bracket += 1
            elif ch == "]":
                bracket = max(0, bracket - 1)
            elif ch == "{":
                brace += 1
            elif ch == "}":
                brace = max(0, brace - 1)
            elif ch == ";" and paren == 0 and bracket == 0 and brace == 0:
                return -1
            pos += 1
        if angle != 0:
            return -1
        while pos < n and masked[pos] in " \t\r\n":
            pos += 1
        if pos >= n:
            return -1

    # Parameter list (...) or single identifier
    if masked[pos] == "(":
        close_paren = _find_matching_paren(masked, pos)
        if close_paren == -1:
            return -1
        pos = close_paren + 1
    elif masked[pos].isalpha() or masked[pos] in ("_", "$"):
        pos += 1
        while pos < n and (masked[pos].isalnum() or masked[pos] in ("_", "$")):
            pos += 1
    else:
        return -1

    while pos < n and masked[pos] in " \t\r\n":
        pos += 1
    if pos >= n:
        return -1

    # Optional return type annotation before '=>'
    if masked[pos] == ":":
        pos += 1
        paren = bracket = brace = angle = 0
        while pos < n:
            ch = masked[pos]
            if paren == 0 and bracket == 0 and brace == 0 and angle == 0:
                if ch == "=" and pos + 1 < n and masked[pos + 1] == ">":
                    return pos + 2
                if ch == ";":
                    return -1
            if ch == "=" and pos + 1 < n and masked[pos + 1] == ">":
                pos += 2
                continue
            if ch in ("<", ">") and pos + 1 < n and masked[pos + 1] == "=":
                pos += 2
                continue
            if ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif ch == "[":
                bracket += 1
            elif ch == "]":
                bracket = max(0, bracket - 1)
            elif ch == "{":
                brace += 1
            elif ch == "}":
                brace = max(0, brace - 1)
            elif ch == "<":
                angle += 1
            elif ch == ">":
                angle = max(0, angle - 1)
            pos += 1
        return -1

    if masked[pos : pos + 2] == "=>":
        return pos + 2
    return -1
TS_METHOD_RE = re.compile(
    r"(?:^|[;\n])\s*(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*\*?\s*"
    r"(?P<name>#?[A-Za-z_$]\w*)\s*(?:<[^>]*>)?\s*\(",
    re.MULTILINE,
)


def _extract_quoted_at(source: str, start: int) -> Optional[str]:
    idx = start
    while idx < len(source) and source[idx] in " \t":
        idx += 1
    if idx >= len(source) or source[idx] not in ("'", '"', "`"):
        return None
    quote = source[idx]
    end = source.find(quote, idx + 1)
    if end == -1:
        return None
    return source[idx + 1 : end]


def _extract_ts_js(
    source: str,
    masked: str,
    source_lines: Sequence[str],
    line_starts: Sequence[int],
    brace_pairs: Dict[int, int],
    brace_depths: Sequence[int],
    result: ParseResult,
    scopes: List[_ScopeSpan],
) -> None:
    for match in TS_IMPORT_RE.finditer(masked):
        module_path = _extract_quoted_at(source, match.end())
        if not module_path:
            continue
        line = _offset_to_line(line_starts, match.start())
        clause = _strip_line_and_block_comments(source[match.start("clause") : match.end("clause")]).strip()
        if "{" in clause and "}" in clause:
            before_brace = clause.split("{", 1)[0].strip().rstrip(",")
            if before_brace:
                result.imports.append(ParsedImport(source=module_path, imported_name="default", alias=before_brace, line=line))
            inner = clause[clause.find("{") + 1 : clause.rfind("}")]
            for part in inner.split(","):
                item = part.strip()
                if not item:
                    continue
                if item.startswith("type "):
                    item = item[5:].strip()
                if " as " in item:
                    orig, alias = [p.strip() for p in item.split(" as ", 1)]
                    result.imports.append(ParsedImport(source=module_path, imported_name=orig, alias=alias, line=line))
                else:
                    result.imports.append(ParsedImport(source=module_path, imported_name=item, alias=item, line=line))
        elif clause.startswith("*"):
            alias = clause.split(" as ", 1)[1].strip() if " as " in clause else None
            result.imports.append(ParsedImport(source=module_path, imported_name=None, alias=alias, line=line))
        else:
            result.imports.append(ParsedImport(source=module_path, imported_name="default", alias=clause, line=line))

    for match in TS_REQUIRE_RE.finditer(masked):
        module_path = _extract_quoted_at(source, match.end())
        if not module_path:
            continue
        line = _offset_to_line(line_starts, match.start())
        binding = match.group("binding")
        if binding and binding.startswith("{"):
            for part in binding.strip("{}").split(","):
                item = part.strip()
                if not item:
                    continue
                if ":" in item:
                    orig, alias = [p.strip() for p in item.split(":", 1)]
                    result.imports.append(ParsedImport(source=module_path, imported_name=orig, alias=alias, line=line))
                else:
                    result.imports.append(ParsedImport(source=module_path, imported_name=item, alias=item, line=line))
        else:
            result.imports.append(ParsedImport(source=module_path, imported_name=None, alias=binding, line=line))

    class_bodies: List[Tuple[int, int, str]] = []

    for match in TS_CLASS_RE.finditer(masked):
        open_brace = match.end() - 1
        close_brace = brace_pairs.get(open_brace)
        if close_brace is None:
            continue
        name = match.group("name")
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_brace)
        header = _compact_whitespace(source[match.start() : open_brace].lstrip(";\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind="class",
                start_line=start_line,
                end_line=end_line,
                signature=header,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=bool(match.group("export")),
            )
        )
        scopes.append(_ScopeSpan(match.start("name"), close_brace, name, "class", open_brace))
        class_bodies.append((open_brace, close_brace, name))
        if match.group("extends"):
            base_full = match.group("extends").strip()
            parts = base_full.rsplit(".", 1)
            receiver = parts[0] if len(parts) == 2 else None
            result.edges.append(ParsedEdge(name, parts[-1], receiver=receiver, kind="inherits", line=start_line))
        if match.group("implements"):
            for iface in _strip_angle_generics(match.group("implements")).split(","):
                clean = iface.strip()
                if clean:
                    parts = clean.rsplit(".", 1)
                    receiver = parts[0] if len(parts) == 2 else None
                    result.edges.append(ParsedEdge(name, parts[-1], receiver=receiver, kind="implements", line=start_line))

    for match in TS_INTERFACE_RE.finditer(masked):
        open_brace = match.end() - 1
        close_brace = brace_pairs.get(open_brace)
        if close_brace is None:
            continue
        name = match.group("name")
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_brace)
        header = _compact_whitespace(source[match.start() : open_brace].lstrip(";\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind="interface",
                start_line=start_line,
                end_line=end_line,
                signature=header,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=bool(match.group("export")),
            )
        )
        if match.group("extends"):
            for base in _strip_angle_generics(match.group("extends")).split(","):
                clean = base.strip()
                if clean:
                    result.edges.append(ParsedEdge(name, clean.rsplit(".", 1)[-1], kind="inherits", line=start_line))

    for match in TS_ENUM_RE.finditer(masked):
        open_brace = match.end() - 1
        close_brace = brace_pairs.get(open_brace)
        if close_brace is None:
            continue
        name = match.group("name")
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_brace)
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind="enum",
                start_line=start_line,
                end_line=end_line,
                signature=f"enum {name}",
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=bool(match.group("export")),
            )
        )

    for match in TS_TYPE_ALIAS_RE.finditer(masked):
        name = match.group("name")
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_idx = _find_statement_end(masked, match.end())
        end_line = _offset_to_line(line_starts, end_idx)
        sig = _compact_whitespace(source[match.start() : min(end_idx + 1, match.start() + 200)].lstrip(";\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind="type",
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=bool(match.group("export")),
            )
        )

    for match in TS_FUNCTION_RE.finditer(masked):
        open_paren = match.end() - 1
        close_paren = _find_matching_paren(masked, open_paren)
        if close_paren == -1:
            continue
        brace_idx = _find_body_brace(masked, close_paren, brace_pairs, "typescript", stop_at_semi=True)
        if brace_idx == -1:
            continue
        close_brace = brace_pairs.get(brace_idx)
        if close_brace is None:
            continue
        name = match.group("name")
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_brace)
        sig = _compact_whitespace(source[match.start() : brace_idx].lstrip(";\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind="function",
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=bool(match.group("export")),
            )
        )
        scopes.append(_ScopeSpan(match.start("name"), close_brace, name, "function", brace_idx))

    for match in TS_ARROW_DECL_RE.finditer(masked):
        if brace_depths[match.start("name")] > 0:
            continue
        if any(b_start < match.start("name") < b_end for b_start, b_end, _ in class_bodies):
            continue
        arrow_end = _scan_ts_arrow_after_name(masked, match.end("name"))
        if arrow_end == -1:
            continue
        name = match.group("name")
        after_arrow = arrow_end
        while after_arrow < len(masked) and masked[after_arrow] in " \t\r\n":
            after_arrow += 1
        if after_arrow < len(masked) and masked[after_arrow] == "{":
            close_idx = brace_pairs.get(after_arrow, _find_statement_end(masked, after_arrow))
            header_end = after_arrow
        else:
            close_idx = _find_statement_end(masked, after_arrow)
            header_end = arrow_end
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_idx)
        sig = _compact_whitespace(source[match.start() : arrow_end].lstrip(";\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind="function",
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=bool(match.group("export")),
            )
        )
        scopes.append(_ScopeSpan(match.start("name"), close_idx, name, "function", header_end))

    for open_brace, close_brace, class_name in class_bodies:
        body_slice = masked[open_brace + 1 : close_brace]
        class_member_depth = brace_depths[open_brace] + 1
        for match in TS_METHOD_RE.finditer(body_slice):
            abs_name_pos = open_brace + 1 + match.start("name")
            name = match.group("name")
            if name in NON_CALL_KEYWORDS:
                continue
            if brace_depths[abs_name_pos] != class_member_depth:
                continue
            abs_open_paren = open_brace + 1 + match.end() - 1
            close_paren = _find_matching_paren(masked, abs_open_paren)
            if close_paren == -1 or close_paren >= close_brace:
                continue
            method_brace = _find_body_brace(
                masked, close_paren, brace_pairs, "typescript", limit=close_brace, stop_at_semi=True
            )
            if method_brace == -1:
                continue
            method_close = brace_pairs.get(method_brace)
            if method_close is None or method_close > close_brace:
                continue
            qname = f"{class_name}.{name}"
            start_line = _offset_to_line(line_starts, abs_name_pos)
            end_line = _offset_to_line(line_starts, method_close)
            abs_start = open_brace + 1 + match.start()
            sig = _compact_whitespace(source[abs_start:method_brace].lstrip(";\n "))
            is_private = "private " in sig or name.startswith("_") or name.startswith("#")
            result.symbols.append(
                ParsedSymbol(
                    name=name,
                    qualified_name=qname,
                    kind="method",
                    start_line=start_line,
                    end_line=end_line,
                    signature=sig,
                    doc=_extract_leading_comment_doc(source_lines, start_line),
                    parent_qualified_name=class_name,
                    is_exported=not is_private,
                )
            )
            scopes.append(_ScopeSpan(abs_name_pos, method_close, qname, "method", method_brace))


GO_IMPORT_SINGLE_RE = re.compile(
    r"(?:^|\n)[ \t]*import(?:[ \t]+(?P<alias>[A-Za-z_.]\w*))?(?=[ \t]+)(?![ \t]*\()",
    re.MULTILINE,
)
GO_IMPORT_BLOCK_RE = re.compile(r"(?:^|\n)[ \t]*import[ \t]*\((?P<body>[^)]*)\)", re.MULTILINE)
GO_TYPE_BLOCK_RE = re.compile(
    r"(?:^|\n)\s*type\s+(?P<name>[A-Za-z_]\w*)(?:\s*\[[^\]]+\])?\s+(?P<kind>struct|interface)\s*\{",
    re.MULTILINE,
)
GO_TYPE_ALIAS_RE = re.compile(
    r"(?:^|\n)\s*type\s+(?P<name>[A-Za-z_]\w*)(?:\s*\[[^\]]+\])?\s+(?!struct\b|interface\b)(?P<rhs>[^\n{]+)",
    re.MULTILINE,
)
GO_FUNC_RE = re.compile(
    r"(?:^|\n)[ \t]*func[ \t]+(?:\([ \t]*(?:(?P<recv_var>[A-Za-z_]\w*)[ \t]+)?\*?(?P<recv_type>[A-Za-z_]\w*)(?:\[[^\]]+\])?[ \t]*\)[ \t]*)?"
    r"(?P<name>[A-Za-z_]\w*)(?:\[[^\]]+\])?[ \t]*\(",
    re.MULTILINE,
)


def _extract_go(
    source: str,
    masked: str,
    source_lines: Sequence[str],
    line_starts: Sequence[int],
    brace_pairs: Dict[int, int],
    result: ParseResult,
    scopes: List[_ScopeSpan],
) -> None:
    for match in GO_IMPORT_SINGLE_RE.finditer(masked):
        pkg = _extract_quoted_at(source, match.end())
        if not pkg:
            continue
        alias = match.group("alias") or pkg.rsplit("/", 1)[-1]
        result.imports.append(
            ParsedImport(source=pkg, alias=alias, line=_offset_to_line(line_starts, match.start()))
        )

    for match in GO_IMPORT_BLOCK_RE.finditer(masked):
        body_start = match.start("body")
        raw_body = _blank_line_and_block_comments(source[body_start : match.end("body")])
        for line_match in re.finditer(r'(?:(?P<alias>[A-Za-z_.]\w*)\s+)?"(?P<pkg>[^"]+)"', raw_body):
            pkg = line_match.group("pkg")
            alias = line_match.group("alias") or pkg.rsplit("/", 1)[-1]
            result.imports.append(
                ParsedImport(
                    source=pkg,
                    alias=alias,
                    line=_offset_to_line(line_starts, body_start + line_match.start()),
                )
            )

    for match in GO_TYPE_BLOCK_RE.finditer(masked):
        open_brace = match.end() - 1
        close_brace = brace_pairs.get(open_brace)
        if close_brace is None:
            continue
        name = match.group("name")
        kind = match.group("kind")
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_brace)
        sig = _compact_whitespace(source[match.start() : open_brace].lstrip("\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind=kind,
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=name[:1].isupper(),
            )
        )

    for match in GO_TYPE_ALIAS_RE.finditer(masked):
        name = match.group("name")
        start_line = _offset_to_line(line_starts, match.start("name"))
        sig = _compact_whitespace(source[match.start() : match.end()].lstrip("\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind="type",
                start_line=start_line,
                end_line=start_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=name[:1].isupper(),
            )
        )

    for match in GO_FUNC_RE.finditer(masked):
        open_paren = match.end() - 1
        close_paren = _find_matching_paren(masked, open_paren)
        if close_paren == -1:
            continue
        brace_idx = _find_body_brace(masked, close_paren, brace_pairs, "go", stop_at_semi=False)
        if brace_idx == -1:
            continue
        close_brace = brace_pairs.get(brace_idx)
        if close_brace is None:
            continue
        name = match.group("name")
        recv_type = match.group("recv_type")
        recv_var = match.group("recv_var")
        qname = f"{recv_type}.{name}" if recv_type else name
        kind = "method" if recv_type else "function"
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_brace)
        sig = _compact_whitespace(source[match.start() : brace_idx].lstrip("\n "))
        metadata: Dict[str, Any] = {}
        if recv_type:
            metadata["receiver_type"] = recv_type
        if recv_var:
            metadata["receiver_var"] = recv_var
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=qname,
                kind=kind,
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                parent_qualified_name=recv_type,
                is_exported=name[:1].isupper(),
                metadata=metadata,
            )
        )
        scopes.append(_ScopeSpan(match.start("name"), close_brace, qname, kind, brace_idx, receiver_var=recv_var))


RUST_USE_RE = re.compile(r"(?:^|[;\n])\s*(?:pub(?:\([^)]*\))?\s+)?use\s+(?P<path>[^;]+);", re.MULTILINE)
RUST_MOD_RE = re.compile(r"(?:^|[;\n])\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+(?P<name>[A-Za-z_]\w*)\s*;", re.MULTILINE)
RUST_TYPE_DEF_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<pub>pub(?:\([^)]*\))?\s+)?(?P<kind>struct|enum|trait)\s+(?P<name>[A-Za-z_]\w*)"
    r"(?:\s*<[^>]*>)?(?:\s*:\s*(?P<bounds>[^{\n;]+))?",
    re.MULTILINE,
)
RUST_IMPL_RE = re.compile(
    r"(?:^|[;\n])\s*(?:unsafe\s+)?impl(?:\s*<[^>]*>)?\s+(?:(?P<trait>[A-Za-z_][\w:]*)(?:<[^>]*>)?\s+for\s+)?"
    r"(?P<target>[A-Za-z_][\w:]*)(?:<[^>]*>)?[^{;]*\{",
    re.MULTILINE,
)
RUST_FN_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<pub>pub(?:\([^)]*\))?\s+)?(?:(?:async|unsafe|const|extern(?:\s+\"[^\"]*\")?)\s+)*"
    r"fn\s+(?P<name>[A-Za-z_]\w*)(?:\s*<[^>]*>)?\s*\(",
    re.MULTILINE,
)


def _expand_rust_use(raw_use: str, line: int, out: List[ParsedImport]) -> None:
    cleaned = raw_use.strip()
    if not cleaned:
        return
    if "{" in cleaned and "}" in cleaned:
        open_idx = cleaned.find("{")
        close_idx = cleaned.rfind("}")
        prefix = cleaned[:open_idx].rstrip(":")
        inner = cleaned[open_idx + 1 : close_idx]
        depth = 0
        start = 0
        parts: List[str] = []
        for idx, ch in enumerate(inner):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                parts.append(inner[start:idx])
                start = idx + 1
        parts.append(inner[start:])
        for part in parts:
            item = part.strip()
            if not item or item == "self":
                continue
            combined = f"{prefix}::{item}" if prefix else item
            _expand_rust_use(combined, line, out)
        return
    if " as " in cleaned:
        path_part, alias = [p.strip() for p in cleaned.split(" as ", 1)]
        leaf = path_part.rsplit("::", 1)[-1]
        prefix = path_part.rsplit("::", 1)[0] if "::" in path_part else path_part
        out.append(ParsedImport(source=prefix, imported_name=leaf, alias=alias, line=line))
    else:
        leaf = cleaned.rsplit("::", 1)[-1]
        prefix = cleaned.rsplit("::", 1)[0] if "::" in cleaned else cleaned
        out.append(ParsedImport(source=prefix, imported_name=leaf, alias=leaf, line=line))


def _extract_rust(
    source: str,
    masked: str,
    source_lines: Sequence[str],
    line_starts: Sequence[int],
    brace_pairs: Dict[int, int],
    result: ParseResult,
    scopes: List[_ScopeSpan],
) -> None:
    for match in RUST_USE_RE.finditer(masked):
        raw_use = _compact_whitespace(_strip_line_and_block_comments(source[match.start("path") : match.end("path")]))
        line = _offset_to_line(line_starts, match.start())
        _expand_rust_use(raw_use, line, result.imports)

    for match in RUST_MOD_RE.finditer(masked):
        mod_name = match.group("name")
        result.imports.append(
            ParsedImport(
                source=f"self::{mod_name}",
                imported_name=mod_name,
                alias=mod_name,
                line=_offset_to_line(line_starts, match.start()),
            )
        )

    for match in RUST_TYPE_DEF_RE.finditer(masked):
        name = match.group("name")
        kind = match.group("kind")
        start_line = _offset_to_line(line_starts, match.start("name"))
        next_brace = masked.find("{", match.end())
        next_semi = masked.find(";", match.end())
        if next_brace != -1 and (next_semi == -1 or next_brace < next_semi):
            close_idx = brace_pairs.get(next_brace, next_brace)
            sig_end = next_brace
        else:
            close_idx = next_semi if next_semi != -1 else match.end()
            sig_end = close_idx
        end_line = _offset_to_line(line_starts, close_idx)
        sig = _compact_whitespace(source[match.start() : sig_end].lstrip(";\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind=kind,
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=bool(match.group("pub")),
            )
        )
        if kind == "trait" and match.group("bounds"):
            for bound in _strip_angle_generics(match.group("bounds")).split("+"):
                clean = bound.strip()
                if clean and not clean.startswith("'"):
                    result.edges.append(ParsedEdge(name, clean.rsplit("::", 1)[-1], kind="inherits", line=start_line))

    impl_blocks: List[Tuple[int, int, str]] = []
    for match in RUST_IMPL_RE.finditer(masked):
        open_brace = match.end() - 1
        close_brace = brace_pairs.get(open_brace)
        if close_brace is None:
            continue
        target_type = match.group("target").rsplit("::", 1)[-1]
        impl_blocks.append((open_brace, close_brace, target_type))
        trait_name = match.group("trait")
        if trait_name:
            result.edges.append(
                ParsedEdge(
                    source_qualified_name=target_type,
                    target_name=trait_name.rsplit("::", 1)[-1],
                    kind="implements",
                    line=_offset_to_line(line_starts, match.start("target")),
                )
            )

    for match in RUST_FN_RE.finditer(masked):
        open_paren = match.end() - 1
        close_paren = _find_matching_paren(masked, open_paren)
        if close_paren == -1:
            continue
        brace_idx = masked.find("{", close_paren)
        semi_idx = masked.find(";", close_paren)
        if brace_idx == -1 or (semi_idx != -1 and semi_idx < brace_idx):
            continue
        close_brace = brace_pairs.get(brace_idx)
        if close_brace is None:
            continue
        name = match.group("name")
        pos = match.start("name")
        parent_type: Optional[str] = None
        for b_start, b_end, impl_target in impl_blocks:
            if b_start < pos < b_end:
                parent_type = impl_target
                break
        qname = f"{parent_type}.{name}" if parent_type else name
        kind = "method" if parent_type else "function"
        start_line = _offset_to_line(line_starts, pos)
        end_line = _offset_to_line(line_starts, close_brace)
        sig = _compact_whitespace(source[match.start() : brace_idx].lstrip(";\n "))
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=qname,
                kind=kind,
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                parent_qualified_name=parent_type,
                is_exported=bool(match.group("pub")),
            )
        )
        scopes.append(_ScopeSpan(pos, close_brace, qname, kind, brace_idx))


JAVA_KT_IMPORT_RE = re.compile(
    r"(?:^|[;\n])\s*import\s+(?:static\s+)?(?P<path>[A-Za-z_][\w.*]*)(?:\s+as\s+(?P<alias>[A-Za-z_]\w*))?\s*;?",
    re.MULTILINE,
)
JAVA_TYPE_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<mods>(?:(?:public|protected|private|abstract|final|static|sealed|non-sealed)\s+)*)"
    r"(?P<kind>class|interface|enum|record)\s+(?P<name>[A-Za-z_]\w*)(?:\s*<[^>]*>)?(?:\s*\([^)]*\))?"
    r"(?:\s+extends\s+(?P<extends>[^{]+?))?(?:\s+implements\s+(?P<implements>[^{]+?))?\s*\{",
    re.MULTILINE,
)
KT_TYPE_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<mods>(?:(?:public|protected|private|internal|abstract|open|sealed|data|value|inline|inner|enum|annotation|companion)\s+)*)"
    r"(?P<kind>class|interface|object)\s+(?P<name>[A-Za-z_]\w*)(?:\s*<[^>]*>)?(?:\s*\([^)]*\))?"
    r"(?:\s*:\s*(?P<supers>[^{\n]+))?\s*\{",
    re.MULTILINE,
)
JAVA_METHOD_RE = re.compile(
    r"(?:^|[;\n])[ \t]*(?P<mods>(?:(?:public|protected|private|static|final|abstract|synchronized|native|default)[ \t]+)*)"
    r"(?:<[^>\n]*>[ \t]+)?(?:[A-Za-z_][\w.<>\[\], ?]*?[ \t]+)(?P<name>[A-Za-z_]\w*)[ \t]*\(",
    re.MULTILINE,
)
JAVA_CTOR_RE = re.compile(
    r"(?:^|[;\n])[ \t]*(?P<mods>(?:(?:public|protected|private)[ \t]+)*)(?P<name>[A-Za-z_]\w*)[ \t]*\(",
    re.MULTILINE,
)
KT_FUN_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<mods>(?:(?:public|protected|private|internal|override|open|abstract|suspend|inline|infix|operator|tailrec)\s+)*)"
    r"fun\s+(?:<[^>]*>\s+)?(?:(?P<recv>[A-Za-z_][\w.]*)\.)?(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)
KT_NEXT_DECL_RE = re.compile(
    r"\n[ \t]*(?:(?:public|private|protected|internal|override|open|abstract|suspend|inline|infix|operator|tailrec)\s+)*(?:fun|class|interface|object|val|var)\b"
)


def _extract_java_kotlin(
    source: str,
    masked: str,
    language: str,
    source_lines: Sequence[str],
    line_starts: Sequence[int],
    brace_pairs: Dict[int, int],
    brace_depths: Sequence[int],
    result: ParseResult,
    scopes: List[_ScopeSpan],
) -> None:
    for match in JAVA_KT_IMPORT_RE.finditer(masked):
        path_text = match.group("path")
        leaf = path_text.rsplit(".", 1)[-1]
        alias = match.group("alias") or (None if leaf == "*" else leaf)
        result.imports.append(
            ParsedImport(
                source=path_text,
                imported_name=None if leaf == "*" else leaf,
                alias=alias,
                line=_offset_to_line(line_starts, match.start()),
            )
        )

    type_bodies: List[Tuple[int, int, str]] = []
    type_pattern = JAVA_TYPE_RE if language == "java" else KT_TYPE_RE
    for match in type_pattern.finditer(masked):
        open_brace = match.end() - 1
        close_brace = brace_pairs.get(open_brace)
        if close_brace is None:
            continue
        name = match.group("name")
        mods = match.group("mods") or ""
        raw_kind = match.group("kind")
        kind = "enum" if ("enum " in mods or raw_kind == "enum") else ("interface" if raw_kind == "interface" else "class")
        start_line = _offset_to_line(line_starts, match.start("name"))
        end_line = _offset_to_line(line_starts, close_brace)
        sig = _compact_whitespace(source[match.start() : open_brace].lstrip(";\n "))
        is_exported = "private " not in mods and "internal " not in mods
        result.symbols.append(
            ParsedSymbol(
                name=name,
                qualified_name=name,
                kind=kind,
                start_line=start_line,
                end_line=end_line,
                signature=sig,
                doc=_extract_leading_comment_doc(source_lines, start_line),
                is_exported=is_exported,
            )
        )
        scopes.append(_ScopeSpan(match.start("name"), close_brace, name, kind, open_brace))
        type_bodies.append((open_brace, close_brace, name))

        if language == "java":
            if match.group("extends"):
                for base in _strip_angle_generics(match.group("extends")).split(","):
                    clean = base.strip()
                    if clean:
                        result.edges.append(ParsedEdge(name, clean.rsplit(".", 1)[-1], kind="inherits", line=start_line))
            if match.group("implements"):
                for iface in _strip_angle_generics(match.group("implements")).split(","):
                    clean = iface.strip()
                    if clean:
                        result.edges.append(ParsedEdge(name, clean.rsplit(".", 1)[-1], kind="implements", line=start_line))
        else:
            if match.group("supers"):
                for sup in _strip_angle_generics(match.group("supers")).split(","):
                    clean = re.sub(r"\(.*\)", "", sup).strip()
                    if clean:
                        result.edges.append(ParsedEdge(name, clean.rsplit(".", 1)[-1], kind="inherits", line=start_line))

    if language == "java":
        for open_brace, close_brace, class_name in type_bodies:
            body_slice = masked[open_brace + 1 : close_brace]
            class_member_depth = brace_depths[open_brace] + 1
            seen_method_pos: Set[int] = set()

            for match in JAVA_CTOR_RE.finditer(body_slice):
                if match.group("name") != class_name:
                    continue
                abs_name_pos = open_brace + 1 + match.start("name")
                if brace_depths[abs_name_pos] != class_member_depth:
                    continue
                abs_open_paren = open_brace + 1 + match.end() - 1
                close_paren = _find_matching_paren(masked, abs_open_paren)
                if close_paren == -1 or close_paren >= close_brace:
                    continue
                method_brace = masked.find("{", close_paren, close_brace)
                semi_idx = masked.find(";", close_paren, close_brace)
                if method_brace == -1 or (semi_idx != -1 and semi_idx < method_brace):
                    continue
                method_close = brace_pairs.get(method_brace)
                if method_close is None or method_close > close_brace:
                    continue
                seen_method_pos.add(abs_name_pos)
                qname = f"{class_name}.{class_name}"
                start_line = _offset_to_line(line_starts, abs_name_pos)
                end_line = _offset_to_line(line_starts, method_close)
                abs_start = open_brace + 1 + match.start()
                sig = _compact_whitespace(source[abs_start:method_brace].lstrip(";\n "))
                mods = match.group("mods") or ""
                result.symbols.append(
                    ParsedSymbol(
                        name=class_name,
                        qualified_name=qname,
                        kind="method",
                        start_line=start_line,
                        end_line=end_line,
                        signature=sig,
                        doc=_extract_leading_comment_doc(source_lines, start_line),
                        parent_qualified_name=class_name,
                        is_exported="private " not in mods,
                    )
                )
                scopes.append(_ScopeSpan(abs_name_pos, method_close, qname, "method", method_brace))

            for match in JAVA_METHOD_RE.finditer(body_slice):
                name = match.group("name")
                if name in NON_CALL_KEYWORDS or name == class_name:
                    continue
                abs_name_pos = open_brace + 1 + match.start("name")
                if abs_name_pos in seen_method_pos or brace_depths[abs_name_pos] != class_member_depth:
                    continue
                abs_open_paren = open_brace + 1 + match.end() - 1
                close_paren = _find_matching_paren(masked, abs_open_paren)
                if close_paren == -1 or close_paren >= close_brace:
                    continue
                method_brace = masked.find("{", close_paren, close_brace)
                semi_idx = masked.find(";", close_paren, close_brace)
                if method_brace == -1 or (semi_idx != -1 and semi_idx < method_brace):
                    continue
                method_close = brace_pairs.get(method_brace)
                if method_close is None or method_close > close_brace:
                    continue
                qname = f"{class_name}.{name}"
                start_line = _offset_to_line(line_starts, abs_name_pos)
                end_line = _offset_to_line(line_starts, method_close)
                abs_start = open_brace + 1 + match.start()
                sig = _compact_whitespace(source[abs_start:method_brace].lstrip(";\n "))
                mods = match.group("mods") or ""
                result.symbols.append(
                    ParsedSymbol(
                        name=name,
                        qualified_name=qname,
                        kind="method",
                        start_line=start_line,
                        end_line=end_line,
                        signature=sig,
                        doc=_extract_leading_comment_doc(source_lines, start_line),
                        parent_qualified_name=class_name,
                        is_exported="private " not in mods,
                    )
                )
                scopes.append(_ScopeSpan(abs_name_pos, method_close, qname, "method", method_brace))
    else:
        for match in KT_FUN_RE.finditer(masked):
            name = match.group("name")
            pos = match.start("name")
            open_paren = match.end() - 1
            close_paren = _find_matching_paren(masked, open_paren)
            if close_paren == -1:
                continue
            parent_class: Optional[str] = None
            type_end = len(masked)
            for b_start, b_end, type_name in type_bodies:
                if b_start < pos < b_end:
                    parent_class = type_name
                    type_end = b_end
                    break
            next_decl_match = KT_NEXT_DECL_RE.search(masked, close_paren, type_end)
            search_limit = next_decl_match.start() if next_decl_match else type_end
            brace_idx = masked.find("{", close_paren, search_limit)
            eq_idx = masked.find("=", close_paren, search_limit)
            newline_idx = masked.find("\n", close_paren, search_limit)
            if eq_idx != -1 and (brace_idx == -1 or eq_idx < brace_idx) and (newline_idx == -1 or eq_idx < newline_idx + 80):
                close_idx = _find_statement_end(masked, eq_idx)
                sig_end = eq_idx
            elif brace_idx != -1:
                close_idx = brace_pairs.get(brace_idx, brace_idx)
                sig_end = brace_idx
            else:
                close_idx = newline_idx if newline_idx != -1 else close_paren
                sig_end = close_idx
            recv = match.group("recv")
            parent = parent_class or recv
            qname = f"{parent}.{name}" if parent else name
            kind = "method" if parent else "function"
            start_line = _offset_to_line(line_starts, pos)
            end_line = _offset_to_line(line_starts, close_idx)
            sig = _compact_whitespace(source[match.start() : sig_end].lstrip(";\n "))
            mods = match.group("mods") or ""
            result.symbols.append(
                ParsedSymbol(
                    name=name,
                    qualified_name=qname,
                    kind=kind,
                    start_line=start_line,
                    end_line=end_line,
                    signature=sig,
                    doc=_extract_leading_comment_doc(source_lines, start_line),
                    parent_qualified_name=parent,
                    is_exported="private " not in mods and "internal " not in mods,
                )
            )
            scopes.append(_ScopeSpan(pos, close_idx, qname, kind, sig_end))


SHELL_FUNC_RE = re.compile(r"^\s*(?:function\s+)?(?P<name>[A-Za-z_][\w-]*)\s*\(\s*\)\s*\{?")
SHELL_FUNC_ALT_RE = re.compile(r"^\s*function\s+(?P<name>[A-Za-z_][\w-]*)\s*\{")
RUBY_DEF_RE = re.compile(r"^\s*(?P<kind>class|module|def)\s+(?:self\.)?(?P<name>[A-Za-z_][\w:!?=]*)")
C_DEF_RE = re.compile(r"^\s*(?:[A-Za-z_][\w:*\s&<>]+?\s+)?(?P<name>[A-Za-z_]\w*(?:::[A-Za-z_~]\w*)?)\s*\([^;]*\)\s*(?:const\s*)?\{")
C_STRUCT_RE = re.compile(r"^\s*(?:typedef\s+)?(?P<kind>struct|class|enum)(?:\s+(?:class|struct))?\s+(?P<name>[A-Za-z_]\w*)")


def _parse_generic(source: str, language: str) -> ParseResult:
    result = ParseResult(language=language)
    raw_lines = [line.rstrip("\r") for line in source.split("\n")]
    scan_lines = (
        [line.rstrip("\r") for line in mask_comments_and_strings(source, language).split("\n")]
        if language in ("c", "cpp")
        else raw_lines
    )
    in_ruby_block_comment = False
    for line_no, (line, raw_line) in enumerate(zip(scan_lines, raw_lines), start=1):
        if language == "shell":
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            match = SHELL_FUNC_RE.match(line) or SHELL_FUNC_ALT_RE.match(line)
            if match:
                name = match.group("name")
                result.symbols.append(
                    ParsedSymbol(
                        name=name,
                        qualified_name=name,
                        kind="function",
                        start_line=line_no,
                        end_line=line_no,
                        signature=_compact_whitespace(raw_line),
                        is_exported=not name.startswith("_"),
                    )
                )
        elif language == "ruby":
            if line.startswith("=begin"):
                in_ruby_block_comment = True
                continue
            if in_ruby_block_comment:
                if line.startswith("=end"):
                    in_ruby_block_comment = False
                continue
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            match = RUBY_DEF_RE.match(line)
            if match:
                raw_kind = match.group("kind")
                kind = "class" if raw_kind in ("class", "module") else "function"
                name = match.group("name")
                result.symbols.append(
                    ParsedSymbol(
                        name=name,
                        qualified_name=name,
                        kind=kind,
                        start_line=line_no,
                        end_line=line_no,
                        signature=_compact_whitespace(raw_line),
                        is_exported=not name.startswith("_"),
                    )
                )
        elif language in ("c", "cpp"):
            struct_match = C_STRUCT_RE.match(line)
            if struct_match and "(" not in line:
                name = struct_match.group("name")
                result.symbols.append(
                    ParsedSymbol(
                        name=name,
                        qualified_name=name,
                        kind=struct_match.group("kind"),
                        start_line=line_no,
                        end_line=line_no,
                        signature=_compact_whitespace(raw_line),
                    )
                )
                continue
            func_match = C_DEF_RE.match(line)
            if func_match:
                raw_name = func_match.group("name")
                leaf_name = raw_name.rsplit("::", 1)[-1]
                if leaf_name not in NON_CALL_KEYWORDS:
                    result.symbols.append(
                        ParsedSymbol(
                            name=leaf_name,
                            qualified_name=raw_name,
                            kind="function",
                            start_line=line_no,
                            end_line=line_no,
                            signature=_compact_whitespace(raw_line.rstrip("{").strip()),
                        )
                    )
    return result
