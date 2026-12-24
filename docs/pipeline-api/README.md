# Pipeline API

The API plans capabilities in a fresh temporary workspace per job. It uses
validated source revisions from the bundled profile when available and
otherwise produces local scaffolds. Quickstart validation records Helm and
Make output. The audio profile renders the pinned lab chart and checks a
synthetic fixture against the deployed services. The API does not publish
repositories. Legacy automatic pilot orders go through a separate broker.

The OpenShift build uses a binary context because `quickstart-factory` is a
separate private repository. Using a local checkout, prepare the existing
BuildConfig's `docs/pipeline-api` context from the repo root:

```sh
build_root=$(mktemp -d)
say -o "$build_root/fixture.aiff" \
  'The blue package arrived on Tuesday. Please update the delivery address.'
afconvert -f WAVE -d LEI16@16000 "$build_root/fixture.aiff" "$build_root/fixture.wav"
bash docs/pipeline-api/prepare-build.sh "$build_root" "$build_root/fixture.wav"
oc start-build praxis-pipeline-api --from-dir="$build_root" --follow
```

Serve `docs/pipeline/simple.html` from the dashboard ConfigMap and mount
`docs/pipeline/default.conf` at `/etc/nginx/conf.d/default.conf`. Nginx proxies
the dashboard's API requests over the existing cluster Service. By default,
jobs are lost on a restart. Set `PIPELINE_STATE_DIR` to a restricted, writable
persistent volume to keep run status, prompts, and test evidence. A single
Gunicorn worker and one API replica must own that volume; use a recreate rollout
when enabling it. Interrupted stages fail without automatic replay. Completed
records are retained, so provision storage and manage retention for private
prompts and evidence.

Configure `PILOT_TRANSCRIPTION_URL`, `PILOT_CLASSIFICATION_URL`, and
`PILOT_EXTRACTION_URL` with full URLs for the three deployed pilot endpoints.
For a default-deny namespace, apply `pilot-network-policy.yaml` to permit
only DNS and the three same-namespace pilot services at port 8080.

An operator may mount a Launchpad acceptance receipt at
`/etc/praxis/launchpad/receipt.json` after a single seat has been ordered,
provisioned, and verified through its learner page and runnable workload.
The receipt must identify the pinned `labRevision`, `seatCount` (`1`),
`learnerVerified` (`true`), `verifiedAt`, `expiresAt`, `workshopUrl`, and
`learnerUrl`. Use timezone-qualified ISO 8601 timestamps and credential-free
HTTPS links. An absent, expired, or mismatched receipt leaves the dashboard's
manual verification mode blocked.

## Unattended pilots

Legacy unattended pilot clients call `/api/prompt` with
`automatic: true` and a browser-generated UUIDv4 `requestId`. Use the same
request ID when retrying an interrupted run. The API runs the stages in
sequence and stops if any stage fails. The ordinary dashboard retains its
manual verification mode.

Keep ordering behind the OpenShift OAuth proxy. Bind its upstream dashboard
to loopback and inject `X-Praxis-Order-Key` from a mounted Secret in the proxy
configuration. The pipeline API requires that key for automatic and preparation runs;
never put it in the HTML. Set `PIPELINE_ORDER_KEY`, `PIPELINE_ORDER_BROKER`,
`PIPELINE_BROKER_TOKEN`, and `PIPELINE_BROKER_CA` on the API. The broker URL
must use private HTTPS, and the API network policy should allow TCP 443 only
to the approved broker ingress.

Run `order_broker.py` as a single replica in the Launchpad control-plane
namespace. Mount `expected.json` and `fixture.wav` in `BROKER_FIXTURE_DIR`.
Set `BROKER_LAUNCHPAD_API`, `BROKER_PORTAL_URL`, `BROKER_SHOWROOM_SUFFIX`, and
`BROKER_SHOWROOM_CA` for that environment. Inject the Launchpad API key and
`BROKER_TOKEN` from Secrets. The Launchpad API key stays in that namespace.

