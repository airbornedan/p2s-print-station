import ast
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from mobile.app import create_app
from mobile.auth import Devices, COOKIE, digest
from status_cache import StatusCache
from camera_relay import CameraHub, split_jpegs

ORIGIN = 'https://print.example.com'


class MobileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.devices = Devices(Path(self.temp.name) / 'devices.sqlite')
        self.cameras = Mock()
        self.cameras.health.return_value = dict(state='off', running=False, frame_age_seconds=None)
        self.app = create_app(self.cameras, self.devices, read=dict(view=dict))
        self.app.testing = True
        self.client = self.app.test_client()
        self.csrf = None

    def request(self, path, method='GET', body=None, csrf=True, origin=True):
        headers = {'Origin': ORIGIN} if origin else {}
        if csrf and self.csrf:
            headers['X-CSRF-Token'] = self.csrf
        return self.client.open(path, method=method, json=body, base_url=ORIGIN, headers=headers)

    def enroll(self):
        code = self.devices.code()
        response = self.request('/api/enroll', 'POST', dict(code=code, name='test phone'))
        self.assertEqual(response.status_code, 200)
        self.csrf = self.request('/api/session').json['csrf']
        return response

    def test_enrollment_cookie_and_single_use(self):
        code = self.devices.code()
        response = self.request('/api/enroll', 'POST', dict(code=code, name='phone'))
        cookie = response.headers['Set-Cookie']
        for flag in ['Secure', 'HttpOnly', 'SameSite=Strict', 'Path=/']:
            self.assertIn(flag, cookie)
        self.assertEqual(self.request('/api/enroll', 'POST', dict(code=code)).status_code, 403)
        with self.devices.connect() as db:
            hashed = db.execute('SELECT hash FROM devices').fetchone()[0]
        self.assertNotEqual(hashed, self.client.get_cookie(COOKIE, domain='print.example.com').value)

    def test_eight_digit_code_and_previous_code_invalidated(self):
        from unittest.mock import patch
        with patch('mobile.auth.secrets.randbelow', side_effect=[123, 456]):
            first = self.devices.code()
            second = self.devices.code()
        self.assertEqual(first, '00000123')
        self.assertEqual(second, '00000456')
        self.assertIsNone(self.devices.enroll(first, 'old'))
        self.assertIsNotNone(self.devices.enroll(second, 'phone'))

    def test_anonymous_status_camera_and_authentication_routes(self):
        for path in ['/api/view', '/api/camera/a', '/api/camera-health', '/api/session']:
            self.assertEqual(self.request(path).status_code, 401)
        self.cameras.acquire.assert_not_called()

    def test_read_only_even_when_authenticated(self):
        self.enroll()
        for path in ['/api/send', '/api/slice', '/api/control/stop', '/api/speed/3', '/api/code',
                     '/api/remote/extend', '/api/inbox', '/api/../api/control/pause']:
            for method in ['GET', 'POST', 'PUT', 'DELETE']:
                self.assertIn(self.request(path, method, {}).status_code, (404, 405))

    def test_csrf_origin_host(self):
        self.enroll()
        self.assertEqual(self.request('/api/viewer', 'POST', {'source': 'bambu'}, csrf=False).status_code, 403)
        self.assertEqual(self.request('/api/viewer', 'POST', {'source': 'bambu'}, origin=False).status_code, 403)
        response = self.client.post('/api/enroll', base_url=ORIGIN,
                                    headers={'Origin': 'https://evil.example'}, json={})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get('/api/view', base_url='https://wrong.example').status_code, 400)

    def test_device_checks_close_the_database(self):
        import os
        self.enroll()
        fds = lambda: len(os.listdir('/proc/self/fd'))
        before = fds()
        for _ in range(300):
            self.assertEqual(self.request('/api/view').status_code, 200)
        self.assertLess(fds() - before, 5)

    def test_revocation(self):
        self.enroll()
        ident = self.devices.list()[0][0]
        self.devices.revoke(ident)
        self.assertEqual(self.request('/api/view').status_code, 401)

    def test_expiry_and_enrollment_rate_limit(self):
        now = [1000]
        other = Devices(Path(self.temp.name) / 'other.sqlite', lambda: now[0])
        code = other.code()
        now[0] += 601
        self.assertIsNone(other.enroll(code, 'late'))
        token = other.enroll(other.code(), 'valid')
        self.assertIsNotNone(other.validate(token))
        now[0] += 91 * 86400
        self.assertIsNone(other.validate(token))
        for _ in range(10):
            self.assertEqual(self.request('/api/enroll', 'POST', {'code': 'bad'}).status_code, 403)
        self.assertEqual(self.request('/api/enroll', 'POST', {'code': 'bad'}).status_code, 429)

    def test_lease_ownership_and_source_validation(self):
        self.enroll()
        self.assertEqual(self.request('/api/viewer', 'POST', {'source': 'file:///etc/passwd'}).status_code, 400)
        self.cameras.acquire.return_value = 'viewer-identifier'
        self.assertEqual(self.request('/api/viewer', 'POST', {'source': 'bambu'}).json['viewer'], 'viewer-identifier')
        self.cameras.renew.return_value = False
        self.assertEqual(self.request('/api/camera/someone-elses-viewer').status_code, 410)
        self.cameras.frames.assert_not_called()

    def test_public_shell_has_no_secrets_and_security_headers(self):
        response = self.request('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn("frame-ancestors 'none'", response.headers['Content-Security-Policy'])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertNotIn('rtsps://', response.text)
        response = self.request('/static/manifest.webmanifest')
        self.assertEqual(response.status_code, 200)
        response.close()


class SharedPageTests(MobileTests):
    """The page both servers share, as the away-from-home server sends it."""
    def setUp(self):
        super().setUp()
        self.read = dict(view=lambda: dict(state='RUNNING'), filament=lambda: dict(summary='x', spools=[], slots={}),
                         plates=lambda: dict(sides=[], no_print={}), plate_png=lambda side: b'png')
        self.app = create_app(self.cameras, self.devices, read=self.read)
        self.app.testing = True
        self.client = self.app.test_client()

    def test_away_page_has_no_controls_and_suits_the_policy(self):
        html = self.request('/').text
        for ident in ('stop', 'stopask', 'pause', 'resume', 'speed', 'light', 'skipbtn', 'filadd', 'panel-settings'):
            self.assertNotIn('id="%s"' % ident, html)
        for text in ('style=', '<script>', '<!--', '{{', 'home.js', 'onclick='):
            self.assertNotIn(text, html)
        self.assertEqual(self.request('/ui/home.js').status_code, 404)
        self.assertEqual(self.request('/ui/index.html').status_code, 404)
        for name in ('yori.js', 'yori.css', 'away.js', 'frame.svg'):
            response = self.request('/ui/' + name)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('api/control', response.text)
            response.close()
        for gone in ('/old', '/api/status', '/static/app.js', '/static/style.css'):
            self.assertEqual(self.request(gone).status_code, 404)

    def test_page_opens_from_a_link_but_nothing_else_does(self):
        link = {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document'}
        get = lambda path, **h: self.client.get(path, base_url=ORIGIN, headers={**link, **h}).status_code  # noqa: E731
        self.assertEqual(get('/'), 200)
        self.assertEqual(get('/?event=' + 'a' * 32), 200)
        self.assertEqual(get('/', **{'Sec-Fetch-Dest': 'iframe'}), 403)
        self.assertEqual(get('/', **{'Sec-Fetch-Mode': 'cors'}), 403)
        self.enroll()
        for path in ('/api/view', '/api/session', '/api/filament', '/ui/yori.js'):
            self.assertEqual(get(path), 403)

    def test_web_server_lets_the_whole_page_through(self):
        import re
        conf = (Path(__file__).parent / 'deploy/print-mobile-ssl.conf').read_text()
        allowed = re.compile(re.search(r'<LocationMatch "([^"]+)"', conf)[1])
        html = self.request('/').text
        needed = [u.split('?')[0] for u in re.findall(r'(?:src|href)="(/[^"]*)"', html)]
        needed += ['/', '/ui/frame.svg', '/api/view', '/api/filament', '/api/platemap', '/api/platemap/6.png']
        for path in needed:
            self.assertRegex(path, allowed)
        for path in ('/old', '/api/status', '/static/app.js', '/api/control/stop', '/api/settings', '/api/skip', '/ui/home.js', '/api/filament/spools', '/api/platemap/7.png'):
            self.assertNotRegex(path, allowed)

    def test_views_need_enrollment_and_are_get_only(self):
        paths = ['/api/view', '/api/filament', '/api/platemap', '/api/platemap/1.png']
        for path in paths:
            self.assertEqual(self.request(path).status_code, 401)
        self.enroll()
        for path in paths:
            self.assertEqual(self.request(path).status_code, 200)
            for method in ('POST', 'PUT', 'DELETE'):
                self.assertIn(self.request(path, method, {}).status_code, (404, 405))
        self.assertEqual(self.request('/api/platemap/7.png').status_code, 404)
        for path in ('/api/filament/spools', '/api/filament/assign', '/api/settings', '/api/setup', '/api/skip'):
            self.assertIn(self.request(path, 'POST', {}).status_code, (404, 405))


class CacheTests(unittest.TestCase):
    def test_filename_without_credentials_or_negative_remaining(self):
        import json
        cache = StatusCache()
        cache.observe(dict(gcode_state='RUNNING', subtask_name='private-file', access_code='secret',
            mc_percent=17, ams={'ams': [dict(id='0', tray=[dict(id='0', remain=-1, tray_color='ABCDEF00')])]}))
        shown = cache.snapshot()
        self.assertEqual(shown['filename'], 'private-file')
        self.assertNotIn('secret', json.dumps(shown))
        self.assertIsNone(shown['ams'][0]['remaining_percent'])

    def test_clear_spool_flagged_privately(self):
        from status_schema import clean
        cache = StatusCache(lambda: 100)
        cache.observe(dict(gcode_state='IDLE', ams={'ams': [dict(id='0', tray=[
            dict(id='0', tray_type='PETG', tray_sub_brands='PETG Translucent', tray_color='00000000'),
            dict(id='3', tray_type='PLA', tray_sub_brands='PLA Basic', tray_color='000000FF')])]}))
        slots = cache.snapshot()['ams']
        self.assertEqual([s['clear'] for s in slots], [True, False])
        self.assertEqual([s['color'] for s in slots], ['#000000', '#000000'])
        self.assertNotIn('clear', clean(dict(cache.data))['ams'][0])   # cleaned schema unchanged

    def test_independent_freshness_and_unknowns(self):
        now = [100]
        cache = StatusCache(lambda: now[0])
        cache.observe(dict(gcode_state='RUNNING', mc_percent=12, ams={'ams': []}))
        now[0] = 200
        cache.observe(dict(nozzle_temper=220))
        self.assertEqual(cache.snapshot()['observed_at_unix'], 100)
        self.assertEqual(cache.snapshot()['ams_observed_at_unix'], 100)
        cache.observe(dict(gcode_state='RUNNING', mc_percent=15))
        self.assertEqual(cache.snapshot()['observed_at_unix'], 200)
        self.assertEqual(cache.snapshot()['ams_observed_at_unix'], 100)
        self.assertIsNone(cache.snapshot()['remaining_minutes'])
        cache.observe(dict(gcode_state='RUNNING', subtask_name='next-job'))
        self.assertEqual(cache.snapshot()['filename'], 'next-job')
        cache.observe(dict(gcode_state='IDLE'))
        self.assertIsNone(cache.snapshot()['filename'])


class CameraTests(unittest.TestCase):
    def test_parser_and_bounded_corrupt_input(self):
        frames, tail = split_jpegs(b'noise\xff\xd8one\xff\xd9\xff\xd8two')
        self.assertEqual(frames, [b'\xff\xd8one\xff\xd9'])
        self.assertEqual(tail, b'\xff\xd8two')
        self.assertLessEqual(len(split_jpegs(b'x' * 9000000)[1]), 8 * 1024 * 1024)

    def test_shared_reader_release_and_expiry(self):
        opened, closed = [], []
        class Reader:
            def __init__(self): opened.append(1)
            def read(self):
                time.sleep(.01)
                return b'\xff\xd8image\xff\xd9'
            def close(self): closed.append(1)
        now = [0]
        hub = CameraHub({'bambu': Reader}, lambda: now[0])
        a = hub.acquire('phone-a', 'bambu')
        b = hub.acquire('phone-b', 'bambu')
        self.addCleanup(hub.release, a, 'phone-a')
        self.addCleanup(hub.release, b, 'phone-b')
        time.sleep(.05)
        self.assertEqual(len(opened), 1)
        self.assertEqual(hub.health('bambu')['state'], 'live')
        self.assertFalse(hub.renew(a, 'attacker'))
        hub.release(a, 'phone-a')
        self.assertEqual(len(closed), 0)
        now[0] = 21                                  # last lease expired: the reader lingers
        time.sleep(.1)
        self.assertEqual(len(closed), 0)
        self.assertTrue(hub.health('bambu')['running'])
        now[0] = 21 + CameraHub.LINGER + 1
        deadline = time.monotonic() + 2
        while not closed and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(len(closed), 1)
        self.assertFalse(hub.health('bambu')['running'])
        self.assertFalse(hub.renew(b, 'phone-b'))

    def test_view_limit_ends_renewed_lease(self):
        class Reader:
            def read(self):
                time.sleep(.01)
                return b'\xff\xd8image\xff\xd9'
            def close(self): pass
        now = [0]
        hub = CameraHub({'bambu': Reader}, lambda: now[0])
        key = hub.acquire('viewer', 'bambu')
        self.addCleanup(hub.release, key, 'viewer')
        for t in range(15, CameraHub.MAX_VIEW, 15):
            now[0] = t
            self.assertTrue(hub.renew(key, 'viewer'))
        now[0] = CameraHub.MAX_VIEW
        self.assertFalse(hub.renew(key, 'viewer'))
        self.assertEqual(list(hub.frames(key, 'viewer')), [])

    def test_failed_camera_waits_for_viewer_and_cooldown(self):
        opens = []
        class Reader:
            def __init__(self):
                opens.append(1)
                raise OSError('port closed')
        now = [0]
        hub = CameraHub({'bambu': Reader}, lambda: now[0])
        a = hub.acquire('a', 'bambu')
        self.addCleanup(hub.release, a, 'a')
        deadline = time.monotonic() + 2
        while hub.health('bambu')['state'] != 'stopped' and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(hub.health('bambu')['state'], 'stopped')
        self.assertEqual(hub.health('bambu')['retry_in'], CameraHub.COOLDOWN)
        now[0] = 10
        self.assertTrue(hub.renew(a, 'a'))           # renewing never reconnects
        time.sleep(.1)
        self.assertEqual(len(opens), 1)
        self.assertEqual(list(hub.frames(a, 'a')), [])   # open streams end
        b = hub.acquire('b', 'bambu')                # Reconnect inside the cooldown: refused
        self.addCleanup(hub.release, b, 'b')
        time.sleep(.1)
        self.assertEqual(len(opens), 1)
        self.assertEqual(hub.health('bambu')['retry_in'], CameraHub.COOLDOWN - 10)
        now[0] = CameraHub.COOLDOWN                  # after the cooldown a Reconnect tries again
        c = hub.acquire('c', 'bambu')
        self.addCleanup(hub.release, c, 'c')
        deadline = time.monotonic() + 2
        while len(opens) < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(len(opens), 2)

    def test_new_viewer_joins_lingering_reader(self):
        opens = []
        class Reader:
            def __init__(self): opens.append(1)
            def read(self):
                time.sleep(.01)
                return b'\xff\xd8image\xff\xd9'
            def close(self): pass
        now = [0]
        hub = CameraHub({'bambu': Reader}, lambda: now[0])
        a = hub.acquire('a', 'bambu')
        time.sleep(.05)
        hub.release(a, 'a')
        now[0] = 30                                   # inside both the linger and the cooldown
        time.sleep(.05)
        b = hub.acquire('b', 'bambu')
        self.addCleanup(hub.release, b, 'b')
        time.sleep(.05)
        self.assertEqual(len(opens), 1)
        self.assertEqual(hub.health('bambu')['state'], 'live')

    def test_snapshot_shares_reader_and_requires_new_frame(self):
        closed = threading.Event()
        opens = []
        class Reader:
            def __init__(self): opens.append(1)
            def read(self):
                time.sleep(.02)
                return b'\xff\xd8fresh\xff\xd9'
            def close(self): closed.set()
        hub = CameraHub({'bambu': Reader})
        hub.LINGER = 0
        key = hub.acquire('viewer', 'bambu')
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'photo.jpg'
                hub.snapshot(path, timeout=1)
                self.assertEqual(path.read_bytes(), b'\xff\xd8fresh\xff\xd9')
                self.assertEqual(len(opens), 1)
                self.assertEqual(len(hub.leases), 1)
        finally:
            hub.release(key, 'viewer')
        self.assertTrue(closed.wait(2))

    def test_frame_waits_out_cooldown_without_a_second_connect(self):
        opens = []
        class Reader:
            def __init__(self):
                opens.append(1)
                if len(opens) == 1:
                    raise OSError('printer busy')
            def read(self):
                time.sleep(.02)
                return b'\xff\xd8ok\xff\xd9'
            def close(self): pass
        hub = CameraHub({'bambu': Reader})
        hub.LINGER, hub.COOLDOWN = 0, .3
        self.assertEqual(hub.frame(timeout=3), b'\xff\xd8ok\xff\xd9')
        self.assertEqual(len(opens), 2)

    def test_frame_times_out(self):
        class Reader:
            def __init__(self): raise OSError('no camera')
        hub = CameraHub({'bambu': Reader})
        hub.COOLDOWN = 10
        with self.assertRaises(TimeoutError):
            hub.frame(timeout=.5)

    def test_warmup_frames_skipped(self):
        class Reader:
            skip_frames = 2
            n = 0
            def read(self):
                time.sleep(.01)
                Reader.n += 1
                return b'\xff\xd8f%d\xff\xd9' % Reader.n
            def close(self): pass
        hub = CameraHub({'webcam': Reader})
        key = hub.acquire('viewer', 'webcam')
        try:
            deadline = time.monotonic() + 2
            while hub.sources['webcam']['frame'] is None and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(hub.sources['webcam']['frame'], b'\xff\xd8f3\xff\xd9')
        finally:
            hub.release(key, 'viewer')

    def test_stalled_reader_is_closed(self):
        now = [0]
        closed = threading.Event()
        class Reader:
            def read(self):
                time.sleep(.01)
                now[0] += 6
                return None
            def close(self): closed.set()
        hub = CameraHub({'bambu': Reader}, lambda: now[0])
        hub.FIRST_FRAME = 15     # inside the viewer lease, which this fake clock does not renew
        key = hub.acquire('viewer', 'bambu')
        try:
            self.assertTrue(closed.wait(2))
            self.assertEqual(hub.sources['bambu']['error'], 'TimeoutError')
            self.assertNotEqual(hub.health('bambu')['state'], 'live')
        finally:
            hub.release(key, 'viewer')

    def test_revoked_stream_terminates_and_releases(self):
        hub = CameraHub({'bambu': Mock()})
        # Disable worker so this test has no background work.
        hub._ensure = Mock()
        key = hub.acquire('phone', 'bambu')
        self.assertEqual(list(hub.frames(key, 'phone', valid=lambda: False)), [])
        self.assertNotIn(key, hub.leases)


if __name__ == '__main__':
    unittest.main()
