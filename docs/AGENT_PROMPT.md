# First prompt for the deployment agent

Paste the prompt below into Claude Code (or a similar agent) started at the root of this repository on the Mac Mini. It covers first deployment, verification against real WAHA and LLM services, and production hardening.

---

## Prompt (copy everything inside the block)

````text
You are deploying and validating the `whatsapp-bridge` repository on this Apple
Silicon Mac Mini. The code is complete and unit-tested, but it has only ever run
against MOCKED WAHA and LLM servers. Your job is to get it running for real,
verify every external API assumption, fix anything that doesn't match reality,
and leave the docs accurate.

Start by reading, in order: CLAUDE.md, README.md, .env.example,
docker-compose.yml, then everything in orchestrator/app/. CLAUDE.md lists the
invariants you must not weaken and the unverified assumptions A1-A9 you must
check.

## Ground rules
- Never commit or print secrets. Never `cat` .env into the transcript. Use
  `grep -c` or check that a variable is non-empty instead.
- Never delete or overwrite ./data/waha/sessions: it holds the WhatsApp login.
  Ask me before anything that would force re-pairing, deleting volumes, or
  `docker compose down -v`.
- Don't weaken the security or anti-ban guardrails listed in CLAUDE.md. If one
  seems to need changing, stop and explain why.
- Ask me for anything only I can provide or do: my personal phone number, which
  phone/number the bot will use, scanning the QR code, sending test messages
  from my phone. Never invent phone numbers.
- Keep changes minimal and in the existing style. For every code change, add or
  update tests and run `make test`.
- Commit in small logical commits on a branch (not main), with clear messages.
  Don't push unless I ask.

## Phase 0: Preflight (report findings before moving on)
1. Confirm `uname -m` is arm64 and note the macOS version.
2. Detect the container runtime (OrbStack or Docker Desktop) and its version.
   Check that `docker info` works and `docker compose version` is v2.
3. Detect the LLM server: `curl -s localhost:11434/v1/models` (Ollama) and
   `curl -s localhost:1234/v1/models` (LM Studio). List the available models
   and ask me which one to use if it isn't obvious.
4. Run `make test` and confirm it's green before changing anything.

## Phase 1: Configure
1. Run `make init` (it won't overwrite an existing .env).
2. Ask me for my personal WhatsApp number and set ALLOWED_SENDER_JID
   (digits with country code, no +, suffixed @c.us). Set LLM_BASE_URL,
   LLM_MODEL and TZ.
3. Verify a container can reach the LLM (assumption A9):
   `docker run --rm curlimages/curl -s http://host.docker.internal:11434/v1/models`
   (or :1234). If that fails, apply the fix from the README and re-check.

## Phase 2: Start and verify the WAHA assumptions
1. Run `make up`, then `make ps` until both containers are healthy. If waha
   never becomes healthy, investigate A1 (image arch / GOWS) and A4
   (healthcheck) with `docker inspect` and `make logs-waha`.
2. Confirm from the WAHA logs or API that the GOWS engine is in use (A1).
   Record the exact WAHA version you're running.
3. Check `make logs-orch` for the session bootstrap. It should say the session
   was created or updated and is SCAN_QR_CODE or WORKING. Any 4xx means A2 or
   A3 is wrong. Compare against the live Swagger at
   http://localhost:3000/ (dashboard credentials in .env) and fix
   `ensure_session()`.
4. Run `make status` and confirm the session config contains our webhook URL
   and the X-Api-Key custom header (A2). Don't print the header value; just
   confirm it matches WEBHOOK_API_KEY.

## Phase 3: Pair (needs me)
1. Run `make qr` (A5) and tell me when the QR code is open. I'll scan it from
   the bot phone.
2. Confirm `make status` reports WORKING.

## Phase 4: End-to-end verification (needs me to send messages)
Go through each item and report pass/fail with the relevant log lines (no
message bodies):
1. I send "hi" from my personal phone. I should see a typing indicator, then a
   reply. Check the webhook payload shape (A7) and the `from` JID. If the
   message was dropped as non-whitelisted because it arrived as `…@lid`, add
   that JID to ALLOWED_SENDER_JID, run `make up`, and retry.
2. Read receipt / sendSeen works or fails harmlessly (A6).
3. Ask the model what time it is. The tool call should work, or tools should be
   auto-disabled with a warning if the model doesn't support them.
4. Ask for a reply over 3,500 characters (e.g. "write a 1500-word essay").
   It should arrive as several (i/n) parts at least 1.5s apart.
5. Send /reset and confirm the history-cleared reply.
6. Run `make test-notify` and `echo test | scripts/notify.sh -t Pipe`. Both
   should arrive.
7. Negative tests (use curl against 127.0.0.1:8000):
   - webhook with a wrong or missing X-Api-Key returns 401
   - notify with a bad token returns 401; notify to a non-whitelisted chat_id
     returns 403
   - a message from a non-whitelisted number (ask me to arrange one, or simulate
     with a correctly-keyed curl) is dropped and logged
8. Confirm nothing listens on non-localhost interfaces:
   `lsof -nP -iTCP -sTCP:LISTEN | grep -E ':(3000|8000)'` should show
   127.0.0.1 only.
9. Resilience: stop the LLM server and send a message (expect the polite error
   reply), then start it again. Run `docker compose restart waha` and confirm
   the session comes back WORKING without re-pairing.

## Phase 5: Production hardening on this Mac
1. Make sure the stack survives a reboot. The container runtime must start at
   login (OrbStack: Settings > Start at login; Docker Desktop: Settings >
   General > Start when you sign in), and the Mac should auto-login or the
   runtime should start headless. The LLM server must also start at boot
   (`brew services start ollama`, or LM Studio's headless/"run on login"
   option). Explain to me any step that needs a GUI click.
2. Recommend macOS settings for an always-on server (prevent sleep:
   `sudo pmset -a sleep 0 disksleep 0`, "Start up automatically after a power
   failure"). Ask before running anything with sudo.
3. Pin WAHA_IMAGE in .env.example and .env to the exact version tag you
   verified, instead of `latest`.
4. Propose a backup approach for ./data/waha/sessions (e.g. a nightly tarball
   to another disk). Don't implement it without my OK.
5. Optionally add a crontab heartbeat with scripts/notify.sh. Ask me first.

## Phase 6: Documentation and wrap-up
1. Update the "Known assumptions" table in CLAUDE.md: mark each item verified
   (with the WAHA version) or describe the fix you made.
2. Update the README for anything that turned out different in practice
   (image tag, LID handling, LLM reachability, runtime-specific steps), and
   remove the "Validation status" caveat once everything is verified.
3. Give me a final report: what works, what you changed (with commits), any
   remaining risks, and the exact commands I need day-to-day.
````

---

## Notes for the human operator

- **Before you start**, have these ready: the bot phone in hand (a dedicated number is recommended), your personal phone, and Ollama or LM Studio installed with at least one model pulled.
- **Steps that need you**: choosing the model, giving your phone number, scanning the QR code, sending the test messages and approving any `sudo` commands.
- **Moving the repo:** clone it from GitHub onto the Mac Mini. `.env` and `data/` are not in git, so the Mac Mini will get a fresh `.env` from `make init` and a fresh pairing.