The broker checks the pinned catalog revision and capacity, places and confirms
one private seat per run, and uses Launchpad idempotency to recover the same
order on retry. It allows at most two outstanding unattended pilot orders.
It returns links only after the new seat is ready, the learner guide and
terminal respond, and the lab's workload check passes. The audio lab checks
the transcript, intent, and fields. The RAG lab requires Launchpad to observe
its synthetic learner Job complete before marking the seat ready. That Job
downloads the same Showroom attachment as a learner, checks it matches the
pinned runner, and executes it with a fresh, read-only service account. The
broker checks the actual Showroom shell configuration, every configured
guide page with its header and footer, the configured terminal, and the
attachment through the seat's route. A guide that opens directly does not
pass if the shell points to a different, missing page.

The RAG pilot prompt exercises two pinned capabilities:

> Index a small document set for retrieval-augmented generation (RAG), check
> a cited answer against its source, and observe the retrieval service scale
> under load.

## Prepare a private lab

The authenticated simple dashboard submits `prepare: true` with a UUIDv4
`requestId`. This is mutually exclusive with `automatic: true`; preparation
never orders a seat. For the pinned inventory prompt in
`profiles/inventory-reconciliation/manifest.json`, the pipeline rechecks both
quickstarts, renders the chart, runs the pinned learner exercises, and asks the
broker for a one-seat internal capacity preview. The UI shows the original
model prompts and the current run's test output.

Optional draft authoring for new workloads uses two independently configured
roles:

- Reasoning: `AUTHOR_BASE_URL`, `PIPELINE_REASONING_MODEL`, and, when required,
  `AUTHOR_TOKEN` and `AUTHOR_CA`.
- Coding: mount the reviewed HTTPS-capable TCA worker at `PIPELINE_TCA_SCRIPT`.
  Set `TCA_BASE_URL`, `TCA_MODEL`, and, when required, `TCA_API_TOKEN` and
  `TCA_CA_FILE`.

The UI shows model requests and draft output. Model-proposed code stays as
data. Without a configured release worker a new draft stops at **Release
validation**.

### Connect the release worker

Enable `PIPELINE_STATE_DIR`, set `PIPELINE_RELEASE_QUEUE` to a private persistent
directory shared with the release worker, and inject a dedicated
`PIPELINE_RELEASE_KEY` into those two services. Grant the worker read access to
the request files using a dedicated shared filesystem identity or ACL; the
queue contains private instructions, code proposals, and model prompts. The
API writes one immutable request JSON per run. The worker uses the run ID as
its idempotency key and retains the request until callback succeeds. Do not
give the dashboard the worker's GitHub, registry, or staging credentials.

`release_worker.py` consumes the durable queue. Run it on the private release
worker with this directory mounted; invoke it for a new queue entry or run a
pass over the directory. `--run` selects one request; `--wait-for-request 300`
can start that worker before the corresponding draft reaches the queue. Its
state directory must be persistent and writable only by the release worker:

```sh
python3 docs/pipeline-api/release_worker.py \
  --queue "$PIPELINE_RELEASE_QUEUE" --state "$RELEASE_WORKER_STATE" \
  --cases "$VERIFIER_CASES" --runner-image "$PINNED_PYTHON_IMAGE" \
  --adapter "$TRUSTED_RELEASE_ADAPTER" --owner "$PRIVATE_GITHUB_OWNER"
```

The worker binds the request to its draft hash, serializes attempts for each
run, and retains acceptance, publication, build, GitOps, rehearsal, and
readiness receipts. It reruns an interrupted stage against the same run and
returns a retained result for a completed run. The adapter is selected by
deployment configuration. The learner goal and model responses cannot select
executables, images, credentials, or catalog exposure.

The adapter receives a stage name, the retained request path, and the run
directory. Its stdout is a JSON object; send progress to stderr.

- `repair MODULE ATTEMPT`: optionally return revised `content` and actual
  `modelPrompts` after a failed check. The worker allows at most two attempts
  against the same independent cases (`MODULE.py.json`).
- `prepare`: consume the `accepted/` files and return run-relative `bundle`,
  `lab`, and `quickstarts` (`checkout` and `revision` per entry). Operator
  candidates also return the path to the `console` attestation. The worker
  verifies that the bundled quickstarts match the independent test receipts,
  then publishes the exact private refs.
- `build`: return the built `labRevision` and digest-pinned `contentImage`.
- `gitops`: verify the private checkout can render the learner chart and
  return the exact `revision` and `synced: false`.
