# AI Assistant Team — five Discord bots that split my work by role

A self-hosted team of five AI agents that I talk to through Discord. Each agent is a separate Discord bot running in its own locked-down Docker container, with its own role, memory and file permissions. I use it day to day for research, event planning and small software projects.

> **How this was built:** I am not a software engineer by background (9 years as a project manager in financial services). I designed the roles, permissions, hand-off rules and review process; the code was written together with AI coding agents (OpenAI Codex and Claude Code). This README focuses on the design decisions and trade-offs rather than claiming solo development.

- Agent framework: [Hermes Agent](https://github.com/NousResearch/hermes-agent) (open source, Nous Research), one profile per bot
- Models: OpenAI models signed in through an existing ChatGPT/Codex subscription (no pay-per-token API key). Dex and Argus additionally launch **Codex CLI** sessions to write and review code.
- Host: a refurbished Linux laptop at home (originally a small cloud VPS — moved for cost)
- Status: in daily use. Basic replies for all five bots and the Dex → Argus → Hermes hand-off have been verified end-to-end on a test repository; full acceptance of real development tasks on the home server is still in progress.


## Repository scope and handoff

This is the public portfolio and sanitized example repository. Operational records, credentials and real user data are maintained separately in private workspaces. This repository is not an automatically synchronized production mirror.

- Start with this README for purpose, architecture, setup and limitations. Check the relevant Issue and open PR before editing.
- Use Issues for specific goals, owners, acceptance criteria and next steps. A PR records the change, validation evidence, limitations and follow-up.
- When refreshing public examples, record the source version and review date without publishing private repository names, addresses, records or credentials. Use synthetic examples.
- Documentation, code review, deployment and live acceptance are separate milestones. Existing descriptions of live use are historical project reports, not a health check performed by this documentation update.
- Scope review: 2026-12-25. This update changes documentation only; no application tests, deployment or live service validation were performed.

## The five roles

| Bot | Role | What it does | How it runs |
|---|---|---|---|
| **Hermes** | Manager | Takes my request, clarifies the goal, routes work, tracks hand-offs, merges results into one answer | Hermes profile, OpenAI via Codex sign-in |
| **Atlas** | Research | Company / industry / supply-chain research, comparison tables, proposal drafts; separates facts, inferences and unknowns | Hermes profile |
| **Milo** | Book club & events | Book selection, session design, schedules, sign-ups, announcement drafts, post-event notes | Hermes profile |
| **Dex** | Developer | Implements features and fixes, runs tests, answers review comments | Starts a fresh **Codex CLI** session in a `workspace-write` sandbox |
| **Argus** | Reviewer | Independently reviews Dex's real diff against the original requirement; never edits files | Starts a fresh **Codex CLI** session in a `read-only` sandbox |

Role prompts: [`team/roles/`](team/roles/). Per-bot config templates: [`config/profiles/`](config/profiles/).

## Architecture

```mermaid
flowchart LR
    me([Me on Discord<br/>desktop / phone])

    subgraph host["Home Linux server"]
        direction LR
        subgraph containers["Docker — one hardened container per bot"]
            H[Hermes<br/>manager]
            A[Atlas<br/>research]
            M[Milo<br/>events]
            D[Dex<br/>developer]
            R[Argus<br/>reviewer]
        end
        CX1[[Codex CLI<br/>workspace-write]]
        CX2[[Codex CLI<br/>read-only]]
        G[(hh-gate<br/>GitHub gatekeeper<br/>holds the only token)]
        D -- scripts/team_codex.py --> CX1
        R -- scripts/team_codex.py --> CX2
        containers -- "Unix socket per role<br/>(fixed actions only)" --> G
    end

    me <--> H
    me <--> A
    me <--> M
    H -- "@mention hand-off" --> A & M & D
    D -- "@mention: please review" --> R
    R -- "findings" --> D
    G -- "push bot/* branch, open PR" --> GH[(GitHub)]
    G -- "merge request" --> me
    me -- "✅ reaction = approve merge" --> G
    containers -.-> OAI[(OpenAI models<br/>via ChatGPT/Codex sign-in)]
```

## How the agents collaborate and hand off

**General tasks**: me → Hermes → Atlas or Milo → Hermes summarises *conclusion / evidence or output / unknowns / next step*.

**Software tasks**:

1. Hermes records the task: `id, project, goal, owner, status, acceptance, inputs, next_step` (+ a registered repo).
2. **Dex** runs [`scripts/team_codex.py`](scripts/team_codex.py), which starts a *new* Codex CLI session with the role prompt and the task as data. The script snapshots `git status`, the diff and hashes of untracked files before and after, so the reviewer can see exactly what changed.
3. **Argus** gets a *separate* fresh session in a read-only sandbox. It must read the code, diff and tests itself — Dex's summary is not evidence. "Tests passed" is only allowed if Argus actually ran them.
4. Findings go back to Dex; at most two fix rounds, then Hermes reports to me.
5. To ship, a bot pushes a `bot/<name>` branch and opens a PR through the gatekeeper. Merging into `main` only happens when **I react ✅** on the approval message in Discord.

Hand-off rules that turned out to matter:

- Bots hand off only by **explicit inline @mention** in the same thread; replying to a ping never triggers a new hand-off, so bots don't chat in loops.
- One **shared conversation per channel** (`group_sessions_per_user: false`). With per-user sessions, a result Milo handed back was invisible to Hermes when I answered in the same channel.
- Sessions reset daily, so long-running channels don't keep using outdated rules. Anything that must survive goes into a shared notes repo.

## Security model (the part I spent most time on)

| Risk | Decision |
|---|---|
| A bot leaks or misuses a GitHub token | Bots hold **no** GitHub token. [`gatekeeper/hh_gate.py`](gatekeeper/hh_gate.py) runs as a separate system user and is the only process with the token. Each role gets its own Unix socket; the socket path identifies the caller. |
| A bot pushes to `main` | Gatekeeper accepts only `bot/*` branches, delivered as a git bundle that is `fsck`-checked in its own mirror before pushing. |
| Silent merges | Merge needs my ✅ reaction in Discord, expires after 15 minutes, and is voided if a new commit lands after the request. One narrow auto-merge rule exists (adding small Markdown notes to an inbox folder). |
| Bots reading each other's data | Separate containers, separate profiles, mounts limited per role (Atlas/Milo can only write their own project folders; Argus can't write source at all). |
| Container escape / privilege | Non-root UID, read-only root FS, all capabilities dropped, `no-new-privileges`, no published ports, no Docker socket. |
| Codex sandbox vs Docker | Docker's default seccomp blocked Codex's own sandbox (bubblewrap). Instead of running privileged, Dex/Argus use **scoped** seccomp/AppArmor profiles derived from Docker's published defaults. |
| Credentials readable by the AI | Bot tokens and other service secrets live under dedicated system accounts that neither the bots nor my SSH login (and therefore AI coding agents) can read. |

