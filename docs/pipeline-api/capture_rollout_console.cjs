/* Capture real Console checkpoints through the private rehearsal tunnel. */
const path = require('node:path');
const { chromium } = require('playwright');

async function capture(page, base, namespace, step, output, pod) {
  const consoleRoute = `/k8s/ns/${namespace}/core~v1~Pod`;
  const resourcePath = `/api/kubernetes/api/v1/namespaces/${namespace}`;
  const workload = 'rollout-demo';
  let route = consoleRoute;
  let marker = 'Pods';
  if (step === 'topology') {
    route = `/topology/ns/${namespace}`;
    marker = workload;
  } else if (step === 'diagnosis') {
    if (!/^rollout-demo-[a-z0-9-]+$/.test(pod || '')) throw new Error('Supply the failing rollout pod name.');
    route = `${consoleRoute}/${pod}/events`;
    marker = 'Back-off restarting failed container';
  }
  await page.goto(base + route, { waitUntil: 'domcontentloaded', timeout: 30000 });
  const welcome = page.getByRole('heading', { name: 'Welcome to the new OpenShift experience!' });
  const observation = step === 'access'
    ? page.getByRole('heading', { name: 'Pods', exact: true })
    : page.getByText(marker, { exact: false }).filter({ visible: true }).first();
  await Promise.race([
    welcome.waitFor({ state: 'visible', timeout: 15000 }),
    observation.waitFor({ state: 'visible', timeout: 15000 }),
  ]).catch(() => {});
  if (await welcome.isVisible()) {
    const skip = page.getByRole('button', { name: 'Skip tour', exact: false });
    if (await skip.isVisible()) await skip.click();
  }
  const access = await page.evaluate(async resource => {
    const checks = await Promise.all([
      fetch(`${resource}/pods?limit=1`),
      fetch(`${resource}/secrets?limit=1`),
      fetch('/api/kubernetes/api/v1/namespaces/openshift-console/pods?limit=1'),
    ]);
    return checks.map(response => response.status);
  }, resourcePath);
  if (String(access) !== '200,403,403') throw new Error(`Unexpected learner permissions: ${access}.`);
  if (step === 'topology') {
    const ready = await page.evaluate(async ns => {
      const response = await fetch(`/api/kubernetes/apis/apps/v1/namespaces/${ns}/deployments/rollout-demo`);
      return response.ok && (await response.json()).status.readyReplicas === 1;
    }, namespace);
    if (!ready) throw new Error('The rollout is not healthy enough for the Topology checkpoint.');
  }
  if (step === 'diagnosis') {
    const matched = await page.evaluate(async ({ namespace, pod }) => {
      const path = `/api/kubernetes/api/v1/namespaces/${namespace}/pods/${pod}/log?container=app`;
      for (const suffix of ['', '&previous=true']) {
        const response = await fetch(path + suffix);
        if (response.ok && (await response.text()).includes('rollout-lab: missing required LAB_MESSAGE')) return true;
      }
      return false;
    }, { namespace, pod });
    if (!matched) throw new Error('The learner could not confirm the configuration failure in the pod logs.');
  }
  try {
    await observation.waitFor({ state: 'visible', timeout: 30000 });
    if (step === 'access') {
      await page.getByRole('button', { name: `Project: ${namespace}`, exact: true }).waitFor({ state: 'visible' });
    }
  } catch (error) {
    const headings = await page.getByRole('heading').allTextContents();
    const nav = await page.getByRole('navigation').getByRole('link').allTextContents();
    const buttons = await page.getByRole('button').allTextContents();
    throw new Error(`The Console did not show ${step}: headings=${headings.slice(0, 8).join(', ')}; navigation=${nav.slice(0, 15).join(', ')}; actions=${buttons.filter(Boolean).slice(0, 12).join(', ')}`);
  }
  if (!page.url().startsWith(base + '/')) throw new Error('Console navigated away from the private tunnel.');
  await page.screenshot({ path: path.join(output, `${step}.png`), animations: 'disabled' });
  console.log(`Verified learner permissions and captured ${step}.`);
}

async function main() {
  const [base, namespace, step, output, pod] = process.argv.slice(2);
  if (!/^http:\/\/127\.0\.0\.1:[0-9]{4,5}$/.test(base || '') ||
      !/^praxis-[a-z0-9-]{1,40}-console-[a-z0-9]{6,12}$/.test(namespace || '') ||
      !['access', 'topology', 'diagnosis'].includes(step) || !output) {
    throw new Error('Pass the loopback Console URL, rehearsal namespace, checkpoint, and output directory.');
  }
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1480, height: 980 } });
    await capture(page, base, namespace, step, output, pod);
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error.message.split('\n')[0]);
  process.exitCode = 1;
});
