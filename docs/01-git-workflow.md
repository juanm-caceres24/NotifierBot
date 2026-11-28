# Git Workflow Guide

This repository follows a **Simplified Solo Git Flow** to maintain a clean, auditable history and reliable versioned releases.

---

## 1. Branch Model

| Branch | Purpose | Rules |
| :--- | :--- | :--- |
| `main` | Stable, tested milestones/releases. | **Never commit directly.** Only receives `--no-ff` merges from `development` (releases) or `hotfix/*`. Tagged with annotated `vX.Y.Z` tags. |
| `development` | Active integration branch. | Must always pass `./scripts/test.sh`. |
| `feat/<topic>` | New features or modules. | Branched from `development`; merged back with `--no-ff` and deleted once integrated. |
| `fix/<topic>` | Bug fixes during development. | Branched from `development`; merged back with `--no-ff` and deleted. |
| `hotfix/<topic>` | Urgent fix on a released version in `main`. | Branched from `main`; merged back into both `main` and `development`. |

---

## 2. Commit Message Convention (Conventional Commits)

All code, comments, docstrings, documentation, tests, branch names, commit messages, merge messages, and release tags are written in **English**.

Format:

```text
<type>(<scope>): <short imperative description>
```

Common types: `feat`, `fix`, `test`, `docs`, `refactor`, `build`, `chore`.

---

## 3. Standard Commands

### Start a Feature Branch
```bash
git checkout development
git checkout -b feat/my-feature
```

### Merge a Feature into `development`
```bash
./scripts/test.sh
git checkout development
git merge --no-ff feat/my-feature -m "merge: integrate feat/my-feature into development"
git branch -d feat/my-feature
```

### Cut a Release to `main`
```bash
./scripts/test.sh
git checkout main
git merge --no-ff development -m "release: v0.1.0 core config, mapping, router, and atomic state"
git tag -a v0.1.0 -m "v0.1.0: core config, mapping, router, and atomic state"
git checkout development
```

---

## 4. Repository Hygiene
- Never commit `/configs/`, `data/`, `logs/`, `.env`, `.venv/`, or `__pycache__/` (enforced by `.gitignore`).
- Keep only minimal, generic, secret-free starter templates under `templates/configs/`.
- Update `docs/` and `tests/` inside the same feature branch as the code they document or verify.
