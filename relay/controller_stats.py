"""Explicit, local-only import of a run's sanitized controller usage snapshot."""
import json
import time

from .monitor import aggregate_usage


def ingest(db, run, stream):
    """Replace the run snapshot idempotently. Never persist lines or response ids."""
    def rows():
        for _ in range(10001):
            line = stream.readline(4097)
            if not line:
                return
            if len(line) > 4096 or _ == 10000:
                raise ValueError('invalid_usage')
            obj = json.loads(line)
            if not isinstance(obj, dict) or set(obj) - {
                    'response_id', 'kind', 'input_tokens', 'output_tokens',
                    'cached_input_tokens', 'cache_write_input_tokens', 'duration_ms'}:
                raise ValueError('invalid_usage')
            yield obj

    report = aggregate_usage(rows())
    if report['invalid'] or not report['total']['responses']:
        raise ValueError('invalid_usage')
    summary = dict(report['by_kind']['monitor'])
    summary['requests'] = summary.pop('responses')
    if any(value > 2**53 - 1 for value in summary.values()):
        raise ValueError('invalid_usage')
    with db.tx() as sql:
        if not sql.execute('SELECT 1 FROM runs WHERE id=?', (run,)).fetchone():
            raise ValueError('unknown_run')
        sql.execute('''CREATE TABLE IF NOT EXISTS controller_usage(
            run TEXT PRIMARY KEY, recorded INTEGER NOT NULL, summary TEXT NOT NULL)''')
        sql.execute('INSERT OR REPLACE INTO controller_usage VALUES (?,?,?)',
                    (run, int(time.time()), json.dumps(summary)))
    return report
