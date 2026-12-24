/* Native Console sign-in for the separately authorized code-gated canary. */
const fs = require('node:fs');
const { chromium } = require('playwright');

async function main() {
  const [file, stateFile, mode] = process.argv.slice(2);
  const { consoleOrigin, issuerOrigin, namespace, email, code } = JSON.parse(fs.readFileSync(file, 'utf8'));
  const origin = new URL(consoleOrigin);
  const identityOrigin = new URL(issuerOrigin);
  const validOrigin = url => url.protocol === 'https:' && !url.username && !url.password &&
    !url.search && !url.hash && url.pathname === '/';
  if (!validOrigin(origin) || !validOrigin(identityOrigin) || !/^launchpad-[a-z0-9-]+$/.test(namespace) ||
      !['sign-in', 'check'].includes(mode)) {
    throw new Error('The native test requires a confirmed code-gated Console origin and seat.');
  }
  const assignedPath = `/k8s/ns/${namespace}/core~v1~Pod`;
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext(mode === 'check' ? { storageState: stateFile } : {});
    const page = await context.newPage();
    await page.goto(new URL(mode === 'sign-in' ? '/auth/login' : assignedPath, origin).href,
      { waitUntil: 'domcontentloaded', timeout: 30000 });
    if (mode === 'sign-in') {
      const provider = page.getByText('launchpad-public', { exact: true });
      const instructor = page.getByLabel('Instructor code', { exact: true });
      await Promise.race([provider.waitFor({ timeout: 20000 }), instructor.waitFor({ timeout: 20000 })]);
      if (await provider.isVisible()) await provider.click();
      await instructor.waitFor();
      const issuer = new URL(page.url());
      if (issuer.origin !== identityOrigin.origin || !issuer.pathname.includes('/realms/launchpad-public/')) {
        throw new Error('The instructor-code form was on an unexpected issuer.');
      }
      console.error('Reached the verified instructor-code form.');
      await page.getByLabel('Participant email', { exact: true }).fill(email);
      await instructor.fill(code);
      await instructor.press('Enter');
      try {
        await page.waitForURL(url => url.origin === origin.origin && !url.pathname.startsWith('/auth/'), { timeout: 35000 });
      } catch (error) {
        const location = new URL(page.url());
        const message = await page.locator('body').innerText().catch(() => '');
        const known = [/Access not granted/i, /Invalid.*code/i, /Internal Server Error/i,
          /unable to get.*token/i, /failed to.*token/i, /Authentication failed/i]
          .filter(pattern => pattern.test(message)).map(pattern => pattern.source);
        console.error(`Console callback state: ${location.origin}${location.pathname}; ${known.join(', ') || 'no recognized message'}`);
        throw error;
      }
      await page.goto(new URL(assignedPath, origin).href, { waitUntil: 'domcontentloaded', timeout: 30000 });
    }
    const status = await page.evaluate(async ({ ns, verifyPermissions }) => {
      const pref = '/api/kubernetes';
      const urls = [`${pref}/apis/user.openshift.io/v1/users/~`,
        `${pref}/api/v1/namespaces/${ns}/pods?limit=1`];
      const [me, own] = await Promise.all(urls.map(url => fetch(url)));
      const result = { username: me.ok ? (await me.json()).metadata.name : '', own: own.status };
      if (verifyPermissions) {
        // Use the Console's normal CSRF header for POSTs through its API proxy.
        const csrf = document.cookie.split(';').map(cookie => cookie.trim())
          .find(cookie => cookie.startsWith('csrf-token='))?.slice('csrf-token='.length);
        if (!csrf) throw new Error('The Console did not provide a CSRF token for the permission checks.');
        const review = async (target, resource) => {
          const response = await fetch(`${pref}/apis/authorization.k8s.io/v1/selfsubjectaccessreviews`, {
            method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
            body: JSON.stringify({ apiVersion: 'authorization.k8s.io/v1', kind: 'SelfSubjectAccessReview',
              spec: { resourceAttributes: { namespace: target, resource, verb: 'list' } } }),
          });
          if (!response.ok) return { httpStatus: response.status };
          const { status } = await response.json();
          return { httpStatus: response.status, allowed: status?.evaluationError ? undefined : status?.allowed };
        };
        [result.secret, result.foreign] = await Promise.all([review(ns, 'secrets'), review('openshift-console', 'pods')]);
      }
      return result;
    }, { ns: namespace, verifyPermissions: mode === 'check' });
    if (!/^lp-[a-zA-Z0-9-]+$/.test(status.username) || status.own !== 200) {
      throw new Error('The signed-in participant does not have access to the assigned project.');
    }
    if (mode === 'sign-in') {
      fs.writeFileSync(stateFile, JSON.stringify(await context.storageState()), { mode: 0o600, flag: 'wx' });
      console.log(JSON.stringify({ participantSignInVerified: true, username: status.username }));
    } else {
      if ([status.secret, status.foreign].some(review => typeof review.allowed !== 'boolean')) {
        throw new Error(`Permission checks were inconclusive (Secrets HTTP ${status.secret.httpStatus}, ` +
          `other project HTTP ${status.foreign.httpStatus}).`);
      }
      if (status.secret.allowed || status.foreign.allowed) {
        throw new Error('The signed-in participant was not restricted to the assigned learner permissions.');
      }
      console.log(JSON.stringify({ participantSignInVerified: true, learnerPermissionsVerified: true }));
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  // Playwright errors can contain OIDC redirects; do not emit URL/query data.
  console.error(error.name === 'TimeoutError' ? 'Native Console sign-in or access timed out.' :
    error.message.split('\n')[0].replace(/https?:\/\/\S+/g, '[URL omitted]'));
  process.exitCode = 1;
});
