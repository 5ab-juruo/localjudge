// math: markdown leaves TeX in .math elements
if (window.katex)
	for (const e of document.querySelectorAll('.math'))
		katex.render(e.textContent, e, {displayMode: e.classList.contains('block'), throwOnError: false});

// contest countdown
const clocks = document.querySelectorAll('[data-end]');
function tick() {
	for (const e of clocks) {
		const left = Math.ceil(e.dataset.end - Date.now() / 1000);
		if (left <= 0) return location.reload();
		const pad = x => String(x).padStart(2, '0');
		e.textContent = `${Math.floor(left / 3600)}:${pad(Math.floor(left / 60) % 60)}:${pad(left % 60)}`;
	}
}
if (clocks.length) { tick(); setInterval(tick, 1000); }

// submit a file: load it into the code box
const pick = document.getElementById('pick');
if (pick) pick.onchange = async () => {
	const file = pick.files[0], form = pick.form;
	if (!file) return;
	form.code.value = await file.text();
	form.lang.value = file.name.endsWith('.py') ? 'py' : 'cpp';
};