- `rehearse`: return the private cold rehearsal receipt for the built image.
- `activate`: use `review.json` to activate the internal one-seat catalog
  entry. Activation must be idempotent; the worker then sends the draft-bound
  review and checks the live readiness result.

The included `rollout_release_adapter.py` is for the reviewed `rollout-demo`
missing-`LAB_MESSAGE` exercise. It uses the independent fixtures in
`rollout-release/` and a pinned private lab template. It rejects other
workloads rather than using that exercise as a substitute. Its site config
comes from `PRAXIS_ROLLOUT_RELEASE_CONFIG` and contains provisioner and author
kubeconfig paths, approved namespaces, image and build settings, a reviewed
Launchpad checkout and Showroom chart, and the trusted exercise files. The
release worker checks Python proposals in rootless Podman; the learner Job
checks the exact exercise bytes served by Showroom.

The private release worker runs Gitleaks and Trivy before publishing the exact
QuickStart and lab commits. New drafts contain two or three independently
runnable QuickStarts. Each passes its own acceptance suite and is published to
a separate private repository. A single Showroom lab pins every tested commit
and includes an exercise using each QuickStart.

To reuse a tested QuickStart, configure `PRAXIS_QUICKSTART_LIBRARY` on both the
author and release worker. It points to a deployment-managed JSON object keyed
by Python module, with `repository` (private GitHub URL), `revision` (full
commit), and `contractSha256` (SHA-256 of the reviewed `checker` string).
The author skips coding for exact contract matches. The release worker
re-tests the published bytes, renders the lab with that commit pinned, and
does not create or update the reused ref. The warehouse audit profile
combines the reusable location totals module with a new shortfall check.

The runtime gate checks the reviewed RBAC shape,
requires digest pins for the rendered workload and Showroom images, and uses
Trivy's current advisory database. High or critical findings block the release.
Keep registry authentication on the worker; run Trivy on the same architecture
as Flightpath (`linux/amd64` for images). The stock snapshot adapter uses the
fixtures in `stock-release/` and the internal `terminal-only` profile. Its
Showroom and learner Job run without service-account token mounts or learner
role bindings. A live one-seat benchmark requires separate order approval.

For the scoped rollout profile, the private lab commit contains the upstream
Showroom chart without its unconditional terminal `edit` binding. Argo renders
that exact chart and revision without syncing during review. When a seat is
ordered, Launchpad owns its namespace-local RoleBindings and verifies that
the rollout admission policy is in place.

Site config keys:

- Source: `owner`, `template`, `template_revision`, `intake`, `launchpad`,
  `antora`, `showroom_chart`, `exercise_contract`, `exercise_page`, and
  `showroom_packager` when the reviewed pinned-source packager lives in a
  separate build checkout.
- OpenShift: `kubeconfig`, `cluster_ref`, `catalog_namespace`,
  `gitops_namespace`, `console_origin`, `console_image`, `terminal_image`,
  `showroom_runtime_images` (digest pins for `antora`, `proxy`, and `content`;
  the scoped rollout chart uses `terminal_image` and disables Wetty),
  `exercise_image` (an optional digest pin for the learner Job and the rollout
  exercise), and `scan_registry_origin` when the internal image registry is
  reached through its trusted private route.
- Builds: `build_namespace`, `build_config` (the standard binary loader
  template), `build_repository`, `build_account`, and `content_loader_image`
  when a reviewed digest-pinned loader replaces the template default.
