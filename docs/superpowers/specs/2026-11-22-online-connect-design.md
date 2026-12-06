# Online without keys (Connect): design

Date: 2026-11-22. Status: draft, not yet approved by the photographer.

## Intent

The Online engine works, but only for someone who can find a service's API address, make a key, paste it and type two model names. That keeps out the people Lumen is now meant for. This design makes Online a two-click choice for a person who has never seen an API key, on open-weight models, with a no-retention rule enforced on every request.

The photographer weighed three ways to get there on 2026-11-22: a button that connects to an existing model router (OpenRouter), a gateway run by the author, and models hosted on rented graphics cards. The router button is chosen for the first build; the other two stay as later steps behind stated triggers.

## Goals

- A person with no key picks Online, presses **Connect**, signs in and approves in the browser, and comes back to a working engine. Nothing is copied or pasted, and no model name is typed.
- Every request sent through the connected service asks for endpoints that keep nothing and train on nothing. Lumen says so on the page.
- Two speeds the photographer can choose between: one that favours time, one that favours cost.
- The fast and review roles each have a default open-weight model, picked by a recorded comparison on real frames, not by reputation.
- The generic Online form (address, key, model names) keeps working exactly as it does now.

## Non-goals

- A gateway, accounts, payments or any server run by the author. See "Later: a gateway".
- Renting graphics cards. See "Later: hosted on rented cards".
- Prices in money inside Lumen. The per-model token tally in `docs/BACKLOG.md` stays where it is; the service's own activity page shows cost.
- A different engine per role.
- Keeping data in one country. The connected service offers in-region routing only to its larger plans.

## Anti-goals

- A key that reaches the browser, a URL, the settings store or a log. The key goes from the exchange call straight to the Keychain.
- A request that silently falls back to an endpoint that retains data when no clean one exists. It fails with a sentence instead.
- A Connect flow that can be driven by another site (the callback is the one route reached by a navigation from outside).

## What changes in the contract

The 2026-11-21 design listed "integrations written for one named service" as a non-goal. This design reverses that for one service, on purpose: the sign-in flow and the routing fields are particular to it. Everything else about Online stays generic.

Naming: this spec and the preset name the service. The agreed exception covers the Settings presets, their definition, the tests that pin it and the README and guide table. A spec is not on that list, so the photographer decides before this file is committed whether the exception stretches to it or the name is taken out here.

## Constraints

- Pillow stays the only runtime dependency. The flow needs `secrets`, `hashlib`, `base64` and `urllib` only.
- The local server stays loopback-only. Mutation routes keep their host and origin checks.
- No test contacts a network or the Keychain.
- Model-family names stay to those already in the tracked files.

## Approaches

1. **Connect to a model router** (chosen). The person signs in to the router and approves Lumen; Lumen receives a key tied to their own account and credit. No server of ours, no billing of ours, no photos through us. Cost to them: a second account with a brand they do not know and a checkout written for developers.
2. **A gateway run by the author.** One brand, pricing in photos not tokens. Cost to the author: payments, GST, refunds, support, uptime, abuse handling, and every preview passing through a server he is answerable for.
3. **A storefront only.** The author takes payment and mints each person a router key with a credit limit; Lumen still talks to the router directly. Not checked: whether the router's terms allow resale, and the author fronts the credit.
4. **Models on rented cards.** One tenant, and the same review model this Mac runs. Cold starts of tens of seconds before a large model loads, a serving stack to own, and still someone else's hardware.

## Design

### The Connect flow

Checked against the service's documentation on 2026-11-22: sign-in uses PKCE, a `localhost` callback is allowed on any port, no app registration is needed, and the form can be prefilled with a credit limit and an expiry that the person may change.

1. **Connect** in the Online setup posts to `/api/settings/connect/start`. The server makes a `code_verifier` and a `state` (both from `secrets`), keeps them in memory with a ten-minute life, and answers with the URL to open: `https://openrouter.ai/auth` with `callback_url`, `code_challenge`, `code_challenge_method=S256`, `key_label=Lumen`, `limit` and `state`.
2. The browser goes there. The person signs in, buys credit if they have none, and approves.
3. The service sends the browser to `GET /api/settings/connect/callback?code=...&state=...` on Lumen.
4. The server checks `state` against the one it holds (once only), then posts `code`, `code_verifier` and `code_challenge_method` to `https://openrouter.ai/api/v1/auth/keys`.
5. The returned key goes to `keychain.set_key("online", ...)`. The saved settings become: `online_url` the service's address, the two model names the current defaults, `ai_engine` unchanged (the person still chooses to switch).
6. The callback answers with a redirect to the Settings tab, which now reads "Connected" with a **Disconnect** button (deletes the key) and a link to the service's activity page.

Details that matter:

- The callback is a GET reached from another site, so the origin check cannot apply. `state` is the protection: unknown, used or expired state answers 400 and changes nothing.
- `callback_url` must say `localhost`, not `127.0.0.1` (only `localhost` is documented). If Lumen was opened at `127.0.0.1` the start route still builds the callback on `localhost` with the same port.
- A prefilled `limit` (suggest 10 USD) protects a newcomer from a runaway batch. It is a suggestion on the service's form, not something Lumen can enforce.
- The code never appears in a log line; errors from the exchange pass through `_masked`.

