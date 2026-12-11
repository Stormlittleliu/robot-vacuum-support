# -*- coding: utf-8 -*-
"""Component checks for the product UI image-attachment flow.

Scope: this module reads ``product_ui/index.html`` only.  It verifies the
fixed frontend contract (multipart upload, ``attachment_ids``, media
descriptor rendering, auth-aware media fetch, object-URL lifecycle and the
retry path) and, when Node is available, parses the real inline script and
exercises the DOM-free media helpers.  It does not start the backend and is
not a substitute for the full HTTP/SSE acceptance path.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "product_ui" / "index.html"
NODE = shutil.which("node")
HELPERS_START = "/* RVSMEDIA_HELPERS_START */"
HELPERS_END = "/* RVSMEDIA_HELPERS_END */"
SEND_START = "/* RVSSEND_START */"
SEND_END = "/* RVSSEND_END */"


@pytest.fixture(scope="module")
def index_text() -> str:
    return INDEX.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def script(index_text: str) -> str:
    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", index_text, re.S)
    assert scripts, "product_ui/index.html has no inline script"
    return max(scripts, key=len)


def between(value: str, start: str, end: str) -> str:
    begin = value.index(start)
    finish = value.index(end, begin)
    return value[begin + len(start): finish]


def require_node() -> str:
    if not NODE:
        pytest.skip("Node.js is not available for the inline-script parse check")
    return NODE


def run_node(script_text: str) -> subprocess.CompletedProcess:
    node = require_node()
    return subprocess.run(
        [node],
        input=script_text,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )


def helper_source(script: str) -> str:
    return between(script, HELPERS_START, HELPERS_END)


def test_inline_javascript_parses_with_node(script: str) -> None:
    node = require_node()
    completed = subprocess.run(
        [node, "--check"],
        input=script,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    assert completed.returncode == 0, completed.stderr


def test_media_helpers_enforce_the_contract(script: str) -> None:
    harness = textwrap.dedent(
        """
        const assert = require("node:assert/strict");
        """
    ) + helper_source(script) + textwrap.dedent(
        """

        assert.equal(mediaPath("/sessions/s1/images/i1"), "/sessions/s1/images/i1");
        assert.equal(mediaPath("/api/sessions/s1/images/i1"), "/sessions/s1/images/i1");
        assert.equal(mediaPath("/knowledge/media/k1"), "/knowledge/media/k1");
        assert.equal(mediaPath("/api/knowledge/media/k1"), "/knowledge/media/k1");
        assert.equal(mediaPath("/sessions/s1/images/i1?rev=2"), "");
        assert.equal(mediaPath("/sessions/s1/images/i1#frag"), "");
        assert.equal(mediaPath("/sessions/s1/images/i1%20x"), "/sessions/s1/images/i1%20x");
        assert.equal(mediaPath("/sessions/%2e%2e/admin"), "");
        assert.equal(mediaPath("/sessions/a%2fb"), "");
        assert.equal(mediaPath("/sessions/a%5cb"), "");
        assert.equal(mediaPath("https://evil.example/sessions/x"), "");
        assert.equal(mediaPath("//evil.example/sessions/x"), "");
        assert.equal(mediaPath("javascript:alert(1)"), "");
        assert.equal(mediaPath("/admin"), "");
        assert.equal(mediaPath("/sessions/../admin"), "");
        assert.equal(mediaPath("/sessions/s1/./images"), "");
        assert.equal(mediaPath("/sessions/s1//images"), "");
        assert.equal(mediaPath("/sessions/s1\\\\images"), "");
        assert.equal(mediaPath("/api/api/sessions/x"), "");
        assert.equal(mediaPath(null), "");

        assert.equal(safeHttpUrl("https://example.com/a?b=1"), "https://example.com/a?b=1");
        assert.equal(safeHttpUrl("http://example.com"), "http://example.com/");
        assert.equal(safeHttpUrl(" javascript:alert(1) "), "");
        assert.equal(safeHttpUrl("data:text/html,<script>x</script>"), "");
        assert.equal(safeHttpUrl("/relative"), "");
        assert.equal(safeHttpUrl("https://"), "");
        assert.equal(safeHttpUrl(null), "");

        const descriptor = normalizeMediaDescriptor({
          id: " img-1 ",
          href: "/sessions/s1/images/img-1",
          mime_type: "image/png",
          alt: "图片",
          source_url: "https://example.com/source",
          source_page: "javascript:alert(1)",
        });
        assert.equal(descriptor.id, "img-1");
        assert.equal(descriptor.href, "/sessions/s1/images/img-1");
        assert.equal(descriptor.mime_type, "image/png");
        assert.equal(descriptor.alt, "图片");
        assert.equal(descriptor.source_url, "https://example.com/source");
        assert.equal(descriptor.source_page, undefined);
        assert.equal(normalizeMediaDescriptor({ href: "/sessions/s1/images/i1" }), null);
        assert.equal(normalizeMediaDescriptor(null), null);

        const max = 5 * 1024 * 1024;
        assert.equal(imageFileError({ name: "a.png", type: "image/png", size: max }), "");
        assert.match(imageFileError({ name: "a.png", type: "image/png", size: max + 1 }), /5 MiB/);
        assert.match(imageFileError({ name: "a.gif", type: "image/gif", size: 10 }), /PNG/);
        assert.equal(imageFileError({ name: "a.JPG", type: "", size: 10 }), "");
        assert.match(imageFileError({ name: "a.txt", type: "", size: 10 }), /PNG/);
        assert.match(imageFileError(null), /选择/);

        assert.equal(isAllowedImageMime(""), true);
        assert.equal(isAllowedImageMime("image/jpeg"), true);
        assert.equal(isAllowedImageMime("image/svg+xml"), false);
        assert.equal(isAllowedImageMime("text/html"), false);

        console.log("helpers-ok");
        """
    )
    completed = run_node(harness)
    assert completed.returncode == 0, completed.stderr
    assert "helpers-ok" in completed.stdout


def test_upload_posts_multipart_file_field_to_the_session_images_endpoint(
    script: str,
) -> None:
    harness = textwrap.dedent(
        """
        const assert = require("node:assert/strict");
        const calls = [];
        let reply = async () => ({
          ok: true,
          status: 201,
          json: async () => ({
            id: "img-1",
            href: "/sessions/s%201/images/img-1",
            mime_type: "image/png",
            alt: "图片",
            source_url: "https://example.com/source",
            source_page: "javascript:alert(1)",
          }),
        });
        const apiFetch = async (path, options) => { calls.push({ path, options }); return reply(); };
        """
    ) + helper_source(script) + textwrap.dedent(
        """

        (async () => {
          const blob = new Blob([new Uint8Array([1, 2, 3])], { type: "image/png" });
          const descriptor = await uploadImage("s 1", blob);

          assert.equal(calls.length, 1);
          assert.equal(calls[0].path, "/sessions/s%201/images");
          assert.equal(calls[0].options.method, "POST");
          assert.equal(calls[0].options.headers, undefined);
          assert.ok(calls[0].options.body instanceof FormData);
          const sent = calls[0].options.body.get("file");
          assert.ok(sent instanceof Blob);
          assert.equal(sent.name, "image");
          assert.equal(descriptor.id, "img-1");
          assert.equal(descriptor.href, "/sessions/s%201/images/img-1");
          assert.equal(descriptor.mime_type, "image/png");
          assert.equal(descriptor.source_url, "https://example.com/source");
          assert.equal(descriptor.source_page, undefined);

          reply = async () => ({ ok: false, status: 413, json: async () => ({ detail: { message: "too large" } }) });
          await assert.rejects(() => uploadImage("s-1", blob), /too large/);

          reply = async () => ({ ok: true, status: 201, json: async () => ({ href: "/sessions/x" }) });
          await assert.rejects(() => uploadImage("s-1", blob), /媒体描述/);

          console.log("upload-ok");
        })().catch((error) => { console.error(error); process.exit(1); });
        """
    )
    completed = run_node(harness)
    assert completed.returncode == 0, completed.stderr
    assert "upload-ok" in completed.stdout


def test_submit_lock_and_draft_identity(script: str) -> None:
    send = between(script, SEND_START, SEND_END)
    send_handler = between(script, '$("send").onclick = () => {', "\n};")

    # The submit lock is acquired synchronously, before any await or draft mutation.
    lock = send.index("state.busy = true;")
    assert lock < send.index("await createSession")
    assert lock < send.index("clearSubmittedDraft(")
    assert "} finally {" in send and "state.busy = false;" in send[send.rindex("} finally {"):]

    # The click handler snapshots exactly what was submitted and never clears
    # the visible draft before the lock is held.
    assert "const pending = state.pendingImage;" in send_handler
    assert "if (!prompt && !pending) return;" in send_handler
    assert "const submitted = { rawPrompt, prompt, pending };" in send_handler
    assert '$("prompt").value = "";' not in send_handler
    assert "state.pendingImage = null;" not in send_handler

    # Clearing compares the submitted identity, so later typing or a newly
    # selected image survives an in-flight send.
    clear_source = between(script, "function clearSubmittedDraft(submitted) {", "\n}")
    assert "prompt.value === submitted.rawPrompt" in clear_source
    assert "state.pendingImage === submitted.pending" in clear_source
    assert "clearPendingImage();" in clear_source

    # Text-only payload stays compatible; image-only remains possible.
    assert 'if (action === "run" && attachmentIds.length) requestPayload.attachment_ids = attachmentIds.slice();' in send
    assert 'body.append("file", file' in script
    assert 'apiFetch(`/sessions/${encodeURIComponent(sessionId)}/${action === "resume" ? "resume" : "messages"}`' in script


def test_retry_is_turn_owned(script: str) -> None:
    send = between(script, SEND_START, SEND_END)
    retry_handler = between(script, '$("retry").onclick = () => {', "\n};")

    assert "opts.retryTurn" in send
    assert "turn = opts.retryTurn;" in send
    assert "state.lastTurn = turn;" in send
    assert "uploadImage(sessionId, turn.pending.file)" in send
    assert send.count("uploadImage(") == 2
    assert "state.pendingImage" not in send
    assert "clearPendingImage(" not in send

    assert "state.lastTurn" in retry_handler
    assert "sessionIsLive(turn.sessionId, turn.nav)" in retry_handler
    assert "retryTurn: turn" in retry_handler
    assert "state.pendingImage" not in retry_handler
    assert "uploadImage(" not in retry_handler


def test_navigation_generation_fences_stale_sse(script: str) -> None:
    open_session = between(script, "async function openSession", "async function createSession")
    assert "abortActiveStream();" in open_session
    assert "++state.navSeq" in open_session
    assert "preserveComposer" in open_session

    send = between(script, SEND_START, SEND_END)
    assert "const nav = state.navSeq;" in send
    assert "const live = () => sessionIsLive(sessionId, nav);" in send
    assert send.count("if (!live())") >= 5
    assert "AbortController" in send
    assert "requestOptions.signal = controller.signal;" in send
    assert "if (state.current !== sessionId) {" not in send
    assert "state.current === sessionId" not in send

    callback = send[send.index("await consumeSse(response, (event) => {"):]
    callback = callback[:callback.index("} catch (error) {")]
    assert callback.index("if (!live()) return;") < callback.index('if (event.type === "answer_delta")')
    for branch in ('event.type === "handoff"', 'event.type === "answer"', 'event.type === "interrupt"', 'event.type === "error"'):
        assert branch in callback
    assert "if (!live()) return;\n    if (failed && action === \"run\")" in send
    assert "if (handedToHuman)" in send and "pollHuman();" in send


def test_navigation_gate_and_stale_detail_fence(script: str) -> None:
    open_session = between(script, "async function openSession(sessionId, options) {", "async function createSession")
    assert "const nav = ++state.navSeq;" in open_session
    assert "state.navigation = { nav, sessionId };" in open_session
    assert "setComposerNavigation(true);" in open_session
    assert "const draftAtStart = state.pendingImage;" in open_session

    # The current transcript stays visible during navigation, so send/retry are
    # disabled and the draft is only retired after the details are confirmed current.
    details = open_session.index("await api(`/sessions/")
    commit = open_session.index("state.current = sessionId;")
    assert details < commit
    assert open_session.index("navigationIsCurrent(nav, sessionId)") < commit
    assert open_session.count("navigationIsCurrent(nav, sessionId)") >= 2
    catch_at = open_session.index("} catch (error) {")
    catch_body = open_session[catch_at:]
    assert "navigationIsCurrent(nav, sessionId)" in catch_body
    assert "throw error;" in catch_body
    assert details < open_session.index("clearPendingImage();")
    assert "state.pendingImage === draftAtStart" in open_session
    assert open_session.index("navigationIsCurrent(nav, sessionId)") < open_session.index("clearLog();")
    finally_tail = open_session[open_session.rindex("} finally {"):]
    assert "state.navigation.nav === nav" in finally_tail
    assert "setComposerNavigation(false);" in finally_tail

    create = between(script, "async function createSession(options) {", "function consumeSse")
    assert "const startNav = state.navSeq;" in create
    assert create.count("if (state.navSeq !== startNav) return null;") == 2
    assert create.rindex("if (state.navSeq !== startNav) return null;") < create.index("await openSession(session.session_id")

    send_handler = between(script, '$("send").onclick = () => {', "\n};")
    retry_handler = between(script, '$("retry").onclick = () => {', "\n};")
    assert "navigationPending()" in send_handler
    assert "navigationPending()" in retry_handler
    assert "if (state.busy || navigationPending()) return;" in between(script, SEND_START, SEND_END)
    assert "function navigationPending()" in script
    assert "function setComposerNavigation(active)" in script
    assert "send.disabled = Boolean(active);" in script
    assert "retry.disabled = Boolean(active);" in script


def test_rejected_detail_get_keeps_previous_session_and_draft(script: str) -> None:
    begin = script.index("async function openSession(sessionId, options) {")
    end = script.index("async function createSession", begin)
    open_session = script[begin:end].rstrip()
    harness = textwrap.dedent(
        """
        const assert = require("node:assert/strict");
        const ui = { send: { disabled: false }, retry: { disabled: false, hidden: false } };
        const state = {
          current: "A",
          pendingImage: { file: { name: "a.png" }, url: "blob:a" },
          lastTurn: { id: "turn-a" },
          pending: { thread_id: "ta" },
          handoff: { ticket: { status: "waiting" } },
          humanSeen: new Set(),
          humanCursor: 4,
          navSeq: 0,
          navigation: null,
          sessionRequest: 0,
        };
        let clearCalls = 0;
        function $(id) {
          if (id === "send") return ui.send;
          if (id === "retry") return ui.retry;
          return { classList: { remove() {} }, hidden: false, value: "" };
        }
        function setComposerNavigation(active) {
          ui.send.disabled = Boolean(active);
          ui.retry.disabled = Boolean(active);
        }
        function abortActiveStream() {}
        function navigationIsCurrent(nav, sessionId) {
          return Boolean(
            state.navigation &&
            state.navigation.nav === nav &&
            state.navigation.sessionId === sessionId &&
            state.navSeq === nav
          );
        }
        const api = async () => { throw new Error("GET B failed"); };
        function clearPendingImage() { clearCalls += 1; state.pendingImage = null; }
        function setAttachStatus() {}
        function clearHandoff() {}
        function clearLog() {}
        function addMessage() {}
        function renderSupport() {}
        function renderHandoff() {}
        function pollHuman() {}
        function handoffOpen() { return false; }
        async function loadSessions() {}
        """
    ) + open_session + textwrap.dedent(
        """

        (async () => {
          const draft = state.pendingImage;
          await assert.rejects(() => openSession("B"), /GET B failed/);
          assert.equal(state.current, "A");
          assert.equal(state.pendingImage, draft);
          assert.equal(clearCalls, 0);
          assert.equal(state.navigation, null);
          assert.equal(state.lastTurn, null);
          assert.equal(ui.retry.hidden, true);
          assert.equal(state.pending.thread_id, "ta");
          assert.equal(ui.send.disabled, false);
          assert.equal(ui.retry.disabled, false);
          console.log("rejected-get-ok");
        })().catch((error) => { console.error(error); process.exit(1); });
        """
    )
    completed = run_node(harness)
    assert completed.returncode == 0, completed.stderr
    assert "rejected-get-ok" in completed.stdout


def test_transcript_and_final_sse_answer_carry_media(script: str) -> None:
    assert "attachments: message.attachments" in script
    assert "images: message.images" in script
    assert 'if (role === "user" && media && media.attachments)' in script
    assert "renderAssistantImages(node, media.images)" in script
    assert 'message.role === "human"' in script

    answer_start = script.index('} else if (event.type === "answer") {')
    answer_end = script.index('} else if (event.type === "interrupt") {', answer_start)
    answer_block = script[answer_start:answer_end]
    assert "renderAssistantImages(assistant, event.images || [])" in answer_block


def test_media_fetch_is_auth_aware_and_object_urls_are_revoked(script: str) -> None:
    assert "const response = await apiFetch(path);" in script
    assert "URL.createObjectURL(blob)" in script
    assert "URL.revokeObjectURL(url)" in script
    assert "releaseObjectUrl(pending.url)" in script

    clear_log = between(script, "function clearLog() {", "\n}")
    assert "releaseAllObjectUrls()" in clear_log

    open_session = between(script, "async function openSession", "async function createSession")
    assert "clearPendingImage();" in open_session
    assert "preserveComposer" in open_session

    upload_source = between(script, "async function uploadImage", HELPERS_END)
    assert "Content-Type" not in upload_source
    assert not re.search(r"[?&](?:access_)?token=", script)
    assert "console." not in script


def test_media_cleanup_tracks_descendants_and_spares_pending_preview(script: str) -> None:
    release_source = between(script, "function releaseMedia(root) {", "\n}")
    assert 'querySelectorAll(".msg-media-item")' in release_source
    assert "node.__objectUrls" in release_source

    set_pending = between(script, "function setPendingImage(file) {", "\n}")
    assert "state.pendingImage = { file, url };" in set_pending
    assert "objectUrls.add(url)" not in set_pending

    clear_pending = between(script, "function clearPendingImage() {", "\n}")
    assert "releaseObjectUrl(pending.url)" in clear_pending


def test_composer_is_accessible_and_provenance_links_are_safe(index_text: str, script: str) -> None:
    assert 'id="image-input" type="file"' in index_text
    assert 'accept="image/png,image/jpeg,image/webp"' in index_text
    assert 'aria-label="添加图片"' in index_text
    assert 'aria-label="移除待发送图片"' in index_text
    assert 'alt="待发送图片预览"' in index_text
    assert 'role="status" aria-live="polite"' in index_text
    assert "multiple" not in index_text[index_text.index('id="image-input"'):index_text.index('id="image-input"') + 200]

    assert 'link.target = "_blank"' in script
    assert 'link.rel = "noopener noreferrer"' in script
    assert "safeHttpUrl(descriptor.source_url)" in script
    assert "safeHttpUrl(descriptor.source_page)" in script
