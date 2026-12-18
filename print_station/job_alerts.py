"""Phone alerts for every print, however it was started: start, pause/run-out, error, stall, end.

Fed the raw incremental MQTT reports; keeps its own merged view of the few fields it needs.
`tick()` runs every 30 s for the stall check: no new layer for twice the job's own layer time
(longest layer seen, or the printer's remaining-time average), never sooner than stall_min. Alerts go to `notify(message, priority)`.
"""
import threading
import time

from printer_stage import STAGES

RUNNING, PAUSED, ENDED = 'RUNNING', 'PAUSE', ('FINISH', 'FAILED')


class JobAlerts:
    def __init__(self, notify, clock=time.time, stall_min=20, on_start=True):
        self.notify, self.clock, self.stall, self.on_start = notify, clock, stall_min * 60, on_start
        self.lock = threading.Lock()
        self.s = {}                     # merged fields
        self.layer_at = clock()         # when the layer last changed
        self.stalled = False
        self.timed = False              # layer_at is a real layer start, so the next change times a layer
        self.longest = 0                # longest layer seen this job, seconds
        self.errors = set()

    def _tell(self, msg, pri=4):
        job = self.s.get('subtask_name') or 'print'
        self.notify('%s: %s' % (job, msg), pri)

    def _layer(self):
        return '%s/%s' % (self.s.get('layer_num', '?'), self.s.get('total_layer_num', '?'))

    def observe(self, p):
        with self.lock:
            old = dict(self.s)
            for k in ('gcode_state', 'subtask_name', 'layer_num', 'total_layer_num', 'stg_cur', 'print_error', 'mc_remaining_time'):
                if k in p:
                    self.s[k] = p[k]
            state, was = self.s.get('gcode_state'), old.get('gcode_state')

            if was is None and state in (RUNNING, PAUSED):                 # first report after a restart:
                err = self.s.get('print_error')                            # adopt the running job silently
                self.errors = {err} if err not in (None, 0, '0') else set()
                self.layer_at, self.stalled, self.timed, self.longest = self.clock(), False, False, 0
                return

            if state == RUNNING and was not in (RUNNING, PAUSED):          # new job
                self.errors.clear()
                self.layer_at, self.stalled, self.timed, self.longest = self.clock(), False, False, 0
                if self.on_start:
                    self._tell('started.', 3)
            if self.s.get('layer_num') != old.get('layer_num'):
                now = self.clock()
                if self.timed:
                    self.longest = max(self.longest, now - self.layer_at)
                self.layer_at, self.stalled, self.timed = now, False, True

            if state == PAUSED and was != PAUSED:
                why = STAGES.get(self.s.get('stg_cur'), 'paused')
                self._tell('%s at layer %s.' % (why, self._layer()), 5)

            err = self.s.get('print_error')
            if err not in (None, 0, '0') and err not in self.errors:
                self.errors.add(err)
                self._tell('printer error %s at layer %s.' % (err, self._layer()), 5)

            if state in ENDED and was in (RUNNING, PAUSED):
                self._tell('finished.' if state == 'FINISH' else 'stopped or failed at layer %s.' % self._layer(),
                           3 if state == 'FINISH' else 5)

    def _limit(self):
        try:
            left = int(self.s.get('mc_remaining_time')) * 60
            layers = int(self.s.get('total_layer_num')) - int(self.s.get('layer_num')) + 1
            avg = left / layers if layers > 0 else 0
        except (TypeError, ValueError):
            avg = 0
        return max(self.stall, 2 * self.longest, 2 * avg)

    def tick(self):
        with self.lock:
            if (self.s.get('gcode_state') == RUNNING and (self.s.get('layer_num') or 0) >= 1 and not self.stalled
                    and self.clock() - self.layer_at > self._limit()):
                self.stalled = True
                why = STAGES.get(self.s.get('stg_cur'), 'stage %s' % self.s.get('stg_cur'))
                self._tell('no new layer for %d min (layer %s, %s).' % ((self.clock() - self.layer_at) // 60, self._layer(), why), 5)
