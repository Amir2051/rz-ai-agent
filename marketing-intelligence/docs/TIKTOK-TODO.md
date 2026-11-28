# TikTok approval and live checks

- [ ] Approve Login Kit and Display API with `user.info.basic` and `video.list`. Set the exact HTTPS callback `/oauth/tiktok/callback` for the deployment host. Install the client key and secret in a mode-0600 local file pointed to by `MI_TIKTOK_CLIENT_JSON`.
- [ ] Approve `user.info.stats` for follower totals. Set `MI_TIKTOK_PROFILE_STATS=1` after scope approval and reconnect the account.
- [ ] Register and approve a separate TikTok API for Business application and obtain an advertiser grant with reporting access. Add that grant's connection flow and validate advertiser ownership plus the synchronous reporting API before displaying spend or performance.
- [ ] Obtain Content Posting API approval and review its publishing requirements before adding any write flow.
- [ ] Run consent, profile, videos, token refresh and disconnect against an approved sandbox account before submission.

Official references: [Display API](https://developers.tiktok.com/doc/display-api-get-started), [TikTok user information](https://developers.tiktok.com/doc/tiktok-api-v2-get-user-info), [OAuth token management](https://developers.tiktok.com/doc/oauth-user-access-token-management), [TikTok API for Business](https://business-api.tiktok.com/portal/docs?id=1835052398174274), and [App Review Guidelines](https://developers.tiktok.com/doc/app-review-guidelines).
