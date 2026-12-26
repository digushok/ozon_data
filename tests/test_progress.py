import os
import threading
import time
import zipfile

from tests.base import DataTest
from ozondata import backup, config, db, progress, runner, server
from ozondata.mock import MockOzon


class ProgressMathTest(DataTest):
    def test_weights_from_history_and_monotonic(self):
        """Шаги весят столько, сколько шли в прошлый раз; проценты не идут назад и не доходят до 100."""
        rid = db.insert("runs", {"trigger": "t", "what": "all", "shops": "M1", "started_at": "x", "status": "ok"})
        db.upsert("run_methods", [
            {"run_id": rid, "shop": "M1", "collector": "a", "status": "ok", "seconds": 90, "started_at": "x"},
            {"run_id": rid, "shop": "M1", "collector": "b", "status": "ok", "seconds": 10, "started_at": "x"}])
        t = progress.collector_times("M1", ["a", "b", "c"])
        self.assertEqual(t["a"], (90.0, True))
        self.assertEqual(t["c"][1], False)
        progress.begin("M1", [("a", "A"), ("b", "B")])
        progress.step_start("M1", "a")
        s = progress._state["M1"]
        st_a = s["steps"][0]
        st_a["began"] -= 45         # прошла половина обычного времени шага a
        s["began"] -= 45
        p1 = progress.snapshot()["M1"]
        self.assertTrue(30 < p1["pct"] < 60, p1)
        self.assertEqual((p1["i"], p1["n"], p1["step"]), (0, 2, "A"))     # готово 0 из 2, идёт A
        # доля внутри шага известна и мала: остаток — по скорости этого запуска (первая загрузка года)
        progress.sub("M1", 1, 10, "день 1 из 10")
        st_a["began"] -= 400
        s["began"] -= 400
        p2 = progress.snapshot()["M1"]
        self.assertGreaterEqual(p2["pct"], p1["pct"])
        self.assertGreater(p2["left"], 2000)
        self.assertEqual(p2["detail"], "день 1 из 10")
        progress.step_end("M1", "a")
        progress.to_finish("M1")
        self.assertIn("Жду очереди", progress.snapshot()["M1"]["step"])
        progress.step_start("M1", "mart")
        self.assertEqual(progress.snapshot()["M1"]["phase"], "finish")
        self.assertLess(progress.snapshot()["M1"]["pct"], 100)
        progress.step_end("M1", "mart")
        progress.end("M1")
        self.assertEqual(progress.snapshot(), {})
        self.assertIn("mart", progress._saved()["M1"])     # время шага завершения — на следующий раз


class ProgressRunTest(DataTest):
    def test_progress_during_real_run(self):
        """Во время сбора /api/progress показывает магазин, шаг и проценты; после — пусто."""
        self.add_shops(1)
        seen, mock = [], MockOzon()

        def opener(req, timeout=None):
            snap = progress.snapshot()
            if snap:
                seen.append(next(v for v in snap.values() if v["shop"] == "M1"))
            return mock(req, timeout)
        r = runner.run("M1", "all", opener=opener, sleep=lambda s: None)
        self.assertIn(r["status"], ("ok", "partial"))
        self.assertTrue(seen)
        self.assertTrue(all(0 <= x["pct"] < 100 for x in seen))
        self.assertEqual([x["pct"] for x in seen], sorted(x["pct"] for x in seen))
        self.assertTrue(any(x["requests"] for x in seen))
        self.assertEqual(server.api_progress(None)["collect"], {})


class BackupJobTest(DataTest):
    def test_backup_job_with_progress(self):
        config.ensure_dirs()
        db.connect().execute("CREATE TABLE IF NOT EXISTS big (x TEXT)")
        db.connect().executemany("INSERT INTO big VALUES (?)", [("x" * 1000,) for _ in range(3000)])
        steps = []
        path, name, _ = backup.make("db,settings", on_step=lambda d, t, x: steps.append((d, t, x)))
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        self.assertIn("ozon.db", zipfile.ZipFile(path).namelist())
        self.assertTrue(steps)
        self.assertTrue(all(d < t for d, t, _ in steps))
        self.assertEqual([d for d, _, _ in steps], sorted(d for d, _, _ in steps))

        job = server.api_backup_start({"parts": "db"})["job"]
        for _ in range(100):
            st = server.api_backup_status({"job": job})
            if st["state"] != "run":
                break
            time.sleep(0.05)
        self.assertEqual(st["state"], "done", st)
        self.assertTrue(os.path.exists(server.BG["backup"][job]["path"]))
        # следующая копия удаляет несказанную прошлую
        old = server.BG["backup"][job]["path"]
        job2 = server.api_backup_start({"parts": "db"})["job"]
        self.assertFalse(os.path.exists(old))
        for _ in range(100):
            if server.api_backup_status({"job": job2})["state"] != "run":
                break
            time.sleep(0.05)
        backup._remove(server.BG["backup"].pop(job2)["path"])


class ProgressParallelTest(DataTest):
    def test_parallel_steps(self):
        """Несколько блоков сразу: в шкале все идущие, «готово i из n», остаток — не меньше самого долгого блока."""
        progress.begin("M1#1", [("a", "A"), ("b", "B"), ("c", "C")], workers=2)
        progress.step_start("M1#1", "a")
        progress.step_start("M1#1", "b")
        p = progress.snapshot()["M1#1"]
        self.assertEqual(p["running"], ["A", "B"])
        self.assertEqual(p["step"], "A и ещё 1")
        self.assertEqual(p["i"], 0)
        progress.sub("M1#1", 1, 4, "окно 1 из 4", step="b")
        self.assertIn("B: окно 1 из 4", progress.snapshot()["M1#1"]["detail"])
        progress.step_end("M1#1", "a")
        p = progress.snapshot()["M1#1"]
        self.assertEqual((p["i"], p["running"]), (1, ["B"]))
        progress.end("M1#1")
