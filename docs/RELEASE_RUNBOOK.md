# Release runbook

Single entry for publishing the CLI, the Mac client and the iPhone client. When asked to release,
read only this page. Open another guide only when a phase failure names it.

## Decisions (owner, 2026-10-27)

- `scripts/release.py` drives every release. Do not hand-edit version files, copy export recipes
  from task directories, or write one-off build, install or verification scripts.
- Default scope: every component that `plan` recommends, meaning product commits since its
  current version and release notes ready. Ask the owner only when `plan` recommends nothing,
  or when it reports a hold or missing notes that you cannot resolve from the commits.
- Gates: a new test failure or new compiler/build warning blocks publication. An entry
  registered in `scripts/release_known_issues.json` (in `cli/` or `apple/`) passes and is
  listed in the summary. Register an entry only with its origin, reason, residual risk,
  follow-up and evidence. On macOS the CLI suite must pass completely. Linux test failures may
  match registered environment-specific entries. A new dependency pin must also reach the `test`
  workflow's install step and its `cache-dependency-path`: the release resolves through
  `uv sync --frozen`, so a pin missing from CI turns `main` red and stalls the release
  workflow's `require-tests` job without failing any release lane (2026-11-16,
  `agent-session-control` 0.1.3).
- Versions below 1.0 jump straight to 1.0.0 (owner, 2026-11-19): select those components and pass
  `--bump major`, which takes each of them to `1.0.0` in one step. A component already at 1.0 or
  above keeps its normal step and stays unpublished when only the 0.x components are being
  raised, because a version milestone changes no code of its own.
- **Coupled CLI & Mac versions and release order (owner, 2026-11-20):** `cli` and `mac` share one
  synchronized `X.Y.Z` version line; `ios` stays independent (`1.0.221+`). Whenever either `cli` or
  `mac` has product changes (or their current versions differ), `plan` recommends **both** at the
  same synchronized next version (`max(cli, mac)` plus the highest requested step). If one side has
  zero product commits and no manual `## Unreleased` entry, `start` automatically prepends
  bilingual version-sync notes for that partner; any block or `Release: hold` on either side holds
  both. `start` automatically couples `cli` and `mac` whenever either is selected (`--components ios`
  remains iPhone-only), and `mac.publish` waits for `cli.verify` to succeed before publishing Mac
  assets and Homebrew Cask so Mac clients always find the matching CLI version already published.
- Version-only milestone release: `plan` recommends nothing by design because no product commits
  exist. Write notes that state behavior is unchanged from the current version, commit only the
  changelogs, then `start --components <list> --bump major`.
- Per-release evidence (logs, receipts, checksums, screenshots) stays in the release workspace.
  Guides record only durable findings.
- iPhone delivery succeeds once the AppShelf upload is verified. If direct installation fails,
  report it together with the Safari installation steps. Diagnosing MDM or AppShelf is a
  separate task. Report `verified_mdm` as an installation confirmed on enrolled devices,
  while keeping the configured target's installation unverified unless separately checked:
  the MDM records do not map device IDs to CoreDevice names. An unavailable or unverified
  target is not proof that the app is absent. The 1.0.12 release driver's summary incorrectly
  labels these states as `not installed`; inspect `logs/ios.deliver.log` for older releases and
  check the target directly when it becomes available.

## Commands

Run from the Corral workspace root. Every command prints one compact JSON object.
`start` launches the release drivers in the background. Run the potentially nine-minute `wait`
in a background worker with completion/failure notification, never as a blocking foreground tool call;
continue the same run through publication and verification. Use `status` for a one-shot check.

```bash
python3 cli/scripts/release.py plan                    # versions, changes, notes, recommendation
python3 cli/scripts/release.py start                   # bump, commit, snapshot, start background run
python3 cli/scripts/release.py start --components cli,ios
python3 cli/scripts/release.py wait                    # until done, a new failure, or 9 minutes
python3 cli/scripts/release.py status                  # one-shot state without waiting
python3 cli/scripts/release.py resume                  # restart stopped lanes after fixing the cause
python3 cli/scripts/release.py summary                 # links and limits for the final reply
python3 cli/scripts/release.py rehearse --components mac,ios   # non-publishing phases only
```

`--bump minor|major` overrides the patch step. A `Release: minor` or `Release: major` line
under `## Unreleased` has the same effect. `Release: hold <reason>` keeps the component out
of the default scope.

When default `python3` is 3.15+ while `agent-session-control` pins `<3.15`, run `release.py`
with Python 3.12 and `CORRAL_CLEAN_PYTHON=/opt/homebrew/bin/python3.12` so `cli.env` and
clean-venv install checks resolve a compatible wheel (details: `DEVELOPMENT_ENVIRONMENT_GUIDE.md`).
Environment-improvement item: have `release.py` auto-select a supported `<3.15` interpreter for
`CORRAL_CLEAN_PYTHON` (not implemented).

