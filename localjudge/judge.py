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
		return [sys.executable, str(src)], ''
	flags = ['-std=c++14', '-O2', *str((prob.conf.get('compile') or {}).get('cpp', '')).split()]
	extra = [prob.grader, '-I', prob.grader.parent] if prob.grader else []
	ok, log = gxx([*flags, *STACK, src, *extra, '-o', work / 'sol.exe'])
	return ([str(work / 'sol.exe')] if ok else None), log


def testlib(src, out):
	"""Compile a generator, validator or checker, which may #include "testlib.h"."""
	inc = ['-I', TESTLIB.parent] if TESTLIB.is_file() else []
	return gxx(['-std=c++17', '-O2', *inc, src, '-o', out])


def checker(src):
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


def run(cmd, cwd, stdin, stdout, time_limit):
	"""Returns (exit code, cpu seconds, peak memory in MiB, killed on wall clock timeout)."""
	with open(stdin, 'rb') as i, open(stdout, 'wb') as o:
		p = subprocess.Popen(cmd, cwd=cwd, stdin=i, stdout=o, stderr=subprocess.DEVNULL)
	killed = []
	timer = threading.Timer(time_limit * 2 + 1, lambda: (killed.append(1), p.kill()))
	timer.start()
	if WINDOWS:
		p.wait()
		cpu, mem = usage(p._handle)
	else:
		_, status, ru = os.wait4(p.pid, 0)
		p.returncode = os.waitstatus_to_exitcode(status)
		cpu, mem = ru.ru_utime + ru.ru_stime, ru.ru_maxrss / RSS_UNIT
	timer.cancel()
	return p.returncode, cpu, mem, bool(killed)


def same(a, b):
	"""Default checker: ignore trailing whitespace on each line and trailing blank lines."""
	lines = lambda p: [l.rstrip() for l in p.read_text('utf-8', 'replace').rstrip().split('\n')]
	return lines(a) == lines(b)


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
		verdict, msg = 'RE', f'exit code {code if code < 256 else hex(code)}' if code > 0 else f'signal {-code}'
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
	subtasks, flat = prob.subtasks()
	if not any(st['tests'] for st in subtasks):
		return {'status': 'JE', 'score': 0, 'log': '没有测试数据'}
	if not prob.checker:  # only a checker can do without the answer files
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
		if prob.checker:
			chk, chklog = checker(prob.checker)
			if not chk:
				return {'status': 'JE', 'score': 0, 'log': 'checker 编译失败：\n' + chklog}
		tests = {}
		for st in subtasks:  # a subtask scores its worst test, and stops at the first failed one
			ratio = 1 if st['tests'] else 0
			for name in st['tests']:
				if name not in tests:
					tests[name] = run_test(prob, cmd, chk, work, name)
				ratio = min(ratio, tests[name]['ratio'])
				if not ratio:
					break
			st['got'] = st['score'] * ratio
	bad = [tests[n]['verdict'] for st in subtasks for n in st['tests'] if n in tests and tests[n]['verdict'] != 'AC']
	return {'status': bad[0] if bad else 'AC', 'score': sum(st['got'] for st in subtasks), 'log': log,
		'flat': flat, 'subtasks': subtasks, 'tests': tests}
