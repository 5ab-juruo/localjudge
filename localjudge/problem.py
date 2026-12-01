"""Problem directories (tuack layout, see format.md): discovery, test data and statement rendering."""
import html
import json
import re
import textwrap
from pathlib import Path
from types import SimpleNamespace

import jinja2
import yaml
from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin

LANGS = {'cpp': 'C++', 'py': 'Python'}
EXTS = {'.cpp': 'cpp', '.cc': 'cpp', '.cxx': 'cpp', '.py': 'py'}

SECTIONS = {
	'background': '题目背景', 'description': '题目描述', 'input format': '输入格式', 'output format': '输出格式',
	'sample': '样例', 'sample input': '样例输入', 'sample output': '样例输出', 'sample explanation': '样例解释',
	'subtasks': '子任务', 'constraints': '数据范围', 'scoring': '评分方式', 'hint': '提示',
}
BLOCKS = ['title', 'input_file', 'output_file', 'sample_text', 'sample_file', 'title_sample_description']

md = MarkdownIt('commonmark', {'html': True}).enable('table').use(dollarmath_plugin, allow_space=True, allow_digits=True, double_inline=True)
env = jinja2.Environment()


def hn(n):
	"""Human readable number in TeX: 200000 -> 2 \\times 10^{5}."""
	n = int(n)
	s = str(abs(n))
	m = s.rstrip('0')
	e = len(s) - len(m)
	if e >= 4 and len(m) <= 2:
		s = ('' if m == '1' else m + r' \times ') + '10^{%d}' % e
	elif len(s) > 4:
		s = re.sub(r'(?<=\d)(?=(\d{3})+$)', r'\\,', s)
	return ('-' if n < 0 else '') + s


class Num(int):
	def hn(self):
		return hn(self)


def wrap(x):
	if isinstance(x, dict):
		return {k: wrap(v) for k, v in x.items()}
	if isinstance(x, list):
		return [wrap(v) for v in x]
	if isinstance(x, int) and not isinstance(x, bool):
		return Num(x)
	return x


def natural(s):
	return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', s)]


def title_of(conf, default):
	t = conf.get('title') or default
	return str(t.get('zh-cn') or next(iter(t.values()), default) if isinstance(t, dict) else t)


class no_merge:
	"""A table cell that is never merged with its neighbours."""
	def __init__(self, value):
		self.value = value

	def __str__(self):
		return str(self.value)


def table(rows, merge=True):
	"""A 2D list as an HTML table; a cell that is None or (with merge) equal to the cell above is merged into it."""
	rows = [list(row) for row in rows]
	joined = [[False] * len(row) for row in rows]
	for i in range(1, len(rows)):
		for j, cell in enumerate(rows[i]):
			if j >= len(rows[i - 1]):
				continue
			above = rows[i - 1][j]
			if cell is None:
				rows[i][j] = above
				joined[i][j] = True
			elif merge and i > 1 and not isinstance(cell, no_merge) and not isinstance(above, no_merge):
				joined[i][j] = cell == above
	out = ['<table>']
	for i, row in enumerate(rows):
		out.append('<tr>')
		for j, cell in enumerate(row):
			if joined[i][j]:
				continue
			span = 1
			while i + span < len(rows) and j < len(rows[i + span]) and joined[i + span][j]:
				span += 1
			tag = 'td' if i else 'th'
			out.append(f'<{tag} rowspan="{span}">{md.renderInline(str(cell))}</{tag}>')
		out.append('</tr>')
	return '\n\n' + ''.join(out) + '</table>\n\n'


class Contest:
	def __init__(self, key, title, duration, problems, custom):
		self.key, self.title, self.duration, self.problems, self.custom = key, title, duration, problems, custom


