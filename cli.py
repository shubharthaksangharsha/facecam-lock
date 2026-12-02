#!/usr/bin/env python3
"""
facecam-lock command line.

  facecam-lock              open the Face Unlock panel (enroll, photos, people, settings)
  facecam-lock daemon       run the face daemon in the foreground (systemd uses this)
  facecam-lock scan         ask the daemon to start a scan now
  facecam-lock status       print profile, settings and integration status
  facecam-lock lock         lock the session (Omarchy)
  facecam-lock preview      show the lock screen without locking (click to close)
  facecam-lock photo FILE   set the photo shown with "Welcome back" after a match
  facecam-lock person add --name NAME [--photos DIR] [--live] [--photo FILE]
                            let someone else unlock; greeted by NAME with their own photo
  facecam-lock person list | remove ID | photo ID FILE
  facecam-lock boot status | enable | disable
                            unlock the disk with the TPM at power-on so the face lock is
                            the only prompt (needs Secure Boot; see README)
  facecam-lock guard setup [--from ENVFILE | --key KEY ...]
  facecam-lock guard on | off | status | test [--image FILE ...] | log | clear
                            anti-spoof: after an unlock, Gemini checks that the face was a live
                            person and not a phone or photo; if not, the session locks again
  facecam-lock api tools|get|scan|stop|lock|guard|person
                            JSON for an agent. One object on stdout. "ok": false is a failure.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).parent.resolve()
sys.path.insert(0, str(BASE_DIR))

RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "facecam-lock"


def open_panel(action: str = "") -> None:
    payload = json.dumps({"action": action} if action else {})
    result = subprocess.run(["omarchy-shell", "shell", "summon", "facecam.lock", payload],
                            capture_output=True, text=True)
    if result.returncode != 0 or "unknown" in result.stdout:
        sys.exit("The Face Unlock panel isn't installed. Run ./install.sh, or use `facecam-lock person ...`.")


def send(cmd: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.5)
            client.connect(str(RUNTIME_DIR / "ctl.sock"))
            client.sendall((cmd + "\n").encode())
        return True
    except OSError:
        return False


def print_status() -> None:
    from core.storage import StorageManager
    storage = StorageManager()
    profile = storage.get_profile()
    settings = storage.get_settings()
    pam = Path("/etc/pam.d/omarchy-lock-fingerprint")
    rows = [
        ("Profile", f"{storage.get_display_name(profile)} ({len(profile.get('exemplars', []))} photos)" if profile else "not enrolled"),
        ("Threshold", settings.get("threshold")),
        ("Attempts", f"{settings.get('max_attempts')} x {settings.get('attempt_timeout_sec')}s"),
        ("Camera", settings.get("camera_choice") or "Logitech when plugged in"),
        ("Daemon", "running" if send("ping") else "not running"),
        ("PAM hook", "configured" if pam.exists() and "facecam" in pam.read_text(errors="ignore") else "missing"),
        ("People", ", ".join(p["display_name"] for p in storage.list_people()) or "none"),
        ("Startup lock", "on" if settings.get("lock_on_startup") else "off"),
        ("Boot unlock", "TPM" if Path("/etc/facecam-lock/boot-unlock.conf").exists() else "disk password"),
    ]
    width = max(len(k) for k, _ in rows)
    for key, value in rows:
        print(f"{key:<{width}}  {value}")


def person_command(argv) -> None:
    """facecam-lock person add|list|remove: other people who may unlock this session."""
    parser = argparse.ArgumentParser(prog="facecam-lock person")
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("add", help="enroll someone from photos and/or the webcam")
    add.add_argument("--name", required=True, help='name on the lock screen, e.g. "Alex"')
    add.add_argument("--id", help="short id (default: derived from the name)")
    add.add_argument("--photos", help="folder of photos of this person")
    add.add_argument("--live", action="store_true", help="capture from the webcam (person in front of it)")
    add.add_argument("--photo", help="welcome photo shown only when this person is recognised")
    sub.add_parser("list", help="show everyone who can unlock")
    rm = sub.add_parser("remove", help="remove a person (and their photo)")
    rm.add_argument("id")
    photo = sub.add_parser("photo", help="set or change the welcome photo for an enrolled person")
    photo.add_argument("id", help="person id, e.g. alex")
    photo.add_argument("path", help="path to image file")
    args = parser.parse_args(argv)

    os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")
    from core.storage import StorageManager
    storage = StorageManager()

    if args.action == "list":
        for p in storage.list_people():
            photo = "photo" if p["avatar"] else "no photo"
            print(f"{p['id']:<14} {p['display_name']:<16} {len(p['profile'].get('exemplars', []))} samples, {photo}")
        return

    if args.action == "remove":
        if storage.delete_person(args.id):
            print(f"Removed {args.id}.")
        else:
            sys.exit(f"No removable person '{args.id}' (see `facecam-lock person list`).")
        return

    if args.action == "photo":
        set_photo(args.path, person_id=args.id)
        return

    from core.avatar import make_avatar
    from core.detector import FaceDetector
    from core.enroll import Enroller, person_id_for, save_enrollment
    from core.recognizer import FaceRecognizer

    if not (args.photos or args.live):
        sys.exit("Give --photos FOLDER and/or --live.")
    person_id = args.id or person_id_for(args.name)
    known = [p for p in storage.list_people() if p["id"] != person_id]
    enroller = Enroller(FaceDetector(), FaceRecognizer(), known)

    if args.photos:
        used = enroller.add_photos(Path(args.photos))
        print(f"Photos: {used} usable")
    if args.live:
        from core.camera import CameraManager
        camera = CameraManager()
        if not camera.start(int(storage.get_settings().get("camera_index", 0))):
            sys.exit("Could not open the camera (is another app using it?).")
        print(f"Camera on. {args.name}, look at the screen:")
        try:
            used = enroller.add_live(camera, lambda text: print(f"  → {text}"))
        finally:
            camera.stop(force=True)
        print(f"Camera: {used} captures")

    avatar = None
    if args.photo:
        avatar = make_avatar(Path(args.photo).expanduser().read_bytes(), enroller.detector)[0]
    try:
        profile, dropped, closest = save_enrollment(storage, enroller, person_id, args.name, avatar)
    except ValueError as e:
        for line in enroller.log:
            print("  " + line)
        sys.exit(f"{e}. Add more photos or use --live.")
    for line in enroller.log:
        print("  " + line)
    print(f"Saved {args.name} as '{person_id}' with {profile['sample_count']} samples"
          f"{' (dropped ' + str(dropped) + ' outliers)' if dropped else ''}")
    if closest:
        print(f"Separation from {closest[0]}: similarity {closest[1]:.2f} (lower is better; unlock needs 0.38)")


def request_json(payload: dict, wait_for: str, timeout: float = 30.0):
    """Send one JSON command to the daemon and return its {"t": wait_for} reply."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(RUNTIME_DIR / "ctl.sock"))
            client.sendall((json.dumps(payload) + "\n").encode())
            with client.makefile("r", encoding="utf-8", errors="ignore") as reader:
                for line in reader:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if msg.get("t") == wait_for and (msg.get("cmd") in (None, payload.get("cmd"))):
                        return msg
    except OSError:
        pass
    return None


