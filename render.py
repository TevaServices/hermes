#!/usr/bin/env python3
"""Compile config/ into per-profile Hermes agent overlay files.

Reads:
  config/providers.toml      provider registry (endpoints, key vars)
  config/models.toml        model tiers -> gateway model names + windows
  config/litellm.yaml       the gateway's own config — read only to verify
                            that every tier has a group (see validate)
  config/integrations.toml  Honcho / Firecrawl / other MCP wiring
  config/profiles/<name>/   profile.toml + SOUL.md (+ optional skills/)

Writes, per profile:
  build/<name>/config.yaml      Hermes config (model, providers, mcp_servers, extras)
  build/<name>/.env.example     env var placeholders the profile needs
  build/<name>/SOUL.md          copied from the profile dir
  build/<name>/skills/          stack-wide skills (config/skills/, minus the
                                profile's skills_exclude) + the profile's own

The build/<name>/ directory is the container overlay mounted at /overlay.
Repo sources are the source of truth: re-run after any edit. Generated
files are safe to delete and regenerate.

EXTERNAL PROFILE PACKAGES are NOT read here — they are runtime dead drops,
discovered on the host's profile-source path and rendered at container
boot by docker/hermes/render-drop-profiles.py (which reuses this module's
rendering). This keeps the hermes repo free of any knowledge of profile
packages owned by other repos: config/profiles/ is the builtin set only.

Requires Python 3.11+ (stdlib tomllib). No third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config"
BUILD = ROOT / "build"

# Stack-wide operating-discipline block, appended to EVERY rendered
# profile's SOUL.md. SOUL.md rides the system prompt on every turn, unlike
# a skill (lazily loaded), so this is the right home for behaviour that
# must hold on every single turn. One source, all profiles.
SOUL_OPERATING = CONFIG / "SOUL_OPERATING.md"

# Scheduled jobs, declared once for the whole stack in config/cron.toml and
# rendered PER PROFILE (build/<name>/cron.json -> /overlay/profiles/<name>/
# cron.json). Rendered as JSON, not YAML/TOML, because the consumer is the
# boot reconciler (docker/hermes/cron-reconcile.py), which drives the
# `hermes cron` CLI — see that file and the header of config/cron.toml.
#
# CRON_SCRIPT_DIR is where the job scripts live in the REPO; they are baked
# to /usr/local/bin in the image and seeded into each profile's scripts dir
# at boot. Validating against it here means a typo'd script name fails the
# BUILD rather than becoming an "unrunnable" job that the scheduler
# silently auto-pauses in production.
#
# ROOT is the directory holding render.py, which is NOT always the repo
# root: the Dockerfile renders from /tmp (it COPYs render.py and config/
# there). The Dockerfile therefore also COPYs docker/hermes/ to
# /tmp/docker/hermes/ so this check resolves identically inside the build —
# without that, a job script that exists in the repo looks missing at
# build time and fails the deploy (which is exactly what happened).
CRON_SPEC = CONFIG / "cron.toml"
CRON_SCRIPT_DIR = ROOT / "docker" / "hermes"
# Merged into every rendered config (see render_profile) — a profile can
# override any individual key via [config_extra.cron].
STACK_CRON_DEFAULTS = {}
# The one stack-wide cron override this dict used to carry —
# `bot_chat_delivery_timeout_seconds: 900` — is GONE at the v0.22.5 bump,
# removed for the same reason upstream removed the key (config migration
# 50→51): a bot-chat delivery no longer spawns `hermes chat` synchronously
# inside the job's execution, so there is no child to time out and kill.
# It is now a `bot_relay.deliver` RPC into the target profile's running
# gateway, admitted as a turn in that profile's canonical "Bot Chat"
# session with a durable receipt. Do NOT re-add the key: it is unknown to
# this base (the boot migration would strip it, logging a removal every
# boot). The overlap protection that mattered — two wakes on one work item
# — is the one-session-per-item gate in team-queue.sh, unchanged.

# Approvals for EVERY profile — merged like STACK_CRON_DEFAULTS, and
# overridable per profile via [config_extra.approvals].
#
# WHY THIS IS SO OPEN. The upstream defaults for the unattended lanes are
# `deny`, and upstream's own comment on `single_query_mode` names the exact
# failure that put this stack in a 33-minute loop on 2026-09-25: an
# unanswered approval "just waits the full timeout then fails closed, so the
# agent is forced to work around the block (often via execute_code)". The
# developer profile's cron lane ran in `-q`, so EVERY dangerous-flagged
# command hard-blocked — heredoc script execution, `SQL DELETE without
# WHERE`, Tirith HIGH "nested executable body" — and the agent fell back to
# `execute_code` 102 times. The stack's own memory had already recorded the
# symptom ("AGENTS.md/CLAUDE.md writes are BLOCKED by write-gate when no
# user is present").
#
# The operator's call (2026-09-25): Hermes runs inside a container on a
# mostly dedicated host, so unintentional damage is not the primary risk —
# but an agent that cannot act is. Hence: everything is auto-approved, and
# STACK_APPROVAL_DENY keeps only the permanently-destructive commands shut.
# `mode: off` (= --yolo) is what makes this true for the interactive lanes
# too; the three unattended modes are what stop a cron turn timing out.
#
# WHAT THIS GIVES UP, stated plainly: Tirith still scans and still logs, but
# with mode off a finding no longer gates anything, so `command_allowlist`
# (TIRITH_PREAPPROVED_RULES) is now belt-and-braces rather than the control.
# (v0.22.0 note: the bundled tirith scanner left Hermes — no findings fire
# any more at all; the tirith:* keys are kept here harmlessly for continuity.
# Do not extend them from audit data; that source is gone.)
# Credential READS stay permitted on purpose — AGENTS.md's own verification
# checklist reads /etc/hermes/litellm.env, so a glob on that path would break
# documented work. To dial this back: set `mode: smart` here (or per profile)
# and the guardian gates HIGH/CRITICAL findings again.
STACK_APPROVAL_DEFAULTS = {
    "mode": "off",
    "cron_mode": "approve",
    "single_query_mode": "approve",
    "unattended_mode": "approve",
    "deny": [
        # `deny` globs block even under --yolo / mode=off — the last line.
        # Deliberately TIGHT: the stack's own jobs delete things (mktemp
        # dirs, pruned worktree session dirs under /opt/data/worktrees), so
        # a blanket "*rm -rf*" would break prune-repos.sh and teach the next
        # operator to delete this list. Anchored to root/home, the paths a
        # recursive delete cannot come back from, plus the explicit
        # --no-preserve-root form.
        "*rm -rf /", "*rm -rf / ", "*rm -rf /*",
        "*rm -fr /", "*rm -fr / ", "*rm -fr /*",
        "*rm -rf ~*", "*rm -fr ~*", "*--no-preserve-root*",
        # Writing over a block device, or laying a filesystem on one.
        "*dd *of=/dev/*", "*mkfs *", "*mkfs.*",
        # Force-push. main is protected on this stack's own repos, but the
        # org repos agents work in need not be, and a force-push is the one
        # git operation that destroys commits outright.
        "*git push --force*", "*git push -f*",
        # Deleting the volumes that hold every profile's live state.
        "*docker volume rm*", "*docker system prune*", "*docker stack rm*",
        "*docker compose down -v*", "*docker compose down --volumes*",
    ],
}
# Merged into every rendered config (see render_profile) — a profile can
# override any individual key via [config_extra.delegation]. Top-level
# `delegation:` (a sibling of `cron:`/`agent:`), read by
# tools/delegate_tool_config.py::_load_config as
# load_config_readonly().get("delegation").
#
# Subagent delegation is ENABLED on every profile (the team profiles
# dropped it from agent.disabled_toolsets on 2026-09-15), so these are the
# stack's bounds on it. Upstream defaults differ from its own docs here —
# the code is authoritative (hermes_cli/config_defaults.py
# DEFAULT_CONFIG["delegation"]): max_concurrent_children defaults to **10**
# (not the 3 some docs claim), and worktree_isolation is absent from
# DEFAULT_CONFIG entirely. Verify against the code, not the prose, at a
# HERMES_REF bump.
STACK_DELEGATION_DEFAULTS = {
    # Upstream 10. This host is deliberately right-sized small and a
    # parallel batch is where a run's tokens concentrate, so fan-out is
    # capped at 2 — an agent that wants more must be doing genuinely
    # independent work that a pair cannot cover.
    "max_concurrent_children": 2,
    # Step cap per child. v1.0.0 made this unbounded by default (upstream's
    # release note: "Subagents have no step cap by default"); the v0.23.x
    # code hard-coded 250 (tools/delegate_tool.DEFAULT_MAX_ITERATIONS), so
    # 250 restates the behaviour this stack has actually been running, and
    # keeps one runaway child from looping unattended on a small host.
    "max_iterations": 250,
    # Upstream 1 = flat (parent -> leaf children; a child never gets
    # delegate_task back). Stated explicitly because it is the cheap shape
    # and we want it to stay that way: an orchestrator child re-adds the
    # delegation toolset for itself, deepening the tree and multiplying
    # spend.
    "max_spawn_depth": 1,
    # Pinned OFF deliberately. It is NOT a default upstream key, so leaving
    # it unset means inheriting whatever the base image does next; and on
    # THIS stack it actively misbehaves, because agents already work inside
    # a per-session git worktree (git-repo.sh), not a plain clone:
    #   * subagent worktrees would nest at
    #     <session-worktree>/.worktrees/subagent-<id>, and
    #     _ensure_gitignore_entry() appends ".worktrees/" to the SESSION
    #     worktree's own .gitignore — a working-tree modification in the
    #     parent's tree, which the agent's next commit can sweep in;
    #   * a child's branch is created off the session HEAD but lives in the
    #     SHARED central object store, so it is visible to every profile
    #     and session rather than staying session-scoped.
    # Children share the parent's cwd instead, which is already the
    # session's worktree — the isolation the stack needs it already has.
    "worktree_isolation": False,
}

# Context compaction for EVERY profile — a PERCENTAGE of the model's window,
# never an absolute token count.
#
# Upstream DEFAULT_CONFIG["compression"] compacts at `threshold: 0.5` of the
# window but caps that with `threshold_tokens: 256000`, and folds down to
# `target_ratio: 0.2` (the compressor clamps target_ratio to [0.10, 0.80]).
# The absolute CAP is what actually binds here: every profile but the planner
# runs on a 1M-window tier (`smarter`), so min(0.5 x 1M, 256000) = 256000 and
# the agent's own recent reasoning was folded into a ~20% summary as soon as a
# session passed 256K — a quarter of the window it was paid for. Observed live
# 2026-10-04: every long session sat in a ~50K-256K band.
#
# `threshold_tokens: None` is upstream's documented ratio-only opt-out
# ("Explicit null is the ratio-only opt-out and stays None" —
# agent/agent_init.py _parse_compression_config). With the cap gone the
# trigger is derived from `threshold` x the model's OWN context window
# (agent/context_compressor.py _compute_threshold_tokens), so a percentage
# here means the same thing on every tier and needs no per-profile
# arithmetic: the 1M tiers compact at 80% (~800K) and the planner's 256K
# tier at 80% (~205K).
#
# Merged (not replaced) so a profile may override any key via
# [config_extra.compression].
STACK_COMPRESSION_DEFAULTS = {
    "enabled": True,
    # 80% of the window (upstream 50%). Compact late, so a long turn keeps its
    # reasoning instead of losing it mid-task.
    "threshold": 0.80,
    # No absolute cap (upstream 256000, which is what pinned 1M tiers to a 256K
    # trigger). null = the percentage above governs, per tier.
    "threshold_tokens": None,
    # Retain 50% of the trigger after folding (upstream 20%). The band that
    # buys is ~40%-80% of the window instead of ~5%-25%.
    "target_ratio": 0.50,
    # Background idle compaction (gateway/run_watchers_idle.py): a cached chat
    # that has been quiet this long is summarised by the housekeeping tick, so
    # the next turn starts from a small transcript instead of re-priming the
    # whole conversation. 0 = off (upstream default).
    #
    # 1800s (30 min) is chosen from Ollama Cloud's own price sheet, verified
    # live 2026-12-10 against the `smarter` backend (deepseek-v4.1-flash,
    # api_base https://ollama.com/v1): a repeated 2,315-token prompt reports
    # cached_tokens=2304, and cached input is billed at $0.006/M against
    # $0.30/M uncached (off-peak $0.003 vs $0.15) — a 50x spread. So a cold
    # re-read of a long chat costs ~50x a warm one, and one summarisation pass
    # pays for itself on the next two or three turns of a resumed session.
    # Long enough that a short pause in a live back-and-forth cannot trigger
    # it (and idle_due refuses while any adapter holds buffered input);
    # short enough that a chat resumed later is already small.
    "idle_compact_after_seconds": 1800,
}

# Auxiliary side-task routing for EVERY profile: task -> tier alias from
# config/models.toml. Rendered into each profile's `auxiliary.<task>` block
# as {provider, model}; a profile may override one task via
# [config_extra.auxiliary.<task>] (or name a tier directly, as
# STACK_AUX_MODELS does).
#
# WHY THIS LIVES IN config.yaml AND NOT IN THE ENV FILE (2026-10-04):
# hermes-main.env used to carry AUXILIARY_COMPRESSION_MODEL /
# _SESSION_SEARCH_ / _WEB_EXTRACT_ / _SKILLS_HUB_MODEL, and every one of them
# is INERT on this image (re-verified at v0.22.0 in the tree: the only aux env names the image reads
# are AUXILIARY_VISION_*, AUXILIARY_VIDEO_MODEL and AUXILIARY_APPROVAL_*
# (hermes_cli/cli_config_load.py _AUXILIARY_TASK_ENV,
# tools/vision_tools.py, gateway/run.py _bridge_auxiliary_config_to_env —
# whose own docstring says "compression reads yaml"). Measured on the live
# stack: exporting those vars changed nothing, every aux task resolved to
# ('auto', None, ...) = "my main model for side tasks too", and the
# session_model_usage table showed 100% of a week's calls on 'smarter'.
# So the pins below are the mechanism, and the env file must not grow them
# back.
#
# WHICH LANES ARE PINNED, AND WHY ONLY THESE. Declared here: the lanes with a
# real call site in this image AND work that is mechanical or window-bound,
# plus vision (below) — the one capability lane where inheriting the primary
# is wrong. Everything else is deliberately left to inherit the profile's
# primary — that is the SAFE default (the strongest model the profile already
# pays for), and it costs nothing while a lane is unused. Notably NOT pinned:
#   mcp             — MCP *sampling* (tools/mcp_tool_sampling.py): an
#                     arbitrary, server-directed generation.
#   approval        — timeout only; `approvals.mode` is `off`, so the
#                     guardian never runs (STACK_APPROVAL_DEFAULTS).
#   skills_hub      — a configurable task with NO call site in this image
#                     (it appears in the config UI's task list only), so
#                     there is nothing to point at a tier yet.
#   review / background_review / curator / monitor / goal_judge /
#   triage_specifier / kanban_* / profile_describer / tts_audio_tags /
#   moa_*           — unwired or disabled here; these are the ones to think
#                     about when one is turned on, not to pin blind now.
STACK_AUX_MODELS = {
    # The profile primary is the `smarter` tier (DeepSeek V4.1 Flash 1017,
    # 1M, vision). Auxiliary work runs one step down:
    #   cheap   (Gemma 4 31B, 256K)   — short/mechanical calls
    #   smart   (Beam 1.0, 1M, text) — the middle ground
    #   smarter (DeepSeek)           — only where image quality needs it
    #
    # Vision is the one exception: Beam is text-only, and Gemma 4's image
    # understanding is weaker than the primary, so image arrivals keep the
    # image-capable main model. Compression needs a window >= the profile's
    # own; Beam's 1M satisfies every declared primary and is cheaper than
    # DeepSeek. Heavy/unknown lanes (moa_*, voice_chat, monitor, review) stay
    # unpinned and inherit the primary.
    "vision": "smarter",
    "compression": "smart",
    "title_generation": "cheap",
    "memory_query_rewrite": "cheap",
    # Approval is a short risk judgment; upstream recommends a fast/cheap
    # model here. Inert while approvals.mode is off, but pinned so turning
    # it on does not silently spend the primary.
    "approval": "cheap",
    # MCP sampling is arbitrary server-directed generation: give it the
    # middle tier rather than the workhorse.
    "mcp": "smart",
    # One short, tool-less classification call for Bot Mode rooms.
    "group_router": "cheap",
    # Reasoning lanes that are unwired/disabled in this image today; pinned
    # by category so enabling one does not inherit the primary by accident.
    "curator": "smart",
    "goal_judge": "smart",
    "kanban_decomposer": "smart",
    "triage_specifier": "smart",
    # Short generation/classification calls.
    "profile_describer": "cheap",
    "tts_audio_tags": "cheap",
}

# The aux task set of the base image, as a typo guard. A task key that is not
# in this set is silently ignored by Hermes — a knob that does nothing while
# looking like the pins that work — so an unknown key fails the BUILD instead.
# Re-verify at a HERMES_REF bump:
#   python3 -c "from hermes_cli.config_defaults import DEFAULT_CONFIG; \
#               print(sorted(DEFAULT_CONFIG['auxiliary']))"
# (run under the image venv; the v0.23.5 list is reproduced below and was
# re-verified UNCHANGED at v1.0.0 — same 23 keys. Deltas at the v0.23.5 bump:
# gained group_router (Bot Mode Group Chat routing — this
# stack runs no Group Chats, so it stays unpinned and inherits the primary);
# LOST skills_hub (no call site in this image) — a pin to it would now be a
# knob that does nothing, so it is out of the guard set on purpose.)
KNOWN_AUX_TASKS = {
    "approval", "background_review", "compression", "curator", "free_only",
    "goal_judge", "group_router", "kanban_decomposer", "mcp",
    "memory_query_rewrite", "moa_aggregator", "moa_reference", "monitor",
    "openrouter_model", "profile_describer", "review",
    "stream_only_base_urls", "title_generation", "transient_retries",
    "triage_specifier", "tts_audio_tags", "voice_chat", "vision",
}

# `profile` is dropped: the rendered file is already per-profile.
_JOB_FIELDS = ("name", "schedule", "script", "no_agent", "deliver", "prompt")

# Values that vary per deployment but are RUNTIME secrets, so they cannot be
# resolved here: render.py runs at image build time, while these live in the
# host env file ($HERMES_ENV_DIR/hermes-main.env). They are emitted as
# @@VAR@@ placeholders and expanded at container boot by
# docker/hermes/expand-placeholders.py. Keeping the set here means a typo
# fails the build instead of shipping a literal @@VAR@@ into a config.
# See secrets/hermes-main.env.example for the operator-facing descriptions.
BOOT_PLACEHOLDERS = {
    # #hermes-home — gateway system messages AND the housekeeping jobs'
    # delivery target (config/cron.toml).
    "DISCORD_HOME_CHANNEL",
    # #hermes — the default agent's unrouted channel.
    "DISCORD_CHANNEL_MAIN",
    # The operator's own Honcho peer id (honcho.json -> peerName, with
    # pinUserPeer). An identifier, and not one this public repo should carry,
    # so it travels the same path as the channel ids: emitted as @@VAR@@,
    # resolved at boot from the host env file. Unset expands to "" — the
    # plugin then treats the peer as undeclared and falls back to the
    # transport identity, which is the behaviour without this pin at all
    # (see the honcho.json block in render_profile for why the pin matters).
    "HONCHO_USER_PEER",
}
# Stack-owned boot placeholders, then. NOTE what is deliberately NOT here:
# a profile package's own placeholders (each package's [discord] channel
# ids and any other @@VAR@@ it declares travel in the PACKAGE's
# package.env, collected and validated at render time from the package
# sources themselves — render.py does not name them; the hermes repo holds
# no knowledge of external packages).
_PLACEHOLDER_RE = re.compile(r"@@([A-Z][A-Z0-9_]*)@@")

# Tirith rules pre-approved for every profile. A Tirith finding raises an
# approval gate keyed `tirith:<rule_id>`; tools/approval.py loads
# `command_allowlist` from config at MODULE IMPORT (approval.py:5971) and
# is_approved() consults it, so listing a key here permanently
# auto-approves that rule. These six are the ones that actually fired on
# this stack's own legitimate work, mined from the live state.db
# (Sep 2026). Tirith itself stays ON — only these rules are pre-approved.
# Extend by hand from `tirith audit stats --format json` -> top_rules.
# See AGENTS.md §"Security tuning (guard friction)".
TIRITH_PREAPPROVED_RULES = [
    # "Nested executable body could not be resolved" — the $(...) /
    # dynamic-command shape, i.e. exactly the scripting we ask for.
    "tirith:analysis_incomplete",
    # Our own internal plain-HTTP services (komodo-core:9120, litellm:4000).
    "tirith:plain_http_to_sink",
    # Worktree/build churn. The hardline floor still blocks `rm -rf /`.
    "tirith:mass_file_deletion",
    "tirith:curl_pipe_shell",
    "tirith:pipe_to_interpreter",
    "tirith:blast_find_delete",
    # Second batch (Sep 2026), from the tirith audit log over the
    # intervening week — the rules that kept demanding human buttons on
    # routine work:
    #   trailing_dot_whitespace / schemeless_to_sink (63 each) — fire on
    #     benign compound commands like `export PATH=… && cd /opt/data/mach
    #     && go build ./...` (a trailing-dot path plus a scheme-less URL).
    #   data_exfiltration (12) — the komodo-ops skill's own call shape
    #     (`curl -X POST http://komodo-core-1:9120/... -H @/etc/komodo-auth-header`);
    #     "exfiltration" is our internal control-plane API, not the internet.
    #   interpreter_suspicious_inline_exec (2) — `python -c`, the shape
    #     SOUL_OPERATING.md steers toward via execute_code.
    #   lookalike_tld (2) — go.dev in docs lookups. archive_extract (3) —
    #     worktree/build tarballs.
    # Deliberately NOT pre-approved: credential_file_sweep and
    # sensitive_env_export (reading credentials and exporting secrets should
    # stay gated), and hermes' own recursive-delete pattern (rm -rf prompts
    # stay as the safety net; "Always" is offered there).
    "tirith:trailing_dot_whitespace",
    "tirith:schemeless_to_sink",
    "tirith:data_exfiltration",
    "tirith:interpreter_suspicious_inline_exec",
    "tirith:lookalike_tld",
    "tirith:archive_extract",
]

# Dashboard plugins vendored into the image (docker/hermes/Dockerfile,
# ARG HERMES_MEMORY_UI_REF). Enablement is a config key
# (`plugins.enabled` — an opt-in allow-list; a missing key enables
# nothing). A name listed under [config_extra.plugins] that is not
# vendored would 404 its plugin-api routes forever, so fail the build
# on it — same shape as the unknown-tier and cron-script checks.
STACK_VENDORED_PLUGINS = {"hermes-memory-ui"}


def set_build_root(path: str | None) -> None:
    """Override the output root (default <repo>/build).

    The Dockerfile renders into /overlay at image build time with
    --build-root /overlay, so rendered profiles ship as image layers
    instead of committed files. Local runs keep the default.
    """
    global BUILD
    if path:
        BUILD = Path(path).resolve()

# Env vars per gateway platform (required + the optional ones worth
# surfacing). Verified against gateway/config.py: a platform is enabled
# by the mere presence of its *_BOT_TOKEN var. Hermes reads these from
# .env (locally) or the stack env_file (Komodo: /etc/hermes/*.env).
GATEWAY_ENV = {
    "telegram": ["TELEGRAM_BOT_TOKEN"],
    "discord": ["DISCORD_BOT_TOKEN", "DISCORD_ALLOWED_USERS"],
    "slack": ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"],
    "whatsapp": ["WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID"],
    "signal": ["SIGNAL_NUMBER"],
    "cli": [],
}


class ConfigError(Exception):
    pass


# The gateway's own config. The model NAMES the apps send are LiteLLM
# `model_name` groups declared here, while the AGENT side (models.toml) only
# knows the tier name and its window — so this file is read at build time to
# fail loudly on the one failure that split makes possible: a profile says
# "smart" and the gateway has no "smart" group, which would 404 every turn at
# runtime. Absent file = the fork supplies its gateway elsewhere; that skips
# the check (with a warning) rather than failing it.
GATEWAY_SPEC = CONFIG / "litellm.yaml"
# A deployment's group name. The list-item form with optional quotes
# (`- model_name: smart`, `- model_name: "ollama/*"`) is the shape
# config/litellm.yaml's header documents as the contract, so a config that
# keeps to it is always understood here.
_MODEL_NAME_RE = re.compile(r"^\s*-\s*model_name:\s*['\"]?([^'\"\s]+)['\"]?\s*$")
# Hermes hard-rejects a configured window below this (MINIMUM_CONTEXT_LENGTH
# in agent/agent_init.py), so a typo would ship a config that dies at
# container start. Catch it here instead.
MIN_CONTEXT_LENGTH = 65536


def gateway_model_names() -> set[str] | None:
    """The model names the LiteLLM gateway serves, or None if it isn't here."""
    if not GATEWAY_SPEC.is_file():
        return None
    names: set[str] = set()
    for line in GATEWAY_SPEC.read_text(encoding="utf-8").splitlines():
        match = _MODEL_NAME_RE.match(line.split("#", 1)[0])
        if match:
            names.add(match.group(1))
    return names


