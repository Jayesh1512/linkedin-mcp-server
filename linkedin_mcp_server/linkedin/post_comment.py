"""Comment on a LinkedIn post through the logged-in browser session.

Write action with explicit confirmation gating, mirroring MessageSender's
dry-run contract: with ``confirm_post`` False the comment editor is opened
but nothing is typed, and the caller gets ``confirmation_required``.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

logger = logging.getLogger(__name__)

_ACTIVITY_URN_RE = re.compile(r"(?:urn:li:activity:|activity:)?(\d{8,})")


def normalize_post_url(post_url: str) -> str | None:
    """Normalize a post reference to a LinkedIn permalink.

    Accepts a full https permalink (``/feed/update/...`` or ``/posts/<slug>/``),
    a relative permalink path, an activity URN (``urn:li:activity:<id>``), or a
    bare activity id. Returns None for anything else.
    """
    value = (post_url or "").strip()
    if not value:
        return None
    if "linkedin.com/" in value:
        return value if value.startswith("http") else f"https://www.linkedin.com{value}"
    if value.startswith("/feed/") or value.startswith("/posts/"):
        return f"https://www.linkedin.com{value}"
    match = _ACTIVITY_URN_RE.search(value)
    if match:
        return f"https://www.linkedin.com/feed/update/urn:li:activity:{match.group(1)}/"
    return None


def comment_action_result(
    url: str,
    status: str,
    message: str,
    *,
    posted: bool = False,
) -> dict[str, Any]:
    """Build a structured response for the comment_on_post tool."""
    return {
        "url": url,
        "status": status,
        "message": message,
        "posted": posted,
    }


class PostCommenter:
    """Comment on posts through LinkedIn's browser UI."""

    def __init__(self, session: PageSession, navigator: PageNavigator):
        self._session = session
        self._navigator = navigator
        self._page = session.page

    async def comment_on_post(
        self,
        post_url: str,
        comment_text: str,
        *,
        confirm_post: bool,
    ) -> dict[str, Any]:
        """Comment on a LinkedIn post with explicit confirmation gating.

        Args:
            post_url: Post permalink (``/feed/update/...``, ``/posts/<slug>/``),
                an activity URN, or a bare activity id.
            comment_text: The comment text to post.
            confirm_post: Must be True to actually submit (False does a dry run).
        """
        if not (comment_text or "").strip():
            return comment_action_result(
                post_url,
                "invalid_comment_text",
                "The comment text is empty.",
            )

        canonical_url = normalize_post_url(post_url)
        if canonical_url is None:
            return comment_action_result(
                post_url,
                "invalid_post_url",
                "Provide a LinkedIn post permalink (/feed/update/..., /posts/...), "
                "an activity URN, or a bare activity id.",
            )

        await self._navigator._navigate_to_page(canonical_url)
        await self._session.check_rate_limit()

        try:
            await self._page.wait_for_selector("main")
        except PlaywrightTimeoutError:
            logger.debug("Post page did not fully load for %s", canonical_url)

        await self._session.dismiss_modal()

        # Open the comment editor. On a single-post view the comment control
        # lives in the social activity bar. Click any visible enabled button
        # labelled Comment; if none exists the post may be closed for comments.
        #
        # patchright quirk (as in MessageSender): actionability checks block
        # .click(), so click via evaluate() on the element reference. Selectors
        # use only role + aria-label, not layout class names.
        #
        # The editor mounts a moment after the click (React render), so wait
        # for it instead of probing the DOM immediately. One retry click.
        _CLICK_COMMENT_JS = """() => {
            const visible = b => !b.disabled &&
                (b.offsetWidth || b.offsetHeight || b.getClientRects().length);
            const target = Array.from(document.querySelectorAll(
                'button[aria-label*="Comment"], button[aria-label*="comment"]'
            )).find(visible);
            if (!target) return false;
            target.click();
            return true;
        }"""
        _EDITOR_SELECTOR = 'div[role="textbox"][contenteditable="true"]'
        editor_open = False
        for attempt in range(2):
            opened = await self._page.evaluate(_CLICK_COMMENT_JS)
            if not opened:
                return comment_action_result(
                    self._page.url,
                    "comment_box_unavailable",
                    "LinkedIn did not expose a Comment action for this post. "
                    "The post may be closed for comments.",
                )
            try:
                await self._page.wait_for_selector(
                    _EDITOR_SELECTOR, state="attached", timeout=8000
                )
                editor_open = True
                break
            except PlaywrightTimeoutError:
                logger.debug(
                    "Comment editor not in DOM after click (attempt %d)",
                    attempt + 1,
                )
        if not editor_open:
            return comment_action_result(
                self._page.url,
                "editor_focus_failed",
                "Comment editor did not open after clicking Comment.",
            )

        # Focus the comment editor: a contenteditable textbox. On a single-post
        # view it is the only role="textbox" on the page.
        focused = await self._page.evaluate(
            """selector => {
                const el = document.querySelector(selector);
                if (!el) return false;
                el.focus();
                return true;
            }""",
            _EDITOR_SELECTOR,
        )
        if not focused:
            return comment_action_result(
                self._page.url,
                "editor_focus_failed",
                "Comment editor did not open after clicking Comment.",
            )

        if not confirm_post:
            return comment_action_result(
                self._page.url,
                "confirmation_required",
                "Comment editor is ready. Set confirm_post=true to submit the comment.",
            )

        # Same typing strategy as MessageSender: focus via evaluate() and type
        # via page.keyboard.type() so React sees real key events and enables
        # the Post button. Clear any stale draft first, so a retried run after
        # a partial failure cannot post the text twice.
        await self._session.delay(0.1)
        await self._page.keyboard.press("ControlOrMeta+a")
        await self._page.keyboard.press("Backspace")
        await self._page.keyboard.type(comment_text, delay=15)
        await self._session.delay(0.3)
        await self._session.delay(1.0)  # allow React to process keyboard input

        # Find and pin the submit button that belongs to THIS comment box, and
        # wait until the same pre-click contract the message sender proves out
        # holds: the editor keeps focus, its content matches the text, and the
        # button is enabled. LinkedIn renders parts of the comment box inside
        # open shadow roots, so the search walks ancestors AND shadow roots.
        # Selectors use role, aria-label and visible text, not layout classes.
        _PIN_SUBMIT_JS = """({ expected }) => {
            const normalize = v => (v || '').replace(/\\s+/g, ' ').trim();
            const editor = document.querySelector(
                'div[role="textbox"][contenteditable="true"]'
            );
            if (!editor) return false;
            const collect = (root, out, depth) => {
                if (depth > 12) return;
                for (const el of root.querySelectorAll('*')) {
                    if (el.tagName === 'BUTTON' ||
                        (el.getAttribute && el.getAttribute('role') === 'button')) {
                        out.push(el);
                    }
                    if (el.shadowRoot) collect(el.shadowRoot, out, depth + 1);
                }
            };
            const label = b =>
                ((b.getAttribute && b.getAttribute('aria-label')) || '')
                    .trim().toLowerCase();
            const text = b => ((b.innerText !== undefined
                ? b.innerText : (b.textContent || '')) || '').trim().toLowerCase();
            const score = b => {
                const l = label(b), t = text(b);
                if (['post', 'post comment', 'comment'].includes(l)) return 0;
                if (['post', 'comment'].includes(t)) return 1;
                if (l.startsWith('post') || l.startsWith('comment')) return 2;
                if (t.startsWith('post') || t.startsWith('comment')) return 3;
                return 99;
            };
            const disabled = b => !!(b.disabled ||
                (b.getAttribute('aria-disabled') || '').toLowerCase() === 'true');
            const visible = b => !!(b.offsetWidth || b.offsetHeight ||
                b.getClientRects().length);
            const containers = [];
            if (editor.closest('form')) containers.push(editor.closest('form'));
            let node = editor;
            for (let up = 0; node && up < 10; up++, node = node.parentElement) {
                containers.push(node);
            }
            const found = [];
            for (const c of containers) collect(c, found, 0);
            const uniq = [...new Set(found)];
            const classes = b => {
                const cn = b.className;
                const value = cn && cn.baseVal !== undefined ? cn.baseVal : cn;
                return (value || '').toString().slice(0, 80);
            };
            window.__mcpCommentButtons = uniq.slice(0, 25).map(b => ({
                tag: b.tagName,
                label: b.getAttribute ? b.getAttribute('aria-label') : null,
                type: b.getAttribute ? b.getAttribute('type') : null,
                text: text(b).slice(0, 40),
                disabled: disabled(b),
                cls: classes(b),
            }));
            const ranked = uniq.filter(b => visible(b) && score(b) < 99)
                .sort((a, b) => score(a) - score(b));
            if (!ranked.length) return false;
            const btn = ranked.find(b => !disabled(b));
            if (!btn) return false;
            if (normalize(editor.innerText) !== normalize(expected)) return false;
            if (document.activeElement !== editor) editor.focus();
            if (document.activeElement !== editor) return false;
            return true;
        }"""
        try:
            await self._page.wait_for_function(
                _PIN_SUBMIT_JS,
                arg={"expected": comment_text},
                timeout=10000,
            )
        except PlaywrightTimeoutError:
            state = await self._page.evaluate(
                "() => window.__mcpCommentButtons || []"
            )
            return comment_action_result(
                self._page.url,
                "post_unavailable",
                "No active submit button for the comment within 10s. "
                "Candidate buttons: " + json.dumps(state),
            )

        # Submit attempts. LinkedIn re-renders the submit button when the
        # comment content changes (componentkey remounts), and the button can
        # sit below the visible viewport, where pointer events hit nothing and
        # elementFromPoint returns null. So every attempt re-finds the CURRENT
        # button node, scrolls it into view, and presses it: a synthetic click
        # first — the mechanism the message sender proves out — then trusted
        # pointer events at fresh coordinates.
        _SUBMIT_ONCE_JS = """(synthetic) => {
            const findBtn = () => {
                const editor = document.querySelector(
                    'div[role="textbox"][contenteditable="true"]');
                if (!editor) return null;
                const collect = (root, out, depth) => {
                    if (depth > 12) return;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.tagName === 'BUTTON') out.push(el);
                        if (el.shadowRoot) collect(el.shadowRoot, out, depth + 1);
                    }
                };
                const found = [];
                let node = editor;
                for (let up = 0; node && up < 10; up++, node = node.parentElement) {
                    collect(node, found, 0);
                }
                const text = b => ((b.innerText || '') || '').trim().toLowerCase();
                const disabled = b => !!(b.disabled ||
                    (b.getAttribute('aria-disabled') || '').toLowerCase() === 'true');
                const visible = b => !!(b.offsetWidth || b.offsetHeight ||
                    b.getClientRects().length);
                const cands = [...new Set(found)].filter(b =>
                    visible(b) && !disabled(b) &&
                    ['post', 'comment'].includes(text(b)));
                return cands[0] || null;
            };
            const btn = findBtn();
            if (!btn) return { found: false };
            btn.scrollIntoView({ block: 'center' });
            if (synthetic) {
                btn.click();
                return { found: true, mode: 'synthetic' };
            }
            const r = btn.getBoundingClientRect();
            return { found: true, mode: 'mouse',
                     x: r.x + r.width / 2, y: r.y + r.height / 2 };
        }"""
        _CLEARED_JS = """() => {
            const editor = document.querySelector(
                'div[role="textbox"][contenteditable="true"]');
            return !editor ||
                (editor.innerText || '').replace(/\\s+/g, ' ').trim() === '';
        }"""
        submitted = False
        attempts_used = 0
        for attempt in range(3):
            attempts_used = attempt + 1
            info = await self._page.evaluate(_SUBMIT_ONCE_JS, attempt == 0)
            if not info or not info.get("found"):
                return comment_action_result(
                    self._page.url,
                    "post_unavailable",
                    "LinkedIn did not expose an enabled Post button for the comment.",
                )
            if info.get("mode") == "mouse":
                await self._page.mouse.click(info["x"], info["y"])
            try:
                await self._page.wait_for_function(_CLEARED_JS, timeout=6000)
                submitted = True
                break
            except PlaywrightTimeoutError:
                continue
        self._last_submit_diag = {"attempts_used": attempts_used,
                                  "submitted": submitted}
        # Deep dump at failure time: the live submit button's HTML, React
        # props, what actually sits at its coordinates, and the editor's
        # ProseMirror structure.
        self._last_submit_dump = await self._page.evaluate(
            """() => {
                const findBtn = () => {
                    const editor = document.querySelector(
                        'div[role="textbox"][contenteditable="true"]');
                    if (!editor) return null;
                    const collect = (root, out, depth) => {
                        if (depth > 12) return;
                        for (const el of root.querySelectorAll('*')) {
                            if (el.tagName === 'BUTTON') out.push(el);
                            if (el.shadowRoot)
                                collect(el.shadowRoot, out, depth + 1);
                        }
                    };
                    const found = [];
                    let node = editor;
                    for (let up = 0; node && up < 10;
                         up++, node = node.parentElement) collect(node, found, 0);
                    const text = b =>
                        ((b.innerText || '') || '').trim().toLowerCase();
                    const cands = [...new Set(found)]
                        .filter(b => ['post', 'comment'].includes(text(b)));
                    return cands[0] || null;
                };
                const btn = findBtn();
                if (!btn) return { buttonPresent: false };
                const r = btn.getBoundingClientRect();
                const at = document.elementFromPoint(
                    r.x + r.width / 2, r.y + r.height / 2);
                const propsKey = Object.keys(btn)
                    .find(k => k.startsWith('__reactProps$'));
                const props = propsKey ? btn[propsKey] : null;
                const editor = document.querySelector(
                    'div[role="textbox"][contenteditable="true"]');
                return {
                    buttonPresent: true,
                    outerHtml: btn.outerHTML.slice(0, 800),
                    rect: { x: r.x, y: r.y, w: r.width, h: r.height },
                    clickTarget: at ? at.tagName : null,
                    clickIsSelf: at === btn || !!(at && btn.contains(at)),
                    hasOnClick: !!(props && typeof props.onClick === 'function'),
                    reactPropKeys: props ? Object.keys(props) : null,
                    disabled: !!(btn.disabled ||
                        (btn.getAttribute('aria-disabled') || '').toLowerCase()
                            === 'true'),
                    editorHtml: editor ? editor.innerHTML.slice(0, 1000) : null,
                    editorCount: document.querySelectorAll(
                        'div[role="textbox"][contenteditable="true"]').length,
                };
            }"""
        )

        await self._page.evaluate("() => { delete window.__mcpCommentSubmit; }")

        # Success signal: LinkedIn clears the editor and renders the comment in
        # the comments list. So the editor must be empty (or gone) and the
        # comment text must be visible on the page.
        confirmed = True
        try:
            await self._page.wait_for_function(
                """({ expected }) => {
                    const normalize = value =>
                        (value || '').replace(/\\s+/g, ' ').trim();
                    const editor = document.querySelector(
                        'div[role="textbox"][contenteditable="true"]'
                    );
                    const editorText = normalize(editor ? editor.innerText : '');
                    const bodyText = normalize(document.body?.innerText || '');
                    return editorText === '' && bodyText.includes(normalize(expected));
                }""",
                arg={"expected": comment_text},
                timeout=15000,
            )
        except PlaywrightTimeoutError:
            confirmed = False

        if not confirmed:
            editor_state = await self._page.evaluate(
                """() => {
                    const editor = document.querySelector(
                        'div[role="textbox"][contenteditable="true"]'
                    );
                    return editor
                        ? editor.innerText.slice(0, 120)
                        : '<editor gone>';
                }"""
            )
            buttons = await self._page.evaluate(
                "() => window.__mcpCommentButtons || []"
            )
            detail = (" Candidate buttons: " + json.dumps(buttons)
                      + " Submit diagnostics: "
                      + json.dumps(getattr(self, "_last_submit_diag", None))
                      + " Submit dump: "
                      + json.dumps(getattr(self, "_last_submit_dump", None)))
            return comment_action_result(
                self._page.url,
                "post_unconfirmed",
                "LinkedIn did not confirm that the comment was posted. "
                f"Editor content after submit: {editor_state!r}." + detail,
            )

        return comment_action_result(
            self._page.url,
            "posted",
            "Comment posted.",
            posted=True,
        )

    async def debug_comment_dom(self) -> dict[str, Any]:
        """Dump the live comment-box DOM for diagnosis. Read-only, no clicks."""
        return await self._page.evaluate(
            """() => {
                const visible = el => !!(el.offsetWidth || el.offsetHeight ||
                    el.getClientRects().length);
                const describe = el => {
                    if (!el) return null;
                    const cn = el.className;
                    const cls = (cn && cn.baseVal !== undefined ? cn.baseVal
                        : cn || '').toString().slice(0, 100);
                    const r = el.getBoundingClientRect();
                    return {
                        tag: el.tagName,
                        cls,
                        text: (el.innerText || '').slice(0, 40),
                        label: el.getAttribute ? el.getAttribute('aria-label') : null,
                        type: el.getAttribute ? el.getAttribute('type') : null,
                        disabled: !!(el.disabled ||
                            (el.getAttribute('aria-disabled') || '').toLowerCase()
                                === 'true'),
                        visible: visible(el),
                        rect: { x: Math.round(r.x), y: Math.round(r.y),
                                w: Math.round(r.width), h: Math.round(r.height) },
                    };
                };
                const editors = Array.from(document.querySelectorAll(
                    'div[role="textbox"][contenteditable="true"]'));
                const editor = editors[0];
                if (!editor) {
                    return { url: location.href, editorCount: editors.length };
                }
                const collect = (root, out, depth) => {
                    if (depth > 12) return;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.tagName === 'BUTTON' ||
                            (el.getAttribute && el.getAttribute('role') === 'button')) {
                            out.push(el);
                        }
                        if (el.shadowRoot) collect(el.shadowRoot, out, depth + 1);
                    }
                };
                const containers = [];
                if (editor.closest('form')) containers.push(editor.closest('form'));
                let node = editor;
                for (let up = 0; node && up < 10; up++, node = node.parentElement) {
                    containers.push(node);
                }
                const found = [];
                for (const c of containers) collect(c, found, 0);
                const uniq = [...new Set(found)];
                const buttons = uniq.map(b => {
                    const d = describe(b);
                    const r = b.getBoundingClientRect();
                    const at = document.elementFromPoint(
                        r.x + r.width / 2, r.y + r.height / 2);
                    return { ...d,
                        clickTarget: at ? at.tagName +
                            '.' + (at.className || '').toString().slice(0, 60) : null,
                        clickIsSelf: at === b || !!(at && b.contains(at)),
                    };
                });
                const chain = [];
                let n = editor;
                for (let up = 0; n && up < 10; up++, n = n.parentElement) {
                    chain.push(n.tagName +
                        '.' + (n.className || '').toString().slice(0, 60));
                }
                const form = editor.closest('form');
                return {
                    url: location.href,
                    editorCount: editors.length,
                    editor: describe(editor),
                    editorFocused: document.activeElement === editor,
                    ancestorChain: chain,
                    formPresent: !!form,
                    formHtml: form ? form.outerHTML.slice(0, 6000) : null,
                    buttons,
                };
            }"""
        )
