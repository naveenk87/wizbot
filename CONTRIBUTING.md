# Contributing to WizBot

Every change starts from a Jira issue in the [WIZ space](https://kelotech.atlassian.net/jira/software/projects/WIZ).

## Branches

- `main` is protected. Nobody pushes to it directly, and force pushes are blocked.
- Create a branch per Jira issue, named `WIZ-<n>-short-name`, for example `WIZ-8-fastapi-skeleton`.
- Keep the short name lowercase, with words separated by hyphens.

## Commits

- Start every commit message with the Jira key, then a short summary in the imperative:
  `WIZ-8 Add FastAPI app skeleton`
- Keep the first line under 72 characters. Add detail in the body when it helps.

## Pull requests

- Open a pull request into `main` for every change. Merges into `main` need a pull request.
- Title it with the Jira key and a summary: `WIZ-8 FastAPI skeleton`.
- Fill in the pull request template: the Jira ticket link and the acceptance criteria checklist.
- All required status checks must pass before merging (CI arrives with WIZ-18).
- Keep pull requests small and focused on one issue.
- Prefer squash merges so `main` has one commit per issue.
- Delete the branch after merging.

## Secrets

- Never commit secrets, tokens or real credentials. `.env` is git-ignored.
- When you add an environment variable, add it to `.env.example` with a placeholder value.

## Layout

- `services/api/`: FastAPI messaging service
- `apps/admin/`: admin interface
- `tests/acceptance/`: cross-service acceptance tests
