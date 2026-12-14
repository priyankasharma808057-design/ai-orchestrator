"""AST Repo-Map: a compact outline of a project's code (classes, functions, types with line
ranges) that the Guide and workers get instead of whole files ("Context Diet").

Parsing uses tree-sitter with grammars bundled as wheels (tree-sitter-python, -javascript,
-typescript, -rust, -go), so it works offline. Any language without a grammar, or a machine
where tree-sitter can't load, falls back to a line-based regex outline. Files are ranked by
how often other files mention their symbols, so the most central code survives truncation.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "out", "target", ".next", ".nuxt", ".venv", "venv",
    "env", "__pycache__", ".pytest_cache", ".mypy_cache", ".orchestrator", ".idea", ".vscode", "coverage", "vendor",
    ".turbo", ".cache", "bin", "obj",
}
MAX_FILE_BYTES = 400_000
MAX_FILES = 3000
DEFAULT_BUDGET = 6000

EXT_LANG = {
    ".py": "python", ".pyw": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
    ".rs": "rust", ".go": "go",
    # outline by regex only
    ".java": "java", ".cs": "csharp", ".kt": "kotlin", ".php": "php", ".rb": "ruby", ".swift": "swift",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp", ".vue": "javascript", ".svelte": "javascript",
}

# Node types that define something worth listing, per grammar.
DEFS: dict[str, dict[str, str]] = {
    "python": {"class_definition": "class", "function_definition": "def"},
    "javascript": {"class_declaration": "class", "function_declaration": "function", "method_definition": "method",
                   "generator_function_declaration": "function"},
    "typescript": {"class_declaration": "class", "abstract_class_declaration": "class",
                   "function_declaration": "function", "method_definition": "method",
                   "interface_declaration": "interface", "type_alias_declaration": "type",
                   "enum_declaration": "enum", "method_signature": "method"},
    "rust": {"function_item": "fn", "struct_item": "struct", "enum_item": "enum", "trait_item": "trait",
             "impl_item": "impl", "mod_item": "mod", "function_signature_item": "fn"},
    "go": {"function_declaration": "func", "method_declaration": "func", "type_spec": "type"},
}
DEFS["tsx"] = DEFS["typescript"]

REGEX_DEFS = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:public\s+|private\s+|protected\s+|internal\s+|static\s+|abstract\s+|"
    r"final\s+|async\s+|pub(?:\([^)]*\))?\s+)*"
    r"(class|interface|struct|enum|trait|def|fn|func|function|module|object|record|type)\s+([A-Za-z_][\w]*)",
)
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


@dataclass
class Symbol:
    kind: str
    name: str
    line: int
    end: int
    signature: str
    depth: int = 0


@dataclass
class FileOutline:
    path: str
    language: str
    symbols: list[Symbol] = field(default_factory=list)
    mtime: float = 0.0
    size: int = 0
    idents: frozenset[str] = frozenset()
    parser: str = "regex"


# ---------------------------------------------------------------------------
# Grammar loading
# ---------------------------------------------------------------------------

_parsers: dict[str, object | None] = {}
_lock = threading.Lock()


def _load_language(lang: str):
    from tree_sitter import Language  # noqa: PLC0415 - optional dependency

    if lang == "python":
        import tree_sitter_python as mod
        return Language(mod.language())
    if lang == "javascript":
        import tree_sitter_javascript as mod
        return Language(mod.language())
    if lang in ("typescript", "tsx"):
        import tree_sitter_typescript as mod
        return Language(mod.language_tsx() if lang == "tsx" else mod.language_typescript())
    if lang == "rust":
        import tree_sitter_rust as mod
        return Language(mod.language())
    if lang == "go":
        import tree_sitter_go as mod
        return Language(mod.language())
    raise LookupError(lang)


def parser_for(lang: str):
    """A cached tree-sitter parser, or None when the grammar isn't available."""
    if lang not in DEFS:
        return None
    with _lock:
        if lang not in _parsers:
            try:
                from tree_sitter import Parser  # noqa: PLC0415

                _parsers[lang] = Parser(_load_language(lang))
            except Exception:  # missing wheel, ABI mismatch... fall back to regex
                _parsers[lang] = None
        return _parsers[lang]


