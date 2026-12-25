"""Best-effort passive timings. No model, image capture, or result mutation."""
from contextlib import contextmanager
import json
from pathlib import Path
from time import perf_counter
import uuid


class Metrics:
    def __init__(self, scope):
        self.started = perf_counter()
        self.data = dict(schema=1, scope=scope, status='running', stages={},
                         cache=None, timing_note='Nested stages overlap; do not sum as total.')

    def observe(self, name, seconds):
        self.data['stages'][name] = self.data['stages'].get(name, 0.0) + seconds

    @contextmanager
    def stage(self, name):
        start = perf_counter()
        try:
            yield
        finally:
            self.observe(name, perf_counter() - start)

    def finish(self, error=None):
        self.data.update(status='failed' if error else 'completed',
                         total_seconds=perf_counter() - self.started)
        if error is not None:
            self.data['error'] = type(error).__name__ + ': ' + str(error)

    def cache(self, cache):
        try:
            self.data['cache'] = cache.performance_snapshot()
        except Exception:
            self.data['cache'] = None

    def write(self, path):
        """Return failure evidence without changing detection success or exception."""
        path = Path(path)
        temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding='utf8')
            temporary.replace(path)
            return dict(status='written', file=path.name)
        except Exception as error:
            return dict(status='unavailable', error=str(error))
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def read_metrics(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf8'))
    except (OSError, ValueError):
        return None
