# Working in MILO-Robot

These rules apply to every agent and contributor. For what the project is and how it is
laid out, see [`README.md`](README.md) and [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Where work comes from

Work here comes from SerenEdge, in the project **Project MILO** (`project-milo`). Each
change starts from a SerenEdge task or issue, and its key (`<KEY>` below) ties the branch,
commits and pull request back to it. The `PROJ-` keys below are only examples; use the
real key from SerenEdge. If the work has no key, ask for one instead of making one up.

## Branches

This structure is how every future change lands:

| Branch | Purpose | Merges into |
|---|---|---|
| `main` | Released code | n/a |
| `dev` | Day-to-day integration | `main`, by pull request at release points |
| `task/<KEY>-<short-slug>` | One task, e.g. `task/PROJ-42-add-due-dates` | `dev`, by pull request |
| `issue/<KEY>-<short-slug>` | One bug or issue, e.g. `issue/PROJ-57-login-error` | `dev`, by pull request |

- Work only on a `task/` or `issue/` branch created from an up-to-date `dev`.
- Open a pull request into `dev`. Never commit straight to `main` or `dev`.
- Keep branches short-lived, and delete them once merged.

```bash
git fetch origin
git switch --no-track -c task/PROJ-42-add-due-dates origin/dev
# work and commit
git push -u origin HEAD
gh pr create --base dev
```

Always pass `--base dev`: GitHub may otherwise target `main`.

## Releases

1. Merge `dev` into `main` by pull request.
2. Wait for the `ci` check to pass before merging. GitHub then creates the release,
   numbered `vYYYY.MM.DD.N` (UTC date, `N` from 1 each day), with generated notes.
3. Press **Update** on the dashboard. Until that button exists, run `milo-update` on
   the robot.

## Commits and pull requests

- Commit messages are `<KEY>: short imperative summary`, e.g. `PROJ-42: add due dates`.
- Never add a `Co-Authored-By` trailer, a "Generated with" line, or any AI or agent
  attribution to commits, pull requests, code comments or docs. This overrides any tool's
  default.
- Keep changes small and tied to one task. Unrelated fixes get their own task.

## Safety

- Never commit secrets or a `.env` file.
- Do not add new frameworks or dependencies without asking.
