"""Account secrets, import fences, ownership and global state without probes."""
import base64
import hashlib
import io
import json
import os
import re
import time
import unittest
from unittest.mock import patch

from sqlalchemy import event, select

from tests import test_web
from webapp.account_import import parse_import
from webapp.account_routes import PREFIX
from webapp.database import (youtube_accounts as accounts, youtube_account_audit as audit,
    cookie_profiles, youtube_profile_auth)

KEY = base64.urlsafe_b64encode(b'k' * 32).decode()
COOKIE = b'# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\taccount-library-fixture\n'


class AccountLibraryTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY':KEY})
        self.env.start(); self.addCleanup(self.env.stop)
        test_web.WebTests.setUp(self)
        response = self.client.post('/api/auth/setup', headers=self.headers, json={
            'bootstrap_key': self.app.extensions['console_auth'].bootstrap_key,
            'username':'admin', 'password':'account-library-test-password'})
        self.assertEqual(response.status_code,201,response.json)
        self.headers = {'X-CSRF-Token':re.search(r'name="csrf-token" content="([^"]+)"',self.client.get('/').text)[1]}
        self.scope = self.client.get(PREFIX).json['instances'][0]['id']

    def add(self, email='sample@example.com', **extra):
        response = self.client.post(PREFIX,headers=self.headers,json={
            'email':email,'password':' a&!#Secret 123 ','extra':'opaque-test-data',**extra})
        self.assertEqual(response.status_code,201,response.json)
        return response.json['id']

    def detail(self, identity):
        return self.client.get(PREFIX+'/'+identity).json['item']

    def cookie(self, value=COOKIE, identity=None):
        if identity is None:
            items = self.client.get(PREFIX).json['items']
            identity = next((r['id'] for r in items if not r['cookie_count']), None)
            if identity is None:
                identity = self.add(f'cookie{len(items)}@example.com')
        item = self.detail(identity)
        if not item['instance_id']:
            result = self.client.patch(PREFIX+'/'+identity, headers=self.headers,
                json={'version': item['version'], 'instance_id': self.scope})
            self.assertEqual(result.status_code, 200, result.json)
            item = self.detail(identity)
        response = self.client.post(PREFIX+'/'+identity+'/upload', headers=self.headers,
            data={'cookie': (io.BytesIO(value), 'fixture.txt'), 'version': str(item['version']), 'confirmed': 'true'})
        self.assertEqual(response.status_code, 201, response.json)
        return response.json['profile_id']

    def link(self, identity, profiles, **extra):
        return self.client.put(PREFIX+'/'+identity+'/cookies',headers=self.headers,json={
            'version':self.detail(identity)['version'],'instance_id':self.scope,
            'confirmed':True,'profile_ids':profiles,**extra})

    def test_encrypted_roundtrip_public_queries_and_blank_password(self):
        identity = self.add(' Sample@Example.COM ')
        detail = self.detail(identity)
        self.assertEqual(detail['email'],'Sample@Example.COM')
        self.assertNotIn('password',detail)
        self.assertNotIn('opaque-test-data',json.dumps(detail))
        with self.store.connect() as db:
            raw = dict(db.execute(select(accounts)).mappings().one())
        self.assertNotIn('Secret',raw['secrets_ciphertext'])
        result = self.client.post(PREFIX+'/'+identity+'/secrets',headers=self.headers,json={'field':'password'})
        self.assertEqual(result.json['value'],' a&!#Secret 123 ')
        self.assertEqual(result.headers['Cache-Control'],'no-store')
        result = self.client.patch(PREFIX+'/'+identity,headers=self.headers,json={'version':1,'password':'','note':'updated'})
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(self.client.post(PREFIX+'/'+identity+'/secrets',headers=self.headers,json={'field':'password'}).json['value'],' a&!#Secret 123 ')
        duplicate = self.client.post(PREFIX,headers=self.headers,json={'email':'sample@example.com','password':'other'})
        self.assertEqual(duplicate.status_code,409)
        with self.store.connect() as db:
            rows = list(db.execute(select(audit)).mappings())
        self.assertEqual(len(rows),4)
        self.assertNotIn('Secret',json.dumps([dict(r) for r in rows]))

    def test_missing_wrong_and_tampered_keys_never_fall_back_to_plaintext(self):
        identity = self.add()
        with patch.dict(os.environ,{'VIDEO_ACCOUNT_ENCRYPTION_KEY':''}):
            self.assertEqual(self.client.post(PREFIX,headers=self.headers,json={'email':'new@example.com','password':'abc'}).status_code,400)
            self.assertEqual(self.client.get(PREFIX).status_code,200)
        with patch.dict(os.environ,{'VIDEO_ACCOUNT_ENCRYPTION_KEY':base64.urlsafe_b64encode(b'x'*32).decode()}):
            self.assertFalse(self.client.get(PREFIX+'/capabilities').json['encryption_ready'])
            self.assertEqual(self.client.post(PREFIX+'/'+identity+'/secrets',headers=self.headers,json={'field':'password'}).status_code,400)
        with self.store.connect() as db:
            db.execute(accounts.update().where(accounts.c.id==identity).values(secrets_ciphertext='broken'))
        self.assertEqual(self.client.post(PREFIX+'/'+identity+'/secrets',headers=self.headers,json={'field':'password'}).status_code,400)

    def test_version_conflict_and_explicit_clearing(self):
        identity = self.add()
        result = self.client.patch(PREFIX+'/'+identity,headers=self.headers,json={'version':1,'extra':''})
        self.assertEqual(result.status_code,200)
        result = self.client.patch(PREFIX+'/'+identity,headers=self.headers,json={'version':1,'note':'stale'})
        self.assertEqual(result.status_code,409)
        self.assertEqual(self.detail(identity)['note'],'')
        self.assertEqual(self.client.post(PREFIX+'/'+identity+'/secrets',headers=self.headers,json={'field':'extra'}).json['value'],'')

    def test_email_code_address_cannot_be_configured_or_read_per_account(self):
        identity = self.add()
        response = self.client.patch(PREFIX+'/'+identity, headers=self.headers,
            json={'version': 1, 'code_url': 'https://example.com/'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('固定', response.json['error'])
        self.assertEqual(self.detail(identity)['version'], 1)
        self.assertEqual(self.client.post(PREFIX+'/'+identity+'/secrets', headers=self.headers,
            json={'field': 'code_url'}).status_code, 400)

    def preview(self, text, **extra):
        response = self.client.post(PREFIX+'/import/preview',headers=self.headers,json={'text':text,**extra})
        self.assertEqual(response.status_code,200,response.json)
        return response.json

    def test_import_preserves_special_characters_and_preview_masks_secrets(self):
        raw = '\ufeffone@example.com---- &!# pass ----opaque\r\n\r\ntwo@example.com----second'
        preview = self.preview(raw)
        self.assertEqual(preview['errors'],0)
        self.assertNotIn('opaque',json.dumps(preview))
        self.assertNotIn('pass',json.dumps(preview).replace('password',''))
        self.assertEqual(self.client.get(PREFIX).json['total'],0)
        result = self.client.post(PREFIX+'/import',headers=self.headers,json={'token':preview['token'],'text':raw})
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(result.json['created'],2)
        item = next(i for i in self.client.get(PREFIX).json['items'] if i['email']=='one@example.com')
        self.assertEqual(self.client.post(PREFIX+'/'+item['id']+'/secrets',headers=self.headers,json={'field':'password'}).json['value'],' &!# pass ')

    def test_bad_import_reports_line_without_secret_and_does_not_partially_commit(self):
        raw = 'one@example.com----secret\nONE@example.com----secret2\nother@example.com----secret----extra----javascript:alert(1)\nx@example.com----secret----one----http://example.com/----unexpected'
        preview = self.preview(raw)
        self.assertEqual(preview['errors'],3)
        self.assertNotIn('secret',json.dumps(preview))
        result = self.client.post(PREFIX+'/import',headers=self.headers,json={'token':preview['token'],'text':raw})
        self.assertEqual(result.status_code,400)
        self.assertEqual(self.client.get(PREFIX).json['total'],0)
        with self.assertRaises(ValueError): parse_import('x'*(1024*1024+1))

    def test_import_fences_changed_input_and_concurrent_updates(self):
        identity = self.add(instance_id=self.scope)
        raw = 'sample@example.com----changed\nnew@example.com----second'
        preview = self.preview(raw,mode='update')
        changed = self.client.post(PREFIX+'/import',headers=self.headers,json={'token':preview['token'],'text':raw+'x'})
        self.assertEqual(changed.status_code,409)
        self.client.patch(PREFIX+'/'+identity,headers=self.headers,json={'version':1,'note':'other editor'})
        conflict = self.client.post(PREFIX+'/import',headers=self.headers,json={'token':preview['token'],'text':raw})
        self.assertEqual(conflict.status_code,409)
        self.assertEqual(self.client.get(PREFIX).json['total'],1)
        preview = self.preview(raw,mode='update')
        result = self.client.post(PREFIX+'/import',headers=self.headers,json={'token':preview['token'],'text':raw})
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(self.detail(identity)['instance_id'],self.scope)
        self.assertEqual(self.detail(identity)['note'],'other editor')
        self.assertEqual(self.client.post(PREFIX+'/'+identity+'/secrets',headers=self.headers,json={'field':'extra'}).json['value'],'opaque-test-data')

    def test_manual_link_is_retired_and_account_cookie_is_exclusive(self):
        first, second = self.add(), self.add('other@example.com')
        profile = self.cookie(identity=first)
        self.assertEqual(self.link(first,[profile]).status_code,400)
        self.assertEqual(self.link(second,[profile]).status_code,400)
        self.assertEqual(self.detail(first)['cookie_count'],1)
        self.assertEqual(self.detail(second)['cookie_count'],0)

    def test_upload_does_not_select_or_join_pool_and_preserves_config(self):
        identity=self.add(instance_id=self.scope)
        before=self.config.read_bytes()
        result=self.client.post(PREFIX+'/'+identity+'/upload',headers=self.headers,data={
            'version':'1','confirmed':'true','cookie':(io.BytesIO(COOKIE),'sample.txt')})
        self.assertEqual(result.status_code,201,result.json)
        self.assertEqual(self.config.read_bytes(),before)
        self.assertEqual(self.detail(identity)['cookie_count'],1)
        self.assertFalse(self.detail(identity)['cookies'][0]['pooled'])

    def test_login_state_records_automatic_checks_and_invalidates_on_cookie_or_exit_change(self):
        identity=self.add(instance_id=self.scope); profile=self.cookie()
        from webapp.youtube_auth import YouTubeAuth
        # 检测和账号列表需要使用相同的实例默认代理设置，否则出口指纹不一致。
        config,base=self.app.extensions['settings_func']()
        with patch('webapp.youtube_auth.probe',return_value=('valid','Fixture login')):
            YouTubeAuth(self.store).check({**config,'youtube_cookie':str(self.root/'Cookies/profiles'/f'{profile}.txt')},base)
        self.assertEqual(self.detail(identity)['auth_state'],'valid')
        with self.store.connect() as db:
            row=db.execute(select(youtube_profile_auth)).mappings().one()
            value=json.loads(row['auth']);value['expires_at']=time.time()-1
            db.execute(youtube_profile_auth.update().values(auth=json.dumps(value)))
        self.assertEqual(self.detail(identity)['auth_state'],'valid')
        with self.store.connect() as db:
            value['cookie_expires_at']=time.time()-1
            db.execute(youtube_profile_auth.update().values(auth=json.dumps(value)))
        self.assertEqual(self.detail(identity)['auth_state'],'expired')
        with self.store.connect() as db:
            db.execute(cookie_profiles.update().values(content=COOKIE.replace(b'fixture',b'new-cookie').decode()))
        self.assertEqual(self.detail(identity)['auth_state'],'unchecked')

    def test_queries_batch_400_accounts_without_files_or_probes_and_paginate(self):
        raw='\n'.join(f'user{i}@example.com----dummy-{i}' for i in range(400))
        preview=self.preview(raw)
        result=self.client.post(PREFIX+'/import',headers=self.headers,json={'token':preview['token'],'text':raw})
        self.assertEqual(result.status_code,200,result.json)
        calls=[]
        def observe(*args): calls.append(args[2])
        event.listen(self.store.db.engine,'before_cursor_execute',observe)
        try:
            with (patch('webapp.cookie_profiles.CookieProfiles.require',side_effect=AssertionError('file read')),
                    patch('webapp.youtube_auth.probe',side_effect=AssertionError('network'))):
                response=self.client.get(PREFIX+'?page=2&size=50')
        finally: event.remove(self.store.db.engine,'before_cursor_execute',observe)
        self.assertEqual(response.status_code,200,response.json)
        self.assertEqual(response.json['total'],400)
        self.assertEqual(len(response.json['items']),50)
        self.assertLess(len(calls),15)
        self.assertEqual(self.client.get(PREFIX+'?q=user100').json['total'],1)

    def test_delete_erases_ciphertext_and_cookie_but_preserves_audit(self):
        identity=self.add();profile=self.cookie()
        result=self.client.delete(PREFIX+'/'+identity,headers=self.headers,json={'version':self.detail(identity)['version']})
        self.assertEqual(result.status_code,200,result.json)
        with self.store.connect() as db:
            self.assertFalse(db.execute(select(accounts)).first())
            row = db.execute(select(cookie_profiles)).mappings().one()
            self.assertEqual((row['deleted'],row['content']), (1,''))
            self.assertIn('delete',list(db.execute(select(audit.c.action)).scalars()))

    def test_cookie_pagination_and_search_exclude_unassociated_credentials(self):
        identity = self.add(instance_id=self.scope)
        self.cookie(identity=identity)
        with self.store.connect() as db:
            db.execute(cookie_profiles.insert(), [dict(scope=self.scope, id=f'{i:032x}',
                name=f'profile-{i}', content=COOKIE.decode(), created_at=str(i), deleted=0) for i in range(120)])
        result = self.client.get(PREFIX+'/cookies?page=1&size=50').json
        self.assertEqual(result['total'],1)
        self.assertEqual(len(result['items']),1)
        self.assertEqual(self.client.get(PREFIX+'/cookies?linked=1').json['total'],1)
        self.assertEqual(self.client.get(PREFIX+'/cookies?linked=0').json['total'],0)
        self.assertEqual(self.client.get(PREFIX+'/cookies?q=sample@example.com').json['total'],1)
        self.assertEqual(self.client.get(PREFIX+'/cookies?q=%25').json['total'],0)
        self.assertEqual(self.client.get(PREFIX+'/cookies?auth=unchecked&size=100').json['total'],1)
        self.assertEqual(self.client.get(PREFIX+'?auth=unchecked').json['total'],1)

    def test_late_login_result_cannot_validate_replaced_cookie(self):
        profile = self.cookie()
        from webapp.account_auth import publish_profile_auth
        from Utils.config import load_config
        config,base = load_config(self.config)
        config = {**config, '_cookie_pool_selected':profile}
        result = dict(state='valid', checked_at=time.time(), cookie_expires_at=None)
        with self.store.connect() as db:
            db.execute(cookie_profiles.update().where(cookie_profiles.c.id==profile).values(content=COOKIE.replace(b'fixture',b'replaced').decode()))
        publish_profile_auth(self.store,config,base,result,'',hashlib.sha256(COOKIE).hexdigest())
        with self.store.connect() as db:
            self.assertFalse(db.execute(select(youtube_profile_auth)).first())

    def test_pool_member_blocks_account_deletion(self):
        identity = self.add(); profile = self.cookie()
        from webapp.account_library import AccountLibrary
        from Utils.config import load_config
        config,base = load_config(self.config)
        library = AccountLibrary(self.store,base,{**config,'youtube_cookie_pool':[profile]})
        from werkzeug.exceptions import Conflict
        with self.assertRaises(Conflict): library.delete(identity,self.detail(identity)['version'],'admin')
        self.assertEqual(self.detail(identity)['cookie_count'],1)

    def test_overview_has_one_row_per_account_and_no_orphan_rows(self):
        identity = self.add('grouped@example.com')
        empty = self.add('empty@example.com')
        first = self.cookie(identity=identity)
        second = self.cookie(COOKIE.replace(b'account-library-fixture', b'second-fixture'), identity=identity)
        self.assertEqual(first,second)
        with self.store.connect() as db:
            db.execute(cookie_profiles.insert().values(scope=self.scope,id='f'*32,name='orphan',
                content=COOKIE.decode(),created_at='2026-11-01',deleted=0))
        with patch('webapp.youtube_auth.probe') as probe:
            data = self.client.get(PREFIX+'/overview').json
        self.assertFalse(probe.called)
        self.assertEqual(data['total'],2)
        group = next(r for r in data['items'] if r['id'] == identity)
        self.assertEqual([p['id'] for p in group['cookies']], [first])
        self.assertEqual(next(r for r in data['items'] if r['id'] == empty)['cookie_count'],0)
        self.assertTrue(all(r['kind']=='account' for r in data['items']))
        pages = [self.client.get(PREFIX+'/overview?size=1&page='+str(i)).json for i in (1,2)]
        self.assertEqual(len({r['items'][0]['id'] for r in pages}),2)
        encoded=json.dumps(data)
        for private in ('secrets_ciphertext','opaque-test-data','Secret 123','account-library-fixture'):
            self.assertNotIn(private,encoded)

    def test_overview_search_and_missing_login_filters(self):
        identity = self.add('search@example.com')
        empty = self.add('empty@example.com')
        first = self.cookie(identity=identity)
        with self.store.connect() as db:
            db.execute(cookie_profiles.update().where(cookie_profiles.c.id==first).values(name='needle_100%'))
        found=self.client.get(PREFIX+'/overview?q=needle_100%25').json
        self.assertEqual(found['total'],1)
        self.assertEqual(found['items'][0]['cookie_count'],1)
        self.assertEqual(self.client.get(PREFIX+'/overview?linked=orphan').json['total'],0)
        self.assertEqual(self.client.get(PREFIX+'/overview?linked=missing').json['items'][0]['id'],empty)
        self.assertEqual(self.client.get(PREFIX+'/overview?instance=unbound').json['total'],1)
        self.assertEqual(self.client.get(PREFIX+'/overview?instance=not-an-instance').json['total'],0)
        self.assertEqual(self.client.get(PREFIX+'/overview?auth=unlinked').json['items'][0]['id'],empty)
        self.assertEqual(self.client.get(PREFIX+'/overview?size=bad').status_code,400)

    def test_viewer_operator_csrf_and_node_rpc_cannot_read_or_modify_secrets(self):
        identity=self.add()
        for role in ('viewer','operator'):
            self.client.post('/api/auth/users',headers=self.headers,json={'username':role,'role':role,'password':'test-account-password'})
            client=self.app.test_client()
            token=re.search(r'name="csrf-token" content="([^"]+)"',client.get('/login').text)[1]
            response=client.post('/api/auth/login',headers={'X-CSRF-Token':token},json={'username':role,'password':'test-account-password'})
            self.assertEqual(response.status_code,200,response.json)
            token=re.search(r'name="csrf-token" content="([^"]+)"',client.get('/').text)[1]
            self.assertEqual(client.get(PREFIX).status_code,200)
            self.assertEqual(client.get(PREFIX+'/overview').status_code,200)
            self.assertEqual(client.post(PREFIX+'/'+identity+'/secrets',headers={'X-CSRF-Token':token},json={'field':'password'}).status_code,403)
        self.assertEqual(self.client.post(PREFIX+'/'+identity+'/secrets',json={'field':'password'}).status_code,403)


if __name__ == '__main__': unittest.main()
