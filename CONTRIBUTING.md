# Contributing Guidelines for applauncher-runtime

The `applauncher-runtime` uses [Release Please](https://github.com/googleapis/release-please) to automate CHANGELOG generation and semantic versioning. Your PR titles *must* follow Conventional Commit standards (e.g., `feat:`, `fix:`, `chore:`).

> [!CAUTION]
> **Never use `BREAKING CHANGE` in commit/PR bodies or the `!` suffix on commit/PR types (e.g., `feat!:`, `fix!:`).** These tokens cause release-please to automatically bump the major version. Major version increments are reserved for the maintainer's explicit decision — contributors and agents do not decide what constitutes a breaking change for semver purposes.

> [!IMPORTANT]
> **Issue and PR References in Commit & PR Messages:**
> Only use `#NN` notation in commit messages, PR titles, and PR descriptions if they correspond to actual GitHub issues or pull requests. Do **not** use `#NN` notation for internal enumerations of planning docs or triage items (e.g., use `Task NN` or plain text instead), as this creates erroneous links and may result in unintended automatic actions.

## CI & Dependency Management Conventions
- **Dependency Rollup Titles**: Title a PR that updates dependencies the software ships with, such as a monthly rollup, `fix(deps): ...` (e.g., `fix(deps): roll up the December dependency updates`), and give its commit the same subject. Release Please leaves `chore` and `build` commits out of the changelog and opens no release PR for them, so a `chore(deps):` rollup never gets released. Keep `chore(deps):` for updates that ship nothing, such as development, test or CI tooling.
- **Python Package Pins**: `requirements.txt` and the `requirements.txt` of both images in `containers/` pin every installed package to an exact version, including the ones that other packages bring in. When adding or updating a package by hand, pin what it brings in as well, and use versions that are at least seven days old. The two lists in `containers/` are the same; keep them so. `paho-mqtt` is missing from them because `arena-py` requires one exact version and installs it.
- **Python Versions**: Each `Dockerfile` names an exact Python version. Dependabot proposes only patches for the images in `containers/`, because programs written by users run on their Python.
- **GitHub Actions Tag SHA Pinning**: All GitHub Action references in `.github/workflows/` MUST be pinned to the exact commit SHA of the official release tag (e.g., `uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0`).
- **Inline Version Comments**: The inline comment next to the SHA MUST specify the exact tag version used. This enables Dependabot to recognize the release version, generate human-readable SemVer PR titles (`from X.Y.Z to A.B.C`), and automatically update version comments during upgrades.