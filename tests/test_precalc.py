"""Готовые расчёты: считаются заранее, не переживают сохранения пользователя и смену дня."""
import json
from datetime import timedelta

from ozondata import config, precalc, runner

from .base import DataTest

PATH = "/api/events"


class PrecalcTest(DataTest):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.answer = {"n": 1}
        self.p = precalc.Precalc()
        self.p.active = True

    def fn(self, body):
        self.calls.append(body)
        return dict(self.answer)

    def body(self):
        return {"shop": "M1", "from": (config.now_msk().date() - timedelta(days=30)).isoformat()}

    def serve(self):
        return json.loads(self.p.serve(PATH, self.body(), self.fn))

    def test_second_request_is_ready(self):
        self.assertEqual(self.serve(), {"n": 1})
        self.answer = {"n": 2}
        self.assertEqual(self.serve(), {"n": 1})
        self.assertEqual(len(self.calls), 1)

    def test_refresh_replaces_answer_and_remembers_dates_relative(self):
        self.serve()
        self.answer = {"n": 2}
        self.assertTrue(self.p.refresh({PATH: self.fn}))
        self.assertEqual(self.calls[-1], self.body())
        self.assertEqual(self.serve(), {"n": 2})
        self.assertEqual(self.p.generation, 1)
        again = precalc.Precalc()          # после перезапуска программы список на месте
        again.load()
        self.assertEqual([r["body"]["from"] for r in again.requests.values()], [{"days": -30}])

    def test_user_save_drops_answers(self):
        self.serve()
        self.answer = {"n": 2}
        self.p.invalidate()
        self.assertEqual(self.serve(), {"n": 2})

    def test_waiting_is_not_stored(self):
        self.answer = {"waiting": "Готовим отчёт"}
        self.serve()
        self.answer = {"n": 2}
        self.assertEqual(self.serve(), {"n": 2})

    def test_other_requests_and_inactive_are_live(self):
        self.p.serve("/api/preview", {}, self.fn)
        self.p.active = False
        self.p.serve(PATH, self.body(), self.fn)
        self.p.serve(PATH, self.body(), self.fn)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.p.requests, {})

    def test_refresh_waits_for_collection(self):
        self.serve()
        runner._active["M1"] = 1
        self.addCleanup(runner._active.clear)
        self.assertFalse(self.p.refresh({PATH: self.fn}))
        self.assertEqual(len(self.calls), 1)

    def loop(self, last_active):
        """Прогнать цикл: первый расчёт, потом одна запись в базу. → сколько раз пересчитано."""
        import threading
        from unittest import mock
        stop, n, done = threading.Event(), [0], []

        def version():
            n[0] += 1
            if n[0] >= 6:
                stop.set()
            return min(n[0], 2)

        with mock.patch.object(precalc.fresh, "last_active", last_active), mock.patch.object(precalc, "QUIET", 0), \
                mock.patch.object(self.p, "refresh", lambda routes: done.append(1) or True):
            self.p.run(stop, {}, version, pause=.01)
        return len(done)

    def test_collect_for_prices_does_not_recalc_at_once(self):
        self.assertEqual(self.loop(lambda: float("inf")), 1)         # писал сбор для «Цен» — позже
        self.assertEqual(self.loop(lambda: float("-inf")), 2)        # обычный сбор — сразу