def tree_sitter_available() -> dict[str, bool]:
    return {lang: parser_for(lang) is not None for lang in ("python", "javascript", "typescript", "rust", "go")}


# ---------------------------------------------------------------------------
# Outlining
# ---------------------------------------------------------------------------

def _first_line(src: bytes, node) -> str:
    text = src[node.start_byte:node.end_byte].split(b"\n", 1)[0].decode("utf-8", "replace").strip()
    text = text.rstrip("{:").strip()
    return text[:160]


def _name_of(node, src: bytes) -> str | None:
    for fieldname in ("name", "type"):
        child = node.child_by_field_name(fieldname)
        if child is not None:
            return src[child.start_byte:child.end_byte].decode("utf-8", "replace")[:80]
    return None


def _outline_tree(src: bytes, lang: str, parser) -> list[Symbol]:
    tree = parser.parse(src)
    kinds = DEFS[lang]
    out: list[Symbol] = []

    def walk(node, depth: int) -> None:
        for child in node.children:
            kind = kinds.get(child.type)
            next_depth = depth
            if kind:
                name = _name_of(child, src)
                if name:
                    out.append(Symbol(kind, name, child.start_point[0] + 1, child.end_point[0] + 1,
                                      _first_line(src, child), depth))
                    next_depth = depth + 1
            elif child.type in ("lexical_declaration", "variable_declaration") and lang in ("javascript", "typescript", "tsx"):
                # `export const Foo = () => ...` components and helpers
                for decl in child.children:
                    if decl.type != "variable_declarator":
                        continue
                    value = decl.child_by_field_name("value")
                    name = _name_of(decl, src)
                    if name and value is not None and value.type in ("arrow_function", "function_expression", "function",
                                                                     "class", "call_expression") and depth == 0:
                        out.append(Symbol("const", name, child.start_point[0] + 1, child.end_point[0] + 1,
                                          _first_line(src, child), depth))
            if depth < 3:
                walk(child, next_depth)

    walk(tree.root_node, 0)
    return out


