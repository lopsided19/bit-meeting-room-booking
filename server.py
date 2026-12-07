import argparse
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=8))
DB = ROOT / 'data' / 'booking.sqlite3'
PUBLIC_URL = ''
ROOM_NAMES = ['会议室' + n for n in '一二三四五六七八九十']


def connect(db=None):
    con = sqlite3.connect(db or DB, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    return con


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 260000).hex()
    return salt + ':' + digest


def trial_database():
    return DB.parent / (DB.name + ".trial")


def initialize(db=None, trial=False):
    db = db or DB
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.exists():
        with closing(connect(db)) as old:
            columns = {row['name'] for row in old.execute('PRAGMA table_info(rooms)')}
            booking_columns = {row['name'] for row in old.execute('PRAGMA table_info(bookings)')}
            if columns and 'starts_at' not in booking_columns:
                backup_dir = db.parent / 'backups'
                backup_dir.mkdir(exist_ok=True)
                with closing(sqlite3.connect(backup_dir / ('before-24h-booking-' + datetime.now(TZ).strftime('%Y%m%d-%H%M%S-%f') + '.sqlite3'))) as backup:
                    old.backup(backup)
    with closing(connect(db)) as con, con:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, name TEXT NOT NULL, password TEXT NOT NULL, role TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id), expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS rooms(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, location TEXT NOT NULL, capacity INTEGER NOT NULL, equipment TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), room_id INTEGER REFERENCES rooms(id), title TEXT NOT NULL, day TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, attendees INTEGER NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', created TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS booking_slot ON bookings(room_id,day,status);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        columns = {row['name'] for row in con.execute('PRAGMA table_info(rooms)')}
        additions = {'catalogue_key': "TEXT NOT NULL DEFAULT ''", 'room_number': "TEXT NOT NULL DEFAULT ''", 'floor': "TEXT NOT NULL DEFAULT ''", 'evidence_date': "TEXT NOT NULL DEFAULT ''", 'sources_json': "TEXT NOT NULL DEFAULT '[]'", 'notes': "TEXT NOT NULL DEFAULT ''", 'admin_note': "TEXT NOT NULL DEFAULT ''", 'enabled': 'INTEGER NOT NULL DEFAULT 1', 'archived': 'INTEGER NOT NULL DEFAULT 0'}
        for column, definition in additions.items():
            if column not in columns:
                con.execute(f'ALTER TABLE rooms ADD COLUMN {column} {definition}')
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS room_catalogue_key ON rooms(catalogue_key) WHERE catalogue_key!=''")
        booking_columns = {row['name'] for row in con.execute('PRAGMA table_info(bookings)')}
        for column in ('starts_at', 'ends_at', 'end_day'):
            if column not in booking_columns:
                con.execute(f"ALTER TABLE bookings ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        con.execute("UPDATE bookings SET end_day=day WHERE end_day=''")
        con.execute("UPDATE bookings SET starts_at=day||'T'||start WHERE starts_at=''")
        con.execute("UPDATE bookings SET ends_at=end_day||'T'||end WHERE ends_at=''")
        con.execute('CREATE INDEX IF NOT EXISTS booking_datetime ON bookings(room_id,status,starts_at,ends_at)')
        if not con.execute('SELECT 1 FROM rooms LIMIT 1').fetchone():
            for number, name, capacity, equipment in [
                ('01', '会议室一', 12, '投影仪 / 白板'),
                ('02', '会议室二', 24, '视频会议设备 / 白板'),
                ('03', '会议室三', 48, '投影仪 / 视频会议设备')
            ]:
                con.execute('INSERT INTO rooms(room_number,name,location,capacity,equipment) VALUES(?,?,?,?,?)',
                            (number, name, '主楼', capacity, equipment))
        if not con.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            credentials = []
            for username, name, role in [('admin', '学院管理员', 'admin'), ('teacher', '试用老师', 'teacher')]:
                if trial:
                    password = 'AdminDemo2026' if role == 'admin' else 'TeacherDemo2026'
                    username = 'trial_' + username
                    name = '试用管理者' if role == 'admin' else '试用老师'
                else:
                    password = secrets.token_urlsafe(10)
                con.execute('INSERT INTO users(username,name,password,role) VALUES(?,?,?,?)', (username, name, password_hash(password), role))
                credentials.append(f'{name}  账号 {username}  密码 {password}')
            if trial:
                return
            path = db.parent / '首次登录账号.txt'
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write('首次登录账号，请妥善保管。\n' + '\n'.join(credentials) + '\n')


class ApiError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def teacher_statistics(con, start, end):
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (ValueError, TypeError):
        raise ApiError('请选择有效的开始和结束日期')
    if first.isoformat() != start or last.isoformat() != end or first > last:
        raise ApiError('请检查统计日期范围')
    rows = con.execute("""
        SELECT u.name, u.username, COUNT(b.id) AS total,
               COUNT(CASE WHEN b.status='pending' THEN 1 END) AS pending,
               COUNT(CASE WHEN b.status='approved' THEN 1 END) AS approved,
               COUNT(CASE WHEN b.status='rejected' THEN 1 END) AS rejected,
               COUNT(CASE WHEN b.status='cancelled' THEN 1 END) AS cancelled,
               SUM(CASE WHEN b.status='approved' THEN
                   CAST(ROUND((julianday(b.ends_at)-julianday(b.starts_at))*1440) AS INTEGER)
                   ELSE 0 END) AS minutes
        FROM users u LEFT JOIN bookings b ON b.user_id=u.id AND b.day BETWEEN ? AND ?
        WHERE u.role='teacher'
        GROUP BY u.id
        ORDER BY total DESC, u.name, u.username
    """, (start, end))
    return {'start': start, 'end': end, 'teachers': [dict(row) for row in rows]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def respond(self, value, status=200, cookie=None, content_type='application/json; charset=utf-8'):
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'same-origin')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.handle_request('GET')

    def do_POST(self):
        self.handle_request('POST')

    def handle_request(self, method):
        try:
            path = urlparse(self.path).path
            trial = path.startswith('/trial-api/')
            if trial:
                path = '/api/' + path[len('/trial-api/'):]
            session_key = 'trial_session' if trial else 'session'
            if not path.startswith('/api/'):
                if method != 'GET' or path not in ('/', '/index.html'):
                    raise ApiError('页面不存在', 404)
                return self.respond((ROOT / 'static' / 'index.html').read_bytes(), content_type='text/html; charset=utf-8')
            data = {}
            if method == 'POST':
                if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    raise ApiError('请求格式错误', 415)
                origin = self.headers.get('Origin')
                if origin and urlparse(origin).netloc != self.headers.get('Host'):
                    raise ApiError('请从本站操作', 403)
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= (1048576 if path == '/api/import-rooms' else 16384):
                    raise ApiError('请求内容过长或为空')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ApiError('请求格式错误')
            with closing(connect(trial_database() if trial else DB)) as con, con:
                if trial and path in ('/api/users', '/api/password', '/api/register'):
                    raise ApiError('试用空间只支持试用账号', 403)
                if path == '/api/register' and method == 'POST':
                    username, name, password = (data.get(k) for k in ('username', 'name', 'password'))
                    if not all(isinstance(v, str) for v in (username, name, password)):
                        raise ApiError('请填写姓名、账号和密码')
                    username, name = username.strip(), name.strip()
                    if not 2 <= len(username) <= 40 or not 1 <= len(name) <= 30 or not 8 <= len(password) <= 128:
                        raise ApiError('姓名应为1至30字，账号2至40位，密码8至128位')
                    if trial or username in ('trial_teacher', 'trial_admin'):
                        raise ApiError('请选择其他账号')
                    try:
                        con.execute("INSERT INTO users(username,name,password,role) VALUES(?,?,?,'teacher')",
                                    (username, name, password_hash(password)))
                        con.commit()
                    except sqlite3.IntegrityError:
                        raise ApiError('该账号已被使用', 409)
                    return self.respond({'ok': True}, 201)
                if path == '/api/login' and method == 'POST':
                    username, password = str(data.get('username', '')), str(data.get('password', ''))
                    user = con.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
                    expected = user['password'] if user else password_hash('invalid', 'dummy')
                    if not user or not hmac.compare_digest(password_hash(password, expected.split(':')[0]), expected):
                        raise ApiError('账号或密码不正确', 401)
                    token = secrets.token_urlsafe(32)
                    con.execute("DELETE FROM sessions WHERE expires < strftime('%s','now')")
                    con.execute("INSERT INTO sessions VALUES(?,?,strftime('%s','now')+43200)", (token, user['id']))
                    return self.respond({'ok': True}, cookie=f'{session_key}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200')
                cookie = SimpleCookie()
                cookie.load(self.headers.get('Cookie', ''))
                token = cookie[session_key].value if session_key in cookie else ''
                user = con.execute("SELECT u.* FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.token=? AND s.expires>strftime('%s','now')", (token,)).fetchone()
                if not user:
                    raise ApiError('请先登录', 401)
                if user['role'] not in ('teacher', 'admin'):
                    raise ApiError('账号角色未启用', 403)
                if path == '/api/teacher-statistics' and method == 'POST':
                    if user['role'] != 'admin':
                        raise ApiError('仅管理员可查看教师统计', 403)
                    return self.respond(teacher_statistics(con, data.get('start'), data.get('end')))
                if path == '/api/state' and method == 'GET':
                    rooms = []
                    for row in con.execute('SELECT * FROM rooms WHERE archived=0 ORDER BY CASE WHEN room_number="" THEN 1 ELSE 0 END,room_number,id'):
                        room = dict(row)
                        room['sources'] = json.loads(room.pop('sources_json'))
                        if user['role'] == 'teacher':
                            room.pop('admin_note', None)
                        rooms.append(room)
                    rows = con.execute('SELECT b.*,u.name AS teacher,r.name AS room FROM bookings b JOIN users u ON u.id=b.user_id JOIN rooms r ON r.id=b.room_id ORDER BY b.starts_at,b.id').fetchall()
                    bookings = []
                    for row in rows:
                        b = dict(row)
                        if user['role'] != 'admin' and b['user_id'] != user['id']:
                            if b['status'] not in ('pending', 'approved'):
                                continue
                            b = {key: b[key] for key in ('room_id', 'day', 'end_day', 'start', 'end', 'starts_at', 'ends_at', 'status')}
                            b.update(title='已占用', teacher='', note='')
                        bookings.append(b)
                    return self.respond({'user': {k: user[k] for k in ('id', 'name', 'username', 'role')}, 'rooms': rooms, 'bookings': bookings, 'public_url': PUBLIC_URL})
                if path == '/api/logout' and method == 'POST':
                    con.execute('DELETE FROM sessions WHERE token=?', (token,))
                    return self.respond({'ok': True}, cookie=f'{session_key}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0')
                if path == '/api/password' and method == 'POST':
                    old, new = str(data.get('old', '')), str(data.get('new', ''))
                    if not hmac.compare_digest(password_hash(old, user['password'].split(':')[0]), user['password']):
                        raise ApiError('当前密码不正确')
                    if not 8 <= len(new) <= 128:
                        raise ApiError('新密码应为8至128个字符')
                    con.execute('UPDATE users SET password=? WHERE id=?', (password_hash(new), user['id']))
                    con.execute('DELETE FROM sessions WHERE user_id=? AND token!=?', (user['id'], token))
                    return self.respond({'ok': True})
                if path == '/api/bookings' and method == 'POST':
                    if user['role'] != 'teacher':
                        raise ApiError('仅教师账号可发起预约', 403)
                    room_id, attendees = int(data.get('room_id', 0)), int(data.get('attendees', 0))
                    title = str(data.get('title', '')).strip()
                    starts_at = str(data.get('starts_at', ''))
                    ends_at = str(data.get('ends_at', ''))
                    if not starts_at:
                        starts_at = str(data.get('day', '')) + 'T' + str(data.get('start', ''))
                    if not ends_at:
                        ends_at = str(data.get('end_day', data.get('day', ''))) + 'T' + str(data.get('end', ''))
                    try:
                        begin = datetime.strptime(starts_at, '%Y-%m-%dT%H:%M').replace(tzinfo=TZ)
                        finish = datetime.strptime(ends_at, '%Y-%m-%dT%H:%M').replace(tzinfo=TZ)
                    except ValueError:
                        raise ApiError('请选择正确的开始和结束日期时间')
                    if begin.strftime('%Y-%m-%dT%H:%M') != starts_at or finish.strftime('%Y-%m-%dT%H:%M') != ends_at:
                        raise ApiError('日期或时间格式不正确')
                    if begin <= datetime.now(TZ) or finish <= begin:
                        raise ApiError('开始时间须晚于现在，结束时间须晚于开始时间')
                    if not 2 <= len(title) <= 80:
                        raise ApiError('会议主题应为2至80个字符')
                    con.execute('BEGIN IMMEDIATE')
                    room = con.execute('SELECT * FROM rooms WHERE id=?', (room_id,)).fetchone()
                    if not room or room['archived'] or not room['enabled']:
                        raise ApiError('会议室不存在', 404)
                    if room['capacity'] and attendees > room['capacity']:
                        raise ApiError('参会人数超过会议室容量')
                    if attendees < 1:
                        raise ApiError('参会人数至少为1人')
                    conflict = con.execute("SELECT id FROM bookings WHERE room_id=? AND status IN ('pending','approved') AND starts_at<? AND ends_at>?", (room_id, ends_at, starts_at)).fetchone()
                    if conflict:
                        raise ApiError('该时段已被预约或正在审批，请选择其他时段', 409)
                    con.execute("INSERT INTO bookings(user_id,room_id,title,day,start,end,end_day,starts_at,ends_at,attendees,status,created) VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?)", (user['id'], room_id, title, starts_at[:10], starts_at[11:], ends_at[11:], ends_at[:10], starts_at, ends_at, attendees, datetime.now(TZ).isoformat()))
                    return self.respond({'ok': True}, 201)
                if path == '/api/booking-action' and method == 'POST':
                    action = data.get('action')
                    if action in ('approve', 'reject') and user['role'] != 'admin':
                        raise ApiError('仅管理员可审批', 403)
                    con.execute('BEGIN IMMEDIATE')
                    booking = con.execute('SELECT * FROM bookings WHERE id=?', (int(data.get('id', 0)),)).fetchone()
                    if not booking:
                        raise ApiError('预约不存在', 404)
                    if action == 'cancel' and (booking['user_id'] == user['id'] or user['role'] == 'admin'):
                        if booking['status'] not in ('pending', 'approved'):
                            raise ApiError('该预约已结束审批或已取消', 409)
                        status = 'cancelled'
                    elif user['role'] == 'admin' and action in ('approve', 'reject'):
                        if booking['status'] != 'pending':
                            raise ApiError('该申请已经处理，请刷新', 409)
                        if action == 'approve':
                            room = con.execute('SELECT archived FROM rooms WHERE id=?', (booking['room_id'],)).fetchone()
                            if room['archived']:
                                raise ApiError('该会议室已归档', 409)
                            conflict = con.execute("SELECT id FROM bookings WHERE room_id=? AND id!=? AND status IN ('pending','approved') AND starts_at<? AND ends_at>?", (booking['room_id'], booking['id'], booking['ends_at'], booking['starts_at'])).fetchone()
                            if conflict:
                                raise ApiError('该时段存在其他申请或预约，不能通过', 409)
                        status = 'approved' if action == 'approve' else 'rejected'
                    else:
                        raise ApiError('无权进行此操作', 403)
                    note = str(data.get('note', '')).strip()[:200]
                    con.execute('UPDATE bookings SET status=?,note=? WHERE id=?', (status, note, booking['id']))
                    return self.respond({'ok': True})
                if user['role'] != 'admin':
                    raise ApiError('需要管理员权限', 403)
                if path == '/api/import-rooms' and method == 'POST':
                    rooms = data.get('rooms')
                    if not isinstance(rooms, list) or not 1 <= len(rooms) <= 2000:
                        raise ApiError('每批可导入 1 至 2000 间会议室')
                    con.execute('BEGIN IMMEDIATE')
                    numbers = {r[0].strip().casefold() for r in con.execute('SELECT room_number FROM rooms WHERE archived=0')}
                    for room in rooms:
                        if not isinstance(room, dict):
                            raise ApiError('房间数据格式错误')
                        number, name, equipment = (room.get(k, '') for k in ('room_number', 'name', 'equipment'))
                        capacity = room.get('capacity')
                        if not all(isinstance(v, str) for v in (number, name, equipment)):
                            raise ApiError('会议室字段格式错误')
                        number, name = number.strip(), name.strip()
                        if not 1 <= len(number) <= 80 or not 1 <= len(name) <= 120 or len(equipment) > 1000 or type(capacity) is not int or not 1 <= capacity <= 100000:
                            raise ApiError('请检查会议室门牌、名称、设备和容量')
                        if number.casefold() in numbers:
                            raise ApiError('门牌号重复，本批未导入：' + number, 409)
                        numbers.add(number.casefold())
                        con.execute('INSERT INTO rooms(room_number,name,location,capacity,equipment) VALUES(?,?,?,?,?)',
                                    (number, name, '主楼', capacity, equipment.strip()))
                    con.commit()
                    return self.respond({'added': len(rooms)}, 201)
                if path == '/api/users' and method == 'POST':
                    username, name, password = (str(data.get(k, '')).strip() for k in ('username', 'name', 'password'))
                    if not 2 <= len(username) <= 40 or not 1 <= len(name) <= 30 or not 8 <= len(password) <= 128:
                        raise ApiError('请填写姓名、2至40位账号和至少8位密码')
                    con.execute("INSERT INTO users(username,name,password,role) VALUES(?,?,?,'teacher')", (username, name, password_hash(password)))
                    return self.respond({'ok': True}, 201)
                if path == '/api/qr' and method == 'GET':
                    if not PUBLIC_URL:
                        raise ApiError('尚未配置手机访问地址，请按使用说明设置 --public-url')
                    import qrcode
                    out = io.BytesIO()
                    qrcode.make(PUBLIC_URL).save(out, format='PNG')
                    return self.respond(out.getvalue(), content_type='image/png')
                raise ApiError('接口不存在', 404)
        except ApiError as e:
            self.respond({'error': e.message}, e.status)
        except sqlite3.IntegrityError:
            self.respond({'error': '账号或会议室名称已存在'}, 409)
        except (ValueError, TypeError, json.JSONDecodeError):
            self.respond({'error': '输入格式不正确'}, 400)
        except Exception:
            import traceback
            traceback.print_exc()
            self.respond({'error': '服务暂时不可用，请稍后重试'}, 500)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='学院会议室预约')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--db', type=Path, default=DB)
    parser.add_argument('--public-url', default='')
    args = parser.parse_args()
    DB, PUBLIC_URL = args.db.resolve(), args.public_url.rstrip('/')
    if PUBLIC_URL and (urlparse(PUBLIC_URL).scheme not in ('http', 'https') or not urlparse(PUBLIC_URL).netloc):
        parser.error('--public-url 必须为完整的 http 或 https 访问地址')
    initialize()
    initialize(trial_database(), trial=True)
    print(f'本机访问 http://127.0.0.1:{args.port}', flush=True)
    print(f'首次登录账号保存在 {DB.parent / "首次登录账号.txt"}', flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
