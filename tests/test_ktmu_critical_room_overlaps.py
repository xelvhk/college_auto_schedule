import argparse
import unittest

from scripts.repair_ktmu_critical_room_overlaps import parse_forced_room


class CriticalRoomOverlapTests(unittest.TestCase):
    def test_parses_explicit_instance_room_pair(self):
        self.assertEqual(parse_forced_room('lesson__L1=room42'), ('lesson__L1', 'room42'))

    def test_rejects_incomplete_pair(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_forced_room('lesson__L1')


if __name__ == '__main__':
    unittest.main()
