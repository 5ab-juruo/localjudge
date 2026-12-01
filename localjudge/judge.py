"""Compile and run a submission against a problem's test data."""
import ctypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

WINDOWS = os.name == 'nt'
CXX = os.environ.get('CXX', 'g++')
TESTLIB = Path(__file__).resolve().parent.parent / 'var' / 'testlib.h'
TESTLIB_URL = 'https://raw.githubusercontent.com/MikeMirzayanov/testlib/master/testlib.h'
RSS_UNIT = 2 ** 20 if sys.platform == 'darwin' else 2 ** 10  # ru_maxrss -> MiB

# deep recursion should hit the memory limit, not the stack limit
if WINDOWS:
	import _winapi
	STACK = ['-Wl,--stack,536870912']
elif sys.platform == 'darwin':  # cannot be raised with setrlimit
	STACK = ['-Wl,-stack_size,0x20000000']
else:
	import resource
	STACK = []
	try:
		resource.setrlimit(resource.RLIMIT_STACK, (resource.getrlimit(resource.RLIMIT_STACK)[1],) * 2)
	except (ValueError, OSError):
		pass

TYPES = ('program', 'communication')
_cache = tempfile.TemporaryDirectory()
_checkers = {}  # source -> (mtime, binary)


def gxx(args):
	p = subprocess.run([CXX, *map(str, args)], capture_output=True, text=True, errors='replace')
	return p.returncode == 0, p.stderr[:10000]


def build(prob, lang, code, work):
	"""Returns (command to run or None, compiler output)."""
	src = work / f'sol.{lang}'
	src.write_text(code, 'utf-8')
	if lang == 'py':
		if prob.type == 'communication' and prob.stub:
			return None, f'本题的程序需要与 data/{prob.stub.name} 一起编译，只支持 C++'
		return [sys.executable, str(src)], ''
	flags = ['-std=c++14', '-O2', *str((prob.conf.get('compile') or {}).get('cpp', '')).split()]
	if sys.platform == 'darwin':  # has no static libc
		flags = [f for f in flags if f != '-static']
	link = prob.stub if prob.type == 'communication' else prob.grader
	extra = [link, '-I', link.parent] if link else []
	ok, log = gxx([*flags, *STACK, src, *extra, '-o', work / 'sol.exe'])
	return ([str(work / 'sol.exe')] if ok else None), log


def testlib(src, out):
	"""Compile a generator, validator or checker, which may #include "testlib.h"."""
	inc = ['-I', TESTLIB.parent] if TESTLIB.is_file() else []
	return gxx(['-std=c++17', '-O2', *inc, src, '-o', out])


def checker(src):
	"""The cached binary of a checker or manager: (binary or None, compiler output)."""
	mtime = src.stat().st_mtime
	if _checkers.get(src, (None,))[0] != mtime:
		out = Path(_cache.name) / f'chk{len(_checkers)}.exe'
		ok, log = testlib(src, out)
		if not ok:
			return None, log
		_checkers[src] = (mtime, out)
	return _checkers[src][1], ''


class MemoryCounters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS
	_fields_ = [('cb', ctypes.c_uint32), ('PageFaultCount', ctypes.c_uint32), ('PeakWorkingSetSize', ctypes.c_size_t),
		('rest', ctypes.c_size_t * 7)]


def usage(handle):
	"""Windows: (cpu seconds, peak memory in MiB) of a finished process."""
	kernel32, handle = ctypes.windll.kernel32, ctypes.c_void_p(int(handle))
	times = (ctypes.c_uint64 * 4)()  # creation, exit, kernel, user; in 100 ns
	kernel32.GetProcessTimes(handle, *(ctypes.byref(times, 8 * i) for i in range(4)))
	mem = MemoryCounters()
	kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(mem), ctypes.sizeof(mem))
	return (times[2] + times[3]) / 1e7, mem.PeakWorkingSetSize / 2 ** 20


def wait(p):
	"""Returns (exit code, cpu seconds, peak memory in MiB) of a process once it has exited."""
	if WINDOWS:
		p.wait()
		return (p.returncode, *usage(p._handle))
	_, status, ru = os.wait4(p.pid, 0)
	p.returncode = os.waitstatus_to_exitcode(status)
	return p.returncode, ru.ru_utime + ru.ru_stime, ru.ru_maxrss / RSS_UNIT


def run(cmd, cwd, stdin, stdout, time_limit):
	"""Returns (exit code, cpu seconds, peak memory in MiB, killed on wall clock timeout)."""
	with open(stdin, 'rb') as i, open(stdout, 'wb') as o:
		p = subprocess.Popen(cmd, cwd=cwd, stdin=i, stdout=o, stderr=subprocess.DEVNULL)
	killed = []
	timer = threading.Timer(time_limit * 2 + 1, lambda: (killed.append(1), p.kill()))
	timer.start()
	code, cpu, mem = wait(p)
	timer.cancel()
	return code, cpu, mem, bool(killed)


