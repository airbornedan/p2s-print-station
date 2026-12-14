"""Purge-bin fill estimate: counts purges from the printer's reports and warns before the bin overflows.

Every print starts with a filament load and purge; every tray change during a print flushes again.
Grams per purge are estimates (`purge_start_g`, `purge_change_g`). The bin's capacity is
`purge_bin_capacity_g`, or learned: emptying a full bin with `full=True` records the count as the capacity.
Fed the raw incremental MQTT reports, like JobAlerts. Alerts go to `notify(message, priority, actions)`.
"""
import json
import os
import threading
import time

RUNNING, PAUSED = 'RUNNING', 'PAUSE'
NO_TRAY = ('255', '', None)


class PurgeBin:
    def __init__(self, path, notify, start_g=1.0, change_g=0.6, capacity_g=0, warn=0.8,
                 actions=(), clock=time.time):
        self.path, self.notify, self.clock = path, notify, clock
        self.start_g, self.change_g, self.capacity_g, self.warn = start_g, change_g, capacity_g, warn
        self.actions = list(actions)      # buttons offered with each alert (e.g. "Emptied")
        self.lock = threading.Lock()
        self.state_seen = None            # last gcode_state; None until the first report
        self.tray = None                  # last loaded tray
        self.d = dict(grams=0.0, starts=0, changes=0, since=clock(), learned_g=0, warned=False)
        try:
            with open(path) as f:
                self.d.update(json.load(f))
        except (OSError, ValueError):
            pass

    def capacity(self):
        return self.capacity_g or self.d['learned_g'] or 0

    def _save(self):
        tmp = self.path + '.tmp'
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(tmp, 'w') as f:
            json.dump(self.d, f)
        os.replace(tmp, self.path)

    def status(self):
        with self.lock:
            cap = self.capacity()
            return dict(self.d, capacity_g=cap, fraction=round(self.d['grams'] / cap, 3) if cap else None)

    def _add(self, grams, what):
        self.d['grams'] = round(self.d['grams'] + grams, 2)
        self.d[what] += 1
        self._save()
        cap = self.capacity()
        if not cap:                                           # not calibrated: a reminder every 10 prints
            if what == 'starts' and self.d['starts'] % 10 == 0:
                self.notify('Purge bin: %d prints since it was emptied. When you empty it, tap "Emptied", or '
                            '"Emptied, it was full" if it was full (that sets its capacity).' % self.d['starts'],
                            3, self.actions)
            return
        frac = self.d['grams'] / cap
        if frac >= 1 and what == 'starts':
            self.notify('Purge bin is probably full (%.0f of %.0f g): empty it before purge blobs land on the plate.'
                        % (self.d['grams'], cap), 5, self.actions)
        elif frac >= self.warn and not self.d['warned']:
            self.d['warned'] = True
            self._save()
            self.notify('Purge bin about %d%% full (%.0f of %.0f g).' % (frac * 100, self.d['grams'], cap),
                        4, self.actions)

    def observe(self, p):
        with self.lock:
            state = p.get('gcode_state', self.state_seen)
            tray = (p.get('ams') or {}).get('tray_now') if isinstance(p.get('ams'), dict) else None
            was, self.state_seen = self.state_seen, state
            if was is None:                                   # first report after a restart: adopt silently
                if tray not in NO_TRAY:
                    self.tray = tray
                return
            if state == RUNNING and was not in (RUNNING, PAUSED):
                self._add(self.start_g, 'starts')
                self.tray = None                              # the start's load is part of the start purge
            if tray is not None:
                if tray not in NO_TRAY and self.tray not in NO_TRAY and tray != self.tray \
                        and state in (RUNNING, PAUSED):
                    self._add(self.change_g, 'changes')
                if tray not in NO_TRAY:
                    self.tray = tray

    def emptied(self, full=False):
        """Reset the count. full=True: the bin was full, so the count becomes the learned capacity."""
        with self.lock:
            msg = 'Purge bin count reset.'
            if full and self.d['grams'] > 0:
                self.d['learned_g'] = self.d['grams']
                msg = 'Purge bin capacity set to %.0f g; count reset.' % self.d['grams']
            self.d.update(grams=0.0, starts=0, changes=0, since=self.clock(), warned=False)
            self._save()
            return msg
