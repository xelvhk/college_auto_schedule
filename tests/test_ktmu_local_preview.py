import copy
import unittest

from scripts.prepare_ktmu_local_preview import local_admin_copy


class LocalPreviewTests(unittest.TestCase):
    def test_adds_only_separate_local_user_and_keeps_schedule_exact(self):
        data = {'users': [{'id':'real', 'login':'real', 'passwordHash':'untouched'}],
                'schedule': {'instances':[{'instId':'a','customWeeks':[1]}],
                             'assignment': {'a':{'day':1,'period':2}}}}
        before = copy.deepcopy(data)
        result, password = local_admin_copy(data)
        self.assertEqual(data, before)
        self.assertEqual(result['schedule'], data['schedule'])
        self.assertEqual(result['users'][0], data['users'][0])
        self.assertEqual(result['users'][1]['login'], 'local-preview')
        self.assertNotEqual(result['users'][1]['passwordHash'], password)
        self.assertGreaterEqual(len(password), 24)

    def test_existing_local_login_is_never_overwritten(self):
        with self.assertRaises(ValueError):
            local_admin_copy({'users':[{'login':'LOCAL-PREVIEW'}]})
