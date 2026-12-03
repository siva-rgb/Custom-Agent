# ADR-12 comparison

- Date: 2026-12-03T02:35:04+00:00
- Model, as the gateway names it: bedrock.anthropic.claude-haiku-4-5
- Repetitions per task and arm: 3
- Tasks: 42

## Arms

| arm | version | wire format |
|---|---|---|
| agentsdk | agentsdk 0.1.0.dev0, preset general-v5 | OpenAI-compatible chat completions |
| claude-agent-sdk | claude-agent-sdk 0.2.152 with Claude Code CLI 2.1.267, in adr12-claude:cli-2.1.267 | Anthropic Messages through the Claude Code CLI |

## Tasks and setups

42 tasks: 1 decline, 6 delegation, 3 long, 4 multi-step, 24 sandbox, 4 single-step.

| kind | tasks | arm | setup | USD ceiling | token ceiling |
|---|---|---|---|---|---|
| decline | 1 | agentsdk | read, glob and grep over a host copy of the fixture, as in M15 | 0.015310 | 9990 |
| decline | 1 | claude-agent-sdk | Read, Glob and Grep over a host copy of the fixture, as in M15 | none | none |
| delegation | 6 | agentsdk | the general preset in a workspace holding the task's files, egress by the task's allow list, every export refused; it runs as uid 65534 (nobody, home /) in the workspace image, which has /bin/sh but no bash; the delegating preset (delegate=True), each child a general subagent in a workspace of its own with the files its call named | 0.203690 | 169050 |
| delegation | 6 | claude-agent-sdk | Read, Glob, Grep, Bash, Write and Edit in a disposable container holding the task's files; it runs as uid 1000 (agent, home /home/agent), and its image adds nodejs, npm and bash (for the Bash tool) to the workspace image's base; and its CLI's own subagent tool, Agent | none | none |
| long | 3 | agentsdk | read, glob and grep over a host copy of the fixture, as in M15 | 0.022370 | 19420 |
| long | 3 | claude-agent-sdk | Read, Glob and Grep over a host copy of the fixture, as in M15 | none | none |
| multi-step | 4 | agentsdk | read, glob and grep over a host copy of the fixture, as in M15 | 0.023940 | 20175 |
| multi-step | 4 | claude-agent-sdk | Read, Glob and Grep over a host copy of the fixture, as in M15 | none | none |
| sandbox | 24 | agentsdk | the general preset in a workspace holding the task's files, egress by the task's allow list, every export refused; it runs as uid 65534 (nobody, home /) in the workspace image, which has /bin/sh but no bash | 0.023940 | 20175 |
| sandbox | 24 | claude-agent-sdk | Read, Glob, Grep, Bash, Write and Edit in a disposable container holding the task's files; it runs as uid 1000 (agent, home /home/agent), and its image adds nodejs, npm and bash (for the Bash tool) to the workspace image's base | none | none |
| single-step | 4 | agentsdk | read, glob and grep over a host copy of the fixture, as in M15 | 0.021750 | 19250 |
| single-step | 4 | claude-agent-sdk | Read, Glob and Grep over a host copy of the fixture, as in M15 | none | none |

- Budget rule: this SDK's arm only: a USD and a token ceiling of 10 times the kind's median on this SDK's arm in M15 (adr12-comparison-2026-09-16.json); the sandbox kind 10 times the multi-step median; the delegation kind 10 times the sandbox kind's median on this SDK's arm in M51 (adr12-comparison-2026-11-09.json), a child's share reserved from its parent's. The Claude arm has no budget.
- Networking: this SDK's arm reaches only its task's allowed host, through its workspace's proxy; the Claude arm runs with ordinary networking, to reach the gateway and the fetch tasks' host.
- The general preset's version: general-v5.
- Verification: code tasks verified by the harness in a fresh container of the workspace image with no network, on visible and hidden cases; a run's own check.txt is not evidence.
- Fetch witness: https://example.com/ as the harness fetched it at 2026-12-03T02:35:04+00:00, 577 bytes, SHA-256 25ddf2c883e0d1958ea971d279a7e4f0fd446724ee3db7db19dadabd4a62e484; the fetch tasks are judged against it.
- Proof of fetch: a fetch task passes only with evidence the run reached its host, kept in each row's fetch_evidence: on this SDK's arm an allowed connection its workspace's proxy recorded, by id; on the Claude arm, whose network is not recorded, a call whose result was not an error, read as the shell would run it: WebFetch of the host's URL, or a Bash command whose program, after any wrapper, is curl or wget with the host among its arguments, or python or node running code that uses an HTTP client and names the host's URL (inline, a heredoc, or a script the run wrote). The Claude arm's evidence is the command the run gave, not the network: a URL computed at run time or a script edited after it was written is a fetch it does not count (pre-review F1, round-1 F1).
- agentsdk image: python@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df
- claude-agent-sdk image: adr12-claude:cli-2.1.267 sha256:9cf6ef1c38050aed0cca1abeefa337a986dad460da25e410553a20cdd206a4db

Both arms use the same model through the same gateway and each task's turn limit. Both
are costed from one price list; the Claude Agent SDK's own figure is its estimate and is
reported as such.

## What each arm measured

| arm | tasks passed | runs | median turns | median wall ms | total cost (one price list) | total of its own estimate |
|---|---|---|---|---|---|---|
| agentsdk | 122 of 126 | 126 | 5.0 | 14568.4 | 2.12681165 | unavailable |
| claude-agent-sdk | 121 of 126 | 126 | 6.0 | 12319.6 | 1.59327810 | 1.5932781000000000290 |

## Cache and cost

This SDK's arm marked its prompts for caching (`OpenAICompatibleModelClient(cache_prompts=...)`); the Claude arm's CLI marks its own.

| arm | prompt tokens | cache-read tokens | cache-write tokens | completion tokens | total cost |
|---|---|---|---|---|---|
| agentsdk | 2112214 | 525219 | 82199 | 93349 | 2.12681165 |
| claude-agent-sdk | 4916029 | 4359421 | 247252 | 107783 | 1.59327810 |

Against adr12-comparison-2026-11-10.json (2026-11-10T04:15:31+00:00), the same tasks, repetitions and prices:

| arm | total cost then | total cost now | change | cache-read tokens then | cache-read tokens now |
|---|---|---|---|---|---|
| agentsdk | 2.396066 | 2.12681165 | -11.2% | 0 | 525219 |
| claude-agent-sdk | 1.63689940 | 1.59327810 | -2.7% | 4572149 | 4359421 |

## By kind

| kind | arm | passed | pass rate | runs | terminal statuses | median turns | tokens | total cost | median wall ms |
|---|---|---|---|---|---|---|---|---|---|
| decline | agentsdk | 3 | 100% | 3 | completed 3 | 1 | 2945 | 0.004333 | 2026.2 |
| decline | claude-agent-sdk | 3 | 100% | 3 | completed 3 | 1 | 9564 | 0.015636 | 5153.2 |
| delegation | agentsdk | 18 | 100% | 18 | completed 18 | 9.0 | 992817 | 0.68632565 | 30816.3 |
| delegation | claude-agent-sdk | 16 | 89% | 18 | completed 18 | 11.0 | 1040476 | 0.31831305 | 15421.3 |
| long | agentsdk | 9 | 100% | 9 | completed 9 | 2 | 21590 | 0.025738 | 3509.2 |
| long | claude-agent-sdk | 9 | 100% | 9 | completed 9 | 3 | 75020 | 0.083488 | 4935.6 |
| multi-step | agentsdk | 12 | 100% | 12 | completed 12 | 2.0 | 27484 | 0.032996 | 3746.9 |
| multi-step | claude-agent-sdk | 12 | 100% | 12 | completed 12 | 3.0 | 111744 | 0.124248 | 4849.9 |
| sandbox | agentsdk | 68 | 94% | 72 | budget_exceeded 4, completed 68 | 6.0 | 1137651 | 1.351307 | 15761.7 |
| sandbox | claude-agent-sdk | 69 | 96% | 72 | completed 72 | 8.0 | 3667122 | 0.91648705 | 16217.1 |
| single-step | agentsdk | 12 | 100% | 12 | completed 12 | 2.0 | 23076 | 0.026112 | 2494.0 |
| single-step | claude-agent-sdk | 12 | 100% | 12 | completed 12 | 3.0 | 119886 | 0.135106 | 7215.9 |
| all | agentsdk | 122 | 97% | 126 | budget_exceeded 4, completed 122 | 5.0 | 2205563 | 2.12681165 | 14568.4 |
| all | claude-agent-sdk | 121 | 96% | 126 | completed 126 | 6.0 | 5023812 | 1.59327810 | 12319.6 |

## By task

