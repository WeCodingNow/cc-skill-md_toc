#!/usr/bin/env python3
"""
Check that a markdown file's table of contents lists every heading.

A file needs a ToC when it has an H1 and at least MIN_HEADINGS headings
below it. The ToC is the list of `[text](#anchor)` links between the first
H1 and the next heading. It links every heading of the file, the first H1
itself first, nested by heading level, one `-` bullet per heading, in
document order. Anchors are GitLab slugs of the heading text.

That is the list Markdown All in One, the VS Code extension, writes when it
updates a ToC on save: it rewrites any top-level list whose first item is a
link to a heading anchor with its own rendering of all the headings. The
checker therefore compares the list against that rendering, not against an
arbitrary list that links the same headings. Headings are found the way the
extension finds them: ATX and setext headings outside the YAML frontmatter,
fenced code blocks and HTML comments, with `<!-- omit in toc -->` (or
`<!-- omit from toc -->`) on the line before a heading, or at the end of it,
leaving the heading out of the list.

A file opts out with `toc: false` in its YAML frontmatter or an
`<!-- toc: off -->` comment anywhere in it. A project opts files out
without touching them through `.claude/md-toc-blacklist.txt`: the checker
looks for that file in the checked file's directory and its ancestors, and
the nearest one it finds lists glob patterns, one per line, relative to the
directory holding `.claude/`; a pattern without a `/` also matches the
file's name alone. Blank lines and lines starting with `#` are ignored.

The two hook modes split the work between a Claude Code session's tool
calls and the end of its turn, so the agent hears about a file once, after
it has finished editing, and not after each edit along the way. `--hook`
runs on PostToolUse and only notes which .md file the call wrote, in a
per-session file under the temp directory. `--stop-hook` runs on Stop,
checks every file noted for the session, and answers with one `block`
decision listing the problems of every file that fails. When the turn is
already the continuation a Stop hook asked for, the check does not block
again: it reports what is still wrong to the user and lets the turn end.

Usage:
  check_toc.py FILE...        report on each file; exit 1 if any fails
  check_toc.py --print FILE   print the ToC list FILE should carry
  check_toc.py --hook         PostToolUse hook: read the tool call as JSON
                              on stdin and note the .md file it wrote
  check_toc.py --stop-hook    Stop hook: check the files noted for the
                              session and answer with a `block` decision
                              that tells the agent what to fix
"""

from __future__ import annotations

import html
import json
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import zip_longest
from pathlib import Path

# Headings below the first H1 from which a ToC is required.
MIN_HEADINGS = 3

# The per-project list of files the checker leaves alone, relative to the
# directory that holds it; the nearest one above the checked file applies.
BLACKLIST = Path(".claude") / "md-toc-blacklist.txt"

# Each nesting level of the ToC list is indented by this many spaces.
INDENT = "  "

OPT_OUT_COMMENT = re.compile(r"<!--\s*toc:\s*(off|false|no|none)\s*-->", re.I)
OPT_OUT_FRONTMATTER = re.compile(r"^toc:\s*(false|off|no|none)\s*$", re.I | re.M)

# What a document is reduced to before its headings are read. Each pattern
# is matched against the whole text and its match is replaced by line breaks
# alone, so line numbers stay those of the file.
FRONTMATTER = re.compile(r"\A---.+?\n---(?=[ \t]*\n)", re.S)
HTML_COMMENT_BLOCK = re.compile(r"^( {0,3})<!--([\s\S]*?)-->[^\n]*$", re.M)
FENCED_CODE_BLOCK = re.compile(
    r"^ {0,3}(?P<fence>(?P<char>[`~])(?P=char){2,})[^`\n]*$[\s\S]*?^ {0,3}(?P=fence)(?P=char)* *$",
    re.M,
)
OMIT_WORDS = re.compile(r"omit (?:in|from) toc")
OMIT_COMMENT_LINE = re.compile(r"^<!-- omit (?:in|from) toc -->$")
OMIT_COMMENT_SUFFIX = re.compile(r"<!-- omit (?:in|from) toc -->$")

ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?=[ \t]|$)(.*)$")
CLOSING_HASHES = re.compile(r"[ \t]+#+[ \t]*$")
SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
SETEXT_TEXT = re.compile(r"^ {0,3}[^ \t\f\v]")
NOT_SETEXT_TEXT = (
    re.compile(r"^ {0,3}#{1,6}(?: |\t|$)"),
    re.compile(r"^ {0,3}(?:[*+-]|\d{1,9}(?:\.|\)))(?: |\t|$)"),
    re.compile(r"^ {0,3}>"),
    re.compile(r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})[ \t]*$"),
)

