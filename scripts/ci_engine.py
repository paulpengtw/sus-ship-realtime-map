#!/usr/bin/env python3
"""The CI engine behind scripts/ci.sh (see `bash scripts/ci.sh --help`). Standard library only, nothing repo-specific.

It reads three files:
  .bot-ci/contract.json   the queue's manifest: the check names, their timeouts, the release branches
  .bot-ci/checks.json     what each check runs, its tier, its input files, what it needs
  .bot-ci/e2e-map.json    which e2e checks a changed path selects ("none": no check); a path with no row selects them all

Skip rule (R1): a check's key is the hash of its command, its timeout, the tier variables it uses and the content of its
input files. A pass writes <git common dir>/local-ci/<check>/<key>; a check whose key has such a file is skipped. The
file says whether the pass came through the queue: a local pass never lets --ask skip a check.
Only lines that start with `ci: ` are markers of the CI contract; the engine's own notes start with `ci-note: `.

Logs: a failed or flaky check, and the last pass of each check, leave their log in <git common dir>/local-ci/_logs, which only
this user can read, as CHECK.TIER.COMMIT.ATTEMPT.RESULT.log. Without git (on Colab) there is no such folder; there and here a
flaky check also prints the part of its log about the first failure.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import fnmatch
import graphlib
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

ROOT = Path(__file__).resolve().parent.parent
ENGINE_FILES = ['scripts/ci.sh', 'scripts/ci-setup.sh', 'scripts/ci_engine.py']  # inputs of every check
CLIENT = os.environ.get('COLAB_CI', '/workspace/.bot-ci/bin/colab-ci')
VIA_QUEUE = os.environ.get('CI_VIA_QUEUE') == '1'  # the queue told its client to run this here
TREE_CHANGED = 4  # a run started by the queue client ends with this when the tree is not the commit: nothing was run
STATUS = {'fast': 'local-ci/fast', 'medium': 'local-ci/medium', 'full': 'local-ci/run-all'}  # what --report posts

# What a check inherits from the caller, beside keep_env in checks.json: a stray NODE_OPTIONS or NPM_CONFIG_* can turn a check green.
KEEP_ENV = ['PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'TERM', 'TMPDIR', 'TZ', 'LANG', 'LC_*', 'CI_CACHE', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
            'NODE_EXTRA_CA_CERTS', *(f'{p}_proxy' for p in ('http', 'https', 'all', 'no')), *(f'{p}_PROXY' for p in ('HTTP', 'HTTPS', 'ALL', 'NO'))]
# The engine's own git: no variable of the caller, no replaced object and no cached answer may change what it says about the tree.
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')} | {
    'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_GRAFT_FILE': os.devnull, 'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'core.fsmonitor', 'GIT_CONFIG_VALUE_0': 'false',
    'GIT_CONFIG_KEY_1': 'core.untrackedCache', 'GIT_CONFIG_VALUE_1': 'false'}
GH_SECONDS = 30  # how long gh may take for one answer
LOG_BYTES = 1 << 20  # how much of a check's log is read, shown and kept: half from its start, half from its end
LOG_EDGE = 8192  # at such a cut this much more is left out, so that no half of a token stays where its shape can't be seen
LOG_DAYS, LOG_COUNT = 14, 64  # kept logs: their greatest age, and how many failed and flaky ones; a request has at most 64 checks
LOG_NAME = re.compile(r'(?P<check>.+)\.(?P<tier>fast|medium|full)\.(?P<commit>[0-9a-f]{12}(?:-changed)?)\.(?P<attempt>\d+)\.(?P<result>pass|flaky|fail)\.log')
ODD_NAME = re.compile('[\x00-\x1f\x7f-\x9f\u2028\u2029]')  # control characters and all that ends a line, also for str.splitlines()
BROKEN_COUNT = 3  # how many broken records of flaky tests stay
LOCK_SECONDS = 5  # how long to wait for another run that writes there
STOP_SECONDS = 3  # after a stop no log is begun later than this: the queue's client kills a cancelled run after five seconds
EXCERPT_LINES = 40  # of the first failure of a flaky check
CONFIG_FIELDS = {'repo', 'input_groups', 'base', 'generated', 'keep_env', 'setup', 'tier_env', 'server', 'env', 'checks'}
CHECK_FIELDS = {'tier', 'run', 'inputs', 'needs', 'output', 'browser', 'serve', 'always', 'git'}


def say(line: str) -> None:
    print(line, flush=True)


def note(line: str) -> None:
    say('ci-note: ' + ODD_NAME.sub(lambda found: ascii(found[0])[1:-1], line))  # one line, whatever is in a file name: it could forge a marker


def die(line: str, status: int = 2) -> None:
    note(f'error: {line}')
    sys.exit(status)


# The escape sequences of a terminal: a string that ends with BEL or ST, a control sequence, a short one.
ESCAPES = re.compile(r'(?:\x1b[]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x90\x98\x9c-\x9f]*(?:\x07|\x9c|\x1b\\)'
                     r'|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-Z\\^-~]')
OPEN_ESCAPE = re.compile(r'(?:\x1b\[|\x9b)[0-?]*')  # a control sequence without its last character
BLANKS = re.compile(r'[\s\x00-\x1a\x7f]+')
# A check gets no variable with a login in it, but it can read one from a file (~/.npmrc, a git remote) or from a proxy's URL, and print it.
# Every pattern takes linear time, also on a line of a million characters, and only that of a key goes over the end of a line.
# What can stand between two lines of a private key in a log: blanks, quotes, escapes, a diff's or pytest's marks.
BETWEEN = r'(?:[\s\'"`|>,.+-]|\\{1,8}[nr\'"]|E(?= )|b(?=["\']))'
TOKENS = [(re.compile(pattern), shown) for pattern, shown in (  # what is a secret by its own shape
    (r'(-----BEGIN [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----)(?:'
     # a whole key; it must have a long line, so that a mere mention stays
     r'(?=(?:[^-]|-(?!----)){0,500}?[A-Za-z0-9+/=]{40})(?:[A-Za-z0-9+/=\s\\:,\'"`|>]|-(?!----)){40,8000}(?=-{5,6}END)'
     # one that is cut off, or that has other characters in it: its long lines and what is between them,
     rf'|{BETWEEN}{{1,60}}(?:Proc-Type:(?:[^-]|-(?!----)){{1,200}}?)?[A-Za-z0-9+/=]{{20,}}'  # 20: pprint breaks the lines of bytes
     r'(?:(?:\\{1,8}[nr])*\\{0,8}["\'][\s+>|-]{1,40}b?["\'](?:[A-Za-z0-9+/=]|\\{1,8}[nr])+|(?:[^-]|-(?!----)){1,40}?[A-Za-z0-9+/=]{40,})*'
     # and short pieces after those, unless they look like words
     rf'(?:{BETWEEN}{{1,40}}(?=[A-Za-z]{{0,38}}[0-9+/=])[A-Za-z0-9+/=]{{8,39}}(?![\w+/=:(-]|\.(?!\.\.))){{0,3}})', r'\1 ***'),
    (r'://[^\s/?#]+@', '://***@'),
    (r'(://(?!\[)[^\s/:@]{1,200}:)(?!(?:\d+|PORT)[/?#]|[$%{<])[^\s@]{1,500}@', r'\1***@'),  # a password with a / in it, and no port
    (r'(?<![\w-])eyJ[\w-]{8,}\.[\w-]{8,}(?:\.[\w-]*)?', '***'),
    (r'(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|gl(?:pat|rt)-[\w-]{16,}|npm_[A-Za-z0-9]{30,}|\bsk-[\w-]{20,}'
     r'|\b[rs]k_live_[A-Za-z0-9]{10,}|(?:xox[a-z]|\bxapp-\d)-[\w-]{10,}|A[KS]IA[0-9A-Z]{16}|AIza[\w-]{30,})', '***'),
)]
NAMED = [(re.compile(pattern), shown) for pattern, shown in (  # what is one by the word before it
    (r'(?i)\b((?:proxy-)?authorization\\?["\']?[ \t]?[:=][ \t]?\\?["\']?)[^\r\n"\'\x0b\x0c\x1c-\x1e\x85\u2028\u2029]+', r'\1***'),
    (r'(?i)\b(bearer[ \t])[\w.~+/=-]{16,}', r'\1***'),
    (r'(?i)((?:token|secret|passwd|password|api_?key)\w{0,20}(?:=|\\?["\'] ?: ?(?=\\?["\']))(?:\\?(["\']))?)'
     r'(?(2)(?:(?!\2)\S){8,}|[^\s"\'&,;]{8,})', r'\1***'),  # in quotes up to the same quote
    (r'(?i)(\baws_(?:secret_access_key|session_token)[ \t]{0,4}[:=][ \t]{0,4}["\']?)[A-Za-z0-9+/=]{30,}', r'\1***'),
    (r'((?<![\w.])_auth=["\']?)[^\s"\'&,;]{8,}', r'\1***'),
)]


def masked(text: str) -> str:
    """text without the logins, tokens and private keys that can be told by their shape or by the word before them."""
    for pattern, shown in TOKENS + NAMED:
        text = pattern.sub(shown, text)
    return text


def masked_name(test: str) -> str:
    """The name of a test, by which it is counted: only what is a secret by its own shape goes, not what comes after a word."""
    for pattern, shown in TOKENS:
        test = pattern.sub(shown, test)
    return test


def read_log(log: Path | BinaryIO, mask: Callable[[str], str] = masked) -> str:
    """A log, masked. Of a long one only the start and the end: the first error can be early, and the last lines say how it ended."""
    def text(raw: bytes) -> str:
        return mask(raw.decode(errors='replace').replace('\ufffd', '?'))  # one byte for each byte of a binary log

    half = LOG_BYTES // 2
    with open(log, 'rb') if isinstance(log, Path) else log as file:
        size = os.fstat(file.fileno()).st_size
        if size <= LOG_BYTES:
            return text(file.read(LOG_BYTES))
        head = text(file.read(half + LOG_EDGE))
        file.seek(size - half - LOG_EDGE)
        tail = text(file.read(half + LOG_EDGE))
    return f'{head[:-LOG_EDGE]}\n[... about {size - LOG_BYTES} bytes left out here ...]\n{tail[LOG_EDGE:]}'


def unmarked(line: str) -> str:
    """line, rewritten when it is a marker of the CI contract or a reader could take it for one. What such a reader leaves out is not known:
    blanks before the marker, control characters, whole or open escape sequences, in any mix. So every way to read the line is walked."""
    seen, todo = set(), [(0, 0)]  # a place in the line, and how much of `ci:` came before it
    while todo:
        at, got = here = todo.pop()
        if got == 3:
            return 'ci-out:' + line[at:]
        if at == len(line) or here in seen:
            continue
        seen.add(here)
        if line[at] == 'ci:'[got]:
            todo.append((at + 1, got + 1))
        elif not got and (blanks := BLANKS.match(line, at)):
            todo.append((blanks.end(), got))
        elif not line[at].isprintable():
            todo += [(at + 1, got), *((found.end(), got) for kind in (ESCAPES, OPEN_ESCAPE) if (found := kind.match(line, at)))]
    return line


FAILURE = re.compile(r'(?i)\b(?:fail|error|exception|traceback|timed? ?out|assert|expected)|\w(?:Error|Exception)\b|\bnot ok\b|[✖✗✘❌]')


def first_failure(text: str, test: str) -> list[str]:
    """The lines of a log about the failure of a test that then passed on its retry: from where the log first names the test beside a word
    for a failure, if it can be with more such words right below. Without such a line, from the first word for a failure."""
    lines = [''.join(c if c.isprintable() else ' ' for c in ESCAPES.sub('', line)) for line in text.splitlines()]
    named: list[int] = []
    for name in (masked(test), masked(test.partition(': ')[2])):  # the unit-test runner puts the file's name before the test's
        named = named or [i for i, line in enumerate(lines) if name and name in line and FAILURE.search(line.replace(name, ''))]
    found = named or [i for i, line in enumerate(lines) if FAILURE.search(line)] or [0]
    at = max(0, next((i for i in named if any(map(FAILURE.search, lines[i + 1:i + 6]))), found[0]) - 2)
    return [unmarked(line[:300]) for line in lines[at:at + EXCERPT_LINES]]


def try_to(what: str, act: Callable, *args):
    """act(*args), or None with a note when it fails (a full disk, a folder that can't be written). For what a run only leaves behind: that
    must not change a check's result, hide it, or end the run before the other checks have theirs."""
    try:
        return act(*args)
    except Exception as error:  # whatever it is, the result comes first
        note(f'could not {what}: {error if isinstance(error, OSError) else type(error).__name__}')
        return None


@contextlib.contextmanager
def locked(folder: Path) -> Iterator[int]:
    """An open handle of the folder, which one run at a time holds. A symlink is refused. A run that holds it for too long is not waited for."""
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        end = time.time() + (0 if Stop.number else LOCK_SECONDS)
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > end:
                    break
                time.sleep(0.05)
            except OSError:  # a file system without locks
                break
        yield handle
    finally:
        os.close(handle)


def utf8(raw: bytes) -> str:
    try:
        return raw.decode()
    except UnicodeDecodeError as error:
        die(f'a file name is not UTF-8, which the engine does not support: {raw[max(0, error.start - 80):error.end + 80]!r}')


def git(*args: str) -> str | None:
    """git's output, or None when it fails (a Colab tree has no .git)."""
    done = subprocess.run(['git', *args], cwd=ROOT, env=GIT_ENV, capture_output=True)
    return utf8(done.stdout).removesuffix('\n') if done.returncode == 0 else None  # no strip(): a file name can start with a blank


def gh(*args: str) -> tuple[str | None, str]:
    """The answer of `gh api`, or None and why there is none, without the login that a proxy's URL can hold."""
    try:
        done = subprocess.run(['gh', 'api', *args], capture_output=True, text=True, errors='replace', timeout=GH_SECONDS)
    except subprocess.TimeoutExpired:
        return None, f'gh gave no answer in {GH_SECONDS} s'
    except OSError as error:
        return None, f'gh did not start: {error.strerror}'
    why = re.sub(r'(\w+://)?\S*@', r'\1***@', ' '.join(done.stderr.split()))[:300]
    return (done.stdout.strip(), '') if done.returncode == 0 else (None, why or f'gh ended with {done.returncode}')


def difference() -> str:
    """The first path that is not, byte for byte, what HEAD holds; '' when there is none. git status can be told not to see a change: by the
    index's flags (skip-worktree, assume-unchanged), by settings (core.fileMode, core.autocrlf, core.trustctime) and by a clean filter."""
    changes = git('status', '--porcelain', '--untracked-files=all')
    if changes is None:
        return 'git status failed'
    if changes:
        return changes.splitlines()[0].split(maxsplit=1)[1]
    tree = subprocess.run(['git', 'ls-tree', '-rz', 'HEAD'], cwd=ROOT, env=GIT_ENV, capture_output=True)
    for entry in tree.stdout.split(b'\0')[:-1]:
        meta, name = entry.split(b'\t', 1)
        mode, _, blob = meta.decode().split()
        file = ROOT / os.fsdecode(name)
        try:
            link = file.is_symlink()
            data = os.fsencode(os.readlink(file)) if link else file.read_bytes()
            found = '120000' if link else '100755' if file.stat().st_mode & 0o100 else '100644'
        except OSError:
            return os.fsdecode(name)
        if found != mode or hashlib.new('sha1' if len(blob) == 40 else 'sha256', b'blob %d\0' % len(data) + data).hexdigest() != blob:
            return os.fsdecode(name)
    return '' if tree.returncode == 0 else 'git ls-tree failed'


def clean_head() -> str | None:
    """HEAD, when the tree holds exactly that commit (untracked files count as a change); None otherwise."""
    sha = git('rev-parse', 'HEAD')
    return sha if sha and not difference() else None


class Stop:
    """Ctrl-C, SIGTERM or SIGHUP asks the run to end: the loops look at `number`, and a queue client is told at once."""
    number = 0
    at = 0.0
    client: subprocess.Popen | None = None

    @classmethod
    def request(cls, number: int, _frame=None) -> None:
        if not cls.number:
            cls.number, cls.at = number, time.time()
        cls.tell_client()

    @classmethod
    def tell_client(cls) -> None:
        client, cls.client = cls.client, None if cls.number else cls.client
        if cls.number and client:
            threading.Thread(target=end_client, args=(client,), daemon=True).start()  # the run's last lines are still read


def matches(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in globs)  # '*' also crosses '/'


# A process that a check starts in a session of its own (npx, npm and Playwright do that) is not in the check's process group. So all that the
# engine starts gets a mark in its environment, which its children inherit: RANDOM NAMESPACE PID START ROOT, the last four of the run.
# Only /proc can tell it; where there is none, as on macOS, nothing is found. What else is in an environment never leaves marks().
PROC = Path('/proc')


def stat(pid: int | str) -> list[str]:
    """What /proc says about a process, from its state on: [0] state, [1] parent, [2] group, [3] session, [4] terminal, [19] start. [] when it is gone."""
    try:
        fields = (PROC / str(pid) / 'stat').read_text(errors='replace').rpartition(')')[2].split()
    except OSError:
        return []
    return fields if len(fields) > 19 else []


def started(pid: int | str) -> str:
    """When this process started, in ticks since the boot: with its number that names it for good. '' when it has ended."""
    fields = stat(pid)
    return fields[19] if fields and fields[0] not in 'ZX' else ''


def this_run() -> str:
    try:
        return f'{os.readlink(PROC / "self/ns/pid")} {os.getpid()} {started(os.getpid())} {ROOT}'  # a number counts only in its namespace
    except OSError:
        return ''


def marks() -> dict[int, str]:
    """The processes that an engine started, of any run and any tree, with their marks."""
    found = {}
    for folder in PROC.glob('[0-9]*'):
        with contextlib.suppress(OSError, ValueError):  # it has ended, or is another user's
            if mark := re.search(rb'(?:\A|\0)CI_RUN_MARK=([^\0]+)', (folder / 'environ').read_bytes()):
                found[int(folder.name)] = os.fsdecode(mark[1])
    return found


def line(pid: int) -> list[int]:
    """A process and all that it comes from, up to PID 1."""
    found = []
    while pid and pid not in found:
        found.append(pid)
        pid = int((stat(pid) or '00')[1])
    return found


def orphans() -> tuple[set[int], set[int]]:
    """What a run of this tree left behind that was killed before it could end it: what this run can end, and what it must not, because someone
    may be at work there. That is what has an open terminal, or is above or below one that has, as in a tmux that a check started. And when this
    run itself comes from the dead one, all under the first process that both come from. In neither: what this run comes from, and what is in its
    process group, such as the `tee` it pipes into, or is a helper of the queue's client. A run that is alive keeps all of its own."""
    here, left = this_run().split(' ', 3), {}
    for pid, mark in marks().items():
        run = mark.split(' ', 4)[1:]
        if len(run) == len(here) == 4 and (run[0], run[3]) == (here[0], here[3]) and started(run[1]) != run[2]:
            left[pid] = run
    if not left:
        return set(), set()
    above = {pid: line(pid) for pid in left}
    shells = {int(f.name) for f in PROC.glob('[0-9]*') if f.name.isdecimal() and started(f.name) and stat(f.name)[4:5] not in ([], ['0'])}
    keep = {pid for shell in shells for pid in line(shell) if pid in left} | {pid for pid in left if shells & left.keys() & set(above[pid])}
    own = line(os.getpid())
    if mine := [pid for pid in own if pid in left]:
        ours, groups = [left[pid] for pid in mine], (str(os.getpgrp()), os.environ.get('CI_QUEUED_GROUP'))
        keep |= {pid for pid, run in left.items() if run in ours and mine[-1] in above[pid]}
        session = str(os.getsid(0)) if VIA_QUEUE else ''  # the asker gives the queue's client one of its own: in it are this run and the client's helpers
        own += [pid for pid in left if (fields := stat(pid)) and (fields[2] in groups or fields[3] == session)]
    return left.keys() - keep - set(own), keep - set(own)


def end_orphans() -> None:
    """Before a run looks at any output: a build that goes on would overwrite the one of this run."""
    if left := orphans()[0]:
        note(f'a run of this tree was killed and left {len(left)} processes, which are ended now')
        Runner.stop(others=lambda: orphans()[0])
        if left := orphans()[0]:
            die(f'these processes of a killed run do not end, and could still write into this tree: {" ".join(map(str, sorted(left)))}')
    names = {}
    for pid in sorted(orphans()[1]):
        with contextlib.suppress(OSError):  # it has ended meanwhile
            names[str(pid)] = (PROC / str(pid) / 'comm').read_text(errors='replace').strip()
    if names:
        die('a run of this folder was killed, and these processes with its mark are in a terminal that is still open, or beside the shell of this run: '
            f'{", ".join(f"{pid} ({name})" for pid, name in names.items())}. This run ended none of them and tested nothing. One may be an old build '
            'that still writes into this folder; another may be a shell or a helper that a person, another agent or you yourself use. Look at each one '
            f'first: `ps -o pid,ppid,tty,lstart,args -p {",".join(names)}`. End only what you are sure is a leftover of the killed run, one at a time, '
            'with `kill NUMBER`, and start the run again. Ending a tmux server ends every terminal in it, also those not named here. If you can\'t tell '
            'whose one is, end nothing and ask', TREE_CHANGED if VIA_QUEUE else 2)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def load(name: str) -> dict:
    def once(pairs: list[tuple]) -> dict:  # JSON keeps the last of two equal keys, and says nothing
        if twice := sorted({k for k, _ in pairs if [key for key, _ in pairs].count(k) > 1}):
            die(f'{name}: twice in one object: {" ".join(twice)}')
        return dict(pairs)
    return json.loads((ROOT / '.bot-ci' / name).read_text(encoding='utf-8'), object_pairs_hook=once)


class Repo:
    def __init__(self) -> None:
        self.contract, config, self.map = load('contract.json'), load('checks.json'), load('e2e-map.json')
        if wrong := sorted(set(config) - {'comment'} ^ CONFIG_FIELDS):
            die(f'checks.json: unknown or missing: {" ".join(wrong)}')
        self.checks: dict[str, dict] = config['checks']
        self.groups, self.env, self.server = config['input_groups'], config['env'], config['server']
        self.tier_env, self.slug = config['tier_env'], config['repo']
        self.setup_seconds = config['setup']['timeout_seconds']
        self.base, self.generated, self.keep_env = config['base'], config['generated'], config['keep_env']
        if set(self.checks) != set(self.contract['checks']):
            die(f'checks.json and contract.json differ: {sorted(set(self.checks) ^ set(self.contract["checks"]))}')
        self.has_git = git('rev-parse', '--show-toplevel') == str(ROOT)
        self.files = self._files()
        self.strays = self._strays()
        self._validate()
        common = git('rev-parse', '--path-format=absolute', '--git-common-dir') if self.has_git else None
        self.records = Path(common) / 'local-ci' if common else None
        self.stamps = Path(git('rev-parse', '--absolute-git-dir')) if self.has_git else None  # one per worktree, like its output
        self._hashes: dict[str, str] = {}

    def _validate(self) -> None:
        """A mistyped name in checks.json must stop the run: it would make a check pass forever, or never run."""
        if empty := sorted(name for name, globs in self.groups.items() if not (isinstance(globs, list) and globs)):
            die(f'checks.json: these input_groups are not a list, or are empty: {" ".join(empty)}')
        for name, check in self.checks.items():
            if wrong := sorted(set(check) - CHECK_FIELDS | {'tier', 'run', 'inputs'} - set(check)):
                die(f'checks.json: {name}: unknown or missing: {" ".join(wrong)}')
            if not (isinstance(check['inputs'], list) and self.input_globs(name)):
                die(f'checks.json: {name}: inputs must be a list that is not empty, or its first pass would count forever')
        for row in self.map['rows']:
            if set(row) != {'glob', 'e2e'} or not (row['e2e'] == 'none' or isinstance(row['e2e'], list) and row['e2e']):
                die(f'e2e-map.json: a row is a "glob" and "e2e", a list of checks or "none": {json.dumps(row, ensure_ascii=False)}')
            if not any(matches(path, [row['glob']]) for path in self.files):
                die(f'e2e-map.json: this glob matches no file: {row["glob"]}')
        if self.has_git:
            listed = git('ls-files', '-sz')
            if listed is None:
                die('git could not list the tracked files')
            tracked = listed.split('\0')[:-1]
            if any(line.startswith('160000 ') for line in tracked):
                die('this repo has a submodule, and the engine cannot see a change inside one: it does not support submodules')
            names = [line.split('\t', 1)[1] for line in tracked]
            if lost := [n for n in names if any(matches(str(p), self.generated) for p in (n, *Path(n).parents))]:
                die(f'checks.json: generated covers tracked files, which a tree without git would leave out: {" ".join(lost)}')
        globs = {g for name in self.checks for g in self.input_globs(name)}
        if empty := sorted(g for g in globs if not any(matches(path, [g]) for path in self.files)):
            die(f'checks.json: these inputs match no file: {" ".join(empty)}')
        e2e = [name for name in self.checks if self.is_e2e(name)]
        if lost := sorted({g for row in self.map['rows'] for g in self.selects(row) if not any(matches(name, [g]) for name in e2e)}):
            die(f'e2e-map.json: these select no e2e check: {" ".join(lost)}')
        needs = {name: check.get('needs', []) for name, check in self.checks.items()}
        if wrong := sorted({n for names in needs.values() for n in names} - set(self.checks)):
            die(f'checks.json: needs names no such check: {" ".join(wrong)}')
        if wrong := sorted(n for n in self.checks if self.needs_git(n) and needs[n]):
            die(f'checks.json: a check with "git" runs before the others, so it can need none: {" ".join(wrong)}')
        try:
            graphlib.TopologicalSorter(needs).prepare()
        except graphlib.CycleError as error:
            die(f'checks.json: these checks need each other: {" ".join(error.args[1])}')

    @staticmethod
    def selects(row: dict) -> list[str]:
        return [] if row['e2e'] == 'none' else row['e2e']

    def input_globs(self, name: str) -> list[str]:
        return [g for item in self.checks[name]['inputs'] for g in self.groups.get(item, [item])]

    def tier_vars(self, name: str, tier: str) -> dict[str, str]:
        """The tier's variables that the check's command, or the server it uses, names. They are in its key, and it gets no others."""
        check = self.checks[name]
        text = json.dumps([check['run'], [self.env, self.server] if check.get('serve') else []])
        return {k: v for k, v in self.tier_env[tier].items() if k in text}

    def _files(self) -> list[str]:
        """Tracked files and new files that are not ignored; with no git, every file outside installs and output."""
        if self.has_git:
            out = subprocess.run(['git', 'ls-files', '-coz', '--exclude-standard'], cwd=ROOT, env=GIT_ENV, capture_output=True, check=True)
            names = [utf8(name) for name in out.stdout.split(b'\0')]
        else:
            names = []
            for folder, dirs, files in os.walk(ROOT):
                dirs[:] = [d for d in dirs if d != '.git' and not matches(os.path.relpath(os.path.join(folder, d), ROOT), self.generated)]
                links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]  # git lists a symlinked folder as a file
                names += [utf8(os.fsencode(os.path.relpath(os.path.join(folder, f), ROOT))) for f in files + links]
        there = sorted(n for n in set(names) if n and ((ROOT / n).is_file() or (ROOT / n).is_symlink()))
        if odd := [n for n in there if ODD_NAME.search(n)]:  # in a list with one name per line, it would stand for other files
            die(f'a file name holds a line break or another control character: {odd[0]!r}. Rename the file: a check could miss what is in it')
        return there

    def _strays(self) -> list[str]:
        """Ignored files outside the generated folders, such as .env.local: git status hides them, but a build can read them."""
        if not self.has_git:
            return []
        out = git('ls-files', '-oiz', '--exclude-standard', '--directory')
        if out is None:
            die('git could not list the ignored files')
        return sorted(n for n in out.split('\0') if n and not matches(n.rstrip('/'), self.generated))

    def in_tier(self, tier: str) -> list[str]:
        order = ['fast', 'medium', 'full']
        return [n for n, c in self.checks.items() if order.index(c['tier']) <= order.index(tier)]

    def is_e2e(self, name: str) -> bool:
        return bool(self.contract['checks'][name].get('e2e'))

    def always(self, name: str) -> bool:
        """A check that also reads something outside the repo (such as advisories): it is never skipped as unchanged."""
        return bool(self.checks[name].get('always'))

    def needs_git(self, name: str) -> bool:
        """A check that compares with another commit: a Colab tree has no .git, so --ask runs it here, before it asks the queue."""
        return bool(self.checks[name].get('git'))

    def key(self, name: str, tier: str) -> str:
        check = self.checks[name]
        globs = self.input_globs(name) + ENGINE_FILES
        shared = [self.env, self.server] if check.get('serve') else []
        parts = [name, check, self.contract['checks'][name], self.tier_vars(name, tier), shared]
        if self.needs_git(name):  # its result also depends on the commits it can compare with
            parts.append([git('merge-base', 'HEAD', f'refs/remotes/origin/{b}') if self.has_git else None for b in self.contract['release_branches']])
        digest = hashlib.sha256(json.dumps(parts, sort_keys=True).encode())
        for path in self.files:
            if matches(path, globs):
                if path not in self._hashes:
                    file = ROOT / path
                    kind = f'{os.readlink(file) if file.is_symlink() else ""}\0{file.lstat().st_mode & 0o100}\0'  # what git tracks beside the content
                    self._hashes[path] = hashlib.sha256(kind.encode() + (file.read_bytes() if file.is_file() else b'')).hexdigest()
                digest.update(f'{path}\0{self._hashes[path]}\n'.encode())
        for stray in self.strays:  # a pass or an output made with such a file never counts for the commit alone
            for path in (ROOT / stray, *sorted((ROOT / stray).rglob('*'))):
                digest.update(f'{path}\0{path.lstat().st_mtime_ns}\0{path.lstat().st_size}\n'.encode())
        return digest.hexdigest()

    def passed(self, name: str, key: str, queue_only: bool) -> bool:
        path = self.records / name / key if self.records and not self.always(name) else None
        return bool(path and path.is_file() and (not queue_only or ' queue' in path.read_text(encoding='utf-8')))

    def record(self, name: str, key: str, text: str) -> None:
        if not self.records:
            return
        folder = self.records / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / key).write_text(text + '\n', encoding='utf-8')
        for old in sorted(folder.iterdir(), key=lambda p: p.stat().st_mtime)[:-30]:
            old.unlink(missing_ok=True)

    def record_flaky(self, tests: list[str], log: str | None) -> None:
        """Count the tests that passed on a retry, and say where the log of the last time is."""
        if not (self.records and tests):
            return
        self.records.mkdir(parents=True, exist_ok=True)
        path = self.records / 'flaky.json'
        with locked(self.records.resolve()):
            try:
                seen = json.loads(path.read_text(encoding='utf-8'))
                if not all(isinstance(entry['count'], int) for entry in seen.values()):
                    raise ValueError('a count is not a number')
            except FileNotFoundError:
                seen = {}
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
                broken = path.with_name(f'{path.name}.broken-{time.time_ns()}')
                os.replace(path, broken)
                note(f'the record of flaky tests was broken ({type(error).__name__}): it is now {broken}, and a new one starts')
                seen = {}
                aside = [file for file in self.records.iterdir() if re.fullmatch(r'flaky\.json\.broken-\d+', file.name)]
                for old in sorted(aside, key=lambda file: int(file.name.rpartition('-')[2]))[:-BROKEN_COUNT]:
                    try_to('delete an old broken record', old.unlink)
            for test in tests:
                seen[test] = {'count': seen.get(test, {}).get('count', 0) + 1, 'last': int(time.time()), **({'log': log} if log else {})}
            handle, new = tempfile.mkstemp(prefix='.flaky-', dir=self.records)  # beside it, so that the rename is one step
            try:
                with open(handle, 'wb') as file:
                    file.write((json.dumps(seen, ensure_ascii=False, indent=1) + '\n').encode(errors='replace'))
                os.replace(new, path)
            except BaseException:
                os.unlink(new)
                raise

    def keep_log(self, name: str, tier: str, commit: str, result: str, seconds: float, text: str) -> str | None:
        """Keep the log of a check that ended, and return its path."""
        if not self.records:
            return None
        folder = self.records.resolve() / '_logs'  # no check that the queue accepts has a name with this first character
        folder.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            folder.mkdir(mode=0o700)
        with locked(folder) as at:
            os.fchmod(at, 0o700)  # fails when the folder is another user's
            own = {'check': re.sub(r'[^\w:,.-]', '_', name)[:100], 'tier': tier, 'commit': commit}
            earlier = [found for file in os.listdir(at) if (found := LOG_NAME.fullmatch(file))]
            attempt = 1 + max((int(e['attempt']) for e in earlier if own.items() <= e.groupdict().items()), default=0)
            file = f'{own["check"]}.{tier}.{commit}.{attempt}.{result}.log'
            handle = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=at)
            try:
                with open(handle, 'wb') as log:
                    log.write((f'{name}: {result} after {round(seconds)} s, {tier} tier, attempt {attempt} at {commit}, '
                               f'ended {time.strftime("%Y-%m-%d %H:%M:%S %z")} in {ROOT}\n\n{text}\n').encode(errors='replace'))
            except BaseException:
                os.unlink(file, dir_fd=at)
                raise
            try_to('delete old logs', self._prune_logs, at, earlier, own['check'] if result == 'pass' else None)
        return str(folder / file)

    @staticmethod
    def _prune_logs(at: int, earlier: list[re.Match], passed: str | None) -> None:
        """Delete the logs that are too old or too many, and the older passes of the check that has just passed. Other files stay."""
        ages = {}
        for found in earlier:
            with contextlib.suppress(FileNotFoundError):  # a run that did not wait for the lock
                ages[found] = time.time() - os.stat(found[0], dir_fd=at, follow_symlinks=False).st_mtime
        newest = [found for found in sorted(ages, key=ages.__getitem__) if found['result'] != 'pass']
        surplus = newest[LOG_COUNT if passed else LOG_COUNT - 1:]  # the log just written is not in the list
        for found, age in ages.items():
            if age > LOG_DAYS * 86400 or found in surplus or (found['result'], found['check']) == ('pass', passed):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(found[0], dir_fd=at)

    # A check with an "output" folder (the build) leaves a stamp, so no check tests the output of other sources.
    def _output_state(self, name: str, key: str) -> str:
        digest = hashlib.sha256(key.encode())
        out = ROOT / self.checks[name]['output']
        for path in sorted(p for p in out.rglob('*') if p.is_file()):
            digest.update(f'{path.relative_to(out)}\0'.encode() + hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()

    def output_ok(self, name: str, key: str) -> bool:
        stamp = self.stamps / f'ci-output-{name}' if self.stamps else None
        return bool(stamp and stamp.is_file() and stamp.read_text() == self._output_state(name, key))

    def stamp_output(self, name: str, key: str) -> None:
        if self.stamps:
            (self.stamps / f'ci-output-{name}').write_text(self._output_state(name, key))

    def changed_paths(self, base: str) -> list[str] | None:
        """The paths that differ from the fork point with base; None when git can't tell."""
        ref = f'refs/remotes/{base}' if base == self.base else base  # a local branch or tag can have the short name too
        fork = git('merge-base', 'HEAD', ref) if self.has_git else None
        if not fork:
            return None
        diff = git('diff', '--name-only', '--no-renames', '--ignore-submodules=none', '-z', fork)
        new = git('ls-files', '-oz', '--exclude-standard')
        return None if diff is None or new is None else sorted({*diff.split('\0'), *new.split('\0')} - {''})

    def e2e_for_paths(self, base: str) -> tuple[set[str], str]:
        every = {n for n in self.checks if self.is_e2e(n)}
        paths = self.changed_paths(base)
        if paths is None:
            return every, f'git cannot say what changed since {base}: the full e2e set'
        picked: set[str] = set()
        for path in paths:
            rows = [r for r in self.map['rows'] if fnmatch.fnmatchcase(path, r['glob'])]
            if not rows:
                return every, f'{path} has no row in the e2e map: the full e2e set'
            for row in rows:
                picked |= {n for n in every if matches(n, self.selects(row))}
        return picked, f'{len(paths)} changed paths select {len(picked)} of {len(every)} e2e checks'


class Plan:
    """For each check: its key, and either no reason (it runs) or the reason it is skipped."""

    def __init__(self, repo: Repo, tier: str, base: str, only: list[str] | None, queue_only: bool) -> None:
        self.repo, self.tier = repo, tier
        in_tier = repo.in_tier(tier)
        selected = {n for n in repo.checks if repo.is_e2e(n)}
        if only is not None:
            wrong = [n for n in only if n not in in_tier]
            if wrong:
                die(f'not checks of the {tier} tier: {" ".join(wrong)}')
        elif tier == 'medium':
            selected, why = repo.e2e_for_paths(base)
            note(why)
        self.keys = {n: repo.key(n, tier) for n in repo.checks}
        self.skip: dict[str, str] = {}
        for name in repo.checks:
            if name not in in_tier:
                self.skip[name] = 'not-in-tier'
            elif only is not None and name not in only:
                self.skip[name] = 'not-requested'
            elif repo.is_e2e(name) and name not in selected:
                self.skip[name] = 'not-selected'
            elif repo.needs_git(name) and not repo.has_git:
                self.skip[name] = 'no-git'  # never a pass: --ask ran it before the queue was asked
            elif repo.passed(name, self.keys[name], queue_only):
                self.skip[name] = 'unchanged'
        for name in self.todo:  # a check that runs needs the real output of the checks before it
            for need in repo.checks[name].get('needs', []):
                if need in self.skip and 'output' in repo.checks[need] and not repo.output_ok(need, self.keys[need]):
                    del self.skip[need]

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.keys, sort_keys=True).encode()).hexdigest()

    @property
    def todo(self) -> list[str]:
        return [n for n in self.repo.checks if n not in self.skip]