def relay(src, dst):
	"""Windows: copy a named pipe into another one, until either client has gone."""
	try:
		for pipe in (src, dst):
			try:
				_winapi.ConnectNamedPipe(pipe)
			except OSError as e:
				if e.winerror != 535:  # ERROR_PIPE_CONNECTED: the client was there first
					raise
		while True:
			_winapi.WriteFile(dst, _winapi.ReadFile(src, 65536)[0])
	except OSError:
		pass
	finally:
		_winapi.CloseHandle(src)
		_winapi.CloseHandle(dst)


def link(cwd, k):
	"""Two FIFOs between the manager and instance k of the program. Returns (the manager's paths: from the program, to the
	program; the program's paths: from the manager, to the manager; what to call once the program has exited; the same
	for the manager; threads to join): whoever is left then sees the end of its FIFO instead of waiting forever."""
	if not WINDOWS:
		to_m, to_u = cwd / f'u{k}_to_m', cwd / f'm_to_u{k}'
		for f in (to_m, to_u):
			f.unlink(missing_ok=True)
			os.mkfifo(f)
		# we hold both ends of each FIFO, so that opening one never blocks, even when the other side has died
		held = [os.open(f, os.O_RDWR) for f in (to_m, to_u)]

		def release():
			while held:
				os.close(held.pop())

		return (to_m, to_u), (to_u, to_m), release, release, []
	# a named pipe only connects a program to us: a FIFO is two of them, and a thread copying one into the other
	u_out, m_in, m_out, u_in = (rf'\\.\pipe\localjudge-{os.getpid()}-{cwd.name}-{k}-{end}' for end in ('u_out', 'm_in', 'm_out', 'u_in'))
	pipe = lambda name, access: _winapi.CreateNamedPipe(name, access, 0, 1, 65536, 65536, 0, _winapi.NULL)
	threads = [threading.Thread(target=relay, args=(pipe(src, 1), pipe(dst, 2)))  # PIPE_ACCESS_INBOUND, PIPE_ACCESS_OUTBOUND
		for src, dst in ((u_out, m_in), (m_out, u_in))]
	for t in threads:
		t.start()

	def gone(*ends):  # a pipe its program never opened is opened and closed here; this fails on the others
		for name, mode in ends:
			try:
				open(name, mode).close()
			except OSError:
				pass

	return (m_in, m_out), (u_in, u_out), lambda: gone((u_in, 'rb'), (u_out, 'wb')), lambda: gone((m_in, 'rb'), (m_out, 'wb')), threads