# A ToC item is a list item that holds one link to an anchor and nothing else.
TOC_ITEM = re.compile(r"^( *)([-*+]|\d+[.)])[ \t]+\[(?:\\.|[^\]\\])*\]\(#([^)\s]*)\)[ \t]*$")

# The characters a heading's anchor keeps: letters, marks, decimal and letter
# numbers, connector punctuation (the underscore among them), hyphen, space.
SLUG_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lm", "Lo", "Mn", "Mc", "Me", "Nd", "Nl", "Pc"})

# The GitLab tier badge some headings end with, which the anchor omits.
TIER_BADGE = re.compile(r"[ \t\r\n\f\v]*\**\((?:core|starter|premium|ultimate)(?:[ \t\r\n\f\v]+only)?\)\**")

# The characters the ToC text of a heading escapes with a backslash.
TOC_TEXT_ESCAPE = re.compile(r"[&*<>\[\\\]_`]")

ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
BACKTICK_RUN = re.compile(r"`+")
ENTITY = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\x00-\x20]*)>")
EMAIL_AUTOLINK = re.compile(
    r"<([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)>"
)
_ATTRIBUTE = (
    r"(?:\s+[A-Za-z_:][A-Za-z0-9:._-]*"
    r"(?:\s*=\s*(?:[^\"'=<>`\x00-\x20]+|'[^']*'|\"[^\"]*\"))?)"
)
INLINE_HTML = re.compile(
    rf"<[A-Za-z][A-Za-z0-9\-]*{_ATTRIBUTE}*\s*/?>"
    r"|</[A-Za-z][A-Za-z0-9\-]*\s*>"
    r"|<!---->|<!--(?:-?[^>-])(?:-?[^-])*-->"
    r"|<[?][\s\S]*?[?]>"
    r"|<![A-Z]+\s+[^>]*>"
    r"|<!\[CDATA\[[\s\S]*?\]\]>"
)
LINK_TAIL = re.compile(
    r"""\(\s*(?:<(?:[^<>\n\\]|\\.)*>|(?:[^\s()\\]|\\.|\((?:[^\s()\\]|\\.)*\))*)"""
    r"""(?:\s+(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\((?:[^()\\]|\\.)*\)))?\s*\)"""
)


@dataclass
class Heading:
    level: int
    # The heading's text as written, without the `#` markers.
    text: str
    anchor: str
    line: int
    # False for a heading marked `<!-- omit in toc -->`.
    in_toc: bool = True


@dataclass
class TocItem:
    line: int
    marker: str
    # The number of spaces the item is indented by.
    indent: int
    anchor: str


@dataclass
class Run:
    """
    A run of `*` or `_` characters in inline text, and what the emphasis
    pairing made of it.
    """

    char: str
    count: int
    can_open: bool
    can_close: bool
    original: int
    # Characters of the run that closed an emphasis before the run's
    # unmatched remainder, and that opened one after it.
    closed: int = 0
    opened: int = 0


def is_punctuation(char: str) -> bool:
    return char in ASCII_PUNCTUATION or unicodedata.category(char).startswith("P")


def char_at(source: str, index: int) -> str:
    """The character at `index`, a space beyond either end of `source`."""
    return source[index] if 0 <= index < len(source) else " "


