"""portal-mcp: with no command it runs the MCP server; every tool is also a command that prints JSON
(e.g. `portal-mcp search-text --keywords exam`). Credentials: ISPACE_USERNAME/ISPACE_PASSWORD, else the OS keychain (`portal-mcp login`).
School mail: `portal-mcp mail` (EXMAIL_USER/EXMAIL_PASSWORD or `portal-mcp mail login`)."""
import argparse
import getpass
import inspect
import json
import logging
import sys

from . import notices, tools
from .client import KEYRING_SERVICE, ISpaceError
from .mail import tools as mail
from .mail.eas import KEYRING_SERVICE as MAIL_KEYRING


def _json_object(value: str) -> dict | None:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as e:
        raise argparse.ArgumentTypeError(f"Invalid JSON: {e.msg}") from None
    if parsed is not None and not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("Expected a JSON object or null.")
    return parsed


def watch(interval: float = 30.0, deadlines: float = 0.0, once: bool = False, mail_from: str = "") -> None:
    """Poll for new notices and Inbox mail, print them and show a desktop notification.

    --deadlines HOURS also reminds of due assignments. --mail-from @bnbu.edu.cn (or any sender substring)
    only alerts on matching mail."""
    notices.watch(tools.client(), interval, deadlines, once, mail_from=mail_from)


def add_tool_command(sub, fn, name: str | None = None) -> None:
    sp = sub.add_parser((name or fn.__name__).replace("_", "-"), help=(fn.__doc__ or "").split("\n")[0])
    sp.set_defaults(fn=fn)
    for pname, prm in inspect.signature(fn).parameters.items():
        kind, d = (int if "int" in str(prm.annotation) else str), prm.default
        flag = "--" + pname.replace("_", "-")
        if d is inspect.Parameter.empty:
            extra = {"nargs": "+"} if "list" in str(prm.annotation) else {}
            sp.add_argument(pname, type=kind, **extra)
        elif isinstance(d, bool):
            sp.add_argument("--no-" + flag[2:] if d else flag, dest=pname, action="store_false" if d else "store_true")
        elif "list" in str(prm.annotation):
            sp.add_argument(flag, nargs="*", type=kind)
        elif "dict" in str(prm.annotation):
            sp.add_argument(flag, type=_json_object, default=d)
        else:
            sp.add_argument(flag, type=type(d), default=d)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser("portal-mcp", description=__doc__)
    sub = p.add_subparsers(dest="cmd")
    for name, text in (("serve", "run the MCP server (default)"), ("login", "save your iSpace username and password to the OS keychain"),
                       ("logout", "remove them from the OS keychain")):
        sub.add_parser(name, help=text)
    for fn in tools.READ + tools.WRITE + [watch]:
        add_tool_command(sub, fn)
    mp = sub.add_parser(
        "mail",
        help="BNBU school mailbox (Tencent exmail over ActiveSync)",
        description="School mail over Exchange ActiveSync at ex.exmail.qq.com. "
                    "Login stores the address and password in the OS keychain, separate from iSpace. "
                    "Search uses a local cache (about 90 days unless you sync --full). "
                    "send does not deliver mail unless you pass --confirm.",
    )
    ms = mp.add_subparsers(dest="mail_cmd", required=True)
    ms.add_parser("login", help="save your mail address and password to the OS keychain (separate from iSpace)")
    ms.add_parser("logout", help="remove the mail address and password from the OS keychain")
    for fn, name in mail.COMMANDS:
        add_tool_command(ms, fn, name)
    return p


def _keyring_login(service: str, user: str, password: str) -> None:
    import keyring
    keyring.set_password(service, "username", user)
    keyring.set_password(service, "password", password)


def _keyring_logout(service: str) -> None:
    import keyring
    for k in ("username", "password"):
        try:
            keyring.delete_password(service, k)
        except keyring.errors.PasswordDeleteError:
            pass


def _mail_login() -> None:
    user = input("BNBU mail address (full address): ").strip()
    pw = getpass.getpass("Mailbox password or client-specific password (hidden): ")
    if not user or not pw:
        raise mail.MailError("Address and password are both required.")
    if "@" not in user:
        raise mail.MailError("Use the full mail address, for example yourname@bnbu.edu.cn.")
    try:
        _keyring_login(MAIL_KEYRING, user, pw)
    except mail.MailError:
        raise
    except Exception as e:
        try:
            import keyring
            keyring_error = keyring.errors.KeyringError
        except Exception:
            keyring_error = ()
        if isinstance(e, keyring_error):
            raise mail.MailError(
                f"No usable OS keychain ({type(e).__name__}); set EXMAIL_USER and EXMAIL_PASSWORD instead.") from None
        raise
    mail.reset_client()
    print(f"Saved to the OS keychain for {user}.")


def _mail_logout() -> None:
    try:
        _keyring_logout(MAIL_KEYRING)
    except Exception as e:
        try:
            import keyring
            keyring_error = keyring.errors.KeyringError
        except Exception:
            keyring_error = ()
        if isinstance(e, keyring_error):
            raise mail.MailError(
                f"No usable OS keychain ({type(e).__name__}); unset EXMAIL_USER and EXMAIL_PASSWORD instead.") from None
        raise
    mail.reset_client()
    print("Removed mail credentials from the OS keychain.")


def main(argv=None) -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] != "serve":
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        if args.cmd in (None, "serve"):
            from .server import run
            run()
        elif args.cmd in ("login", "logout"):
            import keyring
            try:
                if args.cmd == "login":
                    user, pw = input("iSpace username: ").strip(), getpass.getpass("iSpace password (hidden): ")
                    keyring.set_password(KEYRING_SERVICE, "username", user)
                    keyring.set_password(KEYRING_SERVICE, "password", pw)
                    print(f"Saved to the OS keychain. Hello, {tools.site_info()['fullname']}.")
                else:
                    _keyring_logout(KEYRING_SERVICE)
            except keyring.errors.KeyringError as e:
                raise ISpaceError(f"No usable OS keychain ({type(e).__name__}); set ISPACE_USERNAME and ISPACE_PASSWORD instead.")
        elif args.cmd == "mail":
            if args.mail_cmd == "login":
                _mail_login()
            elif args.mail_cmd == "logout":
                _mail_logout()
            else:
                res = args.fn(**{k: v for k, v in vars(args).items() if k not in ("cmd", "fn", "mail_cmd")})
                if res is not None:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            res = args.fn(**{k: v for k, v in vars(args).items() if k not in ("cmd", "fn")})
            if args.fn in (tools.new_notices, tools.mark_notices_seen):
                for message in notices.diagnostics(res):
                    print(message, file=sys.stderr)
            if res is not None:
                print(json.dumps(res, ensure_ascii=False, indent=2))
    except ISpaceError as e:
        sys.exit(f"error: {e}")
    except (EOFError, KeyboardInterrupt):
        sys.exit(130)


if __name__ == "__main__":
    main()
