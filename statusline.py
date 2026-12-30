import sys
import json
import os
import time
import subprocess
from datetime import datetime, timedelta

HOME_DIR = os.path.expanduser("~")
BASE_DIR = os.path.join(HOME_DIR, ".gemini", "antigravity-cli")
CACHE_FILE = os.path.join(BASE_DIR, "scratch", "statusline_cache.json")
LAST_STDIN = os.path.join(BASE_DIR, "scratch", "last_stdin.json")
LOCK_FILE = os.path.join(BASE_DIR, "scratch", "statusline.lock")
GIT_CACHE_FILE = os.path.join(BASE_DIR, "scratch", "git_status_cache.json")
GIT_CACHE_TTL = 5  # seconds
GIT_CACHE_MAX_ENTRIES = 20
GIT_STATUS_TIMEOUT = 1.0  # seconds
GIT_FALLBACK_TIMEOUT = 0.5  # seconds
CCUSAGE_RETRY_COOLDOWN = 600  # seconds when ccusage is unavailable
VERSION = "1.0.5"
CACHE_TTL = 30  # 30 seconds
EXTRA_LIMIT = 20.00  # 預設額外限額為 $20.00 美元

def _atomic_write_json(path, data, indent=None, ensure_ascii=True):
    """以暫存檔 + os.replace 原子寫入 JSON，避免併發讀寫造成快取損毀。"""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=ensure_ascii)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

def setup_io():
    """Windows 終端啟用 ANSI 跳脫序列（不呼叫 cmd.exe），並確保 stdin/stdout/stderr 皆以 UTF-8 處理。"""
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            for handle_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
                h = kernel32.GetStdHandle(handle_id)
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        except Exception:
            pass
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

def _subproc_kwargs(shell=False):
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": shell,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs

