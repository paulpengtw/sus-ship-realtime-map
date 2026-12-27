#!/usr/bin/env bash
# scripts/ci-secrets.sh: fails on a secret in the repo's files (gitleaks), or on a committed .env or .dev.vars file.
# The same file in every repo, with scripts/ci_secrets_test.py; what a repo allows is in its .gitleaks.toml, which may be missing.
#
# CI_FILE_LIST names the files to scan, one path per line (scripts/ci_engine.py writes it). Without it: git's tracked and new files.
# A name with a line break or another control character is refused, here and by whoever writes such a list: it would stand for other files.
# It prints rule, file and line of a finding, never the value. Only an exact value in .gitleaks.toml is exempt, as '''^VALUE$'''
# in `regexes`, with a backslash before a sign that means something in a pattern (+ . * and so on). Beside that a config may hold only
# `useDefault = true`, a title, descriptions on one line, comments and gitleaks' default, `regexTarget = "secret"`; one that holds anything
# else (`paths`, a pattern, a rule of its own) is refused, and so is one that is a link. gitleaks:allow comments and .gitleaksignore count
# for nothing.
#
# gitleaks skips files by name (lockfiles, .svg, node_modules, its own config) and by type, doesn't open archives, and misses a value
# that lies on the cut between two of its 100 kB chunks. So it gets copies: numbered names, a blank first line, overlapping pieces.
# Archives (zip and what is built on it, tar, gz, bz2, xz) are opened in memory, up to a limit. A file that can't be read as text is
# scanned as raw bytes, and named at the end (more than SHOW binary files only by number and suffix); that doesn't fail the check.
# Needs bash 3.2, python3 3.8 and the pinned gitleaks: another version can skip other files, so test before you change the pin.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
unset GITLEAKS_CONFIG GITLEAKS_CONFIG_TOML
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
python3 -I - "$tmp" <<'PY'
import bz2, collections, gzip, io, json, lzma, os, re, stat, subprocess, sys, tarfile, zipfile

PIN = '8.30.1'
PIECE, OVERLAP = 90_000, 8_000              # bytes; gitleaks cuts at 100 kB
MAX_BYTES, MAX_FILES, MAX_DEPTH = 200_000_000, 20_000, 4  # of what one archive unpacks to, with the archives in it
SHOW = 40
KEEP = re.compile(r'(?i)\.(?:php|tf|hcl|ya?ml|p12|pfx)\Z|nuget\.config\Z')  # some of gitleaks' rules need these names
ODD_NAME = re.compile('[\x00-\x1f\x7f-\x9f\u2028\u2029]')
CANARY = 'glpat-' + 'Zk3vQ9xTb7LmW2cRf8Hd'  # made up; a scan that doesn't find it is broken

tmp = sys.argv[1]
top = os.path.realpath('.')
copies = os.path.join(tmp, 'copies')
pieces = []  # (shown name, number of lines before the piece); the index is the copy's name
unread = {}  # shown name -> why
sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')


def show(name):
    return name if name.isprintable() else ascii(name)


def stop(why):
    sys.exit(f'ci-secrets: {why}')


class TooBig(Exception):
    pass


class Budget:
    def __init__(self):
        self.bytes, self.files = MAX_BYTES, MAX_FILES

    def read(self, stream):
        data = stream.read(self.bytes + 1)
        self.bytes, self.files = self.bytes - len(data), self.files - 1
        if self.bytes < 0 or self.files < 0:
            raise TooBig
        return data


def add(name, data):
    """Write the copies of one file: pieces with an overlap, each with a blank first line, which hides the file type."""
    kept = KEEP.search(name)
    start = lines = 0
    while True:
        with open(os.path.join(copies, f'{len(pieces)}{kept[0] if kept else ".txt"}'), 'wb') as out:
            out.write(b'\n' + data[start:start + PIECE])
        pieces.append((name, lines))
        if start + PIECE >= len(data):
            return
        lines += data.count(b'\n', start, start + PIECE - OVERLAP)
        start += PIECE - OVERLAP


