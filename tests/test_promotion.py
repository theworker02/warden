"""Offline publishing tests. All platform calls use an in-memory transport."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit

from warden.control_plane import WardenControlPlane
from warden.promotion import CHANNELS, Promotion, setup, web_link
from warden.publishers import DeliveryError, Direct, GOOGLE, Unknown
from warden.server import create_server


CLIP = b'\x00\x00\x00\x18ftypmp42sample'


class Platform:
    def __init__(self):
        self.calls = []
        self.identity = '17'
        self.visibility = 'private'
        self.refuse = False

    def __call__(self, method, url, token='', payload=None, mime='', headers=None):
        self.calls.append((method, url, payload))
        if url.endswith('/token'):
            return {'access_token': 'test-session', 'expires_in': 3600}, ''
        if '/users/me?' in url:
            return {'data': {'id': self.identity, 'username': 'sample', 'protected': False}}, ''
        if url.endswith('/initialize') or url.endswith('/finalize'):
            return {'data': {'id': '321'}}, ''
        if url.endswith('/321/append'):
            return {}, ''
        if url.endswith('/tweets'):
            if self.refuse:
                raise Unknown('connection lost')
            return {'data': {'id': '123'}}, ''
        if '/channels?' in url:
            return {'items': [{'id': self.identity,'snippet': {'title': 'Sample channel'}}]}, ''
        if '/upload/youtube/v3/' in url and method == 'POST':
            return {}, GOOGLE + '/upload/youtube/v3/videos?upload_id=local'
        if method == 'PUT':
            if payload.read() != CLIP:
                raise AssertionError('unexpected media')
            return {'id': 'clip_id'}, ''
        if '/videos?' in url:
            return {'items': [{'id': 'clip_id','snippet': {'channelId': self.identity},
                               'status': {'uploadStatus': 'processed', 'privacyStatus': self.visibility}}]}, ''
        raise AssertionError('unexpected provider call')


class PromotionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'schema_version': 1, 'control_plane': {'state_dir': 'state'},
            'targets': [{'id': 'sample', 'repo_slug': 'example/sample'},
                        {'id': 'other', 'repo_slug': 'example/other'}]}), encoding='utf8')
        self.cp = WardenControlPlane.from_config_path(self.config)
        self.platform = Platform()
        self.direct = Direct('sample', 47111, self.platform)
        self.direct.x_id = 'public-client'
        self.direct.google_file = ''
        for site in ('x','youtube'):
            self.direct.sessions[site] = ('test-session', time.time() + 600)
        self.service = Promotion(self.cp, self.direct)
        self.key = self.service.create('sample', 'Launch', 'v1', channels=['x', 'youtube'])

    def post(self, site='x', service=None):
        return next(p for p in (service or self.service).snapshot(self.key)['posts'] if p['channel'] == site)

    def change(self, action, site='x', **kw):
        meta = dict(id=self.key, site=site, rev=self.post(site)['rev'])
        return self.service.change(action, meta | kw)

    def approve(self, site='x', video=False):
        ref = self.service.attach(self.key, 'demo.mp4', CLIP) if video else ''
        return self.change('approve', site, assets=[ref] if ref else [], media=ref, synthetic=True,
                           values=['Example'] if site == 'x' else ['Example','Description'])

    def submit(self, site='x', due=0):
        proof = self.change('prepare', site)
        return self.change('submit', site, proof=proof['proof'], account=proof['account'], confirm=True, due=due)

    def test_english_and_chinese_fanout_is_local(self):
        self.assertEqual(len(CHANNELS), 22)
        seed = dict(en={'title':'Title','body':'English'},zh={'title':'标题','body':'中文'})
        self.service.change('expand', {'id': self.key, 'channels': ['linkedin','juejin'], 'copy':seed})
        self.assertEqual(self.post('juejin')['fields'][1][1], '中文')
        self.assertEqual(self.post('linkedin')['fields'][0][1], 'English')
        with self.assertRaises(ValueError):
            self.service.change('expand', {'id': self.key, 'channels': ['x','reddit'], 'copy':seed})
        self.assertEqual(len(self.service.snapshot()['posts']), 4)
        self.assertEqual(self.platform.calls, [])

    def test_author_only_channels_never_get_bulk_copy(self):
        seed=dict(en={'title':'Bulk','body':'Text'},zh={'title':'推广','body':'通稿'})
        sites=['hn','v2ex','linuxdo']
        self.service.change('expand',dict(id=self.key,channels=sites,copy=seed))
        for site in sites:
            self.assertFalse(any(v for _,v in self.post(site)['fields']))
            with self.assertRaises(ValueError):
                self.change('approve',site,values=['Draft']*len(self.post(site)['fields']),assets=[])
        self.assertEqual(self.platform.calls,[])

    def test_follow_up_is_not_a_send_and_preserves_review(self):
        self.approve()
        when=int(time.time())+50000
        version=self.post()['rev']
        self.change('remind',when=when)
        with self.assertRaises(ValueError):
            self.change('remind',when=0,previous=0)
        self.assertEqual(self.service.snapshot()['reminders'],{'x':when})
        self.assertEqual(version,self.post()['rev'])
        self.change('remind',when=0,previous=when)
        self.assertEqual(self.service.snapshot()['reminders'],{})
        self.assertEqual(self.platform.calls,[])

    def test_revision_and_reapproval(self):
        self.approve()
        stale = self.post()['rev']
        self.change('save', values=['Edited'], assets=[])
        self.assertFalse(self.post()['confirmed'])
        for rev in (None, stale, True):
            with self.assertRaises(ValueError):
                self.change('approve', rev=rev, values=['Wrong'], assets=[])
        with self.assertRaises(ValueError):
            self.change('handoff')

    def test_receipts_and_deduplication(self):
        self.approve()
        self.assertEqual(urlsplit(self.change('handoff')['url']).hostname,'twitter.com')
        self.assertEqual(self.post()['stage'], 'handoff')
        with self.assertRaises(ValueError):
            self.change('handoff')
        with self.assertRaises(ValueError):
            self.change('record', outcome='posted', receipt='https://x.com/home')
        link = 'https://x.com/example/status/123'
        self.change('record', outcome='posted', receipt=link)
        with self.assertRaises(ValueError):
            self.change('save', values=['Edited'], assets=[])
        self.key = self.service.create('sample', 'Other')
        with self.assertRaises(ValueError):
            self.change('record', outcome='posted', receipt='https://twitter.com/i/status/123?s=1')
        self.assertEqual(self.platform.calls, [])

    def test_youtube_receipts_deduplicate_across_campaigns_and_url_forms(self):
        self.change('record', 'youtube', outcome='posted',
                    receipt='https://www.youtube.com/watch?v=Example0001')
        self.key = self.service.create('sample', 'Second launch', channels=['youtube'])
        for link in ('https://youtu.be/Example0001', 'https://www.youtube.com/shorts/Example0001'):
            with self.subTest(link=link):
                with self.assertRaises(ValueError):
                    self.change('record', 'youtube', outcome='posted', receipt=link)
                self.assertEqual(self.post('youtube')['stage'], 'draft')
                self.assertEqual(self.post('youtube')['receipt'], '')

        self.change('save', 'youtube', values=['New title', 'New description'], assets=[])
        self.assertEqual(self.post('youtube')['fields'][0][1], 'New title')
        other = 'https://youtu.be/Example0002'
        self.change('record', 'youtube', outcome='posted', receipt=other)
        self.assertEqual(self.post('youtube')['stage'], 'posted')
        self.assertEqual(self.post('youtube')['receipt'], other)
        self.assertEqual(self.platform.calls, [])

    def test_link_verification(self):
        for link in ('https://x.com.example.org/test/status/123', 'http://x.com/i/status/123',
                     'https://someone@x.com/i/status/123','https://x.com/'):
            with self.assertRaises(ValueError):
                web_link(link,'x')

    def test_read_only_composer_and_import_escape(self):
        kit = self.root / 'kit'
        kit.mkdir()
        fields = {'X': {'url':'https://example.org/', 'fields':[['Post','Hello']], 'assets':[['text','../config.json']]}}
        def save():
            (kit/'index.html').write_text('const posts='+json.dumps(fields)+'; throw 1', encoding='utf8')
        save()
        with self.assertRaises(ValueError):
            self.service.import_kit(self.key, kit)
        fields['X']['assets'] = []
        save()
        self.service.import_kit(self.key, kit)
        self.assertEqual(self.post()['fields'][0][1], 'Hello')
        with self.assertRaises(ValueError):
            self.service.import_kit(self.key, kit)
        self.assertEqual(self.platform.calls, [])

    def test_media_bound_to_its_campaign_and_checked_on_send(self):
        self.approve(video=True)
        media = self.post()['media']
        other = self.service.create('other', 'Other')
        with self.assertRaises(ValueError):
            self.service.change('approve', dict(id=other,site='x',rev=1,assets=[media],values=['Hello']))
        with self.assertRaises(ValueError):
            self.service.attach(other, 'demo.mp4', b'bad')
        self.submit()
        (self.service.media / media).write_bytes(CLIP[:-1]+b'X')
        self.service.dispatch(self.key,'x')
        self.assertEqual(self.post()['stage'], 'failed')
        self.assertFalse(any(method=='POST' for method,_,_ in self.platform.calls))

    def test_stats_bound_to_repo(self):
        history=self.root/'stats.json'
        entry=dict(repo='example/other',at='2025-01-01T00:00:00Z',stars=1,downloads=2,forks=0,
                   views={'unique':5},clones={'unique':4},issues=[{'author':'internal'}],pulls=[{'author':'external'}])
        history.write_text(json.dumps([entry]),encoding='utf8')
        with self.assertRaises(ValueError):
            self.service.sync_metrics(self.key,history)
        entry['repo']='example/sample'
        history.write_text(json.dumps([entry]),encoding='utf8')
        self.service.sync_metrics(self.key,history)
        metrics=self.service.snapshot()['campaigns'][0]['metrics']
        self.assertEqual([metrics[k] for k in ('issues','pulls','views')],[0,1,5])

    def test_proof_is_bound_to_confirmed_revision_and_target(self):
        self.approve()
        proof=self.change('prepare')
        self.approve()
        with self.assertRaises(ValueError):
            self.change('submit',proof=proof['proof'],confirm=True,account=proof['account'])
        with self.assertRaises(ValueError):
            self.submit(due=time.time()+1200)
        self.key=self.service.create('other','Launch')
        self.approve()
        with self.assertRaises(ValueError):
            self.change('prepare')
        self.assertFalse(self.service.snapshot(self.key)['direct'])

    def test_double_claim_and_x_video(self):
        self.approve(video=True)
        self.submit()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.service.dispatch(self.key,'x'),range(2)))
        self.assertEqual(self.post()['stage'],'posted')
        writes=[payload for _,url,payload in self.platform.calls if url.endswith('/tweets')]
        self.assertEqual(writes,[{'text':'Example','made_with_ai':True,'media':{'media_ids':['321']}}])
        self.assertNotIn('test-session',json.dumps(self.service.snapshot()))

    def test_different_account_stops_before_write(self):
        self.approve()
        self.submit()
        self.platform.identity='20'
        self.service.dispatch(self.key,'x')
        self.assertEqual(self.post()['stage'],'failed')
        self.assertFalse(any(method=='POST' for method,_,_ in self.platform.calls))

    def test_youtube_publication_requires_readback(self):
        self.approve('youtube',True)
        self.submit('youtube')
        self.service.dispatch(self.key,'youtube')
        self.assertEqual(self.post('youtube')['stage'],'review')
        self.platform.visibility='public'
        self.change('recheck','youtube')
        self.assertEqual(self.post('youtube')['stage'],'posted')
        self.assertEqual(sum(method=='PUT' for method,_,_ in self.platform.calls),1)

    def test_no_replay_after_interrupt(self):
        self.approve()
        self.submit()
        self.platform.refuse=True
        self.service.dispatch(self.key,'x')
        self.service.dispatch(self.key,'x')
        self.assertEqual(self.post()['stage'],'uncertain')
        self.assertEqual(sum(url.endswith('/tweets') for _,url,_ in self.platform.calls),1)
        with self.assertRaises(ValueError):
            self.change('unlock',confirmed_absent=False,note='unknown')
        self.change('unlock',confirmed_absent=True,note='Checked in dashboard')
        self.assertEqual(self.post()['stage'],'draft')

    def test_cancel_and_restart(self):
        self.approve()
        self.submit(due=time.time()+100)
        self.change('cancel')
        self.assertEqual(self.post()['stage'],'ready')
        self.submit()
        other=Promotion(self.cp,self.direct)
        other.dispatch(self.key,'x')
        stale = self.post(service=other)
        self.assertEqual(stale['stage'],'uncertain')
        with self.assertRaises(ValueError):
            other.change('unlock',dict(id=self.key,site='x',rev=stale['rev'],confirmed_absent=True,note='checked'))
        self.assertFalse(any(method=='POST' for method,_,_ in self.platform.calls))

    def test_oauth_state_and_process_scope(self):
        params=parse_qs(urlsplit(self.direct.authorize('x')).query)
        self.assertEqual(params['code_challenge_method'],['S256'])
        with self.assertRaises(DeliveryError):
            self.direct.finish('x',{'state':['different'],'code':['invalid']})
        self.direct.finish('x',{'state':params['state'],'code':['mock']})
        with self.assertRaises(DeliveryError):
            self.direct.finish('x',{'state':params['state'],'code':['mock']})
        self.assertEqual(Direct().availability('sample'),{})

    def test_http_opt_in_origin_instance_operator_and_video_range(self):
        server=create_server(self.cp,port=0)
        self.addCleanup(server.server_close)
        task=threading.Thread(target=server.serve_forever,daemon=True)
        task.start()
        self.addCleanup(server.shutdown)
        port=server.server_port
        headers={'Origin':f'http://127.0.0.1:{port}','Content-Type':'application/json',
                 'X-Warden-Instance':server.instance}
        def request(url,method='POST',custom=None,body=b'{}'):
            conn=HTTPConnection('127.0.0.1',port,timeout=6)
            try:
                conn.request(method,url,body if method=='POST' else None,custom if custom is not None else headers)
                r=conn.getresponse()
                return r.status,r.read()
            finally:
                conn.close()
        self.assertEqual(request('/api/promo/load')[0],404)
        setup(server)
        self.assertEqual(request('/api/promo/load')[0],200)
        self.assertEqual(request('/api/promo/load',custom=headers | {'Origin':'https://example.org'})[0],403)
        self.assertEqual(request('/api/promo/load',custom=headers | {'X-Warden-Instance':'old'})[0],409)
        self.assertEqual(request('/api/promo/prepare')[0],403)
        status,payload=request('/api/promo/asset?id='+self.key+'&name=test.mp4',
            custom=headers | {'Content-Type':'application/octet-stream'},body=CLIP)
        self.assertEqual(status,200)
        url='/api/promo/file/'+self.key+'/'+json.loads(payload)['key']
        self.assertEqual(request(url,'GET',{'Range':'bytes=4-7'}),(206,b'ftyp'))
        self.assertEqual(request(url,'GET',{'Range':'bytes=100-101'})[0],416)
