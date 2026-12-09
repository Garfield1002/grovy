"""grovy's built-in file-sharing plugin: a session's Claude can hand the user a file to download on the phone.

    grovy x share FILE [--caption TEXT]

prints a ```widget block (a "file" card) for Claude to put in its reply; tapping it downloads the file. The file is
NOT copied: grovy serves it straight from its path on disk (grovy.download), behind grovy's login, always as an
attachment and never rendered (so an arbitrary file can't run as a page on grovy's origin). The offer points at a
path, so the file must still be there when the user taps; a session's own files are the point (a report, a CSV, a
zip, a log it just made). A plugin of your own named share.py (~/.config/grovy/plugins/) replaces this one.
"""
import json
import os
import stat

NAME_MAX = 120
CAPTION_MAX = 300


def setup(grovy):
    @grovy.command
    def share(cmd):
        file, caption, args = None, None, list(cmd.args)
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("--caption", "-c"):
                caption = args[i + 1] if i + 1 < len(args) else ""
                i += 2
            elif a == "--" and file is None and i + 1 < len(args):
                file = args[i + 1]   # everything after -- is the file name, even if it starts with -
                i += 2
            elif file is None and not a.startswith("-"):
                file = a
                i += 1
            else:
                return 2, f"share: unexpected argument {a!r}\nusage: grovy x share FILE [--caption TEXT]"
        if not file:
            return 2, "usage: grovy x share FILE [--caption TEXT]"
        base = cmd.cwd if cmd.cwd and os.path.isabs(cmd.cwd) else os.getcwd()
        # canonical once: the grants decide on this path and the file offered is this one (a symlink swapped after
        # the check can't change what is served)
        path = os.path.realpath(os.path.expanduser(file) if not os.path.isabs(file) and file.startswith("~")
                                else file if os.path.isabs(file) else os.path.join(base, file))
        # what share.new does: its grants decide (a session they deny it can't offer a file this way either)
        cmd.check("new", dict({"path": path}, **({"caption": caption} if caption is not None else {})))
        try:
            spec = offer(path, caption, cmd.session)
        except OSError as e:
            return 1, f"share: can't read {file}: {e}"
        except ValueError:
            return 2, f"share: not a regular file: {file}"
        return "```widget\n" + json.dumps(spec, ensure_ascii=False) + "\n```"

    def offer(path, caption, session):
        """The file widget offering `path` (absolute) as a download. OSError: can't read it; ValueError: not a file."""
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(path)
        name = os.path.basename(path)
        url = grovy.download(path, name=name, session=session)
        spec = {"type": "file", "name": name[:NAME_MAX], "size": st.st_size, "url": url}
        if caption:
            spec["caption"] = caption[:CAPTION_MAX]
        return spec

    # The same as a command (docs/commands.md): `grovy share new report.csv --caption ...`, grovy.call("share.new").
    # Its answer is the widget's JSON itself, not a block (the help points Claude at `grovy x share`, which prints the
    # block to paste); the path is relative to where it runs.
    def new(call):
        try:
            # the identified calling session, never one a caller only claims to be in
            return offer(call.args["path"], call.args.get("caption"), call.session)
        except OSError as e:
            raise grovy.Error("not_found", f"share: can't read {call.args['path']}: {e.strerror or e}")
        except ValueError:
            raise grovy.Error("invalid", f"share: not a regular file: {call.args['path']}")

    grovy.define("new", new, {"type": "object", "required": ["path"], "properties": {
        "path": {"$ref": "grovy:path", "description": "the file: an absolute path (from the CLI, relative to where it runs)"},
        "caption": {"type": "string", "maxLength": CAPTION_MAX, "description": "a line under it"}}},
        doc="Offer a file to download on the phone: the file widget to put in a ```widget block of a reply. Served "
            "from its path (not copied), so it must still be there when the user taps.")
