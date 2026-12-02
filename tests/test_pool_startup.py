"""Pool startup must not turn one account's cooldown into an instance outage."""
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from sqlalchemy import select

from tests import test_cookie_pool
from webapp.database import download_permits
from webapp.downloads import YouTubeAccountLimited
from webapp.fleet_routes import check_instance
from webapp.config.settings import DEFAULTS
from webapp.throughput import PipelineBusy
from webapp.youtube_auth import ProbeResult, YouTubeAuth


class PoolStartupTests(unittest.TestCase):
    setUp = test_cookie_pool.CookiePoolTests.setUp
    pool = test_cookie_pool.CookiePoolTests.pool

    def startup(self, config=None):
        config = {**DEFAULTS, **(config or self.config), 'proxy_mode': 'direct', 'min_free_gb': 0}
        fleet = SimpleNamespace(store=self.store, id='fixture',
            local_settings=lambda: {'config': config, 'base': str(self.base)})
        with patch('webapp.environment.require_native_environment'):
            return check_instance(SimpleNamespace(extensions={}), fleet, {})

    def test_cooling_account_does_not_block_healthy_pool_member(self):
        pool = self.pool()
        cooling_identity, _, scope = pool.accounts[0]
        pool.outcome(scope, YouTubeAccountLimited('limited'))
        before = pool.status()['accounts'][0]
        config = dict(self.config)
        with patch('webapp.youtube_auth.probe') as probe:
            value, status = self.startup(config)
        self.assertEqual(status, 200, value)
        probe.assert_not_called()
        with pool.assignment() as selected:
            self.assertIn(selected['_cookie_pool_selected'], set(self.ids) - {cooling_identity})
        self.assertNotIn('youtube_cookie', config)
        after = pool.status()['accounts'][0]
        for field in ('cooldown_until', 'limited_count', 'recovery_mode', 'interval'):
            self.assertEqual(before[field], after[field])
        with self.store.connect() as db:
            self.assertEqual(db.execute(select(download_permits)).all(), [])

    def test_all_cooling_starts_in_waiting_state_without_network_or_resetting_state(self):
        pool = self.pool()
        for _, _, scope in pool.accounts:
            pool.outcome(scope, YouTubeAccountLimited('limited'))
        before = pool.status()
        with patch('webapp.youtube_auth.probe') as probe, \
                patch.object(YouTubeAuth, 'clear_block') as clear:
            value, status = self.startup()
        self.assertEqual(status, 200, value)
        probe.assert_not_called()
        clear.assert_called_once()
        self.assertEqual(pool.status()['accounts'], before['accounts'])
        with self.assertRaises(PipelineBusy):
            with pool.assignment():
                self.fail('Startup bypassed cooldown')
        pool.router.clock = lambda db: max(a['cooldown_until'] for a in before['accounts']) + 1
        with pool.assignment() as selected:
            self.assertIn(selected['_cookie_pool_selected'], self.ids)
            session = next(s for s in pool.status()['session_states']
                           if s['id'] == selected['_cookie_pool_selected'])
            self.assertEqual(session['state'], 'recovery')
            self.assertEqual(session['limit'], 1)
            self.assertGreaterEqual(session['interval'], 180)

    def test_instance_preflight_does_not_probe_or_clear_account_state(self):
        pool = self.pool()
        before = pool.status()['session_states']
        with patch('webapp.youtube_auth.probe') as probe:
            value, status = self.startup()
        self.assertEqual(status, 200, value)
        probe.assert_not_called()
        self.assertEqual(pool.status()['session_states'], before)

    def test_manual_login_check_still_refuses_the_cooling_account(self):
        pool = self.pool()
        pool.outcome(pool.accounts[0][2], YouTubeAccountLimited('limited'))
        with patch('webapp.youtube_auth.probe') as probe:
            with self.assertRaises(PipelineBusy):
                YouTubeAuth(self.store).check_profile(self.ids[0], self.config, self.base, force=True)
        probe.assert_not_called()

    def test_manual_login_429_cools_each_account_then_allows_waiting_startup(self):
        auth = YouTubeAuth(self.store)
        with patch('webapp.youtube_auth.probe', return_value=ProbeResult(
                'rate_limited', 'fixture 429', http_status=429, retry_after=600)) as probe:
            for identity in self.ids:
                result = auth.check_profile(identity, self.config, self.base, force=True)
                self.assertEqual(result['state'], 'rate_limited')
            value, status = self.startup()
        self.assertEqual(status, 200, value)
        self.assertEqual(probe.call_count, len(self.ids))
        self.assertTrue(all(s['state'] == 'cooldown' for s in self.pool().status()['session_states']))

    def test_startup_without_account_pool_requires_assignment(self):
        config = {**self.config, 'youtube_cookie_pool': []}
        with patch('webapp.youtube_auth.probe') as probe:
            value, status = self.startup(config)
        self.assertEqual(status, 409, value)
        probe.assert_not_called()


if __name__ == '__main__':
    unittest.main()