def parse_env_keys(path: Path):
    keys, models = [], []
    for line in path.read_text(errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        value = value.strip().strip("'\"")
        if name.strip() in ("GEMINI_API_KEYS", "GEMINI_API_KEY"):
            keys += [k.strip() for k in value.split(",") if k.strip()]
        elif name.strip() == "GUARD_MODELS":
            models = [m.strip() for m in value.split(",") if m.strip()]
    return list(dict.fromkeys(keys)), models


def key_works(key: str) -> bool:
    import urllib.request
    req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                                 headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True
    except Exception:
        return False


def guard_command(argv) -> None:
    """facecam-lock guard ...: the async anti-spoof check."""
    parser = argparse.ArgumentParser(prog="facecam-lock guard")
    sub = parser.add_subparsers(dest="action", required=True)
    setup = sub.add_parser("setup", help="store Gemini API keys and turn the guard on")
    setup.add_argument("--from", dest="env_file", help="read GEMINI_API_KEYS / GEMINI_API_KEY from this .env file")
    setup.add_argument("--key", action="append", default=[], help="an API key (repeatable)")
    setup.add_argument("--models", help="comma separated model chain (default: benchmarked fast chain)")
    sub.add_parser("on", help="turn the guard on")
    sub.add_parser("off", help="turn the guard off")
    sub.add_parser("status", help="show keys, models, last verdict and lockdown state")
    test = sub.add_parser("test", help="run the check on the camera, or on pictures (no daemon needed)")
    test.add_argument("--image", nargs="+", help="image files in time order instead of the camera")
    logp = sub.add_parser("log", help="recent checks")
    logp.add_argument("-n", type=int, default=15)
    sub.add_parser("clear", help="end a lockdown without typing the password at the lock screen")
    args = parser.parse_args(argv)

    from core import guard as G
    from core.storage import StorageManager
    storage = StorageManager()

    if args.action == "setup":
        keys = list(args.key)
        models = [m.strip() for m in (args.models or "").split(",") if m.strip()]
        if args.env_file:
            file_keys, file_models = parse_env_keys(Path(args.env_file).expanduser())
            keys += file_keys
            models = models or file_models
        keys = list(dict.fromkeys(keys)) or G.load_keys()
        if not keys:
            sys.exit("No keys found. Use --from FILE or --key KEY (keys: https://aistudio.google.com/apikey).")
        good = [k for k in keys if key_works(k)]
        print(f"{len(good)} of {len(keys)} keys work")
        if not good:
            sys.exit("None of the keys were accepted by the Gemini API.")
        G.save_keys(good, models or None)
        storage.save_settings({"guard_enabled": True})
        print(f"Saved to {G.KEYS_PATH} (private to you). Guard is on. Models: {', '.join(models or G.DEFAULT_MODELS)}")
        request_json({"cmd": "guard_reload"}, "result", 3)
        print("Try it: facecam-lock guard test")
        return

    if args.action in ("on", "off"):
        if args.action == "on" and not G.load_keys():
            sys.exit("Add a Gemini key first: facecam-lock guard setup --from FILE")
        storage.save_settings({"guard_enabled": args.action == "on"})
        print(f"Guard {args.action}.")
        return

    if args.action == "clear":
        sent = send("guard_clear")
        (RUNTIME_DIR / "guard.lockdown").unlink(missing_ok=True)
        print("Lockdown cleared." + ("" if sent else " (daemon not running)"))
        return

    if args.action == "log":
        path = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "facecam-lock" / "guard.jsonl"
        if not path.exists():
            sys.exit("No checks yet.")
        for line in path.read_text().splitlines()[-args.n:]:
            e = json.loads(line)
            v = e.get("verdict") or {}
            detail = (f"{v.get('attack')} {v.get('confidence', 0):.0%} {v.get('ms', 0) / 1000:.1f}s {v.get('model')}"
                      if v else e.get("note") or e.get("error", ""))
            print(f"{e['ts']}  {e.get('person', ''):<10} {e['action']:<8} {detail}")
        return

    if args.action == "status":
        settings = storage.get_settings()
        keys = G.load_keys()
        last = None
        reply = request_json({"cmd": "people"}, "people", 2)
        if reply:
            last = reply.get("guard", {}).get("last")
        rows = [
            ("Guard", "on" if settings.get("guard_enabled") and keys else "off"),
            ("Gemini keys", f"{len(keys)} ({G.KEYS_PATH})" if keys else "none (facecam-lock guard setup)"),
            ("Models", ", ".join(G.configured_models())),
            ("Lock back at", f">= {float(settings.get('guard_min_confidence', 0.8)):.0%} confidence"),
            ("If check fails", "lock" if settings.get("guard_fail_closed") else "stay unlocked"),
            ("Lockdown", "ON: password only" if (RUNTIME_DIR / "guard.lockdown").exists() else "no"),
        ]
        if last:
            v = last.get("verdict") or {}
            rows.append(("Last check", f"{last.get('ts')} {last.get('action')} "
                                       f"{v.get('attack', '')} {v.get('confidence', '')}".strip()))
        width = max(len(k) for k, _ in rows)
        for key, value in rows:
            print(f"{key:<{width}}  {value}")
        return

    # test
    if args.image:
        import cv2
        frames = []
        for name in args.image:
            frame = cv2.imread(str(Path(name).expanduser()))
            if frame is None:
                sys.exit(f"Can't read {name}")
            frames.append(frame)
        g = G.Guard()
        if not g.ready:
            sys.exit("No Gemini key. Run: facecam-lock guard setup --from FILE")
        try:
            verdict = g.verify(G.encode_frames(frames))
        except G.GuardError as e:
            sys.exit(f"Check failed: {e}")
        fishy = G.is_fishy(verdict, float(storage.get_settings().get("guard_min_confidence", 0.8)))
        print(f"{'WOULD LOCK' if fishy else 'live person'}: {verdict.attack}, confidence {verdict.confidence:.0%}, "
              f"{verdict.ms / 1000:.1f} s via {verdict.model}\n  {verdict.reason}")
        sys.exit(1 if fishy else 0)
    if not send("ping"):
        sys.exit("The daemon isn't running: systemctl --user start facecam-lock")
    print("Look at the camera (or hold a photo up to it)...")
    reply = request_json({"cmd": "guard_test"}, "result", 40)
    if not reply:
        sys.exit("No answer from the daemon.")
    print(reply.get("message"))
    verdict = reply.get("verdict")
    if verdict:
        print("  " + verdict.get("reason", ""))
    sys.exit(0 if reply.get("ok") else 1)


def emit(payload: dict, code: int = 0) -> None:
    if payload.get("ok") is False and payload.get("error"):
        print(payload["error"], file=sys.stderr)
    print(json.dumps(payload))
    raise SystemExit(code)


def people_public(storage) -> list:
    rows = []
    for person in storage.list_people():
        profile = person.get("profile") or {}
        rows.append({
            "id": person.get("id"),
            "name": person.get("display_name") or "",
            "samples": len(profile.get("exemplars") or []),
            "hasPhoto": bool(person.get("avatar")),
        })
    return rows


def status_payload() -> dict:
    from core import guard as G
    from core.storage import StorageManager
    storage = StorageManager()
    profile = storage.get_profile()
    settings = storage.get_settings()
    keys = G.load_keys()
    pam = Path("/etc/pam.d/omarchy-lock-fingerprint")
    return {
        "ok": True,
        "enrolled": bool(profile),
        "displayName": storage.get_display_name(profile) if profile else "",
        "samples": len((profile or {}).get("exemplars") or []),
        "threshold": settings.get("threshold"),
        "maxAttempts": settings.get("max_attempts"),
        "attemptTimeoutSec": settings.get("attempt_timeout_sec"),
        "camera": settings.get("camera_choice") or "",
        "daemon": "running" if send("ping") else "stopped",
        "pam": pam.exists() and "facecam" in pam.read_text(errors="ignore"),
        "startupLock": bool(settings.get("lock_on_startup")),
        "bootUnlock": "tpm" if Path("/etc/facecam-lock/boot-unlock.conf").exists() else "disk-password",
        "people": people_public(storage),
        "guard": {
            "enabled": bool(settings.get("guard_enabled") and keys),
            "keyCount": len(keys),
            "models": list(G.configured_models()),
            "minConfidence": float(settings.get("guard_min_confidence", 0.8)),
            "failClosed": bool(settings.get("guard_fail_closed")),
            "lockdown": (RUNTIME_DIR / "guard.lockdown").exists(),
        },
    }


FACECAM_TOOLS = {
    "name": "facecam-lock",
    "description": (
        "Read and control FaceCam Lock. Enrollment, welcome photos, and the TPM boot "
        "switch stay on the human commands. This API does not print face data or API keys."
    ),
    "tools": [
        {"name": "facecam_get", "description": "Enrollment, people, daemon, and anti-spoof state.", "command": ["facecam-lock", "api", "get"], "input": {"type": "object"}},
        {"name": "facecam_scan", "description": "Ask the daemon to scan the camera now.", "command": ["facecam-lock", "api", "scan"], "input": {"type": "object"}},
        {"name": "facecam_stop", "description": "Stop the current scan.", "command": ["facecam-lock", "api", "stop"], "input": {"type": "object"}},
        {"name": "facecam_lock", "description": "Lock the session.", "command": ["facecam-lock", "api", "lock"], "destructive": True, "input": {"type": "object"}},
        {
            "name": "facecam_guard",
            "description": "Read or switch the anti-spoof guard. action is status, on, off, or clear.",
            "command": ["facecam-lock", "api", "guard"],
            "input": {"type": "object", "properties": {"action": {"type": "string", "enum": ["status", "on", "off", "clear"]}}},
        },
        {
            "name": "facecam_person_remove",
            "description": "Remove an extra person. The owner cannot be removed here.",
            "command": ["facecam-lock", "api", "person"],
            "destructive": True,
            "input": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}, "action": {"type": "string", "enum": ["remove"]}}},
        },
    ],
}


