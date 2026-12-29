"""serve: the web API on HOST:PORT until it is stopped.

A HOST beyond this computer serves plain HTTP, which every start warns about, as it does while
any Host name is accepted or TRUSTED_PROXIES is set and ALLOWED_HOSTS is empty.
"""

# Standard library
import argparse
import logging
import socket
import time

# Third party
import uvicorn

# Internal
from app import __version__
from app.cli.shared import guarded, open_store
from app.core.config import Settings, allowed_hosts, is_loopback
from app.core.logging import log_failure
from app.main import create_app
from app.services.auth.setup import write_setup_code
from app.services.runs.execute import RunOutcome

log = logging.getLogger("app.cli")


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    commands.add_parser("serve", help="run the web API on HOST:PORT")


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
    """The listening socket, bound before the app starts so a taken port is a setup error.

    An IPv6 HOST listens on IPv6 only (create_server sets IPV6_V6ONLY): an IPv4 client seen
    as ::ffff:a.b.c.d would never match an IPv4 TRUSTED_PROXIES entry.
    """
    family = socket.AF_INET6 if ":" in loaded.host else socket.AF_INET
    return socket.create_server((loaded.host, loaded.port), family=family)


def _log_exposure(loaded: Settings, hosts: list[str]) -> None:
    if not is_loopback(loaded.host):
        log.warning(
            "HOST=%s serves plain HTTP beyond this computer: %s",
            loaded.host,
            "clients on the network can bypass the proxy; bind HOST to 127.0.0.1 or the address "
            "the proxy connects to"
            if loaded.trusted_proxies
            else "passwords and cookies can be read on the network; put an HTTPS reverse proxy "
            "in front and set TRUSTED_PROXIES",
        )
    if hosts == ["*"]:
        log.warning("any host name is accepted; set ALLOWED_HOSTS to the names you use")
    elif loaded.trusted_proxies and not loaded.allowed_hosts:
        log.warning(
            "requests through the proxy for any name but a loopback one are refused until "
            "ALLOWED_HOSTS names the host the proxy forwards"
        )
    log.info(
        "server hosts bind=%s:%d allowed=%s trusted_proxies=%s",
        f"[{loaded.host}]" if ":" in loaded.host else loaded.host,
        loaded.port,
        ",".join(hosts),
        ",".join(loaded.trusted_proxies) or "none",
    )


def serve(loaded: Settings) -> int:
    """Run the API server until it is stopped, holding the instance lock throughout."""
    _log_server_start()
    started = time.monotonic()

    def body() -> BaseException | None:
        """None once the server ran and stopped, else the reason its app did not start."""
        _log_exposure(loaded, allowed_hosts(loaded))
        trusted = list(loaded.trusted_proxies)
        with open_store(loaded, lock=True) as (engine, service), _bind(loaded) as listener:
            digest = write_setup_code(engine, loaded.database_path)
            app = create_app(engine=engine, settings=service, setup_digest=digest)
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    workers=1,
                    log_config=None,
                    access_log=False,
                    proxy_headers=bool(trusted),
                    # Never None: uvicorn would then read FORWARDED_ALLOW_IPS from the environment.
                    forwarded_allow_ips=trusted,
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
    log.info("server stop duration_ms=%d", (time.monotonic() - started) * 1000)
    return 0
