"""Made-up photos, real files. Run: python3 -m unittest discover tests"""
import json
import os
import random
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

T = tempfile.mkdtemp()
for d in ('drop', 'arc', 'data'):
    os.mkdir(os.path.join(T, d))
os.environ.update(NZ_DROP=T + '/drop', NZ_ARCHIVE=T + '/arc',
                  NZ_DB=T + '/data/i.db', NZ_READONLY='0')
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))
import ingestd as m                                          # noqa: E402
import mediacheck as mc                                      # noqa: E402
from store import Store                                      # noqa: E402

W, H = 1600, 2600


def tiff(tags, exif=(), tail=b''):
    """A little-endian TIFF. A tag is (number, type, value); a bytes value
    longer than four goes behind the tables."""
    ex = 8 + 2 + 12 * (len(tags) + bool(exif)) + 4
    end = ex + (2 + 12 * len(exif) + 4 if exif else 0)
    extra = b''
    out = b'II*\0' + struct.pack('<I', 8)
    for block in (list(tags) + ([(0x8769, 4, ex)] if exif else []), exif):
        if not block:
            continue
        out += struct.pack('<H', len(block))
        for tag, kind, v in sorted(block):
            if isinstance(v, bytes):
                n, at = len(v), end + len(extra)
                extra += v + b'\0' * (len(v) % 2)
                v = at
            else:
                n = 1
            out += struct.pack('<HHI', tag, kind, n) + (
                struct.pack('<HH', v, 0) if kind == 3 else struct.pack('<I', v))
        out += struct.pack('<I', 0)
    return out + extra + tail


def jpg(path, dt, body=b'x', model=''):
    t = tiff([(272, 2, model.encode() + b'\0')] if model else [],
             [(36867, 2, dt.encode() + b'\0')] if dt else [(0x9000, 4, 0)])
    a = b'Exif\0\0' + t
    put(path, b'\xff\xd8\xff\xe1' + struct.pack('>H', len(a) + 2) + a
        + b'\xff\xda\0\x02' + body * 500 + b'\xff\xd9')