def api_command(argv: list[str]) -> None:
    command = argv[0] if argv else "tools"
    body: dict = {}
    if len(argv) > 1 and argv[1]:
        try:
            body = json.loads(argv[1])
        except json.JSONDecodeError as exc:
            emit({"ok": False, "error": f"The JSON argument could not be read: {exc}"}, 1)
        if not isinstance(body, dict):
            emit({"ok": False, "error": "The JSON argument must be an object"}, 1)
    if command in ("tools", "schema", "help"):
        emit(FACECAM_TOOLS)
    if command == "get":
        emit(status_payload())
    if command == "scan":
        ok = send("scan")
        emit({"ok": ok, "message": "Scan started." if ok else "The daemon is not running."}, 0 if ok else 1)
    if command == "stop":
        ok = send("stop")
        emit({"ok": ok, "message": "Scan stopped." if ok else "The daemon is not running."}, 0 if ok else 1)
    if command == "lock":
        subprocess.run(["omarchy-system-lock"])
        emit({"ok": True, "message": "Locking the session."})
    if command == "guard":
        action = str(body.get("action") or "status")
        from core import guard as G
        from core.storage import StorageManager
        storage = StorageManager()
        if action == "status":
            emit(status_payload())
        if action == "on":
            if not G.load_keys():
                emit({"ok": False, "error": "Add a Gemini key first with facecam-lock guard setup."}, 1)
            storage.save_settings({"guard_enabled": True})
            emit({"ok": True, "message": "Guard on.", "guard": status_payload()["guard"]})
        if action == "off":
            storage.save_settings({"guard_enabled": False})
            emit({"ok": True, "message": "Guard off.", "guard": status_payload()["guard"]})
        if action == "clear":
            sent = send("guard_clear")
            (RUNTIME_DIR / "guard.lockdown").unlink(missing_ok=True)
            emit({"ok": True, "message": "Lockdown cleared." if sent else "Lockdown file cleared. The daemon is not running."})
        emit({"ok": False, "error": "action must be status, on, off, or clear."}, 1)
    if command == "person":
        from core.storage import StorageManager
        storage = StorageManager()
        if str(body.get("action") or "list") == "list":
            emit({"ok": True, "people": people_public(storage)})
        person_id = str(body.get("id") or "")
        if not person_id:
            emit({"ok": False, "error": "id is required to remove a person."}, 1)
        if person_id == "owner":
            emit({"ok": False, "error": "The owner stays enrolled. Remove them from the Face Unlock panel."}, 1)
        if storage.delete_person(person_id):
            emit({"ok": True, "message": f"Removed {person_id}.", "people": people_public(storage)})
        emit({"ok": False, "error": f"No removable person '{person_id}'."}, 1)
    emit({"ok": False, "error": "Use: facecam-lock api tools|get|scan|stop|lock|guard|person"}, 1)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "api":
        api_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "person":
        person_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "guard":
        guard_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "boot":
        script = BASE_DIR / "scripts" / "boot-unlock.sh"
        os.execv("/bin/bash", ["/bin/bash", str(script), *sys.argv[2:]])
    parser = argparse.ArgumentParser(prog="facecam-lock", description="Face unlock for the Omarchy lock screen")
    parser.add_argument("command", nargs="?", default="setup",
                        choices=["setup", "studio", "add", "retrain", "daemon", "scan", "stop", "status",
                                 "lock", "preview", "photo"])
    parser.add_argument("path", nargs="?", help="image file for `photo`")
    parser.add_argument("--person", default="owner", help="person id for `photo` (default: owner)")
    args = parser.parse_args()
    command = args.command

    if command in ("setup", "studio"):
        open_panel()
    elif command in ("add", "retrain"):
        open_panel(command)
    elif command == "preview":
        subprocess.run(["omarchy-shell", "lock", "preview"])
    elif command == "daemon":
        import facecamd
        sys.argv = [sys.argv[0]]
        facecamd.main()
    elif command in ("scan", "stop"):
        sys.exit(0 if send(command) else 1)
    elif command == "status":
        print_status()
    elif command == "lock":
        subprocess.run(["omarchy-system-lock"])
    elif command == "photo":
        set_photo(args.path, person_id=args.person)


