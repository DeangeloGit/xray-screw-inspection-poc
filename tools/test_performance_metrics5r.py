"""Synthetic passive telemetry checks; no model loading or service startup."""
import copy
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'experiments/dino'), str(ROOT/'tools')]
import engineering_trace as trace
import performance_metrics5r as metrics
from new_model_run import TensorCache
import test_a1_entry_service5r as fixtures
import numpy as np


class PerformanceTests(unittest.TestCase):
    def test_cache_exact_inputs_reset_and_failure(self):
        session = SimpleNamespace(run=lambda outputs, inputs: [inputs['x'] * 2])
        cache = TensorCache(session, 'synthetic')
        a = np.ones((2, 2), np.float32)
        first = cache.run(None, {'x':a})
        self.assertIs(cache.run(None, {'x':a.copy()}), first)
        cache.run(None, {'x':a+1})
        self.assertEqual(cache.performance_snapshot()['requests'], 3)
        self.assertEqual((cache.hits, cache.misses, cache.session_runs), (1, 2, 2))
        self.assertGreaterEqual(cache.session_seconds, 0)
        session.run = lambda *args: (_ for _ in ()).throw(RuntimeError('session failed'))
        with self.assertRaisesRegex(RuntimeError, 'session failed'):
            cache.run(None, {'x':a+2})
        self.assertEqual((cache.session_runs, cache.session_failures), (3, 1))
        cache.clear()
        self.assertEqual(cache.performance_snapshot(), dict(requests=0,hits=0,misses=0,
            session_runs=0,session_failures=0,session_seconds=0.0))

    def test_observer_does_not_enable_capture_or_write_images(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(trace.cv2, 'imencode') as encode:
            with trace.observe_timings(lambda *args: seen.append(args)):
                self.assertFalse(trace.enabled())
                with trace.stage('synthetic'):
                    trace.image('test', np.zeros((2,2),np.uint8))
            encode.assert_not_called()
            self.assertEqual(list(Path(tmp).iterdir()), [])
        self.assertEqual(seen[0][0], 'synthetic')

    def test_write_failure_and_unknown_cache(self):
        record = metrics.Metrics('synthetic')
        record.cache(object()); record.finish()
        self.assertIsNone(record.data['cache'])
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'replace', side_effect=OSError('locked')):
            receipt = record.write(Path(tmp)/'performance.json')
            self.assertEqual(receipt['status'], 'unavailable')
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def fixture(self):
        fixture = fixtures.A1EntryTests('test_runtime_toggle_strict_boolean_and_snapshot_freeze')
        fixture.setUp(); self.addCleanup(fixture.doCleanups)
        return fixture

    def test_actual_engine_success_failure_and_per_photo_reset(self):
        f = self.fixture(); engine = f.engine()
        engine.cache = TensorCache(SimpleNamespace(run=lambda *args: [np.ones(1)]), 'fake')
        def base(*args):
            with trace.stage('synthetic_base'):
                engine.cache.run(None, {'x':np.ones(1)})
                engine.cache.run(None, {'x':np.ones(1)})
            return copy.deepcopy(f.result)
        with ExitStack() as stack:
            detector = stack.enter_context(patch('detector.detect', side_effect=base))
            for module in ('spatial5r','fragment_core_guard5r','enclosure_guard5r','enclosure_rescue5r'):
                stack.enter_context(patch(module+'.apply',side_effect=(lambda s,b,r,*a:r) if module=='spatial5r' else (lambda s,r,*a:r)))
            stack.enter_context(patch('structure_shadow5r.apply',side_effect=lambda r,*a:r))
            for _ in range(2):
                output = engine.detect('ref','target','synthetic',output_directory=f.run)
                for key in f.result: self.assertEqual(output[key], f.result[key])
                self.assertNotIn('performance', output)
                data = metrics.read_metrics(f.run/'performance.json')
                self.assertEqual(data['status'], 'completed')
                self.assertEqual(data['cache']['session_runs'], 1)
                self.assertEqual(data['cache']['hits'], 1)
                self.assertIn('detector.synthetic_base', data['stages'])
            before = (f.run/'result.json').read_bytes()
            detector.side_effect = RuntimeError('base failure')
            with self.assertRaisesRegex(RuntimeError, 'base failure'):
                engine.detect('ref','target','synthetic',output_directory=f.run)
            self.assertEqual((f.run/'result.json').read_bytes(), before)
            self.assertEqual(metrics.read_metrics(f.run/'performance.json')['status'], 'failed')
            with patch.object(Path, 'replace', side_effect=OSError('sidecar failure')):
                with self.assertRaisesRegex(RuntimeError, 'base failure'):
                    engine.detect('ref','target','synthetic',output_directory=f.run)

    def test_actual_batch_engine_report_timings(self):
        f = self.fixture()
        f.test_actual_batch_api_engine_advice_report_on_and_off()
        jobs = list((f.root/'jobs').glob('*/job.json'))
        self.assertEqual(len(jobs), 2)
        for path in jobs:
            job = json.loads(path.read_text(encoding='utf8'))
            self.assertEqual(job['performance_write']['status'], 'written')
            self.assertIn('report_generation', job['performance']['stages'])
            self.assertIn('source_freeze_io', job['performance']['stages'])
            self.assertIsNone(job['rows'][0]['performance']['cache'])
            self.assertGreaterEqual(job['rows'][0]['source_freeze_performance']['total_seconds'], 0)


if __name__ == '__main__':
    unittest.main()
