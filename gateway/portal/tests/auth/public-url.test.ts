import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { publicUrl } from "../../lib/auth/public-url";

const BOUND = "https://0.0.0.0:3100/auth/callback?code=c&state=s";

test("redirects use the public origin, never the server's bind address", () => {
  assert.equal(publicUrl("/", "https://portal.example", BOUND).href, "https://portal.example/");
  assert.equal(
    publicUrl("/sign-in?error=session_expired", "https://portal.example", BOUND).href,
    "https://portal.example/sign-in?error=session_expired",
  );
});

test("without a configured origin the request's own origin is used", () => {
  assert.equal(publicUrl("/returns", null, "http://localhost:3100/auth/callback?code=c").href, "http://localhost:3100/returns");
});

test("no sign-in route builds a redirect from the request URL directly", () => {
  const root = join(process.cwd(), "app", "auth");
  const routes = readdirSync(root, { recursive: true, encoding: "utf8" }).filter((file) => file.endsWith("route.ts"));
  assert.ok(routes.length >= 3);
  for (const file of routes) {
    assert.doesNotMatch(readFileSync(join(root, file), "utf8"), /new URL\([^;]*req\.url/, file);
  }
});
