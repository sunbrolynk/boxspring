"""serve: the web API on this computer until it is stopped."""

# Standard library
import argparse
import logging
import socket

# Third party
import uvicorn

# Internal
from app import __version__
from app.cli.shared import guarded, open_store
from app.core.config import ConfigError, Settings
from app.core.logging import log_failure
from app.main import LOOPBACK_HOSTS, create_app
from app.services.auth.setup import write_setup_code
from app.services.runs.execute import RunOutcome

log = logging.getLogger("app.cli")


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    commands.add_parser("serve", help="run the web API on this computer")


def _log_server_start() -> None:
    log.info("server start version=%s", __version__)


def server_failed(
    error: BaseException, outcome: RunOutcome, *, announced: bool = True, traceback: bool = False
) -> int:
    """End a server start with its one failure line; announced says the start line is out."""
    if not announced:
        _log_server_start()
    log_failure(log, "server start failed", error, exc_info=traceback)
    return outcome.exit_code


def _bind(loaded: Settings) -> socket.socket:
    """The listening socket, bound before the app starts so a taken port is a setup error."""
    family = socket.AF_INET6 if loaded.host == "::1" else socket.AF_INET
    return socket.create_server((loaded.host, loaded.port), family=family)


def serve(loaded: Settings) -> int:
    """Run the API server until it is stopped, holding the instance lock throughout."""
    _log_server_start()

    def body() -> BaseException | None:
        """None once the server ran and stopped, else the reason its app did not start."""
        if loaded.host not in LOOPBACK_HOSTS:
            raise ConfigError(
                f"HOST={loaded.host} refused: this version only listens on this computer; "
                "use 127.0.0.1, ::1 or localhost"
            )
        with open_store(loaded, lock=True) as (engine, service), _bind(loaded) as listener:
            digest = write_setup_code(engine, loaded.database_path)
            app = create_app(engine=engine, settings=service, setup_digest=digest)
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    workers=1,
                    log_config=None,
                    access_log=False,
                    proxy_headers=False,
                    server_header=False,
                )
            )
            try:
                server.run(sockets=[listener])
            except (SystemExit, KeyboardInterrupt):
                # uvicorn exits when the app fails to start, and repeats Ctrl+C after its stop.
                pass
        if server.started:
            return None
        start_error: BaseException | None = getattr(app.state, "start_error", None)
        return start_error or RuntimeError("the app did not start")

    def failed(error: BaseException, outcome: RunOutcome) -> int:
        return server_failed(error, outcome, traceback=outcome is RunOutcome.CRASHED)

    stopped = guarded(body, failed)
    if isinstance(stopped, int):
        return stopped
    if stopped is not None:
        # The lifespan's traceback is already in the log through uvicorn.
        return server_failed(stopped, RunOutcome.CRASHED)
    log.info("server stop")
    return 0
