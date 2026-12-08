"""Start the real MCP transport with disposable test dependencies on loopback."""
import os

import uvicorn

from tests.test_live_mcp import RuntimeFixture


if __name__ == '__main__':
    with RuntimeFixture(os.environ['MI_INSPECTOR_FIXTURE_TOKEN']).patched() as app:
        uvicorn.run(app, host='127.0.0.1', port=8778, access_log=False)
