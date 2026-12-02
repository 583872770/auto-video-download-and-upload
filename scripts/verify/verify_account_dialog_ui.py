"""Verify account editing, fixed inbox, dialog flow and responsive presentation."""
from pathlib import Path
import threading

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from scripts.verify.support import QuietHandler
from tests.test_account_library import AccountLibraryTests
from webapp.account_routes import PREFIX
from webapp.browser import browser_options


def main():
    output = Path('.runtime/verify/account-dialog')
    output.mkdir(parents=True, exist_ok=True)
    fixture = AccountLibraryTests('test_encrypted_roundtrip_public_queries_and_blank_password')
    fixture.setUp()
    server = None
    try:
        identity = fixture.add('studio.demo@example.test', password='DemoPass!2026',
            extra='工作室 A · 用于字幕任务', note='日常下载主账号', instance_id=fixture.scope)
        fixture.cookie(identity=identity)
        fixture.add('backup.demo@example.test', password='DemoPass!2026', note='备用账号')
        server = make_server('127.0.0.1', 0, fixture.app, threaded=True, request_handler=QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        cookie_name = fixture.app.config['SESSION_COOKIE_NAME']
        cookie = fixture.client.get_cookie(cookie_name)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, **browser_options(pw.chromium))
            context = browser.new_context(viewport={'width': 1440, 'height': 1000}, reduced_motion='reduce')
            context.add_cookies([{'name': cookie_name, 'value': cookie.value, 'url': base}])
            page = context.new_page()
            errors, requests = [], []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('request', lambda request: requests.append(request))
            page.goto(base + '/accounts')
            row = page.get_by_role('row').filter(has_text='studio.demo@example.test')
            row.get_by_role('button', name='管理', exact=True).click()
            dialog = page.locator('.account-dialog')
            password = dialog.get_by_label('密码', exact=True)
            extra = dialog.get_by_label('附加信息', exact=True)
            reveal = dialog.get_by_role('button', name='查看附加信息', exact=True)
            save = dialog.get_by_role('button', name='保存修改', exact=True)
            expect(password).to_be_enabled()
            expect(password).to_have_value('')
            expect(password).to_have_attribute('type', 'password')
            expect(extra).to_have_count(0)
            assert not any(request.url.endswith('/secrets') for request in requests)
            assert dialog.locator('input[type=url]').count() == 0
            expect(dialog.get_by_role('link', name='fbvjdjcf.asia')).to_have_attribute('href', 'http://fbvjdjcf.asia/')
            dialog.screenshot(path=str(output / 'account-profile-desktop.png'))
            dialog.get_by_label('备注', exact=True).fill('已核对资料')
            with page.expect_request(lambda request: request.method == 'PATCH' and request.url.endswith('/' + identity)) as saved:
                save.click()
            assert {'password', 'extra'}.isdisjoint(saved.value.post_data_json)
            expect(reveal).to_be_enabled()
            assert not any(request.url.endswith('/secrets') for request in requests)
            reveal.click()
            expect(extra).to_have_value('工作室 A · 用于字幕任务')
            extra.fill('临时编辑')
            dialog.get_by_role('button', name='隐藏', exact=True).click()
            page.get_by_role('button', name='确认', exact=True).click()
            expect(extra).to_have_count(0)
            reveal.click()
            expect(extra).to_have_value('工作室 A · 用于字幕任务')
            extra.fill('工作室 A · 视频与字幕')
            save.click()
            expect(reveal).to_be_enabled()
            expect(extra).to_have_count(0)
            for field, value in [('password', 'DemoPass!2026'), ('extra', '工作室 A · 视频与字幕')]:
                assert fixture.client.post(PREFIX+'/'+identity+'/secrets', headers=fixture.headers,
                    json={'field': field}).json['value'] == value
            password.fill('ReplacementPass!2026')
            save.click()
            expect(password).to_have_value('')
            assert fixture.client.post(PREFIX+'/'+identity+'/secrets', headers=fixture.headers,
                json={'field': 'password'}).json['value'] == 'ReplacementPass!2026'
            assert [request.post_data_json for request in requests if request.url.endswith('/secrets')] == [
                {'field': 'extra'}, {'field': 'extra'},
            ]
            dialog.get_by_role('button', name='登录与凭据', exact=True).click()
            expect(dialog.get_by_text('当前 Cookie', exact=True)).to_be_visible()
            dialog.screenshot(path=str(output / 'account-cookies-desktop.png'))
            dialog.get_by_role('button', name='重新登录', exact=True).click()
            login = page.locator('.account-login-dialog')
            expect(login).to_be_visible()
            assert page.locator('dialog:modal').count() == 1, 'Login dialog stacked on the account dialog'
            login.screenshot(path=str(output / 'account-login-desktop.png'))
            login.get_by_role('button', name='返回账号').click()
            expect(dialog).to_be_visible()
            dialog.get_by_role('button', name='运行记录', exact=True).click()
            expect(dialog.get_by_role('heading', name='运行事件')).to_be_visible()
            dialog.get_by_role('button', name='账号资料', exact=True).click()
            page.set_viewport_size({'width': 390, 'height': 844})
            expect(password).to_have_value('')
            assert dialog.evaluate('(e) => e.scrollWidth <= e.clientWidth + 1')
            assert dialog.locator('.account-body').evaluate('(e) => e.scrollWidth <= e.clientWidth + 1')
            expect(dialog.get_by_role('button', name='保存修改')).to_be_in_viewport()
            page.screenshot(path=str(output / 'account-profile-mobile.png'))
            page.set_viewport_size({'width': 1440, 'height': 1000})
            dialog.get_by_role('button', name='完成', exact=True).click()
            page.get_by_role('button', name='导入账号', exact=True).click()
            importing = page.locator('.account-import-dialog')
            importing.locator('textarea').fill('new.demo@example.test----DemoPass!2026----工作室 B')
            importing.get_by_role('button', name='预览账号', exact=True).click()
            expect(importing.get_by_role('button', name='确认导入 1 个账号')).to_be_enabled()
            importing.screenshot(path=str(output / 'account-import-desktop.png'))
            importing.get_by_role('button', name='确认导入 1 个账号').click()
            expect(importing).to_have_count(0)
            page.get_by_role('button', name='新增账号', exact=True).click()
            expect(dialog.get_by_role('heading', name='新增账号', exact=True)).to_be_visible()
            dialog.get_by_label('邮箱账号', exact=True).fill('manual.demo@example.test')
            expect(password).to_have_attribute('required', '')
            password.fill('CreatedPass!2026')
            extra.fill('手工新增的附加信息')
            dialog.get_by_role('button', name='创建账号', exact=True).click()
            expect(dialog.get_by_role('heading', name='账号详情', exact=True)).to_be_visible()
            expect(password).to_have_value('')
            expect(extra).to_have_count(0)
            reveal.click()
            expect(extra).to_have_value('手工新增的附加信息')
            assert fixture.client.get(PREFIX).json['total'] == 4
            assert not errors, errors
            browser.close()
        print('Verified account edit/save, on-demand extra information, password replacement, login, import and mobile layout.')
        print(output.resolve())
    finally:
        if server:
            server.shutdown()
        fixture.doCleanups()


if __name__ == '__main__':
    main()