## Release notes

`plan` reads `## Unreleased` in `cli/CHANGELOG.md` and `apple/CHANGELOG.md`. Each must hold
`### English` and `### 简体中文` with user-visible changes. When `plan` reports
`notes: missing`, write the notes from the listed commit subjects, commit only the changelog,
and rerun `plan`. `start` turns the section into the version heading for publication.
Current limitation: the iOS driver passes only the first bullet, truncated to 200 characters,
to `ios-deliver`, rather than the complete bilingual body. The changelog retains both
languages, but this does not establish bilingual notes on AppShelf. Follow-up: preserve the
complete English/Chinese notes through the upload and verify the returned Notes field;
the [shared AppShelf guide](~/.config/agentsync/docs/APPSHELF_INSTALL_SHELF_GUIDE.md) owns
multipart text-field caveats. This limitation does not relax the bilingual release requirement.

## Phases

`start` commits only the version files and changelogs, clones each repository at that commit
into `~/.config/corral/development/releases/<id>/`, and runs one detached driver per lane.
Each phase runs through `agent_workflow.py`, so the machine-wide resource locks shared with other
agents apply, and a busy resource is awaited rather than failed:

| Lane | Phases |
|---|---|
| CLI | `cli.env` → `cli.gate` (full macOS suite) → `cli.build` (macOS universal2 plus four Linux wheels and sdist; warnings gate) → `cli.linux` (built manylinux wheel and full suite on the Linux host; failures gate) → `cli.tag` → `cli.publish` (GitHub assets, checksums, Homebrew formula) → `cli.verify` → `cli.install` (local editable install and Homebrew upgrade/test) |
| iPhone | `ios.build` (Release device build; warnings gate) → `ios.deliver` (`ios-deliver`: AppShelf upload plus direct install when the phone is reachable) → `ios.push` (only without a Mac release, which pushes the commit itself) |
| Mac | `mac.export` (sanitized public tree; privacy preflight) → `mac.public` (public checkout commit) → `mac.analyze` (Debug build and static analysis; warnings gate) → `mac.prepare` (Developer ID archive; warnings gate) → `mac.install` (local install, relaunch, host connection check) → `mac.publish` (notarization, GitHub release, update feed, Homebrew Cask) |

A gate failure stops its own lane before anything is published. The other lanes continue.
`rehearse` runs the same phases in a scratch workspace with versions bumped only inside the
clones. It skips tagging, pushing, uploading, publishing and installing.

## When a phase fails

`wait` and `status` report the failed phase, the reason, the log path and at most 20 relevant
lines. Read the full log only when those lines do not explain the failure. `wait` returns as soon
as a phase fails, so you can fix that lane while the others keep running. Fix the cause, then run
`resume`: it restarts only stopped lanes and skips phases that already succeeded. Code fixes to
`release.py` itself take effect on resume. For a source fix the release needs, commit it on
`main`, then run `resume --refresh cli` (or `apple`): the pinned clone fast-forwards to it and
that repository's lanes rerun from the start. Refresh is refused once a lane has published.

- Privacy preflight: add the value to `replace_all` in the private recipe so every exported
  file is covered, or add a per-path rule there. If a `replacement_file` is stale, refresh the
  file and its `source_sha256`. The recipe format is in
  [PUBLIC_SOURCE_EXPORT_GUIDE](PUBLIC_SOURCE_EXPORT_GUIDE.md).
- Fresh iOS-only workspace reports missing `logs/ios.deliver.log` after delivery: reconcile the durable `ios-deliver` job before retrying any external effect. A workflow-backed build writes its log outside the release workspace, so it does not create the release's `logs/` directory. `Context.log()` must create that parent for directly written phase logs. For affected older drivers, create only the release workspace's `logs/` directory and `resume`; the existing artifact/device job reuses its confirmed upload and installation. Do not rebuild, reinstall or upload a different artifact merely because recording its result failed.
- `CoupledReleaseTests` must run in a standalone CLI checkout. The CLI CI checkout has no sibling Apple repository; use temporary CLI and Apple changelog/version fixtures for the release planner and starter tests. A missing sibling `apple/CHANGELOG.md` or `apple/project.yml` is a fixture defect, and does not justify skipping the coupling checks.
- Python 3.10 public CI can fail editable official-plugin installation with `invalid_plugin` when console-script discovery imports the Python 3.11-only `tomllib`. The supported Python 3.10 path needs the `tomli` backport declared in the runtime dependencies and used for TOML parsing; verify the actual installed Python 3.10 path and the tagged CI before treating the release workflow as healthy.
- New warning: fix it if it is in owned code. Otherwise register it with an assessment.
- New Linux failure: fix it. Register it only after showing that it also fails on the
  previous release tag on the same host, or after you have identified an environment cause.
