import { ApiError } from "./services/api";
import { useSession, useSetupState } from "./services/queries";
import { strings } from "./strings";

function reason(error: Error): string {
  return error instanceof ApiError ? (error.code ?? `HTTP ${String(error.status)}`) : error.message;
}

function useShellState(): string {
  const setup = useSetupState();
  const session = useSession(setup.data?.needed === false);
  const error = setup.error ?? session.error;
  if (error) {
    return strings.failed(reason(error));
  }
  if (setup.data === undefined) {
    return strings.loading;
  }
  if (setup.data.needed) {
    return strings.setupNeeded;
  }
  if (session.data === undefined) {
    return strings.loading;
  }
  return session.data === null ? strings.signedOut : strings.signedInAs(session.data.username);
}

export function App() {
  const state = useShellState();
  return (
    <main>
      <h1>{strings.appName}</h1>
      <p role="status">{state}</p>
    </main>
  );
}
