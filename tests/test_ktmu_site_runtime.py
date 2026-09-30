import tempfile
import unittest
from pathlib import Path

from scripts.ktmu_site_runtime import normalize_schedule


class SiteRuntimeTests(unittest.TestCase):
    def test_only_normalization_fields_are_adopted_and_input_is_unchanged(self):
        source = '''import React from 'react';
const uid = () => 'test';
function normalizeStoredData(input) {
  return {...input, users:['do not adopt'], schedule:{...input.schedule, unplaced:['a']}};
}
/* ============================== generic table */
throw Error('UI code must not execute');
'''
        data = {'schedule': {'unplaced': []}, 'config': {}, 'loads': [], 'users': ['original']}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'App.jsx'
            path.write_text(source)
            result = normalize_schedule(data, path)
        self.assertEqual(data['schedule']['unplaced'], [])
        self.assertEqual(result['schedule']['unplaced'], ['a'])
        self.assertEqual(result['users'], ['original'])

    def test_unknown_source_layout_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'App.jsx'
            path.write_text('throw Error("must not execute");')
            with self.assertRaisesRegex(ValueError, 'source layout'):
                normalize_schedule({}, path)