def flanking(before: str, after: str) -> tuple[bool, bool]:
    """
    Whether a delimiter run between the characters `before` and `after` is
    left-flanking and right-flanking.
    """
    left = not after.isspace() and (
        not is_punctuation(after) or before.isspace() or is_punctuation(before)
    )
    right = not before.isspace() and (
        not is_punctuation(before) or after.isspace() or is_punctuation(after)
    )
    return left, right


def delimiter_run(source: str, start: int, end: int) -> Run:
    """
    The run `source[start:end]` of one delimiter character, with whether it
    can open or close emphasis by the CommonMark flanking rules.
    """
    before, after = char_at(source, start - 1), char_at(source, end)
    left, right = flanking(before, after)
    char = source[start]
    if char == "_":
        can_open = left and (not right or is_punctuation(before))
        can_close = right and (not left or is_punctuation(after))
    else:
        can_open, can_close = left, right
    return Run(char, end - start, can_open, can_close, end - start)


def blocked_by_rule_of_three(opener: Run, closer: Run) -> bool:
    """
    Whether the CommonMark "multiple of 3" rule keeps `closer` from closing
    `opener`: when either run can both open and close, their original
    lengths must not sum to a multiple of 3 unless both are multiples of 3.
    """
    if not (opener.can_close or closer.can_open):
        return False
    if (opener.original + closer.original) % 3 != 0:
        return False
    return not (opener.original % 3 == 0 and closer.original % 3 == 0)


def find_opener(openers: list[Run], closer: Run) -> int | None:
    """The index of the innermost opener `closer` can close, or `None`."""
    for index in range(len(openers) - 1, -1, -1):
        opener = openers[index]
        if opener.char == closer.char and not blocked_by_rule_of_three(opener, closer):
            return index
    return None


def close_emphasis(openers: list[Run], closer: Run) -> None:
    """
    Pair `closer` with the openers it closes, innermost first, consuming two
    characters of each when both runs have two and one otherwise. Openers
    nested inside a matched one can no longer match.
    """
    while closer.count:
        index = find_opener(openers, closer)
        if index is None:
            return
        opener = openers[index]
        take = 2 if opener.count >= 2 and closer.count >= 2 else 1
        opener.count -= take
        opener.opened += take
        closer.count -= take
        closer.closed += take
        del openers[index + 1 :]
        if not opener.count:
            openers.pop(index)


def pair_emphasis(runs: list[Run]) -> None:
    """
    Match closing delimiter runs with the nearest opening run of the same
    character, as the CommonMark emphasis algorithm does; what stays
    unmatched is plain text.
    """
    openers: list[Run] = []
    for run in runs:
        if run.can_close:
            close_emphasis(openers, run)
        if run.can_open and run.count:
            openers.append(run)


def backtick_run_length(source: str, start: int) -> int:
    """The number of consecutive backticks at `start`."""
    end = start
    while end < len(source) and source[end] == "`":
        end += 1
    return end - start


def closing_backticks(source: str, start: int, length: int) -> int | None:
    """
    The index of the first backtick run of exactly `length` characters at or
    after `start`, or `None`.
    """
    for run in BACKTICK_RUN.finditer(source, start):
        if len(run.group()) == length:
            return run.start()
    return None


def code_span(source: str, start: int) -> tuple[int, str, str] | None:
    """
    The code span that opens at the backtick run at `start`: the index after
    it, its backtick markup and its content; `None` when the run has no
    closing run of the same length.
    """
    length = backtick_run_length(source, start)
    close = closing_backticks(source, start + length, length)
    if close is None:
        return None
    content = source[start + length : close].replace("\n", " ")
    if content.startswith(" ") and content.endswith(" ") and content.strip(" "):
        content = content[1:-1]
    return close + length, "`" * length, content


def skip_unit(source: str, index: int) -> int:
    """
    The index after the backslash escape, code span or single character
    that starts at `index`.
    """
    char = source[index]
    if char == "\\":
        return index + 2
    if char == "`":
        span = code_span(source, index)
        return span[0] if span else index + backtick_run_length(source, index)
    return index + 1


