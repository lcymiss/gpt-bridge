"""Windows ChatGPT Desktop adapter: deep links, App URI handler, window detection, and UIA fallback."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from common import get_logger, load_settings, redact_secrets

logger = get_logger("gpt-bridge.desktop")


def get_desktop_status() -> dict[str, Any]:
    """Inspect ChatGPT Desktop installation, running window, and protocol handlers."""
    info: dict[str, Any] = {
        "installed": False,
        "version": "",
        "running": False,
        "main_window_pid": 0,
        "main_window_title": "",
        "app_alias_path": shutil.which("chatgpt-desktop.exe") or "",
        "codex_protocol_registered": False,
    }
    ps = r"""
    $pkg = Get-AppxPackage OpenAI.Codex -ErrorAction SilentlyContinue | Select-Object -First 1
    $procs = Get-Process -Name ChatGPT -ErrorAction SilentlyContinue
    $main = $procs | Where-Object { $_.MainWindowTitle -ne '' } | Select-Object -First 1
    $proto = Test-Path 'HKCU:\Software\Classes\codex'
    [PSCustomObject]@{
        installed = [bool]$pkg
        version = if ($pkg) { [string]$pkg.Version } else { '' }
        install_location = if ($pkg) { [string]$pkg.InstallLocation } else { '' }
        running = [bool]($procs -and $procs.Count -gt 0)
        process_count = if ($procs) { $procs.Count } else { 0 }
        main_window_pid = if ($main) { [int]$main.Id } else { 0 }
        main_window_title = if ($main) { [string]$main.MainWindowTitle } else { '' }
        codex_protocol_registered = [bool]$proto
    } | ConvertTo-Json -Compress
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if res.returncode == 0 and res.stdout.strip():
            parsed = json.loads(res.stdout.strip())
            info.update(parsed)
    except Exception as exc:
        info["error"] = redact_secrets(str(exc))
    return info


def open_codex_thread(thread_id: str | None = None) -> dict[str, Any]:
    """Open a Codex local session inside ChatGPT Desktop via official `codex://` protocol."""
    uri = f"codex://threads/{thread_id}" if thread_id else "codex://threads/new"
    try:
        if hasattr(os, "startfile"):
            os.startfile(uri)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["cmd", "/c", "start", "", uri])
        return {"opened": True, "method": "codex_uri", "target": uri}
    except Exception as exc:
        # Fallback via MSIX execution alias
        alias = shutil.which("chatgpt-desktop.exe")
        if alias:
            subprocess.Popen([alias, "--single-argument", uri])
            return {"opened": True, "method": "app_alias_uri", "target": uri}
        return {"opened": False, "error": redact_secrets(str(exc)), "target": uri}


