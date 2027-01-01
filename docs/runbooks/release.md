# Runbook: publish a release

A release starts when the owner pushes a `vX.Y.Z` tag. The
[release workflow](../../.github/workflows/release.yml) then tests the code again, publishes
the images and the Helm chart to `ghcr.io`, signs them, and prepares a **draft** GitHub
Release. The owner publishes the draft by hand. The commands below are for `0.1.1`, the first
release to be published: `v0.1.0` was built, but its draft stays unpublished.

It needs no secrets: it uses the token GitHub gives each run.

## 1. Before the tag

1. **The readiness check does not stop 0.1.1.** The step *Release readiness* stops a release
   until all checks in [`release/gates.yaml`](../../release/gates.yaml) are met. They include
   an outside penetration test, weeks of real use, and tests with real accounts, so 0.1.1
   does not meet them. The owner decided to publish it all the same (on 2026-12-24 for 0.1.0,
   on 2027-01-01 for 0.1.1): for these two tags the step only reports. The report still says
   "not met" and is attached to the release. Every later version is stopped again.
2. **The version is the same everywhere.** `uv run cz version -p` prints `0.1.1`, and
   `uv run pytest -q tests/test_versioning.py tests/test_ci_supplychain.py` passes.
   `CHANGELOG.md` has a section `## v0.1.1`: its text becomes the release notes. Do not run
   `make bump` for 0.1.1: the version is already set, and it would write that section over
   again and make a tag of its own.
3. **CI is green on the commit you will tag**, `helm-chart` and `images-multiarch` included:

   ```bash
   git fetch origin
   gh run list --branch main --commit "$(git rev-parse origin/main)"
   ```

   Those two run only when files they cover change. Look at their last run too:
   `gh run list --workflow helm-chart.yml --limit 3`.
4. **Repository settings.** *Settings > Actions > General*: Actions are enabled and may use
   actions from GitHub and from others. No ruleset stops the owner from pushing a `v*` tag.
   If images named `swarm-code-factory/...` exist under your packages from an earlier try,
   each must give this repository write access (*Package settings > Manage Actions access*).

**Optional: a rehearsal.** The exception above is for the tag alone, so the readiness step
stops a rehearsal until the checks are met. After that,
`gh workflow run release.yml --ref main -f version=0.1.1-rc.1` does all of it except the
GitHub Release: it really publishes and signs images and a chart, as `0.1.1-rc.1`. The
packages exist after that, so you can do [step 4](#4-make-the-packages-public) early.

## 2. The tag

```bash
git fetch origin && git tag -a v0.1.1 -m "SCF 0.1.1" origin/main && git push origin v0.1.1
```

## 3. Watch

```bash
gh run watch "$(gh run list --workflow release.yml --limit 1 --json databaseId --jq '.[0].databaseId')"
```

| Job | What it does | Published after it |
|---|---|---|
| `release (gate)` | Tag equals version, lint, types, all tests in one go (more than an hour), readiness, release notes | nothing |
| `images (...)` | Builds, pushes and signs `api`, `worker`, `web`, `mcp-gateway` and the seven sandbox images, for two platforms | images, still private the first time |
| `images work (...)` | Pulls them on an amd64 and an arm64 machine and starts the stack | |
| `publish` | Chart, `images.txt`, SBOMs, wheels, the draft GitHub Release | chart, and a draft only you can see |

## 4. Make the packages public

The twelve packages are public since 0.1.0, so 0.1.1 can skip this section. GitHub makes a
new package private, and it can only be changed in the browser. Until then
nobody else can install the release. This is needed once per package, not at every release.

Open <https://github.com/QuintinBotes?tab=packages>. For each of the twelve, choose *Package
settings > Change visibility > Public*:

- `swarm-code-factory/api`, `worker`, `web`, `mcp-gateway`
- `swarm-code-factory/sandbox-base`, `sandbox-python`, `sandbox-node`, `sandbox-go`,
  `sandbox-rust`, `sandbox-dotnet`, `sandbox-polyglot`
- `charts/swarm-code-factory`

## 5. Verify, then publish the draft

Do this as a stranger would, with no login to `ghcr.io` (`docker logout ghcr.io`, and
`helm registry logout ghcr.io`). Use cosign 3: cosign 2.6.1 reports `no signatures found`
for images that are signed:

```bash
VERSION=0.1.1
IMAGES=ghcr.io/quintinbotes/swarm-code-factory
CHARTS=ghcr.io/quintinbotes/charts
signed_by_release() {
  "$@" --certificate-identity "https://github.com/QuintinBotes/swarm-code-factory/.github/workflows/release.yml@refs/tags/v$VERSION" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com > /dev/null
}

# Every image and the chart: signed by this workflow, for this tag
for ref in $IMAGES/{api,worker,web,mcp-gateway,sandbox-{base,python,node,go,rust,dotnet,polyglot}} \
  $CHARTS/swarm-code-factory; do
  signed_by_release cosign verify "$ref:$VERSION" && echo "ok $ref" || echo "FAILED $ref"
done

# Where the four service images were built
for image in api worker web mcp-gateway; do
  gh attestation verify "oci://$IMAGES/$image:$VERSION" -R QuintinBotes/swarm-code-factory
done

# The chart can be downloaded, and pulls the images by digest
helm template scf "oci://$CHARTS/swarm-code-factory" --version "$VERSION" \
  --set runs.executor=inline | grep 'image:'

# The files on the draft
gh release download "v$VERSION" --dir "release-$VERSION" && cd "release-$VERSION"
shasum -a 256 --ignore-missing -c SHA256SUMS
signed_by_release cosign verify-blob forge-source.cdx.json --bundle forge-source.cdx.json.sigstore.json
```

`images.txt` should have a digest on every line but one: the optional reranker's image, which
cannot be downloaded. Then install it once from the published images, on a machine or in a
folder where SCF was never built: follow the *Install* section of the release notes.

When all of it is right:

```bash
gh release edit v0.1.1 --draft=false --latest
```

From the first commit on `main` after the tag, two CI jobs upgrade from it: `deploy-nightly`
(Compose, built from source) and `helm-chart` (kind, from the published packages). Start both
once by hand, `gh workflow run <name>.yml --ref main`, and read the results. If the kind job is
skipped with the warning that the release cannot be pulled, section 4 is not finished.

## 6. If a step fails

Look at the log first: `gh run view <run id> --log-failed`.

| What failed | What to do |
|---|---|
| Something outside SCF (a download, a registry, a machine) | `gh run rerun <run id> --failed`. What succeeded is kept. A job that runs again pushes the same version again, and later jobs use the new digests. |
| `release (gate)`, because of our code | Nothing was published. Fix it on `main`, then move the tag (below). |
| `images` or `images work`, because of our code | Some images may be there under this version. They are private the first time, and the next run replaces them. Fix it on `main`, then move the tag. |
| `publish`, after the draft was made | Delete the draft, `gh release delete v0.1.1`, then rerun the failed jobs. Otherwise there may be two. |

Moving the tag:

```bash
git push --delete origin v0.1.1 && git tag -d v0.1.1   # then section 2 again
```

**Move a tag only while its packages are private and its release is a draft.** After that
somebody may have installed it: fix the fault in the next version. Do not delete published
images either: the chart names them by digest.