- Repairs: `author_kubeconfig` and `author_namespace` (the trusted Praxis
  deployment's configured TCA). Acceptance fixtures stay on the release
  worker.

To submit an existing independently reviewed release directly:

```sh
python3 docs/pipeline-api/submit_release_review.py \
  --request "$PIPELINE_RELEASE_QUEUE/$RUN_ID.json" --review release-review.json
```

Set `PIPELINE_RELEASE_API` on the worker to the private API HTTPS origin and
`PIPELINE_RELEASE_CA` if required. Route `/api/release/` only to the release
worker over that origin. The dedicated release key authorizes receipt
submission and status reads. For OpenShift operator labs, pass `--bundle` and
`--console` with a learner-scope attestation for this lab revision:
`learnerPermissions: true`, `labRevision`, and the PNG paths relative to the
bundled `ROOT/assets/images/` directory in `access`, `topology`, and
`diagnosis`. The worker reads those actual files and submits their fingerprints;
the three screenshots must be distinct.

The callback binds the review to the precise draft. The pipeline broker
verifies the exact live catalog commit, private source references, content
image, and learner Job, and asks Launchpad for a one-internal-seat capacity
preview. Only then does the dashboard show **Ready to order**. The callback
cannot create or confirm an order.

### Ordered-seat certification

Keep ordered-seat evidence separate from the cold rehearsal. The read-only
`simulate_ordered_showroom.cjs` browser probe checks the ordered Showroom
shell, guide, assigned-project Console link, and an `oc` command in the
browser Terminal using verified ingress TLS. Certifying a learner requires
successful participant sign-in, permission checks (including denied Secrets
and cross-project access), and the actual deposit of exercise evidence.

Require a passing one-seat simulated learner journey before starting five
seats. At five and then 25, run a journey on each assigned seat concurrently
and check isolation as well as provisioning, exercise, and teardown results.
The measured duration of a human walkthrough remains a separate result.

For a separately authorized code-gated canary, `simulate_native_console.cjs`
checks the cluster's actual OAuth sign-in and uses self-subject access reviews
to test permissions without retrieving Secrets. Keep the short-lived
instructor code and browser state private. Native sign-in over verified
private ingress and native sign-in over a registered public Console callback
are distinct results.

### Run independent proposal checks

Keep the acceptance cases in the verifier's checkout outside the coding role's
write access. Each case contains `name`, `input`, and `output`. The input
is delivered as JSON on stdin; the expected output is compared outside the
container and is never sent to the proposal. Run on a separate worker with
rootless Podman and a locally available official Python image pinned by digest:

```sh
python3 docs/pipeline-api/validate_proposal.py \
  --image "$PINNED_PYTHON_IMAGE" --source proposal.py --cases independent-cases.json
```

The runner disables networking, uses a read-only root filesystem, and sets
resource, time, and output limits. Exit `0` means all cases passed; `1` means a
case failed; `2` means the check could not complete. The JSON result binds
completed checks to the exact source bytes, case file, and runner image. This
command is currently invoked separately from the dashboard and does not
authorize publication.

### Prepare a local Launchpad candidate

From a clean, reviewed lab checkout, use the lab's full commit SHA, an
internal-only draft intake, and a passing acceptance receipt for every commit
listed in `pilot/quickstarts.yaml`. The tested Python files must be identical
to the corresponding files in `content/modules/ROOT/attachments/`. Keep
receipts in the verifier's custody; this command checks their content binding
but does not authenticate who created them.

```sh
python3 docs/pipeline-api/prepare_candidate.py \
  --lab "$LAB_CHECKOUT" --revision "$LAB_COMMIT" --intake "$DRAFT_INTAKE" \
  --launchpad "$LAUNCHPAD_CHECKOUT" --antora "$ANTORA_BIN" --output "$NEW_BUNDLE_DIR" \
  --quickstart "$QUICKSTART_CHECKOUT" "$QUICKSTART_COMMIT" module.py acceptance.json
```

Repeat `--quickstart` for each pinned quickstart. The command builds Antora
through Launchpad's onboarding tool and writes the draft catalog, validation
report, evidence, the revision-pinned learner chart, and the standard
Showroom build context. It
leaves activation blocked until private publication and a cold rehearsal are
independently verified.

`publish_candidate.py` is a separate stage for pre-created private GitHub
repositories. Run it with the release identity's GitHub App installation
token or equivalent repository-scoped credential. The approved repositories
should be subject to an owner policy that prevents changing their visibility.
By default it checks the repositories and remote refs without uploading
anything:

```sh
python3 docs/pipeline-api/publish_candidate.py \
  --bundle "$NEW_BUNDLE_DIR" --owner "$APPROVED_OWNER" --lab "$LAB_CHECKOUT" \
  --quickstart "$QUICKSTART_COMMIT" "$QUICKSTART_CHECKOUT"
```

Repeat `--quickstart` for each quickstart. With `--publish`, the command
creates missing `work-in-progress-<sha-prefix>` refs for the exact commits and
rechecks both privacy and ref identity. It leaves occupied refs alone and
accepts existing exact refs on retry. This stage does not build or deploy the
image, activate a catalog entry, or order anything. The build worker supplies
the pinned loader and Git build images alongside the bundle's revision and
timestamp arguments.

### Verify a cold rehearsal

Use the standard Launchpad Showroom chart with the built image digest, in a
dedicated namespace labeled `praxis.redhat.com/purpose=private-release-cold-check`.
Render the Showroom deployment from the exact values generated by Launchpad's
Showroom application builder:

```sh
python3 docs/pipeline-api/render_rehearsal.py --bundle "$NEW_BUNDLE_DIR" \
  --namespace "$REHEARSAL_NAMESPACE" --image "$PINNED_CONTENT_IMAGE" \
  showroom --chart "$SHOWROOM_CHART" --values "$LAUNCHPAD_SHOWROOM_VALUES" \
  --terminal-image "$PINNED_TERMINAL_IMAGE" > showroom.yaml
```

The renderer removes the chart's Route and refuses persistent storage or
external service exposure. Apply the rendered manifest with the staging
identity. After the pod is ready, render the intake's bundled synthetic
learner Job, bound to the exact revision, content image, and ready pod UID:

```sh
python3 docs/pipeline-api/render_rehearsal.py --bundle "$NEW_BUNDLE_DIR" \
  --namespace "$REHEARSAL_NAMESPACE" --image "$PINNED_CONTENT_IMAGE" \
  learner --showroom-pod-uid "$SHOWROOM_POD_UID" > learner.yaml
```

Run the verifier with an isolated kubeconfig that can read the namespace, the
named pod, Job, and service, list Routes and Ingresses in that namespace, and
exec probes in that pod. It does not need Launchpad credentials or Secret access.

```sh
python3 docs/pipeline-api/verify_rehearsal.py \
  --bundle "$NEW_BUNDLE_DIR" --kubeconfig "$VERIFIER_KUBECONFIG" \
  --namespace "$REHEARSAL_NAMESPACE" --pod "$SHOWROOM_POD" --job "$LEARNER_JOB" \
  --image "$PINNED_CONTENT_IMAGE" --terminal-image "$PINNED_TERMINAL_IMAGE"
```

The receipt verifies the running source marker, configured left-pane URLs,
packaged guide pages, terminal endpoint, byte-for-byte exercise attachments,
and the learner Job bound to that pod. This is cluster-private HTTP and
synthetic learner evidence. An ordered seat and browser interaction are
separate checks.

### Capture rollout Console evidence without an order

On a release worker with Node.js and Playwright, point the capture command at
the candidate bundle and give its provisioning identity access to create and
remove a dedicated rehearsal namespace:

```sh
python3 docs/pipeline-api/run_rollout_console.py --bundle "$NEW_BUNDLE_DIR" \
  --kubeconfig "$REHEARSAL_PROVISIONER_KUBECONFIG" \
  --image "$PINNED_OPENSHIFT_CONSOLE_IMAGE" --output "$NEW_CAPTURE_DIRECTORY"
```

The command creates a loopback-only copy of the standard OpenShift Console
Bridge with the reviewed image and a short-lived, namespace-scoped learner
token. A separate short-lived identity can tunnel to that named pod. There is
no Service, Route, participant account, or order. The browser worker checks
that it can read the rehearsal pods and cannot read Secrets or pods in a
different namespace, then captures project access, healthy Topology, and
the actual failure log; the runner restores the deployment afterward. This
evidence covers the scoped rehearsal experience. It does not certify
production participant sign-in. The runner loads the target Console's perspective settings so
it does not silently enable a view that learners would lack.

Join the independently retained publication and rehearsal receipts before
catalog review:

```sh
python3 docs/pipeline-api/review_release.py --bundle "$NEW_BUNDLE_DIR" \
  --owner "$APPROVED_OWNER" --publication publication.json --rehearsal rehearsal.json
```

The command rejects mismatched commits, an unexpected content image, or
incomplete guide and attachment evidence. It assumes the receipts came from
the configured verifier and publisher; they are not signed. A clean review
still requires the live catalog and capacity checks before **Ready to order**.
