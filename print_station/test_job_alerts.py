import unittest
from job_alerts import JobAlerts


class Clock:
    t = 1000.0
    def __call__(self):
        return self.t


def make():
    sent, clock = [], Clock()
    return JobAlerts(lambda m, p: sent.append((m, p)), clock=clock, stall_min=20), sent, clock


def running(a, layer=5, tray='1'):
    a.observe({'gcode_state': 'RUNNING', 'subtask_name': 'holder', 'layer_num': layer, 'total_layer_num': 100,
               'stg_cur': 0, 'print_error': 0, 'ams': {'tray_now': tray}})


class AlertsTest(unittest.TestCase):
    def test_restart_mid_print_adopts_silently_then_alerts_end(self):
        a, sent, _ = make()
        a.observe({'gcode_state': 'PAUSE', 'subtask_name': 'leg', 'layer_num': 80, 'total_layer_num': 300,
                   'stg_cur': 6, 'print_error': 7, 'ams': {'tray_now': '3'}})
        self.assertEqual(sent, [])           # existing pause and error are not re-sent
        a.observe({'gcode_state': 'RUNNING'})
        a.observe({'gcode_state': 'FINISH'})
        self.assertEqual(len(sent), 1)
        self.assertIn('finished', sent[0][0])

    def test_restart_then_new_error_alerts(self):
        a, sent, _ = make(); running(a)
        a.observe({'print_error': 1234})
        self.assertEqual(len(sent), 1)

    def test_start(self):
        a, sent, _ = make()
        a.observe({'gcode_state': 'IDLE', 'subtask_name': 'holder'})
        running(a, layer=0)
        self.assertEqual(sent, [('holder: started.', 3)])

    def test_start_alert_off(self):
        sent = []
        a = JobAlerts(lambda m, p: sent.append((m, p)), clock=Clock(), stall_min=20, on_start=False)
        a.observe({'gcode_state': 'IDLE', 'subtask_name': 'holder'})
        running(a, layer=0)
        a.observe({'gcode_state': 'FINISH'})
        self.assertEqual(sent, [('holder: finished.', 3)])

    def test_spool_switch_is_quiet(self):
        a, sent, _ = make(); running(a)
        a.observe({'ams': {'tray_now': '0'}})
        self.assertEqual(sent, [])

    def test_runout_pause(self):
        a, sent, _ = make(); running(a)
        a.observe({'gcode_state': 'PAUSE', 'stg_cur': 6})
        self.assertIn('filament ran out', sent[0][0]); self.assertEqual(sent[0][1], 5)
        a.observe({'gcode_state': 'PAUSE'})
        self.assertEqual(len(sent), 1)

    def test_stall_once(self):
        a, sent, clock = make(); running(a)
        clock.t += 19 * 60; a.tick(); self.assertEqual(sent, [])
        clock.t += 2 * 60; a.tick(); a.tick()
        self.assertEqual(len(sent), 1); self.assertIn('no new layer', sent[0][0])
        a.observe({'layer_num': 6}); clock.t += 21 * 60; a.tick()
        self.assertEqual(len(sent), 2)

    def test_slow_layers_raise_the_limit(self):
        a, sent, clock = make(); running(a)
        for n in (6, 7):                     # two 30-min layers, no remaining-time report
            clock.t += 30 * 60; a.observe({'layer_num': n})
        clock.t += 50 * 60; a.tick(); self.assertEqual(sent, [])
        clock.t += 11 * 60; a.tick(); self.assertEqual(len(sent), 1)

    def test_remaining_time_sets_limit_from_the_start(self):
        a, sent, clock = make(); running(a)
        a.observe({'mc_remaining_time': 95 * 30})   # 95 layers left, 30 min each
        clock.t += 59 * 60; a.tick(); self.assertEqual(sent, [])
        clock.t += 2 * 60; a.tick(); self.assertEqual(len(sent), 1)

    def test_error_once(self):
        a, sent, _ = make(); running(a)
        a.observe({'print_error': 50348044}); a.observe({'print_error': 50348044})
        self.assertEqual(len(sent), 1)

    def test_finish(self):
        a, sent, _ = make(); running(a)
        a.observe({'gcode_state': 'FINISH'})
        self.assertIn('finished', sent[0][0])

    def test_idle_finish_report_is_quiet(self):
        a, sent, _ = make()
        a.observe({'gcode_state': 'FINISH', 'subtask_name': 'old'})
        self.assertEqual(sent, [])


if __name__ == '__main__':
    unittest.main()
