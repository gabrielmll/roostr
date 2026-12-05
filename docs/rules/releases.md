# Release Standard

Every Roostr release follows Semantic Versioning (`vX.Y.Z`) and publishes a matching GitHub Release in English.

## 1. Version Bump and Artifacts

1. Update the version string in `pyproject.toml` and `src/roostr/__init__.py`, then run `uv lock`.
2. Commit on `main` with `chore(release): bump version to X.Y.Z`.
3. Tag the commit as `vX.Y.Z` and push both `main` and `vX.Y.Z`.
4. Build distribution files (`rm -rf dist && uv build`) and attach both `dist/roostr-X.Y.Z-py3-none-any.whl` and `dist/roostr-X.Y.Z.tar.gz` to the GitHub Release.
5. Pass release notes via `--notes-file` so Markdown line breaks render accurately.

## 2. Title Format

```text
vX.Y.Z — Short Summary
```

Use an em dash (`—`) and title case in English. Summarize the main user-facing themes in 3 to 8 words. Do not use emojis or trailing periods.

## 3. Body Template

Write the body in English with no decorative emojis. Omit sections that have no entries (`Features`, `Fixes`, `Breaking Changes`, `Contributors`). Include `Contributors` only when external contributors authored commits in the release.

```markdown
<One sentence summarizing the focus of the release.>

## What's Changed

### Breaking Changes
- **<Short title>** ([#N](https://github.com/tiagoornelas/roostr/pull/N)): <migration or behavior impact>.

### Features
- **<Short title>** ([#N](https://github.com/tiagoornelas/roostr/pull/N)): <user-facing change in 1-2 sentences>.

### Fixes
- **<Short title>** ([#N](https://github.com/tiagoornelas/roostr/pull/N)): <what was fixed in 1-2 sentences>.

## Contributors
Thanks to @<handle> for <brief contribution note>.

**Full changelog**: https://github.com/tiagoornelas/roostr/compare/vPREV...vX.Y.Z
```

Omit the **Full changelog** line only on the first release tag that has no prior release tag.