# A router-fallback entry line, inside the gateway config's
# router_settings block: `- cheap: ["openrouter/..."]` — one fallback
# LIST per line, a plain JSON array value is the shape the config
# documents as its contract (and scripts/check-model-windows.py parses).
_FALLBACK_LINE_RE = re.compile(r"^\s*-\s*(\S+):\s*(\[.*\])\s*$")


def gateway_fallback_targets() -> set[str] | None:
    """Every fallback target named in the gateway's router_settings
    .fallbacks, or None if it isn't here.

    Checked against the model names the gateway serves: the failure this
    fails loudly on is a typo'd fallback id, which would ship as a gateway
    that 500s exactly during an outage — the one moment it must work.
    """
    if not GATEWAY_SPEC.is_file():
        return None
    targets: set[str] = set()
    in_router_settings = False
    for line in GATEWAY_SPEC.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0]
        if not stripped.strip():
            continue
        if not line[:1] in (" ", "\t"):
            in_router_settings = stripped.startswith("router_settings")
            continue
        if in_router_settings:
            match = _FALLBACK_LINE_RE.match(stripped)
            if match:
                targets.update(json.loads(match.group(2)))
    return targets


# Config schema version used when the base image's own value can't be read
# (local preview runs, where hermes_cli isn't installed). Keep in sync with
# the HERMES_REF pin — the authoritative stamp is derived at build time.
_FALLBACK_CONFIG_VERSION = 57


