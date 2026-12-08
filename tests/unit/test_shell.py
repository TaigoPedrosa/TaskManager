import pytest

from taskmanager.core.shell import quoted_heredoc_bodies

BODY = 'print(f"{caminho}: `x` $(date)")\n'


def span(command: str, body: str, terminator: str, after: int = 0) -> tuple[int, int]:
    start = command.index(body, after)
    return start, command.index(terminator, start + len(body)) + len(terminator)


@pytest.mark.parametrize(
    "command",
    [
        f"python3 - <<'PY'\n{BODY}PY\n) && true",
        f'python3 - << "PY"\n{BODY}PY',
        f"python3 - <<\\PY\n{BODY}PY\n",
        f"python3 - <<P'Y'\n{BODY}PY\n",
        f'python3 - <<"P\\"Y"\n{BODY}P"Y\n',
        f"python3 -I -u <<'PY'\n{BODY}PY\n",
        f"python3 -I - x 'a\nb' <<'PY'\n{BODY}PY\n",
        f"A=1 <<'PY' python3 - 2>/dev/null >&2 2>&- &>/dev/null <&3 || true\n{BODY}PY\n",
        f"cat <<'PY' >|/dev/null >>/dev/null &>>/dev/null\n{BODY}PY\n",
        f"cat - $# 'a\nb' \\' \"c\\\"d\" <<'PY'\n{BODY}PY\n",
        f"python3 -I \\\n  - <<'PY' | python -\n{BODY}PY\n",
        f"cat <<'PY' # | bash\n{BODY}PY\n",
        f"(true) && cat <<'PY'\n{BODY}PY\n",
        f"ca\\\nt - done <<'PY'\n{BODY}PY\n",
        f"true;#x\nd=$(mktemp -d) && (cd \"$d\" && (cat <<'PY')) > /dev/null && true\n{BODY}PY\n",
        f"(\ncat <<'PY'\n{BODY}PY\necho ok) |& cat\n",
        f"cat <<'PY' 1>&2 3>&1 2>&1 >&- 0<&3 2>/dev/null\n{BODY}PY\n",
        f'd=$(mktemp -d)"$s" && p="$HOME/x" python3 - <<\'PY\'\n{BODY}PY\n',
        (
            'd=$(mktemp -d) && trap \'rm -rf "$d"\' EXIT && cd "$d" && s=x && '
            f'(python3 -I - "$d/saida" "$s" <<\'PY\'\n{BODY}PY\n) && uv run pytest -q t.py'
        ),
    ],
)
def test_a_quoted_heredoc_body_spans_its_text_and_terminator_line(command: str) -> None:
    terminator = 'P"Y' if 'P\\"Y' in command else "PY"
    assert quoted_heredoc_bodies(command) == [span(command, BODY, terminator)]


def test_a_tab_stripped_terminator_ends_its_body() -> None:
    command = f"python3 - <<-'PY'\n\t{BODY}\t\tPY\ntrue"

    assert quoted_heredoc_bodies(command) == [span(command, "\t" + BODY, "\t\tPY")]


def test_two_heredocs_on_one_line_follow_in_order() -> None:
    command = f"python3 - <<'A' 3<<'B'\n{BODY}A\n{BODY}B\n) && true"
    first = span(command, BODY, "A")

    assert quoted_heredoc_bodies(command) == [first, span(command, BODY, "B", first[1])]


def test_an_unterminated_body_runs_to_the_end_of_the_command() -> None:
    command = f"python3 - <<'A' <<'B'\n{BODY}"

    assert quoted_heredoc_bodies(command) == [(command.index(BODY), len(command))]


def test_only_the_bodies_a_listed_reader_reads_are_text() -> None:
    command = f"git apply <<'A' && cat <<'B'\n{BODY}A\n{BODY}B\n"
    first = span(command, BODY, "A")

    assert quoted_heredoc_bodies(command) == [span(command, BODY, "B", first[1])]


@pytest.mark.parametrize(
    "command",
    [
        f"python3 - <<PY\n{BODY}PY\n",
        f"bash <<'PY'\n{BODY}PY\n",
        f"/usr/bin/python3 - <<'PY'\n{BODY}PY\n",
        f"git -C . apply <<'PY'\n{BODY}PY\n",
        f"command . /dev/stdin <<'PY'\n{BODY}PY\n",
        f"A=1 source /dev/stdin <<'PY'\n{BODY}PY\n",
        f"cd x && bash \\\n  -s \\\n  <<'PY'\n{BODY}PY\n",
        f"bash -s 'a\nb' <<'PY'\n{BODY}PY\n",
        f"python3 -c 'import os' <<'PY'\n{BODY}PY\n",
        f"python3 -m runpy <<'PY'\n{BODY}PY\n",
        f"python3 run.py <<'PY'\n{BODY}PY\n",
        f"A=1 <<'PY'\n{BODY}PY\n",
    ],
)
def test_a_body_no_listed_reader_reads_is_shell(command: str) -> None:
    assert quoted_heredoc_bodies(command) == []