- Leak-gate block on the public tag push (2026-11-17): the updated `generic-api-key` rule
  flagged three public-by-design values — the Developer Team ID inside the Keychain access
  group (also public in `project.yml`), a SHA-256 asset hash in the ChatDiagrams manifest and
  the Sparkle `SUPublicEDKey`. Verify each is a non-secret, then append the reported `fp:`
  lines with a review comment to the private `.leakignore` **and** to
  `~/.config/corral/release/apple-export/files/.leakignore`, and set the recipe's
  `.leakignore` `source_sha256` to the private file's digest. The prepared public checkout is
  one commit that publish must recreate, and `resume --refresh` is refused once `mac.install`
  succeeded, so the exempted copy reaches a tag only through a new release: restate the
  pending notes under `## Unreleased` and replace the unpublished version's section with one
  `Not published. Its changes ship in <next>.` line.
- A private tag can land before the same public CLI tag is rejected. Compare the pinned tag's
  history with the fetched public `main`, and validate any flagged test literal against the
  infrastructure inventory without printing the address. In the 1.0.4 run, both flagged fixture
  values matched live interfaces; the offending commit was not present on public `main`.
  Never allowlist real endpoints, skip the gate or move the accepted private tag. Per owner
  decision (2026-11-27), `cli.tag` now pushes full history only to private `origin` and exports
  a sanitized `git archive HEAD` snapshot commit onto public `github/main` (retaining full
  `leakgate` checks on the public push) so private commit ancestry never reaches GitHub. Future
  network tests should use deliberately synthetic fixtures unrelated to any actual interface or
  overlay address.
- A concurrent iPhone shipment can advance private Apple `main` while a Mac release notarizes. If the Mac tag was accepted and only `main` was rejected as non-fast-forward, use a clean checkout of current private `main` to merge the pinned Mac release commit. Review the merge against the new parent: only the Mac version/build and its release notes should change; the iPhone version and source must stay intact. Push a fast-forward update, confirm the original tag did not move, then `resume` the same prepared artifacts. The merged main commit does not become the Mac artifact source.
- Network or notarization interruption: `resume` reuses confirmed artifacts and receipts. Reconcile an unknown external outcome against the target first; do not assume every backend offers exactly-once publication. If a newer version has since shipped, do not resume an older release over its current feed or Homebrew entry.
- A detached Mac `public-source-push` can fail with Keychain error `-25320` and `could not read Username for 'https://github.com'`, even after notarization (observed in 1.0.12). Inspect the phase's `public-source-push*.log` and reconcile the public state before retrying. A later release succeeded; the original credential failure was not independently repaired or retested.
- `mac.publish` read timeout after upload (2026-11-19): the anonymous digest check of an already
  uploaded asset (`download()` in `publish_public_release`) read-timed out, so the release existed
  with every asset while the latest flag, feeds, source release and Homebrew Cask stayed undone.
  Compare the release's asset digests with the workspace artifacts, then `resume`: an existing
  release and its matching assets are re-verified instead of recreated, no duplicate appears, and
  the remaining steps complete. In particular, the shared AppShelf guide documents that an upload retry without a confirmed receipt can create a duplicate shelf release.

### Hosted CLI release diagnostics

The 1.0.1 GitHub release workflow ran the Node 20 declarations in checkout, setup-python, artifact upload/download, and the release action under Node 24. Their bundles emitted `punycode`, `url.parse()`, and `Buffer()` deprecations. The full release workflow passed; these are action-runtime dependencies, not modules shipped in Corral. Upgrade to releases whose action metadata declares a supported runtime and recheck every build and publication job before the legacy runner path is removed. See [GitHub's runtime notice](https://github.blog/changelog/2025-09-19-deprecation-of-node-20-on-github-actions-runners).

Root-pip notices came from Maturin's disposable Linux wheel build containers. They did not change the host or installation path, and all four Linux wheels were published with verified checksums. If the builder image starts enforcing a different interpreter policy, validate a supported image or isolated build environment rather than suppressing the warning on runners.

## Private configuration

`~/.config/corral/release/` stays outside every repository:

- `config.json`: `linux_host` (an SSH alias) and `ios_device` (the `ios-deliver` device name).
- `apple-export/recipe.json` and its replacement files: the single maintained public-export
  recipe for the Apple repository.

## Final reply

Report what `summary` returns: the published version links, the local installation result,
the iPhone delivery outcome, matched known issues and remaining limits. Do not copy logs.

<!-- 该文档整理/压缩于 2026-11-15 -->
