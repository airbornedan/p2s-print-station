"""Purge-bin fill estimate in blobs: counts purges from the printer's reports and warns before the bin overflows.

One blob per print start and per tray change during a print; two when the material type changes (PLA to PETG,
including a start after a print in another type). Tray types come from the AMS report.
Capacity: `purge_bin_capacity_blobs`, or learned: emptying a full bin with `full=True` records the count.
Until learned, the configured capacity is a check point: an alert at each print start asks you to look.
Fed the raw incremental MQTT reports, like JobAlerts. Alerts go to `notify(message, priority, actions)`.
"""
import json
import os
import threading
import time

RUNNING, PAUSED = 'RUNNING', 'PAUSE'
NO_TRAY = ('255', '', None)
FIELDS = dict(blobs=0, starts=0, changes=0, type_changes=0, since=0.0, learned_blobs=0, warned=False,
              last_type=None)


class PurgeBin:
    def __init__(self, path, notify, blob_g=0.29, capacity_blobs=200, warn=0.8, actions=(), clock=time.time):
        self.path, self.notify, self.clock = path, notify, clock
        self.blob_g, self.capacity_blobs, self.warn = blob_g, capacity_blobs, warn
        self.actions = list(actions)      # buttons offered with each alert (e.g. "Emptied")
        self.lock = threading.Lock()
        self.state_seen = None            # last gcode_state; None until the first report
        self.tray = None                  # last loaded tray
        self.types = {}                   # tray index (str) -> material type, from AMS reports
        self.start_pending = False        # a start was counted; its first tray decides a type change
        self.d = dict(FIELDS, since=clock())
        try:
            with open(path) as f:
                saved = json.load(f)
            if 'blobs' in saved:          # older gram-based files start fresh
                self.d.update({k: v for k, v in saved.items() if k in FIELDS})
        except (OSError, ValueError):
            pass

    def capacity(self):
        return self.d['learned_blobs'] or self.capacity_blobs

    def _save(self):
        tmp = self.path + '.tmp'
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(tmp, 'w') as f:
            json.dump(self.d, f)
        os.replace(tmp, self.path)

    def status(self):
        with self.lock:
            cap = self.capacity()
            return dict(self.d, capacity_blobs=cap, learned=bool(self.d['learned_blobs']),
                        grams=round(self.d['blobs'] * self.blob_g, 1),
                        fraction=round(self.d['blobs'] / cap, 3) if cap else None)

    def _add(self, n, what):
        self.d['blobs'] += n
        self.d[what] += 1
        self._save()

    def _alert(self):
        """At each print start (and once at the early-warning mark when the capacity is learned)."""
        cap, n = self.capacity(), self.d['blobs']
        if not cap:
            return
        if not self.d['learned_blobs']:
            if n >= cap:
                self.notify('Purge bin: about %d blobs since it was emptied. Check how full it is; if full, tap '
                            '"Emptied, it was full" (that sets its capacity).' % n, 4, self.actions)
            return
        if n >= cap:
            self.notify('Purge bin is probably full (%d of %d blobs): empty it before purge blobs land on the plate.'
                        % (n, cap), 5, self.actions)
        elif n >= self.warn * cap and not self.d['warned']:
            self.d['warned'] = True
            self._save()
            self.notify('Purge bin about %d%% full (%d of %d blobs).' % (n * 100 // cap, n, cap), 4, self.actions)

    def _read_types(self, ams):
        for unit in ams.get('ams') or []:
            for t in unit.get('tray') or []:
                try:
                    idx = str(int(unit['id']) * 4 + int(t['id']))
                except (KeyError, TypeError, ValueError):
                    continue
                if t.get('tray_type'):
                    self.types[idx] = t['tray_type']

    def _type_of(self, tray):
        """Material type of a tray, or None if unknown."""
        return self.types.get(tray)

    def _loaded(self, tray):
        """A tray was loaded for printing: count a type change against the last purged type."""
        typ = self._type_of(tray)
        if typ and self.d['last_type'] and typ != self.d['last_type']:
            self._add(1, 'type_changes')
        if typ:
            self.d['last_type'] = typ
            self._save()

    def observe(self, p):
        with self.lock:
            ams = p.get('ams') if isinstance(p.get('ams'), dict) else {}
            self._read_types(ams)
            state = p.get('gcode_state', self.state_seen)
            tray = ams.get('tray_now')
            was, self.state_seen = self.state_seen, state
            if was is None:                                   # first report after a restart: adopt silently
                if tray not in NO_TRAY:
                    self.tray = tray
                return
            started = state == RUNNING and was not in (RUNNING, PAUSED)
            if started:
                self._add(1, 'starts')
                self.tray, self.start_pending = None, True    # the start's load is part of the start purge
            if tray is not None and tray not in NO_TRAY:
                if self.start_pending:
                    self.start_pending = False
                    self._loaded(tray)
                elif self.tray not in NO_TRAY and tray != self.tray and state in (RUNNING, PAUSED):
                    self._add(1, 'changes')
                    self._loaded(tray)
                self.tray = tray
            if started:
                self._alert()
            elif self.d['learned_blobs']:
                self._alert_early()

    def _alert_early(self):
        cap, n = self.capacity(), self.d['blobs']
        if cap and self.warn * cap <= n < cap and not self.d['warned']:
            self._alert()

    def emptied(self, full=False):
        """Reset the count. full=True: the bin was full, so the count becomes the learned capacity."""
        with self.lock:
            msg = 'Purge bin count reset.'
            if full and self.d['blobs'] > 0:
                self.d['learned_blobs'] = self.d['blobs']
                msg = 'Purge bin capacity set to %d blobs; count reset.' % self.d['blobs']
            self.d.update(blobs=0, starts=0, changes=0, type_changes=0, since=self.clock(), warned=False)
            self._save()
            return msg
