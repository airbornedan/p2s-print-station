"""Only allowlisted status fields reach the remote viewer."""
import json
import unittest

from status_schema import clean


class StatusSchemaTests(unittest.TestCase):
    def test_allowlist_and_unknowns(self):
        d = clean({'password': 'secret', 'file': 'private', 'state': 'RUNNING',
                   'progress_percent': float('nan'), 'remaining_minutes': -1,
                   'ams': [{'unit': '0', 'slot_index': '1', 'material': 'PLA',
                            'remaining_percent': -1, 'color': '#8E9089', 'secret': 'private'}]})
        self.assertNotIn('secret', json.dumps(d))
        self.assertNotIn('private', json.dumps(d))
        self.assertIsNone(d['progress_percent'])
        self.assertIsNone(d['remaining_minutes'])
        self.assertIsNone(d['ams'][0]['remaining_percent'])
        self.assertEqual(d['ams'][0]['slot_number'], 2)

    def test_empty_slot_and_absent_report(self):
        d = clean({'ams': [{'unit': 0, 'slot_index': 0}]})
        self.assertIsNone(d['observed_at_unix'])
        self.assertIsNone(d['ams'][0]['material'])
        self.assertIsNone(d['state'])


if __name__ == '__main__':
    unittest.main()
