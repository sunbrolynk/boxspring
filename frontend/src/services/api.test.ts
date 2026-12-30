import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, createApi, toApiError, unwrap } from "./api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

const UNAUTHENTICATED = "sign in, or send a valid API token as a Bearer token";
const CODE_MISSING = "this account needs its two-factor code";

let sent: Request[] = [];

function answer(response: Response) {
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      sent.push(request);
      return Promise.resolve(response);
    }),
  );
}

beforeEach(() => {
  sent = [];
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

describe("a 401", () => {
  it("sends a signed-in page to the sign-in page", async () => {
    window.history.replaceState(null, "", "/runs/5");
    answer(json(401, { detail: UNAUTHENTICATED, code: "UNAUTHENTICATED" }));
    const navigate = vi.fn();
    await createApi(navigate).GET("/api/session");
    expect(navigate).toHaveBeenCalledExactlyOnceWith("/login");
  });

  it.each(["/login", "/setup"])("leaves %s where it is", async (page) => {
    window.history.replaceState(null, "", page);
    answer(json(401, { detail: UNAUTHENTICATED, code: "UNAUTHENTICATED" }));
    const navigate = vi.fn();
    await createApi(navigate).GET("/api/session");
    expect(navigate).not.toHaveBeenCalled();
  });

  it("is the only status that leaves the page", async () => {
    window.history.replaceState(null, "", "/runs/5");
    answer(json(403, { detail: "the current password is wrong" }));
    const navigate = vi.fn();
    await createApi(navigate).GET("/api/session");
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("a refusal", () => {
  it("carries the ErrorBody code and detail", async () => {
    answer(json(401, { detail: CODE_MISSING, code: "CODE_REQUIRED" }));
    const body = { username: "reader", password: "correct horse", remember: false };
    const thrown = await unwrap(createApi(vi.fn()).POST("/api/session", { body })).catch(
      (e: unknown) => e,
    );
    expect(thrown).toBeInstanceOf(ApiError);
    expect(thrown).toMatchObject({ status: 401, code: "CODE_REQUIRED", message: CODE_MISSING });
  });

  it.each([
    ["a 422 list of problems", { detail: [{ loc: ["body"], msg: "missing", type: "missing" }] }],
    ["plain text", "Invalid host header"],
    ["an empty body", undefined],
  ])("from %s has no code", (_name, body) => {
    const error = toApiError(400, body);
    expect(error).toMatchObject({ status: 400, code: undefined, message: "HTTP 400" });
  });

  it("keeps its detail but drops a code that is not a word", () => {
    const error = toApiError(400, { detail: "odd", code: 7 });
    expect(error).toMatchObject({ status: 400, code: undefined, message: "odd" });
  });

  it("from an empty body still throws", async () => {
    answer(new Response(null, { status: 503, headers: { "content-length": "0" } }));
    const thrown = await unwrap(createApi(vi.fn()).GET("/api/setup")).catch((e: unknown) => e);
    expect(thrown).toMatchObject({ status: 503, code: undefined });
  });
});

describe("an answer", () => {
  it("is the parsed body", async () => {
    answer(json(200, { needed: true }));
    await expect(unwrap(createApi(vi.fn()).GET("/api/setup"))).resolves.toEqual({ needed: true });
  });

  it("with no content is undefined", async () => {
    answer(new Response(null, { status: 204 }));
    await expect(unwrap(createApi(vi.fn()).DELETE("/api/session"))).resolves.toBeUndefined();
  });
});

describe("a write", () => {
  it("goes to this server with its cookie and a JSON body", async () => {
    answer(new Response(null, { status: 204 }));
    const body = { username: "reader", password: "correct horse", remember: false };
    await createApi(vi.fn()).POST("/api/session", { body });
    const [request] = sent;
    expect(request?.method).toBe("POST");
    expect(request?.url).toBe(`${window.location.origin}/api/session`);
    expect(request?.credentials).toBe("same-origin");
    expect(request?.headers.get("content-type")).toBe("application/json");
    expect(await request?.json()).toEqual(body);
  });
});
