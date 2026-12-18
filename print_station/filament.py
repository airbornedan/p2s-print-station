"""Filament inventory: every spool, loaded or on the shelf, and the grams left on each.

A loaded spool is identified by its AMS tag (`tag_uid`; reused Bambu tags work as IDs, the inventory holds
the real brand, material and color). An untagged spool, or a tag the inventory doesn't know, gets a notice
asking which spool it is, with one button per likely spool. Usage: at each print start the job's grams per
filament are read from its print file; at the end they are subtracted from the spools in the mapped slots
(all of it on FINISH, the percent done on a failed or stopped print). The printer's own remain % is ignored.
Fed the raw incremental MQTT reports, like JobAlerts.
"""
import json
import os
import re
import threading
import time
import zipfile

ACTIVE = ('PREPARE', 'SLICING', 'RUNNING', 'PAUSE')
NO_TAG = '0000000000000000'


def sliced_grams(path):
    """{filament id: grams} from a .gcode.3mf's slice_info."""
    info = zipfile.ZipFile(path).read('Metadata/slice_info.config').decode()
    out = {}
    for tag in re.findall(r'<filament [^>]*>', info):
        i, g = re.search(r'id="(\d+)"', tag), re.search(r'used_g="([\d.]+)"', tag)
        if i and g:
            out[int(i.group(1))] = out.get(int(i.group(1)), 0) + float(g.group(1))
    return out


def _grams_text(g):
    return '%d g' % round(g) if g < 100 else '%d g' % (round(g / 50) * 50)


