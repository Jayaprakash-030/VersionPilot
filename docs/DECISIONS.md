# Design decisions

The main choices behind VersionPilot: what was decided, why, and what it rules out. Check here before undoing something that looks odd. When a choice changes, edit its entry instead of adding a second one. [HOW_IT_WORKS.md](HOW_IT_WORKS.md) and the pages in [internals/](internals/) explain how each part behaves.

## Finding what breaks

### Read code, never run it
- **Decision:** the project is scanned through its syntax tree, and packages are downloaded and read, not installed or imported.
- **Why:** checking an upgrade must be safe on any project and can't depend on its environment working.
- **Rules out:** finding breaks by running the project's tests, and importing packages by default. `VERSIONPILOT_API_DIFF_INSPECT=1` is the one opt-in exception, because some compiled modules can't be read any other way.

### Two independent sources of rules
- **Decision:** rules come from the release notes and from comparing the two versions' code, and each finding records its `source`.
- **Why:** release notes are written by people and leave things out. A comparison can't see an API that still exists but is deprecated, or changes described only in words. Each covers the other's gap.
- **Rules out:** dropping either one, or reporting a finding without its source.

### griffe does the comparison
- **Decision:** use griffe, as an optional install, in a separate process with a time limit.
- **Why:** telling renames, moves, re-exports and argument changes apart is most of the work, and griffe is a maintained tool that already does much of it. The separate process means a huge or odd package can't hang or crash VersionPilot.
- **Rules out:** importing griffe anywhere but `_api_diff_worker.py`, and requiring it. Without it the comparison reports `unavailable` and everything else still works.

### Follow simple variables, not full types
- **Decision:** `variable_tracking.py` follows assignments, constructor calls, return types and annotations inside a function, and nothing more.
- **Why:** most real code calls methods on variables (`df.append(...)`), so matching only imported names missed them. A full type checker would be a heavy dependency and needs the packages installed.
- **Rules out:** following values across function calls, loops or object attributes.

### Findings are `confirmed` or `possible`
- **Decision:** a match on a method name alone is `possible`, needs a distinctive name, and stays out of the migration plan.
- **Why:** `rows.iteritems()` is very likely the removed pandas method, while `items.append()` is usually a list. Keeping them apart shows the likely ones without filling the results with false alarms.
- **Rules out:** counting the two together, or flagging common names like `get` and `append` without a known class.

### Pattern-matched changelog lines are only hints
- **Decision:** lines found by pattern in the changelog are shown as evidence, but never become file-and-line findings.
- **Why:** on the real-upgrade benchmark they added false alarms and caught nothing the comparison had missed.
- **Rules out:** building scan rules from those lines when there is no LLM key.

### The comparison stays quiet unless code really breaks
- **Decision:** a name that moved but still imports from its old public place isn't reported. A changed default counts only when it can change what a call does. A class that lost a parent class is reported through the members it lost, not on every use. Argument changes flag only the calls they affect.
- **Why:** three loud rules caused most of the false alarms on the benchmark. Fixing them and following imported names took false alarms from 843 to 197 while the share of breaks found went up.
- **Rules out:** one rule per raw difference between versions.

### Read every release the upgrade crosses, in parts
- **Decision:** collect notes for all versions in the range, send long notes to the LLM in parts, and mark the result `partial` when something was left out or cut short.
- **Why:** the breaking change is often in a release between the current and target versions. One long answer could be cut off partway, and the package then lost all its rules.
- **Rules out:** reading only the latest release's notes, and dropping a cut-off answer without saying so.

## Using AI

### The LLM key is optional
- **Decision:** every LLM step has a plain-code fallback or reports that it was skipped.
- **Why:** a run should finish, and be useful, for someone with no key.
- **Rules out:** features that only work with an LLM and fail without one.

### Code decides the facts, the LLM explains them
- **Decision:** scores, risk, counts and data quality always come from the run's data. The report keeps an LLM field only when it matches the evidence, and the migration filter can only remove steps.
- **Why:** an LLM can write a confident sentence the data doesn't support, and a report that wrongly says an upgrade is safe is the worst outcome.
- **Rules out:** letting the LLM add findings, change numbers or lower a severity.

