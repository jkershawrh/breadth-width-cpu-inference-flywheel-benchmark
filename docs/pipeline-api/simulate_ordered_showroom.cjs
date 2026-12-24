/* Browser checks on the real ordered Showroom route. */
const { chromium } = require('playwright');

async function main() {
  const [showroom, namespace, catalog, mode] = process.argv.slice(2);
  const origin = new URL(showroom);
  if (origin.protocol !== 'https:' || origin.username || origin.password ||
      origin.search || origin.hash || origin.pathname !== '/' ||
      !/^[a-z0-9-]+$/.test(namespace) || !/^[a-z0-9-]+$/.test(catalog) ||
      (mode !== undefined && mode !== '--exercise') ||
      !origin.hostname.startsWith(`showroom-${namespace}.`)) {
    throw new Error('Provide the confirmed seat Showroom URL, namespace, and catalog ID.');
  }
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    const shell = await page.goto(origin.href, { waitUntil: 'domcontentloaded', timeout: 30000 });
    if (!shell.ok()) throw new Error(`Showroom returned HTTP ${shell.status()}.`);
    await page.getByText('OpenShift Console', { exact: true }).first().waitFor();
    const { guide, config } = await page.evaluate(async component => {
      const [guideResponse, configResponse] = await Promise.all([
        fetch(`/www/${component}/index.html`), fetch('/ui-config.yml'),
      ]);
      return { guide: guideResponse.ok ? await guideResponse.text() : '',
        config: configResponse.ok ? await configResponse.text() : '' };
    }, catalog);
    if (!guide.includes('Verify your project')) {
      throw new Error('The expected ordered learner guide is unavailable.');
    }
    const consoleUrls = config.split('\n').map(line => line.match(/^\s*url:\s*(https:\/\/\S+)$/)?.[1]).filter(Boolean);
    const consoleUrl = consoleUrls.map(value => new URL(value))
      .find(url => url.pathname === `/k8s/ns/${namespace}/core~v1~Pod` && !url.username && !url.password);
    if (!consoleUrl) throw new Error('The Console tab does not target the assigned project.');
    console.log('Verified the ordered Showroom shell, guide, and assigned Console link.');

    if (!config.includes('path: /terminal')) throw new Error('The Terminal tab is not configured.');
    const terminalPage = await browser.newPage();
    let terminalOutput = '';
    terminalPage.on('websocket', socket => {
      if (!new URL(socket.url()).pathname.endsWith('/ws')) return;
      socket.on('framereceived', ({ payload }) => {
        const data = payload.toString();
        if (data.startsWith('0')) terminalOutput = (terminalOutput + data.slice(1)).slice(-16000);
      });
    });
    const terminalResponse = await terminalPage.goto(new URL('/terminal/', origin).href);
    if (!terminalResponse.ok()) throw new Error(`Terminal returned HTTP ${terminalResponse.status()}.`);
    const terminal = terminalPage.locator('.xterm-helper-textarea');
    await terminal.waitFor({ state: 'attached', timeout: 20000 });
    for (let attempt = 0; !terminalOutput && attempt < 30; attempt++) await terminalPage.waitForTimeout(200);
    if (!terminalOutput) throw new Error('The ordered Terminal did not start an interactive shell.');
    await terminal.focus();
    await terminalPage.keyboard.type(`oc auth can-i list pods -n ${namespace} >/dev/null && echo PRAXIS_TERMINAL_PROJECT_OK`);
    await terminalPage.keyboard.press('Enter');
    const hasLine = marker => terminalOutput.replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, '')
      .split(/\r?\n/).some(line => line.trim() === marker);
    for (let attempt = 0; !hasLine('PRAXIS_TERMINAL_PROJECT_OK') && attempt < 50; attempt++) await terminalPage.waitForTimeout(200);
    if (!hasLine('PRAXIS_TERMINAL_PROJECT_OK')) throw new Error('The assigned-project Terminal command did not pass.');
    console.log('The ordered browser Terminal ran an assigned-project command.');
    const decisions = {};
    for (const [name, query] of [
      ['SECRETS', `get secrets -n ${namespace}`],
      ['FOREIGN_PODS', 'list pods -n openshift-console'],
    ]) {
      const marker = `PRAXIS_${name}`;
      await terminalPage.keyboard.type(`v=$(oc auth can-i ${query}); echo ${marker}_$v`);
      await terminalPage.keyboard.press('Enter');
      for (let attempt = 0; !hasLine(`${marker}_yes`) && !hasLine(`${marker}_no`) && attempt < 55; attempt++) {
        await terminalPage.waitForTimeout(200);
      }
      decisions[name] = hasLine(`${marker}_no`) ? 'denied' : hasLine(`${marker}_yes`) ? 'allowed' : 'unobserved';
    }
    const terminalPermissionGatePassed = Object.values(decisions).every(decision => decision === 'denied');
    let rolloutExerciseVerified = false;
    if (mode === '--exercise' && terminalPermissionGatePassed) {
      const command = [
        'set -eu',
        `export LAB_PROJECT=${namespace}`,
        'work=$(mktemp -d)',
        'cd "$work"',
        `test -z "$(oc -n "$LAB_PROJECT" get deployment rollout-demo --ignore-not-found -o name)"`,
        `test -z "$(oc -n "$LAB_PROJECT" get service rollout-demo --ignore-not-found -o name)"`,
        `curl -fsS --noproxy '*' http://showroom:8080/www/${catalog}/_attachments/rollout-demo.yaml -o rollout-demo.yaml`,
        `trap 'oc delete -n "$LAB_PROJECT" -f rollout-demo.yaml --ignore-not-found >/dev/null' EXIT`,
        'oc apply -n "$LAB_PROJECT" -f rollout-demo.yaml',
        'oc rollout status -n "$LAB_PROJECT" deployment/rollout-demo --timeout=75s',
        'echo PRAXIS_ROLLOUT_HEALTHY',
        'oc set env -n "$LAB_PROJECT" deployment/rollout-demo LAB_MESSAGE-',
        'if oc rollout status -n "$LAB_PROJECT" deployment/rollout-demo --timeout=25s; then exit 1; fi',
        `pod=$(oc get pods -n "$LAB_PROJECT" -l app=rollout-demo --sort-by=.metadata.creationTimestamp -o 'jsonpath={.items[-1:].metadata.name}')`,
        `if ! oc logs -n "$LAB_PROJECT" "$pod" | grep -qx 'rollout-lab: missing required LAB_MESSAGE'; then oc logs -n "$LAB_PROJECT" "$pod" --previous | grep -qx 'rollout-lab: missing required LAB_MESSAGE'; fi`,
        'echo PRAXIS_ROLLOUT_DIAGNOSED',
        'oc apply -n "$LAB_PROJECT" -f rollout-demo.yaml',
        'oc rollout status -n "$LAB_PROJECT" deployment/rollout-demo --timeout=75s',
        'echo PRAXIS_ROLLOUT_RECOVERED',
        'oc delete -n "$LAB_PROJECT" -f rollout-demo.yaml --ignore-not-found',
        'trap - EXIT',
        'echo PRAXIS_ROLLOUT_CLEANED',
      ].join('; ');
      const script = `( ${command} )`;
      await terminalPage.keyboard.type(script);
      await terminalPage.keyboard.press('Enter');
      const checkpoints = ['HEALTHY', 'DIAGNOSED', 'RECOVERED', 'CLEANED'];
      const deadline = Date.now() + 220000;
      while (!checkpoints.every(name => hasLine(`PRAXIS_ROLLOUT_${name}`)) && Date.now() < deadline) {
        await terminalPage.waitForTimeout(500);
      }
      rolloutExerciseVerified = checkpoints.every(name => hasLine(`PRAXIS_ROLLOUT_${name}`));
    }

    const consolePage = await browser.newPage();
    await consolePage.goto(consoleUrl.href, { waitUntil: 'domcontentloaded', timeout: 30000 });
    await consolePage.waitForURL(url => url.origin !== consoleUrl.origin, { timeout: 10000 }).catch(() => {});
    const login = new URL(consolePage.url());
    if (login.hostname.startsWith('oauth-openshift.')) {
      const provider = consolePage.getByText('launchpad-public', { exact: true }).first();
      if (await provider.isVisible()) await provider.click();
    }
    const current = new URL(consolePage.url());
    const signInObserved = current.origin !== consoleUrl.origin ||
      await consolePage.getByText(/instructor code/i).first().isVisible();
    console.log(JSON.stringify({ terminalCommandVerified: true, terminalPermissionGatePassed, decisions, rolloutExerciseVerified,
      consoleAuthState: signInObserved ? 'sign-in-required' : 'unverified',
      participantSignInVerified: false }));
    if (!terminalPermissionGatePassed || (mode === '--exercise' && !rolloutExerciseVerified)) process.exitCode = 1;
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error.message.split('\n')[0]);
  process.exitCode = 1;
});
