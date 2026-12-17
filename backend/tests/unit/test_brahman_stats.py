"""The Brahman planet's company count: estimate from pg_class, None when the KB is missing."""

from app.api import health


class _Conn:
    def __init__(self, rows):
        self.rows = list(rows)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *_a):
        row = self.rows.pop(0)

        class R:
            def fetchone(self_inner):
                return row

        return R()


def _call(monkeypatch, rows=None, fail=False):
    import psycopg

    health._BRAHMAN_STATS.update(at=0.0, body=None)

    def connect(*_a, **_k):
        if fail:
            raise OSError("down")
        return _Conn(rows)

    monkeypatch.setattr(psycopg, "connect", connect)
    return health.brahman_stats(_user=None)


def test_estimate(monkeypatch):
    assert _call(monkeypatch, rows=[(417519,)]) == {"companies": 417519}


def test_never_analysed_counts(monkeypatch):
    assert _call(monkeypatch, rows=[(-1,), (1234,)]) == {"companies": 1234}


def test_missing_table(monkeypatch):
    assert _call(monkeypatch, rows=[None]) == {"companies": None}


def test_unreachable(monkeypatch):
    assert _call(monkeypatch, fail=True) == {"companies": None}


def test_cached(monkeypatch):
    _call(monkeypatch, rows=[(10,)])
    assert health.brahman_stats(_user=None) == {"companies": 10}
