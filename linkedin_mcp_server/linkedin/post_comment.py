"""Comment on a LinkedIn post through the logged-in browser session.

Write action with explicit confirmation gating, mirroring MessageSender's
dry-run contract: with ``confirm_post`` False the comment editor is opened
but nothing is typed, and the caller gets ``confirmation_required``.
"""

from __future__ import annotations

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
        opened = await self._page.evaluate(
            """() => {
                const visible = b => !b.disabled &&
                    (b.offsetWidth || b.offsetHeight || b.getClientRects().length);
                const target = Array.from(document.querySelectorAll(
                    'button[aria-label*="Comment"], button[aria-label*="comment"]'
                )).find(visible);
                if (!target) return false;
                target.click();
                return true;
            }"""
        )
        if not opened:
            return comment_action_result(
                self._page.url,
                "comment_box_unavailable",
                "LinkedIn did not expose a Comment action for this post. "
                "The post may be closed for comments.",
            )

        # Focus the comment editor: a contenteditable textbox. On a single-post
        # view it is the only role="textbox" on the page.
        focused = await self._page.evaluate(
            """() => {
                const el = document.querySelector(
                    'div[role="textbox"][contenteditable="true"]'
                );
                if (!el) return false;
                el.focus();
                return true;
            }"""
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
        # the Post button.
        await self._session.delay(0.1)
        await self._page.keyboard.type(comment_text, delay=15)
        await self._session.delay(0.3)
        await self._session.delay(1.0)  # allow React to process keyboard input

        # Submit via JS click on any visible enabled submit/Post button inside
        # the comment editor container; fall back to a page-wide lookup with a
        # visible-text match as the last resort.
        submitted = await self._page.evaluate(
            """() => {
                const visible = b => !b.disabled &&
                    (b.offsetWidth || b.offsetHeight || b.getClientRects().length);
                const looksSubmit = b =>
                    b.type === 'submit' ||
                    (b.getAttribute('aria-label') || '').toLowerCase().includes('post') ||
                    ['post', 'comment'].includes((b.innerText || '').trim().toLowerCase());
                const editor = document.querySelector(
                    'div[role="textbox"][contenteditable="true"]'
                );
                const scopes = [];
                if (editor) {
                    const container = editor.closest('form')
                        || editor.closest('section')
                        || editor.parentElement?.parentElement;
                    if (container) scopes.push(container);
                }
                scopes.push(document);
                for (const scope of scopes) {
                    const btn = Array.from(scope.querySelectorAll('button'))
                        .filter(visible).find(looksSubmit);
                    if (btn) { btn.click(); return true; }
                }
                return false;
            }"""
        )
        if not submitted:
            return comment_action_result(
                self._page.url,
                "post_unavailable",
                "LinkedIn did not expose an enabled Post button for the comment.",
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
            )
        except PlaywrightTimeoutError:
            confirmed = False

        if not confirmed:
            return comment_action_result(
                self._page.url,
                "post_unconfirmed",
                "LinkedIn did not confirm that the comment was posted.",
            )

        return comment_action_result(
            self._page.url,
            "posted",
            "Comment posted.",
            posted=True,
        )