def communicate(cmd, mgr, cwd, stdin, n, std_io, time_limit):
	"""CMS Communication: the manager reads the input and talks to n instances of the program through FIFOs.
	Returns ([(exit code, cpu seconds, peak memory in MiB) of each instance], killed on wall clock timeout,
	manager exit code, manager stdout, manager stderr)."""
	links = [link(cwd, k) for k in range(n)]
	with open(stdin, 'rb') as i, open(cwd / 'manager.out', 'wb') as o, open(cwd / 'manager.err', 'wb') as e:
		manager = subprocess.Popen([str(mgr), *(str(f) for l in links for f in l[0])], cwd=cwd, stdin=i, stdout=o, stderr=e)
	users = []
	for k, (_, (from_m, to_m), *_) in enumerate(links):
		index = [str(k)] if n > 1 else []
		if std_io:
			with open(from_m, 'rb') as i, open(to_m, 'wb') as o:
				users.append(subprocess.Popen(cmd + index, cwd=cwd, stdin=i, stdout=o, stderr=subprocess.DEVNULL))
		else:
			users.append(subprocess.Popen([*cmd, str(from_m), str(to_m), *index], cwd=cwd,
				stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
	killed = []
	timer = threading.Timer(n * (time_limit * 2 + 1), lambda: (killed.append(1), [p.kill() for p in [*users, manager]]))
	timer.start()
	results = [None] * n

	def reap(k):
		results[k] = wait(users[k])
		links[k][2]()

	threads = [threading.Thread(target=reap, args=(k,)) for k in range(n)]
	for t in threads:
		t.start()
	code = wait(manager)[0]
	for l in links:
		l[3]()
	for t in threads + [t for l in links for t in l[4]]:
		t.join()
	timer.cancel()
	read = lambda name: (cwd / name).read_text('utf-8', 'replace').strip()
	return results, bool(killed), code, read('manager.out'), read('manager.err')


def same(a, b):
	"""Default checker: ignore trailing whitespace on each line and trailing blank lines."""
	lines = lambda p: [l.rstrip() for l in p.read_text('utf-8', 'replace').rstrip().split('\n')]
	return lines(a) == lines(b)


def crashed(code):
	return f'exit code {code if code < 256 else hex(code)}' if code > 0 else f'signal {-code}'


def run_communication(prob, cmd, mgr, work, name):
	# the input stays out of the working directory: only the manager gets to read it
	results, killed, code, out, err = communicate(cmd, mgr, work, prob.path / 'data' / f'{name}.in',
		prob.processes, prob.std_io, prob.time_limit)
	cpu, mem = sum(r[1] for r in results), max(r[2] for r in results)  # like CMS: total time, largest memory
	ratio, msg = 0, ''
	if killed or cpu > prob.time_limit:
		verdict = 'TLE'
	elif mem > prob.memory_limit:
		verdict = 'MLE'
	elif any(r[0] for r in results):
		verdict, msg = 'RE', crashed(next(r[0] for r in results if r[0]))
	else:
		try:  # the manager prints a score in [0, 1] to stdout and a message to stderr
			ratio = float(out.split()[0])
			if code or not 0 <= ratio <= 1:
				raise ValueError
			verdict, msg = 'AC' if ratio == 1 else 'PC' if ratio else 'WA', err[:200]
		except (ValueError, IndexError):
			ratio, verdict, msg = 0, 'JE', f'manager 出错（{crashed(code) if code else "输出的不是 [0, 1] 内的得分"}）：{(err or out)[:200]}'
	return {'verdict': verdict, 'ratio': ratio, 'time': round(cpu, 3), 'mem': round(mem, 1), 'msg': msg}


def run_test(prob, cmd, chk, work, name):
	fin, fout, stdout = work / f'{prob.name}.in', work / f'{prob.name}.out', work / 'stdout'
	ans = prob.path / 'data' / f'{name}.ans'
	shutil.copyfile(prob.path / 'data' / f'{name}.in', fin)
	fout.unlink(missing_ok=True)
	code, cpu, mem, killed = run(cmd, work, fin, stdout, prob.time_limit)
	ratio, msg = 0, ''
	if killed or cpu > prob.time_limit:
		verdict = 'TLE'
	elif mem > prob.memory_limit:
		verdict = 'MLE'
	elif code:
		verdict, msg = 'RE', crashed(code)
	else:
		out = fout if fout.exists() else stdout  # file I/O or standard I/O, whichever was used
		if chk:
			if not ans.is_file():
				ans = work / 'empty.ans'
				ans.write_bytes(b'')
			p = subprocess.run([chk, fin, out, ans], capture_output=True, text=True, errors='replace')
			msg = p.stderr.strip()[:200]
			if p.returncode == 0:
				ratio = 1
			elif p.returncode == 7 and (m := re.search(r'\d+(\.\d+)?', msg)):  # testlib quitp
				ratio = min(1, float(m[0]) if float(m[0]) <= 1 else float(m[0]) / 100)
		else:
			ratio = int(same(out, ans))
		verdict = 'AC' if ratio == 1 else 'PC' if ratio else 'WA'
	return {'verdict': verdict, 'ratio': ratio, 'time': round(cpu, 3), 'mem': round(mem, 1), 'msg': msg}


def judge(prob, lang, code):
	if prob.type not in TYPES:
		return {'status': 'JE', 'score': 0, 'log': f'不支持的题目类型 {prob.type}（conf.yaml 的 type 只支持 {"、".join(TYPES)}）'}
	communication = prob.type == 'communication'
	if communication and not prob.manager:
		return {'status': 'JE', 'score': 0, 'log': '通信题没有 manager（data/manager.cpp）'}
	subtasks, flat = prob.subtasks()
	if not any(st['tests'] for st in subtasks):
		return {'status': 'JE', 'score': 0, 'log': '没有测试数据'}
	if not communication and not prob.checker:  # only a checker can do without the answer files
		missing = sorted({n for st in subtasks for n in st['tests'] if not (prob.path / 'data' / f'{n}.ans').is_file()})
		if missing:
			return {'status': 'JE', 'score': 0, 'log': f'{len(missing)} 个测试点没有 .ans 文件（{", ".join(missing[:5])}{" 等" if len(missing) > 5 else ""}），'
				f'且题目没有 checker（data/{prob.name}_checker.cpp），无法判断输出是否正确'}
	with tempfile.TemporaryDirectory() as tmp:
		work = Path(tmp)
		cmd, log = build(prob, lang, code, work)
		if not cmd:
			return {'status': 'CE', 'score': 0, 'log': log}
		chk = None
		if communication:
			chk, chklog = checker(prob.manager)
			if not chk:
				return {'status': 'JE', 'score': 0, 'log': 'manager 编译失败：\n' + chklog}
		elif prob.checker:
			chk, chklog = checker(prob.checker)
			if not chk:
				return {'status': 'JE', 'score': 0, 'log': 'checker 编译失败：\n' + chklog}
		tests = {}
		for st in subtasks:  # a subtask scores its worst test, and stops at the first failed one
			ratio = 1 if st['tests'] else 0
			for name in st['tests']:
				if name not in tests:
					tests[name] = (run_communication if communication else run_test)(prob, cmd, chk, work, name)
				ratio = min(ratio, tests[name]['ratio'])
				if not ratio:
					break
			st['got'] = st['score'] * ratio
	bad = [tests[n]['verdict'] for st in subtasks for n in st['tests'] if n in tests and tests[n]['verdict'] != 'AC']
	return {'status': bad[0] if bad else 'AC', 'score': sum(st['got'] for st in subtasks), 'log': log,
		'flat': flat, 'subtasks': subtasks, 'tests': tests}
