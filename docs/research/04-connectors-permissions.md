# Connectors and permissions: what the source APIs allow

> Corrected 2026-12-26 after an independent source check. Remaining caveats: [papers/claim-audit.md](papers/claim-audit.md).

Checked 2026-12-26 against public documentation, terms and repositories. Nothing was tested against a live account. This is an engineering reading of the terms, not legal advice. **[Estimate]** marks our arithmetic and **[Inference]** marks our interpretation.

## 1. Conclusions

1. **Slack indexing is feasible only when the customer creates the app.** Slack classes an app installed in the org that created it as internal, and internal apps keep the full rate limits ([Slack distribution](https://docs.slack.dev/app-management/distribution/)). A single shared app that we distribute would be "unlisted", at 1 request a minute and 15 messages a request. That is about 139 days for 2M messages, against about 3 days for an internal app. **[Estimate]**
2. **Slack's terms may still catch us if we ever charge.** The commercial distribution clause covers freemium products, free apps that connect to a paid product, and giving customers an "Application template" ([Slack API Terms](https://slack.com/terms-of-service/api)). A paid cloud or enterprise tier would probably need an agreement with Slack. Get a written answer before launch.
3. **The Slack Marketplace is not a way around this for an index.** Its guidelines say not to store Slack data and to use zero-copy ([Marketplace guidelines](https://docs.slack.dev/slack-marketplace/slack-marketplace-app-guidelines-and-requirements/)).
4. **Google changes the rules on 1 February 2027.** Tools that "systematically retrieve user data for indexing, embedding, or querying by an AI model" must use Google's MCP servers or CLI. The exemption is a project that a Workspace administrator certifies as internal-use ([AI Tools Addendum](https://workspace.google.com/terms/ai-tools/)). A hosted, multi-customer product would not qualify. The addendum also has a 30-day limit that names vector embeddings; whether it reaches our embeddings is unresolved (section 2.5).
5. **Notion does not expose who can read a page.** We found no public endpoint that returns a page's readers. A shared Notion index therefore cannot mirror Notion permissions. Use live per-user access, or let an administrator assign an audience to selected page trees.
6. **GitHub and Linear are the cleanest sources.** Their permissions are readable and we found no term that bars a customer from indexing its own data.
7. **Some permission-sync code is open.** Onyx and current PipesHub charge for it. Omni and PipesHub v1.3.0 offer it under Apache-2.0. Evaluate those two before writing our own.
8. **Build GitHub, Linear and Slack first.** Slack ships in two modes: an index through a customer-created app, and live search. Drive is fourth, Notion fifth, Jira on demand.

## 2. Source by source

### 2.1 Comparison

| | Self-hosted auth | Backfill | Changes | Can we read ACLs? | Main restriction |
|---|---|---|---|---|---|
| Slack | Customer-created internal app from our manifest | `conversations.history` plus `conversations.replies` | Events over Socket Mode | Yes, by channel membership | API terms, app class |
| Linear | Customer OAuth app, app actor | GraphQL, ordered by `updatedAt` | Webhooks plus cursor poll | Yes: team, membership, issue shares | Private teams need explicit access |
| GitHub | Customer GitHub App from a manifest | REST or GraphQL, `git clone` for code | Webhooks plus `since` poll | Yes: repository collaborators | No automatic webhook redelivery |
| Notion | Internal connection, or per-user OAuth | Walk trees, then page as markdown | Webhooks, then refetch | **No** | No complete inventory, no page ACL |
| Drive/Docs | Customer Google Cloud project, service account or internal OAuth | `files.list` plus export | `changes.list` per user and shared drive | Yes | Addendum from 2027-02-01 |
| Jira | API token or OAuth 2.0 (3LO) app | JQL search | Webhooks plus `updated` JQL | Yes, but needs Jira admin | Complex schemes, personal-data reporting |

**[Inference]** The customer should own every app registration and credential. It keeps the app internal in Slack, qualifies for Google's exception, and means we never hold customer tokens. It also makes "just connects" a guided setup of a few minutes per source, not one click.

### 2.2 Slack

**Auth.** Ship an app manifest that the customer uses to create the app in their own workspace. A bot token reads only conversations the bot is in. A user token reads all public channels plus that user's private ones ([conversations.history](https://docs.slack.dev/reference/methods/conversations.history/)). Prefer the bot: administrators can see where it is present, and private channels stay out until someone invites it.

**Rate-limit classes**

| App class | History and replies | Real-time Search API | Slack MCP |
|---|---|---|---|
| Internal (installed in its own org) | Tier 3, 50+ requests/min, up to 999 or 1,000 messages | Yes | Yes |
| Marketplace | Same | Yes | Yes |
| Unlisted (any other workspace) | 1 request/min, 15 messages | No | No |

Sources: [distribution](https://docs.slack.dev/app-management/distribution/), [2025 change](https://docs.slack.dev/changelog/2025/05/29/rate-limit-changes-for-non-marketplace-apps/). The change took effect on 29 May 2025. Slack says "Internal customer-built applications are not impacted". Slack recommends no more than 200 messages per request, although more is accepted.

**Backfill for 200 people and 2M messages [Estimate]**

Assumptions: 40% of messages are thread replies, in 200,000 threads. History returns only the thread parent, so each thread needs at least one `replies` call. The two methods have separate limits and can run in parallel, so the slower one sets the total.

| Case | History | Replies | Total |
|---|---:|---:|---:|
| Internal app, 200 per page | 2 hours | 67 hours | **about 2.8 days** |
| Internal app, 400,000 threads | 2 hours | 133 hours | about 5.6 days |
| Theoretical floor, no threads, 999 per page | 40 minutes | none | 40 minutes |
| Marketplace app | same as internal | same | about 2.8 days, but storage conflicts with the guidelines |
| Unlisted app | 56 days | 139 days or more | **about 139 days** |
| Real-time Search | none | none | No backfill, and no index allowed for third-party providers |
| Slack export file | local parsing | included | Probably hours; export preparation time not verified |

Thread count matters far more than message count. Load the last 90 days first so the product is useful within hours, then work backwards.

**Export as a backfill route.** Workspace owners and administrators can export public channels as JSON on every plan. Private channels and DMs need Business+ or Enterprise and an application to Slack ([export help](https://slack.com/help/articles/201658943-Export-your-workspace-data)). An "import a Slack export" option avoids API limits. The importer must still fetch current membership before serving private content.

**Incremental sync.** Socket Mode needs no public URL, which suits self-hosting, but such apps cannot be listed in the Marketplace ([Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)). Edits and deletes arrive as `message_changed` and `message_deleted` events. Event delivery is best-effort, by default drops events more than two hours late, and has a cap of 30,000 an hour per workspace. HTTP delivery retries three times, and an optional setting adds hourly retries for 24 hours ([Events API](https://docs.slack.dev/apis/events-api/)).

**Gap to design for.** A time cursor misses replies to old threads, edits and deletes. Rescan history regularly: 1.2M top-level messages take about 2 hours. Compare each parent's reply count and latest reply. An edited reply whose event was lost still needs a full thread rescan. **[Inference]**

**Permissions.** The channel is the ACL. Read `conversations.members` (Tier 4, 100+ requests/min) and follow join and leave events. Three traps:

- "Public channel" does not mean every account. Guests see only channels they belong to.
- Slack Connect channels include people from other companies.
- DMs should be excluded by default.

**Terms** ([API Terms](https://slack.com/terms-of-service/api), effective 10 October 2025; [Developer Policy](https://docs.slack.dev/developer-policy/)):

- An app offered to others may not train a large language model on API data, or bulk export message and file data without an additional agreement. This clause is **not** limited to commercial apps.
- Commercial distribution needs a Marketplace or partner agreement. It is waived only where the app and connected products were made for a single third party.
- APIs may not be used to "replicate or compete with the Services". Slack sells its own enterprise search.
- The Discovery API is for security and compliance only, so it is not available to us.
- Using retrieved data as context for a model is not banned. Training is.

**[Inference]** The strongest position is that the customer is the developer: they create the app, run the software and keep the data. A free project with no paid product is then a reasonable reading of "internal". It is not confirmed, because we also supply the template. Slack may terminate access without notice.

**Real-time Search API.** It is generally available to internal and Marketplace apps. It searches as the user, so Slack enforces permissions. Limits are 10+ requests/min for most workspaces, 10 requests/min per user, unspecified daily user limits, and 20 results per page ([method](https://docs.slack.dev/reference/methods/assistant.search.context/)). Outside the Slack client, each user must authorise. Guests cannot use it. The guide says "You must not store or copy any of the data retrieved from this API" ([guide](https://docs.slack.dev/apis/web-api/real-time-search-api/)). Results must therefore never feed the index, memory or cached summaries.

### 2.3 Linear

- **Auth:** a customer-owned OAuth app using client credentials. The token lasts 30 days and covers **public teams only**; team access can be changed on the app's page ([OAuth](https://linear.app/developers/oauth-2-0-authentication)).
- **Limits:** 5,000 requests and 2M complexity points an hour for OAuth, 2,500 requests for an API key, 10,000 points a query. Business plans get 2x and Enterprise 5x ([limits](https://linear.app/developers/rate-limiting)).
- **Backfill:** 50 issues with ten comments each cost roughly 900 points, so about 100,000 issues an hour. A 200-person company should finish within an hour. **[Estimate]**
- **Changes:** webhooks send create, update and remove. Failures are retried after 1 minute, 1 hour and 6 hours, then the webhook may be disabled ([webhooks](https://linear.app/developers/webhooks)). Configure the webhook on the OAuth app so we do not need the `admin` scope. `allPublicTeams` excludes private teams. The schema's list of webhook types has no team-membership type, so poll memberships. Run an hourly poll on `updatedAt` for repair; Linear discourages polling as the main method.
- **Permissions:** teams are `public`, `private` or `restricted`, where restricted teams inherit from a parent ([schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql)). Enterprise plans can also share a single issue outside its team, exposed as `sharedAccess`. A project can span public and private teams.
- **File links:** uploaded files are authorised at workspace level, not by private team ([private teams](https://linear.app/docs/private-teams)). Do not index attachments under an assumed team ACL without saying so.
- **Terms:** Linear may limit or suspend API access ([terms](https://linear.app/terms)). We found no ban on indexing or model use. The AI addendum was not reviewed.

### 2.4 GitHub

- **Auth:** the [manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest) registers a customer-owned GitHub App with permissions, events and webhook URL already set. This is the best setup experience of the six.
- **Limits:** 5,000 requests an hour per installation. Above 20 repositories or 20 users it grows by 50 for each, up to 12,500; Enterprise Cloud gets 15,000. A secondary limit is 900 points a minute ([limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)).
- **Backfill:** at 100 records a page, 100,000 issues and PRs plus 500,000 comments take about 6,000 requests, under an hour. Reviews for 60,000 PRs add about 5 hours. Clone code with git. **[Estimate]**
- **Changes:** webhooks for issues, comments, pull requests, repositories, teams and membership. GitHub does **not** redeliver failures automatically, but failed deliveries can be listed and requested again ([docs](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)). Payloads over 25 MB are dropped. Add a `since` poll and a periodic ID sweep for deletes.
- **Permissions:** the ACL is the repository. The [collaborators endpoint](https://docs.github.com/en/rest/collaborators/collaborators) returns effective readers: direct, team, organisation default, owners and outside collaborators. That spares us from expanding teams ourselves.
- **Terms:** the [API terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service) prohibit excessive use, spam and selling personal information. We found no bar on a customer indexing its own private repositories.

### 2.5 Google Drive and Docs

**Auth.** The customer creates a Cloud project in its own organisation, with internal OAuth or a service account with domain-wide delegation. `drive.readonly` is a restricted scope. A shared external app needs verification and a security assessment at least every 12 months. Internal use and domain-wide installation are exempt ([verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification)).

**Limits.** 1,000,000 quota units a minute per project and 325,000 per user. A list costs 100, an export or download 200, a metadata read 5 ([Drive quotas](https://developers.google.com/workspace/drive/api/guides/limits)). Exporting 100,000 documents would take about an hour at one user's limit; plan for several. **[Estimate]** Exports are capped at 10 MB ([export](https://developers.google.com/workspace/drive/api/guides/manage-downloads)). From 1 April 2027, projects on the higher paid tier are billed above a daily free allowance; standard-tier projects are throttled, not billed.

**Changes.** Each user and each shared drive has its own change log, and both must be followed. An entry cannot distinguish deletion from loss of access. Permission changes in a shared drive produce an entry for each affected descendant ([change logs](https://developers.google.com/workspace/drive/api/guides/about-changes)). Push channels need HTTPS and expire after at most 7 days for `changes` ([push](https://developers.google.com/workspace/drive/api/guides/push)). Polling `changes.list` is simpler and enough.

**Permissions.** Entries can be a user, group, domain or anyone. For My Drive, `files.permissions` is present only if the caller can share the file. For shared drives, call `permissions.list` ([file resource](https://developers.google.com/workspace/drive/api/reference/rest/v3/files)). Groups need the Admin Directory API, including nested groups. A file open to "anyone with the link" should not automatically become searchable by everyone; check `allowFileDiscovery`.

**The 2027 addendum** ([text](https://workspace.google.com/terms/ai-tools/), last modified 21 December 2026):

- Indexing or embedding tools must use Google's MCP or CLI, unless certified internal-use.
- Certification needs a Workspace super administrator, a project in the customer's organisation, no external OAuth client, and an attestation that no third party uses the project to access Workspace data ([requirements](https://developers.google.com/workspace/guides/quota-dashboard)).
- The exemption is written only against the MCP rule. The other clauses appear to apply regardless. **[Inference]**
- "Google Technical Information", which includes "vector embeddings, memory indexes … organizational graphs", may not be kept for more than 30 days when retrieved or accessed by an AI agent, harness or model.
- Data may not be retained after the tool is disconnected. It may not be used for training, fine-tuning or building evaluation datasets.

The 30-day clause is ambiguous. The definition says technical information "does not include any user data", so embeddings of customer documents may fall outside it. Until counsel confirms, give Drive-derived records a configurable expiry, and make disconnect delete everything. Never use customer Drive content in evaluation sets.

Google's [API terms](https://developers.google.com/terms) also ban permanent copies "unless expressly permitted by the content owner". Record the customer's permission at setup.

### 2.6 Notion

- **Auth:** an [internal connection](https://developers.notion.com/guides/connections-and-tokens/internal-connections.md) is a separate bot that sees only pages shared with it and their children. Per-user OAuth sees what that user granted.
- **Limits:** 600 requests a minute on Business and Enterprise, 180 on other plans. Data source queries are limited to about 3 a second ([limits](https://developers.notion.com/reference/request-limits)).
- **Backfill:** 20,000 pages at two calls each take about 70 minutes on Business, or 3.7 hours on other plans. **[Estimate]** Use the [markdown endpoint](https://developers.notion.com/reference/retrieve-page-markdown.md), which truncates near 20,000 blocks. Search "can't provide a complete inventory" ([docs](https://developers.notion.com/reference/search-optimizations-and-limitations.md)), so walk down from the shared roots.
- **Changes:** webhooks are signals; refetch the page. Notion aims for at-most-once delivery, up to 8 retries over 24 hours, and events can arrive out of order ([delivery](https://developers.notion.com/reference/webhooks-events-delivery)).
- **Permissions:** `page.permissions_updated` is opt-in and "doesn't say what changed or who gained or lost access". The Admin API lists groups and members, but we found nothing that maps them to pages.
- **Terms:** the [Developer Terms](https://notion.notion.site/Developer-Terms-ba4131408d0844e08330da2cbb225c20) (2 April 2026) prohibit scraping or "other data extraction methods", training non-personalised models, competing products, and soliciting users' tokens. They govern integrations made for third parties. A customer's own internal connection appears to fall under its main agreement instead, but we did not verify that.

Two safe choices: live search through Notion MCP as the user, or an administrator selects page trees and states who may read each. Label the second "audience set by your administrator", not "Notion permissions".

### 2.7 Jira Cloud

- **Limits:** OAuth apps share 65,000 points an hour by default, plus 100 GET requests a second per endpoint on paid plans. API tokens are exempt from the points quota ([limits](https://developer.atlassian.com/cloud/jira/platform/rate-limiting/)). 100,000 issues should load in a few hours. **[Estimate]**
- **Changes:** OAuth webhooks expire after 30 days and are limited to five per app per user per site. Failures are retried up to five times ([webhooks](https://developer.atlassian.com/cloud/jira/platform/webhooks/)). Repair with JQL on `updated`; search may lag recent changes.
- **Permissions:** access combines project permission schemes, roles, groups and issue security levels. A [bulk check](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-permissions/) tests one user against up to 1,000 issues, but checking other users needs global Jira admin.
- **Terms:** apps that store personal data must report account IDs, by default on a 7-day cycle ([privacy guide](https://developer.atlassian.com/cloud/jira/platform/user-privacy-developer-guide/)). Whether this binds a customer's own token-based script was not verified. The [developer terms](https://developer.atlassian.com/platform/marketplace/atlassian-developer-terms/) also bar competing products.

## 3. Official MCP servers: live search instead of an index

| Server | Access | Notes |
|---|---|---|
| [Slack](https://docs.slack.dev/ai/slack-mcp-server/) | User OAuth, internal or Marketplace app | Search, channels and threads. Same limits as the API |
| [Linear](https://linear.app/docs/mcp) | OAuth or API key | Has a read-only endpoint |
| [GitHub](https://github.com/github/github-mcp-server) | Hosted, or self-hosted under MIT | Has a read-only mode |
| [Notion](https://developers.notion.com/guides/mcp/overview.md) | User OAuth; workspace tokens on Business and Enterprise | Can also search connected apps where the plan includes AI search |
| [Google Drive](https://developers.google.com/workspace/drive/api/guides/configure-mcp-server) | OAuth or service account | 5,000 requests a day per project on the free tier |
| [Atlassian](https://support.atlassian.com/atlassian-ai-gateway/docs/get-started-with-the-atlassian-remote-mcp-server/) | OAuth, optional API token | Unified search consumes Rovo credits. Version 1 moves to v2 tools on 1 March 2027 |

**Live access is the better choice when** permissions cannot be mirrored (Notion), storage is barred (Slack search results), content is very sensitive, the question concerns current state, or a team wants value on day one.

**Live access cannot:**

- rank results across sources, or link a Slack thread to its Linear issue and pull request in advance;
- build and maintain facts, summaries, decisions or a history of what was true when;
- run for a background agent with no user, except where service tokens exist;
- give steady speed, since it depends on the slowest source and its limits;
- show what was missed, because each vendor's search is opaque;
- avoid setup: most need every user to authorise every source.

Drive MCP is also unsuitable for a large backfill. At 5,000 calls a day, 100,000 files take at least 20 days. **[Estimate]**

**Recommendation:** support both behind one query interface. Mark every result `indexed` or `live`. Live results marked `no_store` must not reach the index, memory, logs or evaluation data.

## 4. Existing connector code

Licences were read from LICENSE files or package metadata at each repository's head on 2026-12-26. Quality judgements come from reading code structure, not from running it.

| Project | Licence of connector code | Permission support | Verdict |
|---|---|---|---|
| [Onyx](https://github.com/onyx-dot-app/onyx/blob/main/LICENSE) | MIT outside `ee` directories | Broad, but in `backend/ee/onyx/external_permissions` under a [paid production licence](https://github.com/onyx-dot-app/onyx/blob/main/backend/ee/LICENSE). No Notion permission sync found | **Best reference.** All six content connectors, very active, checkpointed. Large files (Slack 2,618 lines, Drive 3,383). Copy MIT parts with the notice; do not copy `ee` |
| [PipesHub](https://github.com/pipeshub-ai/pipeshub-ai/blob/main/LICENSE) | Apache-2.0 outside enterprise files | Broad, but in `backend/python/app/ee/permission_sync` under an enterprise licence | Very active. Open connectors import the enterprise modules, so they are hard to lift out |
| [Airweave](https://github.com/airweave-ai/airweave/blob/main/LICENSE) | MIT | Framework exists; found ACLs for SharePoint, none in our six sources | Readable. Last commit on main was 2026-06-05. Slack uses live search, not indexing |
| [dlt verified sources](https://github.com/dlt-hub/verified-sources/blob/master/LICENSE.txt) | Apache-2.0 | None seen | Clean, small Slack, GitHub, Notion and Jira loaders. No dedicated Linear or Drive source in the listing |
| [LlamaIndex readers](https://github.com/run-llama/llama_index) | MIT | None in Slack, Linear, Notion or Jira readers | Thin one-shot loaders (Linear is 71 lines). No deletes or sync state. Examples only |
| [Unstructured ingest](https://github.com/Unstructured-IO/unstructured-ingest/blob/main/LICENSE.md) | Apache-2.0 | Not assessed | Useful for Drive, Jira, Notion and file parsing |
| [Airbyte](https://github.com/airbytehq/airbyte/blob/master/LICENSE) | **Elastic License 2.0** for all six, per each connector's `metadata.yaml` | Drive has a permissions reader | Mature, but not open source by the OSI definition. Do not bundle |
| [Nango](https://github.com/NangoHQ/nango/blob/master/LICENSE) | **Elastic License 2.0** | Not assessed | Good OAuth handling. Do not bundle. The separate integration-templates repository was not reachable |
| [Elastic connectors](https://github.com/elastic/connectors/blob/main/LICENSE) | **Elastic License 2.0** | Not assessed | Do not bundle |

Elastic License 2.0 forbids offering the software as a managed service. It would restrict our users and any future cloud.

**Recommendation:** write a small connector framework and our own ACL code. Use official SDKs. Port specific MIT or Apache pieces, such as Slack text clean-up and Drive conversion, keeping notices. Have the people writing our permission code work from vendor documentation, not the Onyx or PipesHub `ee` source.

## 5. Permission model

### 5.1 Index time or query time

| | ACL stored in the index | Check at query time |
|---|---|---|
| Speed | Fast; filters before ranking | Adds a call or more per result |
| Recall | Good | Poor if most top results are then removed |
| Staleness | Until the next sync | Close to none |
| Source outage | Still works, with ageing ACLs | Cannot answer for that source |
| Works for | Slack, GitHub, Linear, Drive | Drive by impersonating the user, Jira bulk check, Notion as the user |

**Use both.** Filter by stored ACL before ranking, then recheck the final 20 or so results against current local state. For sensitive containers, also ask the source. OpenFGA describes the same trade-off and prefers a local index plus a final check when a user can reach many objects ([OpenFGA](https://openfga.dev/docs/interacting/search-with-permissions)). SpiceDB suggests listing accessible resources only for small sets, for example under 10,000 ([SpiceDB](https://authzed.com/docs/spicedb/modeling/protecting-a-list-endpoint)).

Start with Postgres tables, not a separate authorisation server. These sources need only users, groups, containers and a few per-item exceptions. OpenFGA and SpiceDB are both Apache-2.0 if that stops being true.

### 5.2 Groups and identity

- Store the ACL on the **container**: channel, repository, team or drive. Add item-level rules only where the source has them, such as Drive files or shared Linear issues. One membership change is then one row, not a re-index of thousands of chunks.
- Expand nested groups into a `principal_closure` table. Limit depth and handle cycles.
- Map source accounts to a person only through a verified email or an administrator's decision. Never match on display name. An unmapped account gets no access.
- Reject a partial membership list. Applying one would silently remove people, or keep the wrong ones.

### 5.3 Revocation delay

| Path | Target |
|---|---|
| Event received (Slack leave, GitHub membership) | under 1 minute |
| Membership poll | 5 minutes |
| Full ACL reconciliation | hourly for restricted content, daily for the rest |
| User disabled in the identity provider | next request |

These are proposed targets, not measurements. For comparison, Onyx defaults to 5 minutes for Slack, GitHub and Drive group sync, and 30 minutes for Jira ([config](https://github.com/onyx-dot-app/onyx/blob/main/backend/ee/onyx/configs/app_configs.py)). Publish the real delay per source in the product. An answer already given to an agent cannot be recalled.

### 5.4 Failure behaviour

- Unknown ACL, unmapped user or failed check: **deny**.
- ACL older than its limit (proposed: 1 hour restricted, 24 hours otherwise): hide that content and say the source is stale.
- Source outage: do not treat missing items as deleted, and do not widen access.
- Apply restrictions before grants, and commit content and ACL together. New content is invisible until its ACL exists.
- Agents always act for a named user or a service identity with its own grants. An agent must not inherit the indexer's access.
- Tell the caller that coverage was incomplete, but never hint at hidden titles, counts or names.

### 5.5 Derived data

A summary built from several documents can reveal all of them.

**Rule: a reader may see a derived item only if they may read every source used to produce it.** That is the intersection of the source ACLs, never the union.

1. Record every input in `derived_from`, including inputs that shaped the result but were not cited.
2. Check those inputs at read time, so a revocation reaches derived data without a rebuild.
3. Generate stored summaries within one ACL boundary, such as a channel or repository. Combine across boundaries only when answering a specific user.
4. If the same fact has independent evidence, store each supporting set separately. A reader needs one complete set, not all of them.
5. When a source is edited or deleted, mark dependents stale and hide them until rebuilt.
6. Key caches by the user's effective access and the ACL version, never by query text alone.
7. Entity names, relation edges, embeddings and autocomplete are derived data too.

## 6. Ingestion design

### 6.1 The simplest reliable loop

Polling is the source of truth, and webhooks only make it faster. Slack is the exception: events are primary there, because its history cursor cannot show edits or deletes.

1. **Discover** containers and the capabilities of the credential. Show the administrator what is and is not visible.
2. **Start capturing changes** before backfill begins, so nothing falls in between.
3. **Backfill** newest first, saving a checkpoint with each committed page.
4. **Apply changes** from events or cursor polls. Treat an event as "refetch this ID". Overlap cursors by a few minutes.
5. **Reconcile** IDs, ACLs and deletes on a schedule.

Use one Postgres database for records, checkpoints and the job queue. Workers are idempotent: upsert on `(connection_id, source_type, source_id)`, and ignore a version older than the stored one. Keep one rate limiter per connection and API method, obey `Retry-After`, and reserve some budget for live changes during backfill. Kafka, Temporal and a separate graph database are not needed at this scale.

Webhooks for GitHub, Linear, Notion and Jira need a public HTTPS address. Many self-hosted installs will not have one, so each of those must work by polling alone.

### 6.2 Connector interface

```python
class Connector(Protocol):
    def capabilities(self) -> Capabilities: ...
        # storage: "index" | "live_only"; acl: "mirrored" | "admin_assigned" | "live_check"
        # emits_deletes, needs_public_url, max_retention
    async def validate(self) -> list[Finding]: ...
    def containers(self) -> AsyncIterator[Container]: ...
    def backfill(self, container: Ref, checkpoint: Json | None) -> AsyncIterator[Page]: ...
    def changes(self, cursor: Json | None) -> AsyncIterator[Page]: ...
    async def fetch(self, refs: list[Ref]) -> list[Record | Tombstone]: ...
    def acls(self, scope: Ref | None) -> AsyncIterator[AclSnapshot]: ...
    def principals(self) -> AsyncIterator[PrincipalSnapshot]: ...
    def list_ids(self, container: Ref) -> AsyncIterator[IdPage]: ...   # delete sweep

    # Optional
    def parse_event(self, headers: Mapping, body: bytes) -> list[ChangeHint]: ...
    async def check_access(self, user: Ref, refs: list[Ref]) -> dict[Ref, Decision]: ...
    async def live_search(self, user: Ref, query: str) -> list[LiveResult]: ...

@dataclass
class Page:
    records: list[Record]
    tombstones: list[Tombstone]
    next_checkpoint: Json      # saved in the same transaction as the page
    complete: bool             # False means absence proves nothing
```

A connector returns data. It never writes to the database, sleeps on rate limits or decides visibility.

### 6.3 Canonical records

Every record has: `id`, `connection_id`, `source_type`, `source_id`, `url`, `created_at`, `updated_at`, `observed_at`, `content_hash`, `raw` (optional) and `schema_version`.

| Record | Additional fields |
|---|---|
| `container` | `kind` (channel, repo, team, drive, page_tree, project), `parent_id`, `name`, `acl_id`, `archived` |
| `document` | `container_id`, `kind` (doc, page, issue, pull_request, file), `title`, `body`, `mime_type`, `author_id`, `status`, `properties`, `acl_id` if not inherited |
| `thread` | `container_id`, `root_id`, `subject_id`, `last_activity_at`, `message_count` |
| `message` | `container_id`, `thread_id`, `author_id`, `body`, `sent_at`, `edited_at`, `kind` (chat, comment, review) |
| `person` | `display_name`, `verified_emails`, `source_accounts[]`, `kind` (human, bot, guest), `active` |
| `relation` | `from_id`, `type` (replies_to, mentions, links_to, implements, closes, child_of, duplicates), `to_id` or `unresolved_ref`, `origin` (source, parsed, model), `evidence_ids`, `confidence` |
| `principal` | `kind` (user, group, domain, everyone), `source_id`, `person_id` |
| `membership` | `group_id`, `member_id`, `observed_at`, `valid_to` |
| `acl` | `mode` (restricted, workspace_members, admin_assigned), `grants[]`, `denies[]`, `inherits_from`, `version`, `observed_at`, `complete` |
| `version` | `record_id`, `version_key` (source revision or edit time), `body`, `valid_from`, `valid_to` |
| `tombstone` | `record_id`, `reason` (deleted, access_lost, moved, retention, disconnected), `detected_by`, `observed_at` |
| `derived` | `kind`, `body`, `evidence_sets[]`, `generator`, `generated_at`, `stale`, `expires_at` |

Rules:

- `workspace_members` excludes guests unless the source says otherwise.
- A relation needs access to its evidence **and** both ends. Otherwise omit it.
- A tombstone removes body, chunks, embeddings and old versions from serving at once. Physical deletion follows policy. `access_lost` and `deleted` stay distinct because Drive cannot always tell them apart.
- Keeping old versions helps answer "what did we decide then", but it also retains text people chose to edit or delete. Default Slack to no old versions.
- Disconnecting a source deletes its records, derived items, caches and credentials. Slack's policy requires deletion within 14 business days of removal.

## 7. What to build first

| Order | Connector | Why | Ready when |
|---|---|---|---|
| 1 | **GitHub** | Best setup flow, generous limits, one call gives effective readers | A removed collaborator loses access within target, and missed webhooks are repaired |
| 2 | **Linear** | Small API, fast backfill, tests private teams and item-level sharing | Private, restricted and shared issues match Linear for a set of test users |
| 3 | **Slack** | Holds the discussions behind the work, and tests events, threads, deletes and scale | A manifest-built app loads 90 days in hours, deletions disappear, and private channels never leak |

Together they answer the question that justifies the product: what was discussed, what was planned and what shipped. They also link through IDs and URLs without a model.

- **Before writing Slack code:** ask Slack in writing whether a customer-created app from an open-source manifest is internal, and whether that changes if we sell hosting or support. Ship the live mode as a fallback.
- **Fourth, Drive:** wait for legal advice on the addendum. Support only customer-owned internal projects at first.
- **Fifth, Notion:** offer live search early, then administrator-assigned page trees.
- **Gap to accept:** the first three contain few long-form documents. If design partners keep decisions in Notion or Docs, bring Notion live search forward.

**Release gate for every connector:** compare our visible set with the source for an ordinary member, a private member, a guest and a removed user. Then kill the worker mid-page, replay events, drop events, and fail the ACL call. Any leak blocks release.

## 8. Not verified

- **Live behaviour:** real throughput, burst limits, event delivery during Socket Mode disconnection, and setup time.
- **Backfill inputs:** the 40% reply share and 200,000 threads are assumptions. Ask a design partner for real counts.
- **Slack:** how it treats open-source manifests, the daily user limits on Real-time Search, and export preparation time. We read the regional English copy of the terms. Its pages differ on small points, such as 999 or 1,000 messages a request.
- **Google:** whether the 30-day clause covers embeddings of customer content, whether the internal-use exception lifts anything beyond the MCP rule, and how enforcement detects indexing.
- **Notion:** the main customer agreement was not read. The absence of a page ACL endpoint is based on the public API index.
- **Linear:** the AI addendum was not read.
- **Jira:** whether personal-data reporting applies to customer-run scripts, and exact search page sizes. The current acceptable use policy was not reviewed for AI clauses.
- **Customer contracts:** negotiated agreements can override the public terms for any source.
- **Repository review:** a static sample of large codebases. "None found" does not prove absence.
