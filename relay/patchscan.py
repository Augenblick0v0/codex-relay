"""Scan generated text diffs without treating Git's column one as source."""
import re

from . import gateway


class PatchRejected(gateway.Blocked):
    """Only a closed scanner code, never a rejected line."""


_HUNK = re.compile(r'@@ -[0-9]+(?:,([0-9]{1,10}))? \+[0-9]+(?:,([0-9]{1,10}))? @@(?: .*)?')
_MODE = re.compile(r'(?:new file mode|old mode|new mode) 100(?:644|755)')
_INDEX = re.compile(r'index [0-9a-f]{7,64}\.\.[0-9a-f]{7,64}(?: 100(?:644|755))?')
_NO_EOL = r'\ No newline at end of file'


def check_patch(text, scan=gateway.check_text):
    """Accept only the text subset of git diff --no-renames used by collect.

    Scan metadata including hunk headings. Scan both sides of each hunk in
    order, retaining actual source prefixes, context, and multi-line matches.
    Workspace checks still validate paths, applyability and complete files.
    """
    if text == '':
        return  # A checkpoint may have no changes yet.
    if not isinstance(text, str) or not text.endswith('\n') or '\x00' in text:
        raise PatchRejected('invalid_patch')
    lines = text.split('\n')
    end = len(lines) - 1
    i = 0

    def checked(value):
        try:
            scan(value)
        except gateway.Blocked as exc:
            raise PatchRejected(exc.code) from None

    while i < end:
        start = i
        if not lines[i].startswith('diff --git ') or len(lines[i]) <= 11:
            raise PatchRejected('invalid_patch')
        i += 1
        created = lines[i].startswith('new file mode ')
        modes = 0
        if created or lines[i].startswith('old mode '):
            modes = 1 if created else 2
            if i + modes > end or (not created and not lines[i+1].startswith('new mode ')):
                raise PatchRejected('invalid_patch')
            for _ in range(modes):
                if not _MODE.fullmatch(lines[i]):
                    raise PatchRejected('invalid_patch')
                i += 1
        index = _INDEX.fullmatch(lines[i])
        if index:
            i += 1
        if i == end or lines[i].startswith('diff --git '):
            if not ((created and index) or (modes == 2 and not index)):
                raise PatchRejected('invalid_patch')
            checked('\n'.join(lines[start:i]))
            continue
        if (not index or i + 2 >= end or not lines[i].startswith('--- ')
                or not lines[i+1].startswith('+++ ') or lines[i+1] == '+++ /dev/null'
                or created != (lines[i] == '--- /dev/null')):
            raise PatchRejected('invalid_patch')
        i += 2
        checked('\n'.join(lines[start:i]))
        if not lines[i].startswith('@@ '):
            raise PatchRejected('invalid_patch')
        while i < end and lines[i].startswith('@@ '):
            header = _HUNK.fullmatch(lines[i])
            if not header:
                raise PatchRejected('invalid_patch')
            checked(lines[i])
            old, new = (int(n) if n is not None else 1 for n in header.groups())
            if not old and not new:
                raise PatchRejected('invalid_patch')
            i += 1
            before, after = [], []
            while old or new:
                if i >= end or not lines[i] or lines[i][0] not in ' +-':
                    raise PatchRejected('invalid_patch')
                op, value = lines[i][0], lines[i][1:]
                i += 1
                if lines[i] == _NO_EOL:
                    i += 1
                else:
                    value += '\n'
                if op != '+':
                    old -= 1
                    before.append(value)
                if op != '-':
                    new -= 1
                    after.append(value)
                if old < 0 or new < 0:
                    raise PatchRejected('invalid_patch')
            checked(''.join(before))
            checked(''.join(after))
