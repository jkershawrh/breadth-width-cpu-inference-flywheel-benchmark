/* Benchmark the exact stock exercises through a live learner's Terminal. */
const fs = require('node:fs');
const { performance } = require('node:perf_hooks');
const { chromium } = require('playwright');

const fixtures = ['compare_stock_snapshots.py', 'summarize_stock_by_location.py',
  'snapshots.json', 'snapshots-duplicate.json'];

async function benchmark(origin, catalog, attachments) {
  if (!/^stock-snapshot-lab-[a-f0-9]{32}$/.test(catalog) ||
      fixtures.some(name => !/^[a-f0-9]{64}$/.test(attachments[name] || ''))) {
    throw new Error('The benchmark requires the reviewed stock catalog and exercise digests.');
  }
  const started = performance.now();
  const elapsed = () => Math.round(performance.now() - started);
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    let output = '';
    let terminalSockets = 0;
    const watchTerminal = socket => {
      const endpoint = new URL(socket.url());
      if (endpoint.host !== origin.host || !endpoint.pathname.endsWith('/ws')) return;
      terminalSockets++;
      socket.on('framereceived', ({ payload }) => {
        const data = payload.toString();
        if (data.startsWith('0')) output = (output + data.slice(1)).slice(-24000);
      });
    };
    const shell = await page.goto(origin.href, { waitUntil: 'domcontentloaded', timeout: 30000 });
    if (!shell.ok()) throw new Error(`Showroom returned HTTP ${shell.status()}.`);
    if (await page.title() !== 'Showroom') throw new Error('The learner route did not load the Showroom shell.');
    const guide = await page.evaluate(async component => {
      const [config, ...pages] = await Promise.all([
        '/ui-config.yml', ...['index', '02-reconcile', '03-handoff'].map(name => `/www/${component}/${name}.html`),
      ].map(path => fetch(path)));
      return { config: config.ok ? await config.text() : '',
        pages: await Promise.all(pages.map(response => response.ok ? response.text() : '')) };
    }, catalog);
    if (!guide.config.includes('path: /terminal') || guide.config.includes('OpenShift Console') ||
        !guide.pages[0].includes('snapshots.json') || !guide.pages[1].includes('quantity_differences') ||
        !guide.pages[2].includes('snapshots-duplicate.json')) {
      throw new Error('The live stock guide or terminal-only navigation does not match the reviewed lab.');
    }
    const guideUsableMs = elapsed();
    // A single-tool Showroom embeds Terminal without rendering a tab label.
    await page.waitForFunction(() => [...document.querySelectorAll('iframe[src]')].some(frame => {
      const url = new URL(frame.src, location.href);
      return url.hostname === location.hostname && /^\/terminal\/?$/.test(url.pathname);
    }), null, { timeout: 20000 }).catch(() => {
      throw new Error('The Showroom shell did not embed its Terminal route.');
    });
    // Use the verified ingress origin; a loopback rehearsal has a different
    // forwarded port from the port advertised by the Showroom frame.
    const terminal = await browser.newPage();
    terminal.on('websocket', watchTerminal);
    const response = await terminal.goto(new URL('/terminal/', origin).href);
    if (!response.ok()) throw new Error(`Terminal returned HTTP ${response.status()}.`);
    const input = terminal.locator('.xterm-helper-textarea');
    await input.waitFor({ state: 'attached', timeout: 20000 }).catch(() => {
      throw new Error('The live Showroom Terminal did not expose its interactive input.');
    });
    const shellDeadline = performance.now() + 8000;
    while (!output && performance.now() < shellDeadline) await terminal.waitForTimeout(80);
    if (!output) throw new Error(`The Terminal shell did not start (${terminalSockets} matching WebSockets).`);
    await input.focus();
    const clean = () => output.replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, '').replace(/\r/g, '');
    async function expect(command, name) {
      const marker = `PRAXIS_STOCK_${name}`;
      await terminal.keyboard.type(`${command} && printf '\\n%s\\n' '${marker}'`);
      await terminal.keyboard.press('Enter');
      const end = performance.now() + 20000;
      while (!clean().split('\n').some(line => line.trim() === marker)) {
        if (clean().split('\n').some(line => line.trim() === 'PRAXIS_STOCK_API_CREDENTIALS_PRESENT')) {
          throw new Error('The Terminal has Kubernetes API credentials.');
        }
        if (performance.now() >= end) throw new Error(`Terminal checkpoint ${name} did not pass.`);
        await terminal.waitForTimeout(80);
      }
      return elapsed();
    }
    function python(source) {
      return `python3 -c "import base64; exec(base64.b64decode('${Buffer.from(source).toString('base64')}'))"`;
    }
    const terminalUsableMs = await expect(
      '(test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token && test -z "${KUBECONFIG:-}" ' +
      '|| { printf "\\nPRAXIS_STOCK_API_CREDENTIALS_PRESENT\\n"; exit 1; })', 'NO_API_CREDENTIALS');
    const fetch = fixtures.map(name =>
      `curl -fsS --max-time 8 http://showroom:8080/www/${catalog}/_attachments/${name} -o ${name}`).join(' && ');
    const compare = `import json, pathlib, subprocess
def run(module, data):
    return json.loads(subprocess.check_output(["python3", module], input=json.dumps(data).encode(), timeout=5))
expected = {"missing": ["MOTOR"], "quantity_differences": [{"sku": "BELT", "old_quantity": 8, "new_quantity": 0}]}
`;
    const firstResultMs = await expect(
      `bench=$(mktemp -d) && cd "$bench" && ${fetch} && ` + python(`
import hashlib
from pathlib import Path
for name, expected in ${JSON.stringify(Object.fromEntries(fixtures.map(name => [name, attachments[name]])))}.items():
    assert hashlib.sha256(Path(name).read_bytes()).hexdigest() == expected
${compare}
assert run("compare_stock_snapshots.py", json.loads(pathlib.Path("snapshots.json").read_bytes())) == expected
`), 'FIRST_RESULT');
    const invalidRejectedMs = await expect(python(`${compare}
bad = json.loads(pathlib.Path("snapshots-duplicate.json").read_bytes())
assert run("compare_stock_snapshots.py", bad) == {"error": "Invalid stock snapshot"}
assert run("summarize_stock_by_location.py", bad[1]) == {"error": "Invalid stock snapshot"}
`), 'INVALID_REJECTED');
    const recoveredMs = await expect(python(`${compare}
repaired = json.loads(pathlib.Path("snapshots-duplicate.json").read_bytes())
rows = repaired[1]["skus"]
assert len(rows) == 2 and rows[0] == rows[1]
rows.pop()
pathlib.Path("snapshots-repaired.json").write_text(json.dumps(repaired))
assert run("compare_stock_snapshots.py", repaired) == expected
assert [run("summarize_stock_by_location.py", snapshot) for snapshot in repaired] == [{"A": 8, "B": 3}, {"A": 0}]
`), 'RECOVERED');
    const cleanedMs = await expect(
      `rm -f ${fixtures.join(' ')} snapshots-repaired.json && cd / && rmdir "$bench"`, 'EXERCISE_CLEANED');
    return { guideUsableMs, terminalUsableMs, firstResultMs, invalidRejectedMs, recoveredMs, cleanedMs,
      exactAttachmentsVerified: true, apiCredentialsAbsent: true, quickstartsVerified: 2, invalidInputRecovered: true };
  } finally {
    await browser.close();
  }
}

async function main() {
  const [file] = process.argv.slice(2);
  const { showroom, namespace, catalog, attachments } = JSON.parse(fs.readFileSync(file, 'utf8'));
  const origin = new URL(showroom);
  if (origin.protocol !== 'https:' || origin.username || origin.password || origin.search ||
      origin.hash || origin.pathname !== '/' || !/^launchpad-[a-z0-9-]+$/.test(namespace) ||
      !origin.hostname.startsWith(`showroom-${namespace}.`)) {
    throw new Error('The benchmark requires the verified HTTPS route for the ordered seat.');
  }
  console.log(JSON.stringify(await benchmark(origin, catalog, attachments)));
}

module.exports = { benchmark };
if (require.main === module) {
  main().catch(error => {
    console.error(error.message.split('\n')[0].replace(/https?:\/\/\S+/g, '[URL omitted]'));
    process.exitCode = 1;
  });
}