def get_ccusage_usage(kind, period):
    """回傳 {"in": 輸入 token, "out": 輸出 token}；ccusage 失敗時回傳 None。

    輸入 = inputTokens + cacheCreationTokens + cacheReadTokens，輸出 = outputTokens。
    """
    import shutil
    ccusage_bin = shutil.which("ccusage.cmd" if os.name == "nt" else "ccusage")
    if ccusage_bin:
        cmd = [ccusage_bin, kind, "--json"]
    else:
        npx_bin = shutil.which("npx.cmd" if os.name == "nt" else "npx")
        if not npx_bin:
            return None
        cmd = [npx_bin, "--no-install", "ccusage", kind, "--json"]
    try:
        res = subprocess.run(cmd, timeout=10, **_subproc_kwargs(shell=False))
        if res.returncode != 0:
            return None
        payload = json.loads(res.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    rows = payload.get(kind, []) if isinstance(payload, dict) else []
    tin = tout = 0
    for item in rows:
        if isinstance(item, dict) and item.get("period") == period and item.get("agent") == "all":
            tin += int(item.get("inputTokens", 0) or 0) + int(item.get("cacheCreationTokens", 0) or 0) + int(item.get("cacheReadTokens", 0) or 0)
            tout += int(item.get("outputTokens", 0) or 0)
    return {"in": tin, "out": tout}

def update_cache():
    # 檢查並建立 Lock 檔，防止併發執行
    if os.path.exists(LOCK_FILE):
        try:
            mtime = os.path.getmtime(LOCK_FILE)
            if time.time() - mtime < 60:  # 60 秒內有鎖直接退出
                return
        except:
            pass

    try:
        os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except:
        pass

    try:
        # 讀取現有快取以保留 session_start_time、版本檢查與 ccusage 冷卻狀態
        existing_cache = {}
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f:
                    existing_cache = json.load(f)
            except:
                pass

        now = time.time()
        # 1. 取得今日 / 本月 token 用量 (ccusage)；若先前偵測未安裝則在冷卻期內略過，避免每 30 秒空轉啟動 npx
        ccusage_retry_after = float(existing_cache.get("ccusage_retry_after") or 0)
        if now >= ccusage_retry_after:
            now_dt = datetime.now()
            today_usage = get_ccusage_usage("daily", now_dt.strftime("%Y-%m-%d"))
            month_usage = get_ccusage_usage("monthly", now_dt.strftime("%Y-%m"))
            if today_usage is None and month_usage is None:
                ccusage_retry_after = now + CCUSAGE_RETRY_COOLDOWN
            else:
                ccusage_retry_after = 0
        else:
            today_usage = existing_cache.get("today_usage")
            month_usage = existing_cache.get("month_usage")
        # 檢查更新 (每 6 小時一次，以 ETag + SHA-256 比對遠端內容)
        last_check = existing_cache.get("last_version_check", 0)
        update_available = existing_cache.get("update_available", False)
        remote_etag = existing_cache.get("remote_etag")
        
        if now - last_check > 21600:
            try:
                import hashlib
                import urllib.error
                import urllib.request
                headers = {'User-Agent': 'Mozilla/5.0'}
                if remote_etag:
                    headers['If-None-Match'] = remote_etag
                req = urllib.request.Request(
                    "https://raw.githubusercontent.com/yaochangyu/antigravity-statusline/main/statusline.py",
                    headers=headers
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as response:
                        remote_bytes = response.read()
                        new_etag = response.headers.get("ETag")
                        if new_etag:
                            remote_etag = new_etag
                    remote_code = remote_bytes.decode('utf-8')
                    # 確認抓回的是有效 Python 腳本，避免錯誤頁覆蓋本地檔案
                    if "def main():" in remote_code:
                        script_path = os.path.abspath(__file__)
                        with open(script_path, "rb") as f_local:
                            local_sha = hashlib.sha256(f_local.read()).hexdigest()
                        remote_sha = hashlib.sha256(remote_bytes).hexdigest()
                        if remote_sha != local_sha:
                            if not os.path.islink(script_path):
                                tmp_path = f"{script_path}.tmp"
                                with open(tmp_path, "wb") as f_tmp:
                                    f_tmp.write(remote_bytes)
                                os.replace(tmp_path, script_path)
                                update_available = False
                            else:
                                update_available = True
                        else:
                            update_available = False
                    last_check = now
                except urllib.error.HTTPError as e:
                    if e.code == 304:
                        update_available = False
                        last_check = now
            except Exception:
                pass

        cache_data = {
            "today_usage": today_usage,
            "month_usage": month_usage,
            "ccusage_retry_after": ccusage_retry_after,
            "session_id": existing_cache.get("session_id"),
            "session_start_time": existing_cache.get("session_start_time"),
            "last_version_check": last_check,
            "update_available": update_available,
            "remote_etag": remote_etag,
            "updated_at": now
        }
        
        _atomic_write_json(CACHE_FILE, cache_data)
            
    except Exception as e:
        error_log = os.path.join(BASE_DIR, "scratch", "statusline_update_error.txt")
        with open(error_log, "w", encoding="utf-8") as f:
            f.write(str(e))
    finally:
        # 清除 Lock 檔
        try:
            if os.path.exists(LOCK_FILE):
                os.remove(LOCK_FILE)
        except:
            pass

def read_cache():
    if not os.path.exists(CACHE_FILE):
        return {}
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return {}

def _get_git_branch_fallback(cwd):
    """git status 超時時，改用 rev-parse 快速取回分支名稱（不含 dirty / ahead / behind）。"""
    try:
        res = subprocess.run(
            ["git", "--no-optional-locks", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            timeout=GIT_FALLBACK_TIMEOUT, **_subproc_kwargs(shell=False)
        )
        if res.returncode == 0:
            branch = res.stdout.strip()
            if branch:
                return f"\033[2mbranch:\033[0m\033[36m{branch}\033[0m"
    except Exception:
        pass
    return ""

def _read_git_cache_entries():
    try:
        if os.path.exists(GIT_CACHE_FILE):
            with open(GIT_CACHE_FILE, "r", encoding="utf-8") as f:
                gc = json.load(f)
            if isinstance(gc, dict) and isinstance(gc.get("entries"), dict):
                return gc["entries"]
    except Exception:
        pass
    return {}

def _write_git_cache(norm_cwd, value):
    try:
        entries = _read_git_cache_entries()
        entries[norm_cwd] = {"ts": time.time(), "value": value}
        if len(entries) > GIT_CACHE_MAX_ENTRIES:
            oldest = sorted(entries.items(), key=lambda kv: float(kv[1].get("ts", 0)))
            for k, _ in oldest[:-GIT_CACHE_MAX_ENTRIES]:
                entries.pop(k, None)
        _atomic_write_json(GIT_CACHE_FILE, {"entries": entries})
    except Exception:
        pass

def get_git_status_str(cwd):
    if not cwd or not os.path.exists(cwd):
        return ""
    norm_cwd = os.path.normpath(cwd)
    entries = _read_git_cache_entries()
    cached_entry = entries.get(norm_cwd)
    stale_value = ""
    if isinstance(cached_entry, dict):
        stale_value = cached_entry.get("value", "")
        if (time.time() - float(cached_entry.get("ts", 0))) < GIT_CACHE_TTL:
            return stale_value

    result = ""
    try:
        # Optimized: run a single git status command to get branch, ahead/behind and dirty status in one process spawn
        try:
            status_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", cwd, "status", "-b", "--porcelain"],
                timeout=GIT_STATUS_TIMEOUT, **_subproc_kwargs(shell=False)
            )
        except subprocess.TimeoutExpired:
            result = _get_git_branch_fallback(cwd) or stale_value
            _write_git_cache(norm_cwd, result)
            return result
        if status_res.returncode != 0:
            _write_git_cache(norm_cwd, "")
            return ""
            
        lines = status_res.stdout.strip().splitlines()
        if not lines:
            _write_git_cache(norm_cwd, "")
            return ""
            
        first_line = lines[0]
        if not first_line.startswith("##"):
            _write_git_cache(norm_cwd, "")
            return ""
            
        status_part = first_line[2:].strip()
        
        ahead = 0
        behind = 0
        
        import re
        bracket_match = re.search(r'\[([^\]]+)\]', status_part)
        if bracket_match:
            bracket_content = bracket_match.group(1)
            ahead_match = re.search(r'ahead (\d+)', bracket_content)
            if ahead_match:
                ahead = int(ahead_match.group(1))
            behind_match = re.search(r'behind (\d+)', bracket_content)
            if behind_match:
                behind = int(behind_match.group(1))
            status_part = status_part[:bracket_match.start()].strip()
            
        if "..." in status_part:
            branch = status_part.split("...")[0].strip()
        else:
            branch = status_part
            
        dirty = "*" if len(lines) > 1 else ""
        dirty_str = f"\033[31m*\033[0m" if dirty else ""
        
        ahead_behind = ""
        ab_parts = []
        if ahead > 0:
            ab_parts.append(f"\033[36m⇡{ahead}\033[0m")
        if behind > 0:
            ab_parts.append(f"\033[31m⇣{behind}\033[0m")
        if ab_parts:
            ahead_behind = " \033[2m|\033[0m " + " ".join(ab_parts)
            
        result = f"\033[2mbranch:\033[0m\033[36m{branch}\033[0m{dirty_str}{ahead_behind}"
        _write_git_cache(norm_cwd, result)
        return result
    except Exception:
        pass
    return ""

def format_time(sec):
    if sec <= 0:
        return "0m"
    days = sec // 86400
    hours = (sec % 86400) // 3600
    mins = (sec % 3600) // 60
    
    if days > 0:
        return f"~{days}d{hours}h"
    elif hours > 0:
        return f"~{hours}h{mins}m"
    else:
        return f"~{mins}m"

def make_colored_bar(fraction, width=8):
    filled = int(round(fraction * width))
    filled = max(0, min(width, filled))
    empty = width - filled
    
    if fraction >= 1.0:
        # 紅色 (RED)
        bar = f"\033[31m" + "#" * filled + f"\033[0m"
    else:
        # 綠色 (GREEN)，未滿為灰色 (DIM)
        bar = f"\033[32m" + "#" * filled + f"\033[0m\033[2m" + "-" * empty + f"\033[0m"
        
    return f"\033[2m[\033[0m{bar}\033[2m]\033[0m"

def make_percentage_str(fraction):
    pct = int(round(fraction * 100))
    if fraction >= 1.0:
        return f"\033[31m{pct}%\033[0m"
    else:
        return f"\033[32m{pct}%\033[0m"

def format_tokens(n):
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        n = 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)

def truncate_ansi_line(line, max_width):
    """依終端顯示寬度安全截斷含 ANSI 色碼的字串，避免折行跑版。"""
    if not max_width or max_width < 20:
        return line
    import unicodedata
    out = []
    width = 0
    i = 0
    n = len(line)
    # 先快速檢查純文字上限是否可能超過，但因含 ANSI 碼，直接單趟掃描
    limit = max_width - 3
    truncated = False
    saved_prefix = []
    saved_width = 0
    while i < n:
        if line[i] == "\033" and i + 1 < n and line[i + 1] == "[":
            end = line.find("m", i + 2)
            if end != -1:
                seq = line[i : end + 1]
                out.append(seq)
                i = end + 1
                continue
        ch = line[i]
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if width + cw > limit and not saved_prefix:
            saved_prefix = list(out)
            saved_width = width
        if width + cw > max_width:
            truncated = True
            break
        out.append(ch)
        width += cw
        i += 1
    if not truncated:
        return line
    prefix = "".join(saved_prefix) if saved_prefix else "".join(out)
    return f"{prefix}\033[0m..."

def f_usage(label, usage):
    """today / month 的 token 用量；查不到資料時回傳空字串（隱藏）。"""
    if not isinstance(usage, dict):
        return ""
    return f"\033[2m{label}:\033[0m\033[33m↑{format_tokens(usage.get('in'))} ↓{format_tokens(usage.get('out'))}\033[0m"

def parse_transcript_and_usage(transcript_path):
    """單趟掃描 transcript.jsonl，同時回傳 (tool_calls, steps, last_prompt, active_skill, usage)。"""
    tool_calls = 0
    steps = 0
    last_prompt = "none"
    active_skill = None
    usage = {"in_tok": 0, "out_tok": 0, "cache_read": 0, "compactions": 0, "errors": 0}

    resolved = resolve_transcript(transcript_path)
    if not resolved:
        return tool_calls, steps, last_prompt, active_skill, usage

    try:
        import re
        skill_re = re.compile(r"<SKILL>The user has explicitly invoked the \(([^)]+)\) skill")
        html_re = re.compile(r'<[^>]+>')

        with open(resolved, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if not line.startswith('{'):
                    continue
                steps += 1

                has_tool_calls = "tool_calls" in line
                has_user_input = "USER_INPUT" in line
                has_tokens = '"input_tokens"' in line
                has_checkpoint = "CHECKPOINT" in line
                has_error = "ERROR_MESSAGE" in line
                if not (has_tool_calls or has_user_input or has_tokens or has_checkpoint or has_error):
                    continue

                try:
                    data = json.loads(line)
                except Exception:
                    continue

                if has_tool_calls:
                    t_calls = data.get("tool_calls", [])
                    if isinstance(t_calls, list):
                        tool_calls += len(t_calls)
                        for tc in t_calls:
                            if tc.get("name") == "view_file":
                                args = tc.get("args", {})
                                if args.get("IsSkillFile") is True or str(args.get("IsSkillFile")).lower() == "true":
                                    path = args.get("AbsolutePath", "")
                                    if path:
                                        parts = path.replace("\\", "/").split("/")
                                        if len(parts) >= 2:
                                            active_skill = parts[-2]

                t = data.get("type")
                if has_user_input and t == "USER_INPUT":
                    content = data.get("content", "")
                    if content:
                        last_prompt = content.strip().replace("\n", " ")
                        m = skill_re.search(content)
                        if m:
                            active_skill = m.group(1)

                if has_tokens and "input_tokens" in data:
                    usage["in_tok"] += int(data.get("input_tokens") or 0)
                    usage["out_tok"] += int(data.get("output_tokens") or 0)
                    usage["cache_read"] += int(data.get("cache_read_tokens") or 0)
                if t == "CHECKPOINT":
                    usage["compactions"] += 1
                elif t == "ERROR_MESSAGE":
                    usage["errors"] += 1
    except Exception:
        pass

    if last_prompt != "none":
        last_prompt = html_re.sub('', last_prompt).strip()

    if len(last_prompt) > 15:
        last_prompt = last_prompt[:15] + "..."
    return tool_calls, steps, last_prompt, active_skill, usage

def parse_transcript(transcript_path):
    tool_calls, steps, last_prompt, active_skill, _ = parse_transcript_and_usage(transcript_path)
    return tool_calls, steps, last_prompt, active_skill

DONE_SUB_STATUSES = ("completed", "done", "failed", "error", "killed")

def resolve_transcript(transcript_path):
    """回傳可讀的 transcript 路徑；找不到時回傳 None（沿用 parse_transcript 的 antigravity → antigravity-cli 改寫）。"""
    if not transcript_path:
        return None
    if os.path.exists(transcript_path):
        return transcript_path
    norm_path = transcript_path.replace("\\", "/")
    if "antigravity" in norm_path and "antigravity-cli" not in norm_path:
        alt_path = os.path.normpath(norm_path.replace("/antigravity/", "/antigravity-cli/"))
        if os.path.exists(alt_path):
            return alt_path
    return None

def parse_usage(transcript_path):
    """離線統計本對話 transcript.jsonl 的 token、快取命中、壓縮與錯誤次數（不需 agy 執行中）。"""
    _, _, _, _, usage = parse_transcript_and_usage(transcript_path)
    return usage

def main():
    setup_io()
    if len(sys.argv) > 1 and sys.argv[1] == "--update-cache":
        update_cache()
        return

    # 1. 讀取 stdin (Optimized: non-blocking select on TTY)
    stdin_data = {}
    try:
        if not sys.stdin.isatty():
            raw_stdin = sys.stdin.buffer.read().decode("utf-8", errors="replace")
            if raw_stdin.strip():
                stdin_data = json.loads(raw_stdin)
                _atomic_write_json(LAST_STDIN, stdin_data, indent=2, ensure_ascii=False)
        else:
            if os.name != 'nt':
                import select
                # Use 0.0 timeout instead of 0.1 to avoid blocking when run interactively
                if select.select([sys.stdin], [], [], 0.0)[0]:
                    raw_stdin = sys.stdin.buffer.read().decode("utf-8", errors="replace")
                    if raw_stdin.strip():
                        stdin_data = json.loads(raw_stdin)
                        _atomic_write_json(LAST_STDIN, stdin_data, indent=2, ensure_ascii=False)
    except Exception:
        pass

    # 2. 檢查與讀取快取
    cache = read_cache()
    need_update = False
    
    if not cache:
        need_update = True
        cache = {
            "today_cost": 0.0,
            "month_cost": 0.0,
            "session_id": None,
            "session_start_time": None
        }
    elif time.time() - cache.get("updated_at", 0) > CACHE_TTL:
        need_update = True

    # 處理 session 啟動時間
    session_id = stdin_data.get("session_id", "default")
    session_start_time = cache.get("session_start_time")
    cached_session_id = cache.get("session_id")
    
    if not cached_session_id or cached_session_id != session_id or not session_start_time:
        session_start_time = time.time()
        cache["session_id"] = session_id
        cache["session_start_time"] = session_start_time
        _atomic_write_json(CACHE_FILE, cache)

    if need_update:
        # 搶先更新快取中的 updated_at，防止 30 秒內其他調用重複觸發 update
        cache["updated_at"] = time.time()
        _atomic_write_json(CACHE_FILE, cache)
        script_path = os.path.abspath(__file__)
        popen_kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, script_path, "--update-cache"], **popen_kwargs)

    # 3. 取得各行內容
    cwd = stdin_data.get("cwd") or os.getcwd()
    
    # --- 第一行 ---
    line1 = get_git_status_str(cwd)
    
    # --- 第二行 ---
    version = stdin_data.get("version") or "4.15.2"
    model_data = stdin_data.get("model")
    if not isinstance(model_data, dict):
        model_data = {}
    model_name = model_data.get("display_name") or "Unknown"
    
    # 決定使用哪組額度
    model_id_lower = f"{model_data.get('id') or ''} {model_name}".lower()
    is_3p = any(k in model_id_lower for k in ("claude", "gpt", "openai", "anthropic"))
    is_argon = (not is_3p) and ("argon" in model_id_lower)
    is_gemini = (not is_3p) and (
        is_argon or any(k in model_id_lower for k in ("gemini", "neon", "hydrogen", "carbon", "orchestrator"))
    )
    
    quota = stdin_data.get("quota")
    if not isinstance(quota, dict):
        quota = {}
    
    # 5h 額度
    q_5h_key = "gemini-5h" if is_gemini else "3p-5h"
    q_5h = quota.get(q_5h_key)
    if not isinstance(q_5h, dict):
        q_5h = {}
    rem_5h = q_5h.get("remaining_fraction")
    if rem_5h is None:
        rem_5h = 1.0
    reset_5h = q_5h.get("reset_in_seconds") or 0
    used_5h = 1.0 - rem_5h
    bar_5h = make_colored_bar(used_5h, 8)
    pct_5h_str = make_percentage_str(used_5h)
    time_5h = format_time(reset_5h)
    
    # Weekly 額度 (Argon 優先使用 gemini-argon-wtu-weekly)
    if is_argon:
        q_wk_key = "gemini-argon-wtu-weekly" if "gemini-argon-wtu-weekly" in quota else "gemini-weekly"
    elif is_gemini:
        q_wk_key = "gemini-weekly"
    else:
        q_wk_key = "3p-weekly"
    q_wk = quota.get(q_wk_key)
    if not isinstance(q_wk, dict):
        q_wk = {}
    rem_wk = q_wk.get("remaining_fraction")
    if rem_wk is None:
        rem_wk = 1.0
    reset_wk = q_wk.get("reset_in_seconds") or 0
    used_wk = 1.0 - rem_wk
    bar_wk = make_colored_bar(used_wk, 8)
    pct_wk_str = make_percentage_str(used_wk)
    time_wk = format_time(reset_wk)
    
    # 費用額度 (對應今日與本月累計花費)
    today_usage = cache.get("today_usage")
    month_usage = cache.get("month_usage")
    
    agent_state = stdin_data.get("agent_state", "idle")
    session_mins = int((time.time() - session_start_time) // 60)
    
    # --- 第三行 ---
    transcript_path = stdin_data.get("transcript_path", "")
    tool_calls, steps, last_prompt, active_skill, usage = parse_transcript_and_usage(transcript_path)

    # Context 百分比
    ctx_win = stdin_data.get("context_window", {})
    ctx_pct_val = ctx_win.get("used_percentage", 0.0) / 100.0 if isinstance(ctx_win, dict) else 0.0
    bar_ctx = make_colored_bar(ctx_pct_val, 10)
    pct_ctx_str = make_percentage_str(ctx_pct_val)

    # 當前 session 的 token 使用量 (輸入 ↑ / 輸出 ↓)
    tok_in = format_tokens(ctx_win.get("total_input_tokens")) if isinstance(ctx_win, dict) else "0"
    tok_out = format_tokens(ctx_win.get("total_output_tokens")) if isinstance(ctx_win, dict) else "0"
    f_tokens = f"\033[2mtokens:\033[0m\033[33m↑{tok_in} ↓{tok_out}\033[0m"
    # 快取命中率 = 快取讀取 / (快取讀取 + 新輸入)，與 usage-monitor 截圖的算法一致
    cache_total = usage["in_tok"] + usage["cache_read"]
    if cache_total:
        f_tokens += f" \033[2mcache:\033[0m\033[32m{usage['cache_read'] * 100 // cache_total}%\033[0m"
    
    artifact_count = stdin_data.get("artifact_count", 0)
    
    # 格式化輸出，加上漂亮的 ANSI 顏色
    dir_name = os.path.normpath(cwd)  # 完整路徑
    title = str(stdin_data.get("conversation_title") or "")[:40]
    f_title = f" \033[2m|\033[0m \033[35m{title}\033[0m" if title else ""
    f_line1 = f"\033[2mdir:\033[0m\033[36m{dir_name}\033[0m" + (f"  {line1}" if line1 else "") + f_title
    
    star_5h = "*" if rem_5h < 1.0 else ""
    star_wk = "*" if rem_wk < 1.0 else ""
    
    plan_tier = stdin_data.get("plan_tier")
    f_model = f"\033[2mModel:\033[0m \033[36m{model_name}\033[0m" + (f" \033[2m({plan_tier})\033[0m" if plan_tier else "")
    if is_argon:
        # Argon 沒有 5h 配額限制，僅顯示每週額度 (argon-wk)
        f_quota = f"\033[2margon-wk:\033[0m{bar_wk}{pct_wk_str}{star_wk}\033[2m({time_wk})\033[0m"
    else:
        f_5h = f"\033[2m5h:\033[0m{bar_5h}{pct_5h_str}{star_5h}\033[2m({time_5h})\033[0m"
        f_wk = f"\033[2mwk:\033[0m{bar_wk}{pct_wk_str}{star_wk}\033[2m({time_wk})\033[0m"
        f_quota = f"{f_5h} {f_wk}"
    f_today = f_usage("today", today_usage)
    f_month = f_usage("month", month_usage)
    
    # 官方 agent_state 值：idle / working / tool_use / reviewing / authenticating / initializing / error
    # （thinking 為舊版相容值）
    state_colors = {
        "working": "31", "thinking": "31", "tool_use": "31", "reviewing": "31",  # 執行中：紅
        "error": "1;31",                                                       # 錯誤：粗體紅
        "authenticating": "33", "initializing": "33",                         # 準備中：黃
        "idle": "37",                                                          # 閒置：灰
    }
    state_color = state_colors.get(agent_state, "37")
    f_state = f"\033[{state_color}m{agent_state}\033[0m"
    cycle_mode = str(stdin_data.get("cycle_mode") or "").strip()
    if cycle_mode:
        f_state += f" \033[2m|\033[0m \033[2mmode:\033[0m\033[36m{cycle_mode}\033[0m"
    sandbox_data = stdin_data.get("sandbox")
    if isinstance(sandbox_data, dict) and sandbox_data.get("enabled"):
        f_state += " \033[33m[sandbox]\033[0m"
    
    # 子代理（stdin subagents）與背景任務（task_count）
    subs = stdin_data.get("subagents")
    if not isinstance(subs, list):
        subs = []
    running_subs = sum(1 for s in subs if isinstance(s, dict) and str(s.get("status", "")).lower() not in DONE_SUB_STATUSES)
    extra_parts = []
    if subs:
        extra_parts.append(f"\033[2msub:\033[0m\033[35m{len(subs)}\033[0m" + (f" \033[33m(running {running_subs})\033[0m" if running_subs else ""))
    try:
        task_count = int(stdin_data.get("task_count") or 0)
    except (TypeError, ValueError):
        task_count = 0
    if task_count > 0:
        extra_parts.append(f"\033[2mtasks:\033[0m\033[35m{task_count}\033[0m")
    subs_seg = (" \033[2m|\033[0m " + " \033[2m|\033[0m ".join(extra_parts)) if extra_parts else ""

    update_available = cache.get("update_available", False)
    f_session = f"\033[2msession:\033[0m\033[32m{session_mins}m\033[0m"
    if update_available:
        f_session += " \033[33;1m(🌟Update Available)\033[0m"

    usage_part = " ".join(x for x in (f_today, f_month) if x)
    usage_seg = f" {usage_part}" if usage_part else ""
    line2 = f"  {f_model} \033[2m|\033[0m {f_quota}{usage_seg} \033[2m|\033[0m {f_state}{subs_seg} \033[2m|\033[0m {f_session}"
    
    # --- 第三行 ---
    ctx_size = ctx_win.get("context_window_size") if isinstance(ctx_win, dict) else None
    f_ctx_size = f"\033[2m/{format_tokens(ctx_size)}\033[0m" if ctx_size else ""
    f_ctx = f"\033[2mctx:\033[0m{bar_ctx}{pct_ctx_str}{f_ctx_size}"
    if stdin_data.get("exceeds_200k_tokens"):
        f_ctx += " \033[31;1m⚠>200k\033[0m"
    f_stats = f"\033[2mTools:\033[0m\033[35m{tool_calls}\033[0m \033[2m| Artifacts:\033[0m\033[35m{artifact_count}\033[0m \033[2m| Steps:\033[0m\033[35m{steps}\033[0m"
    if usage["compactions"]:
        f_stats += f" \033[2m| Compact:\033[0m\033[35m{usage['compactions']}\033[0m"
    if usage["errors"]:
        f_stats += f" \033[2m| Err:\033[0m\033[31m{usage['errors']}\033[0m"

    if active_skill:
        f_skill = f"\033[2mskill:\033[0m\033[36m{active_skill}\033[0m"
        line3 = f"  {f_skill} \033[2m|\033[0m {f_ctx} \033[2m|\033[0m {f_tokens} \033[2m|\033[0m {f_stats}"
    else:
        line3 = f"  {f_ctx} \033[2m|\033[0m {f_tokens} \033[2m|\033[0m {f_stats}"
    
    try:
        term_width = int(stdin_data.get("terminal_width") or 0)
    except (TypeError, ValueError):
        term_width = 0
    lines_out = [f_line1, line2, line3] if f_line1 else [line2, line3]
    if term_width >= 20:
        lines_out = [truncate_ansi_line(l, term_width) for l in lines_out]
    print("\n".join(lines_out))

if __name__ == "__main__":
    main()
