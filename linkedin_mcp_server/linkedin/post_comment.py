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

        # Find the submit button that belongs to THIS comment box. Walk up
        # from the editor through its ancestors and rank every button found
        # there. This keeps the page-wide "Comment" toggle in the social
        # activity bar — which opens, not submits, the editor — out of the
        # result unless no real submit candidate exists. Selectors use role,
        # aria-label and visible text, not layout class names.
        probe = await self._page.evaluate(
            """() => {
                const visible = b => !b.disabled &&
                    (b.offsetWidth || b.offsetHeight || b.getClientRects().length);
                const editor = document.querySelector(
                    'div[role="textbox"][contenteditable="true"]'
                );
                if (!editor) return { ok: false, reason: 'editor_gone', buttons: [] };
                const label = b =>
                    (b.getAttribute('aria-label') || '').trim().toLowerCase();
                const text = b => (b.innerText || '').trim().toLowerCase();
                const score = b => {
                    if ((b.getAttribute('type') || '').toLowerCase() === 'submit')
                        return 0;
                    if (['post', 'post comment'].includes(label(b))) return 1;
                    if (['post', 'comment'].includes(text(b))) return 2;
                    return 99;
                };
                const containers = [];
                if (editor.closest('form')) containers.push(editor.closest('form'));
                let node = editor;
                for (let up = 0; node && up < 6; up++, node = node.parentElement) {
                    if (node.querySelectorAll('button').length &&
                        !containers.includes(node)) {
                        containers.push(node);
                    }
                }
                const candidates = [];
                for (const scope of containers) {
                    for (const b of scope.querySelectorAll('button')) {
                        if (!candidates.includes(b)) candidates.push(b);
                    }
                }
                const snapshot = buttons => buttons.map(b => ({
                    label: b.getAttribute('aria-label'),
                    type: b.getAttribute('type'),
                    text: (b.innerText || '').slice(0, 40),
                    disabled: b.disabled,
                }));
                const visibleRanked = candidates.filter(visible)
                    .sort((a, b) => score(a) - score(b));
                const btn = visibleRanked.find(b => score(b) < 99);
                if (!btn) {
                    return {
                        ok: false,
                        reason: 'no_submit_candidate',
                        buttons: snapshot(candidates),
                    };
                }
                btn.setAttribute('data-mcp-comment-submit', '1');
                return { ok: true };
            }"""
        )
        submitted = False
        if probe.get("ok"):
            # Press the button with trusted pointer events through CDP.
            # LinkedIn's submit handler does not act on a synthetic JS click,
            # which is why earlier runs left the comment typed but unposted.
            btn_loc = self._page.locator('button[data-mcp-comment-submit="1"]')
            box = await btn_loc.bounding_box()
            if box:
                await self._page.mouse.move(
                    box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                )
                await self._page.mouse.down()
                await self._page.mouse.up()
                submitted = True
            else:
                submitted = await self._page.evaluate(
                    """() => {
                        const btn = document.querySelector(
                            'button[data-mcp-comment-submit="1"]'
                        );
                        if (!btn) return false;
                        btn.dispatchEvent(new MouseEvent('pointerdown',
                            {bubbles: true}));
                        btn.dispatchEvent(new MouseEvent('mousedown',
                            {bubbles: true}));
                        btn.dispatchEvent(new MouseEvent('pointerup',
                            {bubbles: true}));
                        btn.dispatchEvent(new MouseEvent('mouseup',
                            {bubbles: true}));
                        btn.click();
                        return true;
                    }"""
                )
            await self._page.evaluate(
                """() => document
                    .querySelectorAll('[data-mcp-comment-submit]')
                    .forEach(b => b.removeAttribute('data-mcp-comment-submit'))"""
            )
        if not submitted:
            detail = ""
            if probe.get("buttons"):
                detail = " Candidate buttons: " + json.dumps(probe["buttons"])
            elif probe.get("reason"):
                detail = f" Reason: {probe['reason']}."
            return comment_action_result(
                self._page.url,
                "post_unavailable",
                "LinkedIn did not expose an enabled Post button for the comment."
                + detail,
            )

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
            return comment_action_result(
                self._page.url,
                "post_unconfirmed",
                "LinkedIn did not confirm that the comment was posted. "
                f"Editor content after submit: {editor_state!r}",
            )

        return comment_action_result(
            self._page.url,
            "posted",
            "Comment posted.",
            posted=True,
        )
