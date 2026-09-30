import copy
import unittest

from scripts.prepare_ktmu_emergency import compose_seed
from tests.test_ktmu_public_alignment import fixture


class EmergencySeedTests(unittest.TestCase):
    def test_adopts_approved_schedule_but_keeps_local_metadata(self):
        _, payload = fixture()
        current = copy.deepcopy(payload['data'])
        aligned = copy.deepcopy(current)
        current.update(users=['local'], publishedAt='local-history', graphState={'l': 'local'})
        aligned.update(users=['import'], publishedAt='stale', graphState={'l': 'import'})
        aligned['schedule']['stats'] = {'placed': 99}
        before = copy.deepcopy(current)
        result = compose_seed(current, aligned)
        self.assertEqual(result['schedule'], aligned['schedule'])
        self.assertEqual({k:v for k,v in result.items() if k!='schedule'},
                         {k:v for k,v in current.items() if k!='schedule'})
        self.assertEqual(current, before)

    def test_rejects_different_public_week_and_unapproved_references(self):
        _, payload = fixture()
        current = payload['data']
        for field in ['schedule', 'loads', 'config']:
            aligned = copy.deepcopy(current)
            if field == 'schedule':
                aligned['schedule']['assignment']['a']['period'] = 0
            else:
                aligned[field] = {} if field == 'config' else []
            with self.subTest(field=field), self.assertRaises(ValueError):
                compose_seed(current, aligned)
