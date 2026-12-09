# Shared MIA brain integration

## Flow

The authenticated `POST /v1/workspaces/{workspace}/channel-brief` route remains the entry point for the Marketing Intelligence UI. It verifies workspace access, fetches the existing authorized provider reports, and sends only aggregate evidence to:

`https://mia-marketing.safenestt.com/v1/internal/marketing-brief`

The workspace UUID accompanies the request for service-side audit logging. The MIA endpoint excludes it from the model prompt. The request does not include the user's email, provider account IDs, account names, or credentials.

## Runtime configuration

Set these values in the Marketing Intelligence service environment:

- `MI_INFERENCE_PROVIDER=mia-brain`
- `MI_BRAIN_TOKEN_FILE=/absolute/path/to/mia-brain-service.token`

The token file must be a regular file, owned by the service user, with mode `0600`. It contains the 64-character service key shared with the MIA Marketing Studio backend. The connector rejects symlinks and insecure file permissions.

## Failure and execution behavior

When `MI_INFERENCE_PROVIDER=mia-brain`, Marketing Intelligence calls only the fixed MIA HTTPS endpoint. A network, authentication, validation, or upstream model error returns an unavailable response; it does not fall back to local Ollama or another provider.

MIA returns a structured draft with `requires_review=true` and `external_execution=false`. Marketing Intelligence continues to render it for human review. This bridge does not publish ads, post social content, send messages, spend money, or execute workflows.

Other existing inference modes remain unchanged for development and controlled testing. Production should select `mia-brain` explicitly through the service environment.
