"""The session badge of the GitHub plugin: GET /api/x/github/current (the PR of the branch a session works on) and the
badge in extensions/github.js. Uses the fake gh and the local repositories of tests/test_github.py."""
from _base import *  # noqa: F401,F403
from _base import ev  # noqa: F401

import pathlib

import test_github as tg
from test_github import gitc

URL = "https://github.com/acme/widget/pull/%d"


def pr(n=7, state="OPEN", **kw):   # what `gh pr view --json ...` answers
    return dict({"number": n, "title": f"PR {n}", "url": URL % n, "state": state, "isDraft": False,
                 "mergeable": "MERGEABLE", "statusCheckRollup": []}, **kw)


def head(owner, branch, repo="acme/widget"):   # the REST request that finds the PRs of one head
    return f"repos/{repo}/pulls?head={owner}:{branch}&state=all&per_page=5"


class BadgeCase(tg.GithubCase):
    def setUp(self):
        super().setUp()
        gitc(self.repo, "checkout", "-q", "-b", "feat")
        self.rule(["repo", "view"], {"parent": None})
        self.rule(["api"], [])   # nothing found, unless a test says otherwise

    def has_pr(self, branch, view, owner="acme", repo="acme/widget", updated="2026-12-01T00:00:00Z"):
        """GitHub knows this PR for the head OWNER:BRANCH of REPO, and gh shows it as `view`."""
        self.rule(["api", head(owner, branch, repo)], [{"number": view["number"], "state": view["state"].lower(),
                                                       "updated_at": updated}])
        self.rule(["pr", "view", str(view["number"]), f"github.com/{repo}"], view)

    def current(self, **kw):
        return self.ok("GET", "current", session="a", **kw)["pr"]

    def argvs(self, *start):
        return [c["argv"] for c in self.calls() if c["argv"][:len(start)] == list(start)]


class TestCurrentPr(BadgeCase):
    def test_the_pr_of_the_branch(self):
        self.has_pr("feat", pr())
        got = self.current()
        self.assertEqual((got["number"], got["state"], got["url"], got["repo"], got["slug"]),
                         (7, "open", URL % 7, "github.com/acme/widget", "acme/widget"))
        self.assertEqual(self.argvs("pr", "list"), [])   # asked for that head, not for a repository's PRs
        self.assertTrue(all(c["cwd"] != self.repo for c in self.calls()))   # gh never runs inside the repository

    def test_states_and_their_order(self):
        ok = [{"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        bad = [{"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}]
        for i, (kw, want) in enumerate([({}, "open"), ({"isDraft": True}, "draft"), ({"statusCheckRollup": ok}, "open"),
                         ({"isDraft": True, "statusCheckRollup": bad}, "failing"),
                         ({"mergeable": "CONFLICTING", "statusCheckRollup": bad}, "conflicts"),
                         ({"state": "CLOSED", "mergeable": "CONFLICTING"}, "closed"),
                         ({"state": "MERGED", "isDraft": True}, "merged")]):
            branch = f"b{i}"   # answers are kept per branch: a new one each time
            gitc(self.repo, "checkout", "-q", "-b", branch)
            self.has_pr(branch, pr(**kw))
            self.assertEqual(self.current()["state"], want, kw)

    def test_no_pr_and_nothing_to_look_up(self):
        self.assertIsNone(self.current())
        gitc(self.repo, "checkout", "-q", "--detach")
        n = len(self.calls())
        self.assertIsNone(self.current())
        self.assertEqual(len(self.calls()), n)   # a detached HEAD has no branch to ask about
        self.assertEqual(self.ok("GET", "current", session="b")["repo"], False)   # not a repository

    def test_an_open_pr_beats_a_later_closed_one(self):
        self.rule(["api", head("acme", "feat")], [{"number": 5, "state": "closed", "updated_at": "2026-12-02T00:00:00Z"},
                                                   {"number": 6, "state": "open", "updated_at": "2026-11-01T00:00:00Z"}])
        self.rule(["pr", "view", "6"], pr(6))
        self.assertEqual(self.current()["number"], 6)

    def test_answers_are_kept_per_branch_for_a_minute_and_fresh_waits_a_few_seconds(self):
        self.has_pr("feat", pr())
        self.current(); self.current(); self.current(fresh="1")
        self.assertEqual(len(self.argvs("pr", "view")), 1)
        gitc(self.repo, "checkout", "-q", "-b", "feat2")   # another branch is another question
        self.has_pr("feat2", pr(9))
        self.assertEqual(self.current()["number"], 9)
        real = time.monotonic
        with mock.patch.object(time, "monotonic", lambda: real() + self.mod.CURRENT_FRESH + 1):
            self.current(fresh="1")
        self.assertEqual(len(self.argvs("pr", "view")), 3)   # feat, feat2, then feat2 again (fresh, past 5 s)

    def test_the_answer_is_kept_per_set_of_remotes_too(self):
        """Another clone of the repository, or a fork remote added since, is another question."""
        self.has_pr("feat", pr(7), owner="me")
        self.assertIsNone(self.current())   # no remote of ours is `me`'s: nothing
        gitc(self.repo, "remote", "add", "mine", "git@github.com:me/widget.git")
        self.assertEqual(self.current()["number"], 7)   # not the answer kept a moment ago

    def test_a_hiccup_is_an_error_not_no_pr(self):
        self.rule(["api"], "", code=1, err="error connecting to api.github.com")
        code, _ = self.call("GET", "current", session="a")
        self.assertEqual(code, 502)
        self.has_pr("feat", pr())
        self.assertEqual(self.current()["number"], 7)   # the failure wasn't kept

    def slow_poll(self):
        """A badge lookup that takes 1.5 s, running in a thread."""
        self.rule(["api"], [], sleep=1.5)
        self.rule(["pr", "list"], [])
        self.rule(["repo", "view", "github.com/acme/widget", "nameWithOwner"], {"url": "https://github.com/acme/widget"})
        t = threading.Thread(target=lambda: self.call("GET", "current", session="a"))
        t.start()
        time.sleep(0.5)
        return t

    def test_badge_polls_have_their_own_slot_and_a_busy_one_is_turned_away_at_once(self):
        """A slow poll holds the badge's one slot, not one of the plugin's BUSY_MAX: a second poll is turned away at once
        (naming the badge's limit, nothing waits in a daemon route slot) while the PR list still answers."""
        t = self.slow_poll()
        started = time.monotonic()
        code, res = self.call("GET", "current", session="a")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(code, 503)
        self.assertIn("1 GitHub requests are still running", res["error"])
        self.assertEqual(self.call("GET", "prs", session="a")[0], 200)
        t.join()
        self.assertEqual(self.call("GET", "current", session="a")[0], 200)   # the slot is free again

    def test_the_users_own_fork_is_asked_about_before_the_alphabet(self):
        gitc(self.repo, "remote", "set-url", "origin", "git@github.com:zed/widget.git")
        gitc(self.repo, "remote", "add", "upstream", "git@github.com:acme/widget.git")
        for name, owner in (("a1", "alice"), ("a2", "bob"), ("a3", "carol")):
            gitc(self.repo, "remote", "add", name, f"git@github.com:{owner}/widget.git")
        self.has_pr("feat", pr(4), owner="zed")
        self.assertEqual(self.current()["number"], 4)
        asked = [a[-1] for a in self.argvs("api")]
        self.assertEqual(asked[:2], [head("acme", "feat"), head("zed", "feat")])   # the repository's owner, then origin's
        self.assertEqual(len(asked), self.mod.OWNERS_MAX)

    def test_only_a_few_remote_owners_are_asked_about(self):
        for i in range(9):
            gitc(self.repo, "remote", "add", f"r{i}", f"git@github.com:user{i}/widget.git")
        self.current()
        asked = [a[-1] for a in self.argvs("api")]
        self.assertEqual(len(asked), self.mod.OWNERS_MAX)
        self.assertIn(head("acme", "feat"), asked)   # the repository's own owner is always one

    def test_a_review_sessions_answer_is_kept_too(self):
        sha = self.push_pr({"app.py": "one\nTWO\nthree\n"})
        self.pr_view(sha)
        name = self.ok("POST", "ask", repo="acme/widget", number=7, head=sha)["started"]
        with self.store.lock:
            self.store.sessions[name] = dict(self.store.sessions["a"], cwd=self.store.issues[name]["worktree"])
        self.rule(["pr", "view", "7", "--json", self.mod.CURRENT_FIELDS], pr(7))
        n = len(self.argvs("pr", "view", "7", "--json", self.mod.CURRENT_FIELDS))
        for _ in range(3):
            self.ok("GET", "current", session=name)
        self.assertEqual(len(self.argvs("pr", "view", "7", "--json", self.mod.CURRENT_FIELDS)), n + 1)

    def test_a_merge_empties_the_kept_answers(self):
        self.has_pr("feat", pr())
        self.assertEqual(self.current()["state"], "open")
        sha = "b" * 40
        self.rule(["pr", "merge"], "merged")
        self.rule(["repo", "view", "github.com/acme/widget"], {"viewerPermission": "WRITE"})
        self.ok("POST", "merge", repo="acme/widget", number=7, head=sha, method="squash")
        self.has_pr("feat", pr(7, "MERGED"))
        self.assertEqual(self.current(fresh="1")["state"], "merged")   # not the answer kept a moment ago


