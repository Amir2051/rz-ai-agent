# Marketing integration data audit

Production OAuth grants are selected by workspace. Reports fetch from provider APIs and return only the fields each API supplies. Provider failure, an unconnected account, and a successful response with no rows are separate states.

| Integration | Previous fixture or limitation | Live coverage |
| --- | --- | --- |
| Google Analytics 4 | Offline connector and reporting samples existed beside production code | Analytics Data API historical sessions and views, plus a separate realtime report |
| Search Console | Synthetic MCP summary and offline connector samples | Search Analytics API clicks and impressions for connected verified sites |
| YouTube | No production fixture found | YouTube Analytics channel views and watch time. The existing integration does not expose per-video analytics. |
| HubSpot | No production fixture found | CRM API contacts and deals for the configured HubSpot portal |
| Facebook | Synthetic MCP summary and offline connector samples | Graph API Page follower count. Post insights and period-level trends are outside the existing Page connector's coverage. |
| TikTok | No production fixture found | Display API profile and public videos with available lifetime engagement metrics. Profile statistics need the additional approved scope. Ads and publishing are unavailable pending separate approval and implementation. |
| Other connector catalog entries | Offline fixture adapters | No live connector is advertised for these entries. |
| MCP | Synthetic previews and an empty production connection-list stub | Synthetic preview moved under tests. The production list now queries stored workspace connections with last successful sync metadata. |
| MIA and publishing workflows | Provider security fixtures exist only in tests | MIA uses selected provider reports as evidence. Campaigns and content drafts are workspace records. Publishing remains draft-only. |

Legacy fixture payloads and fixture MCP servers now live in `marketing-intelligence/tests/fixtures`. The existing protocol test scripts exercise those fixtures explicitly. No provider error path supplies estimated or fabricated analytics.
