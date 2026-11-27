---
name: obscura
description: Lightweight Rust-based headless browser engine for automated web extraction, CDP server emulation, and stealth scraping.
---

# Obscura Headless Browser Skill

`tools/obscura/obscura.exe` is a high-performance headless browser engine built in Rust with embedded V8. It serves as a lightweight alternative to Chrome (~30 MB RAM vs 300+ MB) with built-in stealth anti-detection and full Chrome DevTools Protocol (CDP) compatibility.

## Core Capabilities and Modes

### 1. Direct Page Fetch & Dump
Fetch a URL and dump structured content without launching a visible browser:
```powershell
# Extract clean Markdown text
.\tools\obscura\obscura.exe fetch "https://example.com" --stealth --dump markdown

# Extract raw rendered HTML
.\tools\obscura\obscura.exe fetch "https://example.com" --stealth --dump html

# Evaluate custom JavaScript against rendered DOM
.\tools\obscura\obscura.exe fetch "https://example.com" --stealth -e "document.title"
```

### 2. Standalone CDP Server (For Playwright / Puppeteer Agents)
Start a local Chrome DevTools Protocol server that Playwright or agent scripts can attach to:
```powershell
.\tools\obscura\obscura.exe serve --stealth --port 9222 --storage-dir data/browser_session
```
Clients connect over WebSocket to `http://127.0.0.1:9222` to navigate, click, fill forms, and paginate dynamically.

### 3. Model Context Protocol (MCP) Mode
Run Obscura natively as an MCP server:
```powershell
.\tools\obscura\obscura.exe mcp --stealth --port 3000
```
