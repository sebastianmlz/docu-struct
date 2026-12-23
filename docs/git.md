# Git workflow

The project uses GitHub Flow. `main` is always ready to release. Every change goes through a short-lived branch and a pull request.

## Issues

Every change starts with an issue, except [dependency updates](#dependency-updates):

- Type: `Feature` (new capability), `Bug` (something that fails) or `Task` (documentation, infrastructure, maintenance).
- A milestone, and labels when they help.
- Acceptance criteria as checkboxes.

## Branches

Create the branch from `main`. Names are in English, lowercase, with hyphens.

| Prefix | For |
| --- | --- |
| `feat/` | New capabilities |
| `fix/` | Bug fixes |
| `docs/` | Documentation only |
| `chore/` | Dependencies, tooling and maintenance |
| `ci/` | GitHub Actions workflows |
| `release/` | Preparing a version, for example `release/1.0.0` |

## Commits

[Conventional Commits](https://www.conventionalcommits.org/) in English, one per finished task, with the issue number:

```text
fix(tables): place continued rows by column name (#8)
```

Do not add co-author trailers or tool credits to commits, issues or pull requests.

## Pull requests

`main` is protected. It only accepts pull requests.

1. Push the branch and open a pull request with a Conventional Commits title.
2. In the description, write a short summary, how it was tested and `Closes #N`.
3. Wait for the check `gate` to pass. `main` requires it.
4. Merge with **Create a merge commit**, the only method `main` accepts, so each task keeps its commit.
5. Delete the branch.

To clean up locally:

```bash
git switch main && git pull --ff-only && git fetch --prune && git branch -d <branch>
```

## Dependency updates

Dependabot opens weekly pull requests for the GitHub Actions and the Python dependencies. They do not need an issue.

The version of uv is updated by hand, in the `Dockerfile` and in `.github/workflows/ci.yml`.

## Releases

Versions follow [SemVer](https://semver.org/).

1. Create a `release/x.y.z` branch.
2. Set the version in `pyproject.toml`, run `uv lock` to update `uv.lock`, and add the changes to `CHANGELOG.md`.
3. Merge it through a pull request.
4. Wait for CI on `main` to pass for the merge commit of the release pull request. Tag that same commit as `vx.y.z` and push the tag.

The Release workflow checks that the tag matches the version in `pyproject.toml`. It adds `x.y.z`, `x.y` and `latest` to the image that CI published. It does not build. A commit that only changes documentation has no image.