def members(data, budget):
    """(name, content) of each file in an archive, or None if it is none. Nothing is written under a name from the archive."""
    for magic, module in ((b'\x1f\x8b', gzip), (b'BZh', bz2), (b'\xfd7zXZ\0', lzma)):
        if data.startswith(magic):
            return [('', budget.read(module.open(io.BytesIO(data))))]
    if data[257:262] == b'ustar':
        return tar_members(data, budget)
    if b'PK\5\6' in data[-66_000:] and zipfile.is_zipfile(io.BytesIO(data)):
        return zip_members(data, budget)
    return None


def tar_members(data, budget):
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as tar:
        for item in tar:
            yield item.name, budget.read(tar.extractfile(item) if item.isreg() else io.BytesIO(item.linkname.encode('utf-8', 'replace')))


def zip_members(data, budget):
    with zipfile.ZipFile(io.BytesIO(data)) as box:
        for item in box.infolist():
            with box.open(item) as stream:
                yield item.filename, budget.read(stream)


def scan(name, data, depth=0, budget=None):
    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        try:
            data = data.decode('utf-16').encode('utf-8')
        except UnicodeError:
            pass
    add(name, data)
    if b'\0' not in data and not data.startswith((b'%PDF', b'\x1f\x8b', b'BZh')):
        return
    budget = budget or Budget()
    try:
        inside = members(data, budget)
        if inside is None:
            unread[name] = 'binary'
        elif depth == MAX_DEPTH:
            unread[name] = 'archive in too many others'
        else:
            for inner, content in inside:
                scan(f'{name}!{inner}' if inner else f'{name}!', content, depth + 1, budget)
    except TooBig:
        unread[name] = 'archive too big'
        if depth:
            raise
    except Exception as error:  # damaged, encrypted, or packed in a way that Python can't read
        unread[name] = f'archive not readable: {type(error).__name__}'


def listed():
    source = os.environ.get('CI_FILE_LIST')
    if not source:
        done = subprocess.run(['git', 'ls-files', '-coz', '--exclude-standard'], stdout=subprocess.PIPE)
        if done.returncode:
            stop('no CI_FILE_LIST, and git could not list the files')
        names = sorted({n for n in done.stdout.split(b'\0') if n and os.path.lexists(n)})
    else:
        with open(source, 'rb') as file:
            names = file.read().split(b'\n')
        if names[-1] == b'':
            names.pop()
    for name in names:
        if ODD_NAME.search(name.decode('utf-8', 'replace')):
            stop(f'a file name holds a line break or another control character: {ascii(os.fsdecode(name))}. Rename the file')
        if not os.path.lexists(name):
            stop(f'a listed file is not there: {show(os.fsdecode(name))}')
    return [os.fsdecode(name) for name in names]


def content_of(name):
    """What git holds: a file's bytes, a link's target as text; None for a folder (a submodule)."""
    if os.path.commonpath([top, os.path.realpath(os.path.dirname(name) or '.')]) != top:
        stop(f'a listed file is outside the repo: {show(name)}')
    mode = os.lstat(name).st_mode
    if stat.S_ISLNK(mode):
        return os.fsencode(os.readlink(name))
    if stat.S_ISREG(mode):
        with open(name, 'rb') as file:
            return file.read()
    unread[name] = 'folder (a submodule?)' if stat.S_ISDIR(mode) else 'no regular file'
    return None


