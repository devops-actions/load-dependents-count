#!/usr/bin/env python3
"""
Fetch repository dependents counts by scraping GitHub's dependents page.
Designed to run as a GitHub Action (Docker-based).

Inputs (via environment variables):
  INPUT_REPOS:       JSON array of "org/repo" strings
  INPUT_SCOPE_FILE:  Path to scope.json file
  INPUT_OUTPUT_FILE: Path to write the output JSON (default: repo-usage.json)

At least one of INPUT_REPOS or INPUT_SCOPE_FILE must be provided.
"""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

PAGE_DELAY_SECONDS = 2
RETRY_DELAY_SECONDS = 5


def resolve_repos():
    """Build a list of 'org/repo' strings from action inputs."""
    repos_input = os.environ.get("INPUT_REPOS", "").strip()
    scope_file = os.environ.get("INPUT_SCOPE_FILE", "").strip()

    repos = []

    if repos_input:
        try:
            parsed = json.loads(repos_input)
            if isinstance(parsed, list):
                repos.extend(parsed)
            else:
                print(f"::error::repos input must be a JSON array, got {type(parsed).__name__}")
                sys.exit(1)
        except json.JSONDecodeError as e:
            print(f"::error::Failed to parse repos input as JSON: {e}")
            sys.exit(1)

    if scope_file:
        # Support running inside GitHub Actions where GITHUB_WORKSPACE is the repo root
        workspace = os.environ.get("GITHUB_WORKSPACE", "")
        scope_path = Path(workspace) / scope_file if workspace else Path(scope_file)

        if not scope_path.exists():
            print(f"::error::scope-file not found at {scope_path}")
            sys.exit(1)

        with open(scope_path, "r", encoding="utf-8") as f:
            scope = json.load(f)

        for platform in scope:
            for org in scope[platform]:
                included = scope[platform][org].get("included", [])
                for repo in included:
                    full_name = f"{org}/{repo}"
                    if full_name not in repos:
                        repos.append(full_name)

    if not repos:
        print("::error::No repositories specified. Provide either 'repos' or 'scope-file' input.")
        sys.exit(1)

    return list(dict.fromkeys(repos))


def parse_count(text):
    """Read the count from link text like "1,048 Repositories". Raises ValueError if there is none."""
    # GitHub adds thousands separators to the count
    match = re.search(r"(\d[\d,]*)\s+Repositor", text or "")
    if not match:
        raise ValueError(f"could not read a count from {(text or '').strip()!r}")
    return int(match.group(1).replace(",", ""))


async def fetch_dependents_count(page, org, repo, retries=2):
    """
    Navigate to the GitHub dependents page and scrape the repository count.
    Returns (count, None), or (None, reason) when the count could not be loaded.
    """
    url = f"https://github.com/{org}/{repo}/network/dependents"
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        link = page.get_by_role("link", name=re.compile(r"^\d[\d,]*\s+Repositor"))
        text = await link.first.text_content(timeout=10000)
        return parse_count(text), None
    except Exception as e:
        if retries > 0:
            print(f"  Retrying {org}/{repo}... ({retries} retries left)")
            await asyncio.sleep(RETRY_DELAY_SECONDS)
            return await fetch_dependents_count(page, org, repo, retries - 1)
        # Playwright adds a multi-line call log, the first line has the actual error
        reason = (str(e).strip() or type(e).__name__).splitlines()[0]
        return None, reason


async def fetch_all(page, repos):
    """Load the count of every repo. Returns ({repo: count}, {repo: failure reason})."""
    counts = {}
    failures = {}

    for i, full_name in enumerate(repos):
        parts = full_name.split("/", 1)
        if len(parts) != 2:
            failures[full_name] = "invalid format, expected org/repo"
            print(f"  ::warning::Skipping invalid repo format: {full_name}")
            continue

        count, reason = await fetch_dependents_count(page, *parts)
        if reason is None:
            counts[full_name] = count
            print(f"  {full_name}: {count} dependents")
        else:
            failures[full_name] = reason
            print(f"  ::warning::Could not load the dependents count for {full_name}: {reason}")

        if i < len(repos) - 1:
            await asyncio.sleep(PAGE_DELAY_SECONDS)

    return counts, failures


