import os
import tempfile
import unittest
import zipfile

from filament import Inventory, sliced_grams

TAG = 'AAAA000000000001'


def tray(slot, typ='PETG', tag='0000000000000000'):
    return {'ams': {'ams': [{'id': '0', 'tray': [{'id': str(slot), 'tray_type': typ, 'tag_uid': tag}]}]}}


def empty(slot):
    return {'ams': {'ams': [{'id': '0', 'tray': [{'id': str(slot)}]}]}}


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sent = []
        self.file = os.path.join(self.dir.name, 'job.gcode.3mf')
        with zipfile.ZipFile(self.file, 'w') as z:
            z.writestr('Metadata/slice_info.config',
                       '<config><plate><filament id="1" type="PETG" used_m="10" used_g="40.0"/></plate></config>')
        self.inv = self.make()
        for i in range(4):
            self.inv.observe(empty(i))

    def make(self):
        return Inventory(os.path.join(self.dir.name, 'filament.json'), notify=lambda m, p, a=(): self.sent.append((m, a)),
                         fetch=lambda name: self.file, assign_url='/assign?slot=%d&spool=%d', spawn=lambda f: f())

    def print_job(self, mapping, end='FINISH', percent=100):
        self.inv.observe({'gcode_state': 'IDLE'})
        self.inv.observe({'gcode_state': 'PREPARE', 'subtask_name': 'job'})
        self.inv.observe({'gcode_state': 'RUNNING', 'mapping': mapping, 'mc_percent': percent})
        self.inv.observe({'gcode_state': end})

    def test_summary_groups_new_and_opened(self):
        self.inv.add('Insignia', 'petg', 'clear', 1000, count=2)
        g = self.inv.add('Insignia', 'PETG', 'gray', 1000)[0]
        self.inv.update(g, left_g=500)
        self.assertEqual(self.inv.summary('petg'),
                         'PETG: 2 new clear Insignia, 1000 g each; gray Insignia, about 500 g.')

    def test_tagged_spool_is_found_and_charged(self):
        sid = self.inv.add('Insignia', 'PETG', 'clear', 1000)[0]
        self.inv.observe(tray(1, tag=TAG))
        self.assertIn('Slot 2: PETG with a new tag', self.sent[-1][0])
        self.assertEqual(self.sent[-1][1][0]['url'], '/assign?slot=1&spool=%d' % sid)
        self.inv.assign(1, sid)
        self.inv.observe(empty(1))
        self.inv.observe(tray(1, tag=TAG))                       # reloaded: known tag, no question
        self.assertEqual(len(self.sent), 1)
        self.print_job([1])
        self.assertEqual(self.inv.status()['spools'][0]['left_g'], 960.0)

    def test_failed_print_charges_percent_done(self):
        sid = self.inv.add('', 'PETG', 'black', 100)[0]
        self.inv.observe(tray(0))
        self.inv.assign(0, sid)
        self.print_job([0], end='FAILED', percent=25)
        self.assertEqual(self.inv.status()['spools'][0]['left_g'], 90.0)
        self.assertEqual(self.inv.shortfall({0: 150}), [(0, 'black PETG', 90, 150)])

    def test_unloaded_spool_goes_to_shelf_and_survives_restart(self):
        sid = self.inv.add('Bambu', 'PLA', 'white', 1000)[0]
        self.inv.observe(tray(2, 'PLA', TAG))
        self.inv.assign(2, sid)
        self.inv.observe(empty(2))
        again = self.make()
        self.assertIsNone(again.status()['spools'][0]['slot'])
        self.assertEqual(again.status()['spools'][0]['tag'], TAG)

    def test_used_up_frees_the_tag(self):
        a = self.inv.add('', 'PETG', 'black', 1000)[0]
        self.inv.observe(tray(0, tag=TAG))
        self.inv.assign(0, a)
        self.inv.update(a, gone=True)
        b = self.inv.add('', 'PETG', 'clear', 1000)[0]
        self.inv.observe(empty(0))
        self.inv.observe(tray(0, tag=TAG))                       # same tag on the next spool: asks again
        self.assertEqual(self.sent[-1][1][0]['url'], '/assign?slot=0&spool=%d' % b)

    def test_first_sighting_is_silent(self):
        fresh = Inventory(os.path.join(self.dir.name, 'fresh.json'), notify=lambda m, p, a=(): self.sent.append(m),
                          spawn=lambda f: f())
        fresh.observe(tray(3, 'PLA', TAG))
        self.assertEqual(self.sent, [])
        fresh.observe(empty(3))
        fresh.observe(tray(3, 'PLA', TAG))                       # a real load later does ask
        self.assertEqual(len(self.sent), 1)

    def test_tag_added_by_reader_is_recognized(self):
        self.inv.add('', 'PLA', 'blue', 1000, tag=TAG.lower())
        self.inv.observe(tray(0, 'PLA'))
        self.inv.observe(empty(0))
        self.inv.observe(tray(0, 'PLA', TAG))
        self.assertEqual(self.inv.status()['spools'][0]['slot'], 0)
        with self.assertRaises(ValueError):
            self.inv.add('', 'PLA', 'red', 1000, tag=TAG)

    def test_sliced_grams(self):
        self.assertEqual(sliced_grams(self.file), {1: 40.0})


if __name__ == '__main__':
    unittest.main()
