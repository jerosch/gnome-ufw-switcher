#!/usr/bin/python3
"""
ufw_switcherd — privileged D-Bus service for the GNOME extension
"UFW Switcher" (ufw-switcher@jerosch.github.io).

Exposes the firewall (ufw) over the system bus:
  org.gnome.UfwSwitcher.GetStatus()      -> s   (JSON, no auth)
  org.gnome.UfwSwitcher.SetEnabled(b)            (Polkit: modify)
  org.gnome.UfwSwitcher.ApplyProfile(s)          (Polkit: modify)
  org.gnome.UfwSwitcher.ApplyAutoProfile(s)      (Polkit: apply-auto)
  org.gnome.UfwSwitcher.HasAutoRule()    -> b   (no auth)
  org.gnome.UfwSwitcher.Changed(s)       signal

The service runs as root (systemd unit). Write methods require a Polkit
authorization (action org.gnome.ufw-switcher.modify, default: auth_admin).

ApplyAutoProfile applies a previously authorized profile by name only
(no profile content from the caller). It is gated by the separate action
org.gnome.ufw-switcher.apply-auto, which is denied by default and only
allowed through a Polkit rule the user installs once from the extension
preferences. This lets network-based auto-switching work unattended
while arbitrary profile content still requires explicit authorization.
"""

import json
import os
import subprocess
import sys

import gi

gi.require_version("Gio", "2.0")
gi.require_version("Polkit", "1.0")
from gi.repository import Gio, GLib, Polkit  # noqa: E402

BUS_NAME = "org.gnome.UfwSwitcher"
OBJ_PATH = "/org/gnome/UfwSwitcher"
IFACE = "org.gnome.UfwSwitcher"
POLKIT_ACTION = "org.gnome.ufw-switcher.modify"
POLKIT_ACTION_AUTO = "org.gnome.ufw-switcher.apply-auto"
UFW_BIN = "/usr/sbin/ufw"
# Polkit rule installed from the extension preferences (see
# install-auto-rule.sh). Its mere existence is reported to the UI.
AUTO_RULE_PATH = "/etc/polkit-1/rules.d/80-org.gnome.ufw-switcher.rules"
# Root-owned cache of the profile JSON last applied with a full
# authorization, keyed by profile name. ApplyAutoProfile only ever
# replays content from here, never caller-supplied content.
CACHE_DIR = "/var/lib/gnome-ufw-switcher"
CACHE_PATH = os.path.join(CACHE_DIR, "profiles.json")
PROFILE_NAMES = ("home", "office", "public")