def link_label_end(source: str, start: int) -> int | None:
    """
    The index of the `]` that closes the `[` at `start`, skipping escapes,
    code spans and nested brackets; `None` when it never closes.
    """
    depth = 0
    index = start
    while index < len(source):
        char = source[index]
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index = skip_unit(source, index)
    return None


def inline_link(source: str, start: int) -> tuple[int, int, int] | None:
    """
    For the `[` at `start`: the label's start and end and the index after
    the `(destination)` that follows it, when it is an inline link.
    """
    label_end = link_label_end(source, start)
    if label_end is None:
        return None
    tail = LINK_TAIL.match(source, label_end + 1)
    if tail is None:
        return None
    return start + 1, label_end, tail.end()


InlineStep = tuple[int, list]


def escape_rule(source: str, index: int) -> InlineStep | None:
    """A backslash before ASCII punctuation: the punctuation as plain text."""
    following = char_at(source, index + 1)
    if following in ASCII_PUNCTUATION:
        return index + 2, [("text", following)]
    return None


def backtick_rule(source: str, index: int) -> InlineStep:
    """A code span, or the backtick run as plain text when nothing closes it."""
    span = code_span(source, index)
    if span:
        return span[0], [("code", span[1], span[2])]
    length = backtick_run_length(source, index)
    return index + length, [("text", "`" * length)]


def entity_rule(source: str, index: int) -> InlineStep | None:
    """A character reference such as `&amp;`: the character it stands for."""
    entity = ENTITY.match(source, index)
    if entity is None:
        return None
    decoded = html.unescape(entity.group())
    if decoded == entity.group():
        return None
    return entity.end(), [("text", decoded)]


def angle_rule(source: str, index: int) -> InlineStep | None:
    """An autolink, whose URL is plain text, or inline HTML, which vanishes."""
    autolink = AUTOLINK.match(source, index) or EMAIL_AUTOLINK.match(source, index)
    if autolink:
        return autolink.end(), [("text", autolink.group(1))]
    inline_html = INLINE_HTML.match(source, index)
    return (inline_html.end(), []) if inline_html else None


def image_rule(source: str, index: int) -> InlineStep | None:
    """An inline image, which vanishes with its alt text."""
    image = inline_link(source, index + 1) if source.startswith("![", index) else None
    return (image[2], []) if image else None


def link_rule(source: str, index: int) -> InlineStep | None:
    """An inline link: the parts of its label."""
    link = inline_link(source, index)
    return (link[2], parse_inline(source[link[0] : link[1]])) if link else None


def delimiter_rule(source: str, index: int) -> InlineStep:
    """A run of `*` or `_`, left for the emphasis pairing to settle."""
    end = index
    while end < len(source) and source[end] == source[index]:
        end += 1
    return end, [delimiter_run(source, index, end)]


# The inline construct each character can start; a rule that returns `None`
# leaves the character as plain text.
INLINE_RULES = {
    "\\": escape_rule,
    "`": backtick_rule,
    "&": entity_rule,
    "<": angle_rule,
    "!": image_rule,
    "[": link_rule,
    "*": delimiter_rule,
    "_": delimiter_rule,
}


def resolve_run(run: Run) -> list[tuple[str, ...]]:
    """
    The parts a paired delimiter run stands for: the characters that closed
    an emphasis, the unmatched remainder as plain text, the characters that
    opened one.
    """
    parts: list[tuple[str, ...]] = []
    if run.closed:
        parts.append(("mark", run.char * run.closed))
    if run.count:
        parts.append(("text", run.char * run.count))
    if run.opened:
        parts.append(("mark", run.char * run.opened))
    return parts