class Inventory:
    def __init__(self, path, notify=None, fetch=None, assign_url=None, clock=time.time, spawn=None):
        """notify(message, priority, actions); fetch(job name) -> local path of its .gcode.3mf, or None;
        assign_url % (slot, spool id) is the notice button's target."""
        self.path, self.notify, self.fetch, self.assign_url, self.clock = path, notify, fetch, assign_url, clock
        self.spawn = spawn or (lambda f: threading.Thread(target=f, daemon=True).start())
        self.lock = threading.RLock()
        self.state = None                         # gcode_state seen last (not saved)
        self.percent = 0
        self.d = {'next_id': 1, 'spools': {}, 'slots': {}, 'job': None, 'history': []}
        try:
            with open(path) as f:
                self.d.update(json.load(f))
        except (OSError, ValueError):
            pass

    # ---- storage ----
    def _save(self):
        tmp = self.path + '.tmp'
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        with open(tmp, 'w') as f:
            json.dump(self.d, f, indent=1)
        os.replace(tmp, self.path)

    def _spool(self, sid):
        return self.d['spools'].get(str(sid))

    def _by_tag(self, tag):
        return next((s for s in self.d['spools'].values() if s.get('tag') == tag and not s['gone']), None)

    # ---- edits (station page, voice assistant, notice buttons) ----
    def add(self, brand, material, color, grams=1000, count=1, tag=None):
        material = material.strip().upper()
        if not material or not 1 <= int(count) <= 20 or not 0 < float(grams) <= 10000:
            raise ValueError('material, 1-20 spools and 1-10000 g needed')
        tag = (tag or '').strip().upper() or None
        if tag and int(count) != 1:
            raise ValueError('a tag names one spool')
        with self.lock:
            if tag and self._by_tag(tag):
                raise ValueError('tag %s is already on %s' % (tag, self.name(self._by_tag(tag))))
            ids = []
            for _ in range(int(count)):
                sid = self.d['next_id']
                self.d['next_id'] += 1
                self.d['spools'][str(sid)] = dict(id=sid, brand=brand.strip(), material=material,
                                                  color=color.strip(), start_g=float(grams), used_g=0.0,
                                                  tag=tag, slot=None, added=self.clock(), gone=False)
                ids.append(sid)
            self._save()
            return ids

    def update(self, sid, left_g=None, gone=None, brand=None, color=None):
        with self.lock:
            s = self._spool(sid)
            if not s:
                raise KeyError('no spool %s' % sid)
            if left_g is not None:
                s['used_g'] = max(0.0, s['start_g'] - float(left_g))
                if float(left_g) > s['start_g']:
                    s['start_g'], s['used_g'] = float(left_g), 0.0
            if brand is not None:
                s['brand'] = brand.strip()
            if color is not None:
                s['color'] = color.strip()
            if gone:
                s['gone'], s['slot'], s['tag'] = True, None, None   # the tag can go on another spool
                for slot in self.d['slots'].values():
                    if slot.get('spool') == s['id']:
                        slot['spool'] = None
            self._save()
            return dict(s)

    def assign(self, slot, sid):
        """Say which spool is in a slot; a tag in that slot becomes the spool's ID."""
        with self.lock:
            s = self._spool(sid)
            cur = self.d['slots'].get(str(slot))
            if not s or s['gone'] or not cur or not cur.get('loaded'):
                raise ValueError('slot %s is empty or spool %s unknown' % (slot, sid))
            for other in self.d['spools'].values():
                if other['slot'] == int(slot):
                    other['slot'] = None
            if cur.get('tag'):
                old = self._by_tag(cur['tag'])
                if old and old is not s:
                    old['tag'] = None
                s['tag'] = cur['tag']
            s['slot'] = int(slot)
            cur['spool'] = s['id']
            self._save()
            return '%s is in slot %d.' % (self.name(s), int(slot) + 1)

    # ---- printer reports ----
    def observe(self, p):
        todo = []
        with self.lock:
            for unit in (p.get('ams') or {}).get('ams') or []:
                for t in unit.get('tray') or []:
                    try:
                        slot = int(unit.get('id', 0)) * 4 + int(t['id'])
                    except (KeyError, ValueError):
                        continue
                    self._tray(slot, t, todo)
            state = p.get('gcode_state', self.state)
            if 'mc_percent' in p:
                self.percent = p['mc_percent'] or 0
            was, self.state = self.state, state
            job = self.d.get('job')
            if state in ACTIVE and was is not None and was not in ACTIVE and not job:
                job = self.d['job'] = dict(name=p.get('subtask_name'), started=self.clock(), mapping=None,
                                           grams=None, spools={k: v.get('spool') for k, v in self.d['slots'].items()})
                todo.append(self._read_grams)
            if job and 'mapping' in p:
                job['mapping'] = p['mapping']
            if job and p.get('subtask_name'):
                job['name'] = p['subtask_name']
            if job and state not in ACTIVE and was in ACTIVE:
                self._finish(job, 1.0 if state == 'FINISH' else min(1.0, self.percent / 100.0))
            self._save()
        for f in todo:
            self.spawn(f)

    def _tray(self, slot, t, todo):
        first = str(slot) not in self.d['slots']             # never seen: record what's there, don't ask
        cur = self.d['slots'].setdefault(str(slot), dict(loaded=False, tag=None, type=None, spool=None))
        if 'tray_type' in t:
            loaded = bool(t['tray_type'])
        elif len(t) <= 2:                        # {'id': ..} alone: empty slot
            loaded = False
        else:
            return
        tag = t.get('tag_uid', cur.get('tag') if loaded else None)
        tag = None if not tag or tag == NO_TAG else tag
        typ = (t.get('tray_type') or cur.get('type') or '').upper() or None
        if loaded == cur['loaded'] and tag == cur.get('tag'):
            cur['type'] = typ if loaded else None
            return
        old = self._spool(cur.get('spool')) if cur.get('spool') else None
        if old and old['slot'] == slot:
            old['slot'] = None                   # back on the shelf
        cur.update(loaded=loaded, tag=tag, type=typ if loaded else None, spool=None)
        if not loaded:
            return
        known = self._by_tag(tag) if tag else None
        if known:
            for other in self.d['spools'].values():
                if other['slot'] == slot:
                    other['slot'] = None
            known['slot'], cur['spool'] = slot, known['id']
            return
        if not first:
            todo.append(lambda: self._ask(slot))

    def _candidates(self, slot):
        cur = self.d['slots'].get(str(slot)) or {}
        out = [s for s in self.d['spools'].values()
               if not s['gone'] and s['slot'] is None and (not cur.get('type') or s['material'] == cur['type'])
               and (not cur.get('tag') or not s.get('tag'))]
        return sorted(out, key=lambda s: (s['used_g'] == 0, s['id']))[:4]   # opened spools first

    def _ask(self, slot):
        if not self.notify:
            return
        with self.lock:
            cur = dict(self.d['slots'].get(str(slot)) or {})
            if not cur.get('loaded') or cur.get('spool'):
                return
            cands = self._candidates(slot)
            what = '%s with %s' % (cur.get('type') or 'filament', 'a new tag' if cur.get('tag') else 'no tag')
            actions = [{'label': self.name(s)[:40], 'kind': 'post', 'url': self.assign_url % (slot, s['id'])}
                       for s in cands] if self.assign_url else []
            msg = 'Slot %d: %s loaded. Which spool is it?%s' % (
                slot + 1, what, '' if cands else ' No matching spool in the inventory: add it on the station page.')
        self.notify(msg, 3, actions)

    def _read_grams(self):
        name = (self.d.get('job') or {}).get('name')
        try:
            path = self.fetch(name) if (self.fetch and name) else None
            grams = sliced_grams(path) if path else None
        except Exception:
            grams = None
        with self.lock:
            job = self.d.get('job')
            if job and job.get('name') == name:
                job['grams'] = {str(k): v for k, v in (grams or {}).items()} or None
                self._save()

    def _finish(self, job, fraction):
        rec = dict(name=job.get('name'), ended=self.clock(), fraction=round(fraction, 2), used={})
        if not job.get('grams'):
            rec['note'] = 'usage unknown: print file not read'
        else:
            mapping = job.get('mapping') or []
            for fid, g in job['grams'].items():
                i = int(fid) - 1
                slot = mapping[i] if i < len(mapping) else (mapping[0] if len(mapping) == 1 else None)
                if slot is None or not 0 <= int(slot) < 16:
                    continue
                sid = job['spools'].get(str(slot)) or (self.d['slots'].get(str(slot)) or {}).get('spool')
                s = self._spool(sid) if sid else None
                if not s:
                    rec.setdefault('unassigned', []).append(int(slot))
                    continue
                s['used_g'] += g * fraction
                rec['used'][str(s['id'])] = round(g * fraction, 1)
        self.d['history'] = (self.d['history'] + [rec])[-50:]
        self.d['job'] = None

    # ---- reading ----
    def name(self, s):
        return ' '.join(x for x in (s['color'], s['brand'], s['material']) if x)

    def status(self):
        with self.lock:
            spools = []
            for s in self.d['spools'].values():
                if s['gone']:
                    continue
                spools.append(dict(s, name=self.name(s), left_g=round(max(0.0, s['start_g'] - s['used_g']), 1)))
            return dict(spools=sorted(spools, key=lambda s: (s['material'], s['name'])),
                        slots={k: dict(v) for k, v in self.d['slots'].items()},
                        history=self.d['history'][-10:])

    def summary(self, material=None):
        """'PETG: 2 new clear Insignia (1000 g each); gray Insignia, about 500 g; ...'"""
        st = self.status()['spools']
        if material:
            st = [s for s in st if s['material'] == material.strip().upper()]
        if not st:
            return 'No %sspools in the inventory.' % (material.strip().upper() + ' ' if material else '')
        out = []
        for mat in sorted({s['material'] for s in st}):
            groups = {}
            for s in (x for x in st if x['material'] == mat):
                new = s['used_g'] == 0
                key = (new, s['color'], s['brand'], s['start_g'] if new else s['id'])
                groups.setdefault(key, []).append(s)
            parts = []
            for (new, color, brand, _), ss in sorted(groups.items(), key=lambda kv: (not kv[0][0], kv[0][1])):
                label = ' '.join(x for x in (color, brand) if x) or 'unnamed'
                where = ' (slot %d)' % (ss[0]['slot'] + 1) if ss[0]['slot'] is not None else ''
                if new:
                    parts.append('%s new %s, %s%s%s' % (len(ss), label, _grams_text(ss[0]['start_g']),
                                                       ' each' if len(ss) > 1 else '', where))
                else:
                    parts.append('%s, about %s%s' % (label, _grams_text(ss[0]['left_g']), where))
            out.append('%s: %s.' % (mat, '; '.join(parts)))
        return ' '.join(out)

    def shortfall(self, grams_by_slot):
        """[(slot, spool name, left, needed)] for loaded spools with fewer grams than a job needs."""
        with self.lock:
            out = []
            for slot, need in grams_by_slot.items():
                sid = (self.d['slots'].get(str(slot)) or {}).get('spool')
                s = self._spool(sid) if sid else None
                if s:
                    left = s['start_g'] - s['used_g']
                    if left < need:
                        out.append((int(slot), self.name(s), round(max(0.0, left)), round(need)))
            return out
