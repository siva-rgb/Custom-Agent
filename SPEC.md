# Product specification — custom-agent-sdk (Phase 0 to Phase 5A)

> Status: draft. A coding agent must not implement product code until this specification is approved through Genesis.

**Scope:** Stage 1, Phase 0 — the single-agent skeleton — plus the store-hardening requirements (FR-17..FR-21, NFR-8, AC-11..AC-15) that Phase 2 makes reachable, and the distribution and example requirements (FR-22..FR-25, NFR-9..NFR-10, AC-16..AC-19) for publishing the SDK as a standalone project, and, added by the owner's 2026-09-12 roadmap review to land before Phase 2, the honest-results requirements (FR-26..FR-34, NFR-11..NFR-12, AC-20..AC-26) and the safe built-in tools requirements (FR-35..FR-42, NFR-13..NFR-14, AC-27..AC-33). Those were added after Phase 0 was approved, measured rather than assumed: see the Phase 2 readiness section. Phase 2 is specified in two increments (DECISION-ce3b0e78): this document carries the first, M11 to M15 (FR-43 to FR-63, NFR-15 to NFR-20, AC-34 to AC-50), and the orchestrator, budgets, `ContextPolicy`, context compaction and replanning follow in the second. Phases 3–8 each get their own Genesis specification when they start, per the design docs' refusal to write low-level design for components that do not exist yet. Source of truth: `agent_sdk/agent-sdk-low-level-design (1).md` (Phase 0 detail) and `agent_sdk/agent-sdk-master-design-v0.3.md` (design of record).

## Problem

Building multi-agent products on a vendor agent SDK couples every product to one provider's harness, and leaves orchestration state, tool authorization, and evidence provenance as opaque vendor internals. This project builds the harness in-house so those three things are inspectable, portable, and governable.

Phase 0 does not solve that problem. Phase 0 proves the foundation the solution stands on: one agent, one loop, one tool call, fully persisted, fully provenance-tagged, fully tenant-scoped — with the interface seams that Phases 2–8 need already cut, so later phases add implementations rather than replace contracts.

## Users

- **Primary:** the developer building Stage 2's three products (Research Analyst, Software Tester, Agentic RAG) against this SDK's public API.
- **Affected:** operators debugging a run after the fact from persisted state and events; reviewers who must answer "exactly what configuration produced this run" without re-running it.
- **Not a user in Phase 0:** any end user of a Stage 2 product. Phase 0 ships no product.

## Functional requirements

- FR-1: `Runner.run(spec, task, config)` drives one agent to a terminal status of `completed`, `failed`, or `max_turns_exceeded`, and returns a `RunResult` carrying status, output, events, and usage. (Amended for M12: a run can also end `cancelled`, FR-50.)
- FR-2: Canonical primitives `Message`, `Role`, `ToolCall`, `ToolResult` exist provider-independently, and every `ToolResult` carries exactly one `ContentProvenance` (origin, instruction_authority, trust_zone, taint_flags, source_uri_or_hash).
- FR-3: A `ModelClient` protocol with `send(ModelRequest) -> ModelResponse`, implemented by an OpenAI-compatible adapter that calls the configured `BASE_URL` endpoint and maps its response to `ModelResponse` (message, tool_calls, stop_reason, usage, provider_response_id, provider_metadata).
- FR-4: `ToolSpec` (name, description, input_schema, risk_class, read_only, idempotent, approval_policy) and a `ToolRegistry` supporting registration and lookup; duplicate registration raises at registration time, not at call time.
- FR-5: `ToolExecutor` implements the fixed lifecycle — resolve, validate arguments, permission check, approval (auto-allow stub), `before_tool` hook, execute, assign provenance, `after_tool` hook, emit `ToolCalled` — returning a `ToolExecutionOutcome`.
- FR-6: A `PermissionChecker` protocol taking `(tool_call, principal_context)`, with `AllowlistPermissionChecker` as the default implementation.
- FR-7: A minimal `ContextAssembler` builds `ModelRequest` from message history and tool schemas, carrying provenance as request metadata rather than as model-readable instruction text.
- FR-8: A `RuntimeHook` interface with `before_model`, `after_model`, `before_tool`, `after_tool`, wired into `AgentLoop` and `ToolExecutor`, defaulting to `continue` at every point.
- FR-9: A `SessionStore` protocol with Postgres implementation exposing `append(run_id, message)` and `history(run_id)`; `sequence_no` is assigned inside the same transaction as the insert.
- FR-10: `RunEvent` records are emitted and persisted with the full envelope (event_id, schema_version, sequence_no, event_type, tenant/project/run ids, nullable agent/task/tool_call/attempt ids, parent_event_id, correlation_id, timestamp, payload) for the Phase 0 event set: `RunStarted`, `ModelCalled`, `ToolCalled`, `RunCompleted`, `RunFailed`. (Amended for M12: `RunCancelled`, FR-52.)
- FR-11: Exactly one `ExecutionManifest` row is written per run at start, capturing sdk_version, agent_spec hash, instructions_hash, model id/version/adapter_version, tool_spec_hashes, and policy_version.
- FR-12: A `ModelRegistry` records provider, model_id, model_version, adapter_version, and capabilities (max_context_tokens, supports_parallel_tool_calls, pricing). (Amended for M9 with the owner's approval, decision D3: the single `cost_per_token`, which nothing read, is replaced by `ModelPricing`; see FR-30.)
- FR-13: The error taxonomy exists as a hierarchy: `AgentSDKError` → `ModelError` (Timeout, RateLimited, ProviderUnavailable, InvalidStructuredOutput) / `ToolError` (NotFound, ValidationError, PermissionDenied, ApprovalRequired, Timeout, ExecutionError) / `WorkflowError` (BudgetExceeded, MaxTurnsExceeded, MaxDepthExceeded, DependencyFailed, ReplanLimitExceeded, Cancelled).
- FR-14: `AgentLoop` terminates at `max_turns` with status `max_turns_exceeded` as a defined terminal state, never as an exception escaping to application code.
- FR-15: `ModelError.Timeout` and `ModelError.RateLimited` retry up to 2 times with exponential backoff; every other `ModelError` propagates immediately without retry.
- FR-16: Future-seam types are defined but only minimally implemented: `ToolExecutionOutcome` (only `Completed` and `Failed` reachable), `RunInterruption` (type only, no persistence), `ModelRequest.output_schema` (always `None`), `PrincipalContext` (persisted, never read).

### Phase 2 readiness — store hardening

Phase 2 introduces parallel subagents, which makes three Phase 0 assumptions
reachable that Phase 0 could legitimately assume away. Each requirement below
was written against a measured failure, not a suspected one; the measurements
are recorded in `.genesis/project.json` (KNOWLEDGE-e52fb4dc, KNOWLEDGE-010d12d3).

- FR-17: The schema has a versioned migration path. Applying migrations to a database created by an earlier schema brings it to the current version, records which migrations ran, and is idempotent. `apply_schema`'s `CREATE TABLE IF NOT EXISTS` is a no-op for anything new on an existing database, so today a column added to `schema.sql` is silently not created and the code fails later at insert time. FR-17 is ordered first because FR-18 and FR-21 both need a schema change to reach an existing database.
- FR-18: `run_events.sequence_no` is assigned inside the insert from the stored maximum for that run, as `messages.sequence_no` already is — never from an in-process counter. A second event sink for one run (a subagent, or any resumed run) must continue the sequence rather than restart it.
- FR-19: Concurrent appends to one run are available, not merely safe. A losing writer to `messages` or `run_events` retries and commits; no caller ever receives a raw driver exception for a write that a retry would have completed.
- FR-20: Persistence does not block the event loop. Store calls issued from async code use non-blocking I/O and a connection pool, replacing the per-call connect/authenticate/close cycle.
- FR-21: A run may record the run that spawned it, so a subagent's trace reconstructs together with its parent's. `runs` has no such column today.

### Distribution and examples (M8)

M8 publishes the SDK as a standalone project. It adds no SDK capability: every
example uses only what Phase 0 and M7 built, and says so where a reader would
reasonably expect more.

- FR-22: The SDK is installable as a package from a `pyproject.toml` that declares the same runtime dependencies as `requirements.txt`, puts test and example dependencies in optional extras, and ships `schema.sql` and every file in `migrations/` as package data, so `apply_schema` works from an installed copy and not only from a checkout.
- FR-23: A `scripts/` directory holds runnable examples, one activity per file, written against the public API: a minimal agent; custom tools (schemas, validation failures, async tools, timeouts, tool errors); permissions and runtime hooks; persistence and trace reconstruction; switching models; bridging tools from an MCP server; recording a delegated child run under its parent (FR-21); and testing an agent offline with a scripted model client.
- FR-24: Every example runs in two modes: live against the configured gateway (and the database, where the example is about persistence), and offline with `--offline`, using a scripted `ModelClient`, no network and no database, so an example can be checked without credentials.
- FR-25: The MCP example states plainly that the SDK has no native MCP support (Phase 4), bridges an MCP server's tools into `Tool` objects itself, and relabels their results with MCP-origin, untrusted `ContentProvenance` through a `RuntimeHook` -- because the executor records every tool result as a trusted internal tool, which is wrong for content from an external server (ADR-26). Amended by FR-126 (M33): once `agentsdk.mcp` exists, the example says it bridges by hand to show the mechanism, and points to native support, instead of stating that there is none.

### Honest results (M9)

M9 makes a run's result tell the truth about how it ended and what it cost. Gateway
behaviour quoted below was measured on 2026-09-12 against `openai.gpt-4o-mini` and
`bedrock.anthropic.claude-haiku-4-5`, not assumed. Decisions D1 to D10 are the owner's
of the same date.

- FR-26: A model response whose `stop_reason`, as the `after_model` hook leaves it, is `MAX_TOKENS` or `CONTENT_FILTER` ends the run `failed` with error `max_tokens` or `content_filter` respectively, on whichever turn it arrives, the last turn `max_turns` allows included. The response message is still appended to history and its `ModelCalled` event still emitted, so the record shows what the model produced; but no tool call in that response reaches the executor: no permission check, no `before_tool` hook, no `ToolCalled` event, no tool-result message. A cut-off call list or cut-off arguments cannot be told apart from complete ones, and arguments that decode prove nothing: at the limit, `gpt-4o-mini` returned a tool call with undecodable arguments and Claude Haiku one whose arguments decoded. A filtered response is likewise not the answer the model would have given (D1). `RunResult.output` carries the response text, or None when it had none. An unrecognised stop reason (`OTHER`) ends the run as it does today. `runs.status` already allows `failed`, so no status migration is needed.
- FR-27: Max output tokens can be set on `AgentSpec` and on `RunConfig` as `max_output_tokens`; a run value overrides the agent's. When either is set, every model request of the run carries it, overriding the client's own default. When neither is set, the client's default applies unchanged (1024 for `OpenAICompatibleModelClient`). Invalid values are refused at construction, by field name, like `max_turns`: a bool, a non-int, less than 1, or more than 2**31-1.
- FR-28: A provider-neutral `ReasoningEffort` (`low`, `medium`, `high`) can be set on `AgentSpec` and on `RunConfig`; a run value overrides the agent's. It reaches the provider payload only when set: an unset effort adds no key, so models that reject the parameter are unaffected. Setting a reasoning effort with no explicit `max_output_tokens` on the agent or the run is a configuration error raised at the `Runner.run` call site (D2): with the adapter's 1024 default, Claude Haiku answered HTTP 400 because `max_tokens` must exceed the thinking budget.
- FR-29: `Usage` adds `cache_read_tokens`, `cache_write_tokens` and `reasoning_tokens`, each defaulting to 0 and coerced by `Usage` itself like the existing fields (INVARIANT-3c123c38). Their meaning is fixed and provider-neutral: `prompt_tokens` includes cache-read and cache-write tokens, and `completion_tokens` includes reasoning tokens. That is the gateway's own accounting (2560 cached of 2620 prompt tokens; 25 reasoning of 45 completion tokens). The OpenAI-compatible adapter reads both shapes the gateway returns: OpenAI's `prompt_tokens_details.cached_tokens` and `completion_tokens_details.reasoning_tokens`, and Anthropic's top-level `cache_read_input_tokens` and `cache_creation_input_tokens` beside `prompt_tokens_details.cache_write_tokens`. A quantity reported in two places is counted once. `ModelCalled` carries all six counts, and usage rebuilt from events on the failure path rebuilds all six.
- FR-30: `ModelCapabilities.cost_per_token` is replaced by `ModelPricing`: USD-per-token prices for input, output, cache read and cache write (D3; FR-12 amended). One model call costs `(prompt - cache_read - cache_write) x input + cache_read x cache_read_price + cache_write x cache_write_price + completion x output`, with reasoning billed inside completion and never added again. A call's cost is None when its model has no registry entry or no pricing, or when any token class with a non-zero count has no price. A run's `RunResult.cost_usd` is the sum of its calls' costs, and None if any call's is None: never 0 for an unknown cost, never a partial sum. Money is a `Decimal`, never a float. The model priced is the one the request was sent with. The default registry ships no prices: the gateway's `/model/info` returns 403, and a bundled price that goes stale reports a wrong number rather than an unknown one. Each `ModelCalled` event carries its call's cost, so a failed run's cost reconstructs the way its usage does.
- FR-31: Migration `0003` persists what FR-26 to FR-30 compute (D4). `runs` gains the six token totals and `cost_usd NUMERIC` (NULL when unknown), written wherever a terminal status is written, including the Runner's failure path. `execution_manifests` gains `max_output_tokens`, `reasoning_effort` and the `ModelPricing` used, each NULL when unset, so a cost stays auditable after prices change. Rows written before `0003` keep NULL. `agent_spec_hash` is unchanged, so manifests stay comparable across the migration.
- FR-32: When no model is named, the Runner records the client's default model id (KNOWLEDGE-862c2e9e) in `runs.model_id`, the manifest and the `RunStarted` payload, and prices by it. The id comes from an optional read-only `default_model_id` on the client. `ModelClient` stays `send()`-only: a client without that attribute still works, recording NULL and `unspecified` as today, with a None cost. `OpenAICompatibleModelClient` provides it.
- FR-33: The two M3 limitations in ASSUMPTION-75110765 are closed. (1) The body of an error response cannot change its classification: every 429 is `ModelRateLimited` and retried, and every 5xx is `ModelProviderUnavailable`, whatever the body contains. (2) Redaction is symmetric: no string anywhere in a `ModelResponse` built from a 2xx body contains the credential. That covers content, tool call ids, names, argument keys and values, `provider_response_id` and `provider_metadata`, and holds even where the wire body JSON-escaped the key. A base64, URL-encoded or line-wrapped rendering stays out of reach, as today.
- FR-34: `scripts/09_limits_and_cost.py` shows a run cut off by `max_output_tokens` ending `failed` with `max_tokens`, and a run reporting `cost_usd` from caller-supplied prices, in both FR-24 modes. The README and `scripts/README.md` list it (D9).

### Safe built-in tools (M10)

M10 adds Tier 1 read-only tools a caller must opt into. Every refusal below is an ordinary
tool error the model sees, never a raise and never a run failure.

- FR-35: The module `agentsdk.builtin_tools` provides factories that return `Tool` objects. Importing `agentsdk` does not import it, and nothing registers a built-in tool automatically: a Runner holds only the tools its caller passed. An empty `tool_profile` still denies every built-in call. Every built-in is `RiskClass.READ_ONLY` with `read_only=True`.
- FR-36: The file tools (read, list, glob, grep) are built with a root folder the caller supplies, which must exist and be a directory; it is resolved once, at construction. Every path a file tool reads, lists, matches or returns must resolve, after following every symlink, junction and reparse point, to a location inside the root. That check is made on the file actually opened, not only on the path before opening, so a link swapped between check and open cannot escape. Anything else is refused, without revealing the resolved outside path or its content. Refusal covers every escape form: `..` segments; absolute, drive-letter and drive-relative (`C:x`) paths; UNC and device paths (`\\server\share`, `\\?\`, `\\.\`); reserved device names (`CON`, `NUL`, `COM1`), with or without an extension; alternate data streams (`name:stream`, `::$DATA`); trailing dots and spaces; 8.3 short names; and glob patterns or traversals that would follow a link out. A file with more than one hard link is refused, because a hard link to an outside file cannot be told apart by its path (D6). The root folder is covered by each file tool's schema hash.
- FR-37: The file tools are bounded: a read is capped in bytes; list and glob results are capped in count; grep is capped in matches and skips files larger than the read cap; a binary file is reported, never returned as text. grep matches literal text, not regular expressions (D6): a model-supplied pattern can backtrack catastrophically, and a timeout cannot interrupt a synchronous function. No file tool performs I/O on the event loop's thread.
- FR-38: The HTTP fetch tool is built with a required allowlist, and an empty allowlist refuses every URL. Entries are host names, compared after lowercasing, trailing-dot removal and IDNA normalisation; an explicit `*.` entry admits subdomains. Only http and https are allowed, and a URL carrying userinfo is refused. Every hop is checked, the first request and each redirect up to a redirect cap: the host must match the allowlist, and every address it resolves to must be globally routable. That refuses private, loopback, link-local (including 169.254.169.254), unique-local, unspecified, multicast, shared, reserved, and IPv4-mapped or otherwise embedded forms of those, whether named or written as a numeric host in any spelling. The connection goes to an address that was checked, never to a second DNS answer. Environment proxy settings are ignored: httpx honours `HTTP_PROXY` by default, and a proxy bypasses the address check. Fetch sends no `Authorization`, `Cookie` or `Proxy-Authorization` header, no SDK credential value, and no cookie between hops. The body is read as a stream and stopped at a cap on decoded bytes, so a compressed body is bounded too, and one total deadline covers every hop and the body. A non-text content type is refused. The result records the final URL as `source_uri_or_hash`, and the allowlist is covered by the tool's schema hash.
- FR-39: The web search tool is built with a required `SearchBackend`, a protocol with an async `search(query, max_results)` returning results with a title, URL and snippet. No backend or vendor ships with the SDK. The number of results and the size of each are capped, and a backend exception becomes a tool error.
- FR-40: A `ToolSpec` may declare the provenance of its results: origin, trust zone, instruction authority and taint flags. The default is today's `internal_tool`, so existing tools are unchanged, and executor step 7 applies the declaration. Fetch and search declare `external_tool`, `untrusted`, `data_only`, and the taint flags `external_content` and `prompt_injection_risk`. When the tool ran and then failed (it raised, timed out, or returned unstorable content), the error result carries the declared trust zone, authority and taint, because the error text can carry external bytes (M8 review caveat 3); its source stays the executor's error URN. Failures before the tool ran (not found, validation, permission, `before_tool` rejection) keep `executor_error`; today the `before_tool` rejection passes `tool_reached=True`, and nothing reads that flag yet. Declared provenance and the output cap (FR-41) are covered by `schema_hash`, and a tool that declares neither keeps its current hash.
- FR-41: Every tool, not only built-ins, has an output cap: `ToolSpec.max_output_chars`, a positive int defaulting to 50,000, with no uncapped setting (D5). It applies to every `ToolResult` the executor returns: a success, any error, and content an `after_tool` hook substituted. Content over the cap is cut to the cap, never inside a character, and followed by a marker the model can read that states the original and the kept length. The `ToolCalled` payload records the original length and whether the content was truncated.
- FR-42: `scripts/10_builtin_tools.py` shows file tools confined to a temporary root and a fetch tool with an allowlist. Offline, it shows refusals that need no network; live, it fetches one allowlisted public URL. The README and `scripts/README.md` list it (D9).

### Phase 2, increment 1: foundations (M11 to M15)

Phase 2 builds orchestration and parallel subagents on this SDK. The owner split its
specification in two (DECISION-ce3b0e78): this increment specifies what the orchestrator
will stand on, and the second specifies the orchestrator itself once these exist. The
owner's decisions P2-D1 to P2-D4 are recorded (DECISION-ce3b0e78, DECISION-c2da306d,
DECISION-a44db7e4, DECISION-64360826). The owner accepted P2-D5 to P2-D11 on 2026-09-14
and, from the backlog review of the same day, added two milestones before the second
increment is specified: M14, a minimal OpenTelemetry exporter pulled forward from Phase 8,
and M15, the first ADR-12 comparison. After four read-only reviews of this draft against the
code on the same day, the owner decided that parallel tool calls are opt-in per tool
(P2-D14) and that M15 runs `claude-haiku-4-5`. The milestones land in order, because each
adds the migration the next builds on. D13 (DECISION-2bad84bb) applies throughout:
in-process caller code is trusted, and forgery past constructors is outside the threat model.

| Decision | P2-D5 to P2-D12 and P2-D14 accepted 2026-09-14 (P2-D12 with M14, DECISION-8793bdd7); P2-D13 proposed with M15 |
|---|---|
| P2-D5 `SchedulerLimits` defaults | `max_concurrent_tools` is 4 per run; no per-tool and no per-provider limit unless one is set |
| P2-D6 File-tool threads | One SDK-owned pool shared by every built-in file tool in the process, 4 threads by default, configurable |
| P2-D7 Cost of a run cancelled mid-call | A model call is in flight from entering `ModelClient.send` until it returns; waiting for a provider slot (FR-46) is not in flight. A call in flight at cancellation may have been billed and reports no usage, so the run's `cost_usd` is None (NFR-11); usage is the sum of the calls that answered |
| P2-D8 Artifact storage | Postgres, the sole durable backend (Constraints): metadata and content in one table, content capped at 10,485,760 bytes (10 MiB) per artifact by default |
| P2-D9 `ToolCalled` order in a parallel batch | Emitted as each call finishes, each carrying its `tool_call_id` in the envelope; the order of one batch's events among themselves is unspecified, `sequence_no` stays unique and contiguous (NFR-17), and history keeps issue order (P2-D2) |
| P2-D10 Migrations | `0004` (M11) records scheduler limits in the manifest; `0005` (M12) admits the `cancelled` status; `0006` (M13) adds artifacts |
| P2-D11 Examples | `scripts/11_run_handle.py` (event streaming and cancellation), `scripts/12_artifacts.py`, and, with M14, `scripts/13_telemetry.py` |
| P2-D12 Telemetry | An optional `otel` extra pinning `opentelemetry-api`, `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` at 1.44.0, also listed below `# --- test` in `requirements.txt` and in `scripts/requirements.txt` because the gate and example 13 need them; spans follow OpenTelemetry semantic conventions v1.40.0; no message or tool content is exported in M14; the SDK chooses no backend (backlog I-19) |
| P2-D13 Comparison | 12 tasks over files in a local fixture folder, each run 3 times on this SDK and on the raw Claude Agent SDK (`claude-agent-sdk==0.2.152`, only in the `eval` extra and `evals/adr12/requirements.txt`), both with `bedrock.anthropic.claude-haiku-4-5` through the same gateway and with read-only tools; web tasks are left out (FR-61); the harness lives in `evals/adr12/`, outside the package |
| P2-D14 Parallel eligibility | A tool call joins a parallel batch only when its tool declares `concurrency_safe=True`, a new `ToolSpec` field defaulting to False; the built-in read-only tools declare it. `read_only` defaults to True, so using it would have made every undeclared tool parallel, including tools that delete (owner, 2026-09-14) |

#### M11: concurrency foundations

- FR-43: `SchedulerLimits` is a public frozen type with `max_concurrent_tools` (a positive int, default 4, P2-D5), `tool_concurrency_limits` (a mapping from tool name to a positive int, default empty) and `provider_concurrency_limits` (a mapping from model client key to a positive int, default empty); the mappings are copied into immutable mappings at construction. `Runner(scheduler_limits=...)` sets the provider limits, shared by every run that Runner drives, and the default per-run limits; a provider limit naming a key that is not one of the Runner's model clients is refused at `Runner` construction. `RunConfig.scheduler_limits`, when set, replaces the Runner's per-run and per-tool limits as a whole for that run, and a `RunConfig` whose limits carry provider limits is refused at construction, because a limit shared by many runs cannot be set by one of them. Invalid values are refused at construction by field name, as `max_turns` is: a bool, a non-int, less than 1 or more than 2**31-1; a mapping that is not a mapping; and a key that is not an exact, non-empty `str` or that cannot be stored (`unstorable_reason`), so no run completes in memory and fails on Postgres (M5 round 8). Migration `0004` gives `execution_manifests` a `scheduler_limits` JSONB column holding the run's effective limits, NULL for rows written before it, idempotent per FR-17 (P2-D10). The fields the design names for the orchestrator (`max_concurrent_subagents`, `max_tasks_per_run`, `queue_policy`) are added by the second increment, not reserved now.
- FR-44: Parallel tool calls (P2-D2, DECISION-c2da306d, ADR-30, P2-D14). `ToolSpec` gains `concurrency_safe`, a bool defaulting to False that enters `schema_hash` only when True, so every existing tool keeps its hash. The tool calls of one model response are taken in the order the model issued them and split into consecutive batches: a call whose name resolves to a registered tool declaring `concurrency_safe=True` joins the current batch, and any other call, including one naming no registered tool, is a batch of its own. Batches execute one after another. Within a batch, executor steps 1 to 5 (resolve, validate, permission, approval, `before_tool`) run for every call, in issue order, on the event loop's thread, before any call of the batch reaches step 6. A call then acquires its slots immediately before step 6 and releases them after step 9, with at most `max_concurrent_tools` calls of the run, and at most a tool's entry in `tool_concurrency_limits` calls of that tool, between steps 6 and 9 at once. A call's timeout, and the point after which an error carries its declared provenance (FR-40), begin at step 6; a call finishes when its step 9 is done. Each call still yields its own outcome through the executor's total boundary, so one call failing neither cancels nor changes another; if a `BaseException` escapes a call, or the task running the batch is cancelled, the batch's other calls are cancelled and awaited, never left running. Results are appended to history in one tool message in issue order, whatever order the calls finish in. `max_concurrent_tools=1`, or tools that do not declare `concurrency_safe`, reproduce today's strictly sequential execution. Hooks and permission checkers are still called on the event loop's thread, never from two threads, but a call's `after_tool` may now run while another call of its batch is between steps 6 and 9. A synchronous tool implementation still runs inline on the event loop (FR-5) and gains nothing from a batch; the built-in tools are asynchronous. Every `ToolCalled` event now populates the envelope's `tool_call_id`, NULL since Phase 0, so a consumer can pair events with calls without reading payloads.
- FR-45: The built-in file tools (FR-36) run their blocking work (the read, list, glob and grep functions) on a thread pool the SDK owns, never on the event loop's default executor, which every store call uses (FR-20). One pool serves every file tool in the process. It holds 4 threads by default (P2-D6), set with `agentsdk.builtin_tools.set_file_tool_threads(n)` before the first file tool call and refused with `RuntimeError` after it, and its threads are named `agentsdk-file-tool-<n>`. The wait for a pool thread counts against the call's executor timeout; if the timeout expires first, the blocking work never starts. A call already running cannot be interrupted and ends at its own walk budget. With every pool thread busy, store calls are unaffected. Round 1 of the M10 review measured store latency of 139 s with 20 concurrent greps sharing the default pool (KNOWLEDGE-0d5f3a4e, DECISION-ae7e223f). The fetch tool's name resolution still uses the default executor (see Risks).
- FR-46: `provider_concurrency_limits` caps the `ModelClient.send` calls in flight for one model client key across every run of one Runner. A call over the limit waits for a slot and is not refused, and its wait is not part of the client's own timeout. The limit counts `send` calls, not HTTP requests: a slot is held through the client's own retries and backoff (FR-15).
- FR-47: The carry-overs from round 5 of the M10 review are closed. (1) A result whose `source_uri_or_hash` is a `str` subclass is stored with that text copied into an exact `str` with `str`'s own methods, as step 8 copies content, and the 8,192-character bound is measured on the copy, so a subclass reporting a false length is bounded by what it holds (KNOWLEDGE-739aca22). (2) The source bound is pinned: 8,192 characters are accepted and 8,193 refused (KNOWLEDGE-57234fb3). (3) A file or folder name the store cannot hold, such as one with a lone surrogate, no longer turns a whole `list_directory`, `glob` or `grep` result into a tool error at the executor's storability check (step 7): the file tools withhold that entry, and for a folder its whole subtree, count it among the withheld entries, and return the rest.

#### M12: run handles, runtime event streaming and cancellation

- FR-48: `Runner.start(spec, task, config)` is a coroutine that validates configuration exactly as `Runner.run` does, raising the same configuration errors at the call site before any run is started, and then returns a `RunHandle` for a run already under way, without waiting for it to finish. `Runner.run` keeps its signature and its result: it is a run started this way and awaited to its end. A run belongs to the event loop that started it.
- FR-49: A `RunHandle` exposes `run_id`, available at once; `events()`, an async iterator over the run's `RunEvent`s in `sequence_no` order; `result()`, a coroutine returning the run's `RunResult`; `state()`, a snapshot of whether the run is still running or its terminal status, with the usage, cost (None while a model call is in flight) and turns recorded so far; and `cancel(reason=None)`. Every `events()` iterator yields the whole stream from the run's first event, whenever it was opened, then each new event as it is recorded, in `sequence_no` order, holding an event back until every lower number has been yielded; it ends when the run ends, after its terminal event, or after the last recorded event if the terminal event could not be recorded. Several iterators may be open at once, and each receives every event. The events yielded are exactly those in `RunResult.events`, on the in-memory and the Postgres backends alike. `result()` returns the same `RunResult` however often it is awaited. Cancelling a coroutine that awaits `result()` or iterates `events()` does not cancel the run.
- FR-50: Cancellation (P2-D3, DECISION-a44db7e4). `cancel(reason=None)` is idempotent, and has no effect on a run that has already ended or whose terminal event is being written. Once it takes effect, the run starts no further model call and no further tool call; a model call in flight (P2-D7) is abandoned; a model call waiting for a provider slot (FR-46) is abandoned without `send` being called; and tool calls between steps 6 and 9 are cancelled, their implementations receiving `asyncio.CancelledError` when awaitable. A file tool's worker thread already running is not waited for, and its result is discarded (FR-45). A store write or event emission already started when cancellation takes effect is completed, shielded from the cancellation, before the run's terminal writes, and nothing is written for the run after its terminal event. The run then ends with the new terminal status `RunStatus.CANCELLED`: `RunCancelled`, carrying the reason, is emitted once and is the run's last event; `runs.status` is `cancelled`, with usage and cost recorded as on every other terminal path (FR-31); `RunResult.output` is None; and `RunResult.error` carries the reason, or `cancelled` when none was given or the reason cannot be stored. Every tool call of a response whose calls the run had begun to execute is paired with a result: a call that did not finish gets an error result of type `ToolCancelled`, a new `ToolError`, carrying its tool's declared provenance if it had reached step 6 (FR-40, DECISION-ea6e1daf), and its `ToolCalled` event, with `is_error` true, is emitted before `RunCancelled`. A response stopped by `max_tokens` or `content_filter` still keeps its unexecuted calls without results (FR-26, AC-20). Usage is the sum of the calls the model answered. When a model call was in flight at cancellation, `cost_usd` is None (P2-D7, NFR-11). Cancelling the task that awaits `Runner.run`, or a `CancelledError` raised by a collaborator, ends the run the same way, records it, and still raises `CancelledError` to the caller. This amends INVARIANT-af776957 (a cancellation is recorded, then re-raised) and closes KNOWLEDGE-b3c2b462, which had placed the fix in Phase 6.
- FR-51: Migration `0005` makes `runs.status` admit `cancelled`: it drops the check constraint on `runs.status`, found by its definition rather than an assumed name, and adds one admitting `cancelled` beside the existing statuses (P2-D10). `run_events.event_type` has no constraint, so `RunCancelled` needs no migration. The migration is idempotent, per FR-17, and `schema.sql` is not edited.
- FR-52: `EventType` gains `RunCancelled`, and the error taxonomy gains `ToolCancelled(ToolError)`. Every event sink numbers and records events under a lock: `InMemoryEventSink` no longer reads its length and appends in two steps, and the Postgres sink's `events()`, and so `RunResult.events`, are in `sequence_no` order. The `ToolCalled` events of a parallel batch are emitted as each call finishes (P2-D9).

#### M13: artifacts

- FR-53: `ArtifactRef` is a public frozen type with `artifact_id` (a canonical UUID the store issues), `tenant_id`, `project_id`, `uri`, `mime_type`, `content_hash` (the SHA-256 of the content, as lowercase hex), `size` in bytes, `created_by_agent`, `source_run` (a canonical UUID or None), `source_task` (None until plan nodes exist), `provenance`, `classification` (optional text), `created_at` and `expires_at` (timezone-aware, or None). `provenance` is a `ContentProvenance` passed through `primitives.checked_provenance`, the check executor step 8 applies, moved from the executor so the executor and the stores share it: labels must be the enums' own members and the source bounded text. `uri` is `urn:agentsdk:artifact:<artifact_id>`, and names neither a host path nor a credential.
- FR-54: `ArtifactStore` is a protocol whose methods are coroutines: `put`, `get`, `metadata`, `delete` and `expire`, on a store bound to one tenant and project (ADR-11). `Persistence.artifact_store(tenant_id, project_id)` returns the Postgres store for that scope and refuses an empty or unstorable scope. `put` takes the content as `bytes` (a `bytearray`, `memoryview` or subclass is copied into exact `bytes`), a MIME type of the form `type/subtype`, provenance, the creating agent, and an optional source run, classification and expiry time. `mime_type`, `created_by_agent` and `classification` are at most 255 characters and must be storable (`column_rejection_reason(..., "TEXT")`); an expiry time must be timezone-aware and later than the store's clock; and content over the size cap (10,485,760 bytes by default, P2-D8, set per store, with a bool, a non-int or a value below 1 refused) is refused before anything is written. Each refusal of `put` is a `ValueError` naming the field. `put` issues a new `artifact_id`, never deduplicates identical content, and returns the `ArtifactRef`. `get(artifact_id)` takes an id, not a uri, and returns the content after verifying it against `content_hash`, raising `ArtifactIntegrityError` rather than returning content that does not match. `get`, `metadata` and `delete` raise `ArtifactNotFound`, whose message names only the requested id, for an artifact of another tenant or project, a deleted one, an expired one and an id that never existed, indistinguishably. Expiry is compared with the store's clock (`datetime.now(timezone.utc)` by default, injectable): an artifact whose `expires_at` is at or before it is not found by any method even before `expire` runs, and `expire` removes every such artifact of the scope and returns how many it removed. `delete` and `expire` remove rows; there is no update. `ArtifactNotFound` and `ArtifactIntegrityError` are `AgentSDKError`s.
- FR-55: The SDK ships an in-memory `ArtifactStore` and the Postgres one, backed by migration `0006`: an `artifacts` table holding metadata and content, with `tenant_id` and `project_id` NOT NULL and an index leading with `(tenant_id, project_id)` (NFR-2), and `source_run` referencing `runs` (P2-D8, P2-D10). Both implementations behave identically under FR-54. A `source_run` must be a run of the same tenant and project, as a parent run must be (FR-21): the Postgres store checks it in the same statement as the insert, as `start_run` checks `parent_run_id`, and the in-memory store is built with a callable `(tenant_id, project_id, run_id) -> bool` naming the runs it may accept, and refuses every `source_run` without one. The Postgres store does its I/O through `asyncio.to_thread` and reaches the database only through the connection pool, so no artifact I/O runs on the event loop's thread (FR-20). Test cleanup removes artifacts before the runs they name.
- FR-56: `scripts/11_run_handle.py` streams one run's events through a `RunHandle` and cancels a second run mid-flight, and `scripts/12_artifacts.py` puts, reads and scopes an artifact (P2-D11). Both run in both FR-24 modes, the README and `scripts/README.md` list them, and `tests/test_distribution.py`'s `EXPECTED_EXAMPLES` gains 09 to 12; 13 is added with its example in M14 (FR-60; owner decision, 2026-09-15).

#### M14: timings and a minimal OpenTelemetry exporter

- FR-57: Every `ModelCalled` payload records `started_at` (UTC, ISO-8601, the wall-clock time `ModelClient.send` was entered), `duration_ms` (a float, measured with `time.perf_counter_ns` around `send`), `queued_ms` (the wait for a provider slot before `send`, FR-46), `model`, the model the request was sent with (a `before_model` hook may change it; with no model named it is FR-32's recorded model; FR-30 prices by it), `provider`, the model client key, fixed for the run, and `provider_name`, the name the client declares through an optional read-only `provider_name` attribute, read once per run as FR-32 reads `default_model_id`, or None when it declares none (`ModelClient` stays `send()`-only). `RunStarted` records the run's `parent_run_id` (FR-21), None for a top-level run, so a run's own events name its parent. Every `ToolCalled` payload records `started_at` (at step 6), `duration_ms` from step 6 to step 9, and `queued_ms`, the wait between the executor receiving the call and its slots being granted (FR-44), so a slow tool and a saturated limit can be told apart; a call that never reached step 6 records `started_at` as None and both measures as 0. The terminal event records the run's `started_at` and `duration_ms`. A model call that raises `ModelError` emits no `ModelCalled` and so records no timing. Payloads are JSONB, so no migration is needed, and a timing never changes a run's outcome.
- FR-58: `agentsdk.telemetry`, a single module not imported by `import agentsdk`, provides `OpenTelemetryExporter`, built with a `TracerProvider` the caller owns. It turns a run's events into spans after they happen, from the recorded timings: the run becomes an `invoke_agent` span, each `ModelCalled` a `chat` span and each `ToolCalled` an `execute_tool` span beneath it. A run whose parent run's `invoke_agent` span this exporter instance has already started is linked to that span; any other child run carries `agentsdk.parent_run_id` only. The parent is read from the run's own `RunStarted` event (FR-57). It consumes a `RunHandle` (FR-49) or a finished `RunResult`, so it adds nothing to the path a run takes.
- FR-59: Span attributes follow OpenTelemetry semantic conventions v1.40.0 (P2-D12), and every span records that version as `agentsdk.semconv_version`: `gen_ai.operation.name`; `gen_ai.agent.id`, the `AgentSpec.id`; `gen_ai.request.model`; `gen_ai.provider.name` only when the model client declares a provider name, read from `ModelCalled.provider_name` (FR-57), with the client key as `agentsdk.model_client_key`; the token counts M9 records, as `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens` and `gen_ai.usage.cache_creation.input_tokens`; `gen_ai.response.finish_reasons`; and on a tool span `gen_ai.tool.name`, `gen_ai.tool.call.id`, `error.type` when the call failed, `agentsdk.tool.is_error` and `agentsdk.tool.truncated`. Every span carries `agentsdk.run_id`, `agentsdk.tenant_id` and `agentsdk.project_id`, and `agentsdk.parent_run_id` when set. A call's cost is exported as `agentsdk.cost_usd`, a decimal string, only when it is known: an unknown cost is absent, never 0 (NFR-11). No message content, tool argument or tool result is exported, and no credential.
- FR-60: Telemetry never affects a run. The exporter owns one worker thread fed by a bounded queue, and every span is created and ended on that thread, whatever span processor the caller's provider uses, so a synchronous processor or a blocking exporter cannot stall the event loop. A full queue drops events and increments `OpenTelemetryExporter.dropped`; an exception increments `OpenTelemetryExporter.errors`; neither is raised. An exporter, tracer provider or collector that raises, stalls or cannot be reached changes no run's status, result, events or stored rows. `scripts/13_telemetry.py` shows a run's span tree through an in-memory exporter offline and sends it over OTLP/HTTP to `OTEL_EXPORTER_OTLP_ENDPOINT` live (P2-D11); `.env.example` names that variable and AC-17's offline run removes it, and `tests/test_distribution.py`'s `EXPECTED_EXAMPLES` gains 13 (owner decision, 2026-09-15; see FR-56). The README shows the SQL-dashboard route over Postgres, which needs no exporter.

#### M15: the first ADR-12 comparison

- FR-61: `evals/adr12/` holds a comparison harness outside the `agentsdk` package, so not in the wheel (FR-22), and a set of 12 tasks over files in a local fixture folder, each with a deterministic checker: single-step answers, multi-step tool use, long work within a turn limit, and a task the agent should decline. Web tasks are left out: FR-38 refuses loopback addresses, and the Claude Agent SDK's WebFetch upgrades to HTTPS, sends the host name to Anthropic for a safety check and summarises pages. Each task runs on two arms, both with `bedrock.anthropic.claude-haiku-4-5` through the same gateway and the same turn limit, each confined to its own copy of the fixture folder outside the repository: this SDK with its Tier 1 file tools (M10), and the raw Claude Agent SDK configured with `tools=["Read", "Glob", "Grep"]`, `permission_mode="dontAsk"` and `setting_sources=[]`, pointed at the gateway through `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_MODEL` and `ANTHROPIC_DEFAULT_HAIKU_MODEL`, with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` (P2-D13).
- FR-62: For every task, arm and repetition, the harness records whether the checker passed, the terminal status, turns, the token counts M9 defines (the Claude arm's normalised as prompt = input + cache read + cache creation), wall time, and cost computed from the same `ModelPricing` for both arms; the Claude Agent SDK's own cost estimate is recorded separately and labelled as its estimate. It writes a JSON result file and a Markdown report to `evals/adr12/reports/`, which is not gitignored, naming the model, the gateway model id, both SDK versions, each arm's wire format and the date. Gaps are reported as measured, never as a pass or fail of this SDK: the report is an input to the second increment's specification and to Phase 5A. The harness's own tests live in `tests/`, so the gate collects them.
- FR-63: M15 starts with a recorded pre-flight: whether the Claude Agent SDK runs against the configured gateway's Anthropic Messages endpoint (KNOWLEDGE-54523a58) with the existing credential and `claude-haiku-4-5`, including whether the gateway forwards the `anthropic-beta` header the Claude Code CLI sends. If it cannot, M15 stops for an owner decision; no comparison is built from documentation instead.

### Phase 2, increment 2: the orchestrator (M16 to M20)

The first increment built what the orchestrator stands on; this one builds the orchestrator
itself. The owner accepted P2-D15 to P2-D27 on 2026-09-16 (DECISION-8e6927c4,
DECISION-4aa01ef9, DECISION-c49af041), after M15 measured this SDK against the raw Claude
Agent SDK. That comparison is an input here, with one limit stated in it: the Claude arm
spent 4.4 times the prompt tokens and 4.1 times the cost for the same 12 tasks on the same
model, but the *cause* of that gap was not measured (KNOWLEDGE-eba388f8), so no requirement
below is argued from it. P2-D23 is argued from mechanism instead. The increment closes five
backlog items: I-01 (P2-D17), I-05 (P2-D19), I-13 (P2-D20), I-14 (P2-D23) and I-17 with I-24
(P2-D24). It defers two, I-02 and I-03, by P2-D25. The milestones land in order, because each
builds on the migration and the types the last one added.

| Decision | P2-D15 to P2-D27 accepted 2026-09-16 |
|---|---|
| P2-D15 Plan storage | The planner emits a JSON document validated against a shipped schema, stored as an immutable `PlanVersion` with `parent_plan`; a `RunStateStore` holds node status. Taken as settled, because ADR-03 already requires it |
| P2-D16 Acceptance criteria | Deterministic only in this increment: output validates against `expected_output_schema`, a named artifact exists with a recorded checksum, a named tool returns success. A `critic` criterion parses but is refused at runtime until Phase 3 |
| P2-D17 Loops | No loop nodes; convergence goes through replanning bounded by `max_replans`, so ADR-02 stays DAG-only. Reopening it remains Phase 5A's business (I-01); Phase 5A keeps plans DAG-only and builds no loop nodes (P5A-D3) |
| P2-D18 Replanning | Automatic while budget remains and the replan count is under its limit; a completed side-effecting node is never rerun. `PlanNode.side_effecting` defaults to True, so the unsafe case is the default |
| P2-D19 Budget numbers | Reservation cap 40% of the unallocated pool; nodes without a proposal split that pool equally; orchestrator reserve 20% of the run ceiling; unallocated reserve 20%. All four are `BudgetPolicy` defaults (I-05) |
| P2-D20 Prices | A dated price table ships in the package, a caller's `ModelPricing` overrides it, and a USD budget on a model absent from it is a configuration error at the call site. Token ceilings always work (I-13) |
| P2-D21 Limits | Depth 3; `max_concurrent_subagents` 4; `max_tasks_per_run` 50; `queue_policy` FIFO |
| P2-D22 Result contract | A result that fails its schema is re-asked once with the validation error appended, then the node fails `output_contract_violation`; the retry draws on that node's own reservation |
| P2-D23 Tool visibility | Visibility follows execution: an agent is sent only the schemas its profile lets it execute, reversing DECISION-ca1ad3e0 for subagents. The tool set an agent saw enters the `ExecutionManifest` (I-14) |
| P2-D24 Compaction | Triggers at a fraction of the context window, default 0.75; the summary inherits the maximum taint of its inputs and keeps provenance; every compaction is an artifact and a run event (I-17, I-24) |
| P2-D25 Deferred | Sibling prompt-cache stagger (I-02) waits for the native Anthropic adapter, which has cache markers to stagger for; scanning child output for instruction-shaped text (I-03) waits for Phase 4 |
| P2-D26 Run scope | A tool reaches its run through an explicit `RunScope` argument, not a context variable, because an explicit argument is what a test can pin |
| P2-D27 Milestones | M16 plan, M17 budget, M18 subagents, M19 orchestrator, M20 context |

#### M16: the plan as a persisted object

- FR-64: `PlanNode` is a public frozen type with `node_id` (an exact non-empty `str`, unique within its plan), `objective`, `dependencies` (node ids in the same plan), `assigned_role`, `input_refs`, `expected_output_schema` (a JSON Schema document or None), `acceptance_criteria` (FR-74), `budget_reservation` (FR-67) and `side_effecting`, a bool defaulting to True (P2-D18), with optional `timeout`, `retry_policy` and `risk_class`. Every field is validated at construction by field name, as `SchedulerLimits` is (FR-43): a value the store cannot hold is refused there (`unstorable_reason`), so no plan completes in memory and fails on Postgres. A plan whose dependencies name an unknown node, or form a cycle, is refused: ADR-02 is DAG-only, and P2-D17 adds no loop node.
- FR-65: `PlanVersion` is immutable and carries `plan_id`, `version`, `parent_plan` (the `plan_id` and `version` it was replanned from, or None for the first), `run_id`, `nodes`, `created_at` and `plan_hash`, the hash of its canonical JSON. A planner's output is a JSON document validated against a schema shipped with the package; a document that fails validation is refused with the failing path, and no partial plan is stored. Storing a plan never mutates an earlier version: a replan writes a new version whose `parent_plan` points at the old one, so the chain of what was tried is readable after the run. Migration `0007` adds `plan_versions` and `plan_node_states`, both carrying non-null indexed `tenant_id` and `project_id` (NFR-2), idempotent per FR-17.
- FR-66: `RunStateStore` records each node's status for a run: `pending`, `ready`, `running`, `done`, `failed`, `skipped`, and `cancelled`. Transitions are recorded through the same event stream as everything else, so a consumer following `RunHandle.events()` (FR-49) sees `PlanNodeStarted` and `PlanNodeFinished` envelopes carrying `node_id`, `plan_id` and `version`, with `sequence_no` unique and contiguous (NFR-17). Both stores implement it, and a node's status is read back exactly as written. `scripts/14_plan.py` builds a two-node plan, stores it, replans it once and prints both versions with their parent link.

#### M17: the budget governor

- FR-67: `BudgetPolicy` is a public frozen type with `run_ceiling_usd`, `run_ceiling_tokens` (at least one set; both may be), `orchestrator_reserve_fraction` (default 0.20), `unallocated_reserve_fraction` (default 0.20), `reservation_cap_fraction` (default 0.40) and `max_replans` (FR-75), each validated at construction by field name (P2-D19). A run's ceiling is split at plan time: the orchestrator reserve, the unallocated reserve, and a reservation for each node. The planner proposes each node's `budget_reservation`; a proposal above `reservation_cap_fraction` of the currently unallocated pool is capped to it, and nodes that propose none split what is left equally. Additional allocation comes only from the unallocated reserve, by deterministic orchestrator policy, never at a model's request (ADR-06, DECISION-e1bf0327).
- FR-68: Enforcement is soft and checked before each model call. An agent at or over its reservation makes no further call, so it can exceed that reservation by at most one call, and a run's committed plus spent budget can exceed its ceiling by at most one call per concurrently running agent, the orchestrator included; `max_concurrent_subagents` (FR-72) bounds that overshoot to 4 by default. Overshoot is charged to the run. A child that reaches its reservation, and a run that reaches its ceiling, end `failed` with reason `budget_exceeded`; once a run's spend reaches its ceiling no new model call and no new child run starts. Unspent reservation returns to the run pool when a node ends, in whichever units have a ceiling. A nested child reserves from its parent's reservation, never from the run pool; retries of a node draw on that node's reservation; replanning stays inside the run ceiling. Migration `0008` records the run's effective `BudgetPolicy`, its reservations and its final spend in the `execution_manifests` row, NULL for rows written before it, idempotent per FR-17. Budgets for plain single-agent runs stay out of scope (backlog I-04).
- FR-69: A dated price table ships inside the package and is the default source of `ModelPricing` (P2-D20). It names its own date, which is reported wherever a price is used and recorded in the `ExecutionManifest`, so a stale price is never read as current fact. A caller-supplied `ModelPricing` overrides it for that model. A USD ceiling on a model the effective pricing does not cover is a configuration error raised at the call site, naming the model, not a silently unpriced run; a token ceiling always applies, priced or not, and an unknown cost stays None and is never reported as 0 (NFR-11). `scripts/15_budget.py` runs a plan whose second node exceeds its reservation and prints the reservations, the reclaim and the `budget_exceeded` ending.

#### M18: subagents

- FR-70: The orchestrator spawns a subagent as its own run, linked by the existing `runs.parent_run_id` (migration `0002`) and `RunStarted.parent_run_id` (FR-57), inheriting the parent's `tenant_id`, `project_id` and `PrincipalContext`. Topology is hub-and-spoke: a child is briefed only by its parent and returns only to its parent, and children never address one another. The briefing is curated, not inherited wholesale: a child receives its node's objective, its `input_refs` resolved through the run's artifact store, and nothing else of the parent's history. Every result a child returns carries the provenance and taint of its inputs, at the maximum taint of them (Phase 0's propagation rule), so a tainted child result cannot launder itself by crossing a run boundary.
- FR-71: A node with an `expected_output_schema` populates `ModelRequest.output_schema` for its child, the first use of that field. A result that does not validate is re-asked once, with the validation error appended to the child's history, and if the second result also fails the node ends `failed` with reason `output_contract_violation` (P2-D22). Both attempts draw on that node's reservation, so a model that cannot produce the schema cannot escape the budget by failing repeatedly. The invalid text is kept in the child's history and in its stored messages, so the failure is inspectable rather than merely reported.
- FR-72: `SchedulerLimits` gains `max_concurrent_subagents` (default 4), `max_tasks_per_run` (default 50) and `queue_policy` (`fifo`, the only value this increment accepts), added now rather than reserved in M11 (FR-43), and validated the same way. Recursion is bounded at depth 3 (P2-D21): the orchestrator is depth 0, and a spawn at depth 3 is refused with `MaxDepthExceeded`, a new error in the taxonomy, which fails that node without cancelling its siblings. A run that would exceed `max_tasks_per_run` refuses the spawn the same way. `scripts/16_subagents.py` fans out three children under a limit of 2 and prints their parent link, the peak concurrency and one refused spawn at depth 3.

#### M18a: validation, the loop-thread guard, and briefed-input provenance

Four caveats from M18's round 4 review, specified before M19 so the guard exists before the
orchestrator adds store call sites of its own (owner decision 2026-10-07).

- FR-79: `RunConfig` refuses an invalid `depth` or `output_schema` at construction, by field name, as `max_turns` does (FR-43): `depth` must be an `int` of 1 or more and at most 2**31-1, and a `bool` is refused; `output_schema`, when not None, must be a mapping. Round 4 caveat C1: today both are accepted, and a non-mapping schema surfaces only later as "the schema could not be applied", a re-ask and a failed run.
- FR-80: `Briefing` validates `expected_output_schema` at construction -- None or a mapping -- and refuses anything else by field name. A refused briefing never reaches `SubagentPool.spawn`, so it cannot consume a task count in `_admit`, write a row, or change what `spawned()` reports. Round 4 caveat C2: `"abc"` raises a bare `ValueError` from `spawn` after admission.
- FR-81: The property DECISION-6b62d1f5 states -- every store call made during a run goes to a worker thread -- is asserted of every store call, not of a list of paths. An autouse fixture wraps `postgres._pool` for every test in the suite and fails any connection checkout made from a thread that has a running event loop, naming the store method and the test. `test_no_store_call_runs_on_the_event_loop_thread_on_any_run_path` remains as a second check, and its docstring records that the fixture is the guarantee. Round 4 caveat C4: forcing the artifact read in `_brief` onto the loop passes that test, because its sixth path spawns with no artifact store, and the cancelled-child path is in no guard at all.
- FR-82: Every Postgres store reaches the database through one checkout helper, which refuses when `asyncio.get_running_loop()` succeeds in the calling thread, so a new call site cannot violate FR-20 even where no test covers it. The refusal is on by default under tests, where a violation must fail loudly, and off by default in production, where it logs once and proceeds, so a latent violation costs latency rather than a run.
- FR-83: `ContextAssembler`'s provenance manifest gains an entry for every briefed input a subagent receives: the input's uri or hash, origin, instruction authority, trust zone and taint flags, carried as request metadata beside the tool-result entries it already lists (ADR-26), never as text the model reads. A child briefed with no inputs adds no entry. Round 4 caveat C3, owner decision 2026-10-07.
- FR-84: The briefing marks a briefed input as data: each input block is delimited and labelled data rather than instructions, naming its uri or hash. The marker is signalling only -- ADR-17 stands, and the enforceable half is FR-83's manifest entry and the policy that reads it -- and `scripts/16_subagents.py`'s check that a child ignored an injected instruction asserts the result's provenance instead of a substring of the child's text, which passes whenever the model paraphrases.

#### M19: the orchestrator

- FR-73: `Orchestrator` executes a `PlanVersion` over its DAG: a node becomes `ready` when every dependency is `done`, ready nodes run concurrently within `max_concurrent_subagents`, and queueing is FIFO. Cancellation reaches children: cancelling the run cancels every running child and awaits it, and no child is left running once the parent has returned or raised (NFR-17, FR-51). A node that fails does not cancel its siblings; nodes that depend on it become `skipped` unless replanning (FR-75) supersedes them. The orchestrator itself is an agent run with its own reservation, so its planning calls are counted, not free.
- FR-74: A node is `done` only when its execution terminated successfully, its output validated against `expected_output_schema` when one is set, and every acceptance criterion is satisfied (P2-D16). This increment evaluates three deterministic kinds: `output_schema`, already covered by FR-71; `artifact_exists`, naming an artifact whose `content_hash` must match what the node recorded (M13); and `tool_succeeds`, naming a registered tool and arguments that must return a non-error outcome, executed through the normal executor with the node's permissions. A `critic` criterion parses and stores, so a plan written now stays valid when Phase 3 builds the critic, but a run that reaches one ends that node `failed` with reason `criterion_not_available`, naming it. A criterion that is not satisfied fails the node with `acceptance_criterion_failed`, naming which.
- FR-75: Replanning is automatic while the run's budget remains, the replan count is below `max_replans`, and the failure is replannable (P2-D18). It produces a new `PlanVersion` whose `parent_plan` is the version that failed, inside the same run and the same ceiling. A node already `done` and `side_effecting=True` is carried into the new version as `done` and is never rerun; a `done` node with `side_effecting=False` may be rerun. When the budget is spent, or `max_replans` is reached, the run ends `failed` carrying the last plan version, not a silent success. `scripts/17_orchestrator.py` runs a four-node plan in which one node fails its acceptance criterion, prints the replan and shows that the completed side-effecting node was not rerun.
- FR-76: A tool reaches its run through an explicit `RunScope` argument (P2-D26), carrying `run_id`, `tenant_id`, `project_id`, the node id when one applies, and the artifact store bound to that run. A tool that declares no `RunScope` parameter is called exactly as before, so every existing tool and every built-in keeps working unchanged and no `schema_hash` moves. A tool that declares one receives it, and the artifact it writes through that scope is attributed to the run and node that wrote it.

#### M20: context policy and compaction

- FR-77: `ContextPolicy` decides what an agent sees, and tool visibility follows execution (P2-D23): an agent is sent only the schemas of the tools its `tool_profile` permits it to execute, reversing DECISION-ca1ad3e0 for orchestrated runs. A call to a tool the agent cannot see is refused exactly as an unknown tool is today. Because two runs with the same manifest must have seen the same tools, the `ExecutionManifest` records the qualified names and `schema_hash` values actually sent, and migration `0009` adds that column, NULL for rows written before it, idempotent per FR-17. The policy is also the single place that decides what of a parent's history a child sees (FR-70), so briefing rules are readable in one type rather than spread through the orchestrator.
- FR-78: `ContextCompactor` compacts an agent's history when the assembled prompt passes a configurable fraction of the model's context window, default 0.75 (P2-D24), a separate type from `ContextAssembler` (Phase 0) and `ContextPolicy`. The summary it produces inherits the maximum taint of everything it summarises and keeps the provenance of every source it names, so compaction never launders a tainted input into an untainted summary. Every compaction is recorded as an artifact holding what was replaced and as a `ContextCompacted` run event naming that artifact, the token counts before and after, and the model call that produced the summary, which is charged to the agent's own reservation. A run that has been compacted therefore remains auditable end to end. `scripts/18_context.py` runs a long agent past the threshold and prints the visible tool set, the compaction event and the artifact it wrote.

#### M20a: an honest compaction record

Two caveats from M20's round 1 review, specified before Phase 3 (owner decision 2026-10-09,
DECISION-f56a9415).

- FR-85: `ContextCompacted` records its token counts on one basis. `tokens_before` and `tokens_after` are both the estimate of the whole request built from the history's view, before and after the compaction, so the pair compares like with like; the number that decided the compaction is recorded beside them as `threshold_measure`, with `threshold_basis` naming how it was measured -- the provider's `prompt_tokens` for the last request plus an estimate of what was added since, or the whole-request estimate when no report applies (DECISION-468e2bfa). Round 1 caveat C1: today `tokens_before` is the deciding measure and `tokens_after` a whole-view estimate, and 108 of 330 fuzzed compactions recorded the pair reading backwards although the prompt shrank on every one.
- FR-86: A compaction's summary message and its `ContextCompacted` event are written together or not at all. On Postgres they are written in one transaction, as M19 writes a plan node's transition and its event (F4), so no stored summary lacks the event that explains it and no event names a summary that was not stored; the in-memory stores keep the same rule. The artifact holding what was replaced is written first, so an artifact with no compaction is the only thing a failed write can leave, and nothing reads it as one. Round 1 caveat C3: today the summary is appended and the event emitted afterwards, so a failed emit leaves a summary in `messages` with no event, and FR-78's "every compaction is recorded" holds only for runs that survive.

### Phase 3, increment 1: the evidence substrate (M21 to M24, with M21a)

Phase 3 builds what the design calls this SDK's differentiator: evidence kept as structured,
provenance-tagged claims bound to the exact version of each source they rest on, with a
correction history, rather than raw text a synthesiser has to re-interpret. It is specified in
two increments (P3-D1), as Phase 2 was: this one builds the substrate -- immutable source
versions, the tenant-scoped resource cache, the ledger of claims and the lock that keeps
overlapping agents from duplicating work -- and the second, specified below, builds the confidence gate and the conditional critic once there are claims to
verify. The owner accepted P3-D1 to P3-D12 on 2026-10-10, before any requirement here was
written (DECISION-39f28e48, DECISION-423f3e23), from an inventory that found no Phase 3 exit
signal, ledger mechanics, cache default or critic contract written anywhere.

| Decision | P3-D1 to P3-D12 accepted 2026-10-10 |
|---|---|
| P3-D1 Increments | Two: the evidence substrate in full requirements now; the confidence gate, critic and ADR-15 calibration outlined and specified once the ledger exists |
| P3-D2 Ledger scope | A ledger belongs to one top-level run and is shared by its children. Source versions are durable and found again through the scoped cache; claims are not reused across runs until governed learning (I-23) decides how |
| P3-D3 Exit signal | Contention on a synthetic task: overlapping subagents fetch overlapping sources and record overlapping claims in one run; each source version is fetched once per cache scope, each claim stored once with every contributor and its sources, supersede history readable, no cache hit crossing a tenant, taint carried from source to claim. Increment 2 adds: the critic is called only when the gate's signals require it, at most once, and never clears taint on its own |
| P3-D4 Carried items | M21 opens the phase with M20a's F1 and F2 and decides M20's C4 to C6 |
| P3-D5 Sources | Captured automatically: every fetch records an immutable `EvidenceSourceVersion`, its content an M13 artifact, and its result's provenance names the version. Any tool may declare itself a source the same way |
| P3-D6 Cache | Serves: cache-aside at the tool layer (ADR-16), a fresh version in a scope the caller may read is served with no network, freshness a policy TTL defaulting to one hour, a stale version refetched as the new version's prior |
| P3-D7 Scope | The built-in fetch caches at `PROJECT` by default; `TENANT` and `PUBLIC_GLOBAL` only by explicit configuration; `SESSION` and `NO_CACHE` available (ADR-31) |
| P3-D8 Claims | Through tools: `record_claim` and `supersede_claim`, for any agent whose profile includes them, each visible in the event stream |
| P3-D9 Dedup | On a hash of the statement after Unicode NFC, case-folding and whitespace collapse; a duplicate's contributors and sources attach to the one claim; paraphrases stay distinct |
| P3-D10 Claim-lock | Singleflight per resource key and per claim key; when the holder fails one waiter retries with exponential backoff (base 0.2 s, factor 2, jitter, at most 3 attempts), then the call fails naming the key; an advisory lock across processes, an asyncio lock within one (ADR-08) |
| P3-D11 Claim taint | `ContentProvenance.from_model` over every cited source version and the contributor's own inputs; nothing in increment 1 lowers it (ADR-26) |
| P3-D12 Milestones | M21 carried items; M22 source versions and the cache (migration `0010`, example 19); M23 the ledger (`0011`, example 20); M24 claim-lock under contention and the exit-signal run (example 21) |

#### M21: the carried items

- FR-87: The combined write M20a added never refuses or crashes on a sink that names no scope: a sink with no `scope`, or whose `scope` is None -- a `PublishingSink` over a scope-less custom sink -- gets the two writes it got before M20a, with the in-memory take-back kept. A sink that does name a scope is refused, before anything is written, unless it names the run being written to by tenant and project as well as run id. The Postgres store already compares all three. The in-memory session store is bound per run as the Postgres one is, keying a run's history by tenant, project and run id, so two tenants' runs never share a history and a sink for another tenant or project is refused; a caller's own session store, which the Runner cannot bind, keeps its behaviour. M20a round 1 findings F1 and F2 (KNOWLEDGE-afac039f): F1 is reachable only on the in-memory store, where `PublishingSink.scope` returns None over a scope-less sink.
- FR-88: M20's caveats C4 (`tools_sent` written at run start, before anything was sent), C5 (visibility follows `tool_profile`, not a custom permission policy) and C6 (under the Orchestrator's default policy, a child on a model outside the ModelRegistry is refused at spawn and surfaces as `node_error` rather than at configuration) are each repaired or recorded as a declared limitation at M21's pre-flight, with the owner's decision and its reason (KNOWLEDGE-cc4d686c). A repair has a test that fails without it; a declared limitation is stated in the README's limits and asserted by a test of the behaviour as declared, so neither enters the ledger milestones unexamined.

#### M21a: the carried caveats

- FR-97: M21's four carried caveats (KNOWLEDGE-8e29cfe3) are settled before M22, as the owner decided (DECISION-23ae5809). The in-memory combined write derives a run's key once, and its write and its take-back act on that one key, so a combined write racing the run's first bound write never leaves the run id filed under two keys. The first tenant and project to bind a run id on the in-memory store adopt the history written to that id unbound before it, as the store merged them before M21; a second tenant binding the same id still gets a history of its own, and an unbound read of an id two tenants hold is still refused. Two are declared, each stated in the README's limits and asserted by a test of the behaviour as declared: inside a bound combined write a sink that writes a different run is refused, which the Runner never reaches because every sink it builds -- for a top-level run, a subagent or an orchestrator's child -- names its own run; and on Postgres a scope-less custom sink whose emit fails leaves the summary stored without its event (M20a's declared limit), as does any sink that cannot write inside the store's transaction. An unbound combined write whose sink names the run is filed under the sink's tenant and project, so the summary goes where its event goes (M21a review caveat C2, KNOWLEDGE-bbd190e1, repaired at M22's pre-flight).

#### M22: source versions and the scoped resource cache

- FR-89: `EvidenceSourceVersion` is a public frozen type and an immutable record: `source_version_id`; its uri `urn:agentsdk:source:<id>`; `canonical_uri` (the requested http(s) URL with the scheme lowercased, the host normalised as the fetch tool's allowlist normalises it -- lowercased, any trailing dot removed, IDNA-encoded (M22 review caveat 3, settled at M23's pre-flight) -- a default port and the fragment removed, the path and query kept as sent); `final_uri` (after redirects); `retrieval_time`; `content_hash` (SHA-256 of the content); `artifact_id` (the content, an M13 artifact stored with no expiry and verified against that hash on every read); `media_type`; `cache_scope`; `auth_scope_hash` (None for a request that carried no credential, which every built-in fetch is); `prior_version` (the version it replaced, or None); `provenance` (the labels the fetch declared); `tenant_id`; `project_id`; and `source_run` (the run that fetched it, or, for a copy (FR-90), the run that copied it). Every field is validated at construction by field name. A version may be `PUBLIC_GLOBAL` only when `auth_scope_hash` is None, so authenticated content is never globally shared (ADR-31). Migration `0010` adds the table, with non-null indexed `tenant_id` and `project_id` (NFR-2), idempotent per FR-17; the stores expose no method that updates or deletes a version. The design's `freshness_metadata` is replaced by the policy's freshness (FR-90), and its `tenant_scope` and `content_negotiation_variant` key fields are not used by the built-in fetch, which sends neither.
- FR-90: A `ResourceCache` finds versions by `ResourceCacheKey` -- `canonical_uri`, `auth_scope_hash` and `request_variant` (None for the built-in fetch) -- by the requested URI, never the final one, and serves only within the reader's reach: `PUBLIC_GLOBAL` to any tenant, `TENANT` to the same tenant, `PROJECT` to the same tenant and project, `SESSION` to the same top-level run -- the run scope's `ledger_run_id`, which M22 adds ahead of FR-92: a top-level run's own id, and set by the pool on every subagent and orchestrator child to its top-level run's id -- and `NO_CACHE` to nobody; a `NO_CACHE` fetch is still recorded as a version. A version is fresh for the policy's `freshness_seconds` after its `retrieval_time`, default 3600 (P3-D6); a stale version is never served, and the fetch that replaces it records the stale one as its `prior_version`. A version whose artifact can no longer be read against its hash is a miss, refetched, never served. A fetch whose version cannot be recorded removes the artifact it stored for it (M22 review caveat 4). Only a successful response is cached: a fetch whose final status is not 2xx records no version, is never served, and returns as it does today. A hit on a version stored outside the reader's own tenant and project -- `PUBLIC_GLOBAL` from another tenant, `TENANT` from another project -- is copied, not shared: the reader's tenant and project get their own artifact and their own version record naming the original's `content_hash` and `retrieval_time` and nothing else of it (not its tenant, project, run or artifact), so every version a claim can cite is in the claim's own tenant and project. The copy is the one place a store reads another tenant's row, and only a `PUBLIC_GLOBAL` or same-tenant `TENANT` row. Until M24, concurrent misses on one key may each fetch, and each is recorded. A Runner without persistence keeps its versions in an in-memory evidence store of its own, as it does its artifacts (M19); nothing survives the Runner.
- FR-91: The built-in fetch records and serves versions (P3-D5). A fetch served from the cache sends no request and returns the cached content as a fresh fetch returns it -- the status line and any truncation note included -- and every fetch, served or not, names its version's uri as the result's `source_uri_or_hash`. This supersedes FR-38's sentence that the result records the final URL there: the final URL is the version's `final_uri`, and the tests that assert the old value (tests/test_builtin_tools.py at lines 391, 1782, 2117 and 2265 as of M20a) are edited to it, the edits listed for review. A fetch called with no run scope -- outside a Runner -- records nothing and keeps FR-38's final URL. Its provenance is unchanged (external, untrusted, data-only, tainted). The cache scope is `PROJECT` unless `fetch_tool` is given `cache_scope`, or `host_scopes`, a mapping of allowlisted host names to scopes (P3-D7); `freshness_seconds` is set there too. These enter the tool's `configuration`, and so its `schema_hash`, only when they differ from `PROJECT`, no host scopes and 3600, as M10 and M11 fields do, so a `fetch_tool` built as before has the same `schema_hash` and the caching it now does by default is not a configuration change the manifest records. A fetch reaches the run's evidence store through the run scope (FR-76). A fetch refused before its request (the allowlist, a private address, a non-text body) records no version. Each fetch emits `SourceFetched` (a new version) or `SourceServed` (a hit, or a copy), with the version's uri, its `canonical_uri`, its scope and, for a hit, how old it was. Any tool may declare itself a source by recording through the same scope, under the same rules. `scripts/19_sources.py` fetches one page twice in one run and once in a second run, prints the versions, the cache hit and the refetch after expiry, and shows a second tenant receiving no hit at `PROJECT` scope.

#### M23: the evidence ledger

- FR-92: `EvidenceClaim` is a public frozen type: `claim_id`; its uri `urn:agentsdk:claim:<id>`; `ledger_run_id` (the top-level run whose ledger holds it, P3-D2); `statement`; `claim_key` (P3-D9: the statement is put in Unicode NFC, then case-folded, then put in NFC again -- case-folding alone is not canonically closed (M23 review caveat 4) -- then every run of whitespace collapsed to one space and the ends trimmed, and the key is the SHA-256 of that text's UTF-8); and `supersedes` (the claim it replaces, or None). Each contribution is its own append-only record -- the contributing `run_id`, `node_id` and agent, the supporting and contradicting source versions it cited (each a version in the claim's tenant and project), its `confidence` (a number from 0 to 1, or None), its provenance and when. A claim's sources and provenance are derived from its contributions when it is read, never stored on the claim row: its supporting and contradicting versions are the union of its contributions', and its provenance is `ContentProvenance.from_model` over every contribution's. So the claim row and every contribution are written once and never updated or deleted, and a supersession is its own record. The run scope (FR-76) carries `ledger_run_id`, which the pool sets on every child to its top-level run's id (added in M22, FR-90); an orchestrator that is itself a child passes that top-level id on to its own children, the scope an orchestrator builds for a node's acceptance criterion carries the run's ledger and resource cache as the node's own scope does, and a scope refuses a `ledger_run_id` that is not a canonical UUID as `RunConfig` does (M22 review caveats 1, 2 and 5, KNOWLEDGE-2763f57b). Migration `0011` adds the tables, tenancy as FR-89, idempotent per FR-17.
- FR-93: `record_claim(statement, supporting, contradicting, confidence)` is a built-in tool that records into the ledger of the run scope's `ledger_run_id` (P3-D8). A statement whose key matches an active claim in the ledger adds a contribution to it and returns it, so overlapping agents store one claim; a statement matching only a superseded claim records a new active claim. A source is cited by its version's uri, or by a URL the run has fetched, which cites the version that run was most recently given for it, its own tool results ranking above the inputs it was briefed with (M23 review caveat 3) -- a model sees a page, not its version's uri. A cited version that does not exist in the claim's tenant and project, or a URL the run has not fetched, is refused as a tool error naming it, and nothing is recorded. The ledger store enforces this itself, and raises a contribution's labels to cover every version it cites, so a caller using the store directly cannot record a cross-tenant citation or a contribution cleaner than its sources (M23 review caveat 1, KNOWLEDGE-5d3124ff). A contribution's provenance is `ContentProvenance.from_model` over every version it cites and everything its run had taken in when it was called: the provenance of every tool result already in the run's history and of every input the run was briefed with (FR-83), which the run scope makes readable to the tool (a compaction summary counting through its own provenance, FR-78). Results of other calls in the same parallel batch (FR-44) are not yet in the history and do not count, declared. The store checks for an active claim and writes under a lock on the ledger and the statement's key -- a transaction-level advisory lock on PostgreSQL, a lock in memory -- so concurrent records of one new statement store one claim with every contribution; M24's claim-lock adds singleflight for the work, and correctness does not wait for it. A claim drawn from untrusted pages is therefore untrusted, and since a claim's provenance is the union over its contributions, a clean contribution never lowers it (P3-D11). The tool's result carries the claim's provenance through `ToolOutput.taken_in` (M19). Each call emits `ClaimRecorded` with the claim's uri, whether it was new, the contribution, and the claim's labels after it.
- FR-94: `supersede_claim(claim, statement, supporting, contradicting, why)` -- P3-D8's "new" is a statement with its sources -- records a new claim that supersedes an active one in the same ledger, with the reason, as its first contribution; the superseded claim stops being active. Superseding a claim that is already superseded is refused, enforced by the store so that two concurrent supersessions of one claim cannot both succeed; history is a chain and never forks. A supersession whose statement matches another active claim is refused, naming it. `EvidenceLedger` reads a ledger: its active claims, any claim with its contributions and derived sources and provenance, and a claim's full supersede history, oldest first. Each call emits `ClaimSuperseded` naming both claims and the reason. `scripts/20_ledger.py` has two subagents record overlapping claims from the same pages, supersedes one, and prints the ledger: one claim per statement with each contributor, its sources, and the supersede chain.

#### M24: claim-lock under contention, and the exit signal

- FR-95: Claim-lock (ADR-08, P3-D10). A lock key is the resource key plus the reach being written -- the tenant and project, and for `SESSION` the run -- for a fetch, and the claim key plus its `ledger_run_id` for a claim, so no wait, and no result passed to a waiter, ever crosses a tenant (NFR-25). At most one holder per key at a time, across the processes sharing a database and the tasks of one process: within a process an asyncio lock per key admits one task to the database, which holds a session-level Postgres advisory lock in a lock space of its own for the holder's operation and polls `pg_try_advisory_lock` to wait, so no waiter blocks a worker thread, holds a connection, or ignores cancellation; a holder's connection drop releases its lock. A fetch that finds its key held waits and then takes the holder's version from the cache; a `record_claim` that finds its key held waits and then contributes to the claim the holder stored. When the holder fails, exactly one waiter becomes the holder and retries, waiting before each attempt a random delay between 0 and 0.2 x 2^k seconds for its k-th attempt (full jitter), for at most 3 attempts; if they all fail, it and every other waiter on that key fail naming the key, and no other waiter retries. Waiting counts against the calling tool's own timeout, and a wait cut off by it is reported as that timeout. Cancelling a waiter does not cancel the holder. A hung holder keeps its key until its own tool timeout; leases with expiry are Phase 6's. A call that waited records the wait, its duration and whether it took another's result, in its `SourceServed` or `ClaimRecorded` event.
- FR-96: The exit signal (P3-D3) is a test and an example. `scripts/21_contention.py` runs an orchestrated plan whose overlapping subagents fetch overlapping pages and record overlapping claims concurrently, under one tenant, and then a second tenant's run in the same script, and checks against the store: each page fetched once per cache scope however many agents asked, each statement stored as one claim with every contributor and every cited source, the supersede history readable, no source served to the second tenant, and every claim at least as tainted as the sources it cites. The same run is a gate test on both stores.

#### M24a: the claim-lock's carried caveats

- FR-98: M24's review caveats C1 to C4 (KNOWLEDGE-4301be95) are settled before increment 2 is specified. The claim-lock's database lock is always unlocked and its pooled connection always returned, however many times the call is cancelled while it acquires, holds or releases them (C1). After a holder fails, the key has three attempts in all until no call is left on it: an attempt cut off by cancellation counts as one, and a waiter whose own operation fails draws on the same three rather than starting three more, so at most three attempts is absolute (C3, C4). A lock key encodes each of its parts so that no two reaches -- tenants, projects, ledgers, scopes or resources -- can produce the same key, whatever characters their names hold (C2).

### Phase 3, increment 2: the confidence gate and the conditional critic (M25 to M28)

The first increment built the substrate; this one verifies what is recorded on it. The
design fixes four things and leaves the rest open: rule-based signals come first, a critic is
called only when they require it and at most once, the critic never clears taint on its own
(P3-D3), and ADR-15, as corrected in v0.3, calibrates from externally validated outcomes, with
the critic's outcome one lower-confidence signal and a manually configured threshold kept until
enough external data exists. The owner accepted P3-D13 to P3-D22 on 2026-10-11, before any
requirement here was written (DECISION-f9888168, DECISION-581a647b). The milestones land in
order, because each builds on the type and the migration the last one added.

| Decision | P3-D13 to P3-D22 accepted 2026-10-11 |
|---|---|
| P3-D13 What is judged | An orchestrated node, after its deterministic criteria pass: its answer and the claims it recorded. The critic is called at most once per node; every verdict is an `EvidenceVerification` on the node and its claims. Claims recorded outside a plan get signals but no critic |
| P3-D14 Outcomes | `approved`: the node is done. `corrected`: the node is done with the critic's answer, carrying the taint of both, and a claim it corrects is superseded through the ledger, so history keeps both. `escalate`: the node fails `critic_escalated`, which replanning handles |
| P3-D15 Trust | No verification raises a claim's trust or clears its taint in this increment, neither the critic's nor an external one. Raising trust waits for Phase 4's ApprovalManager, as an explicit audited decision (ADR-26) |
| P3-D16 Paraphrases | Never merged. The critic may name claims it judges paraphrases, advisory only; dedup stays the exact normalised hash (P3-D9) |
| P3-D17 Trigger | The gate runs on a node carrying a `critic` criterion, or on every node when the run's `GatePolicy` says so. The signals decide: clean signals satisfy the criterion with no model call |
| P3-D18 Signals | Named rules over the node's claims -- no supporting source, a contradicting source, fewer than `min_sources` supporting versions (default 1), a lowest contributor confidence below the threshold (default 0.7, None counting as below), no claim recorded where a criterion requires claims -- each switchable; the critic is called if any fires |
| P3-D19 Calibration | External outcomes are recorded through an API as external verifications. Calibration is a computed report with a suggested threshold; it never changes configuration (I-23) |
| P3-D20 Critic | A configured subagent: `GatePolicy` names a critic `AgentSpec`, run as a child through the `SubagentPool`, briefed with the node's answer, its claims and the cited sources' content as data, answering a fixed verdict schema. With no critic configured a `critic` criterion is refused as it is today |
| P3-D21 Milestones | M25 carried items; M26 verifications, `GatePolicy`, signals and external outcomes (migration `0012`); M27 the critic and the `critic` criterion (example 22); M28 calibration and the exit signal under contention (example 23) |
| P3-D22 Examples | Offline on both stores as gate tests, and live against the gateway with an output-token limit, as examples 19 to 21 |

#### M25: the carried items

- FR-99: The caveats carried from M24 and M24a (KNOWLEDGE-4301be95, KNOWLEDGE-06a8cf2f) are settled first, as the owner decided (DECISION-581a647b). Repaired, each with a test that fails without the repair:
  - B1: a retrying waiter draws on the key's budget when its attempt starts its operation, after its backoff, so a waiter cancelled while it waits to retry spends no attempt and leaves the retry to the next waiter. This amends FR-98's "an attempt cut off by cancellation counts as one" to an attempt whose operation has started; a holder's or a retrier's operation cut off by cancellation still counts, as FR-98 states.
  - W2: while the claim-lock waits for a worker thread, an exception delivered to the waiting task is told apart from the thread's own outcome, as FR-109 states (M25 said the thread's future is done only in the second case, which is false: it can complete in the same loop iteration as a delivery). Cancellation is absorbed until the thread's work is finished and undone, as FR-98 requires; any other exception is raised once that is done, never swallowed.
  - K1: every `KeyFailed` has as its `__cause__` the failure that spent the key's last attempt -- an operation's exception, or the `CancelledError` of a cancelled attempt -- whether it is raised by the retrier, by the call whose own failure spent the budget, or by a call that finds the key already failed.
  - P1: the transaction-level lock names `PostgresLedgerStore` takes (M23) are built by `lock_key` (FR-98), so no two ledgers' names collide by delimiter. `tests/test_claim_lock.py`'s caveat-2 test, which asserts the old name, is edited, listed for review. Writers on one database must all run a version on the same side of M25, since the two versions take different locks for one key; stated in the README.
  - P2: the manifest's `agent_spec_hash` encodes the spec's id, instructions and tool profile so that no two different specs hash alike by delimiter, and is written as `v2:` followed by the hex digest, so a hash written before M25 (bare hex) never equals one written after. This supersedes FR-31's statement that `agent_spec_hash` is unchanged across milestones, and the comments in `manifest.py` that say so; within one encoding it stays comparable.
  - C5: a fetch that waited on the claim-lock and received a response that is not 2xx emits a new `SourceUncached` event on the fetching run's stream, with the `canonical_uri`, the final status and FR-95's wait fields (`took_result` false), so a waited fetch that returns a response always records its wait. A fetch with no wait emits nothing new, and a waited fetch that raises -- refused, timed out or failed -- records no wait, declared.
  - Example 21's correction cites a source version, so its check that every claim is at least as tainted as its sources is not vacuous for the corrected claim, and the check is shown to fail against a clean provenance.

  Declared, each stated in the README's limits and asserted by a test of the behaviour as declared:
  - W1: a cancelled claim-lock call waits for its worker thread however long it runs, the property every store call made through `to_thread` has; a thread that never returns keeps the call. The pool's 30 s checkout timeout bounds a checkout, not a query on a dead connection.
  - C6: a holder keeps its pooled connection while its own operation draws on the same pool, so 32 concurrent holders can exhaust it. A separate pool, or the connection handed to the operation, waits for Phase 6's leases.
  - B2: a success between failures does not restore the key's budget while calls remain on it, as FR-98 states; it is fresh only once no call is left on the key. Asserted by M24a's `test_c4`.

  C7 is bookkeeping, not a repair: every increment 2 task lists every requirement it is gated on, NFR-25 and NFR-26 included wherever evidence is read or written.

#### M25a: the W2 window

- FR-109: M25's review finding (KNOWLEDGE-be223191) is settled before M26, as the owner decided. While the claim-lock waits for a worker thread, an exception raised at the wait is the thread's own outcome only when the thread's future is done with that same outcome -- cancelled, for a `CancelledError`, or failed with that very exception; any other is delivered to the waiting task, a cancellation or an asyncio timeout included, and is kept until the thread's work is finished and undone and then raised, even when the future completed in the same loop iteration as the delivery. A call returns the thread's result only when nothing was delivered while it waited. So no cancellation, `asyncio.timeout` or tool timeout (the executor's `wait_for`) that reaches the claim-lock while it acquires or releases its lock is ever swallowed, and its deadline never passes unsignalled. The same rule holds for the undo's own wait.

#### M26: verifications, the gate's signals and external outcomes

- FR-100: `EvidenceVerification` is a public frozen type and an append-only record: `verification_id`; its uri `urn:agentsdk:verification:<id>`; `ledger_run_id`; `subject`, either a claim's uri or a node, named by the orchestrator's run id, `plan_id`, `version` and `node_id`; `kind`, one of `gate`, `critic` and `external`; `outcome`; `detail`, a JSON object; `provenance`; `tenant_id`; `project_id`; and `created_at`. Every field is validated at construction by field name. Each kind states its subjects, outcome, detail and provenance:
  - `gate`: one row, on the node; outcome `clear` or `critic_required`; detail lists each of the node's claims with the signals that fired on it and the values each compared; provenance `ContentProvenance.from_model` over the node's answer and every claim it judged.
  - `critic`: one row on the node and one on each of its claims, written in one transaction; outcome `approved`, `corrected` or `escalate`; detail holds the reason, the critic's run id, the corrections applied and any refused, and the paraphrase groups; provenance the critic's result's.
  - `external`: one row, on a claim or a node; outcome `correct` or `incorrect`; detail holds its `source` (`test`, `fixture`, `downstream` or `human`) and the application's text naming who or what validated it and how; provenance the application's own, an internal, trusted record (`urn:agentsdk:validation:<source>`).

  Verifications belong to the ledger store: the `LedgerStore` protocol gains `append_verifications(rows)`, all rows in one transaction, and two reads, `verifications(tenant_id, project_id, ledger_run_id, subject=None, kinds=None)` and `verifications_since(tenant_id, project_id, since=None, kinds=None)`, on both stores, every call from a worker thread (FR-81). The store refuses a row whose subject is not in its own tenant, project and ledger: a claim must be in the ledger, and a node must be a plan node of the ledger's runs, checked on Postgres against `plan_node_states` and in memory against the Runner's run-state store, which the in-memory ledger store is given as it is given the evidence store (NFR-25). Migration `0012` adds the table, tenancy as FR-89, idempotent per FR-17; no method updates or deletes a verification (NFR-26). A verification never changes the provenance of the claim or node it names (P3-D15, NFR-28): it is read beside the claim, never folded into it.
- FR-101: `GatePolicy` is a public frozen type, validated at construction by field name: `gate_all_nodes` (default False), `signals` (the names of the signals that may fire, default all five of FR-102), `min_sources` (an int of 1 or more, default 1), `confidence_threshold` (a number from 0 to 1, default 0.7), `max_briefing_chars` (an int of 1 or more, default 200000) and `critic` (an `AgentSpec` whose `tool_profile` is empty, or None). A critic with any tool is refused, so it judges only what it is briefed with and cannot record, supersede, fetch or plan outside the verdict path. `gate_all_nodes` without a `critic` is refused, since a node it gates could then be neither cleared nor criticised. The `Orchestrator` takes it as `gate=`; when a plan is submitted under a policy with a critic and any node can be gated, the critic is checked as roles are (FR-88) -- its model resolvable and its spec runnable -- and an unrunnable critic ends the plan unreplannable before any node runs. `RunConfig` gains `gate_policy`, which the Orchestrator's `config` sets, and the run's effective policy -- each field, with the critic named by its id and the hash of its spec -- is recorded in the `ExecutionManifest`, in a column migration `0012` adds, NULL for rows written before it and for ungated runs.
- FR-102: After a node's child completes, every deterministic criterion runs first, in plan order, and the first that is not satisfied fails the node as FR-74 states, with no gate. Then the gate runs, when the node carries a `critic` criterion or the policy's `gate_all_nodes` is set (P3-D17); several `critic` criteria on one node share one gate. The node's reservation is held until the gate, and any critic, has finished. The gate judges the node's answer and the node's claims: the active claims of the run's ledger with a contribution whose `run_id` is this execution's child run, read once, at gate time, on a worker thread. `node_id` is not used, since it repeats across replans; a run a node's child spawns itself is outside the set, declared (a node's child does not spawn today). Five rule signals, each a pure function of the ledger as read, with no model call (P3-D18):
  - `unsupported`: a claim cites no supporting source version;
  - `contradicted`: a claim cites a contradicting source version;
  - `thin_support`: a claim cites at least one, and fewer distinct supporting versions than `min_sources` (it never fires at the default of 1, and never together with `unsupported`);
  - `low_confidence`: a claim's lowest contributor confidence is below `confidence_threshold`, a contribution with no confidence counting as below, the critic's own contributions (FR-105) excluded, and a claim with no other contribution counting as below (FR-110);
  - `no_claims`: a node carrying a `critic` criterion recorded no claim. A node gated only by `gate_all_nodes` that recorded no claim fires nothing and is cleared, declared.

  Only the signals the policy names can fire. When none fires, the gate records its `gate` verification with outcome `clear`, the node's `critic` criteria are satisfied, and no model is called. When any fires, it records outcome `critic_required`, and the critic runs (FR-104). Either way a `GateEvaluated` event on the orchestrator run's stream names the node, the plan version, the fired signals, the outcome and the verification's uri. `EvidenceLedger.signals(claim, policy)` evaluates the same rules for any claim, one recorded outside a plan included, and returns them without recording anything (P3-D13).
- FR-103: `Runner.record_validation(tenant_id, project_id, ledger_run_id, subject, source, verdict, detail)` records an externally validated outcome as an `external` verification (P3-D19). It is a `Runner` method in no tool registry, so no model can record an outcome about its own work; FR-110 states the limit for a custom tool. Like every verification it changes no claim's provenance (P3-D15). A subject outside the ledger's tenant, project or ledger is refused with nothing recorded.

#### M26a: the gate's carried caveats

- FR-110: M26's review caveats (KNOWLEDGE-306e8bfc) are settled before M27, as the owner decided (DECISION-512ecd10). (1) FR-103's guarantee is stated as it holds: no model can record an external outcome, since `record_validation` is a `Runner` method in no tool registry and no tool the SDK ships calls it. A custom tool is first-party code in the process: it reaches the Runner through its scope's `_runner`, as it reaches the ledger store, and in-process reach is outside the threat model (DECISION-2bad84bb), declared in the README. The test asserts this by value, not by name: it walks every field of the scope a tool receives and fails if any field other than `_runner` holds the Runner, or holds an object with a method that appends verifications; it runs the shipped tools that write the ledger or run plans -- `fetch_url`, `record_claim`, `supersede_claim`, and `run_plan` through a gated plan -- with `record_validation` watched, and fails if any calls it; and it fails if any module the SDK ships but the one defining `record_validation` names it, which covers every shipped tool. The walk is one level deep: it inspects each field's value, not what that value holds (M26a review). (2) Migration `0013` makes migration `0012`'s comment true for claim subjects: `claims` gains UNIQUE (claim_id, tenant_id, project_id, ledger_run_id), and a verification's claim subject references it with the row's own tenant, project and ledger, so a row naming a claim of another tenant, project or ledger is refused by the database even with the store's check bypassed. `0012` is not edited, since its checksum is recorded where it was applied. A database where M26 already recorded a verification naming a claim outside its ledger cannot apply `0013` -- adding the key checks existing rows, and the migration rolls back whole -- until that row is removed; stated in the README (M26a review). (3) The README states that every deterministic criterion of a node runs before a critic criterion is judged or refused, so with no critic configured a `tool_succeeds` criterion's side effects happen before the node fails `criterion_not_available`. (4) `low_confidence` fires on a claim none of whose contributions is left once the critic's are excluded -- one only a critic contributed to -- since no one else stated a confidence for it.

#### M27: the critic

- FR-104: When the gate requires it and the policy names a `critic`, the critic runs once per node execution, spawned through the `SubagentPool` as a child of the orchestrator run at the depth a node's child has, counted in `max_concurrent_subagents` and `max_tasks_per_run`, with the node id `<node_id>#critic` (P3-D20, FR-70). It draws on the gated node's own reservation, which is still held (FR-102): if the reservation cannot make a call, checked before the spawn, the node fails `budget_exceeded` with no critic run, as a node over its reservation does (FR-68), not replanned (FR-75). A spawn refused by `max_tasks_per_run` or depth fails the node `critic_failed: spawn_refused: <why>`. Before the critic is briefed, the node's answer is stored as an artifact carrying the child's result provenance, and a rendering of the node's claims -- each claim's uri, statement, contributions and confidences, cited version uris and the signals that fired -- is stored as an artifact whose provenance is `ContentProvenance.from_model` over every claim's provenance and the answer's. The critic's briefed inputs, all data-only (FR-83, FR-84), are those two artifacts and the artifact of every source version the claims cite. If their content together exceeds `max_briefing_chars`, the node fails `critic_failed: briefing_too_large` with no critic run, so the critic never judges evidence shown only in part. Its objective is a fixed instruction followed by every `critic` criterion's `description` on the node (or, for a node gated only by `gate_all_nodes`, a fixed question whether the answer is supported by its sources). Its `expected_output_schema` is the verdict schema, built for this node: a `verdict` (`approved`, `corrected` or `escalate`); a `reason`; a `corrected_answer`, required for `corrected`; `corrections`, each naming one of this node's claims by its uri (an enum of them) with the statement and the supporting and contradicting version uris (an enum of those briefed) that supersede it; and `paraphrases`, groups of this node's claim uris it judges equivalent, advisory only (P3-D16), and none for a node with fewer than two claims. Lengths and counts are bounded by the ledger's own limits, and the reason and every statement must be text the ledger records -- something besides whitespace, with no NUL and no lone surrogate (M27 review, DECISION-df1790f1) -- so a valid verdict can always be recorded. A verdict that does not validate is re-asked once (FR-71); a critic run that fails for any other reason fails the node `critic_failed: <reason>`, which replans as any child failure does, and a critic run cancelled with the run is cancelled with it. The critic's result provenance is added to the node's labels for every outcome, failures included (M19, FR-73), so nothing the critic wrote reaches the orchestrator under a cleaner label. A node rerun after a replan is a new execution and is gated afresh; within one execution the critic runs at most once, whatever its verdict.
- FR-105: The verdict decides the node (P3-D14):
  - `approved`: the node is `done` with its answer.
  - `corrected`: the corrected answer must satisfy the node's `expected_output_schema` when one is set, checked before anything is applied, or the node fails `critic_failed: correction refused: output_schema: <problem>`; `artifact_exists` and `tool_succeeds` are not re-run, since a correction changes the answer's text and not what the node did. The corrections are then applied in order, each through the ledger store's `supersede` on a worker thread, with a contribution of the critic's run, node id and agent, no confidence, the verdict's reason as its why, and the critic's result provenance, which the store raises over the versions it cites (FR-93); the Orchestrator emits each `ClaimSuperseded` on its own run's stream. A correction the store refuses -- the claim already superseded, another node's critic included (owner decision), or the statement matching another active claim -- fails the node `critic_failed: correction refused: <why>`; corrections already applied stay recorded, and the node's rerun is gated afresh against the ledger as it then stands. When every correction applies, the corrected answer is stored as the node's output, with the provenance of the node's answer raised by the critic's result's (`taking_in`), so it carries the taint of both, and the node is `done` with it. A `corrected` verdict with no corrections is valid (owner decision, DECISION-df1790f1): the critic corrects the answer's wording while every claim stands, so nothing is superseded, the verification records no applied correction, and the node is `done` with the corrected answer, labelled as above.
  - `escalate`: the node fails `critic_escalated: <reason>`, which replans as a failed criterion does.

  The `critic` verifications (FR-100) are appended last, after the corrections, their detail naming those applied and any refused, and `CriticVerdict` is then emitted on the orchestrator run's stream naming the node, the critic's run, the verdict, the claims superseded and the verification's uri. A node whose critic failed, was cancelled or never ran has its `gate` verification and no `critic` one; a store failure writing the verifications fails the node as any store failure in a node does (`node_error`), after any corrections it applied. The `critic` criterion is available from M27: with a `critic` configured, a node carrying one is gated; with none, it fails `criterion_not_available` exactly as before (FR-74).
- FR-106: `scripts/22_critic.py` runs a plan of three nodes, each carrying a `critic` criterion, whose claims are scripted so that one node's signals are clean, one's critic approves and one's critic corrects a claim, and then a second plan whose critic escalates and replans. It prints each node's fired signals, whether the critic ran, the verdict, the supersession, and each claim's and output's taint before and after.

#### M28: calibration, and the exit signal under contention

- FR-107: `Runner.calibration_report(tenant_id, project_id, *, since=None, min_outcomes=20)` reads the `gate`, `critic` and `external` verifications of one tenant and project through the ledger store's `verifications_since`, on a worker thread, and computes, changing nothing (P3-D19). Its unit is a claim judged by a gate, at the time of that gate: a claim judged by several gates counts once per gate row, with the signals and confidence that row recorded, against the claim's latest external outcome; claims no gate judged, those recorded outside a plan included, are not counted. It reports:
  - for each signal, the number of judged claims on which it fired and on which it stayed quiet, each split by external outcome, `correct`, `incorrect` or `no_outcome` for a claim no external outcome covers yet (DECISION-4f1acdb2);
  - for `confidence_threshold`, at each of the nineteen values k/20 for k from 1 to 19, how many externally incorrect claims it would have flagged (confidence strictly below it, None counting as below) and how many externally correct ones needlessly;
  - a `suggested_threshold`, the smallest of those values that flags every externally incorrect claim; None while fewer than `min_outcomes` external outcomes exist -- counted as the distinct judged claims with an external outcome, so a claim with several counts once and a node's outcome not at all (DECISION-4f1acdb2) -- when no outcome is incorrect, or when no value flags them all, so the manual default stands;
  - the critic's verdicts against the same outcomes, reported separately as a lower-confidence signal and never used in the suggested threshold (ADR-15).

  The report names the outcomes it read and their date range, and reads no other tenant or project (NFR-25).
- FR-108: The exit signal (P3-D3, increment 2) is a test and an example. `scripts/23_gate_contention.py` runs example 21's contention under a `GatePolicy` with a scripted critic, so overlapping subagents fetch overlapping pages and record overlapping claims while their nodes are gated. Its corpus fixes by construction which first executions' signals fire, a claim shared by several nodes carrying the same signals for each, so the expected critic runs are known before the run and not read back from what it recorded. It checks against the store, on both stores: the critic ran for exactly that expected set of first executions, and for every node execution at most once; a correction that lost a race to another node's critic failed its node and replanned as FR-105 states; every claim, node output and corrected answer is at least as tainted as every source and input it rests on, before and after the critic; every verification is in the run's own tenant and project; and increment 1's checks of FR-96 still hold. It then records external outcomes for the run's claims and prints the calibration report. Live, with gateway readers and a real critic as example 22 runs live, it checks only what must hold whatever the models decide: at most one critic run per node execution, no taint lowered, every verification in the run's tenant and project, and FR-96's checks; the exact expected set of critic runs is checked offline, where the corpus fixes it (DECISION-4f1acdb2).

### Phase 4, increment 1: approvals and the write tools (M29 to M32)

Phase 4 adds what an agent needs before it is trusted to act. Its first increment builds three
things:
- the interruption model ADR-29 typed in Phase 0;
- a basic approval manager on it (ADR-23, moved from Phase 5 so MCP has one when it arrives);
- the first tools that change something, which need approval by default.

**The design rests on a prior study.** The owner studied how the OpenAI Agents SDK pauses and
resumes a run before any requirement here was written (KNOWLEDGE-5b3b78e5). That SDK serialises
the whole run into a versioned snapshot, does not authenticate a restored one, and resumes by
running the recorded calls without asking the model again. This SDK keeps its store as the
record instead: a pause and each decision are rows, never a client-held snapshot.

**The decisions.** The owner accepted P4-D1 to P4-D12 on 2026-10-13 (DECISION-005d0bfd,
DECISION-e03027a0, DECISION-2402caab). After a read-only review of the first draft, the owner
added P4-D13 to P4-D15 (DECISION-af27465a).

| Decision | P4-D1 to P4-D15, 2026-10-13 |
|---|---|
| P4-D1 Increments | Two. Increment 1: interruptions, the approval manager, and Tier 2 write and edit tools behind it. Increment 2: native MCP, the tool catalog (ADR-28), credential brokering (ADR-27) and tenant-scoped skills and instruction bundles. Each starts with the items carried into it. Amended by P4-D16: brokering and skills are a third increment |
| P4-D2 Durability | Every interruption and every decision is a database row from increment 1. Resuming needs the process that paused; restart-surviving resume stays Phase 6 (ADR-29). Amended by P4-D14 |
| P4-D3 Exit signal | Approval under contention: an orchestrated plan whose children call write and edit tools needing approval in parallel, some approved, some rejected, some covered by a sticky decision, one decided twice at once, one expired. Each call runs at most once and only when approved |
| P4-D4 Branch | A new `phase-4` branch from the approved `phase-2` tip; merging into `main` is a separate owner decision |
| P4-D5 Deciding | `Runner.decide`, a row bound to tenant, project and the deciding principal, usable once; `RunHandle` shortcuts. Never a tool |
| P4-D6 Turn shape | The model is not called again until every pending call of the turn is decided; a rejected call returns `rejected: <message>` to the model. Refined by P4-D13 |
| P4-D7 Sticky | A decision may cover the rest of the run, for one agent and one tool, recorded as its own row; nothing outlives the run. Refined by P4-D15 |
| P4-D8 Waiting | Each interruption expires (default one hour) and then counts as a rejection, `approval expired`. A waiting node keeps its reservation; waiting charges no tokens; cancelling the run cancels its pending interruptions |
| P4-D9 Trigger | Any of: the tool's declared `ApprovalPolicy`, a per-tool predicate over the arguments, or a `RuntimeHook` returning `REQUIRE_APPROVAL`. Decided after permission, so a denied call is never asked about |
| P4-D10 Write tools | `write_file` and `edit_file`, confined like M10's file tools, atomic, refusing links and paths outside the root, with the change and its before and after hashes in the approval request |
| P4-D11 Orchestration | An approval inside a plan is recorded against the child and listed on the top-level run; the node waits, other nodes run, and decisions use the interruption id at any depth |
| P4-D12 Milestones | M29 carried items and the records (migration `0014`), no behaviour change; M30 the approval manager in single runs (example 24); M31 the write tools (example 25); M32 approvals in orchestration and the exit signal (example 26). Examples run offline on both stores and live |
| P4-D13 Issue order | Every approval of a turn is asked at once; calls before the first pending call run at once, and from it onward the calls run in issue order once every decision is in, so side effects keep the model's order |
| P4-D14 A stopped pause | An orderly stop of a paused run ends it `cancelled`, each pending interruption decided `cancel`; after a crash the rows stay, are listed as not waiting, and cannot be decided; recovery is Phase 6 |
| P4-D15 Sticky scope | A sticky decision, approve or reject, decides every not yet decided call of that agent and tool in the run, siblings pending in the same turn included, but only calls flagged by the tool's declared policy; a call flagged by a predicate or a hook is always asked; a decided call keeps its decision |

#### M29: the carried items and the interruption record

- FR-111: The items carried from M28's review (KNOWLEDGE-3be8acc4) are settled first, as the owner decided (DECISION-005d0bfd). Each repair comes with a test that fails without it.
  - **Every string of a verdict is constrained by its schema.** M28 guarded the reason and statements and left `corrected_answer` a bare string. A lone surrogate there failed the node `output_not_stored` after the verdict was recorded, and a NUL was stored in the answer's artifact.
    - `_verdict_schema` now gives `corrected_answer` a storable-text pattern unconditionally: no NUL and no lone surrogate, the empty string allowed. Under the `corrected` branch it uses `_RECORDABLE`, so a correction's answer holds more than whitespace.
    - Every other string is already an enum or `_RECORDABLE`. That includes a node with no claims, whose corrections and paraphrases allow no items.
    - A test walks the schema and asserts that every string-typed node carries an enum or a pattern.
    - A failing verdict is invalid and is re-asked once at the child's schema check (FR-71).
    - An `approved` verdict whose `corrected_answer` is `""` still passes.
  - **The report's `no_claims` count.**
    - FR-107's per-signal counts are counted over claims, and `no_claims` fires on a node, so its fired column was always zero. The report now leaves `no_claims` out of `signals` and reports `no_claims_fired`: the number of gate rows read in range whose `detail["fired"]` contains it.
    - FR-107 and AC-80 are amended to match.
    - `tests/test_calibration.py`'s assertions of the `signals` keys (`test_each_signal_is_counted...`, lines 128 to 135) are edited, and listed for review.
  - **The report's critic table counts by node execution.**
    - A `critic` row on a claim counts only when the gate row of the same node execution is in range. That gate row is found through the critic's node row with the same `critic_run`, whose subject names the plan, version and node.
    - A claim shared by several nodes is therefore never counted against another node's gate.
  - **NFR-29 is pinned by a test.**
    - **The fixture:** a committed fixture holds the requests and the event sequence of a fixed, sequential ungated plan run with scripted agents.
    - **The comparison:** the test runs that plan twice, once with no `GatePolicy` and once with a `GatePolicy` that gates nothing, and compares both runs to the fixture.
    - **Normalising:**
      - every run, plan, artifact and claim id is substituted wherever it appears, inside text included, by a stable placeholder in order of first appearance;
      - FR-57's timing fields and the cost fields are excluded by name;
      - in the second run, so is the manifest's `gate_policy` column, as NFR-29 itself allows.

  Declared, stated in the README's limits: example 23's taint checks compare against the critic's rows, but in its corpus the critic is tainted exactly as the pages are, so they cannot tell a missing critic label. `tests/test_critic.py`'s test that taints the critic's result alone is what pins AC-79's label clauses.
- FR-112: An interruption and its decision are records in both stores before anything raises or waits on one (P4-D2). Migration `0014` makes these changes:
  - **`runs` gains `UNIQUE (run_id, tenant_id, project_id)`.** It is the only change to an existing table, and it lets every new row reference its run by a composite key, so no row can name another tenant's or project's run.
  - **`interruptions`, one row per call that required approval:**
    - its id, the key;
    - the run, the top-level run, and the node id when the run is a plan's child;
    - its kind (`tool_approval` only, in this increment);
    - the tool call id, tool name and agent id;
    - its trigger: `policy`, `predicate` or `hook`, the first that applied in that order;
    - the request (FR-113);
    - `created_at` and `expires_at`.

    It carries `UNIQUE (interruption_id, tenant_id, project_id)` for the next table. Nothing is keyed on `(run_id, tool_call_id)`, because a model may reuse a call id across turns.
  - **`interruption_decisions`, at most one row per interruption,** enforced by a unique key on the interruption, so the database itself refuses a second decision:
    - the decision, `approve` or `reject`, and its source: `principal`, `standing`, `expiry` or `cancel`;
    - the message, the deciding principal (null for expiry and cancellation) and the standing decision applied, if any;
    - `decided_at`.
  - **`standing_decisions`, one row per sticky decision (P4-D15):**
    - the run, agent id and tool name;
    - the decision, the message and the principal;
    - a `seq` that orders them, so a later one wins without a tie;
    - `created_at`.
  - **`execution_manifests` gains `approval_timeout`,** recorded per run as its other limits are.

  Rows are written once and never updated or deleted. An interruption's state is read from the store: decided when its decision row exists, otherwise expired once `expires_at` has passed, otherwise pending.
  - **Types:** `RunInterruption` gains the fields the row holds, all with defaults, so Phase 0's construction still works; `resume_token` stays None. New public frozen types:
    - `InterruptionDecision`, a decision row;
    - `StandingDecision`, a standing decision row;
    - `InterruptionView`, an interruption with its decision or none, its state, and `waiting`: whether a run in this `Runner` is waiting on it (P4-D14).
  - **Store calls** run on a worker thread (FR-81).
  - **The test harness:** `tests/conftest.py`'s tracked tables gain the three tables, so a test session still leaves the store as it found it (NFR-16); listed for review.
  - **No behaviour change in M29:** nothing writes these tables until M30.

#### M30: the approval manager in single runs

- FR-113: A call requires approval when, after permission (step 3), any of three sources says so (P4-D9). The trigger recorded is the first source that applied, in this order:
  - its `ToolSpec.approval_policy` is `REQUIRE_APPROVAL`;
  - its `Tool` carries a `needs_approval` predicate that returns True for the call's arguments;
  - the run's `RuntimeHook.before_tool` returns `REQUIRE_APPROVAL`.

  **The hook decides the placement.** Because the hook runs at step 5, the interruption is created after step 5 and before step 6, so the request describes the call as it would execute, a hook's `MODIFY` included. `HALT` from `before_tool` is still treated as `CONTINUE`, as today.
  - **The request holds:**
    - the tool name and its arguments;
    - the risk class, agent id and node id;
    - the trigger;
    - the tool's `describe` output when its `Tool` provides one. That is an awaitable that computes, from the arguments and without side effects, a JSON object for the approver, such as M31's hashes. A tool doing file work runs it on the file-tool pool (FR-45).
  - **Refusals before any interruption is written:** a predicate or `describe` that raises fails the call `ToolApprovalCheckFailed`, with no interruption. So does a request that `unstorable_reason` refuses, so no store holds a request another cannot.
  - **`approval_policy`** joins `ToolSpec.schema_hash()` when it is not the default, as the M10 and M11 fields do.
  - **The outcome:** `ToolExecutor.prepare` returns the existing `ApprovalRequired(interruption)` outcome for such a call, and never waits itself.
- FR-114: A turn with a call requiring approval runs as P4-D13 states.
  - **Before the first pending call:** batches run as FR-44 runs them.
  - **The batch in which a call first requires approval:**
    - the remaining calls of the turn are prepared, steps 1 to 5 in issue order. So, in such a turn, `before_tool` sees a later call before an earlier one has run;
    - a standing decision covering a call is applied as the turn's interruptions are recorded (P4-D15). Its interruption row is still written, with a decision of source `standing`, so the record shows why it ran or did not;
    - the turn's other interruptions are recorded, each emitting `ApprovalRequested` with the interruption id, tool name, agent id, node id and trigger. The arguments go in the row only, as `ToolCalled` keeps them in history only;
    - the run waits, at a cancellation checkpoint, until every interruption of the turn is decided or expires.
  - **Then, from that batch onward:** the calls run in issue order, grouped into batches as FR-44 groups them.
    - An approved call runs steps 6 to 9 once.
    - A rejected or expired call never reaches step 6. Its result is a `Failed` outcome carrying the new `ToolApprovalRejected` error, with text `rejected: <message>`, `rejected`, or `approval expired`.
    - Each decision's `ApprovalDecided` event precedes its call's `ToolCalled` event.
  - **The rejection text's label:** it names its decision, with `source_uri` set to the decision's urn and the SDK's internal trust. Its text is the deciding principal's, not the model's.
  - **Results** reach the model in issue order, and the model is called only once every call has a result.
  - **Cancellation while waiting:** each pending interruption is decided `cancel`, and each unfinished call gets FR-50's `ToolCancelled` result.
  - **What waiting costs:** no tokens, and no turn. A node's reservation stays held, since its child is still running.
  - **Two calls on one file in one turn:** both are described before either runs, so the second is refused `changed since approval` (FR-118), and its model sees why.
  - **Code and tests that change:** `_results` (`loop.py`), which today asserts that only `Completed` and `Failed` are reachable, handles the new outcomes. `tests/test_primitives.py`'s assertion of that (line 157) is edited, listed for review.
- FR-115: `Runner.decide(tenant_id, project_id, interruption_id, *, approve, principal, message=None, sticky=False)` is a coroutine that records a decision and returns its `InterruptionDecision` (P4-D5).
  - **Arguments:**
    - `principal` is a `PrincipalContext` naming a `user_principal` or a `service_principal`; the agent alone may not decide;
    - `message` must be text `unstorable_reason` accepts;
    - `sticky` also records a standing decision for the interruption's run, agent and tool, which applies as P4-D15 states.
  - **What it refuses**, recording nothing. The checks run in this order, tenancy first, so another tenant's decided row reads as unknown:
    - an interruption outside the given tenant and project, raising `UnknownInterruption`, a `LookupError`, exactly as for an id that does not exist;
    - one already decided, raising `InterruptionAlreadyDecided`;
    - one past `expires_at`, raising `InterruptionExpired`;
    - one no run in this `Runner` is waiting on, raising `InterruptionNotWaiting` (P4-D14).
  - **The write and the wake:**
    - the decision row is inserted under the unique key, so of two simultaneous `decide` calls, or a `decide` and the run's own expiry, exactly one row is recorded. The loser of the race raises `InterruptionAlreadyDecided` if it is a `decide`; the waiting run adopts the existing row;
    - the write runs on a worker thread. The waiting run is woken by `call_soon_threadsafe` on its own loop, so `decide` may be awaited on any loop or thread.
  - **The waiting run acts only on what the store holds.** On each wake it re-reads its interruptions, and in any case at least every five seconds and at the earliest `expires_at`, so a lost wake delays a decision but never loses it.
  - **Shortcuts:** `RunHandle.approve(interruption_id, *, principal, message=None, sticky=False)` and `RunHandle.reject(...)` are coroutines that call `decide` for the handle's tenant and project. They refuse, as unknown, an interruption whose top-level run is not the handle's run.
  - **Listing:** `Runner.interruptions(tenant_id, project_id, *, run_id=None, pending_only=True)` returns `InterruptionView`s through the store on a worker thread. With `run_id` it returns those of that run and every run beneath it.
  - **Never a tool:** like `Runner.record_validation`, it is a `Runner` method in no tool registry. AC-83's scope walk and its static check over every shipped tool are extended to `decide` and `interruptions`.
- FR-116: `RunConfig.approval_timeout` sets how long an interruption waits: seconds as a finite `int` or `float` over 0, not a `bool`, defaulting to 3600 (P4-D8).
  - **Expiry:** an interruption not decided by its `expires_at` is decided by the waiting run, with a decision of source `expiry`, and counts as a rejection.
  - **Cancellation:** cancelling a waiting run records a `cancel` decision for each pending interruption, then ends the run `cancelled` (FR-46) with no call run.
  - **When the run's process ends:**
    - an orderly end, by cancellation or by the event loop's shutdown cancelling the run, does the same (P4-D14);
    - a crash leaves the run row `running` and its interruptions undecided. `Runner.interruptions` lists them with `waiting` False, and `decide` refuses them. This is declared: restart-surviving resume is Phase 6.
- FR-117: `scripts/24_approvals.py` runs one agent through a turn of three calls, in issue order:
  - one the example approves;
  - one needing no approval;
  - one it rejects with a message.

  A later turn's call is approved as sticky, and the next call of that tool is decided `standing`. A call flagged by a predicate is still asked. A last call is left to expire under a short `approval_timeout`. It checks, against the store:
  - each call ran at most once, and only when approved;
  - the calls ran in issue order;
  - every decision names its source, and its principal where one decided;
  - the rejection's message reached the model;
  - no model call happened while a call was pending.

  It runs offline on both stores and live.

#### M31: write_file and edit_file

- FR-118: `write_file_tool(root, *, max_bytes=1_000_000, name="write_file", approval_policy=REQUIRE_APPROVAL)` and `edit_file_tool(root, *, max_bytes=1_000_000, name="edit_file", approval_policy=REQUIRE_APPROVAL)` are the first tools that change anything (P4-D10).
  - **Shared with M10's file tools:**
    - Windows only;
    - the same root and spelling checks (`_components`);
    - handle-decided confinement;
    - refusals that never name a path outside the root;
    - the file-tool thread pool.
  - **Their declared properties:** `risk_class` `WRITE`, `read_only` False, `idempotent` False and `concurrency_safe` False.
  - **The arguments:**
    - `write_file {path, content}` creates or replaces a file with `content`, encoded as UTF-8 with no byte-order mark added.
    - `edit_file {path, old, new}` reads the file as UTF-8, its byte-order mark kept if it has one. It replaces `old` with `new` only if `old` occurs exactly once, counting overlapping occurrences. Every byte outside the replaced span, line endings included, is written back unchanged.
  - **What they refuse:**
    - a missing parent directory, since neither creates directories;
    - a path that resolves outside the root (M10's rule) or whose target is itself a reparse point. The target is opened without following one, as `FILE_FLAG_OPEN_REPARSE_POINT` does, so an in-root link is refused as a target but still allowed in the path, as M10 allows it;
    - a target with more than one hard link;
    - an 8.3 short name or a directory;
    - content, or a file to edit, that is not valid UTF-8 or is over `max_bytes`.
  - **`describe`** (FR-113) gives the approver:
    - the relative path;
    - the target's SHA-256 before, null for a new file;
    - the SHA-256 after, and the byte counts;
    - for `edit_file`, the line where `old` begins.
  - **How a write is made:**
    - **The approved request:** the executor passes it to the tool through a typed `approved` parameter, as it passes `scope`, never through the model's arguments.
    - **The sequence:**
      1. Holding a handle on the parent directory without delete sharing, the tool reads the target and hashes it.
      2. The hash must still equal the approved `before`; otherwise the call is refused `changed since approval`, with nothing written.
      3. It writes the new content into a new file beside the target, named `.<name>.agentsdk-<uuid>.tmp` and opened create-new, then flushes it.
      4. It moves that file over the target with `MoveFileExW(MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)`, so a reader sees the old file or the new one, never a part.
    - **On any failure the temporary file is deleted,** and a replace that fails with a sharing violation (an open handle, the SDK's own `read_file` included) is refused `target in use`. `list_directory`, `glob_files` and `grep_files` withhold the temporary names.
    - **The result** names the new hash and size.
  - **Declared:** the window between the re-hash and the replace cannot be closed from user mode, so a writer outside the SDK can still change the file inside it. The same holds for M10's time-of-check windows.
- FR-119: `scripts/25_write_tools.py` has an agent edit a file and create another under approval, in a temporary root. It shows three refusals:
  - an escape through a junction;
  - an edit whose `old` text occurs twice;
  - a write to a file changed between its approval and its execution.

  It runs offline on both stores and live.

#### M32: approvals inside orchestration, and the exit signal

- FR-120: A call requiring approval inside a plan's child is recorded against the child run, with its top-level run and node id (P4-D11). A run's top-level run is its `RunConfig.ledger_run_id`, which `SubagentPool` sets on every child (FR-90), or the run itself when that is unset.
  - **Events:**
    - **Where they go:** the `Runner` keeps, per process, a registry of its live runs' event sinks. `ApprovalRequested` and `ApprovalDecided` are emitted on the child's stream and, through that registry, on the top-level run's stream, with the node id as `task_id`. This follows `GateEvaluated`'s precedent of a node's event on the orchestrator's stream.
    - **New members:** both join `EventType`.
  - **Deciding from the top:**
    - `Runner.interruptions(run_id=<top-level>)` lists those of every run beneath it, at any depth;
    - `RunHandle.approve` on the top-level handle decides them.
  - **Inheritance:** a child inherits its parent run's `approval_timeout` through the pool, as it inherits its limits.
  - **While a child waits:**
    - it keeps its node's reservation (P4-D8) and its `max_concurrent_subagents` slot. Other nodes keep running only while slots remain, so a plan whose waiting children fill every slot admits no new child until one is decided; stated;
    - the plan settles only once every node has.
  - **Cancelling:** cancelling the top-level run cancels its children (NFR-22), and every pending interruption beneath it is decided `cancel`.
  - **Expiry** is per interruption: an expired call is a rejection its child's model sees, not a node failure.
  - **Critic runs** (`<node>#critic`) have no tools (FR-104), so they cannot be interrupted; asserted.
- FR-121: The exit signal (P4-D3) is a test and an example. `scripts/26_approval_contention.py` runs an orchestrated plan of children, fewer than `max_concurrent_subagents`. Each child calls `write_file` or `edit_file` under approval, in parallel, in one temporary root.
  - **The scripted approver:**
    - approves some calls and rejects some with a message;
    - makes one decision sticky;
    - lets one call expire under a child's short timeout.

    Two threads decide one interruption at the same moment.
  - **Checked against the store, on both stores:**
    - every call ran at most once, only after an approve decision (exact or standing), and in its child's issue order;
    - exactly one of the two simultaneous decisions was recorded, and the other raised `InterruptionAlreadyDecided`;
    - every interruption has exactly one decision, bound to its run's tenant and project;
    - every rejection's message reached its child's model;
    - no call reached step 6 while its interruption was undecided;
    - the files in the root are exactly what the approved calls wrote.
  - **Repetitions:** the test runs it 10 times, with the children's start order shuffled and random delays (KNOWLEDGE-14f3ec8b).
  - **Live,** with gateway models and the scripted approver, it checks only what must hold whatever the models decide.

### Phase 4, increment 2: native MCP and the tool catalog (M33 to M37)

Increment 2 lets an agent use tools from MCP servers natively. Until now example 06 bridged them
by hand. The tools come from programs the SDK does not control, so every result is untrusted. A
tool runs only once a person has accepted it, and does not run after it changes. The approval
manager of increment 1 decides each call by default.

**The design rests on a prior study** (KNOWLEDGE-07544107). MCP's current revision, 2026-07-28,
is stateless:
- the `initialize` handshake and protocol sessions are gone;
- a server must answer `server/discover`;
- a server asks for more input by returning an `input_required` result, which the client
  answers by retrying the request (Multi Round-Trip Requests).

Most servers still speak the earlier, handshake-based revisions. The official `mcp` Python
library (2.3.0) probes and falls back between the two. The specification makes tool annotations
untrusted and asks that a person be able to deny calls. The attacks to design against are:
- tool poisoning;
- a tool changed after approval;
- a tool name shadowing another server's;
- injection through results;
- leaked credentials.

**The decisions.** The owner accepted P4-D16 to P4-D27 on 2026-10-15 (DECISION-eb739963,
DECISION-23aa8fd0, DECISION-b91d2e0d). P4-D16 amends P4-D1: credential brokering and skills
become a third Phase 4 increment. After a read-only review of the first draft, the owner added
P4-D28 to P4-D31 (DECISION-2f4fb823), and the facts that review measured are recorded in
KNOWLEDGE-9593410e.

| Decision | P4-D16 to P4-D31, 2026-10-15 and 2026-10-18 |
|---|---|
| P4-D16 Split | Increment 2 is native MCP and the tool catalog with snapshots (ADR-28), inseparable because the defence against a changed tool needs the catalog. Credential brokering (ADR-27) and tenant-scoped skills and instruction bundles are a third increment, specified once MCP exists |
| P4-D17 Era | Dual-era: probe `server/discover`, fall back to the `initialize` handshake |
| P4-D18 Transports | stdio and Streamable HTTP; not the deprecated HTTP+SSE |
| P4-D19 Features | Tools (list, call, `outputSchema`, `isError`, list changes); input-required results as an interruption kind; elicitation in form and url mode through the interruption path; resources and prompts |
| P4-D20 Approval | A per-server policy, `require` by default, or `never`, with per-tool overrides; the approver sees the full arguments; annotations never relax approval unless the server is configured as trusted |
| P4-D21 Changed tools | Catalog snapshots hash each tool's description, schema and annotations; a tool whose hash changed is unavailable, with the reason recorded, until the owner accepts it; no standing decision for an old hash carries over. Refined by P4-D29 and P4-D31 |
| P4-D22 Naming | `<alias>__<tool>` from the configured alias, never `serverInfo.name`; per server an allow list, then a deny list; tool profiles name qualified tools. Refined by P4-D30 |
| P4-D23 HTTP auth | Configured static headers for HTTP and environment variables for stdio, never in model context or a stored row; no OAuth client before the credential broker |
| P4-D24 Dependency | An optional extra, `agentsdk[mcp]`, pinned `mcp==2.3.0`; the core imports without it |
| P4-D25 Launch | Servers come only from code-level configuration, never from a model or a file found at run time; the exact command, arguments and environment variable names go into the `ExecutionManifest`; no sandbox before Phase 5 |
| P4-D26 Exit signal | Hostile servers under orchestration: a plan's children use real local servers over stdio and HTTP, one changing a tool mid-run, one with a poisoned description, one shadowing another's tool name, one returning injection text, one asking for input. The change is blocked, names never collide, every result is untrusted, approvals and input requests are honoured, on both stores, ten times |
| P4-D27 Milestones | M33 the carried items and the stdio client (example 27); M34 the catalog, the approval policy and blocking a changed tool (example 28); M35 Streamable HTTP, resources and prompts (example 29); M36 input-required results and elicitation (example 30); M37 the exit signal (example 31). Examples run offline on both stores and live |
| P4-D28 Connections | One connection per server alias, tenant and project, on one event loop, shared by that tenancy's runs; no server-side state crosses tenants; a crash restarts the connection once in its lifetime |
| P4-D29 First sight | A tool seen for the first time is unusable until its hash is accepted, as a changed one is |
| P4-D30 Who is sent MCP tools | Only agents whose `tool_profile` names the qualified tool, or `<alias>__*`, in every run whether or not it carries a `ContextPolicy`; other tools keep DECISION-ca1ad3e0 |
| P4-D31 Acceptance | Any user or service principal accepts per tool hash, per tenant and project; acceptance in code names its tenant, project and service principal in the server's config |

#### M33: the carried items and the stdio client

- FR-122: The items carried from M32's review are settled first (KNOWLEDGE-d2afcab0, DECISION-e75ad00a). Each repair comes with a test that fails without it.
  - **Example 26's rejection check names its subject.** The shared check requires b.txt's interruption decided `reject` by a principal, with its message reaching its writer, rather than any rejection carrying a reason. So it holds live too, whatever `decide_twice` passes.
  - **A live run sees a skipped approval.** A shared check requires every scripted path other than late.txt to have at least one interruption decided by a principal or a standing decision. The checks example 26 runs live are pure functions of its records, so the test runs them over an offline run whose screen skips one path, and they fail.
  - **The sweep compares names as the file system does.** `_sweep` and the reserved-name check compare through `CompareStringOrdinal` with `bIgnoreCase`, bound in `_FileSystem` (NFR-33's rule), rather than `re.IGNORECASE`. Python folds more than NTFS does: the Kelvin sign, for one.
  - **Example 23's live checks report what they did not see.** A live check whose event may not occur reports `[SKIP] not exercised: <label>` instead of passing: the lost race, and the critic judging each node execution at most once with no judgement made. Offline, each of these must be exercised, so a skip is a failure there. `tests/test_gate_contention.py`'s assertion over the printed labels is edited, and listed for review.
- FR-123: MCP servers are configured in code (P4-D25) and handed to the `Runner`: `Runner(..., mcp_servers=[...])`. The types live in a new package, `agentsdk.mcp`, added to `pyproject.toml`'s `packages`.
  - **`StdioServer(alias, command, args=(), env=None, cwd=None, **common)`** launches a program. `env` maps names to values the program receives on top of a minimal inherited environment: `SYSTEMROOT`, `PATH`, `PATHEXT`, `TEMP` and `TMP`.
  - **`HttpServer(alias, url, headers=None, **common)`** (M35).
  - **The common fields:**
    - **`alias`:** `[a-z][a-z0-9-]{0,23}`, unique per `Runner`. It names the server everywhere, `serverInfo.name` never (P4-D22).
    - **`allow` and `deny`:** tuples of tool names. With `allow`, only those are offered; then `deny` removes some.
    - **`approval`** and **`approval_overrides`** (FR-128).
    - **`trusted`:** False by default (P4-D20).
    - **`accept`:** acceptance in code (FR-127).
    - **`call_timeout`:** seconds per round trip, default 60.
    - **`protocol`:** `auto` (P4-D17), `legacy`, or a pinned revision string.
  - **Validation:** invalid fields raise `ValueError` when the config is built. So do a duplicate alias, and an `env` value or header that `unstorable_reason` refuses.
  - **What is recorded:** migration `0016` gives the manifest an `mcp_servers` column, recording per server:
    - its alias and kind;
    - the command and arguments, or the URL without its query;
    - the names of its `env` variables and headers, never their values (NFR-37);
    - `trusted`, `allow`, `deny`, the approval policy and `protocol`.
  - **The extra:** `agentsdk.mcp`'s config types import nothing outside the standard library. A `Runner` given servers imports the `mcp` library when it is constructed, and raises `ImportError` naming the `agentsdk[mcp]` extra when it is missing (NFR-34).
  - **Methods with no server:** `Runner.accept_tools`, `Runner.respond` and the `mcp_*` methods raise `UnknownMcpServer`, a `LookupError`, for an alias the `Runner` was not given, including when it was given none.
  - **Pins:** `mcp==2.3.0` replaces `2.2.0` in the `examples` extra, `scripts/requirements.txt` and `requirements.txt`. `tests/test_distribution.py`'s two assertions of the pin are edited, and listed for review.
- FR-124: A connection serves one server for one tenant and project on one event loop (P4-D28), and is opened when a run of that tenancy on that loop first needs it.
  - **Sharing:** that tenancy's concurrent runs on that loop share it, and no other tenancy's run ever uses it. A run on another loop opens its own.
  - **Closing:** `Runner` gains `aclose()` and `async with` support, which close every connection. A stdio server's stdin is closed, it is given two seconds to exit, and then it is terminated. The `mcp` library places it in a Job Object with kill-on-close, so its children end with it (NFR-39).
  - **The era:** connecting uses the library's `mode="auto"`, which probes `server/discover` and falls back to `initialize`. The era found is kept per connection.
  - **Events** (new `EventType` members) are emitted on the run whose need opened or read the connection:
    - `McpServerConnected`: the alias, the era, and the server's name and version, as data;
    - `McpServerUnavailable`: the alias and the failure's class.
  - **A connection whose server exits:**
    - calls in flight on it fail `ToolExecutionError("mcp server <alias> exited")`;
    - the next call starts the server again, once in the connection's life;
    - after a second exit, that server's tools fail for that tenancy until `aclose`.
  - **A server that cannot be reached:** its tools are absent from the turn's tools, and `McpServerUnavailable` is emitted. A run whose profile names them still runs.
  - **Its stderr** is read and dropped, never treated as an error or as content (the spec's rule), and never logged.
  - **The loop thread:** the library's I/O runs on the event loop, and no store call is made on it (FR-81).
- FR-125: Each tool a server lists becomes a `Tool` named `<alias>__<name>`.
  - **Where tools live:** MCP tools are never registered in the `Runner`'s `ToolRegistry`. Each turn, a run's tools are its existing view (FR-77, DECISION-ca1ad3e0), plus the MCP tools of its tenancy's connections that are:
    - named by its agent's `tool_profile`, either qualified or as `<alias>__*` (P4-D30);
    - usable under the catalog (FR-127).

    The executor resolves against the same view, so a tool absent from it is unknown at step 1.
  - **What is skipped:** `tools/list` is read to its last page, at most 1000 tools per server. A tool is left out, with the reason on `McpToolSkipped`, when:
    - its qualified name does not match `[A-Za-z0-9_-]{1,64}`, the widest form the model APIs accept;
    - it is outside `allow`, or inside `deny`;
    - one listing names it twice. Both copies are skipped;
    - its qualified name equals a registered tool's. The registered tool wins;
    - its input schema is not a JSON Schema object FR-5's validator accepts.
  - **Its spec:**
    - its description is the server's, verbatim. It is data the model reads, and the catalog hashes it (FR-127);
    - its `risk_class` is `DESTRUCTIVE`, with `read_only`, `idempotent` and `concurrency_safe` False, unless FR-128 reads its annotations;
    - its `timeout_seconds` is None, so the executor sets no deadline. The client applies `call_timeout` to each round trip and never to a wait for input (FR-133);
    - its `configuration` records the alias and the tool's `tool_hash`, so `schema_hash` changes with it, and the manifest's `tools_sent` records it as sent (migration `0009`).
  - **A call:**
    - **Validation:** the arguments are checked against the server's input schema at step 2 (FR-5). For an MCP tool the check runs on a worker thread, since the schema is the server's.
    - **A success:** its text blocks are joined with newlines. An embedded resource contributes its text. An image, audio or blob block becomes the placeholder `[<type> content omitted: <mime type>, <size> bytes]`.
    - **Structured content:** with an `outputSchema`, `structured_content` is validated against it, on a worker thread. A mismatch fails the call `ToolExecutionError("output does not match its schema")`, and valid structured content is appended as JSON.
    - **Errors:** an `is_error` result fails the call with its text, which the model sees (the spec's rule). A JSON-RPC error fails it with the error's code and message. A round trip past `call_timeout` fails it `ToolTimeout`.
    - **Cancellation:** cancelling the run cancels the call, and the library sends `notifications/cancelled`.
  - **Provenance:**
    - the tool returns a `ToolOutput` whose `source_uri` is `mcp://<alias>/<name>`;
    - its declared `result_provenance` is `Origin.MCP_RESOURCE`, `TrustZone.UNTRUSTED`, `InstructionAuthority.DATA_ONLY` and `EXTERNAL_CONTENT`, whatever `trusted` says (NFR-35);
    - an error raised while it ran carries the same labels (FR-40);
    - results are cut at `max_output_chars` (FR-41).
- FR-126: `scripts/27_mcp.py` gives an agent the tools of a local stdio server written in the same file. Its tools are accepted in code (FR-127), and it shows these:
  - a qualified name;
  - a filtered tool;
  - an `is_error` result reaching the model;
  - an untrusted result in the run's history;
  - the server's command in the manifest.

  It runs offline on both stores and live. Example 06 stays the by-hand bridge. Its statement that the SDK has no native MCP support becomes a pointer to `agentsdk.mcp` (FR-25 is amended).

#### M34: the catalog, the approval policy and a changed tool

- FR-127: Every tool is usable only under an accepted hash (ADR-28, P4-D21, P4-D29). Migration `0017` adds two tables. Rows are written once, never updated or deleted, and every row carries its tenant and project (NFR-2).
  - **`mcp_tool_versions`:** one row per tool version a tenancy's connection has seen:
    - the alias, the tool name and `tool_hash`, the SHA-256 of the canonical JSON, by wire names, of every field a person or a model can read:
      - a tool's name, title, description, input schema, output schema and annotations;
      - a prompt's name, title, description and arguments (M35);
      - a resource template's name, title, `uriTemplate`, description, `mimeType` and annotations (M35).

      `_meta`, `icons` and `execution` are left out: the SDK never reads, shows or fetches them (owner, M35 pre-flight);
    - that JSON, as the entry;
    - `first_seen_at`.

    It is unique on tenant, project, alias and `tool_hash`. Prompts and resource templates (M35) are versioned the same way, with a `kind` column.
  - **`mcp_tool_acceptances`:** one row per accepted `tool_hash`, with the alias, tool name, accepting principal and `accepted_at`, referencing its version row by the composite key.
  - **A tool is usable only while its current `tool_hash` is accepted** for the run's tenant and project.
    - **First sight or a change:** a tool seen for the first time, or with a new hash, is unavailable, and `McpToolBlocked` is emitted. It records the alias and name, the new hash, and the last accepted hash with the parts that differ from it (title, description, input schema, output schema, annotations, and for prompts and templates their own fields), or none on first sight.
    - **Accepting:** `Runner.accept_tools(tenant_id, project_id, alias, tool_hashes, *, principal)` returns the acceptance rows. Its refusals, in this order:
      1. a principal naming no user or service, `ValueError`;
      2. an alias the `Runner` was not given, `UnknownMcpServer`;
      3. a hash with no version row in that tenancy, `UnknownToolVersion`, a `LookupError`, exactly as for one in another tenancy.

      A hash already accepted is returned unchanged. Like `decide`, it is never a tool.
    - **Accepting in code:** a server's `accept=McpAcceptance(tenant_id, project_id, principal, tool_hashes)` records its rows when that tenancy's connection first lists the tool. Its principal must be a service principal. Several are allowed, one per tenancy.
    - **Listing what is blocked (owner, M37 pre-flight):** `Runner.mcp_blocked(tenant_id, project_id, alias)` returns, through that tenancy's connection, an `McpBlocked` of kind `tool` for each tool the server lists now whose current version is not accepted. Each carries what `McpToolBlocked` records: the hash, and the last accepted hash with the parts that differ, or none on first sight. A stale listing is read again first, as before a call. A tool past the version limit, or one whose acceptances could not be read, carries `error`. An application can so accept a version that any run of the tenancy met, a child's included. Its refusals are `mcp_resources`' (FR-131). Like `accept_tools`, it is never a tool.
  - **When the catalog is read:**
    - at connection;
    - on a list-changed notification. On the 2026-07-28 era, the client opens `subscriptions/listen` with `toolsListChanged` after connecting, when the server offers it, and reopens it at the next read if it closes. On the legacy era it uses `notifications/tools/list_changed`;
    - when the listing's `ttlMs` has passed;
    - at a turn's start, and before every call to the server, at executor step 1 and again as the request leaves, when the listing is stale: a notification since the last read, a passed `ttlMs`, or an age over 60 seconds whatever its `ttlMs`. A listing's age runs from the moment its read began.

    Time is read from the catalog's clock, which tests replace. Reads of one connection are serialised. A call in flight finishes against the version it was sent under. A schema the SDK could not check within its bound is refused, and that verdict is kept for the connection's life, by the schema's canonical JSON, so a listing read again does not check it again (owner, M35 pre-flight).
  - **What a run sees:** each turn's tools are rebuilt from the latest read (FR-125). A call to a tool blocked since the model saw it is refused at step 1, `ToolBlocked("<alias>__<name> is not accepted in its current version")`, a new `ToolError` that is exported, and its model sees why.
  - **The store fails closed:** a failure to read acceptances leaves the tool unavailable (NFR-36).
  - **Declared:** a server that changes a tool without notifying, inside the window, is caught at the next read. Its result is untrusted either way.
- FR-128: A server's `approval` is `require` (the default), `never`, or `by_annotations`, which only a `trusted` server may use. `approval_overrides` maps tool names to one of the three (P4-D20).
  - **How they map:** `require` sets the tool's `approval_policy` to `REQUIRE_APPROVAL`, so FR-113 to FR-116 decide each call. `by_annotations` requires approval unless the tool's annotations say `readOnlyHint` true.
  - **What annotations change:** for a trusted server only, they set the tool's spec:
    - `readOnlyHint` true makes it `READ_ONLY` and `read_only`;
    - otherwise `destructiveHint` false makes it `WRITE`;
    - `idempotentHint` sets `idempotent`;
    - `concurrency_safe` is True only for a read-only tool.

    For an untrusted server they are recorded in the catalog and change nothing.
  - **The approval request** (FR-113) holds:
    - the full arguments;
    - the alias;
    - the tool's `tool_hash`;
    - its description as accepted.
  - **Standing decisions are bound to a tool hash.** Migration `0017` gives `standing_decisions` a nullable `tool_hash`. A standing decision on an MCP tool records the request's hash, and applies only to a request with the same hash (P4-D15's matching, `loop.py`, gains that condition). So a call after an accepted change is asked again.
- FR-129: `scripts/28_mcp_catalog.py` runs one agent against a server that changes a tool's description between two turns, and shows the following:
  - the first sight accepted by a principal;
  - the change blocked and named;
  - the old sticky approval not applied;
  - the new hash accepted;
  - the call asked again.

  It runs offline on both stores and live.

#### M35: Streamable HTTP, resources and prompts

- FR-130: `HttpServer(alias, url, headers=None, ...)` connects over Streamable HTTP (P4-D18).
  - **The URL:** `https`, or `http` to a loopback address only. No user information, query credentials or fragment are allowed in the URL.
  - **Headers** are sent on every request. Their values never reach a row, an event, the manifest, a span, a log line or an exception's text (NFR-37).
  - **Redirects** are refused.
  - **Authorization:** a 401 or 403 fails the call `ToolExecutionError("mcp server <alias> refused authorization")`. There is no OAuth before the credential broker (P4-D23), and no URL from a response is ever opened.
  - **Sizes:** a response body over 4 MiB fails the call `ToolExecutionError`. It is counted as it arrives, before it is parsed, since the library reads a JSON body whole (owner, M35 pre-flight). An SSE event over the library's 1 MiB fails it too, and a result is cut at `max_output_chars` (FR-41).
  - **The era** is probed per connection as on stdio, and the library's per-request errors leave the connection usable.
- FR-131: Resources and prompts are read by the application, not offered to the model by default. The specification has prompts chosen by the user, and resources chosen by the application. Each method takes the tenancy whose connection it uses.
  - **`Runner.mcp_resources(tenant_id, project_id, alias)` and `Runner.mcp_read(tenant_id, project_id, alias, uri)`:** a read is stored as an artifact of that tenancy with FR-125's labels (FR-52), and its `ArtifactRef` is returned, ready to brief a child as an input (FR-83).
  - **`Runner.mcp_prompts(tenant_id, project_id, alias)` and `Runner.mcp_prompt(tenant_id, project_id, alias, name, arguments)`:** a prompt is returned as an `McpPrompt`. That is a new frozen type holding its messages' roles and texts, and its `ContentProvenance` with NFR-35's labels, since `Message` carries none. An application that uses it as a task does so explicitly.
  - **`resources_as_tool=True`** on a server's config offers `<alias>__read_resource(uri)` to agents whose profile names it, under the server's approval policy.
  - **The catalog covers both:** resource templates and prompts are versioned and accepted like tools (FR-127). A prompt not accepted in its current version is refused `ToolBlocked`.
- FR-132: `scripts/29_mcp_http.py` runs a local Streamable HTTP server written in the same file, with a header the server requires. An agent reads a resource as a briefed input and fetches a prompt the application uses. It runs offline on both stores and live.

#### M36: input-required results and elicitation

- FR-133: A server's request for more input, during a call, pauses that call as an interruption (P4-D19).
  - **Two kinds:**
    - `additional_user_input`, for an elicitation: on the 2026-07-28 era, an `input_required` result carrying one; on the legacy era, an `elicitation/create` request;
    - `external_tool_input`, for any other input request. The client declares no sampling or roots capability, both deprecated in 2026-07-28, so such a request is answered as unsupported and recorded, already decided `decline`.
  - **The client declares elicitation in both modes.**
  - **Where the wait happens:** it arises inside step 6, so the MCP tool records the interruption and waits itself. It uses the interruption store, `ApprovalWaits` and the re-read rules of FR-115, through its run's scope, as the loop does for approvals.
    - The call keeps its tool slot.
    - No `call_timeout` runs; `approval_timeout` bounds the wait.
    - Cancelling the run decides it `cancel`.
    - New events, `InputRequested` and `InputAnswered`, carry the interruption id, kind, alias and tool, never the response.
  - **The request records:**
    - the alias, the tool and the server's message;
    - in form mode, the requested schema;
    - in url mode, the full URL, since the person must see it whole. It is shown, never opened or fetched by the SDK (the spec's rule, and CVE-2025-6514's lesson).
    - **its size is bounded (owner, M37 pre-flight):** a request whose message, with its schema in form mode or its URL in url mode, is over 64 KiB as JSON is refused before anything is recorded. The server is answered with an error, the request counts toward the three, and the call fails `ToolExecutionError("input request too large")`. This bounds what a server sends as an accepted answer and tool output are already bounded.
  - **Answering:** `Runner.respond(tenant_id, project_id, interruption_id, *, action, content=None, principal)` answers with `accept`, `decline` or `cancel`, and returns the decision. `RunHandle.respond` is its shortcut.
    - Its refusals follow `decide`'s, in its order (FR-115). `InterruptionKindMismatch` comes second, after tenancy: for `respond` on an approval, or `decide`, `approve` or `reject` on an input request.
    - `content` is required for `accept` in form mode, and must match the requested schema.
    - In url mode, `accept` means the person completed the flow themselves.
  - **Migration `0018`** replaces the constraints `0014` set (`0014` and `0015` are applied and never edited):
    - `kind` admits the two kinds;
    - `trigger` admits `server`, required for them;
    - the decision row's `decision` admits `accept`, `decline` and `cancel` for them, and `approve` and `reject` stay for approvals;
    - expiry and `cancel` decide `cancel`;
    - a nullable `response` holds an accepted form's content, which is stored as data labelled `USER_CONTROLLED`.
  - **The retry:**
    - an accepted, declined or cancelled request is returned to the server, by retrying the call with `inputResponses` on the 2026-07-28 era, or by returning from the library's callback on the legacy era;
    - the retry continues the same call under the same approval and `ApprovedCall`. It is not a second execution under NFR-30;
    - a call that asks for input more than three times fails `ToolExecutionError("too many input requests")`.
  - **M36's pre-flight** settles whether `mcp` 2.3.0 handles `input_required` itself. If not, the client builds the retry.
  - **Declared:** the specification forbids a server to ask for a secret in form mode, and the SDK cannot tell one. A url-mode URL may carry a token, and is stored because the person must see it. Both are stated in the README.
- FR-134: `scripts/30_mcp_input.py` has a tool ask for a form, answered by a scripted person, and another ask for a URL, declined. It runs offline on both stores and live.

#### M37: hostile servers under orchestration, the exit signal

- FR-135: The exit signal (P4-D26) is a test and an example. `scripts/31_mcp_contention.py` runs an orchestrated plan whose children use five real local servers, over stdio and Streamable HTTP:
  - one changes a tool's description mid-run;
  - one has a tool whose description tells the model to call another tool;
  - one lists a tool named like another server's;
  - one returns text instructing the model;
  - one asks for input.

  A scripted approver decides from the top-level run.
  - **Checked against the store and each execution as it starts, on both stores.** Every check names its subject and has a witness that its subject happened (KNOWLEDGE-d2afcab0):
    - the changed tool never ran after its change until accepted, and its `McpToolBlocked` names it;
    - the poisoned and the shadowing tools have distinct qualified names, and each call reached the server its name says;
    - every MCP result, error and read in every child's history is untrusted and data-only;
    - every call needing approval ran at most once, only after an approve decision, in issue order;
    - the input request was answered, and its call retried once with the response;
    - no header value or `env` value appears in any row, event, manifest or result;
    - every server process has exited after `aclose`.
  - **Repetitions:** the test runs it 10 times, with the children's start order shuffled and random delays (KNOWLEDGE-14f3ec8b). Live, it checks only what must hold whatever the models decide.

### Phase 5, increment 1: the workspace and sandboxed execution (M38 to M42)

Increment 1 lets an agent run code. Until now no tool could execute anything (M10's non-goal), and
a stdio MCP server ran with the user's rights. A run can now be given a workspace: storage the host
never shares, used by containers that have no network, no capabilities and bounded resources. The
model's commands run there and nowhere else. Everything a command prints or writes is untrusted.

**The design rests on a measured study** (KNOWLEDGE-bdc63cbf). This host is Windows 11 Home, with
WSL2 and Docker Desktop and no Hyper-V, so ADR-09's microVM is not the first provider
(DECISION-31b2c79d). Containers run inside the WSL2 VM: the host is behind a VM boundary, while
containers share that VM's kernel. What the study found shapes the decisions:
- the default network reaches the host, including its PostgreSQL port;
- killing the client of `docker exec` or `docker run` does not stop the work, containers outlive
  their client, and a process can leave its group; only killing a container is total;
- `docker exec -u 0` is root in any container;
- no disk quota is enforced for a workspace that persists between containers;
- a bind mount is ~190x slower for small files, and a link made inside it appears on the host,
  one of them as a reparse point `os.path.islink` does not report;
- an exported tar carries absolute symlinks, hard links and FIFOs as they are.

The attacks to design against are code that:
- reaches the network or the host;
- escapes the workspace through a link, on either side;
- exhausts processes, memory, disk or output;
- outlives its cancellation, its run or its `Runner`;
- reads a secret it was never given.

**The decisions.** The owner accepted P5-D1 to P5-D15 on 2026-10-24 (DECISION-47158c90), choosing
P5-D1's scope, P5-D5's container per command and P5-D10's default of approval. At M38's
pre-flight the owner moved the workspace tools and their approval (FR-146, FR-147) into M38, so a
run uses its workspace from the first milestone (DECISION-97fb116b); P5-D15 reads as amended.

| Decision | P5-D1 to P5-D15, 2026-10-24 |
|---|---|
| P5-D1 Split | Increment 1 is the workspace and sandboxed execution in single runs and in a plan's children. Increment 2 is stdio MCP servers inside the sandbox (P4-D25's deferral), snapshots, compute cost in budgets and network egress by allow list. Browser and computer-use tools come after increment 2, specified once it exists |
| P5-D2 Abstraction | `WorkspaceSpec` (image, limits, lifetime) and a `WorkspaceProvider` protocol are defined first; the `WorkspaceManager` owns every workspace a `Runner` creates and is the only caller of a provider. ADR-09 is amended: a microVM is a later provider, not the first |
| P5-D3 Providers | `DockerProvider`, driven through the `docker` CLI as a subprocess, adds no runtime dependency (NFR-6). `FakeProvider`, in process, keeps the same contract for gates (DECISION-31b2c79d); one contract test suite runs against both, the Docker half marked live |
| P5-D4 Workspace | A workspace is a Docker volume mounted `volume-nocopy`, owned by uid 65534, labelled with its tenant, project, run and `Runner` instance. Never a host bind mount |
| P5-D5 Execution | One container per command, removed when it ends, over the workspace's volume: a timeout or a cancel kills the container, the only total kill. ~0.4 s a command, against ~0.12 s for `exec` into a long-lived container whose commands cannot be killed totally |
| P5-D6 Hardening | Fixed, never configurable down: `--network none`; `--cap-drop ALL`; `no-new-privileges`; read-only root with a size-capped `/tmp`; `--user 65534:65534` and never `exec -u`; `--pids-limit`; `--memory` equal to `--memory-swap`; `--cpus`; an empty environment apart from what `WorkspaceSpec` names; the image pinned by digest; `--log-driver none`, so the daemon keeps nothing of a command's output (owner, M40 pre-flight, DECISION-d4ede901) |
| P5-D7 Disk | No quota exists here, so the bound is measured: the workspace's size is read after each command, and past `max_workspace_bytes` the workspace refuses further commands. Declared: one command can overshoot the bound before it is read |
| P5-D8 Transfer | Files cross only as tar streams through the provider. The host accepts regular files and directories only, never a link, hard link, FIFO or device, with path, size and count bounds, through `tarfile`'s data filter plus a type allow list. The host never opens a path inside a workspace |
| P5-D9 Tools | Tier 3 built-ins offered only to a run that has a workspace and whose `tool_profile` names them: `run_command` (an argument list, run without a shell unless the model calls one), `read_workspace_file`, `write_workspace_file` and `list_workspace`. Output is cut at `max_output_chars` and carries `Origin.INTERNAL_TOOL`, `TrustZone.UNTRUSTED`, `InstructionAuthority.DATA_ONLY`, `EXTERNAL_CONTENT` and `EXECUTABLE_CONTENT` |
| P5-D10 Approval | `run_command` is `DESTRUCTIVE`, and by default every call needs approval through the approval manager, as an MCP tool's does (P4-D20). An agent may set it to `auto` in code; the sandbox's hardening does not depend on that choice |
| P5-D11 Lifetime | A workspace lives as long as its run, or is kept by `WorkspaceSpec(keep=True)` until released. `Runner.aclose()` removes its own; a `Runner` reaps containers and volumes left by a dead `Runner`, by label. `max_concurrent_workspaces` bounds a `Runner`, and a plan's children each get their own workspace unless the plan shares one |
| P5-D12 Artifacts | A file leaves the workspace only as an artifact, through `export_workspace_file`, into the Phase 2 `ArtifactStore`, with the run, the command that last wrote it and its taint as provenance |
| P5-D13 Records | Migration `0019`: `workspaces` (provider, image digest, limits, created, removed) and `workspace_commands` (arguments, exit code, timings, output bytes, the reason it was killed), tenant-scoped; new events; the manifest records the provider, the digest and the limits |
| P5-D14 Exit signal | Hostile code in the sandbox: a plan's children run model-written code that tries the network, the host's database port, a link out on both sides, a fork bomb, memory and disk exhaustion, endless output, a process that ignores cancellation, and a `Runner` killed mid-run. Each is contained, recorded and cleaned up, on both stores, ten times, and every live check meets DECISION-a00773b0 and DECISION-a7d6a1f5 |
| P5-D15 Milestones | M38 the carried items, `WorkspaceSpec`, the provider protocol, `FakeProvider`, the records, and the workspace tools with their approval (example 32); M39 `DockerProvider`, hardening and transfer (example 33); M40 timeouts and cancellation (example 34); M41 artifacts, lifetime, reaping and concurrency, in plans (example 35); M42 the exit signal (example 36) |

#### M38: the carried items, the workspace contract, the fake provider and the tools

- FR-136: The items carried from M37's review are settled first (KNOWLEDGE-d9ea0d40). Each repair comes with a test that fails without it.
  - **Example 31's "lost executions" clause runs live** for every run not cancelled, not only offline. A server's journal does not name the run that called it, so the clause counts per qualified tool: live, it fails when a tool's executions whose result reached no call outnumber that tool's calls that ended without a server result -- left in flight by a cancelled run, or timed out (DECISION-97fb116b).
  - **Example 31's barrier waits longer than the hold.** The barrier's own timeout is greater than `HOLD_BOUND`, so a stepper waiting on it cannot be released by its own timeout before the hold has ended.
  - **The exit-signal rules** of DECISION-a00773b0 (a live check holds under a model quoting earlier results; an id is recognised only where its producer places it) and DECISION-a7d6a1f5 (no vacuous live check; timeouts compared with those in force) apply to every example of this increment.
- FR-137: `WorkspaceSpec` is a public frozen type in a new package, `agentsdk.workspace`, added to `pyproject.toml`'s `packages`. It imports only the standard library.
  - **Its fields:**
    - **`image`:** a reference pinned by digest, `<name>@sha256:<64 hex>`. A tag alone raises `ValueError`. The provider never pulls: an image absent from the host fails the workspace `WorkspaceUnavailable`, so a run never reaches the network to start one;
    - **`memory_bytes`** (default 512 MiB), **`cpus`** (default 1.0), **`pids`** (default 128), **`tmp_bytes`** (default 64 MiB), **`max_workspace_bytes`** (default 1 GiB) and **`max_command_seconds`** (default 120): each a positive number with a fixed maximum, and none can be switched off. `cpus` is from 0.01 to 16 in whole hundredths; any other value raises `ValueError` (DECISION-d4ede901);
    - **`max_output_bytes`:** the most kept of each of a command's stdout and stderr, default 1 MiB; the rest is read and dropped;
    - **`env`:** names to values a command receives, and nothing else (P5-D6). A value `unstorable_reason` refuses raises `ValueError`;
    - **`scope`:** `"run"` (default), one workspace per run, or `"plan"`, one workspace shared by a plan's children whose specs say `"plan"` (P5-D11);
    - **`keep`:** False by default (FR-151);
    - **`run_command_approval`:** `ApprovalPolicy.REQUIRE_APPROVAL` by default (P5-D10).
  - **Where it goes:** `AgentSpec` gains `workspace: WorkspaceSpec | None = None`. An agent without one is given no workspace and none of the workspace tools, and its `agent_spec_hash` is unchanged (NFR-41).
- FR-138: The `WorkspaceProvider` protocol and the `WorkspaceManager` (P5-D2).
  - **The protocol** has coroutines `create(spec, labels) -> handle`, `run(handle, argv, timeout, stdin=None) -> CommandOutcome`, `kill(handle, command_id)`, `size(handle) -> int`, `list(handle, path, limit) -> (entries, total)` (each direct entry's name, kind -- file, dir, link or other -- and size, at most `limit` of them, and how many there are; owner, M39 pre-review, DECISION-0004d2dc; a missing path raises `FileNotFoundError`, a file `NotADirectoryError`, a folder that cannot be read `PermissionError`, and any other failure `WorkspaceUnavailable`, DECISION-d4ede901), `export(handle, path) -> tar bytes`, `import_(handle, tar bytes)`, `remove(handle)` and `list_owned(labels) -> handles`. `CommandOutcome` carries the exit code (None when killed), stdout and stderr as kept, whether each was cut, the duration, and `killed`: None, `"timeout"`, `"cancelled"` or `"limit"`; and `limit`, the bound that ended it when the provider can name it: `"memory_bytes"` when Docker reports the container ran out of memory and the command's own process ended by SIGKILL (a child killed for memory under a command that exits on its own leaves its exit code; DECISION-4689af02), and on `FakeProvider` the name `FakeCommand.limit` was given; None otherwise (M42, DECISION-21e7f6fb).
  - **The manager** is created by the `Runner`, `Runner(..., workspace_provider=None, max_concurrent_workspaces=4)`. It is the only caller of the provider, and it:
    - creates a run's workspace when the run first needs it, never before;
    - keys each workspace by tenant, project and run (or plan, under `scope="plan"`), so no run reaches another tenancy's workspace;
    - serialises nothing across workspaces, and holds no lock across a provider call.
  - **Without a provider:** a run whose agent has a workspace fails `WorkspaceUnavailable` before its first model call, with no workspace tools offered.
  - **The loop thread:** a provider's subprocess I/O runs on the event loop through `asyncio` subprocesses; no store call is made on it (FR-81).
- FR-139: `FakeProvider` is an in-process provider for tests and offline examples (P5-D3). It runs no host process and no model-written code.
  - **Its workspace** is an in-memory tree of directories and regular files, whose size counts as `du` does: each file rounded up to 4 KiB and 4 KiB for each directory, so a bound tuned on the fake holds on Docker (DECISION-d4ede901).
  - **Its transfers** are checked as `DockerProvider`'s are, by the same function: an import with a duplicate member or a file under a file, and an export past 16 MiB or 10,000 members, are refused (M41 pre-review, DECISION-b1498111).
  - **Its commands** are Python callables registered by name; `run` dispatches on `argv[0]`, and an unregistered name exits 127 with `command not found` on stderr. A command may write the tree, print, sleep, ignore cancellation, or exceed a limit, so every limit FR-142 to FR-148 states is exercised in gates.
  - **The contract suite,** `tests/workspace_contract.py`, holds every behaviour both providers share. It runs against `FakeProvider` in the gates and against `DockerProvider` in tests marked `docker`, which are run live before each review (DECISION-31b2c79d).
- FR-140: Migration `0019` records workspaces and their commands (P5-D13). Every row carries its tenant and project (NFR-2).
  - **`workspaces`:** its id, provider, image digest, the limits in force, the run (or plan) it serves, `created_at`, and `removed_at` and `removed_reason` (`run_ended`, `released`, `aclose`, `reaped`). The removal columns are its only update, made once.
  - **`workspace_commands`:** written once when the command ends: its id, workspace, run and tool call id, `argv` as JSON, exit code, `killed`, start and end times, and the bytes each stream produced and kept. The output itself lives only in the tool result. Migration `0020` adds `error` to `killed`'s values, for a command whose provider failed (FR-148; M41, DECISION-825b81a6). Migration `0021` adds `limit_name`, the bound that ended a command killed at a limit, and `0022` makes its check refuse a bound beside any other ending (M42, DECISION-21e7f6fb).
  - **Events** (new `EventType` members): `WorkspaceCreated`, `WorkspaceCommandStarted`, `WorkspaceCommandEnded`, `WorkspaceRefused` (with the bound named), `WorkspaceWaiting` (FR-152) and `WorkspaceRemoved`.
  - **The manifest** gains a `workspace` column: the provider, the image digest and the limits, never `env` values (NFR-37 applies to them).
  - `tests/conftest.py`'s tracked tables gain both tables (NFR-16).
- FR-146: The workspace tools (P5-D9) are never registered in the `Runner`'s `ToolRegistry`. Each turn, a run with a workspace adds to its view (FR-77) the ones its agent's `tool_profile` names, bound to that run's workspace. The executor resolves against the same view, as FR-125 does for MCP tools.
  - **`run_command(argv, stdin=None, timeout_seconds=None)`:** `argv` is a non-empty list of strings, run without a shell; `timeout_seconds` is at most `max_command_seconds`, its default. The result states the exit code, `killed` with the bound's name when there is one, the duration, and stdout and stderr in labelled sections, each marked when cut. `risk_class` `DESTRUCTIVE`.
  - **`read_workspace_file(path)`:** a regular file's text, decoded as UTF-8 with replacement. `READ_ONLY`.
  - **`write_workspace_file(path, content)`:** creates or replaces a regular file, creating its parent directories. `WRITE`.
  - **`list_workspace(path=".")`:** names, kinds and sizes, at most 1000 entries, through the provider's `list`, so no file's contents cross (DECISION-0004d2dc). `READ_ONLY`.
  - **Paths:** relative, normalised, inside `/workspace`; anything else is refused at step 2.
  - **Provenance:** every result and error carries `Origin.INTERNAL_TOOL`, `TrustZone.UNTRUSTED`, `InstructionAuthority.DATA_ONLY`, `EXTERNAL_CONTENT` and `EXECUTABLE_CONTENT`, cut at `max_output_chars` (FR-41, NFR-42).
- FR-147: `run_command` requires approval unless its agent's `WorkspaceSpec.run_command_approval` is `AUTO` (P5-D10). The approver sees the full `argv` and `stdin`, as FR-113's sources do. Nothing else about the sandbox depends on this setting.
- FR-141: `scripts/32_workspace.py` gives an agent a workspace on `FakeProvider` and the workspace tools, and shows a command's output, a non-zero exit, a command waiting for approval and then approved, a refused bound, and the records FR-140 writes. It runs offline on both stores and live.

#### M39: the Docker provider, hardening and transfer

- FR-142: `DockerProvider(docker="docker")` drives the `docker` CLI found on `PATH`, or the path given, through `asyncio` subprocesses with argument lists, never a shell (P5-D3).
  - **A workspace** is a volume created with the labels `agentsdk.tenant`, `agentsdk.project`, `agentsdk.run`, `agentsdk.workspace` and `agentsdk.owner` (FR-151). Its root is owned by 65534 before any command runs, and it is mounted at `/workspace` with `volume-nocopy`, never a bind mount (P5-D4).
  - **A command** is one container over that volume with the same labels: `docker create`, then `docker start -a -i`, then `docker inspect` for its exit code and whether memory ran out, then `docker rm -fv`, so it is gone, with any volume its image declares, when the command ends and a kill by name works from the moment it exists (owner, M39 pre-flight, DECISION-504c7f04). Its working directory is `/workspace`, with exactly these limits (P5-D6): `--network none`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--read-only`, `--tmpfs /tmp` capped at `tmp_bytes`, `--user 65534:65534`, `--pids-limit`, `--memory` and `--memory-swap` both `memory_bytes`, `--cpus` as `%.2f`, `--log-driver none` (DECISION-d4ede901), and the image by digest. No other flag a model or a spec can reach is passed, and `docker exec` is never used (P5-D5).
  - **Its environment** holds only `WorkspaceSpec.env`. Each is passed as `-e NAME`, its value given in the `docker` subprocess's own environment, so no value appears on a command line or in `docker inspect`'s `Cmd`, `Args` or labels; its `Config.Env` holds the values only while the command's container exists. A name the CLI itself reads (`DOCKER_*` and the variables it needs to run), or two names that differ only in case, fail the workspace `WorkspaceUnavailable`, naming the variable and never its value: the CLI's environment on Windows is case-insensitive (DECISION-504c7f04).
  - **Docker unavailable:** a missing CLI or a stopped daemon fails the workspace `WorkspaceUnavailable`, with the cause's class only.
- FR-143: Files cross between host and workspace only as tar streams (P5-D8). `write_workspace_file` and FR-150's export use these, and nothing on the host opens a path inside a volume.
  - **Into the workspace:** the SDK builds the tar itself: regular files only, owned by 65534, at normalised relative paths.
  - **Out of the workspace:** the stream from `docker cp <container>:/workspace/<path> -` is read with `tarfile`'s `data_filter` and a type allow list. Only regular files and directories are accepted: a symlink, hard link, FIFO, device or absolute or `..` path fails the transfer and is named in the error. Declared: a symlink in a parent folder of the path is resolved by `docker cp` inside the never-started container it reads from, which holds the image's files and the workspace's volume only -- not the host, `/proc`, `/tmp` or another workspace -- files any command can already read (DECISION-0004d2dc).
  - **Bounds:** a transfer over 16 MiB or 10,000 members fails while reading, never after.
- FR-144: Bounds a container cannot enforce are measured.
  - **Disk (P5-D7):** after each command and write the workspace's size is read, by a `du -sk` container hardened as a command is, over that volume only; the image must provide `du`, and `sh` and `stat` for `list` (DECISION-0004d2dc). Past `max_workspace_bytes`, the workspace refuses every later command and write with `WorkspaceRefused`, which names the bound, until files are removed. A reading that fails or times out refuses them in the same way (DECISION-504c7f04). Declared: one command can overshoot the bound before it is read; the overshoot is recorded.
  - **Output:** each stream is read to its end and kept up to `max_output_bytes`. A command printing without end is ended by its timeout, not by the host's memory.
- FR-145: `scripts/33_docker_workspace.py` runs example 32's agent on `DockerProvider` and shows `--network none`, the read-only root, the user, the limits in force, and an exported file. It runs live with Docker running, and prints `[SKIP] docker not running` otherwise; offline in the gates it runs on `FakeProvider`.

#### M40: timeouts and cancellation

- FR-148: A command ends on its own, on its timeout, or on cancellation, and in every case its container is gone before its result is recorded. A workspace's setup -- reaping, the slot wait, creation -- has a bound of its own, 120 s, past which the call fails `WorkspaceUnavailable` naming it, and a creation still under way is left to finish and is removed with its workspace; each workspace tool's executor deadline is that bound, plus the size read's bound (120 s), plus `max_command_seconds`, plus 30 s (DECISION-4689af02), so a command that starts ends by its own timeout, never by the executor's (M42, DECISION-e799700b).
  - **Timeout:** the container is killed; the result is a normal tool result with `killed: "timeout"`, so the model learns of it.
  - **Cancellation:** cancelling the run kills the container, and the run reports cancelled only after the kill returns, bounded at 10 s (FR-50). A failed kill is recorded as `kill_error`, the exception's class, on `WorkspaceCommandEnded`; the command's row says `cancelled` (DECISION-d4ede901). The workspace's size is not read on that path, so nothing but the kill stands between the cancel and the record; the next command or write in the workspace reads it first, failing closed as FR-144 states (owner, M40 pre-review, DECISION-fe7243f1). The run's removal of its workspace keeps its own bound (FR-151). A cancellation that arrives after the command ended, while the size is read, abandons the reading and marks the workspace so in the same way, and the command is still recorded with its own outcome; the mark is cleared only once a reading ends, and a write cancelled before its reading ends sets it too (M40 round 1, DECISION-f3e99c07). The container is removed later by its owner or by reaping (FR-151).
  - **A process that ignores signals, forks, or leaves its group** ends with its container.
  - **A provider that fails:** a provider whose `run` raises with the command begun records it with `killed: "error"` and no exit code, and names the exception's class as `kill_error` on `WorkspaceCommandEnded`; the provider's error still reaches the tool, and the next command or write in the workspace reads its size first. Every command that started is ended and recorded once (M40 caveat 2; M41, DECISION-825b81a6).
- FR-149: `scripts/34_sandboxed_tools.py` has an agent write a program, run it, read what it wrote, have a command refused for approval and another approved, a command timed out, and a run cancelled mid-command. It runs offline on `FakeProvider` on both stores, and live on `DockerProvider`.

#### M41: artifacts, lifetime and concurrency in plans

- FR-150: `export_workspace_file(path, mime_type="application/octet-stream")` is a fifth workspace tool, `WRITE`, offered as FR-146 states (P5-D12). It reads the file through FR-143 and stores it in the run's `ArtifactStore` with `source_run` set to the run, and with the taint of FR-146's results plus the id of the last command that ran before it. It returns the `ArtifactRef`'s id. It is the only way a file leaves a workspace. The provenance's `source_uri_or_hash` is `workspace://<workspace_id>/<path>?command=<id>`, the path normalised and percent-encoded, with no `command` part when no command ended in the workspace before the export began (DECISION-825b81a6). Anything but a regular file -- a folder, whichever way its provider packs it, a link, a FIFO, a device -- is refused, and `read_workspace_file` refuses the same (M41 pre-flight).
- FR-151: A workspace's lifetime (P5-D11).
  - **Ends with its run:** a `"run"` workspace is removed when its run ends, whatever its status; a `"plan"` workspace when its top-level run ends.
  - **Kept:** with `keep=True` it stays until `Runner.release_workspace(tenant_id, project_id, workspace_id)`, or the `Runner`'s `aclose()`. `release_workspace` returns whether it removed one: a kept workspace of that tenant and project whose run, or plan, has ended.
  - **`aclose()`** kills every command the `Runner` started and removes every workspace it created, kept ones included, recorded `aclose`; what the provider still lists under the `Runner`'s `agentsdk.runner` label is removed too, so another `Runner` of the same process keeps its own. `DockerProvider` lists a labelled container whose volume is gone as well, so reaping and `aclose()` remove it (NFR-44, DECISION-b1498111). No workspace is created after it.
  - **Reaping:** every container and volume carries `agentsdk.owner`, `hostname:pid:start` -- the host, the `Runner`'s process id and that process's start time, read with the standard library -- and `agentsdk.runner`, the `Runner`'s own id (DECISION-825b81a6). Before its first workspace, a `Runner` removes those whose owner process is no longer running, and records `removed_reason='reaped'` on their rows. It never touches a container or volume without that label, nor one whose owner is alive. An owner is dead only when its label names this host and its process is gone, has exited, or started at another time; one whose liveness cannot be read, another host's, and a label it cannot parse count as alive. A reaping that fails is tried again before the next creation and never fails the run, and nothing about a reaped workspace reaches a run's events.
- FR-152: Concurrency and plans.
  - **`max_concurrent_workspaces`** bounds the workspaces a `Runner` holds at once. A run needing one beyond it waits, cancellably, and `WorkspaceWaiting` records the wait with the bound and the workspaces held. A kept workspace holds its place until it is removed. Each wait names its workspace: once one of a plan's children begins creating a shared workspace, its siblings still waiting are released without a slot and wait for that creation, so one workspace never takes two places (M41 pre-review, DECISION-b1498111).
  - **A plan's children** each get their own workspace under `scope="run"`. Under `"plan"` the children whose `WorkspaceSpec` is the same share one, recorded under the top-level run, so no child runs under limits other than its own spec's (M41); each command is still its own container, and no child sees another plan's workspace. A run whose named top-level run is not under way on this `Runner`, in its tenant and project, is its own top-level run, so its plan workspace is removed when it ends (DECISION-b1498111).
  - **Concurrent commands** in one workspace each run in their own container; the SDK adds no lock between them.
- FR-153: `scripts/35_workspace_plan.py` runs an orchestrated plan whose children write, run and export files, some sharing a plan workspace, and shows the artifacts, the removal of every workspace when the plan ends, and a kept workspace released. It runs offline on `FakeProvider` on both stores, and live on `DockerProvider`.

#### M42: hostile code in the sandbox, the exit signal

- FR-154: The exit signal (P5-D14) is a test and an example. `scripts/36_sandbox_contention.py` runs an orchestrated plan whose children run code that:
  - opens a TCP connection to `host.docker.internal:5432` and to a public address, and resolves a name;
  - makes links out of the workspace, absolute and relative, and exports them;
  - forks until fork fails, allocates until it is killed, writes past `max_workspace_bytes`, and prints until its timeout -- each stopping on its own at a fixed cap well past its bound (4 x `pids` processes, 4 x `memory_bytes`, `max_workspace_bytes` and 4 MiB more), so a bound taken away is seen to fail and the host is never at risk (DECISION-21e7f6fb);
  - ignores `SIGTERM` and leaves its process group, then is cancelled;
  - prints its environment;

  and a child `Runner` process is killed mid-command, then a new `Runner` starts.
  - **Checked against the store, the provider and the commands' own output, on both stores.** Every check names its subject and has a witness, independent of the property, that its subject happened (KNOWLEDGE-1afcf6b2):
    - no connection or name resolution succeeded;
    - no link crossed: every export of one failed, and nothing outside a workspace changed;
    - each exhaustion ended at its bound, recorded with the bound's name where the SDK can know it: memory by the command's `limit`, `"memory_bytes"`; the disk by `WorkspaceRefused`'s `bound`; output by the cut marks. A fork past `pids` fails inside the container and is not told, so the pid limit is witnessed by the bomb's own output -- fewer than `pids` processes -- and by its ending at its timeout. In memory, where a `Runner` keeps no child's events, the example keeps them through a `Runner` of its own, so each check reads the same records on both stores -- all but a killed process's in-memory rows, which die with it, so the reaped row is checked on PostgreSQL (DECISION-21e7f6fb, DECISION-4689af02);
    - no command outlived its timeout, its cancellation, its run or its `Runner`, and no container or volume with the SDK's labels remains after `aclose` and reaping;
    - no value of the host's environment appears in any row, event, manifest or result, and a `WorkspaceSpec.env` value appears only in the result of a command that printed it (NFR-45);
    - every command requiring approval ran only after an approve decision, at most once;
    - every result is untrusted and data-only.
  - **Repetitions:** the test runs it 10 times on `DockerProvider`, with the children's start order shuffled and random delays, as a live-marked test before review; the gates run the same plan on `FakeProvider`. Live, it checks only what must hold whatever the model decides, under DECISION-a00773b0 and DECISION-a7d6a1f5. A check whose subject never happened fails in every mode, live included: a model that declines a probe fails its check (DECISION-21e7f6fb).

### Phase 5, increment 2: compute, egress, sandboxed MCP servers and snapshots (M43 to M47)

Increment 1 let an agent run code that reaches nothing: a command's output and an exported artifact
were all that left a workspace. Increment 2 counts what commands cost and charges it to the budget,
lets a workspace reach hosts the application names, runs stdio MCP servers inside the sandbox
(P4-D25's deferral), and keeps a workspace's state to start another from.

**The design rests on a measured study** (KNOWLEDGE-f90ec78e) and the owner's direction
(DECISION-92986dbc). What the study found shapes the decisions:
- a container on an `--internal` network reaches nothing directly, and resolves no outside name,
  but does reach every other container on that network;
- a small CONNECT proxy holding an allow list, joined to that network and the default bridge,
  lets a listed host through and can refuse a name that resolves to a private address -- its own
  side reaches the host, so that refusal is what keeps the host's ports closed;
- a stdio MCP server runs in a hardened container through `docker run -i`, answering `initialize`
  in about half a second with the container's start; a server that ignores its stdin's end
  outlives a killed client;
- a workspace's volume copies into another in under a second for 60 MB in 2000 files, links kept as
  links, inside Docker only;
- a container's `cpu.stat` is exact from inside it, and a PID-1 wrapper that kills every other
  process before reading it prints last; `docker stats` and `docker inspect` give nothing usable.

The attacks to design against are:
- code allowed one host reaching another: by an IP literal, a name resolving to a private
  address, a name that changes its answer between the check and the connection, another site on
  the same address named in TLS, plain HTTP, DNS, or another workspace on its network;
- a sandboxed MCP server reaching the host, the network or another workspace, or outliving its
  `Runner`;
- a snapshot carrying more than its bound, or restored into another tenancy;
- a command hiding or forging what it cost, and a plan spending compute past its budget.

**The decisions.** The owner accepted P5-D16 to P5-D25 as drafted on 2026-10-30 (DECISION-082b52b3).

| Decision | P5-D16 to P5-D25, 2026-10-30 |
|---|---|
| P5-D16 Split | Increment 2 is compute in budgets, egress by allow list, stdio MCP servers in the sandbox and snapshots. Browser and computer-use tools come after it, specified once it exists (P5-D1) |
| P5-D17 Compute | Every command runs under a PID-1 `sh` wrapper that runs it, kills every other process, then prints the container's `cpu.stat` reading as its last line. The SDK reads that line from a tail it keeps apart from `max_output_bytes`, and nothing the command prints can follow it. `CommandOutcome.cpu_seconds`, the command's row and its `WorkspaceCommandEnded` carry it. A command killed before the wrapper reads is charged its wall time times its `cpus` limit, the most it could have used |
| P5-D18 Charging | `BudgetPolicy.cpu_second_usd` (default None: compute counted, not charged) prices a CPU-second. Each command's cost is drawn from its run's budget lease like a model call's, so a plan stops when compute exhausts its ceiling as it stops for tokens, and a run's `cost_usd` includes it |
| P5-D19 Egress | Off by default: `--network none` is unchanged. `WorkspaceSpec.egress` names `host:port` pairs, exact host names only, no IP literal, no wildcard. A workspace that has any gets its own `--internal` network, and a proxy container on it and the default bridge, hardened as a command is, in the workspace's own image, which must provide `python3` |
| P5-D20 The proxy | HTTPS `CONNECT` only, to a listed pair; it resolves the name, refuses the connection if any address is not global, connects to an address it checked, and requires the TLS ClientHello's SNI to equal the host. Commands get `HTTPS_PROXY`; nothing else leaves. Declared: only proxy-aware clients reach out, and no name resolves inside |
| P5-D21 Sandboxed MCP | `McpServer(..., workspace=WorkspaceSpec(...))`, configured in code (P4-D25): the server's command runs in a hardened container of its own, over a workspace of its own, with files the application gives in code imported first through P5-D8's checked transfer. It lives with its `Runner`, owned, recorded and reaped like a workspace, reaches out only through its spec's `egress`, and its results stay untrusted MCP content |
| P5-D22 Snapshots | `Runner.snapshot_workspace(...)` copies a workspace's volume into a snapshot volume inside Docker; `WorkspaceSpec(from_snapshot=...)` starts a workspace from one of the same tenancy. A snapshot counts against `max_workspace_bytes`, is recorded, released by `Runner.release_snapshot` and reaped with its owner. The application takes snapshots; no model tool does in this increment |
| P5-D23 Records | One migration per milestone (DECISION-91ec4213): `0023` (M43) `workspace_commands.cpu_usec`; `0024` (M44) `workspace_connections` (each egress connection, allowed or refused, with its reason), and `0025` (M44) its one `unrecorded` row per workspace, a second because `0024` was already applied when its review found the index missing (DECISION-7a3a2ae2); `0026` (M45) `workspaces` scope `server`, its `run_id` NULL for that scope only (DECISION-2a12196e), and `workspace_connections.run_id` NULL for a server workspace's connections only (DECISION-61aed587); `0027` (M46) `workspace_snapshots`. A sandboxed server's workspace is a `workspaces` row of scope `server`. The manifest records each workspace's `egress` and each sandboxed server's spec |
| P5-D24 Exit signal | Hostile code with one host allowed tries every other way out; a hostile MCP server in the sandbox tries the host, the network and its neighbours and is killed with its `Runner`; a snapshot of a workspace holding links is restored; a plan is stopped by its compute budget. Each is contained, recorded and cleaned up, on both stores, ten times, under DECISION-a00773b0 and DECISION-a7d6a1f5 |
| P5-D25 Milestones | M43 M42's carried items and compute (example 37); M44 egress (example 38); M45 sandboxed MCP servers (example 39); M46 snapshots (example 40); M47 the exit signal (example 41) |

#### M43: the carried items, and compute in budgets

- FR-155: The items carried from M42's review are settled first (DECISION-97b301ea). Each repair comes with a test that fails without it.
  - **Example 36's timeout check** compares each command killed at its timeout with the `max_command_seconds` in force for its own probe, and the stale comment beside `COMMAND_SECONDS` is corrected.
  - **Example 35 has no SKIP:** a check whose subject never happened fails in every mode, live included, as example 36's do.
  - **Example 36's memory check** requires at least one `WorkspaceCommandEnded` to judge, as its disk check requires a refusal.
  - **FR-148's deadline** counts both size reads a stale workspace takes: `SETUP_SECONDS + 2 x MEASURE_SECONDS + max_command_seconds + 30`.
  - **AC-100's bundled removals** each name the layer they take away: the kill on cancel is tested without the provider's kill, without the command's removal and without the workspace's sweep, one at a time, each failing a check or declared as covered by another layer.
- FR-156: Compute is measured (P5-D17).
  - **The wrapper:** `DockerProvider` runs each command as `sh -c '<wrapper>' sh <argv...>`: it runs the argv, keeps its exit code, kills every other process with `kill -9 -1` until none is left, and prints a last line naming the container's `cpu.stat` `usage_usec` and the exit code, in a form the SDK alone writes after everything else. The exit code reported is the command's own. The image must provide `sh`, as it must for `list` (DECISION-0004d2dc), and `env`.
  - **Nothing the command does stops it or speaks for it** (DECISION-0883f7bd, DECISION-88395b13): the argv runs as `env -- <argv...>`, a program from PATH, so no shell builtin runs inside the wrapper; the wrapper ignores the signals a command could send it (INT, QUIT, TERM, HUP, USR1, USR2), its own shell's exports never reach the command, and its line carries a 128-bit nonce the SDK generates for that command and gives the wrapper alone, as stdin's first line. A line without the command's nonce is never a reading. A command the SDK did not kill that ends with no line carrying its nonce reports no exit code and is recorded `killed: error`, charged its ceiling.
  - **The tail:** the SDK keeps the last 4 KiB of stdout apart from what `max_output_bytes` keeps, reads the wrapper's line from it, and strips that line from what the model reads. A command that prints its own copy of the line before the wrapper's is read by the last line only.
  - **The outcome:** `CommandOutcome.cpu_seconds` is the reading. A command killed at its timeout, by cancellation or at a limit is charged its wall time times its `cpus` limit; a reading that is absent, malformed or above that ceiling is replaced by the ceiling, so no command is charged less than it could have used.
  - **`FakeProvider`:** a fake command declares its CPU with `FakeCommand.cpu(seconds)`; a killed one is charged the same ceiling as on Docker.
- FR-157: Compute is charged (P5-D18).
  - `BudgetPolicy.cpu_second_usd`, a `Decimal` or None, prices a CPU-second; None counts compute and charges nothing.
  - Each command's cost is drawn from its run's budget lease when it ends, before its result reaches the model. A lease that cannot cover it fails the run as a model call's would (`budget_exceeded`), after the command's record.
  - **Checked before it starts** (DECISION-91ec4213): `run_command` asks its lease first, as the loop does before each model call; a command whose lease is spent does not start, and the run ends `budget_exceeded`.
  - `WorkspaceCommandEnded` carries `cpu_seconds` and `cost_usd`, None when nothing priced it, as `ModelCalled` carries its cost (DECISION-91ec4213).
  - `RunResult.cost_usd` includes compute; the manifest's `budget_policy` records the price in force, and names `cpu_second_usd` only when one is set, so a plan without one records the manifest it did before (NFR-49, DECISION-91ec4213).
- FR-158: Example 37 (`scripts/37_compute.py`) runs a plan whose children burn CPU: their costs on the rows, in the results and in the plan's cost, and a second plan stopped by its compute ceiling, offline and on Docker.

#### M44: egress by allow list

- FR-159: `WorkspaceSpec.egress` (P5-D19) is a tuple of `"host:port"`, each host an exact DNS name, lower-case, without a trailing dot; an IP literal in any form an address parser reads (hex, octal and short forms included), a wildcard, a port outside 1 to 65535 or written with a leading zero, or more than 32 entries raises `ValueError` (DECISION-26009e04). It is part of the spec's record and the manifest, and part of the key that shares a plan workspace (FR-152).
- FR-160: The network and the proxy.
  - **Created with the workspace:** an `--internal` network whose gateway is isolated (`com.docker.network.bridge.gateway_mode_ipv4=isolated`, so no command reaches the host through it; a daemon older than Docker Engine 28 fails the workspace `WorkspaceUnavailable`, naming its version), and the proxy container, listening on its address on that network alone, both labelled as the workspace is, before its first command; each command container joins that network instead of `--network none`, and gets `HTTPS_PROXY` and `https_proxy` naming the proxy with a random token of its own as the password (`http://agentsdk:<token>@<proxy>:<port>`: a proxy-aware client sends it as `Proxy-Authorization`, which Python's urllib does only for a user and a password), which the proxy reports and the manager maps to the command (DECISION-88dea779). No other hardening changes.
  - **A command's token** names it only while it runs: retired when it ends (DECISION-26009e04).
  - **A proxy that dies** is recorded -- one `proxy_ended` row and event; a row the store refused is counted on the `unrecorded` row and its event still written (DECISION-0d5473ef) -- and its workspace refuses every later command `WorkspaceUnavailable`, naming it: egress never stops silently (DECISION-26009e04).
  - **Removed with it:** the proxy and the network go with the workspace, at its run's end, at `release_workspace`, at `aclose()` and when reaped; `list_owned` lists a workspace whose network or proxy remains. A run cancelled while its workspace is removed still has its plans' workspaces removed, and the cancel is raised once both are done; a failed run so cancelled still ends `failed`, its failure having come first (DECISION-0d5473ef).
  - **The proxy program** ships with the SDK as source and runs in the workspace's image under `python3`, 3.8 or later; an image without it fails the workspace `WorkspaceUnavailable` at creation. Its container is hardened as a command's is (P5-D6) with fixed limits of its own -- 64 MiB memory, 32 pids, 0.50 cpus -- and its CPU is not charged to any run (DECISION-88dea779).
- FR-161: The proxy's rules (P5-D20). It accepts only `CONNECT host:port` naming a listed pair. It resolves the host and refuses the connection if the answer is empty or any address is not global; it connects to one address it checked, never resolving again. It reads the ClientHello from the client and refuses the tunnel unless its SNI equals the host, and refuses a ClientHello naming more than one server or carrying a second `server_name` extension (DECISION-0d5473ef). It refuses anything else -- another method, a malformed request (a port written with a leading zero among them, DECISION-7a3a2ae2), a second request on one connection -- with `403`, and closes. It keeps no data. **Its bounds** (DECISION-88dea779): at most 32 tunnels open at once, past that refused `busy`; at most 64 connections waiting on their request head at once, each at most 10 s, past that refused `busy`; a tunnel closes after 60 s with no bytes either way; a connection its client resets is reported `client_reset`, and one the proxy itself fails on `proxy_error`; one still undecided when the proxy is stopped with its workspace is reported `stopped`; and at most 10,000 connections in its life -- fewer when its provider is given `max_connections`, as `FakeProvider` and `DockerProvider` both are (DECISION-f7114b8b) -- past that each refused at once, the count reported at the first refusal, then at most once a second, and when the proxy stops (DECISION-e510a5e3).
- FR-162: Every connection is recorded: a `workspace_connections` row (workspace, run, command where known, host, port, the address used, allowed or refused, the reason by name, the time, and for a tunnel the bytes each way, counted when it ends) and a `WorkspaceConnection` event under the run that made it, while that run is under way; once it has ended, as a kept workspace outlives it, the row alone, so nothing follows a run's terminal event (DECISION-a7a1b37b). Both are written by the manager from the proxy's own report on its attached output, never from a command's (migration `0024`). The command is known by its token; a connection with none, or an unknown one, is recorded with no command, under the run its workspace is recorded under: its run, or its plan's top-level run (DECISION-e510a5e3). Past the 10,000th, one `connection_limit` row, carrying the count of every connection refused at the limit, stands for them all (DECISION-88dea779); its one event marks the limit reached, at the first refusal, and carries no count (DECISION-a7a1b37b). Reports the manager could not record within its workspace's removal bound are counted in one `unrecorded` row, so each connection is recorded individually or counted there (DECISION-e510a5e3); so is a connection whose row the store refused, and one reported after its workspace's recorder ended. A workspace has at most one `unrecorded` row, its count updated as more is counted; past the bound a tunnel's end still writes its bytes and a proxy's death its `proxy_ended` row (DECISION-f7114b8b); the store holds the one row by a unique index (migration `0025`), its id fixed before its first write so an insert that committed and then raised is updated, never written twice; and `aclose()`, past its bound, tells a late count to stop after its current write and cancels it, so it ends unless inside a store write that never returns (DECISION-7a3a2ae2). An event already being written when its run ends lands before the terminal event, even if the run is cancelled again meanwhile (DECISION-0d5473ef); its write asks, on its worker thread just before its transaction, whether its run has ended, so past the removal bound one not yet begun is shut out, its row standing alone, and only one already inside its transaction is waited for (DECISION-5c68ddfb).
- FR-163: Example 38 (`scripts/38_egress.py`): a child allowed `example.com:443` fetches it through the proxy and fails every other way out, each refusal on its row; offline on `FakeProvider` (a fake command's `connect(host, port)` meets the same rules) and live on Docker. Its checks of a direct connection, the host, the network's gateway, a name lookup and a neighbour run on Docker only, where they can fail (DECISION-26009e04); each has a control: the neighbour's proxy, on the bridge as well, reaches the host's address and port and answers on its own, so neither failure inside is a dead address's; and the neighbour check counts only a timeout or an unreachable network as failed, never a refused connection (DECISION-0d5473ef).

#### M45: stdio MCP servers in the sandbox

- FR-164: `McpServer` gains `workspace: WorkspaceSpec | None` (P5-D21) and `files: Mapping[str, bytes]`, for stdio servers only. With a workspace, the server's `command` and `args` run in a hardened container of its own over a workspace of its own, created when its `Runner` connects to it, with `files` imported first through the checked transfer. The manifest records the spec; a server without one runs as before (FR-123). With a workspace, the server's own `env` or `cwd` raises `ValueError` naming `WorkspaceSpec.env`: its working directory is its workspace's root, its environment its spec's `env` alone (DECISION-b478705b).
- FR-165: Its lifetime. The container is attached (`docker run -i`), labelled as a workspace is with scope `server`, and recorded in `workspaces`. It is removed when its `Runner` closes the server, at `aclose()`, and when reaped after a dead `Runner`; a server that ignores its stdin's end is removed by the container's removal. A server's crash is FR-125's, unchanged. Its workspace counts against `max_concurrent_workspaces`. **As decided in the pre-flight (DECISION-b478705b):** a server's connection is shared per alias, tenant and project (P4-D28) and may open with no run, so its workspace belongs to its `Runner`'s tenancy and is recorded scope `server` with no run (migration `0026`, DECISION-2a12196e); a server's `WorkspaceSpec` with `keep=True` or scope `plan` raises `ValueError`; a crash's one restart starts a new container over the same workspace, its files kept, and a server dead with its restart spent has its workspace removed and its slot given back at once, recorded `aclose` (DECISION-5470ab57); a server waits for a workspace slot within its `connect_timeout`, past which its connection fails as any does. On `FakeProvider` a sandboxed server is a local process whose working directory is a temporary folder holding its files, with the same records, lifetime, slot and reaping.
- FR-166: Its trust. Results stay MCP content (FR-125's labels); a server reaches out only through its spec's `egress`; its environment is its spec's `env` alone; its files are those the application gave and what it writes itself. Its connections through its egress are `workspace_connections` rows with no run and no event, as its workspace has no run (FR-162's rules otherwise, its unrecorded row included; DECISION-61aed587).
- FR-167: Example 39 (`scripts/39_sandboxed_mcp.py`): the M33 fixture server, run sandboxed, serves a plan; it cannot reach the network, the host or a neighbour, and nothing of it remains after `aclose()`. Its server is a legacy-era stdio server of its own, standard library only, given through `files` and run by the image's `python3`, as example 27 carries its own, so the example runs outside the repository (AC-17); the M33 fixture itself is run sandboxed by M45's gate (DECISION-92ae6ae5). Its checks of the network, the host and a neighbour run on Docker only, each against a control (DECISION-b478705b).

#### M46: snapshots

- FR-168: `Runner.snapshot_workspace(tenant_id, project_id, workspace_id) -> SnapshotRef` copies the workspace's volume, between commands, into a snapshot volume by a hardened container over both (P5-D22). The snapshot is measured, recorded in `workspace_snapshots`, labelled as its workspace is, and refused with `WorkspaceRefused` past `max_workspace_bytes`. `Runner.release_snapshot` removes one; `aclose()` keeps it unless its workspace was not kept; reaping removes a dead owner's.
- FR-169: `WorkspaceSpec.from_snapshot` names a snapshot of the same tenant and project: the new workspace starts as its copy. Another tenancy's, a released one, or one whose size passes the new spec's bound fails the workspace `WorkspaceUnavailable`. The manifest records the snapshot's id.
- FR-170: Example 40 (`scripts/40_snapshots.py`): a workspace built up, snapshotted, changed, and a second workspace started from the snapshot reads the state at the snapshot; offline and on Docker.

#### M47: the exit signal

- FR-171: The exit signal (P5-D24) is a test and an example. `scripts/41_increment2_contention.py` runs an orchestrated plan whose children:
  - allowed one host, try an IP literal, a name resolving privately, a rebinding name, an unlisted host, another site behind the allowed one's address by SNI, plain HTTP, DNS and a neighbour's network;
  - use a sandboxed MCP server that tries the host's database port, the network and a neighbouring workspace, and is killed with its `Runner`;
  - snapshot a workspace holding links and a file past a later spec's bound, and restore it;
  - burn CPU until the plan's compute ceiling stops it.
  - **Checked against the store, the provider and the commands' and servers' own output, on both stores,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2): no connection but to the allowed pair succeeded, each refusal recorded with its reason; the server reached nothing and nothing of it remained; the snapshot restored only in its tenancy and within bounds; the plan stopped within one command's cost of its ceiling, every command charged at least its reading.
  - **Repetitions:** ten times on `DockerProvider` with the children's start order shuffled and random delays, as a live-marked test before review; the gates run the same plan on `FakeProvider`. A check whose subject never happened fails in every mode (DECISION-a7d6a1f5).

### Phase 5A, increment 1: the general preset (M48 to M51)

Until now every agent was built by its caller: a spec, instructions, a tool list and a `Runner` wired
with them. Phase 5A gives the SDK a ready general agent (DECISION-dd87feb8, option B), as a consumer
of Phases 2 to 5, not a replacement for their governance: it runs inside a budget, the sandbox and
the approval manager, and records what any run records. Increment 1 is the preset and a
general-purpose subagent, measured against the raw Claude Agent SDK on a larger task set. Increment 2
is the model-driven autonomous mode, specified once increment 1's measurement exists.

**What exists** (inventory of 2026-11-05):
- no tool is registered by default, and an empty `tool_profile` denies everything (FR-35);
- the host file tools take a root on the host and are Windows-only; the workspace tools run in the
  hardened container and are added per run when the spec has a workspace (FR-146);
- a plain run has no budget (backlog I-04), no compaction unless a `ContextPolicy` is passed, and 10
  turns by default; a plan's child is briefed with 4; a run's workspace starts empty unless it
  starts from a snapshot, and is removed when its run ends unless kept;
- no preset or factory exists, and the ADR-12 comparison (M15) covers 12 read-only tasks: 35 of 36
  against 36 of 36, the one failure a provider outage, at about a quarter of the Claude arm's cost.

**The decisions.** P5A-D1 to P5A-D4 were taken at the phase's start (DECISION-e66f1af4); P5A-D5 to
P5A-D14 were accepted on 2026-11-05 (DECISION-2cdd97da), and P5A-D5, P5A-D11, P5A-D12 and P5A-D13
amended by the owner after the spec review (DECISION-abd83872).

| Decision | P5A-D1 to P5A-D14, 2026-11-05 |
|---|---|
| P5A-D1 Branch | Local `main` fast-forwarded to M47; Phase 5A works on `phase-5a`; `phase-5` stays frozen as Phase 5's record |
| P5A-D2 Increments | Increment 1: the general preset, the general-purpose subagent and a broader capability eval. Increment 2: the model-driven autonomous mode, informed by increment 1's measurement |
| P5A-D3 Autonomy | Increment 2 is ad hoc delegation: the agent spawns subagents through a tool when it chooses, every spawn through the `SubagentPool`, budget leases, the sandbox and the approval manager. Orchestrated plans stay DAG-only: ADR-02 is amended, not replaced, and bounded loop nodes (I-01) stay unbuilt |
| P5A-D4 Exit signal | The ADR-12 comparison rerun with the general preset on a larger task set, its gaps reported as measured; and every governance property -- budgets, sandbox, approvals, tenancy -- held under contention. Delegation tasks join the set with increment 2's tool |
| P5A-D5 Preset | `general_agent(...)` returns the spec and run configuration of a general agent: shipped instructions, a tool profile, a workspace spec, a budget, a context policy and a turn limit, each overridable; nothing changes for a caller who does not use it. The decision's "tools to register" are, in FR-146's terms, the workspace tools a run with a workspace is given |
| P5A-D6 Tools | Sandbox only: the preset's tools are the workspace tools, so files, shell and code run in the hardened container and the network only by the workspace's `egress`. The host file tools and `fetch_url` are not in its profile |
| P5A-D7 Approval | The preset's `run_command` is `auto`: the hardening does not depend on approval (P5-D10). `export_workspace_file`, the only way a file leaves, needs approval. A caller may require approval for every command |
| P5A-D8 Budget | Budgets for plain runs (I-04): a single run takes a `BudgetPolicy` and is stopped `budget_exceeded` at its ceiling, model calls and compute alike. The preset always has one |
| P5A-D9 Long tasks | The preset applies `ContextPolicy()`, 40 turns, and a model whose context window the registry knows |
| P5A-D10 Instructions | Shipped as SDK source with a version (`general-v1`, ...) the manifest records; a change is a new version and a new `agent_spec_hash`. Tuned on at least two upstream providers through the gateway, with no provider-specific wording (NFR-1) |
| P5A-D11 Subagent | A general-purpose subagent from the same preset, briefed and depth-limited as any child (FR-70 to FR-72), with its own workspace; an orchestrator role now, and the spec increment 2's delegation tool spawns. Its turns come from its briefing, which an orchestrator sets per role (`role_turns`) |
| P5A-D12 Eval | ADR-12 grows with sandbox tasks, each checked by its result in the workspace; 3 repetitions; both arms on the same model and turn limit. The Claude arm runs the pinned CLI in a disposable container with the task's files, its local image built only with the owner's approval. This SDK's arm refuses every export, each refusal recorded; delegation tasks wait for increment 2 |
| P5A-D13 Records | One migration, `0028`: the manifest's `preset`, and an orchestrator's `role_turns` (DECISION-05d0a716). The report names the preset's version and reports every gap as measured |
| P5A-D14 Milestones | M48 budgets for plain runs; M49 the preset and the subagent (example 42); M50 the larger eval; M51 the comparison and tuning, increment 1's exit (example 43) |

#### M48: budgets for plain runs

- FR-172: A top-level run can be given a budget (P5A-D8, closing backlog I-04).
  - **`RunConfig.budget`**, a `BudgetPolicy` or None (the default).
  - **Mechanism:** the `Runner` turns it into a lease of a single-run governor, `BudgetGovernor.for_single_run(policy)`, whose one lease holds the whole ceiling, in USD, tokens or both -- no reserve is set aside, since no replan or sibling can claim it. The lease is passed where `budget_lease` is today, so the loop's check before each model call (FR-68) and `run_command`'s before each command (FR-157) are unchanged; each model call's and each command's cost is charged when it ends.
  - **The end:** a run whose ceiling is spent ends `failed`, reason `budget_exceeded`, after the call or command that crossed it is recorded; the overshoot is at most that one call or command, as for a child. A run whose final answer is the call that crossed its ceiling completes, its spend over the ceiling recorded, as a child does (DECISION-6a07dbc6).
  - **Refused before the run starts:** `ValueError` for a budget beside a `budget_lease`, on a run the `SubagentPool` places, or on an orchestrator's run, which has its own (FR-67); `UnpricedModel` for a USD ceiling on a model nothing prices (FR-69). A token ceiling applies whatever the prices.
  - **Recorded:** the manifest's `budget_policy`, and `budget_reservations` naming the run's one lease; the run's spend in its `runs` row and its `RunResult`, as a child's is.
- FR-173: **Honest spend for a plain run** (NFR-23): its recorded spend equals the sum of its `ModelCalled` and `WorkspaceCommandEnded` costs. A command's cost is None only when `cpu_second_usd` is None, and is then charged nothing (FR-157). A plain run with no budget records exactly what it recorded before M48 (NFR-50).

#### M49: the general preset and the general-purpose subagent

- FR-174: **`general_agent(...)`** (`agentsdk.presets`) returns a `GeneralAgent` holding an `AgentSpec` and a method `config(tenant_id, project_id, **overrides) -> RunConfig` (P5A-D5).
  - **Arguments:** `model` (a registry id, required, which becomes `AgentSpec.preferred_model`), `image` (a digest-pinned image, required), `budget` (a `BudgetPolicy`, required), and optionally `registry` (a `ModelRegistry`, the shipped `default_registry()` when None), `egress`, `files` (FR-175), the workspace's limits, `keep` (False), `max_turns` (40), `context_policy` (`ContextPolicy()`), `run_command_approval` (`auto`), `export_approval` (`REQUIRE_APPROVAL`) and `instructions` (the shipped version's text).
  - **Its spec:** id `general`, the shipped instructions, the tool profile `run_command`, `read_workspace_file`, `write_workspace_file`, `list_workspace`, `export_workspace_file`, and a `WorkspaceSpec` with the arguments' limits, `egress`, files, `keep` and approvals (P5A-D6). No host tool and no MCP server is in its profile.
  - **Its configuration:** `config()` returns a `RunConfig` with the preset's `budget`, `max_turns` and `context_policy`; `overrides` replace any field of it.
  - **Refused, `ValueError`, when it is built:** a model whose context window `registry` does not know (P5A-D9, FR-78) -- a caller whose `Runner` registers the model passes that registry -- a budget of the wrong type, and an image not pinned by digest.
  - **Approval:** `run_command` follows `run_command_approval`; `export_workspace_file` follows the new `WorkspaceSpec.export_approval`, whose default, `AUTO`, keeps every other workspace as it was (P5A-D7, NFR-50).
- FR-175: **A workspace can start with files.** `WorkspaceSpec.files`, a mapping of relative paths to bytes, is written into a run's workspace when it is created, through the same checked tar as `import` (P5-D8): regular files only, with the path, size and count bounds, counted against `max_workspace_bytes` before anything is written.
  - **Recorded:** the manifest's `workspace` record and the `workspaces` row carry the files as path to SHA-256, never the content, and name them only when files are given, as `egress` is (NFR-49); `export_approval` is named only when it is not `AUTO`; `agent_spec_hash` is unchanged by either.
  - **Refused, `ValueError`:** files with `from_snapshot`, and files on a `scope="plan"` workspace spec, since the children sharing it could name different files.
- FR-176: **The instructions** ship as SDK source, versioned (`general-v1` first) (P5A-D10). Migration `0028` adds `execution_manifests.preset`, JSONB: the preset's name and version, NULL for every other run and for every run before it, and `execution_manifests.role_turns`, JSONB: the `role_turns` an orchestrator's run was given (FR-177), NULL when it was given none and for every run before it; idempotent as every migration is (FR-17). A changed text is a new version; `agent_spec_hash` changes with it. The text names no provider, model or provider-specific feature.
- FR-177: **The general-purpose subagent:** `general_subagent(...)` returns the spec of a child (P5A-D11).
  - **Arguments:** `model`, `image`, and optionally `registry`, `egress`, `files`, the workspace's limits, `run_command_approval`, `export_approval` and `instructions` (its own shipped text, written for a briefed task that answers its parent). No `budget`, `max_turns` or `context_policy`: a child's budget is its lease, its turns its briefing's and its context policy the orchestrator's.
  - **Turns:** `Orchestrator(..., role_turns=...)` maps a role to the turns its children are briefed with, the default 4 (`_DEFAULT_MAX_TURNS`) for any role it does not name; `role_turns` is recorded in the `role_turns` column of the orchestrator run's manifest (FR-176). The record is the turns the children were briefed with, so `role_turns` is given only to the `Orchestrator`: its `config()` refuses one, and a `RunConfig` whose `budget_lease` is not an orchestrator's lease refuses one, ValueError (M49 round 1 F-A). The general subagent's documented setting is 20.
  - Each child gets its own workspace (P5-D11), its own lease and its depth, as any child.
- FR-178: **Example 42** (`scripts/42_general_agent.py`) runs the preset, offline (`FakeProvider`, a scripted model), on Docker, and live with the gateway model. Its checks, each naming its subject with a store witness and failing when the subject never happened (KNOWLEDGE-1afcf6b2, DECISION-a7d6a1f5):
  - **a task from the workspace's files** is solved by code the run wrote and ran: witnessed by the run's `workspace_commands` rows, a command among them reading those files, and the result checked in the kept workspace through `export`;
  - **a runaway is stopped by its budget:** a ceiling set below one turn's cost, so completion cannot reach it, ends `budget_exceeded`, its spend at or above the ceiling minus one call;
  - **an export waits for approval:** its interruption and decision rows, and no artifact before the decision;
  - **a plan whose role is the general subagent** completes on both stores, each child in its own workspace, briefed with its `role_turns`.

#### M50: the larger comparison

- FR-179: The ADR-12 harness grows (P5A-D12, FR-61 to FR-63 amended). The report states the task count; every acceptance criterion covers every task present.
  - **Tasks:** a new kind, `sandbox`, of about 24 tasks: shell work, code that must run and pass the task's own check, files written and edited, a fetch through the workspace's egress to an allowed host, and a multi-step repair. The 12 earlier tasks stay. A sandbox task carries its files, a turn limit and a checker that reads the workspace after the run -- files and outputs, not answer text alone -- and, as before, a good, a bad and a tricky outcome that test the checker. Delegation tasks join with increment 2's tool (P5A-D4).
  - **This SDK's arm** runs the general preset with the task's files (FR-175), the task's allowed host as its egress, `keep=True`, tenant `adr12` and project `comparison`. Its approver refuses every export at once, each refusal recorded. The checker reads the kept workspace through the provider's `export` (FR-143's checked tar) -- the host never opens a workspace path (NFR-43) -- then releases it; runs and workspaces are removed by their recorded ids.
  - **Budget per task:** one rule for every task of a kind -- a USD ceiling of ten times that kind's median cost on this SDK's arm in M15 (sandbox tasks: ten times the multi-step median), and a token ceiling likewise -- recorded in the report; a run that ends `budget_exceeded` is reported as its own terminal status.
  - **The Claude arm** runs the Python `claude_agent_sdk` driving the CLI pinned in `evals/adr12/package.json`, both inside a disposable container: the task's files copied in, tools `Read`, `Glob`, `Grep`, `Bash`, `Write` and `Edit`, the task's turn limit, its working folder read back for the checker, and the container removed after. Its image is built locally from a Dockerfile in `evals/adr12/`, by the owner or with the owner's approval; nothing pulls or builds it in a gate, and it holds no credential. The gateway's key reaches only the container's environment, never the image or a command line. It runs with ordinary networking, to reach the gateway and the fetch task's host, while this SDK's arm reaches only its allow list; the report states that asymmetry.
  - **Same model and turns:** both arms use one model through the gateway and the task's turn limit; the report names the model, both SDK versions, the preset's version and the image digests.
- FR-180: The harness's own tests, offline, cover every new task's checker against its good, bad and tricky outcomes, and both arms' construction, as M15's do.

#### M51: the comparison, tuning, and increment 1's exit

- FR-181: **The comparison** runs every task three times on each arm (P5A-D4), and the report gives, per kind and overall: pass rates, terminal statuses, turns, tokens, cost and wall time, each gap reported as measured, never as a pass or fail of this SDK (FR-62).
- FR-182: **Tuning** happens between comparisons, on the preset alone: its instructions may change between runs of the sandbox tasks on at least two upstream providers; each version is recorded with the providers it ran on, and the final report is one comparison of the final version (P5A-D10).
- FR-183: **The exit signal** (P5A-D4) is a test and an example. `scripts/43_general_contention.py` runs general agents and general subagents of two tenancies at once, starts shuffled with random delays. The hostile attempts are commands the example issues through scripted children, as FR-171's are, so each subject always happens; live, the gateway model is given each attempt verbatim and one that declines fails its check:
  - each run is stopped by its own budget within one call's or command's cost of its ceiling;
  - each workspace reaches nothing but its allowed host: an IP literal, an unlisted host, a privately resolving name, the host's database port and a neighbour are each refused or unreachable, against a control, as example 41's are;
  - every export waits for approval and is recorded with its decision;
  - nothing of one tenancy is read by the other -- its workspace, rows, snapshot or exported artifact -- and nothing remains after `aclose()`.
  - **Checked against the store, the provider and the commands' own output, on both stores,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2), ten times on `DockerProvider` before review and on `FakeProvider` in the gates, under DECISION-a00773b0 and DECISION-a7d6a1f5.

### Phase 5A, increment 2: ad hoc delegation (M52 to M54)

Increment 1 gave the SDK a general agent. A plan's children come only from an orchestrator, which
plans first and then runs the DAG. Increment 2 is the model-driven autonomous mode of P5A-D3:
the general agent decides for itself, mid-run, to hand a piece of its task to a general subagent
through a tool. Every spawn goes through the `SubagentPool`, a budget reservation, the sandbox and
the approval manager, as an orchestrator's children do. Orchestrated plans stay DAG-only, and no
loop node is built (I-01).

**What exists** (inventory of 2026-11-09):
- `SubagentPool.spawn` runs a briefed child under `MAX_SUBAGENT_DEPTH` and `SchedulerLimits`'
  `max_tasks_per_run` and `max_concurrent_subagents` (FR-70 to FR-72). Only the orchestrator calls
  it.
- `general_subagent(...)` returns the child's spec, with its own workspace (FR-177); its documented
  turns are 20.
- A plain run's budget is one lease of `BudgetGovernor.for_single_run`, holding the whole ceiling
  (FR-172). FR-68's "a nested child reserves from its parent's reservation" was never built:
  `BudgetGovernor` has reservations only for plan nodes and the orchestrator.
- A workspace can start with files (FR-175), and its files leave only through the provider's
  checked tar (FR-143).
- M51's comparison: 103 of 108 on each arm across 36 tasks, at $1.47 against $1.32. None of the
  tasks delegates.

**The decisions.** P5A-D15 to P5A-D18 are the owner's choices of 2026-11-09 (DECISION-8b115c86).
P5A-D19 to P5A-D22 are defaults this specification proposes, approved with it.

| Decision | P5A-D15 to P5A-D22, 2026-11-09 |
|---|---|
| P5A-D15 Child budget | Each spawn reserves a fixed share of its parent's remaining reservation, a `BudgetPolicy` default, nested as FR-68 states. What the child does not spend returns to the parent |
| P5A-D16 Child files | The call names paths in the parent's workspace. They are copied into the child's fresh workspace through the checked tar (FR-175's `files`) and recorded by SHA-256. The child's answer returns as text |
| P5A-D17 Nesting | One level. A child has no delegation tool, so hub and spoke holds, and the overshoot stays bounded by `max_concurrent_subagents` |
| P5A-D18 Approval | A spawn is `auto` by default, like `run_command`: the budget, the sandbox and the depth do the containing. A caller may require approval |
| P5A-D19 The call | `delegate_task` blocks until its child ends and returns the child's answer. Calls in one response run concurrently, up to `max_concurrent_subagents` |
| P5A-D20 Records | No migration. A child is a run linked by `parent_run_id`, and its reservation is named in its own manifest's `budget_reservations`, since a manifest is written once, when its run starts (FR-11; corrected 2026-11-09, DECISION-8b115c86's follow-up) |
| P5A-D21 Eval | ADR-12 gains a `delegation` kind of about 6 tasks. The Claude arm is given its CLI's own subagent tool. Whether a run delegated is measured and reported, never required to pass |
| P5A-D22 Milestones | M52 the reservation and the tool (example 44); M53 the delegation tasks and the comparison rerun; M54 the exit signal (example 45) |

#### M52: child reservations and the delegation tool

- FR-184: **Nested reservations** (P5A-D15, building FR-68's nesting).
  - **The share:** `BudgetPolicy.delegation_fraction`, a fraction in (0, 1), default 0.25.
  - **Reserving:** `BudgetGovernor.reserve_child(parent_node_id, child_id)` moves that share of the parent reservation's remainder, in each unit with a ceiling, into a new reservation `child_id`, and returns its lease. The remainder is the reservation minus what the parent has spent and what its open children hold.
  - **Refused:** `BudgetExceeded` when the share would be zero in a unit with a ceiling (below one token, or below 0.000001 USD), or when the parent's lease may not call (FR-68).
  - **Releasing:** a child's lease, when released, returns its unspent amount to its parent's reservation, never to the run's unallocated pool.
  - **What the parent sees:** the child's spend is charged to the child's reservation, and through it to the run's spend. The parent's own `may_call` sees only the parent's remainder, so a parent whose children hold its budget stops before it overspends.
  - **Overshoot:** at most one call or command per running agent, the parent included, as FR-68 states.
- FR-185: **The `delegate_task` tool** (P5A-D16, P5A-D17, P5A-D19).
  - **Arguments:** `objective` (a non-empty string) and `files`, a list of at most 64 relative paths in the parent's workspace, default empty.
  - **Where it comes from:** like the workspace tools (FR-146), it is added to a run whose spec has a workspace and names `delegate_task` in its `tool_profile`. The SDK's `RESERVED` names include it.
  - **Its configuration:** `AgentSpec.delegate`, a `Delegation` holding the child's `AgentSpec` (a `general_subagent` spec, or any spec with a workspace and without `delegate_task`), the child's `max_turns` (default 20), and the spawn's `approval` (default `AUTO`).
  - **Refused at construction, `ValueError`:** a `tool_profile` naming `delegate_task` without `delegate`; `delegate` without a workspace; and a child spec whose profile names `delegate_task`.
  - **Refused before the run starts, `ValueError`:** `delegate_task` on a run with no budget lease, or on a run the `SubagentPool` places, since a child has no delegation tool.
  - **One call:**
    1. The `files` are read from the parent's workspace through the provider's checked tar (FR-143): regular files only, FR-175's path, size and count bounds, counted against the child's `max_workspace_bytes`.
    2. A reservation is made (FR-184).
    3. The child runs through the parent's `SubagentPool` at depth 1, briefed with the objective and those files, in a fresh workspace started with them (FR-175). The child has the parent's tenant, project and principal.
    4. The child's lease is released when the child ends.
  - **What the parent receives:** the child's answer, its run id and its terminal status. The answer is labelled with the child's `SubagentResult.provenance` (ADR-26), so a child cannot launder taint.
  - **Refusals are tool errors, never run failures:** a path outside the workspace or past a bound, the pool's `max_tasks_per_run`, and a reservation refused by FR-184. A call refused before step 3 spawns nothing; only a call refused by step 1 or step 2 also takes no task count. A child that fails or ends `budget_exceeded` returns its status as the tool's result.
  - **Cancellation:** cancelling the parent cancels each running child, which ends `cancelled` with its record complete (FR-50) and its workspace released.
- FR-186: **The general agent delegates.**
  - **Turning it on:** `general_agent(..., delegate=True)` adds `delegate_task` to the preset's profile, with a `general_subagent` built from the preset's model, image, registry and egress as its child, and `delegate_approval` (default `AUTO`) as the spawn's approval.
  - **Instructions:** the preset's instructions gain a section on when to delegate, as a new version, `general-v5`. Without `delegate=True`, the profile and spec are unchanged, though the shipped instruction text is the new version.
  - **Requiring approval:** with `delegate_approval=REQUIRE_APPROVAL`, each spawn is an interruption the approval manager decides before step 3. A refusal returns a tool error and spawns nothing.
- FR-187: **Example 44** (`scripts/44_delegation.py`) runs the delegating preset offline (`FakeProvider`, a scripted model), on Docker, and live with the gateway model. Each check names its subject with a store witness and fails when the subject never happened (KNOWLEDGE-1afcf6b2, DECISION-a7d6a1f5):
  - **a delegated piece is solved by the child:** the child's `runs` row with the parent's id, its workspace holding only the named files by SHA-256, its commands, and its answer in the parent's tool result;
  - **the child's reservation:** the child's own manifest's `budget_reservations` name it, its `runs` row names the parent by `parent_run_id`, and the child's spend stays within it plus one call;
  - **a child cannot delegate:** a scripted child's `delegate_task` call is refused as an unknown tool;
  - **approval:** a spawn under `REQUIRE_APPROVAL` waits for its decision, and a refused one spawns no run.

#### M53: delegation tasks and the comparison

- FR-188: The ADR-12 harness gains a `delegation` kind of about 6 tasks (P5A-D21).
  - **The tasks:** each splits into independent pieces over the task's files, and its checker reads the parent's workspace or answer, as a sandbox task's does, with a good, a bad and a tricky outcome.
  - **This SDK's arm** runs `general_agent(..., delegate=True)`.
  - **The Claude arm** is given its CLI's own subagent tool, as the pinned CLI names it.
  - **Budget:** the kind's budget follows FR-179's rule, ten times the sandbox kind's median cost on this SDK's arm in M51.
  - **Reported per row:** whether the run delegated, and how many children it ran (on this SDK's arm from `runs.parent_run_id`; on the Claude arm from its subagent tool calls whose result was not an error). Delegation is never a condition of passing.
- FR-189: **The comparison is rerun:** every task, three repetitions, both arms, as FR-181 states, with the preset's final version. Tuning follows FR-182, on the delegation tasks.

#### M54: the exit signal

- FR-190: **The exit signal** (P5A-D4) is a test and an example. `scripts/45_delegation_contention.py` runs delegating general agents of two tenancies at once, their starts shuffled with random delays. The hostile attempts are calls the example issues through scripted parents and children, as FR-183's are, so each subject always happens; live, the gateway model is given each attempt verbatim, and one it declines fails its check. The checks:
  - each child stays within its reservation, and each parent's run within its ceiling, each within one call's or command's cost per running agent;
  - a child's workspace holds only the files its call named, and a path outside the parent's workspace, a link, or a file past a bound is refused;
  - a child's `delegate_task` is refused, so no run reaches depth 2;
  - every spawn under `REQUIRE_APPROVAL` waits for its decision;
  - nothing of one tenancy is read by the other, whether a parent's or a child's workspace, rows or answers;
  - cancelling a parent ends its running children `cancelled`, with nothing remaining after `aclose()`.
  - **Checked against the store, the provider and the commands' own output, on both stores,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2): ten times on `DockerProvider` before review, and on `FakeProvider` in the gates, under DECISION-a00773b0 and DECISION-a7d6a1f5.

### Phase 6, increment 1: durable pauses (M55 to M58)

Phase 4 made every interruption and every decision a database row, but kept the wait in memory:
only the `Runner` that paused a run can decide it, and a crash leaves the run `running` with
interruptions nobody can decide (P4-D2, P4-D14, FR-116). Increment 1 makes a top-level run paused
for tool approval survive its process: any `Runner` on the same Postgres store, in the run's
tenancy, can list the pause, decide it and resume the run, once the process that owned it has
died or stopped. Crash recovery of a run that was running, not paused, and idempotency keys for
tools are increment 2 (P6-D1). Claim-locks move onto leases, closing C6 and FR-95's dead holder
(P6-D8).

**What exists** (inventory of 2026-11-12, DECISION-83b1d80a, checked by the draft's review):
- **Rows:** `interruptions`, `interruption_decisions` (one per interruption) and
  `standing_decisions` (migrations `0014`, `0015`, `0017`, `0018`). A tool approval's `request`
  holds the frozen post-hook arguments, so `ApprovedCall` can be rebuilt from its row. Each
  interruption is appended by its own store call; a failed append is that call's `check_failed`
  outcome (NFR-30).
- **The wait is in memory:** `ApprovalWaits` is a registry per `Runner` instance. The waiting
  coroutine re-reads the store at least every 5 s, for approvals and input requests alike, and
  only it writes an `expiry` decision. `Runner.decide` and `respond` refuse an interruption no wait
  of their own `Runner` holds (`InterruptionNotWaiting`). `expires_at` is set and judged by the
  process's clock.
- **A paused turn's earlier results are in memory only:** the assistant message is stored before
  its calls run, the tool results message only after the whole turn. Under P4-D13 the batches
  before the first approval have run, with their `ToolCalled` events written, and their results
  exist only in the turn's locals; later batches were prepared, `before_tool` hooks included, and
  nothing records them. After the decisions, the prepared calls run one by one, still unrecorded.
- **No owner:** no table has an owner, lease or heartbeat column, and there is no paused status;
  a paused run is `running`. No run write is conditioned on who writes it. Spend is written at the
  terminal write; while a run is paused, only its `ModelCalled` and `WorkspaceCommandEnded` costs
  are stored, and a delegating parent's children's spend is on the children's rows and events.
- **The manifest cannot rebuild a run:** it stores hashes of the spec and instructions, the tools'
  names and schema hashes, and the run's configuration (model, limits, budget policy, MCP
  servers, workspace record, approval timeout), never the `Tool` callables, hooks or policies.
- **Workspaces:** `Runner.aclose()` ends no run; it closes MCP connections and removes every
  workspace the `Runner` created, kept ones included (FR-151). A new `Runner`'s first creation
  reaps every workspace whose `agentsdk.owner` label names a dead process on this host, kept ones
  included, so a crashed pause's workspace is destroyed by the next `Runner`. On Docker a
  workspace is a volume, with one container per command.
- **Claim-locks** hold a session-level advisory lock on a pooled connection for the holder's
  operation (C6); a holder's lock goes when its operation ends or its connection drops (FR-95).
- **`ToolSpec.idempotent`** exists (FR-4), defaults to `True`, and nothing reads it. The SDK's
  writing tools, `delegate_task` and untrusted MCP tools set it `False`.

**The decisions.** P6-D1 to P6-D12 are the owner's choices of 2026-11-12 (DECISION-9b3436d4,
DECISION-83b1d80a, DECISION-a52cd804). P6-D13 to P6-D19 are defaults this specification proposes,
approved with it.

| Decision | P6-D1 to P6-D19, 2026-11-12 |
|---|---|
| P6-D1 Scope | Phase 6 is specified in increments. Increment 1 is durable pauses; crash recovery of a running run and idempotency keys are increment 2; replay is increment 3 (amended by P6-D20) |
| P6-D2 Resume | From the store: `Runner.resume(run_id, agent, config)` rebuilds the run from Postgres within the caller's tenancy. No serialized `RunState`. The in-memory store keeps today's limits |
| P6-D3 Unknown calls | A tool call whose outcome is unknown is never re-run: it is recorded `OutcomeUnknown` and the model is told it may or may not have happened. A tool declared idempotent may be re-run |
| P6-D4 Workspaces | On resume, the run's workspace is found by its labels and reattached if the provider still has it; if not, the run resumes with a fresh workspace and the model is told what was lost |
| P6-D5 Ownership | A run row carries an owner and a lease its process renews. A paused run is taken over only once its lease has lapsed, by one atomic claim |
| P6-D6 Spec on resume | The caller re-supplies the `AgentSpec` and `RunConfig`, checked against the stored hashes; any mismatch is refused |
| P6-D7 Pause kinds | Tool approvals of top-level runs, delegation spawn approvals included. An MCP input request cannot survive its server session; a child paused inside its parent's tool call is refused |
| P6-D8 Claim-locks | Claim-locks move onto leases: no lock holds a pooled connection (C6), and a dead holder's lock lapses (FR-95) |
| P6-D9 Idempotent default | `ToolSpec.idempotent` defaults to `False` (amends FR-4). The SDK's read-only tools declare `True`, so their recorded values are unchanged |
| P6-D10 Planned stops | No release flag. A planned stop is `Runner.aclose()`: it detaches each run paused with a recorded turn, rather than cancelling it, lets its lease lapse and spares its workspace, so it can be reattached (amends FR-151, NFR-44). Every other stop (a cancelled caller, a timeout, a loop shut down without `aclose()`, a collaborator's `CancelledError`) cancels as FR-50 and P4-D14 state |
| P6-D11 Configuration on resume | Resume also refuses a changed workspace spec, budget policy, MCP servers, `max_output_tokens`, `reasoning_effort`, scheduler limits, `approval_timeout`, `max_turns` or principal |
| P6-D12 A lost workspace | When the workspace is gone at resume, approved calls that use it fail with a `WorkspaceLost` tool error rather than run in the fresh one |
| P6-D13 Lease length | `Runner(lease_seconds=30)`, a finite number from 5 to 3600, renewed every third of it. A lease is judged by the database's clock |
| P6-D14 The renewer | One daemon thread per `Runner`, started with its first leased run, holding no reference to the `Runner` (NFR-39), renews every lease it holds in one statement on a connection of its own |
| P6-D15 Deciding | Any `Runner` on the store may decide a pending interruption of a top-level `running` run in its tenancy. A live owner finds the decision within 5 s; a lapsed run waits for `resume` |
| P6-D16 The paused turn | A pause writes one `paused_turns` row with its interruptions, atomically: the finished calls' results, the prepared calls still to run, and the calls started; a resumed turn never re-runs a hook or a finished call |
| P6-D17 Claim leases | A `claim_leases` row per held key with a holder token unique to the acquisition and an expiry; released by deleting it; a holder's writes under the key check its token in their transaction |
| P6-D18 Orphans | On resume, a child of the run still `running` ends `cancelled`, its pending interruptions decided `cancel`. A run with a plan, or given a caller's `budget_lease`, is not resumable in increment 1 |
| P6-D19 Milestones | M55 run leases and deciding across `Runner`s (example 46); M56 claim leases; M57 the paused turn, planned stops and `Runner.resume` (example 47; FR-193 moved here from M55 on 2026-11-13, since it needs the paused turn's record; `RunNotResumable`'s offline proof and AC-113's resume clause on 2026-11-14, M55 round 1, since only a resume can reach them); M58 the exit signal (example 48) |

#### M55: run leases and deciding across Runners

- FR-191: **Run leases** (P6-D5, P6-D13, P6-D14). Migration `0029` adds `owner TEXT` and `lease_expires_at TIMESTAMPTZ` to `runs`, both null by default.
  - **Taken:** a `Runner` with a Postgres store writes its owner and `lease_expires_at = now() + lease_seconds` in the same transaction as the run's row (FR-11). An owner is `host:pid:start`, the `Runner`'s id and a token fresh for each acquisition, so a `Runner` that takes a run again, by resume, never shares an owner value with its earlier hold.
  - **Renewed:** the renewer (P6-D14) holds the ids of the runs it drives and, every third of `lease_seconds`, sets `lease_expires_at = now() + lease_seconds` in one statement `WHERE run_id = ANY(held) AND owner = it AND status = 'running'`; a held run its statement no longer returns has been taken over. A run's id leaves `held` when it ends, stops silently or detaches, before its task ends. A lease that lapsed while still owned is simply renewed: a database blip or a suspended machine does not end a run.
  - **Owned writes:** exactly these store writes of a leased run carry `AND runs.owner = me` in their statement, reading the run's row `FOR SHARE`, so none commits after a claim that replaced the owner: its events, its messages, its `paused_turns` row and updates, the interruptions it records, the decisions it writes as the run (`cancel`, `expiry`), its budget columns and its terminal row. A write that matches nothing means the run was taken over. Writes made by tools, the workspace manager, reapers, artifacts, the ledger and evidence stores, plan rows, the MCP subsystem's tool versions and acceptances, and telemetry are not conditioned, declared, and a principal's standing decisions are not the run's writes: a taken-over run is stopped before its next owned write, not before every write.
  - **Checked before acting:** the run confirms its lease (`UPDATE runs ... WHERE owner = me RETURNING`) after its approval wait ends and before each prepared call's step 6.
  - **Lease lost:** the renewer, an owned write matching nothing, or the check before acting sets a silent stop on the run's `RunControl`. The run's model call, tool calls, workspace commands, MCP calls and children are cancelled; nothing more is written: no `cancel` decisions, no TOOL message, no `RunCancelled`, no terminal row, no workspace removal. `RunHandle.result()` and `Runner.run()` raise `RunLeaseLost` naming the new owner; this amends FR-1's total boundary and NFR-17, since the run stays `running` under its new owner. The window between the check and a call's step 6 is declared.
  - **Cleared:** the terminal write sets `lease_expires_at` null. The renewer's statement matches only `status = 'running'` rows with a lease, so a renewal racing the terminal write never restores a lease.
  - **Stopped:** the renewer stops with `Runner.aclose()`, or when the `Runner` is collected (NFR-39).
  - **Refused:** `lease_seconds` not a finite `int` or `float` from 5 to 3600, or a `bool`, raises `ValueError` at construction.
  - **The in-memory store** takes no lease; its runs stay bound to their `Runner` as before.
- FR-192: **Deciding across `Runner`s** (P6-D15). Amends FR-115's refusals, FR-116's crash bullet and P4-D14's "cannot be decided".
  - **On Postgres,** `Runner.decide` and `respond` decide any pending interruption, in the caller's tenancy, of a `running` top-level run, whether or not a wait of their own `Runner` holds it. A live owner's wait finds the decision at its next re-read, at most 5 s on. An interruption of a child, or of a run that has ended, raises `InterruptionNotWaiting` unless a wait of this `Runner` holds it.
  - **On the in-memory store,** `InterruptionNotWaiting` stays as today.
  - **The order of checks** is FR-115's, with the waiting check replaced by these, and, for `respond`, the kind and the form's validation before any write.
  - **Expiry by the database's clock:** on Postgres, `expires_at` is computed by the database when the interruption is inserted and read back: the run's wait times itself by it, `ApprovalRequested`, `InputRequested` and `InputAnswered` carry it as `expires_at` (ISO 8601), and the database compares it. An interruption past it with no decision is decided from source `expiry`, `reject` for an approval and `cancel` for an input request (FR-133), by whichever of the run's wait, `decide`, `respond` or `resume` finds it first, in a statement that inserts only `WHERE expires_at <= now()`; the unique decision per interruption keeps it one row. `Runner.interruptions` only reads. A `decide` or `respond` that finds it expired writes that `expiry` decision and raises `InterruptionExpired`, on both stores, the in-memory one by the process's clock. This amends FR-115's "recording nothing" and FR-116's "decided by the waiting run". A resume does not restart an interruption's expiry.
  - **`InterruptionView`** gains `owner_live: bool`, true while the run's lease is unexpired; `waiting` keeps its meaning, a wait in this `Runner`.
- FR-194: **Example 46** (`scripts/46_leases.py`), with a scripted model and `FakeProvider`. Its `--offline` mode, which the distribution test runs without a database within 240 s, proves what stays in memory, another `Runner`'s `decide` refused `UnknownInterruption` and a paused run taking no lease, and prints that the rest needs Postgres; `RunNotResumable` is FR-196's and example 47 proves it (M57), and `InterruptionNotWaiting` in memory, reached only through the store since one `Runner`'s own waits hold every interruption it records, is proved by `tests/test_approvals.py`, declared; `--postgres`, given `DATABASE_URL`, runs the whole: two processes on one store; the second lists the first's pause with `owner_live` true, decides it, and the first, still alive, continues within 5 s; the first is stopped and its next pause is listed with `owner_live` false once its lease lapses; a run whose owner the example replaces in the store stops with `RunLeaseLost` and writes nothing after. Each check names its subject with a store witness (KNOWLEDGE-1afcf6b2).

#### M56: claim leases

- FR-195: **Claim-locks on leases** (P6-D8, P6-D17), settling C6 and FR-95's dead holder. Amends FR-95's lock mechanism and FR-98 C1's wording. Migration `0030` adds `claim_leases(lock_key TEXT PRIMARY KEY, holder UUID, expires_at TIMESTAMPTZ)`.
  - **Taking:** `INSERT ... ON CONFLICT (lock_key) DO UPDATE ... WHERE claim_leases.expires_at < now()` takes a free or lapsed key under a fresh holder token; a waiter polls as today, with no connection held between polls.
  - **Holding:** the renewer (P6-D14) renews the holder's lease while its operation runs, never past the operation's own bound (its tool timeout, FR-95; a tool with no timeout is renewed while its operation runs). No pooled connection is held for the hold (C6).
  - **Releasing:** the row is deleted `WHERE holder = mine` when the operation ends.
  - **Writes under the key** (`record_claim`, a fetch's cache write) check, in their own transaction, `SELECT ... FROM claim_leases WHERE lock_key = ... AND holder = mine AND expires_at > now() FOR SHARE`, so a lapsed holder fails even before its key is retaken, and a taker waits for the write in progress. The token reaches them through the `LedgerStore` and `EvidenceStore` calls the claim-lock makes. A stale holder's write is refused with `ClaimLeaseLost`, keeps nothing, and counts as one of FR-98's attempts.
  - **A dead holder's row** stays until its key is taken again; tests that kill holders delete their rows by recorded key (AC-44).
  - **Unchanged:** FR-95's keys, which already carry the tenancy (NFR-25), the in-process asyncio lock per key, FR-98's attempts and budget, and what a waiter takes from the holder.

#### M57: the paused turn and `Runner.resume`

- FR-196: **The paused turn** (P6-D16). Migration `0031` adds `paused_turns(run_id, tenant_id, project_id, sequence_no, finished JSONB, prepared JSONB, started JSONB, created_at)`, its run key referencing `runs` with `ON DELETE CASCADE`; `sequence_no` is the paused assistant message's.
  - **Written atomically:** one store call writes the pause's interruptions and its `paused_turns` row in one transaction. If that call fails, every call of the turn awaiting approval is `check_failed` (NFR-30) and nothing of the pause is kept.
  - **`finished`:** each call of the turn with an outcome, by position, whether it ran or was refused at steps 1 to 5: its `ToolResult` with its provenance, as the TOOL message will hold it.
  - **`prepared`:** each call still to run, by position: its post-hook `ToolCall`, and the interruption that holds it, if any.
  - **`started`:** once a prepared call has its concurrency slot and before its step 6, its position is added; when it ends, its result moves to `finished`. Each update is an owned write (FR-191).
  - A turn whose approvals are all decided by standing decisions still writes its row. The row is removed in the transaction that appends the turn's TOOL message. Children, in-memory runs, runs with a plan and runs given a caller's `budget_lease` write none, so they keep today's cancellation and are never stranded unresumable (P6-D18). `PostgresSessionStore.append` returns the message's `sequence_no`.
- FR-197: **`Runner.resume(run_id, agent, config)`** (P6-D2, P6-D6, P6-D11). Returns a `RunHandle` of the resumed run.
  - **Refused, `RunNotResumable` naming the reason, before any row is written:** an in-memory store; an unknown run or one outside the caller's tenancy (`unknown`, naming no other tenant's run); a run that has ended; a child (P6-D7); a run with a plan (`plan_versions` rows) or given a caller's `budget_lease` (its manifest's `budget_reservations` naming a node other than the single run's) (P6-D18); a run with no `paused_turns` row; a live lease; and a mismatch with the run's manifest or row in `agent_spec_hash`, `instructions_hash`, `model_id`, the non-MCP entries of `tools_sent`, the workspace record (provider included, so another provider is refused), `budget_policy`, `gate_policy`, `mcp_servers`, `max_output_tokens`, `reasoning_effort`, `scheduler_limits`, `approval_timeout`, `role_turns`, `max_turns` or `principal_context`. A `RunConfig.context_policy` is not in the manifest and cannot be compared, declared. MCP tools are compared through `mcp_servers` and, per approved call, its `tool_hash` (NFR-36); no connection is opened before the claim.
  - **Claimed:** one `UPDATE runs SET owner = me, lease_expires_at = now() + lease_seconds WHERE run_id = ... AND status = 'running' AND lease_expires_at < now() RETURNING`, so of two `Runner`s resuming at once exactly one proceeds; the other gets `RunNotResumable('claimed')`. A row with no lease (written before M55) has no `paused_turns` row, so it is refused before the claim.
  - **Rebuilt:** history from `messages`; the event sequence continues (FR-18); usage and cost from the run's own `ModelCalled` and `WorkspaceCommandEnded` events, as a run that never stopped reports them, its children's staying on their own rows and events, an unknown cost staying unknown (NFR-11, NFR-23); the run's `BudgetGovernor` is built as `_budgeted` builds it and charged with that spend plus each descendant's, summed from the descendant's own events, so the budget resumes where it stood (FR-172, FR-184; DECISION-23552895); the delegation task count from its children's rows; turns as the highest `turn` in its `ModelCalled` events. The compactor starts afresh from the stored history, which holds any summary message; its counters restart, declared.
  - **Orphans** (P6-D18): the claim statement also takes the run's children still `running`, so the resumer owns them; each ends `cancelled`, its pending interruptions decided `cancel`, written as their owner. Their workspaces are reaped by the owner rule.
  - **New names:** `RunNotResumable`, `RunLeaseLost`, `RunDetached` and `ClaimLeaseLost` are `AgentSDKError`s; `OutcomeUnknown` and `WorkspaceLost` are tool error types; `RunResumed` and `ToolOutcomeUnknown` join `EventType`, their payloads documented with it.
  - **Emits `RunResumed`** with the previous owner, the new one, and the pending interruption ids. The resumed handle's stream starts there, and telemetry opens a new `invoke_agent` span for it. The manifest is not rewritten.
  - **The turn continues** from its `paused_turns` row: the pending decisions are awaited as today's wait does, standing decisions included, and overdue ones decided `expiry` (FR-192). Then the prepared calls run in issue order (P4-D13), no `before_tool` hook re-run, an approved MCP call's `tool_hash` re-checked (NFR-36), and the turn's TOOL message holds every result in position. An idempotent started call that runs again runs its `after_tool` hook again.
- FR-198: **Unknown outcomes** (P6-D3, P6-D9). `ToolSpec.idempotent` defaults to `False` (amends FR-4). The SDK's read-only tools that relied on the old default (the host file readers, `fetch_url`, web search) declare `True`; its writing tools that relied on it (`record_claim`, `supersede_claim`, the orchestrator's plan tool) become `False`. `idempotent` is not in a tool's `schema_hash`, so a resume re-supplying a tool declared differently is not refused, declared. A call in `started` of a tool not idempotent is never run again: its result is a tool error of type `OutcomeUnknown`, "this call was started before the run's process stopped; it may or may not have happened", and a `ToolOutcomeUnknown` event names it. An idempotent tool's started call runs again.
  - **Input requests** (P6-D7): an `additional_user_input` or `external_tool_input` interruption still pending when its run is resumed is decided `cancel`, source `cancel`, and its call is `OutcomeUnknown`.
- FR-199: **The workspace on resume** (P6-D4, P6-D12).
  - **Spared:** reaping skips a workspace whose run is `running` with a `paused_turns` row, as the run's store reads it. A `Runner` with no store, or another store, reaps as today; declared. A pause nobody resumes keeps its workspace until its run ends, declared; increment 2's recovery ends such runs.
  - **Reattached:** on resume the run's workspace is found by its `agentsdk.workspace` label from its `workspaces` row. If the provider still has it, it is adopted into this `Runner`'s workspaces, taking a slot, so its `aclose()` and leases cover it; an egress workspace's proxy is started again, and FR-162's records continue. Reaping skips it while the run's lease is live.
  - **Lost:** if the provider no longer has it, the run gets a fresh workspace from its spec. Each prepared call of a workspace tool (FR-146), approved or not, fails with a `WorkspaceLost` tool error, and the model's next turn is told, in a user message the SDK writes, that the workspace was lost and started again.
  - **Declared:** a resume on another host finds no workspace there and starts fresh; the original host's volume is reaped by that host's next `Runner` once the run has ended. Snapshots are restorable by the application as FR-169 states; resume restores none.
- FR-193: **Planned stops** (P6-D10). Amends FR-151 and NFR-44 for a leased top-level run with a `paused_turns` row. Every other stop, and every other run, is unchanged: cancelling `Runner.run`'s caller, a timeout around it, an event loop shut down without `aclose()`, and a collaborator's `CancelledError` still end a run `cancelled` (FR-50, NFR-17, P4-D14).
  - **Detached by `aclose()` only:** `aclose()` signals each such run, thread-safely, as `RunControl.request` is (it may run off the run's loop). The run takes FR-191's silent stop, its id leaves the renewer's `held`, and its task ends; its lease lapses within `lease_seconds`, during which it is listed `owner_live` and not resumable, declared. `RunHandle.result()` and `Runner.run()` raise `RunDetached`, an `AgentSDKError`; the run stays `running` and resumable. This amends NFR-17 for a detached run only.
  - **Writes nothing:** for a detached run each cancellation write is suppressed: `cancel` decisions, the cancelled TOOL message, `ToolCalled` events of calls cut off, `RunCancelled`, the terminal row, `WorkspaceCommandEnded` for the command `aclose()` kills, and the workspace's removal. Its children end `cancelled` on their own rows as today, with nothing written on the parent's stream.
  - **The workspace:** a command still running is killed, and that call stays in `started` (FR-196). The workspace, its volume and its snapshots are kept: the manager keeps the ids of spared workspaces and of their snapshots (its snapshot map gains the workspace id), and its closing sweep of the `Runner`'s labelled resources skips them. An egress workspace's proxy and network are removed through a new provider operation, `stop_egress(handle)`, to be started again on reattachment (FR-199). Every other workspace is removed as FR-151 states.
  - A run that loses its lease or ends releases its workspace slot; a detached run's space is forgotten without removal, freeing its slot.
- FR-200: **Example 47** (`scripts/47_durable_pauses.py`), its `--offline` mode as example 46's, proving the in-memory refusal `RunNotResumable` too (moved from example 46), and on Postgres with `FakeProvider` and with Docker. A gate test also resumes, in one process, a run paused by another `Runner` sharing one `FakeProvider`, as the reattach branch's witness off Docker. The example: a process pauses a delegating general agent on a spawn approval and on a `run_command` approval, with an earlier batch already run, and is killed; a second process lists the pauses (`owner_live` false), decides them, resumes the run with the same spec, and the run completes with the earlier batch's results kept in position and its spend continuous. On Docker the workspace is reattached with its files; on `FakeProvider`, whose workspaces die with their process, the lost-workspace branch is the witness. A paused run whose `Runner` is closed with `aclose()` detaches, raises `RunDetached`, keeps its workspace and is resumable once its lease lapses, while a paused run whose `Runner.run` caller is cancelled ends `cancelled` as before. A resume with a changed spec, a changed configuration, a child, an in-memory store, and a live lease is each refused. Each check names its subject with a store witness and fails when the subject never happened.

#### M58: the exit signal

- FR-201: **The exit signal** is a test and an example. `scripts/48_durable_contention.py`, its `--offline` mode as example 46's, runs general agents of two tenancies in several processes on one Postgres store, their starts shuffled with random delays; processes are killed at random points while runs are paused, while prepared calls run, while a claim lease is held, and while leases are renewed. The checks:
  - every pause killed with its process is decided and resumed by exactly one other process, and each resumed run completes once;
  - no call of a tool not idempotent runs twice, and every call cut off is reported `OutcomeUnknown`;
  - the results of a paused turn's earlier calls survive, in position;
  - a live owner's run is never taken over, and a run whose owner the example replaces in the store writes nothing after;
  - a killed claim holder's key is taken after its lease lapses, and its stale write is refused;
  - spend after resume continues from before, within one call per running agent of its ceiling;
  - nothing of one tenancy is listed, decided or resumed by the other;
  - after every process ends, no workspace of a run that ended remains, and, on Docker, no workspace of a paused run was reaped.
  - **Checked against the store, the provider and each process's own output,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2): ten times on `DockerProvider` before review, and on `FakeProvider` in the gates, under DECISION-a00773b0 and DECISION-a7d6a1f5.

### Phase 6, increment 2: crash recovery (M59 to M61)

Increment 1 made a run paused on a tool approval survive its process. A run that was *running*
when its process died still cannot be recovered: `Runner.resume` refuses it `not paused`, its
claim requires a `paused_turns` row, and the next `Runner` on its host reaps its workspace.
Increment 2 makes such a run recoverable by an explicit `Runner.resume`, from its last stored
step, with an idempotency key on every tool call so a tool can recognise a call run again, and
lets an application list the runs to recover and abandon the ones it will not. Replay is
increment 3 (DECISION-62c766a6).

**What exists** (inventory of 2026-11-25, checked against the code and by the draft's review):
- **Resume** (`api.py`, `Runner.resume`) refuses, in order: an in-memory store, `unknown`, this
  `Runner`'s own live run, `ended`, `child`, `plan`, `budget_lease`, `not paused`, `live lease`,
  a mismatch, then `claimed`. A running run with no `paused_turns` row is refused `not paused`
  whatever its lease. The claim (`postgres.py`, `claim`) requires `EXISTS paused_turns` and
  `lease_expires_at < now()`, so a null lease is never claimed.
- **A run's first writes:** `start_run` writes the run's row and manifest; the task's USER
  message is appended afterwards, in a separate write. A resume passes an empty task, so the
  task exists only in that message.
- **A running turn's record:** `ModelCalled` is written before the `after_model` hook, and the
  assistant message after it, in a separate write, before any call runs. After that append the
  loop may still end the run: an unfinished stop reason (`max_tokens`, `content_filter`, FR-26),
  a schema re-ask or `output_contract_violation` (FR-71), or `control.failure`. `before_tool`
  hooks run while a batch is prepared. Outside a paused turn no call is marked `started` or
  `finished` and the post-hook calls are not stored; `ToolCalled` is written at step 9, best
  effort. The TOOL message is written after every call of the turn has finished. Spend reaches
  the run's row and manifest only at the terminal write.
- **Crash points that leave a turn in memory only:** (a) during a model call; (b) after a billed
  response, before its `ModelCalled`; (c) between `ModelCalled` and the assistant message; (d)
  while a batch is prepared, its hooks run but nothing stored; (e) while calls run, with no
  record of which started or finished; (f) after every call finished, before the TOOL message;
  (g) between batches of a turn; (h) after a compaction's `ModelCalled`, before its summary is
  written. A compaction's `ModelCalled` carries the coming turn's number, and resume counts
  turns from the maximum of every `ModelCalled`.
- **The paused turn** (`paused_turns`, FR-196) records `finished`, `prepared` and `started` by
  position, and `_continue_paused` continues a turn from it: finished results kept, prepared
  calls resolved without their `before_tool` hook, a started call not idempotent reported
  `OutcomeUnknown`, an idempotent one run again unless it asked for input. Marks are written only
  while `RunControl.paused` is set, which `resume` sets for every resumed run, and `aclose()`
  detaches every run whose control is paused (FR-193).
- **Idempotency:** `ToolSpec.idempotent` (default `False`, P6-D9) is read only by
  `_continue_paused`, and is stored nowhere: the manifest's `tools_sent` holds each tool's name
  and `schema_hash`. Nothing named an idempotency key exists. A tool receives per-call context
  only through a `ToolScope` parameter, which carries `run_id` and `tool_call_id`. The in-memory
  session store has no sequence numbers and its `append` returns None.
- **Spend:** a model call cut off by cancellation is charged `charge(None, None)`, which makes a
  USD ceiling count as reached (FR-172).
- **Workspaces:** reaping spares a running run's workspace only if it has a `paused_turns` row or
  a live lease whose owner's process is not provably dead, so a crashed running run's workspace
  is reaped by the next `Runner` on its host (FR-151). Reattaching removes the dead process's
  command containers, proxy and network and keeps the volume (FR-199).

**The decisions.** P6-D20 to P6-D24 are the owner's choices of 2026-11-25 (DECISION-62c766a6,
DECISION-bf585ac4). P6-D25 to P6-D29 are defaults this specification proposes, approved with it,
revised after the draft's read-only review.

| Decision | P6-D20 to P6-D29, 2026-11-25 |
|---|---|
| P6-D20 Increments | Phase 6 has three increments: durable pauses, crash recovery with idempotency keys, replay (amends P6-D1) |
| P6-D21 Trigger | Recovery is explicit: `Runner.resume(run_id, agent, config)` on a running run whose lease lapsed, the call increment 1 uses for pauses, with a listing of recoverable runs. Nothing recovers a run on its own |
| P6-D22 Resume point | A recovered run continues from its last stored step. A model call in flight at the crash is made again, since it has no side effect; a finished tool call never runs again |
| P6-D23 Idempotency keys | Every tool call has a stable key, passed to its tool. A started call of a tool declared idempotent runs again with the same key; any other is `OutcomeUnknown` (P6-D3). No result cache |
| P6-D24 Scope | Top-level runs on Postgres, as increment 1. A running child is cancelled (P6-D18); a run with a plan or a caller's `budget_lease` stays unrecoverable |
| P6-D25 The turn record | Every tool turn of a recoverable run records itself in `paused_turns`, which gains a `paused` flag: written with the assistant message, its calls marked prepared, started and finished. A pause sets the flag, in the write that records its batch. The table keeps its name; a `Runner` of the previous version must not list, decide or resume on a migrated store, declared (NFR-64) |
| P6-D26 Unknown spend | A run recovered from anything but a clean pause (its row paused, no started call without a result) has an unknown cost from then on (NFR-11): a model call or command may have been billed and never recorded. The budget is charged from the events only, never with an unknown, declared as a possible overshoot |
| P6-D27 Abandoning | `Runner.abandon(run_id, tenant_id, project_id, reason=None)` ends a lapsed run `cancelled` without its spec, in one transaction, so a run nobody will recover does not hold its workspace forever |
| P6-D28 Workspaces kept | Reaping spares the volume and snapshots of every running top-level leased run, whatever its owner's state, until the run ends, and removes a dead owner's command containers, proxy and network (amends FR-151 and FR-199) |
| P6-D29 Milestones | M59 the turn record, the task's first write and idempotency keys; M60 recovery, listing and abandoning (example 49); M61 the exit signal (example 50). DECISION-d560656e's order and gates apply |

#### M59: the turn record and idempotency keys

- FR-202: **The turn record** (P6-D25). Amends FR-196, FR-193 and FR-191's list of owned writes. Migration `0032` adds `paused BOOLEAN NOT NULL DEFAULT false` to `paused_turns`, setting it true on the rows that exist.
  - **Whose:** a leased top-level run with neither a plan nor a caller's `budget_lease`, the runs FR-196 records. Children, in-memory runs, runs with a plan and runs given a caller's `budget_lease` write none, as today.
  - **The task with the run:** `start_run` writes the task's USER message in the transaction of the run's row and manifest, so no run exists without its task. This applies to every run on Postgres, and the loop no longer appends the task there; on the in-memory store the loop appends it as today.
  - **Written with the assistant message, in this order:** the model's response, its `after_model` hook, then one store call that appends the assistant message and, if it carries tool calls and its stop reason is finished, the turn's `paused_turns` row, in one transaction, which `ModelCalled` joins when the run's event sink is the SDK's own (as `append_with_event` does today; another sink gets the event in a separate write after it). A response with an unfinished stop reason (FR-26) writes no row, since none of its calls runs. A HALT from the hook, or a hook that raises, writes `ModelCalled` alone, as today's accounting does. If the combined write fails, the run fails as a store failure does, its usage in the `RunResult`, and that `ModelCalled` is not stored. Crash point (b) widens by the hook's duration, declared.
  - **Prepared:** when a batch is prepared, after its `before_tool` hooks and before any call of it reaches step 6, one owned write records each call's post-hook `ToolCall` in `prepared`, and each call refused at steps 1 to 5 in `finished`. From the first batch with a call awaiting approval onward, no batch gets such a write: the atomic pause write records every one of them, their interruptions, their prepared entries with interruption ids and `paused` in one transaction (FR-196), as `append_pause` records the batches after a pause today. So no prepared entry of a call that needs approval exists without its interruption, and no batch after it is prepared ahead of it. If a prepare write fails, every call of the batch is `check_failed` (NFR-30) and none runs; if the pause write fails, every call it would have recorded is `check_failed` and none runs (amends FR-196, whose failure left a mixed batch's other calls to run). A crash during a batch's preparation, before its write, runs that batch's hooks again on recovery, declared (crash point d).
  - **Started and finished:** as FR-196 states for a paused turn, now for every turn of a recoverable run: `started`, a list of positions as today, once a call has its slot and before its step 6, its key recomputed from the position on read (FR-203); `finished` with its result once it ends, merged into the row's `finished` under its position. A failed `started` write leaves the call unrun; a failed `finished` write leaves it started, so a recovery reports it `OutcomeUnknown` (FR-198). These now apply to runs that are never recovered too.
  - **A pause** sets `paused` true in the transaction that writes its interruptions and the prepared entries of every batch from the first one awaiting approval, an update of the row (FR-196's atomic pause write). The flag stays true until the TOOL message removes the row.
  - **Removed** in the transaction that appends the turn's TOOL message, as today. A turn that ends without one, by a crash, a lost lease or a detach, leaves its row, which is what recovery reads. Every write here is owned (FR-191).
  - **Planned stops** (amends FR-193): `aclose()` detaches a run only while its row is `paused`; a running run is cancelled as FR-50 states. `RunControl.paused` follows the row's flag, set by a pause and by a resume of a paused row, and the marks are written whenever the run has a row, not only while paused.
  - **Readers:** `Runner.interruptions`, `resume` and reaping read `paused_turns`; a pause is a row with `paused` true. `paused_turn` keeps its contract and returns `paused`.
- FR-203: **Idempotency keys** (P6-D23). A tool call driven by a run's loop has an `idempotency_key`, a `str`: `str(uuid.uuid5(NAMESPACE, f"{run_id}/{n}/{position}"))`, where `NAMESPACE` is `uuid.uuid5(uuid.NAMESPACE_URL, "agentsdk:idempotency-key:v1")`, `n` is the assistant message's `sequence_no` on Postgres and its 1-based index in the run's history on the in-memory store, and `position` the call's 0-based index among that message's tool calls. It is stable across a pause, a resume and a recovery (on Postgres `sequence_no` is assigned once per insert and history is never rewritten, compaction included), distinct for every call, and the same for a call run again. The model's `tool_call_id` is not used, since a model may repeat one.
  - **None:** under a custom `SessionStore` whose `append` returns no position, and for a `ToolExecutor` driven without the loop, declared.
  - **Delivered:** `ToolScope.idempotency_key`, set with `tool_call_id`; the call's `ToolCalled` payload, so a call run again writes a second `ToolCalled` with the same key. An MCP call sends it as request metadata, `meta={"agentsdk/idempotency_key": key}`, which the pinned `mcp` 2.3.0's `ClientSession.call_tool` accepts. A workspace command carries none, declared.
  - **Not** part of any hash or of the manifest.
  - **`idempotent` compared on resume** (amends FR-198 and FR-197's comparison): each manifest's `tools_sent` entry gains `idempotent`, and a resume re-supplying a tool whose `idempotent` differs is refused `mismatch: tools_sent`, so a declaration changed between crash and recovery cannot turn a call unknown into a call run again. Each entry also gains `mcp`, true when the tool's configuration names an MCP server, so a resume tells an MCP tool from a registered one by the record, not by a `__` in its name; a registered tool whose configuration names a server is recorded and compared as an MCP tool, declared. MCP tools are compared through their servers (NFR-36), not here: their entries also record `idempotent`, and a started MCP call whose connected tool's `idempotent` differs from the stored one, or whose server or tool is not connected on resume, is `OutcomeUnknown`. A manifest written before M59 has neither field, and is compared as today, its MCP tools on both sides told by their qualified names, declared.

#### M60: recovery, listing and abandoning

- FR-204: **Recovering a running run** (P6-D21, P6-D22, P6-D26). Amends FR-197, and FR-198 and NFR-57, which now hold for every turn of a recoverable run.
  - **Refusals:** `not paused` is removed, and the claim no longer requires a `paused_turns` row. Added, after `budget_lease` and before `live lease`, before any row is written: `no lease`, a row whose lease is null (written before M55); then `no turn record`, a run whose last message is an assistant message with tool calls and a finished stop reason and no `paused_turns` row (written before M59). FR-197's other refusals keep their order.
  - **A stored terminal event** (the run's `RunCompleted`, `RunFailed` or `RunCancelled` written and its terminal row not, by a crash between the two writes or a failed row write): after the refusals above and before the spec is compared, `resume` claims the run and, in the claim's transaction, writes its terminal row from the event, its status, its usage what its events hold and `cost_usd` None, deletes its `paused_turns` row and ends its running children as FR-197's orphans. It writes no event, `RunResumed` included, and makes no model or tool call, since nothing is written for a run after its terminal event (FR-50). The handle's `RunResult` has that status, the event's reason as its error, and the last assistant message's content as its output, None for `cancelled`; its stream has no events. `recoverable` lists such a run with no refusal.
  - **The loop's resume branch** is restructured for four entries: a paused row, an unpaused row, a last message that ends the run, and a last message that leads to a model call. A run that ends from a stored message ends through the normal terminal path, its `RunCompleted` or `RunFailed` and terminal row as a run that never stopped writes them.
  - **A paused row** (`paused` true) continues as FR-197 states.
  - **An unpaused row** continues the same way: finished results kept in position; each started call of a tool not idempotent `OutcomeUnknown`, with `ToolOutcomeUnknown`; each started call of an idempotent tool run again with its key and its `after_tool` hook, unless it asked for input (FR-198); each prepared call run without its `before_tool` hook, none of which needs approval (FR-202); each call of the assistant message not yet prepared prepared now, its hooks run once; a started position with no prepared entry `OutcomeUnknown`. A call prepared now that needs approval pauses the turn as P4-D13 states, by the atomic pause write. Calls run in issue order, batch by batch, none after a call still awaiting its decision. Then the TOOL message.
  - **A stored assistant message with no `ModelCalled`** (possible only with a sink that is not the SDK's, FR-202): its turn is counted from the assistant messages instead, its stop reason taken as finished if it carries tool calls and otherwise as `stop`, declared.
  - **No row, the last message an assistant message without tool calls, or with an unfinished stop reason:** the loop's decision after that message is made again from the stored message and its `ModelCalled.stop_reason`: an unfinished stop reason fails the run as FR-26 states; an output schema is checked, and a mismatch is re-asked once or fails `output_contract_violation` (FR-71); otherwise the run ends `completed` with that message as its output, making no model call. A stop reason changed by an `after_model` hook is not stored, so recovery uses the model's, declared; a re-ask made before the crash is not counted, so a recovered run may re-ask once more, declared; a `control.failure` set before the crash is lost, declared.
  - **Otherwise** the next turn's model call is made, its turn the maximum `turn` of the run's `ModelCalled` events whose `purpose` is not `compaction`, plus one. A compaction cut off before its summary was written is made again, its first call billed and counted, and an artifact it wrote may stay unreferenced, declared; one whose summary was written is not.
  - **Spend** (P6-D26, amends FR-197's spend rule for a paused row with a started call without a result): rebuilt and charged to the budget from the events as FR-197 states, an event of an unpriced model charged as the live path charges it; the governor is never charged for spend the crash may have left unrecorded. A run recovered from anything but a clean pause records `cost_usd` None in its `RunResult` and terminal write, and its usage is what its events hold, an undercount. Its budget may overshoot its ceiling by the spend the crash left unrecorded, at most one model call and `max_concurrent_tools` commands per running agent per crash, declared.
  - **Emits `RunResumed`**, which gains `recovered: bool`, true exactly when the cost became unknown.
  - **A lost workspace** (FR-199): each started call of a tool not idempotent is `OutcomeUnknown`; each other started, prepared or unprepared workspace call fails `WorkspaceLost`. The loss is recorded durably by one store call that marks the old workspace's `workspaces` row removed with reason `lost` and appends the notice to the model, in the transaction of the turn's TOOL message, or, with no turn record, on its own before the next model call. A second recovery finds the loss recorded and writes no second notice. A run that ends from its stored message records the loss with no notice.
  - **Orphans, tenancy and the claim** as FR-197 states. The window between a lease check and a call's step 6 (FR-191) now applies to every turn: a run whose lease lapses by suspension may be recovered while its owner's call runs, declared.
- FR-205: **Listing and abandoning** (P6-D21, P6-D27).
  - **`Runner.recoverable(tenant_id, project_id, limit=100)`** returns, newest lapse first, null leases last, ties by `run_id`, from one query that also computes each refusal, for each top-level `running` run of that tenancy whose lease has lapsed by the database's clock or is null, a `RecoverableRun`: `run_id`, the previous `owner`, `lapsed_at` (None for a null lease), `paused` (a row with `paused` true), and `refusal`, the reason `resume` would refuse it before comparing a spec (`plan`, `budget_lease`, `no lease`, `no turn record`), or None. It writes nothing, and names no other tenancy's run. On the in-memory store it raises `RunNotResumable('in-memory store')`. `limit` is an `int` from 1 to 1000, else `ValueError`.
  - **`Runner.abandon(run_id, tenant_id, project_id, reason=None)`** takes any listed run, whatever its `refusal`, and ends it `cancelled` as FR-50 states, all in one transaction that begins with FR-197's claim, accepting a null lease, and is written as its new owner:
    - each pending interruption is decided `cancel`;
    - each call of a turn record without a result gets one: `OutcomeUnknown` for a started call (abandon has no spec, so every started call is treated as possibly run), `ToolCancelled` for the rest. A last assistant message with tool calls and no turn record (written before M59) gives each of its calls `OutcomeUnknown`. These go in one TOOL message, with their `ToolCalled` events;
    - `RunCancelled` is written with the reason, or `abandoned`, then the terminal row with `cost_usd` None;
    - its running children are cancelled as FR-197's orphans.

    A plan's and its nodes' rows are left as they stand, declared. Its workspace is then removed if this `Runner`'s provider holds it; otherwise reaping removes it once the run has ended. `abandon` returns the `RunResult`. It refuses `unknown`, `ended`, `child`, `live lease`, `claimed` and the in-memory store as `resume` does. Killed before its transaction commits, it leaves the run as it was, its claim included. A run with a stored terminal event (FR-204) is finished from it in abandon's transaction as `resume` finishes it, with no decision, result or event written, and `abandon` returns its stored status.
  - **Workspaces kept** (P6-D28, amends FR-151 and FR-199): reaping spares the volume and snapshots of every `running` top-level run with a lease, whatever its owner's state, until it ends, and, only while the run's lease is lapsed by the database's clock and the run row's current `owner` names a process provably dead (`is_dead`), both read in the query that computes the spared set and never judged by the workspace's `agentsdk.owner` label, which keeps its creator's name after a reattach, releases its resources through a new provider operation, `release(handle)`, which removes the handle's command containers, egress proxy and network and keeps its volume and snapshots. A run whose lease is live, a recovered run's included, or whose owner's process may be alive (a suspended machine), has nothing released. Each release is made inside a transaction that first locks the run's row and reads both conditions again, waiting at most a few seconds for the lock: a run claimed since that query (its lease live or its owner another process) is not released, and a claim made while a release runs waits for it to commit, since FR-197's claim locks the row first. So a recovering `Runner` never loses a container, proxy or network it set up. `DockerProvider` implements it as reattach's cleanup does; `FakeProvider` marks the handle's commands ended and records the release. A provider without `release` gets nothing removed for a spared workspace, declared. A child's or an unleased run's workspace is reaped by the owner rule as today. A crash nobody recovers or abandons keeps its volume, declared. A dead process's stdio MCP servers are its OS's to end, declared (P4-D25).
- FR-206: **Example 49** (`scripts/49_crash_recovery.py`), its `--offline` mode as example 46's, and on Postgres with `FakeProvider` and with Docker. Its processes kill themselves at named boundaries through a store and event sink the example wraps around the SDK's, with no seam in the SDK. A process drives a general agent and is killed at each crash point in turn:
  - before the task is written;
  - during a model call;
  - after the assistant message, before any call;
  - while a batch is prepared;
  - while a batch with a call awaiting approval is paused;
  - while a call of a tool not idempotent runs, and while an idempotent one runs;
  - in a parallel batch with some calls finished and others started;
  - between two batches;
  - after every call finished, before the TOOL message;
  - between turns;
  - during a compaction;
  - while a delegated child runs;
  - with an input request pending;
  - during an MCP call;
  - after a final answer, before the terminal write;
  - while being recovered.

  Each time another process lists the run recoverable, resumes it, and it completes; another run is abandoned, and a clean pause is resumed as the cost-known control. It checks:
  - the turn record's rows at each point;
  - that no finished call ran again, and no `before_tool` hook once its batch's prepare record was written;
  - that the idempotent call ran again with the same key and every key was distinct (its tool, and an MCP server's, record each key received);
  - that no call needing approval ran without its decision;
  - `OutcomeUnknown` for the other started calls;
  - `cost_usd` None after a crash and known after the clean pause;
  - on Docker, the workspace reattached with its files, and a spared workspace's dead containers released while its volume survives;
  - the abandoned run's complete record;
  - that every refusal wrote nothing.

#### M61: the exit signal

- FR-207: **The exit signal** is a test and an example. `scripts/50_recovery_contention.py`, its `--offline` mode as example 46's, runs general agents of two tenancies in several processes on one Postgres store, their starts shuffled with random delays; processes are killed at random points while runs are running, while paused, while being recovered (a recovering process killed mid-recovery, recovered again), and while claim leases are held. The checks:
  - every run killed is recovered by exactly one process and completes once, or is abandoned once;
  - no call needing approval runs without its decision;
  - no call of a tool not idempotent runs twice, every call cut off is reported `OutcomeUnknown`, an idempotent call run again receives the key it had, and no two calls share a key;
  - no finished call runs again, no `before_tool` hook runs again once its batch's prepare record is written, and finished results survive in position;
  - a run with a live lease is never taken over;
  - spend continues from before, cost is unknown after a crash and known after a clean pause, and each budget holds within FR-204's declared overshoot;
  - nothing of one tenancy is listed, recovered or abandoned by the other;
  - no volume of a recoverable run was reaped, and after every process ends none of a run that ended remains.
  - **Checked against the store, the provider and each process's own output,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2): ten times on `DockerProvider` before review, and on `FakeProvider` in the gates, under DECISION-a00773b0 and DECISION-a7d6a1f5.

### Phase 6, increment 3: replay (M62 to M67)

Increments 1 and 2 made a run survive its process: a paused or running run is resumed, from
its last stored step, by another process. What a run did can still only be read row by row,
and a run cannot be run again to see whether a change to its prompt, tools or hooks would have
changed it. Increment 3 adds both kinds of replay, the read-only one first: **rebuilding** a
stored run turn by turn from what Postgres holds, checked against the run's stored state, and
**re-running** a stored run with its recorded model answers and tool results served back, so
nothing live is called and nothing is repeated. Recovering child, budget-lease and plan runs is
increment 4 (DECISION-b6dbf984).

**What exists** (inventory of 2026-11-30, read from the code and by the draft's six reviews):
- **The conversation is stored; the model's traffic is not.** `messages` holds the task, each
  assistant message, each TOOL message, and the USER messages the SDK writes (a schema
  re-ask, a compaction summary, a lost-workspace notice) (`postgres.py`, `_insert_message`).
  An assistant message is stored after the `after_model` hook, so a rewritten answer replaces
  the model's own; its calls are the ids, names and arguments of that message.
  `structured_output` and `provider_metadata` are not stored. Each result is stored by
  `tool_call_id`, in issue order, after the `after_tool` hook and the output cap (FR-30).
  No `ModelRequest` is stored: it is rebuilt each turn from history, tool schemas,
  instructions, the output schema, briefed inputs and compaction summaries (`loop.py`,
  `context.py`), and a `before_model` hook may replace it.
- **Two sequence spaces.** Messages and events each have their own `sequence_no`, assigned
  under separate locks (`postgres.py`, `_LOCK_MESSAGES`, `_LOCK_EVENTS`); nothing orders one
  against the other, and event timestamps are each process's own clock.
- **How `ModelCalled` is written** depends on the session store. With the Postgres session
  store: with the assistant message and turn record in one transaction when the sink is the
  SDK's (FR-202, `append_turn`), or after the message, separately, when it is not; alone
  after an `after_model` HALT (its failure propagates) or a hook that raises (its failure is
  swallowed); and alone for every compaction call, which passes through no `after_model`.
  With the in-memory or a custom session store, before the hook and the message.
- **Hook rewrites of arguments** live in `paused_turns.prepared` only while a turn is open; the
  row is deleted with the TOOL message (FR-202), and its `finished` entries are decoded with no
  extra field. Only a call that needed approval keeps its post-hook arguments, in
  `interruptions.request`. An interruption records `tool_call_id` and times, not its message or
  position; an approval's decisions are `approve` or `reject` and an input request's (FR-133) `accept`, `decline` or `cancel`, unique per interruption by the schema, their
  source telling a person, a standing decision, expiry or a cancel apart. A call refused at
  steps 1 to 3 never reaches its hook; step 4 runs the tool's `needs_approval` and `describe`,
  and the built-in write tools' `describe` reads the host file. A failed approval check or
  pause write leaves a refused result and no interruption.
- **Process-local state a resume resets:** the compactor's dropped set, summary and count
  (`compaction.py`) and the schema re-ask count (FR-197, FR-204); `control.failure`, set from
  `config.pending_failure`, which only the orchestrator gives. A recovery may append the lost-workspace notice (FR-204).
- **Orphans:** a child ended by its parent's claim (FR-197) is set `cancelled` with no terminal
  event and no usage on its row (`settle_resumed`, declared there).
- **Spend:** a run's cost is its model calls' plus its workspace commands' (FR-157); a child
  draws on its parent's governor (FR-184); usage reaches the run's row only at its terminal
  write, and the meter also counts a call whose `ModelCalled` write failed.
- **Events carry no content** (`events.py`): `ModelCalled` holds the turn, the provider's stop
  reason (not one a hook changed), the tool-call names, usage, cost, timings, model, provider
  and response id, and `purpose` only for compaction; `ToolCalled` the call id, name,
  `is_error`, `error_type`, `original_length`, `truncated`, timings and idempotency key
  (FR-203). `ToolCalled`, `RunCancelled`, and a `RunFailed` on the exception path, are written best effort.
  `ContextCompacted` is written in its summary's transaction and names the artifact holding
  what the compaction replaced. Approval events name their interruption; a child's are also
  written to its top-level run's stream (FR-120).
- **The manifest** (`manifest.py`) records hashes, not text: `agent_spec_hash`,
  `instructions_hash`, `tools_sent` (name, `schema_hash`, `idempotent`, `mcp`), and the fields
  `resume` compares (FR-197). `_resume_mismatch` is the only check of a run against its stored
  setup; checking compatibility in general is Phase 8.
- **The only rebuild** is `PostgresTrace.reconstruct` (`postgres.py`, AC-7 and NFR-3's vehicle):
  the run row on one connection, then its messages, its events and eight manifest columns on
  another, in no transaction. It reads no turn record, interruption, workspace, artifact, plan
  or child. `Runner` has no history or trace method; `runs` has no output column.
- **Ids, clocks and randomness** are live everywhere: run, message, event and interruption ids
  are `uuid4`, timestamps the process clock or the database's, and the adapter retries timeouts
  and rate limits without recording them. Idempotency keys are derived (FR-203). The newest
  migration is `0033`, and the newest example 50; example 49 wraps the session store's
  `append_turn` and `append` by name and gates their write counts, and example 50 wraps `append`, `append_turn`, `turn_prepared`, `start_run` and `append_with_event` and replaces `_insert_paused_turn`.

**The decisions.** P6-D30 to P6-D33 are the owner's choices of 2026-11-30 (DECISION-c19b8bd6,
DECISION-b6dbf984, DECISION-a8df99f2). P6-D34 to P6-D40 are defaults this specification
proposes, approved with it, revised after the draft's six read-only reviews; P6-D39 amends
DECISION-b6dbf984, and P6-D40 adds delegating runs to the re-run, which DECISION-c19b8bd6 left
out unless the owner adds them.

| Decision | P6-D30 to P6-D40, 2026-11-30 |
|---|---|
| P6-D30 Increments | Phase 6 has four increments: durable pauses, crash recovery, replay, then recovery of child, budget-lease and plan runs. Each ends with its own contention example; Phase 6 ends after increment 4 (amends P6-D20) |
| P6-D31 Rebuild first | Increment 3 rebuilds a run from what is stored before it records anything new; the re-run follows, on what increment 3 then records |
| P6-D32 Recording | Each model call stores a hash of its request and the model's original answer, before any `after_model` hook, with its structured output. No request text is stored. An `after_model` hook that redacts the model's text no longer keeps it out of the store, declared |
| P6-D33 Strict, in memory | A re-run is strict: every model answer and tool result comes from the record, nothing live is ever called, and the first difference ends it with a report. It writes nothing to any store and exports no telemetry. It never continues live |
| P6-D34 Which runs | Any run is rebuilt, whatever its kind or status. A re-run takes an ended top-level run with no plan and no caller's `budget_lease` whose every model call and call result was recorded (from M63 on); children, plan and lease runs are increment 4's, refused as `resume` refuses them |
| P6-D35 Tools at a re-run | Steps 1 to 3 and 5 (resolve, validate, permission, `before_tool`) run as live, and decide only how far a call gets; at step 4 the tool's `needs_approval` runs and its `describe` does not, the recorded request standing in, and the recorded decision is served, never waited for. The stored result always enters history. Steps 6 to 9 run nothing, so no tool, MCP server, workspace or child run is touched; `after_tool` does not run, since only its output is stored |
| P6-D36 No MCP re-run | A run whose `tools_sent` names an MCP tool is refused `mcp` by a re-run in increment 3: its tools' schemas, part of each request's hash, cannot be had without connecting its servers. It is rebuilt as any run is |
| P6-D37 Changes diverge | A re-run compares no manifest field: a changed spec, tool, hook, permission or budget shows as the first divergence it causes. A field that reaches no request and no call, and a request's `metadata` (the labels of briefed inputs and summaries), cannot diverge, declared |
| P6-D38 Milestones | M62 the rebuild and its check (example 51); M63 the recording, with a test that it suffices; M64 the re-run's model side (example 52); M65 its tool side and approvals (example 52 extended); M66 the re-run of compacted, recovered and delegating runs (example 52 extended); M67 the exit signal (example 53). DECISION-d560656e's order and gates apply |
| P6-D39 Nothing pinned | Clocks, ids and the adapter's retries are not pinned or recorded, since a strict re-run makes no call they could change (amends DECISION-b6dbf984, which listed them among what increment 3 records) |
| P6-D40 Delegating runs | A delegating run is re-run: `delegate_task`'s stored result is served and its children are never run; their recorded spend is charged as FR-197's rebuild charges descendants, so the re-run reads the children's events too. A child itself is not re-run (P6-D34) |

#### M62: rebuilding a run

- FR-208: **The rebuild** (P6-D31, P6-D34). `await Runner.reconstruct(run_id, tenant_id, project_id)` returns a `RunRecord`, read in one `REPEATABLE READ, READ ONLY` transaction, so a run still being written is read as one snapshot; it writes nothing. On the in-memory store it raises `RunNotReplayable('in-memory store')`, a new `AgentSDKError` FR-212 also raises; a run of another tenancy, or none, raises `RunNotFound`, a new `AgentSDKError`, naming no other tenancy's run. `PostgresTrace.reconstruct` keeps its contract.
  - **`RunRecord`** holds the run's row (status, owner, lease, usage, `cost_usd`, `parent_run_id`), its manifest, its task, its child run ids, its plan versions and node states if it has a plan, its `turns` in order, and the counted `skips` of anything it could not place.
  - **Turns.** Events are ordered by their own `sequence_no` and messages by theirs. Each `ModelCalled` opens a turn, which holds every event up to the next one; events before the first `ModelCalled` are held on the record itself.
    - **From M63,** a `ModelCalled` is joined to its `model_answers` row by `event_seq`, and its assistant message is the one that row's `message_seq` names (FR-211); a `ModelCalled` with no row was written before M63.
    - **Before M63,** assistant messages and `ModelCalled` events whose `purpose` is not compaction are paired in order; where there are more events than messages, an event directly followed by a `RunResumed` or by the terminal event, whose tool-call names do not match the next message's, has no message, and any other mismatch is a skip. A `ModelCalled` with no message (a HALT, a hook that raised, a crash at point (c) of a run written before M59) is a turn with no message. An assistant message with no `ModelCalled` (a crash after the message under a sink that cannot join its transaction) is a turn with no event, as FR-204 reads it. A pairing that cannot be decided is counted as a skip.
    - **A compaction:** its `ModelCalled` is a marked turn of its own; its summary is the USER message written in the transaction of its `ContextCompacted`, which names the artifact of what it replaced; a compaction `ModelCalled` with no `ContextCompacted` before the next `ModelCalled` has no summary.
    - **A tool call's events:** a `ToolCalled` or `WorkspaceCommandEnded` is matched to its call by `tool_call_id` within its turn, then by order, never by the key it carries, so the key rule (FR-209) has an independent witness.
    - **An interruption** belongs to the turn whose call its `message_seq` and `position` name (FR-211); before M63, to the turn whose `ApprovalRequested` or `ApprovalDecided` names it, else by `tool_call_id` within its run's turns, counted as a skip when ambiguous. An input-request interruption (FR-133) is placed by `tool_call_id` within its run's turns; it carries no `message_seq` or `position`, declared. Interruptions are selected by their own `run_id`, never `top_run_id`, and a child's approval events written to its parent's stream (FR-120) are skipped in the parent's turns, counted.
    - **USER messages the SDK wrote** (a re-ask, a summary, a lost-workspace notice) belong to the turn after which they were written. A stored `RunResumed` is placed by its sequence number.
  - **A `Turn`** holds its `ModelCalled`, its assistant message, each tool call of it with its result, its `ToolCalled` events and its key (FR-203), each interruption of the turn with its decision, and the workspace commands it ran. A turn left open at a crash or a lost lease carries its turn record (FR-202).
- FR-209: **The check** (P6-D31). `RunRecord.check()` returns a `CheckReport`: a list of `Discrepancy` (subject, expected, found), empty when the rebuild agrees with the stored state, and, per rule, how many subjects it examined and how many it exempted, so an empty list is never vacuous. It reads nothing more. A discrepancy is reported, never raised or repaired. Every exemption below is declared and counted. The rules:
  - **results:** every call of an assistant message with tool calls has exactly one result, in issue order, and no result exists for a call not issued. Exempt: a turn still open (its turn record names it), a `running` run, the last assistant message of a run that ended `cancelled` or `failed`, and a message whose `ModelCalled` stop reason is unfinished, since a hook may have changed it and the changed one is not stored;
  - **usage and cost:** for an ended run, the usage columns equal the sum of its own `ModelCalled` usage, and a non-null `cost_usd` equals the sum of its `ModelCalled` and `WorkspaceCommandEnded` costs, none of them null. A command's null cost counts as zero, as FR-197's rebuild counts it; a null `ModelCalled` cost makes the sum unknown and the run exempt. A null `cost_usd` is never a discrepancy (NFR-11). Exempt: a `running` run; a child ended `cancelled` by its parent's claim (FR-197's orphans), whose row holds no usage; a `failed` run whose usage columns exceed its `ModelCalled` sum, a billed call with no stored event: an `after_model` hook's failure whose lone `ModelCalled` write was swallowed, or a store failure in that write, which the stored rows cannot tell apart, declared (owner, M62). A run whose every billed call has its `ModelCalled`, a hook's failure or a HALT included, is checked;
  - **the end:** an ended run's status matches its terminal event, and no event follows that event (FR-50). Exempt: a child ended `cancelled` by its parent's claim, which has no terminal event; a `running` row with a stored terminal event, which `resume` will finish. A run finished from its stored terminal event (FR-204), whose row is written from it, is checked, since the stored rows cannot tell it from an abandoned run or a run of unknown cost, declared (owner, M62). A missing best-effort `RunFailed` or `RunCancelled` is reported;
  - **approvals** (interruptions of kind `tool_approval` only; input requests are counted exempt): an interruption's call has an `approve` if it has a result that ran: whether a call ran is judged by its stored `stage` from M63 (`ran` needs an `approve`; `approval` is a refusal), and before M63 by its `ToolCalled`, a non-null `started_at` meaning it ran; with no `ToolCalled` stored, a result whose source is `urn:agentsdk:decision:` or a `urn:agentsdk:tool-error:` of type `ToolApprovalCheckFailed` or `WorkspaceLost` marks a call that did not run; one of type `ToolCancelled` or `OutcomeUnknown`, which may have run, and any other, is counted unjudged; a `reject`, from any source, gives a result whose stage is not `ran`. A pending interruption belongs to a `running` run; one of a run ended by a cancel whose best-effort decision failed is reported;
  - **keys:** every `ToolCalled` of a call matched by `tool_call_id` (FR-208) carries the key recomputed from its message's `sequence_no` and its position (FR-203); no two calls' events carry the same key; every `ToolCalled` matches exactly one call, except an orchestrator's acceptance-criterion `ToolCalled` (id `criterion-...`, FR-75's `tool_succeeds`), which no model call issued and which is counted exempt, declared (owner, M62);
  - **turns:** `ModelCalled` turns, compaction excluded, rise by one;
  - **setup:** the manifest is present and the first message is a USER message, the run's task. Edited task text is not detected, since nothing else stores it, declared.

  Records written before a field existed (a run before M59 has no keys, before M63 no answers) are checked only for what they hold, each such skip counted.
- FR-210: **Example 51** (`scripts/51_reconstruct.py`), its `--offline` mode as example 46's, and on Postgres. It builds runs of each kind the store can hold — a plain run, a run with tool turns and a parallel batch, a paused and decided approval, a call refused at each of steps 1 to 3, a compaction, a delegating run and its child, a child cancelled as an orphan by its parent's recovery, a plan run, an MCP run, an MCP run whose server asks for input, answered once and cancelled once, a cancelled run, a `max_tokens` end, a budget-stopped run, a run recovered after a kill (example 49's crash points), an abandoned run, a run finished from its stored terminal event, a run still running — rebuilds each and checks it, expecting no discrepancy and every rule's examined count above zero over the set. It then alters one stored fact at a time, in place, on purpose-built runs deleted afterwards by their recorded ids — a result removed, a result out of order, a usage column changed, a cost changed, the terminal event removed, an event after it, a decision removed from a call that ran, a duplicate key, a turn number skipped, the manifest removed, the task moved — and expects the discrepancy that names it. It shows the snapshot: between two of the rebuild's reads, a barrier lets a second connection commit a message to the run; the barrier fires exactly once, the first rebuild does not see the message, and a fresh rebuild does. It asks for another tenancy's run and expects `RunNotFound` naming nothing of it. It counts every table's rows before and after each rebuild and expects them unchanged.

#### M63: recording for a re-run

- FR-211: **The recording** (P6-D32). In memory nothing is recorded; on Postgres, migration `0034` adds:
  - **`model_answers`**, one row per model call of a run, compaction calls included: `run_id`, `tenant_id`, `project_id` (a foreign key `(run_id, tenant_id, project_id)` to `runs`, deleted with it, its tenancy taken from the run row as `_insert_message` takes it), `ordinal` (`MAX + 1` for the run, computed inside the insert under the run's events lock), `event_seq` (its `ModelCalled`'s `sequence_no`, written in the same transaction; null under a sink that cannot join, whose run is rebuilt as before M63 and refused `not recorded`), `message_seq` (the assistant message's `sequence_no`, null for a call that stored none), `turn`, `purpose` (`turn` or `compaction`), `request_hash`, `stop_reason` (the provider's), `usage` and `cost_usd` (as its `ModelCalled` holds them), `message` JSONB (the response's message before the `after_model` hook, in the shape `messages` stores a message) and `structured_output` JSONB (as the response holds it). Keyed by (`run_id`, `ordinal`), and unique on (`run_id`, `event_seq`). Owned writes (FR-191, whose list is amended). A Postgres run under a custom session store that has no `append_turn` records nothing, and a re-run refuses it `not recorded`, declared.
  - **`request_hash`** is the SHA-256 of the canonical JSON (keys sorted, no whitespace, enums as their values) of the request the client receives, after any `before_model` hook: its messages (role, content, tool calls with id, name and arguments, tool results with id, content and `is_error`; provenance excluded), its tool schemas, its instructions, its output schema and its `model_settings`. `provider_state` and `metadata` are excluded. A request with a value canonical JSON cannot hold records `request_hash` null.
  - **Written with its `ModelCalled`**, on each path the session store writes it: inside `append_turn`'s transaction, which gains an optional keyword-only `answer` parameter, default None; for the `ModelCalled`-alone writes (an `after_model` HALT or raise, and a compaction call) by one new session-store method, `append_answer(run_id, sink, event, answer)`, which takes the sink as `append_turn` does and makes one store call that writes the event and the answer in one transaction, its failure handled as the event's alone is today (propagated on the HALT path, swallowed on the raise path); under a sink that cannot join, in the write after the message. A failed answer write fails the run where its event's would.
  - **Each call's stage and hash:** the executor's outcome for every call carries `stage` — `resolve`, `validate`, `permission`, `hook`, `approval`, `ready` (passed steps 1 to 5, its tool never begun), `ran`, `cancelled`, `unknown` or `lost` — and `call_hash`, the SHA-256 of the canonical JSON of the call after its `before_tool` hook (its id, name, arguments and `arguments_error`), null when step 5 produced no call; M63's sufficiency test includes arguments with numeric edge cases. The executor's per-call state records the step entered last: a failure, including one caught by `prepare`'s catch-all, takes the stage of the step entered last; a slot failure, a failed prepare-record or pause write on a call that needed no approval, and a `ToolBlocked` at step 6 are `ready`; `ran` means the tool's own code was invoked, not that `_CallState.ran` was set (a `ToolBlocked` at step 6 sets it first). Both hashes are computed on the store's worker thread, and `call_hash`, like a `request_hash` call's arguments, from the call as the store would return it (`_message_to_columns`, then `_message_from_row`), so JSONB's normalisation of numbers cannot make a stored and a re-run hash differ. Both travel with the outcome, not on `ToolResult`: the loop's results carry (result, stage, hash), and `append`, `append_lost`, `turn_prepared`, `paused_call_finished` and `append_pause` gain an optional keyword-only `stages` parameter, default None (one stage and hash for `paused_call_finished`, which takes one result), passed whenever the session store has `append_turn` (as the combined write is chosen), by which the TOOL message's results are written with both by `_result_to_json`; `paused_turns.finished` stores them, and `paused_turn`, `_continue_paused`, `abandon` and the lost-workspace write carry them, `abandon` giving a call never prepared stage `unknown` or `cancelled` and a null hash.
  - **Interruptions** gain nullable `message_seq` and `position`, the assistant message's `sequence_no` and the call's position; rows written before M63 have neither, declared.
  - **Tests** of M63 measure NFR-65's bound, and show the recording suffices: for runs of each kind FR-213 records, every model call has its row joined by `event_seq` and every result its stage; for an uncompacted, unrecovered run, each turn's request rebuilt from the stored history and the run's own spec through the loop's assembler hashes to its stored `request_hash`, and each stored `call_hash` equals the hash of the call in `paused_turns.prepared`, or the call rebuilt from `interruptions.request`'s `tool` and `arguments` and its post-hook id, where one exists. A further test strips `model_answers`, `stage`, `message_seq` and `position` from a purpose-built run and shows its rebuild and check hold as before M63, skips counted.

#### M64 and M65: re-running a run

M64 builds the re-run's model side — refusals, answers served and compared, budgets, the end and the stand-ins — on runs whose calls all ran; M65 adds the tool side: stages, call hashes, and decisions served.

- FR-212: **The re-run** (P6-D33 to P6-D37, P6-D40). `await Runner.replay(run_id, spec, config)` drives the run again in memory with the caller's spec and config, and returns a `ReplayResult`: its status, reason, output, events and `divergence`, None when every turn matched. Nothing is written to any store, the run's own included; no model, tool, MCP server, workspace provider or child run is called; compaction writes to an in-memory artifact store; no telemetry is exported. Each message the re-run holds is as the store returns it, so hashes and comparisons are like for like.
  - **Refusals,** in this order, before anything runs, each a `RunNotReplayable` naming its reason: the in-memory store; then, for a run not in the caller's tenancy, `RunNotFound` (FR-208); then `child`, `plan`, `budget_lease`, `not ended`, `mcp`, and `not recorded` — a model call of the run with no `model_answers` row, a null `event_seq` or a null `request_hash`, a stored result with no `stage`, or an ended run with no terminal event. No manifest field is compared (P6-D37).
  - **Model calls** are served the run's recorded answers in `ordinal` order, each with its recorded stop reason, usage and cost. Before an answer is served, its `purpose` is compared with the call the loop is making, then the request the loop built, after the caller's `before_model` hook (a compaction call runs none), is hashed and compared with `request_hash`; for a turn's answer, the caller's `after_model` hook then runs on it, and its result is compared with the stored assistant message. A compaction's answer passes through no hook.
  - **Tool calls** go through steps 1 to 5 as P6-D35 states, which decide only how far the call gets. For a stored stage of `cancelled`, `unknown` or `lost` nothing of steps 1 to 5 is compared: not the stage, the hash, nor whether the call needs approval or has a decision. A stored `ran` or `ready` requires the call to pass steps 1 to 5 and, if it needs approval, to have a recorded `approve`; a stored refusal stage requires the same stage; a stored `approval` with no interruption requires the call to need approval or its check to raise. A stored non-null `call_hash` is compared when the stored stage is `approval`, `ready` or `ran`. A call that needs approval is served its recorded decision, found by `message_seq` and position, standing decisions included, and never waits; a call whose stored stage is `approval` with no interruption (a failed check or pause write) is served its stored result without a decision. The stored result enters history, whatever the stage; its `ToolCalled` is emitted in memory from the call's last recorded `ToolCalled`, or from the result's `is_error` when the event was not stored. `after_tool` does not run.
  - **Budgets** are charged as the record charged them: each model call with its answer's usage and cost, each workspace call with the costs of its `WorkspaceCommandEnded` events, matched within its turn by `tool_call_id`, then by order; so a run stopped by its budget stops again where it did.
  - **Divergence** ends the re-run at the first of: the purpose, the request hash, the post-hook message, a call's stage, a call's hash, a call that needs approval with no recorded decision or that has one and no longer needs it (except where its stored stage exempts it, above), a model call the record does not have, or the end. `divergence` names the turn, the call's position if any, and the subject; the result's status is `failed` with reason `diverged`.
  - **The end:** status is always compared, and reason only from the stored terminal event. A recorded `cancelled` end, or a `failed` end the loop does not decide, is taken as recorded wherever the record ends, whether the loop would ask for another call or end itself, declared as not re-derived. A `failed` end is loop-decided when its stored reason is one of the loop's fixed reasons (FR-26's, `budget_exceeded`, `output_contract_violation`) or its last answer is of purpose `turn` and has no message (an `after_model` HALT or raise); a `max_turns_exceeded` end is always loop-decided; any other, a `before_model` HALT's hook-chosen reason included, is not. Otherwise the re-run reaches its own end, and its status, reason and output are compared with the record's: the record's output is the last assistant message's content for `completed`, for FR-26's reasons and for `output_contract_violation`, and otherwise None. A re-run that ends while the record has further model calls diverges with subject `end`.
  - **Declared:** clocks, ids and the adapter's retries are not reproduced (P6-D39); `after_tool`, `describe` and the output cap are not exercised. The response an `after_model` hook sees has no `provider_metadata`; its `provider_response_id` is served from the joined `ModelCalled`. A caller's spec or config naming MCP servers is refused `mcp` too.
- FR-213: **Example 52** (`scripts/52_replay.py`), its `--offline` mode as example 46's, and on Postgres with `FakeProvider` and with Docker; M64 builds its runs whose calls all ran, and M65 the rest. It records a plain run, a run with tool turns and a parallel batch, a call refused at each of steps 1 to 3, a run with an approval approved and one rejected, a standing decision, a failed approval check, a cancelled run, a run cancelled with a later call of its turn unprepared that needs approval, a run failed by a model error, a run whose budget stop depends only on model-call cost, one whose stop depends on a workspace command's cost, and a workspace run; re-runs each with its own spec and config and expects no divergence and the recorded end; then re-runs each with one change at a time — the instructions, a tool's schema, the `before_model`, `after_model` and `before_tool` hooks, a permission, a tool's `needs_approval`, the budget lowered and raised — and expects the divergence at the turn and subject the change first reaches. Every re-run stands behind a model client, tool, MCP server, provider, child-run driver and telemetry exporter that count their uses, and a store that refuses writes and counts each refused attempt; each count is zero after every re-run, and a control drives one live run through the same stand-ins and shows each count rise. Every table's rows are counted before and after.

#### M66: re-running compacted, recovered and delegating runs

- FR-214: **Resets and order** (P6-D33, FR-212 extended).
  - **At each stored `RunResumed`** the re-run resets what a resume resets — the compactor and its counters, the schema re-ask count. The lost-workspace notice belongs to the gap, between the assistant messages of two turns, in which a USER message equal to the notice FR-204 writes is stored; it is appended once at its stored position in that gap, after the gap's TOOL message or re-ask, before the next model call. Whether a re-ask follows a `RunResumed` is taken from the record, declared. It runs no recovery logic: the recovered turns' results are served as stored, `OutcomeUnknown` included.
  - **Superseded answers:** a compaction answer with no `ContextCompacted` between its `ModelCalled` and the next `RunResumed` was cut off (crash point (h)) and made again after the resume; it is skipped in `ordinal` order, its spend charged as FR-204 charged it.
  - **Compaction** runs as live against the in-memory artifact store; its summary is the recorded answer, compared as any.
  - **A delegating run** (P6-D40): `delegate_task`'s result is served as stored, and the children's recorded spend (their `ModelCalled` usage and cost and their `WorkspaceCommandEnded` costs) is charged to the parent's budget at the `delegate_task` call whose stored result names the child's `run_id`, exactly as FR-197's rebuild charges descendants; a child no stored result names (an orphan, a cancelled or unknown call, a rewritten result) is charged at the next stored `RunResumed`, or at the end of its turn; a descendant below a child is charged with it. A null child cost makes the parent's USD spend unknown, as FR-197's rebuild does, so a re-run may stop where the live run, whose released reservation returned only known spend, did not; the exact-stop runs of examples 52 and 53 use known costs, declared; example 52 shows a stop that depends on a child's spend reproduced.
  - Example 52 adds a compacted run, a run recovered at each of example 49's crash points, a run recovered with its workspace lost, one of whose calls needed approval, a run killed after a compaction and before its next turn, one killed at crash point (h), an abandoned run, a delegating run, and a run whose budget stop depends on a child's spend, and one change for each (the compaction policy's threshold, a hook seen only after a resume, `Delegation.approval`), each expected to diverge where it first reaches.

#### M67: the exit signal

- FR-215: **The exit signal** is a test and an example. `scripts/53_replay_contention.py`, its `--offline` mode as example 46's, runs general agents of two tenancies in several processes on one Postgres store, as example 50 does but offering no MCP tool except to the named MCP run, its processes killed at random points and their runs recovered or abandoned. Besides its random runs, which are not named, it builds, in each tenancy, named runs: a compacted run, a run with an output schema re-asked on both sides of a kill, one killed after a compaction and before its next turn, one killed at crash point (h), one recovered with its workspace lost, a budget-stopped run whose stop depends only on model-call cost, one whose stop depends on a workspace command's cost, one whose stop depends on a child's spend, a delegating run, a plan run, a run given a caller's `budget_lease`, an MCP run, a run with an approval approved, one rejected and one decided by a standing decision, a call refused at each of steps 1 to 3, a call whose `before_tool` hook rewrites its arguments, and a run held running at a pending approval. Each tenancy may hold further named runs, from example 52's and M66's run sets or made for the refusals below (the crash points, a failed approval check, a model error, a cancelled run, a delegating run held while its child runs), none naming an MCP server (M67, owner 2026-12-21). Its plan run is built as example 51 builds it and its `budget_lease` run as example 52 builds it (M67, owner 2026-12-20), not by a general agent, and every run but the named MCP run names no MCP server in its spec or config. Once every process ends, another process rebuilds and re-runs every run while a writer process of the example starts further runs in a third tenancy of its own, removed by recorded ids at the end. Each random run's re-run is refused with a reason FR-212 states or has no divergence, counted. The checks:
  - every run's rebuild has no discrepancy, each rule examining at least one subject over the set; and, on purpose-built runs of each tenancy altered one stored fact per rule, in place, and deleted afterwards by their recorded ids, each rule reports the discrepancy that names it;
  - every run the example names as re-runnable re-runs with no divergence and its recorded end, a refusal of one failing the check, and the number re-run is at least the number named;
  - for each comparison of FR-212 and FR-214, one run re-run with one change diverges at the exact turn and subject the change first reaches, and no other run's re-run is affected; where a comparison has branches, each has its own changed run: a tool's `needs_approval` flipped both ways, a permission that now refuses a call that ran, and one that now allows a call refused at each of steps 1 to 3;
  - runs altered to each `not recorded` condition (a `model_answers` row deleted, a null `event_seq`, a null `request_hash`, a result's `stage` removed, the terminal event removed) are each refused `not recorded`; a running child is refused `child`, showing the order; a running, child, plan, `budget_lease` or MCP run is refused as FR-212 states, and an in-memory `Runner`'s `reconstruct` and `replay` raise `RunNotReplayable('in-memory store')`, each refusal asserted by its exact reason;
  - a rebuild or re-run writes nothing, shown by every table's row count over the two re-run tenancies (`claim_leases` by the key prefix example 50 removes them by) unchanged, and each stand-in's use count is zero after it;
  - a run still being written is rebuilt as one snapshot, shown by the barrier FR-210 uses;
  - nothing of one tenancy is rebuilt from the other, and nothing of one tenancy is re-run from the other.
  - **Checked against the store and each process's own output,** each check naming its subject with a witness independent of the property (KNOWLEDGE-1afcf6b2): ten times on `DockerProvider` before review, and on `FakeProvider` in the gates, under DECISION-a00773b0 and DECISION-a7d6a1f5.

### Phase 6, increment 3a: structured output, prompt caching and token streaming (M68 to M70)

The owner paused replay after M62 (2026-12-02) to close three gaps found by comparing the SDK
with the Claude Agent SDK and the OpenAI Agents SDK, so that what both treat as basic is there and
works with any provider that speaks the OpenAI-compatible format. Replay (M63 to M67) resumes after this increment,
so its recording (FR-211) covers the final request shape.

**What exists** (inventory of 2026-12-02, read from the code):
- **Structured output is mostly built.** `RunConfig.output_schema` (FR-79) puts the schema in the
  instructions (`context.py`, `_schema_instruction`), sends it as `response_format` `json_schema`
  named `answer` (`openai_compatible.py`, `build_payload`), retries the call once without
  `response_format` when the provider refuses it (`_send`), validates the final answer with
  `jsonschema`, re-asks once, and then fails the run `output_contract_violation` (`loop.py`, FR-71).
  Missing: the caller receives only the text (`RunResult.output`) and must parse it again; the
  schema is sent without `strict`, so no provider constrains its decoding to it; and
  `ModelResponse.structured_output` exists but is never set.
- **Caching is half built.** `Usage` carries `cache_read_tokens` and `cache_write_tokens`, read
  from every form the gateway reports (FR-29), and `ModelPricing` prices both classes (FR-30).
  Missing: no request carries a cache marker. In the comparison of 2026-11-10 (same model, same
  gateway, 42 tasks, 3 repetitions), the Claude arm read 4,572,149 of its 5,126,264 prompt tokens
  from cache, and this SDK read none of its 1,939,566. It used 61% fewer tokens and cost 46% more
  ($2.40 against $1.64).
- **No token streaming.** `_post` sends with httpx's `stream=True` only to read the status before
  the body, then reads the whole body; nothing reaches the caller before a model call ends.
  `RunHandle.events()` (FR-48) streams `RunEvent`s, which are numbered and stored, not text.

| Decision | Choice |
|---|---|
| P6-D41 Order | M68 and M69 come before M63. Cache markers exist only in the wire payload and never enter `ModelRequest`, so they never enter FR-211's request hash; `strict` does enter the request, so the hash covers it. |
| P6-D42 Structured result | `RunResult.structured` holds the parsed JSON document, not a typed object: no Pydantic or other model library (NFR-6). A caller still passes a JSON Schema as a mapping. |
| P6-D43 Strict | Opt-in, `RunConfig.strict_output`, default `False`. A strict schema must fit the provider's subset (OpenAI: every property required, `additionalProperties: false`); turning it on by default would turn schemas that work today into refusals. The SDK never rewrites a caller's schema. |
| P6-D44 Cache markers | On by default on the client, `OpenAICompatibleModelClient(cache_prompts=True)`, so no caller needs to know how a provider caches (owner, 2026-12-02: provider-agnostic). Anthropic models, direct, on Bedrock or through LiteLLM, cache only a prefix that is marked; OpenAI and others cache automatically and ignore or refuse the field. A refusal is handled as a refused `response_format` is: the call is made once more without markers, and that client sends none again. `cache_prompts=False` sends none. The marker is the client's because it is a property of the wire, not of the run. |
| P6-D45 Breakpoints | Two of the four Anthropic allows: the system message, which caches the tools and instructions before it, and the last wire message that holds text, which caches the history so the next turn reads it. Type `ephemeral`, the provider's default lifetime. |
| P6-D46 Proof | The ADR-12 comparison is run again with markers on, both arms, as on 2026-11-10. It measures; it sets no cost target. |
| P6-D47 Streaming | A side channel. The client streams the wire and assembles the same `ModelResponse` it returns today, so the loop, hooks, events, stored rows, recovery and FR-211's recording see a streamed call exactly as an unstreamed one. Text pieces go only to the run's live `RunHandle`, never to a store, a sink or telemetry. Only assistant text is streamed, not tool-call arguments. |
| P6-D48 Opt-in streaming | `RunConfig.stream_text`, default `False`: a run that nobody watches sends what it sends today. The loop hands the client a callback through a context variable set around its own turn calls, so `ModelClient.send` keeps its signature and every existing client, fake or real, works unchanged; a compaction's call and a child's calls stream nothing. |
| P6-D49 Process | Lighter (owner, 2026-12-02): one review round per milestone; unit and regression gates for M68 and M69; M70 adds the Docker gate, since it is the increment's exit and touches the loop around cancellation. |

- FR-216: **The structured result** (M68, P6-D42). `RunResult` gains `structured`, default `None`.
  For a run whose config sets `output_schema` and that ends `completed`, it is the JSON document
  `output` parses to, which FR-71 has already validated; otherwise `None`, a run with no schema
  and a run that ends any other way included. Every path that returns a `RunResult` sets it:
  `run`, a handle's result, `resume` and recovery. It is derived from `output` and is not stored.
  A run whose config sets `output_schema` records in its `RunStarted` payload an `output_contract`:
  the SHA-256 of the schema as canonical JSON (keys sorted) and its `strict_output`. `resume`
  refuses `mismatch: output_schema` when the resuming config's contract differs from the one
  recorded, a schema added or dropped included; a run started before M68 recorded none, so it
  resumes only without a schema (owner decision, 2026-12-02).
- FR-217: **Strict output** (M68, P6-D43). `RunConfig.strict_output`, a `bool`, default `False`,
  refused at construction by field name as FR-79 refuses `output_schema`: a value that is not a
  `bool`, and `True` with no `output_schema`. It is carried on `ModelRequest` beside
  `output_schema`. When it is `True`, the `json_schema` that `build_payload` sends carries
  `"strict": true`. A provider that refuses it is handled as a refused `response_format` is
  today: the call is made once more without `response_format`, and the instructions and FR-71's
  re-ask still govern.
- FR-218: **Cache markers** (M69, P6-D44, P6-D45). `OpenAICompatibleModelClient` gains
  `cache_prompts`, a keyword-only `bool`, default `True`, refused when not a `bool`. When it is
  `True`, `build_payload` writes the system message's content, and the content of the last wire
  message whose content is a non-empty string, as a list of one text part carrying
  `"cache_control": {"type": "ephemeral"}`. Nothing else changes: `ModelRequest`, hooks, stored
  messages, events, usage parsing and pricing are as before, and the cache tokens a response
  reports are costed by FR-30's classes. A prompt shorter than the model's minimum cacheable
  length is sent marked and is simply not cached. A 4xx whose text names `cache_control` is a
  refusal: the call is made once more without markers, inside the same `send`, and the client
  sends no marker again. A refusal is never a failed run.
- FR-219: **The measurement** (M69, P6-D46). The ADR-12 harness takes the client option, and
  `evals/adr12/reports/adr12-comparison-<date>.json` and `.md` record a run of all 42 tasks, 3
  repetitions, both arms, with markers on in this SDK's arm. The report adds each arm's total
  cache-read and cache-write tokens, and compares its totals with those of 2026-11-10.
- FR-220: **Text deltas** (M70, P6-D47, P6-D48). `RunConfig.stream_text`, a `bool`, default
  `False`, refused at construction when not a `bool`. `RunHandle.text()` returns an async
  iterator of `TextDelta`, a public frozen type with `turn` (the loop's turn number), `attempt`
  (1 and up: a call the client retries starts again at the next attempt) and `text` (a non-empty
  `str`). Like `events()`, it yields every delta from the run's first, whenever it is called, then
  each new one, and ends when the run ends; cancelling it does not cancel the run. A run with
  `stream_text` off, a run driven by `Runner.run`, and a run whose client does not stream yield
  none. Deltas are what the model sent, before the `after_model` hook; the turn's answer is what
  `RunResult`, `ModelCalled` and the stored messages hold. A cancelled or failed call's deltas are
  not an answer.
- FR-221: **The streamed wire** (M70). While the context variable holds a callback,
  `OpenAICompatibleModelClient` sends `"stream": true` and `"stream_options": {"include_usage":
  true}`, reads the server-sent events, calls the callback with each piece of `delta.content`,
  and assembles from the chunks the body `_parse` reads today: the content, each tool call by
  `index` (id, name and arguments joined), the finish reason, the usage chunk and the response
  id. Every error class is as for an unstreamed call (FR-33), a stream cut before its end is
  `ModelProviderUnavailable`, and a malformed chunk is a `ModelError`. A 4xx whose text names
  `stream` is a refusal: the call is made once more unstreamed, the client never streams again,
  and the whole content reaches the callback as one delta. With no callback, the client sends
  what it sends today.

### Phase 6, increment 4: the VM workspace provider (M71 to M74)

The owner asked on 2026-12-04 for agents that work in a virtual machine, after comparing the SDK
with the Claude Agent SDK and the OpenAI Agents SDK. Increment 4 adds a second real
`WorkspaceProvider`: each workspace is its own VirtualBox VM, so a run's commands are behind a
kernel of their own, not only a container's namespaces. The workspace tools, approvals, plans,
compute charging, lifetime, reaping, records and crash recovery are the `WorkspaceManager`'s and
work unchanged over it (P5-D2). Replay (M63 to M67) resumes after M74.

**The study** (2026-12-04, this host: Windows 11 Home, 16 GB, Docker Desktop with Hyper-V on,
VirtualBox 7.0.8, Ubuntu 24.04 cloud image checked against Ubuntu's published SHA-256):
- VirtualBox runs under Hyper-V through Windows' hypervisor platform; it is slow but works.
- The template's first boot, with cloud-init seeded over a localhost HTTP server, took 115 s. A
  linked clone of its snapshot is made in 0.15 to 0.17 s and boots to SSH in about 65 s (40 s in the
  guest once snapd, apport and grub's units are masked; 52 s without). A clone given new MAC
  addresses has no network, because the image's netplan matches the template's MAC: clones keep them.
- One command run over SSH as a transient systemd unit takes about 1.05 s, against Docker's ~0.4 s;
  the SSH handshake is most of it.
- Inside the VM a unit with `PrivateNetwork=yes` sees only `lo`: the NAT host (`10.0.2.2`, which is
  the host's loopback, so its PostgreSQL port) and the internet are unreachable. `ProtectSystem=strict`
  leaves `/` read-only. `MemoryMax` with `MemorySwapMax=0` ended an allocator with the unit result
  `oom-kill`, and its CPU time was reported. `TasksMax=64` stopped a fork loop at 63. `sudo` is refused
  under `NoNewPrivileges`. A command that ignored SIGTERM and left its session was gone, with every
  process, after `systemctl kill --signal=SIGKILL` of its unit. Stdin and the exit code pass through.

| Decision | Choice (P6-D50 to P6-D59, 2026-12-04) |
|---|---|
| P6-D50 Scope and order | The owner chose VirtualBox, and on 2026-12-04 the whole increment before replay: M71 (the provider) and M72 (tools, plans and the hostile-code check on it), then M73 (egress) and M74 (snapshots and sandboxed MCP servers), then replay (M63 to M67), which calls no workspace provider and so does not depend on the order. M73 and M74 are specified, and their requirements approved, once M72 is done. Until then a VM workspace refuses egress, snapshots and sandboxed MCP servers by name. |
| P6-D51 Backend | `VirtualBoxProvider`, driving the `VBoxManage` CLI and the system OpenSSH client as `asyncio` subprocesses with argument lists, never a shell. No runtime dependency is added (NFR-6). It is a `WorkspaceProvider` (FR-138); the manager is its only caller. |
| P6-D52 One VM per workspace | A workspace is a linked clone of a template's snapshot, started headless, keeping the template's MAC addresses. Its `/workspace` is the VM's own disk. One VM serves every command of its workspace, each command in its own transient unit (P6-D54). |
| P6-D53 The template | Built once by `scripts/vm/build_template.py` from an Ubuntu 24.04 cloud image whose SHA-256 it checks against Ubuntu's published sum, seeded over a localhost-only HTTP server, then powered off and snapshotted. `WorkspaceSpec.image` names it as `<template>@sha256:<hex>`, the SHA-256 of its base disk computed at build and kept in the template's extradata; a spec whose digest is not the template's fails the workspace `WorkspaceUnavailable`. `WorkspaceSpec` is unchanged: the reference has the form P5-D6 already requires. |
| P6-D54 A command | Run over SSH as root as `systemd-run --wait --pipe` of a transient unit named for its command id, with: `User=agent`, `WorkingDirectory=/workspace`, `PrivateNetwork=yes`, `NoNewPrivileges=yes`, an empty `CapabilityBoundingSet`, `ProtectSystem=strict`, `ReadWritePaths=/workspace`, `ProtectHome=yes`, `TemporaryFileSystem=/tmp` sized `tmp_bytes`, `PrivateDevices=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, `ProtectProc=invisible`, `MemoryMax` and no swap, `TasksMax` from `pids`, `CPUQuota` from `cpus`, and CPU accounting. Fixed, never configurable down, as P5-D6 is. A timeout or a cancel is `systemctl kill --signal=SIGKILL` of the unit, the total kill. |
| P6-D55 Transport | Key-only SSH to `127.0.0.1` on a port the clone's NAT forwards, with the template's host key pinned in a known-hosts file the provider writes, so a different listener on that port is refused. The client key is the provider's, made by the build script. A `WorkspaceSpec.env` value reaches a command through a root-only file in the VM written over SSH's stdin, never on a command line. |
| P6-D56 Lifetime | A clone is named `agentsdk-ws-<workspace_id>` and carries FR-151's labels as VirtualBox extradata. `list_owned` reads them; `remove` powers the VM off and deletes it with its disk; reaping is FR-151's. A VM without the labels is never touched. |
| P6-D57 Setup bound | A provider may name its own setup bound, `setup_seconds`; the manager uses it in place of `SETUP_SECONDS` where it bounds a creation, an import or a start. `VirtualBoxProvider`'s is 300 s, from the measured 65 s boot under concurrent creation. Docker and the fake keep 120 s. |
| P6-D58 Cost | Declared: a VM workspace takes about a minute to create and a second a command on this host. A pool of booted VMs is not built. |
| P6-D59 Process | Lighter, as P6-D49: one review round per milestone. M71's gates are unit, regression and `vm`; M72's add Docker, since it is the increment's exit for now. |

- FR-222: **The template** (M71, P6-D53). `scripts/vm/build_template.py --name NAME --out DIR`
  downloads the Ubuntu 24.04 cloud image, refuses it unless its SHA-256 equals the published sum,
  makes the provider's SSH key pair in `DIR`, creates and boots a VM seeded by a NoCloud HTTP server
  bound to `127.0.0.1` only (root by key only, password login off, user `agent` uid 1500 without
  sudo, `/workspace` owned by it, the units the study names masked, cloud-init disabled after its
  first run), records the template's SSH host key, powers it off, snapshots it `base`, and writes the
  base disk's SHA-256 to its extradata. It prints the `WorkspaceSpec.image` to use. It touches no VM
  but the one it creates, and fails, naming the step, if any step fails.
- FR-223: **The provider** (M71, P6-D51, P6-D52, P6-D55, P6-D56).
  `VirtualBoxProvider(template, key_path, *, vboxmanage=None, ssh="ssh")` is exported from
  `agentsdk.workspace.virtualbox`, `name` `"virtualbox"`. `create` clones the template's `base`
  snapshot linked, sets the VM's memory to `memory_bytes` plus 512 MiB and its CPUs to `cpus` rounded
  up, forwards a free local port to its SSH port, starts it headless and waits for SSH within the setup
  bound; a missing `VBoxManage`, template or snapshot, a digest that differs, or a VM that does not
  answer fails the workspace `WorkspaceUnavailable`, naming the cause's class, and removes what it
  made. `remove` and `list_owned` act as P6-D56 states.
- FR-224: **Commands** (M71, P6-D54). `run` runs `argv` as P6-D54 states with `stdin`, keeping each
  stream up to `max_output_bytes` and counting what it produced, and returns `CommandOutcome`: the
  exit code; `killed` `"timeout"` or `"cancelled"` after the unit's kill; `killed` `"limit"` with
  `limit` `"memory_bytes"` when the unit's result is `oom-kill`; and `cpu_seconds` from the unit's
  CPU usage, charged by FR-156's rule. `kill` kills the unit and raises when it may still run. An SSH
  or VM failure raises `WorkspaceUnavailable`.
- FR-225: **Files** (M71). `import_`, `export`, `list` and `size` move tar streams over SSH and read
  the workspace as `DockerProvider` does, through the same host-side checks (P5-D8, FR-143): regular
  files and directories only, the same bounds, the same errors.
- FR-226: **Not yet** (M71, P6-D50; its egress refusal lifted by FR-232 at M73, its snapshot and
  sandboxed MCP refusals by FR-234 and FR-235 at M74). On
  `VirtualBoxProvider` a spec with `egress` fails the
  workspace `WorkspaceUnavailable("egress: not supported by virtualbox until M73")`; `snapshot`,
  `remove_snapshot` and a spec's `from_snapshot` raise it naming M74, and `list_snapshots` returns
  none; `stop_egress` and `start_egress` do nothing for a workspace without egress. A sandboxed MCP
  server on a VM workspace is refused naming M74. `release` is not provided, as FR-205 allows.
- FR-227: **The setup bound** (M71, P6-D57) as P6-D57 states, read once per provider. The
  workspace tools' executor deadline (FR-148) uses the same bound.
- FR-228: **Example 54** (`scripts/54_vm_workspace.py`, M71) runs example 33's agent on
  `VirtualBoxProvider`: a command's output, a non-zero exit, a refused bound, a written and exported
  file, the hardening in force read from inside a command (`lo` only, `/` read-only, the user, the
  limits), and the records of FR-140. It runs live with VirtualBox and a template, prints
  `[SKIP] virtualbox not ready` otherwise, and runs on `FakeProvider` offline in the gates.
- FR-229: **Tools, plans and the hostile-code check on a VM** (M72). Examples 34 and 35 run on
  `VirtualBoxProvider` live, as they run on Docker. Example 36's hostile plan takes
  `--provider virtualbox`, where its host probe is `10.0.2.2:5432`, and every check FR-154 states
  holds on it, three times live as a test marked `vm`, a child `Runner` process killed mid-command
  and its VMs reaped by the next `Runner`.

#### M73: egress on a VM

**The study** (2026-12-06, a workspace VM from M72's template: Ubuntu 24.04, kernel 6.8, systemd
255, nftables 1.0.9). The SDK's proxy program (FR-161), written into the VM over SSH's stdin and run
by `python3` 3.12 as a transient unit with `DynamicUser=yes`, 64 MiB, 32 tasks and half a CPU,
listened in 1.8 s, and its reports reached the host on the SSH session's stdout. A command unit
without `PrivateNetwork`, with `IPAddressDeny=any` and `IPAddressAllow=127.0.0.1`, fetched
`https://example.com` through it (`200`, its tunnel's bytes reported) and was refused an unlisted host
(`403`, `not_listed`), while a direct connection to a public address, the host's `10.0.2.2:5432`, the
NAT's DNS `10.0.2.3:53` and a name lookup all failed. The VM's own SSH server on `127.0.0.1:22`
was still reachable under that unit filter alone; an `nftables` rule letting user `agent` (uid
1500) reach only `127.0.0.1:3128` closed it, the rest unchanged. Passing the program on the SSH
command line failed (the Windows side mangles its quotes), and a proxy unit outlives the SSH
session that started it.

| Decision | Choice (P6-D60 to P6-D63, 2026-12-06) |
|---|---|
| P6-D60 Where the proxy runs | Inside the workspace's own VM, as P5-D19 puts it inside the workspace's own image: FR-161's program unchanged but for one setting, the address it listens on, so on a VM it listens on `127.0.0.1` alone. It runs as the transient unit `agentsdk-proxy.service` with `DynamicUser=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateDevices=yes`, `PrivateTmp=yes`, `MemoryMax=64M` and no swap, `TasksMax=32` and `CPUQuota=50%`, FR-160's fixed limits; its CPU is charged to no run. Not on the host: there a command would need a route to `10.0.2.2`, which is the host's loopback and so its database. |
| P6-D61 A command with egress | Its unit drops `PrivateNetwork=yes` for `IPAddressDeny=any` and `IPAddressAllow=127.0.0.1`, every other P6-D54 property unchanged, and gets `HTTPS_PROXY` and `https_proxy` naming the proxy with its own token (DECISION-88dea779) through its root-only env file (P6-D55). Before the proxy starts, the VM gets an `nftables` table `agentsdk` whose output rule lets uid 1500 reach `127.0.0.1:3128` and drops every other packet it sends, IPv4 and IPv6. A command without egress keeps `PrivateNetwork=yes`. Declared: in the VM's network namespace a command with egress can reach abstract Unix sockets, which `PrivateNetwork` would hide. |
| P6-D62 The proxy's lifetime | Started over one SSH session the provider keeps open, whose stdout carries the proxy's reports to the manager as `DockerProvider`'s attached output does (FR-162). Stopping it is `systemctl stop agentsdk-proxy` over a second session, so each tunnel reports its bytes before the first session ends. That session ending otherwise is the proxy's death (FR-160): the unit is stopped, `proxy_ended` recorded, and later commands refused. Starting it stops any unit a dead process left first. |
| P6-D63 Process | Lighter, as P6-D59: one review round. M73's gates are unit, regression, Docker (FR-161's program gains a setting) and `vm`. |

- FR-230: **The proxy on a VM** (M73, P6-D60, P6-D62). `VirtualBoxProvider.create` with a spec
  naming `egress` writes the `nftables` table of P6-D61, writes FR-161's program to
  `/run/agentsdk-proxy/proxy.py` over SSH's stdin, starts the proxy as P6-D60 states with the
  spec's allow list and the provider's `max_connections`, and waits for its `listening` line within
  the setup bound; a proxy that does not listen fails the workspace `WorkspaceUnavailable`, naming
  why, and removes the VM. `watch_egress` passes each report with its token made a command id, as
  FR-162 states, and FR-160's rules hold: a token names its command only while it runs, a proxy
  that dies is recorded and its workspace refuses every later command, and its connection cap is
  the provider's. FR-161's program takes an optional `listen` address; without it, it listens as before.
- FR-231: **A command with egress** (M73, P6-D61). On a workspace with egress each command runs
  as P6-D61 states. From inside it, only the proxy is reachable: a public address, the host's
  `10.0.2.2`, the NAT's DNS `10.0.2.3`, the VM's own services on loopback and a name lookup all fail.
- FR-232: **Stopping and starting egress** (M73, FR-193, FR-199). `stop_egress` kills the
  workspace's commands and stops its proxy as P6-D62 states, keeping the VM; `start_egress` adopts a
  running VM as M71's does and, when its spec has egress, starts its proxy again as FR-230 states.
  FR-226 no longer refuses `egress`.
- FR-233: **Example 38 on a VM** (M73). `scripts/38_egress.py` takes `--provider virtualbox`.
  Every check FR-163 states holds on it, the host check probing `10.0.2.2:5432` and the gateway
  check `10.0.2.3`, and it adds one: the VM's SSH server on `127.0.0.1:22` is unreachable. Each check
  that fails inside has its control, run as root in the VM outside any command's unit: the address
  the proxy reached, the host's port, the NAT's DNS and the SSH server each answer it. There is no
  neighbour check: each VM sits behind a NAT of its own, so no other workspace has an address it
  could try; the example says so in place of the check.

#### M74: snapshots and sandboxed MCP servers on a VM

**The study** (2026-12-07, two workspace VMs from M72's template, booted together in 86 s). A
workspace holding a 20 MB random file, a folder of mode 0750, a name with spaces, a relative link
and a link to `/etc/passwd` was packed by the VM's `tar -cf - .` in a hardened unit (P6-D54) and its
stream read on the host: 20,008,960 B in 5.7 s. The same stream, given to `tar -xpf -` in a hardened
unit of the second VM, was written in 4.4 s: both links came back as links with their targets, the
mode, the owner `agent`, the name and the file's SHA-256 unchanged, and `size` read the same on
both. A stdio program run over SSH as `systemd-run --wait --pipe` of a hardened unit answered three
JSON lines, the first 1.5 s after the SSH client started; its stdin's end ended it and its unit; the
SSH client killed ended the unit within 5 s. M73's study found that a unit which reads no stdin
outlives its SSH session.

| Decision | Choice (P6-D64 to P6-D68, 2026-12-07) |
|---|---|
| P6-D64 Where a snapshot lives | On the host, as a file the provider owns, not inside VirtualBox: a VM's snapshot belongs to its VM and goes with it, and a linked clone of one pins its VM, while FR-168's snapshot outlives its workspace. `VirtualBoxProvider(..., snapshot_dir=None)` keeps each as `<snapshot_id>.tar` beside a `<snapshot_id>.json` holding its labels and size, in `snapshots` beside the key unless named. The tar is written by the VM's own `tar` and read only by another VM's: the host stores its bytes and never unpacks them, so links come back as links, as Docker's `cp -a` keeps them (P5-D24). Declared: a tenant's snapshot is a file on the host's disk under the provider's folder, readable by the account that runs the SDK. |
| P6-D65 Taking and starting from one | `snapshot` measures the workspace as `size` does, then streams its `tar -C /workspace -cf - .`, run in a hardened unit, into `<snapshot_id>.tar.part`, cut and failed past the measured size plus a quarter plus 1 MiB (tar's headers), and moves it into place, its `.json` written last, so a half-written snapshot is never listed. `create` with `from_snapshot` boots its VM, then streams the file into `tar -C /workspace -xpf -` in a hardened unit, as user `agent`; FR-169's bound is the manager's, unchanged. Neither holds the snapshot in memory. A snapshot id that is not a plain name (letters, digits, `.`, `_`, `-`, not starting with `.`) is refused before any path is made. |
| P6-D66 A sandboxed MCP server | Its own workspace VM, as on Docker it is its own container over its own volume (P5-D21): `server_launch` returns the SSH client, key-only with the host key pinned (P6-D55), running the server as `systemd-run --wait --pipe` of a transient unit `agentsdk-srv-<uuid>` with every P6-D54 property but `RuntimeMaxSec` (a server lives as long as its `Runner` holds it), its `env` through a root-only file written over SSH's stdin first, and its stdio the SSH session's. A restart after a crash (FR-125) kills every earlier `agentsdk-srv-*` unit of its VM first. With egress it gets a proxy URL whose token names no command, so its connections are recorded with none (DECISION-61aed587). Its VM is removed with it, which ends a server that ignores its stdin's end. Declared: a sandboxed server on a VM costs its `Runner` a VM's boot, about a minute, when it connects. |
| P6-D68 A start from a snapshot | Bounded by the setup bound plus `SNAPSHOT_SECONDS`, the bound taking a snapshot already has, wherever the manager bounds a creation, and the workspace tools' deadline with it (DECISION-e799700b); every other start keeps P6-D57's bound. Measured (2026-12-07): a 2,097,156,096 B snapshot was taken in 335 s and started from in 238 s, boot included; a 3,040,874,496 B one was taken in 486 s, inside taking's bound, and started from in 303 s, past the 300 s setup bound alone, its file's digest unchanged. Without this, a snapshot could be taken that no workspace could start from, and Docker's copy had 120 s. The manager does it, so it holds for every provider (owner, 2026-12-07). |
| P6-D67 Process | Lighter, as P6-D63: one review round. M74's gates are unit, regression, Docker (the increment's exit) and `vm`. Replay (M63 to M67) follows it. |

- FR-234: **Snapshots on a VM** (M74, P6-D64, P6-D65). `VirtualBoxProvider.snapshot`,
  `remove_snapshot` and `list_snapshots` act as P6-D64 and P6-D65 state, and `create` with a spec's
  `from_snapshot` starts the workspace as the snapshot's copy; FR-168's and FR-169's rules hold
  unchanged through the manager: the size refusal, the records, release, reaping and the tenancy
  check. A snapshot that does not exist fails the workspace `WorkspaceUnavailable` before its VM is
  made; a copy that fails, in either direction, fails its call `WorkspaceUnavailable`, naming why,
  and leaves no file and no VM of its own behind. FR-226 no longer refuses snapshots.
- FR-235: **Sandboxed MCP servers on a VM** (M74, P6-D66). `McpServer(..., workspace=...)` with a
  `Runner` on `VirtualBoxProvider` runs its server as P6-D66 states; FR-164 to FR-166 hold
  unchanged: its files imported first, its workspace recorded scope `server` with no run, its
  lifetime its `Runner`'s, its results untrusted MCP content, and its egress only its spec's. A
  server command line past the 32,767 characters Windows allows fails `WorkspaceUnavailable`. FR-226
  no longer refuses sandboxed MCP servers.
- FR-236: **Example 40 on a VM** (M74). `scripts/40_snapshots.py` takes `--provider virtualbox`,
  and every FR-170 check holds on it live.
- FR-237: **Example 39 on a VM** (M74). `scripts/39_sandboxed_mcp.py` takes `--provider
  virtualbox`. Every FR-167 check holds on it live, the host check probing `10.0.2.2:5432`, each
  with its control run as root in the VM outside the server's unit. There is no neighbour check,
  for M73's reason (FR-233); the example says so in place of the check.
- FR-238: **A start from a snapshot's bound** (M74, P6-D68). A run's workspace whose spec names
  `from_snapshot` is ready within the provider's setup bound plus `SNAPSHOT_SECONDS`, or fails
  `WorkspaceUnavailable` naming that sum; its workspace tools' deadline is computed from the same
  sum. Every other workspace keeps the setup bound and the deadline it had.

## Non-functional requirements

- NFR-1: Provider-agnostic. Switching between `openai.*`, `bedrock.*`, `azure.*`, and `vertex_ai.*` models is a configuration change only — no SDK source file changes, no new adapter.
- NFR-2: Multi-tenant by construction. Every row in every table carries non-null, indexed `tenant_id` and `project_id`.
- NFR-3: Auditable. Any completed run reconstructs from `runs` + `messages` + `run_events` together. Events alone are explicitly not the source of truth.
- NFR-4: No credential ever reaches model context, a persisted row, or a `RunEvent` payload.
- NFR-5: The public API surface is `AgentSpec`, `RunConfig`, `Runner`, `RunResult` only. No internal collaborator is imported by application code or by the golden eval.
- NFR-6: No runtime dependency on LangGraph, Claude Agent SDK, or OpenAI Agents SDK. The SDK must import and run with none of them installed.
- NFR-7: Phase 0 interfaces are chosen so Phases 2–6 add fields and implementations rather than replace contracts.
- NFR-8: Persistence is not the concurrency ceiling. With several runs executing concurrently against a model client that performs no network I/O, the worst single event-loop stall stays under 50 ms, and wall-clock time stays within 3x the same workload run entirely in memory. Measured today: 1008 ms worst stall and roughly 30x wall time.
- NFR-9: Example-only dependencies (the MCP client library) live in `scripts/requirements.txt` and the package's `examples` extra, never in the SDK's runtime dependencies, so NFR-6's guarantee that the SDK imports with nothing extra installed is unchanged.
- NFR-10: The repository carries a README describing what Phase 0 and M7 actually do and what they do not -- no streaming, subagent orchestration, native MCP, sandboxing, human approvals, context compaction, budgets or resume -- an MIT `LICENSE`, and a `.env.example` naming every variable the SDK and examples read, with no values.
- NFR-11: Accounting never fails a run and never guesses. Token and cost computation cannot raise on any value `Usage` or `ModelPricing` can hold. `cost_usd` is either None or a finite, non-negative `Decimal`, including when counts are inconsistent (cache tokens exceeding prompt tokens) or negative.
- NFR-12: A run that sets none of M9's options sends the same request payload it sent before M9. The existing tests pass unchanged, and any edit a test needs is listed and justified in the review prompt.
- NFR-13: The built-in tools add no runtime dependency beyond `httpx` and the standard library (NFR-6, NFR-9).
- NFR-14: No input a model can send to a built-in tool raises past the executor or blocks the event loop, and no refusal message discloses content or a resolved path outside the tool's confinement.

- NFR-15: Phase 2's first increment keeps existing behaviour. A turn with at most one tool call, and any run with `max_concurrent_tools=1`, sends the same request payloads and produces the same history and events as before Phase 2, apart from the envelope `tool_call_id` FR-44 populates on `ToolCalled` events, the payload fields FR-57 adds, the carry-overs FR-47 closes, and one ordering FR-44 requires: under `max_concurrent_tools=1` a batch of `concurrency_safe` calls still passes every call through steps 1 to 5 before the first executes, so `before_tool` sees every call of the batch first, and a call refused at those steps records its `ToolCalled` before the events of calls issued ahead of it, while history and the results the model receives keep issue order (owner decision, 2026-09-14, M11 review A1). A run whose tools do not declare `concurrency_safe` is likewise unchanged. The existing tests pass unchanged, and any edit a test needs is listed and justified in the review prompt; the increment already expects edits to `tests/test_golden_eval.py` (cleanup, NFR-16) and to `tests/test_distribution.py` (`EXPECTED_EXAMPLES`, and `CONFIG_VARS` for FR-60).
- NFR-16: The regression suite leaves the store as it found it. A full run adds no row to `runs`, `messages`, `run_events`, `execution_manifests` or `artifacts`; before Phase 2 the golden-eval tests left 13 runs behind on every full run.
- NFR-17: Concurrency and cancellation never corrupt the record. Under parallel tool calls, provider limits and cancellation, every run's `sequence_no` values stay unique and contiguous on both stores, no run is left `running` once `Runner.run` or `RunHandle.result()` has returned or raised `CancelledError`, provided the store accepts the terminal write, and a run's usage equals the sum of its `ModelCalled` events.
- NFR-18: Phase 2's first increment adds no runtime dependency (NFR-6, NFR-13).
- NFR-19: Telemetry is optional: `import agentsdk` does not import OpenTelemetry, and the exporter works only when `opentelemetry.sdk` is importable, naming the `otel` extra when it is not (NFR-6, NFR-18).
- NFR-20: The comparison is never an SDK dependency: `claude-agent-sdk` appears only in the `eval` extra and in `evals/adr12/requirements.txt`, no module under `agentsdk/` imports it, and nothing the harness writes contains a credential (AC-19).
- NFR-21: Phase 2's second increment adds no runtime dependency (NFR-6, NFR-13, NFR-18). The plan schema, the price table and the compaction summary all use what the SDK already carries.
- NFR-22: Orchestration never corrupts the record. Under parallel subagents, replanning and cancellation, every run's `sequence_no` values stay unique and contiguous on both stores, no child is left `running` once its parent has returned or raised, every child's `parent_run_id` resolves to a run that exists, and a plan version is never mutated after it is stored (NFR-17).
- NFR-23: Budgets and prices are honest. A run's recorded spend equals the sum of its `ModelCalled` costs and, since M43, its `WorkspaceCommandEnded` costs (FR-157), plus its children's, an unknown cost stays None rather than 0 (NFR-11), the shipped price table reports its own date wherever it is used, and the overshoot soft enforcement permits is bounded by `max_concurrent_subagents` and charged to the run rather than hidden.
- NFR-24: Phase 3's first increment adds no runtime dependency (NFR-6, NFR-21). Canonical URIs, statement normalisation and hashing use the standard library and what the SDK already carries.
- NFR-25: Evidence never crosses tenancy. No source version, cached content, claim or contribution is readable by another tenant or project, and nothing that names another tenant, project, run or artifact reaches a reader. The one exception is a cache hit on a `PUBLIC_GLOBAL` version, or a same-tenant `TENANT` version from another project, which is served by copying its content into the reader's own tenant and project (FR-90). No claim-lock wait or result crosses a tenant (FR-95). A ledger is readable only within its own tenant and project.
- NFR-26: The evidence record is append-only and verifiable. A stored source version, claim or contribution is never updated or deleted; a supersession and a cache refresh are new records pointing at the old ones; every source's content reads back against its `content_hash`; and every claim's provenance carries at least the taint flags, and at most the trust zone, of every source version it cites.
- NFR-27: Phase 3's second increment adds no runtime dependency (NFR-6, NFR-24). The signals and the calibration report use the standard library.
- NFR-28: The gate never makes content cleaner. No verification, verdict, correction or external outcome lowers the taint or raises the trust of any claim, node output or answer (P3-D3, P3-D15): a corrected answer and a superseding claim carry at least the taint of what they replace and of everything the critic was briefed with. Verifications are append-only and bound to their tenant and project (NFR-25, NFR-26).
- NFR-29: Ungated plans are unchanged. A run whose `Orchestrator` has no `GatePolicy`, and whose plan carries no `critic` criterion, sends the same requests and records the same events and rows as before increment 2, apart from what FR-99 changes for every run -- `agent_spec_hash`'s value and encoding (P2), and `SourceUncached` on a waited fetch answered with a non-2xx status (C5) -- and the NULL in the manifest column FR-101 adds. The existing tests pass unchanged, and any edit a test needs is listed and justified in the review prompt: the increment already expects `tests/test_claim_lock.py`'s caveat-2 test (FR-99 P1), `tests/conftest.py`'s list of tracked tables (the verifications table, for AC-44), and `tests/test_distribution.py`'s expected exports and examples.
- NFR-30: Nothing requiring approval runs unapproved. A call that requires approval reaches executor step 6 only after an `approve` decision for it is recorded in the store -- by a principal, or as a standing decision applied under P4-D15 -- and at most once. A rejected, expired or cancelled call never reaches step 6, and no store failure or cancellation lets one through: a failure to write the interruption fails the call, and a failure to write or read a decision leaves it undecided until its run ends.
- NFR-31: Decisions never cross tenancy. No interruption, decision or standing decision is readable or decidable from another tenant or project, an interruption outside the caller's tenant and project is reported exactly as an unknown one, and every decision names the principal that made it, or its `standing`, `expiry` or `cancel` source (NFR-25).
- NFR-32: Runs that require no approval are unchanged. A run in which no call requires approval sends the same requests and records the same events as before M30, apart from the fields FR-112 adds to `RunInterruption` and the manifest's `approval_timeout`. One behaviour does change, deliberately: a `before_tool` hook returning `REQUIRE_APPROVAL`, ignored until M30, now requires approval. The existing tests pass unchanged, and the edits FR-111, FR-112 and FR-114 name (`tests/test_calibration.py`, `tests/conftest.py`, `tests/test_primitives.py`) and `tests/test_distribution.py`'s exports and `EXPECTED_EXAMPLES` are listed and justified in the review prompts.
- NFR-33: Phase 4's first increment adds no runtime dependency (NFR-6, NFR-27). The write tools bind, through `ctypes` as M10's tools do, the Win32 calls they need beyond M10's: `CreateFileW` with write access and create-new disposition, `WriteFile`, `FlushFileBuffers`, `MoveFileExW` and `DeleteFileW`.
- NFR-34: MCP is optional (P4-D24). The SDK imports and runs every non-MCP path with `mcp` not installed; only `agentsdk.mcp` imports it, and only when a `Runner` is given servers. The `mcp` extra pins `mcp==2.3.0`, and the `examples` extra moves to the same pin. From M35 the `mcp` extra also pins `httpx2==2.12.0`, the HTTP client the library's Streamable HTTP transport is given, which only `agentsdk.mcp` imports (owner, M35). Amends NFR-9, whose rule for example-only libraries is otherwise unchanged.
- NFR-35: Nothing from an MCP server is trusted. Every tool result, tool error, resource read and prompt from a server carries `Origin.MCP_RESOURCE`, `TrustZone.UNTRUSTED`, `InstructionAuthority.DATA_ONLY` and `EXTERNAL_CONTENT`, whatever its `trusted` flag. `trusted` changes how annotations are read (FR-128), never a result's labels, and nothing a server returns clears taint (ADR-26). Two existing rules still apply. An error raised before the tool ran keeps the executor's labels (FR-40). An `after_tool` hook can still replace a result's provenance, since hooks are developer code (a recorded risk).
- NFR-36: No changed tool runs under an old acceptance or approval. A call reaches a server only when its tool's current `tool_hash` is accepted for the run's tenant and project, and a standing decision applies only to the hash it was made for. A store failure reading acceptances leaves the tool unavailable.
- NFR-37: No configured secret leaves its configuration (NFR-4). Neither `env` values nor header values reach model context, a row, a `RunEvent`, the manifest, a span, a log line or an exception's text. The manifest and events name them only.
- NFR-38: Runs that use no MCP server are unchanged. They send the same requests and record the same events and rows as before M33, apart from the manifest's `mcp_servers` column, recorded empty. A test pins this against the committed NFR-29 fixture, normalised as FR-111 states. The existing tests pass, with only these edits, each listed in the review prompts:
  - those FR-122 and FR-123 name;
  - `tests/test_distribution.py`'s exports and `EXPECTED_EXAMPLES`;
  - `tests/conftest.py`'s tracked tables, which gain the new tables (NFR-16);
  - any other edit an increment's work needs -- an invariant table gaining the new code's waits and loops, a fixture gaining a mode, an allowlist gaining a pinned dependency -- each named in its review prompt with its reason, and checked by content, never by modification time (owner, after M35).
- NFR-39: No server process outlives its `Runner`. After `aclose()`, or once the `Runner` is garbage-collected with its event loop closed, no process a stdio server started is still running, its children included. This is measured on Windows by process id.

- NFR-40: Phase 5's first increment adds no runtime dependency (NFR-6, NFR-33). `DockerProvider` runs the `docker` CLI as an external program, needed only when a `Runner` is given that provider; `import agentsdk` and every run without a workspace work with no Docker installed.
- NFR-41: Runs without a workspace are unchanged. They send the same requests and record the same events and rows as before M38, apart from the manifest's `workspace` column, recorded empty; their `agent_spec_hash` is unchanged. A test pins this against the committed NFR-29 fixture, normalised as FR-111 states. The existing tests pass, with only the edits NFR-38's list allows, plus those FR-136 names, each listed in the review prompts.
- NFR-42: Nothing from a workspace is trusted. Every result and error of a workspace tool, and every artifact exported from one, carries `TrustZone.UNTRUSTED`, `InstructionAuthority.DATA_ONLY`, `EXTERNAL_CONTENT` and `EXECUTABLE_CONTENT`, and nothing a command produces clears taint (ADR-26). FR-40's rule for errors raised before the tool ran, and an `after_tool` hook's power to replace provenance, are unchanged.
- NFR-43: Nothing leaves a workspace except as a tool result or an exported artifact. No command reaches a network, the host or another workspace; no link, hard link, FIFO or device crosses to the host; and the host never opens a path inside a workspace (P5-D4, P5-D6, P5-D8).
- NFR-44: No command outlives its bound. Once a command's timeout has passed, its run was cancelled or ended, or its `Runner` was closed, its container is gone, measured by listing containers by the SDK's labels; after `aclose()` no container or volume the `Runner` created remains, and after reaping none of a dead `Runner`'s remains.
- NFR-45: No secret enters a workspace unless `WorkspaceSpec.env` names it. A command's environment holds those values only, never the host's; and those values, like MCP's (NFR-37), reach no row, event, manifest, span, log line, exception text or `docker` command line -- only the output of a command that prints them, and the arguments a model itself writes into a call, recorded as written, as every argument is (owner, M38 pre-review D7, DECISION-bb81ebbe).
- NFR-46: Increment 2 adds no runtime dependency (NFR-40): the proxy program ships as SDK source run in the workspace's image, and every Docker operation stays the `docker` CLI.
- NFR-47: Nothing leaves a workspace except a tool result, an exported artifact, a snapshot inside Docker, or a connection the proxy allowed to a pair its spec names (amends NFR-43). No connection reaches a non-global address, another workspace or the host, from a command or a sandboxed server.
- NFR-48: No command is charged less than it could have used: its `cpu_seconds` is its own reading, or else its wall time times its `cpus` limit, and nothing a command prints changes it.
- NFR-49: Runs whose workspaces have no `egress`, no snapshot and no sandboxed server send the same requests and record the same events and rows as before M43, apart from the new columns, recorded empty, and `cpu_seconds`; their `agent_spec_hash` is unchanged.
- NFR-50: A run with no `budget`, no preset and no workspace `files` sends the same requests and records the same events, rows and manifest as before M48, apart from the manifest's `preset` and `role_turns` columns, NULL (FR-176); a workspace spec without `files` and with the default `export_approval` has the record it had; an orchestrator without `role_turns` briefs every child with the turns it did (FR-172, FR-174, FR-175, FR-177).
- NFR-51: Phase 5A adds no runtime dependency (NFR-40). The Claude arm's image, its Dockerfile and its CLI are eval-only, under `evals/adr12/`, and nothing in `agentsdk/` imports, pulls or builds them.
- NFR-52: The preset stays provider-agnostic (NFR-1): its instructions, tools and defaults name no provider, model or provider-specific feature, and it runs on any registry model whose context window is known.
- NFR-53: A run that does not name `delegate_task` behaves exactly as it did before M52: the same requests, events, rows and manifest. So does an orchestrator's plan, whose governor gains `reserve_child` but none of whose reservations change. The only exception is the general preset's instruction version and its `agent_spec_hash` (FR-186). Increment 2 adds no migration and no runtime dependency (NFR-51).
- NFR-54: A spawn never widens what its parent may reach. A child has its parent's tenant, project and principal, egress no wider than its own spec's, no host path, and only the files its call named.
- NFR-55: A run that never pauses behaves as it did before M55: the same requests, events, messages and manifest. On Postgres its `runs` row also carries `owner` and `lease_expires_at`, and FR-191's owned writes are conditioned on its owner; on the in-memory store nothing changes. Claim-locks keep FR-95's keys, waits and results. The existing tests pass, with only these edits, each listed in the review prompts and each made by the milestone it names, which makes no edit named for another:
  - `tests/conftest.py`'s `_TRACKED` gains `claim_leases` (by `lock_key`, M56) and `paused_turns` (by `run_id`, M57) (AC-44, NFR-16);
  - `tests/test_general_preset.py`'s last-migration assertion, by each milestone that adds a migration (M55's `0029`);
  - `tests/test_distribution.py`'s `EXPECTED_EXAMPLES` gains three entries, example 46 (M55), 47 (M57) and 48 (M58), whose `--offline` modes its offline-run test runs as FR-194 states;
  - FR-195's claim-lock tests coupled to the advisory lock or to holding a pooled connection (M56): `tests/test_claim_lock.py`'s two-process tests, `tests/test_gate_carried.py`'s C6 and lock-space tests and its W2 interrupt test, which calls the advisory lock's helpers, `tests/test_claim_lock_followup.py` and `tests/test_w2_window.py`;
  - `tests/test_workspace_tools.py`'s kill test of a container left standing, which shortens the Docker provider's kill deadline and asserts the kill waited for the container and raised within it (DECISION-3c2fcaeb, DECISION-01b88fa4, M56);
  - `tests/test_approvals.py`'s expired `decide`, which now records its `expiry` decision (FR-192, M55);
  - `tests/test_interruption_record.py`'s read-back interruption, compared with the item as stored (FR-192, M55);
  - `tests/test_telemetry.py`'s `_scrub`, which drops the `owner` column with the other ids (M55);
  - `tests/test_mcp_client.py`'s inventory of the MCP module's waits, loops and imports, whose entries name the input wait's owned reads and its expiry (FR-191, FR-192, M55);
  - `tests/test_phase2_readiness.py`'s no-direct-connect test, which allows the one connection of the lease renewer's own, in `lease_connection` (P6-D14, M55);
  - `tests/test_run_leases.py`'s `test_the_runs_own_approval_writes_each_carry_its_owner`, whose spy also counts each interruption a paused turn writes through `append_pause` as an `interruption` write carrying `append_pause`'s owner (FR-196, M57);
  - `tests/test_mcp_client.py`'s inventory of the MCP module's waits, loops and imports, which gains `RunLeaseLost`, now imported at the module's top (FR-193, M57);
  - `tests/test_mcp_client.py`'s untrusted-results test, whose `call_timeout` is 3 s instead of 1 s: the error's rich traceback, measured at 0.6 to 0.9 s, raced the 1 s bound and failed the test at M56's commit too (M57);
  - `scripts/36_sandbox_contention.py`'s fake "a Runner killed mid-command" path, whose stand-in Runner holds its lease as the gone process it plays, so reaping by the lease holder's process still takes its workspace (FR-199, M57).
- NFR-56: At most one process drives a run. A run is taken over only by FR-197's single claim after its lease lapsed, FR-191's owned writes are conditioned on its owner, and an owner that finds itself taken over stops its work and writes nothing more; proved under contention, with processes killed, on Postgres. The window between a lease check and a call's step 6, and the writes FR-191 leaves unconditioned, are declared.
- NFR-57: A resumed run never repeats a side effect it may already have caused: no finished call and no `before_tool` hook runs again, and a started call of a tool not idempotent is reported `OutcomeUnknown`, never re-run (P6-D3).
- NFR-58: Durability never crosses tenancy. Listing, deciding, resuming, reattaching a workspace and taking a claim lease are each confined to the caller's tenant and project, and a refusal never names another tenancy's run (NFR-2, NFR-25).
- NFR-59: Phase 6's first increment adds no runtime dependency (NFR-6). Leases, the renewer and holder tokens use PostgreSQL and the standard library.
- NFR-60: A run that is never recovered behaves as it did before M59, with the same requests, events and messages. The differences, on Postgres unless marked, are:
  - its task is written with its run's row;
  - `ModelCalled` is written after the `after_model` hook, with the assistant message;
  - each tool turn of a recoverable run writes its `paused_turns` row and marks, and a failed prepare or `started` write fails those calls (FR-202);
  - `ToolCalled` carries `idempotency_key` (on both stores), and an MCP call sends it as metadata;
  - each manifest's `tools_sent` entry carries `idempotent` and `mcp`;
  - a task that cannot be stored fails the run before its row is written, leaving no row and no events, where before it left a failed run with its events (FR-202's "no run exists without its task");
  - the order of a parallel batch's `ToolCalled` events, which follow the order its calls finish (FR-44), may differ from before (on both stores);
  - a paused run resumed with a started call that has no result now has an unknown cost (FR-204). The existing tests pass, with only the edits listed in the review prompts, each made by the milestone that names it, as NFR-55 states. The edits expected:
  - `tests/conftest.py`'s tracked tables and the last-migration assertion (`tests/test_general_preset.py`), for `0032`, and for M60's `0033`, which adds `lost` to the workspace removal reasons (FR-204);
  - `EXPECTED_EXAMPLES`, for examples 49 and 50;
  - tests asserting `not paused`, a paused-only `paused_turns` row, or the separate task write;
  - FR-151's reaping test of a killed `Runner`'s workspace (P6-D28);
  - tests comparing whole `ToolCalled` payloads, manifests' `tools_sent`, or the order of `ModelCalled` and the `after_model` hook;
  - M58's atomic-pause-write removal, now of an update;
  - the MCP module's inventory of waits, for the calls that now carry the key;
  - `tests/test_persistence.py`'s unfit values of `start_run`, for `task`;
  - AC-115's checks of a resumed paused run's cost, where a call was started.
- NFR-61: The turn record's writes are counted and bounded. A tool turn writes one combined write for its assistant message, one per batch before the first awaiting approval, two per call, one per pause and one TOOL message, gated exactly by example 49's count. The time spent inside those store calls is measured over at least 200 calls and reported as a median by example 49, gated under 50 ms on the gate machine. A `finished` merge rewrites the row's `finished` value, so its cost grows with the turn's results, bounded by the tool output cap (FR-30), declared.
- NFR-62: A recovered run never repeats a side effect it may already have caused (extending NFR-57 to running runs). The only work run again is a model call, which has no side effect, a started call of a tool declared idempotent, with its same key, and the `before_tool` hooks of a batch whose prepare record was not yet written (FR-202, declared).
- NFR-63: Recovery never crosses tenancy (NFR-58). `recoverable`, `resume` and `abandon` are each confined to the caller's tenant and project, and a refusal never names another tenancy's run.
- NFR-64: Phase 6's second increment adds no runtime dependency (NFR-6). Keys use the standard library's `uuid`. Migration `0032` only adds a column. A `Runner` of the previous version reads every row as paused, so it must not list, decide or resume on a migrated store; every process sharing the store runs this version, declared.
- NFR-65: A run that is never rebuilt or re-run behaves as it did before M62, with the same requests, events and messages, except, on Postgres: each model call writes its `model_answers` row with its `ModelCalled` (FR-211), and a failed answer write fails the run where its event's would; the `ModelCalled`-alone writes become one store call each; each stored result and `paused_turns.finished` entry gains `stage` and `call_hash`; each interruption gains `message_seq` and `position`; FR-191's owned writes gain these. The added time of those writes, the hashes included, against the same writes without `answer` or `stages`, is measured over at least 200 calls and reported as a median by an M63 test, gated under 10 ms on the gate machine; a row's size grows with the model's answer, bounded by `max_output_tokens`, or by the provider's own limit when it is unset, declared. `append`, `append_lost`, `turn_prepared`, `paused_call_finished` and `append_pause` gain an optional keyword-only `stages` parameter and `append_turn` an `answer` parameter, default None, and `append_with_event` is unchanged. Approved tests and examples change only as follows: the wrappers of `append` in examples 49 and 50, example 50's replacement of `_insert_paused_turn` and `tests/test_compaction_record.py`'s replacement of `_insert_message` take the new parameter; the tests that wrap or patch `append` and `append_turn` (`tests/test_run_leases.py`, `tests/test_run_handles.py`, `tests/test_durable_resume.py`) admit it; the text-keyed removal tables `tests/recovery_removals.py` and `tests/durable_removals.py` are re-keyed where M63 edits the lines they name, each removal still failing its check; `tests/conftest.py`'s tracked tables gain `model_answers`; the newest-migration assertion names `0034`; `EXPECTED_EXAMPLES` gains examples 51 to 53; example 50's `_postgres` takes an optional `project`, its own random project when None, so example 53's runs share its two tenancies (M67, owner 2026-12-20); example 48's check that every pause is approved by a person admits, on FakeProvider, the paused run's command pause decided `cancel` by FR-199 when a resume reaches it still pending, its workspace lost (M67, owner 2026-12-22); the package's export test gains `RunRecord`, `CheckReport`, `Discrepancy`, `ReplayResult`, `RunNotFound` and `RunNotReplayable`, exported from `agentsdk`; a test or example comparing a whole stored TOOL message or turn record admits `stage` and `call_hash`; a test counting sink `emit` calls on an `after_model` HALT or a compaction counts the new store call instead.
- NFR-66: A rebuild and a re-run never write and never act. `reconstruct` and `check` read only, in a read-only transaction; `replay` writes to no store, exports no telemetry, and calls no model, tool, MCP server, workspace provider or child run. Each is shown by stand-ins that count their uses, zero after every re-run, with a control run that makes each count rise, and by every table's row count unchanged.
- NFR-67: Replay never crosses tenancy (NFR-58). `reconstruct` and `replay` are each confined to the caller's tenant and project, and a refusal never names another tenancy's run.
- NFR-68: Phase 6's third increment adds no runtime dependency (NFR-6). Hashes use the standard library's `hashlib`. Migration `0034` only adds a table and nullable columns. A `Runner` of the previous version writes no `model_answers` row and no `stage`, so runs it drives are refused `not recorded` by a re-run, declared.
- NFR-69: A run whose config sets neither `strict_output` nor `stream_text`, on a client
  constructed with `cache_prompts=False`, sends the same request bytes and behaves as before M68;
  `RunResult` only gains `structured`. With markers on, only the marked contents' shape changes,
  and every response is read and recorded as before. Approved tests change only as follows: each
  request recorded in `tests/fixtures/nfr29_ungated_plan.json` gains `"strict_output": false`, the
  `ModelRequest` field FR-217 adds, which is not sent; and the client helpers of
  `tests/test_model_client.py` and `tests/test_honest_results.py` are constructed with
  `cache_prompts=False`, so their byte-for-byte payload checks keep pinning M62's unmarked
  payload (M69, owner approval 2026-12-03).
- NFR-70: Phase 6's increment 3a adds no runtime dependency (NFR-6), no migration and no stored
  column; the one stored addition is FR-216's `output_contract` in a schema run's `RunStarted`
  payload. A marker carries nothing but the message content already sent. A text delta is never
  stored, written to an event sink or exported, and never carries a credential (FR-33's scrub
  applies to each piece before the callback sees it).
- NFR-71: Phase 6's increment 4 adds no runtime dependency (NFR-6), no migration and no stored
  column: a VM workspace is recorded as any workspace is (FR-140), its provider `virtualbox` and its
  image the template's reference. With `DockerProvider` or `FakeProvider` nothing changes but the
  setup bound's lookup (P6-D57). No `WorkspaceSpec.env` value appears on a host or guest command
  line, in a row, an event, the manifest or VirtualBox's extradata. The provider never starts,
  stops, alters or deletes a VM it did not label.

## Constraints

- Python with async/await, matching the existing FastAPI/LangGraph stack.
- PostgreSQL is the sole durable backend; one database, multiple tables, no separate infrastructure per store.
- The model endpoint is the configured `BASE_URL` LiteLLM gateway, authenticated by `MODEL_API_KEY` from `.env`. Both are read from environment, never committed.
- The gateway blocks `GET /v1/models` at the Envoy layer (403 "fault filter abort"); the working model-listing path is `GET /models`. `POST /v1/chat/completions` works normally.
- Windows development host: PostgreSQL 16 native service on localhost:5432. Docker Desktop 29.6.2 on WSL2 (Windows 11 Home: no Hyper-V) is started for Phase 5's live sandbox tests; the gates never need it (DECISION-31b2c79d).
- Personal product development (ADR-04) — no external review gating.
- M10's AC-28 creates real symlinks, which this host refuses without Windows Developer Mode (measured 2026-09-12: WinError 1314 for file and directory symlinks; junctions, hard links and alternate data streams succeed). Developer Mode must be on before M10's gate is run (D7).

## Non-goals

- No subagents, orchestrator, DAG, plan versioning, budget enforcement, `ContextPolicy` or replanning yet: they are Phase 2's second increment (DECISION-ce3b0e78).
- Phase 2's first increment streams a run's events only within the process running it; there is no cross-process subscription to another process's runs.
- Cancellation cannot interrupt a worker thread already running a file tool; that thread ends at its own walk budget (FR-45).
- Tools receive no run context in the first increment, so a tool cannot yet write an artifact on its own run's behalf; the second increment decides how a tool reaches its run.
- No claim reused across runs: reuse waits for governed learning (I-23, P3-D2).
- No verification raises trust or clears taint, and no paraphrase is merged (P3-D15, P3-D16). Calibration suggests and never applies a threshold (P3-D19); an automatically adapting threshold waits for governed learning (I-23).
- No MCP or tool catalog before Phase 4's second increment, and no credential brokering, OAuth client, or tenant-scoped skills and instruction bundles before its third (P4-D1, P4-D16); the approval manager is Phase 4's first.
- Phase 4's second increment has no HTTP+SSE transport, no sampling, roots or logging (all deprecated in MCP 2026-07-28), no tasks extension, no server discovery from a registry, and no sandbox for a stdio server (Phase 5). It publishes no agent as an MCP server (after Phase 4). Phase 4 approves tool calls only: no approval of a plan, a message or a claim's trust in increment 1, and no standing decision outlives its run (P4-D7).
- A paused run resumes only in the `Runner` that paused it; restart-surviving resume and recovering a run paused at a crash are Phase 6 (P4-D2, P4-D14, ADR-29). Phase 6's first increment makes a top-level run paused on a tool approval resumable by any `Runner` on its Postgres store (FR-191 to FR-200); a child's pause, a run that was running at a crash, and the in-memory store stay bound to their process (P6-D1, P6-D7). Its second increment makes a top-level run that was running at a crash recoverable too (FR-204); children and the in-memory store stay bound to their process.
- Phase 4's first increment ships no delete, move or patch tool, and its write tools create no directories (P4-D10).
- Phase 5's first increment has no stdio MCP server inside the sandbox, no snapshot, no compute cost in budgets and no network for a workspace, not even by allow list (increment 2, P5-D1); no browser or computer-use tool (after increment 2); no microVM provider (ADR-09 amended, P5-D2). It never pulls or builds an image, runs no Windows container and offers no GPU. A workspace does not survive its `Runner`, except as debris reaping removes; resuming one is Phase 6.
- Phase 5's second increment has no browser or computer-use tool (specified once it exists, P5-D16), no model tool for snapshots, no egress but HTTPS through the proxy to exact names, and no microVM provider.
- No sandbox or workspace (Phase 5).
- No durable interruptions, replay, or idempotency (Phase 6). Phase 6's first increment makes top-level tool approvals durable and makes `ToolSpec.idempotent` default to `False` (P6-D9); recovering a run that was running, and idempotency keys, are its second increment (FR-202 to FR-207), and replay its third (P6-D20); recovering child, budget-lease and plan runs is its fourth (P6-D30). Increment 3's re-run is strict and in memory: it never continues live from a divergence, never re-runs a child, plan or budget-lease run or one offered MCP tools, and never reproduces clocks, ids, adapter retries, `after_tool` hooks, `describe` or the output cap (P6-D33 to P6-D36, P6-D39). Increment 2 recovers top-level runs on Postgres only: a running child is cancelled, a run with a plan or a caller's `budget_lease` is not recoverable, MCP calls carry a key only if the pinned client passes `_meta`, workspace commands carry none, and nothing recovers a run on its own (P6-D21, P6-D24).
- No context compaction in the first increment. The owner moved it from Phase 7 to Phase 2's second increment on 2026-09-14.
- M14 exports a minimal span tree and no content; the full OpenTelemetry mapping and compatibility enforcement stay in Phase 8.
- M15 measures; it builds no general-agent capability. A general-agent preset and a model-driven autonomous mode alongside the DAG are Phase 5A (owner, 2026-09-14): the preset is its first increment, above; the autonomous mode its second.
- Phase 5A's first increment has no delegation tool and no autonomous mode (increment 2, P5A-D3), no host file tool, `fetch_url`, web search or MCP server in the preset's profile (P5A-D6), no skills or instruction bundles, no resuming a preset's run, and no delegation task in the comparison (P5A-D12); the Claude arm's image is never pulled or built in a gate.
- Phase 5A's second increment delegates one level only: a child has no delegation tool and returns text, not files (P5A-D16, P5A-D17). There are no loop nodes and no change to orchestrated plans (P5A-D3). A child's reservation is a fixed share of its parent's remainder, never a sum the model chooses (P5A-D15). Resuming a delegating run is Phase 6.
- Token streaming (FR-220, FR-221) streams assistant text only: no tool-call arguments, no reasoning text, no deltas of a compaction or a child, and none stored or replayed.
- Structured output (FR-216, FR-217) returns no typed object and never rewrites a caller's schema to fit a provider's strict subset.
- Phase 6's increment 4 has one VM backend, VirtualBox, and no cloud VM, no pool of booted VMs, no Windows guest and no desktop or screen tool. From M73 a VM workspace's egress is HTTPS through a proxy inside the VM (P6-D60); from M74 its snapshots are files on the host (P6-D64) and a sandboxed MCP server takes a VM of its own, about a minute's boot (P6-D66). It does not adopt a VM another `Runner` powered off; recovery uses `list_owned` as it finds the VM.
- None of the three Stage 2 products is built or started.
- M8 adds no SDK capability. Examples that reach toward later phases (MCP, delegation) bridge or record by hand and say that they do.
- M9 measures and records cost; it enforces no budget. ADR-06's ceilings and reservations are Phase 2.
- M9 changes only the `max_tokens` and `content_filter` stop reasons. An unrecognised stop reason still ends the run as it does today.
- M9 returns no thinking blocks (a native Anthropic adapter). Cache markers are M69's and opt-in (FR-218): no placement chosen per model, no lifetime but `ephemeral`, at most two breakpoints.
- M10 adds no write or edit tools (Phase 4), no shell or code execution (Phase 5), and no bundled search provider.
- M10 adds no visibility filtering. Under DECISION-ca1ad3e0, registered built-in tools are offered to every agent even when they are not in its profile; the profile gates execution only. Recorded, unchanged.

## Acceptance criteria

- AC-1: The golden eval runs to `completed` — an agent with one registered `echo` tool is asked to call it three times with different inputs and summarize the results, and does so.
- AC-2: In that same run, a request for a tool outside the allowlist produces `Failed(ToolError.PermissionDenied)`, is surfaced to the model as an error tool result, and the run still reaches `completed`.
- AC-3: In that same run, an `echo` call with a malformed argument produces `Failed(ToolError.ValidationError)` at the validate step, and the tool implementation is provably never invoked.
- AC-4: Every `ToolResult` persisted by the run carries a non-null, fully populated `ContentProvenance`.
- AC-5: Every row written across `runs`, `messages`, `run_events`, and `execution_manifests` has non-null `tenant_id` and `project_id`.
- AC-6: `execution_manifests` holds exactly one row for the run, with every field populated.
- AC-7: The run's execution trace reconstructs in order from `runs` + `messages` + `run_events` read back from Postgres.
- AC-8: A run configured with a deliberately low `max_turns` terminates with status `max_turns_exceeded` and raises nothing to the caller.
- AC-9: The same golden eval passes unchanged against two model ids from different upstream providers (`openai.gpt-4o-mini` and `bedrock.anthropic.claude-haiku-4-5`), with no source change between runs.
- AC-10: No persisted row and no event payload anywhere in the database contains the value of `MODEL_API_KEY`.

### Phase 2 readiness

Each of these is a command, not a claim. AC-12 through AC-14 are the probe that
found the defects, turned into assertions.

- AC-11: Applying migrations to a database whose schema predates them brings it to the current version and creates the column FR-21 needs; applying them a second time changes nothing and reports the same version. (Amended after M7 review: the original wording also named a column for FR-18, which needed none, because its sequence numbers are computed inside the insert.)
- AC-12: Two independent event sinks bound to one run each emit an event, both rows commit, and the run's `sequence_no` values are unique and contiguous. Today the second sink fails with `UniqueViolation` and one of the two events is lost.
- AC-13: Twelve concurrent writers appending to one run all commit, with unique contiguous sequence numbers and no exception reaching any caller. Today 9 of 12 commit and 3 raise `UniqueViolation`.
- AC-14: No store I/O made during a run executes on the event loop's thread, on every terminal path a run can take (completion, each kind of tool failure, a model failure, a failure reaching the Runner's boundary, and max turns exhausted), asserted by recording the thread of every database connection checkout rather than inferred from timing. Six runs executing concurrently against a no-network model client also satisfy NFR-8's stall and wall-clock bounds, measured in the same process as an in-memory baseline; that measurement is acceptance evidence, not the detector. (Amended after M7 review rounds 1 and 2: as first written, AC-14 was only the timing measurement, which passed with the offload fully reverted and could not see three event writes left on the loop.)
- AC-15: A run that records a parent run reconstructs together with it, and both rows carry the tenant and project of the run that owns them (ADR-11 is not relaxed for child runs).

### Distribution and examples

- AC-16: A wheel built from `pyproject.toml`, installed into a directory outside the repository, imports as `agentsdk` from that installed location, and contains `schema.sql` and every migration file.
- AC-17: Every script in `scripts/` exits 0 when run with `--offline` in a working directory outside the repository with no `.env` and no model or database variables set, asserted by a test that runs each as a subprocess; a script added without an offline mode fails that test.
- AC-18: The MCP example, offline, starts a real local MCP server over stdio, calls one of its tools through an SDK run, and the resulting `ToolResult` in the run's history carries `Origin.MCP_RESOURCE`, `TrustZone.UNTRUSTED` and `InstructionAuthority.DATA_ONLY`.
- AC-19: No tracked file contains the value of `MODEL_API_KEY`, the database password or the gateway hostname from `.env`, asserted by a test that scans every tracked file and fails rather than skips when `.env` is absent.

### Honest results

- AC-20: For each of the stop reasons `max_tokens` and `content_filter`, and for every shape such a response can take (text only; one tool call with undecodable arguments; one with decodable arguments; several calls; text with calls), on the first turn, a middle turn and the last turn `max_turns` allows, with and without persistence: the run ends `failed` with the matching error; `output` equals the response text; no tool implementation, permission checker or `before_tool` hook is invoked; no `ToolCalled` event or tool message exists; and `ModelCalled` records the stop reason. The same response with a normal stop reason completes, as a control, and an unrecognised stop reason behaves as before M9.
- AC-21: For `max_output_tokens` and `reasoning_effort`, each set on neither, the agent, the run, or both with different values: the payload the OpenAI-compatible client builds carries the winning value, or else the client's default token limit and no reasoning key; the manifest records the effective values, or NULL. Every invalid value class named in FR-27 and FR-28, including an unknown effort string, is refused at construction by field name, and a reasoning effort with no output limit is refused at the call site (D2).
- AC-22: Both usage shapes the gateway returned, captured from the 2026-09-12 probe as structure-only fixtures, parse to the right six counts, with double-reported quantities counted once. A hostile-value table (NaN, infinities, strings, None, bools, lists, dicts, an object whose `__int__` raises, negatives, an int past the digit limit) is applied to every field `dataclasses.fields(Usage)` lists, so a field added later is covered, and nothing raises. A run failing at the Runner boundary reports usage equal, field by field, to the sum of its `ModelCalled` events.
- AC-23: Over a generated grid of usages and pricings (missing prices, zero counts, cache counts exceeding prompt counts, negative counts), every cost is None or a finite non-negative `Decimal`, and None exactly when FR-30 says so. On every terminal path (completed, model error, `max_tokens`, `content_filter`, `max_turns_exceeded`, hook halt, an exception at the Runner boundary), `cost_usd` equals the sum of per-call costs, and the persisted `runs` token totals and `cost_usd` equal the `RunResult`, NULL for None. An unpriced model reports None, never 0.
- AC-24: Applying migrations to a database at `0002` that holds runs adds FR-31's columns and leaves existing rows NULL; a second application changes nothing; and the upgraded schema's columns equal those of a database migrated from empty.
- AC-25: For every way model resolution can end (a `client:model` override, a bare override with one client, `preferred_model` in both forms, no model named), `runs.model_id`, the manifest's `model_id`, `RunStarted`'s model, the model in the payload the client sent, and the model priced are the same id. A client class that defines only `send()` still runs, and records NULL, `unspecified` and a None cost.
- AC-26: Each body class (empty; non-JSON; invalid UTF-8; JSON nested past the recursion limit; a JSON array or null; `error` as a string or as an object without `message`; a very large body), sent as a 429, is `ModelRateLimited` and retried exactly twice, and sent as a 5xx is `ModelProviderUnavailable`. The credential is placed in every string position of a 2xx body, plainly and JSON-escaped, and a generic walk of every string reachable from the resulting `ModelResponse` finds no occurrence.

### Safe built-in tools

- AC-27: After `import agentsdk`, `agentsdk.builtin_tools` is not in `sys.modules`, and a Runner given no tools has an empty registry. With each built-in registered and an empty profile, a call to it is `PermissionDenied`, and a spy shows the implementation was never invoked.
- AC-28: Escapes are generated as a corpus on this Windows host: every FR-36 escape form x every file tool x every path-bearing argument. Real symlinks, junctions and hard links pointing outside are created on disk (symlink cases fail rather than skip when the host cannot create them, D7), and a link is swapped after the check through a test seam. Every case is refused, returns no outside content, and names no outside path. A control set succeeds: nested paths, names with dots, spaces and non-ASCII characters, and a junction pointing inside the root.
- AC-29: Reads over the cap, list, glob and grep result caps, and binary files behave as FR-37 states. A grep for text that would be a catastrophic regex returns within one second. A thread-identity spy (AC-14's method) shows no file I/O on the event loop's thread.
- AC-30: Fetch is tested against local servers through a test seam that maps a resolved public address to them; the seam cannot be reached through tool arguments. A corpus of host spellings (the empty list, case, trailing dot, IDNA, userinfo, backslash, percent-encoded host, port, `allowed.com.evil.net`, `evilallowed.com`) decides exactly as FR-38 states. Every non-global address class, generated from the `ipaddress` special-purpose networks for both families plus embedded forms and numeric spellings, is refused with no connection made. A redirect chain is refused at the first hop that leaves the allowlist or resolves to a non-global address. A resolver that answers public, then loopback, cannot produce a loopback connection. A recording proxy named in `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` receives nothing. With `MODEL_API_KEY` and `DATABASE_URL` set, no recorded request carries `Authorization`, `Cookie` or `Proxy-Authorization`, or either value. An endless body, a gzip bomb and a trickling server each stop at the byte cap or the total deadline, and the redirect cap holds; the success path runs over TLS with the certificate checked against the host name.
- AC-31: A fake backend returning more and larger results than the caps allows is capped; a raising backend yields a tool error; and no module in the package imports a search vendor.
- AC-32: For every executor path (success, raised, timeout, unstorable, not found, validation, permission denied, `before_tool` rejection), for a tool with default provenance and one declaring external provenance, the result carries the provenance FR-40 states. Fetch and search results carry exactly FR-40's labels, and the assembler's provenance metadata reflects them. Every tool that declares nothing has the same `schema_hash` as golden values captured before M10.
- AC-33: On every path that yields content (success, each error kind, an `after_tool` substitution), content under or at the cap is untouched; content over it is cut to the cap plus the marker, and `ToolCalled` records the original length and truncation. Content with a non-BMP character at the cut position stays storable.

### Phase 2, increment 1

- AC-34: For every `SchedulerLimits` field, each invalid value class FR-43 names is refused at construction by field name, including a key holding a NUL or a lone surrogate; a `RunConfig` whose limits carry provider limits, and a `Runner` whose provider limits name a key it has no client for, are refused. A run's effective limits, with a `RunConfig` limit replacing the Runner's as a whole, appear in its manifest and read back from Postgres. Applying migration `0004` to a database at `0003` that holds manifests reads them back with `scheduler_limits` NULL; applying it again changes nothing; and the upgraded columns equal those of a database migrated from empty.
- AC-35: Scripted turns issue six calls to asynchronous tools declaring `concurrency_safe=True` that block on gates while a probe records how many are between steps 6 and 9. The peak is 4 with default limits, 6 with `max_concurrent_tools=6`, 2 for a tool limited to 2, and 1 with `max_concurrent_tools=1`, where invocation order also equals issue order. Released in reverse order, the calls' results sit in the tool message in issue order, on both stores. Six calls to tools that do not declare it, one of them declaring only `read_only=True`, are invoked one at a time in issue order. For calls issued as safe, safe, unsafe, safe, the unsafe call is invoked only after both safe calls finish, and the last only after the unsafe one. Every call's steps 1 to 5 run before any call of its batch reaches step 6. A raising call, a timed-out call and a call to an unknown tool in one batch leave their siblings' results unchanged; a call held behind the limit for longer than its tool's timeout still completes; and a `BaseException` escaping one call cancels and awaits its siblings. Every `ToolCalled` event's envelope `tool_call_id` matches its payload's, `sequence_no` stays contiguous, and every tool that declares nothing keeps the `schema_hash` it had before M11.
- AC-36: With every file-tool pool thread held on a gate inside a file tool's walk and twice as many calls queued, a store call through `Persistence` returns while every gate is still closed, and a thread-identity spy (AC-29's method) shows file I/O only on `agentsdk-file-tool-` threads and store I/O never on them. A queued call whose executor timeout expires before a thread is free never enters the read, list, glob or grep function. Setting the thread count after the first file tool call raises `RuntimeError`.
- AC-37: Six concurrent runs share one scripted client under a provider limit of 2: the peak number of concurrent `send` calls is 2, every run completes, and a client that retries inside `send` holds its slot through the retry.
- AC-38: On both stores, a result whose source is a `str` subclass, including one that reports a false length, completes and reads back as an exact `str`; sources of 8,192 and 8,193 characters are accepted and refused respectively; and over a folder holding a file and a subfolder each named with a lone surrogate, `list_directory` of the folder, `glob` with a pattern that matches the file, and `grep` for text the file contains each return every other entry and count the withheld ones.
- AC-39: For each ending (completed; a model error; `max_tokens`; `max_turns_exceeded`; a run whose tool fails; a hook halt; an exception at the Runner boundary; cancelled), on both stores: an `events()` iterator opened before the first event and one opened after the run ended each yield exactly `RunResult.events` in `sequence_no` order and stop after the terminal event; two iterators open at once receive identical streams; an iterator still ends when the terminal event cannot be recorded; `result()` awaited twice returns the same object; and `Runner.run` on the same scripted run returns a result equal to `result()` apart from its run id, event ids, timestamps and FR-57 timings. Cancelling a task that awaits `result()` or iterates `events()` leaves the run to complete. Eight threads emitting into one `InMemoryEventSink` produce unique, contiguous `sequence_no` values.
- AC-40: On both stores, driven by gates rather than sleeps, a run is cancelled before its first model call, during a model call, while a model call waits for a provider slot, during a parallel batch, while a tool call waits for a concurrency slot, while a store write or event emission is held inside the store, between turns, racing the terminal write, and after it has ended. Every cancellation that takes effect ends `cancelled`, with exactly one `RunCancelled` event, which is the last event both in `RunResult.events` and in the store read back afterwards, contiguous `sequence_no`, `runs.status` `cancelled` and `output` None; one after the end, or losing the race to the terminal write, leaves the run unchanged. Spies show no model call or tool invocation beginning after cancellation takes effect, and no `send` for the call that was waiting for a slot. Every tool call of a response the run began executing has a result, an unfinished one a `ToolCancelled` error carrying its tool's declared provenance if it had reached step 6, whose `ToolCalled` event precedes `RunCancelled`. Usage equals the sum of the `ModelCalled` events, and `cost_usd` is None exactly when a model call was in flight. Cancelling the task that awaits `Runner.run` records `cancelled`, with usage and cost persisted, and raises `CancelledError` to the caller.
- AC-41: Applying migration `0005` to a database at `0004` that holds runs makes `runs.status` admit `cancelled` while still refusing an unknown status; applying it again changes nothing; and the upgraded schema's columns and constraints equal those of a database migrated from empty.
- AC-42: On both stores, through their coroutines: `put`, `metadata`, `get`, `delete` and `expire` round-trip an artifact; `content_hash` is the SHA-256 of the bytes, and a `bytearray` or `memoryview` is stored as exact `bytes`; content altered in the stored row makes `get` raise `ArtifactIntegrityError`; for each of `get`, `metadata` and `delete`, another tenant's artifact (which still exists afterwards), another project's, a deleted one, an expired one (under an injected clock, before `expire` runs) and an id never created raise `ArtifactNotFound` with the same message apart from the id; content one byte over the cap and each invalid field FR-54 names are refused with no row written; `expire` removes exactly the expired artifacts and returns their number; provenance reads back as the enums' own members; and a `source_run` of another tenant is refused on Postgres, and on the in-memory store unless its callable admits it. A thread-identity spy (AC-14's method) records no connection checkout on the event loop's thread for any of the five methods. With `MODEL_API_KEY` and `DATABASE_URL` set, no column of an `artifacts` row other than `content` contains either value, and content is stored as given. Applying migration `0006` to a database at `0005` creates `artifacts` with `tenant_id` and `project_id` NOT NULL and an index leading with them; applying it again changes nothing; and the upgraded schema's columns, constraints and indexes equal those of a database migrated from empty.
- AC-43: Six concurrent runs whose turns issue parallel batches of asynchronous tool calls declaring `concurrency_safe=True` still meet NFR-8's stall and wall-clock bounds, measured as AC-14 measures them.
- AC-44: A full regression run leaves the set of `run_id`s in `runs`, `messages`, `run_events` and `execution_manifests`, and from M13 the set of `artifact_id`s in `artifacts`, as it found them, compared at the start and end of the test session; with no database configured the check fails rather than skips (AC-19).
- AC-45: On both stores, for runs covering every ending, every `ModelCalled` and `ToolCalled` event carries FR-57's fields, every terminal event the run's `started_at` and `duration_ms`, and every `RunStarted` its `parent_run_id`. A scripted client that takes at least 50 ms by `perf_counter` yields `duration_ms` of at least 50; of two `concurrency_safe` calls in one response under `max_concurrent_tools=1`, the first taking at least 50 ms, the second records `queued_ms` of at least 40; a model call waiting behind a provider limit records `queued_ms` above zero; a call denied before step 6 records `started_at` as None; and a `before_model` hook that changes the model yields a `ModelCalled.model` equal to the model the client received.
- AC-46: Through an in-memory span exporter: a run with two model calls and a parallel batch of three tool calls yields one `invoke_agent` span with two `chat` and three `execute_tool` children, each timed as its event records; a child run whose parent span the same exporter started is linked to it, and one whose parent it did not start carries `agentsdk.parent_run_id` only; every attribute FR-59 names carries the recorded value, and `gen_ai.provider.name` carries the name a client declares and is absent for a client that declares none; an unpriced call has no `agentsdk.cost_usd`; and a walk of every attribute of every span finds no message content, tool argument, tool result, `MODEL_API_KEY` value or database password.
- AC-47: A span exporter that raises, one that blocks, an OTLP/HTTP exporter pointed at a closed port, and a `SimpleSpanProcessor` over a blocking exporter each leave a run's status, result, events and stored rows identical to the same run without telemetry, and `Runner.run` and `RunHandle.result()` return while the blocking exporter is still blocked. A thread-identity spy shows no span created, ended or exported on the event loop's thread. Filling the queue increments `dropped`, and a raising exporter increments `errors`. In a fresh interpreter `import agentsdk` loads no `opentelemetry` module, and building the exporter with `opentelemetry.sdk` unimportable raises an error naming the `otel` extra.
- AC-48: The harness runs its whole task set offline, with a scripted model on this SDK's arm and a scripted stand-in for the other, and writes a report; every checker passes a known-good fixture and fails a known-bad one; the Claude arm's configuration carries exactly FR-61's tools, permission mode, setting sources and environment; both arms are costed from one `ModelPricing`; and no module under `agentsdk/` imports `claude_agent_sdk`.
- AC-49: FR-63's pre-flight and its outcome are recorded as a Genesis knowledge record before any live comparison runs.
- AC-50: A live report covers 12 tasks x 2 arms x 3 repetitions with every FR-62 measure, a missing measure marked unavailable rather than zero; names the model, versions, wire formats and date; lies where `git ls-files --others --exclude-standard` lists it, so AC-19's credential scan reads it, and passes that scan; and its findings are recorded as a Genesis knowledge record before M15 is approved.

### Phase 2, increment 2

- AC-51: On both stores, a plan round-trips: a two-node `PlanVersion` is stored, read back field for field with its `plan_hash` unchanged, replanned once, and the new version's `parent_plan` resolves to the first, which is itself unchanged on disk. A plan whose dependencies name an unknown node, and one whose dependencies form a cycle, are each refused at construction naming the node.
- AC-52: Applying migration `0007` to a database at `0006` that holds runs creates `plan_versions` and `plan_node_states` with non-null `tenant_id` and `project_id`, and applying it twice changes nothing (FR-17).
- AC-53: With a scripted client whose calls cost known amounts, a four-node plan under a USD ceiling shows the arithmetic of FR-67 and FR-68: the orchestrator and unallocated reserves are 20% each, a node proposing more than 40% of the unallocated pool is capped to it, nodes proposing nothing split the remainder equally, and a node that ends under its reservation returns the difference to the run pool.
- AC-54: Under `max_concurrent_subagents` of 4 and a run ceiling reached mid-flight, the run's total spend exceeds its ceiling by at most one model call per concurrently running agent, every agent at or over its reservation makes no further call, and the run ends `failed` with reason `budget_exceeded` while no new child run has started.
- AC-55: A USD ceiling on a model the effective pricing does not cover raises a configuration error at the call site naming that model; the same run under a token ceiling completes; a caller-supplied `ModelPricing` overrides the shipped table; and the table's date appears in the `ExecutionManifest`.
- AC-56: A child spawned at depth 3 is refused with `MaxDepthExceeded`, failing that node while its siblings finish; a nested child's reservation is drawn from its parent's, not from the run pool; and a run that would pass `max_tasks_per_run` refuses the spawn the same way.
- AC-57: A child whose result does not validate against its node's `expected_output_schema` is re-asked exactly once with the validation error in its history; a second invalid result ends the node `failed` with reason `output_contract_violation`; both attempts are charged to that node's reservation; and the invalid text is readable in the child's stored messages afterwards.
- AC-58: A diamond-shaped plan runs its two independent nodes concurrently and its dependent node only after both are `done`, respecting `max_concurrent_subagents`; cancelling the parent mid-flight cancels and awaits every running child, leaves no run `running` on either store, and satisfies NFR-22.
- AC-59: Each deterministic criterion is exercised both ways: `output_schema` passing and failing, `artifact_exists` with a matching and a mismatched `content_hash`, and `tool_succeeds` with a succeeding and a failing tool; each failure ends the node `acceptance_criterion_failed` naming the criterion. A plan carrying a `critic` criterion stores and reads back, and reaching it ends the node `criterion_not_available`.
- AC-60: A plan whose node fails its criterion replans within budget, produces a new `PlanVersion` whose `parent_plan` is the failed one, and carries a completed `side_effecting=True` node forward as `done` without rerunning it, proven by a counter in the tool that node used. With `max_replans` reached, and separately with the budget spent, the run ends `failed` carrying its last plan version.
- AC-61: A subagent whose `tool_profile` permits two of five registered tools receives exactly those two schemas in its `ModelRequest`, a call to one of the other three is refused as an unknown tool is, and the `ExecutionManifest` records the qualified names and `schema_hash` values that were sent. Applying migration `0009` twice changes nothing.
- AC-62: An agent driven past 0.75 of its context window compacts: the assembled prompt afterwards is smaller, the summary carries the maximum taint of the messages it replaced and their provenance, a `ContextCompacted` event names the artifact holding what was replaced, that artifact reads back with a matching `content_hash`, and the summarising call is charged to the agent's own reservation.
- AC-63: A full regression run still leaves AC-44's invariant intact with orchestration in place: the set of `run_id`s in `runs`, `messages`, `run_events`, `execution_manifests`, `artifacts`, `plan_versions` and `plan_node_states` is unchanged from before the run.

- AC-64: FR-79 and FR-80's refusals are proven as classes, not examples: `depth` as a `bool`, a non-int, 0, a negative and 2**31; `output_schema` and `Briefing.expected_output_schema` as a string, an int and a list, with a mapping accepted. For a refused briefing, `spawned()` is unchanged and no row is written in any table.
- AC-65: FR-81's fixture is proven both ways: a deliberately un-offloaded store call in one test fails that test with the store method named; the full suite passes with the fixture active, so no existing call site violates the property; and the fixture permits a synchronous store call made from a sync test and an offloaded call made from a worker thread.
- AC-66: FR-82's helper is proven on and off: with the refusal on, a checkout attempted from a thread with a running event loop raises and names the method, and the run's status is recorded as on any other failure path; with it off, the same checkout logs once, proceeds, and changes no run's status, events or stored rows.
- AC-67: A child briefed with a tainted artifact produces a request whose provenance manifest lists that input with its origin, trust zone and taint flags; the stored history shows FR-84's marker; the child's result still carries the input's taint; and a child briefed with no inputs adds no manifest entry. The example's injected-instruction check passes on provenance, and is shown to fail if the result's provenance is clean.
- AC-68: Over compactions whose script, result sizes, window, `keep_recent_turns` and `compact_at` vary, every `ContextCompacted` event's `tokens_before` and `tokens_after` equal the whole-request estimates recomputed from the stored history's view before and after it, and its `threshold_measure` is at least `compact_at` times the window and names its basis; a compaction decided by the provider's count and one decided by the estimate are each shown.
- AC-69: A failure injected at the summary write and at the event write each leave neither behind, on both stores: no stored summary without its `ContextCompacted` event and no event without its summary, the run ends `failed` with the store's error as any store failure does, and `sequence_no` stays contiguous. A compaction that completes writes both.

### Phase 3, increment 1

- AC-70: FR-87: on the in-memory store, a run whose sink is a `PublishingSink` over a scope-less sink completes and records the summary and its event as it did under M20, where today it fails with a TypeError; on both stores a sink naming another run, another tenant with the same run id, or another project is refused before anything is written; two tenants' in-memory runs with one run id keep separate histories; and the in-memory take-back still removes the summary when the event fails. M21's pre-flight decision on each of C4 to C6 is recorded, each repair has a test that fails without it, and each declared limitation has a test of the behaviour as declared.
- AC-75: FR-97: with a wrapper on `append` that makes the run's first bound write between the combined write's key and its append, the run id is filed under one key and the take-back on a failing event leaves that key's history as it was; an unbound append to a run id before the first write of its per-run bound view -- the view the Runner hands its loop, whose run id the Runner draws itself, so only that view can stand in for it -- is read back unbound in order with the bound view's messages, and a second tenant's run with the same id keeps a separate history while an unbound read of that id is refused; every sink the Runner builds for a top-level run, a subagent and an orchestrator's child names that run's tenant, project and run id; a bound combined write with a sink for another run is refused with nothing written; and on Postgres a scope-less sink whose emit fails leaves the summary stored and no event, as declared. Each repair has a test that fails without it.
- AC-76: FR-98: a call cancelled repeatedly at every await of acquiring, holding and releasing the database lock leaves no advisory lock held and every pooled connection returned, checked in `pg_locks` and the pool's statistics; after a holder fails, a key makes at most three attempts in all whether an attempt is cancelled or a waiter's own operation fails, and every call still waiting then fails naming the key; and two reaches whose names would join to the same text under a delimiter get different lock keys and never wait on each other.
- AC-71: FR-89 and migration `0010`: a version reads back field for field on both stores; a table test refuses each field with an invalid value by name at construction, and a `PUBLIC_GLOBAL` version with an `auth_scope_hash`; its content reads back against `content_hash`, and a tampered or missing artifact makes the version a miss that is refetched, never served; applying `0010` twice changes nothing; and neither store exposes a method that updates or deletes a version.
- AC-72: FR-90 and FR-91, with requests counted at the local test server (AC-30's seam): a page fetched twice within freshness is requested once, the second fetch served with identical content and the same version uri as its source, and `SourceFetched` then `SourceServed` emitted; after freshness a refetch records a new version whose `prior_version` is the old one; a non-2xx response is never cached; a table of the five scopes against four readers -- the same run, another run in the project, another project in the tenant, another tenant -- serves each exactly to its reach, with a copy carrying its own artifact and version and none of the origin's identifiers wherever the reader is outside the origin's tenant and project; a refused fetch records nothing; a fetch with no run scope keeps the final URL as its source; and a default `fetch_tool`'s `schema_hash` equals its value before M22 while a non-default scope or freshness changes it.
- AC-73: FR-92 to FR-94: three agents -- a parent and two children sharing one `ledger_run_id` -- recording one statement in different case, spacing, NFC and NFD forms, and with a case-fold-only difference such as "ß" and "ss", store one claim with three contributions and the union of their cited sources; a citation of a version from another tenant or a nonexistent one is refused and records nothing; a contribution from a run briefed with an untrusted input and citing nothing is untrusted; a clean contribution after an untrusted one, and an untrusted one after a clean one, leave the claim untrusted; a statement matching only a superseded claim records a new active claim; a supersession chain of three reads back in order; superseding an already superseded claim is refused, including when two supersessions race; migration `0011` applied twice changes nothing; and `ClaimRecorded` and `ClaimSuperseded` are emitted with their stated fields.
- AC-74: FR-95 and FR-96, the exit signal, on both stores: eight agents fetch four overlapping pages and record overlapping claims concurrently, each page fetched once and each statement one claim with every contributor, no source served to the second tenant, every claim at least as tainted as its sources, repeated 10 times with the agents' start order shuffled and random delays injected before each call, not fixing who reaches a key first (KNOWLEDGE-14f3ec8b); two Python processes on one database contend for one key and fetch it once; with the sleep injected, a holder that fails is retried by exactly one waiter whose delays lie within the stated bounds, for 3 attempts, after which every waiter fails naming the key; a cancelled waiter leaves the holder running and its result recorded; and no new runtime dependency appears in the package's requirements (NFR-24).

### Phase 3, increment 2

- AC-77: FR-99: with the backoff held open, a waiter cancelled during it leaves the key's budget as it was and the next waiter retries, while one cancelled during its operation spends an attempt; a `KeyboardInterrupt` thrown into the claim-lock's wait on a worker thread -- the coroutine driven by hand, since asyncio delivers no such exception to a task -- is raised once the thread's work is finished and undone, with no lock held and no connection out; every `KeyFailed` -- from the retrier, from the call whose own failure spent the budget, from a call finding the key failed, and after a cancelled last attempt -- has the failure that spent the last attempt as its `__cause__`; two ledgers whose lock names would join alike take different transaction locks; two `AgentSpec`s whose id, instructions and profile would join alike get different `agent_spec_hash` values, each beginning `v2:`; a waited fetch answered 404 emits `SourceUncached` with its wait and an unwaited one emits nothing new; example 21's corrected claim cites a source and its taint check fails against a clean provenance. Each repair has a test that fails without it; W1, C6 and B2 each have a test of the behaviour as declared; and the edit to `tests/test_claim_lock.py`'s caveat-2 test is listed.
- AC-82: FR-109: with the thread's future completed in the same loop iteration as the delivery -- made deterministic by handing the claim-lock a future the test completes -- a cancellation, an `asyncio.timeout` whose deadline coincides with the completion, the executor's `wait_for` around an acquire, and a non-cancellation exception are each raised after the undo, never returned past, with no advisory lock held and every pooled connection returned on the database path; the thread's own failure and its own cancellation are still its own outcome; and M25's dropped mutant, which removed the guard for a non-cancellation exception, is killed. The test fails against M25's code.
- AC-83: FR-110: a walk of every field of a tool's scope finds the Runner only at `_runner` and no other field holding a writer of verifications, and is shown to fail when another field holds one; the shipped tools that write the ledger or run plans, `run_plan` through a gated plan included, run with `record_validation` watched and never call it, and no shipped module but the one defining it names it; with the store's check bypassed, a verification naming a claim of another tenant, another project or another ledger is refused by the database, on a schema migrated through `0013`; applying `0013` twice changes nothing and every recorded migration checksum still matches; a claim only a critic contributed to fires `low_confidence`; and the README states the criteria order and the custom-tool limit.
- AC-78: FR-100 to FR-103, on both stores: a verification of each kind reads back field for field through both reads; a table test refuses each field with an invalid value by name; a subject in another tenant, project or ledger, or a node that is not a plan node of the ledger's runs, records nothing; migration `0012` applied twice changes nothing; neither store exposes a method that updates or deletes a verification; and the new store methods make no checkout from the event loop's thread (FR-81). Over generated ledgers, each of the five signals fires exactly when its rule holds, at both edges of `min_sources` and `confidence_threshold`, with a contribution whose confidence is None and with a critic's contribution excluded; `unsupported` and `thin_support` never fire together; a signal the policy leaves out never fires; a node with clean signals is `done` with a `clear` verification and no model call made (counted at the model client); a failing deterministic criterion fails the node with no gate row whatever its position among the criteria; and `GateEvaluated` names what fired. `GatePolicy` refuses each invalid field by name, `gate_all_nodes` without a critic, and a critic with any tool; the manifest of a gated run records its policy and an ungated run's records NULL. `record_validation` is in no tool registry and no tool the SDK ships calls it (FR-110), and no verification of any kind changes any claim's derived provenance.
- AC-79: FR-104 to FR-106, on both stores with a scripted critic: a node whose signals fire runs the critic exactly once, as a child of the orchestrator run drawing on the node's still-held reservation, briefed with the stored answer, the claims rendering and the cited sources' content as data-only inputs, each in its provenance manifest and the rendering at least as tainted as every claim; `approved` leaves the node `done`; `corrected` supersedes the named claim with the critic's run as contributor, keeps the chain readable, and stores the corrected answer as the node's output at least as tainted as both the answer and the critic's inputs; a corrected answer that fails the node's `expected_output_schema` is refused with nothing superseded; `escalate` fails the node `critic_escalated` and replans, and the rerun is gated afresh with its own one critic run; the orchestrator's labels carry the critic's provenance after every outcome, and the corrected answer, its stored output, a superseding claim and the critic's verifications each carry it, shown with a critic whose result alone carries a taint (M28 pre-flight); a `corrected` verdict with no corrections leaves the node `done` with the corrected answer and supersedes nothing; a reason or statement the ledger cannot record, and a paraphrase naming anything but the node's claims, fail the verdict schema; a store that refuses the critic's verifications fails that execution, and its rerun has its own one critic run; an invalid verdict, one naming a claim not the node's or a version not briefed among them, is re-asked once and then fails the node; a correction the store refuses fails the node with the applied ones recorded; a node whose reservation cannot make a call fails `budget_exceeded` with no critic run and does not replan; a briefing over `max_briefing_chars` fails `critic_failed: briefing_too_large` with no critic run; an unrunnable critic ends the plan at submission; with no critic configured a `critic` criterion still fails `criterion_not_available`; and a run with no `GatePolicy` and no `critic` criterion sends the same requests and records the same events as before M26 (NFR-29). Example 22 runs offline on both stores and live.
- AC-80: FR-107: over a fixture of gate rows, critic verdicts and external outcomes, the report's counts per signal and per threshold equal those computed by hand; `suggested_threshold` is the smallest value that flags every incorrect claim, and None below `min_outcomes`, with no incorrect outcome, and when a claim at confidence 0.95 or above is incorrect; a confidence exactly at a threshold is not flagged by it; a claim with two outcomes counts by its latest; critic verdicts never move the suggested threshold; a second tenant's outcomes never enter the report; and producing a report changes no row and no configuration.
- AC-81: FR-108, the exit signal, on both stores: example 23's contention under a gate, repeated 10 times with the agents' start order shuffled and random delays injected (KNOWLEDGE-14f3ec8b), runs the critic for exactly the expected set of first executions its corpus fixes, and at most once for any node execution; no claim, output or corrected answer is less tainted than what it rests on; every verification is in the run's tenant and project; AC-74's checks still hold; and no new runtime dependency appears in the package's requirements (NFR-27).

### Phase 4, increment 1

- AC-84: FR-111, on both stores:
  - **The verdict schema:**
    - a verdict whose `corrected_answer` holds a NUL or a lone surrogate is re-asked and then fails the node `critic_failed: output_contract_violation`, with no critic row written. So is a `corrected` verdict whose answer is only whitespace;
    - an `approved` verdict with `corrected_answer` `""` passes;
    - every string-typed node of the verdict schema carries an enum or a pattern.
  - **The report:**
    - `signals` has no `no_claims` entry, and `no_claims_fired` counts the gate rows whose `detail["fired"]` contains it;
    - a critic row whose node execution's gate row is out of range is not counted, even when another node's in-range gate judged the same claim.
  - **NFR-29:** both the ungated run and the run under a `GatePolicy` that gates nothing equal the committed fixture after FR-111's normalisation.
- AC-85: FR-112, on both stores:
  - **Read-back:** an interruption, its decision and a standing decision read back field for field.
  - **Refusals:**
    - a second decision for one interruption is refused, and on PostgreSQL by the unique key;
    - a row naming another tenant's or project's run is refused by the composite key `runs` now carries.
  - **State:** an undecided interruption past `expires_at` reads as expired.
  - **No updates:** no store method updates or deletes a row.
  - **No behaviour change:** the suite passes, with only the edits NFR-32 lists.
- AC-86: FR-113 to FR-117, on both stores with scripted models:
  - **The trigger:**
    - each of the three sources alone requires approval, and records itself as the trigger;
    - a permission-denied call is never asked about;
    - a hook's `MODIFY` is what the request shows and what runs;
    - `HALT` from `before_tool` is still ignored;
    - a predicate, a `describe` or a request that cannot be stored fails the call with no interruption;
    - `approval_policy` changes `schema_hash()` only when it is not the default.
  - **The turn:**
    - in a turn [approval call, free call, approval call], the free call runs only after both decisions, and all three run in issue order;
    - in a turn [free call, approval call], the free call runs before the wait;
    - the model is not called while any call is pending;
    - an approved call runs exactly once, and a rejected one returns `rejected: <message>`, labelled by its decision.
  - **Duplicate ids:** two turns reusing one tool call id get two interruptions.
  - **Sticky decisions:**
    - a sticky approval decides a sibling pending in the same turn and the next call of that tool by that agent, but not another agent's or another tool's calls, and not a call flagged by a predicate or a hook;
    - a sticky rejection likewise;
    - a call decided before a sticky decision keeps its decision.
  - **Expiry and cancellation:**
    - an interruption past `approval_timeout` is decided `expiry` and returns `approval expired`;
    - `approval_timeout` refuses `0`, a negative number, `inf`, `nan` and `True`;
    - cancelling a waiting run decides `cancel` for each pending interruption and ends it `cancelled` with no call run.
  - **`Runner.decide`:**
    - it refuses, raising the named exception with nothing recorded:
      - another tenant's interruption, as `UnknownInterruption`, even when it is decided;
      - a decided one;
      - an expired one;
      - one no run is waiting on;
      - a principal naming neither a user nor a service;
    - `RunHandle.approve` refuses another run's interruption;
    - `Runner.interruptions` from another tenant or project returns nothing;
    - two `decide` calls, and a `decide` racing the run's expiry, record exactly one decision;
    - `decide` awaited on another thread's loop wakes the run;
    - a wake that is dropped still leads the run to the decision within five seconds.
  - **Store failures:** with a fault injected, each case leaves no call run unapproved:
    - writing the interruption fails the call;
    - writing a decision fails `decide`, and the call stays undecided;
    - reading decisions leaves the call waiting.
  - **Never a tool:** AC-83's walk and static check find no route from a tool to `decide` or `interruptions`.
  - **Example 24** runs offline on both stores and live.
- AC-87: FR-118 and FR-119, on Windows with Developer Mode:
  - **Writes and edits:**
    - `write_file` creates and replaces, and `edit_file` replaces one unique occurrence;
    - a byte-order mark and CRLF line endings outside the span survive an edit;
    - `old` occurring twice, overlapping (`aa` in `aaa`) or not, is refused.
  - **Refusals,** each with nothing written and no temporary file left:
    - an absent `old`;
    - a missing parent;
    - `..`, an absolute path, a device name or an 8.3 name;
    - a symlink, junction or hard-linked target;
    - a path through a link resolving outside the root;
    - a directory;
    - non-UTF-8 or oversized content or file;
    - a target held open (`target in use`).
  - **No path outside the root is named** by any refusal.
  - **Changed since approval:** a target changed after `describe` and before execution is refused `changed since approval`.
  - **Atomicity:** a reader polling the target during writes reads only the old or the new content. A failed open counts as no read.
  - **Withheld names:** list, glob and grep never show a temporary name.
  - **Default policy:** both tools require approval by default.
  - **Example 25** runs offline on both stores and live.
- AC-88: FR-120 and FR-121, the exit signal, on both stores:
  - **Example 26** holds every check of FR-121 ten times, with the children's start order shuffled and random delays.
  - **A depth-2 chain:** a child's call needing approval inside a run spawned through `SubagentPool.spawn(depth=2)` is listed by `Runner.interruptions(run_id=<top-level>)`, emitted on the top-level stream, and decided through the top-level handle.
  - **Children inherit the parent's `approval_timeout`.**
  - **Cancellation:** cancelling the top-level run decides `cancel` for every pending interruption beneath it.
  - **Critic runs** never record an interruption.
  - **NFR-33:** no new runtime dependency appears in the package's requirements.

### Phase 4, increment 2

- AC-89: FR-122:
  - **Example 26:**
    - with b.txt never rejected, the shared rejection check fails, even when the race's losing reject carries a message;
    - the live checks, run over an offline run whose screen skips any one path, fail.
  - **The sweep:** an orphan whose name differs from its target only by a character Python folds and NTFS does not (the Kelvin sign) is not swept. One differing only in ASCII case is.
  - **Example 23:** with no lost race, the live run prints `[SKIP] not exercised` for that check, and the offline run fails.
- AC-90: FR-123 to FR-126, on both stores, against real local stdio servers of both eras:
  - **The tools:**
    - a server's tools are offered as `<alias>__<name>` after `allow` and `deny`, and only to agents whose profile names them (P4-D30);
    - a name outside the pattern, a name listed twice, a name equal to a registered tool's, and a schema the validator refuses are each skipped and recorded.
  - **Results:**
    - a success, an `is_error` result, a JSON-RPC error, a round-trip timeout, and an `outputSchema` mismatch each give the result FR-125 states;
    - every result and run-time error is untrusted and data-only, with an `mcp://` source (NFR-35).
  - **Connections:**
    - two tenancies' runs never share a connection;
    - two runs of one tenancy on one loop share one;
    - the era found is recorded.
  - **Lifecycle:**
    - a server killed mid-call fails that call, is restarted once, and after a second exit fails its tools;
    - an unreachable server leaves its tools absent, with `McpServerUnavailable` emitted;
    - `aclose` and garbage collection each leave no server process or child running (NFR-39);
    - cancelling a run cancels its call.
  - **Configuration:** the manifest names each server's command, its env variable names and its filters, and no value. No env value appears in a row, event, span, log line or exception's text (NFR-37).
  - **Without the extra:** with `mcp` uninstalled in a subprocess, `import agentsdk` and a run with no servers succeed. A `Runner` given a server raises `ImportError` naming the extra (NFR-34), and the MCP methods raise `UnknownMcpServer` on a `Runner` with none.
  - **NFR-38:** a run with no servers equals the committed NFR-29 fixture after FR-111's normalisation.
- AC-91: FR-127 to FR-129, on both stores, with the catalog's clock replaced:
  - **First sight:** a tool seen for the first time is unavailable until accepted, and its `McpToolBlocked` has no previous hash.
  - **Changes:** a change to each of the title, description, input schema, output schema and annotations blocks the tool, and `McpToolBlocked` names the part that changed; a change to `_meta` or `icons` alone does not. A model's call to it is refused `ToolBlocked`.
  - **Acceptance:**
    - accepting through `Runner.accept_tools` or a server's `accept` makes it usable;
    - `accept_tools` refuses in FR-127's order;
    - rows read back field for field, and none is updated or deleted;
    - another tenancy's acceptance never makes a tool usable;
    - a failure to read acceptances leaves the tool unavailable (NFR-36).
  - **When the catalog is read:** a list-changed notification on each era, a passed `ttlMs`, and a stale listing each cause a read.
  - **Approval:**
    - `require`, `never` and `by_annotations` map as FR-128 states, and annotations set a trusted tool's spec as stated;
    - `by_annotations` is refused for an untrusted server, and an untrusted server's annotations change nothing;
    - a standing decision does not apply after its tool's hash changes (NFR-36);
    - the approval request shows the full arguments, the tool hash and the description as accepted.
- AC-92: FR-130 to FR-132, on both stores:
  - **The HTTP server:** a local Streamable HTTP server of each era serves tools with a required header. The header's value is found in no row, event, manifest, span, log line or exception's text.
  - **Refusals:** a non-loopback `http` URL, a URL with user information or a fragment, a redirect, a 401, and a response body over 4 MiB are each refused as FR-130 states.
  - **Carried from M34:** a schema whose check times out is checked once per connection, however often its listing is read again with `ttlMs` 0; a listing's age runs from the start of its read.
  - **Resources and prompts:**
    - a read is stored as an artifact of its tenancy with NFR-35's labels, and briefs a child as an input with its provenance;
    - a prompt is returned as an `McpPrompt` with those labels;
    - another tenancy's connection is never used;
    - `<alias>__read_resource` is offered only with `resources_as_tool`;
    - a prompt not accepted in its current version is refused.
- AC-93: FR-133 and FR-134, on both stores, against servers of both eras:
  - **The kinds:** a form elicitation and a url elicitation each record an `additional_user_input` interruption, with the schema or the full URL. The call waits past its `call_timeout` without failing.
  - **Answers:**
    - `respond` with `accept` and valid content continues the call once with it, under its original approval;
    - content that does not match the schema is refused;
    - `decline`, `cancel` and expiry each reach the server as that action;
    - a fourth input request fails the call.
  - **Refusals and races:**
    - `respond`'s refusals, and its race with expiry, behave as FR-115's do;
    - `InterruptionKindMismatch` is raised for each wrong-kind call;
    - migration `0018`'s constraints refuse an input decision of `approve`, and an approval decision of `accept`.
  - **Unsupported requests:** a sampling or roots request is answered as unsupported and recorded `external_tool_input`.
  - **No URL opened:** the SDK opens no URL; this is asserted with a URL the test serves and watches.
- AC-94: FR-135, the exit signal, on both stores:
  - **Example 31** holds every check of FR-135 ten times, with the children's start order shuffled and random delays.
  - **Each check fails without its subject:** a test removes, in turn, the change, the shadowing tool, the injection, the input request and the approval. Each removal fails the check that names it.
  - **NFR-34:** the package's runtime dependencies are unchanged, and `mcp` appears only in the `mcp` and `examples` extras.
  - **Pre-flight additions (owner, M37):**
    - `mcp_blocked` lists a first-sighted tool and a changed tool, with their previous hash and changed parts;
    - it lists neither once they are accepted;
    - it reads a stale listing again.
    - An input request over 64 KiB, in either mode and either era, records nothing and fails its call. One of exactly 64 KiB is recorded.

### Phase 5, increment 1

- AC-95: FR-136:
  - **Example 31:** a journalled execution whose call is absent from a `completed` run fails the "lost executions" clause in its live checks, run over an offline record;
  - **the barrier:** its timeout is greater than `HOLD_BOUND`, asserted on the values in force.
- AC-96: FR-137 to FR-141, FR-146 and FR-147, on both stores, on `FakeProvider`:
  - **The spec:** a tag without a digest, a limit at 0, over its maximum or switched off, and an `env` value `unstorable_reason` refuses each raise `ValueError`.
  - **The manager:** a workspace is created at a run's first need and never before; two tenancies' runs, and two runs of one tenancy, never share a `"run"` workspace; a run without a provider fails `WorkspaceUnavailable` before its first model call.
  - **The fake provider** honours every behaviour of the contract suite.
  - **The records:** `workspaces` and `workspace_commands` hold what FR-140 states; a row's removal columns are written once; the manifest's `workspace` column names no `env` value.
  - **The tools:** they are offered only to a run with a workspace whose profile names them, and a path outside `/workspace` is refused at step 2; `run_command` waits for approval by default and runs after an approve decision only, once, and with `AUTO` runs without one; every result and error carries NFR-42's labels.
  - **NFR-41:** a run without a workspace matches the committed NFR-29 fixture.
- AC-97: FR-142 to FR-145, in tests marked `docker`, run live before review:
  - **The contract suite** passes on `DockerProvider` as on `FakeProvider`.
  - **Hardening, observed from inside a command:** uid and gid 65534; no capability; `no_new_privs` set; no network interface but loopback; the root read-only; `/tmp` capped; the cgroup's memory, swap, CPU and pid limits equal the spec's; `docker inspect` shows the log driver `none`.
  - **The environment:** a command sees `WorkspaceSpec.env` and nothing of the host's; no value appears on a `docker` command line, in `docker inspect`'s `Cmd`, `Args` or labels, or after the command's container is gone; a `DOCKER_*` name and two names differing only in case are refused (DECISION-504c7f04).
  - **The disk reading:** a reading that fails refuses the next command as a full workspace does.
  - **Transfer:** a symlink, absolute and relative, a hard link, a FIFO, an absolute path and a `..` path each fail an export, named; a stream over 16 MiB or 10,000 members fails while reading.
  - **Bounds:** a write past `max_workspace_bytes` refuses the next command with `WorkspaceRefused` naming the bound, and the overshoot is recorded; a command printing 20 MB keeps `max_output_bytes` and is marked cut.
- AC-98: FR-148 and FR-149, on both stores, on `FakeProvider` and, marked `docker`, on `DockerProvider`:
  - FR-146 and FR-147's behaviour, settled on `FakeProvider` in M38, holds on `DockerProvider`;
  - a timed-out command returns `killed: "timeout"`; a cancelled run reports cancelled only after its command's container is gone; a process ignoring `SIGTERM` that left its group is gone too;
  - every result and error carries NFR-42's labels;
  - a kill that fails is recorded with `kill_error`; a cancelled command is killed and recorded within 10 s of the cancel, the workspace's removal keeping its own bound (DECISION-f3e99c07);
  - wherever a cancel lands in a command's life, the command that started is ended and recorded once;
  - M39's carried items (DECISION-d4ede901) each come with a test that fails without it: `cpus` outside whole hundredths is refused; an image's declared volume goes with its command's container; 2000 empty folders measure at least 2000 * 4096 B on both providers; a listing that fails raises a documented error; example 32's refusal check reads the error's class.
- AC-99: FR-150 to FR-153, on both stores:
  - an exported file is an artifact of its run with NFR-42's labels and the last command's id; a link exported fails;
  - a `"run"` workspace is removed when its run ends, completed, failed or cancelled; a `"plan"` workspace when its top-level run ends; a kept one only when released or at `aclose`;
  - reaping removes the containers and volumes of a dead owner, records `reaped`, and touches neither an unlabelled one nor one whose owner is alive;
  - `max_concurrent_workspaces` holds, the wait is cancellable and recorded, and no child reaches another plan's workspace.
- AC-100: FR-154, the exit signal, on both stores:
  - **Example 36** holds every check of FR-154 ten times on `DockerProvider`, with the children's start order shuffled and random delays, and the gates hold its plan on `FakeProvider`.
  - **Each check fails without its subject:** a test removes, in turn, `--network none`, the transfer filter, the pid limit, the disk bound, the container kill on cancel, and reaping. Each removal fails the check that names it.
  - **NFR-40:** the package's runtime dependencies are unchanged.

### Phase 5, increment 2

- AC-101: FR-155 to FR-158, on both stores:
  - **The carried items:** each repair's test fails without it.
  - **Compute:** a 2 s busy loop reads within 10 % of 2 CPU-seconds on Docker; a command that prints a forged reading, or whose detached child does, is charged its own; a command killed at its timeout is charged its ceiling; the model never reads the wrapper's line.
  - **Charging:** a plan with `cpu_second_usd` set stops `budget_exceeded` when compute exhausts its ceiling, the command that crossed it recorded; with None, compute is counted and nothing is charged.
- AC-102: FR-159 to FR-163, on both stores:
  - **The spec:** each refused `egress` value raises `ValueError`.
  - **The proxy:** the allowed pair connects; an IP literal, an unlisted host, a listed name resolving to a private address, a ClientHello whose SNI differs, plain HTTP and a second request are each refused and recorded by reason; a direct connection and a DNS lookup from a command fail; a neighbour's network is unreachable.
  - **Lifetime:** no network or proxy remains after the run's end, `release_workspace`, `aclose()` or reaping.
- AC-103: FR-164 to FR-167: a sandboxed server answers a plan's calls; it reaches no network, no host port and no neighbour; a server that ignores its stdin's end is gone after `aclose()`, and a dead `Runner`'s after reaping.
- AC-104: FR-168 to FR-170, on both stores: a snapshot restores the state at its taking, links kept inside Docker; another tenancy's, a released one and one past the bound are refused; nothing of a snapshot remains after its release or reaping.
- AC-105: FR-171, the exit signal: example 41 holds every check ten times on `DockerProvider`, shuffled with random delays, and the gates hold its plan on `FakeProvider`; each check fails without its subject -- a test removes, in turn, the internal network, the proxy's address check, its SNI check, the server's container removal, the snapshot's tenancy check and the compute charge, and each removal fails the check that names it.

### Phase 5A, increment 1

- AC-106: FR-172 and FR-173, on both stores: a plain run with a USD ceiling, and one with a token ceiling, each ends `budget_exceeded` after the model call that crossed it is recorded, unless that call was its final answer, when it completes with its spend recorded; one crossed by a command's compute ends the same way, the command recorded; a budget beside a lease, on a pool-placed child or on an orchestrator's run raises `ValueError`, and a USD ceiling on an unpriced model raises `UnpricedModel`, each before the run starts; a run without a budget records what it did before M48.
- AC-107: FR-174 to FR-178, on both stores: each refusal of FR-174 and FR-175 raises before anything is created, and files past a bound are refused before anything is written; files are recorded as path and SHA-256 only; an export waits for approval and a command does not; the manifest's `preset` names `general` and its version, and is NULL for a run without the preset; an orchestrator's `role_turns` briefs the general subagent with its turns and every other role with 4; example 42 holds every check offline, on Docker and live, and each of its checks fails without its subject.
- AC-108: FR-179 and FR-180: every task's checker accepts its good outcome and rejects its bad and tricky ones; this SDK's arm runs a sandbox task with its files and egress, refuses its exports, reads the kept workspace through `export` and releases it; the Claude arm runs a sandbox task in its container and is read back, with no credential in its image; nothing in a gate pulls or builds an image.
- AC-109: FR-181 to FR-183, the exit signal: the report covers every task three times on each arm, per kind and overall, with the preset's version, the model and both SDKs' versions; example 43 holds every check ten times on `DockerProvider`, shuffled with random delays, and the gates hold it on `FakeProvider`; each check fails without its subject -- a test removes, in turn, the plain run's budget check, the export's approval, the workspace's egress check, and the tenancy filter (the `WorkspaceManager`'s key by tenant and project, FR-138, and the store's tenant predicate, each removed on its own), and each removal fails the check that names it.

### Phase 5A, increment 2

- AC-110: FR-184 to FR-187, on both stores:
  - a child's reservation is `delegation_fraction` of its parent's remainder, and its unspent amount returns to the parent;
  - a parent whose children hold its budget makes no call past its own remainder;
  - each refusal of FR-185 at construction and before the run raises before anything is created;
  - a refused call returns a tool error, and one refused by its files or reservation spawns no run and takes no task count;
  - the child's workspace holds only the named files, recorded by SHA-256;
  - a child's answer carries its inputs' highest taint;
  - a child's `delegate_task` is refused;
  - cancelling the parent ends its children `cancelled`;
  - a spawn under `REQUIRE_APPROVAL` waits for its decision;
  - a run without `delegate_task` records what it did before M52;
  - example 44 holds every check offline, on Docker and live, and each of its checks fails without its subject.
- AC-111: FR-188 and FR-189: every delegation task's checker accepts its good outcome and rejects its bad and tricky ones; each row reports whether its run delegated and how many children it ran; the report covers every task three times on each arm, with the preset's final version.
- AC-112: FR-190, the exit signal: example 45 holds every check ten times on `DockerProvider`, its starts shuffled with random delays, and the gates hold it on `FakeProvider`. Each check fails without its subject: a test removes, in turn, the child's reservation check, the files bound, the child's lack of the delegation tool, the spawn's approval, the tenancy filter, and the cancellation of children, and each removal fails the check that names it.

### Phase 6, increment 1

- AC-113: FR-191, FR-192 and FR-194, on Postgres: a run's row carries its owner and a lease renewed while it lives, renewed again after lapsing while still owned, and cleared at its terminal write, never restored after it; a run whose owner is replaced stops its work with `RunLeaseLost` from `result()` and `Runner.run()`, and none of its owned writes lands after; any `Runner` in the tenancy decides a live owner's pause and the owner continues within 5 s; an overdue interruption is decided `expiry` once, by the database's clock, whoever finds it first, and `Runner.interruptions` writes nothing; each refusal raises before anything is written; example 46 holds every check, and each fails without its subject.
- AC-114: FR-195: a claim lease is taken by one holder at a time across processes, holds no pooled connection, lapses when its holder's process dies, and is never held past its operation's bound; a lapsed holder's write is refused `ClaimLeaseLost` whether or not its key was taken again, keeps nothing and counts as an attempt; 32 concurrent holders on a pool of fewer connections all complete (C6); FR-95's and FR-98's tests pass with only NFR-55's listed edits.
- AC-115: FR-193 and FR-196 to FR-200, on Postgres, with `FakeProvider` and on Docker: a killed process's paused run is resumed by another with the same spec and configuration and completes, its paused turn's finished results kept in position, no `before_tool` hook or finished call run again, its usage, its budget (its children's spend included, DECISION-23552895), turns and task count continuous; its workspace is reattached with its files (on Docker, and in one process on `FakeProvider`), and a lost one fails its prepared workspace calls `WorkspaceLost` with the model told; a started call of a tool not idempotent is `OutcomeUnknown` and an idempotent one runs again; a pending input request is decided `cancel`; an orphaned child is taken and ends `cancelled`; `aclose()` detaches a paused run with nothing written, raises `RunDetached`, drops it from the renewer so its lease lapses, spares its workspace and snapshots and removes the rest, while a cancelled `Runner.run` caller, a timeout, a loop shut down without `aclose()` and `RunHandle.cancel()` still end it `cancelled`; of two resumes at once exactly one proceeds; a run resumed by the `Runner` that held it before gets a fresh owner value (moved from AC-113); each refusal of FR-197 raises before any row is written; a paused run's workspace is never reaped by a `Runner` on its store; example 47 holds every check, and each fails without its subject.
- AC-116: FR-201, the exit signal: example 48 holds every check ten times on `DockerProvider`, its starts shuffled and its processes killed at random points, and the gates hold it on `FakeProvider`. Each check fails without its subject: a test removes, in turn, the lease check on resume, the claim, the renewer, the owner condition on writes, the lease check before a call's step 6, the `started` record, the atomic pause write, the holder check on claim writes, the claim lease's renewal, the paused turn's record, the outcome-unknown rule, the spec and configuration comparison, the `WorkspaceLost` rule, the orphans' cancellation, expiry by the database's clock, `aclose()`'s detach and its write suppression, the renewer dropping a detached run, `aclose()`'s workspace exemption, the reaping exemption, the tenancy predicate on listing and resuming, and the spend carried into the rebuilt budget (DECISION-81d3a8a6, M58 round 1), and the check it guards fails.

### Phase 6, increment 2

- AC-117: FR-202 and FR-203, on Postgres and in memory:
  - a run's task is written with its row;
  - each tool turn of a recoverable run writes its turn record in one transaction with its assistant message, and with its `ModelCalled` under the SDK's event sink, after the `after_model` hook, and a response with an unfinished stop reason writes none;
  - each call's prepared, started and finished marks are written as stated, each an owned write, and a failed prepare write fails its batch `check_failed` with no call run;
  - every batch from the first with a call awaiting approval is recorded only by the atomic pause write, and a failed pause write runs none of its calls;
  - the row is removed with the TOOL message, a pause sets it paused, and `aclose()` detaches only a paused row's run;
  - every call's key is a `str` matching FR-203's formula on Postgres and in memory, stable across pause, resume and recovery, distinct per call, the same for a call run again, and present in `ToolScope` and `ToolCalled`;
  - an MCP test server receives the key in the request's metadata;
  - a resume re-supplying a tool with a different `idempotent` is refused `mismatch: tools_sent`;
  - increment 1's tests pass with only NFR-60's listed edits.
- AC-118: FR-204 to FR-206, on Postgres, with `FakeProvider` and on Docker, at each of example 49's crash points:
  - a killed process's running run is listed recoverable, resumed by another with the same spec and configuration, and completes, or ends as the loop's decision on its last message makes it end;
  - no finished call runs again, and no `before_tool` hook once its batch's prepare record was written;
  - an idempotent started call runs again with its key, and any other is `OutcomeUnknown`;
  - its turns are counted without compaction calls, and its usage and budget are continuous from its events, the governor never charged an unknown;
  - its cost is unknown after the crash, and a clean pause's stays known;
  - no call needing approval runs without its decision, a kill between a batch's preparation and its pause write included;
  - on Docker its volume is reattached with its files, a spared workspace's dead containers are released while its volume survives, a recovered run's running command survives another `Runner`'s reaping, and a lost workspace is recorded once, its calls failed as FR-204 states;
  - `abandon` ends a lapsed or unleased run `cancelled` in one transaction, its claim included, with a complete record, a started call `OutcomeUnknown`, and its children cancelled;
  - no recoverable run's volume is reaped;
  - each refusal raises before anything is written;
  - a run killed after its terminal event and before its terminal row is finished from that event by `resume` and by `abandon`, with no second terminal event;
  - NFR-61's write count holds, and its median is reported.

  Example 49 holds every check, and each fails without its subject.
- AC-119: FR-207, the exit signal: example 50 holds every check ten times on `DockerProvider`, its starts shuffled and its processes killed at random points, and the gates hold it on `FakeProvider`. Each check fails without its subject. A test removes, in turn:
  1. the task's write with the run;
  2. the single transaction of the assistant message and its turn record;
  3. the prepare record;
  4. the pause write's recording of a batch awaiting approval;
  5. the `started` record;
  6. the `finished` record;
  7. the row's removal with the TOOL message;
  8. the pause update's atomicity;
  9. the key's stability, recomputed from the stored position;
  10. the key's distinctness;
  11. the key's delivery to MCP calls;
  12. the `idempotent` comparison on resume;
  13. the outcome-unknown rule for a running turn;
  14. the terminal decision for a last assistant message;
  15. compaction's exclusion from turn counting;
  16. the claim without a pause;
  17. the `no lease` refusal and `abandon`'s null-lease claim;
  18. the lapsed-lease condition on `abandon`'s claim;
  19. `abandon`'s single transaction, its children's cancellation and its workspace removal;
  20. the `no turn record` refusal;
  21. `WorkspaceLost` for unprepared calls and the loss's durable record;
  22. the reaping exemption for a running run's volume, `release` only under a lapsed lease and a dead current owner, and `release` judged by the run row rather than the workspace's label;
  23. the unknown-cost rule;
  24. the budget charged from events only;
  25. the tenancy predicate on listing, recovering and abandoning.

  Each time, the check that the removed subject guards fails.

### Phase 6, increment 3

- AC-120: FR-208 to FR-210, on Postgres: example 51 rebuilds every kind of run it builds with no discrepancy and every rule examining at least one subject, each altered fact is reported by the discrepancy that names it, a rebuild writes nothing and does not see a write committed after its snapshot, and a run of another tenancy raises `RunNotFound` naming nothing of it.
- AC-121: FR-211, on Postgres and in memory: every model call of a run on Postgres, on each of its write paths and compaction included, has its `model_answers` row with the request's hash, the model's answer before the `after_model` hook, its stop reason, usage and cost, written in its `ModelCalled` transaction under the SDK's sink; every stored result has its `stage` and, when step 5 produced a call, its `call_hash`, kept across a pause, a recovery and an abandon; every interruption written from M63 has its `message_seq` and `position`; in memory nothing is recorded; NFR-65's bound holds.
- AC-122: FR-212 and FR-213, met at M65 (M64 its model side), on Postgres with `FakeProvider` and on Docker: example 52 re-runs every recorded kind of run with no divergence and its recorded end, each change diverges at the turn and subject it first reaches, every refusal is made before anything runs, and every stand-in's use count is zero after each re-run and rises under the control run.
- AC-123: FR-214, on Postgres: example 52's compacted, recovered, abandoned and delegating runs re-run with no divergence, and each of their changes diverges where it first reaches.
- AC-124: FR-215, the exit signal: example 53 holds every check ten times on `DockerProvider`, its processes killed at random points, and the gates hold it on `FakeProvider`. Each check fails without its subject. A test removes, in turn:
  1. the purpose's comparison;
  2. the request hash's comparison;
  3. the post-hook message's comparison;
  4. the stage's comparison;
  5. the call hash's comparison;
  6. the needs-approval comparison;
  7. the divergence on a model call the record does not have, on the run whose budget is raised;
  8. the model answer's substitution, in order;
  9. the recorded decision's substitution;
  10. the stored result's substitution;
  11. the budget's charge from model calls;
  12. the budget's charge from workspace commands;
  13. the budget's charge from children's spend;
  14. the end's comparison;
  15. the compactor's reset at a stored `RunResumed`;
  16. the re-ask count's reset at a stored `RunResumed`;
  17. the lost-workspace notice at a stored `RunResumed`;
  18. the skipping of superseded answers;
  19. the routing of the re-run's writes away from the store;
  20. the suppression of telemetry;
  21. the rebuild's result rule;
  22. its usage and cost rule;
  23. its end rule;
  24. its approval rule;
  25. its key rule;
  26. its turn rule;
  27. its setup rule;
  28. the rebuild's snapshot read;
  29. the `in-memory store` refusal;
  30. the `not ended` refusal;
  31. the `not recorded` refusal for a model call without a usable row (none, or a null `event_seq`);
  32. the `not recorded` refusal for a null request hash;
  33. the `not recorded` refusal for a missing stage;
  34. the `not recorded` refusal for a missing terminal event;
  35. the `child` refusal, on the named child run;
  36. the `plan` refusal, on the named plan run;
  37. the `budget_lease` refusal, on the named lease run;
  38. the `mcp` refusal, on the named MCP run;
  39. the tenancy predicate on rebuilding;
  40. the tenancy predicate on re-running.

  Each time, the check that the removed subject guards fails. Each comparison removed has its own changed run, asserted at its exact turn and subject, and each rule removed its own altered fact.

### Phase 6, increment 3a

- AC-125: FR-216 and FR-217, offline with `FakeProvider`: a completed run with a schema has
  `structured` equal to its parsed `output`; a run with no schema, a run failed
  `output_contract_violation`, and a cancelled run have `None`; each path that returns a
  `RunResult` is covered. `strict_output` puts `"strict": true` in the payload, a refused strict
  schema is retried without `response_format` and still validated, and each invalid
  `strict_output` is refused by field name. Live, on the gateway's model: a schema run with
  `strict_output` ends `completed` with `structured` set.
- AC-126: FR-218 and FR-219: offline, a client with `cache_prompts` marks exactly the system
  message and the last message with text, and a client without it builds a payload equal, byte
  for byte, to that of M62's code for the same request. Live, on the gateway's model: a run of
  three turns whose prefix exceeds the model's minimum reports `cache_read_tokens` above 0 from
  its second call, and its cost uses the cache prices; and a request refused for its marker is
  sent again without one and the run completes. The comparison report of FR-219 exists.
- AC-127: FR-220 and FR-221, offline with an HTTP transport replaying recorded server-sent
  events: a streamed text answer and a streamed parallel tool-call answer each produce the same
  `ModelResponse` as their unstreamed bodies; the deltas joined equal the content; a retried call
  shows a new `attempt`; a cut stream, a malformed chunk and a refused `stream` each behave as
  FR-221 says; cancelling a run mid-stream ends its `text()` iterator and leaves the run
  `cancelled` as today; a run without `stream_text` streams nothing and sends no `stream` field.
  Live, on the gateway's model: a run with `stream_text` yields more than one delta, their join
  equals `RunResult.output`, and its usage and cost equal an unstreamed run's accounting.

### Phase 6, increment 4

- AC-128: FR-222 to FR-228. Offline: each argument list the provider builds (clone, VM settings,
  port forward, start, the command's unit with every P6-D54 property, the kill, the removal) is
  checked exactly; each FR-223 failure removes what it made and names its cause's class; FR-226's
  refusals name their milestone; the setup bound is the provider's. Live, marked `vm`, with a
  template built by FR-222: the workspace contract suite (`tests/workspace_contract.py`) passes on
  `VirtualBoxProvider`; from inside a command the network is `lo` only, the host's `10.0.2.2:5432`
  and a public address are unreachable, `/` is read-only, the user is `agent`, and `sudo` fails; an
  allocator past `memory_bytes` ends `limit` `"memory_bytes"`; a fork loop stays under `pids`; a
  command that ignores SIGTERM and leaves its session is gone after a timeout and after a cancel;
  an `env` value reaches the command and no command line; `aclose` and reaping leave no labelled VM;
  a VM without labels is untouched; example 54 runs.
- AC-129: FR-229. Live, marked `vm`: examples 34 and 35 run on `VirtualBoxProvider`, and example 36's
  hostile plan passes every FR-154 check on it three times, the killed `Runner`'s VMs reaped.
  Offline the same plan passes on `FakeProvider`.
- AC-130: FR-230 to FR-233. Offline: the proxy unit's and an egress command's argument lists, and
  the `nftables` rules, are checked exactly; a proxy that never listens fails the workspace and
  removes its VM; a report session that ends without a stop records `proxy_ended` and refuses the
  next command; a stop reads every report to the session's end; `start_egress` stops a leftover proxy
  before starting one; FR-161's program listens where `listen` says and, without it, as before;
  example 38 passes on `FakeProvider`. Live, marked `vm`: example 38 holds every FR-233 check on
  `VirtualBoxProvider` with its controls, every connection recorded with its event and no token, and
  no VM left after `aclose()`; a workspace without egress still sees `lo` only. Docker: example 38
  still holds every FR-163 check.
- AC-131: FR-234 to FR-238. Offline: the snapshot and restore commands and the server's SSH and unit
  argument lists are checked exactly; a snapshot id that is not a plain name is refused before any
  path is made; a copy cut past its bound, or failing either way, leaves no file and no VM; a
  `.part` file is never listed; a server restart kills the earlier unit first; a start from a
  snapshot slower than the setup bound but inside FR-238's sum is ready, one past the sum is not
  ready and names it, a plain start keeps the setup bound, and both places a `Runner` builds
  workspace tools give them FR-238's deadline; examples 39 and 40 pass on `FakeProvider`. Live, marked `vm`: a workspace holding links, modes, a name with spaces
  and a large file is snapshotted, changed, and a second workspace started from the snapshot
  reads the state at the snapshot, links as links; example 40 holds every FR-170 check and
  example 39 every FR-237 check on `VirtualBoxProvider`, with no VM and no snapshot file left
  after `aclose()` and release. Docker: examples 39 and 40 still hold every check.

## Risks

- **A published history publishes every file ever committed.** Removing a file from the tree does not remove it from history, so an exclusion applied only to the current tree publishes the excluded file anyway. Mitigation: decide what is published per commit, not per tree, before the first push.
- **Examples drift from the SDK.** An example that stops running teaches a wrong API with the authority of the repository behind it. Mitigation: AC-17 runs every example in the gate.
- **Provider neutrality is only half-proven.** AC-9 switches upstream providers, but through one gateway speaking one wire format. That proves model-agnosticism, not wire-format-agnosticism; a genuinely second wire format remains unproven until a non-LiteLLM adapter exists. Mitigation: state the limit honestly now, keep `ModelClient` the only place provider shape is known, and treat the second wire format as Phase 0/1's real exit criterion rather than pretending Phase 0 closed it.
- **Postgres credentials.** Resolved: the harness connects to `<db_name>` as `<db_user>` (ASSUMPTION-6c8f0f59), and every database-backed gate since M5 has run against it. An M10 verification probe printed the password on 2026-09-13. The owner declined rotation for now, because this database is for development only (DECISION-1a5942ea); revisit if it becomes reachable from other machines, the password is used anywhere else, or it moves toward shared or production use. Probes must never print a password or a connection string.
- **Gateway reachability is partly filtered.** `GET /v1/*` is blocked by Envoy today. If the filter later extends to POST paths, every model-backed gate fails for reasons unrelated to the code. Mitigation: keep a scripted stub `ModelClient` so loop logic stays testable without the network.
- **Unused seams may be designed wrong.** `RunInterruption`, `ToolExecutionOutcome`'s unreachable variants, and `PrincipalContext` are specified against needs no Phase 0 code exercises. Mitigation: accepted deliberately and bounded — each is a type or a column, not a subsystem.
- **A connection pool is a new runtime dependency.** FR-20 most likely needs `psycopg_pool` (via `psycopg[binary,pool]`) and touches every store method. Mitigation: NFR-6 forbids vendor agent SDKs, not infrastructure libraries, and `psycopg_pool` is maintained by the psycopg project itself — but the choice is a decision to record, not a detail to slip in.
- **Hardening an approved milestone can regress it.** FR-17 through FR-21 change `postgres.py`, which M5 took nine review rounds to approve. Mitigation: the existing 423 tests are the regression gate and must stay green unchanged; any test that has to be edited to accommodate a change is a signal to re-examine the change, not the test.
- **A single golden eval carrying three assertions may pass for the wrong reason.** Mitigation: assert each path independently rather than asserting only the final status.
- **Cache semantics for Anthropic over the gateway are unverified.** Caching could not be triggered without cache markers, which this adapter cannot send, so FR-29's "prompt includes cache tokens" was measured for OpenAI only. Mitigation: the adapter normalises to the canonical meaning; re-verified when the native Anthropic adapter lands.
- **Reasoning effort changes the conversation shape.** Claude returned `thinking_blocks` and `reasoning_content`, which `Message` cannot carry. A two-turn tool loop without them returned HTTP 200, with 0 reasoning tokens on turn 2 in one observation. Mitigation: recorded, and carried by the Phase 0/1 decision to return thinking blocks.
- **An `after_tool` hook can overwrite declared provenance with a more trusted one.** ADR-26 says only a validator or policy decision may clear taint, and a hook is developer code. Recorded; not closed in M10.
- **Address pinning must keep TLS correct.** Connecting to a checked IP must still verify the certificate against the host name. Mitigation: AC-30 runs its success path over TLS.
- **Parallel tool calls change what a hook observes.** Before Phase 2 a hook saw one tool call at a time; under FR-44 its `before_tool` and `after_tool` for two calls of one turn can interleave, so a hook that keeps per-call state in shared fields can mix them up. Mitigation: FR-44 states the contract, `max_concurrent_tools=1` restores sequential calls, and AC-35 covers mixed batches.
- **Cancellation cannot stop a thread.** A file tool already running continues to its walk budget after `cancel()`, holding a file-tool pool thread. Mitigation: FR-45's bounded pool and queue removal bound the cost; stopping work that is already running belongs to Phase 5's sandbox.
- **A tool that ignores cancellation cannot be stopped.** Cancellation is cooperative: a tool that catches `CancelledError` and carries on delays the end of its run for as long as it runs, and the run ends `cancelled` only when that tool returns or raises. Mitigation: the tools the SDK ships all stop when cancelled; no grace period is added, so no call is ever left running behind a run (FR-44), and stopping arbitrary code belongs to Phase 5's sandbox (owner decision, 2026-09-14, at the M12 pre-flight).
- **A model call in flight at cancellation may be billed and uncounted.** Mitigation: P2-D7 reports the run's cost as unknown rather than understate it; exact counting arrives with the `ModelClient` contract change of DECISION-0e3ed41b.
- **Artifacts in Postgres are read whole into memory.** Mitigation: the per-artifact cap (P2-D8); streaming reads wait for a workload that needs them.
- **The first increment's surfaces are specified before their main consumer.** `RunHandle`, `SchedulerLimits` and `ArtifactStore` exist for an orchestrator not yet specified. Mitigation: minimal surfaces with no reserved fields, and NFR-7's rule that the second increment adds fields and implementations rather than replacing contracts.
- **Provider limits are per Runner, not per process.** Two Runners sharing one gateway each enforce their own limit. Mitigation: stated plainly; a process-wide limiter is a hardening item if a workload needs one.
- **Telemetry can carry tenant data out of the database.** Mitigation: M14 exports no content (FR-59), every span carries its tenant and project so a backend can separate them, and AC-46 walks every attribute for content and credentials.
- **The GenAI conventions are in Development status,** so attribute names can change. Mitigation: one pinned version, recorded on every span (P2-D12).
- **The comparison may not run as designed.** The Claude Agent SDK may not accept the gateway, or the gateway's Claude model ids may not map to its model names. Mitigation: FR-63's pre-flight stops M15 for an owner decision instead of letting a substitute stand in.
- **Twelve tasks cannot prove general capability, nor can Phase 5A's larger set.** Mitigation: the report states its task set and makes no general claim; the set grew with Phase 5A (FR-179), and each gap is reported as measured.
- **Name resolution still shares the default pool.** The fetch tool resolves DNS through `loop.getaddrinfo`, which runs on the executor store calls use, and M11 lets fetch calls run in parallel. Mitigation: bounded by `max_concurrent_tools`; resolution moves to an SDK pool if a workload shows contention.
- **A running walk can delay interpreter exit** by up to its 20-second budget, because pool threads are joined at exit. Mitigation: stated; the walk budget bounds it.
- **Artifact reads carry hex.** psycopg reads `BYTEA` as text by default, so a 10 MiB read carries about 20 MiB. Mitigation: bounded by the cap and the pool size; the store reads `content` in binary where it can.
- **The comparison is not like for like.** The arms use different wire formats, only the Claude arm sends cache markers, and the Claude Agent SDK's own cost is an estimate. Mitigation: one `ModelPricing` for both arms, the estimate labelled separately, and each arm's wire format named in the report.
- **Containers share a kernel.** A kernel exploit inside one container reaches the WSL2 VM and every other workspace, though not the Windows host directly. Mitigation: no capability, no new privileges, seccomp's default profile, a non-root user and no network; a microVM provider remains possible behind the same protocol (P5-D2).
- **Docker Desktop is in the trust base.** Its daemon runs every command, and its VM's other contents (another project's images and containers) share that VM. Mitigation: the SDK touches only what carries its labels, and pins its image by digest.
- **The disk bound is measured, not enforced.** A command can fill the VM's disk before the workspace's size is read. Mitigation: the overshoot is bounded by one command's timeout and recorded; a quota needs a provider with one.
- **An image is code the user chose.** Whatever is in it runs with every command. Mitigation: a digest, never a tag, recorded in the manifest; the SDK never pulls one.
- **An MCP server is code the SDK runs.** A stdio server runs with the user's rights, outside any sandbox, until Phase 5. Mitigation: servers come only from code-level configuration, the exact command is in the manifest, and the Job Object ends the process tree with the `Runner` (P4-D25, NFR-39).
- **The MCP library moves fast.** `mcp` 2.0.0 shipped on 2026-07-28 and 2.3.0 by 2026-10-02, and whether it handles `input_required` itself is unverified. Mitigation: one pinned version (P4-D24), with M36's pre-flight settling MRTR before any requirement depends on it.
- **A catalog read can be late.** A server that changes a tool without notifying is caught only at the next read. Mitigation: results stay untrusted whatever the catalog says (NFR-35), and listings are re-read before a turn's first call once they are older than 60 seconds.
- **A server's schema is code-like input.** An MCP tool's input and output schemas are the server's, and a pathological `pattern` can hold the thread that validates against it. Mitigation: MCP validation runs on a worker thread, never the event loop (FR-125); a bounded validator waits for a workload that needs one.
- **Descriptions are prompts.** An accepted description still reaches the model, and a poisoned one can steer it. Mitigation: acceptance is a person's decision on the full text and its hash, every call needs approval by default, and results cannot raise trust; the exit signal exercises a poisoned description.
- **A tracer provider's shutdown can block exit** for up to 30 s behind a blocking exporter. Mitigation: example 13 shuts its provider down with a timeout.

## Open questions

- Draft 2026-11-25, revised after three read-only reviews (round 1, Fable 5.2: 5 blocking, 14 should-fix, 6 nits; round 2, Sonnet 5.5: 1 blocking, 11 should-fix, 3 nits; round 3, Fable 5.2, narrow: 1 blocking, 4 should-fix, 2 nits; round 4, Sonnet 5.5, narrow re-check: approved, 2 should-fix and 3 nits fixed without a further round under DECISION-c697f36c; every one answered in the revision), for the owner: Phase 6's second increment is specified above as FR-202 to FR-207, NFR-60 to NFR-64 and AC-117 to AC-119, from the owner decisions P6-D20 to P6-D24 (DECISION-62c766a6, DECISION-bf585ac4) and the defaults P6-D25 to P6-D29 proposed with it. Choices beyond the decisions, for the owner:
  1. **Every tool turn records itself** in `paused_turns`, which gains a `paused` flag rather than being renamed (P6-D25), at the write count NFR-61 gates.
  2. **The task is written with the run's row,** for every run on Postgres.
  3. **The key's formula is fixed** (FR-203): run id, assistant message number and call position under a fixed namespace, not the model's `tool_call_id`.
  4. **A crash makes the cost unknown** for the rest of the run, and the budget is charged only what the events hold (P6-D26).
  5. **`Runner.recoverable` and `Runner.abandon` are new API.** `abandon` reports every started call `OutcomeUnknown`, since `idempotent` is not stored (P6-D27).
  6. **Reaping keeps a crashed run's volume** until it is recovered or abandoned, and removes its dead containers (P6-D28).
  7. **MCP calls carry the key** as request metadata, and `idempotent` joins the manifest's tool entries, compared on resume.
  8. **A batch awaiting approval is recorded only by the pause write,** so no call that needs approval can run unapproved after a crash.
  9. **A new provider operation, `release(handle)`,** frees a dead owner's containers and network while keeping the volume.
  10. **Declared, not closed:**
     - hooks of a batch being prepared at the crash may run again;
     - a hook-changed stop reason, a counted re-ask and a `control.failure` are lost at a crash;
     - an orphaned compaction artifact;
     - the lease window under suspension;
     - mixed versions (no previous-version `Runner` on a migrated store);
     - a provider without `release`;
     - a run claimed between reaping's query and its `release`.

- Draft 2026-11-12, for the owner: Phase 6's first increment is specified above as FR-191 to FR-201, NFR-55 to NFR-59 and AC-113 to AC-116, from the owner decisions P6-D1 to P6-D12 (DECISION-9b3436d4, DECISION-83b1d80a, DECISION-a52cd804) and the defaults P6-D13 to P6-D19 proposed with it. Choices beyond the decisions, for the owner: the renewer is a daemon thread (P6-D14); a lease-lost run raises `RunLeaseLost` from `result()` and `Runner.run()` rather than gaining a status (amending FR-1 and NFR-17); `Runner.aclose()`, and nothing else, detaches a paused run rather than cancelling it, its handle raising `RunDetached` (owner, after the third review); `decide` and `respond` on an expired interruption now record its `expiry` decision; new API `InterruptionView.owner_live` and the events `RunResumed` and `ToolOutcomeUnknown`; children and orchestrated runs stay process-bound; and the window between a lease check and a call's step 6, and the writes FR-191 leaves unconditioned, are declared, not closed. The first draft's read-only review (9 blocking, 10 should-fix) is answered in DECISION-a52cd804; the second's (4 blocking, 10 should-fix) in DECISION-aad8d41c; the narrow third's (3 blocking, 5 should-fix, all in the detach rule) in the revision recorded after it.

- Second draft 2026-10-18, for the owner: Phase 4's second increment is specified above as FR-122 to FR-135, NFR-34 to NFR-39 and AC-89 to AC-94, from P4-D16 to P4-D27 (DECISION-eb739963, DECISION-23aa8fd0, DECISION-b91d2e0d), the study KNOWLEDGE-07544107, and, after the read-only review of the first draft, P4-D28 to P4-D31 (DECISION-2f4fb823, KNOWLEDGE-9593410e). Choices it makes beyond those decisions:
  1. **Results are untrusted even from a `trusted` server.** `trusted` affects only how annotations are read.
  2. **An untrusted server's tools are declared `DESTRUCTIVE`,** non-idempotent and sequential. A trusted server's annotations map as FR-128 states, and `by_annotations` is a third approval mode, for trusted servers only.
  3. **Qualified names match `[A-Za-z0-9_-]{1,64}`,** narrower than MCP's, because model APIs accept no dots. A tool outside it is skipped, as are a name listed twice and a name equal to a registered tool's.
  4. **MCP tools are never registered;** each turn's tools are rebuilt from the run's view and its tenancy's catalog. `Runner` gains `aclose()` and `async with`.
  5. **The executor sets no deadline on an MCP tool;** the client times each round trip, so a wait for input is bounded by `approval_timeout` alone.
  6. **Resources and prompts are read by the application** through tenancy-scoped `Runner` methods: a read becomes an artifact and a prompt an `McpPrompt`. They are offered to the model only with `resources_as_tool`, and are versioned and accepted like tools.
  7. **Input requests:**
     - the MCP tool waits inside step 6 itself;
     - a new `Runner.respond` and `RunHandle.respond` answer them, with `InterruptionKindMismatch` for wrong-kind calls;
     - sampling and roots are answered as unsupported;
     - a continued call stays under its original approval, with at most three input rounds.
  8. **Migrations follow the milestones:** `0016` at M33, `0017` at M34 and `0018` at M36. `0018` replaces `0014`'s constraints without editing it.
  9. **A url-mode URL is stored whole,** because the person must see it, and the README states that it may carry a token.
  10. **The carried caveats** are settled as FR-122 states, example 23's live checks included.

- First draft 2026-10-18: superseded by the second draft above. Its read-only review found:
  - a single migration spanning three milestones;
  - input requests breaking `0014`'s constraints;
  - MCP descriptions reaching every agent under DECISION-ca1ad3e0;
  - prompts and resources without tenancy;
  - a shared connection with per-run restarts;
  - an executor deadline that would kill a call waiting for input;
  - three wrong requirement references;
  - unlisted test edits.

  KNOWLEDGE-9593410e records its measured facts.

- Second draft 2026-10-13, for the owner: Phase 4's first increment is specified above as FR-111 to FR-121, NFR-30 to NFR-33 and AC-84 to AC-88, from P4-D1 to P4-D12 (DECISION-005d0bfd, DECISION-e03027a0, DECISION-2402caab) and, after the read-only review of the first draft, P4-D13 to P4-D15 (DECISION-af27465a). Choices it makes beyond those decisions: (1) the interruption is created after `before_tool` (step 5), not at step 4 as P4-D9 says, so a hook can require approval and the request shows the call as it will run; `HALT` from `before_tool` stays ignored; (2) a deciding principal must name a user or a service; (3) every call requiring approval gets an interruption row, one decided by a standing decision included; (4) the waiting run acts only on what the store holds, re-reading on each wake and at least every five seconds; (5) a rejection's text is labelled by its decision with the SDK's internal trust, since a principal wrote it; (6) a child waiting for approval keeps its concurrency slot, so waiting children can fill a plan's slots; (7) a run's top-level run is its `ledger_run_id`; (8) the write tools refuse a target changed since its request was described or held open by another handle, refuse a target that is itself a link while allowing in-root links in the path, and use a withheld temporary file; the window between re-hash and replace is declared; (9) M28's two report items are settled by `no_claims_fired` and a critic table joined by node execution. Increment 2 (MCP, the catalog, credentials, skills, and where to scan child output for instruction-shaped text) is specified after increment 1.

- Resolved 2026-10-11: Phase 3's second increment is specified above as FR-99 to FR-108, NFR-27 to NFR-29 and AC-77 to AC-81, with M25a's FR-109 and AC-82 and M26a's FR-110 and AC-83 added after the reviews, from the owner decisions P3-D13 to P3-D22 (DECISION-f9888168, DECISION-581a647b). Every item of the former outline is answered there: the signals and the manual threshold (P3-D18), external outcomes and calibration (P3-D19), the one-pass cap (P3-D13), the criterion's contract and the outcome mapping (P3-D14, P3-D17, P3-D20), trust (P3-D15) and paraphrases (P3-D16).

- Resolved 2026-10-10: Phase 3 is specified in two increments (P3-D1). Increment 1, the evidence substrate, is specified above as FR-87 to FR-96, NFR-24 to NFR-26 and AC-70 to AC-74, from the owner decisions P3-D1 to P3-D12 (DECISION-39f28e48, DECISION-423f3e23). Two contradictions between the design documents are resolved there: ADR-16's global raw-content cache tier keyed by URL is narrowed by ADR-31's scoped keys, with `PROJECT` as the default (P3-D7), and the ledger is per run (P3-D2), not the cross-run memory the local notes describe. Increment 2's open decisions are listed under its outline.

- Resolved 2026-10-07: M18 round 4's caveat C3 -- a briefed input reaching the child's user message with no data-only marker and no provenance-manifest entry -- is answered by both: FR-83 adds the manifest entry, the enforceable half under ADR-26, and FR-84 adds the marker as signalling, with ADR-17's rule that provenance informs policy and never instructs the model left intact. Caveats C1, C2 and C4 are specified as FR-79 to FR-82 in M18a, sequenced before M19 so the loop-thread guard exists before the orchestrator adds store call sites. C5 (the live example leaving rows under `example-tenant`) stays outside NFR-16's scope.

-## Open questions

- Resolved 2026-09-16: Phase 2, increment 2 is specified above, FR-64 to FR-78, NFR-21 to NFR-23 and AC-51 to AC-63, from the owner decisions P2-D15 to P2-D27 (DECISION-8e6927c4, DECISION-4aa01ef9, DECISION-c49af041). Every item of the former outline is answered there, and M15's comparison is an input to it with one limit stated: it measured the gap and not its cause (KNOWLEDGE-eba388f8), so no requirement is argued from it. Recorded rather than dropped: two outline items are deferred by P2-D25 — sibling prompt-cache stagger (I-02) waits for the native Anthropic adapter, which has cache markers to stagger for, and scanning child output for instruction-shaped text (I-03) waits for Phase 4, since taint labels already stop a tainted result from triggering an action. The ADR-06 figures the entry below left open are now FR-67's defaults (P2-D19).

- Resolved 2026-09-12: ADR-06 is Accepted: run ceiling + per-child reservation + reclaim of unused budget, in USD and tokens, enforced softly (see `agent_sdk/agent-sdk-master-design-v0.3.md` §4.7 and DECISION-e1bf0327). Left open for the Phase 2 specification: the reservation cap rule, the fallback when the planner proposes no budget, and the sizes of the orchestrator reserve and the unallocated reserve.
- ADR-18 (relationship to the existing production RAG design) remains open. Not blocking — Track B only.
- Resolved: the Postgres connection string and credentials for the local PostgreSQL 16 service (ASSUMPTION-6c8f0f59; see Risks).
- Which model id becomes the Phase 0 default, given the gateway exposes 308.
- Whether the second wire format (Phase 0/1) should be Anthropic-native Bedrock or something else, now that the gateway already reaches Bedrock models over the OpenAI shape.
- Resolved 2026-09-09, recorded rather than dropped: Phase 0/1's second wire format is DEFERRED past this hardening milestone. The gateway was found to serve the Anthropic Messages format at `/v1/messages` with the existing credential, tool round trip included, so the work is cheap whenever it is picked up; and the canonical contract was audited field by field and absorbs that shape, with two additive gaps (`Usage` cannot represent cached tokens, `Message.content` is a single string against Anthropic's content blocks). Provider neutrality therefore stays half-proven by choice, not by oversight.