def settle_emphasis(parts: list) -> list[tuple[str, ...]]:
    """
    Pair the delimiter runs among `parts` and replace each by the parts it
    stands for.
    """
    pair_emphasis([part for part in parts if isinstance(part, Run)])
    settled: list[tuple[str, ...]] = []
    for part in parts:
        settled.extend(resolve_run(part) if isinstance(part, Run) else [part])
    return settled


def parse_inline(source: str) -> list[tuple[str, ...]]:
    """
    The text of a heading as the parts the ToC and the anchor are made of:
    `("text", s)` for literal text, `("code", markup, content)` for a code
    span and `("mark", s)` for the characters of an emphasis. Links keep
    their label's parts, images and inline HTML vanish. Emphasis follows
    the CommonMark rules markdown-it implements.
    """
    parts: list = []
    index = 0
    while index < len(source):
        rule = INLINE_RULES.get(source[index])
        step = rule(source, index) if rule else None
        if step is None:
            parts.append(("text", source[index]))
            index += 1
        else:
            index, produced = step
            parts.extend(produced)
    return settle_emphasis(parts)


def plain_text(text: str) -> str:
    """
    The heading's text as rendered, without markup: code span contents
    kept, images and inline HTML dropped.
    """
    return "".join(
        part[2] if part[0] == "code" else part[1] if part[0] == "text" else ""
        for part in parse_inline(text)
    )


def slug(text: str) -> str:
    """
    The anchor GitLab gives a heading, as Markdown All in One computes it in
    its `gitlab` slug mode: the heading's plain text is trimmed and
    lowercased, loses GitLab tier badges such as `(premium only)` and every
    character that is not a letter, mark, number, connector punctuation,
    hyphen or space, has its spaces turned into hyphens, and has runs of
    hyphens collapsed to one. A heading of digits alone becomes `anchor-`
    followed by the digits.
    """
    lowered = TIER_BADGE.sub("", plain_text(text).strip(" \t\r\n\f\v").lower())
    kept = "".join(
        char for char in lowered if char in "- " or unicodedata.category(char) in SLUG_CATEGORIES
    )
    anchor = re.sub(r"-+", "-", kept.replace(" ", "-"))
    return f"anchor-{anchor}" if anchor.isascii() and anchor.isdigit() else anchor


def toc_text(text: str) -> str:
    """
    The link text a ToC item carries for a heading, as Markdown All in One
    writes it: code spans and emphasis markers stay, link labels stay
    without the link, images and inline HTML vanish, and the characters
    `& * < > [ \\ ] _` and the backtick are escaped with a backslash in
    plain text.
    """
    out = []
    for part in parse_inline(text):
        if part[0] == "text":
            out.append(TOC_TEXT_ESCAPE.sub(r"\\\g<0>", part[1]))
        elif part[0] == "code":
            out.append(part[1] + part[2] + part[1])
        else:
            out.append(part[1])
    return "".join(out)


def frontmatter(text: str) -> str:
    """The YAML frontmatter of a file, empty when it has none."""
    match = FRONTMATTER.match(text)
    return match.group() if match else ""


def opted_out(text: str) -> bool:
    return bool(OPT_OUT_FRONTMATTER.search(frontmatter(text)) or OPT_OUT_COMMENT.search(text))


def blacklist_patterns(path: Path) -> tuple[Path, list[str]] | None:
    """
    The directory whose `.claude/md-toc-blacklist.txt` is the nearest one
    above `path`, with the patterns that file lists; `None` when no ancestor
    has one.
    """
    for root in path.resolve().parents:
        listing = root / BLACKLIST
        if not listing.is_file():
            continue
        patterns = []
        for line in listing.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                patterns.append(line)
        return root, patterns
    return None


def blacklisted(path: Path) -> bool:
    """
    Whether the nearest `.claude/md-toc-blacklist.txt` above `path` lists
    it. A pattern is matched against the path relative to the directory
    holding `.claude/`, with `*` crossing directory separators; a pattern
    without a `/` is matched against the file's name as well.
    """
    found = blacklist_patterns(path)
    if found is None:
        return False
    root, patterns = found
    relative = path.resolve().relative_to(root).as_posix()
    return any(
        fnmatchcase(relative, pattern)
        or ("/" not in pattern and fnmatchcase(path.name, pattern))
        for pattern in patterns
    )