@pytest.mark.parametrize(
    "command",
    [
        f"cat <<'PY' | sh\n{BODY}PY\n",
        f"cat <<'PY' |& bash\n{BODY}PY\n",
        f"cat <<'PY' | \"$SHELL\"\n{BODY}PY\n",
        f"cat <<'PY' | busybox ash\n{BODY}PY\n",
        f"cat <<'PY' | (bash)\n{BODY}PY\n",
        f"cat > s.sh <<'PY'\n{BODY}PY\nbash s.sh\n",
        f"cat <<'PY' >>s.sh\n{BODY}PY\n",
        f"cat <<'PY' >&s.sh\n{BODY}PY\n",
        f"cat <<'PY' 2>err\n{BODY}PY\n",
        f"cat <<'PY' <>s.sh\n{BODY}PY\n",
        f"cat <<'PY' >|s.sh\n{BODY}PY\n",
        f"cat <<'PY' &>s.sh\n{BODY}PY\n",
        f"cat <<'PY' &>>s.sh\n{BODY}PY\n",
        f"x=$(cat <<'PY'\n{BODY}PY\n) && eval \"$x\"\n",
        f"cat <<'PY' > >(bash)\n{BODY}PY\n",
        f"cat <<'PY' >(bash)\n{BODY}PY\n",
        f"bash <(cat <<'PY'\n{BODY}PY\n)\n",
        f"(cat <<'PY'\n{BODY}PY\n) | bash\n",
        f"(cat <<'PY'\n{BODY}PY\n) > s.sh && bash s.sh\n",
        f"(cat <<'PY'\n{BODY}PY\n) x\n",
        f"(\ncat <<'PY'\n{BODY}PY\necho; (true)) | bash\n",
        f"(cat <<'PY'\n{BODY}PY\n",
        f"exec > s.sh\ncat <<'PY'\n{BODY}PY\n",
        f"exec 3>s.sh; cat <<'PY' >&3\n{BODY}PY\n",
        f"cat <<'PY' 1>&3\n{BODY}PY\n",
        f"cat <<'PY' 0>&3\n{BODY}PY\n",
        f"cat <<'PY' 2>&3\n{BODY}PY\n",
        f"cat <<'PY' >&'3'\n{BODY}PY\n",
        f"cat <<'PY' 1<&3\n{BODY}PY\n",
        f"cat <<'PY' 2>s.sh\n{BODY}PY\n",
        f"exec > s.sh\npython3 - <<'PY'\n{BODY}PY\n",
        f"cat <<'PY' | tee out\n{BODY}PY\n",
        f"x=$(cat <<'PY'\n{BODY}PY\n)\n",
        f"cat <<'PY' >(tee out)\n{BODY}PY\n",
        f"(\ncat <<'PY'\n{BODY}PY\necho; (true)) | tee out\n",
    ],
)
def test_a_body_whose_output_may_reach_a_shell_is_shell(command: str) -> None:
    assert quoted_heredoc_bodies(command) == []


WRITES = f"python3 - <<'PY'\n{BODY}PY\n"


@pytest.mark.parametrize(
    "runs",
    [
        "bash s.sh",
        "uv run bash s.sh",
        "/bin/zsh s.sh",
        "busybox sh s.sh",
        "chmod +x s.sh && ./s.sh",
        "bin/s",
        "env ./s.sh",
        "nohup ../s.sh",
        "xargs ~/s.sh",
        '"$SHELL" s.sh',
        "A=1 $X s.sh",
        "> out ./s.sh",
        '! "$SHELL" s.sh',
        "source s.sh",
        ". ./s.sh",
        "(. s.sh)",
        "eval x",
        "exec bash",
        "command . s.sh",
        "builtin eval x",
        "trap 'sh s.sh' EXIT",
        "trap '. s.sh' EXIT",
        "su -c 'true; ./s.sh'",
        "trap 'echo it'\\''s' EXIT",
        'time "$SHELL" s.sh',
    ],
)
def test_no_body_is_text_in_a_row_that_may_run_a_file_a_body_wrote(runs: str) -> None:
    assert quoted_heredoc_bodies(WRITES + runs) == []
    assert quoted_heredoc_bodies(runs + "; " + WRITES) == []


@pytest.mark.parametrize(
    "command",
    [
        f"cat <<'PY' |\n{BODY}PY\nbash\n",
        f"while true; do\ncat <<'PY'\n{BODY}PY\ndone | bash\n",
        f"{{ cat <<'PY'\n{BODY}PY\n}} | bash\n",
        f"while true; do\ncat <<'PY'\n{BODY}PY\ndone | tee out\n",
        f"{{ cat <<'PY'\n{BODY}PY\n}} > out\n",
        f"cat() (bash); cat <<'PY'\n{BODY}PY\n",
    ],
)
def test_a_body_whose_command_runs_past_a_bounded_line_is_shell(command: str) -> None:
    assert quoted_heredoc_bodies(command) == []


@pytest.mark.parametrize(
    "command",
    [
        f"echo <<<'PY'\n{BODY}PY\n",
        f"echo \"<<'PY'\"\n{BODY}PY\n",
        f"true # <<'PY'\n{BODY}PY\n",
        f"true;#<<'PY'\n{BODY}PY\n",
        "cat a << ;\nPY\n",
        "cat a <<",
        "cat 'a <<'PY'\n",
        "cat a \\",
        f"cat - `x` <<'PY'\n{BODY}PY\n",
        "python3 - <<'PY'\n",
        "python3 - <<'PY'",
    ],
)
def test_no_body_is_text_where_the_command_holds_none_or_does_not_parse(command: str) -> None:
    assert quoted_heredoc_bodies(command) == []
