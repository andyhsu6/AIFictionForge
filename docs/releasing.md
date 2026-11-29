# Releasing

How the version number is stored, read, and cut. Contributors need only
[Single source](#single-source) and [Who may change the version](#who-may-change-the-version).

## Single source

`frontend/package.json` → `version` (plain SemVer, **no `v`**) is the only place the version is
written. Everything else only reads it. The footer does render a `v`: `getVersionString()` in
`frontend/src/config/version.ts` returns `` `v${VERSION_INFO.version}` ``, so `1.7.0` stored in
`package.json` shows up as `v1.7.0` in the UI — the prefix is display chrome, not a second number.

| Consumer | Path | Notes |
|---|---|---|
| UI footer | `vite.config.ts` `define` → `VITE_APP_VERSION` → `frontend/src/config/version.ts` → `AppFooter.tsx` | Same `define` injects `VITE_BUILD_TIME`. Fallback is `'dev'`, a non-version token, so a broken injection is visible rather than plausible |
| Backend / OpenAPI | `backend/app/config.py` `resolve_app_version()` → `settings.app_version` → `FastAPI(version=...)` in `backend/app/main.py` | Feeds `/docs` and `/openapi.json`, plus the fallback `/` route used when `backend/static/` is not built |
| Git tag | `scripts/release.sh ship` creates an annotated `v<version>` | The tag *is* the release; no GitHub Release |

`resolve_app_version()` runs a three-level local chain — non-empty `APP_VERSION` env →
`frontend/package.json` → `dev` — and treats an empty or whitespace-only env value as unset.
Empty is not hypothetical: a bare `APP_VERSION=` in a local `.env` is *present but empty*, which
pydantic would otherwise take as explicit and show a blank version in `/docs`.
`backend/.env.example` declares no `APP_VERSION`: the version is a build/package product, not
configuration. A non-empty `APP_VERSION` in a local gitignored root `.env` does outrank the chain
(that is the override hatch working) — a stale line there keeps serving an old number on `:8008`.

## Cutting a release

Two commands, both from a clean `main`. Give `--root` a **literal absolute repo path**, never
`"$PWD"`: this project keeps several checkouts as git worktrees and a background task can reset the
shell's working directory, so `$PWD` can silently resolve to the wrong checkout — and these
subcommands commit and tag whatever `--root` points at.

    bash <abs-repo-path>/scripts/release.sh \
      --root <abs-repo-path> prepare 1.7.0 --notes-file /tmp/notes.md
    #   branch chore/release-v1.7.0 + `## [1.7.0] - YYYY-MM-DD` + bumped package.json
    #   prints copy-ready push / gh pr create lines (prefix with RELEASE_PROXY_PREFIX if a proxy is required)
    #   ...push, open the release PR, get it reviewed, merge it, then:
    bash <abs-repo-path>/scripts/release.sh \
      --root <abs-repo-path> ship 1.7.0
    #   tags the merged `chore(release): v1.7.0` commit and re-runs the full check
    #   prints, but never runs:
    git -C <repo> push andy main --follow-tags
    cd <repo>/frontend && npm run build     # 8008 single-port entry; backend/static is gitignored

- **Where `--notes-file` comes from.** Nobody hand-writes it from scratch: the release agent
  inventories the commits since the last reachable anchor (highest reachable `v*` tag) and drafts the
  summary (`### Added/Changed/Fixed` plus `- ` entries — `prepare` rejects a file with no `- ` lines);
  the maintainer approves that summary before `prepare` runs. Its body is then inserted verbatim as
  the new `## [<version>]` section, so what is approved is what ships.
- **Optional proxy prefix.** `scripts/release.sh` leaves `RELEASE_PROXY_PREFIX` empty by default so
  copy-ready commands work out of the box without assuming a local proxy port. When pushing or
  creating PRs requires a proxy, pass `RELEASE_PROXY_PREFIX="https_proxy=http://<host>:<port>"`.
- **Nothing ever pushes.** No subcommand pushes, opens a PR, or publishes; they print ready-to-run
  lines and you decide. `scripts/tests/run.sh` pins this statically and behaviourally (a local bare
  remote stays at 0 refs through a full prepare + ship).
- `prepare` refuses a dirty tree, a non-`main` branch, and notes without `- ` entries; on a failed
  self-check it rolls back completely, leaving no half-finished branch or commit. While no reachable
  tag exists it also refuses `major`/`minor`/`patch` — deriving from an inherited `package.json`
  value without a reachable anchor could clash with upstream tags — so pass an absolute number.
- `ship` requires the newest released CHANGELOG section and the release commit subject to agree with
  the requested number (and refuses when more than one commit on `main` shares that exact subject),
  refuses an existing tag, and deletes the tag it just made if the three-way check then fails.
- `--with-release` exists and **refuses**: GitHub Releases are out of scope here.
- Wrong version out? Stop and ask the maintainer — deleting or rewinding a pushed tag is destructive
  and not part of this flow.

## Who may change the version

Only the release flow. A normal PR must not edit `frontend/package.json`'s `version` or add a
released `## [x.y.z]` section; user-visible notes go under `## [Unreleased]`
([CONTRIBUTING.md](../CONTRIBUTING.md)).

## Checks

    scripts/check_version_consistency.sh [--root <git-toplevel>] [--ignore-tag-anchor]
    bash scripts/tests/run.sh

The checker is the single implementation of these judgments and `release.sh` asks it instead of
re-deriving them: `--print-anchor` (highest `v*` tag reachable from HEAD, `git tag --merged HEAD`)
and `--print-top-section` (first non-`Unreleased` `## [..]` in `CHANGELOG.md`) exit `0` with the
value, `3` when it is legitimately absent, `2` when the lookup command itself failed. `2` and `3`
stay separate on purpose: collapse them and one broken `git` reads as "no anchor yet", letting a
release out on a false premise. Full check: `0` green, `1` any violation, `2` a precondition that
stopped the rules from running at all (an unusable `--root`, no `node`). That list is deliberately
*not* claimed to be exhaustive — a missing `frontend/package.json` or `CHANGELOG.md` also leaves
nothing to compare, yet exits `1` like a violation — so read the reported lines, not just the code.
Literal detection is anchored to left-hand-side names (`APP_VERSION`,
`VITE_APP_VERSION`, `app_version`, `__version__`) rather than scanning every file for semver shapes,
which would fire on `0.0.0.0` and `127.0.0.1`. `scripts/tests/run.sh` is the falsifiable suite:
baseline plus mutation assertions in throwaway git fixtures — including fixtures past the
64 KB pipe buffer (2103 commits, 6001 tags), because a handful of commits is structurally incapable
of exposing an early-closing pipeline.

While `main` has no reachable `v*` tag anchor yet, the checker is **red with exactly one violation**
— "no reachable tag anchor" — and green with `--ignore-tag-anchor`. That is expected until the
first reachable tag lands on `main`.

## Deliberately no CI gate

Consistency is enforced when a release is cut, not on every PR: the version is consumed at release
time and when someone reads the footer, and no code path branches on it. A PR-level gate would need
an exception mechanism to keep it from blocking the release PRs it also runs on. **Accepted residual
risk:** a contributor bumping `version` in a normal PR is not auto-blocked — review and the next
release's self-check are the only catches, and the fix is a follow-up commit plus a re-tag. Revisit
only if external contributors appear *and* it actually happens; the smallest useful gate checks the
source-vs-CHANGELOG rule alone.
