"""ChatGPT Cloud Chat adapter via Chrome DevTools Protocol (CDP) on https://chatgpt.com/."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import requests
import websockets

from common import (
    child_env_with_guard,
    get_logger,
    load_settings,
    resolve_skill_path,
)

logger = get_logger("gpt-bridge.chat")
_NO_PROXY = {"http": None, "https": None}


class NeedsAuthError(RuntimeError):
    """Raised when chatgpt.com requires user login or human verification."""

    def __init__(self, reason: str, url: str = "", cdp_port: int = 9229) -> None:
        self.reason = reason
        self.url = url
        self.cdp_port = cdp_port
        super().__init__(
            f"ChatGPT web session requires user action ({reason}). "
            f"Please complete login/verification in the visible Chrome window opened by gpt-bridge "
            f"(URL: {url or 'https://chatgpt.com/'}), then re-run the command."
        )


@dataclasses.dataclass
class ChatRunResult:
    conversation_id: str
    conversation_url: str
    reply: str
    title: str
    user_bubble_verified: bool
    web_mode: str = "chat"
    screenshot_path: str = ""
    turn_count: int = 0


_COMPOSER_HELPER_JS = r"""
  function findComposer() {
    return (
      document.querySelector('#prompt-textarea') ||
      document.querySelector('div.ProseMirror[contenteditable="true"][role="textbox"]') ||
      document.querySelector('div.ProseMirror[contenteditable="true"]') ||
      document.querySelector('[contenteditable="true"][role="textbox"]:not(.cm-content)') ||
      document.querySelector('textarea[placeholder]')
    );
  }
