# XMCP bookmark-capable setup — operator dependencies

## Required app capabilities

The X app used by XMCP must support both:

- **OAuth1 user context** for the existing timeline/search/post/DM tools
- **OAuth2 Authorization Code with PKCE** for bookmark lookup

## Required callback URL

Register this exact callback URL in the X Developer Console (OAuth2 exact match):

```text
http://127.0.0.1:8976/oauth/callback
```

## Required OAuth2 scopes for bookmarks

```text
bookmark.read,tweet.read,users.read,offline.access
```

## Required env keys in the repo `.env`

```text
X_OAUTH_CONSUMER_KEY
X_OAUTH_CONSUMER_SECRET
X_BEARER_TOKEN
CLIENT_ID
CLIENT_SECRET
```

## Enable bookmark tools in the allowlist

```text
getUsersBookmarks,getUsersBookmarkFolders,getUsersBookmarksByFolderId
```

## Bootstrap OAuth2 token once

```bash
cd /home/jackyujieyang/xmcp
source .venv/bin/activate
python generate_authtoken.py
```

This stores:

```text
X_OAUTH2_ACCESS_TOKEN
X_OAUTH2_REFRESH_TOKEN
X_OAUTH2_TOKEN_TYPE
X_OAUTH2_EXPIRES_AT
```

## Spark notes

- XMCP stays on `127.0.0.1:8010`
- Do not move it to `8000`
- Restart **XMCP only** after config/code changes; do not restart `hermes-gateway-satori-hermes.service` inside the live Discord turn
