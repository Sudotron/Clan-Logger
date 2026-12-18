# Clan Logger

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white) ![Telegram](https://img.shields.io/badge/Telegram-Interface-26A5E4?logo=telegram&logoColor=white) ![SQLite](https://img.shields.io/badge/SQLite-Persistent_Storage-003B57?logo=sqlite&logoColor=white) ![Release](https://img.shields.io/badge/Release-v2.0.1-15803d)

A lightweight asynchronous Python project with a Telegram-based interface and persistent state.

## Technical highlights

- Asynchronous processing and non-blocking network I/O
- Persistent, deduplicated SQLite records
- Automated background scheduling
- Incremental record classification and state migration
- Structured status summaries and progress indicators
- Pagination and stored result navigation
- Retry and backoff handling for transient errors
- Background log delivery with restricted controls
- Configurable filtering and authenticated access

## Architecture

```mermaid
flowchart TD
    A[Telegram UI] --> B[Async Application]
    B --> C[Scheduler]
    B --> D[State and Filters]
    C --> E[API Worker]
    E --> F[Validation and Classification]
    F --> G[(SQLite)]
    D --> G
    C --> H[Log Dispatcher]
```

## Technology

`Python` · `asyncio` · `coc.py` · `aiohttp` · `python-dotenv` · `SQLite` · `Telegram Bot API`

---

**Version:** 2.0.1