def load_previous_counts(path):
    """Read the counts of the last run from the output file. Returns {} when there is nothing usable."""
    if not path.is_file():
        return {}
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"::warning::Could not read the existing {path}, so no changes are calculated: {e}")
        return {}
    if not isinstance(previous, dict):
        print(f"::warning::The existing {path} is not a map of repo to count, so no changes are calculated")
        return {}
    return {repo: count for repo, count in previous.items() if type(count) is int}


def calculate_changes(previous, current):
    """Return {repo: difference} for the repos that have a count in both runs."""
    return {repo: count - previous[repo] for repo, count in current.items() if repo in previous}


def build_summary(counts, failures, previous, changes):
    """Build the markdown for the job summary."""

    def link(repo):
        return f"[{repo}](https://github.com/{repo}/network/dependents)"

    lines = ["## Dependents Count Results", ""]
    if previous:
        lines += ["| Repository | Dependents | Previous | Change |", "|---|---|---|---|"]
        for repo in sorted(counts):
            if repo in changes:
                change = f"{changes[repo]:+d}" if changes[repo] else "0"
                lines.append(f"| {link(repo)} | {counts[repo]} | {previous[repo]} | {change} |")
            else:
                lines.append(f"| {link(repo)} | {counts[repo]} | - | new |")
    else:
        lines += ["| Repository | Dependents |", "|---|---|"]
        lines += [f"| {link(repo)} | {counts[repo]} |" for repo in sorted(counts)]
        lines += ["", "No counts from an earlier run were found, so there are no changes to show."]

    if failures:
        lines += ["", "### Failed repositories", ""]
        lines += ["No count could be loaded for these repositories. They are not in the results.", ""]
        lines += ["| Repository | Previous | Reason |", "|---|---|---|"]
        for repo in sorted(failures):
            reason = failures[repo].replace("|", "\\|")
            lines.append(f"| {repo} | {previous.get(repo, '-')} | {reason} |")

    lines += ["", f"*{len(counts)} repositories scanned, {len(failures)} failed*"]
    return "\n".join(lines) + "\n"


async def run():
    # Imported here so the tests can load this file without Playwright
    from playwright.async_api import async_playwright

    repos = resolve_repos()
    output_file_input = os.environ.get("INPUT_OUTPUT_FILE", "repo-usage.json").strip()

    workspace = os.environ.get("GITHUB_WORKSPACE", "")
    output_path = Path(workspace) / output_file_input if workspace else Path(output_file_input)

    print(f"Fetching dependents for {len(repos)} repositories...")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        counts, failures = await fetch_all(page, repos)
        await browser.close()

    write_results(output_path, output_file_input, counts, failures)


def write_results(output_path, output_file_input, counts, failures):
    """Write the output file, the action outputs and the job summary."""
    # Read the counts of the last run before the file is overwritten
    previous = load_previous_counts(output_path)
    changes = calculate_changes(previous, counts)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(counts, f, indent=2, sort_keys=True)
        f.write("\n")

    print(f"\nDependents counts saved to {output_path}")
    if failures:
        print(f"No count for {len(failures)} repositories: {', '.join(sorted(failures))}")

    # Set GitHub Actions outputs
    github_output = os.environ.get("GITHUB_OUTPUT", "")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as f:
            f.write(f"results={json.dumps(counts, sort_keys=True)}\n")
            f.write(f"output-file={output_file_input}\n")
            f.write(f"failed-repos={json.dumps(sorted(failures))}\n")
            f.write(f"changes={json.dumps(changes, sort_keys=True)}\n")

    # Summary
    github_summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if github_summary:
        with open(github_summary, "a", encoding="utf-8") as f:
            f.write(build_summary(counts, failures, previous, changes))


def main():
    asyncio.run(run())


if __name__ == "__main__":
    main()
