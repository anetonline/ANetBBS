"""Startup policy for ANetTerm's browser dial-out, including legacy installs."""

MODES = ('off', 'local', 'external')


def web_terminal_mode(config):
    """An explicit mode wins; blank preserves the former enabled flag.

    Invalid explicit values fail closed. Keep this helper independent of Flask
    so startup configuration and the web handlers use the same interpretation.
    """
    mode = str(config.get('WEB_TERMINAL_MODE') or '').strip().lower()
    if mode:
        return mode if mode in MODES else 'off'
    enabled = config.get('WEB_TERMINAL_ENABLED', True)
    if isinstance(enabled, str):
        enabled = enabled.lower() == 'true'
    return 'external' if enabled else 'off'


def local_destination(config):
    """Only server configuration selects the local Telnet destination."""
    host = config.get('WEB_TERMINAL_LOCAL_HOST') or '127.0.0.1'
    port = config.get('WEB_TERMINAL_LOCAL_PORT') or config.get('TELNET_PORT', 2233)
    return host, int(port)
