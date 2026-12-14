import unittest
from unittest import mock

import station


class AlertRoute(unittest.TestCase):
    def run_alert(self, url, topic, url_fails=False):
        sent = []
        def to_url(u, msg, pri, actions=()):
            if url_fails:
                raise OSError("down")
            sent.append(("url", u))
        conf = {"notify_url": url}
        with mock.patch.object(station.siteconf, "get", side_effect=lambda k: conf[k]), \
             mock.patch.object(station, "_ntfy_topic", return_value=topic), \
             mock.patch.object(station, "_publish_notify_url", side_effect=to_url), \
             mock.patch.object(station, "_publish_ntfy", side_effect=lambda t, m, p: sent.append(("ntfy", t))):
            station._publish_alert("hi", 3)
        return sent

    def test_url_first(self):
        self.assertEqual(self.run_alert("http://127.0.0.1:1/send", "topic"), [("url", "http://127.0.0.1:1/send")])

    def test_ntfy_fallback(self):
        self.assertEqual(self.run_alert("http://127.0.0.1:1/send", "topic", url_fails=True), [("ntfy", "topic")])

    def test_ntfy_only(self):
        self.assertEqual(self.run_alert("", "topic"), [("ntfy", "topic")])

    def test_url_fails_no_topic(self):
        with self.assertRaises(OSError):
            self.run_alert("http://127.0.0.1:1/send", "", url_fails=True)

    def test_nothing_set(self):
        with self.assertRaises(ValueError):
            self.run_alert("", "")


if __name__ == "__main__":
    unittest.main()