"""

_STATE_INSPECT_JS = r"""
(() => {
  function findComposer() {
    return (
      document.querySelector('#prompt-textarea') ||
      document.querySelector('div.ProseMirror[contenteditable="true"][role="textbox"]') ||
      document.querySelector('div.ProseMirror[contenteditable="true"]') ||
      document.querySelector('[contenteditable="true"][role="textbox"]:not(.cm-content)') ||
      document.querySelector('textarea[placeholder]')
    );
  }
  const href = window.location.href || '';
  const title = document.title || '';
  const bodyText = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 2000) : '';
  const lowerBody = bodyText.toLowerCase();
  const lowerTitle = title.toLowerCase();

  const isCloudflare = (
    lowerTitle.includes('just a moment') ||
    !!document.querySelector('#challenge-running, .cf-turnstile, iframe[src*="challenges.cloudflare.com"]') ||
    lowerBody.includes('verify you are human') ||
    lowerBody.includes('checking your browser')
  );

  const composer = findComposer();
  const loginBtn = document.querySelector(
    'button[data-testid="login-button"], a[href*="/auth/login"]'
  );
  const profileBtn = document.querySelector(
    '[data-testid="profile-button"], button[aria-label*="Open profile"], button[aria-label*="个人资料"], nav a[href^="/c/"]'
  );
  const isAuthPage = (
    href.includes('auth.openai.com') ||
    href.includes('/auth/login') ||
    (!composer && (!!loginBtn || (lowerBody.includes('log in') && lowerBody.includes('sign up'))))
  );

  const headerLoginBtn = document.querySelector('button[data-testid="login-button"], button[data-testid="signup-button"]');
  const isGuestLoggedOut = !!headerLoginBtn && !profileBtn;

  const isTemporaryChat = (
    href.includes('temporary-chat=true') ||
    !!document.querySelector('[data-testid="temporary-chat-active"]')
  );

  const modeBtn = document.querySelector('button[aria-label*="切换模式"], button[aria-label*="Switch mode"]');
  const currentModeLabel = modeBtn ? (modeBtn.getAttribute('aria-label') || modeBtn.innerText || '') : '';

  const toggleBtns = Array.from(document.querySelectorAll('button[aria-pressed]'));
  const chatToggle = toggleBtns.find(b => /^(聊天|Chat)$/i.test((b.innerText || '').trim()));
  const workToggle = toggleBtns.find(b => /^(工作|Work)$/i.test((b.innerText || '').trim()));
  const composerLabel = composer ? (composer.getAttribute('aria-label') || composer.getAttribute('data-placeholder') || '') : '';
  const activeWebMode = (
    (workToggle && workToggle.getAttribute('aria-pressed') === 'true') || /工作|Work with ChatGPT/i.test(composerLabel)
  ) ? 'work' : 'chat';

  const userEls = (() => {
    const modern = Array.from(document.querySelectorAll('[data-user-message-bubble="true"]'));
    return modern.length ? modern : Array.from(document.querySelectorAll('[data-message-author-role="user"]'));
  })();
  const assistantEls = (() => {
    const workDirect = Array.from(document.querySelectorAll('[data-markdown-text-style="assistant-message"]'));
    if (workDirect.length) return workDirect;
    const workBody = Array.from(document.querySelectorAll('[data-final-response] [data-response-body]'));
    if (workBody.length) return workBody;
    const dilMsg = Array.from(document.querySelectorAll('[data-dil-response][data-dil-message-id]'));
    if (dilMsg.length) return dilMsg;
    const legacy = Array.from(document.querySelectorAll('[data-message-author-role="assistant"]'));
    if (legacy.length) return legacy;
    return Array.from(document.querySelectorAll('[data-dil-response]'));
  })();

  const lastUserText = userEls.length ? (userEls[userEls.length - 1].innerText || '').trim() : '';
  const lastAssistantEl = assistantEls.length ? assistantEls[assistantEls.length - 1] : null;
  const lastAssistantText = lastAssistantEl ? (lastAssistantEl.innerText || '').trim() : '';

  const stopBtn = document.querySelector(
    'button[data-testid="stop-button"], button[aria-label="Stop streaming"], button[aria-label="Stop generating"], button[aria-label*="停止"]'
  );
  const sendBtn = document.querySelector(
    'button[data-testid="send-button"], button[aria-label="Send prompt"], button[aria-label="Send message"], button[aria-label*="发送"]'
  );
  const streamingEl = document.querySelector('.result-streaming');

  const mainEl = document.querySelector('main') || document.body;
  const copyBtnsCount = mainEl ? mainEl.querySelectorAll(
    'button[data-testid="copy-turn-action-button"], button[aria-label="Copy"], button[aria-label="复制"]'
  ).length : 0;
  let hasActionBar = assistantEls.length > 0 && copyBtnsCount >= assistantEls.length;
  if (!hasActionBar && lastAssistantEl) {
    const turnContainer = lastAssistantEl.closest('article') || lastAssistantEl.closest('[data-testid^="conversation-turn"]') || lastAssistantEl.parentElement;
    if (turnContainer) {
      hasActionBar = !!turnContainer.querySelector(
        'button[data-testid="copy-turn-action-button"], button[aria-label="Copy"], button[aria-label="复制"]'
      );
    }
  }

  let conversationId = '';
  const m = href.match(/\/(?:c|w)\/([a-zA-Z0-9-]+)/);
  if (m) conversationId = m[1];

  return {
    href,
    title,
    conversationId,
    currentModeLabel,
    activeWebMode,
    hasChatToggle: !!chatToggle,
    hasWorkToggle: !!workToggle,
    composerLabel,
    isCloudflare,
    isAuthPage,
    isGuestLoggedOut,
    isTemporaryChat,
    hasComposer: !!composer,
    hasStopBtn: !!stopBtn,
    hasSendBtn: !!sendBtn,
    sendBtnDisabled: sendBtn ? !!sendBtn.disabled : true,
    isStreamingClass: !!streamingEl,
    userCount: userEls.length,
    assistantCount: assistantEls.length,
    lastUserText: lastUserText.slice(0, 500),
    lastAssistantLen: lastAssistantText.length,
    hasActionBar
  };
})()
"""

_EXTRACT_LAST_ASSISTANT_MD_JS = r"""
(() => {
  const assistantEls = (() => {
    const workDirect = Array.from(document.querySelectorAll('[data-markdown-text-style="assistant-message"]'));
    if (workDirect.length) return workDirect;
    const workBody = Array.from(document.querySelectorAll('[data-final-response] [data-response-body]'));
    if (workBody.length) return workBody;
    const dilMsg = Array.from(document.querySelectorAll('[data-dil-response][data-dil-message-id]'));
    if (dilMsg.length) return dilMsg;
    const legacy = Array.from(document.querySelectorAll('[data-message-author-role="assistant"]'));
    if (legacy.length) return legacy;
    return Array.from(document.querySelectorAll('[data-dil-response]'));
  })();
  if (!assistantEls.length) return '';
  const root = assistantEls[assistantEls.length - 1];
  const contentRoot = root.querySelector('.markdown') || root;

  function serialize(node) {
    if (!node) return '';
    if (node.nodeType === Node.TEXT_NODE) {
      return node.nodeValue || '';
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return '';

    const el = node;
    const tag = el.tagName.toLowerCase();

    if (el.classList && el.classList.contains('katex-display')) {
      const ann = el.querySelector('annotation[encoding="application/x-tex"]');
      if (ann && ann.textContent) {
        return '\n$$\n' + ann.textContent.trim() + '\n$$\n';
      }
    }
    if (el.classList && el.classList.contains('katex')) {
      const ann = el.querySelector('annotation[encoding="application/x-tex"]');
      if (ann && ann.textContent) {
        return '$' + ann.textContent.trim() + '$';
      }
    }
    if (tag === 'button' || tag === 'svg' || tag === 'style' || tag === 'script') {
      return '';
    }
    if (el.querySelector && el.querySelector('.cm-content') && !el.classList.contains('cm-content') && el.children.length <= 3) {
      const cm = el.querySelector('.cm-content');
      if (cm && (el.getAttribute('data-editor-search-surface') === 'true' || (el.className || '').toString().includes('cm-editor') || (el.className || '').toString().includes('container-type:inline-size'))) {
        const lang = (cm.getAttribute('data-language') || '').trim();
        const lines = Array.from(cm.querySelectorAll('.cm-line')).map(line => (line.textContent || '').replace(/\u200b/g, ''));
        const codeText = lines.length ? lines.join('\n') : (cm.textContent || '');
        return '\n```' + lang + '\n' + codeText.replace(/\n$/, '') + '\n```\n\n';
      }
    }
    if (el.classList && el.classList.contains('cm-content')) {
      const lang = (el.getAttribute('data-language') || '').trim();
      const lines = Array.from(el.querySelectorAll('.cm-line')).map(line => (line.textContent || '').replace(/\u200b/g, ''));
      const codeText = lines.length ? lines.join('\n') : (el.textContent || '');
      return '\n```' + lang + '\n' + codeText.replace(/\n$/, '') + '\n```\n\n';
    }
    if (tag === 'pre') {
      const codeEl = el.querySelector('code');
      let lang = '';
      if (codeEl && codeEl.className) {
        const m = codeEl.className.match(/language-([a-zA-Z0-9_+-]+)/);
        if (m) lang = m[1];
      }
      if (!lang) {
        const header = el.querySelector('div');
        if (header) {
          const t = (header.innerText || '').trim().split(/\s+/)[0] || '';
          if (t && t.length < 24 && !/copy|复制/i.test(t)) lang = t;
        }
      }
      const codeText = codeEl ? codeEl.textContent : el.textContent;
      return '\n```' + lang + '\n' + (codeText || '').replace(/\n$/, '') + '\n```\n';
    }
    if (tag === 'code') {
      return '`' + (el.textContent || '') + '`';
    }
    if (tag === 'br') return '\n';
    if (tag === 'hr') return '\n---\n';

    const children = Array.from(el.childNodes).map(serialize).join('');

    if (/^h[1-6]$/.test(tag)) {
      const level = parseInt(tag[1], 10);
      return '\n' + '#'.repeat(level) + ' ' + children.trim() + '\n\n';
    }
    if (tag === 'p') return children.trim() ? children.trim() + '\n\n' : '';
    if (tag === 'strong' || tag === 'b') return '**' + children + '**';
    if (tag === 'em' || tag === 'i') return '*' + children + '*';
    if (tag === 'a') {
      const href = el.getAttribute('href') || '';
      return href ? '[' + children + '](' + href + ')' : children;
    }
    if (tag === 'blockquote') {
      return '\n' + children.trim().split('\n').map(l => '> ' + l).join('\n') + '\n\n';
    }
    if (tag === 'ul') {
      const items = Array.from(el.children)
        .filter(c => c.tagName && c.tagName.toLowerCase() === 'li')
        .map(li => '- ' + serialize(li).trim().replace(/\n/g, '\n  '));
      return '\n' + items.join('\n') + '\n\n';
    }
    if (tag === 'ol') {
      const start = parseInt(el.getAttribute('start') || '1', 10);
      const items = Array.from(el.children)
        .filter(c => c.tagName && c.tagName.toLowerCase() === 'li')
        .map((li, idx) => (start + idx) + '. ' + serialize(li).trim().replace(/\n/g, '\n   '));
      return '\n' + items.join('\n') + '\n\n';
    }
    if (tag === 'table') {
      const rows = Array.from(el.querySelectorAll('tr')).map(tr =>
        Array.from(tr.children).map(cell => serialize(cell).trim().replace(/\|/g, '\\|').replace(/\n+/g, ' '))
      );
      if (!rows.length) return '';
      const header = '| ' + rows[0].join(' | ') + ' |';
      const sep = '| ' + rows[0].map(() => '---').join(' | ') + ' |';
      const body = rows.slice(1).map(r => '| ' + r.join(' | ') + ' |');
      return '\n' + [header, sep, ...body].join('\n') + '\n\n';
    }
    return children;
  }

  const md = serialize(contentRoot).replace(/\n{3,}/g, '\n\n').trim();
  return md || (contentRoot.innerText || '').trim();
})()
"""


def find_browser_exe(configured_path: str | None = None) -> Path:
    candidates: list[Path] = []
    if configured_path:
        candidates.append(Path(configured_path))
    candidates.extend(
        [
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            Path(os.environ.get("LOCALAPPDATA", "")) / r"Google\Chrome\Application\chrome.exe",
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ]
    )
    for c in candidates:
        if c and c.exists():
            return c
    raise FileNotFoundError("Could not find Chrome or Edge browser executable.")


def get_cdp_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = (settings or load_settings()).get("chat", {})
    host = cfg.get("cdp_host", "127.0.0.1")
    port = int(cfg.get("cdp_port", 9229))
    base = f"http://{host}:{port}"
    status: dict[str, Any] = {
        "cdp_endpoint": base,
        "reachable": False,
        "browser": "",
        "tabs_count": 0,
        "chatgpt_tabs": [],
        "profile_dir": str(resolve_skill_path(cfg.get("profile_dir", "data/chrome-profile"))),
    }
    try:
        r = requests.get(f"{base}/json/version", proxies=_NO_PROXY, timeout=2)
        if r.ok:
            data = r.json()
            status["reachable"] = True
            status["browser"] = data.get("Browser", "")
            status["ws_url"] = data.get("webSocketDebuggerUrl", "")
        tabs = requests.get(f"{base}/json/list", proxies=_NO_PROXY, timeout=2).json()
        page_tabs = [t for t in tabs if t.get("type") == "page"]
        status["tabs_count"] = len(page_tabs)
        status["chatgpt_tabs"] = [
            {"id": t.get("id"), "title": t.get("title"), "url": t.get("url")}
            for t in page_tabs
            if "chatgpt.com" in (t.get("url") or "")
        ]
    except Exception:
        pass
    return status


def ensure_cdp_browser(settings: dict[str, Any] | None = None, initial_url: str = "https://chatgpt.com/") -> dict[str, Any]:
    cfg = (settings or load_settings()).get("chat", {})
    status = get_cdp_status(settings)
    if status["reachable"]:
        return status

    browser_exe = find_browser_exe(cfg.get("chrome_path"))
    profile_dir = resolve_skill_path(cfg.get("profile_dir", "data/chrome-profile"))
    profile_dir.mkdir(parents=True, exist_ok=True)
    port = int(cfg.get("cdp_port", 9229))

    args = [
        str(browser_exe),
        f"--remote-debugging-port={port}",
        f"--remote-debugging-address={cfg.get('cdp_host', '127.0.0.1')}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--new-window",
        initial_url,
    ]
    logger.info("Launching dedicated Chrome CDP instance on port %d (%s)", port, profile_dir)
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

    subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=child_env_with_guard(),
        creationflags=creationflags,
    )

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        status = get_cdp_status(settings)
        if status["reachable"]:
            return status
        time.sleep(0.4)

    raise RuntimeError(
        f"Launched browser ({browser_exe}) but CDP endpoint on port {port} did not respond within 15s."
    )


class _AsyncCDP:
    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self.ws: Any = None
        self._id = 0

    async def connect(self) -> None:
        self.ws = await websockets.connect(
            self.ws_url,
            max_size=32 * 1024 * 1024,
            open_timeout=15,
            close_timeout=5,
            proxy=None,
        )

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

    async def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
        self._id += 1
        req_id = self._id
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        await self.ws.send(json.dumps(payload))
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP call '{method}' timed out after {timeout}s.")
            raw = await asyncio.wait_for(self.ws.recv(), timeout=rem)
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error on '{method}': {msg['error']}")
                return msg.get("result", {})


async def _create_or_open_tab(
    cdp_endpoint: str,
    browser_ws_url: str,
    target_url: str,
    *,
    reuse_existing_blank: bool = True,
) -> tuple[str, str]:
    """Create a fresh tab (or reuse initial chatgpt.com tab) and return (target_id, ws_url)."""
    if reuse_existing_blank:
        tabs = requests.get(f"{cdp_endpoint}/json/list", proxies=_NO_PROXY, timeout=5).json()
        for t in tabs:
            if t.get("type") == "page":
                u = (t.get("url") or "").rstrip("/")
                if target_url.rstrip("/") == "https://chatgpt.com" and u in ("https://chatgpt.com", "about:blank"):
                    return str(t["id"]), str(t["webSocketDebuggerUrl"])

    browser = _AsyncCDP(browser_ws_url)
    await browser.connect()
    try:
        res = await browser.call("Target.createTarget", {"url": target_url})
        target_id = str(res["targetId"])
    finally:
        await browser.close()

    # Wait for target WS URL to appear in /json/list
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        tabs = requests.get(f"{cdp_endpoint}/json/list", proxies=_NO_PROXY, timeout=5).json()
        for t in tabs:
            if str(t.get("id")) == target_id and t.get("webSocketDebuggerUrl"):
                return target_id, str(t["webSocketDebuggerUrl"])
        await asyncio.sleep(0.2)
    raise RuntimeError(f"Created target {target_id} but could not resolve its WebSocket debugger URL.")


async def _eval_js(cdp: _AsyncCDP, expression: str, timeout: float = 20.0) -> Any:
    res = await cdp.call(
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        },
        timeout=timeout,
    )
    if "exceptionDetails" in res:
        raise RuntimeError(f"JS evaluation error: {res['exceptionDetails']}")
    return (res.get("result") or {}).get("value")


async def _attach_files(cdp: _AsyncCDP, attachments: list[str]) -> None:
    if not attachments:
        return
    abs_files = []
    for f in attachments:
        p = Path(f).resolve()
        if not p.exists():
            raise FileNotFoundError(f"Attachment not found: {p}")
        abs_files.append(str(p))

    doc = await cdp.call("DOM.getDocument", {"depth": -1})
    root_id = doc["root"]["nodeId"]
    q = await cdp.call(
        "DOM.querySelector",
        {"nodeId": root_id, "selector": 'input[type="file"]'},
    )
    node_id = q.get("nodeId", 0)
    if not node_id:
        raise RuntimeError("Could not locate file upload input on ChatGPT page.")
    await cdp.call("DOM.setFileInputFiles", {"nodeId": node_id, "files": abs_files})
    await asyncio.sleep(1.5)


async def _inject_prompt_text(cdp: _AsyncCDP, prompt: str) -> None:
    """Focus the ChatGPT composer and insert full UTF-8 multiline text without touching OS clipboard."""
    try:
        await cdp.call("Page.bringToFront")
    except Exception:
        pass
    await asyncio.sleep(0.2)

    focused = await _eval_js(
        cdp,
        r"""
        (() => {
          const el = (
            document.querySelector('#prompt-textarea') ||
            document.querySelector('div.ProseMirror[contenteditable="true"][role="textbox"]') ||
            document.querySelector('div.ProseMirror[contenteditable="true"]') ||
            document.querySelector('[contenteditable="true"][role="textbox"]:not(.cm-content)') ||
            document.querySelector('textarea[placeholder]')
          );
          if (!el) return false;
          el.click();
          el.focus();
          if (el.tagName === 'TEXTAREA') {
            el.value = '';
            el.dispatchEvent(new Event('input', { bubbles: true }));
          } else {
            document.execCommand('selectAll', false, null);
            document.execCommand('delete', false, null);
          }
          return true;
        })()
        """,
    )
    if not focused:
        raise RuntimeError("ChatGPT composer not found or could not be focused.")

    lines = prompt.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for idx, line in enumerate(lines):
        if line:
            await cdp.call("Input.insertText", {"text": line})
        if idx < len(lines) - 1:
            # Shift+Enter inserts a newline inside ChatGPT ProseMirror without submitting
            await cdp.call(
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                    "modifiers": 8,  # Shift
                },
            )
            await cdp.call(
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                    "modifiers": 8,
                },
            )

    async def _composer_len() -> int:
        return int(
            await _eval_js(
                cdp,
                r"""
                (() => {
                  const el = (
                    document.querySelector('#prompt-textarea') ||
                    document.querySelector('div.ProseMirror[contenteditable="true"][role="textbox"]') ||
                    document.querySelector('div.ProseMirror[contenteditable="true"]') ||
                    document.querySelector('[contenteditable="true"][role="textbox"]:not(.cm-content)') ||
                    document.querySelector('textarea[placeholder]')
                  );
                  if (!el) return 0;
                  const t = el.tagName === 'TEXTAREA' ? el.value : (el.innerText || el.textContent || '');
                  return t.trim().length;
                })()
                """,
            )
            or 0
        )

    length = await _composer_len()
    if not length:
        # Fallback: synthetic paste / execCommand insertText inside the page (never touches OS clipboard)
        encoded = json.dumps(prompt.replace("\r\n", "\n"), ensure_ascii=False)
        await _eval_js(
            cdp,
            rf"""
            (() => {{
              const el = (
                document.querySelector('#prompt-textarea') ||
                document.querySelector('div.ProseMirror[contenteditable="true"][role="textbox"]') ||
                document.querySelector('div.ProseMirror[contenteditable="true"]') ||
                document.querySelector('[contenteditable="true"][role="textbox"]:not(.cm-content)') ||
                document.querySelector('textarea[placeholder]')
              );
              if (!el) return false;
              const text = {encoded};
              el.focus();
              if (el.tagName === 'TEXTAREA') {{
                el.value = text;
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                return true;
              }}
              try {{
                const dt = new DataTransfer();
                dt.setData('text/plain', text);
                el.dispatchEvent(new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }}));
              }} catch (e) {{}}
              if (!(el.innerText || '').trim()) {{
                document.execCommand('insertText', false, text);
              }}
              return true;
            }})()
            """,
        )
        await asyncio.sleep(0.2)
        length = await _composer_len()

    if not length:
        raise RuntimeError("Prompt text failed to populate into ChatGPT composer.")


async def _submit_prompt(cdp: _AsyncCDP) -> None:
    """Click send button (waiting up to 5s for it to enable), falling back to Enter."""
    deadline = time.monotonic() + 5.0
    clicked = False
    while time.monotonic() < deadline:
        clicked = bool(
            await _eval_js(
                cdp,
                r"""
                (() => {
                  const btn = document.querySelector(
                    'button[data-testid="send-button"], button[aria-label="Send prompt"], button[aria-label="Send message"], button[aria-label*="发送"]'
                  );
                  if (btn && !btn.disabled) {
                    btn.click();
                    return true;
                  }
                  return false;
                })()
                """,
            )
        )
        if clicked:
            return
        await asyncio.sleep(0.2)

    # Fallback: Enter key on focused composer
    await cdp.call(
        "Input.dispatchKeyEvent",
        {
            "type": "rawKeyDown",
            "key": "Enter",
            "code": "Enter",
            "windowsVirtualKeyCode": 13,
            "nativeVirtualKeyCode": 13,
        },
    )
    await cdp.call(
        "Input.dispatchKeyEvent",
        {
            "type": "keyUp",
            "key": "Enter",
            "code": "Enter",
            "windowsVirtualKeyCode": 13,
            "nativeVirtualKeyCode": 13,
        },
    )


async def _ensure_web_mode(cdp: _AsyncCDP, target_mode: str) -> str:
    """Explicitly switch between standard Chat ('chat') and Work ('work') mode on chatgpt.com."""
    desired = "work" if target_mode.lower() == "work" else "chat"
    try:
        await cdp.call("Page.bringToFront")
    except Exception:
        pass

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        res = await _eval_js(
            cdp,
            rf"""
            (() => {{
              const target = {json.dumps(desired)};
              const btns = Array.from(document.querySelectorAll('button[aria-pressed]'));
              const chatBtn = btns.find(b => /^(聊天|Chat)$/i.test((b.innerText || '').trim()));
              const workBtn = btns.find(b => /^(工作|Work)$/i.test((b.innerText || '').trim()));
              const wanted = target === 'work' ? workBtn : chatBtn;
              if (!wanted) {{
                return {{ found: false, hasChat: !!chatBtn, hasWork: !!workBtn }};
              }}
              if (wanted.getAttribute('aria-pressed') === 'true') {{
                return {{ found: true, active: target, switched: false }};
              }}
              wanted.click();
              return {{ found: true, active: target, switched: true }};
            }})()
            """,
        ) or {}
        if res.get("found"):
            if not res.get("switched"):
                return desired
            await asyncio.sleep(0.5)
            # Confirm aria-pressed flipped to true
            state = await _eval_js(cdp, _STATE_INSPECT_JS) or {}
            if state.get("activeWebMode") == desired:
                return desired
        else:
            if desired == "chat":
                # Accounts without the Chat/Work segmented bar default to standard Chat
                return "chat"
            await asyncio.sleep(0.4)

    if desired == "work":
        raise RuntimeError(
            "Could not find or activate the 'Work / 工作' mode toggle on chatgpt.com. "
            "Verify that your ChatGPT account supports Work mode on the web."
        )
    return "chat"


async def _run_chat_cdp_async(
    prompt: str,
    *,
    web_mode: str = "chat",
    conversation_id: str | None = None,
    conversation_url: str | None = None,
    attachments: list[str] | None = None,
    screenshot_path: str | Path | None = None,
    timeout_seconds: int | None = None,
    close_tab_after: bool = False,
) -> ChatRunResult:
    settings = load_settings()
    cfg = settings.get("chat", {})
    base_url = str(cfg.get("base_url", "https://chatgpt.com/")).rstrip("/")
    max_wait = int(timeout_seconds or cfg.get("max_wait_seconds", 300))
    stable_ms = int(cfg.get("completion_stable_ms", 2500))
    poll_sec = max(0.25, int(cfg.get("poll_interval_ms", 500)) / 1000.0)
    cdp_port = int(cfg.get("cdp_port", 9229))

    if conversation_url:
        target_url = conversation_url
    elif conversation_id:
        target_url = f"{base_url}/c/{conversation_id}"
    else:
        target_url = f"{base_url}/"

    status = ensure_cdp_browser(settings, initial_url=target_url)
    cdp_endpoint = status["cdp_endpoint"]
    browser_ws = status["ws_url"]

    target_id, tab_ws = await _create_or_open_tab(
        cdp_endpoint,
        browser_ws,
        target_url,
        reuse_existing_blank=(conversation_id is None and conversation_url is None),
    )

    cdp = _AsyncCDP(tab_ws)
    await cdp.connect()
    try:
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("DOM.enable")

        # Navigate explicitly if tab isn't already on target URL
        cur_href = str(await _eval_js(cdp, "window.location.href") or "")
        if conversation_id and f"/{conversation_id}" not in cur_href:
            await cdp.call("Page.navigate", {"url": target_url})
        elif not conversation_id and (not cur_href.startswith(base_url) or "/c/" in cur_href or "/w/" in cur_href):
            await cdp.call("Page.navigate", {"url": target_url})

        # Wait for page ready (composer OR auth/cloudflare detection)
        ready_deadline = time.monotonic() + 30.0
        state: dict[str, Any] = {}
        while time.monotonic() < ready_deadline:
            state = await _eval_js(cdp, _STATE_INSPECT_JS) or {}
            if state.get("isCloudflare"):
                raise NeedsAuthError("Cloudflare / human verification detected", state.get("href", ""), cdp_port)
            if state.get("isAuthPage") or state.get("isGuestLoggedOut"):
                raise NeedsAuthError("ChatGPT account login required", state.get("href", ""), cdp_port)
            if state.get("hasComposer"):
                # For continuing an existing conversation, wait until history bubbles hydrate
                if conversation_id and state.get("userCount", 0) == 0:
                    await asyncio.sleep(0.5)
                    continue
                break
            await asyncio.sleep(0.5)

        if not state.get("hasComposer"):
            raise NeedsAuthError(
                "ChatGPT composer did not appear (login or page load issue)",
                state.get("href", target_url),
                cdp_port,
            )

        if state.get("isTemporaryChat"):
            # Navigate to standard non-temporary chat URL
            await cdp.call("Page.navigate", {"url": f"{base_url}/"})
            await asyncio.sleep(2.0)
            state = await _eval_js(cdp, _STATE_INSPECT_JS) or {}
            if state.get("isTemporaryChat"):
                raise RuntimeError(
                    "ChatGPT is currently in Temporary Chat mode. Switch to standard savable Chat mode and retry."
                )

        # For new conversations, explicitly enforce requested Chat vs Work mode
        active_mode = web_mode
        if not conversation_id and not conversation_url:
            active_mode = await _ensure_web_mode(cdp, web_mode)
            state = await _eval_js(cdp, _STATE_INSPECT_JS) or {}

        before_user_count = int(state.get("userCount", 0))
        before_assistant_count = int(state.get("assistantCount", 0))

        # Optional file attachments
        if attachments:
            await _attach_files(cdp, attachments)

        # Inject prompt and submit
        await _inject_prompt_text(cdp, prompt)
        await _submit_prompt(cdp)

        # Step 1: Verify user bubble actually appeared (no fake success!)
        first_nonempty_line = next((l.strip() for l in prompt.splitlines() if l.strip()), "")
        signature = first_nonempty_line[:24]
        user_verified = False
        bubble_deadline = time.monotonic() + 25.0
        while time.monotonic() < bubble_deadline:
            state = await _eval_js(cdp, _STATE_INSPECT_JS) or {}
            if state.get("isCloudflare"):
                raise NeedsAuthError("Cloudflare verification appeared during send", state.get("href", ""), cdp_port)
            if int(state.get("userCount", 0)) > before_user_count:
                last_u = str(state.get("lastUserText", ""))
                if not signature or signature in last_u or len(last_u) > 0:
                    user_verified = True
                    break
            await asyncio.sleep(0.35)

        if not user_verified:
            raise RuntimeError(
                "Submitted message but did not observe a new user message bubble on chatgpt.com. "
                "Inspect the Chrome window before retrying to prevent duplicate sends."
            )

        # Step 2: Wait for generation to finish based on real DOM signals (no fixed sleep)
        wait_deadline = time.monotonic() + max_wait
        saw_activity = False
        last_hash = ""
        stable_since: float | None = None
        captured_conv_id = conversation_id or str(state.get("conversationId") or "")
        captured_url = str(state.get("href") or target_url)
        extracted_md = ""

        while time.monotonic() < wait_deadline:
            state = await _eval_js(cdp, _STATE_INSPECT_JS) or {}
            if state.get("isCloudflare"):
                raise NeedsAuthError("Human verification interrupted generation", state.get("href", ""), cdp_port)

            if state.get("conversationId"):
                captured_conv_id = str(state["conversationId"])
                captured_url = str(state.get("href") or f"{base_url}/c/{captured_conv_id}")

            is_generating = bool(state.get("hasStopBtn") or state.get("isStreamingClass"))
            assistant_count = int(state.get("assistantCount", 0))
            has_new_assistant = assistant_count > before_assistant_count and int(state.get("lastAssistantLen", 0)) > 0

            if is_generating or has_new_assistant:
                saw_activity = True

            if has_new_assistant and not is_generating:
                extracted_md = str(await _eval_js(cdp, _EXTRACT_LAST_ASSISTANT_MD_JS) or "").strip()
                cur_hash = hashlib.sha256(extracted_md.encode("utf-8")).hexdigest()
                if cur_hash != last_hash:
                    last_hash = cur_hash
                    stable_since = time.monotonic()
                elif stable_since is not None:
                    elapsed_ms = (time.monotonic() - stable_since) * 1000.0
                    # Require both stability AND either action bar or observed generation
                    if elapsed_ms >= stable_ms and (state.get("hasActionBar") or saw_activity):
                        # If new chat still hasn't updated URL to /c/<id>, wait briefly up to 5s for URL sync
                        if not captured_conv_id:
                            url_deadline = time.monotonic() + 5.0
                            while time.monotonic() < url_deadline:
                                s2 = await _eval_js(cdp, _STATE_INSPECT_JS) or {}
                                if s2.get("conversationId"):
                                    captured_conv_id = str(s2["conversationId"])
                                    captured_url = str(s2.get("href") or f"{base_url}/c/{captured_conv_id}")
                                    break
                                await asyncio.sleep(0.3)
                        break
            else:
                stable_since = None

            await asyncio.sleep(poll_sec)
        else:
            raise TimeoutError(
                f"Timed out after {max_wait}s waiting for ChatGPT reply (conversation_id={captured_conv_id or 'pending'})."
            )

        page_title = str(state.get("title") or "").replace(" - ChatGPT", "").strip()
        if page_title.lower() == "chatgpt":
            page_title = ""

        saved_shot = ""
        if screenshot_path:
            shot_p = Path(screenshot_path)
            shot_p.parent.mkdir(parents=True, exist_ok=True)
            shot_res = await cdp.call("Page.captureScreenshot", {"format": "png"})
            if shot_res.get("data"):
                shot_p.write_bytes(base64.b64decode(shot_res["data"]))
                saved_shot = str(shot_p)

        return ChatRunResult(
            conversation_id=captured_conv_id,
            conversation_url=captured_url,
            reply=extracted_md,
            title=page_title,
            user_bubble_verified=user_verified,
            web_mode=active_mode,
            screenshot_path=saved_shot,
            turn_count=int(state.get("userCount", before_user_count + 1)),
        )
    finally:
        await cdp.close()
        if close_tab_after:
            try:
                browser = _AsyncCDP(browser_ws)
                await browser.connect()
                await browser.call("Target.closeTarget", {"targetId": target_id})
                await browser.close()
            except Exception:
                pass


def run_chat_cdp(
    prompt: str,
    *,
    web_mode: str = "chat",
    conversation_id: str | None = None,
    conversation_url: str | None = None,
    attachments: list[str] | None = None,
    screenshot_path: str | Path | None = None,
    timeout_seconds: int | None = None,
    close_tab_after: bool = False,
) -> ChatRunResult:
    """Synchronous entry point for ChatGPT Web CDP automation (supports 'chat' and 'work')."""
    return asyncio.run(
        _run_chat_cdp_async(
            prompt,
            web_mode=web_mode,
            conversation_id=conversation_id,
            conversation_url=conversation_url,
            attachments=attachments,
            screenshot_path=screenshot_path,
            timeout_seconds=timeout_seconds,
            close_tab_after=close_tab_after,
        )
    )


def check_chat_login_ready() -> dict[str, Any]:
    """Open or inspect chatgpt.com via CDP to verify login status without sending anything."""
    async def _probe() -> dict[str, Any]:
        settings = load_settings()
        status = ensure_cdp_browser(settings, initial_url="https://chatgpt.com/")
        target_id, tab_ws = await _create_or_open_tab(
            status["cdp_endpoint"],
            status["ws_url"],
            "https://chatgpt.com/",
            reuse_existing_blank=True,
        )
        cdp = _AsyncCDP(tab_ws)
        await cdp.connect()
        try:
            await cdp.call("Runtime.enable")
            await asyncio.sleep(1.5)
            state = await _eval_js(cdp, _STATE_INSPECT_JS) or {}
            return {
                "cdp_reachable": True,
                "target_id": target_id,
                "href": state.get("href", ""),
                "has_composer": bool(state.get("hasComposer")),
                "needs_auth": bool(
                    state.get("isCloudflare")
                    or state.get("isAuthPage")
                    or state.get("isGuestLoggedOut")
                    or not state.get("hasComposer")
                ),
                "is_cloudflare": bool(state.get("isCloudflare")),
                "is_temporary_chat": bool(state.get("isTemporaryChat")),
            }
        finally:
            await cdp.close()

    return asyncio.run(_probe())
