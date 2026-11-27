import argparse
import sys
import webbrowser

try:
	import web
except ImportError as e:
	sys.exit(f'localjudge: {e}; run: pip install -r requirements.txt')

parser = argparse.ArgumentParser(prog='lj', description='A local online judge for tuack problem directories.')
parser.add_argument('-p', '--port', type=int, default=2357)
parser.add_argument('-n', '--no-browser', action='store_true', help='do not open the browser')
args = parser.parse_args()

try:
	server = web.serve(args.port)
except OSError as e:
	sys.exit(f'localjudge: cannot listen on port {args.port}: {e}')
if not web.judge.TESTLIB.is_file():
	print(f'localjudge: warning: {web.judge.TESTLIB} not found, programs using testlib.h will not compile; download it from\n'
		f'  {web.judge.TESTLIB_URL}\nand save it there', file=sys.stderr)
url = f'http://127.0.0.1:{args.port}/'
print(f'localjudge: serving at {url} (Ctrl-C to stop)')
if not args.no_browser:
	webbrowser.open(url)
try:
	server.serve_forever()
except KeyboardInterrupt:
	pass