class Runner:
    def __init__(self, plan: Plan) -> None:
        self.plan, self.repo = plan, plan.repo
        self.tmp = Path(tempfile.mkdtemp(prefix='repo-ci-'))
        self.server: subprocess.Popen | None = None
        self.server_ok: bool | None = None
        self.running: dict[str, tuple[subprocess.Popen, float]] = {}
        head = git('rev-parse', 'HEAD') or '0' * 40
        self.commit = head[:12] + ('' if clean_head() == head else '-changed')  # what the kept logs are named after
        self.began: dict[str, float] = {}  # the checks that started and whose log is not kept yet
        self.kept: dict[str, tuple[str, str]] = {}  # the result and the path of each kept log
        self.slots = int(os.environ.get('CI_JOBS') or max(2, min(4, (os.cpu_count() or 2) // 2)))
        # A variable left in the caller's shell must not change what a check does.
        self.env = {k: v for k, v in os.environ.items() if matches(k, [*KEEP_ENV, *self.repo.keep_env])}
        self.env |= {'CI': '1', 'PYTHONDONTWRITEBYTECODE': '1', 'CI_TMP': str(self.tmp), 'CI_FILE_LIST': str(self.tmp / 'files'), **self.repo.tier_env[plan.tier]}
        (self.tmp / 'files').write_text(''.join(f'{f}\n' for f in self.repo.files), encoding='utf-8')

    @staticmethod
    def echo(text: str) -> None:
        for line in text.splitlines():
            say(unmarked(line))

    def spawn(self, command: list[str], log: str, env: dict[str, str]) -> subprocess.Popen:
        """Start a command in a process group of its own, with a mark by which stop() finds what it starts outside of that group."""
        mark = f'{os.urandom(16).hex()} {this_run()}'
        with open(self.tmp / log, 'w', encoding='utf-8') as out:
            process = subprocess.Popen(command, cwd=ROOT, env={**env, 'CI_RUN_MARK': mark}, stdin=subprocess.DEVNULL, stdout=out,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        process.mark = mark
        return process

    def setup(self) -> bool:
        started = time.time()
        browser = any(self.repo.checks[n].get('browser') for n in self.plan.todo)
        process = self.spawn(['bash', 'scripts/ci-setup.sh', 'install', *(['browser'] if browser else [])], 'setup.log', self.env)
        limit = self.repo.setup_seconds
        while (status := process.poll()) is None and not Stop.number and time.time() - started <= limit:
            time.sleep(0.1)
        if status is None:
            self.stop(process)
        self.echo(read_log(self.tmp / 'setup.log'))
        if status is None and not Stop.number:
            note(f'the setup ran over its timeout of {limit} s')
        say(f'ci: setup {round(time.time() - started)}')
        return status == 0

    def serve(self) -> bool:
        """Start the shared preview server once, on a free port; True when it answers."""
        if self.server_ok is not None:
            return self.server_ok
        self.env['CI_SERVER_PORT'] = str(free_port())
        self.env |= {k: re.sub(r'\$(\w+)', lambda m: self.env[m[1]], v) for k, v in self.repo.env.items()}
        self.server = self.spawn(['bash', '-c', 'exec ' + self.repo.server['run']], 'server.log', self.env)
        url = self.repo.server['url'].replace('$CI_SERVER_PORT', self.env['CI_SERVER_PORT'])
        import urllib.request  # slow to load, and few runs have a server
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.server_ok = False
        for _ in range(120):
            if Stop.number:
                break
            try:
                opener.open(url, timeout=2).close()
                self.server_ok = True
                break
            except OSError:
                time.sleep(0.25)
        if not self.server_ok:
            note('the preview server did not start')
            self.echo(read_log(self.tmp / 'server.log'))
        return self.server_ok

    def start(self, name: str) -> None:
        env = {**self.env, 'CI_FREE_PORT': str(free_port()), 'CI_FLAKY_FILE': str(self.tmp / f'{name}.flaky')}
        for hidden in self.repo.tier_env[self.plan.tier].keys() - self.repo.tier_vars(name, self.plan.tier).keys():
            del env[hidden]
        process = self.spawn(['bash', '-c', self.repo.checks[name]['run']], f'{name}.log', env)
        self.began[name] = time.time()
        self.running[name] = (process, self.began[name])

    @staticmethod
    def stop(*processes: subprocess.Popen, others: Callable[[], set[int]] | None = None) -> None:
        """End whole process groups, and what they started outside of them: TERM, two seconds, KILL. The queue's client kills a cancelled run
        after five. others: gives the processes to end beside the groups; without it, those with a mark of these processes."""
        def signalled(process: subprocess.Popen, sig: int) -> bool:
            process.poll()
            try:
                os.killpg(process.pid, sig)
                return True
            except ProcessLookupError:
                return False

        def outside() -> set[int]:
            mine, groups, found = {getattr(p, 'mark', None) for p in processes}, {p.pid for p in processes}, set()
            for pid in [pid for pid, mark in marks().items() if mark in mine]:
                with contextlib.suppress(OSError):
                    if os.getpgid(pid) not in groups:  # the group gets its signal as one
                        found.add(pid)
            return found

        for sig, grace in ((signal.SIGTERM, 2), (signal.SIGKILL, 1)):
            for process in processes:
                signalled(process, sig)
            end, told = time.time() + grace, set()
            while (left := (others or outside)()) or any([signalled(process, 0) for process in processes]):
                for pid in left - told:  # also one that came since the last look
                    with contextlib.suppress(OSError):
                        os.kill(pid, sig)
                told |= left
                if time.time() >= end:
                    break
                time.sleep(0.05)

    def stopped(self, pending: list[str]) -> int:
        """The run was told to stop: every check still gets its one result line."""
        for name, (_, began) in self.running.items():
            say(f'ci: result fail {name} {round(time.time() - began)}')
        for name in pending:
            say(f'ci: result skip {name} stopped')
        note(f'stopped by {signal.Signals(Stop.number).name}')
        return 128 + Stop.number

    def keep(self, name: str, result: str, text: str) -> str | None:
        path = try_to(f'keep the log of {name}', self.repo.keep_log, name, self.plan.tier, self.commit, result, time.time() - self.began.pop(name), text)
        if path:
            self.kept[name] = result, path
        return path

    def finish(self, name: str, status: int | None, seconds: float) -> bool:
        ok = status == 0
        text = try_to(f'read the log of {name}', read_log, self.tmp / f'{name}.log') or ''
        lines = text.splitlines()
        say(f'--- {name}')
        self.echo('\n'.join(lines[-3:] if ok else lines[-300:]))
        if status is None:
            note(f'{name} ran over its timeout of {self.repo.contract["checks"][name]["timeout_seconds"]} s')
        if ok and Repo().key(name, self.plan.tier) != self.plan.keys[name]:
            note(f'{name} passed, but its input files changed while it ran: that proves nothing, so it counts as a fail')
            ok = False
        output = self.repo.checks[name].get('output')
        if ok and output and not any(p.is_file() for p in (ROOT / output).rglob('*')):
            note(f'{name} passed, but its output folder {output} holds no file: a check after it could test an old build, so it counts as a fail')
            ok = False
        flaky_file = self.tmp / f'{name}.flaky'
        flaky = [masked_name(test) for test in read_log(flaky_file, mask=str).splitlines()] if flaky_file.is_file() else []
        log = self.keep(name, 'fail' if not ok else 'flaky' if flaky else 'pass', text)
        if flaky:
            note(f'the first failure of {flaky[0]}, which passed on its retry:')
            for line in first_failure(text, flaky[0]):
                say(f'  | {line}')
        for test in flaky:
            say(f'ci: flaky {test}')
        try_to('record the flaky tests', self.repo.record_flaky, flaky, log)
        say(f'ci: result {"pass" if ok else "fail"} {name} {round(seconds)}')
        if ok:  # without its record the check only runs again
            try_to(f'record the pass of {name}', self.repo.record, name, self.plan.keys[name], f'pass {round(seconds)} local')
            if 'output' in self.repo.checks[name]:
                try_to(f'record the output of {name}', self.repo.stamp_output, name, self.plan.keys[name])
        return ok

    def run(self) -> int:
        for name, reason in self.plan.skip.items():
            say(f'ci: result skip {name} {reason}')
        pending = self.plan.todo
        if not pending:
            say('ci: setup 0')
            note('nothing to run')
            return 0
        ready = self.setup()
        if Stop.number:
            return self.stopped(pending)
        if not ready:
            for name in pending:
                say(f'ci: result skip {name} setup-failed')
            return 2
        failed: list[str] = []
        lost: set[str] = set()  # checks that could not run because one they need failed
        while pending or self.running:
            if Stop.number:
                return self.stopped(pending)
            for name in list(pending):
                needs = self.repo.checks[name].get('needs', [])
                bad = [n for n in needs if n in failed or n in lost]
                if bad:
                    say(f'ci: result skip {name} {bad[0]}-failed')
                    lost.add(name)
                    pending.remove(name)
                elif len(self.running) < self.slots and not any(n in pending or n in self.running for n in needs):
                    pending.remove(name)
                    if self.repo.checks[name].get('serve') and not self.serve():
                        say(f'ci: result fail {name} 0')
                        failed.append(name)
                    else:
                        self.start(name)
            for name, (process, began) in list(self.running.items()):
                seconds, status = time.time() - began, process.poll()
                if status is None:
                    if seconds <= self.repo.contract['checks'][name]['timeout_seconds']:
                        continue
                self.stop(process)  # also what a check that ended by itself left running
                del self.running[name]
                if not self.finish(name, status, seconds):
                    failed.append(name)
            time.sleep(0.1)
        note(f'failed: {" ".join(failed)}' if failed else 'every check that ran passed')
        return 1 if failed else 0

    def close(self) -> None:
        self.stop(*[process for process, _ in self.running.values()], *([self.server] if self.server else []))
        # The run was stopped, or ended by an error. The results are out, and the folder goes before the logs are kept: that can take time.
        logs = {name: try_to(f'open the log of {name}', open, self.tmp / f'{name}.log', 'rb') for name in self.began}
        shutil.rmtree(self.tmp, ignore_errors=True)
        for name, log in logs.items():
            if Stop.number and time.time() - Stop.at >= STOP_SECONDS:
                note(f'the log of {name} is not kept: the run was stopped, and there is no time left')
            elif log:
                self.keep(name, 'fail', f"{try_to(f'read the log of {name}', read_log, log) or ''}\nstopped before it ended")
        for name, (result, path) in self.kept.items():
            if result != 'pass':
                note(f'the log of {name} ({result}): {path}')
        if passed := [path for result, path in self.kept.values() if result == 'pass']:
            note(f'the logs of the checks that passed: {Path(passed[0]).parent}')


def run_here(plan: Plan) -> int:
    runner = Runner(plan)
    try:
        return runner.run()
    finally:
        runner.close()


def run_git_checks(plan: Plan) -> int:
    """Run the checks that need git here, on the clean commit: Colab can't. Their passes count as the queue's; plan drops them."""
    names = [n for n in plan.todo if plan.repo.needs_git(n)]
    if not names:
        return 0
    note(f'these compare with another commit, which Colab has no history for, so they run here first: {" ".join(names)}')
    mine = copy.copy(plan)
    mine.skip = {n: plan.skip.get(n, 'asked-after-these') for n in plan.repo.checks if n not in names}
    status = run_here(mine)
    if status == 0:
        for name in names:
            try_to(f'record the pass of {name}', plan.repo.record, name, plan.keys[name], 'pass here, before the queue was asked')
            plan.skip[name] = 'passed-here'
    return status


def end_client(client: subprocess.Popen) -> None:
    """End the queue client and what it started."""
    if client.poll() is None:
        client.terminate()  # it passes the signal on to a run in this tree, which is in a process group of its own
        try:
            client.wait(15)
        except subprocess.TimeoutExpired:
            pass
    Runner.stop(client)  # the rest of its group, such as its wait for an answer


def went_ahead(request: str | None) -> bool:
    """Whether the queue itself let this request run here. The client also runs it here when no host served the request."""
    if not request:
        return False
    done = subprocess.run([CLIENT, 'status', request], capture_output=True, text=True)
    try:
        return json.loads(done.stdout)['answer']['own_run'] is True
    except (ValueError, KeyError, TypeError):
        return False


def ask_queue(plan: Plan, sha: str) -> tuple[int, str]:
    """Ask the CI queue for the tier at sha. It answers with a Colab result, or tells the client to run it here.

    Returns the exit status and where it came from: 'colab', 'cmd' (run here on the queue's go-ahead), 'records' (every check
    passed through the queue before), or anything else when the queue gave no result for this commit.
    """
    repo, tier = plan.repo, plan.tier
    note('the queue may run this in this tree: change no file until it ends')
    if not plan.todo:
        return run_here(plan), 'records'
    if not os.access(CLIENT, os.X_OK):
        note(f'no CI queue client at {CLIENT}: running here')
        return run_here(plan), 'local'
    able = subprocess.run([CLIENT, 'capabilities'], capture_output=True, text=True).stdout.split()
    branch = os.environ.get('CI_BRANCH') or git('branch', '--show-current')
    if 'branch' in able and 'branch-utf8' not in able and branch and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/+@-]{0,254}', branch):
        die(f'the queue client refuses the branch name {branch!r}, so nothing was run: it takes at most 255 ASCII letters, digits and ._/+@-, and a letter '
            'or digit first. Push to another name (git push origin HEAD:refs/heads/NAME), or, to ask without a push, set CI_BRANCH=NAME')
    if status := run_git_checks(plan):
        return status, 'cmd'
    if not plan.todo:
        return 0, 'records'
    here = ['bash', 'scripts/ci.sh', f'--{tier}', '--checks', ' '.join(plan.todo)]
    git_dir = git('rev-parse', '--absolute-git-dir')
    args = [CLIENT, 'run', '--git-dir', git_dir, '--sha', sha, '--job', tier, '--records', f'{git_dir}/colab-ci']
    if 'checks' in able:
        args += ['--checks', ' '.join(plan.todo)]
    if 'branch' in able and branch:
        args += ['--branch', branch]
    for name, reason in plan.skip.items():
        note(f'not asked for: {name} ({reason})')
    note(f'asking the queue for {tier} at {sha}: {" ".join(plan.todo)}')
    answer: dict = {}
    text = ''  # the result lines of a run in this tree
    with tempfile.TemporaryDirectory(prefix='repo-ci-') as folder:
        outcome = Path(folder) / 'outcome'  # the client says here who decided its exit status
        env = {**os.environ, 'CI_VIA_QUEUE': '1', 'CI_QUEUED_SHA': sha, 'CI_QUEUED_KEYS': plan.digest, 'COLAB_CI_OUTCOME': str(outcome),
               'CI_QUEUED_GROUP': str(os.getpgrp())}
        client = Stop.client = subprocess.Popen([*args, '--', *here], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True,
                                                start_new_session=True)
        try:
            Stop.tell_client()  # when the stop came before the client was known
            for line in client.stdout:
                print(line, end='', flush=True)
                if line.startswith('ci: '):
                    text += line
                elif line.startswith('{'):
                    try:
                        answer = json.loads(line)
                    except ValueError:
                        pass
            status = client.wait()
        finally:
            Stop.client = None
            client.stdout.close()  # so that a client whose output nobody reads any more can't block
            end_client(client)
        try:
            said = json.loads(outcome.read_text(encoding='utf-8'))
            source, request = said['by'], said['id']
        except (OSError, ValueError, KeyError, TypeError):
            source, request = 'unknown', None
    colab = source == 'colab' and answer.get('tier') in ('colab', 'colab-free') and Path(answer.get('log') or '/none').is_file()
    keys = plan.keys
    if colab:
        text = Path(answer['log']).read_text(encoding='utf-8', errors='replace')
    elif went_ahead(request):
        now = Repo()  # a file that came while the request waited, such as .env.local, is in the keys of the run here, not in the plan's
        keys = {n: now.key(n, tier) for n in now.checks}
    else:
        keys, source = {}, 'local' if source == 'cmd' else source
    passes = dict(re.findall(r'^ci: result pass (\S+) (\d+)', text, re.M))
    unproven = [n for n in plan.todo if n not in passes and not repo.passed(n, plan.keys[n], queue_only=True)]
    if status == 0 and unproven:  # an exit status alone proves nothing
        note(f'the run ended with 0, but no pass was reported for {" ".join(unproven)}: that counts as a fail')
        status, source = 1, 'incomplete'
    for name, seconds in passes.items():  # only here is a pass recorded as the queue's
        if name in plan.keys and keys.get(name) == plan.keys[name]:
            try_to(f'record the pass of {name}', repo.record, name, plan.keys[name], f'pass {seconds} queue {request}')
    if colab:
        try_to('record the flaky tests', repo.record_flaky, re.findall(r'^ci: flaky (.+)$', text, re.M), answer['log'])
        for line in re.findall(r'^ci: (?:setup|flaky|result (?:pass|fail)) .*$', text, re.M):
            note(f'colab: {line[4:]}')
        note(f'the Colab log: {answer["log"]}')
    return status, source


def origin_slug() -> str:
    """OWNER/REPO of origin on GitHub. Never the URL: it can hold a token."""
    found = re.search(r'(?:^|[/@.])github\.com(?::\d+)?[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$', git('remote', 'get-url', 'origin') or '')
    return found[1] if found else 'not on github.com'


def not_as_on_github(repo: Repo, tier: str, base: str, sha: str) -> str:
    """Why --report must refuse: origin, or a branch that decides what the tier tests, is not what GitHub has. '' when all is well."""
    if (slug := origin_slug()).lower() != repo.slug.lower():
        return f'origin is {slug}, but checks.json says {repo.slug}'
    releases = [f'origin/{b}' for b in repo.contract['release_branches']]
    refs = {base} if tier == 'medium' else set()
    if tier == 'full':
        refs |= {b for b in releases if git('rev-parse', '--verify', f'refs/remotes/{b}') == sha}
    if any(repo.needs_git(n) for n in repo.in_tier(tier)):
        refs |= set(releases)
    for ref in sorted(refs):
        branch = ref.removeprefix('origin/')
        note(f'asking GitHub where {branch} is')
        there, why = gh(f'repos/{repo.slug}/git/ref/heads/{branch}', '--jq', '.object.sha')
        if not there:
            return f'GitHub did not say where {ref} is: {why or "an empty answer"}'
        if there != git('rev-parse', '--verify', f'refs/remotes/{ref}'):
            return f'{ref} here is not where it is on GitHub: run git fetch origin +refs/heads/{branch}:refs/remotes/origin/{branch}'
    return ''


def report(tier: str, status: int, sha: str, source: str, base: str) -> int:
    """Post the tier's commit status on sha, the commit the run started from, unless the run proves nothing about it."""
    why = ''
    slug = origin_slug()
    if status >= 128:
        why = 'the run was stopped'
    elif source == 'cmd' and status == TREE_CHANGED:
        why = 'the queued run found a reason not to begin, see the error above, and nothing was run'
    elif source not in ('colab', 'cmd', 'records'):
        why = 'no result came through the CI queue'
    elif clean_head() != sha:
        why = f'HEAD or the tree has changed since the run started at {sha}'
    elif strays := (now := Repo()).strays:
        why = f'git ignores {", ".join(strays)}, which a build can read'
    elif slug.lower() != now.slug.lower():
        why = f'origin is {slug}, but checks.json says {now.slug}'
    if Stop.number:  # looked at last: a stop during the checks above counts too
        why, status = 'the run was stopped', 128 + Stop.number
    if why:
        note(f'{STATUS[tier]} not posted: {why}')
        return status or 1
    state = 'success' if status == 0 else 'failure'
    done, why = gh(f'repos/{slug}/statuses/{sha}', '-f', f'state={state}', '-f', f'context={STATUS[tier]}',
                   '-f', f'description={tier}{f" against {base}" if tier == "medium" else ""}: exit {status}', '--silent')
    note(f'posted {STATUS[tier]} {state} on {sha}' if done is not None else f'{STATUS[tier]} not posted: {why}')
    return status or (1 if done is None else 0)


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False, usage='bash scripts/ci.sh --fast|--medium|--full [options]; see --help')
    tiers = parser.add_mutually_exclusive_group(required=True)
    for tier in ('fast', 'medium', 'full'):
        tiers.add_argument(f'--{tier}', dest='tier', action='store_const', const=tier)
    for flag in ('--ask', '--list', '--report'):
        parser.add_argument(flag, action='store_true')
    parser.add_argument('--checks')
    parser.add_argument('--base')
    args = parser.parse_args()
    only = args.checks.split() if args.checks is not None else None
    if only == []:
        die('--checks needs at least one check name')
    if args.report and (args.list or not args.ask or only is not None or args.base is not None):
        die('--report needs --ask, the whole tier and no --base: nothing less may turn a status green')
    if not args.list:
        end_orphans()
    sha = clean_head()  # before any file is read: --report compares with it after the run
    repo = Repo()
    base = args.base or repo.base
    if not args.list and (args.ask or (args.tier == 'full' and repo.has_git)) and not (repo.has_git and sha):
        die('this tests a commit, and the tree has uncommitted or untracked files, or files marked skip-worktree or assume-unchanged, '
            'or a file that is not byte for byte the commit\'s (core.fileMode, core.autocrlf or a filter can hide that from git status); '
            f'the first: {(difference() or "none now, so it changed meanwhile") if repo.has_git else "there is no git repository"}',
            TREE_CHANGED if VIA_QUEUE else 2)
    handed_back = VIA_QUEUE and not args.ask  # the asker checked the head, and another worktree's fetch may have moved it since
    if args.tier == 'full' and repo.has_git and not args.list and not handed_back:
        releases = [f'origin/{b}' for b in repo.contract['release_branches']]
        if sha not in [git('rev-parse', '--verify', f'refs/remotes/{b}') for b in releases]:
            die(f'the full tier runs only for a commit on the head of {" or ".join(releases)}: fetch, then check out that head')
    if args.report and repo.strays:
        die(f'--report: git ignores {", ".join(repo.strays)}, which a build can read: move it away, or list it as "generated"')
    if args.report and args.tier == 'medium' and repo.changed_paths(base) == []:
        die(f'--report: HEAD has no change against {base}, so medium would select no e2e check and prove nothing')
    if args.report and (why := not_as_on_github(repo, args.tier, base, sha)):
        die(f'--report: {why}')
    plan = Plan(repo, args.tier, base, only, queue_only=args.ask or VIA_QUEUE)
    if args.list:
        for name in repo.checks:
            say(f'{name:<18} {plan.skip.get(name, "run"):<14} timeout {repo.contract["checks"][name]["timeout_seconds"]} s')
        return 0
    if args.ask or args.tier == 'full' or VIA_QUEUE:
        # Keys of other content than the commit's could turn it green, even when the edit is undone before the run ends.
        asked = os.environ.get('CI_QUEUED_SHA', sha) if VIA_QUEUE else sha
        if repo.has_git and (not asked or clean_head() != asked):
            die(f'HEAD or the tree changed while the keys were computed, or is not {asked}: nothing was run', TREE_CHANGED if VIA_QUEUE else 2)
        if repo.has_git and VIA_QUEUE and os.environ.get('CI_QUEUED_KEYS', plan.digest) != plan.digest:
            die('the inputs are not those that were asked for (a new ignored file, such as .env.local?): nothing was run', TREE_CHANGED)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if number != signal.SIGHUP or signal.getsignal(number) != signal.SIG_IGN:  # nohup keeps its meaning
            signal.signal(number, Stop.request)
    status, source = ask_queue(plan, sha) if args.ask else (run_here(plan), 'local')
    if Stop.number:
        status = 128 + Stop.number
    return report(args.tier, status, sha, source, base) if args.report else status


if __name__ == '__main__':
    try:
        sys.exit(main())
    except BrokenPipeError:  # the reader of the output is gone, as with `| head`; the children were ended on the way here
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(128 + signal.SIGPIPE)
