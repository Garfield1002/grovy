"""`grovy mcp`: grovy's commands as MCP tools, over stdio (docs/commands.md, "Surfaces").

Off by default: nothing starts it but an MCP client configured to (`claude mcp add grovy -- grovy mcp`). Sessions are
meant to use the CLI and `import grovy` instead (a tool list in every context is what the short hint avoids); this
is for clients that only speak MCP. Each tool is one command: its name with "." as "_" (session.list ->
session_list), its argument schema as the input schema (domain types such as a session's name become strings), its
doc as the description. A call goes through grovy's socket like `grovy call` does, so the caller is who runs this
(a session's own socket inside one: its grants apply) and user-only commands are left out.

A minimal server (JSON-RPC 2.0, one message per line): initialize, ping, tools/list, tools/call. Not done: the
tool list changing (no notifications: restart it after plugins change), streams, watches, resources and prompts.
Results are the command's JSON as text.
"""
import json
import sys

from . import cmdclient

PROTOCOL = "2025-06-18"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")   # what this server speaks (the same small subset in each)
CALL_TIMEOUT = 600.0   # a call a grant holds for the user's OK waits on the phone


class MethodNotFound(Exception):
    pass


class InvalidParams(Exception):
    pass


def tool_name(cmd):
    return cmd.replace(".", "_")


def input_schema(s):
    """A command's argument schema as plain JSON Schema: a domain type ($ref) is a string, a twig function its source."""
    if not isinstance(s, dict):
        return {} if s is True else s
    if "$ref" in s:
        out = {"type": "string"}
        doc = s.get("description") or s["$ref"].split(":", 1)[-1]
        out["description"] = doc
        return out
    if "fn" in s:
        return {"type": "string", "description": (s.get("description") or "a function") + " (twig source)"}
    out = {}
    for k, v in s.items():
        if k == "properties" and isinstance(v, dict):
            out[k] = {p: input_schema(x) for p, x in v.items()}
        elif k in ("items", "additionalProperties") and isinstance(v, dict):
            out[k] = input_schema(v)
        elif k in ("prefixItems", "oneOf") and isinstance(v, list):
            out[k] = [input_schema(x) for x in v]
        else:
            out[k] = v
    return out


def list_tools():
    """(tools, {tool name: command}). Asks grovyd for the commands now."""
    tools, names = [], {}
    for c in cmdclient.call("command.list", timeout=10.0):
        if c.get("user_only"):
            continue   # the phone's alone: a call would only be refused
        name = tool_name(c["name"])
        if name in names:   # two commands that differ only by "." and "_" (a.b_c, a_b.c): the first one wins
            print(f"grovy mcp: {c['name']} is left out: its tool name {name} is {names[name]}'s", file=sys.stderr)
            continue
        d = cmdclient.call("command.get", name=c["name"], timeout=10.0)
        schema_ = input_schema(d.get("args") or {"type": "object"})
        schema_.setdefault("type", "object")
        tools.append({"name": name, "description": d.get("doc") or c["name"], "inputSchema": schema_,
                      "annotations": {"title": c["name"], "readOnlyHint": bool(d.get("read")),
                                      "destructiveHint": bool(d.get("destructive"))}})
        names[name] = c["name"]
    return tools, names


class Server:
    def __init__(self, out=None):
        self.out = out or sys.stdout
        self.names = None

    def send(self, msg):
        self.out.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.out.flush()

    def handle(self, msg):
        """One JSON-RPC message: the reply (None for a notification)."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                    "error": {"code": -32600, "message": "not a JSON-RPC 2.0 request"}}
        if "id" not in msg:
            return None   # a notification (notifications/initialized, cancelled): nothing to answer
        mid, method, params = msg["id"], msg["method"], msg.get("params") or {}
        try:
            result = self.dispatch(method, params if isinstance(params, dict) else {})
        except MethodNotFound as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": str(e)}}
        except InvalidParams as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": str(e)}}
        except cmdclient.CommandError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{e.code}: {e.message}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def dispatch(self, method, params):
        if method == "initialize":
            want = params.get("protocolVersion")
            return {"protocolVersion": want if want in PROTOCOLS else PROTOCOL,   # else ours: the client decides
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "grovy", "version": "1"},
                    "instructions": "grovy's commands (sessions, pages, ...). `grovy help` on the command line "
                                    "says the same in more words."}
        if method == "ping":
            return {}
        if method == "tools/list":
            tools, self.names = list_tools()
            return {"tools": tools}
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(args, dict):
                raise InvalidParams("tools/call: a name and an object of arguments")
            if self.names is None or name not in self.names:
                self.names = list_tools()[1]
            cmd = self.names.get(name)
            if cmd is None:
                raise InvalidParams(f"no tool {name!r}")
            try:
                res = cmdclient.call(cmd, args, timeout=CALL_TIMEOUT)
            except cmdclient.CommandError as e:   # the command's failure is the tool's result, for the model to read
                err = {"code": e.code, "message": e.message, **({"data": e.data} if e.data is not None else {})}
                return {"content": [{"type": "text", "text": json.dumps({"error": err}, ensure_ascii=False)}],
                        "isError": True}
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": False}
        raise MethodNotFound(f"method not found: {method}")

    def serve(self, src=None):
        """Lines from `src` (bytes or text; stdin's bytes by default) until it ends. One bad line never ends it."""
        for line in (src if src is not None else sys.stdin.buffer):
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            try:
                reply = self.handle(msg)
            except Exception as e:   # an odd reply from grovyd, a deep value...: answered, and the server goes on
                mid = msg.get("id") if isinstance(msg, dict) and isinstance(msg.get("id"), (str, int)) else None
                reply = {"jsonrpc": "2.0", "id": mid,
                         "error": {"code": -32603, "message": f"internal error: {type(e).__name__}: {e}"}}
            if reply is not None:
                try:
                    self.send(reply)
                except (ValueError, RecursionError, TypeError) as e:
                    self.send({"jsonrpc": "2.0", "id": reply.get("id"),
                               "error": {"code": -32603, "message": f"internal error: {type(e).__name__}"}})
        return 0


def cmd_mcp(a):
    try:
        return Server().serve()
    except KeyboardInterrupt:
        return 130
