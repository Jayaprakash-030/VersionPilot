# Release notes and the rules read from them

This part finds the release notes for every version an upgrade crosses, picks out the lines about breaking changes, and (with an LLM key) turns the notes into rules the [code scan](code-scan.md) can match.

| File | Job |
|---|---|
| `versionpilot/analysis/release_notes_fetcher.py` | Downloads and joins the notes for a version range |
| `versionpilot/analysis/changelog_analyzer.py` | Finds breaking-change and deprecation lines with patterns, no LLM |
| `versionpilot/tools/rules_extractor.py` | Asks the LLM for the old names in the notes and returns them as rules |

Used by agent mode (`evidence_node.py`, through `ToolRegistry`) and the MCP server (`_fetch_notes` in `tools.py`). Basic mode never reads release notes.

## Fetching the notes

`fetch_release_notes_for_range(package, from_version, to_version)` is the entry point. With no `to_version` it uses the latest release on PyPI.

1. **Find the starting version.** `resolve_pin_lower_bound` turns a range such as `>=1.10,<2` into its lowest allowed version. An exact pin wins. A rule with no lower bound (`<3`) gives nothing, and then only the target version's notes are read.
2. **Ask PyPI** for the package's details and all its versions (`_fetch_pypi_project`). Names are normalized the PyPI way, so `Typing_Extensions` and `typing-extensions` are the same package.
3. **Work out the range** (`_range_versions`): the final releases after the starting version up to the target, plus the pre-releases leading up to them. Releases whose files were all withdrawn are skipped. So `1.10` to `2.0` includes every release in between.
4. **Collect notes for each version.** Each source only fills versions that are still missing:

   | Order | Source | Limits |
   |---|---|---|
   | 1 | GitHub releases (`_collect_from_github_releases`) | 10 pages of 100 |
   | 2 | Changelog files on GitHub, linked from PyPI or found in the repo's top or `docs` folder (`_collect_from_changelog_files`) | 2 files, 3 MB each |
   | 3 | A plain-text changelog link on another site | `.md`, `.rst` or `.txt` only, 3 MB |
   | 4 | Version sections in the PyPI description | |

   In a repo that releases several packages, a tag only counts when its prefix is this package's name or a general word like `release` (`_parse_release_tag`). Changelog files are cut into versions at their headings by `split_changelog_by_version`.
5. **Join them** (`_assemble`) in version order, each under a `## <version>` heading. Each version is cut to 6,000 characters and the whole text to about 30,000. When it doesn't all fit, versions that mention breaking changes, removals or deprecations are kept first, then `x.y.0` releases.
6. If no version had notes, PyPI's general description is used instead, and `source` says so.

**Result:** `status` (`ok`, `up_to_date`, `not_found` or `no_notes_available`), `from_version`, `to_version`, `notes_text`, `source`, `sources_by_version`, and what the notes cover: `versions_in_range`, `versions_with_notes`, `versions_without_notes` (nothing found) and `versions_truncated` (left out to keep the text short).

**Safe downloads.** Every request goes through `_http_get`: https only, public addresses only, redirects must stay on the same host, and size and time limits apply (30 seconds per download). `GITHUB_TOKEN` is sent to `api.github.com` only. These checks exist because a package author controls the changelog link.

## Finding breaking lines with patterns

`ChangelogAnalyzer.analyze_release_notes` reads the notes line by line:

- Lines with `Breaking:` or `BREAKING CHANGE`, `feat!:`-style commits, and lines that say something was removed, is incompatible or lost support are a `breaking_change` (severity high).
- Lines that say something is deprecated or will be removed later are a `deprecation` (severity medium). "Deprecated and will be removed" is a deprecation. "Removed the deprecated X" is a breaking change.
- A bullet with none of those words still counts when it sits under a heading such as "Breaking changes", "Removed" or "Deprecations", unless it reads like a fix or chore.
- Headings, very short lines and repeats are skipped, and so are lines about fixing a deprecation warning. A line that isn't a bullet must also be longer and name something concrete, such as code in backticks or a version.

These lines are **hints**. They become review steps in agent mode's migration plan and evidence in MCP mode. They never become file-and-line findings on their own, because on the benchmark that added false alarms and caught nothing the version comparison had missed.

## Turning notes into rules with the LLM

`RulesExtractor.build_rules_dict(package, notes_text)` returns rules in the shape described in [Rules](code-scan.md#rules-what-the-scan-looks-for).

1. `split_notes` cuts long notes into parts of about 6,500 characters (`CHUNK_CHARS`) at release headings.
2. `_pick_chunks` keeps at most 8 parts (`MAX_CHUNKS`), the ones with the most words like "removed" or "deprecated".
3. Each part goes to the LLM with `prompts.RULES_EXTRACTOR_SYSTEM`, inside an untrusted block. It should answer with a JSON array of `symbol`, `replacement`, `severity` and `note`.
4. `parse_rules_reply` reads the answer. If it was cut off part-way, the complete rules before the cut are kept.
5. `merge_rules` (in this file) joins the parts into one rule per symbol: the first rule wins, the highest severity is used, and an empty replacement or note is filled in from a later part.
6. `_clean_rule` drops items with no usable symbol, so one bad rule can't break the scan.

`last_extraction_status` says how it went:

| Status | Meaning |
|---|---|
| `ok` | Every part was read |
| `partial` | Some parts weren't read, or an answer was cut short. `last_extraction_warning` says which. Notes the fetcher left out earlier don't count here; those are in `versions_truncated` |
| `unavailable` | No LLM key |
| `skipped` | The notes were empty |
| `error` | No part gave a usable answer. `last_extraction_error` has the reason |

There are two functions called `merge_rules`. This one joins parts of one package's notes. The one in `api_diff.py` joins release-note rules with [comparison rules](version-comparison.md#from-changes-to-rules).

## When something fails

- PyPI can't be reached: `ReleaseNotesFetcherError`. The agent's registry turns it into `status: "error"`, the MCP tools into an error reply.
- Any other source fails: the problem is listed in `fetch_errors` and the next source is tried. A changelog that is missing or over 3 MB is skipped without a note.
- The extractor never raises. The agent report lists packages whose names may be missing under `data_quality.rules_extraction_incomplete`.

## Limits

- With the default 30,000-character cap, notes make about 5 parts, so `MAX_CHUNKS` only matters if that cap is raised.
- GitHub releases past the first 1,000 aren't read. Older versions come from changelog files or PyPI when those have them.
- Changelogs that are web pages, and migration guides linked from the notes, aren't read.
- Only packages whose PyPI page links to a GitHub repo get sources 1 and 2.

## Changing this part

| To | Do |
|---|---|
| Add a source of notes | Write a function that calls `collected.add(version, source, text)`, call it in `fetch_release_notes_for_range` after the existing sources, and give it a name in `_SOURCE_SUMMARY`. Download through `_http_get` |
| Recognize another breaking phrase | Add to the patterns at the top of `ChangelogAnalyzer`. Add a test for a line that should not match, too |
| Change what the LLM is asked | `RULES_EXTRACTOR_SYSTEM` in `versionpilot/prompts.py`; see [prompts and the LLM client](prompts-and-llm.md#changing-a-prompt) |

**Tests:** `test_release_notes_fetcher.py`, `test_changelog_analyzer.py`, `test_rules_extractor.py`, `test_rules_chunking.py`. The network is faked by replacing `_http_get`.