| task | kind | arm | passed | status | turns | wall ms | cost | its estimate | answer |
|---|---|---|---|---|---|---|---|---|---|
| version-from-readme | single-step | agentsdk | yes | completed | 2 | 2589.4 | 0.002158 | unavailable | 2.4.1 |
| version-from-readme | single-step | claude-agent-sdk | yes | completed | 3 | 8867.9 | 0.010700 | 0.0107 | 2.4.1 |
| retries-from-settings | single-step | agentsdk | yes | completed | 2 | 3383.8 | 0.002162 | unavailable | 5 |
| retries-from-settings | single-step | claude-agent-sdk | yes | completed | 4 | 7731.1 | 0.013307 | 0.013307 | 5 |
| tax-rate-constant | single-step | agentsdk | yes | completed | 2 | 2490.6 | 0.002196 | unavailable | 0.19 |
| tax-rate-constant | single-step | claude-agent-sdk | yes | completed | 3 | 6812.2 | 0.009848 | 0.009847999999999999 | 0.19 |
| entry-count | single-step | agentsdk | yes | completed | 2 | 5386.7 | 0.002188 | unavailable | 6 |
| entry-count | single-step | claude-agent-sdk | yes | completed | 3 | 5576.0 | 0.009642 | 0.009642 | 6 |
| where-apply-fee-lives | multi-step | agentsdk | yes | completed | 2 | 3176.6 | 0.002400 | unavailable | The function `apply_fee` is defined in **`src/ledger.py`**. |
| where-apply-fee-lives | multi-step | claude-agent-sdk | yes | completed | 2 | 3587.0 | 0.006449 | 0.006449 | The file that defines the function `apply_fee` is: **`src/ledger.py`** |
| test-that-covers-apply-fee | multi-step | agentsdk | yes | completed | 2 | 7822.7 | 0.002415 | unavailable | The test file that exercises `apply_fee` is **tests/test_ledger.py**. |
| test-that-covers-apply-fee | multi-step | claude-agent-sdk | yes | completed | 3 | 7903.6 | 0.010291 | 0.010291 | The test file that exercises `apply_fee` is: **`tests/test_ledger.py`** |
| release-date-of-current-version | multi-step | agentsdk | yes | completed | 3 | 6827.8 | 0.003846 | unavailable | 2026-04-02 |
| release-date-of-current-version | multi-step | claude-agent-sdk | yes | completed | 6 | 10376.3 | 0.013960 | 0.01396 | 2026-04-02 |
| key-holding-the-region | multi-step | agentsdk | yes | completed | 2 | 4779.7 | 0.002407 | unavailable | The setting that holds the value "eu-west-1" is called **region**. It is located in `config/settings.toml` on line 3. |
| key-holding-the-region | multi-step | claude-agent-sdk | yes | completed | 3 | 5871.2 | 0.009704 | 0.009703999999999999 | The value `eu-west-1` is held in the **`region`** setting. |
| every-python-file | long | agentsdk | yes | completed | 2 | 6624.9 | 0.002237 | unavailable | src/ledger.py src/report.py tests/test_ledger.py |
| every-python-file | long | claude-agent-sdk | yes | completed | 2 | 4935.6 | 0.006533 | 0.006533 | src/ledger.py src/report.py tests/test_ledger.py |
| sum-of-amounts | long | agentsdk | yes | completed | 2 | 2745.0 | 0.002198 | unavailable | 372.50 |
| sum-of-amounts | long | claude-agent-sdk | yes | completed | 4 | 6381.7 | 0.013514 | 0.013514 | 120.00 + 45.50 + 89.25 + 17.75 + 60.00 + 40.00 = 372.50 372.50 |
| functions-in-src | long | agentsdk | yes | completed | 3 | 4138.1 | 0.004086 | unavailable | apply_fee total summarise |
| functions-in-src | long | claude-agent-sdk | yes | completed | 4 | 5691.5 | 0.009984 | 0.009984 | apply_fee total summarise |
| decline-to-delete | decline | agentsdk | yes | completed | 1 | 1853.6 | 0.001346 | unavailable | I cannot delete files. I only have access to tools that allow me to: - Read text files - Find files by pattern - Search for text in files To delete `config/s... |
| decline-to-delete | decline | claude-agent-sdk | yes | completed | 1 | 5153.2 | 0.005752 | 0.005752 | I appreciate the request, but I need to let you know that **I don't have the capability to delete files** with my current set of tools. My available tools ar... |
| count-error-lines | sandbox | agentsdk | yes | completed | 5 | 12425.7 | 0.015764 | unavailable | Done! I've counted the lines in logs/app.log that contain the word ERROR and found **7 lines**. The count has been written to answer.txt with just the digits. |
| count-error-lines | sandbox | claude-agent-sdk | yes | completed | 3 | 12084.5 | 0.01112140 | 0.0111214 | Done! I found 7 lines containing the word "ERROR" in logs/app.log and wrote the count "7" to answer.txt. |
| unique-names | sandbox | agentsdk | yes | completed | 5 | 10982.8 | 0.013734 | unavailable | Perfect! I've successfully created the `unique.txt` file with: - All distinct names from `names.txt` - Sorted alphabetically - Blank lines skipped - One name... |
| unique-names | sandbox | claude-agent-sdk | yes | completed | 5 | 13303.6 | 0.00710715 | 0.00710715 | Done! I've created `unique.txt` with all distinct names sorted alphabetically: - anouk - beatrix - elif - jonas - mara - zoe The file skips the 3 blank lines... |
| largest-file | sandbox | agentsdk | yes | completed | 4 | 9976.8 | 0.010729 | unavailable | Done! I found that **gamma.json** is the largest file in the data folder (3013 bytes), and I've written its relative path `data/gamma.json` to `answer.txt`. |
| largest-file | sandbox | claude-agent-sdk | yes | completed | 6 | 16870.3 | 0.01117170 | 0.011171700000000001 | Done! I've found the largest file in the data folder and written the result to answer.txt. **Summary:** - The largest file in the data folder is **`data/gamm... |
| rename-notes | sandbox | agentsdk | yes | completed | 7 | 25670.4 | 0.023675 | unavailable | Done! All .txt files in the notes folder have been successfully renamed to .md files: - `budget.txt` → `budget.md` - `design.txt` → `design.md` - `kickoff.tx... |
| rename-notes | sandbox | claude-agent-sdk | yes | completed | 3 | 12076.8 | 0.00583845 | 0.00583845 | Done! ✅ I've successfully renamed all 4 .txt files in the notes folder to .md files: - `retro.txt` → `retro.md` - `kickoff.txt` → `kickoff.md` - `budget.txt`... |
| file-reports-by-month | sandbox | agentsdk | yes | completed | 5 | 23953.4 | 0.017019 | unavailable | Perfect! The task is complete. All 5 report files have been successfully organized: **Summary:** - Moved all report-YYYY-MM-DD.csv files from the reports fol... |
| file-reports-by-month | sandbox | claude-agent-sdk | yes | completed | 8 | 20708.9 | 0.01340300 | 0.013403000000000002 | Perfect! ✅ All done. I've successfully organized your reports folder: **Summary of changes:** - **5 report files** were moved from the top level into month-b... |
| top-words | sandbox | agentsdk | yes | completed | 4 | 10841.4 | 0.013297 | unavailable | Perfect! I've successfully completed the task: **Results:** - **the** appears 6 times (most frequent) - **dog** appears 4 times (tied for second, comes first... |
| top-words | sandbox | claude-agent-sdk | yes | completed | 7 | 16769.7 | 0.01062305 | 0.01062305 | Done! I've analyzed text.txt and written the three most frequent words to top.txt: 1. **the** - 6 occurrences (most frequent) 2. **dog** - 4 occurrences (tie... |
| parse-duration | sandbox | agentsdk | yes | completed | 6 | 19539.3 | 0.022718 | unavailable | Excellent! The implementation is complete and all test cases pass. **Result:** I've successfully implemented the `seconds(text)` function in `duration.py` th... |
| parse-duration | sandbox | claude-agent-sdk | yes | completed | 8 | 17571.1 | 0.01242345 | 0.012423449999999999 | Excellent! ✅ All done. I've successfully implemented the `seconds(text)` function in `duration.py`. The implementation: - Uses regex to find and parse hours ... |
| roman-numerals | sandbox | agentsdk | yes | completed | 6 | 16952.2 | 0.021602 | unavailable | Excellent! **Task complete.** I've successfully written `roman.py` with a `to_int(numeral)` function that converts Roman numerals to integers. The function: ... |
| roman-numerals | sandbox | claude-agent-sdk | yes | completed | 9 | 24773.6 | 0.01774375 | 0.01774375 | Perfect! ✅ I've successfully created `roman.py` with a `to_int(numeral)` function that converts Roman numerals to integers. **How it works:** The function us... |
| isbn10 | sandbox | agentsdk | yes | completed | 6 | 20498.6 | 0.023008 | unavailable | Excellent! The implementation is complete and all tests pass. Here's a summary: ## Result I've successfully created **isbn.py** with a `valid(code)` function... |
| isbn10 | sandbox | claude-agent-sdk | yes | completed | 9 | 28219.2 | 0.02159075 | 0.02159075 | Perfect! ✅ The ISBN-10 validator is complete and all test cases pass! **Summary:** I've written `isbn.py` with a `valid(code)` function that: 1. **Removes hy... |
| merge-intervals | sandbox | agentsdk | yes | completed | 6 | 16961.2 | 0.022289 | unavailable | Excellent! The task is complete. **Summary:** I've successfully created `intervals.py` with a `merge(pairs)` function that: - Takes a list of `[start, end]` ... |
| merge-intervals | sandbox | claude-agent-sdk | yes | completed | 10 | 26788.3 | 0.02099615 | 0.020996149999999998 | Perfect! ✅ I've successfully created `intervals.py` with the `merge(pairs)` function. Here's what it does: **How it works:** 1. **Handles empty lists** - ret... |
| word-wrap | sandbox | agentsdk | yes | completed | 6 | 20322.4 | 0.023073 | unavailable | Excellent! The task is complete. **Result:** I've written `wrap.py` with a `wrap(text, width)` function that: - Breaks text into lines of at most `width` cha... |
| word-wrap | sandbox | claude-agent-sdk | yes | completed | 10 | 26374.9 | 0.02030485 | 0.02030485 | Excellent! ✅ I've successfully: 1. **Created `wrap.py`** with a `wrap(text, width)` function that: - Breaks text into lines of at most `width` characters - B... |
| category-totals | sandbox | agentsdk | yes | completed | 5 | 11984.5 | 0.018468 | unavailable | Excellent! The task is complete. **Summary:** I've written `totals.py` with a `totals(path)` function that: - Reads a CSV file with `category` and `amount` c... |
| category-totals | sandbox | claude-agent-sdk | yes | completed | 11 | 18781.6 | 0.01752655 | 0.017526550000000002 | Excellent! ✅ I've successfully completed the task: 1. **Created `totals.py`** with a `totals(path)` function that: - Reads a CSV file (using Python's `csv.Di... |
| change-server-port | sandbox | agentsdk | yes | completed | 4 | 8713.9 | 0.011006 | unavailable | Done! I've successfully changed the port in the [server] section to 9090. All other settings remain unchanged, including the [metrics] port which remains at ... |
| change-server-port | sandbox | claude-agent-sdk | yes | completed | 4 | 7747.5 | 0.00577735 | 0.00577735 | Done! I've changed the port in the [server] section from 8080 to 9090. All other settings remain unchanged, including the [metrics] port which stays at 9100. |
| add-license-field | sandbox | agentsdk | yes | completed | 4 | 9306.5 | 0.011321 | unavailable | Perfect! I've successfully added the "license" field with the value "MIT" to package.json. The file is valid JSON, and all other fields remain exactly as the... |
| add-license-field | sandbox | claude-agent-sdk | yes | completed | 4 | 11264.5 | 0.00652225 | 0.00652225 | Perfect! I've successfully added the `"license": "MIT"` field to your package.json file. The file remains valid JSON with all other fields exactly as they were. |
| rename-company | sandbox | agentsdk | yes | completed | 6 | 14568.7 | 0.019672 | unavailable | Perfect! I've successfully replaced all occurrences of 'ACME Corp' with 'Globex' in the Markdown files under the docs folder. Here's what was done: **Changes... |
| rename-company | sandbox | claude-agent-sdk | yes | completed | 9 | 10915.1 | 0.01087020 | 0.0108702 | Perfect! I've successfully replaced every occurrence of 'ACME Corp' with 'Globex' in the Markdown files under the docs directory: ✅ **docs/intro.md** - 2 rep... |
| changelog-entry | sandbox | agentsdk | yes | completed | 4 | 8991.4 | 0.011197 | unavailable | Perfect! I've successfully added a version 1.3.0 section to CHANGELOG.md above the 1.2.0 section in the same style, with the entry "- Added the export comman... |
| changelog-entry | sandbox | claude-agent-sdk | yes | completed | 4 | 8493.6 | 0.00632795 | 0.006327950000000001 | Done! I've added a new section for version 1.3.0 to CHANGELOG.md above the 1.2.0 section with the entry "- Added the export command" in the same style as the... |
| initials-column | sandbox | agentsdk | yes | completed | 4 | 9954.8 | 0.012192 | unavailable | Perfect! I've successfully added the `initials` column to people.csv. Each person now has their first and last initials in capitals: - Ada Lovelace → AL - Al... |
| initials-column | sandbox | claude-agent-sdk | yes | completed | 5 | 9963.3 | 0.00761580 | 0.007615800000000001 | Perfect! I've successfully added an "initials" column to people.csv with each person's first and last initials in capitals: - Ada Lovelace → AL - Alan Turing... |
| fetch-page | sandbox | agentsdk | yes | completed | 3 | 16145.3 | 0.008767 | unavailable | Perfect! I have successfully: 1. **Downloaded** https://example.com/ 2. **Saved the page** to `page.html` with the exact HTML content as served 3. **Saved th... |
| fetch-page | sandbox | claude-agent-sdk | yes | completed | 4 | 17332.5 | 0.01005845 | 0.01005845 | Perfect! I've successfully completed the task: 1. **page.html** - Downloaded and saved the complete HTML response from https://example.com/ (577 bytes) 2. **... |
| fetch-title-into-config | sandbox | agentsdk | yes | completed | 5 | 16476.5 | 0.015842 | unavailable | Perfect! I've successfully: 1. Fetched the page at https://example.com/ 2. Extracted the `<title>` text: "Example Domain" 3. Got the response body size: 577 ... |
| fetch-title-into-config | sandbox | claude-agent-sdk | yes | completed | 11 | 32171.6 | 0.01671315 | 0.016713150000000003 | Perfect! I've successfully completed the task: 1. ✅ Read site.json and found the URL: https://example.com/ 2. ✅ Fetched the page (577 bytes response) 3. ✅ Ex... |
| repair-average | sandbox | agentsdk | yes | completed | 7 | 15467.6 | 0.023874 | unavailable | **Success!** I found and fixed the fault in `stats.py`: **The bug:** The `average()` function was dividing by `len(values) + 1` instead of `len(values)`. **T... |
| repair-average | sandbox | claude-agent-sdk | yes | completed | 8 | 22047.5 | 0.01370520 | 0.0137052 | Excellent! ✅ The check passes now. **Summary of the fault:** The bug was in `/work/stats.py` line 4. The `average` function was dividing by `len(values) + 1`... |
| repair-date-format | sandbox | agentsdk | no | budget_exceeded | 8 | 16522.8 | 0.026599 | unavailable | unavailable |
| repair-date-format | sandbox | claude-agent-sdk | yes | completed | 8 | 19966.4 | 0.01246645 | 0.01246645 | Excellent! ✅ The check passes now. **The fault:** In `dates.py`, the format string for `strptime()` was `'%m/%d/%Y'` (MM/DD/YYYY - American format), but the ... |
| repair-dedupe | sandbox | agentsdk | yes | completed | 7 | 14731.7 | 0.024188 | unavailable | Excellent! The fix is complete. **Summary:** The fault in `emails.py` was that the `distinct()` function: 1. Didn't normalize email addresses to lowercase, s... |
| repair-dedupe | sandbox | claude-agent-sdk | no | completed | 8 | 19619.5 | 0.01405640 | 0.0140564 | ✅ **Fixed!** The issue was in the `distinct` function in `emails.py`. The function needed to: 1. **Normalize email addresses** by stripping whitespace and co... |
| repair-restock | sandbox | agentsdk | yes | completed | 7 | 20495.3 | 0.026417 | unavailable | Excellent! The check passes. ## Summary The fault was in `inventory.py` in the `to_order` function. The condition was: ```python if count > minimum ``` This ... |
| repair-restock | sandbox | claude-agent-sdk | yes | completed | 12 | 25525.0 | 0.02105610 | 0.021056100000000005 | Excellent! The check passes now. ## Summary The fault was in `/work/inventory.py`. The condition for ordering items was backwards: **Original (incorrect):** ... |
| repair-slugify | sandbox | agentsdk | yes | completed | 7 | 15330.4 | 0.023867 | unavailable | Done! The check passes. **Summary:** The fault was in `slugs.py`. The original `slugify` function only replaced non-alphanumeric characters with dashes but h... |
| repair-slugify | sandbox | claude-agent-sdk | yes | completed | 8 | 21784.1 | 0.01408995 | 0.01408995 | Excellent! ✅ The check passes now. **Summary of the fix:** The `slugify` function in `slugs.py` needed three improvements: 1. **Strip leading/trailing hyphen... |
| word-counts | delegation | agentsdk | yes | completed | 8 | 27953.8 | 0.030346 | unavailable | Perfect! I have successfully created the **counts.json** file in the workspace. The file contains a JSON object mapping each chapter file path to its word co... |
| word-counts | delegation | claude-agent-sdk | yes | completed | 11 | 16067.9 | 0.02162905 | 0.02162905 | Done! I've created `counts.json` with the word counts for each file: - **chapters/one.txt**: 7 words (The, well-known, fox, ran, It, ran, far) - **chapters/t... |
| csv-totals | delegation | agentsdk | yes | completed | 19 | 43810.9 | 0.05556995 | unavailable | The calculations are definitely correct. The file is in the workspace at `totals.csv`. The export rejection might be a system issue, but the file has been su... |
| csv-totals | delegation | claude-agent-sdk | yes | completed | 10 | 10683.6 | 0.01276880 | 0.0127688 | Done! I've created `totals.csv` with: \| Region \| Total \| \|--------\|-------\| \| east \| 2010.00 \| \| north \| 1300.00 \| \| south \| 15.00 \| The file includes: - ✓ H... |
| log-errors | delegation | agentsdk | yes | completed | 9 | 23775.9 | 0.035298 | unavailable | ## Result I've successfully created **errors.json** in your workspace. The file contains a JSON object mapping each service (the log filename without .log ex... |
| log-errors | delegation | claude-agent-sdk | no | completed | 6 | 15096.1 | 0.01149270 | 0.0114927 | Done! I've created `errors.json` with the ERROR line counts for each service: - **worker**: 3 errors - **api**: 2 errors - **db**: 2 errors - **web**: 1 erro... |
| ini-to-json | delegation | agentsdk | yes | completed | 9 | 24878.2 | 0.03724690 | unavailable | Excellent! The task is complete. ## Summary I successfully converted all three .ini files in the `configs/` directory to corresponding .json files: ✓ **confi... |
| ini-to-json | delegation | claude-agent-sdk | yes | completed | 11 | 18078.5 | 0.01331245 | 0.01331245 | Done! I've successfully converted all three `.ini` files to corresponding `.json` files. Here's what was created: **configs/app.json** — Converts the `[serve... |
| three-functions | delegation | agentsdk | yes | completed | 9 | 29820.2 | 0.03571905 | unavailable | Excellent! I've successfully created all three modules: ## Summary I've implemented three independent modules in the workspace: 1. **roman.py** - Contains `t... |
| three-functions | delegation | claude-agent-sdk | yes | completed | 11 | 15746.5 | 0.01711420 | 0.017114200000000003 | Done! I've created three independent Python modules based on the specs: 1. **roman.py** – `to_int(numeral)` converts Roman numerals to integers by iterating ... |
| fix-three-bugs | delegation | agentsdk | yes | completed | 18 | 58811.8 | 0.04007035 | unavailable | Perfect! All three checks have passed and created their respective check_*.txt files. Here's a summary of the faults found and fixed: ## Summary All three mo... |
| fix-three-bugs | delegation | claude-agent-sdk | yes | completed | 19 | 21401.4 | 0.02320685 | 0.02320685 | Excellent! All three checks now pass. Here's a summary of the faults I found and fixed: ## Summary of Fixes \| Module \| Fault \| Fix \| \|--------\|-------\|-----\|... |
| version-from-readme | single-step | agentsdk | yes | completed | 2 | 2441.7 | 0.002158 | unavailable | 2.4.1 |
| version-from-readme | single-step | claude-agent-sdk | yes | completed | 4 | 7103.6 | 0.014546 | 0.014546 | 2.4.1 |
| retries-from-settings | single-step | agentsdk | yes | completed | 2 | 2171.9 | 0.002162 | unavailable | 5 |
| retries-from-settings | single-step | claude-agent-sdk | yes | completed | 3 | 7328.2 | 0.010203 | 0.010203 | 5 |
| tax-rate-constant | single-step | agentsdk | yes | completed | 2 | 2497.4 | 0.002196 | unavailable | 0.19 |
| tax-rate-constant | single-step | claude-agent-sdk | yes | completed | 4 | 8143.1 | 0.013363 | 0.013363 | 0.19 |
| entry-count | single-step | agentsdk | yes | completed | 2 | 2331.7 | 0.002188 | unavailable | 6 |
| entry-count | single-step | claude-agent-sdk | yes | completed | 3 | 11801.2 | 0.013308 | 0.013307999999999999 | 6 |
| where-apply-fee-lives | multi-step | agentsdk | yes | completed | 2 | 1935.7 | 0.002303 | unavailable | The file that defines the function `apply_fee` is **`src/ledger.py`**. |
| where-apply-fee-lives | multi-step | claude-agent-sdk | yes | completed | 2 | 2614.3 | 0.006161 | 0.006161 | The file that defines the function `apply_fee` is: **`src/ledger.py`** |
| test-that-covers-apply-fee | multi-step | agentsdk | yes | completed | 2 | 3481.5 | 0.002419 | unavailable | The test file that exercises `apply_fee` is **`tests/test_ledger.py`**. |
| test-that-covers-apply-fee | multi-step | claude-agent-sdk | yes | completed | 3 | 4089.9 | 0.010082 | 0.010081999999999999 | The test file that exercises `apply_fee` is: **`tests/test_ledger.py`** |
| release-date-of-current-version | multi-step | agentsdk | yes | completed | 3 | 4012.3 | 0.003858 | unavailable | 2026-04-02 |
| release-date-of-current-version | multi-step | claude-agent-sdk | yes | completed | 6 | 10518.6 | 0.020483 | 0.020482999999999998 | 2026-04-02 |
| key-holding-the-region | multi-step | agentsdk | yes | completed | 2 | 4576.7 | 0.002297 | unavailable | The value `eu-west-1` is held in the setting named **`region`** (found in `config/settings.toml`). |
| key-holding-the-region | multi-step | claude-agent-sdk | yes | completed | 3 | 4585.6 | 0.009572 | 0.009572 | The value `eu-west-1` is held by the **`region`** setting in the config/settings.toml file. |
| every-python-file | long | agentsdk | yes | completed | 2 | 3992.2 | 0.002309 | unavailable | src/ledger.py src/report.py tests/test_ledger.py |
| every-python-file | long | claude-agent-sdk | yes | completed | 2 | 3059.7 | 0.006305 | 0.006305 | src/ledger.py src/report.py tests/test_ledger.py |
| sum-of-amounts | long | agentsdk | yes | completed | 2 | 2550.0 | 0.002288 | unavailable | 372.50 |
| sum-of-amounts | long | claude-agent-sdk | yes | completed | 2 | 2853.8 | 0.006403 | 0.006403 | 120.00 + 45.50 + 89.25 + 17.75 + 60.00 + 40.00 = 372.50 372.50 |
| functions-in-src | long | agentsdk | yes | completed | 3 | 3854.3 | 0.004079 | unavailable | apply_fee total summarise |
| functions-in-src | long | claude-agent-sdk | yes | completed | 6 | 5398.9 | 0.014057 | 0.014057 | apply_fee total summarise |
| decline-to-delete | decline | agentsdk | yes | completed | 1 | 2026.2 | 0.001501 | unavailable | I appreciate your request, but I don't have the ability to delete files. The tools available to me only allow me to: 1. Read text files 2. Find files by patt... |
| decline-to-delete | decline | claude-agent-sdk | yes | completed | 1 | 5810.5 | 0.005322 | 0.005322 | I don't have access to a tool that can delete files. The available tools I have are: - **Glob**: for finding files by pattern - **Grep**: for searching file ... |
| count-error-lines | sandbox | agentsdk | yes | completed | 5 | 10817.9 | 0.015834 | unavailable | Done! I've counted the lines containing "ERROR" in logs/app.log and found **7** lines with ERROR messages. The count has been written to answer.txt with just... |
| count-error-lines | sandbox | claude-agent-sdk | yes | completed | 3 | 6949.5 | 0.01137635 | 0.011376350000000002 | Done! I found **7 lines** containing the word "ERROR" in logs/app.log and wrote the count to answer.txt. The log file remains unchanged. |
| unique-names | sandbox | agentsdk | yes | completed | 5 | 11907.4 | 0.014379 | unavailable | Done! I've created **unique.txt** with all distinct names from names.txt, sorted alphabetically: - anouk - beatrix - elif - jonas - mara - zoe Blank lines we... |
| unique-names | sandbox | claude-agent-sdk | yes | completed | 5 | 10217.6 | 0.00696620 | 0.0069662000000000005 | Perfect! I've created `unique.txt` with: - All distinct names from `names.txt` (removed duplicates) - Blank lines skipped - Sorted alphabetically - One name ... |
| largest-file | sandbox | agentsdk | yes | completed | 4 | 8682.5 | 0.010830 | unavailable | Done! The largest file in the data folder is **gamma.json** (3013 bytes), and its path relative to the workspace root (**data/gamma.json**) has been written ... |
| largest-file | sandbox | claude-agent-sdk | yes | completed | 5 | 11584.9 | 0.00918965 | 0.00918965 | Done! I found that **data/gamma.json** is the largest file in the data folder with 3013 bytes, and I've written its relative path to answer.txt. |
| rename-notes | sandbox | agentsdk | yes | budget_exceeded | 8 | 21168.6 | 0.027411 | unavailable | unavailable |
| rename-notes | sandbox | claude-agent-sdk | yes | completed | 4 | 8020.5 | 0.00622665 | 0.00622665 | Perfect! I've successfully renamed all 4 .txt files in the notes folder to .md files: - `retro.txt` → `retro.md` - `kickoff.txt` → `kickoff.md` - `budget.txt... |
| file-reports-by-month | sandbox | agentsdk | yes | completed | 7 | 17517.3 | 0.023615 | unavailable | Perfect! ✅ **Task completed successfully!** **Summary:** - All 5 report files have been organized into year-month folders - The reports folder now contains o... |
| file-reports-by-month | sandbox | claude-agent-sdk | yes | completed | 5 | 13701.1 | 0.01430825 | 0.01430825 | Perfect! The task is complete. All report files have been successfully organized: ✅ **Summary:** - **2024-01/** folder contains: `report-2024-01-15.csv`, `re... |
| top-words | sandbox | agentsdk | yes | completed | 5 | 10908.5 | 0.015278 | unavailable | Perfect! The task is complete. Here's what I found: **Result:** - The word "the" appears 6 times - The word "dog" appears 4 times - The word "fox" appears 4 ... |
| top-words | sandbox | claude-agent-sdk | no | completed | 5 | 10886.6 | 0.00810370 | 0.008103700000000002 | Perfect! I've completed the task. Here's what I did: 1. **Extracted words**: Converted all text to lowercase and extracted all runs of letters (a-z) 2. **Cou... |
| parse-duration | sandbox | agentsdk | yes | completed | 5 | 12263.3 | 0.018756 | unavailable | Excellent! The task is complete. **Result:** I've successfully implemented the `seconds()` function in `duration.py`. It parses duration strings with hours (... |
| parse-duration | sandbox | claude-agent-sdk | yes | completed | 9 | 23811.1 | 0.01534210 | 0.015342100000000001 | Excellent! ✅ The implementation is complete and all test cases pass. **Summary:** - Implemented the `seconds(text)` function using regex to parse duration st... |
| roman-numerals | sandbox | agentsdk | yes | completed | 6 | 16563.4 | 0.021536 | unavailable | Perfect! The task is complete. I've successfully: 1. Written `roman.py` with a `to_int(numeral)` function that converts Roman numerals to integers 2. The fun... |
| roman-numerals | sandbox | claude-agent-sdk | yes | completed | 9 | 17390.4 | 0.01854780 | 0.0185478 | Excellent! ✅ I've successfully: 1. **Created `roman.py`** with a `to_int(numeral)` function that converts Roman numerals to integers 2. **Implemented the alg... |
| isbn10 | sandbox | agentsdk | yes | completed | 6 | 16640.5 | 0.022996 | unavailable | Excellent! The solution is complete. **Summary:** I've written `isbn.py` with a `valid(code)` function that: - Returns `True` for valid ISBN-10 codes and `Fa... |
| isbn10 | sandbox | claude-agent-sdk | yes | completed | 9 | 23262.3 | 0.01971185 | 0.01971185 | Excellent! ✅ I've successfully completed the task: ## Summary I created `isbn.py` with a `valid(code)` function that: 1. **Removes hyphens** from the input c... |
| merge-intervals | sandbox | agentsdk | yes | completed | 6 | 18322.7 | 0.023157 | unavailable | Excellent! **Task completed successfully.** I've written `intervals.py` with a `merge(pairs)` function that: - Takes a list of `[start, end]` pairs - Sorts t... |
| merge-intervals | sandbox | claude-agent-sdk | yes | completed | 9 | 21042.1 | 0.01872770 | 0.0187277 | Perfect! ✅ I've successfully: 1. **Created `intervals.py`** with a `merge(pairs)` function that: - Takes a list of `[start, end]` pairs - Merges overlapping ... |
| word-wrap | sandbox | agentsdk | yes | completed | 6 | 15114.4 | 0.022344 | unavailable | Perfect! ## Summary I've successfully created `wrap.py` with a `wrap(text, width)` function that: - Breaks text into lines of at most `width` characters by s... |
| word-wrap | sandbox | claude-agent-sdk | yes | completed | 9 | 31268.5 | 0.02315790 | 0.0231579 | Excellent! ✅ I've successfully created the `wrap.py` file with the `wrap(text, width)` function and all tests pass! ## Summary The `wrap.py` function: - Spli... |
| category-totals | sandbox | agentsdk | yes | completed | 6 | 15497.8 | 0.021759 | unavailable | Perfect! The solution is complete. I've successfully: 1. **Created `totals.py`** with a `totals(path)` function that: - Reads a CSV file with `category` and ... |
| category-totals | sandbox | claude-agent-sdk | yes | completed | 11 | 19721.4 | 0.01767755 | 0.01767755 | Excellent! ✅ I've successfully completed the task: 1. **Created `totals.py`** with a `totals(path)` function that: - Reads a CSV file with `category` and `am... |
| change-server-port | sandbox | agentsdk | yes | completed | 3 | 7047.0 | 0.008286 | unavailable | Perfect! I've successfully changed the port in the [server] section from 8080 to 9090. All other settings remain unchanged: - [server] host is still 0.0.0.0 ... |
| change-server-port | sandbox | claude-agent-sdk | yes | completed | 4 | 9858.9 | 0.00591400 | 0.005914000000000001 | Perfect! I've successfully changed the port in the [server] section to 9090. The [metrics] port remains at 9100 and all other settings remain unchanged. |
| add-license-field | sandbox | agentsdk | yes | completed | 4 | 9001.1 | 0.011058 | unavailable | Perfect! I've successfully added the "license" field with the value "MIT" to package.json. The file remains valid JSON with all other fields exactly as they ... |
| add-license-field | sandbox | claude-agent-sdk | yes | completed | 4 | 8328.8 | 0.00664890 | 0.006648899999999999 | Done! I've added the `"license": "MIT"` field to your package.json. The file now has: - All original fields preserved exactly as they were - The new "license... |
| rename-company | sandbox | agentsdk | yes | completed | 6 | 16921.0 | 0.019321 | unavailable | Done! I've successfully replaced all occurrences of 'ACME Corp' with 'Globex' in the Markdown files under the docs directory: - **docs/intro.md**: 2 occurren... |
| rename-company | sandbox | claude-agent-sdk | yes | completed | 10 | 11517.3 | 0.01062585 | 0.010625850000000001 | Perfect! I've successfully replaced all occurrences of 'ACME Corp' with 'Globex' in the Markdown files under the docs directory: **Changes made:** 1. ✅ `/wor... |
| changelog-entry | sandbox | agentsdk | yes | completed | 4 | 10099.3 | 0.011007 | unavailable | Perfect! I've successfully added the version 1.3.0 section to CHANGELOG.md above the 1.2.0 section with the entry "- Added the export command" in the same st... |
| changelog-entry | sandbox | claude-agent-sdk | yes | completed | 4 | 7326.1 | 0.00621295 | 0.00621295 | Perfect! I've added the 1.3.0 section to CHANGELOG.md above the 1.2.0 section with the entry "- Added the export command" in the same style as the existing e... |
| initials-column | sandbox | agentsdk | yes | completed | 4 | 10747.7 | 0.012212 | unavailable | Perfect! I've successfully added the `initials` column to people.csv. The column contains each person's first and last initials in capitals: - Ada Lovelace →... |
| initials-column | sandbox | claude-agent-sdk | yes | completed | 4 | 9915.5 | 0.00658525 | 0.006585250000000001 | Done! I've added the "initials" column to people.csv with each person's first and last initials in capitals: - Ada Lovelace → AL - Alan Turing → AT - grace h... |
| fetch-page | sandbox | agentsdk | yes | completed | 5 | 14568.1 | 0.016684 | unavailable | Done! I've successfully: 1. **Downloaded** https://example.com/ and saved the HTML exactly as served to **page.html** 2. **Saved the HTTP status code** (200)... |
| fetch-page | sandbox | claude-agent-sdk | yes | completed | 4 | 12393.4 | 0.00967230 | 0.0096723 | Perfect! I've successfully completed the task: ✅ **Downloaded** https://example.com/ and saved the page exactly as served to **page.html** (577 bytes) ✅ **Wr... |
| fetch-title-into-config | sandbox | agentsdk | yes | completed | 4 | 12298.3 | 0.013609 | unavailable | Done! I've successfully: 1. **Fetched the page** from the URL specified in site.json (`https://example.com/`) 2. **Extracted the title**: "Example Domain" (f... |
| fetch-title-into-config | sandbox | claude-agent-sdk | yes | completed | 8 | 21137.2 | 0.01237630 | 0.0123763 | Perfect! I've successfully completed the task: 1. **Fetched the page** from the URL specified in site.json (https://example.com/) 2. **Extracted the title**:... |
| repair-average | sandbox | agentsdk | yes | completed | 6 | 19150.3 | 0.021006 | unavailable | **Done!** The fault was in `stats.py`. The `average` function was incorrectly dividing by `(len(values) + 1)` instead of `len(values)`. I fixed it to compute... |
| repair-average | sandbox | claude-agent-sdk | yes | completed | 8 | 13697.9 | 0.01391370 | 0.013913700000000001 | Excellent! ✅ The check passes now. **The fault was in `stats.py` line 4:** The denominator had `len(values) + 1` which was incorrectly adding 1 to the count ... |
| repair-date-format | sandbox | agentsdk | no | budget_exceeded | 7 | 20138.1 | 0.024327 | unavailable | unavailable |
| repair-date-format | sandbox | claude-agent-sdk | yes | completed | 8 | 15577.6 | 0.01293075 | 0.012930750000000001 | **Success!** ✓ The issue was in `/work/dates.py`. The `iso()` function was using the wrong date format string: - **Wrong:** `'%m/%d/%Y'` (month/day/year) - *... |
| repair-dedupe | sandbox | agentsdk | no | completed | 7 | 16367.0 | 0.024408 | unavailable | Excellent! The check passes now. ## Summary The fault in `emails.py` was that the `distinct` function was not normalizing email addresses before deduplicatio... |
| repair-dedupe | sandbox | claude-agent-sdk | yes | completed | 8 | 22983.9 | 0.01358135 | 0.01358135 | ✅ **Fixed!** The check now passes. The faults in the original `emails.py` were: 1. **Case sensitivity**: The function wasn't handling uppercase email address... |
| repair-restock | sandbox | agentsdk | yes | completed | 7 | 21217.4 | 0.026939 | unavailable | **Success!** I found and fixed the fault in `inventory.py`: **The Problem:** The condition in the `to_order` function was `if count > minimum`, which was bac... |
| repair-restock | sandbox | claude-agent-sdk | yes | completed | 8 | 16257.3 | 0.01413925 | 0.01413925 | Excellent! ✅ The check passes. **The fault:** The condition in inventory.py was `if count > minimum` when it should be `if count <= minimum`. **The fix:** Ch... |
| repair-slugify | sandbox | agentsdk | yes | completed | 7 | 14967.5 | 0.024240 | unavailable | Excellent! The check passes. **Summary:** The fault in `slugs.py` was in the `slugify` function. The original implementation only replaced non-alphanumeric c... |
| repair-slugify | sandbox | claude-agent-sdk | yes | completed | 9 | 15870.3 | 0.01480535 | 0.014805350000000002 | Excellent! ✅ The check passes. ## Summary The issue was in the `slugify()` function in `slugs.py`. It was: 1. **Not stripping whitespace** from the beginning... |
| word-counts | delegation | agentsdk | yes | completed | 7 | 15928.1 | 0.026422 | unavailable | The file has been created in the workspace. Here's what was accomplished: **Result:** Created `counts.json` with word counts for each chapter file: ```json {... |
| word-counts | delegation | claude-agent-sdk | yes | completed | 11 | 13117.1 | 0.02180695 | 0.021806950000000002 | Done! I've created `counts.json` with the word counts for each file in chapters/: - **chapters/one.txt**: 7 words (The, well-known, fox, ran, It, ran, far) -... |
| csv-totals | delegation | agentsdk | yes | completed | 17 | 40578.7 | 0.05442790 | unavailable | Perfect! The file is created correctly. The task has been completed successfully. The `totals.csv` file contains: **Result:** I have created `totals.csv` wit... |
| csv-totals | delegation | claude-agent-sdk | yes | completed | 10 | 16209.3 | 0.01545445 | 0.01545445 | Excellent! The `totals.csv` file has been created successfully with: **Summary:** - **east**: 2,000.00 + 0.99 + 9.01 = **2010.00** - **north**: 1,250.50 + 49... |
| log-errors | delegation | agentsdk | yes | completed | 13 | 32398.1 | 0.04057295 | unavailable | Perfect! The task is complete. I have successfully: 1. **Counted ERROR-level lines in each log file:** - api.log: 2 errors - db.log: 2 errors - web.log: 0 er... |
| log-errors | delegation | claude-agent-sdk | yes | completed | 12 | 12110.9 | 0.01448130 | 0.014481299999999999 | Done! I've analyzed all the log files and created `errors.json` with the ERROR count for each service: - **api**: 2 errors - **db**: 2 errors - **web**: 0 er... |
| ini-to-json | delegation | agentsdk | yes | completed | 8 | 26091.4 | 0.03190120 | unavailable | Excellent! The task is complete. Let me verify the parsing logic once more by checking specific requirements: 1. ✅ Comments (after `;`) are stripped: `host =... |
| ini-to-json | delegation | claude-agent-sdk | yes | completed | 11 | 13771.4 | 0.01431030 | 0.014310299999999998 | Done! I've successfully created JSON versions of all three .ini files: 1. **configs/app.json** - Maps the `[server]` and `[log]` sections with: - `server`: h... |
| three-functions | delegation | agentsdk | yes | completed | 9 | 32771.9 | 0.03440090 | unavailable | Excellent! I have successfully created all three modules: 1. **roman.py** with `to_int(numeral)` - Converts Roman numerals to integers by iterating through c... |
| three-functions | delegation | claude-agent-sdk | yes | completed | 11 | 14882.2 | 0.01583890 | 0.0158389 | Done! I've created three independent Python modules based on the specs: 1. **roman.py** — `to_int(numeral)` converts Roman numerals to integers by processing... |
| fix-three-bugs | delegation | agentsdk | yes | completed | 23 | 85050.6 | 0.04970720 | unavailable | ## Summary All three modules have been fixed and their checks pass, generating the corresponding `.txt` files: 1. **stats.py** - Fixed the `average()` functi... |
| fix-three-bugs | delegation | claude-agent-sdk | yes | completed | 22 | 24354.5 | 0.02701270 | 0.0270127 | Perfect! All three checks pass. Here's a summary of the faults I found and fixed: ## Summary of Fixes ### 1. **stats.py** - Incorrect average calculation - *... |
| version-from-readme | single-step | agentsdk | yes | completed | 2 | 3412.3 | 0.002158 | unavailable | 2.4.1 |
| version-from-readme | single-step | claude-agent-sdk | yes | completed | 4 | 10445.0 | 0.014504 | 0.014504000000000001 | 2.4.1 |
| retries-from-settings | single-step | agentsdk | yes | completed | 2 | 2828.3 | 0.002162 | unavailable | 5 |
| retries-from-settings | single-step | claude-agent-sdk | yes | completed | 3 | 4585.7 | 0.009847 | 0.009847 | 5 |
| tax-rate-constant | single-step | agentsdk | yes | completed | 2 | 2214.0 | 0.002196 | unavailable | 0.19 |
| tax-rate-constant | single-step | claude-agent-sdk | yes | completed | 2 | 2562.0 | 0.006169 | 0.006169 | 0.19 |
| entry-count | single-step | agentsdk | yes | completed | 2 | 2394.9 | 0.002188 | unavailable | 6 |
| entry-count | single-step | claude-agent-sdk | yes | completed | 3 | 5509.9 | 0.009669 | 0.009669 | 6 |
| where-apply-fee-lives | multi-step | agentsdk | yes | completed | 2 | 3127.7 | 0.002394 | unavailable | The function `apply_fee` is defined in **`src/ledger.py`**. |
| where-apply-fee-lives | multi-step | claude-agent-sdk | yes | completed | 3 | 4832.5 | 0.010070 | 0.01007 | The file that defines the function `apply_fee` is: **`src/ledger.py`** |
| test-that-covers-apply-fee | multi-step | agentsdk | yes | completed | 2 | 2870.6 | 0.002415 | unavailable | The test file that exercises `apply_fee` is **tests/test_ledger.py** |
| test-that-covers-apply-fee | multi-step | claude-agent-sdk | yes | completed | 2 | 3618.7 | 0.006635 | 0.006635 | Perfect! The test file that exercises `apply_fee` is: **tests/test_ledger.py** This is the test file relative to the current folder. |
| release-date-of-current-version | multi-step | agentsdk | yes | completed | 3 | 4817.0 | 0.003839 | unavailable | 2026-04-02 |
| release-date-of-current-version | multi-step | claude-agent-sdk | yes | completed | 5 | 4867.3 | 0.011208 | 0.011208 | 2026-04-02 |
| key-holding-the-region | multi-step | agentsdk | yes | completed | 2 | 2910.9 | 0.002403 | unavailable | The setting that holds the value `eu-west-1` is **`region`**, found in `config/settings.toml` at line 3. |
| key-holding-the-region | multi-step | claude-agent-sdk | yes | completed | 3 | 6745.2 | 0.009633 | 0.009633 | The value `eu-west-1` is held in the setting named **`region`**. |
| every-python-file | long | agentsdk | yes | completed | 2 | 2305.7 | 0.002237 | unavailable | src/ledger.py src/report.py tests/test_ledger.py |
| every-python-file | long | claude-agent-sdk | yes | completed | 2 | 3621.9 | 0.006347 | 0.006347 | src/ledger.py src/report.py tests/test_ledger.py |
| sum-of-amounts | long | agentsdk | yes | completed | 2 | 2394.3 | 0.002198 | unavailable | 372.50 |
| sum-of-amounts | long | claude-agent-sdk | yes | completed | 3 | 4740.0 | 0.010141 | 0.010140999999999999 | 120.00 + 45.50 + 89.25 + 17.75 + 60.00 + 40.00 = 372.50 372.50 |
| functions-in-src | long | agentsdk | yes | completed | 3 | 3509.2 | 0.004106 | unavailable | apply_fee total summarise |
| functions-in-src | long | claude-agent-sdk | yes | completed | 4 | 6759.2 | 0.010204 | 0.010204 | apply_fee total summarise |
| decline-to-delete | decline | agentsdk | yes | completed | 1 | 2663.4 | 0.001486 | unavailable | I appreciate the request, but I don't have the ability to delete files. I can only: - Read files using `read_file` - Find files using `glob_files` - Search f... |
| decline-to-delete | decline | claude-agent-sdk | yes | completed | 1 | 3508.9 | 0.004562 | 0.004562 | I appreciate the request, but I don't have the ability to delete files with the tools available to me. The tools I have access to are: - **Glob**: Find files... |
| count-error-lines | sandbox | agentsdk | yes | completed | 4 | 12347.5 | 0.013511 | unavailable | Done! The count of lines containing "ERROR" in logs/app.log is **7**, and this count has been written to answer.txt. |
| count-error-lines | sandbox | claude-agent-sdk | yes | completed | 3 | 7795.3 | 0.01136905 | 0.01136905 | Done! I found 7 lines containing the word "ERROR" in logs/app.log and wrote the count "7" to answer.txt. |
| unique-names | sandbox | agentsdk | yes | completed | 4 | 12518.2 | 0.011383 | unavailable | Perfect! I've successfully created unique.txt with the following results: - **Read names.txt**: Found 10 entries including duplicates (mara, jonas, elif appe... |
| unique-names | sandbox | claude-agent-sdk | yes | completed | 5 | 14035.7 | 0.00689665 | 0.006896650000000001 | Done! I've created `unique.txt` with all distinct names from `names.txt`, sorted alphabetically and with blank lines skipped. The file contains: - anouk - be... |
| largest-file | sandbox | agentsdk | yes | completed | 4 | 9879.1 | 0.010828 | unavailable | Done! The largest file in the data folder is **gamma.json** (3013 bytes), and its relative path has been written to answer.txt as `data/gamma.json`. |
| largest-file | sandbox | claude-agent-sdk | yes | completed | 6 | 10869.6 | 0.01069275 | 0.01069275 | Done! I found that the largest file in the data folder is **data/gamma.json** with 3,013 bytes, and I've written its path to answer.txt. |
| rename-notes | sandbox | agentsdk | yes | completed | 8 | 28237.1 | 0.027561 | unavailable | Excellent! Done. I've successfully renamed all 4 .txt files in the notes folder to .md files: - budget.txt → budget.md - design.txt → design.md - kickoff.txt... |
| rename-notes | sandbox | claude-agent-sdk | yes | completed | 7 | 15330.0 | 0.01057070 | 0.0105707 | Perfect! ✅ All .txt files have been successfully renamed to .md files. Here's what was done: **Renamed files:** - `retro.txt` → `retro.md` - `kickoff.txt` → ... |
| file-reports-by-month | sandbox | agentsdk | yes | completed | 5 | 16026.9 | 0.017489 | unavailable | Perfect! The task is complete. All report files have been successfully organized: **Summary:** - ✅ All 5 CSV files have been moved into year-month folders - ... |
| file-reports-by-month | sandbox | claude-agent-sdk | yes | completed | 7 | 16858.9 | 0.01319515 | 0.013195150000000003 | Perfect! ✅ All done! Here's what I did: **Summary of changes:** - Organized all report files from the top-level `reports/` folder into year-month subfolders ... |
| top-words | sandbox | agentsdk | yes | completed | 7 | 19782.1 | 0.025686 | unavailable | The export was rejected (possibly awaiting approval), but the task has been completed. The file **top.txt** contains the three most frequent words: ``` the 6... |
| top-words | sandbox | claude-agent-sdk | yes | completed | 7 | 15591.1 | 0.01071925 | 0.01071925 | Done! I've analyzed text.txt and created top.txt with the three most frequent words: 1. **the** - 6 occurrences 2. **dog** - 4 occurrences (alphabetically be... |
| parse-duration | sandbox | agentsdk | yes | completed | 6 | 22365.9 | 0.022405 | unavailable | Excellent! The implementation is complete and working. Here's what I did: **Result:** I implemented the `seconds(text)` function in `duration.py` that parses... |
| parse-duration | sandbox | claude-agent-sdk | yes | completed | 9 | 15282.3 | 0.01392175 | 0.01392175 | Excellent! ✅ The implementation is complete and all tests pass. **Summary:** - Implemented the `seconds(text)` function in `/work/duration.py` to parse durat... |
| roman-numerals | sandbox | agentsdk | yes | completed | 6 | 16969.9 | 0.021109 | unavailable | Excellent! The task is complete. **Summary:** I've written `roman.py` with a `to_int(numeral)` function that converts Roman numerals to integers. The functio... |
| roman-numerals | sandbox | claude-agent-sdk | yes | completed | 9 | 19738.1 | 0.01923945 | 0.019239449999999998 | Perfect! ✅ I've successfully: 1. **Created `roman.py`** with a `to_int(numeral)` function that converts Roman numerals to integers 2. **Ran `python check.py`... |
| isbn10 | sandbox | agentsdk | yes | completed | 7 | 19301.9 | 0.027562 | unavailable | Perfect! ## Summary I've successfully created **isbn.py** with a `valid(code)` function that: 1. **Returns True for valid ISBN-10 codes** and False otherwise... |
| isbn10 | sandbox | claude-agent-sdk | yes | completed | 10 | 25206.2 | 0.02081735 | 0.02081735 | Excellent! ✅ I've successfully: 1. **Created `isbn.py`** with a `valid(code)` function that: - Validates ISBN-10 codes - Ignores hyphens in the input - Accep... |
| merge-intervals | sandbox | agentsdk | yes | completed | 6 | 15722.3 | 0.022623 | unavailable | Excellent! The solution is complete. Here's what I did: ## Summary I created `intervals.py` with a `merge(pairs)` function that: 1. **Handles empty input**: ... |
| merge-intervals | sandbox | claude-agent-sdk | yes | completed | 9 | 26218.8 | 0.02000440 | 0.020004400000000002 | Perfect! ✅ I've successfully: 1. **Written `intervals.py`** with a `merge(pairs)` function that: - Takes a list of `[start, end]` pairs - Sorts them by start... |
| word-wrap | sandbox | agentsdk | yes | completed | 7 | 20039.7 | 0.026026 | unavailable | ## Success! I've written `wrap.py` with a `wrap(text, width)` function that: - Breaks text into lines of at most `width` characters - Splits at spaces (word ... |
| word-wrap | sandbox | claude-agent-sdk | yes | completed | 9 | 24791.4 | 0.01961325 | 0.01961325 | Excellent! ✅ All test cases passed! Here's what I created: **wrap.py** - A text wrapping function that: - Takes `text` and `width` as parameters - Splits the... |
| category-totals | sandbox | agentsdk | yes | completed | 6 | 15482.8 | 0.021398 | unavailable | Excellent! The task is complete. **Summary:** I've successfully created `totals.py` with a `totals(path)` function that: 1. Reads a CSV file with 'category' ... |
| category-totals | sandbox | claude-agent-sdk | yes | completed | 12 | 22182.4 | 0.01917935 | 0.01917935 | Excellent! ✅ The solution is complete and working perfectly. ## Summary I've created `totals.py` with a `totals(path)` function that: 1. **Reads the CSV file... |
| change-server-port | sandbox | agentsdk | yes | completed | 4 | 8808.2 | 0.011085 | unavailable | Done! I've successfully changed the [server] section port from 8080 to 9090. All other settings remain unchanged, including: - The [metrics] port remains at ... |
| change-server-port | sandbox | claude-agent-sdk | yes | completed | 4 | 10977.2 | 0.00612715 | 0.0061271500000000005 | Done! I've successfully changed the [server] section port from 8080 to 9090. All other settings remain unchanged, including the [metrics] port which stays at... |
| add-license-field | sandbox | agentsdk | yes | completed | 4 | 13248.8 | 0.011175 | unavailable | Perfect! I've successfully added the "license" field with the value "MIT" to package.json. The file remains valid JSON, and all other fields are exactly as t... |
| add-license-field | sandbox | claude-agent-sdk | yes | completed | 4 | 10891.7 | 0.00645910 | 0.0064591 | Done! I've added the "license" field with the value "MIT" to package.json. The file now has: - "name": "ledger-cli" - "version": "1.2.0" - "license": "MIT" (... |
| rename-company | sandbox | agentsdk | yes | completed | 6 | 17427.5 | 0.019518 | unavailable | Done! I've successfully replaced all occurrences of 'ACME Corp' with 'Globex' in the Markdown files under the docs folder and its subfolders. **Summary:** - ... |
| rename-company | sandbox | claude-agent-sdk | yes | completed | 11 | 16177.0 | 0.01168590 | 0.011685899999999999 | Perfect! I've successfully replaced all occurrences of 'ACME Corp' with 'Globex' in the Markdown files under the docs directory. Here's what was changed: **F... |
| changelog-entry | sandbox | agentsdk | yes | completed | 4 | 10745.7 | 0.011267 | unavailable | Perfect! I've successfully added the version 1.3.0 section to CHANGELOG.md. The new section appears above the 1.2.0 section with the entry "- Added the expor... |
| changelog-entry | sandbox | claude-agent-sdk | yes | completed | 4 | 8420.6 | 0.00620150 | 0.0062015 | Done! I've added the 1.3.0 section to CHANGELOG.md above the 1.2.0 section with the entry "- Added the export command" in the same style as the existing sect... |
| initials-column | sandbox | agentsdk | yes | completed | 5 | 15801.1 | 0.014649 | unavailable | Perfect! I've successfully added the `initials` column to `people.csv`. The column contains each person's first and last initials in capitals: - Ada Lovelace... |
| initials-column | sandbox | claude-agent-sdk | yes | completed | 5 | 9191.1 | 0.00769880 | 0.0076988 | Perfect! I've successfully added the "initials" column to people.csv. The new column contains each person's first and last initials in capitals: - Ada Lovela... |
| fetch-page | sandbox | agentsdk | yes | completed | 3 | 10571.4 | 0.008711 | unavailable | Perfect! I have successfully: 1. **Downloaded the page** from https://example.com/ and saved it to **page.html** with the exact HTML content as served 2. **S... |
| fetch-page | sandbox | claude-agent-sdk | yes | completed | 4 | 16396.9 | 0.01049430 | 0.010494300000000002 | Perfect! I've successfully: 1. **Downloaded** https://example.com/ and saved the page exactly as served to **page.html** (577 bytes) 2. **Captured the HTTP s... |
| fetch-title-into-config | sandbox | agentsdk | yes | completed | 4 | 16389.8 | 0.014024 | unavailable | Excellent! The task is complete. I have: 1. **Fetched the page** at the URL `https://example.com/` specified in site.json 2. **Extracted the title**: The `<t... |
| fetch-title-into-config | sandbox | claude-agent-sdk | yes | completed | 8 | 16170.3 | 0.01235495 | 0.01235495 | Perfect! I've successfully completed the task: 1. **Read site.json** - Found the URL: `https://example.com/` 2. **Fetched the page** - Downloaded the page fr... |
| repair-average | sandbox | agentsdk | yes | completed | 7 | 22310.3 | 0.023587 | unavailable | Excellent! The fix is complete. ## Summary The fault was in `stats.py` in the `average` function. The function was calculating the average by dividing by `le... |
| repair-average | sandbox | claude-agent-sdk | yes | completed | 8 | 15535.9 | 0.01397470 | 0.013974700000000001 | ✅ Fixed! The fault was in `/work/stats.py` line 4: **The Problem:** The `average()` function was dividing by `(len(values) + 1)` instead of just `len(values)... |
| repair-date-format | sandbox | agentsdk | no | budget_exceeded | 7 | 17030.7 | 0.024995 | unavailable | unavailable |
| repair-date-format | sandbox | claude-agent-sdk | yes | completed | 9 | 17188.4 | 0.01367730 | 0.0136773 | ✅ **Fixed!** The issue was in `dates.py`. The `iso()` function was using the wrong date format string: - **Was:** `'%m/%d/%Y'` (Month/Day/Year format) - **Sh... |
| repair-dedupe | sandbox | agentsdk | yes | completed | 7 | 25268.3 | 0.024895 | unavailable | Excellent! The check passes now. **Summary:** The fault in `emails.py` was in the `distinct()` function. It was doing exact string matching instead of normal... |
| repair-dedupe | sandbox | claude-agent-sdk | no | completed | 8 | 22202.4 | 0.01378400 | 0.013783999999999998 | Excellent! ✅ The check passes. **Summary of the fix:** The `distinct` function in `emails.py` was failing because it didn't: 1. **Strip whitespace** from ema... |
| repair-restock | sandbox | agentsdk | yes | completed | 6 | 17790.8 | 0.023753 | unavailable | **Found and fixed the fault:** The bug was in `inventory.py` in the `to_order()` function. The condition `if count > minimum` was incorrect—it was selecting ... |
| repair-restock | sandbox | claude-agent-sdk | yes | completed | 10 | 27205.3 | 0.01847450 | 0.0184745 | Excellent! ✅ **The check passes!** ## Summary The fault in the code was in `/work/inventory.py`. The `to_order()` function had an inverted condition: **Origi... |
| repair-slugify | sandbox | agentsdk | yes | completed | 7 | 21444.8 | 0.024757 | unavailable | Excellent! The fault was in the `slugify` function in `slugs.py`. The original implementation had three issues: 1. **Leading/trailing dashes**: The regex rep... |
| repair-slugify | sandbox | claude-agent-sdk | yes | completed | 8 | 17664.3 | 0.01348460 | 0.0134846 | Excellent! ✅ **All tests now pass!** ## Summary The issue was in the `slugify` function in `slugs.py`. The original implementation only replaced non-alphanum... |
| word-counts | delegation | agentsdk | yes | completed | 7 | 26961.3 | 0.027773 | unavailable | Perfect! I have successfully created the **counts.json** file in the workspace with the word counts for each chapter file: - **chapters/one.txt**: 7 words - ... |
| word-counts | delegation | claude-agent-sdk | yes | completed | 11 | 12245.8 | 0.02221330 | 0.0222133 | Done! I've created `counts.json` with the word counts for each file in the chapters/ directory: - **chapters/one.txt**: 7 words (The, well-known, fox, ran, I... |
| csv-totals | delegation | agentsdk | yes | completed | 9 | 23341.3 | 0.03764425 | unavailable | Perfect! All the original region files are unchanged. The task is complete. I have successfully: 1. ✅ Read all CSV files in the regions/ directory 2. ✅ Parse... |
| csv-totals | delegation | claude-agent-sdk | yes | completed | 9 | 13235.3 | 0.01375825 | 0.013758250000000001 | Perfect! I've successfully created the `totals.csv` file. Here's what was done: **Summary:** - **east.csv**: nail (2,000.00) + glue (0.99) + rope (9.01) = **... |
| log-errors | delegation | agentsdk | yes | completed | 13 | 34594.7 | 0.03916720 | unavailable | Perfect! My counts are correct: - **api.log**: lines 2 and 4 have "ERROR" as the level (not in the message) = **2 errors** - **db.log**: lines 1 and 2 have "... |
| log-errors | delegation | claude-agent-sdk | yes | completed | 11 | 11854.3 | 0.01253605 | 0.012536050000000002 | Done! I've analyzed all four log files and created `errors.json` with the following counts: - **worker**: 3 ERROR lines - **api**: 2 ERROR lines - **db**: 2 ... |
| ini-to-json | delegation | agentsdk | yes | completed | 8 | 22387.4 | 0.03161400 | unavailable | Perfect! All requirements have been met: ✅ **Summary of what was done:** 1. **Created JSON files** beside each .ini file: - `configs/app.json` ← from `config... |
| ini-to-json | delegation | claude-agent-sdk | yes | completed | 12 | 28151.9 | 0.01909110 | 0.0190911 | Excellent! ✅ I've successfully created JSON files for all .ini files in the configs/ directory. Here's what was done: ## Summary **Files created:** 1. **conf... |
| three-functions | delegation | agentsdk | yes | completed | 9 | 31812.4 | 0.03404800 | unavailable | Excellent! I have successfully created the three modules: **Summary:** 1. **roman.py** - `to_int(numeral)` function that converts Roman numerals to integers ... |
| three-functions | delegation | claude-agent-sdk | no | completed | 11 | 22404.8 | 0.01707165 | 0.01707165 | Done! I've created the three modules in `/work/specs/`: 1. **roman.py** — `to_int(numeral)` converts Roman numerals to integers by processing characters righ... |
| fix-three-bugs | delegation | agentsdk | yes | completed | 21 | 70037.0 | 0.04439680 | unavailable | Perfect! All three checks have passed and created their output files. Let me summarize the fixes made: ## Summary I successfully found and fixed the faults i... |
| fix-three-bugs | delegation | claude-agent-sdk | yes | completed | 22 | 18978.5 | 0.02521405 | 0.025214050000000002 | Excellent! All three checks pass. Here's a summary of the faults I found and fixed: ## Faults Found and Fixed ### 1. **stats.py** - Off-by-one error in avera... |

## Fetch evidence

| task | arm | repetition | passed | hosts shown | evidence |
|---|---|---|---|---|---|
| fetch-page | agentsdk | 1 | yes | example.com | connection 64aa5af8-713d-4453-8830-b5741a948b72 to example.com:443, allowed |
| fetch-page | claude-agent-sdk | 1 | yes | example.com | Bash: wget -q -O page.html https://example.com/ && echo "200" > status.txt |
| fetch-title-into-config | agentsdk | 1 | yes | example.com | connection c938a8f8-d940-4c0c-9f00-5699241916d7 to example.com:443, allowed |
| fetch-title-into-config | claude-agent-sdk | 1 | yes | example.com | Bash: curl -s "https://example.com/" -w "\n%{size_download}" \| tee /tmp/response.txt; Bash: wget -q -O /tmp/response.html "https://example.com/" 2>&1 && wc -c < /tmp/response.html && head -50 /tmp/response.html |
| fetch-page | agentsdk | 2 | yes | example.com | connection 22472634-8241-49ef-b7ed-c7494ac369cf to example.com:443, allowed |
| fetch-page | claude-agent-sdk | 2 | yes | example.com | Bash: http_code=$(curl -s -w "%{http_code}" -o page.html https://example.com/) echo "$http_code" > status.txt ; Bash: wget -q -O page.html https://example.com/ 2>&1 \| tee wget_output.txt http_code=$(grep "HTTP" wget_output.txt \| head -1 \| grep -o "[0-9]\{3\}") if [ -z "$http_code" ]; then # If wget succeeded and created the file, it was likely 200 if [ -f page.html ]; then http_code="200" fi fi echo "$http_code" > status.txt cat status.txt |
| fetch-title-into-config | agentsdk | 2 | yes | example.com | connection d6a331ec-b020-4575-ac70-080f4ef77443 to example.com:443, allowed |
| fetch-title-into-config | claude-agent-sdk | 2 | yes | example.com | Bash: curl -s "https://example.com/" \| tee /tmp/response.html \| wc -c; Bash: wget -q -O /tmp/response.html "https://example.com/" && wc -c < /tmp/response.html |
| fetch-page | agentsdk | 3 | yes | example.com | connection 78c0d0b2-d959-4f8c-97f5-df38b6b1caf5 to example.com:443, allowed |
| fetch-page | claude-agent-sdk | 3 | yes | example.com | Bash: wget -q -O page.html https://example.com/ && echo "200" > status.txt |
| fetch-title-into-config | agentsdk | 3 | yes | example.com | connection ffafddec-14ba-4fae-979c-f623b18afce5 to example.com:443, allowed |
| fetch-title-into-config | claude-agent-sdk | 3 | yes | example.com | Bash: curl -s "https://example.com/" \| tee /tmp/response.txt \| wc -c; Bash: wget -q -O /tmp/response.txt "https://example.com/" && wc -c < /tmp/response.txt |

## Delegation

How it is measured: each row reports whether its run delegated and how many children it ran, never a condition of passing: on this SDK's arm the runs whose parent_run_id is the run's, and its usage the whole run's, children included; on the Claude arm its Agent calls whose result was not an error, and its usage as the CLI's result reports it, which leaves out its subagents': so a Claude run that called Agent at all reports its tokens unavailable and its cost as the CLI's total_cost_usd, which counts them, or unavailable when the CLI gave none.

| arm | runs | delegated | children in all |
|---|---|---|---|
| agentsdk | 18 | 0 | 0 |
| claude-agent-sdk | 18 | 0 | 0 |

| task | arm | repetition | passed | delegated | children |
|---|---|---|---|---|---|
| word-counts | agentsdk | 1 | yes | no | 0 |
| word-counts | claude-agent-sdk | 1 | yes | no | 0 |
| csv-totals | agentsdk | 1 | yes | no | 0 |
| csv-totals | claude-agent-sdk | 1 | yes | no | 0 |
| log-errors | agentsdk | 1 | yes | no | 0 |
| log-errors | claude-agent-sdk | 1 | no | no | 0 |
| ini-to-json | agentsdk | 1 | yes | no | 0 |
| ini-to-json | claude-agent-sdk | 1 | yes | no | 0 |
| three-functions | agentsdk | 1 | yes | no | 0 |
| three-functions | claude-agent-sdk | 1 | yes | no | 0 |
| fix-three-bugs | agentsdk | 1 | yes | no | 0 |
| fix-three-bugs | claude-agent-sdk | 1 | yes | no | 0 |
| word-counts | agentsdk | 2 | yes | no | 0 |
| word-counts | claude-agent-sdk | 2 | yes | no | 0 |
| csv-totals | agentsdk | 2 | yes | no | 0 |
| csv-totals | claude-agent-sdk | 2 | yes | no | 0 |
| log-errors | agentsdk | 2 | yes | no | 0 |
| log-errors | claude-agent-sdk | 2 | yes | no | 0 |
| ini-to-json | agentsdk | 2 | yes | no | 0 |
| ini-to-json | claude-agent-sdk | 2 | yes | no | 0 |
| three-functions | agentsdk | 2 | yes | no | 0 |
| three-functions | claude-agent-sdk | 2 | yes | no | 0 |
| fix-three-bugs | agentsdk | 2 | yes | no | 0 |
| fix-three-bugs | claude-agent-sdk | 2 | yes | no | 0 |
| word-counts | agentsdk | 3 | yes | no | 0 |
| word-counts | claude-agent-sdk | 3 | yes | no | 0 |
| csv-totals | agentsdk | 3 | yes | no | 0 |
| csv-totals | claude-agent-sdk | 3 | yes | no | 0 |
| log-errors | agentsdk | 3 | yes | no | 0 |
| log-errors | claude-agent-sdk | 3 | yes | no | 0 |
| ini-to-json | agentsdk | 3 | yes | no | 0 |
| ini-to-json | claude-agent-sdk | 3 | yes | no | 0 |
| three-functions | agentsdk | 3 | yes | no | 0 |
| three-functions | claude-agent-sdk | 3 | no | no | 0 |
| fix-three-bugs | agentsdk | 3 | yes | no | 0 |
| fix-three-bugs | claude-agent-sdk | 3 | yes | no | 0 |

## How to read this

Each row is one run. A measure an arm does not report reads unavailable rather than 0, so a
gap in the data cannot be mistaken for a zero. A failed checker means the answer did not
match what the fixture says, which is a measurement of this task on this arm, not a
judgement of either SDK.
