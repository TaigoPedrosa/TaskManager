"""How a shell reads a command's heredocs. A quoted heredoc's body is text only where nothing can
read it as shell: its reader is a listed command that never runs its input, what that reader
prints reaches no file, no descriptor a file may hold and no unlisted command, its command sits
on one logical line among simple commands and subshells the parser can bound, and the row runs
no file a body could have written. Every other body is shell."""

import re
from collections.abc import Iterator, Sequence
from typing import Final, NamedTuple

_TEXT_READERS: Final = frozenset({"cat"})
# An interpreter whose program is the body, read from standard input.
_PYTHONS: Final = frozenset({"python", "python3"})
_PYTHON_FLAGS: Final = re.compile(r"-[bBdEhiIOPqsSuvVx]+")
_DEVICES: Final = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})
_WRITES: Final = frozenset({">", ">>", ">|", "<>", "&>", "&>>"})
# A descriptor other than the terminal's may be open on a file.
_TERMINAL: Final = frozenset({"1", "2", "-"})
_DIGITS: Final = "0123456789"
_HEREDOCS: Final = frozenset({"<<", "<<-"})
_PIPES: Final = frozenset({"|", "|&"})
# Words that open or close a compound command, which can carry a body's reader past its line.
_COMPOUND: Final = frozenset(
    {"if", "then", "elif", "else", "fi", "while", "until", "for", "select", "do", "done"}
    | {"case", "esac", "function", "{", "}"}
)
_ASSIGNMENT: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# Reserved words after which the next word is still a command.
_KEEPS_POSITION: Final = frozenset({"!", "time"})
# What lets a row run a file a body wrote: a shell named anywhere, a word starting with a path,
# or, as a command, a builtin that runs its arguments or a word naming a path or a parameter.
_SHELLS: Final = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash", "mksh", "busybox"})
_PATHS: Final = ("/", "./", "../", "~")
_RUNS_ITS_ARGUMENTS: Final = frozenset({"source", ".", "eval", "exec", "command", "builtin"})
# A word holding one of these may carry a command line another command runs, as `trap`'s does.
_COMMAND_LINE: Final = re.compile(r"[\s;&|()<>`]")
_TOKEN: Final = re.compile(
    r"(?P<space>(?:[ \t]|\\\n)+)"
    r"|(?P<comment>#[^\n]*)"
    r"|(?P<open>[<>$]?\()"
    r"|(?P<redirect>\d*(?:<<-|<<|<>|<&|>>|>\||>&|[<>])|&>>|&>)"
    r"|(?P<control>\|\||\|&|[;&|\n])"
    r"|(?P<close>\))"
    r"""|(?P<word>(?:[^\s;&|()<>'"\\$`]|\\.|'[^']*'|"(?:[^"\\]|\\.)*"|\$(?!\())+)""",
    re.DOTALL,
)
_QUOTING: Final = re.compile(r"""\\(.)|'([^']*)'|"((?:[^"\\]|\\.)*)\"""", re.DOTALL)
_DOUBLE_ESCAPE: Final = re.compile(r"""\\([\\"$`])""")


class _Token(NamedTuple):
    kind: str
    text: str


class _Heredoc(NamedTuple):
    operator: int
    delimiter: str
    strips_tabs: bool
    quoted: bool


class _Body(NamedTuple):
    heredoc: _Heredoc
    start: int
    end: int


def quoted_heredoc_bodies(command: str) -> list[tuple[int, int]]:
    """The `[start, end)` span of each quoted heredoc's body with its terminator line, in order,
    for the bodies no shell can read; none when the command does not parse."""
    read = _read(command)
    if read is None or _compound(read[0]) or _may_run_a_written_file(read[0]):
        return []
    tokens, bodies = read
    return [
        (body.start, body.end)
        for body in bodies
        if body.heredoc.quoted
        and body.start < len(command)
        and _read_as_text(tokens, body.heredoc.operator)
    ]


def _read(command: str) -> tuple[list[_Token], list[_Body]] | None:
    """The command's tokens with each heredoc body cut out, and the bodies; None where a token
    does not parse."""
    tokens: list[_Token] = []
    bodies: list[_Body] = []
    pending: list[_Heredoc] = []
    at = 0
    while at < len(command):
        found = _TOKEN.match(command, at)
        if found is None:
            return None
        at = found.end()
        token = _Token(found.lastgroup or "", found.group())
        if token.kind in ("space", "comment"):
            continue
        if token.kind == "word" and _follows_heredoc_operator(tokens):
            pending.append(_heredoc(len(tokens) - 1, tokens[-1].text, token.text))
        tokens.append(token)
        if token.text == "\n":
            for heredoc in pending:
                start = at
                end, at = _body(command, start, heredoc)
                bodies.append(_Body(heredoc, start, end))
            pending = []
    return tokens, bodies


def _follows_heredoc_operator(tokens: Sequence[_Token]) -> bool:
    return bool(tokens) and tokens[-1].text.lstrip(_DIGITS) in _HEREDOCS


def _heredoc(operator: int, text: str, word: str) -> _Heredoc:
    quoted = any(c in word for c in "'\"\\")
    return _Heredoc(operator, _unquoted(word), text.endswith("-"), quoted)


def _unquoted(word: str) -> str:
    def part(found: re.Match[str]) -> str:
        escaped, single, double = found.groups()
        if double is not None:
            return _DOUBLE_ESCAPE.sub(r"\1", double)
        if escaped is not None:
            return "" if escaped == "\n" else escaped
        return str(single)

    return _QUOTING.sub(part, word)


