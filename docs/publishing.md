# Publishing Agent LB

Use [Publish to PyPI](../.github/workflows/publish.yml) for manual dry runs
and releases. Merges, tags and GitHub releases do not trigger an upload.

## One-time setup

1. A repository administrator creates the `pypi-publish` GitHub environment,
   adds a custom deployment branch policy with only the `main` branch, and adds
   required reviewers.
   Choose whether to allow the person starting the run to approve it.
2. The PyPI owner configures a [pending Trusted Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
   for project `agent-lb`, owner `rails-so`, repository `agent-lb`, workflow
   `publish.yml`, environment `pypi-publish`. Use the project's publishing
   settings for an existing project. No PyPI token is needed. A pending
   publisher does not reserve the name.
3. After the first successful upload, invite the agreed co-owners through
   the project's PyPI collaborator settings.

## Prepare and review

1. Agree on a fresh version. Update `pyproject.toml`, `app/__init__.py`
   and `frontend/package.json` together in a PR. Run `uv lock`, review
   `uv.lock` and run `make package`. Use the normalized Python version from
   the wheel metadata for the workflow input. For example, `1.2.0-beta.3`
   becomes `1.2.0b3`.
2. After merge, wait for the latest successful `ci.yml` push run on `main` for
   the selected commit. Open
   **Actions → Publish to PyPI → Run workflow** on `main`. Enter the version
   and leave `publish` unchecked. By default the run selects the dispatch
   commit. To select an earlier commit, supply its full 40-character SHA.
   The commit must be on the selected branch and include the release tooling.
3. Review the commit, wheel, source distribution and SHA-256 hashes in
   the run summary and artifacts. A dry run checks PyPI availability, builds
   and tests the package, and runs strict Twine checks. It skips the live
   environment, tag and CI checks. Artifacts expire after seven days.

## Publish

Repeat the dispatch on `main` with the reviewed commit SHA and version,
this time checking `publish`. The live run builds its own artifacts. Review
**that run's** summary and files before approving the environment. The
upload job checks the retained files against the manifest and uses PyPI
Trusted Publishing. It cannot rebuild the package.

The final job verifies both filenames and hashes against PyPI before
creating the GitHub release at the selected commit. The tag format is
`agent-lb-v<VERSION>` to keep releases separate from inherited Codex LB
tags. Python prereleases are marked as prereleases on GitHub.

## Recover a failed run

- Before upload, correct the failure and rerun preparation. If approval
  expired, start a fresh run and review the new artifacts.
- If an upload failed or its result is uncertain, check
  `https://pypi.org/pypi/agent-lb/<VERSION>/json` against the retained
  manifest. Allow time for the index to update. Only retry the upload if
  neither file reached PyPI. For a partial upload, keep the original
  artifacts and have a maintainer reconcile the missing file. Stop on a
  digest mismatch. Never replace a published file or move an existing tag.
- If both files match and only GitHub finalization failed, use **Re-run
  failed jobs** to repeat verification and release creation. If GitHub
  already created the release, confirm its tag points at the reviewed
  commit. If the upload job failed despite both files matching, finish
  the GitHub release manually at that commit without uploading again.
