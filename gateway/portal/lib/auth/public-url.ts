/**
 * Absolute URLs for the portal's own redirects.
 *
 * Behind a proxy the standalone server sees its bind address in `req.url`
 * (`https://0.0.0.0:3100/...`), which no browser can open. The configured
 * public origin wins; the request's origin serves only where none is set
 * (local development).
 */
export function publicUrl(path: string, baseUrl: string | null, requestUrl: string): URL {
  return new URL(path, baseUrl ?? requestUrl);
}