def _body(command: str, start: int, heredoc: _Heredoc) -> tuple[int, int]:
    """Where the body starting at `start` ends, after its terminator line or at the end of the
    command, and where reading resumes."""
    at = start
    while at < len(command):
        stop = command.find("\n", at)
        end = len(command) if stop < 0 else stop
        line = command[at:end]
        if (line.lstrip("\t") if heredoc.strips_tabs else line) == heredoc.delimiter:
            return end, end + 1
        at = end + 1
    return len(command), len(command)


def _command_words(tokens: Sequence[_Token]) -> Iterator[tuple[str, bool]]:
    """Each word that is no redirection's target, and whether it is a command's name."""
    leads, target = True, False
    for token in tokens:
        if token.kind == "word" and target:
            target = False
            continue
        target = token.kind == "redirect"
        if token.kind == "word":
            assigns = leads and _ASSIGNMENT.match(token.text) is not None
            yield token.text, leads and not assigns
            leads = assigns or (leads and token.text in _KEEPS_POSITION)
        elif token.kind != "redirect":
            leads = token.kind != "close"


def _compound(tokens: Sequence[_Token]) -> bool:
    """Whether a compound command or a function definition appears in command position."""
    if any(leads and word in _COMPOUND for word, leads in _command_words(tokens)):
        return True
    return any(
        token.kind == "word" and [t.text for t in tokens[i + 1 : i + 3]] == ["(", ")"]
        for i, token in enumerate(tokens)
    )


def _may_run_a_written_file(tokens: Sequence[_Token]) -> bool:
    """Whether a word outside the bodies may run a file a body wrote. A word holding a command
    line is read as one, since a command such as `trap` or `su -c` runs it."""
    for word, leads in _command_words(tokens):
        text = _unquoted(word)
        if text.rsplit("/", 1)[-1] in _SHELLS or text.startswith(_PATHS):
            return True
        if leads and (text in _RUNS_ITS_ARGUMENTS or "/" in text or "$" in text):
            return True
        if _COMMAND_LINE.search(text):
            inner = _read(text)
            if inner is None or _may_run_a_written_file(inner[0]):
                return True
    return False


def _read_as_text(tokens: Sequence[_Token], operator: int) -> bool:
    """Whether the heredoc whose operator is `tokens[operator]` feeds a listed reader whose
    output reaches only listed readers and the terminal, through subshells that close."""
    start = operator
    while start > 0 and tokens[start - 1].kind in ("word", "redirect"):
        start -= 1
    at = _command_end(tokens, operator)
    if not _reads_text(tokens[start:at]):
        return False
    groups = _enclosing(tokens, operator)
    while True:
        token = tokens[at] if at < len(tokens) else None
        if token is not None and token.text in _PIPES:
            stop = _command_end(tokens, at + 1)
            if not _reads_text(tokens[at + 1 : stop]):
                return False
            at = stop
        elif token is not None and token.kind == "close" and groups:
            if tokens[groups.pop()].text != "(":
                return False
            stop = _command_end(tokens, at + 1)
            if _words(tokens[at + 1 : stop]) != []:
                return False
            at = stop
        elif token is not None and token.kind == "open":
            return False
        elif not groups:
            return True
        else:
            closer = _closer(tokens, at)
            if closer is None:
                return False
            at = closer


def _command_end(tokens: Sequence[_Token], at: int) -> int:
    while at < len(tokens) and tokens[at].kind in ("word", "redirect"):
        at += 1
    return at


def _enclosing(tokens: Sequence[_Token], before: int) -> list[int]:
    groups: list[int] = []
    for i, token in enumerate(tokens[:before]):
        if token.kind == "open":
            groups.append(i)
        elif token.kind == "close" and groups:
            groups.pop()
    return groups


def _closer(tokens: Sequence[_Token], at: int) -> int | None:
    """The `)` that closes the group open at `at`."""
    depth = 0
    for i in range(at, len(tokens)):
        if tokens[i].kind == "open":
            depth += 1
        elif tokens[i].kind == "close":
            if depth == 0:
                return i
            depth -= 1
    return None


def _words(command: Sequence[_Token]) -> list[str] | None:
    """The command's words with assignments and redirections left out; None when a redirection
    writes a file."""
    words: list[str] = []
    rest = iter(command)
    for token in rest:
        if token.kind == "redirect":
            target = next(rest, None)
            if target is None or _writes_file(token.text, target.text):
                return None
        elif words or not _ASSIGNMENT.match(token.text):
            words.append(_unquoted(token.text))
    return words


def _writes_file(redirect: str, target: str) -> bool:
    operator = redirect.lstrip(_DIGITS)
    number = redirect[: len(redirect) - len(operator)]
    if operator == "<&" and number in ("", "0"):
        return False
    if operator in (">&", "<&"):
        return _unquoted(target) not in _TERMINAL
    return operator in _WRITES and _unquoted(target) not in _DEVICES


def _reads_text(command: Sequence[_Token]) -> bool:
    words = _words(command)
    if not words:
        return False
    if words[0] in _TEXT_READERS:
        return True
    return words[0] in _PYTHONS and _program_from_stdin(words[1:])


def _program_from_stdin(args: Sequence[str]) -> bool:
    for arg in args:
        if arg == "-":
            return True
        if not _PYTHON_FLAGS.fullmatch(arg):
            return False
    return True