INTROSPECTION = """
<node>
  <interface name="org.gnome.UfwSwitcher">
    <method name="GetStatus">
      <arg name="status" type="s" direction="out"/>
    </method>
    <method name="SetEnabled">
      <arg name="enabled" type="b" direction="in"/>
    </method>
    <method name="ApplyProfile">
      <arg name="profile" type="s" direction="in"/>
    </method>
    <method name="ApplyAutoProfile">
      <arg name="name" type="s" direction="in"/>
    </method>
    <method name="HasAutoRule">
      <arg name="installed" type="b" direction="out"/>
    </method>
    <signal name="Changed">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""


class Error(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def run_ufw(args):
    """Run ufw without a shell; raise Error on failure."""
    try:
        proc = subprocess.run(
            [UFW_BIN, *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Error("org.gnome.UfwSwitcher.UfwFailed", f"cannot run ufw: {exc}")
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        raise Error(
            "org.gnome.UfwSwitcher.UfwFailed",
            f"ufw {' '.join(args)} failed: {msg}",
        )
    return proc


def get_status():
    proc = run_ufw(["status"])
    first = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
    enabled = first.lower().startswith("status: active")
    return {"enabled": enabled, "raw": first}


def _proc_start_time(pid):
    """starttime from /proc/<pid>/stat (field 22, TOCTOU guard for Polkit)."""
    with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
        after = f.read().rsplit(")", 1)[1].split()
    return int(after[19])


def check_authorization(conn, invocation, action=POLKIT_ACTION):
    """Polkit check for the caller. True if authorized."""
    sender = invocation.get_sender()
    try:
        res = conn.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixUser",
            GLib.Variant("(s)", (sender,)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
        uid = res.unpack()[0]
        res = conn.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (sender,)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
        pid = res.unpack()[0]
        start_time = _proc_start_time(pid)
        authority = Polkit.Authority.get_sync(None)
        subject = Polkit.UnixProcess.new_for_owner(pid, start_time, uid)
        result = authority.check_authorization_sync(
            subject, action, None,
            Polkit.CheckAuthorizationFlags.ALLOW_USER_INTERACTION, None
        )
        print(
            f"Polkit check: action={action} sender={sender} pid={pid} uid={uid} "
            f"start={start_time} -> authorized={result.get_is_authorized()} "
            f"dismissed={result.get_dismissed()} challenge={result.get_is_challenge()}",
            flush=True,
        )
        return result.get_is_authorized()
    except (GLib.Error, OSError, ValueError) as exc:
        print(f"Polkit check failed/cancelled: {exc}", flush=True)
        return False


def _load_profile_cache():
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_profile_cache(cache):
    try:
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        os.replace(tmp, CACHE_PATH)
    except OSError as exc:
        print(f"cannot write profile cache: {exc}", flush=True)


def apply_profile(profile_json):
    """Apply a profile (JSON) to ufw completely.

    WARNING: overwrites all existing ufw rules (ufw --force reset).
    The profiles in the GNOME settings are the single source of truth.
    """
    try:
        profile = json.loads(profile_json)
    except (ValueError, TypeError) as exc:
        raise Error("org.gnome.UfwSwitcher.BadProfile", f"invalid profile JSON: {exc}")

    defaults = profile.get("defaults", {})
    incoming = defaults.get("incoming", "deny")
    outgoing = defaults.get("outgoing", "allow")
    if incoming not in ("deny", "allow", "reject"):
        raise Error("org.gnome.UfwSwitcher.BadProfile", f"invalid incoming policy: {incoming}")
    if outgoing not in ("deny", "allow"):
        raise Error("org.gnome.UfwSwitcher.BadProfile", f"invalid outgoing policy: {outgoing}")

    # Validate all rule arguments up front so a bad rule cannot leave the
    # firewall half-applied.
    rule_args = []
    for rule in profile.get("rules", []):
        action = rule.get("action", "allow")
        if action not in ("allow", "deny", "reject"):
            raise Error("org.gnome.UfwSwitcher.BadProfile", f"invalid action: {action}")
        direction = rule.get("direction", "in")
        if direction not in ("in", "out"):
            raise Error("org.gnome.UfwSwitcher.BadProfile", f"invalid direction: {direction}")
        proto = rule.get("proto", "")
        if proto not in ("", "tcp", "udp"):
            raise Error("org.gnome.UfwSwitcher.BadProfile", f"invalid protocol: {proto}")
        for field in ("interface", "from", "to", "port", "comment"):
            if not isinstance(rule.get(field, ""), str):
                raise Error("org.gnome.UfwSwitcher.BadProfile", f"{field} must be a string")

        # Order per ufw(8):
        # allow|deny|reject [in|out [on IFACE]] [proto P] [from SRC [port P]]
        #                   [to DST [port P]] [comment TEXT]
        args = [action]
        args.append(direction)
        if rule.get("interface"):
            args += ["on", rule["interface"].strip()]
        if proto:
            args += ["proto", proto]
        args += ["from", rule.get("from", "").strip() or "any"]
        if rule.get("port"):
            args += ["port", rule["port"].strip()]
        args += ["to", rule.get("to", "").strip() or "any"]
        comment = rule.get("comment", "").strip()
        if comment:
            args += ["comment", comment]
        rule_args.append(args)

    # Reset everything, then rebuild deterministically.
    run_ufw(["--force", "reset"])
    run_ufw(["default", incoming, "incoming"])
    run_ufw(["default", outgoing, "outgoing"])
    for args in rule_args:
        run_ufw(args)

    if profile.get("enabled", True):
        run_ufw(["--force", "enable"])
    else:
        run_ufw(["disable"])


class Service:
    def __init__(self):
        self.loop = GLib.MainLoop()
        # With D-Bus activation the name belongs to the starter connection —
        # use it instead of opening a fresh SYSTEM connection.
        if os.environ.get("DBUS_STARTER_BUS_TYPE") == "system":
            self.conn = Gio.bus_get_sync(Gio.BusType.STARTER, None)
        else:
            self.conn = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            # Manual start: take the name explicitly
            Gio.bus_own_name(
                Gio.BusType.SYSTEM, BUS_NAME,
                Gio.BusNameOwnerFlags.REPLACE, None, None, None
            )
        node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION)
        self.conn.register_object(
            OBJ_PATH, node.interfaces[0], self._handle_call, None
        )

    def _reply(self, invocation, variant):
        invocation.return_value(variant)

    def _fail(self, invocation, code, message):
        invocation.return_dbus_error(code, message)

    def _emit_changed(self):
        try:
            status = json.dumps(get_status())
            self.conn.emit_signal(None, OBJ_PATH, IFACE, "Changed", GLib.Variant("(s)", (status,)))
        except Error as exc:
            print(f"cannot read status after change: {exc}", flush=True)

    def _handle_call(self, conn, sender, path, iface, method, params, invocation):
        try:
            if method == "GetStatus":
                self._reply(
                    invocation,
                    GLib.Variant("(s)", (json.dumps(get_status()),)),
                )
            elif method == "SetEnabled":
                (enabled,) = params.unpack()
                if not check_authorization(conn, invocation):
                    self._fail(
                        invocation,
                        "org.gnome.UfwSwitcher.NotAuthorized",
                        "Authorization denied or cancelled.",
                    )
                    return
                run_ufw(["--force", "enable"] if enabled else ["disable"])
                self._emit_changed()
                self._reply(invocation, None)
            elif method == "ApplyProfile":
                (profile,) = params.unpack()
                if not check_authorization(conn, invocation):
                    self._fail(
                        invocation,
                        "org.gnome.UfwSwitcher.NotAuthorized",
                        "Authorization denied or cancelled.",
                    )
                    return
                apply_profile(profile)
                # Remember the authorized content so ApplyAutoProfile may
                # replay it by name without a fresh prompt.
                try:
                    name = json.loads(profile).get("name")
                    if name in PROFILE_NAMES:
                        cache = _load_profile_cache()
                        cache[name] = json.loads(profile)
                        _save_profile_cache(cache)
                except (ValueError, TypeError):
                    pass
                self._emit_changed()
                self._reply(invocation, None)
            elif method == "ApplyAutoProfile":
                (name,) = params.unpack()
                if name not in PROFILE_NAMES:
                    self._fail(
                        invocation,
                        "org.gnome.UfwSwitcher.BadProfile",
                        f"unknown profile name: {name}",
                    )
                    return
                if not check_authorization(conn, invocation, POLKIT_ACTION_AUTO):
                    self._fail(
                        invocation,
                        "org.gnome.UfwSwitcher.NotAuthorized",
                        "Authorization denied or cancelled.",
                    )
                    return
                cached = _load_profile_cache().get(name)
                if cached is None:
                    self._fail(
                        invocation,
                        "org.gnome.UfwSwitcher.NotCached",
                        "Profile was never applied with full authorization.",
                    )
                    return
                apply_profile(json.dumps(cached))
                self._emit_changed()
                self._reply(invocation, None)
            elif method == "HasAutoRule":
                self._reply(
                    invocation,
                    GLib.Variant("(b)", (os.path.exists(AUTO_RULE_PATH),)),
                )
            else:
                self._fail(
                    invocation,
                    "org.freedesktop.DBus.Error.UnknownMethod",
                    f"Unknown method: {method}",
                )
        except Error as exc:
            self._fail(invocation, exc.code, str(exc))
        except Exception as exc:  # noqa: BLE001
            self._fail(invocation, "org.gnome.UfwSwitcher.InternalError", str(exc))

    def run(self):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 15, self.loop.quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 2, self.loop.quit)
        self.loop.run()


def main():
    try:
        service = Service()
    except GLib.Error as exc:
        print(f"Cannot register D-Bus name: {exc.message}", file=sys.stderr)
        return 1
    service.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
