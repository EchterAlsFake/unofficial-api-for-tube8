# 2.2.0 — 2026-12-24

- Read uploader IDs and types, views and rating percentages from the video grid. Resolve uploader links relative to the listing and keep thumbnail fallbacks.
- Use `await client.get_video(url, load_playback=False)` to defer stream resolution. The default call still loads playback. If you load `"html"` directly, request `await video.load_sources("playback")` before reading stream fields, or let `video.download()` resolve them.
- Requires `eaf-base-api>=5.1.0`.

# 2.1.0

- Connect a signed-in Tube8 session using a browser cookie jar or cookie mapping.
- Read Favorites, Watch History and subscribed performers and channels.
- Preserve amateur profiles as distinct subscription objects.
- Keep account cookies separate from public profile, video and download requests.

# 2.0.1 - 2026-11-25

- Remove preset cookies that asserted age or access status on new sessions.

# 2.0.0

Release 2.0.0

Update pagination handling, validation, and documentation.

Changes since 1.3.3:

```text
README.md        |  20 ++++++++++
 pyproject.toml   |   4 +-
 tube8_api/api.py | 110 ++++++++++++++++++++++++++++++++++++++++++++++++++-----
 3 files changed, 122 insertions(+), 12 deletions(-)
```

# Changelog

## 1.3.3 — 2026-10-27

- Stop mistaking subscriber totals for video counts, including on French channel pages.
- Reject empty User pages instead of accepting generic session metadata as a profile identity.
- Encode search queries correctly and preserve their literal special characters.
- Close CLI sessions and report failed downloads accurately.
- A working public User feed remains unverified; ordinary video, channel, pornstar and amateur routes were tested live.
- Use the published `eaf-base-api>=4.2.5` dependency.

