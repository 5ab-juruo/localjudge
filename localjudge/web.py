"""The web interface: problems, submissions and virtual contests."""
import json
import mimetypes
import operator
import queue
import re
import sqlite3
import threading
import time
import traceback
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import jinja2

import judge
import problem

HERE = Path(__file__).resolve().parent
VAR = HERE.parent / 'var'
PENDING = ('Waiting', 'Judging')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS subs (id INTEGER PRIMARY KEY, problem, lang, code, label, expected, time, run, status, score, detail);
CREATE TABLE IF NOT EXISTS problems (id INTEGER PRIMARY KEY AUTOINCREMENT, path UNIQUE);  -- AUTOINCREMENT: a removed id is never reused
CREATE TABLE IF NOT EXISTS contests (id INTEGER PRIMARY KEY, title, duration, problems, path UNIQUE);
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, contest, start, end);
'''

db_path = VAR / 'localjudge.db'
browse = Path.cwd()  # where the directory picker opens
jobs = queue.Queue()
mimetypes.add_type('text/css', '.css')  # the Windows registry may disagree
mimetypes.add_type('text/javascript', '.js')
pages = jinja2.Environment(loader=jinja2.FileSystemLoader(HERE / 'templates'), autoescape=True)
pages.globals['langs'] = problem.LANGS
pages.globals['kinds'] = {'problem': '题目', 'contest': '比赛', 'day': '比赛'}
pages.filters['ts'] = lambda t: time.strftime('%m-%d %H:%M:%S', time.localtime(t))
pages.filters['num'] = lambda x: '%g' % round(x, 2)
pages.filters['clock'] = lambda minutes: '%d:%02d' % divmod(round(minutes), 60)


def db(sql, *args):
	with closing(sqlite3.connect(db_path)) as conn, conn:
		conn.row_factory = sqlite3.Row
		cur = conn.execute(sql, args)
		return cur.fetchall() if cur.description else cur.lastrowid


def ident(s):
	"""A problem or contest id out of a URL."""
	return int(s) if s and s.isdecimal() else None


def scan():
	"""Added problems and contests: ({id: Problem}, {id: Contest}); a problem whose directory is gone is left out."""
	probs, contests = {}, {}
	for p in db('SELECT * FROM problems ORDER BY id'):
		conf = problem.load(Path(p['path']))
		if conf.get('folder') == 'problem':
			probs[p['id']] = problem.Problem(p['id'], Path(p['path']), conf)
	for c in db('SELECT * FROM contests ORDER BY id'):
		ids = [i for i in json.loads(c['problems']) if i in probs]
		contests[c['id']] = problem.Contest(c['id'], c['title'], c['duration'], ids, c['path'] is None)
	return probs, contests


def add(paths):
	"""Register the problems and contests found in some directories; returns the number of new problems."""
	new = 0
	for path in filter(None, paths):
		dirs, contests = problem.find(Path(path).resolve())
		for d in dirs:
			if not db('SELECT 1 FROM problems WHERE path=?', str(d)):
				db('INSERT INTO problems (path) VALUES (?)', str(d))
				new += 1
		for d, title, duration, inside in contests:  # adding a contest directory again refreshes it
			ids = [db('SELECT id FROM problems WHERE path=?', str(p))[0]['id'] for p in inside]
			db('''INSERT INTO contests (path, title, duration, problems) VALUES (?,?,?,?) ON CONFLICT (path) DO UPDATE
				SET title=excluded.title, duration=excluded.duration, problems=excluded.problems''', str(d), title, duration, json.dumps(ids))
	return new


def worker():
	while True:
		sid = jobs.get()
		try:
			sub = db('SELECT * FROM subs WHERE id=?', sid)[0]
			db("UPDATE subs SET status='Judging' WHERE id=?", sid)
			prob = scan()[0].get(sub['problem'])
			res = judge.judge(prob, sub['lang'], sub['code']) if prob else {'status': 'JE', 'score': 0, 'log': '题目不存在'}
		except Exception:
			res = {'status': 'JE', 'score': 0, 'log': traceback.format_exc()}
		db('UPDATE subs SET status=?, score=?, detail=? WHERE id=?', res['status'], res['score'], json.dumps(res), sid)


def meets(score, expected):
	"""Whether a score satisfies conf.yaml's `expected`: 100, '== 30', ['>= 20', '< 60']; None if unknown."""
	ops = {'==': operator.eq, '!=': operator.ne, '>=': operator.ge, '<=': operator.le, '>': operator.gt, '<': operator.lt}
	if expected is None or score is None:
		return None
	ok = True
	for cond in expected if isinstance(expected, list) else [expected]:
		m = re.fullmatch(r'\s*(==|!=|>=|<=|>|<)?\s*([\d.]+)\s*', str(cond))
		if not m:
			return None
		ok = ok and ops[m[1] or '=='](round(score, 6), float(m[2]))
	return ok


class Handler(BaseHTTPRequestHandler):
	def log_message(self, *args):
		pass

	def do_GET(self):
		try:
			self.dispatch()
		except Exception:
			self.send(500, traceback.format_exc())

	do_POST = do_GET

	def dispatch(self):
		# code submitted here gets executed: accept requests from this machine's own pages only
		host, origin = self.headers.get('Host', ''), self.headers.get('Origin')
		if host.rsplit(':', 1)[0] not in ('127.0.0.1', 'localhost') or (self.command == 'POST' and origin not in (None, 'http://' + host)):
			return self.send(403, 'forbidden')
		url = urlsplit(self.path)
		self.query = {k: v[-1] for k, v in parse_qs(url.query).items()}
		body = self.rfile.read(int(self.headers.get('Content-Length') or 0)).decode()
		self.form = parse_qs(body, keep_blank_values=True)
		self.post = self.command == 'POST'
		self.probs, self.contests = scan()
		self.active = next((r for r in db('SELECT * FROM runs WHERE end > ? ORDER BY id DESC', time.time()) if r['contest'] in self.contests), None)
		head, _, rest = unquote(url.path)[1:].partition('/')
		page = getattr(self, 'page_' + (head or 'index'), None)
		return page(rest) if page else self.send(404, 'not found')

	# responses

	def send(self, code, body, ctype='text/plain; charset=utf-8'):
		body = body.encode() if isinstance(body, str) else body
		self.send_response(code)
		self.send_header('Content-Type', ctype)
		self.send_header('Content-Length', str(len(body)))
		self.end_headers()
		self.wfile.write(body)

	def redirect(self, url):
		self.send_response(303)
		self.send_header('Location', quote(url, safe='/?=&'))
		self.end_headers()

	def html(self, template, crumbs=(), **ctx):
		active = self.active and {'end': self.active['end'], 'contest': self.contests[self.active['contest']]}
		self.send(200, pages.get_template(template).render(active=active, crumbs=crumbs, **ctx), 'text/html; charset=utf-8')

	def file(self, base, rel):
		path = (base / rel).resolve()
		if not path.is_file() or not path.is_relative_to(base.resolve()):
			return self.send(404, 'not found')
		ctype = mimetypes.guess_type(path.name)[0] or 'text/plain'
		self.send(200, path.read_bytes(), ctype + ('; charset=utf-8' if ctype.startswith('text/') else ''))

	# helpers

	def field(self, name, default=''):
		return self.form.get(name, [default])[-1]

	def in_contest(self, pid):
		return bool(self.active) and pid in self.contests[self.active['contest']].problems

	def crumbs(self, pid, run_id=None):
		"""Breadcrumbs [(title, url)] down to a problem, through the contest it is being solved in."""
		run = next(iter(db('SELECT * FROM runs WHERE id=?', run_id)), None)
		if run and run['contest'] in self.contests:
			contest, past = self.contests[run['contest']], not (self.active and self.active['id'] == run['id'])
		elif self.in_contest(pid):
			contest, past = self.contests[self.active['contest']], False
		else:  # the innermost contest directory it lives in
			contest, past = next((c for c in self.contests.values() if not c.custom and pid in c.problems), None), False
		out = [(contest.title, f'/c/{contest.key}' + (f'?run={run["id"]}' if past else ''))] if contest else []
		prob = self.probs.get(pid)
		return out + [(prob.title, f'/p/{pid}') if prob else (pid, None)]

	def rows(self, where='1', *args, limit=100):
		out = []
		for sub in db(f'SELECT * FROM subs WHERE {where} ORDER BY id DESC LIMIT {limit}', *args):
			sub = dict(sub)
			sub['pending'] = sub['status'] in PENDING
			sub['title'] = getattr(self.probs.get(sub['problem']), 'title', sub['problem'])
			sub['expected'] = json.loads(sub['expected'])
			sub['meets'] = None if sub['pending'] else meets(sub['score'], sub['expected'])
			out.append(sub)
		return out

	def submit(self, pid, lang, code, label=None, expected=None):
		run = self.active['id'] if self.in_contest(pid) else None
		sid = db('INSERT INTO subs (problem, lang, code, label, expected, time, run, status) VALUES (?,?,?,?,?,?,?,?)',
			pid, lang, code, label, json.dumps(expected), time.time(), run, 'Waiting')
		jobs.put(sid)
		return sid

	def standings(self, run, contest):
		"""[(problem, score, submissions)] of a run; the score is None while unknown."""
		out = []
		for pid in contest.problems:
			subs = db('SELECT status, detail FROM subs WHERE run=? AND problem=? ORDER BY id', run['id'], pid)
			# like CMS: take each subtask's best score over all submissions, then sum them
			best = {}
			for s in subs:
				for i, st in enumerate(json.loads(s['detail'] or '{}').get('subtasks', [])):
					best[i] = max(best.get(i, 0), st.get('got', 0))
			score = sum(best.values())
			if any(s['status'] in PENDING for s in subs):
				score = None
			out.append((self.probs[pid], score, len(subs)))
		return out

	# pages

	def page_index(self, rest):
		self.html('index.html', probs=self.probs.values(), contests=self.contests.values(), added=self.query.get('added'))

	def page_add(self, rest):
		global browse
		if self.post:
			return self.redirect(f'/?added={add(self.form.get("path", []))}')
		d = Path(self.query.get('dir') or browse).expanduser().resolve()
		try:
			subs = sorted((p for p in d.iterdir() if p.is_dir() and not p.name.startswith('.')), key=lambda p: problem.natural(p.name.lower()))
			browse = d
		except OSError:
			subs = None
		self.html('add.html', crumbs=[('添加题目', '/add')], dir=d, kind=problem.load(d).get('folder'),
			dirs=subs and [(p, problem.load(p).get('folder')) for p in subs])

	def page_remove(self, pid):
		if self.post and ident(pid) in self.probs:  # submissions and contests keep their ids; the latter skip the missing problem
			db('DELETE FROM problems WHERE id=?', ident(pid))
		self.redirect('/')

	def page_static(self, rest):
		self.file(HERE / 'static', rest)

	def page_file(self, rest):
		pid, _, sub = rest.partition('/')
		prob = self.probs.get(ident(pid))
		if prob and sub.startswith(('down/', 'statement/', 'solution/')):
			return self.file(prob.path, sub)
		self.send(404, 'not found')

	def page_p(self, pid):
		prob = self.probs.get(ident(pid))
		if not prob:
			return self.send(404, 'not found')
		pid = prob.id
		contest = self.in_contest(pid)
		if self.post:
			if 'path' in self.form and not contest:  # programs registered in conf.yaml
				sids = [self.submit(pid, s['lang'], (prob.path / s['path']).read_text('utf-8', 'replace'), s['label'], s['expected'])
					for s in prob.solutions() if s['lang'] and self.field('path') in ('*', s['path'])]
				return self.redirect(f'/s/{sids[0]}' if len(sids) == 1 else f'/s?p={pid}')
			lang, code = self.field('lang'), self.field('code').replace('\r\n', '\n')
			if lang not in problem.LANGS or not code.strip():
				return self.redirect(f'/p/{pid}')
			return self.redirect(f'/s/{self.submit(pid, lang, code)}')
		tab = 'solution' if self.query.get('tab') == 'solution' and not contest else 'statement'
		self.html('problem.html', crumbs=self.crumbs(pid), p=prob, tab=tab, body=prob.render(tab), contest=contest,
			has_solution=bool(prob.document('solution')), solutions=prob.solutions(), downloads=prob.downloads(),
			subs=self.rows('problem=?', pid, limit=5))

	def page_s(self, rest):
		if not rest:
			pid = ident(self.query.get('p'))
			subs = self.rows('problem=?', pid) if pid else self.rows()
			crumbs = self.crumbs(pid) if pid else []
			return self.html('subs.html', crumbs=crumbs + [('提交记录', '/s' + (f'?p={pid}' if pid else ''))], subs=subs,
				refresh=any(s['pending'] for s in subs))
		subs = self.rows('id=?', rest)
		if not subs:
			return self.send(404, 'not found')
		sub = subs[0]
		detail = json.loads(sub['detail'] or '{}')
		crumbs = self.crumbs(sub['problem'], sub['run']) + [('提交记录', f'/s?p={sub["problem"]}'), (f'#{sub["id"]}', f'/s/{sub["id"]}')]
		self.html('sub.html', crumbs=crumbs, sub=sub, d=detail, refresh=sub['pending'])

	def page_contests(self, rest):
		ids = [i for i in map(ident, self.form.get('problem', [])) if i in self.probs]
		try:
			duration = float(self.field('duration'))
		except ValueError:
			duration = 0
		if not (self.post and ids and duration > 0):
			return self.redirect('/')
		cid = db('INSERT INTO contests (title, duration, problems) VALUES (?,?,?)',
			self.field('title').strip() or '自定义比赛', duration, json.dumps(ids))
		self.redirect(f'/c/{cid}')

	def page_c(self, key):
		contest = self.contests.get(ident(key))
		if not contest:
			return self.send(404, 'not found')
		key = contest.key
		mine = self.active and self.active['contest'] == key
		if self.post:
			action, now = self.field('action'), time.time()
			if action == 'start' and not self.active:
				db('INSERT INTO runs (contest, start, end) VALUES (?,?,?)', key, now, now + contest.duration * 60)
			elif action == 'end' and mine:
				db('UPDATE runs SET end=? WHERE id=?', now, self.active['id'])
			elif action == 'delete' and not mine:
				db('DELETE FROM contests WHERE id=?', key)
				db('DELETE FROM runs WHERE contest=?', key)
				return self.redirect('/')
			return self.redirect(f'/c/{key}')
		runs = db('SELECT * FROM runs WHERE contest=? ORDER BY id DESC', key)
		run = next((r for r in runs if str(r['id']) == self.query.get('run')), self.active if mine else None)
		running = bool(run) and mine and run['id'] == self.active['id']
		table = self.standings(run, contest) if run else [(self.probs[pid], None, 0) for pid in contest.problems]
		history = [(r, sum(score or 0 for _, score, _ in self.standings(r, contest))) for r in runs if not (mine and r['id'] == self.active['id'])]
		crumbs = [(contest.title, f'/c/{key}')]
		if run and not running:
			crumbs.append((f'参赛记录 {pages.filters["ts"](run["start"])}', f'/c/{key}?run={run["id"]}'))
		self.html('contest.html', crumbs=crumbs, c=contest, run=run, running=running, table=table,
			history=history, subs=self.rows('run=?', run['id']) if run else [],
			refresh=bool(run) and not running and any(score is None for _, score, _ in table))


def serve(port):
	db_path.parent.mkdir(parents=True, exist_ok=True)
	with closing(sqlite3.connect(db_path)) as conn:
		conn.executescript(SCHEMA)
	for sub in db('SELECT id FROM subs WHERE status IN (?,?) ORDER BY id', *PENDING):  # interrupted by the last shutdown
		jobs.put(sub['id'])
	threading.Thread(target=worker, daemon=True).start()
	return ThreadingHTTPServer(('127.0.0.1', port), Handler)