def version():
    try:
        return subprocess.run(['gitleaks', 'version'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode().strip()
    except (OSError, ValueError):
        return ''


if version() != PIN:
    stop(f'needs gitleaks {PIN} on PATH, and found {"another version" if version() else "none that works"}')
os.mkdir(copies)
scanned = 0
env_files = []
add('', CANARY.encode())
for name in listed():
    if re.search(r'(?:^|/)(?:\.env|\.dev\.vars)(?:\.|\Z)', name) and not name.endswith(('.example', '.sample', '.template')):
        env_files.append(name)
    try:
        data = content_of(name)
    except OSError as error:
        stop(f'cannot read {show(name)}: {error.strerror}')
    if data is not None:
        scan(name, data)
        scanned += 1
if not scanned:
    stop('no file to scan')


def only_exact_values(text):
    """True if a .gitleaks.toml can exempt exact values and nothing else. `paths` would work for the suffixes in KEEP.

    It knows only a small part of TOML and refuses the rest, because a parser is not everywhere: tomllib needs Python 3.11, and macOS has 3.9.
    A string ends on its own line, and no character can be read in two ways: so nothing hides in a string, and a typo is refused at once."""
    sign = r'''(?:[\w/=:@%,;~ !"&<>-]|\\[!-&(-/:-@\[-`{-~])'''  # stands for itself in a pattern, or is escaped; no ', which could end the string
    exact = rf"(?:'\^{sign}+\$'|'''\^{sign}+\$''')"
    string = r'''(?:'[^'\n]*'|"(?:[^"\\\n]|\\.)*")'''
    gap = r'(?:[ \t\n]|#[^\n]*\n)*'
    is_ = r'[ \t]*=[ \t]*'
    regexes = rf'\[(?:{gap}{exact}{gap},)*{gap}(?:{exact}{gap})?\]'
    line = (rf'\[extend\]|\[allowlist\]|\[\[allowlists\]\]|useDefault{is_}true|(?:title|description){is_}{string}'
            rf'''|regexTarget{is_}(?:"secret"|'secret')|regexes{is_}{regexes}''')
    text = text.replace('\r\n', '\n') + '\n'
    return not re.search(r'[\0-\x08\x0b-\x1f\x7f]', text) and bool(re.fullmatch(rf'(?:[ \t]*(?:(?:{line})[ \t]*)?(?:#[^\n]*)?\n)*', text, re.A))


def config_bytes():
    """The content of .gitleaks.toml. Not through a link: one into /proc/self leads each process to another file."""
    try:
        with open(os.open('.gitleaks.toml', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:  # it would wait for a pipe
            if stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return file.read()
    except OSError:
        pass
    stop('.gitleaks.toml has to be a plain file that can be read, and no link')


config = []
if os.path.lexists('.gitleaks.toml'):
    data = config_bytes()  # read once: gitleaks gets a copy of what is checked here
    if not only_exact_values(data.decode('utf-8', 'replace')):
        stop(".gitleaks.toml may only extend the default rules and exempt exact values, regexes = ['''^VALUE$''']: no paths, pattern or rule, "
             "and no title or description in ''' or \"\"\", only in ' or \"")
    config = ['--config', os.path.join(tmp, 'config.toml')]
    with open(config[1], 'wb') as file:
        file.write(data)
report = os.path.join(tmp, 'report.json')
# gitleaks looks for a .gitleaksignore in the folder that it runs in: there are only the copies, and no copy has that name. Its own output
# is not shown: a message about a wrong config can quote it.
done = subprocess.run(['gitleaks', 'dir', '.', *config, '--ignore-gitleaks-allow', '--redact', '--no-banner', '--exit-code', '77',
                       '--report-format', 'json', '--report-path', report], cwd=copies, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
found = set()
try:
    with open(report, encoding='utf-8') as file:
        for item in json.load(file):
            name, before = pieces[int(re.match(r'\d+', os.path.basename(item['File']))[0])]
            found.add((name, before + max(1, item['StartLine'] - 1), item['RuleID']))
except (OSError, ValueError, KeyError, TypeError, IndexError):
    found = set()
if done.returncode != 77 or not any(name == '' for name, _, _ in found):
    stop(f'gitleaks did not work (exit {done.returncode}), or missed the made-up test token: is .gitleaks.toml right?')

found = sorted(item for item in found if item[0])
for name, line, rule in found:
    print(f'secret: {show(name)}:{line} ({rule})')
for name in env_files:
    print(f'environment file: {show(name)} (ignore it in git, and keep only its .example)')
if unread:
    print(f'not read as text, only scanned as raw bytes ({len(unread)}):')
    binary = [name for name, why in unread.items() if why == 'binary']
    short = set(binary if len(binary) > SHOW else [])
    for name, why in sorted(unread.items()):
        if name not in short:
            print(f'  {show(name)} ({why})')
    if short:
        kinds = collections.Counter(show(os.path.splitext(name)[1].lower()) or 'no suffix' for name in short)
        print(f'  binary files: {", ".join(f"{n} {kind}" for kind, n in kinds.most_common())}')
print(f'ci-secrets: {scanned} files, {len(found)} secrets, {len(env_files)} environment files')
sys.exit(1 if found or env_files else 0)
PY
