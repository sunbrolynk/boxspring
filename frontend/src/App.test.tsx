import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, expect, it, vi } from "vitest";

import { App } from "./App";

type Answers = Record<string, Response>;

const UNAUTHENTICATED = "sign in, or send a valid API token as a Bearer token";
const DATABASE_BUSY = {
  detail: "the database is busy or unavailable; try again",
  code: "DATABASE_BUSY",
};

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function serve(answers: Answers) {
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      const found = answers[new URL(request.url).pathname];
      return Promise.resolve(found ?? json(404, { detail: "Not Found" }));
    }),
  );
}

async function shows(text: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { container } = render(
    <QueryClientProvider client={client}>
      <App />
    </QueryClientProvider>,
  );
  expect(await screen.findByText(text)).toHaveProperty("role", "status");
  const results = await axe.run(container);
  expect(results.violations).toEqual([]);
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

it("says setup is needed before any account exists", async () => {
  window.history.replaceState(null, "", "/setup");
  serve({ "/api/setup": json(200, { needed: true }) });
  await shows("Setup needed");
});

it("says signed out when the session is refused", async () => {
  window.history.replaceState(null, "", "/login");
  serve({
    "/api/setup": json(200, { needed: false }),
    "/api/session": json(401, { detail: UNAUTHENTICATED, code: "UNAUTHENTICATED" }),
  });
  await shows("Signed out");
});

it("names the signed-in account", async () => {
  serve({
    "/api/setup": json(200, { needed: false }),
    "/api/session": json(200, { user_id: 1, username: "reader", kind: "session", scope: "admin" }),
  });
  await shows("Signed in as reader");
});

it("names the code of a refusal it cannot read past", async () => {
  serve({ "/api/setup": json(503, DATABASE_BUSY) });
  await shows("The server did not answer as expected (DATABASE_BUSY)");
});

it("names the code when only the session check fails", async () => {
  serve({
    "/api/setup": json(200, { needed: false }),
    "/api/session": json(503, DATABASE_BUSY),
  });
  await shows("The server did not answer as expected (DATABASE_BUSY)");
});
