"""configure_apps changes only what differs, adds what's missing, and with
--check changes nothing."""
import copy
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import configure_apps as ca  # noqa: E402


def fld(**kw):
    return [{'name': k, 'value': v} for k, v in kw.items()]


class FakeArrApi:
    """A Sonarr-ish API held in a dict, recording writes."""

    def __init__(self, state):
        self.state, self.writes = state, []

    def up(self, path, tries=1, wait=10):
        return True

    def call(self, method, path, body=None, timeout=60):
        if method != 'GET':
            self.writes.append((method, path, copy.deepcopy(body)))
            return body
        if path.endswith('/schema'):
            kind = path.split('/')[1]
            impls = {'downloadclient': ['Deluge', 'Nzbget'], 'notification': ['CustomScript', 'PlexServer']}[kind]
            return [{'id': 0, 'implementation': i, 'presets': [],
                     'fields': fld(host='', port=0, password='', path='', authToken='', updateLibrary=False,
                                   username='', tvCategory='')} for i in impls]
        return copy.deepcopy(self.state[path])


def good_sonarr():
    return {
        '/config/mediamanagement': {'id': 1, 'autoUnmonitorPreviouslyDownloadedEpisodes': True,
                                    'deleteEmptyFolders': True},
        '/config/downloadclient': {'id': 1, 'enableCompletedDownloadHandling': True, 'autoRedownloadFailed': True},
        '/rootfolder': [{'id': 1, 'path': '/tv'}],
        '/downloadclient': [{'id': 1, 'implementation': 'Deluge', 'fields': fld(tvCategory='tv-sonarr')},
                            {'id': 2, 'implementation': 'Nzbget', 'fields': fld(tvCategory='Series')}],
        '/notification': [
            {'id': 1, 'name': 'MediaBox Converter', 'implementation': 'CustomScript',
             'fields': fld(path='/scripts/import.sh'), **{t: True for t in ca.SCRIPT_TRIGGERS['sonarr']}},
            {'id': 2, 'name': 'Plex', 'implementation': 'PlexServer', 'fields': fld(updateLibrary=True),
             **{t: True for t in ca.PLEX_TRIGGERS['sonarr']}}],
    }


class ArrTest(unittest.TestCase):
    def run_with(self, state, check=False):
        api = FakeArrApi(state)
        run = ca.Run(check)
        with mock.patch.object(ca, 'Api', return_value=api), \
                mock.patch.object(ca, 'api_key_xml', return_value='k'), \
                mock.patch.object(ca, 'nzbget_login', return_value=None), \
                mock.patch('builtins.print'):
            ca.configure_arr(run, 'sonarr', '10.0.0.1', 'tok')
        return run, api

    def test_right_already_changes_nothing(self):
        run, api = self.run_with(good_sonarr())
        self.assertEqual(api.writes, [])
        self.assertEqual(run.changes, [])
        self.assertEqual(run.problems, [])

    def test_fixes_only_what_differs(self):
        state = good_sonarr()
        state['/config/mediamanagement']['autoUnmonitorPreviouslyDownloadedEpisodes'] = False
        state['/notification'][0]['onSeriesDelete'] = False
        state['/downloadclient'][0]['fields'] = fld(tvCategory='')
        run, api = self.run_with(state)
        self.assertEqual(len(api.writes), 3)
        mm = next(b for m, p, b in api.writes if p == '/config/mediamanagement/1')
        self.assertTrue(mm['autoUnmonitorPreviouslyDownloadedEpisodes'])
        note = next(b for m, p, b in api.writes if p == '/notification/1')
        self.assertTrue(note['onSeriesDelete'])
        deluge = next(b for m, p, b in api.writes if p == '/downloadclient/1')
        self.assertEqual(ca.field(deluge, 'tvCategory'), 'tv-sonarr')

    def test_adds_missing_connect_and_client(self):
        state = good_sonarr()
        state['/notification'] = []
        state['/downloadclient'] = []
        run, api = self.run_with(state)
        posts = [(p, b) for m, p, b in api.writes if m == 'POST']
        script = next(b for p, b in posts if p == '/notification' and b['implementation'] == 'CustomScript')
        self.assertEqual(ca.field(script, 'path'), '/scripts/import.sh')
        self.assertTrue(all(script[t] for t in ca.SCRIPT_TRIGGERS['sonarr']))
        plex = next(b for p, b in posts if p == '/notification' and b['implementation'] == 'PlexServer')
        self.assertEqual(ca.field(plex, 'authToken'), 'tok')
        deluge = next(b for p, b in posts if p == '/downloadclient')
        self.assertEqual(ca.field(deluge, 'host'), '10.0.0.1')
        self.assertNotIn('id', deluge)

    def test_check_changes_nothing(self):
        state = good_sonarr()
        state['/notification'] = []
        state['/config/downloadclient']['autoRedownloadFailed'] = False
        run, api = self.run_with(state, check=True)
        self.assertEqual(api.writes, [])
        self.assertEqual(len(run.changes), 3)


class PlexTest(unittest.TestCase):
    def test_only_different_prefs_sent(self):
        prefs = [{'id': k, 'value': v} for k, v in ca.PLEX_PREFS.items()]
        prefs[0]['value'] = False                       # allowMediaDeletion off
        prefs.append({'id': 'Other', 'value': 'x'})
        api = mock.Mock()
        api.up.return_value = True
        api.call.side_effect = lambda m, p, b=None, timeout=60: (
            {'MediaContainer': {'Setting': prefs}} if m == 'GET' else None)
        run = ca.Run(False)
        with mock.patch.object(ca, 'Api', return_value=api), mock.patch('builtins.print'):
            ca.configure_plex(run, '10.0.0.1', 'tok')
        puts = [c.args[1] for c in api.call.call_args_list if c.args[0] == 'PUT']
        self.assertEqual(puts, ['/:/prefs?allowMediaDeletion=1'])

    def test_string_numbers_match(self):
        """Plex reports some numbers as strings; they're not changes."""
        prefs = [{'id': k, 'value': str(v) if isinstance(v, int) and not isinstance(v, bool) else v}
                 for k, v in ca.PLEX_PREFS.items()]
        api = mock.Mock()
        api.up.return_value = True
        api.call.return_value = {'MediaContainer': {'Setting': prefs}}
        run = ca.Run(False)
        with mock.patch.object(ca, 'Api', return_value=api), mock.patch('builtins.print'):
            ca.configure_plex(run, '10.0.0.1', 'tok')
        self.assertEqual(run.changes, [])


if __name__ == '__main__':
    unittest.main()