Run the gatekeeper tests (no network; a local bare repo stands in for GitHub):

```sh
cd gatekeeper && python3 -m unittest test_hh_gate.py
```

## Deployment (outline)

1. Build the image: [`Dockerfile`](Dockerfile) pins the upstream Hermes Agent image **by digest** and adds a pinned Codex CLI version.
2. Create one profile per bot from [`config/profiles/*/config.example.yaml`](config/profiles/) and one `.env` per profile from [`.env.example`](.env.example) (`chmod 600`).
3. Copy [`team/routes.example.json`](team/routes.example.json) → `team/routes.json` with your own channel and bot IDs.
4. Start the containers — see [`docker-compose.example.yml`](docker-compose.example.yml) for the per-role mount boundaries and resource caps.
5. Install the gatekeeper with [`gatekeeper/install.sh`](gatekeeper/install.sh) after creating `gatekeeper/policy.json` from the example.

Never run two copies of the same bot token at the same time (e.g. old and new host during a migration).

## Problems I hit and the trade-offs I chose

- **Subscription rate limits (HTTP 429).** The first full hand-off failed on a usage limit. I chose *not* to add an automatic fallback to a pay-per-token API (`fallback_providers: []`): a failed job is cheaper than a surprise bill. The runner classifies failures (`authentication / quota / network / sandbox / configuration`) without saving raw output that might contain secrets.
- **Memory.** Five agents on a small machine: Argus at 512 MiB ran out of memory mid-review and was raised to 768 MiB; the team shares a 2 GiB cgroup budget. Concurrency is capped at two Codex jobs across repos, and the same repo is never touched by Dex and Argus at once (file locks).
- **Cloud vs home hardware.** I compared VPS and used-laptop costs and moved the bots to a home laptop. Trade-off: cheaper and more RAM, but availability depends on home power/network. A weekly encrypted off-site backup was set up and a full isolated restore was tested.
- **A plugin install broke every bot.** Installing a plugin inside one container modified a shared environment and removed the MCP tools for all five bots. Lesson: plugins go into each profile's own folder; check the logs for the registered-tool count after every restart.
- **Interrupted reviews.** After an interrupted run, automatic recovery didn't have the full task content; I had to resend the persisted task. I don't assume jobs always resume.
- **Known limit:** "maximum two fix rounds" is a team rule tracked in the task record, not enforced by a controller yet.

## Repository contents

```
README.md
Dockerfile                         upstream image pinned by digest + Codex CLI
docker-compose.example.yml         per-role isolation and mounts (sanitized example)
.env.example                       variable names only
config/profiles/<role>/config.example.yaml   per-bot config templates (example)
team/roles/*.md                    role prompts used by the runner
team/routes.example.json           channel → role routing template
scripts/team_codex.py              Dex/Argus Codex CLI runner (real code)
gatekeeper/                        GitHub gatekeeper service, bot-side MCP client, tests, systemd units (real code)
```

All IDs, hostnames, paths to private data and project names have been replaced with placeholders. Code comments are partly in Traditional Chinese.

---

## 中文摘要

在家用 Linux 主機上，以 Docker 為五個 Discord bot 各開一個隔離容器，組成我的 AI 助理團隊：Hermes（總管、派工與整合）、Atlas（研究）、Milo（讀書會／活動規劃）、Dex（以 Codex CLI 開發）、Argus（以唯讀 Codex CLI 獨立審查）。五個 bot 都透過 ChatGPT／Codex 訂閱登入使用 OpenAI 模型。

設計重點：bot 之間只靠明確 @提及交接；開發走「Dex 實作 → Argus 讀實際差異審查 → Dex 修正」，最多兩輪；bot 不持有 GitHub token，只能透過守門員推 `bot/` 分支，合併 main 必須由我在 Discord 按 ✅ 核准。遇到的問題包括訂閱額度 429（選擇不自動改用 API 計費）、記憶體不足、Docker 與 Codex sandbox 衝突、外掛安裝導致全部 bot 失去工具等，取捨記錄在上方。

我不是工程師出身；角色、權限與流程由我設計，程式與 AI coding agent 協作完成。