def open_chat_conversation(
    conversation_url: str,
    *,
    prefer_desktop: bool = True,
    browser_fallback: bool = True,
) -> dict[str, Any]:
    """Open a ChatGPT cloud conversation in ChatGPT Desktop (AppUriHandler) or browser."""
    settings = load_settings()
    alias_name = settings.get("desktop", {}).get("app_alias", "chatgpt-desktop.exe")
    alias = shutil.which(alias_name)

    if prefer_desktop and alias:
        try:
            subprocess.Popen(
                [alias, "--app-uri-handler", "--single-argument", conversation_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {
                "opened": True,
                "method": "desktop_app_uri_handler",
                "target": conversation_url,
                "executable": alias,
            }
        except Exception as exc:
            logger.warning("Desktop AppUriHandler failed (%s); falling back.", exc)

    if browser_fallback:
        try:
            if hasattr(os, "startfile"):
                os.startfile(conversation_url)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["cmd", "/c", "start", "", conversation_url])
            return {"opened": True, "method": "default_browser", "target": conversation_url}
        except Exception as exc:
            return {"opened": False, "error": redact_secrets(str(exc)), "target": conversation_url}

    return {"opened": False, "error": "Neither chatgpt-desktop.exe nor browser opener succeeded.", "target": conversation_url}


def activate_desktop_window() -> dict[str, Any]:
    """Bring the ChatGPT Desktop window to the foreground safely (no screen coordinates)."""
    ps = r"""
    Add-Type @"
    using System;
    using System.Runtime.InteropServices;
    public class Win32Focus {
        [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
        [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
        [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
        [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    }
"@
    $p = Get-Process -Name ChatGPT -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
    if (-not $p) {
        [PSCustomObject]@{ activated = $false; reason = "ChatGPT main window not found" } | ConvertTo-Json -Compress
        exit 0
    }
    [Win32Focus]::ShowWindow($p.MainWindowHandle, 9) | Out-Null
    [Win32Focus]::SetForegroundWindow($p.MainWindowHandle) | Out-Null
    Start-Sleep -Milliseconds 150
    $fg = [Win32Focus]::GetForegroundWindow()
    $fgPid = 0
    [Win32Focus]::GetWindowThreadProcessId($fg, [ref]$fgPid) | Out-Null
    [PSCustomObject]@{
        activated = ($fgPid -eq $p.Id)
        target_pid = $p.Id
        foreground_pid = $fgPid
        title = $p.MainWindowTitle
    } | ConvertTo-Json -Compress
    """
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if res.returncode == 0 and res.stdout.strip():
        return json.loads(res.stdout.strip())
    return {"activated": False, "error": redact_secrets(res.stderr.strip())}


def capture_desktop_window_screenshot(output_path: str) -> dict[str, Any]:
    """Capture only the ChatGPT Desktop window rectangle (for acceptance evidence)."""
    ps = rf"""
    Add-Type -AssemblyName System.Drawing
    Add-Type @"
    using System;
    using System.Runtime.InteropServices;
    public class Win32Rect {{
        [StructLayout(LayoutKind.Sequential)]
        public struct RECT {{ public int Left; public int Top; public int Right; public int Bottom; }}
        [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
        [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
        [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
        [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    }}
"@
    [Win32Rect]::SetProcessDPIAware() | Out-Null
    $p = Get-Process -Name ChatGPT -ErrorAction SilentlyContinue | Where-Object {{ $_.MainWindowHandle -ne 0 }} | Select-Object -First 1
    if (-not $p) {{ throw "ChatGPT window not found" }}
    [Win32Rect]::ShowWindow($p.MainWindowHandle, 9) | Out-Null
    [Win32Rect]::SetForegroundWindow($p.MainWindowHandle) | Out-Null
    Start-Sleep -Milliseconds 600
    $rect = New-Object Win32Rect+RECT
    [Win32Rect]::GetWindowRect($p.MainWindowHandle, [ref]$rect) | Out-Null
    $w = $rect.Right - $rect.Left
    $h = $rect.Bottom - $rect.Top
    if ($w -le 0 -or $h -le 0) {{ throw "Invalid window bounds" }}
    $bmp = New-Object System.Drawing.Bitmap($w, $h)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.CopyFromScreen($rect.Left, $rect.Top, 0, 0, $bmp.Size)
    $out = '{output_path}'
    $dir = Split-Path -Parent $out
    if ($dir -and -not (Test-Path $dir)) {{ New-Item -ItemType Directory -Path $dir -Force | Out-Null }}
    $bmp.Save($out, [System.Drawing.Imaging.ImageFormat]::Png)
    $g.Dispose()
    $bmp.Dispose()
    [PSCustomObject]@{{ captured = $true; path = $out; width = $w; height = $h }} | ConvertTo-Json -Compress
    """
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if res.returncode == 0 and res.stdout.strip():
        return json.loads(res.stdout.strip())
    return {"captured": False, "error": redact_secrets(res.stderr.strip() or res.stdout.strip())}


def send_via_desktop_ui_fallback(
    prompt: str,
    *,
    mode: str = "chat",
    new_chat: bool = True,
) -> dict[str, Any]:
    """
    Controlled Desktop UI fallback with foreground verification and clipboard preservation.
    Note: Because ChatGPT Desktop's Electron window does not expose DOM via UIA by default,
    this fallback is strictly opt-in and verifies window ownership before sending keys.
    """
    mode_shortcut = {"chat": "%1", "work": "%2", "codex": "%3"}.get(mode.lower(), "%1")
    ps = r"""
    param([string]$ModeKey, [int]$NewChat, [string]$PromptB64)
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type @"
    using System;
    using System.Runtime.InteropServices;
    public class Win32Guard {
        [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
        [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
        [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
        [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    }
"@
    $p = Get-Process -Name ChatGPT -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
    if (-not $p) { throw "ChatGPT Desktop window is not running." }

    $text = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($PromptB64))
    $hadClipboardText = [System.Windows.Forms.Clipboard]::ContainsText()
    $oldClipboard = if ($hadClipboardText) { [System.Windows.Forms.Clipboard]::GetText() } else { $null }

    try {
        [Win32Guard]::ShowWindow($p.MainWindowHandle, 9) | Out-Null
        [Win32Guard]::SetForegroundWindow($p.MainWindowHandle) | Out-Null
        Start-Sleep -Milliseconds 300

        $fgPid = 0
        [Win32Guard]::GetWindowThreadProcessId([Win32Guard]::GetForegroundWindow(), [ref]$fgPid) | Out-Null
        if ($fgPid -ne $p.Id) {
            throw "Safety abort: foreground window is not ChatGPT Desktop (fgPid=$fgPid, expected=$($p.Id))."
        }

        [System.Windows.Forms.SendKeys]::SendWait($ModeKey)
        Start-Sleep -Milliseconds 300
        if ($NewChat -eq 1) {
            [System.Windows.Forms.SendKeys]::SendWait("^n")
            Start-Sleep -Milliseconds 400
        }

        [Win32Guard]::GetWindowThreadProcessId([Win32Guard]::GetForegroundWindow(), [ref]$fgPid) | Out-Null
        if ($fgPid -ne $p.Id) {
            throw "Safety abort: focus left ChatGPT Desktop before paste."
        }

        [System.Windows.Forms.Clipboard]::SetText($text)
        Start-Sleep -Milliseconds 100
        [System.Windows.Forms.SendKeys]::SendWait("^v")
        Start-Sleep -Milliseconds 200
        [System.Windows.Forms.SendKeys]::SendWait("{ENTER}")
        [PSCustomObject]@{ sent = $true; mode = $ModeKey; clipboard_restored = $true } | ConvertTo-Json -Compress
    } finally {
        Start-Sleep -Milliseconds 200
        if ($hadClipboardText -and $null -ne $oldClipboard) {
            [System.Windows.Forms.Clipboard]::SetText($oldClipboard)
        }
    }
    """
    import base64

    b64 = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    res = subprocess.run(
        [
            "powershell",
            "-STA",
            "-NoProfile",
            "-Command",
            f"& {{ {ps} }} -ModeKey '{mode_shortcut}' -NewChat {1 if new_chat else 0} -PromptB64 '{b64}'",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    if res.returncode != 0:
        return {"sent": False, "error": redact_secrets(res.stderr.strip() or res.stdout.strip())}
    return json.loads(res.stdout.strip())