class TestReady(BadgeCase):
    def test_ready_for_review_takes_a_draft_out_of_draft_and_the_badge_follows(self):
        self.has_pr("feat", pr(7, isDraft=True))
        self.assertEqual(self.current()["state"], "draft")
        self.rule(["pr", "ready", "7"], "")
        self.ok("POST", "ready", repo="acme/widget", number=7)
        self.assertEqual(self.argvs("pr", "ready")[0][-2:], ["-R", "github.com/acme/widget"])
        self.has_pr("feat", pr(7))
        self.assertEqual(self.current()["state"], "open")   # not the draft answer kept a moment ago

    def test_ready_refuses_bad_input_and_reports_what_github_says(self):
        self.assertEqual(self.call("POST", "ready", repo="acme/widget", number="x; rm")[0], 400)
        self.assertEqual(self.call("POST", "ready", repo="acme/widget")[0], 400)
        self.assertEqual(self.argvs("pr", "ready"), [])
        self.rule(["pr", "ready"], "", code=1, err="GraphQL: Resource not accessible by integration")
        code, res = self.call("POST", "ready", repo="acme/widget", number=7)
        self.assertEqual(code, 502)
        self.assertIn("Resource not accessible", res["error"])


class TestForkPrs(BadgeCase):
    def test_a_fork_pr_found_upstream_by_its_head_owner(self):
        """origin is the user's fork, upstream the project: gh's own order makes upstream the repository, and the
        head is asked for on each remote's owner, never on another fork's."""
        gitc(self.repo, "remote", "set-url", "origin", "git@github.com:me/widget.git")
        gitc(self.repo, "remote", "add", "upstream", "git@github.com:acme/widget.git")
        self.has_pr("feat", pr(4), owner="me")
        got = self.current()
        self.assertEqual((got["number"], got["repo"]), (4, "github.com/acme/widget"))
        asked = [a[-1] for a in self.argvs("api")]
        self.assertEqual(sorted(asked), sorted([head("acme", "feat"), head("me", "feat")]))

    def test_a_clone_of_a_fork_looks_in_the_parent_once(self):
        gitc(self.repo, "remote", "set-url", "origin", "git@github.com:me/widget.git")
        self.rule(["repo", "view", "github.com/me/widget"], {"parent": {"name": "widget", "owner": {"login": "acme"}}})
        self.has_pr("feat", pr(4), owner="me")   # in acme/widget, from me's fork
        got = self.current()
        self.assertEqual((got["number"], got["repo"]), (4, "github.com/acme/widget"))   # the review opens there
        gitc(self.repo, "checkout", "-q", "-b", "other")
        self.assertIsNone(self.current())
        self.assertEqual(len(self.argvs("repo", "view")), 1)   # a repository's parent is asked once

    def test_a_parent_without_a_name_is_no_parent(self):
        self.rule(["repo", "view"], {"parent": {"owner": {"login": "acme"}}})
        self.assertIsNone(self.current())


class TestReviewSessionBadge(BadgeCase):
    def test_a_review_session_shows_the_pr_it_reviews(self):
        sha = self.push_pr({"app.py": "one\nTWO\nthree\n"})
        self.pr_view(sha)
        name = self.ok("POST", "ask", repo="acme/widget", number=7, head=sha)["started"]
        with self.store.lock:
            self.store.sessions[name] = dict(self.store.sessions["a"], cwd=self.store.issues[name]["worktree"])
        self.rule(["pr", "view", "7", "--json"], pr(7, "MERGED"))
        got = self.ok("GET", "current", session=name)["pr"]
        self.assertEqual((got["number"], got["state"]), (7, "merged"))


HARNESS = r"""
class El { constructor(tag, attrs = {}) { this.tag = tag; this.attrs = {...attrs}; this.kids = []; this.isConnected = true;
    this.hidden = "hidden" in attrs; }
  append(...ks) { for (const k of ks) if (k != null) this.kids.push(k); }
  replaceChildren(...ks) { this.kids = []; this.append(...ks); }
  setAttribute(k, v) { this.attrs[k] = v; } removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(n, f) { (this.ls ||= {})[n] = f; } cloneNode() { const e = new El(this.tag, this.attrs); e.kids = this.kids.map(k => typeof k === "string" ? k : k.cloneNode()); return e; } querySelector() { return null; } get classList() { const t = this; return { toggle(c, on) { const cs = new Set((t.attrs.class || "").split(/\s+/).filter(Boolean)); (on ?? !cs.has(c)) ? cs.add(c) : cs.delete(c); t.attrs.class = [...cs].join(" "); } }; } get children() { return this.kids; } scrollIntoView() {} focus() {} after(n) { this.after_ = n; } remove() {}
  get parentNode() { return this; } get selectedOptions() { return [{textContent: "squash and merge"}]; } }
const docListeners = {};
globalThis.document = {createElementNS: (ns, t) => new El(t), createElement: t => new El(t),
  addEventListener: (n, f) => { (docListeners[n] ||= []).push(f); }};
globalThis.window = globalThis; globalThis.addEventListener = () => {}; globalThis.location = {hash: "", origin: "http://x", pathname: "/"};
const h = (tag, attrs, ...kids) => { const e = new El(tag, attrs || {}); e.append(...kids.flat().filter(k => k !== false)); return e; };
const slots = {header: new El("div"), composer: new El("div")}, on = {}, calls = [], opened = [], timers = new Map();   // timers: setInterval stand-ins
let timerId = 0;
const later = [], realSetTimeout = globalThis.setTimeout;   // a 5 s retry is captured, not waited for
globalThis.setTimeout = (f, ms, ...a) => ms === 5000 ? later.push(f) : realSetTimeout(f, ms, ...a);
globalThis.setInterval = (f, ms) => { timers.set(++timerId, [f, ms]); return timerId; };
globalThis.clearInterval = id => timers.delete(id);
let answer = () => ({pr: null}), session = "a";
let machineList = [{name: null, state: "online", local: true}];   // one machine: this computer
const hasPlugin = {}, sent = [], menus = {};   // menus: label -> run
const openInbox = () => menus["GitHub pull requests"]();   // sent: {path, body, opts} of every grovy.api call
const noop = () => {};
const grovy = new Proxy({h, css: noop, md: t => ({childNodes: [String(t)], firstChild: null}), slot(n) { return slots[n]; }, on(n, f) { (on[n] ||= []).push(f); },
  get session() { return session; },
  machineOf: n => { const i = String(n || "").indexOf(":"); return i > 0 ? n.slice(0, i) : null; },
  machines: () => machineList, machineHas: (m, plugin) => m == null || !(m in hasPlugin) ? null : hasPlugin[m],
  api(path, body, opts) { calls.push(path); sent.push({path, body, opts}); return Promise.resolve().then(() => answer(path, body, opts)); },
  sheet(...kids) { opened.push(kids.flat().filter(k => k != null && k !== "")); },
  menu(label, fn) { menus[label] = fn; },
  extension(name, setup) { setup(grovy); }}, {get: (t, k) => k in t ? t[k] : noop});
const update = st => on.update.forEach(f => f(st));
const route = () => on.route.forEach(f => f());   // the extension has other route handlers too
const flush = () => new Promise(r => realSetTimeout(r, 0));
const badge = () => { const b = slots.header.kids.find(k => k.attrs.class === "gh-badge"); return b && !b.hidden ? b : null; };
const text = e => e.kids.map(k => typeof k === "string" ? k : text(k)).join("");
const paths = e => e.kids.filter(k => k.tag === "path").map(k => k.attrs.d);
"""