def set_photo(path: str, person_id: str = "owner") -> None:
    """Set the photo shown with "Welcome back" once that person's face is matched."""
    if not path:
        sys.exit("usage: facecam-lock photo <image> [--person ID]  or  facecam-lock person photo <id> <image>")
    img_path = Path(path).expanduser()
    if not img_path.exists():
        sys.exit(f"Image file not found: {img_path}")

    from core.avatar import make_avatar
    from core.detector import FaceDetector
    from core.recognizer import FaceRecognizer
    from core.storage import StorageManager
    storage = StorageManager()

    if person_id == "owner":
        profile = storage.get_profile()
        target_name = storage.get_display_name(profile) or "owner"
    else:
        target_json = storage.people_dir / f"{person_id}.json"
        if not target_json.exists():
            sys.exit(f"No enrolled person '{person_id}'. See `facecam-lock person list`.")
        try:
            with open(target_json, "r", encoding="utf-8") as f:
                profile = json.load(f)
        except Exception as e:
            sys.exit(f"Could not read profile for '{person_id}': {e}")
        target_name = profile.get("display_name") or person_id

    if not profile:
        sys.exit(f"No enrolled profile found for '{person_id}'.")

    raw_bytes = img_path.read_bytes()
    jpeg, score, face_found = make_avatar(raw_bytes, FaceDetector(), FaceRecognizer(), profile)
    saved_path = storage.save_person_avatar(person_id, jpeg)
    print(f"Saved welcome photo for {target_name} ({person_id}) → {saved_path}")

    if not face_found:
        print("No face found in the photo; used a centre crop.")
    elif score is not None:
        if score >= 0.38:
            print(f"Photo matches {target_name}'s enrolled face (similarity {score:.2f}).")
        else:
            print(f"Note: Photo similarity is {score:.2f} (different pose/lighting); saved anyway.")


if __name__ == "__main__":
    main()