class Problem:
	def __init__(self, id, path, conf):
		self.id, self.path, self.conf = id, path, conf
		self.name = str(conf.get('name') or path.name)
		self.title = title_of(conf, self.name)
		self.time_limit = float(conf.get('time limit') or 1)
		mem = re.match(r'([\d.]+)\s*(\w*)', str(conf.get('memory limit') or 512))
		self.memory_limit = float(mem[1]) * (1024 if mem[2].upper().startswith('G') else 1)  # MiB
		self.grader = self._file('data', f'{self.name}_grader.cpp') or self._file('data', 'grader.cpp')
		self.checker = self._file('data', f'{self.name}_checker.cpp')
		# CMS Communication: data/manager.cpp, data/stub.cpp and the task type parameters
		self.type = str(conf.get('type') or 'program')
		self.manager = self._file('data', 'manager.cpp')
		self.stub = self._file('data', 'stub.cpp')
		self.processes = max(1, int(conf.get('num processes') or 2))
		self.std_io = conf.get('user io') == 'std_io'

	def _file(self, *parts):
		p = self.path.joinpath(*parts)
		return p if p.is_file() else None

	def subtasks(self):
		"""[{score, tests}], and whether the problem has no real subtasks (every test scores on its own)."""
		data = self.path / 'data'
		names = sorted((p.stem for p in data.glob('*.in')), key=natural)
		if self.conf.get('subtasks'):
			return [{'score': st.get('score', 0), 'tests': [n for n in names if re.search(str(st['regex']), n)]}
				for st in self.conf['subtasks']], False
		return [{'score': 100 / len(names), 'tests': [n]} for n in names], True

	def solutions(self):
		"""Programs registered in conf.yaml `users`: [{label, path, expected, lang}]."""
		out = []
		for user, progs in (self.conf.get('users') or {}).items():
			for name, prog in (progs or {}).items():
				prog = prog if isinstance(prog, dict) else {'path': prog}
				path = str(prog.get('path', ''))
				if self._file(path):
					out.append({'label': f'{user}/{name}', 'path': path, 'expected': prog.get('expected'), 'lang': EXTS.get(Path(path).suffix)})
		return out

	def downloads(self):
		down = self.path / 'down'
		return sorted((p.relative_to(down).as_posix() for p in down.rglob('*') if p.is_file()), key=natural)

	def document(self, kind):
		"""Path of statement/ or solution/ markdown, preferring zh-cn."""
		files = sorted((self.path / kind).glob('*.md'), key=lambda p: (p.stem != 'zh-cn', p.name))
		return files[0] if files else None

	def render(self, kind='statement'):
		try:
			return self._render(self.document(kind))
		except Exception as e:
			return f'<pre class="log">题面渲染失败：{html.escape(f"{type(e).__name__}: {e}")}</pre>'

	def _render(self, doc):
		prob = wrap(self.conf)
		tl = SimpleNamespace(hn=hn)
		sample = [0]

		def s(key, n=None):
			if key == 'sample':
				sample[0] = n or sample[0] + 1
			return f'## {SECTIONS.get(key, key)}' + (f' {n}' if n else '')

		def sample_text():
			parts = []
			for title, ext in (('样例输入', 'in'), ('样例输出', 'ans')):
				text = (self.path / 'down' / f'{sample[0]}.{ext}').read_text('utf-8', 'replace').rstrip('\n')
				parts.append(f'### {title}\n\n````text\n{text}\n````')
			return '\n\n'.join(parts)

		def sample_file():
			link = lambda ext: f'[`{self.name}/{sample[0]}.{ext}`](/file/{self.id}/down/{sample[0]}.{ext})'
			return f'见下发文件 {link("in")} 与 {link("ans")}。'

		def tbl(name, width=None, merge=True, **options):
			base = self.path / 'tables' / name
			if base.with_suffix('.json').is_file():
				return table(json.loads(base.with_suffix('.json').read_text('utf-8')), merge)
			scope = {'prob': prob, 'args': prob.get('args', {}), 'tl': tl, 'no_merge': no_merge}
			exec('def _table():\n' + textwrap.indent(base.with_suffix('.pyinc').read_text('utf-8'), '\t'), scope)
			return table(scope['_table'](), merge)

		blocks = SimpleNamespace(
			title=lambda: '',  # the page already has a heading
			input_file=lambda: f'从文件 `{self.name}.in` 或标准输入读入数据。',
			output_file=lambda: f'输出到文件 `{self.name}.out` 或标准输出。',
			sample_text=sample_text, sample_file=sample_file,
			title_sample_description=lambda: f'### 样例{f" {sample[0]} " if sample[0] else ""}解释',
		)
		# tuack statements call these as blocks of a base template: {{ self.sample_text() }}
		source = '{% if false %}' + ''.join('{%% block %s %%}{{ _blocks.%s() }}{%% endblock %%}' % (b, b) for b in BLOCKS) + '{% endif %}'
		text = env.from_string(source + doc.read_text('utf-8')).render(
			prob=prob, args=prob.get('args', {}), tl=tl, s=s, tbl=tbl, _blocks=blocks,
			img=lambda path, *a, **k: f'![]({path})')
		res = f'/file/{self.id}/{doc.parent.name}/'
		return re.sub(r'(<img[^>]* src=")(?![a-z]+:|/)', lambda m: m[1] + res, md.render(text))


def load(d):
	try:
		conf = yaml.safe_load((d / 'conf.yaml').read_text('utf-8'))
		return conf if isinstance(conf, dict) else {}
	except (OSError, ValueError, yaml.YAMLError):
		return {}


def find(root):
	"""Problems and contests in root or below: ([problem dir], [(contest dir, title, duration, [problem dir])])."""
	problems, contests = [], []

	def visit(d):
		conf = load(d)
		kind = conf.get('folder')
		if kind == 'problem':
			problems.append(d)
			return [d]
		try:
			subs = [d / str(s) for s in conf['subdir']] if conf.get('subdir') else sorted(p for p in d.iterdir() if not p.name.startswith('.'))
		except OSError:  # unreadable
			return []
		direct = [visit(s) for s in subs if s.is_dir() and not s.is_symlink()]
		dirs = [p for found in direct for p in found]
		if kind in ('contest', 'day') and dirs:
			contests.append((d, title_of(conf, d.name), float(conf.get('duration') or 300), dirs))
		return dirs

	visit(root)
	return problems, contests
