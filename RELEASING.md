# Releasing to PyPI and npm

Three packages are published from this repository, all with the same version number:

- `agent-tracedown` on PyPI: the Python SDK, in `sdk/python`
- `agent-tracedown-server` on PyPI: the server, in `server`
- `agent-tracedown` on npm: the TypeScript SDK, in `sdk/typescript`

## One-time setup (about 10 minutes)

1. Create an account at [pypi.org](https://pypi.org/account/register/) and turn on two-factor authentication. PyPI requires it.
2. Go to **Your account → Publishing → Add a new pending publisher**. Add one pending publisher for each package:

   | Field | First package | Second package |
   |---|---|---|
   | PyPI project name | `agent-tracedown` | `agent-tracedown-server` |
   | Owner | `nbn07` | `nbn07` |
   | Repository name | `agent-tracedown` | `agent-tracedown` |
   | Workflow name | `release.yml` | `release.yml` |
   | Environment name | `pypi` | `pypi-server` |

   The environments differ on purpose: PyPI accepts only one pending publisher per repository, workflow and environment.
3. On GitHub, go to **Settings → Environments → New environment** twice, to create `pypi` and `pypi-server`. You can require your own approval before each release; leave "Prevent self-review" off, or you can't approve your own release.

A pending publisher does not reserve the name. Publish soon after setting it up.

### npm (for the TypeScript SDK)

npm uses trusted publishing too: no token is stored.

1. Create an account at [npmjs.com](https://www.npmjs.com/signup) and turn on two-factor authentication.
2. On GitHub, go to **Settings → Environments → New environment**, name it `npm` and save.
3. On npmjs.com, open the package → **Settings → Trusted Publisher → GitHub Actions**, and enter owner `nbn07`, repository `agent-tracedown`, workflow `release.yml`, environment `npm`. Allow **npm publish**.
4. Optional, recommended: package **Settings → Publishing access → Require two-factor authentication and disallow tokens**.

A trusted publisher can only be added to a package that already exists. Version 0.3.0 was published once with a short-lived token for that reason; the token has been deleted. A brand-new package would need the same first step.

## Each release

1. Set the same version in `sdk/python/pyproject.toml`, `server/pyproject.toml` and `sdk/typescript/package.json`. Update both the top-level and root package versions in `sdk/typescript/package-lock.json`. Also update `SDK_VERSION` in `sdk/python/agent_tracedown/tracer.py` and `sdk/typescript/src/version.ts`, and `__version__` in `server/tracedown_server/__init__.py`.
2. Check the exact tag locally from the repository root with Python 3.12. Replace the example version in both commands with the new release version.
   ```bash
   python scripts/check_release_version.py v0.6.2
   ```
3. Commit and push the changes, then tag that commit and push the tag.
   ```bash
   git tag v0.6.2 && git push origin v0.6.2
   ```

## What blocks a release

For a `v*` tag, `release.yml` calls the same `ci.yml` used on branches and pull requests. It runs the full Python suite, checks the generated web API types, and requires holdout `exact@1` of at least 95%. The TypeScript SDK tests, framework integrations and both web builds also have to pass.

In parallel, the release build checks the tag, builds and checks the Python distributions, and verifies the bundled web app. Both PyPI jobs, npm and the container publishing workflow wait for **both CI and the release build** to succeed. Each destination publishes independently once the checks pass. A failed upload cannot roll back a different registry. Main and PR image builds remain build-only.

These checks protect Tracedown itself. For an individual agent, run the [trace-backed regression gate](docs/regression.md) in that agent's CI before its deployment.

Open the GitHub Actions run and look under **Artifacts**, even when a check fails. Each `core-py*` artifact contains the available `junit.xml` and `bench.json` reports plus `run.txt` with the Git SHA, run ID, attempt and Python version. A failed test does not skip the benchmark. The `sdk-node*` and `framework-*` artifacts identify the matrix entry, SHA, run ID and attempt in their names and contain the available JUnit reports.

To try the build locally first: `pip install build twine && python -m build sdk/python --outdir dist && python -m build server --outdir dist && twine check dist/*`.
