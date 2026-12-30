import { useQuery } from "@tanstack/react-query";

import { ApiError, api, unwrap } from "./api";

export const queryKeys = {
  setup: ["setup"] as const,
  session: ["session"] as const,
};

export function useSetupState() {
  return useQuery({
    queryKey: queryKeys.setup,
    queryFn: () => unwrap(api.GET("/api/setup")),
  });
}

// null when signed out: a 401 here is an answer, not a failure.
export function useSession(enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.session,
    enabled,
    queryFn: async () => {
      try {
        return await unwrap(api.GET("/api/session"));
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) {
          return null;
        }
        throw error;
      }
    },
  });
}
