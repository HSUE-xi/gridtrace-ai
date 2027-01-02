"""A14: Strict local loopback and explicit Compose target resolution for Agent HTTP clients.

Allows ONLY:
- mode="local" (default): http://127.0.0.1:<port>
- mode="compose": contract-fixed internal service endpoints:
    backend   -> http://backend:8000
    model     -> http://model:8002
    simulator -> http://simulator:8003

Rejects arbitrary remote hosts, custom URLs, non-contract Compose ports, and
invalid mode values. Callers must also keep trust_env=False and
follow_redirects=False so proxies and redirects never hijack or leak credentials.
"""
import os

ENV_NETWORK_MODE = "GRIDTRACE_NETWORK_MODE"
VALID_MODES = frozenset({"local", "compose"})
COMPOSE_TARGETS = {
    "backend": ("backend", 8000),
    "model": ("model", 8002),
    "simulator": ("simulator", 8003),
}


def resolve_network_mode(mode=None, *, error_cls=ValueError):
    """Resolve explicit mode parameter or GRIDTRACE_NETWORK_MODE env var (default 'local')."""
    if mode is None:
        raw = os.environ.get(ENV_NETWORK_MODE)
        resolved = "local" if raw is None else raw
    else:
        resolved = mode
    if not isinstance(resolved, str) or resolved not in VALID_MODES:
        raise error_cls("連線模式僅允許 local 或 compose")
    return resolved


_DEFAULT_PORT = object()


def resolve_base_url(service, *, mode=None, port=_DEFAULT_PORT, error_cls=ValueError):
    """Return a validated base_url for backend, model, or simulator."""
    if not isinstance(service, str) or service not in COMPOSE_TARGETS:
        raise error_cls("未知的目標服務")
    compose_host, default_port = COMPOSE_TARGETS[service]
    resolved_mode = resolve_network_mode(mode, error_cls=error_cls)
    effective_port = default_port if port is _DEFAULT_PORT else port
    if type(effective_port) is not int or not 1 <= effective_port <= 65535:
        raise error_cls("本機連接埠無效")
    if resolved_mode == "compose":
        if effective_port != default_port:
            raise error_cls("Compose 模式僅允許契約固定埠號")
        return f"http://{compose_host}:{default_port}"
    return f"http://127.0.0.1:{effective_port}"