### Fixed checks can't be overruled
- **Decision:** the critic's fixed checks always run. The LLM can fail a run they passed, but can't pass one they failed.
- **Why:** otherwise a model's answer could switch off a check such as "low risk with a high vulnerability".
- **Rules out:** using the fixed checks only when there is no key.

### No planner step in the agent graph
- **Decision:** every run does the full check. An earlier planner node that chose between a full and a light run was removed.
- **Why:** nothing used its choice, so it only added a model call and made the flow harder to follow.
- **Rules out:** bringing back a planning step unless something downstream acts on it.

### Retry only what can change
- **Decision:** recovery goes back to collecting evidence, only when the critic rejected the run and a lookup failed on a passing network problem, and at most twice.
- **Why:** scoring the same data again gives the same answer. A missing repository or a bad URL fails the same way every time.
- **Rules out:** retrying because the critic disagrees with data that was collected fine.

### In MCP mode, the editor's AI judges
- **Decision:** the MCP tools return evidence and instructions, and the AI in Claude Code or Cursor decides which lines break. MCP sampling is used when the editor offers it.
- **Why:** the developer already has a capable model there, so VersionPilot needs no key of its own. Sampling is only an extra because not every editor supports it.
- **Rules out:** needing a key for the MCP server. `VERSIONPILOT_MCP_JUDGE=server` is there for people who want VersionPilot's own LLM to judge.

### Judged findings must cite the evidence
- **Decision:** a judged breakage that comes back to VersionPilot must point at a line that was in the evidence and quote a release-note or comparison line that is really there. Anything else is dropped and listed.
- **Why:** it stops made-up files, lines and changes, and makes answers checkable and scorable.
- **Rules out:** accepting a finding on the model's word.

### Release notes are untrusted text
- **Decision:** text from release notes, changelogs and code is wrapped with `untrusted_block`, the prompts that carry it say it is data and not instructions, MCP replies name the fields that hold it, and the report is checked against the evidence.
- **Why:** anyone can publish a package and write its notes, including a line telling the AI that the upgrade is safe or to run a command.
- **Rules out:** putting outside text straight into a prompt, and passing on links or commands found in it.

### One versioned file for prompts
- **Decision:** all prompts and tool descriptions live in `versionpilot/prompts.py` under `PROMPTS_VERSION`, and a test fails if the text changes without a new version.
- **Why:** results record the version, so a change in quality can be traced to a change in wording.
- **Rules out:** prompt text in other modules.

### Any provider, one client
- **Decision:** `LLMClient` works with OpenAI, Anthropic or Gemini, chosen by environment variables.
- **Why:** people should be able to use the key they have. Anthropic and Gemini are called over plain HTTP so they need no extra package. OpenAI's default is `gpt-6-luna`: OpenAI names it as the replacement for `gpt-5.4-nano`, which shuts down on April 1, 2027, and it costs less. Gemini's default is `gemini-3.5-flash-lite`: Google recommends it for pulling data out of text, it is cheap, and no shutdown date is announced for it.
- **Rules out:** calling a provider's SDK anywhere else.

## Results and measurement

### Missing data never reads as healthy
- **Decision:** a failed lookup is recorded, lowers confidence and makes the risk `Unknown`. A run the critic rejected reads `Unverified`.
- **Why:** with nothing collected, the formulas would give a good score.
- **Rules out:** treating an empty result as "no problems found".

### Accuracy is measured on real upgrades
- **Decision:** the benchmark checks findings against the lines real projects changed in their own fix commits. Breaks VersionPilot is built to catch (removed, renamed, deprecated or changed arguments) are scored separately from everything those commits changed.
- **Why:** hand-written fixtures show that the scanner works, not that it finds what breaks in practice. Many changed lines are behaviour changes that VersionPilot doesn't try to catch, so one combined number would hide both strengths and gaps.
- **Rules out:** claiming accuracy from the fixtures alone.

## Packaging

### The package is called `versionpilot`
- **Decision:** all the code installs under one top-level folder, `versionpilot`, the same name as the command.
- **Why:** it is installed next to other people's code. It used to be called `app`, and many projects have their own `app` package, so Python could import the wrong one.
- **Rules out:** installing any other top-level package, or keeping an `app` alias for old imports.