def open_src(fn):
    """The source of `function fn(...) {...}` from extensions/github.js, for running one function in node."""
    with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
        src = f.read()
    a = src.index("  function " + fn + "(")
    return src[a:src.index("\n  }\n", a) + 5]


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestGithubText(unittest.TestCase):
    """The GitHub-flavoured text of a PR's description and comments (the pure functions of extensions/github.js)."""

    def run_gfm(self, body):
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            src = f.read()
        code = src[src.index("// gfm:begin"):src.index("// gfm:end")]
        out = subprocess.run(["node", "-e", code + "\nconsole.log(JSON.stringify((() => {" + body + "})()));"],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def md(self, text):
        return self.run_gfm("return htmlToMarkdown(%s);" % json.dumps(text))

    def test_comments_are_dropped_but_not_in_code(self):
        self.assertEqual(self.md("a <!-- gone\nlong --> b"), "a  b")
        self.assertEqual(self.md("<!-- never closed\nstill gone"), "")
        self.assertEqual(self.md("`<!-- kept -->` and\n```\n<!-- kept too -->\n```"), "`<!-- kept -->` and\n```\n<!-- kept too -->\n```")

    def test_a_pr_template_comment_hides_everything_in_it_even_a_details_block(self):
        body = "## Summary\n<!-- Describe the change.\n<details>\n<summary>hidden</summary>\nx\n</details>\n-->\nReal text <!-- inline -->here"
        self.assertEqual(self.run_gfm("return stripComments(%s);" % json.dumps(body)),
                         "## Summary\n\nReal text here")
        r = self.run_gfm("return ghBlocks(stripComments(%s)).map(b => b.md ?? 'DETAILS');" % json.dumps(body))
        self.assertEqual(r, ["## Summary\n\nReal text here"])   # no details block came out of the comment
        self.assertEqual(self.md(body), "## Summary\n\nReal text here")
        self.assertEqual(self.run_gfm("return stripComments(%s);" % json.dumps("`<!--` kept <!-- gone -->")), "`<!--` kept ")

    def test_a_lone_angle_bracket_is_not_a_tag(self):
        self.assertEqual(self.md("<pre>if (a < b) { return c > d; }</pre>"), "\n\n```\nif (a < b) { return c > d; }\n```\n\n")
        self.assertEqual(self.md('<a href="https://x.io">1 < 2 and 3 > 2</a>'), "[1 < 2 and 3 > 2](https://x.io)")
        self.assertEqual(self.md("<pre>x &lt; y</pre>"), "\n\n```\nx < y\n```\n\n")

    def test_a_stray_backtick_does_not_hide_a_comment_after_a_blank_line(self):
        body = "don`t forget\n\n<!-- long PR template instructions -->\n\nrun `make`"
        self.assertEqual(self.md(body), "don`t forget\n\n\n\nrun `make`")
        self.assertEqual(self.md("a `<!-- code -->` b"), "a `<!-- code -->` b")   # a real span still protects it
        self.assertEqual(self.md("a `x\ny` <!-- gone -->"), "a `x\ny` ")   # a span may take two lines

    def test_html_subset_becomes_markdown(self):
        for html, want in [("<b>x</b> <strong>y</strong>", "**x** **y**"), ("<i>x</i><em>y</em>", "*x**y*"),
                           ("<del>x</del>", "~~x~~"), ("<kbd>Ctrl</kbd>", "`Ctrl`"), ("a<br>b<br/>c", "a\nb\nc"),
                           ("H<sub>2</sub>O<sup>x</sup>", "H2Ox"), ("<h2>Title</h2>", "\n\n## Title\n\n"),
                           ("<li>one</li><li>two</li>", "\n- one\n- two"), ("- [ ] todo\n- [x] done", "- ☐ todo\n- ☑ done"),
                           ('<a href="https://x.io/a?b=1">site</a>', "[site](https://x.io/a?b=1)"),
                           ("![shot](https://x.io/s.png)", "[🖼 shot](https://x.io/s.png)"),
                           ('<img src="https://x.io/s.png" alt="shot" width=3>', "🖼 shot"),
                           ('<a href="https://x.io"><img src="https://x.io/b.svg" alt="build"></a>', "[🖼 build](https://x.io)"),
                           ("[![build](https://x.io/b.svg)](https://x.io/ci)", "[🖼 build](https://x.io/ci)"),
                           ("&lt;T&gt; &amp; &#65; &nbsp;|", "<T> & A  |")]:
            self.assertEqual(self.md(html), want, html)

    def test_what_is_not_whitelisted_is_never_live(self):
        self.assertEqual(self.md('<a href="javascript:alert(1)">click</a>'), "click")   # no scripted link
        self.assertEqual(self.md('<a href="data:text/html,x">d</a> <a>none</a>'), "d none")
        self.assertEqual(self.md("a<script>alert(1)</script>b<style>x{}</style>c"), "abc")
        self.assertEqual(self.md("<iframe src=x></iframe>ok"), "ok")
        self.assertEqual(self.md("a Vec<T> and 1 < 2 > 0, <unknown>x</unknown>"), "a Vec<T> and 1 < 2 > 0, <unknown>x</unknown>")

    def test_code_is_left_alone(self):
        text = "`<b>x</b>` and\n```html\n<details><b>y</b>&lt;\n```\n~~~\n- [ ] z\n~~~"
        self.assertEqual(self.md(text), text)

    def test_details_blocks(self):
        blocks = lambda t: self.run_gfm("return ghBlocks(%s);" % json.dumps(t))
        self.assertEqual(blocks("intro\n<details>\n<summary>More</summary>\n\nbody **x**\n\n</details>\noutro"), [
            {"md": "intro"}, {"details": {"open": False, "summary": "More", "body": "\n\nbody **x**\n\n"}}, {"md": "outro"}])
        self.assertEqual(blocks("<details open><summary>S</summary>inline</details> after")[0]["details"],
                         {"open": True, "summary": "S", "body": "inline"})
        self.assertEqual(blocks("<details open><summary>S</summary>inline</details> after")[1], {"md": " after"})
        nested = blocks("<details><summary>a</summary>\n<details><summary>b</summary>\nx\n</details>\ny\n</details>")
        self.assertEqual(len(nested), 1)
        self.assertIn("<details><summary>b</summary>", nested[0]["details"]["body"])
        self.assertIn("y", nested[0]["details"]["body"])
        self.assertEqual(blocks("<details>\n<summary>s</summary>\nnever closed")[0]["details"]["body"], "\nnever closed")
        self.assertEqual(blocks("<details><summary>no body</summary></details>")[0]["details"],
                         {"open": False, "summary": "no body", "body": ""})

    def test_details_become_real_details_elements(self):
        r = self.run_gfm(r"""
const on = (c, n) => c ? {[n]: ""} : {};
const h = (tag, attrs, ...kids) => ({tag, attrs: attrs || {}, kids: kids.flat()});
const mdOpts = [];
const grovy = {md: (t, o) => { mdOpts.push(o); const kids = t.split(/\n\n+/).filter(x => x.trim()).map(x => ({nodeName: "P", text: x.trim(), childNodes: [x.trim()]}));
  return {childNodes: kids, firstChild: kids[0] || null}; }};
const brief = n => n.tag ? [n.tag, n.attrs.class, "open" in n.attrs, n.kids.map(brief)] : n.text ?? n;
""" + open_src("ghNodes") + r"""
const nodes = ghNodes("hello\n\n<details open>\n<summary>Why <b>so</b></summary>\n\ninside\n\n<details><summary>deeper</summary>\nx\n</details>\n</details>").map(brief);
return {nodes, opts: [...new Set(mdOpts.map(o => JSON.stringify(o)))]};""")
        self.assertEqual(r["nodes"], ["hello", ["details", "gh-det", True, [
            ["summary", None, False, ["Why **so**"]], "inside",
            ["details", "gh-det", False, [["summary", None, False, ["deeper"]], "x"]]]]])
        # a PR's text is untrusted: every piece is rendered with widgets off (no ```widget buttons filling your message box)
        self.assertEqual(r["opts"], ['{"widgets":false}'])

    def test_details_inside_code_are_not_blocks(self):
        blocks = self.run_gfm("return ghBlocks(%s);" % json.dumps("```\n<details>\nx\n```\ntext"))
        self.assertEqual(blocks, [{"md": "```\n<details>\nx\n```\ntext"}])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestBadgePage(unittest.TestCase):
    def run_js(self, body):
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            src = f.read()
        out = subprocess.run(["node", "-e", HARNESS + src + "\n(async () => {" + body + "})().catch(e => { console.error(e); process.exit(1); });"],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    PANE = r"""
const labels = root => { const out = []; const walk = n => { if (!(n instanceof El)) return;
  if (n.attrs.class && /gh-label/.test(n.attrs.class)) out.push(text(n));
  if (n.tag === "button") out.push("button:" + text(n)); n.kids.forEach(walk); }; walk(root); return out; };
const payload = extra => Object.assign({repo: {full: "github.com/acme/widget"}, number: 7, title: "T", author: "ada", viewer: "bob",
  state: "OPEN", draft: false, head: "feat", base: "main", head_sha: "a".repeat(40), permission: "WRITE", methods: ["squash"],
  method: "squash", files: [], checks: [], check_counts: {}, reviews: [], comments: [], inline: [], labels: [], sessions: [],
  local: false, body: "x"}, extra);
const openWith = async extra => {   // the PR pane, opened by tapping the session's badge
  answer = p => p.startsWith("/api/x/github/pr?") ? payload(extra) : p.startsWith("/api/x/github/diff") ? {diff: ""}
    : p.startsWith("/api/x/github/current") ? {pr: {number: 7, state: "open", title: "T", repo: "github.com/acme/widget", url: "https://github.com/acme/widget/pull/7"}} : {};
  route(); await flush();
  opened.length = 0; calls.length = 0;
  badge().onclick(); await flush(); await flush();
  const sheet = opened[opened.length - 1];
  return labels(sheet[sheet.length - 1]);
};
"""

    def test_a_draft_gets_ready_for_review_not_merge(self):
        r = self.run_js(self.PANE + r"""
const draft = await openWith({draft: true}), open = await openWith({}), readOnly = await openWith({draft: true, permission: "READ", viewer: "ada"}),
  stranger = await openWith({draft: true, permission: "READ"});
console.log(JSON.stringify({draft, open, readOnly, stranger}));""")
        has = lambda labels, x: x in labels
        self.assertTrue(has(r["draft"], "button:Ready for review") and not has(r["draft"], "Merge"))
        self.assertFalse(has(r["draft"], "button:Merge"))
        self.assertTrue(has(r["open"], "Merge") and has(r["open"], "button:Merge"))
        self.assertFalse(has(r["open"], "button:Ready for review"))
        self.assertTrue(has(r["readOnly"], "button:Ready for review"))   # your own PR: you may mark it ready
        self.assertFalse(has(r["stranger"], "button:Ready for review"))   # no write access, not yours: nothing to tap

    def test_ready_asks_first_then_calls_the_plugin(self):
        r = self.run_js(self.PANE + r"""
await openWith({draft: true});
const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
const btn = find(root, n => n.tag === "button" && text(n) === "Ready for review");
calls.length = 0;
btn.attrs.onclick(); await flush();                                  // the confirm opens under the button (a stub: after_)
const box = btn.after_, asked = !!box, before = calls.filter(c => c.includes("/ready")).length;
box.kids.find(k => k.attrs && k.attrs.class === "gh-btns").kids[0].attrs.onclick(); await flush(); await flush();
console.log(JSON.stringify({asked, before, after: calls.filter(c => c.includes("/ready")).length}));""")
        self.assertEqual(r, {"asked": True, "before": 0, "after": 1})

    DIFF = "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1,2 +1,3 @@\n x = 1\n-y = 2\n+y = 3\n+z = 4\n"

    def diff_of(self, extra):   # the opened PR's file nodes' rows: every El of the first file's diff box
        return self.PANE + r"""
const find = (n, f, out = []) => { if (n instanceof El) { if (f(n)) out.push(n); n.kids.forEach(k => find(k, f, out)); } return out; };
const openDiff = async extra => {
  await openWith(extra);
  const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
  const file = find(root, n => n.attrs.class === "gh-file")[0];
  file.open = true; file.ls.toggle();
  return {root, file};
};
""" + extra

    def test_inline_comments_are_rendered_like_the_rest_of_the_conversation(self):
        r = self.run_js(self.diff_of(r"""
const body = "<!-- coderabbit-ai-generated -->**Major** fix this";
const {file} = await openDiff({diff: {diff: %s}, inline: [{path: "f.py", line: 3, side: "RIGHT", author: "bot", body}]});
const cmt = find(file, n => /gh-cmt/.test(n.attrs.class || ""));
console.log(JSON.stringify(cmt.map(text)));""" % json.dumps(self.DIFF)))
        self.assertEqual(len(r), 1)
        self.assertNotIn("<!--", r[0])   # the bot's hidden markers are dropped, as in the conversation
        self.assertIn("**Major** fix this", r[0])

    def test_a_folded_file_stays_folded_until_its_diff_changes(self):
        other = self.DIFF.replace("+z = 4", "+z = 5")   # a later commit touches the file
        r = self.run_js(self.diff_of(r"""
const store = {}; globalThis.localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }};
const fileOf = async diff => { await openWith({diff: {diff}}); const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
  return find(root, n => n.attrs.class === "gh-file")[0]; };
const first = await fileOf(%s), initial = first.open;
first.open = false; first.ls.toggle();                  // the reviewer folds it
const again = await fileOf(%s), unchanged = again.open;
const changed = (await fileOf(%s)).open;                // the file's diff is not the one that was folded
const reopened = await fileOf(%s); reopened.open = true; reopened.ls.toggle();   // unfolded by the reviewer: forgotten
const forgotten = (await fileOf(%s)).open;
console.log(JSON.stringify({initial, unchanged, changed, forgotten, keys: Object.keys(store)}));""" % ((json.dumps(self.DIFF),) * 2 + (json.dumps(other),) + (json.dumps(self.DIFF),) * 2)))
        self.assertEqual(r, {"initial": True, "unchanged": False, "changed": True, "forgotten": True, "keys": ["grovy-github-folded"]})

    def test_diff_rows_stay_square_whatever_the_theme(self):   # a theme's `* { border-radius !important }` cut the bars up
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"\.gh-diff :is\(\.gh-ln[^{]*\{[^}]*border-radius:0 !important")

    def test_the_extension_is_valid_javascript(self):   # its CSS sits in a template literal: a stray backtick breaks it all
        if shutil.which("node"):
            out = subprocess.run(["node", "--check", os.path.join(ROOT, "extensions", "github.js")], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_pr_link_opens_that_pr_full_screen_and_the_pane_links_back_to_it(self):
        r = self.run_js(self.PANE + r"""
answer = p => p.startsWith("/api/x/github/pr?") ? payload({}) : {};
globalThis.matchMedia = () => ({matches: true});   // a wide screen
location.hash = "#/pr/github.com%2Facme%2Fwidget/7"; calls.length = 0; opened.length = 0;
route(); await flush(); await flush();
const first = opened[0][0], url = sent.filter(s => s.path.includes("/pr?")).map(s => s.path);
const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
const link = find2(root, n => n.tag === "a" && n.attrs.title === "Open in a new tab");
const fs = find2(root, n => n.tag === "button" && /Full screen/.test(n.attrs.title || "")), split = find2(root, n => n.tag === "button" && /side by side/.test(n.attrs.title || ""));
location.hash = "#/pr/not%20a%20repo/7"; opened.length = 0; route(); await flush();
const bad = opened.length;
location.hash = "#/pr/github.com%2Facme%2Fwidget/9/pc"; sent.length = 0; route(); await flush();
const machine = sent.filter(s => s.path.includes("/pr?"))[0].opts;
globalThis.matchMedia = () => ({matches: false});   // a phone: its pane is a sheet closed by its backdrop, never full screen
location.hash = "#/pr/github.com%2Facme%2Fwidget/7"; opened.length = 0; route(); await flush();
const phone = opened[0][0];
console.log(JSON.stringify({first, url, link: !!link, fs: !!fs, split: !!split, bad, machine, phone}));
function find2(n, f) { return n instanceof El ? (f(n) ? n : n.kids.map(k => find2(k, f)).find(Boolean)) : null; }""")
        self.assertEqual(r["first"], {"pane": True, "full": True, "pinned": True})   # nothing closes it: it is the whole page
        self.assertIn("repo=github.com%2Facme%2Fwidget", r["url"][0])
        self.assertEqual((r["link"], r["fs"], r["split"]), (False, False, True))   # in its own tab: no second tab, no full-screen toggle
        self.assertEqual(r["bad"], 0)   # not a repository: nothing opens
        self.assertEqual(r["machine"], {"machine": "pc"})
        self.assertEqual(r["phone"], {"pane": True})   # no ✕, Esc or backdrop strip would be left to close a full pane

    def test_the_diff_is_coloured_per_side_and_by_file_name(self):
        r = self.run_js(self.diff_of(r"""
const asked = [];
grovy.highlight = (path, text) => { asked.push([path, text]); return text.split("\n").map(t => [h("span", {class: "token kw"}, t.slice(0, 1)), t.slice(1)]); };
const {file} = await openDiff({diff: {diff: %s}});
const rows = find(file, n => /gh-ln/.test(n.attrs.class || "") && !/\bh\b/.test(n.attrs.class));
console.log(JSON.stringify({asked, rows: rows.map(r => text(r.kids[2])), spans: rows.map(r => find(r, n => n.attrs.class === "token kw").length)}));""" % json.dumps(self.DIFF)))
        # one text per side: the old file's lines (context + removed), then the new one's (context + added)
        self.assertEqual(r["asked"], [["f.py", "x = 1\ny = 2"], ["f.py", "x = 1\ny = 3\nz = 4"]])
        self.assertEqual(r["rows"], [" x = 1", "-y = 2", "+y = 3", "+z = 4"])   # the +/- sign is kept, the text is the colour spans'
        self.assertEqual(r["spans"], [1, 1, 1, 1])

    def test_split_layout_pairs_removed_with_added_lines_and_is_remembered(self):
        r = self.run_js(self.diff_of(r"""
globalThis.matchMedia = () => ({matches: true}); const store = {};
globalThis.localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }};
const {root, file} = await openDiff({diff: {diff: %s}});
const flat = () => find(file, n => n.attrs.class === "gh-sr" && n.kids.length > 1 && n.kids.some(k => /\bn\b/.test(k.attrs.class || "")))
  .map(r => r.kids.map(text));
const before = find(file, n => /gh-diff/.test(n.attrs.class)).map(n => n.attrs.class);
find(root, n => n.tag === "button" && text(n) === "Split")[0].attrs.onclick();
console.log(JSON.stringify({before, after: find(file, n => /gh-diff/.test(n.attrs.class)).map(n => n.attrs.class), rows: flat(), store}));""" % json.dumps(self.DIFF)))
        self.assertEqual(r["before"], ["gh-diff"])
        self.assertEqual(r["after"], ["gh-diff split"])
        self.assertEqual(r["rows"], [["1", "x = 1", "1", "x = 1"], ["2", "y = 2", "2", "y = 3"], ["", "", "3", "z = 4"]])
        self.assertEqual(r["store"], {"grovy-github-split": "1"})

    TWO_HUNKS = ("diff --git a/g.py b/g.py\n--- a/g.py\n+++ b/g.py\n@@ -1,2 +1,2 @@\n a\n-b\n+B\n"
                 "@@ -20,2 +20,2 @@\n c\n-d\n+D\n")

    DRAG = r"""
const drafted = [];
const catchDrafts = () => { const prev = answer;   // (after the PR is opened: that sets its own answers)
  answer = (p, b, o) => { if (p.includes("/draft")) { drafted.push(b); return {draft_review: {body: "", comments: [], version: "v" + drafted.length}}; } return prev(p, b, o); }; };
const ev = (extra = {}) => Object.assign({button: 0, buttons: 1, preventDefault() {}}, extra);
const rowsOf = file => find(file, n => /\bgh-ln\b/.test(n.attrs.class || "") && !/\bh\b/.test(n.attrs.class));
const gutter = (row, i) => row.kids[i];
const boxOf = file => find(file, n => n.tag === "textarea")[0];
"""

    def test_dragging_over_the_line_numbers_comments_on_a_range(self):
        r = self.run_js(self.diff_of(self.DRAG + r"""
const {file} = await openDiff({diff: {diff: %s}}); catchDrafts();
const rows = rowsOf(file);                                   // ` x = 1`, `-y = 2`, `+y = 3`, `+z = 4`
gutter(rows[2], 1).attrs.onmousedown(ev());                  // down on the new line 2 ...
rows[1].attrs.onmouseover(ev());                             // ... over a removed line (another side: ignored) ...
rows[3].attrs.onmouseover(ev());                             // ... up on the new line 3
const during = rows.map(r => /\bsel\b/.test(r.attrs.class));
rows[3].attrs.onmouseup(ev());
const t = boxOf(file);
t.value = "both of these";
const btn = find(file, n => n.tag === "button" && text(n) === "Add to review")[0];
await btn.attrs.onclick({target: {}}); await flush();
console.log(JSON.stringify({during, after: rows.map(r => /\bsel\b/.test(r.attrs.class)), placeholder: t.attrs.placeholder, sent: drafted}));""" % json.dumps(self.DIFF)))
        self.assertEqual(r["during"], [False, False, True, True])   # the lines being covered, only on that side
        self.assertEqual(r["after"], [False] * 4)
        self.assertEqual(r["placeholder"], "Comment on f.py:2–3")
        self.assertEqual(r["sent"][0]["comment"], {"path": "f.py", "line": 3, "side": "RIGHT", "body": "both of these", "start_line": 2})

    def test_a_plain_click_and_a_drag_inside_one_hunk(self):
        r = self.run_js(self.diff_of(self.DRAG + r"""
const {file} = await openDiff({diff: {diff: %s}});
const rows = rowsOf(file);                                   // a, -b, +B | c, -d, +D
gutter(rows[2], 1).attrs.onmousedown(ev());
rows[5].attrs.onmouseover(ev());                             // the second hunk: not part of the range
const covered = rows.map(r => /\bsel\b/.test(r.attrs.class));
rows[5].attrs.onmouseup(ev());                               // up in another hunk: still the one line of the first
const single = boxOf(file);
gutter(rows[4], 0).attrs.onmousedown(ev()); rows[4].attrs.onmouseup(ev());   // down and up on one line: no range
console.log(JSON.stringify({covered, placeholder: single && single.attrs.placeholder, boxes: find(file, n => n.tag === "textarea").length}));""" % json.dumps(self.TWO_HUNKS)))
        self.assertEqual(r["covered"], [False, False, True, False, False, False])
        self.assertEqual(r["boxes"], 0)   # a plain click is the line's own click handler's job

    def test_more_lines_widens_the_comment_to_the_next_tapped_line_keeping_the_text(self):
        r = self.run_js(self.diff_of(self.DRAG + r"""
const {file} = await openDiff({diff: {diff: %s}});
const rows = rowsOf(file);
rows[2].attrs.onclick();                                     // tap a line: a comment box for it
const first = boxOf(file); first.value = "typed so far";
find(file, n => n.tag === "button" && text(n) === "More lines")[0].attrs.onclick();
rows[3].attrs.onclick();                                     // tap the line after it
const second = find(file, n => n.tag === "textarea");
console.log(JSON.stringify({n: second.length, placeholder: second[second.length - 1].attrs.placeholder, value: second[second.length - 1].value}));""" % json.dumps(self.DIFF)))
        self.assertEqual((r["placeholder"], r["value"]), ("Comment on f.py:2–3", "typed so far"))

    def test_the_more_lines_hint_is_in_the_comment_box_and_a_tap_elsewhere_ends_the_wait(self):
        """The hint used the banner at the top of the pane, which scrolled the diff away from the line being commented;
        a tap in another hunk left the box waiting (and opened a second one)."""
        r = self.run_js(self.diff_of(self.DRAG + r"""
const {root, file} = await openDiff({diff: {diff: %s}});
const rows = rowsOf(file);                                   // a, -b, +B | c, -d, +D
rows[2].attrs.onclick();
const hint = () => find(file, n => n.tag === "p" && /Tap the other end/.test(text(n)))[0];
const before = hint().hidden;
find(file, n => n.tag === "button" && text(n) === "More lines")[0].attrs.onclick();
const waiting = !hint().hidden, banner = find(root, n => /gh-flash/.test(n.attrs.class || "")).length;
rows[5].attrs.onclick();                                     // a line of the other hunk: not the other end
console.log(JSON.stringify({before, waiting, banner, after: hint().hidden, boxes: find(file, n => n.tag === "textarea").length}));""" % json.dumps(self.TWO_HUNKS)))
        self.assertEqual((r["before"], r["waiting"], r["after"]), (True, True, True))
        self.assertEqual(r["banner"], 0)   # nothing in the pane's banner
        self.assertEqual(r["boxes"], 2)    # an ordinary box on that line, beside the first

    def test_the_layout_switch_is_refused_while_a_comment_box_is_open(self):
        """Switching redraws every file: the comment being written would be lost."""
        r = self.run_js(self.diff_of(r"""
globalThis.matchMedia = () => ({matches: true}); const store = {};
globalThis.localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }};
const {root, file} = await openDiff({diff: {diff: %s}});
const diffBox = find(root, n => n.kids.includes(file))[0];
diffBox.querySelector = s => s === "textarea" ? {} : null;   // a comment box is open
find(root, n => n.tag === "button" && text(n) === "Split")[0].attrs.onclick();
console.log(JSON.stringify({classes: find(file, n => /gh-diff/.test(n.attrs.class)).map(n => n.attrs.class), store,
  said: find(root, n => /gh-flash/.test(n.attrs.class || "")).map(text)}));""" % json.dumps(self.DIFF)))
        self.assertEqual(r["classes"], ["gh-diff"])
        self.assertEqual(r["store"], {})
        self.assertEqual(len(r["said"]), 1)

    def test_the_sent_message_names_only_what_was_sent(self):
        r = self.run_js(self.PANE + r"""
const saved = {body: "", version: "v1", comments: [{id: "c1", path: "f.py", line: 3, side: "RIGHT", body: "y", commit: "a".repeat(40), by: "you"}]};
await openWith({draft_review: saved});
const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
const btn = find(root, n => n.tag === "button" && text(n) === "Send to Claude");
const prev = answer;
answer = (p, b) => p.endsWith("/send") ? {sent: 1, draft_review: {body: "", version: "v2", comments: []}} : prev(p, b);
btn.attrs.onclick(); await flush(); await flush();
console.log(JSON.stringify(text(find(root, n => /gh-flash/.test(n.attrs.class || "")))));""")
        self.assertEqual(r, "Sent to a: 1 line comment.")   # no summary was written: it doesn't say one was sent

    def test_send_to_claude_sends_the_shown_draft_to_the_session_at_once(self):
        r = self.run_js(self.PANE + r"""
const saved = {body: "Mostly fine.", version: "v1", comments: [{id: "c1", path: "f.py", line: 3, start_line: 2, side: "RIGHT", body: "y", commit: "a".repeat(40), by: "you"}]};
await openWith({draft_review: saved});
const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
const btn = find(root, n => n.tag === "button" && text(n) === "Send to Claude");
answer = (p, b) => p.endsWith("/send") ? {sent: 1, draft_review: {body: "Mostly fine.", version: "v2", comments: []}} : answer(p, b);
sent.length = 0;
btn.attrs.onclick(); await flush(); await flush();
console.log(JSON.stringify({asked: !!btn.after_, body: sent.filter(s => s.path.endsWith("/send")).map(s => s.body)}));""")
        self.assertFalse(r["asked"])   # no confirm: it acts at once
        self.assertEqual(len(r["body"]), 1)
        self.assertEqual({k: r["body"][0][k] for k in ("number", "session", "version", "body")},
                         {"number": 7, "session": "a", "version": "v1", "body": "Mostly fine."})

    def test_send_to_claude_on_a_grovy_without_the_route_says_to_restart_it(self):
        r = self.run_js(self.PANE + r"""
const saved = {body: "s", version: "v1", comments: []};
await openWith({draft_review: saved});
const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
const btn = find(root, n => n.tag === "button" && text(n) === "Send to Claude");
const prev = answer;
answer = (p, b, o) => { if (p.endsWith("/send")) throw new Error("fedora: not found"); return prev(p, b, o); };
opened.length = 0;
btn.attrs.onclick(); await flush(); await flush(); await flush();
const flash = find(opened[opened.length - 1][opened[opened.length - 1].length - 1], n => /gh-flash/.test(n.attrs.class || ""));
console.log(JSON.stringify(flash ? text(flash) : null));""")
        self.assertIn("needs a restart", r)

    def test_the_banner_keeps_clear_of_the_close_button(self):
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            css = f.read()
        self.assertRegex(css, r"@media \(min-width:1000px\) \{ \.gh-flash \{ margin-right:40px; \}")   # where the ✕ is drawn

    def test_a_draft_comment_is_edited_in_place_and_saved(self):
        r = self.run_js(self.PANE + r"""
const saved = {body: "", version: "v1", comments: [{id: "c1", path: "f.py", line: 3, side: "RIGHT", body: "first words", commit: "a".repeat(40), by: "you"}]};
await openWith({draft_review: saved});
const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
const find = (n, f, out = []) => { if (n instanceof El) { if (f(n)) out.push(n); n.kids.forEach(k => find(k, f, out)); } return out; };
const mineBoxes = () => find(root, n => /gh-cmt mine/.test(n.attrs.class || ""));
const before = mineBoxes().map(b => find(b, n => n.tag === "textarea").length);
find(root, n => n.attrs["aria-label"] === "Edit")[0].attrs.onclick();
const editor = find(mineBoxes()[0], n => n.tag === "textarea")[0];
const shown = editor.value;
editor.value = "better words"; editor.ls.input();
answer = (p, b) => p.endsWith("/draft") ? {draft_review: {body: "", version: "v2", comments: [Object.assign({}, saved.comments[0], {body: b.body})]}} : answer(p, b);
sent.length = 0;
await find(root, n => n.tag === "button" && text(n) === "Save")[0].attrs.onclick({target: {}}); await flush();
console.log(JSON.stringify({before, shown, sent: sent.filter(s => s.path.endsWith("/draft")).map(s => [s.body.op, s.body.id, s.body.body]),
  after: mineBoxes().map(b => [find(b, n => n.tag === "textarea").length, text(b)])}));""")
        self.assertEqual(r["before"], [0])
        self.assertEqual(r["shown"], "first words")   # the editor opens with the comment's text
        self.assertEqual(r["sent"], [["edit", "c1", "better words"]])
        self.assertEqual(r["after"][0][0], 0)         # back to the plain comment, with the new text
        self.assertIn("better words", r["after"][0][1])

    def test_a_tab_opened_from_a_session_can_send_to_it(self):
        r = self.run_js(self.PANE + r"""
const saved = {body: "hi", version: "v1", comments: []};
answer = p => p.startsWith("/api/x/github/pr?") ? payload({draft_review: saved}) : p.endsWith("/send") ? {sent: 0, draft_review: saved} : {};
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
const via = async hash => {
  location.hash = hash; opened.length = 0; sent.length = 0; route(); await flush(); await flush();
  const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
  const btn = find(root, n => n.tag === "button" && text(n) === "Send to Claude");
  if (btn) { btn.attrs.onclick(); await flush(); await flush(); }
  return {button: !!btn, pr: sent.filter(s => s.path.includes("/pr?")).length, to: sent.filter(s => s.path.endsWith("/send")).map(s => s.body.session)};
};
session = null;   // the tab has no session of its own
console.log(JSON.stringify({without: await via("#/pr/github.com%2Facme%2Fwidget/7"),
  withIt: await via("#/pr/github.com%2Facme%2Fwidget/7?session=tarmac_server"),
  remote: await via("#/pr/github.com%2Facme%2Fwidget/7/pc?session=pc%3Atarmac_server"),
  bad: await via("#/pr/github.com%2Facme%2Fwidget/7?session=%0A")}));""")
        self.assertFalse(r["without"]["button"])   # nowhere to send to
        self.assertEqual(r["withIt"]["to"], ["tarmac_server"])
        self.assertEqual(r["remote"]["to"], ["pc:tarmac_server"])
        self.assertFalse(r["bad"]["button"])       # a session name that isn't one is dropped, the PR still opens
        self.assertEqual(r["bad"]["pr"], 1)

    def test_a_session_remembers_its_open_pr_pane_across_a_switch(self):
        r = self.run_js(self.PANE + r"""
await openWith({});                                   // session "a": its PR pane is open
const prs = () => sent.filter(s => s.path.includes("/pr?")).length;
const leave = () => on.beforeroute.forEach(f => f());
const root = () => opened[opened.length - 1][opened[opened.length - 1].length - 1];
const out = {};
sent.length = 0; leave(); session = "b"; route(); await flush(); await flush();   // to another session: nothing of b's to open
out.b = prs();
sent.length = 0; leave(); session = "a"; route(); await flush(); await flush();   // and back: a's PR opens again
out.back = prs();
root().isConnected = false;                           // closed before leaving: forgotten
leave(); session = "b"; route(); await flush(); await flush();
sent.length = 0; leave(); session = "a"; route(); await flush(); await flush();
out.afterClose = prs();
console.log(JSON.stringify(out));""")
        self.assertEqual((r["b"], r["back"], r["afterClose"]), (0, 1, 0))

    def test_a_pr_link_with_a_bad_machine_is_ignored(self):
        r = self.run_js(self.PANE + r"""
answer = p => p.startsWith("/api/x/github/pr?") ? payload({}) : {};
location.hash = "#/pr/github.com%2Facme%2Fwidget/7/%0A"; opened.length = 0; route(); await flush();
console.log(JSON.stringify(opened.length));""")
        self.assertEqual(r, 0)

    def test_no_diff_element_has_a_bare_a_or_d_class_core_styles_them(self):   # `.a { margin:6px 0 4px }` split the green bars
        r = self.run_js(self.diff_of(r"""
globalThis.matchMedia = () => ({matches: true}); globalThis.localStorage = {getItem: () => null, setItem() {}};
const {root, file} = await openDiff({diff: {diff: %s}});
const classes = () => [...new Set(find(file, n => true).flatMap(n => (n.attrs.class || "").split(/\s+/)).filter(Boolean))];
const unified = classes();
find(root, n => n.tag === "button" && text(n) === "Split")[0].attrs.onclick();
console.log(JSON.stringify({unified, split: classes()}));""" % json.dumps(self.DIFF)))
        for layout in ("unified", "split"):
            self.assertNotIn("a", r[layout])
            self.assertNotIn("d", r[layout])
            self.assertIn("gh-add", r[layout])
            self.assertIn("gh-del", r[layout])

    def test_split_rows_show_each_sides_own_line_number_and_comment_rows_fill_the_grid(self):
        diff = "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1,2 +1,3 @@\n+n\n a\n b\n"
        r = self.run_js(self.diff_of(r"""
globalThis.matchMedia = () => ({matches: true}); globalThis.localStorage = {getItem: () => null, setItem() {}};
const {root, file} = await openDiff({diff: {diff: %s}});
find(root, n => n.tag === "button" && text(n) === "Split")[0].attrs.onclick();
const rows = find(file, n => n.attrs.class === "gh-sr" && n.kids.some(k => /\bn\b/.test(k.attrs.class || ""))).map(r => r.kids.map(text));
const unders = find(file, n => n.attrs.class === "gh-sr-under").map(n => n.kids.map(k => k.attrs.class));
console.log(JSON.stringify({rows, unders: unders.length, first: unders[1]}));""" % json.dumps(diff)))
        self.assertEqual(r["rows"], [["", "", "1", "n"], ["1", "a", "2", "a"], ["2", "b", "3", "b"]])   # a context line: old number left, new right
        self.assertEqual(r["unders"], 3)   # a comment row is always one whole grid row, whichever side is open
        self.assertEqual(r["first"], ["gh-under l", "gh-under r"])

    def test_the_pane_in_the_app_links_to_a_tab_of_its_own(self):
        r = self.run_js(self.PANE + r"""
await openWith({});
const root = opened[opened.length - 1][opened[opened.length - 1].length - 1];
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
const link = find(root, n => n.tag === "a" && n.attrs.title === "Open in a new tab");
console.log(JSON.stringify({href: link.attrs.href, fs: !!find(root, n => n.tag === "button" && /Full screen/.test(n.attrs.title || ""))}));""")
        self.assertEqual(r, {"href": "http://x/#/pr/github.com%2Facme%2Fwidget/7?session=a", "fs": True})   # and the session it was opened from

    def test_the_pane_tools_keep_clear_of_the_close_button_and_centre_their_icons(self):
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            css = f.read()
        tools = re.search(r"\.gh-tools \{([^}]*)\}", css).group(1)
        self.assertRegex(tools, r"margin:0 40px 0 8px")   # the ✕ sits in the pane's top right corner
        btn = re.search(r"\.gh-tools \.gh-btn \{([^}]*)\}", css).group(1)
        self.assertIn("inline-flex", btn)       # a link and a button, centred the same way
        self.assertIn("align-items:center", btn)

    def test_the_slot_exists(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            self.assertIn('id="slot-header"', f.read())

    def test_each_state_has_its_own_icon_and_the_number(self):
        r = self.run_js(r"""
const out = {};
for (const state of ["open", "draft", "conflicts", "failing", "merged", "closed"]) {
  answer = () => ({pr: {number: 12, state, title: "T", repo: "github.com/o/r", url: "https://github.com/o/r/pull/12"}});
  route(); await flush();
  const b = badge(), svg = b.kids[0];
  out[state] = [text(b), svg.attrs.class, paths(svg).length, b.attrs["aria-label"]];
}
console.log(JSON.stringify(out));""")
        self.assertEqual({k: v[:3] for k, v in r.items()}, {
            "open": ["#12", "gh-pr ok", 2], "draft": ["#12", "gh-pr", 2], "conflicts": ["#12", "gh-pr warn", 3],
            "failing": ["#12", "gh-pr bad", 3], "merged": ["#12", "gh-pr busy", 2], "closed": ["#12", "gh-pr bad", 2]})
        self.assertEqual(len({v[3] for v in r.values()}), 6)   # the state is in words too, never colour alone

    def test_tapping_opens_the_review_screen_in_the_prs_own_repository(self):
        r = self.run_js(r"""
answer = p => p.startsWith("/api/x/github/current") ? {pr: {number: 4, state: "open", title: "T", repo: "github.com/up/widget", url: "https://github.com/up/widget/pull/4"}}
  : {repo: null};   // the review screen itself is drawn elsewhere: what matters is what was asked for
route(); await flush();
badge().onclick(); await flush();
console.log(JSON.stringify(calls));""")
        self.assertTrue(r[0].startswith("/api/x/github/current?"), r)
        self.assertTrue(r[1].startswith("/api/x/github/pr?") and "repo=github.com%2Fup%2Fwidget" in r[1] and "number=4" in r[1], r)
        self.assertIn("session=a", r[1])   # a peer's session is asked on the peer

    def test_the_badge_is_a_link_that_opens_github_on_ctrl_click_and_the_panel_otherwise(self):
        r = self.run_js(r"""
answer = p => p.startsWith("/api/x/github/current") ? {pr: {number: 4, state: "open", title: "T", repo: "github.com/up/widget", url: "https://github.com/up/widget/pull/4"}} : {repo: null};
route(); await flush();
const b = badge(), out = {tag: b.tag, href: b.attrs.href, target: b.attrs.target, rel: b.attrs.rel};
calls.length = 0;
const evt = mods => { const e = Object.assign({prevented: false}, mods); e.preventDefault = () => { e.prevented = true; }; return e; };
out.plain = [];
for (const mods of [{}, {ctrlKey: true}, {metaKey: true}, {shiftKey: true}]) {
  const e = evt(mods); b.onclick(e); await flush();
  out.plain.push([e.prevented, calls.filter(c => c.startsWith("/api/x/github/pr?")).length]);
  calls.length = 0;
}
answer = () => ({pr: {number: 5, state: "open", title: "", repo: "github.com/o/r", url: "javascript:alert(1)"}});
route(); await flush();
out.unsafe = [badge().attrs.href];
console.log(JSON.stringify(out));""")
        self.assertEqual((r["tag"], r["href"], r["target"], r["rel"]),
                         ("a", "https://github.com/up/widget/pull/4", "_blank", "noopener noreferrer"))
        # a plain click: the panel opens (one request for the PR) and the link is not followed; with Ctrl/Cmd/Shift: the
        # browser follows it (no preventDefault) and no panel opens
        self.assertEqual(r["plain"], [[True, 1], [False, 0], [False, 0], [False, 0]])
        self.assertEqual(r["unsafe"], [None])   # an address that isn't https is never a link

    def test_asks_on_open_and_when_a_turn_ends_and_keeps_the_badge_on_a_hiccup(self):
        r = self.run_js(r"""
answer = () => ({pr: {number: 3, state: "open", title: "", repo: "github.com/o/r", url: "https://github.com/o/r/pull/3"}});
route(); await flush();
const shown = !!badge();
update({name: "a", state: "idle"});                          // the first state seen is not a turn ending
answer = () => { throw new Error("github: couldn't reach GitHub"); };
update({name: "a", state: "working"}); update({name: "a", state: "idle"}); await flush();
const kept = !!badge();
update({name: "other", state: "working"}); update({name: "other", state: "idle"}); await flush();
answer = () => ({pr: null});
update({name: "a", state: "working"}); update({name: "a", state: "idle"}); await flush();
console.log(JSON.stringify({shown, kept, cleared: !badge(), calls: calls.map(c => c.includes("fresh=1"))}));""")
        self.assertEqual(r, {"shown": True, "kept": True, "cleared": True, "calls": [False, True, True]})

    def test_refreshes_every_two_minutes_while_a_session_is_open_and_visible(self):
        r = self.run_js(r"""
answer = () => ({pr: {number: 3, state: "open", title: "", repo: "github.com/o/r", url: "https://github.com/o/r/pull/3"}});
route(); await flush();
const every = [...timers.values()].map(t => t[1]);              // one timer, 120 s
const tick = [...timers.values()][0][0];
tick(); await flush();
document.hidden = true; tick(); await flush();                  // the page is in the background: not asked
document.hidden = false;
session = null; route(); await flush();                         // the home screen: no timer left
console.log(JSON.stringify({every, asked: calls.length, left: timers.size, shown: !!badge()}));""")
        self.assertEqual(r, {"every": [120000], "asked": 2, "left": 0, "shown": False})

    def test_refreshes_when_the_page_comes_back_and_a_merge_is_hooked(self):
        r = self.run_js(r"""
answer = () => ({pr: {number: 3, state: "open", title: "", repo: "github.com/o/r", url: "https://github.com/o/r/pull/3"}});
route(); await flush();
document.hidden = true; docListeners.visibilitychange.forEach(f => f()); await flush();     // going away: nothing
const before = calls.length;
document.hidden = false; docListeners.visibilitychange.forEach(f => f()); await flush();   // back in front
const back = calls.length - before;
console.log(JSON.stringify({back, before}));""")
        self.assertEqual(r, {"back": 1, "before": 1})   # one call at route(), none on going away, one on coming back
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r'path === "merge" \|\| path === "ready"\) loadBadge\(true\)')   # a merge from the PR screen refreshes it

    def test_a_busy_answer_is_retried_once_a_few_seconds_later(self):
        r = self.run_js(r"""
let n = 0;
answer = () => { if (++n <= 2) throw new Error("github: 1 GitHub requests are still running: try again in a moment");
  return {pr: {number: 3, state: "open", title: "", repo: "github.com/o/r", url: "https://github.com/o/r/pull/3"}}; };
route(); await flush();
const queued = later.length, shown1 = !!badge();
later.shift()(); await flush();                                  // the retry: busy again, but not retried twice
const queued2 = later.length, shown2 = !!badge();
console.log(JSON.stringify({queued, shown1, queued2, shown2, n}));""")
        self.assertEqual(r, {"queued": 1, "shown1": False, "queued2": 0, "shown2": False, "n": 2})

    def test_a_retry_for_a_session_left_is_dropped(self):
        r = self.run_js(r"""
let n = 0;
answer = () => { if (++n === 1) throw new Error("github: 1 GitHub requests are still running");
  return {pr: {number: 3, state: "open", title: "", repo: "github.com/o/r", url: "https://github.com/o/r/pull/3"}}; };
route(); await flush();
session = "b"; answer = () => ({pr: null}); route(); await flush();
later.shift()(); await flush();
console.log(JSON.stringify({n, shown: !!badge()}));""")
        self.assertEqual(r, {"n": 1, "shown": False})   # only the first, busy one counted: the retry made no request

    def test_an_older_plugin_without_the_badge_route_does_not_switch_the_extension_off(self):
        r = self.run_js(r"""
answer = p => { throw new Error("not found"); };
route(); await flush();
route(); await flush();                                        // a plugin marked missing would not be asked again
console.log(JSON.stringify({asked: calls.filter(c => c.startsWith("/api/x/github/current")).length}));""")
        self.assertEqual(r, {"asked": 2})

    def test_no_plugin_switches_off_only_that_machine_and_a_plain_not_found_not_at_all(self):
        r = self.run_js(r"""
const none = () => Object.assign(new Error("pc: no plugin 'github' is loaded here"), {code: "no-plugin"});
const asked = () => calls.filter(c => c.startsWith("/api/x/github/current")).length;
session = "pc:a"; answer = () => { throw none(); };
route(); await flush(); route(); await flush();                // pc has no plugin: asked once, then left alone
const onPc = asked();
session = "b"; answer = () => ({pr: null}); route(); await flush();   // this machine has it: not held back by pc
const local = asked();
session = "pc:a"; route(); await flush();                      // still off
console.log(JSON.stringify({onPc, local, still: asked()}));""")
        self.assertEqual(r, {"onPc": 1, "local": 2, "still": 2})

    def test_a_github_link_in_a_reply_is_opened_on_the_machine_of_the_session_viewed(self):
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"openPR\(Object\.assign\(\{repo: `github\.com/[^`]*`\}, grovy\.session \? \{session: grovy\.session\} : \{\}\)")

    def test_a_late_answer_for_a_session_left_is_dropped_and_the_slot_is_shared(self):
        r = self.run_js(r"""
slots.header.append("someone else's badge");   // appended before: the extension keeps to its own element
let release;
answer = () => new Promise(res => { release = () => res({pr: {number: 9, state: "open", title: "", repo: "github.com/o/r", url: "https://github.com/o/r/pull/9"}}); });
route(); await flush();
answer = () => ({pr: null});
session = "b"; route(); await flush();
release(); await flush();
console.log(JSON.stringify({late: !!badge(), others: slots.header.kids.includes("someone else's badge")}));""")
        self.assertEqual(r, {"late": False, "others": True})


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestInboxAcrossMachines(unittest.TestCase):
    """The PR inbox on a gateway / mixed trunk: asked of every machine, merged, each row acted on where it was found."""
    run_js = TestBadgePage.run_js
    INBOX = TestBadgePage.PANE + r"""
const row = (n, repo, updated, extra) => Object.assign({number: n, title: "T" + n, repo, slug: repo.split("/").pop(), updated, sessions: []}, extra);
const inboxOf = rows => ({review_requested: rows, projects: [], repos: ["github.com/acme/widget"], skipped: []});
const rowsOf = root => { const out = []; const walk = n => { if (!(n instanceof El)) return; if (n.attrs.class === "gh-row") out.push(n); n.kids.forEach(walk); }; walk(root); return out; };
const lastSheet = () => opened[opened.length - 1];
const warns = () => lastSheet().filter(n => n instanceof El && n.attrs.class === "gh-warn").map(text);
const rowTexts = () => rowsOf(Object.assign(new El("x"), {kids: lastSheet()})).map(text);
"""

    def test_the_inbox_menu_is_not_gated_on_trunk_only(self):
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("grovy.trunkOnly", src)

    def test_two_machines_are_merged_and_a_failing_one_is_a_line_not_a_failure(self):
        r = self.run_js(self.INBOX + r"""
machineList = [{name: null, state: "online", local: true}, {name: "pc", state: "online"}, {name: "nas", state: "online"}, {name: "off", state: "offline"}];
answer = (p, body, opts) => {
  if (!p.startsWith("/api/x/github/inbox")) return {};
  if (opts && opts.machine === "pc") return inboxOf([row(1, "github.com/acme/widget", "2026-12-01T00:00:00Z")]);
  if (opts && opts.machine === "nas") throw Object.assign(new Error("nas: gh isn't logged in to github.com: run `gh auth login` here"), {});
  return inboxOf([row(2, "github.com/acme/widget", "2026-12-02T00:00:00Z")]);   // this computer
};
await openInbox(); await flush(); await flush();
console.log(JSON.stringify({rows: rowTexts(), warns: warns(), asked: sent.filter(s => s.path.includes("inbox")).map(s => (s.opts || {}).machine || null)}));""")
        self.assertEqual(sorted(r["asked"], key=str), [None, "nas", "pc"])   # the offline one is not asked
        self.assertEqual(len(r["rows"]), 2)
        self.assertIn("this computer", r["rows"][0])   # newest first, labelled: two machines answered
        self.assertIn("pc", r["rows"][1])
        self.assertEqual(len(r["warns"]), 2)
        self.assertTrue(any(w.startswith("nas: gh isn't logged in") and w.count("nas:") == 1 for w in r["warns"]), r["warns"])
        self.assertTrue(any(w == "off: offline" for w in r["warns"]), r["warns"])

    def test_one_machine_looks_as_before_and_a_known_pluginless_graft_is_skipped(self):
        r = self.run_js(self.INBOX + r"""
answer = p => inboxOf([row(2, "github.com/acme/widget", "2026-12-02T00:00:00Z")]);
await openInbox(); await flush(); await flush();
const one = {rows: rowTexts(), asked: sent.map(s => s.opts)};
machineList = [{name: "pc", state: "online"}, {name: "nas", state: "online"}]; hasPlugin.nas = false; sent.length = 0;
await openInbox(); await flush(); await flush();
console.log(JSON.stringify({one, gw: {rows: rowTexts(), asked: sent.map(s => (s.opts || {}).machine)}}));""")
        self.assertEqual(r["one"]["asked"], [None])   # no machine option: the plain request
        self.assertNotIn("this computer", r["one"]["rows"][0])
        self.assertEqual(r["gw"]["asked"], ["pc"])   # nas has no plugin: not asked
        self.assertNotIn("pc", r["gw"]["rows"][0].replace("pcz", ""))   # only one answered: no label

    def test_actions_go_to_the_rows_machine_and_names_are_prefixed(self):
        r = self.run_js(self.INBOX + r"""
machineList = [{name: "pc", state: "online"}];
const pr = payload({sessions: ["review-x-7"], closed_sessions: [], draft: false});
answer = (p, body, opts) => p.startsWith("/api/x/github/inbox") ? inboxOf([row(7, "github.com/acme/widget", "2026-12-02T00:00:00Z")])
  : p.startsWith("/api/x/github/pr?") ? pr : p.startsWith("/api/x/github/diff") ? {diff: ""} : {};
await openInbox(); await flush(); await flush();
rowsOf(Object.assign(new El("x"), {kids: lastSheet()}))[0].attrs.onclick(); await flush(); await flush();
const root = lastSheet()[lastSheet().length - 1];
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
sent.length = 0;
find(root, n => n.tag === "button" && text(n) === "Open").attrs.onclick();   // the review session of the row
const hash = location.hash;
const crow = find(root, n => n.tag === "div" && n.kids.some(k => k.tag === "code" && text(k) === "review-x-7"));
find(crow, n => n.tag === "button" && text(n) === "Close").attrs.onclick(); await flush();
crow.after_.kids.find(k => k.attrs && k.attrs.class === "gh-btns").kids[0].attrs.onclick(); await flush(); await flush();
console.log(JSON.stringify({hash, sent: sent.map(s => ({path: s.path.split("?")[0], body: s.body, opts: s.opts})),
  prAsked: calls.filter(c => c.startsWith("/api/x/github/pr?"))}));""")
        self.assertEqual(r["hash"], "#/s/pc:review-x-7")
        close = [s for s in r["sent"] if s["path"].endswith("/close")]
        self.assertEqual(len(close), 1)
        self.assertEqual(close[0]["body"]["session"], "pc:review-x-7")   # never the bare name: it could be a local session's
        self.assertNotIn("machine", close[0]["body"])   # the plugin is never sent the page's own routing hint
        for s in r["sent"]:   # every call is addressed to pc: by its machine option, or by the prefixed session
            self.assertTrue((s.get("opts") or {}).get("machine") == "pc" or (s["body"] or {}).get("session", "").startswith("pc:"), s)
        self.assertTrue(all("machine=" not in c for c in r["prAsked"]), r["prAsked"])

    def test_a_row_of_this_computer_sends_no_machine(self):
        r = self.run_js(self.INBOX + r"""
machineList = [{name: null, state: "online", local: true}, {name: "pc", state: "online"}];
answer = (p, body, opts) => p.startsWith("/api/x/github/inbox") ? ((opts || {}).machine ? inboxOf([]) : inboxOf([row(7, "github.com/acme/widget", "2026-12-02T00:00:00Z")]))
  : p.startsWith("/api/x/github/pr?") ? payload({sessions: ["review-x-7"]}) : p.startsWith("/api/x/github/diff") ? {diff: ""} : {};
await openInbox(); await flush(); await flush();
rowsOf(Object.assign(new El("x"), {kids: lastSheet()}))[0].attrs.onclick(); await flush(); await flush();
const root = lastSheet()[lastSheet().length - 1];
const find = (n, f) => n instanceof El ? (f(n) ? n : n.kids.map(k => find(k, f)).find(Boolean)) : null;
find(root, n => n.tag === "button" && text(n) === "Open").attrs.onclick();
console.log(JSON.stringify({hash: location.hash, opts: sent.filter(s => s.path.includes("/pr?")).map(s => s.opts || null)}));""")
        self.assertEqual(r["hash"], "#/s/review-x-7")
        self.assertEqual(r["opts"], [None])

    def test_the_wait_only_cuts_when_several_machines_are_asked_and_stale_ones_are_tried(self):
        r = self.run_js(self.INBOX + r"""
const rt = globalThis.setTimeout;   // the 15 s wait runs out at once
globalThis.setTimeout = (f, ms, ...a) => ms === 15000 ? (f(), 0) : rt(f, ms, ...a);
answer = p => inboxOf([row(2, "github.com/acme/widget", "2026-12-02T00:00:00Z")]);
await openInbox(); await flush(); await flush();
const one = {rows: rowTexts().length, warns: warns()};
machineList = [{name: "pc", state: "stale"}, {name: "nas", state: "connecting"}]; sent.length = 0;
await openInbox(); await flush(); await flush();
console.log(JSON.stringify({one, two: {warns: warns(), asked: sent.map(s => (s.opts || {}).machine)}}));""")
        self.assertEqual(r["one"], {"rows": 1, "warns": []})   # one machine: no page-side cut (the route has 30 s)
        self.assertEqual(sorted(r["two"]["asked"]), ["nas", "pc"])   # not "offline": asked
        self.assertEqual(sorted(r["two"]["warns"]), ["nas: no answer", "pc: no answer"])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestGrovyHighlight(unittest.TestCase):
    """The git extension's grovy.highlight, with the real Prism: lines of nodes, and multi-line tokens cut per line."""

    def run_js(self, body):
        src = lambda n: pathlib.Path(ROOT, "extensions", n).read_text(encoding="utf-8")
        js = ("globalThis.window = globalThis; window.matchMedia = () => ({matches: false, addEventListener() {}}); const h = (tag, attrs, ...kids) => ({tag, class: (attrs || {}).class, kids: kids.flat()}); let hl;\n"
              "const grovy = new Proxy({h, css() {}, slot: () => ({append() {}}), highlighter: f => { hl = f; }, extension: (n, f) => f(grovy)}, {get: (t, k) => k in t ? t[k] : () => {}});\n"
              + src("prism.js") + "\nglobalThis.document = {addEventListener() {}, createElement: () => ({})};\n" + src("git.js") + "\n"
              "const flat = n => typeof n === 'string' ? n : [n.class, n.kids.map(flat)];\n" + body)
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_lines_and_languages(self):
        r = self.run_js(r"""
const py = hl("a.py", "x = 1  # c\n\"\"\"doc\nmore\"\"\"\ny");
console.log(JSON.stringify({n: py.length, first: py[0].map(flat), doc: [py[1].map(flat), py[2].map(flat)],
  none: hl("a.unknownext", "x"), big: hl("a.py", "x".repeat(6000))}));""")
        self.assertEqual(r["n"], 4)   # one array per line of the text
        self.assertTrue(any(isinstance(x, list) and "number" in x[0] for x in r["first"]))
        self.assertTrue(any(isinstance(x, list) and "comment" in x[0] for x in r["first"]))
        # a string spanning lines: each of its lines is a span of its own, same classes
        self.assertIn("string", r["doc"][0][0][0])
        self.assertIn("string", r["doc"][1][0][0])
        self.assertIsNone(r["none"])   # no grammar: plain
        self.assertIsNone(r["big"])    # a line past the cap: plain

    def test_a_nested_token_stays_inside_its_parents_span(self):
        """The stylesheet picks a span's colour from its classes, the later rule winning: an attribute value carrying its
        tag's class too (as one span) was coloured as the tag, not as a string."""
        r = self.run_js(r"""
const classes = [], all = n => { if (typeof n !== "string") { classes.push(n.class.split(" ")); n.kids.forEach(all); } };
hl("a.html", '<a href="x">')[0].forEach(all);
console.log(JSON.stringify(classes));""")
        self.assertTrue(any("attr-value" in c and "tag" not in c for c in r))   # its own span, inside the tag's
        self.assertFalse(any("attr-value" in c and "tag" in c for c in r))


if __name__ == "__main__":
    unittest.main()