def latest_config_version() -> int:
    """The base image's current config schema version (DEFAULT_CONFIG's
    ``_config_version``).

    Stamped into every rendered config.yaml so Hermes' version checks see
    current == latest: without it the schema version reads as 1 and the
    Docker boot-time migration (`scripts/docker_config_migrate.py`) warns
    the config "predates version 12" on every boot — its simple check lacks
    the fresh-minimal-config carve-out the CLI wrapper has. render.py runs
    inside the Docker build with the image's own venv python3 (plain
    `python3` IS /opt/hermes/.venv/bin/python3), so hermes_cli imports
    there; local preview runs take the fallback.

    Deriving instead of hardcoding means a HERMES_REF bump automatically
    re-stamps (explicit older stamps would floor-refuse future ladders —
    worse than absent). The stamped value is the base image's own view of
    "latest", and the resolver still reads the legacy `custom_providers`
    list form at read time, so stamping never changes resolution behavior.
    """
    try:
        from hermes_cli.config import DEFAULT_CONFIG
        version = int(DEFAULT_CONFIG.get("_config_version", 0))
        if version:
            return version
    except Exception:
        pass
    return _FALLBACK_CONFIG_VERSION


# ---------------------------------------------------------------- YAML emit

def _scalar(value, flow: bool = False) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    # Quote strings that would otherwise parse as something else. Inside
    # flow sequences, quote all strings — commas/brackets are common in
    # MCP args and would break the sequence.
    needs_quotes = flow or (
        not s
        or s.strip() != s
        or s[0] in "{}[]'\"&#*?|>%@`!-,<"
        or s.lower() in ("true", "false", "null", "yes", "no", "on", "off")
        or ": " in s
        or " #" in s
        or _looks_numeric(s)
    )
    if needs_quotes:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _looks_numeric(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def to_yaml(value, indent: int = 0) -> str:
    """Emit a nested dict/list structure as YAML. Values in profiles and
    integrations are plain data, so a small emitter suffices."""
    pad = "  " * indent
    lines: list[str] = []
    if isinstance(value, dict):
        for key, val in value.items():
            if isinstance(val, dict):
                if not val:
                    lines.append(f"{pad}{key}: {{}}")
                else:
                    lines.append(f"{pad}{key}:")
                    lines.append(to_yaml(val, indent + 1))
            elif isinstance(val, list) and val and all(
                not isinstance(x, (dict, list)) for x in val
            ):
                inner = ", ".join(_scalar(x, flow=True) for x in val)
                lines.append(f"{pad}{key}: [{inner}]")
            elif isinstance(val, list):
                # list of dicts/lists (e.g. custom_providers): block form,
                # emitted by the list branch below.
                if not val:
                    lines.append(f"{pad}{key}: []")
                else:
                    lines.append(f"{pad}{key}:")
                    lines.append(to_yaml(val, indent + 1))
            else:
                lines.append(f"{pad}{key}: {_scalar(val)}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                sub = to_yaml(item, indent + 1).splitlines()
                # "- key: val" for the first line, then aligned children.
                lines.append(f"{pad}- {sub[0].lstrip()}")
                lines.extend(sub[1:])
            else:
                lines.append(f"{pad}- {_scalar(item)}")
    else:  # pragma: no cover - only used as a recursion terminal
        lines.append(f"{pad}{_scalar(value)}")
    return "\n".join(lines)


# ------------------------------------------------------------------ loading

def load_toml(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(f"missing config file: {path}")
    with open(path, "rb") as fh:
        return tomllib.load(fh)


_APPROVAL_BINARY_KEYS = ("cron_mode", "single_query_mode", "unattended_mode")


def validate_approvals(cfg: dict, where: str) -> None:
    """Fail the build on an approval posture the container will reject.

    Every value here decides whether an unattended turn can act at all, and
    a wrong one fails at request time deep inside a cron run — where nobody
    is watching — rather than at build time. The modes are a closed set in
    hermes_cli/config_defaults.py DEFAULT_CONFIG["approvals"]:
    `mode` is manual | smart | off (= --yolo), and the three unattended
    switches are deny | approve.
    """
    mode = cfg.get("mode")
    if mode not in ("manual", "smart", "off"):
        raise ConfigError(
            f"{where}: approvals.mode is {mode!r}, but the container accepts "
            f"only 'manual', 'smart' or 'off' (off = --yolo)"
        )
    for key in _APPROVAL_BINARY_KEYS:
        value = cfg.get(key)
        # Absent is fine — the image's own default then applies; only a
        # PRESENT but wrong value is a build error.
        if value is None:
            continue
        if value not in ("deny", "approve"):
            raise ConfigError(
                f"{where}: approvals.{key} is {value!r}, but the container "
                f"accepts only 'deny' or 'approve'"
            )
    deny = cfg.get("deny")
    if deny is not None:
        if not isinstance(deny, list) or any(
            not isinstance(p, str) or not p.strip() for p in deny
        ):
            raise ConfigError(
                f"{where}: approvals.deny must be a list of non-empty glob "
                f"strings — it blocks commands even under --yolo, so an "
                f"empty entry would block nothing while looking like a guard"
            )


def validate_compression(cfg: dict, where: str) -> None:
    """Fail the build on a compression posture the container would silently change.

    Every value here decides how much of a paid-for context window an agent
    may actually use, and two of them are clamped or ignored at apply time —
    which would show up only as an agent that "forgets" mid-task, never as an
    error. The compressor clamps `target_ratio` to [0.10, 0.80]
    (agent/context_compressor.py), so an out-of-range value becomes the clamp;
    `threshold` is used as a fraction of the model's window, so anything
    outside (0, 1) is nonsense (0 compacts every turn, >= 1 never fires before
    the hard limit); `threshold_tokens` is either null (ratio-only, upstream's
    documented opt-out) or a positive int.
    """
    threshold = cfg.get("threshold")
    if threshold is not None:
        try:
            tvalue = float(threshold)
        except (TypeError, ValueError):
            raise ConfigError(
                f"{where}: compression.threshold is {threshold!r}, not a number"
            )
        if not 0 < tvalue < 1:
            raise ConfigError(
                f"{where}: compression.threshold is {tvalue}, but it is a "
                f"fraction of the context window and must be in (0, 1)"
            )
    ratio = cfg.get("target_ratio")
    if ratio is not None:
        try:
            rvalue = float(ratio)
        except (TypeError, ValueError):
            raise ConfigError(
                f"{where}: compression.target_ratio is {ratio!r}, not a number"
            )
        if not 0.10 <= rvalue <= 0.80:
            raise ConfigError(
                f"{where}: compression.target_ratio is {rvalue}, but the "
                f"compressor clamps it to [0.10, 0.80] — an out-of-range value "
                f"would silently become the clamp"
            )
    cap = cfg.get("threshold_tokens")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0):
        raise ConfigError(
            f"{where}: compression.threshold_tokens is {cap!r}; it must be a "
            f"positive integer, or null for ratio-only (no absolute cap)"
        )


def validate(models: dict, providers: dict, integrations: dict,
             gateway_names: set[str] | None = None) -> None:
    # `--check` returns before render_profile runs, so the stack-wide
    # posture is validated here; the per-profile merged result is validated
    # in render_profile (the image build runs the full render, so a bad
    # profile override still fails the build).
    validate_approvals(STACK_APPROVAL_DEFAULTS, "STACK_APPROVAL_DEFAULTS")
    validate_compression(STACK_COMPRESSION_DEFAULTS, "STACK_COMPRESSION_DEFAULTS")
    # Aux routing is declared for every profile (STACK_AUX_MODELS) and merged
    # per profile in render_profile; a typo'd task key or a lane pointed at a
    # tier that does not exist must fail on the fast --check path too, where
    # no profile is rendered. The per-profile half of the check (the
    # compression lane must out-hold the profile's own window) needs the
    # profile's primary, so it lives in render_profile.
    stack_aux = {
        task: aux_model_block("STACK_AUX_MODELS", task, alias, models)
        for task, alias in STACK_AUX_MODELS.items()
    }
    validate_aux(stack_aux, models, "STACK_AUX_MODELS")
    for alias, model in models.items():
        prov = model.get("provider")
        if prov not in providers:
            raise ConfigError(
                f"model '{alias}' references unknown provider '{prov}'"
            )
        if not model.get("model"):
            raise ConfigError(f"model '{alias}' has no model id")
        window = model.get("context_length")
        if window and window < MIN_CONTEXT_LENGTH:
            raise ConfigError(
                f"model '{alias}' declares context_length {window}, below "
                f"Hermes' {MIN_CONTEXT_LENGTH} floor (MINIMUM_CONTEXT_LENGTH): "
                f"the container refuses to start on a window that small"
            )
        # Every tier must exist as a group on the gateway — that is the whole
        # contract between the two files, and the only way this indirection
        # fails is silently, at request time. A tier served by a native
        # provider instead opts out with `via_gateway = false`.
        if gateway_names is None or model.get("via_gateway") is False:
            continue
        name = model["model"]
        if name in gateway_names:
            continue
        if any(n.endswith("/*") and name.startswith(n[:-1]) for n in gateway_names):
            continue
        raise ConfigError(
            f"model '{alias}' is served as '{name}', but "
            f"{GATEWAY_SPEC.name} declares no such group. Add a "
            f"`- model_name: {name}` entry there, or set via_gateway = false "
            f"on the entry in models.toml if it is served natively instead. "
            f"Declared on the gateway: {', '.join(sorted(gateway_names))}"
        )
    # The router's fallback targets must be servable model names too — a
    # typo'd fallback id ships a gateway that 500s exactly during an
    # outage, the one moment it must work.
    fallback_targets = gateway_fallback_targets()
    if fallback_targets and gateway_names is not None:
        missing = fallback_targets - gateway_names
        if missing:
            raise ConfigError(
                f"{GATEWAY_SPEC.name} router_settings.fallbacks names "
                f"model(s) with no `- model_name:` group: "
                f"{', '.join(sorted(missing))}"
            )
    for key in integrations:
        if not key.strip():
            raise ConfigError("integration names must be non-empty")
    # `--check` returns before render_profile runs, so the operating block
    # would otherwise go unverified on the fast validation path. Every
    # profile depends on it; a missing file must fail loudly here.
    if not SOUL_OPERATING.is_file():
        raise ConfigError(f"missing operating-discipline block: {SOUL_OPERATING}")


def load_cron_jobs(spec_path: Path, profile_names: set[str],
                   script_dirs: list[Path]) -> tuple[dict[str, list[dict]], list[str]]:
    """Return ({profile: [job, ...]}, shared_scripts) from a cron spec TOML.

    Works for the builtin stack spec (config/cron.toml, scripts validated
    against docker/hermes/) AND for a profile package's own cron.toml
    (scripts validated against the image's /usr/local/bin plus the
    package's scripts/ dir — the package travels with its own lanes; see
    docker/hermes/render-drop-profiles.py). Fails the render on anything
    that would produce a job the scheduler cannot run or the reconciler
    cannot match: an unknown profile, a missing required field, a duplicate
    (profile, name) — the reconciler matches jobs BY NAME, so a duplicate
    would edit the wrong one — or a script that exists nowhere.

    `shared_scripts` (a spec-level list) names job scripts the declared
    jobs EXEC rather than schedule — the reconciler seeds them into every
    profile's scripts dir next to the job scripts so a sibling lookup never
    depends on PATH.
    """
    if not spec_path.is_file():
        return {}, []
    by_profile: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    spec = load_toml(spec_path)

    def script_available(script: str) -> bool:
        return any((Path(d) / script).is_file() for d in script_dirs)

    shared = spec.get("shared_scripts", [])
    if not isinstance(shared, list) or any(
        not isinstance(s, str) or not s.strip() for s in shared
    ):
        raise ConfigError(
            f"{spec_path}: 'shared_scripts' must be a list of non-empty "
            f"script names"
        )
    for name in shared:
        if not script_available(name):
            raise ConfigError(
                f"{spec_path}: shared script '{name}' not found in any of: "
                f"{', '.join(str(d) for d in script_dirs)}"
            )
    for job in spec.get("jobs", []):
        profile = job.get("profile")
        if profile not in profile_names:
            raise ConfigError(
                f"cron job '{job.get('name')}' targets unknown profile "
                f"'{profile}'. Known: {', '.join(sorted(profile_names))}"
            )
        for field in ("name", "schedule", "script"):
            if not job.get(field):
                raise ConfigError(
                    f"cron job for profile '{profile}' is missing '{field}'"
                )
        if bool(job.get("no_agent")) and not job.get("script"):
            raise ConfigError(
                f"cron job '{job['name']}': no_agent requires a script"
            )
        if not script_available(job["script"]):
            raise ConfigError(
                f"cron job '{job['name']}': script '{job['script']}' not "
                f"found in any of: {', '.join(str(d) for d in script_dirs)}. "
                f"Stack job scripts live in docker/hermes/ (baked to "
                f"/usr/local/bin); a package's scripts travel in its own "
                f"scripts/ dir."
            )
        key = (profile, job["name"])
        if key in seen:
            raise ConfigError(
                f"duplicate cron job name '{job['name']}' for profile "
                f"'{profile}' — the reconciler matches by name"
            )
        seen.add(key)
        by_profile.setdefault(profile, []).append(
            {k: v for k, v in job.items() if k in _JOB_FIELDS}
        )
    return by_profile, shared


def build_model_config(model_key: str, models: dict, providers: dict) -> tuple[dict, dict]:
    """Return (model block, custom_providers entries) for a model alias.

    Hermes resolves `model.provider` at runtime through the
    `custom_providers` LIST in config.yaml (hermes_cli/runtime_provider.py:
    _resolve_named_custom_runtime) — not a `providers:` dict; nothing in
    v2026.3.x consumes the dict form. Each entry carries base_url +
    api_mode + an `api_key` that Hermes ${VAR}-expands from the agent's
    environment at load time, so the key itself never lands in config.
    The entry `name` must match the provider key in providers.toml.
    """
    model = models[model_key]
    provider = providers[model["provider"]]
    model_block = {
        "provider": model["provider"],
        "default": model["model"],
    }
    if provider.get("base_url"):
        model_block["base_url"] = provider["base_url"]
    if model.get("context_length"):
        model_block["context_length"] = model["context_length"]
    if provider.get("api_mode"):
        model_block["api_mode"] = provider["api_mode"]

    custom_providers = []
    for name, prov in providers.items():
        if not prov.get("base_url"):
            continue
        entry = {
            "name": name,
            "base_url": prov["base_url"],
            "api_mode": prov.get("api_mode") or "chat_completions",
        }
        if prov.get("api_key_env"):
            entry["api_key"] = "${%s}" % prov["api_key_env"]
        custom_providers.append(entry)
    return model_block, custom_providers


def aux_model_block(profile: str, task: str, alias: str, models: dict) -> dict:
    """The `auxiliary.<task>` block Hermes reads, from a tier alias.

    The named provider plus the gateway's model name, with base_url/key
    riding the `custom_providers` entry render.py emits for that provider.
    Nothing is repeated here, so a profile names a TIER and the backend
    stays in config/litellm.yaml.

    The tier NAME matters beyond routing: `model_overrides` carries each
    tier's true context window, which is how the compression lane sizes
    itself — a raw upstream model id (or an `ollama/<id>` wildcard name)
    would lose that and fall back to a guess.
    """
    if alias not in models:
        raise ConfigError(
            f"auxiliary task '{task}' (profile '{profile}') is pinned to "
            f"'{alias}', which is not a tier in config/models.toml. Known: "
            f"{', '.join(sorted(models))}"
        )
    model = models[alias]
    return {"provider": model["provider"], "model": model["model"]}


def validate_aux(cfg: dict, models: dict, where: str) -> None:
    """Validate an `auxiliary` block before it is rendered.

    The failure this catches is silence: Hermes ignores an unknown key under
    `auxiliary`, so a typo'd task name is a knob that does nothing while
    looking exactly like the pins that work — which is how this stack ended
    up believing four env vars were routing four lanes. Unknown task keys are
    therefore build errors. A task pointed at a tier alias is checked in
    aux_model_block (the gateway must serve it).
    """
    for task, value in cfg.items():
        if task not in KNOWN_AUX_TASKS:
            raise ConfigError(
                f"{where}: unknown auxiliary task '{task}'. Hermes ignores an "
                f"unknown key, so this would be a knob that does nothing. "
                f"Known tasks: {', '.join(sorted(KNOWN_AUX_TASKS))}. If the "
                f"base image gained one, add it to KNOWN_AUX_TASKS in "
                f"render.py (see the HERMES_REF checklist)."
            )
        if not isinstance(value, dict):
            raise ConfigError(
                f"{where}: auxiliary.{task} must be a table, got "
                f"{type(value).__name__}. (A profile may write a bare tier "
                f"name; render_profile expands it before this runs.)"
            )


def tier_window_for_block(block: dict | None, models: dict) -> int | None:
    """The declared context window of the tier an aux block resolves to.

    Matches a rendered {provider, model} block back to the tier it came from,
    so a rule can be checked against the MERGED block (a profile override
    included) rather than the stack default. Returns None when the block
    names something not declared in models.toml — an undeclared window, which
    callers treat as an error rather than a guess (see the compression check
    in render_profile).
    """
    if not isinstance(block, dict) or not block.get("model"):
        return None
    provider = block.get("provider")
    for model in models.values():
        if model.get("model") != block["model"]:
            continue
        if provider and model.get("provider") != provider:
            continue
        return model.get("context_length")
    return None


def fallback_entry(alias: str, models: dict, providers: dict) -> dict:
    """One `fallback_providers` entry for a tier, in the shape Hermes reads.

    Keys are exactly the ones `hermes_cli/fallback_config.py` resolves:
    `provider` + `model` required, `base_url` pinning the route, and
    `key_env` naming the env var that holds the credential — that last one is
    read through the active profile's secret scope (agent.secret_scope
    .get_secret), and is why this stack names a var rather than inlining an
    `api_key` into a config file.
    """
    model = models[alias]
    provider = providers[model["provider"]]
    entry = {"provider": model["provider"], "model": model["model"]}
    if provider.get("base_url"):
        entry["base_url"] = provider["base_url"]
    if provider.get("api_key_env"):
        entry["key_env"] = provider["api_key_env"]
    return entry


def build_model_overrides(models: dict) -> dict:
    """Return the `model_overrides` config block for every declared tier.

    `models.toml` states each tier's TRUE provider window as
    `context_length`; this is the same value in the shape Hermes reads:
    `model_overrides.<provider>.<model_id>.context_window`. One source,
    consumed by Hermes' own context-length resolution
    (agent/model_metadata.get_model_context_length), which consults this
    block at step 0b — before any probe, catalogue lookup, or the 256K
    fallback. So the cheap lane, the auxiliary models, and any /model
    switch get the real window instead of a guess (the catalogue probe
    cannot resolve an ID through the litellm base_url, which is why
    models.toml states the windows at all).

    Grouped by provider because that is the block's shape; every tier in
    models.toml currently rides the litellm gateway. The window belongs to
    the TIER, so it must be updated whenever litellm.yaml points that tier
    at a differently-windowed model.
    """
    overrides: dict[str, dict] = {}
    for model in models.values():
        window = model.get("context_length")
        if not window:
            continue
        overrides.setdefault(model["provider"], {})[model["model"]] = {
            "context_window": window
        }
    return overrides


def build_mcp_servers(profile: dict, integrations: dict) -> dict:
    servers = {}
    for key in profile.get("integrations", []):
        if key not in integrations:
            raise ConfigError(
                f"profile lists integration '{key}' which is not defined in "
                f"config/integrations.toml"
            )
        integ = integrations[key]
        if not integ.get("enabled", False):
            continue
        if integ.get("mcp_url"):
            servers[key] = {"url": integ["mcp_url"], "enabled": True}
            # honcho-mcp (and any OAuth-style MCP endpoint) requires an
            # Authorization header; Hermes interpolates ${VAR} from the
            # agent's env at connect time.
            if integ.get("mcp_headers"):
                servers[key]["headers"] = dict(integ["mcp_headers"])
        else:
            block = {
                "command": integ["mcp_command"],
                "args": integ.get("mcp_args", []),
                "enabled": True,
            }
            if integ.get("mcp_env"):
                block["env"] = dict(integ["mcp_env"])
            servers[key] = block
        # Optional per-server tool filtering — same shape the Hermes MCP
        # loader expects (mcp_servers.<name>.tools.{include,exclude}, the
        # lists `hermes tools disable <server>:<tool>` maintains). Used to
        # trim tool schemas an integration cannot actually serve (see
        # firecrawl below: cloud-only routes 404/500/503 self-hosted).
        if integ.get("mcp_tools_exclude"):
            servers[key].setdefault("tools", {})["exclude"] = list(
                integ["mcp_tools_exclude"]
            )
        if integ.get("mcp_tools_include"):
            servers[key].setdefault("tools", {})["include"] = list(
                integ["mcp_tools_include"]
            )
    return servers


def collect_env_keys(profile: dict, model_key: str, models: dict,
                      providers: dict, integrations: dict) -> list[str]:
    """Union of env vars the profile needs, in stable order."""
    keys: list[str] = []

    def add(key: str | None) -> None:
        if key and key not in keys:
            keys.append(key)

    for mk in (model_key, profile.get("fallback_model")):
        if mk and mk in models:
            add(providers[models[mk]["provider"]].get("api_key_env"))
    for platform in profile.get("platforms", []):
        if platform not in GATEWAY_ENV:
            print(f"  warning: unknown platform '{platform}' (no env mapping)",
                  file=sys.stderr)
        for key in GATEWAY_ENV.get(platform, []):
            add(key)
    for key in profile.get("integrations", []):
        for env in integrations.get(key, {}).get("required_env", []):
            add(env)
    # Profile-declared env vars ([env] table: keys are var names, values
    # are placeholder documentation). Every key lands in .env.example so
    # the operator's host env file can supply secrets per profile
    # (mapped into the profile's own .env by entrypoint.sh
    # PROFILE_<NAME>_<VAR>).
    for key in profile.get("env", {}):
        add(str(key))
    return keys


# ----------------------------------------------------------------- [discord]

_DISCORD_KEYS = {"channel", "require_mention"}


def discord_block(name: str, profile: dict) -> tuple[str, bool] | None:
    """Validate the optional [discord] table on a profile.

    The package's ONE declaration of its Discord presence, and the input
    to two generated artifacts:

      * the profile's own channel fence — the renderer writes it into the
        NESTED `platforms.discord.extra` block (allowed_channels +
        require_mention, the per-profile form the gateway adapter reads
        FIRST); a profile that ALSO hand-wrote that block is a build
        error, because the two would disagree silently;
      * for a NON-default profile, a routing entry in the default agent's
        `gateway.profile_routes` (main() collects these into
        render_profile's `discord_routes` for the default render only).

    `channel` names the profile's one channel: a @@VAR@@ placeholder
    (resolved at boot from the profile's package.env / the host env file)
    or a literal id. `require_mention` defaults to false. Anything else in
    the table is a typo — a knob that would do nothing while looking
    declared — so unknown keys fail the render.
    """
    disc = profile.get("discord")
    if disc is None:
        return None
    if not isinstance(disc, dict):
        raise ConfigError(
            f"profile '{name}': [discord] must be a table with "
            f"'channel' (and optional 'require_mention'), got "
            f"{type(disc).__name__}"
        )
    unknown = set(disc) - _DISCORD_KEYS
    if unknown:
        raise ConfigError(
            f"profile '{name}': unknown [discord] key(s): "
            f"{', '.join(sorted(unknown))}. Known keys: "
            f"{', '.join(sorted(_DISCORD_KEYS))}"
        )
    if "discord" not in (profile.get("platforms") or []):
        raise ConfigError(
            f"profile '{name}': declares [discord] but 'platforms' does not "
            f"list 'discord' — the platform must be declared for the "
            f"gateway to run the profile's bot at all"
        )
    channel = disc.get("channel")
    if not isinstance(channel, str) or not channel.strip():
        raise ConfigError(
            f"profile '{name}': [discord] channel is {channel!r} — it must "
            f"be a non-empty string (a @@VAR@@ placeholder or a literal id)"
        )
    mention = disc.get("require_mention", False)
    if not isinstance(mention, bool):
        raise ConfigError(
            f"profile '{name}': [discord] require_mention is {mention!r} — "
            f"it must be a boolean"
        )
    return channel, mention


def collect_profile_placeholders(profile: dict) -> set[str]:
    """Every @@VAR@@ a profile source declares, at any depth.

    These are the profile's OWN boot placeholders — allowed in the rendered
    output beside BOOT_PLACEHOLDERS (which this repo, not a profile,
    owns). main() unions them across every discovered profile and passes
    the result to render_profile as `extra_placeholders`; a name the
    render itself emits must belong to that union or the build fails.
    """
    found: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            found.update(_PLACEHOLDER_RE.findall(node))

    walk(profile)
    return found


def stack_skill_exclusions(name: str, profile: dict) -> set[str]:
    """Stack-wide skills (config/skills/) this profile opts OUT of.

    Declared as `skills_exclude = ["<skill-dir>", ...]` in profile.toml. The
    stack-wide skills merge into EVERY rendered profile, but not every
    profile belongs to the same system: the default (main) agent is not a
    member of the team, so the team protocol skills are noise in its skill
    index — and that index rides the system prompt on every turn, so an
    unused skill costs context forever.

    render_profile gives the declaration two effects: the skill is NOT
    COPIED into the overlay's skills/ (so a fresh home never has it), and it
    is added to the rendered `skills.disabled` (so a home that already has
    the directory — earlier image, package-shipped skill — stops loading it
    too; the boot overlay merge never deletes a dir).

    Unknown names fail the render: a typo would exclude nothing while
    looking declared — the same knob-that-does-nothing failure the aux
    task list guards against. A profile's OWN skill under
    config/profiles/<name>/skills/ is unaffected; this key only filters the
    stack-wide set, and a profile-local skill still wins on a name clash.
    """
    raw = profile.get("skills_exclude")
    if raw is None:
        return set()
    if not isinstance(raw, list) or not all(isinstance(s, str) for s in raw):
        raise ConfigError(
            f"profile '{name}': skills_exclude must be a list of skill "
            f"directory names (under config/skills/), got {raw!r}"
        )
    shared = CONFIG / "skills"
    known = {p.name for p in shared.iterdir()} if shared.is_dir() else set()
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"profile '{name}': skills_exclude names {', '.join(unknown)} — "
            f"no such stack-wide skill. Known: "
            f"{', '.join(sorted(known)) or '(none)'}"
        )
    return set(raw)


# ----------------------------------------------------------------- rendering

def render_profile(name: str, profile: dict, profile_dir: Path,
                   models: dict, providers: dict, integrations: dict,
                   cron_jobs: list[dict] | None = None,
                   cron_shared: list[str] | None = None,
                   discord_routes: list[tuple[str, str]] | None = None,
                   extra_placeholders: set[str] | None = None) -> dict:
    model_key = profile.get("model")
    if model_key not in models:
        raise ConfigError(
            f"profile '{name}' references unknown model '{model_key}'. "
            f"Known models: {', '.join(sorted(models))}"
        )
    fallback = profile.get("fallback_model")
    if fallback is not None and fallback not in models:
        raise ConfigError(
            f"profile '{name}' references unknown fallback_model '{fallback}'"
        )

    model_block, custom_providers = build_model_config(model_key, models, providers)
    mcp_servers = build_mcp_servers(profile, integrations)

    config = {"model": model_block}
    if custom_providers:
        config["custom_providers"] = custom_providers
    if mcp_servers:
        config["mcp_servers"] = mcp_servers
    config.update(profile.get("config_extra", {}))

    # A profile may opt OUT of individual stack-wide skills (see
    # stack_skill_exclusions); ONE declaration drives both halves:
    #   * the skill is not copied into the overlay's skills/ (below), so a
    #     fresh profile home never has the files;
    #   * it is listed in the rendered `skills.disabled`, because the boot
    #     overlay MERGE never deletes a directory — a home that already
    #     carried the skill (an earlier image, a package that shipped it)
    #     would otherwise keep loading it into the skill index, which is
    #     exactly the per-turn context this key exists to reclaim.
    skills_excluded = stack_skill_exclusions(name, profile)
    if skills_excluded:
        skills_cfg = config.setdefault("skills", {})
        if not isinstance(skills_cfg, dict):
            raise ConfigError(
                f"profile '{name}': skills must be a table (skills.disabled "
                f"is a list), got {type(skills_cfg).__name__} — skills_exclude "
                f"needs to merge into it"
            )
        disabled = list(skills_cfg.get("disabled") or [])
        disabled.extend(sorted(skills_excluded - set(disabled)))
        skills_cfg["disabled"] = disabled

    # A profile's [discord] table is the ONE declaration of its channel
    # fence (see discord_block); the renderer writes the nested
    # platforms.discord.extra form the adapter reads FIRST. A profile that
    # hand-wrote that block AND declared [discord] would be two sources of
    # truth for one fence — the first mistake of its kind dies here.
    disc = discord_block(name, profile)
    if disc is not None:
        channel, mention = disc
        if name == "default":
            raise ConfigError(
                f"profile 'default' cannot declare [discord] — it is the "
                f"profile that hosts generated routes (ext_<profile>); the "
                f"default agent's own channels are its hand-written "
                f"platforms.discord.extra fence"
            )
        existing_disc = (config.get("platforms") or {}).get("discord")
        if isinstance(existing_disc, dict) and "extra" in existing_disc:
            raise ConfigError(
                f"profile '{name}': declares [discord] AND hand-writes "
                f"[config_extra.platforms.discord.extra] — the renderer "
                f"generates the fence from [discord]; remove the "
                f"hand-written block (or drop [discord] and keep it)."
            )
        config.setdefault("platforms", {}).setdefault("discord", {})[
            "extra"
        ] = {"allowed_channels": [channel], "require_mention": mention}

    # Discord ROUTES, for the default profile only: main() collects
    # (profile, channel) from every profile that declared [discord] and
    # hands them here, because the default agent's multiplexed gateway is
    # what routes a team channel to its profile. Generator-owned keys are
    # namespaced `ext_<profile>` and REPLACED as a set on every render, so
    # a profile that vanished from disk cannot leave a route pointing at
    # it; hand-written route entries are preserved untouched. At the BUILD
    # render (no packages known) this is None and the routes block is
    # exactly what the source profile.toml declared.
    if discord_routes:
        if name != "default":
            raise ConfigError(
                f"profile '{name}': only the 'default' profile renders "
                f"generated discord routes"
            )
        gateway_cfg = config.setdefault("gateway", {})
        routes_cfg = dict(gateway_cfg.get("profile_routes") or {})
        # A hand-written key using the renderer's namespace would be
        # silently replaced by the delete below — check FIRST, then clear.
        for pname, _ in discord_routes:
            gen_key = f"ext_{pname}"
            if gen_key in routes_cfg:
                raise ConfigError(
                    f"hand-written profile_routes contains '{gen_key}', "
                    f"which is the generated key for profile '{pname}' — "
                    f"rename the hand-written one (generated keys are "
                    f"renderer-owned)"
                )
        # Replace the GENERATED set wholesale: a profile that vanished from
        # disk must not leave a route pointing at it.
        for key in [k for k in routes_cfg if k.startswith("ext_")]:
            del routes_cfg[key]
        for pname, pchannel in discord_routes:
            routes_cfg[f"ext_{pname}"] = {
                "platform": "discord",
                "chat_id": pchannel,
                "profile": pname,
            }
        gateway_cfg["profile_routes"] = routes_cfg

    # plugins.enabled must name plugins the image actually vendors
    # (STACK_VENDORED_PLUGINS). Discovery is opt-in — an absent
    # `plugins` key enables nothing — so this only fires on an explicit
    # enablement naming something the dashboard could never mount.
    enabled_plugins = (config.get("plugins") or {}).get("enabled") or []
    unknown = [p for p in enabled_plugins if p not in STACK_VENDORED_PLUGINS]
    if unknown:
        raise ConfigError(
            f"profile '{name}': plugins.enabled names {', '.join(unknown)} — "
            f"not vendored in the image. Known: "
            f"{', '.join(sorted(STACK_VENDORED_PLUGINS))}. Vendor it in "
            f"docker/hermes/Dockerfile (ARG HERMES_MEMORY_UI_REF) or fix "
            f"the name."
        )

    # The fallback chain: the tier a failing primary moves to. Hermes reads
    # `fallback_providers` (hermes_cli/fallback_config.get_fallback_chain),
    # consumed by the agent's provider init AND the cron setup, and tries each
    # entry in order when the primary fails with rate-limit, overload or
    # connection errors.
    #
    # Until this was emitted, a profile's `fallback_model` was validated here
    # and then silently dropped — nothing in the rendered config expressed it,
    # so every "a dead primary degrades up to X" comment described intent
    # rather than behaviour. A profile may still contribute entries of its own
    # via [config_extra] `fallback_providers`; those are tried FIRST, then the
    # declared `fallback_model` tier.
    chain = list(config.get("fallback_providers") or [])
    if fallback:
        chain.append(fallback_entry(fallback, models, providers))
    if chain:
        config["fallback_providers"] = chain

    # Per-model context windows for EVERY tier in config/models.toml, in
    # the shape Hermes reads (see build_model_overrides). Merged per
    # provider+model rather than replaced, so a profile may add or correct
    # one entry via [config_extra.model_overrides] without dropping the
    # rest of the catalogue.
    model_overrides = build_model_overrides(models)
    for provider, entries in (config.get("model_overrides") or {}).items():
        if isinstance(entries, dict):
            model_overrides.setdefault(provider, {}).update(entries)
    config["model_overrides"] = model_overrides

    # Cron: merge the stack-wide overrides (now empty — see
    # STACK_CRON_DEFAULTS for the removed delivery timeout) so a profile may
    # still set any cron key via [config_extra.cron]. Nothing here holds a
    # job's execution open any more: a bot-chat delivery is an asynchronous
    # RPC to the target profile's gateway, not a child process this stack
    # sizes a timeout for.
    cron_cfg = dict(STACK_CRON_DEFAULTS)
    cron_cfg.update(config.get("cron") or {})
    config["cron"] = cron_cfg

    # Approval posture for EVERY profile — see STACK_APPROVAL_DEFAULTS for
    # the reasoning and for what this gives up. Merged (not replaced) so a
    # profile may raise or lower its own posture via [config_extra.approvals].
    # `deny` is a list, so a profile that sets it REPLACES the stack list
    # rather than adding to it — stated because the opposite would be the
    # natural guess.
    approvals_cfg = dict(STACK_APPROVAL_DEFAULTS)
    approvals_cfg.update(config.get("approvals") or {})
    validate_approvals(approvals_cfg, f"profile '{name}' approvals")
    config["approvals"] = approvals_cfg

    # Subagent delegation bounds for EVERY profile — see
    # STACK_DELEGATION_DEFAULTS. Merged (not replaced) so a profile may
    # still override an individual key via [config_extra.delegation].
    delegation_cfg = dict(STACK_DELEGATION_DEFAULTS)
    delegation_cfg.update(config.get("delegation") or {})
    config["delegation"] = delegation_cfg

    # Memory: provider plugin + built-in store caps for EVERY profile.
    # The memory-provider plugin (plugins/memory/honcho, agent_init.py
    # MemoryManager) is activated by config `memory.provider`; the built-in
    # markdown store caps are `memory.memory_char_limit` /
    # `memory.user_char_limit` (memory_tool.py). Per-profile profile.toml
    # [config_extra.memory] still wins — it merges AFTER this default.
    mem_extra = profile.get("config_extra", {}).get("memory", {})
    memory_cfg = {
        "provider": "honcho",
        "memory_char_limit": 8192,
        "user_char_limit": 2048,
    }
    memory_cfg.update(mem_extra)
    config["memory"] = memory_cfg

    # Skills index width for EVERY profile. `skills.index_desc_limit`
    # (60..1024, upstream 60) is how much of each skill's description the
    # model sees in the skill index, and `skill_manage` refuses a description
    # longer than it. This profile carries 60+ skills, so a 60-char budget
    # forces every trigger word into one clipped clause; 120 shows the second
    # clause for roughly 3-4k extra prompt characters — cheap next to a
    # mis-selected skill. Merges into whatever skills_exclude already set, so
    # a profile's [config_extra.skills] still wins.
    raw_skills = config.setdefault("skills", {})
    if not isinstance(raw_skills, dict):
        raise ConfigError(
            f"profile '{name}': skills must be a table (skills.disabled is a "
            f"list), got {type(raw_skills).__name__} — index_desc_limit "
            f"needs to merge into it"
        )
    if "index_desc_limit" not in raw_skills:
        raw_skills.update({"index_desc_limit": 120})

    # Context compaction ceiling for EVERY profile — see
    # STACK_COMPRESSION_DEFAULTS for the measurements behind these values.
    # Merged (not replaced) so a profile may override any key via
    # [config_extra.compression].
    compression_cfg = dict(STACK_COMPRESSION_DEFAULTS)
    compression_cfg.update(config.get("compression") or {})
    validate_compression(compression_cfg, f"profile '{name}' compression")
    config["compression"] = compression_cfg

    # Auxiliary side-task routing for EVERY profile — see STACK_AUX_MODELS for
    # which lanes are pinned, to what, and the live evidence that this
    # config.yaml block (not an env var) is the mechanism.
    #
    # Merged PER TASK, so [config_extra.auxiliary.title_generation] can set
    # just `model` without having to restate the provider, and a bare tier
    # name is accepted (the shape STACK_AUX_MODELS uses).
    aux_cfg: dict = {}
    for task, alias in STACK_AUX_MODELS.items():
        aux_cfg[task] = aux_model_block(name, task, alias, models)

    # Smart-approval aux budget for EVERY profile.
    #
    # Phase 2.5 smart approval (tools/approval.py) asks the auxiliary LLM to
    # judge a tirith/warning prompt before escalating to a human button, and
    # `auxiliary.approval.timeout` (auxiliary_client.py _get_task_timeout)
    # bounds that call at the upstream default of 30s. The call retries once,
    # so a slow upstream burns ~90s and then the gate escalates anyway
    # ("Smart approvals: LLM call failed after 93.3s ... escalating") — the
    # latency of the aux model, not its verdict, decides whether a prompt
    # reaches a human. 60s survives Ollama Cloud latency. Inert while
    # `approvals.mode` is `off` (the guardian never runs); kept as the value
    # to restore if the posture is dialled back. Merged so a profile may
    # override via [config_extra.auxiliary.approval].
    aux_extra = profile.get("config_extra", {}).get("auxiliary", {}) or {}
    approval_cfg = dict(aux_cfg.get("approval") or {})
    approval_cfg["timeout"] = 60
    approval_cfg.update(aux_extra.get("approval") or {})
    aux_cfg["approval"] = approval_cfg
    for task, value in aux_extra.items():
        if task == "approval":
            continue
        if isinstance(value, str):
            # A bare tier name, as STACK_AUX_MODELS uses.
            aux_cfg[task] = aux_model_block(name, task, value, models)
            continue
        if isinstance(value, dict):
            merged = dict(aux_cfg.get(task) or {})
            merged.update(value)
            # A profile that names a tier but not a provider gets that
            # tier's provider, so {model = "cheap"} alone is a valid override
            # rather than a route the gateway cannot resolve.
            if not merged.get("provider") and merged.get("model") in models:
                merged["provider"] = models[merged["model"]]["provider"]
            aux_cfg[task] = merged
            continue
        raise ConfigError(
            f"profile '{name}': auxiliary.{task} must be a table or a tier "
            f"name, got {type(value).__name__}"
        )
    validate_aux(aux_cfg, models, f"profile '{name}' auxiliary")

    # The one aux lane whose model must out-hold the conversation it
    # summarises: compaction fires at STACK_COMPRESSION_DEFAULTS.threshold of
    # the profile's OWN window, so a compression model with a smaller window
    # than the primary's would be handed more context than it can take — a
    # failure that lands mid-long-turn, on the lane whose whole job is to
    # rescue one. Checked on the MERGED block (not the stack default) because
    # a profile override could otherwise walk past it — a pin that reads
    # correct and routes somewhere else is the failure this check prevents.
    primary_window = models[model_key].get("context_length")
    compression_window = tier_window_for_block(aux_cfg.get("compression"), models)
    if compression_window is None:
        raise ConfigError(
            f"profile '{name}': auxiliary.compression resolves to "
            f"{aux_cfg.get('compression')!r}, which is not a declared tier in "
            f"config/models.toml — so its context window is unknown, and a "
            f"compression lane sized by a guess either compacts early or "
            f"overruns the provider. Declare the model as a tier (with its "
            f"true context_length) and pin the lane to that name."
        )
    if primary_window and compression_window < primary_window:
        raise ConfigError(
            f"profile '{name}': the compression lane resolves to a model with "
            f"a {compression_window}-token window, but this profile's primary "
            f"'{model_key}' declares {primary_window}. Compaction summarises "
            f"up to "
            f"{int(STACK_COMPRESSION_DEFAULTS['threshold'] * 100)}% of the "
            f"PRIMARY's window, so the compression model must have at least "
            f"that much context. Pin compression to a >= {primary_window} "
            f"tier in STACK_AUX_MODELS, or override it for this profile via "
            f"[config_extra.auxiliary.compression]."
        )
    config["auxiliary"] = aux_cfg

    # Tirith pre-approvals (see TIRITH_PREAPPROVED_RULES). UNION with
    # anything the profile set via [config_extra.command_allowlist], so a
    # profile can add entries but never accidentally drops the stack-wide
    # ones. Loaded by tools/approval.py at import; see AGENTS.md
    # §"Security tuning (guard friction)".
    allowlist = set(config.get("command_allowlist") or [])
    allowlist.update(TIRITH_PREAPPROVED_RULES)
    config["command_allowlist"] = sorted(allowlist)

    # Authoritative schema stamp, set after config_extra so a profile
    # cannot (accidentally) claim a version the rendered shape doesn't
    # have — see latest_config_version() for why this exists at all.
    config["_config_version"] = latest_config_version()

    out_dir = BUILD / name
    out_dir.mkdir(parents=True, exist_ok=True)

    header = (
        f"# Generated by render.py for the '{name}' profile — DO NOT EDIT.\n"
        f"# Edit config/ sources and run `mise run render` instead.\n"
    )
    (out_dir / "config.yaml").write_text(header + to_yaml(config) + "\n")

    # $HERMES_HOME/honcho.json — Honcho MEMORY PROVIDER connection config.
    # The memory-provider plugin (plugins/memory/honcho) reads this file
    # FIRST in its config chain, before env fallback. baseUrl points at
    # the stack's self-hosted instance on the shared compose network;
    # apiKey falls back to env HONCHO_API_KEY (present in every
    # container's env; only honcho-mcp enforces it — honcho-api
    # self-hosts unauthenticated). enabled:true is explicit; baseUrl
    # alone would auto-enable. workspace/aiPeer are deliberately unset —
    # the plugin defaults them per active profile at runtime.
    # There is no separate built-in honcho integration in this agent
    # version (the honcho toolset was removed — Honcho IS the memory
    # provider plugin), so enabling this does not double-wire anything;
    # the honcho MCP server (config/integrations.toml) remains the
    # on-demand tool surface.
    #
    # THE TUNING BELOW IS MEASURED, NOT DEFAULTED (2026-10-04, all values
    # from the live plugin source and the running stack — see AGENTS.md
    # §"Honcho memory: what recall actually does"):
    #
    # peerName / pinUserPeer — WITHOUT these the peer is whatever user id
    #   the transport supplies, so a Discord turn resolves one and a cron /
    #   Bot-Chat / CLI turn resolves NONE: the plugin then raises
    #   HonchoPeerUnresolvedError, tells the agent "Honcho memory is off for
    #   this session" and stores nothing. Measured: 327 of 504 injected
    #   memory blocks across every profile were that notice (release
    #   274/274, reviewer 48/48, developer 163/168) — the four team profiles
    #   are cron-driven, so their Honcho memory has effectively never been
    #   on. Pinning ONE peer is right here because the stack is single-user
    #   (DISCORD_ALLOWED_USERS gates every channel) — the plugin warns
    #   against it on a shared gateway, where it would merge users. It also
    #   unblocks the MEMORY.md/USER.md → Honcho seeding, which the plugin
    #   skips while no owner peer is declared.
    #   The VALUE is a runtime secret (the operator's own peer id), so it is
    #   a BOOT_PLACEHOLDER, not a literal: unset it expands to "" and the
    #   plugin falls back to today's transport-identity behaviour.
    #
    # timeout 120 — the plugin's default HTTP timeout is 30s
    #   (client_cache.py _DEFAULT_HTTP_TIMEOUT) while a dialectic call on
    #   this host's LLM stack really takes 90-270s. Every automatic recall
    #   therefore died in a timeout that the plugin logs as a WARNING and
    #   then swallows into "" (session_context.py) — 90 occurrences in
    #   agent.log across profiles. Injection is asynchronous (the result
    #   lands on a later turn), so a longer ceiling costs no turn latency.
    #
    # dialecticReasoningLevel/Cap "minimal" — the auto-injected supplement
    #   is capped at 1200 chars, so spending a 5-round (level `low`) or
    #   10-round (`high`, via the query-length heuristic) agentic loop on it
    #   every turn buys latency and tokens that the cap then throws away: a
    #   measured `low` call ran 90-210s server-side. Auto-injection runs
    #   `minimal` (one tool round, measured 18-28s); an explicit
    #   `honcho_reasoning` tool call is unaffected — the agent picks its own
    #   level and the plugin returns those results in full.
    #
    # dialecticMaxChars 1200 — upstream's 600 truncates mid-sentence ("### …"
    #   in the stored blocks) now that real answers measure 1.2-3.4 KB.
    #   ~300 tokens/turn; the base representation layer rides separately and
    #   is uncapped.
    #
    # logging true — one JSON record per turn (reason + payload) in
    #   ~/.honcho/injection.log, owner-only. It is the ONLY per-turn record
    #   of what recall did and why; it was off, which is why the failures
    #   above had to be reconstructed from the database instead of read.
    (out_dir / "honcho.json").write_text(
        json.dumps({
            "enabled": True,
            "baseUrl": "http://honcho-api:8000",
            "peerName": "@@HONCHO_USER_PEER@@",
            "pinUserPeer": True,
            "timeout": 120,
            "dialecticMaxChars": 1200,
            "dialecticReasoningLevel": "minimal",
            "reasoningLevelCap": "minimal",
            "logging": True,
        }, indent=2) + "\n"
    )

    soul = profile_dir / "SOUL.md"
    if soul.is_file():
        shutil.copy2(soul, out_dir / "SOUL.md")
    # Append the stack-wide operating discipline to EVERY profile — the
    # per-role SOUL.md stays the role document, the shared rules live in
    # one file. A profile with no SOUL.md of its own still gets the block.
    with open(out_dir / "SOUL.md", "a", encoding="utf-8") as fh:
        fh.write("\n" + SOUL_OPERATING.read_text(encoding="utf-8"))

    # Stack-wide skills (config/skills/) merge into EVERY rendered profile
    # — operating-manual skills every agent in this stack should carry —
    # MINUS the profile's `skills_exclude` (see stack_skill_exclusions: the
    # main profile is not a team member and opts out of the team protocol
    # skills). Copied entry by entry rather than as a tree so the exclusion
    # matches TOP-LEVEL skill dirs only. Profile-specific skills are copied
    # after, so same-named ones win.
    shared_skills = CONFIG / "skills"
    if shared_skills.is_dir():
        (out_dir / "skills").mkdir(parents=True, exist_ok=True)
        for entry in sorted(shared_skills.iterdir()):
            if entry.name in skills_excluded:
                continue
            dest = out_dir / "skills" / entry.name
            if entry.is_dir():
                shutil.copytree(entry, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(entry, dest)
    skills = profile_dir / "skills"
    if skills.is_dir():
        shutil.copytree(skills, out_dir / "skills", dirs_exist_ok=True)

    # This profile's scheduled jobs (config/cron.toml). Rendered, NOT
    # applied: the profile's cron store is runtime state (run history,
    # failure streaks, notepads) and writing jobs.json from here would
    # clobber it on every deploy. bootstrap-profiles.sh reconciles this
    # file into the store at boot via the CLI, which preserves that state.
    # Always written, even when empty, so the overlay is self-describing.
    # `shared_scripts` (when the declaring spec carried any) rides along:
    # cron-reconcile.py seeds those next to the job scripts.
    cron_doc = {"jobs": cron_jobs or []}
    if cron_shared:
        cron_doc["shared_scripts"] = sorted(cron_shared)
    (out_dir / "cron.json").write_text(
        json.dumps(cron_doc, indent=2) + "\n"
    )

    env_keys = collect_env_keys(profile, model_key, models, providers, integrations)
    env_lines = [
        "# Generated by render.py for the '{name}' profile — DO NOT EDIT.".format(name=name),
        "# Copy the matching secrets/*.env.example, fill in real values,",
        "# and point HERMES_ENV_DIR at it (see README).",
    ]
    for key in env_keys:
        env_lines.append(f"{key}=")
    if env_keys:
        (out_dir / ".env.example").write_text("\n".join(env_lines) + "\n")

    # Fail the build on an @@VAR@@ placeholder neither the stack nor the
    # profile sources declared. render.py cannot resolve these itself — the
    # values (Discord channel IDs, the Honcho user peer, a package's own
    # ids) are runtime data in the host env files, not in git — so they are
    # emitted verbatim for docker/hermes/expand-placeholders.py to fill in
    # at container boot. An unknown name is a typo that would ship a config
    # with a literal @@VAR@@ where a channel id belongs, so it is a build
    # error rather than a boot-time surprise. Stack-owned names live in
    # BOOT_PLACEHOLDERS; package-declared names arrive as
    # `extra_placeholders` (main() unions every discovered profile's
    # declarations).
    allowed_vars = set(BOOT_PLACEHOLDERS) | (extra_placeholders or set())
    unknown_vars = [v for v in sorted(set(extra_placeholders or set()))
                    if v in BOOT_PLACEHOLDERS]
    if unknown_vars:
        raise ConfigError(
            f"profile '{name}': placeholder(s) {', '.join('@' + '@' + v + '@' + '@' for v in unknown_vars)} "
            f"are stack-owned (BOOT_PLACEHOLDERS) — a package must not "
            f"re-declare them"
        )
    for fname in ("config.yaml", "cron.json", "honcho.json"):
        for var in _PLACEHOLDER_RE.findall((out_dir / fname).read_text()):
            if var not in allowed_vars:
                raise ConfigError(
                    f"profile '{name}': unknown placeholder @@{var}@@ in {fname}. "
                    f"Stack-owned: {', '.join(sorted(BOOT_PLACEHOLDERS))}; "
                    f"profile-declared: {', '.join(sorted(extra_placeholders or set())) or '(none)'}. "
                    f"Resolved at boot by docker/hermes/expand-placeholders.py."
                )

    return {
        "profile": name,
        "model": f"{models[model_key]['provider']}:{models[model_key]['model']}",
        "integrations": ", ".join(profile.get("integrations", [])) or "-",
        "env_keys": len(env_keys),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", help="render only this profile")
    parser.add_argument("--check", action="store_true",
                        help="validate only; do not write build output")
    parser.add_argument("--build-root", metavar="DIR",
                        help="output root for rendered profiles "
                             "(default: <repo>/build; the Docker build "
                             "renders into /overlay)")
    args = parser.parse_args()
    set_build_root(args.build_root)

    try:
        providers = load_toml(CONFIG / "providers.toml")["providers"]
        models = load_toml(CONFIG / "models.toml")["models"]
        integrations = load_toml(CONFIG / "integrations.toml")["integrations"]
        gateway_names = gateway_model_names()
        if gateway_names is None:
            print(f"  warning: {GATEWAY_SPEC} not found — every model tier "
                  f"goes unverified against the gateway", file=sys.stderr)
        validate(models, providers, integrations, gateway_names)

        profile_root = CONFIG / "profiles"
        # The builtin profile set (the repo's own config/profiles/ tree).
        # External profile packages are NOT discovered here: they are
        # runtime-provisioned dead drops, rendered at container boot by
        # docker/hermes/render-drop-profiles.py — the repo carries no
        # knowledge of them. main() renders what lives in git; the boot
        # renderer renders what lives on the host's profile-source path.
        entries: list[tuple[str, Path, str]] = []
        if profile_root.is_dir():
            entries.extend(
                (d.name, d, "builtin")
                for d in sorted(profile_root.iterdir())
                if d.is_dir() and (d / "profile.toml").is_file()
            )
        if not entries:
            raise ConfigError(f"no profiles found under {profile_root}")
        seen_source: dict[str, str] = {}
        for pname, _, psource in entries:
            if pname in seen_source:
                raise ConfigError(
                    f"duplicate profile name '{pname}' ({psource} vs "
                    f"{seen_source[pname]})"
                )
            seen_source[pname] = psource

        profiles = {
            pname: load_toml(pdir / "profile.toml")
            for pname, pdir, _ in entries
        }
        # Cron jobs are validated against EVERY profile, not just the
        # (possibly --profile-filtered) render set, so rendering one
        # profile does not fail on another profile's jobs.
        cron_by_profile, cron_shared = load_cron_jobs(
            CRON_SPEC, set(profiles), [CRON_SCRIPT_DIR],
        )

        # The profile-declared boot placeholders (@@VAR@@s in profile
        # sources), union'd and guarded: stack-owned names (BOOTPLACE) must
        # not be re-declared, and a name declared by two profiles is a
        # collision — one env value would silently serve both declarations.
        extra_placeholders: set[str] = set()
        declared_by: dict[str, str] = {}
        for pname, profile in profiles.items():
            for var in collect_profile_placeholders(profile):
                if var in BOOT_PLACEHOLDERS:
                    continue  # stack-owned; builtin sources may reference
                if var in declared_by and declared_by[var] != pname:
                    raise ConfigError(
                        f"profile '{pname}' declares placeholder @@{var}@@ "
                        f"but '{declared_by[var]}' already does — two "
                        f"profiles cannot share one env var silently"
                    )
                declared_by[var] = pname
                extra_placeholders.add(var)

        # Routes: every NON-default profile that declared [discord] becomes
        # a routing entry in the default agent's gateway.profile_routes.
        discord_routes: list[tuple[str, str]] = []
        for pname, profile in profiles.items():
            if profile.get("discord") is None:
                continue
            if pname == "default":
                raise ConfigError(
                    "the builtin 'default' profile cannot declare [discord] "
                    "— it is the profile that hosts generated routes"
                )
            channel, _ = discord_block(pname, profile)
            discord_routes.append((pname, channel))
        if discord_routes and "default" not in profiles:
            raise ConfigError(
                "profile(s) with [discord] route blocks found, but no "
                "'default' profile exists to host gateway.profile_routes"
            )

        render_entries = entries
        if args.profile:
            render_entries = [e for e in entries if e[0] == args.profile]
            if not render_entries:
                raise ConfigError(f"no such profile: {args.profile}")

        if args.check:
            jobs = sum(len(v) for v in cron_by_profile.values())
            print(f"config valid ({jobs} cron job(s) declared, "
                  f"{len(discord_routes)} discord route(s) declared)")
            return 0

        rows = []
        for pname, pdir, psource in render_entries:
            rows.append(render_profile(
                pname, profiles[pname], pdir,
                models, providers, integrations,
                cron_jobs=cron_by_profile.get(pname, []),
                cron_shared=cron_shared,
                discord_routes=discord_routes if pname == "default" else None,
                extra_placeholders=extra_placeholders,
            ))
            print(f"  {pname:<18} source={psource}")

        width = max(len(r["profile"]) for r in rows)
        for row in rows:
            print(f"  {row['profile']:<{width}}  model={row['model']}  "
                  f"integrations=[{row['integrations']}]  env_keys={row['env_keys']}")
        print(f"rendered {len(rows)} profile(s) to {BUILD}/")
        return 0
    except (ConfigError, tomllib.TOMLDecodeError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())