def line_breaks_only(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", "", match.group())


def keep_omit_comment(match: re.Match[str]) -> str:
    """
    An HTML comment block left as it is when it is an unindented
    `omit in toc` marker, and blanked otherwise.
    """
    if not match.group(1) and OMIT_WORDS.search(match.group(2)):
        return match.group()
    return line_breaks_only(match)


def is_setext_text(line: str, underline: str) -> bool:
    """Whether `line`, followed by `underline`, is the text of a setext heading."""
    if not (SETEXT_UNDERLINE.match(underline) and SETEXT_TEXT.match(line)):
        return False
    return not any(pattern.match(line) for pattern in NOT_SETEXT_TEXT)


def setext_to_atx(lines: list[str]) -> None:
    """
    Rewrite each setext heading among `lines` as an ATX heading on its text
    line and blank its underline; trailing whitespace is stripped from every
    line.
    """
    for index, line in enumerate(lines):
        underline = lines[index + 1] if index + 1 < len(lines) else ""
        if is_setext_text(line, underline):
            lines[index] = ("# " if "=" in underline else "## ") + line
            lines[index + 1] = ""
        lines[index] = lines[index].rstrip(" \t")


def masked_lines(text: str) -> list[str]:
    """
    The lines of `text` with the parts that hold no headings blanked: the
    frontmatter, HTML comments (the `omit in toc` markers excepted) and
    fenced code blocks. A setext heading is rewritten as an ATX one. Line
    numbers are those of the file.
    """
    text = FRONTMATTER.sub(line_breaks_only, text, count=1)
    text = re.sub(r"^\t+", lambda match: "    " * len(match.group()), text, flags=re.M)
    text = HTML_COMMENT_BLOCK.sub(keep_omit_comment, text)
    text = FENCED_CODE_BLOCK.sub(line_breaks_only, text)
    lines = text.split("\n")
    setext_to_atx(lines)
    return lines


def headings(lines: list[str]) -> list[Heading]:
    """
    Every heading among the masked `lines`, with the anchor each gets; a
    repeated anchor takes a `-1`, `-2`, ... suffix as GitLab assigns them.
    """
    found: list[Heading] = []
    seen: dict[str, int] = {}
    for number, line in enumerate(lines, start=1):
        match = ATX_HEADING.match(line)
        if not match:
            continue
        text = CLOSING_HASHES.sub("", match.group(2).lstrip(" \t"))
        base = slug(text)
        count = seen.get(base, 0)
        seen[base] = count + 1
        omitted = bool(
            (number > 1 and OMIT_COMMENT_LINE.match(lines[number - 2]))
            or OMIT_COMMENT_SUFFIX.search(line)
        )
        found.append(
            Heading(
                len(match.group(1)),
                text,
                base if count == 0 else f"{base}-{count}",
                number,
                in_toc=not omitted,
            )
        )
    return found


def toc_items(lines: list[str], first_h1: Heading, next_heading: Heading | None) -> list[TocItem]:
    """The ToC items between the first H1 and the next heading."""
    stop = (next_heading.line - 1) if next_heading else len(lines)
    items: list[TocItem] = []
    for number in range(first_h1.line + 1, stop + 1):
        match = TOC_ITEM.match(lines[number - 1])
        if match:
            items.append(TocItem(number, match.group(2), len(match.group(1)), match.group(3)))
    return items


def render_toc(entries: list[Heading]) -> str:
    """
    The nested bullet list of links for `entries`, indented by two spaces
    per level below the shallowest one.
    """
    top = min((heading.level for heading in entries), default=1)
    return "\n".join(
        f"{INDENT * (heading.level - top)}- [{toc_text(heading.text)}](#{heading.anchor})"
        for heading in entries
    )


def link_problems(listed: list[Heading], items: list[TocItem]) -> list[str]:
    """
    One problem for each listed heading no ToC item links and for each ToC
    link that points at no listed heading.
    """
    linked = [item.anchor for item in items]
    wanted = {heading.anchor for heading in listed}
    problems = [
        f'heading "{"#" * heading.level} {heading.text}" (line {heading.line}) '
        f"is not linked as `#{heading.anchor}`"
        for heading in listed
        if heading.anchor not in linked
    ]
    problems.extend(f"ToC link `#{anchor}` points at no heading" for anchor in linked if anchor not in wanted)
    return problems


def describe_entry(entry: tuple[int, str] | None, absent: str) -> str:
    """A ToC entry given as (indent, anchor) in words, `absent` when there is none."""
    return absent if entry is None else f"`#{entry[1]}` indented {entry[0]} spaces"


def order_problems(listed: list[Heading], items: list[TocItem]) -> list[str]:
    """
    The first place where the ToC items, which link exactly the listed
    headings, differ from the headings in order or indentation.
    """
    top = min(heading.level for heading in listed)
    expected = [(len(INDENT) * (heading.level - top), heading.anchor) for heading in listed]
    found = [(item.indent, item.anchor) for item in items]
    for position, (want, got) in enumerate(zip_longest(expected, found), start=1):
        if want != got:
            return [
                f"ToC entry {position} is {describe_entry(got, 'missing')}, the headings call for "
                f"{describe_entry(want, 'no entry')}; the list follows the headings in document "
                f"order, indented {len(INDENT)} spaces for each level below the shallowest"
            ]
    return []


def marker_problems(items: list[TocItem]) -> list[str]:
    """A problem for the first ToC item that is not a `-` bullet."""
    wrong = next((item for item in items if item.marker != "-"), None)
    if wrong is None:
        return []
    return [f"ToC item on line {wrong.line} starts with `{wrong.marker}`; every item is a `-` bullet"]


def headings_after(found: list[Heading], heading: Heading) -> list[Heading]:
    """The headings among `found` that come after `heading`."""
    return [other for other in found if other.line > heading.line]


def toc_problems(lines: list[str], all_headings: list[Heading], first_h1: Heading) -> list[str]:
    """
    The problems with the ToC under `first_h1`, empty when the ToC is as it
    should be or the file is too short to need one.
    """
    listed = [heading for heading in all_headings if heading.in_toc]
    following = next(iter(headings_after(all_headings, first_h1)), None)
    items = toc_items(lines, first_h1, following)
    if not items and len(headings_after(listed, first_h1)) < MIN_HEADINGS:
        return []
    problems = link_problems(listed, items)
    if not items:
        problems.insert(
            0,
            f'no table of contents under the H1 "{first_h1.text}" (line {first_h1.line}); '
            f"it has {len(listed)} headings to list, itself among them",
        )
    elif not problems:
        problems = order_problems(listed, items)
    return problems + marker_problems(items)


def check(path: Path) -> list[str]:
    """
    The problems with `path`'s ToC, empty when the file is fine or needs no
    ToC.
    """
    text = path.read_text(encoding="utf-8")
    if opted_out(text) or blacklisted(path):
        return []
    lines = masked_lines(text)
    all_headings = headings(lines)
    first_h1 = next((heading for heading in all_headings if heading.level == 1), None)
    if first_h1 is None:
        return []
    return toc_problems(lines, all_headings, first_h1)


def print_toc(path: Path) -> int:
    lines = masked_lines(path.read_text(encoding="utf-8"))
    all_headings = headings(lines)
    if not any(heading.level == 1 for heading in all_headings):
        print(f"{path}: no H1 heading, so no ToC is required", file=sys.stderr)
        return 1
    print(render_toc([heading for heading in all_headings if heading.in_toc]))
    return 0


def report(paths: list[Path]) -> int:
    failed = False
    for path in paths:
        problems = check(path)
        if problems:
            failed = True
            print(f"{path}:")
            for problem in problems:
                print(f"  - {problem}")
    return 1 if failed else 0


def read_hook_input() -> dict:
    """The JSON Claude Code passes a hook on stdin; empty when it is not JSON."""
    try:
        call = json.load(sys.stdin)
    except json.JSONDecodeError:
        return {}
    return call if isinstance(call, dict) else {}


def noted_files(call: dict) -> Path:
    """
    The file that lists the markdown files written during the session `call`
    belongs to, one absolute path per line. It lives under the temp
    directory, so a session that ends without a Stop hook leaves nothing
    that outlives a reboot.
    """
    session = re.sub(r"[^\w.-]", "_", str(call.get("session_id") or "default"))
    return Path(tempfile.gettempdir()) / "md-toc" / session


def hook() -> int:
    """
    Note the markdown file the tool call on stdin wrote, for the Stop hook
    to check. Calls that wrote no existing `.md` file leave no trace.
    """
    call = read_hook_input()
    tool_input = call.get("tool_input") or {}
    file_path = tool_input.get("file_path")
    if not file_path or not file_path.endswith(".md"):
        return 0
    path = Path(file_path)
    if not path.is_file():
        return 0
    noted = noted_files(call)
    noted.parent.mkdir(parents=True, exist_ok=True)
    with noted.open("a", encoding="utf-8") as out:
        out.write(f"{path.resolve()}\n")
    return 0


def failing_files(noted: Path) -> list[tuple[Path, list[str]]]:
    """
    The files listed in `noted` that still exist and have ToC problems, each
    with its problems.
    """
    lines = noted.read_text(encoding="utf-8").splitlines()
    paths = [Path(line) for line in dict.fromkeys(lines) if line]
    checked = [(path, check(path)) for path in paths if path.is_file()]
    return [(path, problems) for path, problems in checked if problems]


def block_reason(failing: list[tuple[Path, list[str]]]) -> str:
    """The message that sends the agent back to fix the ToCs in `failing`."""
    script = Path(__file__).resolve()
    listing = "".join(
        f"\n{path}:\n" + "".join(f"- {problem}\n" for problem in problems) for path, problems in failing
    )
    return (
        "Fix the table of contents of the markdown files you edited before you finish:\n"
        + listing
        + f"\nRun `python3 {script} --print FILE` for the complete list a file should carry and put "
        "it right under the H1, before the next heading, in place of the list there. The list "
        "starts with the H1's own entry. A file the user said needs no ToC gets "
        "`toc: false` in its frontmatter, an `<!-- toc: off -->` comment, or a pattern in the "
        f"project's `{BLACKLIST.as_posix()}` instead."
    )


def stop_hook() -> int:
    """
    Check every markdown file noted for the session and answer with one
    `block` decision listing the problems of each file that fails. A file
    that passes, or is gone, is forgotten. When the turn is already the
    continuation a Stop hook asked for, the agent has had its round of
    fixes: the files that still fail are reported to the user with a
    `systemMessage`, forgotten, and the turn ends.
    """
    call = read_hook_input()
    noted = noted_files(call)
    if not noted.is_file():
        return 0
    failing = failing_files(noted)
    if not failing or call.get("stop_hook_active"):
        noted.unlink()
        if failing:
            names = ", ".join(str(path) for path, _ in failing)
            print(json.dumps({"systemMessage": f"md-toc: table of contents still wrong in {names}"}))
        return 0
    noted.write_text("".join(f"{path}\n" for path, _ in failing), encoding="utf-8")
    print(json.dumps({"decision": "block", "reason": block_reason(failing)}))
    return 0


def main(argv: list[str]) -> int:
    if argv == ["--hook"]:
        return hook()
    if argv == ["--stop-hook"]:
        return stop_hook()
    if len(argv) == 2 and argv[0] == "--print":
        return print_toc(Path(argv[1]))
    if argv and not argv[0].startswith("-"):
        return report([Path(arg) for arg in argv])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