### Per-service request fields

`OmlxTagger._complete` today sends no `temperature` and no thinking switch on Online, because one service refuses them. Open-weight models need both. `SERVICE_PRESETS` entries gain optional fields that the Online engine applies when `online_url` matches the preset's address:

| Field | Meaning | Value for this preset |
|-------|---------|-----------------------|
| `temperature` | send `temperature: 0` | yes |
| `extra` | a dict merged into the request body | `{"provider": {"zdr": true, "data_collection": "deny"}}` |
| `reasoning_off` | a dict merged in to stop reasoning | to be settled in the comparison; the service documents one field for all its models |
| `fast_model`, `review_model` | defaults filled in by Connect | from the comparison |
| `connect` | this preset has the Connect flow | yes |

With `provider.zdr` true the service routes only to endpoints with a no-retention policy; `data_collection: "deny"` excludes providers that store or train on inputs. When no such endpoint serves the chosen model the request fails; Lumen shows "This model has no endpoint that keeps nothing. Choose another model in Settings." The exact error body is to be read during the build (the documentation does not give it).

The service's own agreement says its no-retention list reflects each provider's stated policy and is not a guarantee. The page and the guide say this in one plain sentence.

### Speed or cost

One select in the Online setup, shown only for a preset with `connect`: **Faster** or **Cheaper**. It adds `provider.sort` of `throughput` or `price` to `extra`. Default: Cheaper for batches is tempting, but one switch for all advice is simpler; default Faster, and the batch confirmation names the choice ("This sends N frames to Online (Faster). Continue?").

Batches also run more than one request at a time on Online. Local measurement found little gain from four at once because one Mac was the limit; a service has no such limit. A fixed 4 workers for the fast role on Online, 1 for review, behind one constant, raised only on evidence.

### Choosing the models

Run before any default is written into the preset. By hand, through Online with **Other**, on the photographer's own account:

- Frames: the samples under `docs/model-speed/` (the seabird day and the safari frames), so results sit beside the October numbers.
- Fast role candidates: `Qwen3-VL-8B`, `Qwen3-VL-30B-A3B`. Review role candidates: `Qwen3.8-27B`, `Qwen3-VL-235B-A22B`, and one from another open-weight family if the service has one with a no-retention endpoint.
- Tasks: tag (parses, names no species that is not there), burst pick (agrees with the photographer's pick), where to start (6 of 6 in the required JSON shape, a lift that is a lift), caption.
- Record: time per frame, tokens in and out, parse rate, and the photographer's judgement beside the Online service tried on 2026-11-21 and the local review model.
- Pass: fast role at least as good as the local 8B and under 2 s a frame; review role judged no worse than the local 27B on develop advice. Parity with the service tried on 2026-11-21 is the hope, not the bar: on one public vision benchmark the best open-weight model sat 29th of 70 on 2026-11-16.

Results go in a new table in `docs/GUIDE.md` under "Online services tried".

### What it should cost the person

An estimate, not a promise. A 1024 px preview with its prompt is about 3,000 tokens in and 200 out. At list prices seen on 2026-11-22 for a 30B-class open vision model (0.15 USD in, 0.60 USD out per million tokens) that is about 0.60 USD per 1,000 tag requests, so roughly 1 to 3 USD per 1,000 frames tagged, scanned and captioned. The router adds its own fee on credit purchases (not checked).

## Build order

1. **By hand, no code.** The photographer signs up, turns on no-retention routing in the account's privacy settings, and runs the comparison through **Other** with the address `https://openrouter.ai/api/v1`. The 4,000-token reasoning allowance already in `omlx.py` covers a model that thinks first.
2. **Preset and request fields.** The preset row, the optional fields, their tests, the README and guide rows.
3. **Connect.** The two routes, the in-memory state, the Settings buttons, a Node scenario with the exchange stubbed.
4. **Speed or cost, and parallel batches.**
5. Reword the product contract in `AGENTS.md` and update `docs/HANDOFF.md`.

## Later: a gateway

Build only when one of these is true: people are seen to stop at the router's sign-up or checkout; the author decides Lumen should earn money; the router's terms or prices change for the worse. The shape then: one address, the aliases `lumen-fast` and `lumen-review` so models change without a Lumen release, email sign-in, prepaid credit, token counts logged and request bodies never. The Connect flow above is written so a second `connect` preset can point at it.

## Later: hosted on rented cards

Build only when the privacy bar becomes "hardware only we rent". It plugs in behind the gateway as one more upstream, or directly as a Base address for the author's own use.

## Open questions

- Does the callback accept `127.0.0.1`, or only `localhost`?
- The error body when no no-retention endpoint exists for a model.
- The one field that turns reasoning off across the service's models.
- Whether the service's model list is small enough to show, or Connect should offer only the two defaults plus a typed name.
- The router's fee on credit, and whether its terms allow approach 3.
