import unittest

from xmum_attendance.autorunner import AutoCheckinRunner


def cls(start, end, status="", setting="s1"):
    return {"settingId": setting, "courseCode": "C1", "startClassTime": start, "endClassTime": end, "attendanceStatus": status}


class Clock:
    def __init__(self, hhmm):
        self.hhmm = hhmm

    def __call__(self):
        return ("2026-12-10", self.hhmm, 0, 0)


class AutoRunnerTest(unittest.TestCase):
    def make(self, classes, hhmm, results):
        calls = []
        notes = []

        def fetch(u, p, **kw):
            return {"classes": classes}

        def checkin(u, p, **kw):
            calls.append(1)
            r = results.pop(0)
            if r["status"] == "signed_in":
                for c in classes:
                    c["attendanceStatus"] = "1"
            return r, {}

        r = AutoCheckinRunner("u", "p", checkin_fn=checkin, fetch_fn=fetch, now_fn=Clock(hhmm),
                              notify_fn=lambda t, m: notes.append(m) or True)
        return r, calls, notes

    def test_waits_before_window_without_checkin(self):
        r, calls, _ = self.make([cls("10:00", "11:00")], "09:00", [])
        state, delay = r.step()
        self.assertEqual(state, "wait")
        self.assertEqual(delay, 50 * 60)
        self.assertEqual(calls, [])

    def test_signs_in_in_window_then_idle(self):
        r, calls, notes = self.make([cls("10:00", "11:00")], "09:55", [{"status": "failed"}, {"status": "signed_in"}])
        self.assertEqual(r.step(), ("active", 15.0))
        self.assertEqual(r.step()[0], "active")
        self.assertEqual(r.step()[0], "idle")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(notes), 1)

    def test_run_exits_and_sets_next_wake_before_window(self):
        r, calls, _ = self.make([cls("10:00", "11:00")], "09:00", [])
        self.assertEqual(r.run(), 0)
        self.assertIsNotNone(r.next_wake)
        self.assertEqual(calls, [])

    def test_run_exits_when_no_pending(self):
        r, calls, _ = self.make([cls("10:00", "11:00", status="1")], "09:55", [])
        self.assertEqual(r.run(), 0)
        self.assertEqual(calls, [])

    def test_not_open_class_does_not_checkin(self):
        r, calls, _ = self.make([cls("10:00", "11:00", setting="")], "09:55", [])
        self.assertEqual(r.step()[0], "active")
        self.assertEqual(calls, [])

    def test_skipped_earlier_class_ignored_in_favor_of_second_class(self):
        skipped = dict(cls("10:00", "12:00", status="0", setting="s1"), arrangeDate="2026-12-10", studentCourseSign="2")
        second = dict(cls("15:00", "17:00", status="0", setting="s2"), arrangeDate="2026-12-10", studentCourseSign="1")
        r, calls, notes = self.make([skipped, second], "15:10", [{"status": "signed_in"}])
        self.assertEqual(r.step()[0], "active")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(notes), 1)
        self.assertEqual(r.step()[0], "idle")


if __name__ == "__main__":
    unittest.main()


class ScheduleTest(unittest.TestCase):
    def test_plist_has_daily_and_wake_entries_and_is_stable(self):
        import datetime as dt
        from pathlib import Path
        from xmum_attendance.background import build_macos_plist
        x = build_macos_plist(["/x", "--watch"], Path("/tmp/l"), dt.datetime(2026, 12, 10, 9, 50))
        self.assertIn("<key>Hour</key><integer>9</integer>", x)
        self.assertIn("<key>Hour</key><integer>6</integer>", x)
        self.assertEqual(x, build_macos_plist(["/x", "--watch"], Path("/tmp/l"), dt.datetime(2026, 12, 10, 9, 50)))
