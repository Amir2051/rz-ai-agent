# MIA brief and artwork workspace

MIA now has a dedicated workspace. Briefs use the canonical objective IDs and
only Google Analytics, Search Console, and YouTube evidence. If the shared
brain is unavailable, the app labels the result as a report-only draft. It
does not claim that a model generated that result.

In the content calendar, the artwork editor can make a private square preview
and download it as PNG without contacting any external provider. Previews are
not persisted or posted automatically. The AI route sends a preset art prompt
only; it never sends the editable headline, draft caption, or report metrics.

Paid images are off by default. To enable them, use a dedicated OpenAI project
with a hard spend limit, then provide a server-only project key. Set
MI_IMAGE_OPENAI_ENABLED=1, MI_IMAGE_OPERATOR_IDS (authorized user IDs),
MI_IMAGE_OPENAI_KEY_FILE (absolute private 0600 file), and MI_IMAGE_BUDGET_DB
(absolute SQLite location in a private service-owned 0700 directory). The
request allowance MI_IMAGE_MONTHLY_REQUESTS defaults to 100 and is capped at
250. This does not replace a currency spending limit. Each confirmed request
counts once, with no automatic retries and no publish permissions.

This branch ports the MIA changes onto the tracked bridge base. It is not a
full copy of the production release: the existing production-only Meta Ads
reporting changes are outside this commit. Reconcile the release before
deploying this entire branch.