def put(path, data):
    path = os.path.join(T, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


def arw(dt='2024:05:01 10:00:00', model='ILCE-7RM5', bad=False, img=7):
    rnd = random.Random(img)
    pic = bytearray()
    for y in range(H):
        for x in range(0, W, 16):
            hi = 900 + int(300 * ((x / W) + (y / H))) + rnd.randrange(12)
            pic += struct.pack('<I', hi | (hi - 60) << 11) + b'\x55' * 12
    if bad:
        at = 65536 * 20 - 4096      # pieces count from the start of the file
        pic[at:at + 65536] = bytes(random.Random(1).randrange(256) for _ in range(65536))
    exif = [(36867, 2, dt.encode() + b'\0'), (37393, 4, img), (42033, 2, b'12345\0')]
    tags = [(272, 2, model.encode() + b'\0'), (256, 4, W), (257, 4, H),
            (259, 3, 32767), (273, 4, 0), (279, 4, W * H)]
    head = tiff(tags, exif)
    tags[4] = (273, 4, 4096)
    return tiff(tags, exif) + b'\0' * (4096 - len(head)) + bytes(pic) + b'\0' * 100


class Base(unittest.TestCase):
    def setUp(self):
        m.store.db.close() if getattr(m, 'store', None) else None
        for d in ('drop', 'arc', 'data'):
            shutil.rmtree(os.path.join(T, d))
            os.mkdir(os.path.join(T, d))
        m.store = Store(T + '/data/i.db')
        m.LOGIN.d = None

    def scan(self):
        m.run_baseline(T + '/arc', True)

    def plan(self):
        self.bid = m.store.new_batch('t', T + '/drop')
        m.plan_batch(self.bid)
        return {r['rel']: r for r in m.store.items(self.bid)}

    def has(self, p):
        return os.path.exists(os.path.join(T, p))


class Archive(Base):
    def test_moved_photo_is_not_its_own_duplicate(self):
        jpg('arc/old/a.jpg', '2024:05:01 10:00:00')
        self.scan()
        shutil.move(T + '/arc/old/a.jpg', T + '/drop/a.jpg')
        r = self.plan()['a.jpg']
        self.assertEqual(r['action'], 'FILE', r['reason'])

    def test_real_duplicate_is_still_found(self):
        jpg('arc/2024/05/01/a.jpg', '2024:05:01 10:00:00')
        for hashed in (True, False):
            m.run_baseline(T + '/arc', hashed)
            shutil.copy(T + '/arc/2024/05/01/a.jpg', T + '/drop/b.jpg')
            r = self.plan()['b.jpg']
            self.assertEqual((r['action'], r['dup_of']),
                             ('DUPLICATE', '2024/05/01/a.jpg'))

    def test_rescan_forgets_and_follows(self):
        jpg('arc/x/a.jpg', '2024:05:01 10:00:00', b'a')
        jpg('arc/x/b.jpg', '2024:05:01 10:00:01', b'b')
        jpg('arc/x/c.jpg', '2024:05:01 10:00:02', b'c')
        self.scan()
        os.mkdir(T + '/arc/y')
        os.rename(T + '/arc/x/a.jpg', T + '/arc/y/a.jpg')
        os.remove(T + '/arc/x/b.jpg')
        self.scan()
        rows = [r[0] for r in m.store.db.execute('select path from files order by 1')]
        self.assertEqual(rows, ['x/c.jpg', 'y/a.jpg'])

    def test_unreachable_folder_is_not_forgotten(self):
        jpg('arc/x/a.jpg', '2024:05:01 10:00:00')
        self.scan()
        shutil.move(T + '/arc/x', T + '/aside')
        try:
            self.scan()                         # empty archive: not mounted
            self.assertEqual(m.store.file_count(), 1)
        finally:
            shutil.rmtree(T + '/aside')

    def test_incoming_and_libraries(self):
        jpg('arc/_Incoming/card/a.jpg', '2024:05:01 10:00:00')
        jpg('arc/_Incoming/Old.photoslibrary/originals/1.jpg', '2024:05:01 10:00:00', b'q')
        self.scan()
        self.assertEqual(m.store.file_count(), 0)
        self.assertEqual(list(self.plan()), ['card/a.jpg'])
        left = []
        m.dropped(left)
        self.assertEqual(left, ['Old.photoslibrary'])
        m.execute_batch(self.bid)
        self.assertTrue(self.has('arc/2024/05/01/a.jpg'))
        self.assertTrue(self.has('arc/_Incoming/Old.photoslibrary/originals/1.jpg'))
        m.undo_batch(self.bid)
        self.assertTrue(self.has('arc/_Incoming/card/a.jpg'))
        self.assertEqual(m.store.file_count(), 0)

    def test_old_database(self):
        db = sqlite3.connect(T + '/data/old.db')
        s = Store(T + '/data/new.db')
        for (sql,) in s.db.execute("select sql from sqlite_master where type='table'"
                                   " and name not like 'sqlite%'"):
            db.execute(sql)
        have = [r[1] for r in db.execute('pragma table_info(items)')]
        for c in ('mtime', 'choice'):
            self.assertIn(c, have)
            db.execute('alter table items drop column ' + c)
        db.commit()
        db.close()
        s = Store(T + '/data/old.db')
        have = [r[1] for r in s.db.execute('pragma table_info(items)')]
        self.assertTrue({'mtime', 'choice'} <= set(have))


class Clock(Base):
    def test_rules(self):
        for dt, model, bad in (
                ('2019:01:01 00:00:00', 'ILCE-7RM5', 1),
                ('2022:11:20 10:00:00', 'ILCE-7RM5', 0),
                ('2000:01:01 00:00:00', 'Whatever', 1),
                ('1999:05:01 00:00:00', '', 0),
                ('2091:05:01 00:00:00', '', 1), ('', 'ILCE-7RM5', 0)):
            self.assertEqual(bool(mc.clock_wrong(dt, model)), bool(bad), (dt, model))

    def test_parked_and_file_anyway(self):
        jpg('drop/a.jpg', '2019:01:01 10:00:00', model='ILCE-7RM5')
        r = self.plan()['a.jpg']
        self.assertEqual((r['action'], r['grp']), ('UNDATED', 'clock'))
        self.assertEqual(m.choices(r), ['file'])
        m.choose(self.bid, r['id'], 'file')
        m.execute_batch(self.bid)
        self.assertTrue(self.has('arc/2019/01/01/a.jpg'))


class Days(Base):
    """Taken beats the name, the name beats last saved, and the drive's own
    date never counts."""
    def saved(self, path, dt):
        a = b'Exif\0\0' + tiff([(306, 2, dt.encode() + b'\0')], [(0x9000, 4, 0)])
        put(path, b'\xff\xd8\xff\xe1' + struct.pack('>H', len(a) + 2) + a
            + b'\xff\xda\0\x02' + path.encode() * 50 + b'\xff\xd9')

    def test_order(self):
        jpg('drop/IMG_20220815_1.jpg', '2021:03:04 10:00:00')
        self.saved('drop/IMG-20220816-WA1.jpg', '2024:06:25 10:00:00')
        self.saved('drop/saved.jpg', '2024:06:25 10:00:00')
        self.saved('drop/IMG_20220817.jpg', '2091:06:25 10:00:00')
        self.saved('drop/odd.jpg', '2091:06:25 10:00:00')
        jpg('drop/none.jpg', '')
        r = self.plan()
        day = lambda n: os.path.relpath(os.path.dirname(r[n]['dest']), T + '/arc')
        self.assertEqual(day('IMG_20220815_1.jpg'), '2021/03/04')
        self.assertEqual(day('IMG-20220816-WA1.jpg'), '2022/08/16')
        self.assertEqual(day('saved.jpg'), '2024/06/25')
        self.assertIn('last saved', r['saved.jpg']['reason'])
        self.assertEqual(day('IMG_20220817.jpg'), '2022/08/17')
        self.assertEqual([r[n]['action'] for n in ('odd.jpg', 'none.jpg')], ['UNDATED'] * 2)


class Sides(Base):
    """.xmp and .aae files stay with their photo, whatever happens to it."""
    HERE = b'<x exif:GPSLatitude="42,21.5N"/>'

    def go(self, **choices):
        r = self.plan()
        for n, c in choices.items():
            m.choose(self.bid, r[n + '.jpg']['id'], c)
        self.assertEqual(m.execute_batch(self.bid), 0)
        return r

    def tree(self, top='arc'):
        return sorted(os.path.relpath(os.path.join(d, f), os.path.join(T, top))
                      for d, _, fs in os.walk(os.path.join(T, top)) for f in fs)

    def test_new_photo_under_another_name(self):
        jpg('arc/2024/05/01/a.jpg', '2024:05:01 10:00:00', b'1')
        put('arc/2024/05/01/a.xmp', b'other')
        self.scan()
        jpg('drop/a.jpg', '2024:05:01 11:00:00', b'2')
        for n in ('a.xmp', 'a.jpg.xmp', 'a.AAE'):
            put('drop/' + n, self.HERE)
        self.go()
        self.assertEqual(self.tree(), sorted('2024/05/01/' + n for n in (
            'a.jpg', 'a.xmp', 'a_1.jpg', 'a_1.xmp', 'a_1.jpg.xmp', 'a_1.AAE')))
        m.undo_batch(self.bid)
        self.assertEqual(self.tree('drop'), ['a.AAE', 'a.jpg', 'a.jpg.xmp', 'a.xmp'])

    def test_same_location_twice(self):
        """Two photos from one place can have identical .xmp files."""
        for n in 'ab':
            jpg('drop/%s.jpg' % n, '2024:05:01 10:00:00', n.encode())
            put('drop/%s.xmp' % n, self.HERE)
        self.go()
        self.assertEqual(self.tree(), ['2024/05/01/' + n for n in (
            'a.jpg', 'a.xmp', 'b.jpg', 'b.xmp')])

    def test_duplicates(self):
        for n in 'abc':
            jpg('arc/2024/05/01/%s.jpg' % n, '2024:05:01 10:00:00', n.encode())
            jpg('drop/x%s.jpg' % n, '2024:05:01 10:00:00', n.encode())
            put('drop/x%s.xmp' % n, self.HERE)
        put('arc/2024/05/01/b.xmp', self.HERE)
        put('arc/2024/05/01/c.jpg.xmp', b'tags')
        self.scan()
        r = self.go()
        with open(T + '/arc/2024/05/01/a.xmp', 'rb') as f:       # it had none
            self.assertEqual(f.read(), self.HERE)
        self.assertIn('the same', r['xb.xmp']['reason'])
        self.assertIn('only this one says where', r['xc.xmp']['reason'])
        p = '_duplicates/batch-%d/' % self.bid
        self.assertEqual([x for x in self.tree() if x[0] == '_'], [p + n for n in (
            'xa.jpg', 'xb.jpg', 'xb.xmp', 'xc.jpg', 'xc.xmp')])

    def test_twice_in_one_batch(self):
        for d in ('1', '2'):
            jpg('drop/%s/a.jpg' % d, '2024:05:01 10:00:00')
        put('drop/2/a.xmp', self.HERE)
        self.go()
        self.assertEqual(self.tree(), ['2024/05/01/a.jpg', '2024/05/01/a.xmp',
                                       '_duplicates/batch-%d/2/a.jpg' % self.bid])

    def test_parked_and_chosen(self):
        for n in 'uvw':
            jpg('drop/%s.jpg' % n, '2019:01:01 10:00:00', n.encode(), 'ILCE-7RM5')
            put('drop/%s.xmp' % n, self.HERE)
        self.go(v='file', w='leave')
        p = '_undated/batch-%d/' % self.bid
        self.assertEqual(self.tree(), ['2019/01/01/v.jpg', '2019/01/01/v.xmp',
                                       p + 'u.jpg', p + 'u.xmp'])
        self.assertEqual(self.tree('drop'), ['w.jpg', 'w.xmp'])

    def test_alone(self):
        put('drop/a.xmp', self.HERE)
        self.assertEqual(self.plan()['a.xmp']['action'], 'OTHER')


class Raw(Base):
    def test_damage(self):
        put('good.arw', arw())
        put('bad.arw', arw(bad=True))
        self.assertEqual(mc.raw_pieces(T + '/good.arw'), (0, True))
        n, seen = mc.raw_pieces(T + '/bad.arw')
        self.assertTrue(n and seen)
        os.remove(T + '/good.arw'), os.remove(T + '/bad.arw')

    def test_arrival(self):
        put('drop/bad.arw', arw(bad=True))
        r = self.plan()['bad.arw']
        self.assertEqual((r['action'], r['verdict']), ('QUARANTINE', 'SUSPECT'))

    def test_better_one_swaps_in_and_back(self):
        put('arc/2024/05/01/p.arw', arw(bad=True))
        self.scan()
        put('drop/p.arw', arw())
        r = self.plan()['p.arw']
        self.assertEqual((r['action'], r['grp']), ('CONFLICT', 'better'), r['reason'])
        m.choose(self.bid, r['id'], 'swap')
        self.assertEqual(m.execute_batch(self.bid), 0)
        with open(T + '/arc/2024/05/01/p.arw', 'rb') as f:
            self.assertEqual(f.read(), arw())
        self.assertTrue(self.has('arc/_conflicts/batch-%d/was in the archive/'
                                 '2024/05/01/p.arw' % self.bid))
        m.undo_batch(self.bid)
        with open(T + '/arc/2024/05/01/p.arw', 'rb') as f:
            self.assertEqual(f.read(), arw(bad=True))
        self.assertTrue(self.has('drop/p.arw'))
        self.assertTrue(m.store.by_hash(mc.inspect(
            T + '/arc/2024/05/01/p.arw', True)['sha256']))

    def test_leave_and_changed(self):
        put('arc/2024/05/01/p.arw', arw())
        self.scan()
        put('drop/p.arw', arw() + b'1')
        jpg('drop/z.jpg', '2024:05:02 10:00:00')
        r = self.plan()
        self.assertEqual(r['p.arw']['action'], 'CONFLICT')
        m.choose(self.bid, r['p.arw']['id'], 'leave')
        m.store.set_approval(self.bid, approved=True)
        put('drop/z.jpg', b'something else')
        self.assertEqual(m.execute_batch(self.bid), 1)
        self.assertTrue(self.has('drop/p.arw') and self.has('drop/z.jpg'))


class Web(Base):
    def setUp(self):
        super().setUp()
        self.srv = m.ThreadingHTTPServer(('127.0.0.1', 0), m.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.cookie = ''

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def ask(self, path, form=None, head=True):
        q = urllib.request.Request('http://127.0.0.1:%d%s' % (self.srv.server_port, path),
                                   data=None if form is None else form.encode())
        if head:
            q.add_header('X-Ingest', '1')
        if self.cookie:
            q.add_header('Cookie', 'netrunner=zz; ' + self.cookie)
        try:
            with urllib.request.urlopen(q) as r:
                c = r.headers.get('Set-Cookie')
                if c:
                    self.cookie = c.split(';')[0]
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_password(self):
        self.assertEqual(self.ask('/api/act', 'what=scan', head=False)[0], 403)
        self.assertEqual(self.ask('/api/batches')[0] in (200, 404), True)
        self.assertEqual(self.ask('/api/password', 'new=short')[0], 403)
        self.assertEqual(self.ask('/api/password', 'new=longenough')[0], 200)
        self.assertEqual(os.stat(T + '/data/login.json').st_mode & 0o777, 0o600)
        self.assertIn(b'NZ-INGEST', self.ask('/')[1])
        inside, self.cookie = self.cookie, ''
        self.assertIn(b'SIGN IN', self.ask('/')[1])
        for p in ('/api/batch/1', '/api/item/1/new', '/api/photos', '/api/firmware'):
            self.assertEqual(self.ask(p)[0], 401, p)
        self.assertEqual(self.ask('/api/act', 'what=execute&id=1')[0], 401)
        for p in ('/api/state', '/api/job', '/api/archive-stats'):   # netrunner
            self.assertEqual(self.ask(p)[0], 200, p)
        for n in range(5):
            self.assertEqual(self.ask('/api/login', 'password=no')[0], 403)
        self.assertIn(b'Wait', self.ask('/api/login', 'password=longenough')[1])
        m.LOGIN.miss.clear()
        self.assertEqual(self.ask('/api/login', 'password=longenough')[0], 200)
        self.assertEqual(self.ask('/api/photos')[0], 200)
        self.ask('/api/logout', '')
        self.assertEqual(self.ask('/api/photos')[0], 401)
        self.cookie = inside
        m.LOGIN.d = None
        m.LOGIN.open()                          # after a restart
        self.assertEqual(self.ask('/api/photos')[0], 200)
        self.assertEqual(self.ask('/api/password', 'password=longenough&new=')[0], 200)
        self.assertFalse(self.has('data/login.json'))
        self.assertEqual(self.ask('/api/photos')[0], 200)

    def test_batch(self):
        put('arc/2024/05/01/p.arw', arw(bad=True))
        self.scan()
        put('arc/_Incoming/p.arw', arw())
        r = self.plan()['p.arw']
        s = json.loads(self.ask('/api/state')[1])
        self.assertEqual(s['waiting'], 1)
        self.assertIn('_Incoming', s['drop'])
        b = json.loads(self.ask('/api/batch/%d' % self.bid)[1])
        g = b['groups'][0]
        self.assertEqual((g['count'], g['items'][0]['can']), (1, ['swap', 'file']))
        self.assertEqual(self.ask('/api/act', 'what=choose&id=%d&item=%d&choice=swap'
                                  % (self.bid, r['id']))[0], 200)
        self.assertEqual(m.store.item(r['id'])['choice'], 'swap')
        self.assertGreaterEqual(self.ask('/api/act', 'what=choose&id=%d&item=%d&choice=bogus'
                                         % (self.bid, r['id']))[0], 400)


class NeedsALook(Base):
    """False alarms off the list, real ones on it"""

    def check(self, data, name='x.mp4'):
        put('arc/' + name, data)
        return mc.inspect(os.path.join(T, 'arc', name), False)['verdict']

    def test_block_behind_a_video(self):
        box = lambda kind, n: struct.pack('>I', n + 8) + kind + b'\0' * n     # noqa: E731
        video = box(b'ftyp', 16) + box(b'mdat', 5000) + box(b'moov', 100)
        block = b'\x7f\xff\xff\xffrest' * 500
        block += b'\0' * 38 + struct.pack('<I', len(block) + 78) + b'\0' * 4 + mc.INSTA360
        self.assertEqual(self.check(video), 'OK')
        self.assertEqual(self.check(video + block), 'OK')
        self.assertEqual(self.check(video + block[:-32] + b'x' * 32), 'TRUNCATED')      # not that camera's mark
        self.assertEqual(self.check((video + block)[:3000]), 'TRUNCATED')
        self.assertEqual(self.check(video[:-50] + block), 'TRUNCATED')                  # the video itself is short
        self.assertEqual(self.check(box(b'ftyp', 16) + box(b'mdat', 5000) + block), 'NO_MOOV')
        odd = block[:-40] + struct.pack('<I', 1 << 31) + block[-36:]
        self.assertEqual(self.check(video + odd), 'TRUNCATED')

    def test_zeros_behind_a_picture(self):
        head = b'\xff\xd8\xff\xe1\0\x10' + b'Exif\0\0' + b'thum\xff\xd9' + b'\0\0'
        pic = head + b'\xff\xda\0\x04ab' + b'data' * 50000
        for pad in (0, 5000, 70000, (1 << 20) - 1, (1 << 20) * 3 + 7):
            want = 'OK' if not pad else 'TRAILING'
            self.assertEqual(self.check(pic + b'\xff\xd9' + b'\0' * pad, 'a.jpg'), want)
            self.assertEqual(self.check(pic + b'\0' * pad, 'a.jpg'), 'TRUNCATED')
        self.assertEqual(self.check(head + b'\0' * 200000, 'a.jpg'), 'TRUNCATED')        # only the thumbnail arrived

    def test_empty_files(self):
        lib = 'arc/Some.photoslibrary/'
        normal = ['private/x/lock', 'database/a.sqlite-wal', 'resources/b.plj']
        real = ['resources/c.jpg', 'originals/1/noname', 'Masters.legacy/2017/d', 'originals/1/e.mov']
        for p in normal + real:
            put(lib + p, b'')
        put('arc/2020/f.arw', b''), put('arc/2020/notes.txt', b'')
        m.run_baseline(T + '/arc')
        self.assertEqual({r['path'] for r in m.store.damaged_files('ZERO')},
                         {'Some.photoslibrary/' + p for p in real} | {'2020/f.arw', '2020/notes.txt'})

    def test_recheck_at_start(self):
        jpg('arc/2020/good.jpg', '2020:01:01 10:00:00')
        put('arc/2020/bad.jpg', b'\xff\xd8\xff\xda\0\x02abc')
        jpg('arc/2020/changed.jpg', '2020:01:01 11:00:00')
        m.run_baseline(T + '/arc', True)
        m.store.db.execute("UPDATE files SET verdict='TRUNCATED'")
        m.store.db.execute("UPDATE files SET size=1 WHERE path LIKE '%changed%'")
        sha = m.store.db.execute("SELECT sha256 FROM files WHERE path='2020/good.jpg'").fetchone()[0]
        self.assertEqual(m.recheck(), 1)
        self.assertEqual({r['path'] for r in m.store.damaged_files()}, {'2020/bad.jpg', '2020/changed.jpg'})
        self.assertEqual(m.store.by_hash(sha)[0]['verdict'], 'OK')


if __name__ == '__main__':
    unittest.main()
