import createClient from "openapi-fetch";

import type { components, paths } from "./schema";

type ErrorBody = components["schemas"]["ErrorBody"];

const LOGIN_PAGE = "/login";
// The pages a signed-out browser is meant to be on, so a 401 there is no reason to leave.
// Keep in step with LOGIN_PAGE and SETUP_PAGE in app/api/middleware.py.
const PUBLIC_PAGES = new Set([LOGIN_PAGE, "/setup"]);

export class ApiError extends Error {
  readonly status: number;
  readonly code: string | undefined;

  constructor(status: number, code: string | undefined, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

function isErrorBody(body: unknown): body is ErrorBody {
  return typeof body === "object" && body !== null && "detail" in body && typeof body.detail === "string";
}

// A request that breaks its schema gets a list as detail and a refused Host name gets plain text: neither has a code.
export function toApiError(status: number, body: unknown): ApiError {
  if (!isErrorBody(body)) {
    return new ApiError(status, undefined, `HTTP ${String(status)}`);
  }
  return new ApiError(status, typeof body.code === "string" ? body.code : undefined, body.detail);
}

interface Result<T> {
  data?: T;
  error?: unknown;
  response: Response;
}

export async function unwrap<T>(call: Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await call;
  if (!response.ok) {
    throw toApiError(response.status, error);
  }
  return data as T;
}

export function createApi(navigate: (path: string) => void) {
  const client = createClient<paths>({
    baseUrl: window.location.origin,
    credentials: "same-origin",
    // Read at call time, so a test can stand in for the network after this module loads.
    fetch: (request: Request) => globalThis.fetch(request),
  });
  client.use({
    onResponse({ response }) {
      if (response.status === 401 && !PUBLIC_PAGES.has(window.location.pathname)) {
        navigate(LOGIN_PAGE);
      }
    },
  });
  return client;
}

export const api = createApi((path) => {
  window.location.assign(path);
});
