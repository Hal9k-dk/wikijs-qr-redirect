# Wiki.js QR redirect service

This service preserves the physical QR URL format (`qr.hal9k.dk/HQR123`) while
resolving each code to the page's **current** path in Wiki.js. It reads page
metadata and source through the Wiki.js API, generates an Nginx redirect map,
and refreshes the map periodically. It does not depend on the DokuWiki export
or the import-history sidecar.

The container uses host networking so it can reach Wiki.js at
`http://127.0.0.1:3000`. Nginx listens on `127.0.0.1:8081`; configure the host
reverse proxy for `qr.hal9k.dk` to send requests there.

## Configure and run

Create `.env` from `.env.example` and set:

- `WIKIJS_SITE_ID`: the Wiki.js site UUID.
- `WIKIJS_TOKEN`: a dedicated bearer token whose account can list pages and
  read page source for every QR-linked page. Keep the token out of Git.
- `WIKIJS_WRITE_TOKEN`: optional token for publishing the generated catalog;
  defaults to `WIKIJS_TOKEN`. Grant it permission to edit only the catalog page
  where possible.
- `WIKIJS_LOCALE`: the locale to scan.
- `QR_PREFIX`: the public Wiki.js URL prefix used for redirects.
- `QR_NOT_FOUND_URL`: destination for unknown codes.
- `QR_POLL_INTERVAL_SECONDS`: refresh interval (minimum 15 seconds).
- `QR_CATALOG_PATH`: existing Wiki.js page to keep updated with the current
  mapping. Defaults to `qr`; set it to an empty value to disable page updates.
- `QR_EXCLUDED_PATHS`: comma-separated additional page paths to omit from
  scanning. The catalog page is excluded automatically so its codes don't
  self-register.

Then build and start the container:

```sh
cp .env.example .env
# Edit .env and set the site UUID and API token.
docker compose up -d --build
```

The service writes `redirect-map.conf`, `qr-map.json`, and `mapping.html` in a
persistent Docker volume. It also updates the existing Wiki.js catalog page
(`qr` by default) with the current mapping. The catalog page must already exist;
an API or write-permission error leaves the previous local redirect map intact.
`https://qr.hal9k.dk/mapping.html` can also be proxied to the container for the
live code catalog. If a refresh fails, the Wiki.js catalog shows an alert while
retaining the last valid mapping; duplicate-code alerts include the conflicting
codes and page paths. Other failures are detailed in the container logs.

## Duplicate code handling

The service refuses to publish a new map if one HQR code is found on multiple
pages. It keeps the last valid map and logs the conflicting code and paths.
Resolve the duplicate in Wiki.js, or provide an explicit override file:

```json
{
  "HQR123": "equipment/some-page"
}
```

Edit `qr-overrides.json`; Compose mounts it read-only into the container. An
override is accepted only when the selected path is one of the pages that
contains the code.

## Refresh behavior

The first successful scan reads every page's current source. Later scans reuse
the small local cache for pages whose ID, path, and `updatedAt` have not
changed. Deleted pages are removed from the next map. An API error, unreadable
page, empty page listing, or unresolved duplicate leaves the last valid map
untouched. Nginx is reloaded only when the redirect map changes.

The API walker uses the paginated site tree to enumerate pages, then reads each
page by ID with `withContent=true`. The token must have permission to read the
source; the tree listing alone does not include page content.
