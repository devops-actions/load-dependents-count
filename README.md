# Load Dependents Count

A GitHub Action that scrapes dependent repository counts from GitHub's dependents page using Playwright browser automation.

## Usage

### Option 1: Inline repo list

```yaml
- uses: devops-actions/load-dependents-count@bca32b6ebb167983f11d275f4eb7ad7497b657bc # v1.0.1
  with:
    repos: '["devops-actions/action-get-tag", "devops-actions/actionlint"]'
    output-file: repo-usage.json
```

### Option 2: Scope file (compatible with [openssf-scorecard-monitor](https://github.com/ossf/scorecard-monitor))

```yaml
- uses: devops-actions/load-dependents-count@bca32b6ebb167983f11d275f4eb7ad7497b657bc # v1.0.1
  with:
    scope-file: ossf-reporting/scope.json
    output-file: ossf-reporting/repo-usage.json
```

### Using the outputs

```yaml
steps:
  - uses: devops-actions/load-dependents-count@bca32b6ebb167983f11d275f4eb7ad7497b657bc # v1.0.1
    id: dependents
    with:
      repos: '["devops-actions/action-get-tag"]'

  - run: echo "Results: ${{ steps.dependents.outputs.results }}"

  - run: cat ${{ steps.dependents.outputs.output-file }}
```

## Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `repos` | One of `repos` or `scope-file` | | JSON array of `"org/repo"` strings |
| `scope-file` | One of `repos` or `scope-file` | | Path to a scope.json file |
| `output-file` | No | `repo-usage.json` | Path to write the JSON results |

Both `repos` and `scope-file` can be provided simultaneously — results are merged (deduplicated).

## Outputs

| Output | Description |
|---|---|
| `results` | JSON string with dependent counts, e.g. `{"org/repo": 123}` |
| `output-file` | Path to the generated JSON file |
| `failed-repos` | JSON array of the repositories without a count, e.g. `["org/repo"]`, or `[]` when all counts were loaded |
| `changes` | JSON string with the difference per repository since the last run, e.g. `{"org/repo": 5}` |

`failed-repos` and `changes` are not in `v1.0.1`. They will be available in the next release.

## Failed repositories

When the count of a repository cannot be loaded or read, the repository is left out of `results` and the output file, and listed in `failed-repos` and the job summary. A count of `0` always means that GitHub shows 0 dependents.

Failed repositories do not fail the step. If you want that, check the output in a next step:

```yaml
  - if: steps.dependents.outputs.failed-repos != '[]'
    env:
      FAILED: ${{ steps.dependents.outputs.failed-repos }}
    run: |
      echo "::error::No dependents count for: $FAILED"
      exit 1
```

## Changes since the last run

If the output file already exists, the action compares the new counts with it before overwriting it. The differences are in the `changes` output and the job summary. To use this, keep the file between runs, for example by committing it and checking out the repository before this action runs.

- On a first run there is nothing to compare with, so `changes` is `{}`.
- A repository without a previous count is shown as `new` in the summary and is not in `changes`. This is also the case for a repository that failed in the last run.
- A repository that failed in this run is not in `changes`. The summary shows its previous count.

## Output file format

```json
{
  "devops-actions/action-get-tag": 677,
  "devops-actions/actionlint": 311
}
```

## Scope file format

The scope file follows the same format as [openssf-scorecard-monitor](https://github.com/ossf/scorecard-monitor):

```json
{
  "github.com": {
    "devops-actions": {
      "included": [
        "action-get-tag",
        "actionlint"
      ]
    }
  }
}
```

## Step Summary

The action writes a markdown table to the GitHub Actions job summary with each repository, its dependent count and the change since the last run. Repositories that failed are listed below it with the reason.

## Running the tests

The tests do not call GitHub and only need Python:

```bash
python -m unittest discover -s tests -v
```