def _outline_regex(text: str) -> list[Symbol]:
    out: list[Symbol] = []
    for i, line in enumerate(text.splitlines(), 1):
        m = REGEX_DEFS.match(line)
        if m:
            indent = len(line) - len(line.lstrip())
            out.append(Symbol(m.group(1), m.group(2), i, i, line.strip().rstrip("{:").strip()[:160],
                              min(indent // 4, 3)))
    return out


def outline_file(path: Path, rel: str) -> FileOutline | None:
    lang = EXT_LANG.get(path.suffix.lower())
    if lang is None:
        return None
    try:
        st = path.stat()
        if st.st_size > MAX_FILE_BYTES:
            return None
        src = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in src[:4096]:
        return None
    text = src.decode("utf-8", "replace")
    parser = parser_for(lang)
    symbols: list[Symbol] | None = None
    used = "regex"
    if parser is not None:
        try:
            symbols = _outline_tree(src, lang, parser)
            used = "tree-sitter"
        except Exception:
            symbols = None
    if symbols is None:
        symbols = _outline_regex(text)
    return FileOutline(path=rel, language=lang, symbols=symbols, mtime=st.st_mtime, size=st.st_size,
                       idents=frozenset(IDENT.findall(text)), parser=used)


# ---------------------------------------------------------------------------
# Repo map
# ---------------------------------------------------------------------------

def iter_code_files(root: Path, limit: int = MAX_FILES):
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.suffix.lower() in EXT_LANG and not p.is_symlink():
                yield p
                count += 1
                if count >= limit:
                    return


class RepoMap:
    """Caches outlines per file (by mtime and size) so repeated maps of a big repo stay fast."""

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, FileOutline]] = {}
        self._lock = threading.Lock()

    def invalidate(self, project_root: str) -> None:
        with self._lock:
            self._cache.pop(os.path.realpath(project_root), None)

    def outlines(self, project_root: str) -> list[FileOutline]:
        root = Path(os.path.realpath(project_root))
        with self._lock:
            cache = self._cache.setdefault(str(root), {})
        fresh: dict[str, FileOutline] = {}
        for p in iter_code_files(root):
            rel = p.relative_to(root).as_posix()
            try:
                st = p.stat()
            except OSError:
                continue
            old = cache.get(rel)
            if old and old.mtime == st.st_mtime and old.size == st.st_size:
                fresh[rel] = old
                continue
            outline = outline_file(p, rel)
            if outline is not None:
                fresh[rel] = outline
        with self._lock:
            self._cache[str(root)] = fresh
        return list(fresh.values())

    @staticmethod
    def rank(outlines: list[FileOutline]) -> dict[str, float]:
        """Score each file by how many other files mention its symbols (a cheap reference graph)."""
        defined: dict[str, set[str]] = {}
        for o in outlines:
            for s in o.symbols:
                if len(s.name) >= 3:
                    defined.setdefault(s.name, set()).add(o.path)
        scores = {o.path: 0.0 for o in outlines}
        for o in outlines:
            for ident in o.idents:
                owners = defined.get(ident)
                if not owners or o.path in owners:
                    continue
                for owner in owners:
                    scores[owner] += 1.0 / len(owners)
        for o in outlines:
            scores[o.path] += min(len(o.symbols), 20) * 0.05
        return scores

    @staticmethod
    def related(outlines: list[FileOutline], files: list[str]) -> list[str]:
        """The given files plus the files that define symbols they use (one hop)."""
        by_path = {o.path: o for o in outlines}
        wanted = [f.replace("\\", "/").lstrip("./") for f in files]
        out = [f for f in wanted if f in by_path]
        defined: dict[str, str] = {}
        for o in outlines:
            for s in o.symbols:
                defined.setdefault(s.name, o.path)
        for f in list(out):
            for ident in by_path[f].idents:
                owner = defined.get(ident)
                if owner and owner not in out:
                    out.append(owner)
        return out

    @staticmethod
    def render(outlines: list[FileOutline], order: list[str], budget: int) -> str:
        by_path = {o.path: o for o in outlines}
        parts: list[str] = []
        used = 0
        omitted = 0
        for path in order:
            o = by_path.get(path)
            if o is None:
                continue
            lines = [f"{path}:"]
            for s in o.symbols[:60]:
                span = f"L{s.line}" if s.end == s.line else f"L{s.line}-{s.end}"
                lines.append(f"{'  ' * (s.depth + 1)}{s.signature}  ({span})")
            if len(o.symbols) > 60:
                lines.append(f"  … {len(o.symbols) - 60} more")
            block = "\n".join(lines)
            if used + len(block) + 1 > budget:
                omitted += 1
                continue
            parts.append(block)
            used += len(block) + 1
        if omitted:
            parts.append(f"(… {omitted} more files not shown)")
        return "\n".join(parts)

    def repo_map(self, project_root: str, files: list[str] | None = None, budget: int = DEFAULT_BUDGET) -> str:
        outlines = self.outlines(project_root)
        if not outlines:
            return ""
        if files:
            order = self.related(outlines, files)
            if order:
                return self.render(outlines, order, budget)
            budget //= 2  # new or non-code files: give a smaller whole-repo overview instead
        scores = self.rank(outlines)
        order = sorted(scores, key=lambda p: (-scores[p], p))
        return self.render(outlines, order, budget)

    def symbols(self, project_root: str, query: str, limit: int = 50) -> list[dict]:
        q = query.lower()
        hits = []
        for o in self.outlines(project_root):
            for s in o.symbols:
                if q in s.name.lower():
                    hits.append({"path": o.path, "name": s.name, "kind": s.kind, "line": s.line, "end": s.end,
                                 "signature": s.signature})
        hits.sort(key=lambda h: (h["name"].lower() != q, len(h["name"]), h["path"]))
        return hits[:limit]


ContextFn = Callable[[str, list[str] | None], str]
