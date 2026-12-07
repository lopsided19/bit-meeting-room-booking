import concurrent.futures
from contextlib import closing
import http.cookiejar
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from datetime import timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import password_hash


class BookingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.temp.name) / 'booking.sqlite3'
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            cls.port = s.getsockname()[1]
        cls.url = f'http://127.0.0.1:{cls.port}'
        cls.process = subprocess.Popen([sys.executable, str(ROOT / 'server.py'), '--port', str(cls.port), '--db', str(cls.db), '--public-url', cls.url], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url, timeout=1).close()
                break
            except OSError:
                time.sleep(.05)
        else:
            raise RuntimeError('服务启动失败')
        with closing(sqlite3.connect(cls.db)) as con, con:
            con.execute('UPDATE users SET password=?', (password_hash('test-password-123'),))
        cls.admin = cls.client()
        cls.teacher = cls.client()
        cls.request(cls.admin, 'login', {'username': 'admin', 'password': 'test-password-123'})
        cls.request(cls.teacher, 'login', {'username': 'teacher', 'password': 'test-password-123'})
        cls.room_ids = [r['id'] for r in cls.request(cls.teacher, 'state')[1]['rooms']]
        cls.request(cls.admin, 'users', {'username': 'teacher2', 'name': '另一位老师', 'password': 'test-password-123'})
        cls.other = cls.client()
        cls.request(cls.other, 'login', {'username': 'teacher2', 'password': 'test-password-123'})
        cls.day = (datetime.now(timezone(timedelta(hours=8))) + timedelta(days=2)).strftime('%Y-%m-%d')

    @classmethod
    def tearDownClass(cls):
        cls.process.terminate()
        cls.process.wait(timeout=5)
        stderr = cls.process.stderr.read().decode()
        cls.process.stderr.close()
        cls.temp.cleanup()
        if stderr:
            raise AssertionError(stderr)

    @staticmethod
    def client():
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    @classmethod
    def request(cls, client, path, data=None, headers=None):
        req = urllib.request.Request(cls.url + '/api/' + path, data=json.dumps(data).encode() if data is not None else None, headers=headers or {'Content-Type': 'application/json'})
        try:
            with client.open(req, timeout=10) as res:
                raw = res.read()
                return res.status, json.loads(raw) if 'json' in res.headers['Content-Type'] else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def payload(self, room=1, start='09:00', end='10:00'):
        return {'room_id': self.room_ids[room-1] if 1 <= room <= 10 else room, 'title': '研究讨论会', 'day': self.day, 'start': start, 'end': end, 'attendees': 5}

    def test_01_auth_and_role(self):
        self.assertEqual(self.request(self.client(), 'state')[0], 401)
        self.assertEqual(self.request(self.client(), 'login', {'username': 'admin', 'password': 'wrong'})[0], 401)
        self.assertEqual(self.request(self.teacher, 'users', {'username': 'evil'})[0], 403)
        self.assertEqual(self.request(self.teacher, 'rooms', {})[0], 403)
        self.assertEqual(self.request(self.teacher, 'qr')[0], 403)
        self.assertEqual(self.request(self.admin, 'bookings', self.payload())[0], 403)
        self.assertEqual(self.request(self.admin, 'qr')[1][:8], b'\x89PNG\r\n\x1a\n')

    def test_02_approval_conflicts_and_privacy(self):
        self.assertEqual(self.request(self.teacher, 'bookings', self.payload())[0], 201)
        booking = self.request(self.teacher, 'state')[1]['bookings'][0]
        self.assertEqual(booking['status'], 'pending')
        self.assertEqual(self.request(self.other, 'bookings', self.payload(start='09:30', end='10:30'))[0], 409)
        other_view = self.request(self.other, 'state')[1]['bookings'][0]
        self.assertEqual(other_view['title'], '已占用')
        self.assertTrue({'user_id','attendees','created','id'}.isdisjoint(other_view))
        self.assertEqual(other_view['teacher'], '')
        self.assertEqual(self.request(self.other, 'booking-action', {'id': booking['id'], 'action': 'cancel'})[0], 403)
        self.assertEqual(self.request(self.teacher, 'booking-action', {'id': booking['id'], 'action': 'approve'})[0], 403)
        self.assertEqual(self.request(self.admin, 'booking-action', {'id': booking['id'], 'action': 'approve'})[0], 200)
        self.assertEqual(self.request(self.teacher, 'state')[1]['bookings'][0]['status'], 'approved')
        self.assertEqual(self.request(self.admin, 'booking-action', {'id': booking['id'], 'action': 'reject'})[0], 409)
        self.assertEqual(self.request(self.teacher, 'booking-action', {'id': booking['id'], 'action': 'cancel'})[0], 200)
        self.assertEqual(self.request(self.other, 'bookings', self.payload())[0], 201)
        booking2 = [b for b in self.request(self.admin, 'state')[1]['bookings'] if b['status'] == 'pending'][0]
        self.assertEqual(self.request(self.admin, 'booking-action', {'id': booking2['id'], 'action': 'reject', 'note': '请调整时间'})[0], 200)
        self.assertEqual(self.request(self.teacher, 'bookings', self.payload())[0], 201)
        self.assertEqual(self.request(self.other, 'bookings', self.payload(start='10:00', end='11:00'))[0], 201)

    def test_03_simultaneous_requests(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda client: self.request(client, 'bookings', self.payload(room=2))[0], [self.teacher, self.other]))
        self.assertEqual(sorted(results), [201, 409])

    def test_04_validation(self):
        for change in [{'attendees': 0}, {'start': '10:00', 'end': '09:00'}, {'day': '2020-01-01'}, {'title': 'a'}, {'day': '2026-99-99'}]:
            self.assertEqual(self.request(self.teacher, 'bookings', {**self.payload(room=3), **change})[0], 400, change)
        self.assertEqual(self.request(self.teacher, 'bookings', {**self.payload(room=3), 'room_id': 999})[0], 404)
        self.assertEqual(self.request(self.teacher, 'bookings', self.payload(room=3), {'Content-Type': 'application/json', 'Origin': 'https://other.example'})[0], 403)

    def test_05_password_and_logout(self):
        self.assertEqual(self.request(self.other, 'password', {'old': 'wrong', 'new': 'new-password-123'})[0], 400)
        self.assertEqual(self.request(self.other, 'password', {'old': 'test-password-123', 'new': 'new-password-123'})[0], 200)
        self.assertEqual(self.request(self.client(), 'login', {'username': 'teacher2', 'password': 'test-password-123'})[0], 401)
        self.assertEqual(self.request(self.other, 'logout', {})[0], 200)
        self.assertEqual(self.request(self.other, 'state')[0], 401)

    def test_06_database_persistence(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            self.assertGreater(con.execute('SELECT count(*) FROM bookings').fetchone()[0], 0)
        self.assertEqual(self.request(self.admin, 'rooms', {'name': '多余会议室'})[0], 404)

    def test_07_seed_rooms_and_import(self):
        rooms = self.request(self.teacher, 'state')[1]['rooms']
        self.assertEqual([r['name'] for r in rooms], ['会议室一', '会议室二', '会议室三'])
        self.assertEqual(len(rooms), 3)
        catalogue = [{'name': f'测试会议室{i}', 'room_number': str(i), 'capacity': 250, 'equipment': '白板'} for i in range(4, 11)]
        self.assertEqual(self.request(self.admin, 'import-rooms', {'rooms': catalogue})[0], 201)
        self.assertEqual(self.request(self.admin, 'import-rooms', {'rooms': catalogue})[0], 409)
        self.room_ids[:] = [r['id'] for r in self.request(self.teacher, 'state')[1]['rooms']]
        self.assertTrue(all(r['enabled'] and not r['archived'] for r in rooms))
        self.assertEqual(self.request(self.teacher, 'bookings', self.payload(room=10, start='00:00', end='00:01'))[0], 201)
        self.assertEqual(self.request(self.teacher, 'bookings', self.payload(room=10, start='23:58', end='23:59'))[0], 201)

    def test_08_cross_midnight_conflicts_and_approval(self):
        tomorrow = (datetime.strptime(self.day, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
        payload = {'room_id': self.room_ids[3], 'title': '跨午夜讨论', 'starts_at': self.day + 'T23:50', 'ends_at': tomorrow + 'T02:15', 'attendees': 5}
        self.assertEqual(self.request(self.teacher, 'bookings', payload)[0], 201)
        conflict = {**payload, 'starts_at': tomorrow + 'T00:00', 'ends_at': tomorrow + 'T03:00'}
        self.assertEqual(self.request(self.teacher, 'bookings', conflict)[0], 409)
        booking = next(b for b in self.request(self.admin, 'state')[1]['bookings'] if b['title'] == '跨午夜讨论')
        self.assertEqual(booking['status'], 'pending')
        self.assertEqual(booking['end_day'], tomorrow)
        self.assertEqual(self.request(self.admin, 'booking-action', {'id': booking['id'], 'action': 'approve'})[0], 200)
        self.assertEqual(self.request(self.teacher, 'bookings', conflict)[0], 409)
        adjacent = {**payload, 'starts_at': tomorrow + 'T02:15', 'ends_at': tomorrow + 'T03:00'}
        self.assertEqual(self.request(self.teacher, 'bookings', adjacent)[0], 201)
        different_room = {**conflict, 'room_id': self.room_ids[4]}
        self.assertEqual(self.request(self.teacher, 'bookings', different_room)[0], 201)

    def test_09_long_and_short_durations(self):
        later = (datetime.strptime(self.day, '%Y-%m-%d') + timedelta(days=40)).strftime('%Y-%m-%d')
        payload = {'room_id': self.room_ids[5], 'title': '长时段预约', 'starts_at': self.day + 'T00:00', 'ends_at': later + 'T00:00', 'attendees': 200}
        self.assertEqual(self.request(self.teacher, 'bookings', payload)[0], 201)
        inside = {**payload, 'starts_at': self.day + 'T12:00', 'ends_at': self.day + 'T12:01'}
        self.assertEqual(self.request(self.teacher, 'bookings', inside)[0], 409)
        self.assertEqual(self.request(self.teacher, 'bookings', {**inside, 'room_id': self.room_ids[6]})[0], 201)
        self.assertEqual(self.request(self.teacher, 'bookings', {**inside, 'room_id': self.room_ids[7], 'ends_at': inside['starts_at']})[0], 400)

    def test_10_concurrent_cross_day_requests(self):
        later = (datetime.strptime(self.day, '%Y-%m-%d') + timedelta(days=3)).strftime('%Y-%m-%d')
        first = {'room_id': self.room_ids[8], 'title': '并发跨天一', 'starts_at': self.day + 'T23:00', 'ends_at': later + 'T00:00', 'attendees': 2}
        second = {**first, 'title': '并发跨天二', 'starts_at': later + 'T00:00', 'ends_at': later + 'T01:00'}
        self.assertEqual(self.request(self.teacher, 'bookings', second)[0], 201)
        overlap = {**first, 'title': '并发跨天三', 'starts_at': self.day + 'T23:30'}
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda data: self.request(self.teacher, 'bookings', data)[0], [first, overlap]))
        self.assertEqual(sorted(results), [201, 409])


    def test_11_teacher_statistics(self):
        period = {'start': '2001-01-01', 'end': '2001-01-31'}
        with closing(sqlite3.connect(self.db)) as con, con:
            user_id = con.execute("SELECT id FROM users WHERE username='teacher'").fetchone()[0]
            for day, end_day, status in [
                ('2000-12-31', '2001-01-01', 'approved'),
                ('2001-01-01', '2001-01-02', 'pending'),
                ('2001-01-02', '2001-01-03', 'rejected'),
                ('2001-01-03', '2001-01-04', 'cancelled'),
                ('2001-01-31', '2001-02-01', 'approved'),
            ]:
                con.execute("""INSERT INTO bookings
                    (user_id,room_id,title,day,start,end,end_day,starts_at,ends_at,attendees,status,created)
                    VALUES(?,?,'历史会议',?,'23:30','01:00',?,?,?,1,?,?)""",
                    (user_id, self.room_ids[0], day, end_day, day+'T23:30',
                     end_day+'T01:00', status, day))
        endpoint = 'teacher-statistics'
        self.assertEqual(self.request(self.teacher, endpoint, period)[0], 403)
        self.assertEqual(self.request(self.client(), endpoint, period)[0], 401)
        self.assertEqual(self.request(self.admin, endpoint, {**period, 'end':'2000-01-01'})[0], 400)
        code, report = self.request(self.admin, endpoint, period)
        self.assertEqual(code, 200)
        teachers = {row['username']:row for row in report['teachers']}
        self.assertEqual(set(teachers), {'teacher', 'teacher2'})
        self.assertEqual(teachers['teacher2']['total'], 0)
        row = teachers['teacher']
        self.assertEqual([row[k] for k in ('total','pending','approved','rejected','cancelled','minutes')],
                         [4, 1, 1, 1, 1, 90])


    def test_12_registration_and_trial_isolation(self):
        account = {'username': 'registered', 'name': '注册教师', 'password': 'test-password-456'}
        client = self.client()
        self.assertEqual(self.request(client, 'register', account)[0], 201)
        self.assertEqual(self.request(client, 'register', account)[0], 409)
        self.assertEqual(self.request(client, 'login', account)[0], 200)
        self.assertEqual(self.request(client, 'state')[1]['user']['role'], 'teacher')
        trial = self.client()
        login = urllib.request.Request(self.url + '/trial-api/login', data=json.dumps(
            {'username': 'trial_admin', 'password': 'AdminDemo2026'}).encode(),
            headers={'Content-Type': 'application/json'})
        with trial.open(login, timeout=5) as response:
            self.assertEqual(response.status, 200)
        with trial.open(self.url + '/trial-api/state', timeout=5) as response:
            self.assertEqual(json.load(response)['user']['role'], 'admin')
        self.assertEqual(self.request(trial, 'state')[0], 401)


class CatalogueMigrationTest(unittest.TestCase):
    def test_legacy_history_and_configuration_survive_restarts(self):
        import server
        original_db = server.DB
        with tempfile.TemporaryDirectory() as folder:
            try:
                server.DB = Path(folder) / 'legacy.sqlite3'
                with closing(sqlite3.connect(server.DB)) as con, con:
                    con.executescript('''
                    CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, name TEXT NOT NULL, password TEXT NOT NULL, role TEXT NOT NULL);
                    CREATE TABLE rooms(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, location TEXT NOT NULL, capacity INTEGER NOT NULL, equipment TEXT NOT NULL);
                    CREATE TABLE bookings(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), room_id INTEGER REFERENCES rooms(id), title TEXT NOT NULL, day TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, attendees INTEGER NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', created TEXT NOT NULL);
                    INSERT INTO users VALUES(1,'legacy','原用户','preserved-password','admin');
                    INSERT INTO rooms VALUES(1,'第一会议室','学院楼 · 201室',12,'显示屏 / 白板');
                    INSERT INTO rooms VALUES(2,'真实自建房间','实际地点',15,'白板');
                    INSERT INTO bookings VALUES(1,1,1,'历史预约','2026-11-24','09:00','10:00',5,'cancelled','保留记录','2026-11-24');
                    ''')
                server.initialize()
                with closing(server.connect()) as con, con:
                    self.assertEqual(con.execute('SELECT archived FROM rooms WHERE id=1').fetchone()[0], 0)
                    self.assertEqual(con.execute('SELECT archived FROM rooms WHERE id=2').fetchone()[0], 0)
                    self.assertEqual(con.execute('SELECT room_id FROM bookings WHERE id=1').fetchone()[0], 1)
                    self.assertEqual(con.execute('SELECT password FROM users WHERE id=1').fetchone()[0], 'preserved-password')
                    room_ids = [r['id'] for r in con.execute("SELECT id FROM rooms WHERE archived=0 ORDER BY room_number,id")]
                    self.assertEqual(room_ids, [1, 2])
                    legacy = con.execute('SELECT * FROM bookings WHERE id=1').fetchone()
                    self.assertEqual(legacy['starts_at'], '2026-11-24T09:00')
                    self.assertEqual(legacy['ends_at'], '2026-11-24T10:00')
                server.initialize()
                with closing(server.connect()) as con, con:
                    self.assertEqual(con.execute("SELECT count(*) FROM rooms WHERE archived=0").fetchone()[0], 2)
                    rooms = con.execute('SELECT * FROM rooms WHERE archived=0 ORDER BY room_number,id').fetchall()
                    self.assertEqual([r['id'] for r in rooms], room_ids)
                    self.assertTrue(all(r['enabled'] for r in rooms))
                    self.assertEqual(con.execute('SELECT count(*) FROM bookings').fetchone()[0], 1)
                self.assertEqual(len(list((Path(folder) / 'backups').glob('*.sqlite3'))), 1)
            finally:
                server.DB = original_db


if __name__ == '__main__':
    unittest.main(verbosity=2)
