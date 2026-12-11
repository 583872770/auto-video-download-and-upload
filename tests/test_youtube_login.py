from http.cookiejar import MozillaCookieJar
from pathlib import Path
import tempfile
import unittest

from Utils.youtube_login import save_youtube_cookies
from unittest.mock import AsyncMock, MagicMock, patch
import asyncio


def cookie(domain, name='session', expires=-1):
    return {'domain': domain, 'name': name, 'value': 'test-value', 'path': '/',
            'secure': True, 'httpOnly': True, 'expires': expires}


class YoutubeCookieTests(unittest.TestCase):
    def test_netscape_roundtrip_preserves_session_and_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'youtube.txt'
            save_youtube_cookies([cookie('.youtube.com'), cookie('www.youtube.com', 'persistent', 2000000000)], target)
            jar = MozillaCookieJar(str(target))
            jar.load(ignore_discard=True, ignore_expires=True)
            values = {entry.name: entry for entry in jar}
            self.assertEqual(values['session'].value, 'test-value')
            self.assertIsNone(values['session'].expires)
            self.assertTrue(values['session'].secure)
            self.assertEqual(values['persistent'].expires, 2000000000)
            self.assertEqual(list(Path(directory).glob('.youtube-*')), [])

    def test_google_and_lookalike_domains_are_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'youtube.txt'
            save_youtube_cookies([cookie('.youtube.com'), cookie('.google.com'),
                                  cookie('youtube.com.example'), cookie('notyoutube.com')], target)
            jar = MozillaCookieJar(str(target))
            jar.load(ignore_discard=True, ignore_expires=True)
            self.assertEqual([entry.domain for entry in jar], ['.youtube.com'])

    def test_missing_youtube_session_keeps_previous_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'youtube.txt'
            target.write_text('previous session', encoding='utf-8')
            with self.assertRaises(ValueError):
                save_youtube_cookies([cookie('.google.com')], target)
            self.assertEqual(target.read_text(encoding='utf-8'), 'previous session')


class YoutubeBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_page_requires_google_origin_exact_heading_and_matching_visible_email(self):
        from scripts.login_youtube import account_disabled

        page = MagicMock(url='https://accounts.google.com/signin/v2/disabled')
        for origin, heading, displayed_email, visible, expected in (
                ('https://accounts.google.com', 'Your account has been disabled', 'SAMPLE@example.com', True, True),
                ('https://accounts.google.com', '您的帐号已停用', 'sample@example.com', True, True),
                ('https://accounts.google.com.evil.test', 'Your account has been disabled', 'sample@example.com', True, False),
                ('http://accounts.google.com', 'Your account has been disabled', 'sample@example.com', True, False),
                ('https://accounts.google.com', 'Wrong password', 'sample@example.com', True, False),
                ('https://accounts.google.com', 'Your account has been disabled', 'other@example.com', True, False),
                ('https://accounts.google.com', 'Your account has been disabled', 'sample@example.com', False, False)):
            with self.subTest(origin=origin, heading=heading, email=displayed_email, visible=visible):
                page.url = origin + '/signin/v2/disabled'
                page.get_by_role.side_effect = lambda role, name: MagicMock(first=MagicMock(
                    is_visible=AsyncMock(return_value=role == 'heading' and bool(name.fullmatch(heading)))))
                page.get_by_text.side_effect = lambda name: MagicMock(first=MagicMock(
                    is_visible=AsyncMock(return_value=visible and bool(name.fullmatch(displayed_email)))))
                self.assertEqual(await account_disabled(page, 'sample@example.com'), expected)

    async def test_disabled_page_finishes_before_autofill_and_cookie_export(self):
        from scripts.login_youtube import GoogleAccountDisabled, login

        page = AsyncMock(url='https://accounts.google.com/signin/v2/disabled')
        visible = MagicMock(first=MagicMock(is_visible=AsyncMock(return_value=True)))
        page.get_by_role = MagicMock(return_value=visible)
        page.get_by_text = MagicMock(return_value=visible)
        context = AsyncMock()
        context.new_page.return_value = page
        session = AsyncMock()
        session.__aenter__.return_value = context
        with patch('scripts.login_youtube.async_playwright'), \
                patch('scripts.login_youtube.browser_session', return_value=session), \
                patch('scripts.login_youtube.GoogleSignIn.advance', new_callable=AsyncMock) as advance, \
                patch('scripts.login_youtube.save_youtube_cookies') as save:
            with self.assertRaises(GoogleAccountDisabled):
                await login({}, Path('unused.txt'), expected_email='sample@example.com')
            advance.assert_not_awaited()
            context.cookies.assert_not_awaited()
            save.assert_not_called()
            session.__aexit__.assert_awaited_once()

    async def test_automatic_fields_submit_once_only_on_google_and_challenges_hand_off(self):
        from scripts.login_youtube import GoogleSignIn
        elements = {}
        def locator(selector):
            if selector not in elements:
                item = MagicMock()
                item.first = item
                item.is_visible = AsyncMock(return_value=False)
                item.get_attribute = AsyncMock(return_value=None)
                item.fill, item.click = AsyncMock(), AsyncMock()
                elements[selector] = item
            return elements[selector]
        page=MagicMock()
        page.locator.side_effect=locator
        email=locator(GoogleSignIn.IDENTIFIER)
        password=locator(GoogleSignIn.PASSWORD)
        email.is_visible.return_value=True
        report=MagicMock()
        assistant=GoogleSignIn({'email':'test@example.com','password':'private-fixture'},report)
        for address in ('http://accounts.google.com/', 'https://accounts.google.com.example/signin',
                        'https://example.com/', 'https://accounts.google.com:8443/'):
            page.url=address
            await assistant.advance(page)
        email.fill.assert_not_awaited()
        page.url='https://accounts.google.com/v3/signin/identifier'
        await assistant.advance(page)
        await assistant.advance(page)
        email.fill.assert_awaited_once_with('test@example.com',timeout=3000)
        password.is_visible.return_value=True
        await assistant.advance(page)
        await assistant.advance(page)
        password.fill.assert_awaited_once_with('private-fixture',timeout=3000)
        self.assertIsNone(assistant.password)
        self.assertNotIn('private-fixture',str(report.call_args_list))
        challenge=GoogleSignIn({'email':'test@example.com','password':'other-fixture'},report)
        locator(GoogleSignIn.CHALLENGE).is_visible.return_value=True
        await challenge.advance(page)
        self.assertTrue(challenge.stopped)
        self.assertIsNone(challenge.password)
        self.assertEqual(password.fill.await_count,1)

    async def test_account_browser_rejects_wrong_email_before_export(self):
        from scripts.login_youtube import login
        page, avatar, refusal = AsyncMock(), MagicMock(), MagicMock()
        page.url='https://www.youtube.com/'
        avatar.first,refusal.first=avatar,refusal
        avatar.wait_for=AsyncMock()
        refusal.is_visible=AsyncMock(return_value=False)
        page.locator=MagicMock(return_value=avatar)
        page.get_by_text=MagicMock(return_value=refusal)
        context=AsyncMock();context.new_page.return_value=page
        session=AsyncMock();session.__aenter__.return_value=context
        with patch('scripts.login_youtube.async_playwright') as driver, \
                patch('scripts.login_youtube.browser_session',return_value=session), \
                patch('scripts.login_youtube.current_account_name',AsyncMock(return_value='other@example.com')), \
                patch('scripts.login_youtube.save_youtube_cookies') as save:
            driver.return_value.__aenter__=AsyncMock(return_value=MagicMock())
            driver.return_value.__aexit__=AsyncMock(return_value=False)
            with self.assertRaisesRegex(RuntimeError,'邮箱'):
                await login({},Path('unused.txt'),expected_email='expected@example.com')
            save.assert_not_called()
            context.cookies.assert_not_awaited()

    async def test_direct_login_skips_email_inbox_and_hands_off_recovery(self):
        from scripts.login_youtube import AutomaticLoginNeedsUser, GoogleSignIn, login

        page = AsyncMock(url='https://accounts.google.com/v3/signin/challenge/kpe')
        field = MagicMock(first=MagicMock(is_visible=AsyncMock(return_value=False)))
        page.get_by_text = MagicMock(return_value=field)
        page.get_by_role = MagicMock(return_value=field)
        page.locator = MagicMock(return_value=field)
        context = AsyncMock()
        context.new_page.return_value = page
        session = AsyncMock()
        session.__aenter__.return_value = context
        with patch('scripts.login_youtube.async_playwright'), \
                patch('scripts.login_youtube.browser_session', return_value=session), \
                patch('scripts.login_youtube.email_inbox') as inbox:
            with self.assertRaisesRegex(AutomaticLoginNeedsUser, 'Google 要求额外验证'):
                await login({}, Path('unused.txt'), direct=True, automatic_only=True,
                            credentials={'email': 'test@example.com', 'password': 'test-only'},
                            expected_email='test@example.com')
        inbox.assert_not_called()
        page.locator.assert_not_called()

        page.url = 'https://accounts.google.com/v3/signin/challenge/pwd'
        password = MagicMock(first=MagicMock(is_visible=AsyncMock(return_value=True),
                                             fill=AsyncMock()))
        field.first.click = AsyncMock()
        page.locator.side_effect = lambda selector: password if selector == GoogleSignIn.PASSWORD else field
        assistant = GoogleSignIn({'email': 'test@example.com', 'password': 'test-only'}, MagicMock(), direct=True)
        await assistant.advance(page)
        password.first.fill.assert_awaited_once_with('test-only', timeout=3000)

    async def test_direct_login_confirms_only_matching_workspace_notice_once(self):
        from scripts.login_youtube import GoogleSignIn

        path = '/v3/signin/speedbump/workspacetermsofservice'
        for origin, mode, display, button_label, password_sent, expected in (
                ('accounts.google.com', True, 'fixture@example.com.', 'I understand', True, 1),
                ('accounts.google.com', True, 'other@example.com', 'I understand', True, 0),
                ('accounts.google.com', True, 'fixture@example.com.evil', 'I understand', True, 0),
                ('accounts.google.com', True, 'fixture@example.com', 'Accept', True, 0),
                ('accounts.google.com', True, 'fixture@example.com', 'I understand', False, 0),
                ('accounts.google.com', False, 'fixture@example.com', 'I understand', True, 0),
                ('accounts.google.com.example', True, 'fixture@example.com', 'I understand', True, 0)):
            with self.subTest(origin=origin, direct=mode, display=display, label=button_label):
                notice_button = MagicMock(click=AsyncMock(), is_enabled=AsyncMock(return_value=True))
                page = MagicMock(url='https://' + origin + path + '?flow=fixture')
                page.get_by_text.side_effect = lambda pattern: MagicMock(first=MagicMock(
                    is_visible=AsyncMock(return_value=bool(pattern.search('Account: ' + display)))))
                page.get_by_role.side_effect = lambda role, name: MagicMock(first=notice_button)
                notice_button.is_visible = AsyncMock(side_effect=lambda: bool(
                    page.get_by_role.call_args.kwargs['name'].fullmatch(button_label)))
                page.locator.return_value.first.is_visible = AsyncMock(return_value=False)
                assistant = GoogleSignIn({'email': 'fixture@example.com', 'password': 'test-only'}, MagicMock(), direct=mode)
                assistant.password_sent = password_sent
                await assistant.advance(page)
                await assistant.advance(page)
                self.assertEqual(notice_button.click.await_count, expected)

    async def test_account_label_comes_only_from_active_account_header(self):
        from scripts.login_youtube import current_account_name
        from playwright.async_api import TimeoutError as BrowserTimeoutError
        page, avatar, header = MagicMock(), MagicMock(), MagicMock()
        avatar.first, header.first = avatar, header
        avatar.click, header.wait_for = AsyncMock(), AsyncMock()
        page.locator.side_effect = lambda selector: {'#avatar-btn': avatar,
            'ytd-active-account-header-renderer': header}[selector]
        for labels, expected in [({'#email': ' alice@example.test ', '#account-name': 'Alice'}, 'alice@example.test'),
                                 ({'#email': '', '#account-name': '频道名称'}, '频道名称'),
                                 ({'#channel-handle': '@alice'}, '@alice'), ({}, None)]:
            def field(selector):
                element = MagicMock()
                element.first = element
                element.inner_text = AsyncMock(return_value=labels.get(selector, ''))
                if selector not in labels:
                    element.inner_text.side_effect = BrowserTimeoutError('Missing optional field')
                return element
            header.locator.side_effect = field
            self.assertEqual(await current_account_name(page), expected)
        header.wait_for.side_effect = BrowserTimeoutError('Account menu changed')
        self.assertIsNone(await current_account_name(page))

    async def test_login_returns_account_label_before_cookie_export_and_can_fall_back(self):
        from scripts.login_youtube import login
        for account_result in ('alice@example.test', asyncio.TimeoutError()):
            page, avatar, refusal = AsyncMock(), MagicMock(), MagicMock()
            avatar.first, refusal.first = avatar, refusal
            avatar.wait_for = AsyncMock()
            refusal.is_visible = AsyncMock(return_value=False)
            page.locator = MagicMock(return_value=avatar)
            page.get_by_text = MagicMock(return_value=refusal)
            context = AsyncMock()
            context.new_page.return_value = page
            cookies = [cookie('.youtube.com')]
            context.cookies.return_value = cookies
            session = AsyncMock()
            session.__aenter__.return_value = context
            order = []
            async def navigate(url, **kwargs):
                order.append(url)
            page.goto.side_effect = navigate
            async def read_account(current_page):
                self.assertIs(current_page, page)
                order.append('account')
                if isinstance(account_result, Exception):
                    raise account_result
                return account_result
            with patch('scripts.login_youtube.async_playwright') as driver, \
                    patch('scripts.login_youtube.browser_session', return_value=session), \
                    patch('scripts.login_youtube.current_account_name', read_account), \
                    patch('scripts.login_youtube.save_youtube_cookies') as save:
                driver.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
                driver.return_value.__aexit__ = AsyncMock(return_value=False)
                result = await login({}, Path('unused.txt'))
            self.assertEqual(result['account_name'], account_result if isinstance(account_result, str) else None)
            self.assertEqual(order, ['https://www.youtube.com/', 'account', 'https://www.youtube.com/robots.txt'])
            save.assert_called_once_with(cookies, Path('unused.txt'))
            session.__aexit__.assert_awaited_once()

    async def test_timeout_waits_for_browser_cleanup_without_export(self):
        from scripts.login_youtube import login
        closed = []

        async def pending(*args):
            try:
                await asyncio.Event().wait()
            finally:
                closed.append(True)

        with patch('scripts.login_youtube._login', pending):
            with self.assertRaisesRegex(RuntimeError, '未确认 YouTube 登录'):
                await login({}, Path('unused.txt'), timeout_seconds=0.02)
        self.assertEqual(closed, [True])

    async def test_google_rejection_stops_without_export_or_security_changes(self):
        from scripts.login_youtube import login
        page = AsyncMock()
        refusal = MagicMock()
        refusal.first = refusal
        refusal.is_visible = AsyncMock(return_value=True)
        page.get_by_text = MagicMock(return_value=refusal)
        context = AsyncMock()
        context.new_page.return_value = page
        session = AsyncMock()
        session.__aenter__.return_value = context
        with patch('scripts.login_youtube.async_playwright') as driver:
            driver.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            driver.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch('scripts.login_youtube.browser_session', return_value=session):
                with patch('scripts.login_youtube.save_youtube_cookies') as save:
                    with self.assertRaisesRegex(RuntimeError, 'Google 拒绝'):
                        await asyncio.wait_for(login({'proxy': ''}, Path('unused.txt')), timeout=1)
                    context.cookies.assert_not_awaited()
                    save.assert_not_called()
                    session.__aexit__.assert_awaited_once()
