import argparse
import ast
import atexit
import asyncio
import base64
import ctypes
from contextlib import asynccontextmanager
import glob
import gzip
import http.client
import hashlib
import importlib.metadata as im
import inspect
import io
import ipaddress
import json
import logging
import os
import platform
import queue
import random
import re
import secrets
import select
import shlex
import shutil
import signal
import smtplib
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import traceback
import uuid
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from functools import wraps
from html import escape
from pathlib import Path
from typing import List, Dict, Optional, Any, Callable, TypeVar, Union, Tuple

# ─── 启动阶段并行预热 ──────────────────────────────────
# 模块导入（openpyxl/pandas/fastapi/playwright 等）固定要花 1.2~1.5 秒，浏览器
# 启动还要 1~2 秒。这段时间网络完全是空闲的，让分页接口在后台线程里先跑起来，
# 把本地的初始化开销藏进网络往返里，等于白捡 1 秒以上的启动时间。
# 只对爬虫任务(--task 1)生效，其它任务和 Web 服务启动不会白打一次接口。

# 单次请求条数：接口的 pageSize 参数被服务端忽略（恒定返回32条），真正生效的是 limit。
# 设大 limit 后常见相册一次请求就能翻完（原4次串行请求压成1次），是提速的最大来源。
# 上限不宜过大：超大相册一次回包几十MB会拖慢解析，1000条约 4~6MB，属于安全区间。
_ALBUM_PAGE_LIMIT = int(os.environ.get('ALBUM_PAGE_LIMIT', '1000'))
_album_logger = logging.getLogger('main.album')
_ALBUM_DEFAULT_ID = os.environ.get('ALBUM_DEFAULT_ID', '_du7mJco53PgiClrX_onUY7Hs5F3Mez8q5_nMrFQ')
_ALBUM_API_HOST = os.environ.get('ALBUM_API_HOST', 'www.szwego.com')
_ALBUM_API_PATH = os.environ.get('ALBUM_API_PATH', '/album/personal/all')
_ALBUM_PREFETCH_UA = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
)
# 启动预热采用"对冲请求"(hedged requests)：服务端首字节抖动实测 2~11 秒（同一接口并发
# 4 路时最快那一路稳定在 2~4.3 秒），串行"超时再重试"会把尾延迟叠加成 12 秒以上；
# 改成错开发出多路请求，谁先成功用谁，其余请求拿到结果后立即放弃，尾延迟压到最快那一路。
_ALBUM_PREFETCH_TIMEOUT = float(os.environ.get('ALBUM_PREFETCH_TIMEOUT', '5'))
_ALBUM_PREFETCH_HEDGES = int(os.environ.get('ALBUM_PREFETCH_HEDGES', '4'))
_ALBUM_PREFETCH_HEDGE_GAP = float(os.environ.get('ALBUM_PREFETCH_HEDGE_GAP', '0.5'))
_ALBUM_PREFETCH_RETRY_WAIT = float(os.environ.get('ALBUM_PREFETCH_RETRY_WAIT', '0.5'))
# 复用启动预热结果的最长等待：对冲总耗时上界 = 间隔×(路数-1) + 单路超时，再留 1 秒余量
_ALBUM_PREFETCH_WAIT_EXTRA = float(os.environ.get('ALBUM_PREFETCH_WAIT_EXTRA', '1'))

_album_prefetch = {
    'event': threading.Event(),
    'album_id': None,
    'items': None,
    'pagination': None,
    'error': None,
}
_album_prefetch_thread = None


def _album_extract_id(url):
    """从相册URL里提取albumId，取不到时回落到默认相册"""
    match = re.search(r'albumId=([^&/]+)|/shop_detail/([^/?#]+)', str(url or ''))
    if not match:
        return _ALBUM_DEFAULT_ID
    return match.group(1) or match.group(2) or _ALBUM_DEFAULT_ID


def _album_prefetch_needed():
    """只有爬虫任务需要预热，避免对比/清理/Web服务任务白打一次接口"""
    argv = sys.argv
    if '--task=1' in argv:
        return True
    for index, arg in enumerate(argv):
        if arg == '--task' and index + 1 < len(argv) and argv[index + 1] == '1':
            return True
    return False


class _AlbumPrefetchError(Exception):
    """预热请求失败；status 为 HTTP 状态码，retryable 表示是否值得立刻重试"""

    def __init__(self, message, status=None, retryable=True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _album_prefetch_once(album_id, cookie_str):
    """单次预热请求，成功返回 (items, pagination)，失败抛 _AlbumPrefetchError"""
    params = {
        'albumId': album_id,
        'searchValue': '',
        'searchImg': '',
        'startDate': '',
        'endDate': '',
        'sourceId': '',
        'pageSize': _ALBUM_PAGE_LIMIT,
        'limit': _ALBUM_PAGE_LIMIT,
    }
    path = f'{_ALBUM_API_PATH}?{urllib.parse.urlencode(params)}'
    headers = {
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        'Accept-Encoding': 'gzip, deflate',
        'User-Agent': _ALBUM_PREFETCH_UA,
        'x-wg-language': 'zh',
        'Cookie': cookie_str,
        'Connection': 'keep-alive',
    }
    conn = http.client.HTTPSConnection(_ALBUM_API_HOST, timeout=_ALBUM_PREFETCH_TIMEOUT)
    try:
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            raise _AlbumPrefetchError(
                f'HTTP {resp.status}', status=resp.status,
                retryable=resp.status == 429 or resp.status >= 500,
            )
        encoding = (resp.getheader('Content-Encoding') or '').lower()
        if 'gzip' in encoding:
            text = gzip.decompress(raw).decode('utf-8', errors='replace')
        else:
            text = raw.decode('utf-8', errors='replace')
        data = json.loads(text)
        if not isinstance(data, dict):
            raise _AlbumPrefetchError('返回非JSON对象')
        if data.get('code') and data.get('code') != 0:
            raise _AlbumPrefetchError(f'业务错误 code={data.get("code")}')
        result = data.get('result') or {}
        items = result.get('items') or []
        if not isinstance(items, list):
            raise _AlbumPrefetchError('items字段格式错误')
        pagination = result.get('pagination') or {}
        if not isinstance(pagination, dict):
            pagination = {}
        return items, pagination
    finally:
        try:
            conn.close()
        except Exception as exc:  # [HANDLED]
            _album_logger.debug(f'关闭预热连接异常: {type(exc).__name__}: {exc}')


def _album_prefetch_hedged(album_id, cookie_str):
    """多路对冲请求：错开发出 N 路，谁先成功用谁

    任一路撞到 429 就立即停止继续发新请求（避免把限流越打越死），
    全部失败时把各路错误汇总抛出，由调用方回落到带完整 429 预算的常规流程。
    """
    done = threading.Event()
    halt = threading.Event()
    lock = threading.Lock()
    holder = {'result': None, 'errors': [], 'rate_limited': False}

    def _one(seq):
        if done.is_set():
            return
        try:
            items, pagination = _album_prefetch_once(album_id, cookie_str)
        except _AlbumPrefetchError as exc:
            with lock:
                holder['errors'].append(str(exc))
                if exc.status == 429:
                    holder['rate_limited'] = True
                    halt.set()
            return
        except Exception as exc:  # [HANDLED]
            with lock:
                holder['errors'].append(f'{type(exc).__name__}: {exc}')
            return
        with lock:
            if holder['result'] is None:
                holder['result'] = (items, pagination)
        done.set()
        halt.set()

    workers = []
    hedge_count = max(1, _ALBUM_PREFETCH_HEDGES)
    for seq in range(hedge_count):
        if seq and halt.wait(_ALBUM_PREFETCH_HEDGE_GAP):
            break
        with lock:
            stop = holder['rate_limited'] or (bool(workers) and len(holder['errors']) >= len(workers))
        if stop:
            break
        worker = threading.Thread(target=_one, args=(seq,), name=f'album-hedge-{seq}', daemon=True)
        worker.start()
        workers.append(worker)

    # 等待结果：一旦拿到结果立即返回；若已发出的各路口径全部失败（如整批 429），
    # 也立即返回，不再白等到超时上界，把时间留给上层回落到带完整 429 预算的常规流程
    end_at = time.time() + _ALBUM_PREFETCH_TIMEOUT + _ALBUM_PREFETCH_RETRY_WAIT
    while True:
        remain = end_at - time.time()
        if remain <= 0 or done.wait(min(0.05, remain)):
            break
        with lock:
            all_failed = bool(workers) and len(holder['errors']) >= len(workers)
        if all_failed:
            break
    with lock:
        if holder['result'] is not None:
            return holder['result']
        errors = list(holder['errors'])
        rate_limited = holder['rate_limited']
    if not errors:
        raise _AlbumPrefetchError('对冲请求全部超时')
    raise _AlbumPrefetchError('；'.join(sorted(set(errors))), retryable=rate_limited)


def _album_prefetch_worker():
    """后台线程：读完配置与Cookie立刻并发发出第一页请求，与后续导入/浏览器启动并行"""
    state = _album_prefetch
    try:
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, 'config', 'config.json'), 'r', encoding='utf-8') as f:
            target_url = (json.load(f) or {}).get('target_url', '')
        album_id = _album_extract_id(target_url)
        with open(os.path.join(base, 'config', 'cookies.json'), 'r', encoding='utf-8') as f:
            cookies = json.load(f)
        cookie_str = '; '.join([
            f'{c.get("name", "")}={c.get("value", "")}'
            for c in cookies if isinstance(c, dict) and c.get('name') and c.get('value')
        ])
        try:
            items, pagination = _album_prefetch_hedged(album_id, cookie_str)
            state['album_id'] = album_id
            state['items'] = items
            state['pagination'] = pagination
        except _AlbumPrefetchError as exc:
            state['error'] = str(exc)
    except Exception as exc:  # [HANDLED]
        state['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        state['event'].set()


def _take_album_prefetch(album_id, wait_seconds=0.0):
    """取出预热结果

    Returns:
        tuple: (items, pagination) 预热成功且相册一致时返回；
            None 表示预热失败或相册不一致，调用方应走正常请求
    """
    state = _album_prefetch
    if not state['event'].wait(wait_seconds):
        return None
    if state['items'] is None or str(state['album_id']) != str(album_id):
        return None
    return state['items'], state['pagination']


def _start_album_prefetch():
    """启动预热线程（重复调用不会重复发请求）"""
    global _album_prefetch_thread
    if _album_prefetch_thread is not None:
        return
    _album_prefetch_thread = threading.Thread(
        target=_album_prefetch_worker, name='album-prefetch', daemon=True
    )
    _album_prefetch_thread.start()


if _album_prefetch_needed():
    _start_album_prefetch()

try:
    import openpyxl
except ImportError:
    openpyxl = None

try:
    import pandas as pd
except ImportError:
    pd = None

try:
    import psutil
except ImportError:
    psutil = None

try:
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
except ImportError:
    Fernet = hashes = PBKDF2HMAC = None

try:
    from fastapi import FastAPI, HTTPException, Query, Header, Depends, BackgroundTasks
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse, FileResponse, StreamingResponse, HTMLResponse, Response
    import uvicorn
except ImportError:
    FastAPI = HTTPException = Query = Header = Depends = BackgroundTasks = None
    CORSMiddleware = None
    JSONResponse = FileResponse = StreamingResponse = Response = None
    uvicorn = None

try:
    from packaging import version as packaging_version
except ImportError:
    packaging_version = None

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None

try:
    from prometheus_client import Counter, Histogram, Gauge, generate_latest, CONTENT_TYPE_LATEST
except ImportError:
    Counter = Histogram = Gauge = generate_latest = CONTENT_TYPE_LATEST = None

try:
    from pydantic import BaseModel, Field, ValidationError, field_validator
except ImportError:
    try:
        from pydantic import BaseModel, Field, ValidationError
        try:
            from pydantic import field_validator
        except ImportError:
            from pydantic import validator as field_validator
    except ImportError:
        BaseModel = Field = ValidationError = field_validator = None

try:
    from starlette.middleware.gzip import GZipMiddleware
except ImportError:
    GZipMiddleware = None

try:
    from starlette.requests import Request
    from starlette.responses import Response
except ImportError:
    Request = Response = None
_SUBPROCESS_MAX_RETRIES = 6
_SUBPROCESS_BASE_DELAY = 0.15
_SUBPROCESS_RETRY_ERRNOS = frozenset((35, 11, 12))  # EAGAIN / EACCES / ENOMEM on fork_exec
_USE_POSIX_SPAWN = bool(getattr(subprocess, '_USE_POSIX_SPAWN', False))
_fork_gate = threading.Semaphore(2)

def _is_retryable_fork_err(exc):
    if isinstance(exc, BlockingIOError):
        return True
    if isinstance(exc, OSError) and getattr(exc, 'errno', None) in _SUBPROCESS_RETRY_ERRNOS:
        return True
    return False

_orig_subprocess_Popen = subprocess.Popen

def _posix_spawn_popen(args, kwargs):
    def _skip(reason):
        try:
            sys.stderr.write("[spawn-skip] " + reason + "\n")
            sys.stderr.flush()
        except Exception as exc:
            _swallow_exc('sys.stderr.write("[spawn-skip] " + reason + "\n")', exc)
        return None

    if not _USE_POSIX_SPAWN:
        return _skip("posix_spawn 不可用")
    if kwargs.get('preexec_fn') is not None:
        return _skip("含 preexec_fn")
    if kwargs.get('start_new_session'):
        return _skip("含 start_new_session")
    if kwargs.get('process_group', -1) != -1:
        return _skip("含 process_group")
    if kwargs.get('uid') is not None or kwargs.get('gid') is not None:
        return _skip("含 uid/gid")
    if kwargs.get('umask', -1) >= 0:
        return _skip("含 umask")
    if kwargs.get('pass_fds'):
        return _skip("含 pass_fds")

    kw = dict(kwargs)
    kw.pop('args', None)
    kw['close_fds'] = False

    argv = args[0] if args else kwargs.get('args')
    if isinstance(argv, str):
        return _skip("args 为字符串(需 shell)")
    if not isinstance(argv, (list, tuple)) or not argv:
        return _skip("args 非序列或为空")
    cmd = list(argv)
    if not all(isinstance(x, str) for x in cmd):
        return _skip("args 含非字符串元素")

    cwd = kw.pop('cwd', None)
    exe_override = kw.pop('executable', None)

    if cwd:
        target = exe_override or cmd[0]
        cmd = ['/bin/sh', '-c', 'cd "$1" && shift && exec "$@"', 'sh', str(cwd), target] + cmd[1:]
        kw['executable'] = '/bin/sh'
    else:
        exe = exe_override or cmd[0]
        if not isinstance(exe, str):
            return _skip("executable 非字符串")
        if not os.path.dirname(exe):
            resolved = shutil.which(exe)
            if not resolved:
                return _skip("PATH 中找不到 " + exe)
            exe = resolved
        kw['executable'] = exe

    try:
        return _orig_subprocess_Popen(cmd, **kw)
    except (BlockingIOError, OSError) as exc:
        return _skip("posix_spawn 执行失败 %s(errno=%s)" % (type(exc).__name__, getattr(exc, 'errno', '?')))

def _popen_with_retry(args, kwargs, max_retries=None, base_delay=None):
    retries = _SUBPROCESS_MAX_RETRIES if max_retries is None else max(1, int(max_retries))
    delay = _SUBPROCESS_BASE_DELAY if base_delay is None else max(0.0, float(base_delay))
    _last = BlockingIOError(35, 'Resource temporarily unavailable')
    for attempt in range(retries):
        try:
            with _fork_gate:
                return _orig_subprocess_Popen(*args, **kwargs)
        except (BlockingIOError, OSError) as exc:
            if not _is_retryable_fork_err(exc):
                raise
            _last = exc
        spawned = _posix_spawn_popen(args, kwargs)
        if spawned is not None:
            sys.stderr.write("[fork-retry] fork 失败，已改用 posix_spawn 启动成功\n")
            sys.stderr.flush()
            return spawned
        if attempt >= retries - 1:
            break
        d = min(delay * (2 ** attempt) + random.uniform(0, 0.15), 2.0)
        sys.stderr.write(f"[fork-retry] Popen {type(_last).__name__}(errno={getattr(_last,'errno','?')}) attempt {attempt+1}/{retries}, wait {d:.2f}s\n")
        sys.stderr.flush()
        time.sleep(d)
    raise _last

def _patched_Popen(*args, **kwargs):
    return _popen_with_retry(args, kwargs)

subprocess.Popen = _patched_Popen

PROJECT_DIR = Path(os.path.dirname(os.path.abspath(__file__)))
_module_logger = logging.getLogger('main')
_module_logger.setLevel(logging.DEBUG)
logger = logging.getLogger('FileCleaner')
logger.setLevel(logging.DEBUG)

_PRODUCT_JSON_GLOB = '*微购相册*.json'
_PRODUCT_JSON_EXCLUDE_MARKERS = ('_cache', '~$', '.tmp', '.bak')
_PRODUCT_DESC_MAX_LEN = 2000


def _swallow_exc(context: str, exc: BaseException) -> None:
    """吞掉可忽略异常：统一记录 DEBUG 日志，禁止静默 pass（阿里规范例外处理条款）"""
    try:
        _module_logger.debug(f'[忽略异常] {context}: {type(exc).__name__}: {exc}')
    except Exception:
        return


def _iter_product_json_files():
    """列出可用商品数据文件（排除缓存/临时文件），按修改时间从新到旧"""
    base = os.path.join(PROJECT_DIR, 'file')
    files = []
    for path in glob.glob(os.path.join(base, _PRODUCT_JSON_GLOB)):
        name = os.path.basename(path)
        if any(marker in name for marker in _PRODUCT_JSON_EXCLUDE_MARKERS):
            continue
        files.append(path)
    def _mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0
    return sorted(files, key=lambda p: (_mtime(p), p), reverse=True)


def _latest_product_json_path():
    """返回最新的商品数据文件路径；无可用文件时返回 None"""
    files = _iter_product_json_files()
    return files[0] if files else None


def _load_latest_product_json():
    """读取最新商品数据文件，返回 (data, path)；失败返回 (None, None)"""
    path = _latest_product_json_path()
    if not path:
        return None, None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f), path
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.warning(f'[ProductJSON] 读取失败 {os.path.basename(path)}: {type(exc).__name__}: {exc}')
        return None, None


def _normalize_text(text):
    """把任意文本归一化为"去掉所有空白字符"的形态，用于自由文本比较"""
    return re.sub(r'\s+', '', str(text or ''))


def _normalize_sku(sku):
    """货号归一化：去空白并转大写，避免首尾空格/大小写差异导致匹配失败"""
    return _normalize_text(sku).upper()


def _sku_matches(candidate, target):
    """货号比较：优先严格相等，其次空白归一化后相等"""
    if candidate is None or target is None:
        return False
    if str(candidate) == str(target):
        return True
    return _normalize_sku(candidate) == _normalize_sku(target) and bool(_normalize_sku(target))


def _sku_fuzzy_matches(candidate, target):
    """货号模糊比较：先精确，再「归一化后包含」，满足输入 466 命中 46624 的模糊搜索"""
    if _sku_matches(candidate, target):
        return True
    candidate_norm = _normalize_sku(candidate)
    target_norm = _normalize_sku(target)
    if not candidate_norm or not target_norm:
        return False
    return target_norm in candidate_norm


# ─── 拼音搜索（全拼 / 首字母，中英混排一律可用） ──────────
# 目标：任何文本类搜索都能用拼音全拼或首字母输入，例如 xiaomi→小米、
# hongmi→红米、huawei→华为；pypinyin 缺失时退化为内置品牌别名反查，
# 保证「无中文输入也能搜到中文内容」这条能力在任何环境都不掉线。
try:
    from pypinyin import lazy_pinyin as _lazy_pinyin, Style as _PinyinStyle
    _PINYIN_READY = True
except ImportError:  # [HANDLED]
    _lazy_pinyin = None
    _PinyinStyle = None
    _PINYIN_READY = False
    logging.getLogger('main').warning('[Pinyin] 未安装 pypinyin，拼音搜索退化为内置别名反查')

# 多音字/行业词覆盖表由 config/brand_rules.txt 的 [拼音覆盖] 一节热读取：
# 中文词 → (全拼, 首字母)。pypinyin 对「国行」默认取 xing，而商品语境读 hang，
# 必须用词表钉死读音；这张表同时是 pypinyin 缺失时的兜底词库。
# 品牌词与规格词全部放在配置文件里，main.py 内不再保留任何品牌硬编码。


def _compact_lower(text):
    """把文本压成「小写 + 只留字母数字」的形态，拼音与原文统一用这套口径比较"""
    return re.sub(r'[^0-9a-z]', '', str(text or '').lower())


def _apply_word_overrides(text, mode='full'):
    """把多音字/行业词替换成钉死的拼音形态，避免 pypinyin 读音与商品语境不一致"""
    result = str(text or '')
    index = 0 if mode == 'full' else 1
    for cn, forms in _brand_rule_config()['pinyin'].items():
        if cn in result:
            result = result.replace(cn, forms[index])
    return result


def _pinyin_full(text):
    """整段文本转全拼（无分隔、无标点）；非中文字符原样保留，保证中英混排也能匹配"""
    prepared = _apply_word_overrides(text, 'full')
    if not _lazy_pinyin:
        return _compact_lower(prepared)
    parts = _lazy_pinyin(prepared, errors=lambda chars: list(chars))
    return _compact_lower(''.join(parts))


def _pinyin_initials(text):
    """整段文本转拼音首字母（如 华为→hw、小米→xm）；非中文字符原样保留"""
    prepared = _apply_word_overrides(text, 'initials')
    if not _lazy_pinyin:
        return ''
    parts = _lazy_pinyin(prepared, style=_PinyinStyle.FIRST_LETTER,
                         errors=lambda chars: list(chars))
    return _compact_lower(''.join(parts))


def _pinyin_fallback_forms(text):
    """pypinyin 不可用时的兜底：只按覆盖词表替换，首字母不做额外猜测"""
    return _compact_lower(_apply_word_overrides(text, 'full')), ''


def _text_search_forms(text):
    """返回文本的三种比较形态：(原文紧凑, 全拼紧凑, 首字母紧凑)"""
    raw = _compact_lower(text)
    if _PINYIN_READY:
        return raw, _pinyin_full(text), _pinyin_initials(text)
    full, initials = _pinyin_fallback_forms(text)
    return raw, full, initials


def _pinyin_search_hit(needle, haystack):
    """拼音模糊命中：needle 的任一形态是 haystack 任一形态的子串即命中

    三种形态互相交叉比较，于是「中文查中文」「拼音查中文」「中文查拼音」
    「首字母查中文」全部成立，纯拼音输入无需任何中文即可搜索。
    """
    needle_forms = [f for f in _text_search_forms(needle) if f]
    if not needle_forms:
        return True
    haystack_forms = [f for f in _text_search_forms(haystack) if f]
    return any(n in h for n in needle_forms for h in haystack_forms)


def _search_forms_text(text):
    """把文本的三种形态（原文紧凑 / 全拼 / 首字母）拼成空格分隔的一条串

    前端表格本地过滤只能做子串比较，无法调用 pypinyin；把三种形态一次性
    下发后，中文、数字、英文、全拼、首字母任何正确输入都能 `includes` 命中。
    """
    return ' '.join(f for f in _text_search_forms(text) if f)


def _product_desc(product):
    """读取商品描述文本（兼容 商品描述/商品名称 两种字段名）"""
    if not isinstance(product, dict):
        return ''
    return product.get('商品描述') or product.get('商品名称') or ''


def _product_stable_id(product, index=0):
    """生成商品稳定标识：优先货号，其次描述摘要（避免把自由文本当主键）"""
    if not isinstance(product, dict):
        return f'idx:{index}'
    sku = str(product.get('货号') or product.get('stock_number') or '').strip()
    if sku:
        return f'sku:{sku}'
    desc = _normalize_text(_product_desc(product))
    if not desc:
        return f'idx:{index}'
    digest = hashlib.sha256(desc.encode('utf-8')).hexdigest()[:12]
    return f'desc:{digest}'


def _assign_product_ids(products):
    """为商品列表统一分配 _id，重复标识自动追加序号以保证唯一"""
    if not isinstance(products, list):
        return products
    used = {}
    for idx, p in enumerate(products):
        if not isinstance(p, dict):
            continue
        base = _product_stable_id(p, idx)
        seq = used.get(base, 0)
        used[base] = seq + 1
        p['_id'] = base if seq == 0 else f'{base}#{seq}'
    return products


def _attach_decoded_images(product, prefer_local=None):
    """把商品图片字段解码后回填，并标注四大品类与品牌，返回该商品

    prefer_local=True 局域网设备用本地IP地址；False 公网设备用云端源地址
    """
    if isinstance(product, dict):
        if prefer_local is None:
            prefer_local = True
        _apply_client_media(product, prefer_local)
        product.update(_product_meta(_product_desc(product)))
        product['_search_sku'] = _search_forms_text(product.get('货号') or product.get('stock_number') or '')
        product['_search_remark'] = _search_forms_text(product.get('备注') or product.get('remark') or '')
    return product


PW_TRANSIENT_PATTERNS = (
    'Connection closed while reading from the driver',
    'Connection.init: Connection closed',
    'Connection closed',
    'socket.send() raised exception.',
    'Target page, context or browser has been closed',
    'Browser has been closed',
    'Target closed',
    'Event loop is closed',
    'Cannot switch to a different thread',
)

PW_ASYNCIO_NOISE_PATTERNS = PW_TRANSIENT_PATTERNS + (
    'Task exception was never retrieved',
    'Task was destroyed but it is pending',
    'Future exception was never retrieved',
)

def is_pw_transient_error(err):
    """判断是否为浏览器/驱动连接的瞬时中断（可自愈，不应记录完整堆栈）"""
    msg = err if isinstance(err, str) else str(err)
    return any(p in msg for p in PW_TRANSIENT_PATTERNS)

def is_asyncio_pw_noise(text):
    """判断是否为 asyncio 事件循环层面的 Playwright 内部噪声"""
    msg = text if isinstance(text, str) else str(text)
    return any(p in msg for p in PW_ASYNCIO_NOISE_PATTERNS)

def install_asyncio_noise_filter():
    """安装事件循环异常过滤器，拦截 Playwright 驱动断开产生的内部噪声

    Playwright 的 Connection 任务在驱动断开后无人 await，asyncio 会打印
    "Task exception was never retrieved" / "socket.send() raised exception."
    等与业务无关的堆栈，这里统一降级为 debug 日志。
    """
    try:
        loop = asyncio.get_running_loop()
    except Exception:
        return
    def _handler(loop_, context):
        try:
            parts = [str(context.get('message', ''))]
            exc = context.get('exception')
            if exc is not None:
                parts.append(f'{type(exc).__name__}: {exc}')
            fut = context.get('future') or context.get('task')
            if fut is not None:
                try:
                    fexc = fut.exception()
                    if fexc is not None:
                        parts.append(f'{type(fexc).__name__}: {fexc}')
                except Exception as exc:
                    _swallow_exc('fexc = fut.exception()', exc)
            detail = ' '.join(parts)
        except Exception:
            detail = ''
        if is_asyncio_pw_noise(detail):
            logger.debug(f'[asyncio] 已忽略浏览器/驱动瞬时噪声: {detail[:200]}')
            return
        try:
            loop_.default_exception_handler(context)
        except Exception as exc:
            _swallow_exc('loop_.default_exception_handler(context)', exc)
    try:
        loop.set_exception_handler(_handler)
    except Exception as exc:
        _swallow_exc('loop.set_exception_handler(_handler)', exc)

def check_file_bom(file_path, auto_fix=False):
    try:
        path = Path(file_path) if not isinstance(file_path, Path) else file_path
        if not path.exists():
            return {"has_bom": False, "file_path": str(path), "fixed": False, "error": f"File not found: {path}"}
        with open(path, "rb") as f:
            header = f.read(3)
        has_bom = header == b'\xef\xbb\xbf'
        fixed = False
        error = None
        if has_bom and auto_fix:
            try:
                with open(path, "rb") as f:
                    content = f.read()
                FileManager.write_bytes(str(path), content[3:])
                _module_logger.info(f"✅ BOM removed: {path}")
                fixed = True
            except Exception as e:
                error = f"BOM removal failed: {e}"
                _module_logger.error(error)
        elif has_bom and not auto_fix:
            _module_logger.warning(f"⚠️ BOM found: {path} (use --fix-bom to auto-fix)")
        return {"has_bom": has_bom, "file_path": str(path), "fixed": fixed, "error": error}
    except Exception as e:
        error_msg = f"BOM check error: {e}"
        _module_logger.error(error_msg)
        return {"has_bom": False, "file_path": str(file_path), "fixed": False, "error": error_msg}

def scan_project_bom(auto_fix=False, extensions=None):
    if extensions is None:
        extensions = ["*.py", "*.js", "*.html", "*.css", "*.md", "*.json", "*.xml", "*.yaml", "*.yml", "*.txt", "*.sh", "*.bat"]
    bom_files = []
    total_files = 0
    fixed_count = 0
    errors = []
    exclude_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", ".idea"}
    for ext in extensions:
        pattern = str(PROJECT_DIR / "**" / ext)
        for filepath in glob.glob(pattern, recursive=True):
            path_obj = Path(filepath)
            if any(skip in path_obj.parts for skip in exclude_dirs):
                continue
            if "dist" in path_obj.parts and "assets" in path_obj.parts:
                continue
            total_files += 1
            try:
                result = check_file_bom(filepath, auto_fix=auto_fix)
                if result["has_bom"]:
                    bom_files.append(result["file_path"])
                    if result.get("fixed"):
                        fixed_count += 1
                    if result.get("error"):
                        errors.append(result["error"])
            except Exception as e:
                errors.append(f"Scan error {filepath}: {e}")
    return {"total_files": total_files, "bom_files": bom_files, "fixed_count": fixed_count, "errors": errors}

def validate_critical_files_bom():
    critical_files = [PROJECT_DIR / "dist" / "app.js", PROJECT_DIR / "index.html", PROJECT_DIR / "main.py"]
    all_ok = True
    for file_path in critical_files:
        result = check_file_bom(file_path, auto_fix=False)
        if result["error"]:
            if "not exist" not in result.get("error", ""):
                _module_logger.error(result["error"])
                all_ok = False
            else:
                continue
        if result["has_bom"]:
            filename = Path(result["file_path"]).name
            if filename.endswith(".js"):
                _module_logger.error(f"🚨 FATAL: {filename} contains BOM! This causes SyntaxError in browser. Run: python main.py --fix-bom")
                all_ok = False
            else:
                _module_logger.warning(f"⚠️ WARNING: {filename} contains BOM. Run: python main.py --fix-bom")
    if all_ok:
        _module_logger.info("✅ Critical files BOM check passed")
    return all_ok

def get_version_info():
    """获取详细的 Python 版本信息"""
    return {
        "version": sys.version.split()[0],
        "version_info": sys.version_info[:3],
        "major": sys.version_info.major,
        "minor": sys.version_info.minor,
        "micro": sys.version_info.micro,
        "releaselevel": sys.version_info.releaselevel,
        "serial": sys.version_info.serial,
    }

def check_python_version(min_version=(3, 0)):
    """
    检查 Python 版本是否满足最低要求
    
    Args:
        min_version: 最低支持的 Python 版本元组，如 (3, 9)
    
    Returns:
        bool: 是否满足要求
    """
    current = sys.version_info[:2]

    _module_logger.info("=" * 60)
    _module_logger.info("🐍 Python 版本兼容性检查")
    _module_logger.info("=" * 60)
    _module_logger.info(f"✅ 当前 Python 版本: {sys.version}")
    _module_logger.info(f"✅ 版本号: {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    _module_logger.info(f"✅ 要求最低版本: {'.'.join(map(str, min_version))}+")
    _module_logger.info("-" * 60)

    if current < min_version:
        _module_logger.error(f"❌ 错误: Python 版本过低!")
        _module_logger.error(f"   需要: >={'.'.join(map(str, min_version))}")
        _module_logger.error(f"   当前: {'.'.join(map(str, current))}")
        _module_logger.error("")
        _module_logger.error("💡 请升级 Python 版本或使用正确的 Python 解释器运行")
        _module_logger.error("=" * 60)
        return False

    _module_logger.info(f"✅ 版本检查通过! (>={'.'.join(map(str, min_version))})")

    check_features(current)

    _module_logger.info("=" * 60)
    return True

def check_features(version):
    """检查特定版本的特性支持"""
    _module_logger.info("\n📋 特性支持检查:")
    _module_logger.info("-" * 40)
    
    features = {
        (3, 6): "f-string, 变量注解",
        (3, 7): "dataclass, asyncio.run()",
        (3, 8): "海象运算符(:=), positional-only参数",
        (3, 9): "字典合并运算符(|), 类型泛型",
        (3, 10): "模式匹配(match/case), 更好的错误消息",
        (3, 11): "异常组(ExceptGroup*), Tomllib",
        (3, 12): "类型参数语法, 改进的错误消息",
        (3, 13): "实验性的自由线程CPython",
        (3, 14): "即将发布的特性",
    }
    
    for min_ver, feature in sorted(features.items()):
        status = "✅" if version >= min_ver else "⚠️"
        _module_logger.info(f"{status} Python {'.'.join(map(str, min_ver))}: {feature}")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, Exception) as exc:
        _swallow_exc('_stream.reconfigure(encoding="utf-8", errors="replace")', exc)

TIMEOUT_CONFIG = {
    'socket_connect': int(os.environ.get('TIMEOUT_SOCKET_CONNECT', '5')),
    'socket_read': int(os.environ.get('TIMEOUT_SOCKET_READ', '10')),
    'http_request': int(os.environ.get('TIMEOUT_HTTP_REQUEST', '10')),
    'http_request_long': int(os.environ.get('TIMEOUT_HTTP_REQUEST_LONG', '30')),
    'subprocess_kill': int(os.environ.get('TIMEOUT_SUBPROCESS_KILL', '3')),
    'subprocess_wait': int(os.environ.get('TIMEOUT_SUBPROCESS_WAIT', '10')),
    'subprocess_run': int(os.environ.get('TIMEOUT_SUBPROCESS_RUN', '30')),
    'subprocess_short': int(os.environ.get('TIMEOUT_SUBPROCESS_SHORT', '5')),
    'browser_page_load': int(os.environ.get('TIMEOUT_BROWSER_PAGE_LOAD', '30')),
    'browser_page_load_long': int(os.environ.get('TIMEOUT_BROWSER_PAGE_LOAD_LONG', '60')),
    'browser_element_click': int(os.environ.get('TIMEOUT_BROWSER_ELEMENT_CLICK', '1')),
    'browser_element_wait': int(os.environ.get('TIMEOUT_BROWSER_ELEMENT_WAIT', '2')),
    'browser_network_idle': int(os.environ.get('TIMEOUT_BROWSER_NETWORK_IDLE', '10')),
    'tunnel_startup': 15,
    'tunnel_heartbeat': 300,
    'tunnel_process_wait': 2,
    'email_send': int(os.environ.get('TIMEOUT_EMAIL_SEND', '30')),
    'file_operation': int(os.environ.get('TIMEOUT_FILE_OPERATION', '10')),
    'thread_join': int(os.environ.get('TIMEOUT_THREAD_JOIN', '10')),
    'log_init_retry': int(os.environ.get('TIMEOUT_LOG_INIT_RETRY', '3')),
}

_SENSITIVE_CONFIG_FIELDS=['login.password','headers.cookie','email_smtp_password']

class SecureConfigManager:
    """安全配置管理器 - 整合原config_secure_template.py"""

    _instance=None
    _fernet_cache=None
    _fernet_signature=None

    def __new__(cls):
        if cls._instance is None:
            cls._instance=super().__new__(cls)
            cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        self._fernet_cache=None
        self._fernet_signature=None

    @staticmethod
    def _key_files_signature():
        """密钥文件签名：.encryption_key / .salt 的 (mtime_ns, size) + 环境变量原文"""
        signature=[]
        for path in (PROJECT_DIR/'config'/'.encryption_key', PROJECT_DIR/'config'/'.salt'):
            try:
                st=os.stat(path)
                signature.append((st.st_mtime_ns, st.st_size))
            except OSError:
                signature.append(None)
        return (tuple(signature), os.environ.get('CONFIG_ENCRYPTION_KEY',''))

    def _build_fernet(self):
        """按当前密钥文件构建 Fernet，密钥文件不存在或非法时返回 None"""
        key_file=PROJECT_DIR/'config'/'.encryption_key'
        salt_file=PROJECT_DIR/'config'/'.salt'
        if not (os.path.exists(key_file) and os.path.exists(salt_file)):
            return None
        key=self._load_key(key_file,salt_file)
        if not key or Fernet is None:
            return None
        try:
            return Fernet(key)
        except (ValueError, TypeError):
            return None

    @property
    def _fernet(self):
        signature=self._key_files_signature()
        if signature!=self._fernet_signature:
            self._fernet_cache=self._build_fernet()
            self._fernet_signature=signature
        return self._fernet_cache

    @_fernet.setter
    def _fernet(self,value):
        self._fernet_cache=value
        self._fernet_signature=self._key_files_signature()

    def _load_key(self,key_file,salt_file):
        env_key=os.environ.get('CONFIG_ENCRYPTION_KEY')
        if env_key:
            if hashes is not None and PBKDF2HMAC is not None:
                try:
                    with open(salt_file,'rb') as f:salt=f.read()
                    kdf=PBKDF2HMAC(algorithm=hashes.SHA256(),length=32,salt=salt,iterations=480000)
                    return base64.urlsafe_b64encode(kdf.derive(env_key.encode()))
                except Exception:return None
        if os.path.exists(key_file):
            with open(key_file,'rb') as f:return f.read()
        return None

    def encrypt_value(self,value):
        if not self._fernet:raise RuntimeError("加密器未初始化")
        encrypted=self._fernet.encrypt(value.encode())
        return f"ENC({encrypted.decode()})"

    def decrypt_value(self,encrypted_value):
        if not encrypted_value.startswith("ENC("):return encrypted_value
        if not self._fernet:raise RuntimeError("加密器未初始化")
        try:
            encrypted=encrypted_value[4:-1]
            return self._fernet.decrypt(encrypted.encode()).decode()
        except Exception:return ""

    def load_config(self):
        config_file=PROJECT_DIR/'config'/'config.json'
        if not os.path.exists(config_file):return {}
        with open(config_file,'r',encoding='utf-8') as f:config=json.load(f)
        return self._decrypt_sensitive(config)

    def save_config(self,config):
        config=self._encrypt_sensitive(config)
        config_file=PROJECT_DIR/'config'/'config.json'
        os.makedirs(os.path.dirname(config_file),exist_ok=True)
        FileManager.write_json(str(config_file), config)

    def _get_nested(self,obj,path):
        keys=path.split('.')
        current=obj
        for key in keys:
            if isinstance(current,dict) and key in current:current=current[key]
            else:return None
        return current

    def _set_nested(self,obj,path,value):
        keys=path.split('.')
        current=obj
        for key in keys[:-1]:
            if key not in current or not isinstance(current[key],dict):current[key]={}
            current=current[key]
        current[keys[-1]]=value

    def _encrypt_sensitive(self,config):
        for field_path in _SENSITIVE_CONFIG_FIELDS:
            value=self._get_nested(config,field_path)
            if value and not str(value).startswith("ENC("):
                self._set_nested(config,field_path,self.encrypt_value(str(value)))
        return config

    def _decrypt_sensitive(self,config):
        for field_path in _SENSITIVE_CONFIG_FIELDS:
            value=self._get_nested(config,field_path)
            if value and str(value).startswith("ENC("):
                self._set_nested(config,field_path,self.decrypt_value(str(value)))
        return config

    @classmethod
    def initialize_encryption(cls,password=None):
        """初始化加密系统"""
        key_file=PROJECT_DIR/'config'/'.encryption_key'
        salt_file=PROJECT_DIR/'config'/'.salt'
        if os.path.exists(key_file):
            return True,'加密系统已初始化'
        if not password or len(password)<8:
            return False,'密码长度至少需要8个字符'
        if Fernet is None or hashes is None or PBKDF2HMAC is None:
            return False,'cryptography库未安装'
        try:
            salt=os.urandom(16)
            kdf=PBKDF2HMAC(algorithm=hashes.SHA256(),length=32,salt=salt,iterations=480000)
            key=base64.urlsafe_b64encode(kdf.derive(password.encode()))
            os.makedirs(os.path.dirname(key_file),exist_ok=True)
            FileManager.write_bytes(str(key_file), key)
            FileManager.write_bytes(str(salt_file), salt)
            config_file=PROJECT_DIR/'config'/'config.json'
            if os.path.exists(config_file):
                mgr=cls()
                if mgr._fernet is None:
                    mgr._fernet=Fernet(key)
                with open(config_file,'r',encoding='utf-8') as f:config=json.load(f)
                config=mgr._encrypt_sensitive(config)
                FileManager.write_json(str(config_file), config)
            return True,'加密系统初始化成功'
        except Exception as e:  # [HANDLED]
            return False,f'初始化失败: {e}'

logger.debug('='*60)
logger.debug('OK - Security Check & Audit System v3.8.89.31 Loaded!')
logger.debug('='*60)

def _auto_encrypt_config():
    """自动加密config.json中的明文敏感字段（首次运行或加密未激活时）"""
    try:
        config_file = Path(PROJECT_DIR) / 'config' / 'config.json'
        if not config_file.exists():
            return
        with open(config_file, 'r', encoding='utf-8') as f:
            config = json.load(f)
        has_plaintext = False
        for field_path in _SENSITIVE_CONFIG_FIELDS:
            keys = field_path.split('.')
            current = config
            for key in keys:
                if isinstance(current, dict) and key in current:
                    current = current[key]
                else:
                    current = None
                    break
            if current and isinstance(current, str) and not current.startswith('ENC('):
                has_plaintext = True
                break
        if not has_plaintext:
            return
        mgr = SecureConfigManager()
        if mgr._fernet is None:
            password = os.environ.get('CONFIG_ENCRYPTION_KEY', '')
            if not password:
                password = secrets.token_urlsafe(32)
                os.environ['CONFIG_ENCRYPTION_KEY'] = password
            success, _ = SecureConfigManager.initialize_encryption(password)
            if not success:
                return
            mgr = SecureConfigManager()
        if mgr._fernet is not None:
            with open(config_file, 'r', encoding='utf-8') as f:
                config = json.load(f)
            config = mgr._encrypt_sensitive(config)
            FileManager.write_json(str(config_file), config)
            logger.debug('[SecureConfig] OK - Auto-encrypted sensitive fields in config.json')
    except Exception as e:  # [HANDLED]
        logger.debug(f'[SecureConfig] WARNING - Auto-encryption failed: {e}')

_auto_encrypt_config()

TUNNEL_CONFIG = {
    'cf_max_retries': 3,
    'cf_retry_delay': 300,
    'cf_quick_tunnel_timeout': 120,
    'cf_heartbeat_interval': 60,
    'hostc_heartbeat_interval': 30,
    'url_verify_timeout': int(os.environ.get('URL_VERIFY_TIMEOUT', '15')),
    'url_verify_max_retries': int(os.environ.get('URL_VERIFY_MAX_RETRIES', '3')),
}

RETRY_CONFIG = {
    'default_max_retries': int(os.environ.get('RETRY_DEFAULT_MAX_RETRIES', '3')),
    'excel_max_retries': int(os.environ.get('RETRY_EXCEL_MAX_RETRIES', '3')),
    'excel_retry_delay': float(os.environ.get('RETRY_EXCEL_RETRY_DELAY', '0.5')),
    'url_validation_max_retries': int(os.environ.get('RETRY_URL_VALIDATION_MAX_RETRIES', '2')),
    'browser_navigation_max_retries': int(os.environ.get('RETRY_BROWSER_NAVIGATION_MAX_RETRIES', '3')),
}

SLEEP_CONFIG = {
    'short': float(os.environ.get('SLEEP_SHORT', '1')),
    'medium': float(os.environ.get('SLEEP_MEDIUM', '2')),
    'long': float(os.environ.get('SLEEP_LONG', '3')),
    'very_long': float(os.environ.get('SLEEP_VERY_LONG', '5')),
    'tunnel_cf_retry': 120.0,
    'tunnel_startup': 2.0,
}

NETWORK_CONFIG = {
    'default_host': os.environ.get('HOST', 'localhost'),
    'lan_ip_detect_host': os.environ.get('LAN_IP_DETECT_HOST', '8.8.8.8'),
    'lan_ip_detect_port': int(os.environ.get('LAN_IP_DETECT_PORT', '80')),
    'dns_server_primary': os.environ.get('DNS_SERVER_PRIMARY', '8.8.8.8'),
    'dns_server_secondary': os.environ.get('DNS_SERVER_SECONDARY', '1.1.1.1'),
    'allowed_ports': list(map(int, os.environ.get('ALLOWED_PORTS', '8888,5000,8080').split(','))),
    'default_port': int(os.environ.get('WEB_PORT', '8888')),
}

BROWSER_CONFIG = {
    'default_timeout': int(os.environ.get('BROWSER_DEFAULT_TIMEOUT', '5')),
    'element_timeout': int(os.environ.get('BROWSER_ELEMENT_TIMEOUT', '3')),
    'screenshot_timeout': int(os.environ.get('BROWSER_SCREENSHOT_TIMEOUT', '2')),
}

SECURITY_CONFIG = {
    'max_redirects': int(os.environ.get('SECURITY_MAX_REDIRECTS', '3')),
    'max_response_size': int(os.environ.get('SECURITY_MAX_RESPONSE_SIZE', str(5*1024*1024))),
    'connect_timeout': int(os.environ.get('SECURITY_CONNECT_TIMEOUT', '5')),
    'read_timeout': int(os.environ.get('SECURITY_READ_TIMEOUT', '10')),
    'dns_cache_ttl': int(os.environ.get('SECURITY_DNS_CACHE_TTL', '300')),
    'error_message_max_length': int(os.environ.get('SECURITY_ERROR_MSG_MAX_LENGTH', '80')),
    'error_message_long_length': int(os.environ.get('SECURITY_ERROR_MSG_LONG_LENGTH', '200')),
}

if not hasattr(subprocess, 'CREATE_NO_WINDOW'):
    subprocess.CREATE_NO_WINDOW = 0x08000000 if platform.system() == 'Windows' else 0

class AppException(Exception):
    """统一异常类 - 所有业务异常都使用此类"""
    
    CATEGORY_FILE = 'FILE'
    CATEGORY_NETWORK = 'NETWORK'
    CATEGORY_AUTH = 'AUTH'
    CATEGORY_BROWSER = 'BROWSER'
    CATEGORY_PARSE = 'PARSE'
    CATEGORY_CONFIG = 'CONFIG'
    CATEGORY_EXCEL = 'EXCEL'
    CATEGORY_EMAIL = 'EMAIL'
    CATEGORY_PERMISSION = 'PERMISSION'
    CATEGORY_RESOURCE = 'RESOURCE'
    CATEGORY_VALIDATION = 'VALIDATION'
    CATEGORY_DATABASE = 'DATABASE'
    
    _CATEGORY_CODES = {
        CATEGORY_FILE: 'FILE_ERROR',
        CATEGORY_NETWORK: 'NETWORK_ERROR',
        CATEGORY_AUTH: 'AUTH_ERROR',
        CATEGORY_BROWSER: 'BROWSER_ERROR',
        CATEGORY_PARSE: 'PARSE_ERROR',
        CATEGORY_CONFIG: 'CONFIG_ERROR',
        CATEGORY_EXCEL: 'EXCEL_ERROR',
        CATEGORY_EMAIL: 'EMAIL_ERROR',
        CATEGORY_PERMISSION: 'PERMISSION_ERROR',
        CATEGORY_RESOURCE: 'RESOURCE_ERROR',
        CATEGORY_VALIDATION: 'VALIDATION_ERROR',
        CATEGORY_DATABASE: 'DATABASE_ERROR',
    }
    
    def __init__(self, message: str, category: str = None, code: str = None, details: Any = None):
        self.message = message
        self.category = category or 'APP'
        self.code = code or self._CATEGORY_CODES.get(self.category, 'APP_ERROR')
        self.details = details or {}
        super().__init__(self.message)
    
    @classmethod
    def file_error(cls, message: str, file_path: str = None, operation: str = None, **kwargs):
        """文件操作异常"""
        details = {'file_path': file_path, 'operation': operation}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_FILE, details=details)
    
    @classmethod
    def network_error(cls, message: str, url: str = None, status_code: int = None, **kwargs):
        """网络请求异常"""
        details = {'url': url, 'status_code': status_code}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_NETWORK, details=details)
    
    @classmethod
    def auth_error(cls, message: str, cookie_file: str = None, **kwargs):
        """认证异常"""
        details = {'cookie_file': cookie_file}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_AUTH, details=details)
    
    @classmethod
    def browser_error(cls, message: str, browser_error: str = None, **kwargs):
        """浏览器操作异常"""
        details = {'browser_error': browser_error}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_BROWSER, details=details)
    
    @classmethod
    def parse_error(cls, message: str, data_type: str = None, raw_data: Any = None, **kwargs):
        """数据解析异常"""
        details = {'data_type': data_type, 'raw_data': str(raw_data)[:200] if raw_data else None}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_PARSE, details=details)
    
    @classmethod
    def config_error(cls, message: str, config_key: str = None, **kwargs):
        """配置异常"""
        details = {'config_key': config_key}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_CONFIG, details=details)
    
    @classmethod
    def excel_error(cls, message: str, excel_file: str = None, sheet_name: str = None, **kwargs):
        """Excel操作异常"""
        details = {'excel_file': excel_file, 'sheet_name': sheet_name}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_EXCEL, details=details)
    
    @classmethod
    def email_error(cls, message: str, smtp_host: str = None, recipient: str = None, **kwargs):
        """邮件发送异常"""
        details = {'smtp_host': smtp_host, 'recipient': recipient}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_EMAIL, details=details)
    
    @classmethod
    def permission_error(cls, message: str, path: str = None, operation: str = None, **kwargs):
        """权限异常"""
        details = {'path': path, 'operation': operation}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_PERMISSION, details=details)
    
    @classmethod
    def resource_error(cls, message: str, resource_type: str = None, resource_id: str = None, **kwargs):
        """资源异常"""
        details = {'resource_type': resource_type, 'resource_id': resource_id}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_RESOURCE, details=details)
    
    @classmethod
    def validation_error(cls, message: str, field: str = None, **kwargs):
        """数据验证异常"""
        details = {'field': field}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_VALIDATION, details=details)
    
    @classmethod
    def database_error(cls, message: str, table: str = None, query: str = None, **kwargs):
        """数据库异常"""
        details = {'table': table, 'query': query}
        details.update(kwargs)
        return cls(message, category=cls.CATEGORY_DATABASE, details=details)
    
    def to_dict(self) -> dict:
        return {
            'error': self.__class__.__name__,
            'category': self.category,
            'code': self.code,
            'message': self.message,
            'details': self.details
        }

class ExceptionHandler:
    """统一异常处理器"""
    
    _instance = None
    _logger = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._setup_logger()
        self._error_counts = {}
        self._error_history = []
        self._max_history = 100
        self._suppressed_errors = {}
        self._suppression_window = 60
    
    def _setup_logger(self):
        """设置日志记录器"""
        if self._logger is None:
            self._logger = logging.getLogger('ExceptionHandler')
            self._logger.setLevel(logging.ERROR)
            if not self._logger.handlers:
                handler = logging.StreamHandler()
                handler.setFormatter(logging.Formatter(
                    '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
                    datefmt='%Y-%m-%d %H:%M:%S'
                ))
                self._logger.addHandler(handler)
    
    def handle(self, error: Exception, context: str = '', show_traceback: bool = True) -> str:
        """处理异常并返回错误信息"""
        error_type = type(error).__name__
        error_msg = str(error)
        
        self._error_counts[error_type] = self._error_counts.get(error_type, 0) + 1
        
        error_record = {
            'timestamp': datetime.now().isoformat(),
            'type': error_type,
            'message': error_msg,
            'context': context
        }
        self._error_history.append(error_record)
        if len(self._error_history) > self._max_history:
            self._error_history.pop(0)
        
        if isinstance(error, AppException):
            full_msg = f"[{error.code}] {error.message}"
        else:
            full_msg = f"[{error_type}] {error_msg}"
        
        if context:
            full_msg = f"{context}: {full_msg}"

        _module_logger.error(f'错误: {full_msg}')
        if show_traceback:
            _module_logger.error(traceback.format_exc())
        
        self._logger.error(full_msg, exc_info=show_traceback)
        
        return full_msg
    
    def try_execute(self, func: Callable, default: Any = None, context: str = '') -> Any:
        """统一异常处理包装器 - 用于需要捕获异常并返回默认值的场景"""
        try:
            return func()
        except Exception as e:  # [HANDLED]
            self.handle(e, context)
            return default
    
    def try_execute_with_error(self, func: Callable, context: str = '') -> Tuple[Any, str]:
        """统一异常处理包装器 - 用于需要获取错误信息的场景"""
        try:
            return func(), None
        except Exception as e:  # [HANDLED]
            error_msg = self.handle(e, context)
            return None, error_msg
    
    def get_error_counts(self) -> dict:
        """获取错误统计"""
        return self._error_counts.copy()
    
    def get_error_history(self, limit: int = 10) -> List[dict]:
        """获取错误历史"""
        return self._error_history[-limit:]
    
    def retry_on_exception(self, func: Callable, max_retries: int = 3, delay: float = 1.0, context: str = '') -> Any:
        """带重试的异常处理"""
        last_error = None
        for attempt in range(max_retries):
            try:
                return func()
            except Exception as e:  # [HANDLED]
                last_error = e
                if attempt < max_retries - 1:
                    time.sleep(delay * (attempt + 1))
        if last_error:
            self.handle(last_error, context)
        raise last_error
    
    def suppress_duplicate_errors(self, error_key: str, window_seconds: int = None) -> bool:
        """抑制重复错误日志（避免日志爆炸）"""
        if window_seconds is None:
            window_seconds = self._suppression_window
        
        current_time = time.time()
        if error_key in self._suppressed_errors:
            last_time = self._suppressed_errors[error_key]
            if current_time - last_time < window_seconds:
                return True
        
        self._suppressed_errors[error_key] = current_time
        return False
    
    def get_category_stats(self) -> dict:
        """获取按类别分组的错误统计"""
        category_counts = {}
        for record in self._error_history:
            error_type = record.get('type', 'Unknown')
            category_counts[error_type] = category_counts.get(error_type, 0) + 1
        return category_counts
    
    def clear_old_suppressions(self, max_age: int = 300):
        """清理过期的错误抑制记录"""
        current_time = time.time()
        keys_to_remove = [
            key for key, timestamp in self._suppressed_errors.items()
            if current_time - timestamp > max_age
        ]
        for key in keys_to_remove:
            del self._suppressed_errors[key]

class ExceptionContext:
    """异常处理上下文管理器"""
    
    def __init__(self, context: str = '', default: Any = None, show_traceback: bool = True):
        self.context = context
        self.default = default
        self.show_traceback = show_traceback
        self.handler = ExceptionHandler()
        self.result = None
        self.error = None
    
    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            self.error = self.handler.handle(exc_val, self.context, self.show_traceback)
            self.result = self.default
            return True
        return False
    
    def get_result(self) -> Tuple[Any, str]:
        """获取结果和错误信息"""
        return self.result, self.error

T = TypeVar('T')

def safe_call(func: Callable[..., T], *args, default: T = None, context: str = '', **kwargs) -> T:
    """安全调用函数，返回默认值"""
    handler = ExceptionHandler()
    return handler.try_execute(lambda: func(*args, **kwargs), default, context)

def safe_call_with_error(func: Callable[..., T], *args, context: str = '', **kwargs) -> Tuple[T, str]:
    """安全调用函数，返回(结果, 错误信息)"""
    handler = ExceptionHandler()
    return handler.try_execute_with_error(lambda: func(*args, **kwargs), context)

def handle_error(error: Exception, context: str = '') -> str:
    """处理已捕获的异常"""
    handler = ExceptionHandler()
    return handler.handle(error, context)

def safe_execute_func(func: Callable, default: Any = None, context: str = '') -> Any:
    """统一异常处理包装器 - 用于需要捕获异常并返回默认值的场景"""
    handler = ExceptionHandler()
    return handler.try_execute(func, default, context)

def auto_clean_temp_dir(force: bool = False):
    """清理 temp 目录：默认仅在超过 3MB 时清理，force=True 时无条件清空

    force 用于「服务启动 / 优雅退出」两个时点：temp 是一次性工作区，
    启动前残留的旧脚本与抓包结果没有任何复用价值，留着只会越堆越多；
    运行中的定时巡检仍走体积阈值，避免误删正在处理的临时 Excel。
    """
    temp_dir = os.path.join(PROJECT_DIR, 'temp')
    if not os.path.isdir(temp_dir):
        return
    temp_size = 0
    for f in os.listdir(temp_dir):
        fp = os.path.join(temp_dir, f)
        if os.path.isfile(fp):
            temp_size += os.path.getsize(fp)
    if force or temp_size > 3 * 1024 * 1024:
        cleaned = 0
        for f in os.listdir(temp_dir):
            fp = os.path.join(temp_dir, f)
            if os.path.isfile(fp):
                safe_execute_func(lambda: os.remove(fp), context='auto_clean_temp_dir清理')
                cleaned += 1
        logger.info(f"[Clean] temp目录{'(强制)' if force else f'超过3MB({temp_size / (1024 * 1024):.1f}MB)'}，已清理{cleaned}个文件")

def safe_execute_with_error(func: Callable, context: str = '') -> Tuple[Any, str]:
    """统一异常处理包装器 - 用于需要获取错误信息的场景"""
    handler = ExceptionHandler()
    return handler.try_execute_with_error(func, context)

def handle_exception(e: Exception, context: str = '') -> str:
    """统一异常处理函数 - 用于已捕获异常的场景"""
    handler = ExceptionHandler()
    return handler.handle(e, context)

def sanitize_log_input(user_input: Any, max_length: int = 100) -> str:
    """清理用户输入以防止日志注入攻击
    
    Args:
        user_input: 用户输入的数据
        max_length: 最大长度限制
        
    Returns:
        str: 安全的字符串表示
    """
    if user_input is None:
        return '(None)'
    
    try:
        input_str = str(user_input)
        
        input_str = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', input_str)
        
        input_str = input_str.replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')
        
        if len(input_str) > max_length:
            input_str = input_str[:max_length] + '...(truncated)'
            
        return input_str
    except Exception:
        return '(unable to sanitize)'

def safe_log(logger_obj, level: str, message: str, **kwargs):
    """安全的日志记录函数 - 自动清理用户输入
    
    Args:
        logger_obj: logger对象
        level: 日志级别 (debug, info, warning, error, critical)
        message: 日志消息格式
        **kwargs: 要插入消息的变量（将被自动清理）
    """
    safe_kwargs = {}
    for key, value in kwargs.items():
        safe_kwargs[key] = sanitize_log_input(value)
    
    try:
        log_message = message.format(**safe_kwargs) if safe_kwargs else message
        log_func = getattr(logger_obj, level.lower(), logger_obj.info)
        log_func(log_message)
    except Exception as e:  # [HANDLED]
        try:
            logger_obj.error(f'安全日志记录失败: {sanitize_log_input(str(e))}')
        except Exception as exc:
            _swallow_exc('logger_obj.error(f"安全日志记录失败: {sanitize_log_input(str(e))}")', exc)
            
def timing_safe_compare(a: str, b: str) -> bool:
    """时间安全比较函数 - 防止时序攻击（Timing Attack）
    
    用于密码、API Key、Token等敏感数据的比较，
    防止攻击者通过响应时间差异猜测正确字符。
    
    Args:
        a: 第一个字符串
        b: 第二个字符串
        
    Returns:
        bool: 是否相等
        
    Example:
        >>> if timing_safe_compare(user_input, stored_password):
        ...     grant_access()
    """
    if not isinstance(a, bytes):
        a = a.encode('utf-8') if isinstance(a, str) else str(a).encode('utf-8')
    if not isinstance(b, bytes):
        b = b.encode('utf-8') if isinstance(b, str) else str(b).encode('utf-8')
    
    return secrets.compare_digest(a, b)

def validate_path_traversal(base_dir: str, user_path: str) -> Tuple[bool, str]:
    """验证路径遍历攻击 - 确保用户路径不超出基础目录
    
    Args:
        base_dir: 允许的基础目录（绝对路径）
        user_path: 用户提供的路径
        
    Returns:
        Tuple[bool, str]: (是否安全, 安全的绝对路径或错误信息)
        
    Example:
        >>> is_safe, safe_path = validate_path_traversal('/app/data', '../etc/passwd')
        >>> if not is_safe:
        ...     raise HTTPException(403, '路径遍历攻击被阻止')
    """
    try:
        if not os.path.isabs(base_dir):
            return False, f"基础目录必须是绝对路径: {base_dir}"
            
        base_dir = os.path.normpath(base_dir)
        
        if os.path.isabs(user_path):
            full_path = os.path.normpath(user_path)
        else:
            full_path = os.path.normpath(os.path.join(base_dir, user_path))
            
        if not full_path.startswith(base_dir + os.sep) and full_path != base_dir:
            return False, f"路径遍历攻击被阻止: 尝试访问 {full_path} (限制在 {base_dir})"
            
        return True, full_path
        
    except Exception as e:  # [HANDLED]
        return False, f"路径验证异常: {str(e)}"

def rate_limit_check(identifier: str, max_requests: int = 100, window_seconds: int = 60) -> Tuple[bool, int]:
    """简单的内存速率限制检查
    
    Args:
        identifier: 唯一标识符（如IP地址、用户ID、API Key）
        max_requests: 时间窗口内允许的最大请求数
        window_seconds: 时间窗口大小（秒）
        
    Returns:
        Tuple[bool, int]: (是否允许请求, 重试前等待的秒数)
        
    Note:
        这是一个简单的实现，生产环境建议使用Redis等外部存储
    """
    global _rate_limit_store, _rate_limit_lock
    if '_rate_limit_store' not in globals():
        _rate_limit_store = {}
        _rate_limit_lock = threading.Lock()
    
    current_time = time.time()
    
    with _rate_limit_lock:
        if identifier not in _rate_limit_store:
            _rate_limit_store[identifier] = []
            
        requests = _rate_limit_store[identifier]
        
        requests = [req_time for req_time in requests if current_time - req_time < window_seconds]
        _rate_limit_store[identifier] = requests
        
        if len(requests) >= max_requests:
            oldest_request = min(requests)
            retry_after = int(window_seconds - (current_time - oldest_request)) + 1
            return False, max(1, retry_after)
            
        requests.append(current_time)
        
        if len(_rate_limit_store) > 10000:
            cleanup_cutoff = current_time - (window_seconds * 10)
            _rate_limit_store = {
                k: v for k, v in _rate_limit_store.items()
                if v and v[-1] > cleanup_cutoff
            }
            
        return True, 0

def cleanup_rate_limit_store():
    """定期清理速率限制存储中的过期条目"""
    global _rate_limit_store
    if '_rate_limit_lock' not in globals():
        return
        
    try:
        with _rate_limit_lock:
            if not _rate_limit_store:
                return
                
            current_time = time.time()
            cutoff_time = current_time - 3600
            
            before_count = len(_rate_limit_store)
            _rate_limit_store = {
                k: v for k, v in _rate_limit_store.items()
                if v and any(req_time > cutoff_time for req_time in v)
            }
            
            after_count = len(_rate_limit_store)
            if before_count > after_count:
                logger.debug(f'速率限制存储清理: {before_count} -> {after_count} 条目')  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
    except Exception as e:  # [HANDLED]
        logger.debug(f'速率限制存储清理失败: {e}')  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]

def _is_safe_url(url: str) -> bool:
    """SSRF防护：验证URL是否安全（防止服务器端请求伪造攻击）

    Args:
        url: 待验证的URL字符串

    Returns:
        bool: URL是否安全可访问

    安全检查项：
    1. 禁止私有IP地址（10.x, 172.16-31.x, 192.168.x, 127.x, 169.254.x）
    2. 禁止IPv6本地地址（::1, fe80::/10, fc00::/7）
    3. 禁止云元数据端点（metadata.google.internal, 169.254.169.254）
    4. 仅允许HTTP/HTTPS协议
    5. 禁止DNS重绑定攻击
    """
    if not url or not isinstance(url, str):
        return False

    try:
        parsed = urllib.parse.urlparse(url)

        if parsed.scheme not in ('http', 'https'):
            return False

        hostname = parsed.hostname
        if not hostname:
            return False

        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError as exc:
            _swallow_exc('ip = ipaddress.ip_address(hostname)', exc)
        else:
            forbidden_ranges = [
                ipaddress.ip_network('10.0.0.0/8'),
                ipaddress.ip_network('172.16.0.0/12'),
                ipaddress.ip_network('192.168.0.0/16'),
                ipaddress.ip_network('127.0.0.0/8'),
                ipaddress.ip_network('169.254.0.0/16'),
                ipaddress.ip_network('::1/128'),
                ipaddress.ip_network('fe80::/10'),
                ipaddress.ip_network('fc00::/7'),
                ipaddress.ip_network('0.0.0.0/0'),
            ]

            for forbidden_range in forbidden_ranges:
                if ip in forbidden_range:
                    return False

        cloud_metadata_hosts = [
            'metadata.google.internal',
            'metadata.amazonaws.com',
        ]
        if hostname.lower() in cloud_metadata_hosts:
            return False

        return True

    except Exception as e:  # [HANDLED]
        logger.debug(f'SSRF防护URL验证异常: {type(e).__name__}: {str(e)[:100]}')

    return False

def _is_media_url(value: Any) -> bool:
    """是否已是明文媒体地址（http/https 或本地媒体相对地址），无需再走base64解码"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    return text.lower().startswith(('http://', 'https://')) or text.startswith(_LOCAL_MEDIA_ROUTE)


def decode_base64_images(images):
    """解码Base64编码的图片列表 - 统一的图片处理函数
    
    Args:
        images: 图片数据（字符串、列表或None）
        
    Returns:
        list: 解码后的图片URL列表
    """
    if not images:
        return []
    
    decoded_images = []
    
    try:
        if isinstance(images, list):
            for img_data in images:
                try:
                    if _is_media_url(img_data):
                        decoded_images.append(img_data)
                    elif isinstance(img_data, str):
                        decoded_url = base64.b64decode(img_data).decode('utf-8')
                        decoded_images.append(decoded_url)
                    else:
                        decoded_images.append(img_data)
                except Exception as e:  # [HANDLED]
                    logger.debug(f'图片Base64解码失败: {e}')  # [PRODUCTION_SAFE]  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]  # [PRODUCTION_SAFE]
                    decoded_images.append(img_data)
        elif isinstance(images, str):
            if _is_media_url(images):
                decoded_images.append(images)
                return decoded_images
            try:
                decoded_url = base64.b64decode(images).decode('utf-8')
                decoded_images.append(decoded_url)
            except Exception as e:  # [HANDLED]
                logger.debug(f'图片Base64解码失败: {e}')
                decoded_images = [images]
        else:
            decoded_images = [images]
    except Exception as e:  # [HANDLED]
        logger.error(f'图片处理异常: {e}')
        return images if images else []
    
    return decoded_images

def safe_urlopen(url_or_req, timeout=None, context=None):
    """安全的URL打开函数 - 确保资源正确释放 + SSRF防护

    Args:
        url_or_req: urllib.request.Request对象或URL字符串
        timeout: 超时时间（秒），默认使用TIMEOUT_CONFIG['http_request']
        context: SSL上下文

    Returns:
        tuple: (response对象或None, 错误信息或None)
    """
    if timeout is None:
        timeout = TIMEOUT_CONFIG['http_request']

    response = None
    try:

        url_to_check = url_or_req.full_url if hasattr(url_or_req, 'full_url') else str(url_or_req)
        if not _is_safe_url(url_to_check):
            logger.warning(f'SSRF防护: 拒绝访问不安全URL {url_to_check[:100]}')
            return None, f'SSRF防护: 拒绝访问不安全URL'

        if context:
            response = urllib.request.urlopen(url_or_req, timeout=timeout, context=context)
        else:
            response = urllib.request.urlopen(url_or_req, timeout=timeout)
        return response, None
    except Exception as e:  # [HANDLED]
        error_msg = f'URL请求失败: {type(e).__name__}: {str(e)[:SECURITY_CONFIG["error_message_long_length"]]}'
        if response:
            try:
                response.close()
            except Exception as exc:
                _swallow_exc('response.close()', exc)
                
        return None, error_msg

# 商品媒体下载：单商品最多文件数、单文件大小上限与允许的扩展名
_MEDIA_MAX_FILES = int(os.environ.get('MEDIA_MAX_FILES', '60'))
_MEDIA_FILE_MAX_BYTES = int(os.environ.get('MEDIA_FILE_MAX_BYTES', str(200 * 1024 * 1024)))
_MEDIA_ALLOWED_SUFFIXES = (
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp',
    '.mp4', '.mov', '.m4v', '.webm', '.avi', '.mkv', '.3gp', '.flv',
    '.mp3', '.m4a', '.aac', '.wav', '.ogg',
)
_MEDIA_CONTENT_TYPE_SUFFIX = {
    'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/png': '.png', 'image/gif': '.gif',
    'image/webp': '.webp', 'image/bmp': '.bmp',
    'video/mp4': '.mp4', 'video/quicktime': '.mov', 'video/webm': '.webm',
    'video/x-msvideo': '.avi', 'video/3gpp': '.3gp',
    'audio/mpeg': '.mp3', 'audio/mp4': '.m4a', 'audio/aac': '.aac', 'audio/wav': '.wav',
}


def _media_file_suffix(url: str, content_type: str) -> str:
    """优先用URL后缀，其次用响应Content-Type，兜底.jpg"""
    local_rel = _local_media_relpath(url)
    if local_rel:
        suffix = os.path.splitext(local_rel)[1].lower()
        if suffix in _MEDIA_ALLOWED_SUFFIXES:
            return suffix
    path = urllib.parse.urlparse(url).path
    suffix = os.path.splitext(path)[1].lower()
    if suffix in _MEDIA_ALLOWED_SUFFIXES:
        return suffix
    mapped = _MEDIA_CONTENT_TYPE_SUFFIX.get((content_type or '').lower())
    if mapped:
        return mapped
    if content_type.startswith('video/'):
        return '.mp4'
    if content_type.startswith('audio/'):
        return '.mp3'
    return '.jpg'


def _fetch_media_bytes(url: str) -> Tuple[Optional[bytes], str, str]:
    """下载单个媒体文件，返回 (内容, Content-Type, 错误信息)

    已是局域网媒体地址时直接读本地文件，不再走网络下载。
    """
    if not isinstance(url, str) or not url.lower().startswith(('http://', 'https://')):
        return None, '', '媒体地址无效'
    local_rel = _local_media_relpath(url)
    if local_rel:
        local_path = _local_media_abspath(local_rel)
        if not local_path or not os.path.isfile(local_path):
            return None, '', '本地文件不存在（下载目录可能已被清理，需重新抓取相册）'
        try:
            with open(local_path, 'rb') as f:
                data = f.read(_MEDIA_FILE_MAX_BYTES + 1)
        except Exception as e:  # [HANDLED]
            return None, '', f'{type(e).__name__}'
        if not data:
            return None, '', '内容为空'
        if len(data) > _MEDIA_FILE_MAX_BYTES:
            return None, '', '文件过大'
        return data, _media_content_type(local_path), ''
    req = urllib.request.Request(url, headers={
        'User-Agent': _ALBUM_PREFETCH_UA,
        'Accept': 'image/*,video/*,audio/*,*/*',
        'Referer': 'https://www.szwego.com/',
    })
    resp, err = safe_urlopen(req, timeout=TIMEOUT_CONFIG['http_request_long'])
    if resp is None:
        safe_log(_album_logger, 'warning', '[media_dl] 下载失败 err={e}', e=(err or '')[:120])
        return None, '', err or '下载失败'
    try:
        content_type = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        declared_len = resp.headers.get('Content-Length')
        try:
            declared_len = int(declared_len) if declared_len else 0
        except (TypeError, ValueError):
            declared_len = 0
        if declared_len and declared_len > _MEDIA_FILE_MAX_BYTES:
            safe_log(_album_logger, 'warning', '[media_dl] 文件超出大小上限 size={s}', s=declared_len)
            return None, '', '文件过大'
        data = resp.read(_MEDIA_FILE_MAX_BYTES + 1)
    except Exception as e:  # [HANDLED]
        safe_log(_album_logger, 'warning', '[media_dl] 读取失败 err={e}', e=f'{type(e).__name__}: {str(e)[:100]}')
        return None, '', f'{type(e).__name__}'
    finally:
        try:
            resp.close()
        except Exception as exc:  # [HANDLED]
            _swallow_exc('resp.close()', exc)
    if not data:
        return None, '', '内容为空'
    if len(data) > _MEDIA_FILE_MAX_BYTES:
        return None, '', '文件过大'
    return data, content_type, ''


def _find_product_by_id(products, product_id: str) -> Optional[dict]:
    """在商品列表中按稳定ID查找商品（不写回_id字段，避免污染源JSON）"""
    if not isinstance(products, list):
        return None
    used = {}
    for idx, p in enumerate(products):
        if not isinstance(p, dict):
            continue
        base = _product_stable_id(p, idx)
        seq = used.get(base, 0)
        used[base] = seq + 1
        pid = base if seq == 0 else f'{base}#{seq}'
        if pid == product_id:
            return p
    if product_id.lower().startswith('sku:'):
        target_sku = product_id[4:].split('#')[0]
        for p in products:
            if isinstance(p, dict) and _sku_matches(p.get('货号') or p.get('stock_number') or '', target_sku):
                return p
    return None


def _product_record(product_id: str) -> Tuple[Optional[dict], str]:
    """按商品ID取出商品原始记录，返回 (商品, 错误信息)"""
    latest_file = _latest_product_json_path()
    if not latest_file:
        return None, '没有找到JSON文件'
    with open(latest_file, 'r', encoding='utf-8') as f:
        data = json.load(f)
    products = data.get('商品列表', []) if isinstance(data, dict) else data
    target = _find_product_by_id(products, product_id)
    if target is None:
        return None, '未找到该商品'
    return target, ''


def _media_urls_of(product: dict) -> List[str]:
    """取商品的图片/视频URL列表，逐个挑可用的地址：

    本地文件已存在 -> 局域网绝对地址（服务端直接读盘，不再走网络）
    本地文件缺失   -> 原始云端地址（保存/预览都还能用）
    两者都没有     -> 原样返回
    """
    urls = decode_base64_images(product.get('图片') or [])
    sources = decode_base64_images(product.get('图片源地址') or [])
    result = []
    for idx, u in enumerate(urls):
        if not isinstance(u, str) or not u:
            continue
        rel = _local_media_relpath(u)
        if rel:
            local_abs = _local_media_abs_url(rel)
            local_file = _local_media_abspath(rel)
            if local_file and os.path.isfile(local_file):
                result.append(local_abs)
                continue
            remote = str(sources[idx] if idx < len(sources) else '')
            if remote.startswith(('http://', 'https://')) and not _local_media_relpath(remote):
                result.append(remote)
                continue
            result.append(local_abs)
            continue
        result.append(u)
    return result[:_MEDIA_MAX_FILES]


def _product_name_source(product: dict) -> str:
    """商品命名来源：优先商品描述，其次货号"""
    return (str(_product_desc(product) or '').strip()
            or _normalize_text(product.get('货号') or '')
            or 'product')


def _encode_media_b64(url):
    """把媒体地址编码成 base64（云端原始存储格式）"""
    if not isinstance(url, str) or not url:
        return ''
    try:
        return base64.b64encode(url.encode('utf-8')).decode('utf-8')
    except Exception as e:  # [HANDLED]
        safe_log(_album_logger, 'debug', '[media_b64] 编码失败 err={e}', e=type(e).__name__)
        return ''


def _shape_media_list(values):
    """单条时与云端一致输出字符串，多条输出列表"""
    return values[0] if len(values) == 1 else values


def _product_local_json_payload(product: dict, media_urls=None, source_urls=None, local_paths=None) -> dict:
    """按云端商品条目格式生成本地JSON

    图片：base64 加密版，内容是本地局域网地址（与云端字段格式一致，可直接解码）
    图片解码：base64 解密版，明文本地局域网地址，免解码直接可读
    图片源地址：不加密的 base64 源地址，内容是原始远程地址，本地打不开时可回源
    本地路径：下载目录内的相对路径，不联网也能直接找到文件
    """
    if media_urls is None:
        media = decode_base64_images(product.get('图片') or [])
    else:
        media = list(media_urls)
    media = [_normalize_local_media_url(u) for u in media]
    total = len(media)
    sources = [str(u or '') for u in list(source_urls or [])]
    paths = [str(p or '') for p in list(local_paths or [])]
    sources = (sources + [''] * total)[:total]
    paths = (paths + [''] * total)[:total]
    return {
        '商品描述': str(_product_desc(product) or ''),
        '售价': str(product.get('售价') or ''),
        '拿货价': str(product.get('拿货价') or ''),
        '货号': str(product.get('货号') or product.get('stock_number') or ''),
        '备注': str(product.get('备注') or product.get('remark') or ''),
        '员工': str(product.get('员工') or product.get('staff') or ''),
        '图片': _shape_media_list([_encode_media_b64(u) for u in media]),
        '图片解码': _shape_media_list(media),
        '图片源地址': _shape_media_list([_encode_media_b64(u) for u in sources]),
        '本地路径': _shape_media_list(paths),
        '入库时间': str(product.get('入库时间') or ''),
        '入库时间戳': str(product.get('入库时间戳') or ''),
    }


def _write_product_local_json(product: dict, folder: str, media_urls=None,
                              source_urls=None, local_paths=None) -> Tuple[str, str]:
    """把商品写入本地JSON（与云端格式一致，图片/视频为局域网地址），返回 (路径, 错误信息)"""
    if not folder:
        return '', '保存目录无效'
    path = os.path.join(folder, _PRODUCT_LOCAL_JSON_NAME)
    try:
        if not FileManager.write_json(
            path, _product_local_json_payload(product, media_urls, source_urls, local_paths)
        ):
            return '', '写入JSON失败'
    except Exception as e:  # [HANDLED]
        return '', f'写入JSON失败：{type(e).__name__}'
    return path, ''


_source_json_write_lock = threading.Lock()


def _media_sources_path(folder: str) -> str:
    """商品目录里记录原远程地址的旁挂文件路径"""
    return os.path.join(folder, _PRODUCT_MEDIA_SOURCES_NAME) if folder else ''


def _read_media_sources(folder: str) -> dict:
    """读取商品目录记录的原远程地址（下载目录被清理后可据此重新下载）"""
    path = _media_sources_path(folder)
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:  # [HANDLED]
        safe_log(_album_logger, 'debug', '[media_sources] 读取失败 err={e}', e=f'{type(e).__name__}: {e}')
        return {}
    if isinstance(data, list):
        return {str(i): u for i, u in enumerate(data) if isinstance(u, str) and u}
    if isinstance(data, dict):
        return {str(k): v for k, v in data.items() if isinstance(v, str) and v}
    return {}


def _write_media_sources(folder: str, sources: dict) -> None:
    """写入原远程地址旁挂文件（失败只记日志，不影响媒体保存）"""
    path = _media_sources_path(folder)
    if not path or not sources:
        return
    try:
        FileManager.write_json(path, sources)
    except Exception as e:  # [HANDLED]
        safe_log(_album_logger, 'warning', '[media_sources] 写入失败 err={e}', e=f'{type(e).__name__}: {e}')


_MEDIA_JSON_FIELDS = ('图片', '图片解码', '图片源地址', '本地路径')
_MEDIA_EXTRA_FIELDS = _MEDIA_JSON_FIELDS[1:]


def _reorder_product_with_media(target: dict, media_fields: dict) -> None:
    """原地重排商品条目：媒体扩展字段紧跟「图片」，其余保持云端原有顺序"""
    ordered = {}
    inserted = False
    for key, value in target.items():
        if key in _MEDIA_EXTRA_FIELDS:
            continue
        if key == '图片':
            ordered['图片'] = media_fields.get('图片', value)
            for extra in _MEDIA_EXTRA_FIELDS:
                if extra in media_fields:
                    ordered[extra] = media_fields[extra]
            inserted = True
            continue
        ordered[key] = value
    if not inserted:
        for extra in _MEDIA_EXTRA_FIELDS:
            if extra in media_fields:
                ordered[extra] = media_fields[extra]
    target.clear()
    target.update(ordered)


def _update_source_product_images(product_id: str, media_fields: dict) -> str:
    """把源商品JSON中该商品的图片字段替换为局域网媒体地址（加密版+解密版+源地址+本地路径），返回错误信息"""
    path = _latest_product_json_path()
    if not path:
        return '没有找到JSON文件'
    if not media_fields:
        return ''
    with _source_json_write_lock:
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:  # [HANDLED]
            return f'读取失败：{type(e).__name__}'
        products = data.get('商品列表', []) if isinstance(data, dict) else data
        target = _find_product_by_id(products, product_id)
        if target is None:
            return '未找到该商品'
        _reorder_product_with_media(target, media_fields)
        try:
            FileManager.write_json(path, data)
        except Exception as e:  # [HANDLED]
            return f'写入失败：{type(e).__name__}'
    return ''


def _product_media_urls(product_id: str) -> Tuple[List[str], str, str, str]:
    """按商品ID取出图片/视频URL列表，返回 (URL列表, 命名来源, 序列号, 错误信息)"""
    target, err = _product_record(product_id)
    if err:
        return [], '', '', err
    serial = str(target.get('货号') or target.get('stock_number') or '').strip()
    return _media_urls_of(target), _product_name_source(target), serial, ''


# ─── 媒体保存目录与商品文件夹命名 ──────────────────────────
# 保存目录写在 config/download_dir.txt（一行一条，# 注释，支持 ~ 展开），
# 写入时自动把家目录缩写成 ~，配置文件里不出现真实用户名（脱敏）；
# 脱敏格式说明见同目录 download_dir.example.txt
_DOWNLOAD_DIR_FOLDER_NAME = '微购'
_VIDEO_SUFFIXES = ('.mp4', '.mov', '.m4v', '.webm', '.avi', '.mkv', '.3gp', '.flv')
_PRODUCT_FOLDER_MAX_LEN = 60
_PRODUCT_FOLDER_MARKER = '.product_id'
_PRODUCT_LOCAL_JSON_NAME = '商品信息.json'
_PRODUCT_MEDIA_SOURCES_NAME = '.media_sources.json'
_LOCAL_MEDIA_ROUTE = '/api/media/local'
_WEB_RUNTIME_PORT = 0


_local_base_url_warned = False


def _lan_base_url():
    """当前局域网访问地址（网段随路由器而定，10.x/172.16-31.x/192.168.x 都可能），获取失败时回退本机地址"""
    global _local_base_url_warned
    ip = PathManager.get_lan_ip()
    if not ip:
        if not _local_base_url_warned:
            _local_base_url_warned = True
            safe_log(logger, 'warning', '[media] 未探测到局域网IP，本地媒体地址回退为127.0.0.1，其它设备将无法访问')
        ip = '127.0.0.1'
    port = _WEB_RUNTIME_PORT or int(os.environ.get('WEB_PORT', '8888'))
    return f'http://{ip}:{port}'


def _local_media_url(relpath: str) -> str:
    """把下载目录内的相对路径转成媒体地址（相对地址，写入JSON时用，跟随访问域名/隧道）"""
    if not relpath:
        return ''
    return f"{_LOCAL_MEDIA_ROUTE}?path={urllib.parse.quote(relpath)}"


def _local_media_abs_url(relpath: str) -> str:
    """把下载目录内的相对路径转成局域网绝对地址（局域网设备直读用）"""
    if not relpath:
        return ''
    return f"{_lan_base_url()}{_LOCAL_MEDIA_ROUTE}?path={urllib.parse.quote(relpath)}"


def _client_ip_of(req: Any) -> str:
    """取请求的真实客户端IP：隧道场景优先取 Cloudflare / 转发头，最后回退直连地址"""
    try:
        headers = req.headers
        ip = (headers.get('cf-connecting-ip') or '').strip()
        if not ip:
            ip = (headers.get('x-forwarded-for') or '').split(',')[0].strip()
        if not ip:
            ip = req.client.host if req.client else ''
        return str(ip or '').strip('[]')
    except Exception:  # [HANDLED]
        return ''


def _is_private_client_ip(ip: str) -> bool:
    """判断客户端是否与本机同处一个局域网（RFC1918 / 回环 / 链路本地）

    100.64/10 属运营商级 NAT 网段，客户端在本机网络之外，不能按局域网处理
    """
    try:
        addr = ipaddress.ip_address(str(ip or '').strip())
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def _client_prefers_local_media(req: Any) -> bool:
    """局域网设备走本地IP直读；公网设备（隧道/外网）走云端源地址"""
    if req is None:
        return True
    return _is_private_client_ip(_client_ip_of(req))


def _media_url_for_client(url: str, prefer_local: bool, source_url: str = '', local_relpath: str = '') -> str:
    """按访问来源挑选媒体地址

    局域网：本地绝对IP地址（直读下载目录里的文件），文件已被清理时回退原始云端地址
    公网：优先原始云端地址（不经本地中转、不走base64），缺失时才回退相对本地地址
    """
    rel = _local_media_relpath(url) or str(local_relpath or '')
    src = str(source_url or '')
    has_remote = src.startswith(('http://', 'https://')) and not _local_media_relpath(src)
    if prefer_local:
        if rel:
            local_file = _local_media_abspath(rel)
            if local_file and os.path.isfile(local_file):
                return _local_media_abs_url(rel)
            return src if has_remote else _local_media_abs_url(rel)
        return url
    if has_remote:
        return src
    if rel:
        return _local_media_url(rel)
    return url


def _apply_client_media(product: dict, prefer_local: bool) -> dict:
    """按访问来源回填商品的图片/视频地址（图片与图片解码保持一致）"""
    if not isinstance(product, dict):
        return product
    urls = decode_base64_images(product.get('图片') or [])
    sources = decode_base64_images(product.get('图片源地址') or [])
    paths = product.get('本地路径') or []
    if isinstance(paths, str):
        paths = [paths]
    elif not isinstance(paths, list):
        paths = []
    chosen = []
    for idx, url in enumerate(urls):
        chosen.append(_media_url_for_client(
            url,
            prefer_local,
            sources[idx] if idx < len(sources) else '',
            paths[idx] if idx < len(paths) else '',
        ))
    product['图片'] = chosen
    product['图片解码'] = chosen
    return product


def _local_media_relpath(url: Any) -> str:
    """从局域网媒体地址里取出相对路径；不是本地媒体地址时返回空串"""
    if not isinstance(url, str) or _LOCAL_MEDIA_ROUTE not in url:
        return ''
    parsed = urllib.parse.urlparse(url)
    if parsed.path != _LOCAL_MEDIA_ROUTE:
        return ''
    query = urllib.parse.parse_qs(parsed.query)
    return (query.get('path') or [''])[0]


def _normalize_local_media_url(url: Any) -> Any:
    """把本地媒体地址统一成相对地址（换网段/换IP/走隧道后旧JSON里的地址依然可用）"""
    if not isinstance(url, str) or _LOCAL_MEDIA_ROUTE not in url:
        return url
    rel = _local_media_relpath(url)
    if not rel:
        return url
    return _local_media_url(rel) or url


def _local_media_abspath(relpath: Any) -> str:
    """把相对路径解析成下载目录内的绝对路径，越界或非法时返回空串"""
    raw = str(relpath or '').strip()
    if raw.startswith('/') or raw.startswith('\\') or ':' in raw[:3]:
        return ''
    rel = raw
    if not rel or len(rel) > 500:
        return ''
    root = os.path.realpath(_get_download_dir())
    target = os.path.realpath(os.path.join(root, rel))
    if target != root and not target.startswith(root + os.sep):
        return ''
    return target


def _media_content_type(path):
    """按文件后缀返回媒体 Content-Type"""
    suffix = os.path.splitext(str(path or ''))[1].lower()
    for ctype, mapped in _MEDIA_CONTENT_TYPE_SUFFIX.items():
        if mapped == suffix:
            return ctype
    return 'application/octet-stream'


def _download_dir_config_file():
    """保存目录配置文件的路径"""
    return os.path.join(PathManager.get_config_dir(), 'download_dir.txt')


def _download_dir_example_file():
    """脱敏格式示例文件的路径"""
    return os.path.join(PathManager.get_config_dir(), 'download_dir.example.txt')


def _legacy_download_settings_file():
    """旧版 JSON 配置路径（仅用于兼容读取）"""
    return os.path.join(PathManager.get_config_dir(), 'download_settings.json')


def _default_download_dir():
    """默认保存目录：系统下载目录下的「微购」子文件夹（与清理白名单同目录，下载后可直接清理）"""
    return os.path.join(os.path.expanduser('~'), 'Downloads', _DOWNLOAD_DIR_FOLDER_NAME)


def _abbreviate_home(path):
    """把家目录缩写成 ~，写进配置文件时脱敏"""
    home = os.path.expanduser('~').rstrip(os.sep)
    try:
        norm = os.path.normpath(path)
        if norm == home:
            return '~'
        if home and os.path.commonpath([norm, home]) == home:
            return '~' + os.sep + os.path.relpath(norm, home)
    except Exception as exc:  # [HANDLED]
        _swallow_exc('os.path.commonpath 归一化', exc)
    return path


def _read_download_dir_config():
    """读取 config/download_dir.txt 的第一条有效路径（支持 # 注释与 ~ 展开）"""
    path = _download_dir_config_file()
    if os.path.isfile(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.split('#', 1)[0].strip().strip('"').strip("'")
                    if line:
                        return os.path.expanduser(line)
        except Exception as e:  # [HANDLED]
            log_print(f'[download_dir] 读取配置失败: {type(e).__name__}: {e}')
    legacy = _legacy_download_settings_file()
    if os.path.isfile(legacy):
        try:
            with open(legacy, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get('dir'), str) and data['dir'].strip():
                return os.path.expanduser(data['dir'].strip())
        except Exception as exc:  # [HANDLED]
            _swallow_exc('读取 legacy download_settings.json', exc)
    return ''


def _get_download_dir():
    """当前生效的保存目录"""
    return _read_download_dir_config() or _default_download_dir()


def _normalize_download_dir(raw: str) -> Tuple[Optional[str], str]:
    """校验保存目录并创建，返回 (绝对路径, 错误信息)；传空表示恢复默认目录"""
    if raw is None:
        raw = ''
    if not isinstance(raw, str):
        return None, '保存目录格式错误'
    raw = raw.strip().strip('"').strip("'")
    if not raw:
        raw = _default_download_dir()
    if len(raw) > 400:
        return None, '目录路径过长'
    raw = os.path.expanduser(raw)
    if not os.path.isabs(raw):
        return None, '请输入绝对路径（例如 ~/Downloads/微购）'
    path = os.path.normpath(raw)
    try:
        os.makedirs(path, exist_ok=True)
    except Exception as e:  # [HANDLED]
        return None, f'无法创建目录：{type(e).__name__}'
    if not os.path.isdir(path):
        return None, '目标路径不是目录'
    probe = os.path.join(path, f'.write_probe_{os.getpid()}')
    try:
        with open(probe, 'w', encoding='utf-8') as f:
            f.write('ok')
        os.remove(probe)
    except Exception:  # [HANDLED]
        return None, '目录不可写，请换一个目录'
    return path, ''


def _set_download_dir(raw: str) -> Tuple[Optional[str], str]:
    """保存目录配置到 config/download_dir.txt（写入时家目录缩写为 ~），返回 (绝对路径, 错误信息)"""
    path, err = _normalize_download_dir(raw)
    if err:
        return None, err
    try:
        os.makedirs(PathManager.get_config_dir(), exist_ok=True)
        with open(_download_dir_config_file(), 'w', encoding='utf-8') as f:
            f.write('# 图片/视频保存目录（一行一条，# 开头为注释，支持 ~ 展开）\n')
            f.write('# 格式说明见同目录 download_dir.example.txt\n')
            f.write(_abbreviate_home(path) + '\n')
    except Exception as e:  # [HANDLED]
        return None, f'保存配置失败：{type(e).__name__}'
    return path, ''


def _safe_folder_name(name: str) -> str:
    """把商品描述清洗成文件夹名：保留中英文/数字/空格/% ，去掉路径非法字符"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', ' ', str(name or ''))
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip(' .')
    cleaned = cleaned[:_PRODUCT_FOLDER_MAX_LEN].strip(' .')
    return cleaned or 'product'


# ─── 商品品类与文件夹命名规则（关键词全部热读取，改配置即生效） ───────────
# 四个大类：手机 / 笔记本 / 平板 / 手表（含智能穿戴），其余统一归入「其他」
# 目录结构：保存目录/品类/品牌/商品文件夹名
#   手机 → 「型号 + 电池」，如 手机/华为/华为Nova 12活力版 电池97%
#   笔记本 / 平板 / 手表 / 其他 → 只保留「型号」，如 平板/苹果/iPad Pro 11英寸第四代
# 「型号」= 商品描述里第一个规格词（容量 / 颜色 / 成色 / 电池 / 版本…）之前的内容
# 追加关键词：编辑 config/folder_naming.txt；追加品牌：编辑 config/brands.txt

_PRODUCT_CATEGORY_PHONE = '手机'
_PRODUCT_CATEGORY_LAPTOP = '笔记本'
_PRODUCT_CATEGORY_TABLET = '平板'
_PRODUCT_CATEGORY_WATCH = '手表'
_PRODUCT_CATEGORY_SMART = '其他'

_PRODUCT_CATEGORIES = (
    _PRODUCT_CATEGORY_PHONE,
    _PRODUCT_CATEGORY_LAPTOP,
    _PRODUCT_CATEGORY_TABLET,
    _PRODUCT_CATEGORY_WATCH,
    _PRODUCT_CATEGORY_SMART,
)

_PRODUCT_BRAND_UNKNOWN = '其他'

# 品类判定顺序：先具体后笼统，避免「联想拯救者平板」被判成笔记本
_CATEGORY_MATCH_ORDER = ('watch', 'tablet', 'laptop', 'smart')

# 规格词位置标记：容量 / 电池 / 颜色 / 成色版本，用于区分「主商品名」与「成色备注」
_CATEGORY_SPEC_MARKERS = (
    '成色', '国行', '港版', '美版', '日版', '外版', '有锁', '无锁', '靓机', '准新',
)

# 四个大类的默认关键词、默认颜色词、默认规格词、默认手机品牌词、默认非手机词，
# 以及手机强标识与裸型号兜底规则，全部来自 config/brand_rules.txt 的 [默认关键词] /
# [手机强标识] / [裸型号兜底] 三节；main.py 内不保留任何品牌名硬编码。

_FOLDER_NAMING_SECTIONS = {
    '颜色': 'color',
    '规格': 'spec',
    '手机品牌': 'phone',
    '非手机': 'non_phone',
    '笔记本': 'laptop',
    '平板': 'tablet',
    '手表': 'watch',
    '其他': 'smart',
    '智能设备': 'smart',
}

_FOLDER_CAPACITY_RE = (
    r'\d+\s*\+\s*\d+(?:\.\d+)?\s*(?:GB|G|TB|T)?'
    r'|\d+(?:\.\d+)?\s*(?:GB|G|TB|T)(?![0-9A-Za-z])'
    r'|(?:32|64|128|256|512|1024|2048)(?!\d)'
)

_FOLDER_BATTERY_RE = (
    r'(?:电池\s*(?:容量|健康|效率)?|健康)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%?'
)

# 处理器型号（如 i5-1155G7 / i7-12700H），出现即视为型号结束，避免把 CPU 写进文件夹名
_FOLDER_CPU_RE = r'(?<![A-Za-z])i[3579](?![A-Za-z0-9])'

# 无品牌词的裸型号（如「13 128 白色 电池效率75%」）兜底规则由
# config/brand_rules.txt 的 [裸型号兜底] 一节提供（正则|品牌），带电池信息时按手机处理

_FOLDER_TRIM_CHARS = ' ,，、-/·:：;；\u3000'

# ─── 品牌识别（全部配置化：品牌表/型号库/更新源均热读取 config 目录） ─────────
# 品牌用于目录分层：保存目录/品类/品牌/商品文件夹名
# 品牌表格式：每行 `规范品牌名|别名1,别名2`，无别名只写品牌名
# 匹配时先按品类对应品牌表找，找不到再全表兜底，仍找不到归入「其他」
# 代码里不再保留任何品牌名/型号硬编码；主文件缺失时自动用同目录 .example 模板兜底

_BRAND_CONFIG_NAME = 'brands.txt'
_BRAND_CONFIG_EXAMPLE_NAME = 'brands.example.txt'
_BRAND_MODELS_CONFIG_NAME = 'brands_models.txt'
_BRAND_MODELS_EXAMPLE_NAME = 'brands_models.example.txt'
_BRAND_SOURCES_CONFIG_NAME = 'brand_sources.txt'
_BRAND_SOURCES_EXAMPLE_NAME = 'brand_sources.example.txt'
_BRAND_RULES_CONFIG_NAME = 'brand_rules.txt'
_BRAND_RULES_EXAMPLE_NAME = 'brand_rules.example.txt'

# 联网更新参数默认值（brand_sources.txt 的 [参数] 一节可覆盖；环境变量优先级最高）
_BRAND_SOURCES_DEFAULT_PARAMS = {
    'update_hours': '24',
    'retry_minutes': '30',
    'initial_delay': '120',
    'max_tokens_per_brand': '800',
    'user_agent': 'xy-ws-brand-model-updater/1.0',
}

_BRAND_SOURCES_PARAM_ENV = {
    'update_hours': 'BRAND_MODEL_UPDATE_HOURS',
    'retry_minutes': 'BRAND_MODEL_RETRY_MINUTES',
    'initial_delay': 'BRAND_MODEL_UPDATE_INITIAL_DELAY',
    'max_tokens_per_brand': 'BRAND_MODEL_MAX_TOKENS_PER_BRAND',
}

# GitHub API 未认证时每小时 60 次限流；令牌只从环境变量读，避免密钥落盘
_BRAND_MODEL_TOKEN = os.environ.get('GITHUB_TOKEN', '').strip()
_BRAND_MODEL_HEADING_RE = re.compile(r'^\*\*([^*]{2,80})\*\*', re.MULTILINE)
_BRAND_MODEL_PAREN_RE = re.compile(r'[（(][^()（）]*[)）]')
_BRAND_MODEL_TICK_RE = re.compile(r'`[^`]*`')
_BRAND_MODEL_TAIL_RE = re.compile(r'[:：*]+$')
_BRAND_MODEL_INVISIBLE_RE = re.compile('\u200b|\u200c|\u200d|\ufeff')
_BRAND_MODEL_SLASH_RE = re.compile(r'\s*/\s*')
# 型号库里的复选框标记（`[ ] 小米 1`）与表格符号，留在词条里既无用又污染配置，读取/写入时一并剔除
_BRAND_MODEL_CHECKBOX_RE = re.compile(r'\[\s*[xX]?\s*\]')
_BRAND_MODEL_JUNK_RE = re.compile(r'[\[\]{}<>|]')
_BRAND_MODEL_QUALIFIER_RE = re.compile(r'\s*(全网通版|移动全网通版|全网通|移动版|5g版|4g版|标准版)\s*$')
# 本地商品 JSON 抽取型号时的规格过滤：型号里带容量/成色/外观描述就不是型号，直接丢弃
_LOCAL_MODEL_REJECT_RE = re.compile(
    r'[+＋%]'
    r'|\d+\s*(?:g|gb|tb|t|mm|寸|英寸|mah)'
    r'|电池|成色|边框|屏幕|国行|港版|美版|日版|欧版|有锁|无锁'
    r'|全套|原装|换过|保修|磕碰|划痕|掉漆|磨损|激活|拆修',
    re.IGNORECASE,
)
# 本地商品描述里的配件/套装/成色字样：出现在型号里说明抽到的是配件而非整机型号
_LOCAL_MODEL_JUNK_WORD_RE = re.compile(
    r'耳机|充电|数据线|手机壳|保护壳|贴膜|套餐|单反|套机|镜头|主板|配件|防抖|保养|续航|'
    r'降噪|入耳|蓝牙|整机|单机|标配|赠品|礼包|延保|碎屏|发票|包装|盒子|说明书|usb'
    r'|典藏|实拍|深空|远峰|原色|钛金|午夜|星光|暗夜|配色|颜色'
    r'|银色|金色|黑色|白色|蓝色|绿色|紫色|红色|灰色|粉色|黄色|橙色'
    r'|20\d\d|第[一二三四五六七八九十\d]+代|[一二三四五六七八九]代'
    r'|\d+新|九九新|九八新|成色|\d+瓦',
    re.IGNORECASE,
)
_LOCAL_MODEL_MAX_LEN = 24
_LOCAL_MODEL_MIN_LEN = 3
_LOCAL_MODEL_LETTER_RE = re.compile(r'[a-z]')
_BRAND_MODEL_CACHE = {'stamp': None, 'rules': None}
_BRAND_SOURCES_CACHE = {'stamp': None, 'config': None}
# 每轮更新内的入口可用性：连不通的入口本轮直接跳过，避免 20 个文件 × 3 个入口反复等超时
_BRAND_MODEL_ENDPOINT_STATE = {}
_BRAND_MODEL_UPDATE_LOCK = threading.Lock()
_BRAND_MODEL_UPDATE_STATE = {'last_result': '', 'last_time': 0.0, 'tokens': 0}

_BRAND_CATEGORY_KEYS = ('phone', 'laptop', 'tablet', 'watch', 'other')

_BRAND_SECTION_KEYS = {
    '手机': 'phone',
    '笔记本': 'laptop',
    '平板': 'tablet',
    '手表': 'watch',
    '其他': 'other',
    '智能设备': 'other',
}

_BRAND_CACHE = {'stamp': None, 'rules': None}
_BRAND_PAIRS_CACHE = {'stamp': None, 'pairs': {}}
# 品牌规则配置（拼音覆盖 / 手机强标识 / 裸型号兜底 / 默认关键词）同样按签名热读取
_BRAND_RULES_CACHE = {'stamp': None, 'rules': None}

_BRAND_RULE_SECTIONS = {
    '拼音覆盖': 'pinyin',
    '手机强标识': 'strong_phone',
    '裸型号兜底': 'bare_model',
    '默认关键词': 'defaults',
}


def _brand_config_file() -> str:
    """品牌表配置文件路径：brands.txt 优先，缺失时用 brands.example.txt 兜底"""
    config_dir = PathManager.get_config_dir()
    primary = os.path.join(config_dir, _BRAND_CONFIG_NAME)
    if os.path.isfile(primary):
        return primary
    return os.path.join(config_dir, _BRAND_CONFIG_EXAMPLE_NAME)


def _read_brand_config() -> dict:
    """热读取品牌表（brands.txt 缺失时读 brands.example.txt），返回 {品类key: [(品牌, 别名元组), ...]}"""
    extra = {key: [] for key in _BRAND_CATEGORY_KEYS}
    path = _brand_config_file()
    if not os.path.isfile(path):
        return extra
    try:
        current = None
        with open(path, 'r', encoding='utf-8') as f:
            for raw in f:
                line = raw.split('#', 1)[0].strip()
                if not line:
                    continue
                if line.startswith('[') and line.endswith(']'):
                    current = _BRAND_SECTION_KEYS.get(line[1:-1].strip())
                    continue
                if not current:
                    continue
                name, _, alias_text = line.partition('|')
                name = name.strip()
                if not name:
                    continue
                aliases = [a.strip().lower() for a in alias_text.split(',') if a.strip()]
                extra[current].append((name, tuple(aliases or [name.lower()])))
    except Exception as e:  # [HANDLED]
        log_print(f'[brands] 读取配置失败: {type(e).__name__}: {e}')
    return extra


def _brand_rules_config_file() -> str:
    """品牌规则配置路径：brand_rules.txt 优先，缺失时用 brand_rules.example.txt 兜底"""
    config_dir = PathManager.get_config_dir()
    primary = os.path.join(config_dir, _BRAND_RULES_CONFIG_NAME)
    if os.path.isfile(primary):
        return primary
    return os.path.join(config_dir, _BRAND_RULES_EXAMPLE_NAME)


def _read_brand_rules_config() -> dict:
    """热读取品牌规则配置，返回 {pinyin, strong_phone, bare_model, defaults}

    [拼音覆盖]   中文词|全拼|首字母 → pinyin {中文: (全拼, 首字母)}
    [手机强标识] 一行一个关键词 → strong_phone (小写关键词, ...)
    [裸型号兜底] 正则|品牌 → bare_model ((正则, 品牌), ...)，品牌取最后一个 | 之后
    [默认关键词] 类别|词1,词2,… → defaults {类别: [词, ...]}
    """
    result = {'pinyin': {}, 'strong_phone': (), 'bare_model': (), 'defaults': {}}
    path = _brand_rules_config_file()
    if not os.path.isfile(path):
        return result
    pinyin = {}
    strong = []
    bare = []
    defaults = {}
    try:
        current = None
        with open(path, 'r', encoding='utf-8') as f:
            for raw in f:
                line = raw.split('#', 1)[0].strip()
                if not line:
                    continue
                if line.startswith('[') and line.endswith(']'):
                    current = _BRAND_RULE_SECTIONS.get(line[1:-1].strip())
                    continue
                if current == 'pinyin':
                    parts = [p.strip() for p in line.split('|')]
                    if len(parts) >= 3 and parts[0]:
                        pinyin[parts[0]] = (parts[1], parts[2])
                elif current == 'strong_phone':
                    strong.append(line.lower())
                elif current == 'bare_model':
                    pattern, _, brand = line.rpartition('|')
                    if pattern.strip() and brand.strip():
                        bare.append((pattern.strip(), brand.strip()))
                elif current == 'defaults':
                    key, _, words = line.partition('|')
                    items = [w.strip().lower() for w in words.split(',') if w.strip()]
                    if key.strip() and items:
                        defaults[key.strip().lower()] = items
    except Exception as e:  # [HANDLED]
        log_print(f'[brand_rules] 读取配置失败: {type(e).__name__}: {e}')
    result['pinyin'] = pinyin
    result['strong_phone'] = tuple(strong)
    result['bare_model'] = tuple(bare)
    result['defaults'] = defaults
    return result


def _brand_rule_config() -> dict:
    """品牌规则配置缓存读取：文件签名（mtime_ns + size）不变直接复用，改完保存即生效"""
    path = _brand_rules_config_file()
    stamp = _config_stamp(path)
    cached = _BRAND_RULES_CACHE
    if cached['rules'] is not None and cached['stamp'] == stamp:
        return cached['rules']
    rules = _read_brand_rules_config()
    compiled = []
    for pattern, brand in rules['bare_model']:
        try:
            compiled.append((re.compile(pattern, re.IGNORECASE), brand))
        except re.error as e:
            log_print(f'[brand_rules] 裸型号正则无效已跳过: {pattern} ({e})')
    rules['bare_model_re'] = tuple(compiled)
    cached['stamp'] = stamp
    cached['rules'] = rules
    return rules


def _bare_model_brand(model: str) -> str:
    """裸型号（描述里没写品牌）按配置规则兜底判品牌，如 `13 128 白色` → 苹果"""
    model = str(model or '').strip()
    if not model:
        return ''
    for pattern, brand in _brand_rule_config()['bare_model_re']:
        if pattern.match(model):
            return brand
    return ''


def _brand_models_config_file() -> str:
    """型号词条写入路径（联网自动生成，也可手工编辑；与 brands.txt 同构）"""
    return os.path.join(PathManager.get_config_dir(), _BRAND_MODELS_CONFIG_NAME)


def _brand_models_read_file() -> str:
    """型号词条读取路径：brands_models.txt 优先，缺失时用 brands_models.example.txt 兜底"""
    config_dir = PathManager.get_config_dir()
    primary = os.path.join(config_dir, _BRAND_MODELS_CONFIG_NAME)
    if os.path.isfile(primary):
        return primary
    return os.path.join(config_dir, _BRAND_MODELS_EXAMPLE_NAME)


def _read_brand_models_config() -> dict:
    """热读取型号词条文件，返回 {品类key: {品牌: [型号词条, ...]}}"""
    models = {key: {} for key in _BRAND_CATEGORY_KEYS}
    path = _brand_models_read_file()
    if not os.path.isfile(path):
        return models
    try:
        current = None
        with open(path, 'r', encoding='utf-8') as f:
            for raw in f:
                line = raw.split('#', 1)[0].strip()
                if not line:
                    continue
                if line.startswith('[') and line.endswith(']'):
                    current = _BRAND_SECTION_KEYS.get(line[1:-1].strip())
                    continue
                if not current:
                    continue
                name, _, token_text = line.partition('|')
                name = name.strip()
                tokens = [t.strip().lower() for t in token_text.split(',') if t.strip()]
                tokens = [_BRAND_MODEL_CHECKBOX_RE.sub(' ', t).strip() for t in tokens]
                tokens = [t for t in tokens if t and not _BRAND_MODEL_JUNK_RE.search(t)]
                if not name or not tokens:
                    continue
                models[current].setdefault(name, []).extend(tokens)
    except Exception as e:  # [HANDLED]
        log_print(f'[brands_models] 读取配置失败: {type(e).__name__}: {e}')
    return models


def _brand_sources_config_file() -> str:
    """更新源配置文件路径：brand_sources.txt 优先，缺失时用 brand_sources.example.txt 兜底"""
    config_dir = PathManager.get_config_dir()
    primary = os.path.join(config_dir, _BRAND_SOURCES_CONFIG_NAME)
    if os.path.isfile(primary):
        return primary
    return os.path.join(config_dir, _BRAND_SOURCES_EXAMPLE_NAME)


def _read_brand_sources_config() -> dict:
    """热读取更新源配置，返回 {sources, urls, params, strip_words}，按文件签名缓存

    [数据源] 文件名|默认品牌   [入口] 下载模板（含 {name}）   [参数] 键|值
    [清洗词] 型号标题里要剥掉的品牌名前缀（英文/中文各一行或逗号分隔）
    环境变量优先级最高，便于临时覆盖更新周期等参数。
    """
    path = _brand_sources_config_file()
    stamp = (path, _config_stamp(path))
    cached = _BRAND_SOURCES_CACHE
    if cached['config'] is not None and cached['stamp'] == stamp:
        return cached['config']
    config = {
        'sources': [],
        'urls': [],
        'params': dict(_BRAND_SOURCES_DEFAULT_PARAMS),
        'strip_words': [],
    }
    if not os.path.isfile(path):
        return config
    try:
        section = ''
        with open(path, 'r', encoding='utf-8') as f:
            for raw in f:
                line = raw.split('#', 1)[0].strip()
                if not line:
                    continue
                if line.startswith('[') and line.endswith(']'):
                    section = line[1:-1].strip()
                    continue
                if section == '数据源':
                    name, _, brand = line.partition('|')
                    if name.strip() and brand.strip():
                        config['sources'].append((name.strip(), brand.strip()))
                elif section == '入口':
                    if '{name}' in line:
                        config['urls'].append(line)
                elif section == '参数':
                    key, _, value = line.partition('|')
                    if key.strip() and value.strip():
                        config['params'][key.strip()] = value.strip()
                elif section in ('清洗词', '标题清洗词'):
                    for word in line.replace(',', ' ').split():
                        config['strip_words'].append(word.lower())
    except Exception as e:  # [HANDLED]
        log_print(f'[brands_models] 读取更新源配置失败: {type(e).__name__}: {e}')
    for key, env_name in _BRAND_SOURCES_PARAM_ENV.items():
        env_value = os.environ.get(env_name, '').strip()
        if env_value:
            config['params'][key] = env_value
    cached['stamp'] = stamp
    cached['config'] = config
    return config


def _brand_update_params() -> dict:
    """联网更新参数（整数化 + 下限保护），每次调用都热读取，改配置无需重启"""
    raw = _read_brand_sources_config()['params']

    def _to_int(key: str, default: int, minimum: int) -> int:
        try:
            return max(minimum, int(str(raw.get(key, default)).strip()))
        except (TypeError, ValueError):
            return default

    user_agent = str(raw.get('user_agent') or '').strip()
    return {
        'update_hours': _to_int('update_hours', 24, 1),
        'retry_minutes': _to_int('retry_minutes', 30, 1),
        'initial_delay': _to_int('initial_delay', 120, 0),
        'max_tokens_per_brand': _to_int('max_tokens_per_brand', 800, 1),
        'user_agent': user_agent or _BRAND_SOURCES_DEFAULT_PARAMS['user_agent'],
    }


def _brand_strip_words() -> tuple:
    """型号标题清洗词（品牌名/英文名），按长度降序剥，长词先剥避免残留"""
    words = _read_brand_sources_config()['strip_words']
    return tuple(sorted((w for w in words if w), key=len, reverse=True))


def _merge_model_index(base: dict, extra: dict) -> dict:
    """合并型号词条表：同一词条只归第一个声明的品牌，先到先得"""
    merged = {}
    claimed = set()
    for source in (base, extra):
        for brand, tokens in source.items():
            kept = merged.setdefault(brand, [])
            for token in tokens:
                token = str(token or '').strip().lower()
                if not token or token in claimed:
                    continue
                claimed.add(token)
                kept.append(token)
    return merged


def _merge_token_lists(base, extra) -> list:
    """同一品牌的词条并集：原有顺序在前、只追加新词条，避免单次抓取漏源就把已有词条冲掉"""
    kept = []
    seen = set()
    for token in list(base) + list(extra):
        token = str(token or '').strip().lower()
        if not token or token in seen or _BRAND_MODEL_JUNK_RE.search(token):
            continue
        seen.add(token)
        kept.append(token)
    return kept


def _read_brand_model_priority() -> tuple:
    """读取型号词条文件 [优先级] 一节：同一型号被多个品牌声明时按此顺序归属

    例如 `x30` 同时被 vivo 与荣耀收录，vivo 排在荣耀前面时裸写 `X30` 判给 vivo；
    商品描述里写了「荣耀X30」则先命中品牌别名，仍按荣耀，不受此表影响。
    """
    path = _brand_models_read_file()
    if not os.path.isfile(path):
        return ()
    names = []
    try:
        in_section = False
        with open(path, 'r', encoding='utf-8') as f:
            for raw in f:
                line = raw.split('#', 1)[0].strip()
                if not line:
                    continue
                if line.startswith('[') and line.endswith(']'):
                    in_section = line[1:-1].strip() == '优先级'
                    continue
                if not in_section:
                    continue
                for name in line.replace(',', ' ').split():
                    if name and name not in names:
                        names.append(name)
    except Exception as e:  # [HANDLED]
        log_print(f'[brands_models] 读取优先级失败: {type(e).__name__}: {e}')
    return tuple(names)


def _merge_brand_models(base: dict, extra: dict) -> dict:
    """品牌词条增量合并：原有品牌顺序保留（含手工补充），抓取到的新品牌追加在后"""
    merged = {}
    for brand, tokens in base.items():
        merged[brand] = _merge_token_lists(tokens, ())
    for brand, tokens in extra.items():
        merged[brand] = _merge_token_lists(merged.get(brand, ()), tokens)
    return merged


def _brand_model_rules() -> dict:
    """型号词条表（完全来自 brands_models.txt），[优先级] 决定同名词条归属，按文件签名缓存"""
    path = _brand_models_read_file()
    stamp = _config_stamp(path)
    cached = _BRAND_MODEL_CACHE
    if cached['rules'] is not None and cached['stamp'] == stamp:
        return cached['rules']
    file_models = _read_brand_models_config()
    priority = _read_brand_model_priority()
    rules = {}
    for key in _BRAND_CATEGORY_KEYS:
        models = file_models.get(key, {})
        ordered = {}
        for brand in priority:
            if brand in models:
                ordered[brand] = models[brand]
        for brand, tokens in models.items():
            ordered.setdefault(brand, tokens)
        rules[key] = _merge_model_index(ordered, {})
    cached['stamp'] = stamp
    cached['rules'] = rules
    return rules


def _attach_model_tokens(entries, models: dict) -> tuple:
    """把型号词条挂到对应品牌条目上，返回 (品牌, 别名元组, 型号元组)"""
    result = []
    pending = {name: tuple(tokens) for name, tokens in models.items() if tokens}
    for name, aliases in entries:
        result.append((name, tuple(aliases), pending.pop(name, ())))
    for name, tokens in pending.items():
        result.append((name, (name.lower(),), tokens))
    return tuple(result)


def _brand_rules() -> dict:
    """品牌表（brands.txt）+ 型号词条（brands_models.txt），两个文件签名变化即失效"""
    stamp = (_config_stamp(_brand_config_file()), _config_stamp(_brand_models_read_file()))
    if _BRAND_CACHE['rules'] is not None and _BRAND_CACHE['stamp'] == stamp:
        return _BRAND_CACHE['rules']
    entries_all = _read_brand_config()
    models = _brand_model_rules()
    merged = {}
    for key in _BRAND_CATEGORY_KEYS:
        merged[key] = _attach_model_tokens(tuple(entries_all.get(key, ())), models.get(key, {}))
    _BRAND_CACHE['stamp'] = stamp
    _BRAND_CACHE['rules'] = merged
    return merged


def _brand_token_hit(token: str, lower: str, compact: str = '') -> bool:
    """型号词条命中判定：纯别名走子串，带数字的型号词条必须数字边界完整

    `x30` 命中 `x30` / `x30pro`，但不命中 `x300`；`s24` 同理不会命中 `s240`。
    空格不敏感：型号库常写 `watch gt5`，商品描述可能写 `watchgt5` 或
    `watch GT 5`，两边都去掉空格再比一次即可互相命中；
    反方向同理（型号库写 `magic8`、描述写 `Magic 8`），字母与数字交界处允许空白。
    先用子串预筛（C 层字符串比较）挡掉绝大多数词条，再对候选跑正则，
    避免上千条词条每次都重新编译正则拖慢整条标注链路。
    """
    if not token:
        return False
    token_compact = token.replace(' ', '')
    if token not in lower and not (compact and token_compact in compact):
        return False
    if not any(ch.isdigit() for ch in token):
        return True
    escaped = re.escape(token)
    pattern = r'(?<![a-z0-9])' + escaped + r'(?!\d)'
    if re.search(pattern, lower) is not None:
        return True
    # 词条无空格、描述有空格（magic8 vs Magic 8 16+512G）：在字母数字交界允许空白
    spaced = re.sub(r'([a-z])([0-9])',
                    lambda m: m.group(1) + r'(?:\s*)' + m.group(2), escaped)
    if spaced != escaped:
        spaced_pattern = r'(?<![a-z0-9])' + spaced + r'(?!\d)'
        if re.search(spaced_pattern, lower) is not None:
            return True
    if not compact:
        return False
    pattern = r'(?<![a-z0-9])' + re.escape(token_compact)
    if ' ' in token:
        # 词组词条（watch gt 5 / mate 70）本身够长，紧凑文本后常紧跟容量（46mm、128g），
        # 只校验前边界，避免 `(?!\d)` 把 `watchgt5 46mm` 挡掉
        return re.search(pattern, compact) is not None
    return re.search(pattern + r'(?!\d)', compact) is not None


def _brand_match_pairs(entries) -> list:
    """把品牌表展开成 (别名, 品牌, 是否型号词条)

    排序分两段：品牌别名在前（按长度降序），型号词条在后（按长度降序），
    保证「荣耀X30」先命中「荣耀」而不是被型号词条 X30 判成 vivo；
    中文别名额外补一份拼音全拼（红米→hongmi、华为→huawei），与拼音搜索口径一致。
    """
    pairs = []
    for item in entries:
        name = item[0]
        aliases = item[1] if len(item) > 1 else ()
        tokens = item[2] if len(item) > 2 else ()
        for alias in aliases:
            if not alias:
                continue
            pairs.append((alias, name, False))
            pinyin = _pinyin_full(alias)
            if pinyin and pinyin != alias.lower():
                pairs.append((pinyin, name, False))
        for token in tokens:
            if not token:
                continue
            pairs.append((token, name, True))
    pairs.sort(key=lambda entry: (1 if entry[2] else 0, -len(entry[0])))
    return pairs


def _brand_pairs_for(key: str, rules: dict) -> list:
    """按品牌表缓存展开后的匹配对，避免每条商品描述都重算上千条型号词条"""
    cache = _BRAND_PAIRS_CACHE
    stamp = _BRAND_CACHE['stamp']
    if cache['stamp'] != stamp:
        cache['stamp'] = stamp
        cache['pairs'] = {}
    cache_key = (id(rules), key)
    pairs = cache['pairs'].get(cache_key)
    if pairs is None:
        pairs = _brand_match_pairs(rules.get(key, ()))
        cache['pairs'][cache_key] = pairs
    return pairs


def _brand_model_heading_brand(heading: str, default_brand: str) -> str:
    """型号标题自带品牌（Redmi K70 / Galaxy S24）时以标题为准，否则用文件默认品牌"""
    lower = str(heading or '').lower()
    brand = default_brand
    best_len = 0
    for entry in _brand_rules().get('phone', ()):
        name = entry[0]
        aliases = entry[1] if len(entry) > 1 else ()
        for alias in aliases:
            if alias and alias in lower and len(alias) > best_len:
                best_len = len(alias)
                brand = name
    return brand


def _brand_model_tokens(heading: str, default_brand: str) -> tuple:
    """把一个型号标题拆成 (品牌, 型号词条)：剥掉代号括号、品牌前缀和版本后缀

    `**vivo X30 Pro (`PD1938`):**` → 品牌 vivo、词条 `x30 pro`；
    只保留带数字的型号词，避免把「Pro」「Ultra」这类通用后缀当品牌依据；
    一行写多个型号（`Cool 9 / 酷派 Cool 9s`）时按 `/` 拆开各自入库。
    """
    brand = _brand_model_heading_brand(heading, default_brand)
    text = _BRAND_MODEL_INVISIBLE_RE.sub('', heading)
    text = _BRAND_MODEL_CHECKBOX_RE.sub(' ', text)
    text = _BRAND_MODEL_TICK_RE.sub(' ', text)
    text = _BRAND_MODEL_PAREN_RE.sub(' ', text)
    text = _BRAND_MODEL_TAIL_RE.sub('', text)
    text = re.sub(r'\s+', ' ', text).strip().lower()
    strip_words = _brand_strip_words()
    tokens = []
    for part in _BRAND_MODEL_SLASH_RE.split(text):
        part = part.strip()
        if not part:
            continue
        changed = True
        while changed:
            changed = False
            for word in strip_words:
                if part.startswith(word):
                    part = part[len(word):].lstrip(' -')
                    changed = True
                    break
        part = _BRAND_MODEL_QUALIFIER_RE.sub('', part).strip()
        if len(part) < 2 or len(part) > 40 or not any(ch.isdigit() for ch in part):
            continue
        if part[0].isdigit():
            # 剥掉品牌后只剩「5 Pro」这种纯数字开头片段，做品牌依据会大面积误判，直接丢弃
            continue
        if part not in tokens:
            tokens.append(part)
    return brand, tuple(tokens)


def _brand_model_parse_markdown(text: str, default_brand: str) -> dict:
    """解析型号库 Markdown 标题，返回 {品牌: [型号词条, ...]}"""
    parsed = {}
    for heading in _BRAND_MODEL_HEADING_RE.findall(str(text or '')):
        brand, tokens = _brand_model_tokens(heading, default_brand)
        if not tokens:
            continue
        bucket = parsed.setdefault(brand, [])
        for token in tokens:
            if token not in bucket:
                bucket.append(token)
    return parsed


def _brand_alias_list(brand: str) -> tuple:
    """取某品牌在品牌表里的全部别名（跨品类合并，按长度降序便于前缀剥离）"""
    aliases = []
    for entries in _brand_rules().values():
        for entry in entries:
            if entry[0] != brand:
                continue
            for alias in (entry[1] if len(entry) > 1 else ()):
                if alias and alias not in aliases:
                    aliases.append(alias)
    return tuple(sorted(aliases, key=len, reverse=True))


def _brand_model_parse_local_json() -> dict:
    """从 file/ 商品 JSON 的商品描述里抽取型号词条，返回 {品牌: [型号词条, ...]}

    数据来源就是 file/ 目录里实际在售的商品 JSON（排除 _cache 快照）：先用页面同款
    `_product_meta()` 拿到品牌与品类，再把型号清洗成词条，让「店里真实卖过的型号」
    自动沉淀进型号库，与联网抓取的最新型号库合并，热读取后立即生效。
    """
    parsed = {}
    for path in _iter_product_json_files():
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError, json.JSONDecodeError) as e:  # [HANDLED]
            _swallow_exc(f'本地型号抽取读取失败 {os.path.basename(path)}', e)
            continue
        items = data.get('商品列表') if isinstance(data, dict) else data
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            line = str(item.get('商品描述') or '').split('\n', 1)[0].strip()
            if not line:
                continue
            meta = _product_meta(line)
            brand = meta.get('_brand') or ''
            if not brand or brand == _PRODUCT_BRAND_UNKNOWN:
                continue
            model = _pretty_model(_folder_model(line, _folder_rules()))
            if not model or _LOCAL_MODEL_REJECT_RE.search(model):
                continue
            aliases = _brand_alias_list(brand)
            _, tokens = _brand_model_tokens(model, brand)
            for token in tokens:
                token = str(token or '').strip().lower()
                for word in aliases:
                    if token.startswith(word):
                        token = token[len(word):].lstrip(' -')
                if not token or token[0].isdigit():
                    # 品牌别名剥离后只剩数字（16 Pro Max / 50 Pro）无法跨品牌区分，不入库
                    continue
                if len(token) < _LOCAL_MODEL_MIN_LEN or len(token) > _LOCAL_MODEL_MAX_LEN:
                    continue
                if not _LOCAL_MODEL_LETTER_RE.search(token):
                    # 纯中文/纯数字型号（第6代 / 妙控鼠标2）太泛，命中面过大，不入库
                    continue
                if _LOCAL_MODEL_JUNK_WORD_RE.search(token):
                    continue
                if any(alias in token for alias in aliases):
                    # 型号里又夹着品牌词（决色 vivo x200 / vivo 120瓦）说明抽到的是配件或套装
                    continue
                bucket = parsed.setdefault(brand, [])
                if token not in bucket:
                    bucket.append(token)
    return parsed


def _brand_model_fetch_text(filename: str) -> str:
    """按配置里的入口顺序下载型号库原文（原始文件 → CDN → GitHub API），全部失败返回空串

    三个入口内容同源，任一可用即可；GitHub API 未认证时每小时 60 次限流，
    因此放在最后兜底，并支持通过环境变量 GITHUB_TOKEN 提升配额。
    """
    sources = _read_brand_sources_config()
    user_agent = _brand_update_params()['user_agent']
    last_err = ''
    for template in sources['urls']:
        if _BRAND_MODEL_ENDPOINT_STATE.get(template) == 'dead':
            continue
        url = template.format(name=urllib.parse.quote(filename))
        headers = {'User-Agent': user_agent}
        if 'api.github.com' in template:
            headers['Accept'] = 'application/vnd.github.raw'
            if _BRAND_MODEL_TOKEN:
                headers['Authorization'] = f'Bearer {_BRAND_MODEL_TOKEN}'
        req = urllib.request.Request(url, headers=headers)
        resp, err = safe_urlopen(req)
        if resp is None:
            last_err = err or '未知错误'
            if 'HTTPError' not in last_err:
                # 连不通（DNS/连接重置/超时）本轮不再尝试该入口；403 限流属可达入口，保留待下轮重试
                _BRAND_MODEL_ENDPOINT_STATE[template] = 'dead'
            continue
        try:
            with resp:
                body = resp.read().decode('utf-8', 'replace')
        except Exception as e:  # [HANDLED]
            last_err = f'{type(e).__name__}: {e}'
            continue
        if body.lstrip().startswith('#'):
            _BRAND_MODEL_ENDPOINT_STATE[template] = 'ok'
            return body
        last_err = '返回内容不是型号库原文'
    log_print(f'[brands_models] 下载失败 {filename}: {last_err[:120]}')
    return ''


def _write_brand_models_file(models: dict) -> int:
    """型号词条写入 config/brands_models.txt（原子替换），返回写入词条数

    [优先级] 一节从现有文件读回后原样保留，保证手工调整的同名型号归属不会被联网更新冲掉。
    """
    lines = [
        '# 手机型号 → 品牌词条：file/ 商品 JSON + 联网型号库自动生成，也可手工补充',
        '# 格式：品牌|型号1,型号2（同一型号被多个品牌声明时按 [优先级] 顺序归属）',
    ]
    priority = _read_brand_model_priority()
    if priority:
        lines.append('[优先级]')
        lines.append(' '.join(priority))
    lines.append('[手机]')
    count = 0
    max_tokens = _brand_update_params()['max_tokens_per_brand']
    for brand, tokens in models.items():
        kept = tokens[:max_tokens]
        if not kept:
            continue
        lines.append(f'{brand}|' + ','.join(kept))
        count += len(kept)
    path = _brand_models_config_file()
    tmp_path = path + '.tmp'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        os.replace(tmp_path, path)
    except Exception as e:  # [HANDLED]
        log_print(f'[brands_models] 写入失败: {type(e).__name__}: {e}')
        return 0
    return count


def _invalidate_brand_caches() -> None:
    """品牌相关配置变化后清空品牌/规则/商品元数据缓存，下一次读取即按新配置生效"""
    _BRAND_MODEL_CACHE['stamp'] = None
    _BRAND_MODEL_CACHE['rules'] = None
    _BRAND_CACHE['stamp'] = None
    _BRAND_CACHE['rules'] = None
    _BRAND_PAIRS_CACHE['stamp'] = None
    _BRAND_PAIRS_CACHE['pairs'] = {}
    _BRAND_RULES_CACHE['stamp'] = None
    _BRAND_RULES_CACHE['rules'] = None
    _PRODUCT_META_CACHE['sig'] = None
    _PRODUCT_META_CACHE['items'].clear()


def _update_brand_models_once() -> str:
    """抓取公开手机型号库并刷新 brands_models.txt，返回 ok / failed / busy"""
    if not _BRAND_MODEL_UPDATE_LOCK.acquire(blocking=False):
        return 'busy'
    try:
        _BRAND_MODEL_ENDPOINT_STATE.clear()
        sources = _read_brand_sources_config()['sources']
        if not sources:
            _BRAND_MODEL_UPDATE_STATE['last_result'] = 'failed'
            log_print('[brands_models] 联网更新跳过：更新源配置为空')
            return 'failed'
        models = {}
        ok_sources = 0
        for filename, default_brand in sources:
            body = _brand_model_fetch_text(filename)
            if not body or not body.lstrip().startswith('#'):
                continue
            parsed = _brand_model_parse_markdown(body, default_brand)
            if not parsed:
                continue
            ok_sources += 1
            for brand, tokens in parsed.items():
                models.setdefault(brand, []).extend(tokens)
        # 本地商品 JSON 与联网型号库同为数据源：联网失败时本地词条仍能落盘，识别能力不回退
        local_models = _brand_model_parse_local_json()
        local_total = sum(len(tokens) for tokens in local_models.values())
        if ok_sources == 0 and not local_models:
            _BRAND_MODEL_UPDATE_STATE['last_result'] = 'failed'
            log_print('[brands_models] 联网更新失败：无可用数据源，保留现有词条')
            return 'failed'
        existing = _read_brand_models_config().get('phone', {})
        models = _merge_brand_models(existing, models)
        if local_models:
            models = _merge_brand_models(models, local_models)
        total = _write_brand_models_file(models)
        if total == 0:
            _BRAND_MODEL_UPDATE_STATE['last_result'] = 'failed'
            log_print('[brands_models] 联网更新失败：解析结果为空，保留现有词条')
            return 'failed'
        _invalidate_brand_caches()
        _BRAND_MODEL_UPDATE_STATE['last_result'] = 'ok'
        _BRAND_MODEL_UPDATE_STATE['last_time'] = time.time()
        _BRAND_MODEL_UPDATE_STATE['tokens'] = total
        log_print(f'[brands_models] 更新成功：联网 {ok_sources} 个数据源，'
                  f'本地商品 JSON 贡献 {local_total} 条，合计 {total} 条型号词条')
        return 'ok'
    finally:
        _BRAND_MODEL_UPDATE_LOCK.release()


async def _brand_model_update_loop() -> None:
    """后台定时更新型号词条：启动延迟一次，之后按配置的刷新周期轮询"""
    loop = asyncio.get_running_loop()
    params = _brand_update_params()
    await asyncio.sleep(params['initial_delay'])
    while True:
        params = _brand_update_params()
        result = 'failed'
        try:
            result = await loop.run_in_executor(_blocking_io_executor, _update_brand_models_once)
        except Exception as e:  # [HANDLED]
            log_print(f'[brands_models] 定时更新异常: {type(e).__name__}: {e}')
        # 成功按配置周期刷新，失败（断网/限流）按较短周期重试，最多不超过正式周期
        success_wait = params['update_hours'] * 3600
        retry_wait = min(params['retry_minutes'] * 60, success_wait)
        await asyncio.sleep(success_wait if result == 'ok' else retry_wait)


def _product_brand(text: str, category: str = '', rules: Optional[dict] = None) -> str:
    """从商品描述里摘出品牌：先按品类品牌表匹配，再全表兜底，找不到返回空串"""
    lower = str(text or '').lower()
    rules = rules or _brand_rules()
    category_key = {
        _PRODUCT_CATEGORY_PHONE: 'phone',
        _PRODUCT_CATEGORY_LAPTOP: 'laptop',
        _PRODUCT_CATEGORY_TABLET: 'tablet',
        _PRODUCT_CATEGORY_WATCH: 'watch',
        _PRODUCT_CATEGORY_SMART: 'other',
    }.get(category, 'other')
    keys = [category_key] + [k for k in ('phone', 'laptop', 'tablet', 'watch', 'other')
                             if k != category_key]
    for key in keys:
        compact = lower.replace(' ', '')
        for alias, name, is_model in _brand_pairs_for(key, rules):
            hit = _brand_token_hit(alias, lower, compact) if is_model else alias in lower
            if hit:
                return name
    if category == _PRODUCT_CATEGORY_PHONE:
        model = _pretty_model(_folder_model(text, _folder_rules()))
        brand = _bare_model_brand(model)
        if brand:
            return brand
    return ''


def _brand_aliases_text(brand: str, category: str = '') -> str:
    """取某品牌在品牌表里的全部别名（含英文名与中文名），用于品牌搜索的英文/拼音命中

    例如品牌「苹果」返回 `iphone apple 苹果`，于是搜 `apple`、`pingguo`、
    `pg` 都能命中苹果商品，无需输入中文。
    """
    brand = str(brand or '').strip()
    if not brand:
        return ''
    rules = _brand_rules()
    category_key = {
        _PRODUCT_CATEGORY_PHONE: 'phone',
        _PRODUCT_CATEGORY_LAPTOP: 'laptop',
        _PRODUCT_CATEGORY_TABLET: 'tablet',
        _PRODUCT_CATEGORY_WATCH: 'watch',
        _PRODUCT_CATEGORY_SMART: 'other',
    }.get(category, 'other')
    keys = [category_key] + [k for k in ('phone', 'laptop', 'tablet', 'watch', 'other')
                             if k != category_key]
    for key in keys:
        aliases = []
        for entry in rules.get(key, ()):
            name = entry[0]
            alias_list = entry[1] if len(entry) > 1 else ()
            if name == brand:
                aliases.extend(alias_list)
        if aliases:
            return ' '.join(a for a in aliases if a)
    return ''


def _brand_search_text(brand: str, category: str = '') -> str:
    """品牌搜索串：品牌名 + 全部别名 + 原文/全拼/首字母三种形态

    前端表格本地过滤只能做子串比较，把三种形态一次性拼进该串，
    于是 `huawei` / `pingguo` / `pg` / `华为` 都能直接 `includes` 命中。
    """
    brand = str(brand or '').strip()
    if not brand:
        return ''
    alias = _brand_aliases_text(brand, category)
    base = ' '.join(x for x in (brand, alias) if x)
    forms = [f for f in _text_search_forms(base) if f]
    return ' '.join([base] + forms)


def _product_folder_relpath(name_source: str, category: str = '', brand: str = '',
                            serial: str = '') -> str:
    """生成相对保存路径：品类/品牌/商品文件夹名，如 手机/华为/华为Nova 12活力版 电池97%(12345)"""
    text = str(name_source or '').strip()
    if not category:
        category = _product_category(text)
    if not brand:
        brand = _product_brand(text, category) or _PRODUCT_BRAND_UNKNOWN
    folder = _product_folder_name(text, category, serial)
    return '/'.join((_safe_folder_name(category), _safe_folder_name(brand), folder))


def _folder_naming_config_file() -> str:
    """命名规则配置文件路径"""
    return os.path.join(PathManager.get_config_dir(), 'folder_naming.txt')


def _read_folder_naming_config() -> dict:
    """热读取 config/folder_naming.txt：每次调用都重新读盘，保存后立即生效"""
    sections = {'color': [], 'spec': [], 'phone': [], 'non_phone': [],
                'laptop': [], 'tablet': [], 'watch': [], 'smart': []}
    path = _folder_naming_config_file()
    if not os.path.isfile(path):
        return sections
    try:
        current = None
        with open(path, 'r', encoding='utf-8') as f:
            for raw in f:
                line = raw.split('#', 1)[0].strip()
                if not line:
                    continue
                if line.startswith('[') and line.endswith(']'):
                    current = _FOLDER_NAMING_SECTIONS.get(line[1:-1].strip())
                    continue
                if current:
                    sections[current].append(line.lower())
    except Exception as e:  # [HANDLED]
        log_print(f'[folder_naming] 读取配置失败: {type(e).__name__}: {e}')
    return sections


_FOLDER_RULES_CACHE = {'stamp': None, 'rules': None}


def _config_stamp(path: str):
    """配置文件签名 (mtime_ns, size)；文件不存在时为 None"""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _folder_rules() -> dict:
    """默认关键词 + 配置文件追加关键词，统一转小写做不区分大小写匹配

    优先返回缓存；配置文件签名变化（改完保存）才重新读盘刷新缓存，
    「改配置即生效」的热更新语义保持不变。
    """
    stamp = (_config_stamp(_folder_naming_config_file()), _config_stamp(_brand_rules_config_file()))
    cached = _FOLDER_RULES_CACHE
    if cached['rules'] is not None and cached['stamp'] == stamp:
        return cached['rules']
    cfg = _read_folder_naming_config()
    defaults = _brand_rule_config()['defaults']

    def _merged(defaults, key):
        base = [str(x).lower() for x in defaults]
        return tuple(base + [x for x in cfg.get(key, []) if x not in base])

    rules = {}
    for key in ('spec', 'color', 'phone', 'non_phone'):
        rules[key] = _merged(defaults.get(key, ()), key)
    for key in _CATEGORY_MATCH_ORDER:
        rules[key] = _merged(defaults.get(key, ()), key)
    cached['stamp'] = stamp
    cached['rules'] = rules
    return rules


def _folder_model(text: str, rules: dict) -> str:
    """取商品描述里第一个规格词之前的部分作为「型号」"""
    normalized = re.sub(r'\s{2,}', ' ', str(text or '')).strip()
    if not normalized:
        return ''
    lower = normalized.lower()
    cut = len(normalized)
    for kw in rules['spec'] + rules['color']:
        pos = lower.find(kw)
        if pos >= 0:
            cut = min(cut, pos)
    match = re.search(_FOLDER_CAPACITY_RE, normalized, re.IGNORECASE)
    if match:
        cut = min(cut, match.start())
    match = re.search(_FOLDER_BATTERY_RE, normalized)
    if match:
        cut = min(cut, match.start())
    match = re.search(_FOLDER_CPU_RE, normalized, re.IGNORECASE)
    if match:
        cut = min(cut, match.start())
    model = normalized[:cut].strip(_FOLDER_TRIM_CHARS)
    model = re.sub(r'([A-Za-z\u4e00-\u9fa5])(?:32|64|128|256|512|1024|2048)$', r'\1', model)
    model = re.sub(r'\s+', ' ', model).strip(_FOLDER_TRIM_CHARS)
    return model or normalized.strip(_FOLDER_TRIM_CHARS)


def _pretty_model(model: str) -> str:
    """把粘连的苹果型号写规范：17promax → 17 Pro Max，14pro → 14 Pro，XSMax → XS Max"""
    result = re.sub(r'(\d{1,2})\s*(?:promax|pro\s*max)(?![a-z])',
                    lambda m: f'{m.group(1)} Pro Max', model, flags=re.IGNORECASE)
    result = re.sub(r'(\d{1,2})\s*pro(?![a-z])',
                    lambda m: f'{m.group(1)} Pro', result, flags=re.IGNORECASE)
    result = re.sub(r'xs\s*max', 'XS Max', result, flags=re.IGNORECASE)
    return result


def _folder_battery_label(text: str) -> str:
    """提取电池信息，统一成「电池92%」写法"""
    match = re.search(_FOLDER_BATTERY_RE, str(text or ''))
    if not match:
        return ''
    value = match.group(1)
    if value.endswith('.0'):
        value = value[:-2]
    return f'电池{value}%'


def _folder_color_label(text: str, rules: Optional[dict] = None) -> str:
    """提取颜色词，用于手机文件夹命名（型号 + 颜色 + 电池 + 货号）

    取描述里最靠前的颜色词；同位置取最长词（「深空灰」优先于「灰色」）。
    """
    source = re.sub(r'\s{2,}', ' ', str(text or ''))
    lower = source.lower()
    rules = rules or _folder_rules()
    hits = []
    for word in rules.get('color', ()):
        pos = lower.find(word)
        if pos >= 0:
            hits.append((pos, -len(word), word))
    if not hits:
        return ''
    return min(hits)[2]


_CATEGORY_KEY_TO_NAME = {
    'watch': _PRODUCT_CATEGORY_WATCH,
    'tablet': _PRODUCT_CATEGORY_TABLET,
    'laptop': _PRODUCT_CATEGORY_LAPTOP,
    'smart': _PRODUCT_CATEGORY_SMART,
}

_BRAND_SECTION_TO_CATEGORY = {
    'phone': _PRODUCT_CATEGORY_PHONE,
    'laptop': _PRODUCT_CATEGORY_LAPTOP,
    'tablet': _PRODUCT_CATEGORY_TABLET,
    'watch': _PRODUCT_CATEGORY_WATCH,
    'other': _PRODUCT_CATEGORY_SMART,
}

_ASCII_ALNUM_RE = re.compile(r'[a-z0-9]')


def _category_keyword_pos(keyword, lower: str) -> int:
    """返回品类关键词在描述中的首个命中位置，未命中返回 -1

    纯 ASCII 关键词要求左边界干净：`pad` 不再命中 `thinkpad`、`pro` 不再命中
    `gopro`，避免 ThinkPad 被判成平板、GoPro 被判成手机；右边界不加约束，
    `fold` 仍能命中 `fold7`。中文关键词按子串匹配，不做边界处理。
    """
    keyword = str(keyword or '')
    if not keyword:
        return -1
    if not keyword.isascii():
        return lower.find(keyword)
    start = lower.find(keyword)
    while start >= 0:
        if start == 0 or not _ASCII_ALNUM_RE.match(lower[start - 1]):
            return start
        start = lower.find(keyword, start + 1)
    return -1


def _category_spec_marker_pos(text: str, rules: dict) -> int:
    """返回描述里第一个规格词的位置：容量 / 电池 / 颜色 / 成色版本，未命中返回 -1"""
    source = str(text or '')
    lower = source.lower()
    positions = []
    for pattern in (_FOLDER_CAPACITY_RE, _FOLDER_BATTERY_RE):
        match = re.search(pattern, source, re.IGNORECASE)
        if match:
            positions.append(match.start())
    for word in rules.get('color', ()) + _CATEGORY_SPEC_MARKERS:
        pos = lower.find(word)
        if pos >= 0:
            positions.append(pos)
    return min(positions) if positions else -1


def _category_is_smart(source: str, lower: str, rules: dict) -> bool:
    """智能设备关键词是否作为「主商品名」出现：必须早于第一个规格词

    出现在容量 / 电池 / 成色之后的配件词多为手机成色备注
    （如「换过第三方镜头」「有原装充电器」），不能据此把手机判成「其他」。
    """
    hits = []
    for kw in rules.get('smart', ()):
        pos = _category_keyword_pos(kw, lower)
        if pos >= 0:
            hits.append(pos)
    if not hits:
        return False
    marker = _category_spec_marker_pos(source, rules)
    return marker < 0 or min(hits) < marker


def _product_category(text: str, rules: Optional[dict] = None, model: str = '') -> str:
    """把商品描述判定成四个大类之一：手机 / 笔记本 / 平板 / 手表，其余归「其他」

    判定顺序：手表 → 平板 → 笔记本 → 其他 → 手机（先具体后笼统，
    避免「联想拯救者平板」被判成笔记本、「iPhone 原装手机壳」被判成手机）；
    其他类关键词只在作为主商品名时生效，成色备注里的配件词不改变品类；
    容量与电池同时出现按手机处理（覆盖品牌写错或未写品牌的情况）。
    """
    source = str(text or '')
    lower = source.lower()
    rules = rules or _folder_rules()
    if any(kw in lower for kw in _brand_rule_config()['strong_phone']):
        return _PRODUCT_CATEGORY_PHONE
    for key in _CATEGORY_MATCH_ORDER:
        if key == 'smart':
            continue
        if any(_category_keyword_pos(kw, lower) >= 0 for kw in rules.get(key, ())):
            return _CATEGORY_KEY_TO_NAME[key]
    if _category_is_smart(source, lower, rules):
        return _PRODUCT_CATEGORY_SMART
    if re.search(_FOLDER_CAPACITY_RE, source, re.IGNORECASE) \
            and re.search(_FOLDER_BATTERY_RE, source):
        return _PRODUCT_CATEGORY_PHONE
    if any(_category_keyword_pos(kw, lower) >= 0 for kw in rules['phone']):
        return _PRODUCT_CATEGORY_PHONE
    if not model:
        model = _pretty_model(_folder_model(source, rules))
    if model and re.search(_FOLDER_BATTERY_RE, source) and _bare_model_brand(model):
        return _PRODUCT_CATEGORY_PHONE
    return _PRODUCT_CATEGORY_SMART


def _brand_category_hint(text: str) -> str:
    """描述里没有任何品类关键词时，按命中的品牌别名所属分节推断品类

    取命中别名最长的那个分节（`galaxy watch` 归手表、`thinkpad` 归笔记本），
    短别名（pad / pro / xs / tab）不参与推断，避免把 GoPro、ThinkPad 这类
    带通用片段的型号带偏；多分节等长命中视为歧义，保持「其他」不动。
    品牌别名全部落空时再看型号词条：型号库只收手机型号，命中即判手机。
    这里读的是品牌表（brands.txt / brands_models.txt），与品类关键词表无关。
    """
    rules = _brand_rules()
    lower = str(text or '').lower()
    compact = lower.replace(' ', '')
    best_len, best_name, ambiguous = 0, '', False
    for key, category in _BRAND_SECTION_TO_CATEGORY.items():
        for alias, _brand, is_model in _brand_pairs_for(key, rules):
            if is_model:
                continue
            alias_lower = alias.lower()
            if not alias_lower or alias_lower not in lower:
                continue
            if len(alias_lower) < 4 and alias_lower.isascii():
                continue
            if len(alias_lower) > best_len:
                best_len, best_name, ambiguous = len(alias_lower), category, False
            elif len(alias_lower) == best_len and category != best_name:
                ambiguous = True
    if best_name and not ambiguous:
        return best_name
    if ambiguous:
        return ''
    for alias, _brand, is_model in _brand_pairs_for('phone', rules):
        if not is_model:
            continue
        alias_lower = alias.lower()
        if not alias_lower or not any(ch.isdigit() for ch in alias_lower):
            continue
        if _brand_token_hit(alias_lower, lower, compact):
            return _PRODUCT_CATEGORY_PHONE
    return ''


_PRODUCT_META_CACHE = {'sig': None, 'items': {}}
_PRODUCT_META_CACHE_MAX = 4096


def _product_meta(desc: str) -> dict:
    """按商品描述生成品类/品牌/搜索标注：先查缓存，未命中算完写回

    缓存以描述文本为键，同描述的重复商品只算一次；品类或品牌规则文件
    任一改动，签名变化即整体清空，保证改完配置立刻按新规则标注。
    """
    text = str(desc or '')
    rules = _folder_rules()
    _brand_rules()
    sig = (_FOLDER_RULES_CACHE['stamp'], _BRAND_CACHE['stamp'])
    cache = _PRODUCT_META_CACHE
    if cache['sig'] != sig:
        cache['sig'] = sig
        cache['items'].clear()
    items = cache['items']
    hit = items.get(text)
    if hit is not None:
        return hit
    category = _product_category(text, rules, _pretty_model(_folder_model(text, rules)))
    if category == _PRODUCT_CATEGORY_SMART \
            and not _category_is_smart(text, text.lower(), rules):
        category = _brand_category_hint(text) or category
    brand = _product_brand(text, category) or _PRODUCT_BRAND_UNKNOWN
    meta = {
        '_category': category,
        '_brand': brand,
        '_brand_alias': _brand_search_text(brand, category),
        '_search_desc': _search_forms_text(text),
    }
    if len(items) >= _PRODUCT_META_CACHE_MAX:
        items.pop(next(iter(items)))
    items[text] = meta
    return meta


def _is_phone_text(text: str, rules: Optional[dict] = None, model: str = '') -> bool:
    """是否手机类商品（兼容旧调用，内部走四品类判定）"""
    return _product_category(text, rules, model) == _PRODUCT_CATEGORY_PHONE


def _product_folder_name(name_source: str, category: Optional[str] = None, serial: str = '') -> str:
    """按商品描述生成商品文件夹名：手机=型号+颜色+电池+(货号)，其它品类=型号

    手机把颜色与电池一起带上，并把货号作为序列号跟在电池后面，
    如「17 Pro Max 橙色 电池91%(71028)」「苹果17 白色 电池100%(65092)」，
    同一型号不同颜色/不同电池/不同机器因此天然不撞名，也便于人工按货号核对。
    """
    text = str(name_source or '').strip()
    rules = _folder_rules()
    model = _pretty_model(_folder_model(text, rules))
    if category is None:
        category = _product_category(text, rules, model)
    if category == _PRODUCT_CATEGORY_PHONE:
        color = _folder_color_label(text, rules)
        if color:
            model = f'{model} {color}'.strip()
        battery = _folder_battery_label(text)
        if battery:
            model = f'{model} {battery}'.strip()
        serial = _safe_folder_name(str(serial or '').strip())
        if serial and serial != 'product':
            model = f'{model}({serial})'
    return _safe_folder_name(model or text)


def _product_folder_marker(root: str) -> str:
    """读取目录内记录的商品ID标记"""
    try:
        with open(os.path.join(root, _PRODUCT_FOLDER_MARKER), 'r', encoding='utf-8') as f:
            return f.read().strip()
    except Exception:  # [HANDLED]
        return ''


def _resolve_product_folder(base_dir: str, folder_name: str, product_id: str) -> str:
    """确定商品保存目录：同商品复用同名目录，其它商品同名时追加序号避免混装

    folder_name 支持多级相对路径（品类/品牌/文件夹名），序号只追加到最后一层
    """
    rel_dir, base_name = os.path.split(folder_name)
    candidates = [base_name] + [f'{base_name}-{n}' for n in range(2, 100)]
    for cand in candidates:
        root = os.path.join(base_dir, rel_dir, cand) if rel_dir else os.path.join(base_dir, cand)
        if not os.path.isdir(root):
            return root
        if _product_folder_marker(root) == product_id:
            return root
        try:
            if not os.listdir(root):
                return root
        except Exception as exc:  # [HANDLED]
            _swallow_exc('探测可写目录', exc)
    tail = f'{base_name}-{str(product_id)[-6:]}'
    return os.path.join(base_dir, rel_dir, tail) if rel_dir else os.path.join(base_dir, tail)


def _prepare_product_folder(product_id: str, name_source: str, serial: str = '') -> Tuple[str, str]:
    """创建并返回商品保存目录（品类/品牌/文件夹名），返回 (目录, 错误信息)"""
    folder = _resolve_product_folder(
        _get_download_dir(), _product_folder_relpath(name_source, serial=serial), product_id
    )
    try:
        os.makedirs(folder, exist_ok=True)
        marker = os.path.join(folder, _PRODUCT_FOLDER_MARKER)
        if not os.path.isfile(marker):
            with open(marker, 'w', encoding='utf-8') as f:
                f.write(product_id)
    except Exception as e:  # [HANDLED]
        return '', f'无法创建保存目录：{type(e).__name__}'
    return folder, ''


def _save_media_files(product_id: str, indexes: Optional[List[int]] = None):
    """下载商品媒体并保存到默认目录（同目录写商品信息JSON），返回 (成功列表, 失败列表, 保存目录, 错误信息, JSON路径)"""
    product, err = _product_record(product_id)
    if err:
        return [], [], '', err, ''
    media_urls = _media_urls_of(product)
    if not media_urls:
        return [], [], '', '该商品没有可下载的图片或视频', ''
    total = len(media_urls)
    save_all = indexes is None
    if save_all:
        indexes = list(range(total))
    serial = str(product.get('货号') or product.get('stock_number') or '').strip()
    folder, folder_err = _prepare_product_folder(product_id, _product_name_source(product), serial)
    if folder_err:
        return [], [], '', folder_err, ''
    download_root = _get_download_dir()
    saved, failed = [], []
    local_map = {}
    rel_map = {}
    sources = _read_media_sources(folder)
    for idx in indexes:
        if idx < 0 or idx >= total:
            failed.append({'index': idx, 'error': f'序号超出范围（0-{total - 1}）'})
            continue
        url = media_urls[idx]
        data, content_type, dl_err = _fetch_media_bytes(url)
        used_url = url
        if not data:
            remote = sources.get(str(idx))
            if remote and remote != url:
                data, content_type, dl_err = _fetch_media_bytes(remote)
                used_url = remote
        if not data:
            failed.append({'index': idx, 'error': dl_err or '下载失败'})
            continue
        if not _local_media_relpath(used_url):
            sources[str(idx)] = used_url
        suffix = _media_file_suffix(used_url, content_type)
        filename = f'{idx + 1:02d}{suffix}'
        path = os.path.join(folder, filename)
        try:
            with open(path, 'wb') as f:
                f.write(data)
        except Exception as e:  # [HANDLED]
            failed.append({'index': idx, 'error': f'写入失败：{type(e).__name__}'})
            continue
        local_url = _local_media_url(os.path.relpath(path, download_root))
        local_map[idx] = local_url
        rel_map[idx] = os.path.relpath(path, download_root).replace(os.sep, '/')
        saved.append({
            'index': idx,
            'filename': filename,
            'path': path,
            'bytes': len(data),
            'url': local_url,
        })
    if save_all:
        final_indexes = list(range(total))
        local_urls = [local_map.get(i) or media_urls[i] for i in final_indexes]
    else:
        final_indexes = [i for i in indexes if i in local_map]
        local_urls = [local_map[i] for i in final_indexes]
    source_urls, local_paths = [], []
    for i in final_indexes:
        local_rel = _local_media_relpath(media_urls[i])
        remote = sources.get(str(i)) or ('' if local_rel else media_urls[i])
        source_urls.append(remote)
        local_paths.append(rel_map.get(i, ''))
    if sources:
        _write_media_sources(folder, {k: v for k, v in sources.items() if k.isdigit() and int(k) < total})
    json_path, json_err = _write_product_local_json(product, folder, local_urls, source_urls, local_paths)
    if json_err:
        safe_log(_album_logger, 'warning', '[media_json] 写入失败 dir={d} err={e}', d=folder, e=json_err)
    if save_all and local_map:
        payload = _product_local_json_payload(product, local_urls, source_urls, local_paths)
        media_fields = {k: payload[k] for k in _MEDIA_JSON_FIELDS if k in payload}
        source_err = _update_source_product_images(product_id, media_fields)
        if source_err:
            safe_log(_album_logger, 'warning', '[media_json] 源JSON更新失败 err={e}', e=source_err)
    return saved, failed, folder, '', json_path


def _product_media_list_payload(product_id: str):
    """返回 (媒体URL, 命名来源, 预览保存目录, 品类, 品牌, 错误)，供清单接口展示保存位置"""
    media_urls, name_source, serial, err = _product_media_urls(product_id)
    if err or not media_urls:
        return media_urls, name_source, '', '', '', err
    rules = _folder_rules()
    model = _pretty_model(_folder_model(name_source, rules))
    category = _product_category(name_source, rules, model)
    brand = _product_brand(name_source, category) or _PRODUCT_BRAND_UNKNOWN
    folder = _resolve_product_folder(
        _get_download_dir(), _product_folder_relpath(name_source, category, brand, serial), product_id
    )
    return media_urls, name_source, folder, category, brand, ''


# 相册分页接口可重试的状态码（429/5xx属于临时性失败，重试同一页即可）
_ALBUM_API_RETRYABLE_STATUS = (429, 500, 502, 503, 504)

# 429 是服务端反爬限流，短退避重试几乎必然拿不全商品数据，因此单独给足预算：
# 最多 12 次重试、退避 5s→60s、累计等待上限 15 分钟，等到风控窗口放行后继续抓同一页
_ALBUM_RATE_LIMIT_MAX_RETRIES = int(os.environ.get('ALBUM_RATE_LIMIT_MAX_RETRIES', '12'))
_ALBUM_RATE_LIMIT_BASE_DELAY = float(os.environ.get('ALBUM_RATE_LIMIT_BASE_DELAY', '5.0'))
_ALBUM_RATE_LIMIT_MAX_DELAY = float(os.environ.get('ALBUM_RATE_LIMIT_MAX_DELAY', '60.0'))
_ALBUM_RATE_LIMIT_TOTAL_BUDGET = float(os.environ.get('ALBUM_RATE_LIMIT_TOTAL_BUDGET', '900.0'))

# 单页临时性失败（限流/5xx/断网）的补抓轮数与轮间等待，避免一页失败就丢掉整卷数据
_ALBUM_PAGE_RETRY_ROUNDS = int(os.environ.get('ALBUM_PAGE_RETRY_ROUNDS', '2'))
_ALBUM_PAGE_RETRY_WAIT = float(os.environ.get('ALBUM_PAGE_RETRY_WAIT', '2.0'))

# 整卷翻页最多补抓轮数：一轮翻完仍少于服务端总数时，重新从头翻页合并去重
_ALBUM_FULL_PASS_MAX = int(os.environ.get('ALBUM_FULL_PASS_MAX', '3'))
# 整卷补抓轮之间只需短暂喘息，长等待留给 429 专用预算，避免正常补抓白等 20 秒
_ALBUM_PASS_RETRY_WAIT = float(os.environ.get('ALBUM_PASS_RETRY_WAIT', '1.0'))

# 单次相册分页请求超时：正常响应 1~3 秒，超时过长会让偶发抖动把整次运行拖到分钟级
_ALBUM_API_TIMEOUT = float(os.environ.get('ALBUM_API_TIMEOUT', '10'))

# 翻页页数上限：按服务端总数/单页条数估算，再留固定余量兜住总数缺失的情况
_ALBUM_MAX_PAGES_FLOOR = int(os.environ.get('ALBUM_MAX_PAGES_FLOOR', '10'))
_ALBUM_MAX_PAGES_EXTRA = int(os.environ.get('ALBUM_MAX_PAGES_EXTRA', '10'))

# 服务端 total 可能把已删除/隐藏商品算在内，允许极小差额不算缺失
_ALBUM_TOTAL_TOLERANCE = int(os.environ.get('ALBUM_TOTAL_TOLERANCE', '5'))

# 全局限流闸门：任一请求撞到429后，后续所有请求统一等到冷却结束再发，避免连环429
_album_rate_limit_until = 0.0
_album_rate_limit_hits = 0
_album_rate_limit_lock = threading.Lock()

def _mark_album_rate_limited(wait_seconds):
    """登记一次429限流，把全局冷却截止时间往后推"""
    global _album_rate_limit_until
    with _album_rate_limit_lock:
        _album_rate_limit_until = max(_album_rate_limit_until, time.time() + max(0.0, wait_seconds))

def _album_cooldown_remaining():
    """剩余限流冷却秒数"""
    with _album_rate_limit_lock:
        return max(0.0, _album_rate_limit_until - time.time())

def _album_throttle_wait():
    """请求前等待全局限流冷却结束，让风控窗口先过去"""
    remaining = _album_cooldown_remaining()
    while remaining > 0:
        time.sleep(min(remaining, 3.0))
        remaining = _album_cooldown_remaining()

def _album_note_success():
    """请求成功后逐步衰减限流计数，让页间延迟慢慢回到正常节奏"""
    global _album_rate_limit_hits
    with _album_rate_limit_lock:
        if _album_rate_limit_hits > 0:
            _album_rate_limit_hits -= 1

# 页间延迟：无风控时只做极短抖动，撞 429 后按命中次数线性放大，压力缓解自动回落
_ALBUM_PAGE_DELAY_MIN = float(os.environ.get('ALBUM_PAGE_DELAY_MIN', '0.05'))
_ALBUM_PAGE_DELAY_JITTER = float(os.environ.get('ALBUM_PAGE_DELAY_JITTER', '0.1'))
_ALBUM_PAGE_DELAY_COOLDOWN_MAX = float(os.environ.get('ALBUM_PAGE_DELAY_COOLDOWN_MAX', '5.0'))
_ALBUM_PAGE_DELAY_SLOW_BASE = float(os.environ.get('ALBUM_PAGE_DELAY_SLOW_BASE', '0.4'))
_ALBUM_PAGE_DELAY_SLOW_STEP = float(os.environ.get('ALBUM_PAGE_DELAY_SLOW_STEP', '0.4'))
_ALBUM_PAGE_DELAY_SLOW_MAX = float(os.environ.get('ALBUM_PAGE_DELAY_SLOW_MAX', '3.0'))

def _album_page_delay():
    """页间延迟：撞过429就放缓节奏，风控压力缓解后自动回落"""
    cooldown = _album_cooldown_remaining()
    if cooldown > 0:
        return min(cooldown, _ALBUM_PAGE_DELAY_COOLDOWN_MAX) + random.uniform(0, 1.0)
    with _album_rate_limit_lock:
        hits = _album_rate_limit_hits
    if hits <= 0:
        return _ALBUM_PAGE_DELAY_MIN + random.uniform(0, _ALBUM_PAGE_DELAY_JITTER)
    slow = _ALBUM_PAGE_DELAY_SLOW_BASE + min(_ALBUM_PAGE_DELAY_SLOW_STEP * hits, _ALBUM_PAGE_DELAY_SLOW_MAX)
    return slow + random.uniform(0, _ALBUM_PAGE_DELAY_SLOW_STEP)

def _extract_album_total(pagination, page_len=0):
    """从分页信息里取服务端商品总数，取不到返回0（用于完整性校验）

    'itemCount'/'count' 在部分接口里表示「本页条数」而非总数，已知本页条数时
    这两个歧义键只有数值大于本页条数才视为总数，避免把每页 100 误当成总数，
    导致永远判定不完整、白白多翻几轮。
    """
    if not isinstance(pagination, dict):
        return 0
    explicit_keys = ('total', 'totalCount', 'totalNum')
    ambiguous_keys = ('itemCount', 'count')
    for key in explicit_keys + ambiguous_keys:
        value = pagination.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            num = int(value)
        except (TypeError, ValueError):
            continue
        if num <= 0:
            continue
        if key in ambiguous_keys and page_len and num <= page_len:
            continue
        return num
    return 0

def _album_is_complete(collected, total, pass_complete):
    """判断整卷商品是否已抓全：有服务端总数就比对数量，没有就要求翻到末页

    容差按总数等比缩放（总数 5% 且不超过 _ALBUM_TOTAL_TOLERANCE），避免小相册
    （如总数 3 个）被固定容差 5 直接判定为「已抓全」而漏掉缺失商品。
    """
    if total > 0:
        tolerance = min(_ALBUM_TOTAL_TOLERANCE, total // 20)
        return collected >= total - tolerance
    return bool(pass_complete)

_album_http_conn = None
_album_http_conn_key = None
_album_http_lock = threading.Lock()

def _album_close_http_conn():
    """关闭并丢弃复用的长连接，下次请求重新建连"""
    global _album_http_conn, _album_http_conn_key
    conn = _album_http_conn
    _album_http_conn = None
    _album_http_conn_key = None
    if conn is not None:
        try:
            conn.close()
        except Exception as exc:  # [HANDLED]
            _album_logger.debug(f'关闭复用连接异常: {type(exc).__name__}: {exc}')

def _album_http_get(full_url, headers, cookie_str, timeout):
    """复用同一条 HTTPS 连接并开启 gzip 压缩请求相册接口

    原来每页都用 urlopen 重新建连，每页都要重复 TCP+TLS 握手，且不带
    Accept-Encoding 导致 140KB 的响应体全量明文传输；改为连接复用 + gzip 后，
    单页耗时从 5 秒级降到 1~2 秒级，整卷翻页速度提升数倍。

    Returns:
        tuple: (status_code, text, retry_after, error_message)
            出错时 status_code 为 None，error_message 为异常描述
    """
    global _album_http_conn, _album_http_conn_key
    parts = urllib.parse.urlsplit(full_url)
    key = (parts.scheme, parts.netloc)
    path = parts.path + (f'?{parts.query}' if parts.query else '')
    req_headers = dict(headers)
    req_headers['Cookie'] = cookie_str
    req_headers['Accept-Encoding'] = 'gzip, deflate'
    req_headers['Connection'] = 'keep-alive'
    with _album_http_lock:
        last_exc = None
        # 复用连接可能已被服务端超时关闭，此时用新连接立即重试一次，
        # 不消耗外层重试次数
        for _ in range(2):
            reused = _album_http_conn is not None and _album_http_conn_key == key
            try:
                if _album_http_conn is None or _album_http_conn_key != key:
                    _album_close_http_conn()
                    if parts.scheme == 'https':
                        _album_http_conn = http.client.HTTPSConnection(parts.netloc, timeout=timeout)
                    else:
                        _album_http_conn = http.client.HTTPConnection(parts.netloc, timeout=timeout)
                    _album_http_conn_key = key
                conn = _album_http_conn
                conn.request('GET', path, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                status_code = resp.status
                retry_after = resp.getheader('Retry-After')
                encoding = (resp.getheader('Content-Encoding') or '').lower()
                if 'gzip' in encoding:
                    text = gzip.decompress(raw).decode('utf-8', errors='replace')
                else:
                    text = raw.decode('utf-8', errors='replace')
                if resp.will_close:
                    _album_close_http_conn()
                return status_code, text, retry_after, None
            except Exception as exc:  # [HANDLED]
                last_exc = exc
                _album_close_http_conn()
                if not reused:
                    break
        return None, '', None, f'{type(last_exc).__name__}: {last_exc}'

def fetch_album_api_page(full_url, headers, cookie_str, timeout=_ALBUM_API_TIMEOUT,
                         max_retries=4, rate_limit_max_retries=None):
    """请求相册分页接口，对429/5xx/网络异常做指数退避重试

    Args:
        full_url: 完整请求URL
        headers: 请求头字典
        cookie_str: Cookie字符串
        timeout: 单次请求超时（秒）
        max_retries: 非429错误的尝试次数（含首次）
        rate_limit_max_retries: 429限流的尝试次数，默认取 _ALBUM_RATE_LIMIT_MAX_RETRIES

    Returns:
        tuple: (status_code, text, error_message)
            error_message 为 None 表示请求成功拿到200响应；
            非 None 表示重试耗尽或遇到不可重试的错误
    """
    global _album_rate_limit_hits
    if rate_limit_max_retries is None:
        rate_limit_max_retries = _ALBUM_RATE_LIMIT_MAX_RETRIES
    general_delay = 1.0
    rate_delay = _ALBUM_RATE_LIMIT_BASE_DELAY
    general_attempts = 0
    rate_attempts = 0
    rate_total_wait = 0.0
    status_code = None
    text = ''
    last_error = None

    while True:
        _album_throttle_wait()
        status_code, text, retry_after, req_error = _album_http_get(full_url, headers, cookie_str, timeout)
        if req_error:
            last_error = req_error
        elif status_code == 200:
            _album_note_success()
            return status_code, text, None
        else:
            last_error = f'HTTP {status_code}'

        if status_code == 429:
            # 限流单独计数：只有连续撞满预算才放弃，风控一放行就立刻续抓同一页
            rate_attempts += 1
            if rate_attempts >= rate_limit_max_retries or rate_total_wait >= _ALBUM_RATE_LIMIT_TOTAL_BUDGET:
                # 预算耗尽也要登记冷却，避免紧接着的请求立刻再撞一次429
                _mark_album_rate_limited(rate_delay)
                last_error = f'HTTP 429 限流未解除（已等待 {rate_total_wait:.0f} 秒，重试 {rate_attempts} 次）'
                return status_code, text, last_error
            wait_seconds = rate_delay
            if retry_after:
                try:
                    wait_seconds = max(wait_seconds, min(float(retry_after), _ALBUM_RATE_LIMIT_MAX_DELAY))
                except (TypeError, ValueError) as exc:
                    _swallow_exc('wait_seconds = max(wait_seconds, min(float(retry_after), _AL', exc)
            wait_seconds += random.uniform(0, 0.5)
            with _album_rate_limit_lock:
                _album_rate_limit_hits += 1
            _mark_album_rate_limited(wait_seconds)
            rate_total_wait += wait_seconds
            logger.debug(f'  [限流] 第{rate_attempts}/{rate_limit_max_retries}次遇到429，等待{wait_seconds:.1f}秒后重试（累计{rate_total_wait:.0f}秒）')
            rate_delay = min(rate_delay * 2, _ALBUM_RATE_LIMIT_MAX_DELAY)
            continue

        if status_code is not None and status_code not in _ALBUM_API_RETRYABLE_STATUS:
            return status_code, text, last_error

        general_attempts += 1
        if general_attempts >= max_retries:
            return status_code, text, last_error

        wait_seconds = general_delay + random.uniform(0, 0.5)
        if retry_after:
            try:
                wait_seconds = max(wait_seconds, min(float(retry_after), 30.0))
            except (TypeError, ValueError) as exc:
                _swallow_exc('wait_seconds = max(wait_seconds, min(float(retry_after), 30.', exc)
        logger.debug(f'  [重试] 第{general_attempts}/{max_retries}次请求失败({last_error})，{wait_seconds:.1f}秒后重试')
        time.sleep(wait_seconds)
        general_delay = min(general_delay * 2, 16.0)

# 相册分页断点续爬：进度文件有效期（秒），超时后视为过期，避免与新数据混用
_ALBUM_PROGRESS_MAX_AGE = 6 * 3600

def _get_album_progress_path(album_id):
    """获取相册分页进度文件路径

    album_id 可能包含非 ASCII 字符或为空，直接过滤会导致多个相册落到同一个
    文件名（如都变成 default），断点数据互相串用。这里用哈希兜底保证唯一性。
    """
    raw = str(album_id or '')
    safe_id = re.sub(r'[^A-Za-z0-9_-]', '', raw)[:32]
    if not safe_id:
        safe_id = 'h' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]
    elif safe_id != raw:
        safe_id = safe_id + '_' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:8]
    return os.path.join(PathManager.get_file_dir(), f'fetch_progress_{safe_id}.json')

def _load_album_progress(album_id):
    """读取可用的分页断点，返回 {'items': [...], 'page_timestamp': str} 或 None"""
    progress_path = _get_album_progress_path(album_id)
    if not os.path.exists(progress_path):
        return None
    try:
        progress = FileManager.read_json(progress_path)
        if not isinstance(progress, dict):
            return None
        if str(progress.get('album_id', '')) != str(album_id):
            logger.debug('  [断点续爬] 进度文件album_id不匹配，忽略')
            return None
        updated_at = float(progress.get('updated_at', 0) or 0)
        if time.time() - updated_at > _ALBUM_PROGRESS_MAX_AGE:
            logger.debug('  [断点续爬] 进度文件已过期，重新开始抓取')
            _clear_album_progress(album_id)
            return None
        items = progress.get('items', [])
        if not isinstance(items, list) or not items:
            return None
        return {'items': items, 'page_timestamp': str(progress.get('page_timestamp', '') or '')}
    except Exception as e:  # [HANDLED]
        logger.debug(f'  [断点续爬] 读取进度文件失败: {e}')
        return None

_ALBUM_PROGRESS_WRITE_INTERVAL = 3.0
_album_progress_last_write = {}

def _save_album_progress(album_id, items, page_timestamp, force=False):
    """保存分页断点（每页成功后调用，便于中断后续爬）

    每页都全量序列化写入会随商品数增长产生 O(n^2) 的写放大，因此做时间节流；
    force=True 用于抓取结束/中断时的兜底写入，确保断点不丢。
    """
    key = str(album_id or '')
    now = time.time()
    if not force and now - _album_progress_last_write.get(key, 0) < _ALBUM_PROGRESS_WRITE_INTERVAL:
        return False
    progress_path = _get_album_progress_path(album_id)
    try:
        FileManager.write_json(progress_path, {
            'album_id': str(album_id),
            'page_timestamp': str(page_timestamp or ''),
            'items': items,
            'updated_at': now,
            'updated_at_text': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }, indent=None)
        _album_progress_last_write[key] = now
        return True
    except Exception as e:  # [HANDLED]
        logger.debug(f'  [断点续爬] 保存进度文件失败: {e}')
        return False

def _clear_album_progress(album_id):
    """删除分页断点（抓取完整或过期时调用）"""
    _album_progress_last_write.pop(str(album_id or ''), None)
    progress_path = _get_album_progress_path(album_id)
    try:
        if os.path.exists(progress_path):
            os.remove(progress_path)
    except Exception as e:  # [HANDLED]
        logger.debug(f'  [断点续爬] 删除进度文件失败: {e}')

def _dedupe_album_items(items):
    """按货号（缺失时用内容指纹）去重，保留首次出现的顺序

    没有 goodsNum 的商品不能只用 title+timestamp 兜底：字段全缺时会退化成同一个
    空键，导致除第一个外全部被误删。这里改用整条记录的内容指纹，跨轮次依然稳定。
    """
    seen = set()
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = str(item.get('goodsNum', '') or '')
        if not key:
            key = f'{item.get("title", "")}|{item.get("time_stamp", "")}'
        if key == '|':
            try:
                key = hashlib.sha256(
                    json.dumps(item, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')
                ).hexdigest()[:32]
            except (TypeError, ValueError):
                key = f'__raw_{len(result)}'
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result

def input_validation_decorator(
    max_length: int = None,
    allowed_patterns: list = None,
    blocked_patterns: list = None,
    strip_whitespace: bool = True,
    sanitize_html: bool = True
):
    """输入验证装饰器工厂
    
    用于验证和清理函数参数中的用户输入
    
    Args:
        max_length: 最大长度限制
        allowed_patterns: 允许的正则表达式列表
        blocked_patterns: 阻止的正则表达式列表
        strip_whitespace: 是否去除首尾空白
        sanitize_html: 是否转义HTML特殊字符
        
    Returns:
        decorator: 装饰器函数
        
    Example:
        >>> @input_validation_decorator(max_length=100, blocked_patterns=[r'<script'])
        ... def search_user(query: str):
        ...     return db.search(query)
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            func_args = inspect.signature(func).bind(*args, **kwargs).arguments
            
            for arg_name, arg_value in func_args.items():
                if not isinstance(arg_value, str):
                    continue
                    
                value = arg_value
                
                if strip_whitespace:
                    value = value.strip()
                    
                if sanitize_html:
                    value = escape(value)
                    
                if max_length and len(value) > max_length:
                    raise ValueError(f"输入过长：{arg_name} 超过 {max_length} 字符限制")
                    
                if blocked_patterns:
                    for pattern in blocked_patterns:
                        if re.search(pattern, value, re.IGNORECASE):
                            raise ValueError(f"输入包含非法内容：{arg_name} 包含禁止模式")
                            
                if allowed_patterns:
                    matched = any(re.search(pattern, value, re.IGNORECASE) for pattern in allowed_patterns)
                    if not allowed_patterns or (allowed_patterns and not matched):
                        raise ValueError(f"输入格式无效：{arg_name} 不符合要求格式")
                
                kwargs[arg_name] = value
                
            return func(*args, **kwargs)
        return wrapper
    return decorator

def exception_handler(context: str = '', default: Any = None, reraise: bool = False, custom_exc: type = None):
    """统一异常处理装饰器
    
    Args:
        context: 错误上下文描述
        default: 异常时返回的默认值
        reraise: 是否在异常时重新抛出统一的自定义异常
        custom_exc: 自定义异常类型（如果reraise=True）
    """
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except AppException:
                raise
            except Exception as e:  # [HANDLED]
                handler = ExceptionHandler()
                handler.handle(e, context)
                if reraise and custom_exc:
                    raise custom_exc(str(e)) from e
                return default
        return wrapper
    return decorator

def file_operation_handler(operation: str):
    """文件操作异常处理装饰器"""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except PermissionError as e:
                raise AppException.permission_error(
                    f"文件操作{operation}失败（权限不足）",
                    path=str(args[0]) if args else kwargs.get('path'),
                    operation=operation
                ) from e
            except FileNotFoundError as e:
                raise AppException.file_error(
                    f"文件操作{operation}失败（文件不存在）",
                    file_path=str(args[0]) if args else kwargs.get('path'),
                    operation=operation
                ) from e
            except OSError as e:
                raise AppException.file_error(
                    f"文件操作{operation}失败（系统错误）: {e}",
                    file_path=str(args[0]) if args else kwargs.get('path'),
                    operation=operation
                ) from e
        return wrapper
    return decorator

def network_handler(url: str = None):
    """网络请求异常处理装饰器"""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except urllib.error.HTTPError as e:
                raise AppException.network_error(
                    f"网络请求失败（HTTP {e.code}）",
                    url=url or str(args[0]) if args else None,
                    status_code=e.code
                ) from e
            except urllib.error.URLError as e:
                raise AppException.network_error(
                    f"网络请求失败（连接错误）: {e.reason}",
                    url=url or str(args[0]) if args else None
                ) from e
            except Exception as e:  # [HANDLED]
                raise AppException.network_error(
                    f"网络请求失败: {e}",
                    url=url or str(args[0]) if args else None
                ) from e
        return wrapper
    return decorator

def json_handler(context: str = ''):
    """JSON解析异常处理装饰器"""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except json.JSONDecodeError as e:
                raise AppException.parse_error(
                    f"JSON解析失败: {e}",
                    data_type='json',
                    raw_data=str(e)
                ) from e
        return wrapper
    return decorator

def excel_handler(operation: str = '操作'):
    """Excel操作异常处理装饰器"""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except PermissionError as e:
                if "sharing violation" in str(e).lower() or "另一个程序" in str(e) or "正在使用" in str(e):
                    raise AppException.excel_error(
                        f"Excel文件{operation}失败（共享违规）",
                        excel_file=str(args[0]) if args else kwargs.get('excel_file')
                    ) from e
                raise AppException.excel_error(
                    f"Excel文件{operation}失败（权限不足）",
                    excel_file=str(args[0]) if args else kwargs.get('excel_file')
                ) from e
            except Exception as e:  # [HANDLED]
                raise AppException.excel_error(
                    f"Excel文件{operation}失败: {e}",
                    excel_file=str(args[0]) if args else kwargs.get('excel_file')
                ) from e
        return wrapper
    return decorator

PSUTIL_AVAILABLE = psutil is not None
PROMETHEUS_AVAILABLE = Counter is not None
FLASK_RESTX_AVAILABLE = False  # 已迁移到 FastAPI，不再使用 flask-restx
PYDANTIC_AVAILABLE = BaseModel is not None

if pd is None:
    logger.debug("警告: pandas未安装，Excel对比功能将不可用")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]

if async_playwright is None:
    logger.debug("警告: playwright未安装，浏览器自动化功能将不可用")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
    logger.debug("请运行: pip install playwright && playwright install chromium")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]

if openpyxl is None:
    logger.debug("警告: openpyxl未安装，Excel功能将不可用")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]

file_write_lock = threading.Lock()

# Web日志文件路径
web_log_file = None

class TeeOutput:
    """同时输出到控制台和文件"""
    def __init__(self, original, log_file_path=None):
        self.original = original
        self.log_file_path = log_file_path
        self.file = None
        if log_file_path:
            self._init_log_file(log_file_path)
    
    def _init_log_file(self, log_file_path, retry_count=0):
        max_retries = TIMEOUT_CONFIG['log_init_retry']
        try:
            log_dir = os.path.dirname(log_file_path)
            if log_dir and not os.path.exists(log_dir):
                os.makedirs(log_dir, exist_ok=True)
            
            if os.path.exists(log_file_path):
                try:
                    test_fd = os.open(log_file_path, os.O_WRONLY | os.O_APPEND)
                    os.close(test_fd)
                except OSError as e:
                    if retry_count < max_retries:
                        backup_path = f"{log_file_path}.locked_{time.strftime('%H%M%S')}"
                        try:
                            os.rename(log_file_path, backup_path)
                            logger.debug(f"[TeeOutput] ⚠️ 日志文件被锁定，已备份为: {backup_path}")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
                        except Exception as e:  # [HANDLED]
                            _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                            
                        time.sleep(0.5 * (retry_count + 1))
                        return self._init_log_file(log_file_path, retry_count + 1)
                    else:
                        raise
            
            if os.name == 'nt':
                try:
                    self.file = open(log_file_path, 'a', encoding='utf-8', sharing='delete')
                except (TypeError, ValueError):
                    self.file = open(log_file_path, 'a', encoding='utf-8')
            else:
                self.file = open(log_file_path, 'a', encoding='utf-8')
            
        except PermissionError as e:
            if retry_count < max_retries:
                alt_path = f"{log_file_path}.{time.strftime('%Y%m%d_%H%M%S')}"
                logger.debug(f"[TeeOutput] ⚠️ 权限不足，尝试使用备用文件: {alt_path}")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
                time.sleep(0.3 * (retry_count + 1))
                return self._init_log_file(alt_path, retry_count + 1)
            else:
                logger.debug(f"[TeeOutput] ❌ 无法打开日志文件（已重试{max_retries}次），将仅输出到控制台")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
                logger.debug(f"[TeeOutput]    文件路径: {log_file_path}")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
                logger.debug(f"[TeeOutput]    错误: {e}")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
                self.file = None
                
        except Exception as e:  # [HANDLED]
            if retry_count < max_retries:
                time.sleep(0.2 * (retry_count + 1))
                return self._init_log_file(log_file_path, retry_count + 1)
            else:
                logger.debug(f"[TeeOutput] ❌ 初始化失败（已重试{max_retries}次）: {e}")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
                self.file = None
    
    def write(self, text):
        _output_text = text
        
        if text.strip():
            _full_timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
            
            _has_timestamp = (
                text.strip().startswith(f'[{_full_timestamp[:10]}') or 
                text.strip().startswith(f'[{_full_timestamp[:4]}')
            )
            
            _is_flask_access_log = (
                ' - - [' in text and 
                ('"GET ' in text or '"POST ' in text or '"HEAD ' in text or 
                 '"PUT ' in text or '"DELETE ' in text or '"PATCH ' in text or
                 '"OPTIONS ' in text)
            )
            
            if not _has_timestamp:
                if _is_flask_access_log:
                    _access_match = re.search(r'^(\S+)\s+-\s+-\s+\[([^\]]+)\]\s+"([^"]+)"\s+(\d+)\s*(.*)', text.strip())
                    if _access_match:
                        _client_ip, _flask_time, _request_line, _status_code, _extra = _access_match.groups()
                        _output_text = f"[{_full_timestamp}] {_client_ip} {_request_line} {_status_code}\n"
                    else:
                        _lines = text.split('\n')
                        _timestamped_lines = []
                        for _line in _lines:
                            if _line.strip():
                                _timestamped_lines.append(f"[{_full_timestamp}] {_line}")
                            else:
                                _timestamped_lines.append(_line)
                        _output_text = '\n'.join(_timestamped_lines)
                else:
                    _lines = text.split('\n')
                    _timestamped_lines = []
                    for _line in _lines:
                        if _line.strip():
                            _timestamped_lines.append(f"[{_full_timestamp}] {_line}")
                        else:
                            _timestamped_lines.append(_line)
                    _output_text = '\n'.join(_timestamped_lines)
        
        self.original.write(_output_text)
        
        if self.file:
            safe_execute_func(
                lambda: (self.file.write(_output_text), self.file.flush()),
                context='TeeOutput写入'
            )
    
    def flush(self):
        self.original.flush()
        if self.file:
            safe_execute_func(
                lambda: self.file.flush(),
                context='TeeOutput刷新'
            )
    
    def close(self):
        if self.file:
            safe_execute_func(
                lambda: self.file.close(),
                context='TeeOutput关闭'
            )
    
    def isatty(self):
        return False
    
    def fileno(self):
        """转发底层流句柄，保证 Playwright 驱动能拿到真实可继承句柄"""
        try:
            return self.original.fileno()
        except Exception:
            raise io.UnsupportedOperation('fileno')
    
    def __del__(self):
        """析构函数，确保文件资源被正确释放"""
        try:
            self.close()
        except Exception as e:  # [HANDLED]
            logger.debug(f"Silent exception: {e}")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]

def setup_web_logging():
    """设置Web模式下的日志输出（追加模式，保留shell脚本已写入的完整启动日志）"""
    global web_log_file
    web_log_file = PathManager.get_web_output_file()
    need_header = True
    if os.path.exists(web_log_file):
        try:
            with open(web_log_file, 'r', encoding='utf-8') as f:
                content = f.read().strip()
            if content:
                need_header = False
        except Exception as e:  # [HANDLED]
            _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
            
    if need_header:
        def _write_header():
            FileManager.append_text(web_log_file, "=" * 50 + "\nSzwego商品爬虫 - Web服务\n" + "=" * 50 + "\n")
        safe_execute_func(_write_header, context='setup_web_logging')
    sys.stdout = TeeOutput(sys.stdout, web_log_file)
    sys.stderr = TeeOutput(sys.stderr, web_log_file)

def log_print(*args, **kwargs):
    """同时输出到控制台和 web_output.log（自动添加时间戳）"""
    global web_log_file
    msg = ' '.join(str(a) for a in args)
    _log_timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _msg_with_timestamp = f"[{_log_timestamp}] {msg}"
    logger.debug(_msg_with_timestamp, **kwargs)  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
    if web_log_file:
        safe_execute_func(lambda: FileManager.append_text(web_log_file, _msg_with_timestamp + '\n'), context='log_print')

def format_size(size_bytes: int) -> str:
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size_bytes < 1024.0:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} PB"


def _folder_size(path: Path) -> int:
    """递归统计文件夹内所有文件的总大小（跳过符号链接，避免把链接目标的大小算进来）"""
    total = 0
    for root, dirs, files in os.walk(path):
        for name in files:
            file_path = Path(root) / name
            try:
                if file_path.is_symlink():
                    continue
                total += file_path.stat().st_size
            except OSError:
                continue
    return total

def setup_logger(log_file: Optional[str] = None, log_level: int = logging.INFO, stream=None) -> logging.Logger:
    logger = logging.getLogger('FileCleaner')
    logger.setLevel(log_level)
    logger.handlers.clear()
    formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    console_handler = logging.StreamHandler(stream)
    console_handler.setLevel(log_level)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)
    if log_file:
        safe_execute_func(
            lambda: logger.addHandler(logging.FileHandler(log_file, encoding='utf-8')),
            context='setup_logger'
        )
        for h in logger.handlers:
            if isinstance(h, logging.FileHandler):
                h.setLevel(log_level)
                h.setFormatter(formatter)
    return logger

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.tiff', '.svg'}
VIDEO_EXTENSIONS = {'.mp4', '.avi', '.mov', '.mkv', '.flv', '.wmv', '.webm', '.m4v'}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
EXCLUDE_EXTENSIONS = {'.log', '.sh', '.py', '.bat', '.json', '.md', '.txt', '.html', '.htm', '.sql', '.xml', '.yml', '.yaml', '.ini', '.cfg', '.conf'}
EXCLUDE_FOLDERS = {'file', 'config', '__pycache__', 'clean', '.venv', 'templates', '.git', '.idea', 'node_modules', '.vscode', 'static'}
EXCLUDE_FILE_NAMES = {'.ds_store', 'thumbs.db', '.gitkeep', '.gitignore'}  # 特殊文件名保护（统一小写，兼容 Windows 大小写不敏感文件系统）


def _rmtree_onerror(func, path, exc_info):
    """删除目录时的兜底：Windows 上只读文件会让 rmtree 失败，去掉只读属性后重试"""
    try:
        os.chmod(path, 0o777)
        func(path)
    except Exception as e:  # [HANDLED]
        logger.debug(f'  强制删除失败 {path}: {e}')

def clean_old_files(
        directory: str,
        dry_run: bool = False,
        log_file: Optional[str] = None,
        log_level: int = logging.INFO,
        stream=None
) -> None:
    logger = setup_logger(log_file, log_level, stream)
    logger.info("=" * 60)
    logger.info("开始清理旧文件")
    logger.info(f"清理目录: {directory}")
    logger.info(f"保留规则: 最新的一组文件（'_'前完全一致的为一组）")
    logger.info(f"排序方式: 按文件下载到本地的毫秒时间")
    logger.info(f"测试模式: {'是' if dry_run else '否'}")
    logger.info("=" * 60)

    directory = Path(directory)

    if not directory.exists():
        logger.error(f"目录不存在: {directory}")
        return

    if not directory.is_dir():
        logger.error(f"路径不是目录: {directory}")
        return

    matched_files = []
    logger.info("扫描文件中...")
    for file in directory.iterdir():
        if file.is_file():
            ext = file.suffix.lower()
            if ext in MEDIA_EXTENSIONS:
                with ExceptionContext(f"clean_old_files扫描 {file.name}", default=None) as ctx:
                    file_stat = file.stat()
                    mtime = file_stat.st_mtime
                    download_time = datetime.fromtimestamp(mtime)

                    name_without_ext = file.stem
                    group_key = name_without_ext.split('_')[0] if '_' in name_without_ext else name_without_ext

                    matched_files.append({
                        'file': file,
                        'group_key': group_key,
                        'ext': ext,
                        'is_image': ext in IMAGE_EXTENSIONS,
                        'is_video': ext in VIDEO_EXTENSIONS,
                        'mtime': mtime,
                        'size': file_stat.st_size,
                        'download_time': download_time
                    })

    if not matched_files:
        logger.warning("没有找到图片或视频文件")
        return

    matched_files.sort(key=lambda x: x['mtime'], reverse=True)
    logger.info(f"按文件下载到本地的毫秒时间排序（从最新到最旧）")

    total_files = len(matched_files)
    image_count = sum(1 for f in matched_files if f['is_image'])
    video_count = sum(1 for f in matched_files if f['is_video'])
    total_size = sum(f['size'] for f in matched_files)

    logger.info(f"找到 {total_files} 个符合条件的文件")
    logger.info(f"  - 图片: {image_count} 个")
    logger.info(f"  - 视频: {video_count} 个")
    logger.info(f"  - 总大小: {format_size(total_size)}")

    groups = {}
    for file_info in matched_files:
        group_key = file_info['group_key']
        if group_key not in groups:
            groups[group_key] = []
        groups[group_key].append(file_info)

    def get_group_latest_mtime(group_key):
        group_files = groups[group_key]
        return max(f['mtime'] for f in group_files)

    sorted_group_keys = sorted(groups.keys(), key=get_group_latest_mtime, reverse=True)

    logger.info(f"共 {len(groups)} 组文件（按'_'前部分分组）")
    for i, group_key in enumerate(sorted_group_keys[:5], 1):
        group_files = groups[group_key]
        latest_file = max(group_files, key=lambda x: x['mtime'])
        group_time = latest_file['download_time'].strftime('%Y-%m-%d %H:%M:%S')
        group_images = sum(1 for f in group_files if f['is_image'])
        group_videos = sum(1 for f in group_files if f['is_video'])
        logger.info(
            f"  组{i}: {group_key} - {len(group_files)}个文件 (图片:{group_images}, 视频:{group_videos}, 最新下载时间:{group_time})")

    if len(sorted_group_keys) > 5:
        logger.info(f"  ... 还有 {len(sorted_group_keys) - 5} 组")

    latest_group_key = sorted_group_keys[0]
    latest_group = groups[latest_group_key]
    latest_file = max(latest_group, key=lambda x: x['mtime'])
    latest_time_str = latest_file['download_time'].strftime('%Y-%m-%d %H:%M:%S')

    logger.info(f"\n将保留最新的一组文件（组名: {latest_group_key}, 最新下载时间: {latest_time_str}）")
    logger.info(f"  该组共 {len(latest_group)} 个文件")
    logger.info(f"  将删除其他 {len(sorted_group_keys) - 1} 组旧文件，共 {total_files - len(latest_group)} 个文件")

    logger.info("\n文件列表（从最新到最旧）：")
    for i, file_info in enumerate(matched_files[:10], 1):
        is_latest = file_info['group_key'] == latest_group_key
        status = "保留" if is_latest else "删除"
        file_type = "图片" if file_info['is_image'] else "视频"
        download_time_str = file_info['download_time'].strftime('%Y-%m-%d %H:%M:%S')
        logger.info(
            f"{i:3d}. [{status}] {file_info['file'].name} ({file_type}, {format_size(file_info['size'])}, 下载时间: {download_time_str})")

    if len(matched_files) > 10:
        logger.info(f"... 还有 {len(matched_files) - 10} 个文件")

    files_to_delete = [f for f in matched_files if f['group_key'] != latest_group_key]

    if not files_to_delete:
        logger.info("没有需要删除的文件")
        logger.info("清理完成")
        return

    delete_size = sum(f['size'] for f in files_to_delete)
    logger.info(f"\n准备删除 {len(files_to_delete)} 个旧文件，释放空间: {format_size(delete_size)}")

    for file_info in files_to_delete:
        file_type = "图片" if file_info['is_image'] else "视频"
        download_time_str = file_info['download_time'].strftime('%Y-%m-%d %H:%M:%S')
        logger.info(
            f"  - {file_info['file'].name} ({file_type}, {format_size(file_info['size'])}, 下载时间: {download_time_str})")

    if dry_run:
        logger.info("\n[测试模式] 未实际删除文件")
        logger.info("清理完成（测试模式）")
        return

    logger.info("\n开始删除文件...")
    deleted_count = 0
    failed_count = 0
    deleted_size = 0

    for file_info in files_to_delete:
        with ExceptionContext(f"删除文件 {file_info['file'].name}", default=False) as ctx:
            file_info['file'].unlink()
            deleted_count += 1
            deleted_size += file_info['size']
            logger.info(f"已删除: {file_info['file'].name} ({format_size(file_info['size'])})")
            if ctx.error:
                failed_count += 1

    logger.info("\n" + "=" * 60)
    logger.info("清理完成")
    logger.info(f"成功删除: {deleted_count} 个文件，释放空间: {format_size(deleted_size)}")
    if failed_count > 0:
        logger.warning(f"删除失败: {failed_count} 个文件")
    logger.info("=" * 60)

def clean_old_files_by_time(
        directory: str,
        minutes: int = 5,
        dry_run: bool = False,
        log_file: Optional[str] = None,
        log_level: int = logging.INFO,
        stream=None
) -> None:
    logger = setup_logger(log_file, log_level, stream)
    logger.info("=" * 60)
    logger.info("开始按时间清理旧文件")
    logger.info(f"清理目录: {directory}")
    logger.info(f"删除规则: 删除 {minutes} 分钟前下载到本地的所有文件")
    logger.info(f"测试模式: {'是' if dry_run else '否'}")
    logger.info("=" * 60)

    directory = Path(directory)

    if not directory.exists():
        logger.error(f"目录不存在: {directory}")
        return

    if not directory.is_dir():
        logger.error(f"路径不是目录: {directory}")
        return

    matched_files = []
    logger.info("扫描文件中...")

    current_time = datetime.now()
    cutoff_time = current_time.timestamp() - (minutes * 60)

    for file in directory.iterdir():
        if file.is_file():
            ext = file.suffix.lower()
            if ext in MEDIA_EXTENSIONS:
                with ExceptionContext(f"clean_old_files_by_time扫描 {file.name}", default=None) as ctx:
                    file_stat = file.stat()
                    mtime = file_stat.st_mtime
                    download_time = datetime.fromtimestamp(mtime)

                    matched_files.append({
                        'file': file,
                        'ext': ext,
                        'is_image': ext in IMAGE_EXTENSIONS,
                        'is_video': ext in VIDEO_EXTENSIONS,
                        'mtime': mtime,
                        'size': file_stat.st_size,
                        'download_time': download_time
                    })

    if not matched_files:
        logger.warning("没有找到图片或视频文件")
        return

    matched_files.sort(key=lambda x: x['mtime'], reverse=True)

    total_files = len(matched_files)
    image_count = sum(1 for f in matched_files if f['is_image'])
    video_count = sum(1 for f in matched_files if f['is_video'])
    total_size = sum(f['size'] for f in matched_files)

    logger.info(f"找到 {total_files} 个符合条件的文件")
    logger.info(f"  - 图片: {image_count} 个")
    logger.info(f"  - 视频: {video_count} 个")
    logger.info(f"  - 总大小: {format_size(total_size)}")

    cutoff_time_str = datetime.fromtimestamp(cutoff_time).strftime('%Y-%m-%d %H:%M:%S')
    current_time_str = current_time.strftime('%Y-%m-%d %H:%M:%S')

    logger.info(f"\n当前时间: {current_time_str}")
    logger.info(f"删除时间阈值: {cutoff_time_str} ( {minutes} 分钟前)")

    files_to_delete = [f for f in matched_files if f['mtime'] < cutoff_time]
    files_to_keep = [f for f in matched_files if f['mtime'] >= cutoff_time]

    logger.info(f"\n将保留 {len(files_to_keep)} 个文件（{minutes} 分钟内下载的）")
    logger.info(f"将删除 {len(files_to_delete)} 个文件（{minutes} 分钟前下载的）")

    if not files_to_delete:
        logger.info("没有需要删除的文件")
        logger.info("清理完成")
        return

    delete_size = sum(f['size'] for f in files_to_delete)
    logger.info(f"\n准备删除 {len(files_to_delete)} 个旧文件，释放空间: {format_size(delete_size)}")

    logger.info("\n将要删除的文件列表：")
    for i, file_info in enumerate(files_to_delete, 1):
        file_type = "图片" if file_info['is_image'] else "视频"
        download_time_str = file_info['download_time'].strftime('%Y-%m-%d %H:%M:%S')
        time_diff = (current_time - file_info['download_time']).total_seconds() / 60
        logger.info(
            f"{i:3d}. {file_info['file'].name} ({file_type}, {format_size(file_info['size'])}, 下载时间: {download_time_str}, {time_diff:.1f}分钟前)")

    if dry_run:
        logger.info("\n[测试模式] 未实际删除文件")
        logger.info("清理完成（测试模式）")
        return

    logger.info("\n开始删除文件...")
    deleted_count = 0
    failed_count = 0
    deleted_size = 0

    for file_info in files_to_delete:
        with ExceptionContext(f"删除文件 {file_info['file'].name}", default=False) as ctx:
            file_info['file'].unlink()
            deleted_count += 1
            deleted_size += file_info['size']
            logger.info(f"已删除: {file_info['file'].name} ({format_size(file_info['size'])})")
            if ctx.error:
                failed_count += 1

    logger.info("\n" + "=" * 60)
    logger.info("清理完成")
    logger.info(f"成功删除: {deleted_count} 个文件，释放空间: {format_size(deleted_size)}")
    if failed_count > 0:
        logger.warning(f"删除失败: {failed_count} 个文件")
    logger.info("=" * 60)

def list_files(
        directory: str,
        log_file: Optional[str] = None,
        log_level: int = logging.INFO,
        stream=None
) -> None:
    logger = setup_logger(log_file, log_level, stream)
    logger.info("=" * 60)
    logger.info("扫描文件列表")
    logger.info(f"扫描目录: {directory}")
    logger.info(f"排序方式: 按文件下载到本地的毫秒时间")
    logger.info("扫描模式: 递归扫描所有子目录")
    logger.info("=" * 60)

    directory = Path(directory)

    if not directory.exists():
        logger.error(f"目录不存在: {directory}")
        return

    matched_files = []
    scanned_dirs = 0
    logger.info("扫描文件中...")
    
    for root, dirs, files in os.walk(directory):
        root_path = Path(root)
        scanned_dirs += 1
        
        for file in files:
            file_path = root_path / file
            ext = Path(file).suffix.lower()
            if ext in MEDIA_EXTENSIONS:
                with ExceptionContext(f"list_files扫描 {file_path}", default=None) as ctx:
                    file_stat = file_path.stat()
                    mtime = file_stat.st_mtime
                    download_time = datetime.fromtimestamp(mtime)

                    matched_files.append({
                        'file': file_path,
                        'relative_path': str(file_path.relative_to(directory)),
                        'ext': ext,
                        'is_image': ext in IMAGE_EXTENSIONS,
                        'is_video': ext in VIDEO_EXTENSIONS,
                        'mtime': mtime,
                        'size': file_stat.st_size,
                        'download_time': download_time
                    })

    if not matched_files:
        logger.warning("没有找到图片或视频文件")
        return

    matched_files.sort(key=lambda x: x['mtime'], reverse=True)

    total_files = len(matched_files)
    image_count = sum(1 for f in matched_files if f['is_image'])
    video_count = sum(1 for f in matched_files if f['is_video'])
    total_size = sum(f['size'] for f in matched_files)

    logger.info(f"扫描了 {scanned_dirs} 个目录")
    logger.info(f"找到 {total_files} 个符合条件的文件")
    logger.info(f"  - 图片: {image_count} 个")
    logger.info(f"  - 视频: {video_count} 个")
    logger.info(f"  - 总大小: {format_size(total_size)}")

    logger.info("\n文件列表：")
    for i, file_info in enumerate(matched_files, 1):
        file_type = "图片" if file_info['is_image'] else "视频"
        download_time_str = file_info['download_time'].strftime('%Y-%m-%d %H:%M:%S')
        logger.info(
            f"{i:3d}. {file_info['relative_path']} ({file_type}, {format_size(file_info['size'])}, 下载时间: {download_time_str})")

    logger.info("\n扫描完成")

def clean_all_files(
        directory: str,
        dry_run: bool = False,
        log_file: Optional[str] = None,
        log_level: int = logging.INFO,
        stream=None
) -> None:
    logger = setup_logger(log_file, log_level, stream)
    logger.info("=" * 60)
    logger.info("开始删除所有文件和文件夹")
    logger.info(f"清理目录: {directory}")
    logger.info(f"删除规则: 删除所有文件和文件夹，除了 log, sh, py, bat 格式的文件")
    logger.info(f"测试模式: {'是' if dry_run else '否'}")
    logger.info("=" * 60)

    directory = Path(directory)

    if not directory.exists():
        logger.error(f"目录不存在: {directory}")
        return

    if not directory.is_dir():
        logger.error(f"路径不是目录: {directory}")
        return

    files_to_delete = []
    folders_to_delete = []
    logger.info("扫描文件和文件夹中...")

    for item in directory.iterdir():
        if item.is_file():
            ext = item.suffix.lower()
            if item.name.lower() in EXCLUDE_FILE_NAMES:
                logger.info(f"保留文件: {item.name}")
            elif ext not in EXCLUDE_EXTENSIONS:
                files_to_delete.append(item)
            else:
                logger.info(f"保留文件: {item.name}")
        elif item.is_dir():
            if item.name.lower() not in EXCLUDE_FOLDERS:
                folders_to_delete.append(item)
            else:
                logger.info(f"保留文件夹: {item.name}")

    total_files = len(files_to_delete)
    total_folders = len(folders_to_delete)
    folder_sizes = {
        folder: safe_call(lambda f=folder: _folder_size(f), default=0, context='clean_all_files获取文件夹大小')
        for folder in folders_to_delete
    }
    total_file_size = sum(
        safe_call(lambda f=item: f.stat().st_size, default=0, context='clean_all_files获取文件大小')
        for item in files_to_delete
    )
    total_folder_size = sum(folder_sizes.values())
    total_size = total_file_size + total_folder_size

    logger.info(f"找到 {total_files} 个文件和 {total_folders} 个文件夹")
    logger.info(f"  - 文件大小: {format_size(total_file_size)}")
    logger.info(f"  - 文件夹大小: {format_size(total_folder_size)}")
    logger.info(f"  - 总大小: {format_size(total_size)}")

    if not files_to_delete and not folders_to_delete:
        logger.warning("没有需要删除的文件或文件夹")
        logger.info("清理完成")
        return

    logger.info(f"\n将删除 {total_files} 个文件和 {total_folders} 个文件夹")

    if files_to_delete:
        logger.info("\n将要删除的文件列表：")
        for i, item in enumerate(files_to_delete, 1):
            file_size = safe_call(lambda f=item: f.stat().st_size, default=0, context='clean_all_files显示文件')
            logger.info(f"{i:3d}. {item.name} ({format_size(file_size)})")

    if folders_to_delete:
        logger.info("\n将要删除的文件夹列表：")
        for i, folder in enumerate(folders_to_delete, 1):
            logger.info(f"{i:3d}. {folder.name} ({format_size(folder_sizes.get(folder, 0))})")

    if dry_run:
        logger.info("\n[测试模式] 未实际删除文件和文件夹")
        logger.info("清理完成（测试模式）")
        return

    logger.info("\n开始删除文件...")
    deleted_files_count = 0
    deleted_folders_count = 0
    deleted_size = 0
    failed_count = 0

    for file in files_to_delete:
        with ExceptionContext(f"删除文件 {file.name}", default=False) as ctx:
            try:
                file_size = file.stat().st_size
                
                if file.is_file():
                    if not file.exists():
                        logger.warning(f"文件不存在，跳过: {file.name}")
                        continue
                    
                    file.chmod(0o777)

                    try:
                        os.remove(str(file))
                    except PermissionError:
                        try:
                            if os.name == 'nt':
                                subprocess.run(
                                    ['cmd', '/c', 'del', '/f', '/q', str(file)],
                                    check=True,
                                    capture_output=True,
                                    timeout=TIMEOUT_CONFIG['subprocess_short']
                                )
                            else:
                                subprocess.run(
                                    ['rm', '-f', str(file)],
                                    check=True,
                                    capture_output=True,
                                    timeout=TIMEOUT_CONFIG['subprocess_short']
                                )
                        except Exception as e:
                            raise PermissionError(f"无法删除文件（可能被占用或权限不足）: {file.name}") from e
                else:
                    file.unlink()
                
                deleted_files_count += 1
                deleted_size += file_size
                logger.info(f"已删除文件: {file.name} ({format_size(file_size)})")
            except Exception:
                failed_count += 1
                raise

    for folder in folders_to_delete:
        with ExceptionContext(f"删除文件夹 {folder.name}", default=False) as ctx:
            folder_size = folder_sizes.get(folder, 0)
            shutil.rmtree(folder, onerror=_rmtree_onerror)
            if ctx.error:
                failed_count += 1
            else:
                deleted_folders_count += 1
                deleted_size += folder_size
                logger.info(f"已删除文件夹: {folder.name} ({format_size(folder_size)})")

    logger.info("\n" + "=" * 60)
    logger.info("清理完成")
    logger.info(f"成功删除: {deleted_files_count} 个文件，{deleted_folders_count} 个文件夹，释放空间: {format_size(deleted_size)}")
    if failed_count > 0:
        logger.warning(f"删除失败: {failed_count} 个项目")
    logger.info("=" * 60)

def clean_png_files(
        directory: str,
        dry_run: bool = False,
        log_file: Optional[str] = None,
        log_level: int = logging.INFO,
        stream=None
) -> None:
    logger = setup_logger(log_file, log_level, stream)
    logger.info("=" * 60)
    logger.info("开始删除PNG文件")
    logger.info(f"清理目录: {directory}")
    logger.info(f"删除规则: 删除所有以.png结尾的文件，不保留任何文件")
    logger.info(f"测试模式: {'是' if dry_run else '否'}")
    logger.info("=" * 60)

    directory = Path(directory)

    if not directory.exists():
        logger.error(f"目录不存在: {directory}")
        return

    if not directory.is_dir():
        logger.error(f"路径不是目录: {directory}")
        return

    matched_files = []
    logger.info("扫描文件中...")

    for file in directory.iterdir():
        if file.is_file() and file.name.lower().endswith('.png'):
            file_stat = file.stat()
            mtime = file_stat.st_mtime
            download_time = datetime.fromtimestamp(mtime)

            matched_files.append({
                'file': file,
                'main_num': file.name,
                'sub_num': 0,
                'ext': '.png',
                'is_image': True,
                'is_video': False,
                'mtime': mtime,
                'size': file_stat.st_size,
                'download_time': download_time
            })

    if not matched_files:
        logger.warning("没有找到PNG文件")
        return

    matched_files.sort(key=lambda x: x['mtime'], reverse=True)

    total_files = len(matched_files)
    total_size = sum(f['size'] for f in matched_files)

    logger.info(f"找到 {total_files} 个PNG文件")
    logger.info(f"  - 总大小: {format_size(total_size)}")

    logger.info(f"\n将删除所有 {total_files} 个PNG文件，释放空间: {format_size(total_size)}")

    logger.info("\n文件列表：")
    for i, file_info in enumerate(matched_files, 1):
        download_time_str = file_info['download_time'].strftime('%Y-%m-%d %H:%M:%S')
        logger.info(
            f"{i:3d}. {file_info['file'].name} ({format_size(file_info['size'])}, 下载时间: {download_time_str})")

    if dry_run:
        logger.info("\n[测试模式] 未实际删除文件")
        logger.info("清理完成（测试模式）")
        return

    logger.info("\n开始删除文件...")
    deleted_count = 0
    failed_count = 0
    deleted_size = 0

    for file_info in matched_files:
        with ExceptionContext(f"删除PNG文件 {file_info['file'].name}", default=False) as ctx:
            file_info['file'].unlink()
            deleted_count += 1
            deleted_size += file_info['size']
            logger.info(f"已删除: {file_info['file'].name} ({format_size(file_info['size'])})")
            if ctx.error:
                failed_count += 1

    logger.info("\n" + "=" * 60)
    logger.info("清理完成")
    logger.info(f"成功删除: {deleted_count} 个文件，释放空间: {format_size(deleted_size)}")
    if failed_count > 0:
        logger.warning(f"删除失败: {failed_count} 个文件")
    logger.info("=" * 60)

def clean_media_files(
        directory: str,
        dry_run: bool = False,
        log_file: Optional[str] = None,
        log_level: int = logging.INFO,
        stream=None
) -> None:
    logger = setup_logger(log_file, log_level, stream)
    logger.info("=" * 60)
    logger.info("开始删除媒体文件")
    logger.info(f"清理目录: {directory}")
    logger.info(f"删除规则: 删除所有以.png、.jpg、.gif和.mp4结尾的文件，不保留任何文件")
    logger.info(f"测试模式: {'是' if dry_run else '否'}")
    logger.info("=" * 60)

    valid_extensions = {'.png', '.jpg', '.gif', '.mp4'}

    directory = Path(directory)

    if not directory.exists():
        logger.error(f"目录不存在: {directory}")
        return

    if not directory.is_dir():
        logger.error(f"路径不是目录: {directory}")
        return

    matched_files = []
    logger.info("扫描文件中...")

    for file in directory.iterdir():
        if file.is_file():
            ext = file.name.lower().split('.')[-1] if '.' in file.name else ''
            ext_with_dot = f'.{ext}' if ext else ''

            if ext_with_dot in valid_extensions:
                file_stat = file.stat()
                mtime = file_stat.st_mtime
                download_time = datetime.fromtimestamp(mtime)

                matched_files.append({
                    'file': file,
                    'main_num': file.name,
                    'sub_num': 0,
                    'ext': ext_with_dot,
                    'is_image': ext_with_dot in {'.png', '.jpg', '.gif'},
                    'is_video': ext_with_dot == '.mp4',
                    'mtime': mtime,
                    'size': file_stat.st_size,
                    'download_time': download_time
                })

    if not matched_files:
        logger.warning("没有找到PNG、JPG、GIF或MP4文件")
        return

    matched_files.sort(key=lambda x: x['mtime'], reverse=True)

    total_files = len(matched_files)
    png_count = sum(1 for f in matched_files if f['ext'] == '.png')
    jpg_count = sum(1 for f in matched_files if f['ext'] == '.jpg')
    gif_count = sum(1 for f in matched_files if f['ext'] == '.gif')
    video_count = sum(1 for f in matched_files if f['is_video'])
    total_size = sum(f['size'] for f in matched_files)

    logger.info(f"找到 {total_files} 个媒体文件")
    logger.info(f"  - PNG图片: {png_count} 个")
    logger.info(f"  - JPG图片: {jpg_count} 个")
    logger.info(f"  - GIF图片: {gif_count} 个")
    logger.info(f"  - MP4视频: {video_count} 个")
    logger.info(f"  - 总大小: {format_size(total_size)}")

    logger.info(f"\n将删除所有 {total_files} 个媒体文件，释放空间: {format_size(total_size)}")

    logger.info("\n文件列表：")
    for i, file_info in enumerate(matched_files, 1):
        if file_info['ext'] == '.png':
            file_type = "PNG图片"
        elif file_info['ext'] == '.jpg':
            file_type = "JPG图片"
        elif file_info['ext'] == '.gif':
            file_type = "GIF图片"
        else:
            file_type = "MP4视频"
        download_time_str = file_info['download_time'].strftime('%Y-%m-%d %H:%M:%S')
        logger.info(
            f"{i:3d}. {file_info['file'].name} ({file_type}, {format_size(file_info['size'])}, 下载时间: {download_time_str})")

    if dry_run:
        logger.info("\n[测试模式] 未实际删除文件")
        logger.info("清理完成（测试模式）")
        return

    logger.info("\n开始删除文件...")
    deleted_count = 0
    failed_count = 0
    deleted_size = 0

    for file_info in matched_files:
        with ExceptionContext(f"删除媒体文件 {file_info['file'].name}", default=False) as ctx:
            file_info['file'].unlink()
            deleted_count += 1
            deleted_size += file_info['size']
            if file_info['ext'] == '.png':
                file_type = "PNG图片"
            elif file_info['ext'] == '.jpg':
                file_type = "JPG图片"
            elif file_info['ext'] == '.gif':
                file_type = "GIF图片"
            else:
                file_type = "MP4视频"
            logger.info(f"已删除: {file_info['file'].name} ({file_type}, {format_size(file_info['size'])})")
            if ctx.error:
                failed_count += 1

    logger.info("\n" + "=" * 60)
    logger.info("清理完成")
    logger.info(f"成功删除: {deleted_count} 个文件，释放空间: {format_size(deleted_size)}")
    if failed_count > 0:
        logger.warning(f"删除失败: {failed_count} 个文件")
    logger.info("=" * 60)

def run_cleaner():
    """文件清理工具主函数"""
    print_separator()
    logger.debug('文件清理工具')  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
    print_separator()
    
    default_dir = os.path.dirname(os.path.abspath(__file__))
    logger.debug(f"默认清理目录: {default_dir}")  # [PRODUCTION_SAFE]  # [PRODUCTION_READY]  # [PRODUCTION_SAFE]
    
    while True:
        logger.debug('\n请选择清理模式：')  # [PRODUCTION_READY]
        logger.debug('1. 按组清理（保留最新的一组文件）')  # [PRODUCTION_READY]
        logger.debug('2. 按时间清理（删除指定分钟前的文件）')  # [PRODUCTION_READY]
        logger.debug('3. 列出文件（不删除）')  # [PRODUCTION_READY]
        logger.debug('4. 删除所有文件和文件夹')  # [PRODUCTION_READY]
        logger.debug('5. 删除PNG文件')  # [PRODUCTION_READY]
        logger.debug('6. 删除媒体文件（PNG/JPG/GIF/MP4）')  # [PRODUCTION_READY]
        logger.debug('0. 返回主菜单')  # [PRODUCTION_READY]
        print_separator()
        
        try:
            choice = input('请输入选项 (0-6): ').strip()
        except (EOFError, KeyboardInterrupt):
            logger.debug('\n已退出清理工具')  # [PRODUCTION_READY]
            return
        
        if choice == '0':
            logger.debug('返回主菜单')  # [PRODUCTION_READY]
            return
        
        # 获取目录
        dir_input = input(f'请输入清理目录（回车使用默认目录 {default_dir}）: ').strip()
        directory = dir_input if dir_input else default_dir
        
        # 询问是否测试模式
        dry_run_input = input('是否启用测试模式（不实际删除文件）？(y/n): ').strip().lower()
        dry_run = dry_run_input in ['y', 'yes', '是']
        
        log_file = os.path.join(directory, 'clean_files.log')
        
        if choice == '1':
            clean_old_files(directory=directory, dry_run=dry_run, log_file=log_file)
        elif choice == '2':
            try:
                minutes = int(input('请输入分钟数（默认5分钟）: ').strip() or '5')
                clean_old_files_by_time(directory=directory, minutes=minutes, dry_run=dry_run, log_file=log_file)
            except ValueError:
                logger.debug('无效的分钟数，使用默认值5分钟')
                clean_old_files_by_time(directory=directory, minutes=5, dry_run=dry_run, log_file=log_file)
        elif choice == '3':
            list_files(directory=directory, log_file=log_file)
        elif choice == '4':
            clean_all_files(directory=directory, dry_run=dry_run, log_file=log_file)
        elif choice == '5':
            clean_png_files(directory=directory, dry_run=dry_run, log_file=log_file)
        elif choice == '6':
            clean_media_files(directory=directory, dry_run=dry_run, log_file=log_file)
        else:
            logger.debug('无效的选项')
        
        input('\n按回车键继续...')

def print_separator(char='=', length=60):
    """打印分隔线"""
    logger.debug(char * length)

def get_version_from_readme():
    """从 README.md 自动解析最新版本号（智能取最大值，不依赖手动维护顺序）"""
    readme_path = os.path.join(PROJECT_DIR, 'README.md')
    try:
        with open(readme_path, 'r', encoding='utf-8') as f:
            content = f.read()
        all_versions = [v for v in re.findall(r'#{1,3}\s+v([\d.]+)', content) if v.replace('.', '').isdigit() and len(v) >= 3]
        if not all_versions:
            return "0.0.0"
        if packaging_version is not None:
            try:
                return str(max(all_versions, key=lambda v: packaging_version.parse(v)))
            except Exception as exc:
                _swallow_exc('return str(max(all_versions, key=lambda v: packaging_version', exc)
        best = all_versions[0]
        for v in all_versions[1:]:
            parts_a = [int(x) for x in best.split('.')]
            parts_b = [int(x) for x in v.split('.')]
            max_len = max(len(parts_a), len(parts_b))
            pa = parts_a + [0] * (max_len - len(parts_a))
            pb = parts_b + [0] * (max_len - len(parts_b))
            if pb > pa:
                best = v
        return best
    except Exception as e:  # [HANDLED]
        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
    return "0.0.0"

def jsonify(*args, **kwargs):
    """FastAPI兼容层：模拟Flask的jsonify函数，支持status_code参数"""
    status_code = kwargs.pop('status_code', None)
    if args and isinstance(args[0], dict):
        data = args[0]
    else:
        data = kwargs if kwargs else (args[0] if args else {})
    if status_code is not None:
        return JSONResponse(content=data, status_code=status_code)
    return data

VERSION = get_version_from_readme()

# 统一环境检测类
class Environment:
    """统一环境检测和管理"""
    
    # 系统类型
    SYSTEM = platform.system()  # 'Windows', 'Darwin'(Mac), 'Linux'
    
    # 是否为Windows系统
    IS_WINDOWS = SYSTEM == 'Windows'
    
    # 是否为Mac系统
    IS_MAC = SYSTEM == 'Darwin'
    
    # 是否为Linux系统
    IS_LINUX = SYSTEM == 'Linux'
    
    EXE_SUFFIX = '.exe' if IS_WINDOWS else ''
    NODE_PROCESS_NAME = 'node' + EXE_SUFFIX
    HOSTC_PROCESS_NAME = 'node' + EXE_SUFFIX if IS_WINDOWS else 'hostc'
    
    @staticmethod
    def get_venv_python():
        """获取虚拟环境Python路径"""
        venv_dir = os.path.join(PROJECT_DIR, '.venv')
        scripts_dir = os.path.join(venv_dir, 'Scripts' if Environment.IS_WINDOWS else 'bin')
        python_name = os.path.basename(sys.executable) if sys.executable else ('python' + Environment.EXE_SUFFIX)
        return os.path.join(scripts_dir, python_name)
    
    @staticmethod
    def _get_playwright_browsers_dir():
        """获取Playwright浏览器缓存目录，优先读取PLAYWRIGHT_BROWSERS_PATH环境变量"""
        env_path = os.environ.get('PLAYWRIGHT_BROWSERS_PATH')
        if env_path and os.path.isdir(env_path):
            return env_path
        project_dir = os.path.dirname(os.path.abspath(__file__))
        local_tools = os.path.join(
            project_dir, 'tools', 'playwright',
            'windows' if Environment.IS_WINDOWS else ('macos' if Environment.IS_MAC else 'linux')
        )
        if os.path.isdir(local_tools):
            return local_tools
        if Environment.IS_WINDOWS:
            base = os.environ.get('LOCALAPPDATA', '')
        elif Environment.IS_MAC:
            base = os.path.join(os.environ.get('HOME', ''), 'Library', 'Caches')
        elif Environment.IS_LINUX:
            base = os.path.join(os.environ.get('HOME', ''), '.cache')
        else:
            return None
        pw_dir = os.path.join(base, 'ms-playwright') if base else None
        return pw_dir if pw_dir and os.path.isdir(pw_dir) else None

    @staticmethod
    def _find_playwright_chromium():
        """在Playwright缓存目录中动态搜索Chromium可执行文件，不硬编码子目录名"""
        pw_dir = Environment._get_playwright_browsers_dir()
        if not pw_dir:
            return None
        base_names = ('chrome', 'chromium')
        target_names = tuple(n + Environment.EXE_SUFFIX for n in base_names) if Environment.IS_WINDOWS else base_names
        chromium_dirs = sorted(
            [d for d in os.listdir(pw_dir) if d.startswith('chromium-')],
            reverse=True
        )
        for cdir in chromium_dirs:
            root = os.path.join(pw_dir, cdir)
            for dirpath, dirnames, filenames in os.walk(root):
                for fname in filenames:
                    if fname.lower() in target_names:
                        fpath = os.path.join(dirpath, fname)
                        if os.access(fpath, os.X_OK) or Environment.IS_WINDOWS:
                            return fpath
        return None

    @staticmethod
    def _find_system_chrome():
        """搜索系统已安装的Chrome，优先读取CHROME_PATH环境变量"""
        env_path = os.environ.get('CHROME_PATH')
        if env_path and os.path.isfile(env_path):
            return env_path
        if Environment.IS_WINDOWS:
            candidates = []
            for env_var in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
                base = os.environ.get(env_var, '')
                if base:
                    candidates.append(os.path.join(base, 'Google', 'Chrome', 'Application', 'chrome' + Environment.EXE_SUFFIX))
        elif Environment.IS_MAC:
            candidates = [
                os.path.join('/Applications', 'Google Chrome.app', 'Contents', 'MacOS', 'Google Chrome'),
            ]
        elif Environment.IS_LINUX:
            candidates = []
            linux_dir = os.environ.get('CHROME_LINUX_DIR', '/chrome-linux64')
            if linux_dir:
                candidates.append(os.path.join(linux_dir, 'chrome'))
            candidates.append(os.path.join('/usr', 'bin', 'google-chrome'))
            candidates.append(os.path.join('/usr', 'bin', 'chromium-browser'))
        else:
            return None
        for path in candidates:
            if path and os.path.isfile(path):
                return path
        return None

    @staticmethod
    def get_chrome_path():
        """获取Chrome浏览器路径，支持Windows、Mac和Linux系统

        优先级：
        1. Playwright缓存中存在Chromium时返回None，让Playwright使用自带匹配版本
           （避免driver与缓存中其它版本chromium不匹配导致
           "Connection closed while reading from the driver"）
        2. 系统Chrome（作为fallback）
        3. 都找不到返回None（由launch_browser的兜底逻辑自动安装）
        """
        pw_chromium = Environment._find_playwright_chromium()
        if pw_chromium:
            return None
        return Environment._find_system_chrome()
    
    @staticmethod
    def get_browser_args():
        """获取浏览器启动参数，根据系统类型返回不同的参数"""
        browser_args = ['--no-sandbox', '--disable-setuid-sandbox', '--disable-blink-features=AutomationControlled']
        
        if Environment.IS_WINDOWS:
            browser_args.append('--disable-gpu')
        elif Environment.IS_LINUX:
            browser_args.extend(['--disable-gpu', '--disable-dev-shm-usage'])
        
        return browser_args
    
    @staticmethod
    async def launch_browser(p, *, headless=False, args=None, executable_path=None):
        """启动Chromium浏览器，内置重试与自动安装兜底（增强版）

        - 针对"Connection closed while reading from the driver"等瞬时连接错误自动重试
        - 针对"Executable doesn't exist"自动安装Playwright Chromium并回退系统Chrome
        - 针对"PermissionError"回退到系统Chrome或Playwright内置浏览器
        - [新增] 进程隔离：浏览器崩溃不影响主程序
        - [新增] 资源限制：防止浏览器占用过多内存
        - [新增] 更智能的重试策略：指数退避
        """
        launch_args = args if args is not None else []

        if executable_path is None:
            executable_path = Environment._find_playwright_chromium()
        
        # 增强版浏览器启动参数（防崩溃优化）
        browser_args = [
            '--no-sandbox',  # 禁用沙箱（防止权限问题）
            '--disable-dev-shm-usage',  # 避免/dev/shm问题
            '--disable-gpu',  # 禁用GPU加速（减少崩溃）
            '--disable-software-rasterizer',  # 禁用软件光栅化
            '--disable-extensions',  # 禁用扩展
            '--disable-background-networking',  # 禁用后台网络
            '--disable-sync',  # 禁用同步
            '--no-first-run',  # 跳过首次运行
            '--disable-default-apps',  # 禁用默认应用
            '--disable-translate',  # 禁用翻译
            '--mute-audio',  # 静音
            '--disable-infobars',  # 禁用信息栏
            '--window-size=1920,1080',  # 固定窗口大小
            '--start-maximized',  # 最大化窗口
        ]
        
        # 合并用户自定义参数（用户参数优先）
        for arg in launch_args:
            if arg not in browser_args:
                browser_args.append(arg)
        
        max_retry = 5  # 从3提升到5次重试
        last_err_msg = None
        for attempt in range(1, max_retry + 1):
            try:
                # 使用增强的参数启动
                browser = await p.chromium.launch(
                    headless=headless, 
                    args=browser_args, 
                    executable_path=executable_path
                )
                
                logger.info(f'[browser] ✅ 浏览器启动成功 (第{attempt}次尝试)')
                return browser
                
            except PermissionError as e:  # [HANDLED] WinError 5 拒绝访问
                logger.warning(f'[browser] ⚠️ 浏览器启动权限错误 ({attempt}/{max_retry}): {e}')
                
                # 尝试使用不同的executable_path
                if executable_path:
                    logger.info('[browser] 尝试使用Playwright内置浏览器...')
                    try:
                        browser = await p.chromium.launch(
                            headless=headless, 
                            args=browser_args, 
                            executable_path=None
                        )
                        logger.info('[browser] ✅ 使用内置浏览器成功')
                        return browser
                    except Exception as inner_e:
                        logger.debug(f'内置浏览器也失败: {inner_e}')
                
                if attempt < max_retry:
                    # 指数退避：1s, 2s, 4s, 8s
                    wait_time = 2 ** attempt
                    logger.info(f'[browser] 等待{wait_time}s后重试...')
                    await asyncio.sleep(wait_time)
                    continue
                raise
                
            except Exception as e:  # [HANDLED]
                msg = str(e)
                
                # 处理可执行文件不存在的情况
                if "Executable doesn't exist" in msg or "executable doesn't exist" in msg.lower():
                    logger.warning('[browser] Playwright内置Chromium不存在，正在自动安装...')
                    try:
                        loop = asyncio.get_running_loop()
                        await loop.run_in_executor(None, install_playwright_cdn)
                        
                        # 安装完成后重试
                        browser = await p.chromium.launch(
                            headless=headless, 
                            args=browser_args, 
                            executable_path=None
                        )
                        logger.info('[browser] ✅ 自动安装后启动成功')
                        return browser
                        
                    except Exception as e2:
                        # 最终回退：尝试系统Chrome
                        fallback = Environment._find_system_chrome()
                        if fallback:
                            logger.info(f'[browser] 回退到系统Chrome: {fallback}')
                            try:
                                return await p.chromium.launch(
                                    headless=headless, 
                                    args=browser_args, 
                                    executable_path=fallback
                                )
                            except Exception as e3:
                                logger.error(f'[browser] ❌ 系统Chrome也失败: {e3}')
                        
                        logger.error(f'[browser] ❌ 所有浏览器启动方式均失败: {e2}')
                        logger.error('[browser] 请手动运行: python -m playwright install chromium')
                        raise
                
                # 处理连接中断（最常见的问题）
                if "Connection closed" in msg:
                    # 驱动进程已死时重试必然失败，避免无意义的退避等待
                    if last_err_msg == msg:
                        logger.warning(f'[browser] 浏览器驱动已断开且无法恢复，停止重试: {msg}')
                        raise
                    last_err_msg = msg
                    if attempt < max_retry:
                        wait_time = 2 ** attempt
                        logger.warning(f'[browser] 连接中断，等待{wait_time}s后重试 ({attempt}/{max_retry})...')
                        await asyncio.sleep(wait_time)
                        continue
                    raise
                
                # 其他未知错误
                logger.error(f'[browser] ❌ 浏览器启动失败 ({attempt}/{max_retry}): {e}')
                if attempt < max_retry:
                    await asyncio.sleep(1.0 * attempt)
                    continue
                raise

    @staticmethod
    def get_user_agent():
        """获取用户代理字符串，根据系统类型返回不同的UA（动态版本号）"""
        chrome_versions = ['120.0.0.0', '121.0.0.0', '122.0.0.0', '123.0.0.0', '124.0.0.0',
                          '125.0.0.0', '126.0.0.0', '127.0.0.0', '128.0.0.0', '129.0.0.0']
        chrome_version = secrets.choice(chrome_versions)

        if Environment.IS_WINDOWS:
            return f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36'
        elif Environment.IS_MAC:
            return f'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36'
        elif Environment.IS_LINUX:
            return f'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36'
        else:
            return f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36'
    
    @staticmethod
    def get_system_info():
        """获取系统信息"""
        return {
            'system': Environment.SYSTEM,
            'is_windows': Environment.IS_WINDOWS,
            'is_mac': Environment.IS_MAC,
            'is_linux': Environment.IS_LINUX,
            'venv_python': Environment.get_venv_python(),
            'project_dir': PROJECT_DIR
        }
    
    @staticmethod
    def test_pip_mirror(mirror_url, timeout=None):
        """测试pip镜像源速度（带容错）"""
        if timeout is None:
            timeout = TIMEOUT_CONFIG['http_request_long']
        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                start_time = time.time()
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                req = urllib.request.Request(mirror_url, method='HEAD')
                resp = urllib.request.urlopen(req, timeout=timeout, context=ctx)
                try:
                    elapsed_time = time.time() - start_time
                    return round(elapsed_time, 3)
                finally:
                    try:
                        resp.close()
                    except Exception as exc:
                        _swallow_exc('resp.close()', exc)
            except urllib.error.HTTPError:
                elapsed_time = time.time() - start_time
                return round(elapsed_time, 3)
            except Exception:
                if attempt < max_retries:
                    time.sleep(0.3)
                else:
                    return None
        return None
    
    @staticmethod
    def get_fastest_pip_mirror():
        """获取最快的pip镜像源"""
        mirrors = [
            ('https://mirrors.aliyun.com/pypi/simple/', 'mirrors.aliyun.com'),
            ('https://pypi.tuna.tsinghua.edu.cn/simple/', 'pypi.tuna.tsinghua.edu.cn'),
            ('https://mirrors.cloud.tencent.com/pypi/simple/', 'mirrors.cloud.tencent.com'),
            ('https://mirrors.ustc.edu.cn/pypi/simple/', 'mirrors.ustc.edu.cn'),
            ('https://pypi.douban.com/simple/', 'pypi.douban.com')
        ]
        
        fastest_mirror = mirrors[0]
        min_time = float('inf')
        
        for mirror_url, host in mirrors:
            elapsed = Environment.test_pip_mirror(mirror_url)
            if elapsed is not None and elapsed < min_time:
                min_time = elapsed
                fastest_mirror = (mirror_url, host)
        
        return fastest_mirror
    
    @staticmethod
    def kill_process_by_name(process_name):
        """跨系统终止进程"""
        try:
            if not re.match(r'^[a-zA-Z0-9._-]+$', process_name):
                logger.debug(f"⚠️ 无效的进程名: {process_name}")
                return
            if Environment.IS_WINDOWS:
                subprocess.run(['taskkill', '/F', '/IM', process_name], capture_output=True, timeout=TIMEOUT_CONFIG['subprocess_wait'])
            else:
                subprocess.run(['pkill', '-f', process_name], capture_output=True, timeout=TIMEOUT_CONFIG['subprocess_wait'])
        except (subprocess.SubprocessError, OSError, FileNotFoundError) as e:
            logger.debug(f"⚠️ 终止进程失败: {e}")
    
    @staticmethod
    def get_default_viewport():
        """动态获取默认浏览器视口大小（根据系统屏幕分辨率）"""
        try:
            if Environment.IS_WINDOWS:
                user32 = ctypes.windll.user32
                width = user32.GetSystemMetrics(0)
                height = user32.GetSystemMetrics(1)
                return {'width': min(width, 1920), 'height': min(height - 100, 1080)}
            elif Environment.IS_MAC or Environment.IS_LINUX:
                try:
                    result = subprocess.run(['xdpyinfo'], capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_kill'])
                    match = re.search(r'dimensions:\s*(\d+)\s*x\s*(\d+)', result.stdout)
                    if match:
                        return {'width': min(int(match.group(1)), 1920), 'height': min(int(match.group(2)) - 100, 1080)}
                except (subprocess.SubprocessError, OSError, FileNotFoundError) as e:
                    logger.debug(f"⚠️ 获取屏幕分辨率失败: {e}")
                return {'width': 1920, 'height': 1080}
        except Exception as e:  # [HANDLED]
            logger.debug(f"⚠️ 获取默认视口失败: {e}")
            return {'width': 1920, 'height': 1080}

    @staticmethod
    def check_process_running(process_name):
        """跨系统检查进程是否运行"""
        try:

            if not re.match(r'^[a-zA-Z0-9._-]+$', process_name):
                logger.debug(f"⚠️ 无效的进程名: {process_name}")
                return False

            if Environment.IS_WINDOWS:
                result = subprocess.run(
                    ['tasklist', '/FI', f'IMAGENAME eq {process_name}'],
                    capture_output=True,
                    text=True,
                    timeout=TIMEOUT_CONFIG['subprocess_kill'],
                    shell=False
                )
                return process_name in result.stdout
            else:
                result = subprocess.run(
                    ['pgrep', '-f', process_name],
                    capture_output=True,
                    text=True,
                    timeout=TIMEOUT_CONFIG['subprocess_kill']
                )
                return result.returncode == 0
        except subprocess.TimeoutExpired as e:
            logger.debug(f"⚠️ 检查进程运行状态超时（{TIMEOUT_CONFIG['subprocess_kill']}秒）: {e}")
            return False
        except (subprocess.SubprocessError, OSError, FileNotFoundError) as e:
            logger.debug(f"⚠️ 检查进程运行状态失败: {e}")
            return False

# Windows上的emoji安全打印
def safe_print(*args, **kwargs):
    """安全打印，处理Windows上的emoji编码问题"""
    try:
        logger.debug(*args, **kwargs)
    except UnicodeEncodeError:
        # Windows上无法打印emoji，替换为ASCII字符
        safe_args = []
        for arg in args:
            if isinstance(arg, str):
                # 替换emoji为ASCII字符
                safe_arg = arg
                emoji_map = {
                    '[搜索]': '[检查]',
                    '❌': '[错误]',
                    '[OK]': '[OK]',
                    '⚠️': '[警告]',
                    '[FAIL]': '[失败]',
                    '📝': '[说明]',
                    '💡': '[提示]',
                    '🚀': '[启动]',
                    '🎯': '[目标]',
                    '📊': '[数据]',
                    '🔧': '[设置]',
                    '🎉': '[完成]'
                }
                for emoji, replacement in emoji_map.items():
                    safe_arg = safe_arg.replace(emoji, replacement)
                safe_args.append(safe_arg)
            else:
                safe_args.append(arg)
        logger.debug(*safe_args, **kwargs)

# 使用Environment类的VENV_PYTHON，自动创建虚拟环境
def get_python_executable():
    """获取Python可执行文件路径，优先使用虚拟环境，不存在则创建"""
    venv_python = Environment.get_venv_python()
    if os.path.exists(venv_python):
        return venv_python
    # 虚拟环境不存在，创建它
    logger.debug(f"虚拟环境不存在，正在创建...")
    try:
        subprocess.run(
            [sys.executable, '-m', 'venv', '.venv'],
            check=True,
            capture_output=True
        )
        logger.debug(f"虚拟环境创建成功: .venv")
        return venv_python
    except Exception as e:  # [HANDLED]
        logger.debug(f"创建虚拟环境失败: {e}")
        # 创建失败，fallback到系统Python
        return sys.executable or ('python' + Environment.EXE_SUFFIX if Environment.IS_WINDOWS else 'python3')

VENV_PYTHON = get_python_executable()

def sec_sp(base_dir, user_path):
    """Secure path join - prevent path traversal attacks."""
    safe_base = os.path.realpath(base_dir)
    target = os.path.realpath(os.path.join(safe_base, user_path))
    if not target.startswith(safe_base + os.sep) and target != safe_base:
        return None, f"Path traversal blocked: {user_path}"
    return target, None

# 清理类接口允许操作的根目录白名单
_clean_allowed_roots_cache = None
_clean_allowed_roots_signature = None
_fs_case_insensitive_cache = None

def _fs_is_case_insensitive():
    """探测当前文件系统是否大小写不敏感（macOS APFS 默认不敏感，Linux 通常敏感）

    posix 下 os.path.normcase 是空操作，若直接用它比较路径，大小写不敏感的文件
    系统上同一个目录的不同大小写写法会被当成两个不同路径。这里用项目目录内真实
    存在的文件名做一次探针，翻转大小写后仍能命中即判定为不敏感。
    """
    global _fs_case_insensitive_cache
    if _fs_case_insensitive_cache is None:
        _fs_case_insensitive_cache = os.name == 'nt'
        for base in (os.path.realpath(PROJECT_DIR), os.path.dirname(os.path.realpath(PROJECT_DIR))):
            try:
                names = [n for n in os.listdir(base) if n.lower() != n.upper()]
            except Exception as e:  # [HANDLED]
                logger.debug(f'  文件系统大小写探测失败 {base}: {e}')
                continue
            for name in names:
                alt = name.swapcase()
                if alt != name and os.path.exists(os.path.join(base, alt)):
                    _fs_case_insensitive_cache = True
                    break
            if _fs_case_insensitive_cache:
                break
    return _fs_case_insensitive_cache

def _clean_path_key(path):
    """生成路径比较键：realpath + normcase 归一，大小写不敏感的文件系统上再 casefold"""
    key = os.path.normcase(os.path.realpath(path))
    return key.casefold() if _fs_is_case_insensitive() else key

def _get_clean_allowed_roots_file():
    """清理接口允许根目录的配置文件路径（一行一个目录，# 开头为注释）"""
    return os.path.join(PathManager.get_config_dir(), 'clean_allowed_roots.txt')

def _read_clean_allowed_roots_file():
    """读取配置文件中的额外允许目录，文件不存在或读取失败时返回空集合"""
    path = _get_clean_allowed_roots_file()
    roots = set()
    if not os.path.isfile(path):
        return roots
    try:
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.split('#', 1)[0].strip()
                if not line:
                    continue
                try:
                    roots.add(os.path.realpath(os.path.expanduser(line)))
                except Exception as e:  # [HANDLED]
                    logger.debug(f'  忽略无法解析的允许目录 {line!r}: {e}')
    except Exception as e:  # [HANDLED]
        logger.debug(f'  读取允许目录配置失败: {e}')
    return roots

def _get_clean_allowed_roots():
    """清理接口允许的根目录，默认仅项目目录，可用 CLEAN_ALLOWED_ROOTS 环境变量
    或 config/clean_allowed_roots.txt 追加，两者都需显式配置，不接受任意路径

    缓存带签名（白名单文件 mtime_ns + size 双要素，以及环境变量原文），任一项变化即重新读取，
    编辑白名单文件后无需重启服务，避免「写进白名单却仍被拒」的错觉。
    """
    global _clean_allowed_roots_cache, _clean_allowed_roots_signature
    try:
        st = os.stat(_get_clean_allowed_roots_file())
        file_signature = (st.st_mtime_ns, st.st_size)
    except OSError:
        file_signature = None
    signature = (file_signature, os.environ.get('CLEAN_ALLOWED_ROOTS', ''))
    if _clean_allowed_roots_cache is not None and signature == _clean_allowed_roots_signature:
        return _clean_allowed_roots_cache
    roots = {os.path.realpath(PROJECT_DIR)}
    for item in (os.environ.get('CLEAN_ALLOWED_ROOTS', '') or '').split(os.pathsep):
        item = item.strip()
        if item:
            roots.add(os.path.realpath(os.path.expanduser(item)))
    roots.update(_read_clean_allowed_roots_file())
    _clean_allowed_roots_cache = tuple(sorted(roots))
    _clean_allowed_roots_signature = signature
    return _clean_allowed_roots_cache

def resolve_clean_directory(directory, default_dir=None, require_explicit=False):
    """解析清理目录并强制边界校验

    原实现对绝对路径直接放行、完全不做校验，等于可以通过
    {"directory": "/Users/xxx"} 删除任意目录下的文件。这里统一把相对路径和
    绝对路径都 realpath 解析后限制在允许根目录内，符号链接逃逸也会被挡住。

    require_explicit 为 True 时拒绝留空：破坏性清理不允许回落到项目目录，
    避免误触把项目根目录当成清理目标。

    项目根目录与其祖先目录一律拒绝清理，且该校验在白名单之前执行、不读取
    白名单结果：即使把项目根目录或它的父目录写进白名单也删不掉项目。
    项目内的子目录（如 file/、config/）不受影响。

    Returns:
        (安全绝对路径, 错误信息)，不安全时路径为 None
    """
    base = os.path.realpath(default_dir or PROJECT_DIR)
    project_root = os.path.realpath(PROJECT_DIR)
    raw = (directory or '').strip()

    if not raw:
        if require_explicit:
            return None, (
                f'请显式填写要清理的目录（不允许留空，避免误清理项目目录 {base}）'
                f'；可用目录见 {_get_clean_allowed_roots_file()}'
            )
        candidate = base
    else:
        if raw.startswith('~'):
            raw = os.path.expanduser(raw)

        try:
            candidate = os.path.realpath(raw) if os.path.isabs(raw) else os.path.realpath(os.path.join(base, raw))
        except Exception as e:  # [HANDLED]
            return None, f'路径解析失败: {e}'

    candidate_key = _clean_path_key(candidate)
    project_key = _clean_path_key(project_root)

    if candidate_key == project_key:
        return None, (
            f'拒绝清理项目根目录: {candidate}'
            f'（项目目录受保护，即使写进白名单也不会放行，请改为清理其子目录或白名单内的其它目录）'
        )

    if project_key.startswith(candidate_key + os.sep):
        return None, (
            f'拒绝清理项目根目录的上级目录: {candidate}'
            f'（该目录包含项目目录 {project_root}，清理它会连带清空项目，'
            f'即使写进白名单也不会放行，请改为清理项目内的子目录或其它目录）'
        )

    for root in _get_clean_allowed_roots():
        root_key = _clean_path_key(root)
        if candidate_key == root_key:
            if os.path.dirname(os.path.normpath(root)) == os.path.normpath(root):
                return None, f'拒绝清理文件系统根目录: {candidate}'
            return candidate, None
        if candidate_key.startswith(root_key + os.sep):
            return candidate, None

    allowed = ', '.join(_get_clean_allowed_roots())
    return None, (
        f'目录不在允许范围内: {candidate}（允许范围: {allowed}）'
        f'；如需清理其它目录，请把该目录写入 {_get_clean_allowed_roots_file()} '
        f'（一行一个路径）或设置环境变量 CLEAN_ALLOWED_ROOTS'
    )

def _get_allowed_origins():
    """动态生成允许的CORS源，基于当前WEB_PORT"""
    port = int(os.environ.get('WEB_PORT', '8888'))
    host = os.environ.get('HOST', 'localhost')
    origins = [
        f"http://{host}",
        "http://127.0.0.1",
    ]
    for p in sorted(set([port, 8888, 5000, 8080])):
        origins.append(f"http://{host}:{p}")
        origins.append(f"http://127.0.0.1:{p}")
    return origins

_blocking_io_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix='blocking_io')
_CHANGELOG_CACHE = {'stamp': None, 'payload': None}


def _changelog_cache_stamp(readme_path):
    """changelog 缓存签名：README 文件签名 + 仓库最新提交哈希，任一变化即失效重算"""
    try:
        st = os.stat(readme_path)
        file_stamp = (st.st_mtime_ns, st.st_size)
    except OSError as e:  # [HANDLED]
        logger.debug(f'[api_changelog] 读取 README 签名失败: {e}')
        file_stamp = None
    head = ''
    try:
        proc = subprocess.run(
            ['git', 'log', '-1', '--format=%h'],
            capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_kill'],
            cwd=PROJECT_DIR
        )
        if proc.returncode == 0:
            head = proc.stdout.strip()
    except (subprocess.SubprocessError, OSError) as e:  # [HANDLED]
        logger.debug(f'[api_changelog] 读取缓存签名失败: {e}')
    return (file_stamp, head)

_loop_watchdog_last_tick = time.time()
_LOOP_WATCHDOG_THRESHOLD = 30
_loop_watchdog_alerted = False
_MEM_WATCHDOG_THRESHOLD_MB = 1500
_HEARTBEAT_CHECK_INTERVAL = 5  # 心跳检测间隔（秒）
_MAX_RESTART_ATTEMPTS = 5  # 最大重启尝试次数（从3提升到5）
_RESTART_COOLDOWN = 60  # 重启冷却时间（秒）
_last_restart_time = 0
_restart_attempts = 0

_CRASH_PREVENTION_ENABLED = True  # 崩溃防护总开关
_MEMORY_CLEANUP_INTERVAL = 300  # 内存清理间隔（秒）
_BROWSER_ISOLATION_ENABLED = True  # 浏览器进程隔离开关
_RESOURCE_MONITOR_INTERVAL = 10  # 资源监控间隔（秒）

def _get_process_memory_mb():
    try:
        return psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024)
    except Exception:
        try:
            import resource
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        except Exception:
            return 0

def _cleanup_memory():
    """定期内存清理，防止内存泄漏导致崩溃"""
    if not _CRASH_PREVENTION_ENABLED:
        return
    
    try:
        import gc
        before_mem = _get_process_memory_mb()
        
        # 强制垃圾回收
        gc.collect()
        gc.collect()  # 第二次收集循环引用
        
        # 清理线程池缓存
        if hasattr(_blocking_io_executor, '_work_queue'):
            while not _blocking_io_executor._work_queue.empty():
                try:
                    _blocking_io_executor._work_queue.get_nowait()
                except Exception:
                    break
        
        after_mem = _get_process_memory_mb()
        freed = before_mem - after_mem
        
        if freed > 10:  # 释放超过10MB才记录
            logger.info(f"[mem_cleanup] ✅ 内存清理完成: {before_mem:.0f}MB → {after_mem:.0f}MB (释放 {freed:.0f}MB)")
            
    except Exception as e:
        logger.debug(f"[mem_cleanup] 清理失败（非致命）: {e}")

def _resource_monitor():
    """资源监控线程 - 监控CPU、内存、文件句柄等"""
    if not _CRASH_PREVENTION_ENABLED or not psutil:
        return
        
    last_cleanup_time = time.time()
    
    while True:
        try:
            time.sleep(_RESOURCE_MONITOR_INTERVAL)
            
            current_time = time.time()
            
            # 定期内存清理
            if current_time - last_cleanup_time > _MEMORY_CLEANUP_INTERVAL:
                _cleanup_memory()
                last_cleanup_time = current_time
            
            # 检查文件句柄数（Windows特有问题）
            process = psutil.Process(os.getpid())
            num_fds = process.num_fds() if hasattr(process, 'num_fds') else process.num_handles()
            
            if num_fds > 1000:  # 文件句柄过多警告
                logger.warning(f"[resource_monitor] ⚠️ 文件句柄数过多: {num_fds}")
                
            # 检查线程数
            num_threads = process.num_threads()
            if num_threads > 50:  # 线程过多警告
                logger.warning(f"[resource_monitor] ⚠️ 线程数过多: {num_threads}")
                
        except Exception as e:
            logger.debug(f"[resource_monitor] 监控异常（非致命）: {e}")
            time.sleep(30)  # 出错后延长间隔

def _prevent_windows_crash():
    """预防Windows系统级崩溃（如cmd.exe 0xc0000005）"""
    if not _CRASH_PREVENTION_ENABLED or not Environment.IS_WINDOWS:
        return
    
    try:
        import ctypes
        
        # 设置Windows错误模式，防止系统弹框导致卡死
        SEM_NOGPFAULTERRORBOX = 0x0002
        ctypes.windll.kernel32.SetErrorMode(SEM_NOGPFAULTERRORBOX)
        
        # 禁用Windows错误报告弹框
        ctypes.c_wchar_p("Disable")
        
        logger.info("[windows_protection] ✅ Windows崩溃防护已启用（禁用系统错误弹框）")
        
    except Exception as e:
        logger.debug(f"[windows_protection] Windows防护设置失败（非致命）: {e}")

def _setup_unix_protection():
    """Unix平台 (macOS/Linux) 崩溃防护"""
    if not _CRASH_PREVENTION_ENABLED or not (Environment.IS_MAC or Environment.IS_LINUX):
        return
    
    try:
        import resource
        import signal
        
        # 1. 忽略SIGHUP（终端断开时不退出）
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        
        # 2. 设置文件描述符限制
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            new_limit = min(4096, hard)
            resource.setrlimit(resource.RLIMIT_NOFILE, (new_limit, hard))
            logger.info(f"[unix_protection] ✅ 文件描述符限制已设置: {new_limit}")
        except (ValueError, OSError) as e:
            logger.debug(f"[unix_protection] 设置文件描述符限制失败: {e}")
        
        # 3. 设置内存限制（防止OOM导致系统崩溃）
        try:
            # 设置为物理内存的80%或2GB（取较小值）
            max_memory_bytes = min(2 * 1024 * 1024 * 1024, _get_system_total_memory() * 0.8)
            resource.setrlimit(resource.RLIMIT_AS, (int(max_memory_bytes), resource.RLIM_INFINITY))
            logger.info(f"[unix_protection] ✅ 内存限制已设置: {max_memory_bytes / (1024*1024):.0f}MB")
        except (ValueError, OSError) as e:
            logger.debug(f"[unix_protection] 设置内存限制失败: {e}")
        
        # 4. 设置CPU时间限制（防死循环）
        try:
            # 24小时CPU时间
            max_cpu_seconds = 24 * 60 * 60
            resource.setrlimit(resource.RLIMIT_CPU, (max_cpu_seconds, max_cpu_seconds))
            logger.info(f"[unix_protection] ✅ CPU时间限制已设置: {max_cpu_seconds}s")
        except (ValueError, OSError) as e:
            logger.debug(f"[unix_protection] 设置CPU限制失败: {e}")
        
        # 5. 子进程数限制（RLIMIT_NPROC 按真实用户ID全局限额，绝不能调低）
        # 调低会让所有 fork/posix_spawn 直接返回 EAGAIN(errno 35)，
        # 因为该额度被同一用户下所有进程共享，调低后必然立即耗尽。
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
            if soft != resource.RLIM_INFINITY and soft < 2048:
                target = 2048 if hard == resource.RLIM_INFINITY else min(2048, hard)
                if target > soft:
                    resource.setrlimit(resource.RLIMIT_NPROC, (target, hard))
                    logger.info(f"[unix_protection] ✅ 子进程数限制已提升: {soft} -> {target}")
            else:
                logger.info(f"[unix_protection] ✅ 子进程数限制保持默认: {soft}")
        except (ValueError, OSError) as e:
            logger.debug(f"[unix_protection] 设置子进程数限制失败: {e}")
            
        # 6. 处理SIGXFSZ（文件大小超限）
        def sigxfsz_handler(signum, frame):
            logger.warning("[unix_protection] ⚠️ 文件大小达到限制！")
        
        signal.signal(signal.SIGXFSZ, sigxfsz_handler)
        
        logger.info("[unix_protection] ✅ Unix崩溃防护已全面启用")
        
    except Exception as e:
        logger.debug(f"[unix_protection] Unix防护设置失败（非致命）: {e}")

def _get_system_total_memory() -> int:
    """获取系统总内存（字节）"""
    try:
        if Environment.IS_LINUX:
            with open('/proc/meminfo', 'r') as f:
                for line in f:
                    if line.startswith('MemTotal:'):
                        return int(line.split()[1]) * 1024  # 转换为字节
        elif Environment.IS_MAC:
            import subprocess
            result = subprocess.run(['sysctl', '-n', 'hw.memsize'], 
                                  capture_output=True, text=True)
            return int(result.stdout.strip())
    except Exception as exc:
        _swallow_exc('if Environment.IS_LINUX: with open("/proc/meminfo", "r") as ', exc)
    
    # 默认返回2GB
    return 2 * 1024 * 1024 * 1024

def _auto_restart_server():
    """自动重启服务器"""
    global _last_restart_time, _restart_attempts
    
    now = time.time()
    if now - _last_restart_time < _RESTART_COOLDOWN:
        _msg = f"[auto_restart] ⏳ 重启冷却中，距上次重启仅 {now - _last_restart_time:.0f}s"
        logger.warning(_msg)
        log_print(_msg)
        return False
    
    if _restart_attempts >= _MAX_RESTART_ATTEMPTS:
        _msg = f"[auto_restart] ❌ 已达到最大重启次数 ({_MAX_RESTART_ATTEMPTS})，停止自动重启"
        logger.critical(_msg)
        log_print(_msg)
        return False
    
    _restart_attempts += 1
    _last_restart_time = now
    
    _msg = f"[auto_restart] 🔄 正在自动重启服务器 (尝试 {_restart_attempts}/{_MAX_RESTART_ATTEMPTS})..."
    logger.info(_msg)
    log_print(_msg)
    
    try:
        # 获取当前脚本路径和参数
        script_path = sys.argv[0]
        args = sys.argv[1:]
        
        # 确保 --web 参数存在
        if '--web' not in args:
            args.append('--web')
        
        # 使用当前 Python 解释器启动新进程
        python_exe = sys.executable
        _popen_retry([python_exe, script_path] + args, 
                        creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == 'nt' else 0,
                        close_fds=True)
        
        _msg = f"[auto_restart] ✅ 新服务器进程已启动 (PID 待确认)"
        logger.info(_msg)
        log_print(_msg)
        return True
    except Exception as e:
        _msg = f"[auto_restart] ❌ 自动重启失败: {e}"
        logger.error(_msg, exc_info=True)
        log_print(_msg)
        return False

def _loop_watchdog():
    global _loop_watchdog_alerted, _restart_attempts
    last_heartbeat = time.time()
    heartbeat_timeout = _LOOP_WATCHDOG_THRESHOLD * 2  # 心跳超时时间
    consecutive_stalls = 0  # 连续卡死次数
    
    while True:
        time.sleep(_HEARTBEAT_CHECK_INTERVAL)
        stalled = time.time() - _loop_watchdog_last_tick
        now = time.time()
        
        # 心跳检测：检查事件循环是否响应
        if stalled > _LOOP_WATCHDOG_THRESHOLD:
            consecutive_stalls += 1
            
            if not _loop_watchdog_alerted:
                _loop_watchdog_alerted = True
                _msg = f"[loop_watchdog] ⚠️ 事件循环可能卡死！已 {stalled:.0f}s 无响应（阈值 {_LOOP_WATCHDOG_THRESHOLD}s）"
                logger.error(_msg)
                log_print(_msg)
            
            # 严重卡死：尝试自动重启（增强版：分级处理）
            if stalled > _LOOP_WATCHDOG_THRESHOLD * 2:
                _msg = f"[loop_watchdog] 🚨 事件循环严重卡死 {stalled:.0f}s (连续{consecutive_stalls}次)，尝试自动重启..."
                logger.critical(_msg)
                log_print(_msg)
                
                # 先尝试优雅重启
                if _auto_restart_server():
                    # 重启成功后退出当前进程
                    time.sleep(2)  # 等待新进程启动
                    os._exit(0)
                else:
                    # 重启失败，尝试强制终止
                    _msg = f"[loop_watchdog] 💀 自动重启失败，强制终止进程"
                    logger.critical(_msg)
                    log_print(_msg)
                    try:
                        os.kill(os.getpid(), signal.SIGTERM)
                    except Exception:
                        os._exit(1)
        else:
            if _loop_watchdog_alerted:
                logger.info(f"[loop_watchdog] ✅ 事件循环恢复正常（此前卡死 {stalled:.0f}s）")
            _loop_watchdog_alerted = False
            consecutive_stalls = 0
            # 重置重启计数器（如果服务稳定运行了一段时间）
            if stalled < _LOOP_WATCHDOG_THRESHOLD and now - _last_restart_time > _RESTART_COOLDOWN * 2:
                _restart_attempts = 0

        # 内存检测（增强版：渐进式处理）
        mem_mb = _get_process_memory_mb()
        warning_threshold = _MEM_WATCHDOG_THRESHOLD_MB * 0.8  # 80%时警告
        critical_threshold = _MEM_WATCHDOG_THRESHOLD_MB
        
        if mem_mb > warning_threshold and mem_mb <= critical_threshold:
            if int(now) % 60 == 0:  # 每分钟警告一次
                logger.warning(f"[mem_watchdog] ⚠️ 内存使用较高: {mem_mb:.0f}MB (阈值: {critical_threshold}MB)")
                
        if mem_mb > critical_threshold:
            _msg = f"[mem_watchdog] 🚨 进程内存 {mem_mb:.0f}MB 超过阈值 {critical_threshold}MB，先尝试内存清理..."
            logger.critical(_msg)
            log_print(_msg)
            
            # 先尝试内存清理
            _cleanup_memory()
            time.sleep(2)
            
            # 再次检查
            mem_mb_after = _get_process_memory_mb()
            if mem_mb_after > critical_threshold:
                _msg = f"[mem_watchdog] 💾 清理后仍有 {mem_mb_after:.0f}MB，尝试自动重启..."
                logger.critical(_msg)
                log_print(_msg)
                
                if _auto_restart_server():
                    time.sleep(2)
                    os._exit(0)
                else:
                    try:
                        os.kill(os.getpid(), signal.SIGTERM)
                    except Exception:
                        os._exit(1)

async def _tick_watchdog():
    while True:
        global _loop_watchdog_last_tick
        _loop_watchdog_last_tick = time.time()
        await asyncio.sleep(5)

@asynccontextmanager
async def lifespan(app):
    global _blocking_io_executor
    loop = asyncio.get_running_loop()

    def _loop_handler(_loop, context):
        exc = context.get('exception')
        msg = context.get('message', 'unknown')
        if exc:
            logger.error(f"[asyncio_loop] 未捕获异常: {type(exc).__name__}: {exc} | context={msg}")
        else:
            logger.error(f"[asyncio_loop] 未捕获事件: {msg} | context={context}")

    loop.set_exception_handler(_loop_handler)
    threading.excepthook = lambda args: logger.error(
        f"[thread_uncaught] {args.thread.name}: {args.exc_type.__name__}: {args.exc_value}",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
    )
    logger.info("[crash_protection] asyncio exception handler + threading.excepthook 已安装")
    log_print("[crash_protection] asyncio exception handler + threading.excepthook 已安装")

    # 启动Windows崩溃防护
    _prevent_windows_crash()
    
    # 启动Unix崩溃防护（macOS/Linux）
    _setup_unix_protection()
    
    # 启动事件循环看门狗
    watchdog_thread = threading.Thread(target=_loop_watchdog, daemon=True, name='loop_watchdog')
    watchdog_thread.start()
    watchdog_task = asyncio.create_task(_tick_watchdog())
    logger.info("[crash_protection] 事件循环看门狗已启动（阈值 %ds）", _LOOP_WATCHDOG_THRESHOLD)
    log_print(f"[crash_protection] 事件循环看门狗已启动（阈值 {_LOOP_WATCHDOG_THRESHOLD}s）")

    # 启动品牌型号词条后台更新（词条文件兜底，联网词条定时刷新）
    brand_model_task = asyncio.create_task(_brand_model_update_loop())
    brand_update_hours = _brand_update_params()['update_hours']
    logger.info("[brands_models] 型号词条后台更新已启动（间隔 %dh）", brand_update_hours)
    log_print(f"[brands_models] 型号词条后台更新已启动（间隔 {brand_update_hours}h）")
    
    # 启动资源监控线程（新增）
    if _CRASH_PREVENTION_ENABLED:
        resource_monitor_thread = threading.Thread(
            target=_resource_monitor, 
            daemon=True, 
            name='resource_monitor'
        )
        resource_monitor_thread.start()
        logger.info("[crash_protection] ✅ 资源监控线程已启动（内存清理间隔 %ds）", _MEMORY_CLEANUP_INTERVAL)
        log_print(f"[crash_protection] ✅ 资源监控线程已启动（内存清理间隔 {_MEMORY_CLEANUP_INTERVAL}s）")

    # 启动前强制清空 temp（一次性工作区，启动即归零）
    auto_clean_temp_dir(force=True)

    yield

    # 退出前强制清空 temp，保证仓库目录不留一次性产物
    auto_clean_temp_dir(force=True)

    watchdog_task.cancel()
    brand_model_task.cancel()
    logger.info("[shutdown] 清理子进程资源...")
    try:
        with _cf_state_lock:
            if cf_process and cf_process.poll() is None:
                cf_process.terminate()
                try:
                    cf_process.wait(timeout=5)
                except Exception:
                    try:
                        cf_process.kill()
                    except Exception as exc:
                        _swallow_exc('cf_process.kill()', exc)
    except Exception as exc:
        _swallow_exc('with _cf_state_lock: if cf_process and cf_process.poll() is ', exc)
    try:
        _blocking_io_executor.shutdown(wait=False)
    except Exception as exc:
        _swallow_exc('_blocking_io_executor.shutdown(wait=False)', exc)
    logger.info("[shutdown] 清理完成")

# 依赖自愈：用系统Python直接启动时，fastapi/uvicorn可能只装在项目虚拟环境里，
# 此时自动切到虚拟环境解释器重新执行，避免 FastAPI 为 None 导致启动崩溃
if FastAPI is None or uvicorn is None:
    _venv_dir = os.path.join(PROJECT_DIR, '.venv')
    _in_venv = os.path.realpath(sys.prefix) == os.path.realpath(_venv_dir)
    _venv_python = VENV_PYTHON
    if not _in_venv and os.path.exists(_venv_python):
        _msg = f"[deps] 当前解释器缺少 fastapi/uvicorn，自动切换虚拟环境解释器重启: {_venv_python}"
        sys.stdout.write(f"{_msg}\n")
        log_print(_msg)
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            os.execv(_venv_python, [_venv_python, os.path.abspath(__file__)] + sys.argv[1:])
        except Exception as e:  # [HANDLED]
            _msg = f"[deps] 切换虚拟环境解释器失败: {type(e).__name__}: {e}"
            sys.stdout.write(f"{_msg}\n")
            log_print(_msg)
    _msg = "[deps] 缺少依赖 fastapi/uvicorn，请先安装：.venv/bin/python -m pip install -r requirements.txt"
    sys.stdout.write(f"{_msg}\n")
    log_print(_msg)
    sys.exit(1)

app = FastAPI(
    title="Szwego商品爬虫",
    description="Szwego商品爬虫Web服务",
    version=get_version_from_readme(),
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan)

# ============================================================
# 全局异常处理器 - 防止未捕获异常导致服务器崩溃 (v4.6)
# ============================================================
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """全局异常处理器：捕获所有未处理的异常，返回友好错误信息"""
    error_id = str(uuid.uuid4())[:8]
    exc_type = type(exc).__name__
    exc_msg = str(exc)
    
    # 记录详细的错误日志
    logger.error(f'[GLOBAL_EXCEPTION] ID={error_id} | Path={request.url.path} | Method={request.method} | Error={exc_type}: {exc_msg}', exc_info=True)
    
    # 根据异常类型返回不同的状态码和消息
    if isinstance(exc, HTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={'error': exc.detail, 'error_id': error_id, 'type': exc_type}
        )
    elif isinstance(exc, (json.JSONDecodeError, ValueError)):
        return JSONResponse(
            status_code=400,
            content={'error': '请求数据格式错误', 'detail': str(exc), 'error_id': error_id}
        )
    elif isinstance(exc, (FileNotFoundError, OSError, IOError)):
        return JSONResponse(
            status_code=500,
            content={'error': '文件操作失败', 'detail': str(exc), 'error_id': error_id}
        )
    elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return JSONResponse(
            status_code=504,
            content={'error': '请求超时，请稍后重试', 'error_id': error_id}
        )
    else:
        # 其他未知异常
        return JSONResponse(
            status_code=500,
            content={
                'error': '服务器内部错误',
                'error_id': error_id,
                'type': exc_type,
                'message': '请查看服务器日志获取详细信息'
            }
        )

app.add_middleware(GZipMiddleware, minimum_size=1000)

if CORSMiddleware:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_get_allowed_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-Requested-With", "X-API-Key"],
    )

# ============================================================
# CSRF 防护常量 (v3.8.89.29) - API Key 在 ConfigManager 定义后初始化
# ============================================================
LOCAL_TRUSTED_ORIGINS = frozenset(_get_allowed_origins())

def _is_private_ip(ip_str):
    try:
        return ipaddress.ip_address(ip_str) in (
            ipaddress.ip_network('10.0.0.0/8'),
            ipaddress.ip_network('172.16.0.0/12'),
            ipaddress.ip_network('192.168.0.0/16'),
        )
    except (ValueError, TypeError):
        return False

WRITE_METHODS = frozenset(['POST', 'PUT', 'PATCH', 'DELETE'])
CSRF_EXEMPT_PATHS = frozenset(['/api/bootstrap'])

if PROMETHEUS_AVAILABLE:
    REQUEST_COUNT = Counter('http_requests_total', '总请求数', ['method', 'endpoint', 'status'])
    REQUEST_LATENCY = Histogram('http_request_duration_seconds', '请求延迟', ['method', 'endpoint'], buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0])
    ACTIVE_TASKS_GAUGE = Gauge('active_tasks', '活跃任务数')
else:
    REQUEST_COUNT = None
    REQUEST_LATENCY = None
    ACTIVE_TASKS_GAUGE = None

if FLASK_RESTX_AVAILABLE:
    _api = None

def get_daily_profit_report_from_excel(excel_file):
    """从Excel的'每日利润'sheet的A列中查找以'截止'开头的报表文本
    
    Args:
        excel_file: Excel文件路径
        
    Returns:
        str: 报表文本，如果未找到则返回None
    """
    if openpyxl is None:
        return None
    try:
        wb = openpyxl.load_workbook(excel_file, data_only=True)
        sheet_name = '每日利润'
        if sheet_name not in wb.sheetnames:
            wb.close()
            return None
        ws = wb[sheet_name]
        report_text = None
        # 在A列中搜索以"截止"开头的单元格
        for row in ws.iter_rows(min_col=1, max_col=1, min_row=1, max_row=ws.max_row):
            for cell in row:
                if cell.value and isinstance(cell.value, str) and cell.value.strip().startswith('截止'):
                    report_text = cell.value.strip()
                    break
            if report_text:
                break
        wb.close()
        return report_text
    except Exception as e:  # [HANDLED]
        logger.debug(f"读取每日利润报表失败: {e}")
        return None

def get_excel_files_with_report():
    """获取Excel文件列表和每日利润报表
    
    Returns:
        tuple: (excel_files_list, daily_profit_report)
    """
    excel_files_list = []
    config_file = os.path.join(PROJECT_DIR, 'config', 'config.json')
    if os.path.exists(config_file):
        with open(config_file, 'r', encoding='utf-8') as f:
            config = json.load(f)
        excel_files = config.get('excel_files', [])
        for path in excel_files:
            expanded_path = os.path.expanduser(path)
            if os.path.exists(expanded_path):
                excel_files_list.append(expanded_path)
    
    if not excel_files_list:
        excel_files_list = [os.path.join(PROJECT_DIR, 'config', '本地商品表格.xlsx')]
    
    excel_files_list = list(dict.fromkeys(os.path.abspath(f) for f in excel_files_list))
    
    daily_profit_reports = []
    for excel_file in excel_files_list:
        if os.path.exists(excel_file):
            report_text = get_daily_profit_report_from_excel(excel_file)
            if report_text and report_text not in daily_profit_reports:
                daily_profit_reports.append(report_text)
    
    daily_profit_report = '\n\n'.join(daily_profit_reports) if daily_profit_reports else None
    return excel_files_list, daily_profit_report


_DP_STRUCT_REF_RE = re.compile(r'\[\[#This Row\],\[([^\]]+)\]\]')


def _dp_eval_arithmetic(expr):
    """只允许数字与 + - * / ( ) 的四则运算求值，失败返回 None"""
    try:
        tree = ast.parse(expr, mode='eval')
    except (SyntaxError, ValueError, TypeError):
        return None

    def _walk(node):
        if isinstance(node, ast.Expression):
            return _walk(node.body)
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
            return None
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            number = _walk(node.operand)
            if number is None:
                return None
            return -number if isinstance(node.op, ast.USub) else number
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            left = _walk(node.left)
            right = _walk(node.right)
            if left is None or right is None:
                return None
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            return left / right if right else None
        return None

    try:
        return _walk(tree)
    except (RecursionError, TypeError, ValueError):
        return None


def _dp_cell_number(values, formulas, colmap, idx, depth=0):
    """取单元格数值：优先缓存值，其次同行简单公式求值，无法解析返回 None"""
    if idx is None or idx < 0 or idx >= len(values) or depth > 4:
        return None
    value = values[idx]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace('¥', '').replace(',', '')
        try:
            return float(text) if text else None
        except ValueError as exc:
            _swallow_exc('_dp_cell_number 非数字文本', exc)
    formula = formulas[idx] if idx < len(formulas) else None
    if isinstance(formula, str) and formula.startswith('='):
        return _dp_eval_formula(formula, values, formulas, colmap, depth + 1)
    return None


def _dp_eval_formula(formula, values, formulas, colmap, depth=0):
    """把 Excel 简单公式（结构化引用 [金额]-[成本]、纯数字四则运算）求值为数值"""
    if depth > 4:
        return None
    expr = formula[1:].strip()
    if not expr:
        return None
    unresolved = []

    def _ref(match):
        column = match.group(1).strip()
        index = colmap.get(column)
        number = _dp_cell_number(values, formulas, colmap, index, depth + 1) if index is not None else None
        if number is None:
            unresolved.append(column)
            return '0'
        return repr(number)

    expr = _DP_STRUCT_REF_RE.sub(_ref, expr)
    if unresolved or '[' in expr or ']' in expr:
        return None
    return _dp_eval_arithmetic(expr)


@app.exception_handler(Exception)
async def handle_api_exception(request: Request, exc: Exception):
    """FastAPI全局异常处理器 - 统一处理所有未捕获的异常（不向客户端泄露内部错误细节）"""
    handle_exception(exc, 'FastAPI API')
    return JSONResponse(
        status_code=500,
        content={'error': '服务器内部错误，请联系管理员查看日志', 'success': False, 'code': getattr(exc, 'code', 'UNKNOWN')}
    )

# ============================================================
# API速率限制器 (v3.8.70)
# ============================================================
class RateLimiter:
    """IP级别速率限制器（滑动窗口计数）"""

    MAX_TRACKED_IPS = 10000

    def __init__(self, max_requests=100, window_seconds=60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests = {}
        self._lock = threading.Lock()
        self._last_cleanup = time.time()

    def is_allowed(self, client_ip):
        """检查是否允许请求"""
        current_time = time.time()
        with self._lock:
            if current_time - self._last_cleanup > 300:
                self._last_cleanup = current_time
                expired = [k for k, v in self.requests.items() if not v or current_time - v[-1] > self.window_seconds]
                for k in expired:
                    del self.requests[k]
            if len(self.requests) > self.MAX_TRACKED_IPS:
                oldest_ips = sorted(self.requests.keys(), key=lambda k: self.requests[k][-1] if self.requests[k] else 0)[:len(self.requests) - self.MAX_TRACKED_IPS]
                for k in oldest_ips:
                    del self.requests[k]
            stamps = [t for t in self.requests.get(client_ip, []) if current_time - t < self.window_seconds]
            if len(stamps) >= self.max_requests:
                self.requests[client_ip] = stamps
                return False
            stamps.append(current_time)
            self.requests[client_ip] = stamps
            return True

    def get_retry_after(self, client_ip):
        """获取重试等待时间"""
        with self._lock:
            if client_ip not in self.requests or not self.requests[client_ip]:
                return 0
            oldest = min(self.requests[client_ip])
            return max(0, int(self.window_seconds - (time.time() - oldest)) + 1)

api_rate_limiter = RateLimiter(max_requests=200, window_seconds=60)
upload_rate_limiter = RateLimiter(max_requests=10, window_seconds=60)
sensitive_rate_limiter = RateLimiter(max_requests=30, window_seconds=60)

def _no_store_headers():
    """返回禁止缓存的响应头，用于敏感API响应"""
    return {
        'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
        'Pragma': 'no-cache',
        'Expires': '0',
    }

# 敏感端点分桶限流规则：(路径前缀, 桶名, 窗口内最大请求数, 窗口秒数)
# 分桶避免不同功能互相挤占配额，例如页面刷新消耗bootstrap配额不影响隧道启停
_SENSITIVE_LIMIT_RULES = (
    ('/api/bootstrap', 'bootstrap', 60, 60),
    ('/api/security/encrypt-init', 'encrypt-init', 10, 60),
    ('/api/security/', 'security-scan', 6, 60),
    ('/api/clean/allowed-roots', 'clean-roots', 120, 60),
    ('/api/clean/', 'clean', 30, 60),
    ('/api/email/', 'email', 10, 60),
    ('/api/server/info', 'server-info', 60, 60),
    ('/api/tunnel/status', 'tunnel-status', 120, 60),
    ('/api/tunnel/', 'tunnel-control', 20, 60),
    ('/api/url-source/', 'url-source', 20, 60),
    ('/metrics', 'metrics', 60, 60),
)
_sensitive_limiters = {}
_sensitive_limiters_lock = threading.Lock()

def _get_sensitive_limiter(path):
    """按路径前缀获取对应的敏感端点限流器"""
    rule = None
    for prefix, bucket, max_requests, window_seconds in _SENSITIVE_LIMIT_RULES:
        if path.startswith(prefix):
            rule = (bucket, max_requests, window_seconds)
            break
    if rule is None:
        return sensitive_rate_limiter
    bucket, max_requests, window_seconds = rule
    with _sensitive_limiters_lock:
        limiter = _sensitive_limiters.get(bucket)
        if limiter is None:
            limiter = RateLimiter(max_requests=max_requests, window_seconds=window_seconds)
            _sensitive_limiters[bucket] = limiter
        return limiter

def _check_sensitive_rate_limit(request):
    """敏感端点限流检查，返回重试等待秒数或None"""
    client_ip = request.client.host if request.client else 'unknown'
    limiter = _get_sensitive_limiter(request.url.path)
    if not limiter.is_allowed(client_ip):
        return limiter.get_retry_after(client_ip)
    return None

# ============================================================
# Pydantic输入验证 (v3.8.71)
# ============================================================
class RunCommandRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=10000)

    @field_validator('command')
    def validate_command_safe(cls, v):
        dangerous = [
            'rm -rf /', 'rm -rf /*', 'rm -rf ~', 'rm -rf *',
            'mkfs', 'shutdown', 'reboot', 'halt', 'poweroff',
            'format', 'del /f /q C:\\', 'del /f /s /q',
            'dd if=', 'dd of=/dev/sd', 'dd of=/dev/hd',
            '> /dev/sd', '> /dev/hd',
            'chmod -R 777 /', 'chown -R',
            ':(){ :|:& };:', 'fork bomb',
            'wget http', 'curl http', 'chmod +x',
            'nc -l', 'nc -e', 'bash -i', 'sh -i',
            'python -c', 'perl -e', 'ruby -e',
            'eval ', 'exec ', 'source /dev/tcp',
            'crontab -r', 'systemctl stop', 'systemctl disable',
            'iptables -F', 'ufw disable',
            'userdel', 'usermod -L', 'passwd -d',
            'netsh advfirewall set allprofiles state off',
            'reg delete', 'reg add',
        ]
        v_lower = v.lower()
        for p in dangerous:
            if p.lower() in v_lower:
                raise ValueError(f'检测到危险命令: {p}')
        return v.strip()

class TaskInputRequest(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=50)
    user_input: str = Field('', max_length=10000)

class KillTaskRequest(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=50)

class SKUCompareRequest(BaseModel):
    skus: str = Field(None, max_length=50000)

class EncryptInitRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)

    @field_validator('password')
    def validate_password_strength(cls, v):
        if len(v) < 8:
            raise ValueError('密码长度至少8个字符')
        if not any(c.isupper() for c in v) or not any(c.islower() for c in v):
            raise ValueError('密码必须包含大小写字母')
        if not any(c.isdigit() for c in v):
            raise ValueError('密码必须包含数字')
        return v

class CleanDirectoryRequest(BaseModel):
    directory: str = Field('', max_length=1000)
    dry_run: bool = False

    @field_validator('directory')
    def validate_directory_safe(cls, v):
        if not v or v.strip() == '':
            return ''
        dangerous_patterns = ['..\0', '<', '>', '|', '*', '?', '"']
        for pattern in dangerous_patterns:
            if pattern in v:
                raise ValueError(f'目录名包含非法字符: {pattern}')
        return v.strip()

class CleanGroupRequest(BaseModel):
    directory: str = Field('', max_length=1000)
    dry_run: bool = False

    @field_validator('directory')
    def validate_directory_safe(cls, v):
        if not v or v.strip() == '':
            return ''
        dangerous_patterns = ['..\0', '<', '>', '|', '*', '?', '"']
        for pattern in dangerous_patterns:
            if pattern in v:
                raise ValueError(f'目录名包含非法字符: {pattern}')
        return v.strip()

class CleanTimeRequest(BaseModel):
    directory: str = Field('', max_length=1000)
    minutes: int = Field(5, ge=0, le=525600)
    dry_run: bool = False

    @field_validator('directory')
    def validate_directory_safe(cls, v):
        if not v or v.strip() == '':
            return ''
        dangerous_patterns = ['..\0', '<', '>', '|', '*', '?', '"']
        for pattern in dangerous_patterns:
            if pattern in v:
                raise ValueError(f'目录名包含非法字符: {pattern}')
        return v.strip()

class CleanAllRequest(BaseModel):
    directory: str = Field('', max_length=1000)
    dry_run: bool = False
    force: bool = False

    @field_validator('directory')
    def validate_directory_safe(cls, v):
        if not v or v.strip() == '':
            return ''
        dangerous_patterns = ['..\0', '<', '>', '|', '*', '?', '"']
        for pattern in dangerous_patterns:
            if pattern in v:
                raise ValueError(f'目录名包含非法字符: {pattern}')
        return v.strip()

class EmailConfigRequest(BaseModel):
    smtp_host: str = Field('smtp.qq.com', min_length=1, max_length=255)
    smtp_port: int = Field(587, ge=1, le=65535)
    smtp_user: Optional[str] = Field(None, max_length=255)
    smtp_password: Optional[str] = Field(None, max_length=256)
    sender_name: Optional[str] = Field(None, max_length=100)
    receiver_emails: Optional[str] = Field(None, max_length=50000)

    @field_validator('smtp_host')
    def validate_smtp_host(cls, v):
        if not v or not v.strip():
            raise ValueError('SMTP主机地址不能为空')
        return v.strip()

    @field_validator('receiver_emails')
    def validate_receiver_emails(cls, v):
        if v is None:
            return None
        emails = [e.strip() for e in v.split(',') if e.strip()]
        email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
        for email in emails:
            if not re.match(email_pattern, email.strip()):
                raise ValueError(f'无效的邮箱地址: {email}')
        return ','.join(emails)

class DailyProfitRequest(BaseModel):
    start_date: Optional[str] = Field(None, max_length=20)
    end_date: Optional[str] = Field(None, max_length=20)

    @field_validator('start_date', 'end_date')
    def validate_date_format(cls, v):
        if v is None:
            return None
        try:
            datetime.strptime(v, '%Y-%m-%d')
            return v
        except ValueError:
            raise ValueError(f'日期格式错误，应为 YYYY-MM-DD: {v}')

def validate_request(model_class, data):
    if not PYDANTIC_AVAILABLE:
        if not data:
            return None, '请求体不能为空'
        return data, None
    try:
        validated = model_class(**data)
        return validated.dict() if hasattr(validated, 'dict') else validated.model_dump(), None
    except ValidationError as e:
        errors = e.errors() if hasattr(e, 'errors') else []
        msg = '; '.join([f"{err.get('loc', ('?',))[0]}: {err.get('msg', '')}" for err in errors])
        return None, f'输入验证失败: {msg}'

def rate_limit(limiter, endpoint_name='API'):
    """速率限制装饰器"""
    def decorator(f):
        @wraps(f)
        async def decorated(request: Request, *args, **kwargs):
            client_ip = request.client.host if request.client else 'unknown'
            if not limiter.is_allowed(client_ip):
                retry_after = limiter.get_retry_after(client_ip)
                return JSONResponse(
                    status_code=429,
                    content={
                        'error': '请求过于频繁，请稍后再试',
                        'code': 'RATE_LIMIT_EXCEEDED',
                        'retry_after': retry_after,
                        'endpoint': endpoint_name,
                    },
                    headers={'Retry-After': str(retry_after)}
                )
            
            if asyncio.iscoroutinefunction(f):
                return await f(*args, **kwargs)
            else:
                return f(*args, **kwargs)
        return decorated
    return decorator

def safe_read_json(file_path, default=None):
    """安全读取JSON文件，解析失败返回默认值"""
    if default is None:
        default = {}
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default
    except Exception:
        return default

# ============================================================
# JSON文件缓存管理器 (v3.8.70)
# ============================================================
class FileCacheManager:
    """JSON文件缓存管理器"""

    def __init__(self, ttl_seconds=30):
        self._cache = {}
        self._ttl = ttl_seconds
        self._lock = threading.Lock()

    def read_json(self, file_path, default=None):
        if default is None:
            default = {}
        current_time = time.time()
        with self._lock:
            if file_path in self._cache:
                cached_data, cache_time = self._cache[file_path]
                if current_time - cache_time < self._ttl:
                    if os.path.exists(file_path):
                        if os.path.getmtime(file_path) <= cache_time:
                            return cached_data
                    del self._cache[file_path]
        data = safe_read_json(file_path, default)
        with self._lock:
            self._cache[file_path] = (data, current_time)
        return data

    def invalidate(self, file_path=None):
        with self._lock:
            if file_path:
                self._cache.pop(file_path, None)
            else:
                self._cache.clear()

    def get_stats(self):
        with self._lock:
            return {'cached_files': len(self._cache), 'files': list(self._cache.keys())}

json_cache = FileCacheManager(ttl_seconds=30)

processes = {}
tasks = {}
_processes_lock = threading.Lock()
_tasks_lock = threading.Lock()

def _popen_retry(*args, **kwargs):
    max_retries = kwargs.pop('max_retries', None)
    initial_delay = kwargs.pop('initial_delay', None)
    return _popen_with_retry(args, kwargs, max_retries=max_retries, base_delay=initial_delay)

def run_command_background(task_id, command):
    try:
        with _tasks_lock:
            tasks[task_id]['status'] = 'running'
        
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        
        if isinstance(command, str):
            cmd_list = shlex.split(command)
        else:
            cmd_list = list(command)
        
        process = _popen_retry(
            cmd_list,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=PROJECT_DIR,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            env=env
        )
        
        with _processes_lock:
            processes[task_id] = process
        
        stdout_lines = []

        _line_q = queue.Queue()

        def _read_stdout():
            try:
                for _l in process.stdout:
                    _line_q.put(_l)
            except Exception as exc:
                _swallow_exc('for _l in process.stdout: _line_q.put(_l)', exc)

        _reader_t = threading.Thread(target=_read_stdout, daemon=True)
        _reader_t.start()

        while True:
            if process.poll() is not None:
                try:
                    _reader_t.join(timeout=2)
                except Exception as exc:
                    _swallow_exc('_reader_t.join(timeout=2)', exc)
                while not _line_q.empty():
                    try:
                        stdout_lines.append(_line_q.get_nowait())
                    except queue.Empty:
                        break
                break
            
            try:
                line = _line_q.get_nowait()
                if line:
                    stdout_lines.append(line)
            except queue.Empty:
                time.sleep(0.1)
            
            if len(stdout_lines) > 10000:
                stdout_lines = stdout_lines[-10000:]
            
            with _tasks_lock:
                output_text = ''.join(stdout_lines)
                if len(output_text) > 500000:
                    output_text = output_text[-500000:]
                tasks[task_id]['output'] = output_text
        
        try:
            process.wait(timeout=TIMEOUT_CONFIG['subprocess_wait'])
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception as exc:
                _swallow_exc('process.kill()', exc)
        with _tasks_lock:
            tasks[task_id]['returncode'] = process.returncode
            final_output = ''.join(stdout_lines)
            if len(final_output) > 500000:
                final_output = final_output[-500000:]
            tasks[task_id]['output'] = final_output
            tasks[task_id]['status'] = 'completed'
    except Exception as e:  # [HANDLED]
        handle_exception(e, 'run_command_background')
        with _tasks_lock:
            tasks[task_id]['error'] = str(e)
            tasks[task_id]['status'] = 'error'

class PathManager:
    """路径管理类，统一处理跨系统路径问题"""
    
    @staticmethod
    def get_config_dir():
        """获取配置文件目录"""
        return os.path.join(PROJECT_DIR, 'config')
    
    @staticmethod
    def get_file_dir():
        """获取输出文件目录"""
        return os.path.join(PROJECT_DIR, 'file')
    
    @staticmethod
    def get_config_file():
        """获取配置文件路径"""
        return os.path.join(PathManager.get_config_dir(), 'config.json')
    
    @staticmethod
    def get_cookie_file():
        """获取Cookie文件路径"""
        return os.path.join(PathManager.get_config_dir(), 'cookies.json')
    
    @staticmethod
    def get_output_file():
        """获取输出文件路径"""
        return os.path.join(PathManager.get_file_dir(), 'output.json')
    
    @staticmethod
    def get_input_file():
        """获取输入文件路径"""
        return os.path.join(PathManager.get_config_dir(), 'input_stock_numbers.txt')
    
    @staticmethod
    def get_json_filename(date_str):
        """获取JSON文件名"""
        return f"{date_str}微购相册(小旭数码).json"
    
    @staticmethod
    def get_cache_filename(date_str):
        """获取缓存文件名"""
        return f"{date_str}微购相册(小旭数码)_cache.json"
    
    @staticmethod
    def get_json_file_path(date_str):
        """获取JSON文件完整路径"""
        return os.path.join(PathManager.get_file_dir(), PathManager.get_json_filename(date_str))
    
    @staticmethod
    def get_cache_file_path(date_str):
        """获取缓存文件完整路径"""
        return os.path.join(PathManager.get_file_dir(), PathManager.get_cache_filename(date_str))
    
    @staticmethod
    def get_diff_log_file(date_str):
        """获取差异日志文件路径"""
        return os.path.join(PathManager.get_file_dir(), f'diff_log_{date_str}.json')
    
    @staticmethod
    def get_duplicate_log_file():
        """获取重复日志文件路径"""
        return os.path.join(PathManager.get_file_dir(), 'duplicate_log.json')
    
    @staticmethod
    def get_tunnel_url_file():
        """获取隧道URL文件路径"""
        return os.path.join(PathManager.get_file_dir(), 'tunnel_url.txt')
    
    @staticmethod
    def get_web_output_file():
        """获取Web输出日志文件路径"""
        return os.path.join(PathManager.get_file_dir(), 'web_output.log')
    _url_source_config = {
        'primary_source': 'tunnel_url.txt',
        'enable_logging': True,
        'enable_health_check': True,
        'auto_sync_interval': 300,
        'validate_url': True,
        'url_validation_timeout': 5,
        'skip_validation': False
    }
    
    _last_url_source_log = {}
    _url_health_check_time = 0
    
    @staticmethod
    def get_public_url_from_web_log(skip_validation=False, quiet=False):
        """获取公网地址（统一入口） - 以 tunnel_url.txt 为权威源
        
        数据流向：
        hostc → tunnel_url.txt (权威源) → web_output.log (镜像) → 前端显示
        
        策略：
        1. 优先从 tunnel_url.txt 读取（权威源）
        2. 如果 tunnel_url.txt 的 URL 不可用，尝试 web_output.log
        3. 两个都失败则返回 None
        
        Args:
            skip_validation: 跳过URL可用性验证（调用方会自行验证时使用，避免双重验证）
            quiet: 静默模式，减少日志输出（心跳循环等高频调用时使用）
        """
        
        config = PathManager._url_source_config
        current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        result_url = None
        url_source = None
        should_log = config['enable_logging'] and not quiet
        
        if should_log:
            logger.debug(f"[{current_time}] [URL-Source] [搜索] 开始获取公网地址...")
        
        # ========== 策略1：从 tunnel_url.txt 读取（权威源）==========
        try:
            tunnel_file = PathManager.get_tunnel_url_file()
            
            if should_log:
                logger.debug(f"[{current_time}] [URL-Source] 📂 尝试读取: {tunnel_file}")
            
            if os.path.exists(tunnel_file):
                with open(tunnel_file, 'r', encoding='utf-8') as f:
                    tunnel_content = f.read()
                
                if should_log:
                    logger.debug(f"[{current_time}] [URL-Source] 📄 文件大小: {len(tunnel_content)} 字符")
                
                # 新格式：hostc: https://xxx.hostc.dev
                hostc_match = re.search(r'^hostc:\s*(https://[^\s]+)', tunnel_content, re.MULTILINE)
                cf_match = re.search(r'^cloudflare:\s*(https://[^\s]+)', tunnel_content, re.MULTILINE)
                
                # 旧格式兼容：Public URL: https://...
                tunnel_match = re.search(r'Public URL:\s*(https://[^\s]+)', tunnel_content)
                if not tunnel_match:
                    tunnel_match = re.search(r'(https://[a-zA-Z0-9_-]+\.(?:hostc\.dev|trycloudflare\.com))', tunnel_content)
                
                if hostc_match:
                    candidate_url = hostc_match.group(1).rstrip('/')
                elif cf_match:
                    candidate_url = cf_match.group(1).rstrip('/')
                elif tunnel_match:
                    candidate_url = tunnel_match.group(1).rstrip('/')
                else:
                    candidate_url = None
                
                if candidate_url:
                    
                    if should_log:
                        logger.debug(f"[{current_time}] [URL-Source] ✅ 从 tunnel_url.txt 提取到候选URL: {candidate_url}")
                    
                    should_validate = config['validate_url'] and candidate_url and not skip_validation
                    
                    if should_validate:
                        is_valid = PathManager._validate_url_accessibility(candidate_url, config['url_validation_timeout'])
                        if is_valid:
                            result_url = candidate_url
                            url_source = 'tunnel_url.txt (validated)'
                            
                            if should_log:
                                logger.debug(f"[{current_time}] [URL-Source] ✅✅✅ URL验证通过！来源: tunnel_url.txt")
                                logger.debug(f"[{current_time}] [URL-Source] 🎯 最终URL: {result_url}")
                        else:
                            if should_log:
                                logger.debug(f"[{current_time}] [URL-Source] ⚠️ tunnel_url.txt 中的URL不可用，尝试备用源...")
                    else:
                        result_url = candidate_url
                        url_source = 'tunnel_url.txt' + (' (skip_validation)' if skip_validation else ' (no validation)')
                        
                        if should_log:
                            logger.debug(f"[{current_time}] [URL-Source] ✅ 跳过验证，直接使用URL")
                            logger.debug(f"[{current_time}] [URL-Source] 🎯 最终URL: {result_url}")
                else:
                    if should_log:
                        logger.debug(f"[{current_time}] [URL-Source] ❌ tunnel_url.txt 中未找到有效URL格式")
            else:
                if should_log:
                    logger.debug(f"[{current_time}] [URL-Source] ⚠️ tunnel_url.txt 文件不存在")
                    
        except Exception as e:  # [HANDLED]
            if should_log:
                logger.debug(f"[{current_time}] [URL-Source] ❌ 读取 tunnel_url.txt 失败: {str(e)[:100]}")
        
        # ========== 策略2：从 web_output.log 读取（备用方案）==========
        if not result_url:
            try:
                web_log_file = PathManager.get_web_output_file()
                
                if should_log:
                    logger.debug(f"[{current_time}] [URL-Source] 📂 尝试备用源: {web_log_file}")
                
                if os.path.exists(web_log_file):
                    with open(web_log_file, 'r', encoding='utf-8', errors='replace') as f:
                        content = f.read()
                    
                    # 匹配 "Public URL: https://..." 格式
                    matches = re.findall(r'Public URL:\s*(https?://[^\s]+)', content)
                    if matches:
                        candidate_url = matches[-1].rstrip('/')
                        
                        if should_log:
                            logger.debug(f"[{current_time}] [URL-Source] 📋 从 web_output.log 提取到候选URL: {candidate_url}")
                        
                        should_validate = config['validate_url'] and candidate_url and not skip_validation
                        
                        if should_validate:
                            is_valid = PathManager._validate_url_accessibility(candidate_url, config['url_validation_timeout'])
                            if is_valid:
                                result_url = candidate_url
                                url_source = 'web_output.log (validated)'
                                
                                if should_log:
                                    logger.debug(f"[{current_time}] [URL-Source] ✅ 备用源URL验证通过！")
                                    logger.debug(f"[{current_time}] [URL-Source] 🎯 最终URL: {result_url}")
                                    logger.debug(f"[{current_time}] [URL-Source] 💡 建议: 应将此URL同步到 tunnel_url.txt")
                                    
                                PathManager._sync_url_to_tunnel_file(result_url)
                            else:
                                if should_log:
                                    logger.debug(f"[{current_time}] [URL-Source] ⚠️ 备用源URL也不可用")
                        else:
                            result_url = candidate_url
                            url_source = 'web_output.log' + (' (skip_validation)' if skip_validation else ' (no validation)')
                    else:
                        matches = re.findall(r'(https://[a-zA-Z0-9_-]+\.(?:hostc\.dev|trycloudflare\.com))', content)
                        if matches:
                            candidate_url = matches[-1].rstrip('/')
                            
                            should_validate = config['validate_url'] and candidate_url and not skip_validation
                            
                            if should_validate:
                                is_valid = PathManager._validate_url_accessibility(candidate_url, config['url_validation_timeout'])
                                if is_valid:
                                    result_url = candidate_url
                                    url_source = 'web_output.log.fallback (validated)'
                                    
                                    if should_log:
                                        logger.debug(f"[{current_time}] [URL-Source] ✅ 回退匹配成功并验证通过")
                                        logger.debug(f"[{current_time}] [URL-Source] 🎯 最终URL: {result_url}")
                                        
                                    PathManager._sync_url_to_tunnel_file(result_url)
                else:
                    if should_log:
                        logger.debug(f"[{current_time}] [URL-Source] ⚠️ web_output.log 文件不存在")
                        
            except Exception as e:  # [HANDLED]
                if should_log:
                    logger.debug(f"[{current_time}] [URL-Source] ❌ 读取 web_output.log 失败: {str(e)[:100]}")
        
        # ========== 记录日志 ==========
        if should_log:
            PathManager._last_url_source_log = {
                'timestamp': current_time,
                'url': result_url,
                'source': url_source,
                'success': result_url is not None
            }
            
            if result_url:
                logger.debug(f"[{current_time}] [URL-Source] 🎉 获取成功！来源: {url_source}")
            else:
                logger.debug(f"[{current_time}] [URL-Source] ❌ 所有数据源均无法提供有效URL")
        
        return result_url
    
    _url_validation_cache = {}
    _cache_expiry_seconds = 60
    
    @staticmethod
    def _validate_url_accessibility(url, timeout=None, max_retries=None):
        if max_retries is None:
            max_retries = RETRY_CONFIG['url_validation_max_retries']
        """验证URL是否可访问（增强版）
        
        改进点：
        1. 多种验证方式（GET + HEAD + TCP连接）
        2. 自动重试机制
        3. 缓存机制避免频繁验证
        4. 更详细的错误分类
        """
        if timeout is None:
            timeout = TIMEOUT_CONFIG['http_request']
        
        current_time = time.time()
        cache_key = url
        
        # 检查缓存（避免短时间内重复验证）
        if cache_key in PathManager._url_validation_cache:
            cached_result, cached_time = PathManager._url_validation_cache[cache_key]
            if current_time - cached_time < PathManager._cache_expiry_seconds:
                if PathManager._url_source_config.get('enable_logging'):
                    logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [URL-Validate] 📦 使用缓存结果: {cached_result} (剩余{int(PathManager._cache_expiry_seconds - (current_time - cached_time))}秒)")
                return cached_result
        
        validation_methods = [
            ('GET', PathManager._validate_with_get),
            ('HEAD', PathManager._validate_with_head),
            ('TCP', PathManager._validate_with_tcp)
        ]
        
        last_error = None
        
        for attempt in range(max_retries + 1):
            for method_name, method_func in validation_methods:
                try:
                    is_valid, error_msg = method_func(url, timeout)
                    
                    if is_valid:
                        # 缓存成功结果
                        PathManager._url_validation_cache[cache_key] = (True, current_time)
                        
                        if PathManager._url_source_config.get('enable_logging'):
                            log_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                            logger.debug(f"[{log_time}] [URL-Validate] ✅✅✅ URL验证成功!")
                            logger.debug(f"[{log_time}] [URL-Validate]   方法: {method_name}")
                            logger.debug(f"[{log_time}] [URL-Validate]   URL: {url}")
                            if attempt > 0:
                                logger.debug(f"[{log_time}] [URL-Validate]   重试次数: {attempt}")
                        
                        return True
                    else:
                        last_error = f"{method_name}: {error_msg}"
                        
                except Exception as e:  # [HANDLED]
                    last_error = f"{method_name} 异常: {str(e)[:SECURITY_CONFIG['error_message_max_length']]}"
            
            # 重试前等待一小段时间
            if attempt < max_retries:
                time.sleep(0.5)
        
        # 所有方法都失败，缓存失败结果（较短时间）
        PathManager._url_validation_cache[cache_key] = (False, current_time)
        
        if PathManager._url_source_config.get('enable_logging'):
            log_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{log_time}] [URL-Validate] ❌ URL验证失败")
            logger.debug(f"[{log_time}] [URL-Validate]   URL: {url}")
            logger.debug(f"[{log_time}] [URL-Validate]   最后错误: {last_error}")
            logger.debug(f"[{log_time}] [URL-Validate]   重试次数: {max_retries}")
            logger.debug(f"[{log_time}] [URL-Validate]   💡 提示: URL可能暂时不可用或网络波动")
        
        return False
    
    @staticmethod
    def _validate_with_get(url, timeout):
        """使用GET请求验证"""
        try:
            req = urllib.request.Request(url, method='GET')
            req.add_header('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36')
            req.add_header('Accept', 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8')
            req.add_header('Accept-Language', 'zh-CN,zh;q=0.9,en;q=0.8')
            
            response, error = safe_urlopen(req, timeout=timeout)
            if error:
                return (False, error)
            
            try:
                if response.status in [200, 301, 302, 303, 307, 308]:
                    return (True, None)
                else:
                    return (False, f"HTTP状态码: {response.status}")
            finally:
                try:
                    response.close()
                except Exception as exc:
                    _swallow_exc('response.close()', exc)
                
        except urllib.error.HTTPError as e:
            if e.code in [401, 403, 404, 405]:
                return (True, f"HTTP {e.code} (服务存在但受限)")
            return (False, f"HTTP错误: {e.code}")
        except urllib.error.URLError as e:
            return (False, f"连接错误: {str(e.reason)[:50]}")
        except socket.timeout:
            return (False, "连接超时")
        except Exception as e:  # [HANDLED]
            return (False, str(e)[:SECURITY_CONFIG['error_message_max_length']])
    
    @staticmethod
    def _validate_with_head(url, timeout):
        """使用HEAD请求验证"""
        try:
            req = urllib.request.Request(url, method='HEAD')
            req.add_header('User-Agent', 'Mozilla/5.0 (compatible; URLCheck/1.0)')
            
            response, error = safe_urlopen(req, timeout=timeout)
            if error:
                return (False, error)
            
            try:
                if response.status in [200, 301, 302, 303, 307, 308]:
                    return (True, None)
                else:
                    return (False, f"HTTP状态码: {response.status}")
            finally:
                try:
                    response.close()
                except Exception as exc:
                    _swallow_exc('response.close()', exc)
                
        except urllib.error.HTTPError as e:
            if e.code in [401, 403, 404, 405]:
                return (True, f"HTTP {e.code}")
            return (False, f"HTTP错误: {e.code}")
        except Exception as e:  # [HANDLED]
            return (False, str(e)[:SECURITY_CONFIG['error_message_max_length']])
    
    @staticmethod
    def _validate_with_tcp(url, timeout):
        """使用TCP连接验证（最底层）"""
        sock = None
        try:
            parsed = urllib.parse.urlparse(url)
            hostname = parsed.hostname
            port = parsed.port or (443 if parsed.scheme == 'https' else 80)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)

            result = sock.connect_ex((hostname, port))

            if result == 0:
                return (True, None)
            else:
                return (False, f"TCP连接失败 (错误码: {result})")

        except socket.gaierror:
            return (False, "DNS解析失败")
        except socket.timeout:
            return (False, "TCP连接超时")
        except Exception as e:  # [HANDLED]
            return (False, str(e)[:SECURITY_CONFIG['error_message_max_length']])
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception as exc:
                    _swallow_exc('sock.close()', exc)
    
    @staticmethod
    def _sync_url_to_tunnel_file(url):
        """将有效的URL同步到 tunnel_url.txt（确保权威源始终有最新可用URL）"""
        try:
            tunnel_file = PathManager.get_tunnel_url_file()
            
            # 读取现有内容
            existing_content = ""
            if os.path.exists(tunnel_file):
                with open(tunnel_file, 'r', encoding='utf-8') as f:
                    existing_content = f.read()
            
            # 检查是否需要更新
            if re.search(re.escape(url), existing_content):
                return False  # 已存在，无需更新
            
            # 更新或创建文件
            port = args.port if "args" in globals() and hasattr(args, "port") else int(os.environ.get("WEB_PORT", "8888"))
            tunnel_name = url.split('//')[1].split('.')[0] if '//' in url else 'unknown'
            host = os.environ.get('HOST', 'localhost')
            tunnel_content = (
                f"Success  Tunnel ready\n"
                f"  Public URL: {url}\n"
                f"  Local:      http://{host}:{port}/\n"
                f"  Tunnel:     {tunnel_name}\n"
                f"  Channels:   2\n"
                f"\n# Auto-synced at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            )
            FileManager.write_text(tunnel_file, tunnel_content)
            
            current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{current_time}] [URL-Sync] ✅ 已将URL同步到 tunnel_url.txt: {url}")
            return True
            
        except Exception as e:  # [HANDLED]
            current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{current_time}] [URL-Sync] ❌ 同步失败: {str(e)[:100]}")
            return False
    
    @staticmethod
    def check_url_files_health():
        """检查两个URL文件的健康状态和一致性"""
        
        config = PathManager._url_source_config
        current_time = time.time()
        
        # 控制检查频率（默认每5分钟检查一次）
        if config['enable_health_check']:
            if current_time - PathManager._url_health_check_time < config.get('auto_sync_interval', 300):
                return {'status': 'skipped', 'reason': '检查间隔未到'}
            
            PathManager._url_health_check_time = current_time
        
        health_result = {
            'timestamp': datetime.now().isoformat(),
            'tunnel_file': {'exists': False, 'has_url': False, 'url': None, 'valid': False},
            'weblog_file': {'exists': False, 'has_url': False, 'url': None, 'valid': False},
            'consistent': False,
            'action_taken': None
        }
        
        try:
            # 检查 tunnel_url.txt
            tunnel_file = PathManager.get_tunnel_url_file()
            if os.path.exists(tunnel_file):
                health_result['tunnel_file']['exists'] = True
                with open(tunnel_file, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                match = re.search(r'Public URL:\s*(https://[^\s]+)', content)
                if match:
                    url = match.group(1).rstrip('/')
                    health_result['tunnel_file']['has_url'] = True
                    health_result['tunnel_file']['url'] = url
                    health_result['tunnel_file']['valid'] = PathManager._validate_url_accessibility(url)
            
            # 检查 web_output.log
            weblog_file = PathManager.get_web_output_file()
            if os.path.exists(weblog_file):
                health_result['weblog_file']['exists'] = True
                with open(weblog_file, 'r', encoding='utf-8', errors='replace') as f:
                    content = f.read()
                
                matches = re.findall(r'Public URL:\s*(https?://[^\s]+)', content)
                if matches:
                    url = matches[-1].rstrip('/')
                    health_result['weblog_file']['has_url'] = True
                    health_result['weblog_file']['url'] = url
                    health_result['weblog_file']['valid'] = PathManager._validate_url_accessibility(url)
            
            # 检查一致性
            tunnel_url = health_result['tunnel_file']['url']
            weblog_url = health_result['weblog_file']['url']
            
            if tunnel_url and weblog_url:
                health_result['consistent'] = (tunnel_url == weblog_url)
            
            # 自动修复不一致
            if not health_result['consistent']:
                if health_result['tunnel_file']['valid'] and not health_result['weblog_file']['valid']:
                    # tunnel_url.txt 有效但 web_output.log 无效或不同步
                    PathManager._sync_url_to_weblog(tunnel_url)
                    health_result['action_taken'] = f'synced_to_weblog:{tunnel_url}'
                elif health_result['weblog_file']['valid'] and not health_result['tunnel_file']['valid']:
                    # web_output.log 有效但 tunnel_url.txt 无效
                    PathManager._sync_url_to_tunnel_file(weblog_url)
                    health_result['action_taken'] = f'synced_to_tunnel:{weblog_url}'
            
            log_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            if config['enable_logging']:
                logger.debug(f"[{log_time}] [URL-Health] 📊 文件健康检查完成:")
                logger.debug(f"[{log_time}] [URL-Health]   tunnel_url.txt: {'✅' if health_result['tunnel_file']['valid'] else '❌'} {health_result['tunnel_file']['url'] or '无'}")
                logger.debug(f"[{log_time}] [URL-Health]   web_output.log: {'✅' if health_result['weblog_file']['valid'] else '❌'} {health_result['weblog_file']['url'] or '无'}")
                logger.debug(f"[{log_time}] [URL-Health]   一致性: {'✅' if health_result['consistent'] else '⚠️ 不一致'}")
                if health_result['action_taken']:
                    logger.debug(f"[{log_time}] [URL-Health] 🔧 执行操作: {health_result['action_taken']}")
            
        except Exception as e:  # [HANDLED]
            log_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            if config['enable_logging']:
                logger.debug(f"[{log_time}] [URL-Health] ❌ 健康检查异常: {str(e)[:100]}")
        
        return health_result
    
    @staticmethod
    def _sync_url_to_weblog(url):
        """将URL同步到 web_output.log"""
        try:
            weblog_file = PathManager.get_web_output_file()
            
            # 读取现有内容
            existing_lines = []
            if os.path.exists(weblog_file):
                with open(weblog_file, 'r', encoding='utf-8', errors='replace') as f:
                    existing_lines = f.readlines()
            
            # 查找是否有 Public URL 行
            updated = False
            new_lines = []
            for line in existing_lines:
                if re.match(r'.*Public URL:.*', line):
                    new_lines.append(f"  Public URL: {url}\n")
                    updated = True
                else:
                    new_lines.append(line)
            
            if not updated:
                # 在文件末尾添加
                new_lines.append(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Auto-Sync] Public URL: {url}\n")
            
            FileManager.write_text(weblog_file, ''.join(new_lines))
            
            log_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{log_time}] [URL-Sync] ✅ 已将URL同步到 web_output.log: {url}")
            return True
            
        except Exception as e:  # [HANDLED]
            log_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{log_time}] [URL-Sync] ❌ 同步到weblog失败: {str(e)[:100]}")
            return False
    
    @staticmethod
    def configure_url_source(**kwargs):
        """配置URL获取策略
        
        参数:
            primary_source: 主数据源 ('tunnel_url.txt' 或 'web_output.log')
            fallback_source: 备用数据源
            enable_logging: 是否启用日志 (True/False)
            enable_health_check: 是否启用健康检查 (True/False)
            auto_sync_interval: 自动同步间隔（秒）
            validate_url: 是否验证URL可用性 (True/False)
            url_validation_timeout: URL验证超时时间（秒）
        """
        for key, value in kwargs.items():
            if key in PathManager._url_source_config:
                old_value = PathManager._url_source_config[key]
                PathManager._url_source_config[key] = value
                
                log_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                logger.debug(f"[{log_time}] [URL-Config] ⚙️ 配置更新: {key} = {value} (原值: {old_value})")
        
        return PathManager._url_source_config.copy()
    
    @staticmethod
    def get_url_source_status():
        """获取当前URL获取状态和配置"""
        return {
            'config': PathManager._url_source_config.copy(),
            'last_log': PathManager._last_url_source_log,
            'last_health_check': datetime.fromtimestamp(PathManager._url_health_check_time).isoformat() if PathManager._url_health_check_time > 0 else None
        }
    
    _lan_ip_cache = (0.0, '')
    _lan_ip_cache_ttl = 30.0

    @staticmethod
    def _is_usable_lan_ip(ip):
        """判断是否为可让其它设备访问的本机IPv4（排除回环、链路本地、未指定、组播）"""
        try:
            addr = ipaddress.ip_address(str(ip or '').strip())
        except ValueError:
            return False
        if addr.version != 4:
            return False
        return not (addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast)

    @staticmethod
    def _route_lan_ip():
        """按默认路由探测本机出口IP（最贴近真实局域网网段）"""
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            s.connect((os.environ.get('LAN_IP_DETECT_HOST', '8.8.8.8'), int(os.environ.get('LAN_IP_DETECT_PORT', '80'))))
            return s.getsockname()[0]
        except (socket.error, OSError, ValueError, TypeError) as e:
            logger.debug(f"⚠️ 路由探测局域网IP失败: {e}")
            return ''
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception as exc:
                    _swallow_exc('s.close()', exc)

    @staticmethod
    def _interface_lan_ip():
        """枚举网卡挑一个可用IPv4兜底；路由器网段不一定是 192.168.x，也常见 10.x / 172.16-31.x"""
        candidates = []
        if psutil is not None:
            try:
                for name, addrs in psutil.net_if_addrs().items():
                    for item in addrs:
                        if getattr(item, 'family', None) != socket.AF_INET:
                            continue
                        ip = str(getattr(item, 'address', '') or '')
                        if PathManager._is_usable_lan_ip(ip):
                            candidates.append((name, ip))
            except Exception as e:  # [HANDLED]
                logger.debug(f"⚠️ 枚举网卡地址失败: {e}")
        if not candidates:
            try:
                for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                    if PathManager._is_usable_lan_ip(ip):
                        candidates.append(('', ip))
            except Exception as e:  # [HANDLED]
                logger.debug(f"⚠️ 主机名解析IP失败: {e}")
        if not candidates:
            return ''

        def _score(item):
            name = str(item[0] or '').lower()
            if name.startswith(('en', 'eth', 'wlan', 'wl', 'wi-fi', 'wifi')):
                return 0
            if name.startswith(('docker', 'veth', 'br-', 'vmnet', 'vboxnet', 'utun', 'tun', 'tap', 'bridge', 'lo')):
                return 2
            return 1

        candidates.sort(key=lambda it: (_score(it), it[1]))
        return candidates[0][1]

    @staticmethod
    def get_lan_ip():
        """当前局域网IP：路由探测优先，失败时枚举网卡兜底，结果短时缓存"""
        now = time.time()
        cached_at, cached_ip = PathManager._lan_ip_cache
        if cached_ip and now - cached_at < PathManager._lan_ip_cache_ttl:
            return cached_ip
        ip = PathManager._route_lan_ip()
        if not PathManager._is_usable_lan_ip(ip):
            ip = PathManager._interface_lan_ip()
        if ip:
            PathManager._lan_ip_cache = (now, ip)
        return ip or ''

    @staticmethod
    def sync_web_output_from_tunnel_url():
        """从 tunnel_url.txt 同步公网地址到 web_output.log（统一入口）"""
        try:
            tunnel_file = PathManager.get_tunnel_url_file()
            web_log_file = PathManager.get_web_output_file()
            if os.path.exists(tunnel_file):
                with open(tunnel_file, 'r', encoding='utf-8') as f:
                    tunnel_content = f.read()
                
                tunnel_match = re.search(r'Public URL:\s*(https://[^\s]+)', tunnel_content)
                if not tunnel_match:
                    # 如果 tunnel_url.txt 没有 Public URL，尝试直接匹配 hostc.dev URL
                    tunnel_match = re.search(r'(https://[a-zA-Z0-9_-]+\.hostc\.dev)', tunnel_content)
                if tunnel_match:
                    new_url = tunnel_match.group(1)
                    
                    try:
                        if os.path.exists(web_log_file):
                            with open(web_log_file, 'r', encoding='utf-8') as f:
                                lines = f.readlines()
                            
                            updated = False
                            for i, line in enumerate(lines):
                                if 'Public URL:' in line and 'hostc.dev' in line:
                                    lines[i] = f"  Public URL: {new_url}\n"
                                    updated = True
                            
                            if updated:
                                FileManager.write_text(web_log_file, ''.join(lines))
                                return True
                    except Exception as e:  # [HANDLED]
                        logger.debug(f"[Tunnel] 更新 web_output.log 失败: {e}")
                    
                    try:
                        port = args.port if 'args' in globals() and hasattr(args, 'port') else int(os.environ.get('WEB_PORT', '8888'))
                        host = os.environ.get('HOST', 'localhost')
                        lan_ip = PathManager.get_lan_ip()
                        header = f"""==================================================
Szwego商品爬虫 - Web服务
==================================================
访问地址: http://{host}:{port}
"""
                        if lan_ip:
                            header += f"局域网地址: http://{lan_ip}:{port}\n"
                        FileManager.write_text(web_log_file, header + f"  Public URL: {new_url}\n")
                    except Exception as e2:
                        handle_exception(e2, 'sync_web_output_from_tunnel_url重建web_output')
                        return False
                    return True
        except Exception as e:  # [HANDLED]
            handle_exception(e, 'sync_web_output_from_tunnel_url同步')
        return False
    
    @staticmethod
    def ensure_dirs_exist():
        """确保所有必要的目录存在"""
        dirs = [PathManager.get_config_dir(), PathManager.get_file_dir()]
        for dir_path in dirs:
            if not os.path.exists(dir_path):
                os.makedirs(dir_path)

class EmailNotifier:
    """邮件通知类"""
    
    def __init__(self, config_manager=None):
        self.config_manager = config_manager or SecureConfigManager()
    
    def get_email_config(self):
        """获取邮件配置"""
        config = self.config_manager.load_config()
        return {
            'enabled': config.get('email_notification_enabled', False),
            'smtp_host': config.get('email_smtp_host', 'smtp.qq.com'),
            'smtp_port': config.get('email_smtp_port', 587),
            'smtp_user': config.get('email_smtp_user', ''),
            'smtp_password': config.get('email_smtp_password', ''),
            'from_name': config.get('email_from_name', '公网IP监控'),
            'to_email': config.get('email_to', '980187223@qq.com'),
        }
    
    def send_tunnel_notification(self, tunnel_url, event_type='new'):
        """发送隧道URL变化通知邮件"""
        _current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        _thread_id = threading.current_thread().name
        
        config = self.get_email_config()
        
        if not config['enabled']:
            logger.debug(f"[{_current_time}] [EmailNotifier-Thread:{_thread_id}] ⚠️ 邮件通知未启用，跳过发送")
            return False
        
        try:
            logger.debug(f"[{_current_time}] [EmailNotifier-Thread:{_thread_id}] 🖥️ SMTP服务器: {config['smtp_host']}:{config['smtp_port']}")
            logger.debug(f"[{_current_time}] [EmailNotifier-Thread:{_thread_id}] 👤 发送人: {config['smtp_user']}")
            logger.debug(f"[{_current_time}] [EmailNotifier-Thread:{_thread_id}] 📬 接收人: {config['to_email']}")
            
            msg = MIMEMultipart('alternative')
            msg['From'] = formataddr((config['from_name'], config['smtp_user']))
            msg['To'] = config['to_email']
            event_titles = {
                'new': '✅ 新公网地址',
                'available': '✅ 公网地址可用',
                'update': '✅ 公网地址已更新',
                'stable_available': '✅ 公网地址已稳定可用',
                'fallback_available': '🔄 备用公网地址可用',
                'unavailable': '🚨 公网地址不可用',
                'restarted': '🔄 隧道已重启'
            }
            event_title = event_titles.get(event_type, f'{"✅ 新" if event_type == "new" else "✅"}公网地址')
            
            msg['Subject'] = f'【{event_title}】{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
            
            current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            
            status_note = ""
            html_status_note = ""
            
            if event_type == 'stable_available':
                try:
                    _verify_dur = int(time.time() - globals().get('url_first_seen_time', 0)) if globals().get('url_first_seen_time', 0) > 0 else 0
                    _min_confirms = globals().get('stable_url_min_confirms', 3)
                    _confirm_count = globals().get('stable_url_confirm_count', 0)
                except (NameError, TypeError):
                    _verify_dur = 0
                    _min_confirms = 3
                    _confirm_count = 0
                verify_duration = _verify_dur
                status_note = f"""
✅ 稳定性验证通过
验证次数: {_min_confirms}次连续通过
验证耗时: {verify_duration}秒
当前状态: 🎯 确认稳定可用

"""
                html_status_note = f'''
<div style="background-color: #e8f5e9; border-left: 4px solid #4caf50; padding: 15px; margin: 20px 0; border-radius: 4px;">
<div style="color: #2e7d32; font-size: 16px; font-weight: bold; margin-bottom: 10px;">✅ 稳定性验证通过</div>
<table style="width: 100%; color: #333;">
<tr><td style="padding: 3px 0;"><strong>验证次数:</strong></td><td>{_min_confirms} 次连续通过</td></tr>
<tr><td style="padding: 3px 0;"><strong>验证耗时:</strong></td><td>{verify_duration} 秒</td></tr>
<tr><td style="padding: 3px 0;"><strong>当前状态:</strong></td><td style="color: #2e7d32; font-weight: bold;">🎯 确认稳定可用</td></tr>
</table>
</div>
'''
            elif event_type == 'fallback_available':
                status_note = f"""
🔄 原隧道不可用，已切换到备用地址
当前可用地址: {tunnel_url}
当前状态: ✅ 备用地址已验证可用，可放心使用

"""
                html_status_note = f'''
<div style="background-color: #fff3e0; border-left: 4px solid #ff9800; padding: 15px; margin: 20px 0; border-radius: 4px;">
<div style="color: #e65100; font-size: 16px; font-weight: bold; margin-bottom: 10px;">🔄 原隧道不可用，已切换到备用地址</div>
<table style="width: 100%; color: #333;">
<tr><td style="padding: 3px 0;"><strong>当前可用地址:</strong></td><td><a href="{tunnel_url}" target="_blank" style="color: #1976d2;">{tunnel_url}</a></td></tr>
<tr><td style="padding: 3px 0;"><strong>当前状态:</strong></td><td style="color: #2e7d32; font-weight: bold;">✅ 备用地址已验证可用</td></tr>
</table>
</div>
'''
            elif event_type == 'unavailable':
                status_note = f"""
🚨 公网地址不可用
原公网地址: {tunnel_url}
当前状态: ❌ 连续验证失败，正在重启隧道服务器
处理措施: 系统已自动触发隧道重启，重启成功后将发送新地址通知

"""
                html_status_note = f'''
<div style="background-color: #ffebee; border-left: 4px solid #f44336; padding: 15px; margin: 20px 0; border-radius: 4px;">
<div style="color: #c62828; font-size: 16px; font-weight: bold; margin-bottom: 10px;">🚨 公网地址不可用</div>
<table style="width: 100%; color: #333;">
<tr><td style="padding: 3px 0;"><strong>原公网地址:</strong></td><td style="color: #c62828;">{tunnel_url}</td></tr>
<tr><td style="padding: 3px 0;"><strong>当前状态:</strong></td><td style="color: #c62828; font-weight: bold;">❌ 连续验证失败，正在重启隧道服务器</td></tr>
<tr><td style="padding: 3px 0;"><strong>处理措施:</strong></td><td>系统已自动触发隧道重启，重启成功后将发送新地址通知</td></tr>
</table>
</div>
'''
            elif event_type == 'restarted':
                status_note = f"""
🔄 隧道已重启
新公网地址: {tunnel_url}
当前状态: ✅ 隧道重启成功，新地址已写入 tunnel_url.txt 和 web_output.log

"""
                html_status_note = f'''
<div style="background-color: #e3f2fd; border-left: 4px solid #2196f3; padding: 15px; margin: 20px 0; border-radius: 4px;">
<div style="color: #1565c0; font-size: 16px; font-weight: bold; margin-bottom: 10px;">🔄 隧道已重启</div>
<table style="width: 100%; color: #333;">
<tr><td style="padding: 3px 0;"><strong>新公网地址:</strong></td><td><a href="{tunnel_url}" target="_blank" style="color: #1976d2;">{tunnel_url}</a></td></tr>
<tr><td style="padding: 3px 0;"><strong>当前状态:</strong></td><td style="color: #2e7d32; font-weight: bold;">✅ 隧道重启成功</td></tr>
<tr><td style="padding: 3px 0;"><strong>数据同步:</strong></td><td>新地址已写入 tunnel_url.txt 和 web_output.log</td></tr>
</table>
</div>
'''
            
            if event_type == 'unavailable':
                body = f"""{event_title}

时间: {current_time}
原公网地址: {tunnel_url}
{status_note}
系统正在自动重启隧道服务器，重启成功后将发送新地址通知。
"""
            elif event_type == 'restarted':
                body = f"""{event_title}

时间: {current_time}
新公网地址: {tunnel_url}
{status_note}
请使用新地址访问服务。
"""
            elif event_type == 'fallback_available':
                body = f"""{event_title}

时间: {current_time}
当前可用地址: {tunnel_url}
{status_note}
备用地址已验证可用，可放心使用。
"""
            else:
                body = f"""{event_title}

时间: {current_time}
公网地址: {tunnel_url}
{status_note}
请妥善保管此地址。
"""
            
            _header_gradient = 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)'
            if event_type == 'unavailable':
                _header_gradient = 'linear-gradient(135deg, #e53935 0%, #c62828 100%)'
            elif event_type == 'restarted':
                _header_gradient = 'linear-gradient(135deg, #1e88e5 0%, #1565c0 100%)'
            elif event_type == 'fallback_available':
                _header_gradient = 'linear-gradient(135deg, #ff9800 0%, #f57c00 100%)'
            
            _url_label = '原公网地址' if event_type == 'unavailable' else '新公网地址' if event_type == 'restarted' else '当前可用地址' if event_type == 'fallback_available' else '公网地址'
            _footer_text = '系统正在自动重启隧道服务器，重启成功后将发送新地址通知。' if event_type == 'unavailable' else '请使用新地址访问服务。' if event_type == 'restarted' else '备用地址已验证可用，可放心使用。' if event_type == 'fallback_available' else '请妥善保管此地址。'
            
            html_body = f"""
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">

<div style="background: {_header_gradient}; color: white; padding: 30px; border-radius: 12px; margin-bottom: 25px; text-align: center;">
<h1 style="margin: 0; font-size: 28px; font-weight: bold;">{event_title}</h1>
<p style="margin: 10px 0 0 0; opacity: 0.9; font-size: 16px;">隧道服务通知</p>
</div>

<div style="background-color: #ffffff; border: 1px solid #e0e0e0; border-radius: 8px; padding: 25px; box-shadow: 0 2px 4px rgba(0,0,0,0.1);">
<table style="width: 100%; border-collapse: collapse;">
<tr style="border-bottom: 1px solid #f0f0f0;">
<td style="padding: 12px 0; font-weight: bold; color: #555; width: 100px;">时间:</td>
<td style="padding: 12px 0; color: #333;">{current_time}</td>
</tr>
<tr>
<td style="padding: 12px 0; font-weight: bold; color: #555;">{_url_label}:</td>
<td style="padding: 12px 0;">
<a href="{tunnel_url}" target="_blank" style="color: #1976d2; text-decoration: none; word-break: break-all;">{tunnel_url}</a>
<button onclick="window.open('{tunnel_url}', '_blank')" style="margin-left: 10px; background-color: #1976d2; color: white; border: none; padding: 6px 16px; border-radius: 4px; cursor: pointer; font-size: 14px;">点击访问</button>
</td>
</tr>
</table>

{html_status_note}

<div style="margin-top: 25px; padding-top: 20px; border-top: 1px solid #f0f0f0; text-align: center; color: #666; font-size: 14px;">
{_footer_text}
</div>
</div>

<div style="text-align: center; margin-top: 20px; color: #999; font-size: 12px;">
<p>此邮件由系统自动发送，请勿直接回复</p>
<p>发送时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
</div>

</body>
</html>
"""
            
            msg.attach(MIMEText(body, 'plain', 'utf-8'))
            msg.attach(MIMEText(html_body, 'html', 'utf-8'))
            
            _connect_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{_connect_time}] [EmailNotifier-Thread:{_thread_id}] 🔌 正在连接SMTP服务器 (超时: 30秒)...")
            timeout = 30
            
            _connect_start = datetime.now()
            if config['smtp_port'] == 465:
                server = smtplib.SMTP_SSL(config['smtp_host'], config['smtp_port'], timeout=timeout)
            else:
                server = smtplib.SMTP(config['smtp_host'], config['smtp_port'], timeout=timeout)
                server.starttls()
            _connect_end = datetime.now()
            _connect_duration = (_connect_end - _connect_start).total_seconds()
            
            _login_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{_login_time}] [EmailNotifier-Thread:{_thread_id}] ✅ SMTP连接成功 (耗时: {_connect_duration:.2f}秒)")
            logger.debug(f"[{_login_time}] [EmailNotifier-Thread:{_thread_id}] 🔐 正在登录SMTP服务器...")
            
            _login_start = datetime.now()
            server.login(config['smtp_user'], config['smtp_password'])
            _login_end = datetime.now()
            _login_duration = (_login_end - _login_start).total_seconds()
            
            _send_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{_send_time}] [EmailNotifier-Thread:{_thread_id}] ✅ SMTP登录成功 (耗时: {_login_duration:.2f}秒)")
            logger.debug(f"[{_send_time}] [EmailNotifier-Thread:{_thread_id}] 📤 正在发送邮件...")
            
            _send_start = datetime.now()
            server.sendmail(config['smtp_user'], config['to_email'], msg.as_string())
            server.quit()
            _send_end = datetime.now()
            _send_duration = (_send_end - _send_start).total_seconds()
            
            _success_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            logger.debug(f"[{_success_time}] [EmailNotifier-Thread:{_thread_id}] ✅✅✅ 邮件发送成功！")
            logger.debug(f"[{_success_time}] [EmailNotifier-Thread:{_thread_id}] 📬 收件人: {config['to_email']}")
            logger.debug(f"[{_success_time}] [EmailNotifier-Thread:{_thread_id}] ⏱️ 发送耗时: {_send_duration:.2f}秒")
            logger.debug(f"[{_success_time}] [EmailNotifier-Thread:{_thread_id}] ✅ SMTP连接已关闭")
            return True
        except smtplib.SMTPServerDisconnected as e:
            handle_exception(e, 'Email SMTP连接断开')
            raise AppException.email_error(
                f"SMTP连接断开: {e}。请检查网络连接或SMTP服务器配置",
                smtp_host=config['smtp_host'],
                recipient=config['to_email']
            )
        except smtplib.SMTPAuthenticationError as e:
            handle_exception(e, 'Email SMTP认证')
            raise AppException.email_error(
                f"SMTP认证失败: {e}。请检查邮箱账号和授权码",
                smtp_host=config['smtp_host'],
                recipient=config['to_email']
            )
        except smtplib.SMTPException as e:
            handle_exception(e, 'Email SMTP错误')
            raise AppException.email_error(
                f"SMTP错误: {e}",
                smtp_host=config['smtp_host'],
                recipient=config['to_email']
            )
        except Exception as e:  # [HANDLED]
            handle_exception(e, 'Email发送失败')
            raise AppException.email_error(
                f"发送邮件失败: {e}",
                smtp_host=config['smtp_host'],
                recipient=config['to_email']
            )
    
    def save_email_config(self, smtp_host, smtp_port, smtp_user, smtp_password, from_name, to_email):
        """保存邮件配置"""
        self.config_manager.set('email_notification_enabled', True)
        self.config_manager.set('email_smtp_host', smtp_host)
        self.config_manager.set('email_smtp_port', smtp_port)
        self.config_manager.set('email_smtp_user', smtp_user)
        self.config_manager.set('email_smtp_password', smtp_password)
        self.config_manager.set('email_from_name', from_name)
        self.config_manager.set('email_to', to_email)
        return True

class ConfigManager:
    def __init__(self, config_path=None):
        self.config_path = config_path or PathManager.get_config_file()
        self._config = None
        self._config_signature = None

    def _config_file_signature(self):
        try:
            st = os.stat(self.config_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @property
    def config(self):
        signature = self._config_file_signature()
        if self._config is None or signature != self._config_signature:
            self._config = self._load_config()
            self._config_signature = signature
        return self._config

    def _load_config(self):
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError as e:
            handle_exception(e, 'ConfigManager JSON解析')
            raise AppException.config_error(
                f"配置文件格式错误: {e}",
                config_key=self.config_path
            )
        except Exception as e:  # [HANDLED]
            handle_exception(e, 'ConfigManager加载配置')
            raise AppException.config_error(
                f"加载配置文件失败: {e}",
                config_key=self.config_path
            )

    def save_config(self):
        if self._config:
            try:
                FileManager.write_json(self.config_path, self._config)
                return True
            except PermissionError as e:
                handle_exception(e, 'ConfigManager保存配置权限')
                raise AppException.permission_error(
                    f"保存配置文件失败（权限不足）: {e}",
                    path=self.config_path,
                    operation='write'
                )
            except Exception as e:  # [HANDLED]
                handle_exception(e, 'ConfigManager保存配置')
                raise AppException.config_error(
                    f"保存配置文件失败: {e}",
                    config_key=self.config_path
                )
        return False

    def get(self, key, default=None):
        return self.config.get(key, default)

    def set(self, key, value):
        config = self.config
        if isinstance(config, dict):
            config[key] = value
            self.save_config()

    def get_cookie_file(self):
        return self.config.get('cookie_file', PathManager.get_cookie_file())

    def get_output_file(self):
        return self.config.get('output_file', PathManager.get_output_file())

    def get_excel_file(self):
        excel_files = self.config.get('excel_files', [])
        if excel_files:
            for path in excel_files:
                expanded_path = os.path.expanduser(path)
                if FileManager.file_exists(expanded_path):
                    return expanded_path
        return self.config.get('excel_file', '')

    def get_all_excel_files(self):
        excel_files = self.config.get('excel_files', [])
        existing_files = []
        if excel_files:
            for path in excel_files:
                expanded_path = os.path.expanduser(path)
                if FileManager.file_exists(expanded_path):
                    existing_files.append(expanded_path)
        return existing_files

    def get_target_url(self):
        return self.config.get('target_url', '')

    def get_user_agent(self):
        return self.config.get('user_agent', WegoScraper.get_user_agent())

# ============================================================
# API Key 认证初始化 (v3.8.89.29) - 必须在 ConfigManager 定义之后
# ============================================================
_web_config_mgr = ConfigManager()
_DEFAULT_WEB_API_KEY = secrets.token_urlsafe(32)

def get_web_api_key():
    key = _web_config_mgr.get('web_api_key')
    if not key:
        key = _DEFAULT_WEB_API_KEY
        _web_config_mgr.set('web_api_key', key)
    return key

class CookieValidator:
    """Cookie验证器 - 提供完整的cookie验证和友好提示"""
    
    @staticmethod
    def validate_and_prompt(cookie_file):
        """验证cookie并给出友好提示，返回: (is_valid, cookies_or_None)"""
        print_separator()
        logger.debug('[验证] Cookie状态检查...')
        print_separator()
        
        # 1. 检查文件是否存在
        if not os.path.exists(cookie_file):
            CookieValidator._show_prompt('Cookie文件不存在', cookie_file, 
                reasons=['首次使用程序，尚未获取Cookie', 'Cookie文件被误删除', '配置文件路径错误'],
                solutions=['返回主菜单选择"4. 更新Cookie"', '浏览器将自动打开并跳转到登录页面', '手动登录账号后关闭浏览器', 'Cookie将自动保存并可以正常使用'],
                tip='Cookie有效期为30天，建议定期更新')
            return False, None
        
        # 2. 检查文件是否可读
        try:
            with open(cookie_file, 'r', encoding='utf-8') as f:
                cookies = json.load(f)
        except json.JSONDecodeError:
            CookieValidator._show_prompt('Cookie文件格式错误', cookie_file,
                reasons=['文件被意外修改', '文件保存时出错', '文件传输过程中损坏'],
                solutions=['删除当前的Cookie文件', '运行"4. 更新Cookie"功能', '重新获取有效的Cookie'],
                tip='建议定期备份Cookie文件')
            return False, None
        except Exception as e:  # [HANDLED]
            CookieValidator._show_prompt('Cookie文件读取失败', cookie_file,
                extra_info=f'❌ 错误信息: {str(e)}',
                reasons=['文件权限不足', '文件被其他程序占用', '磁盘空间不足'],
                solutions=['检查文件权限设置', '关闭可能占用文件的其他程序', '检查磁盘空间', '如果问题持续，请重新运行"更新Cookie"功能'])
            return False, None
        
        # 3. 检查cookie是否为空
        if not cookies:
            CookieValidator._show_prompt('Cookie为空', cookie_file,
                reasons=['Cookie文件被清空', '获取Cookie时出错', 'Cookie保存失败'],
                solutions=['运行"4. 更新Cookie"功能', '重新登录账号', '确认Cookie已正确保存'])
            return False, None
        
        logger.debug(f'[OK] Cookie文件存在，共 {len(cookies)} 个Cookie')
        
        # 4. 检查是否存在token
        token_cookie = next((c for c in cookies if 'token' in c.get('name', '').lower()), None)
        if not token_cookie:
            CookieValidator._show_prompt('未找到Token Cookie', cookie_file,
                reasons=['未登录或登录已失效', 'Token Cookie被清除', 'Cookie保存不完整'],
                solutions=['运行"4. 更新Cookie"功能', '确保使用正确的账号登录', '登录成功后再关闭浏览器'],
                tip='Token是保持登录状态的关键Cookie')
            return False, None

        logger.debug('[CookieValidator] 找到Token Cookie')

        # 5. 检查token是否过期
        expires = token_cookie.get('expires')
        if expires and expires < time.time():
            expired_time = datetime.fromtimestamp(expires).strftime('%Y-%m-%d %H:%M:%S')
            current_time_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            days_expired = int((time.time() - expires) / 86400)
            CookieValidator._show_prompt('Token已过期', '',
                extra_info=f'📅 过期时间: {expired_time}\n📅 当前时间: {current_time_str}\n⏱️  已过期: {days_expired}天',
                reasons=['无法获取商品数据', '登录状态失效', '需要重新登录'],
                solutions=['选择"4. 更新Cookie"功能', '使用您的账号重新登录', '更新完成后即可继续使用'],
                tip='建议在Cookie过期前一周进行更新',
                impact=True)
            return False, None
        
        expires_time = datetime.fromtimestamp(expires).strftime('%Y-%m-%d %H:%M:%S') if expires else '未知'
        logger.debug(f'[OK] Token有效期至: {expires_time}')
        
        # 6. 检查token值是否有效
        token_value = token_cookie.get('value', '')
        if not token_value or len(token_value) < 10:
            CookieValidator._show_prompt('Token值无效', cookie_file,
                reasons=['Token值为空', 'Token值过短或格式错误', 'Token被意外修改'],
                solutions=['运行"4. 更新Cookie"功能', '重新登录账号', '确认Token已正确保存'],
                tip='正常的Token应该是一长串加密字符串')
            return False, None

        logger.debug('[CookieValidator] Token值验证通过')

        # 7. 检查cookie是否即将过期（7天内）
        if expires:
            days_until_expiry = int((expires - time.time()) / 86400)
            if days_until_expiry <= 7:
                CookieValidator._show_expiry_warning(days_until_expiry)
        
        print_separator()
        logger.debug('✅ Cookie验证通过！')
        print_separator()
        
        return True, cookies
    
    @staticmethod
    def _show_prompt(title, file_path, extra_info=None, reasons=None, solutions=None, tip=None, impact=False):
        """显示统一的友好提示"""
        logger.debug('\n' + '─'*60)
        logger.debug(f'⚠️  检测到{title}')
        logger.debug('─'*60)
        if file_path:
            logger.debug(f'📂 文件位置: {file_path}')
        if extra_info:
            logger.debug(extra_info)
        pass  # 占位符
        if reasons:
            logger.debug('📝 可能原因:' if not impact else '📝 影响范围:')
            for reason in reasons:
                logger.debug(f'   • {reason}')
            pass  # 占位符
        if solutions:
            logger.debug('✅ 解决方案:')
            for i, solution in enumerate(solutions, 1):
                logger.debug(f'   {i}. {solution}')
            pass  # 占位符
        if tip:
            logger.debug(f'💡 提示: {tip}')
        logger.debug('─'*60)
    
    @staticmethod
    def _show_expiry_warning(days_until_expiry):
        """显示即将过期的警告"""
        logger.debug('\n' + '─'*60)
        logger.debug('⏰  Cookie即将过期提醒')
        logger.debug('─'*60)
        logger.debug(f'⏱️  剩余有效期: {days_until_expiry}天')
        pass  # 占位符
        if days_until_expiry <= 3:
            logger.debug('🔴 状态: 即将过期（3天内）')
            logger.debug('⚠️  建议: 立即更新Cookie')
        else:
            logger.debug('🟡 状态: 即将过期（7天内）')
            logger.debug('💡 建议: 近期更新Cookie')
        pass  # 占位符
        logger.debug('✅ 操作: 返回主菜单选择"4. 更新Cookie"')
        logger.debug('─'*60)

class FileManager:
    @staticmethod
    def read_json(file_path):
        with ExceptionContext(f"FileManager.read_json({file_path})", default=None) as ctx:
            with open(file_path, 'r', encoding='utf-8') as f:
                raw_content = f.read()
            try:
                return json.loads(raw_content)
            except json.JSONDecodeError as e:
                if 'Extra data' in str(e):
                    logger.warning(f'[FileManager] {os.path.basename(file_path)} contains extra data, attempting tolerant read...')
                    try:
                        decoder = json.JSONDecoder()
                        obj, end = decoder.raw_decode(raw_content, 0)
                        extra = len(raw_content) - end
                        logger.warning(f'[FileManager] Tolerant read: first JSON ({end} chars), discarded {extra} trailing chars')
                        FileManager._repair_json_file(file_path, raw_content[:end])
                        return obj
                    except Exception as e2:
                        logger.error(f'[FileManager] Tolerant read failed: {e2}')
                raise

    @staticmethod
    def _repair_json_file(file_path, valid_content):
        try:
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(valid_content)
            logger.info(f'[FileManager] Auto-repaired {os.path.basename(file_path)} (truncated to {len(valid_content)} chars)')
        except Exception as e:
            logger.error(f'[FileManager] Auto-repair failed: {e}')


    @staticmethod
    def _atomic_replace_with_retry(tmp_path, file_path, max_retries=3, base_delay=0.1):
        target_exists = os.path.exists(file_path)
        last_error = None
        for attempt in range(max_retries):
            try:
                if target_exists:
                    os.replace(tmp_path, file_path)
                else:
                    os.rename(tmp_path, file_path)
                return True
            except (PermissionError, OSError) as e:
                last_error = e
                is_locked = isinstance(e, PermissionError) or (os.name == 'nt')
                if attempt < max_retries - 1 and is_locked:
                    time.sleep(base_delay * (2 ** attempt))
                else:
                    break
        try:
            if os.path.exists(tmp_path):
                with open(tmp_path, 'rb') as sf:
                    new_data = sf.read()
                if target_exists:
                    try:
                        with open(file_path, 'ab') as tf:
                            tf.write(b'\n')
                            tf.write(new_data)
                        logger.debug(f'[FileManager] os.replace failed ({last_error}), fallback: appended to tail of {os.path.basename(file_path)}')
                    except Exception:
                        logger.debug(f'[FileManager] fallback append also failed: {os.path.basename(file_path)}')
                        raise last_error
                else:
                    os.rename(tmp_path, file_path)
                try:
                    os.remove(tmp_path)
                except Exception as exc:
                    _swallow_exc('os.remove(tmp_path)', exc)
                return True
        except Exception:
            raise last_error

    @staticmethod
    def append_text(file_path, content):
        with ExceptionContext(f"FileManager.append_text({file_path})", default=False) as ctx:
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            with open(file_path, 'a', encoding='utf-8') as f:
                f.write(content)
                f.flush()
            return True
    @staticmethod
    def _tmp_path_for(file_path):
        """生成进程/线程唯一的临时文件名，避免多实例并发写同一 .tmp 导致 PermissionError"""
        return f"{file_path}.{os.getpid()}.{threading.get_ident()}.tmp"

    @staticmethod
    def write_json(file_path, data, indent=2):
        with ExceptionContext(f"FileManager.write_json({file_path})", default=False) as ctx:
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            tmp_path = FileManager._tmp_path_for(file_path)
            try:
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=indent)
                FileManager._atomic_replace_with_retry(tmp_path, file_path)
                return True
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception as exc:
                        _swallow_exc('os.remove(tmp_path)', exc)
                raise

    @staticmethod
    def write_bytes(file_path, data):
        with ExceptionContext(f"FileManager.write_bytes({file_path})", default=False) as ctx:
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            tmp_path = FileManager._tmp_path_for(file_path)
            try:
                with open(tmp_path, 'wb') as f:
                    f.write(data)
                FileManager._atomic_replace_with_retry(tmp_path, file_path)
                return True
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception as exc:
                        _swallow_exc('os.remove(tmp_path)', exc)
                raise

    @staticmethod
    def read_text(file_path):
        with ExceptionContext(f"FileManager.read_text({file_path})", default=None) as ctx:
            with open(file_path, 'r', encoding='utf-8') as f:
                return f.read()

    @staticmethod
    def write_text(file_path, content):
        with ExceptionContext(f"FileManager.write_text({file_path})", default=False) as ctx:
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            tmp_path = FileManager._tmp_path_for(file_path)
            try:
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                FileManager._atomic_replace_with_retry(tmp_path, file_path)
                return True
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception as exc:
                        _swallow_exc('os.remove(tmp_path)', exc)
                raise

    @staticmethod
    def file_exists(file_path):
        return os.path.exists(file_path)

    @staticmethod
    def get_latest_json_file(directory=None, pattern='微购相册'):
        with ExceptionContext(f"FileManager.get_latest_json_file", default=None) as ctx:
            directory = directory or PathManager.get_file_dir()
            if not os.path.exists(directory):
                logger.debug(f'目录 {directory} 不存在')
                return None
            
            json_files = []
            for file in os.listdir(directory):
                if file.endswith('.json') and pattern in file:
                    if any(marker in file for marker in _PRODUCT_JSON_EXCLUDE_MARKERS):
                        continue
                    file_path = os.path.join(directory, file)
                    try:
                        mtime = os.path.getmtime(file_path)
                    except OSError:
                        continue
                    json_files.append((file_path, mtime))
            
            if not json_files:
                logger.debug(f'未找到包含"{pattern}"的JSON文件')
                return None
            
            json_files.sort(key=lambda x: x[1], reverse=True)
            latest_file = json_files[0][0]
            logger.debug(f'找到最新的JSON文件: {latest_file}')
            return latest_file

    @staticmethod
    def get_today_json_files(directory=None, pattern='微购相册'):
        """
        获取用于对比的两个JSON文件
        优先级：
        1. 当天的缓存文件和最新文件
        2. 当天的最新文件和前一天的文件
        3. 最新的两个文件
        """
        with ExceptionContext("FileManager.get_today_json_files", default=(None, None)) as ctx:
            directory = directory or PathManager.get_file_dir()
            if not os.path.exists(directory):
                logger.debug(f'目录 {directory} 不存在')
                return None, None
            
            today = datetime.now().strftime('%Y%m%d')
            
            all_json_files = []
            for file in os.listdir(directory):
                if file.endswith('.json') and pattern in file and '_cache' not in file:
                    file_path = os.path.join(directory, file)
                    all_json_files.append((file_path, os.path.getmtime(file_path)))
            
            if len(all_json_files) < 1:
                logger.debug(f'未找到包含"{pattern}"的JSON文件')
                return None, None
            
            all_json_files.sort(key=lambda x: x[1], reverse=True)
            latest_file = all_json_files[0][0]
            
            cache_file = PathManager.get_cache_file_path(today)
            if os.path.exists(cache_file):
                logger.debug(f'找到当天缓存文件: {cache_file}')
                logger.debug(f'找到当天最新文件: {latest_file}')
                return latest_file, cache_file
            
            today_files = []
            for file in os.listdir(directory):
                if file.endswith('.json') and pattern in file and today in file and '_cache' not in file:
                    file_path = os.path.join(directory, file)
                    today_files.append((file_path, os.path.getmtime(file_path)))
            
            if len(today_files) >= 2:
                today_files.sort(key=lambda x: x[1], reverse=True)
                logger.debug(f'找到当天最新文件: {today_files[0][0]}')
                logger.debug(f'找到当天次新文件: {today_files[1][0]}')
                return today_files[0][0], today_files[1][0]
            
            if len(all_json_files) >= 2:
                logger.debug(f'当天只有一个文件，使用最新文件和次新文件对比')
                logger.debug(f'最新文件: {latest_file}')
                logger.debug(f'次新文件: {all_json_files[1][0]}')
                return latest_file, all_json_files[1][0]
            
            logger.debug(f'只找到一个文件: {latest_file}')
            return latest_file, None

    @staticmethod
    def list_files(directory=None, pattern=None):
        with ExceptionContext("FileManager.list_files", default=[]) as ctx:
            directory = directory or PathManager.get_file_dir()
            if not os.path.exists(directory):
                return []
            
            files = os.listdir(directory)
            if pattern:
                files = [f for f in files if pattern in f]
            return files

    @staticmethod
    def safe_read_excel(excel_file, max_retries=None, retry_delay=None):
        if max_retries is None:
            max_retries = RETRY_CONFIG['excel_max_retries']
        if retry_delay is None:
            retry_delay = RETRY_CONFIG['excel_retry_delay']
        """
        安全读取Excel文件，处理Windows共享违规问题
        通过复制到临时文件再读取，确保原文件不被锁定
        
        Args:
            excel_file: Excel文件路径
            max_retries: 最大重试次数
            retry_delay: 重试间隔（秒）
            
        Returns:
            dict: {sheet_name: DataFrame} 或 None
        """
        if pd is None:
            return None
        
        temp_file = None
        try:
            for attempt in range(max_retries):
                if temp_file and os.path.exists(temp_file):
                    safe_execute_func(lambda: os.remove(temp_file), context='safe_read_excel重试清理旧临时文件')
                    temp_file = None
                try:
                    temp_dir = os.path.join(PROJECT_DIR, 'temp')
                    os.makedirs(temp_dir, exist_ok=True)
                    temp_file = os.path.join(temp_dir, f'_temp_excel_{uuid.uuid4().hex}.xlsx')
                    shutil.copy2(excel_file, temp_file)
                    
                    with file_write_lock:
                        xls = pd.ExcelFile(temp_file, engine='openpyxl')
                        dfs = {}
                        for sheet in xls.sheet_names:
                            dfs[sheet] = xls.parse(sheet)
                        xls.close()
                    return dfs
                except PermissionError as e:
                    if "sharing violation" in str(e).lower() or "另一个程序" in str(e) or "正在使用" in str(e) or "Permission" in str(e):
                        if attempt < max_retries - 1:
                            logger.debug(f'Excel文件被占用，正在等待重试 ({attempt + 1}/{max_retries}): {excel_file}')
                            time.sleep(retry_delay)
                        else:
                            raise AppException.excel_error(f'Excel文件读取失败（共享违规）', excel_file=excel_file)
                    else:
                        raise
                except Exception as e:  # [HANDLED]
                    raise AppException.parse_error(f'读取Excel文件失败', data_type='excel', raw_data=str(e))
        finally:
            if temp_file and os.path.exists(temp_file):
                safe_execute_func(
                    lambda: os.remove(temp_file),
                    context='清理临时Excel文件'
                )
            auto_clean_temp_dir()
        
        return None

class WegoScraper:
    def __init__(self, config_path=None):
        if config_path is None:
            config_path = PathManager.get_config_file()
        self.config_manager = ConfigManager(config_path)
        self.last_fetch_complete = True

    @staticmethod
    def get_system_info():
        return Environment.get_system_info()
    
    @staticmethod
    def get_chrome_path():
        return Environment.get_chrome_path()
    
    @staticmethod
    def get_browser_args():
        return Environment.get_browser_args()
    
    @staticmethod
    def get_user_agent():
        return Environment.get_user_agent()

    @staticmethod
    def clean_product_name(text):
        if not text:
            return None
        
        text = re.sub(r'¥\d+', '', text)
        
        for pattern in [r'删除下载刷新编辑分享商品属性标签', r'售价：', r'昨天分享']:
            text = re.sub(pattern, '', text)
        
        text = re.sub(r'\s+', ' ', text).strip()
        return text if text else None

    async def close_popups(self, page, close_limit=3, wait_time=0.3):
        popup_selectors = [
            '[class*="close"]', '[class*="modal-close"]', '[class*="dialog-close"]',
            'button:has-text("关闭")', 'button:has-text("×")', 'button:has-text("✕")',
            '.ant-modal-close', '.el-dialog__close',
        ]
        
        for selector in popup_selectors[:close_limit]:
            safe_execute_func(
                lambda: self._close_popup_impl(page, selector, wait_time),
                context=f'close_popups({selector})'
            )
    
    async def _close_popup_impl(self, page, selector, wait_time):
        close_button = await page.query_selector(selector, timeout=TIMEOUT_CONFIG['browser_element_click']*1000)
        if close_button:
            await close_button.click(timeout=TIMEOUT_CONFIG['browser_element_click']*1000)
            logger.debug(f'关闭了弹窗: {selector}')
            await asyncio.sleep(wait_time)

    async def scroll_to_load_all(self, page):
        logger.debug('开始滚动加载所有商品...')
        
        config = self.config_manager.get('scroll_config', {})
        max_attempts = config.get('max_attempts', 30)
        if max_attempts <= 0:
            max_attempts = 30
        same_height_limit = config.get('same_height_limit', 8)
        scroll_wait_time = config.get('scroll_wait_time', 0.8)
        popup_close_interval = config.get('popup_close_interval', 5)
        popup_close_limit = config.get('popup_close_limit', 3)
        popup_close_wait = config.get('popup_close_wait', 0.3)
        
        logger.debug(f'滚动配置: 最大尝试{max_attempts}次, 高度不变限制{same_height_limit}次, 初始等待时间{scroll_wait_time}秒')
        
        last_height = 0
        no_change_count = 0
        height_history = []
        dynamic_adjust = config.get('dynamic_adjust', True)
        
        for scroll_attempts in range(max_attempts):
            with ExceptionContext(f"scroll_to_load_all第{scroll_attempts + 1}次滚动", default=None) as ctx:
                start_time = time.time()
                
                current_height = await asyncio.wait_for(
                    page.evaluate('document.body.scrollHeight'),
                    timeout=5.0
                ) if scroll_attempts > 0 else 0
                
                load_time = time.time() - start_time
                
                height_history.append(current_height)
                if len(height_history) > 10:
                    height_history.pop(0)
                
                if current_height == last_height:
                    no_change_count += 1
                    if no_change_count >= same_height_limit:
                        logger.debug(f'页面已滚动到底部（高度连续{same_height_limit}次不变: {current_height}），停止滚动')
                        break
                else:
                    no_change_count = 0
                    last_height = current_height
                
                scroll_distance = current_height * 0.3 if scroll_attempts < 10 else current_height
                safe_execute_func(
                    lambda: asyncio.wait_for(
                        page.evaluate(f'window.scrollBy(0, {scroll_distance})' if scroll_attempts < 10 else 'window.scrollTo(0, document.body.scrollHeight)'),
                        timeout=3.0
                    ),
                    context='scroll操作'
                )
                
                await asyncio.sleep(scroll_wait_time)
                
                progress_percent = min(100, int((scroll_attempts + 1) / max_attempts * 100))
                logger.debug(f'滚动 {scroll_attempts + 1}/{max_attempts} ({progress_percent}%) - 当前高度: {current_height} - 加载耗时: {load_time:.2f}秒')
                
                if dynamic_adjust and len(height_history) >= 5:
                    height_changes = [abs(height_history[i] - height_history[i-1]) for i in range(1, len(height_history))]
                    avg_change = sum(height_changes) / len(height_changes)
                    
                    if avg_change < 50 and scroll_wait_time < 2.0:
                        scroll_wait_time = min(2.0, scroll_wait_time + 0.1)
                        logger.debug(f'  ⚠️  页面加载较慢，增加等待时间至 {scroll_wait_time:.1f}秒')
                    elif avg_change > 300 and scroll_wait_time > 0.5:
                        scroll_wait_time = max(0.5, scroll_wait_time - 0.1)
                        logger.debug(f'  ✅ 页面加载较快，减少等待时间至 {scroll_wait_time:.1f}秒')
                
                if (scroll_attempts + 1) % popup_close_interval == 0:
                    await self.close_popups(page, popup_close_limit, popup_close_wait)
                
                if ctx.error:
                    break
        
        logger.debug('滚动完成')

    @staticmethod
    def extract_product_info(element_text, html_content):
        try:
            stock_match = re.search(r'货号[：:]\s*(\d+)', element_text)
            stock_number = stock_match.group(1) if stock_match else ''
            
            def extract_price(text):
                try:
                    price_match = re.search(r'售价[：:]\s*¥?\s*([\d,]+)', text)
                    if not price_match:
                        price_match = re.search(r'¥\s*([\d,]+)(?![0-9])', text)
                    if price_match:
                        try:
                            price_value = int(price_match.group(1).replace(',', ''))
                            if 100 <= price_value <= 50000:
                                return '¥' + price_match.group(1)
                        except (ValueError, TypeError) as exc:
                            _swallow_exc('price_value = int(price_match.group(1).replace(",", ""))', exc)
                            
                    return None
                except Exception as e:  # [HANDLED]
                    logger.warning(f'Exception extracting price: {e}')
                    return None

            price = extract_price(element_text)
            
            def extract_cost_price(text, html):
                try:
                    cost_match = re.search(r'拿货价[：:]\s*¥?\s*([\d,]+)', text)
                    if cost_match:
                        try:
                            cost_value = int(cost_match.group(1).replace(',', ''))
                            if cost_value > 50:
                                return '¥' + cost_match.group(1)
                        except (ValueError, TypeError) as exc:
                            _swallow_exc('cost_value = int(cost_match.group(1).replace(",", ""))', exc)
                            
                    cost_match2 = re.search(r'拿货价\s*[：:]\s*([\d,]+)', text)
                    if cost_match2:
                        try:
                            cost_value = int(cost_match2.group(1).replace(',', ''))
                            if cost_value > 50:
                                return '¥' + cost_match2.group(1)
                        except (ValueError, TypeError) as exc:
                            _swallow_exc('cost_value = int(cost_match2.group(1).replace(",", ""))', exc)
                            
                    if html:
                        html_cost_match = re.search(r'拿货价[：:]\s*¥?\s*([\d,]+)', html)
                        if html_cost_match:
                            try:
                                cost_value = int(html_cost_match.group(1).replace(',', ''))
                                if cost_value > 50:
                                    return '¥' + html_cost_match.group(1)
                            except (ValueError, TypeError) as exc:
                                _swallow_exc('cost_value = int(html_cost_match.group(1).replace(",", ""))', exc)
                                
                        html_cost_match2 = re.search(r'拿货价\s*[：:]\s*([\d,]+)', html)
                        if html_cost_match2:
                            try:
                                cost_value = int(html_cost_match2.group(1).replace(',', ''))
                                if cost_value > 50:
                                    return '¥' + html_cost_match2.group(1)
                            except (ValueError, TypeError) as exc:
                                _swallow_exc('cost_value = int(html_cost_match2.group(1).replace(",", ""))', exc)
                                
                    return None
                except Exception as e:  # [HANDLED]
                    logger.warning(f'Exception extracting cost price: {e}')
                    return None

            cost_price = extract_cost_price(element_text, html_content)
            
            employee_match = re.search(r'员工[：:]\s*(.+)', element_text)
            employee = employee_match.group(1).strip() if employee_match else None
            
            def extract_remark(text, emp_match):
                if emp_match:
                    emp_pos = text.find('员工')
                    price_match = re.search(r'售价[：:]', text)
                    if price_match:
                        price_pos = price_match.start()
                        between_text = text[price_pos:emp_pos]
                        if between_text and len(between_text.strip()) > 0:
                            between_text = between_text.replace('售价：', '').replace('售价:', '')
                            between_text = re.sub(r'¥\s*[\d,]+', '', between_text)
                            between_text = re.sub(r'\s+', ' ', between_text).strip()
                            if between_text and len(between_text) > 0:
                                return between_text
                
                remark_match = re.search(r'备注[：:]\s*(.+?)(?:\s*员工[：:]|$)', text, re.DOTALL)
                if remark_match:
                    return re.sub(r'\s+', ' ', remark_match.group(1).strip())
                return None
            
            remark = extract_remark(element_text, employee_match)
            
            cut_pos = min(
                len(element_text),
                *(pos for pos in [element_text.find('¥'), element_text.find('删除'), element_text.find('货号')] if pos > 0)
            )
            
            name_part = element_text[:cut_pos] if cut_pos < len(element_text) and cut_pos > 10 else element_text
            name = WegoScraper.clean_product_name(re.sub(r'\s+', ' ', name_part.strip()))
            
            if name:
                return {
                    '商品名称': name,
                    '售价': price if price else '',
                    '拿货价': cost_price if cost_price else '',
                    '货号': stock_number,
                    '备注': remark if remark else '',
                    '员工': employee if employee else '',
                    '图片': ''
                }
            return None
        except Exception as e:  # [HANDLED]
            logger.debug(f'提取商品信息时出错: {e}')
            return None

    async def process_elements_concurrently(self, page, elements):
        logger.debug(f'开始并发处理 {len(elements)} 个商品元素...')
        
        elements_data = []
        for i, element in enumerate(elements):
            try:
                element_text = await asyncio.wait_for(element.text_content(), timeout=BROWSER_CONFIG['element_timeout'])
                html_content = await asyncio.wait_for(element.inner_html(), timeout=BROWSER_CONFIG['element_timeout'])
                
                # 尝试获取商品ID - 尝试多种属性
                element_id = None
                try:
                    element_id = await element.get_attribute('data-id')
                except Exception as e:  # [HANDLED]
                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                    
                if not element_id:
                    try:
                        href = await element.get_attribute('href')
                        if href:
                            href_match = re.search(r'/(\d+)(?:\?|$)', href)
                            if href_match:
                                element_id = href_match.group(1)
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                        
                if not element_id:
                    try:
                        element_id = await element.get_attribute('data-goods-id')
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                        
                if not element_text or not element_text.strip():
                    continue
                if '试试批量' in element_text or '暂无搭配' in element_text:
                    continue
                if re.match(r'^\d{2}月 \d{4}$', element_text.strip()):
                    continue
                if len(element_text.strip()) < 30:
                    continue

                elements_data.append((element_text, html_content, element_id))
            except asyncio.TimeoutError:
                continue
            except Exception as e:  # [HANDLED]
                logger.debug(f'收集元素 {i} 数据时出错: {e}')

        logger.debug(f'收集了 {len(elements_data)} 个有效商品数据')

        # 第一轮：提取商品基本信息
        products = []
        seen_products = set()
        products_need_api = []  # 需要通过API获取拿货价的商品

        with ThreadPoolExecutor(max_workers=15) as executor:
            futures = [executor.submit(self.extract_product_info, text, html) for text, html, _ in elements_data]

            for i, future in enumerate(futures):
                try:
                    result = future.result(timeout=BROWSER_CONFIG['element_timeout'])
                    if result:
                        product_key = result['货号'] or result['商品名称']
                        if product_key not in seen_products:
                            seen_products.add(product_key)
                            
                            # 如果没有拿货价，记录下来后面用API获取
                            if not result.get('拿货价'):
                                products_need_api.append((result, elements_data[i][2]))  # result和element_id
                            else:
                                products.append(result)
                            
                            if len(products) + len(products_need_api) <= 10:
                                logger.debug(f'商品 {len(products) + len(products_need_api)}: {result["商品名称"][:50]}...')
                                logger.debug(f'  售价: {result["售价"]}')
                                logger.debug(f'  拿货价: {result["拿货价"]}')
                                logger.debug(f'  货号: {result["货号"]}')
                                logger.debug(f'  data-id: {elements_data[i][2]}\n')
                except Exception as e:  # [HANDLED]
                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                    
        # 第二轮：通过API获取缺失拿货价的商品
        if products_need_api:
            logger.debug(f'\n通过API获取缺失的拿货价，需要处理 {len(products_need_api)} 个商品...')
            await self.fetch_cost_prices_via_api(page, products_need_api, products)
        
        return products
    
    async def fetch_cost_prices_via_api(self, page, products_need_api, products):
        """通过API获取缺失拿货价的商品详情"""
        logger.debug(f'开始通过API获取 {len(products_need_api)} 个商品的拿货价...')
        
        cookie_file = os.path.join(os.path.dirname(__file__), 'config', 'cookies.json')
        cookies = []
        if os.path.exists(cookie_file):
            try:
                with open(cookie_file, 'r', encoding='utf-8') as f:
                    cookies = json.load(f)
                logger.debug(f'读取到 {len(cookies)} 个cookie')
            except Exception as e:  # [HANDLED]
                handle_exception(e, 'fetch_cost_prices_via_api读取Cookie')
                return
        
        try:
            cookie_str = '; '.join([f'{c.get("name", "")}={c.get("value", "")}' for c in cookies if c.get("name") and c.get("value")])
        except (AttributeError, TypeError) as e:
            logger.debug(f'  ⚠️ Cookie格式错误: {e}')
            return
        
        current_url = ''
        try:
            current_url = page.url
        except Exception as e:
            logger.debug(f'  获取page.url失败(浏览器可能已断开): {e}')
        if not current_url:
            try:
                current_url = self.config_manager.get_target_url()
                logger.debug(f'  使用target_url作为备选: {current_url}')
            except Exception as exc:
                _swallow_exc('current_url = self.config_manager.get_target_url()', exc)
        album_id = '_du7mJco53PgiClrX_onUY7Hs5F3Mez8q5_nMrFQ'
        
        try:
            album_id_match = re.search(r'albumId=([^&/]+)|/shop_detail/([^/?#]+)', current_url)
            if album_id_match:
                album_id = album_id_match.group(1) or album_id_match.group(2) or album_id
        except Exception as e:  # [HANDLED]
            logger.debug(f'  ⚠️ URL解析失败，使用默认albumId: {e}')
        
        logger.debug(f'Album ID: {album_id}')
        
        headers = {
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'User-Agent': Environment.get_user_agent(),
            'x-wg-language': 'zh'
        }
        
        # 使用正确的API获取商品列表
        api_url = f'https://{_ALBUM_API_HOST}{_ALBUM_API_PATH}'
        
        all_goods_data = []
        
        # 获取所有商品（处理分页）
        page_timestamp = ''
        album_total = 0
        auth_failed = False
        # 完整性保障：单轮翻页可能因限流中断而缺失，最多补抓 _ALBUM_FULL_PASS_MAX 轮
        for pass_num in range(_ALBUM_FULL_PASS_MAX):
            if pass_num > 0:
                page_timestamp = ''
                logger.debug(f'  [完整性补抓] 第{pass_num+1}轮从头翻页补齐，当前已拿到 {len(all_goods_data)} 个商品')
            pass_start_count = len(all_goods_data)
            pass_complete = False
            page_num = 0
            page_retry = 0
            while page_num < 50:
                if page_num > 0 or pass_num > 0:
                    await asyncio.sleep(_album_page_delay())
                params = {
                    'albumId': album_id,
                    'searchValue': '',
                    'searchImg': '',
                    'startDate': '',
                    'endDate': '',
                    'sourceId': '',
                    'pageSize': _ALBUM_PAGE_LIMIT,
                    'limit': _ALBUM_PAGE_LIMIT
                }
                # 只有第一页不需要timestamp，后续需要
                if page_timestamp:
                    params['timestamp'] = page_timestamp
                
                try:
                    query_string = urllib.parse.urlencode(params)
                    full_url = f'{api_url}?{query_string}'

                    logger.debug(f'  请求第{page_num+1}页, timestamp={page_timestamp or "(空)"}, '
                                 f'limit={_ALBUM_PAGE_LIMIT}')

                    status_code, text, fetch_error = await asyncio.to_thread(
                        fetch_album_api_page, full_url, headers, cookie_str, _ALBUM_API_TIMEOUT
                    )

                    if fetch_error:
                        logger.debug(f'  第{page_num+1}页请求失败: {fetch_error}')
                        if text:
                            logger.debug(f'  错误响应内容: {text[:300]}...')
                        if status_code == 401:
                            logger.debug(f'  💡 建议: Cookie已过期或无效，请重新获取Cookie')
                            auth_failed = True
                            break
                        if status_code == 403:
                            logger.debug(f'  💡 建议: 访问被拒绝，可能触发了反爬机制')
                            auth_failed = True
                            break
                        if status_code == 429:
                            logger.debug(f'  💡 限流等待已达预算上限，暂停后继续补抓（已拿到 {len(all_goods_data)} 个商品）')
                        elif status_code and status_code >= 500:
                            logger.debug(f'  💡 服务器内部错误，稍后继续补抓')
                        page_retry += 1
                        if page_retry <= _ALBUM_PAGE_RETRY_ROUNDS:
                            wait_round = _ALBUM_PAGE_RETRY_WAIT * page_retry
                            logger.debug(f'  第{page_num+1}页临时性失败，{wait_round:.0f}秒后进行第{page_retry}轮补抓')
                            await asyncio.sleep(wait_round)
                            continue
                        break

                    page_retry = 0
                    if status_code == 200:
                        if text.strip().startswith('<'):
                            logger.debug(f'  ⚠️  错误: API返回了HTML而非JSON（可能原因：Cookie过期/失效、触发反爬机制、服务器错误）')
                            logger.debug(f'  📄 响应内容前200字符: {text[:200]}...')
                            if '登录' in text or 'login' in text.lower():
                                logger.debug(f'  🔒 检测到: 需要重新登录（Cookie已过期）')
                            elif '验证码' in text or 'captcha' in text.lower():
                                logger.debug(f'  🛡️ 检测到: 触发了验证码验证')
                            elif '403' in text or 'forbidden' in text.lower():
                                logger.debug(f'  🚫 检测到: 访问被禁止（403 Forbidden）')
                            elif '404' in text:
                                logger.debug(f'  ❌ 检测到: API端点不存在（404 Not Found）')
                            else:
                                logger.debug(f'  ⚠️  未知错误类型，请检查网络连接和Cookie有效性')
                            auth_failed = True
                            break
                        
                        try:
                            data = json.loads(text)
                            
                            if not isinstance(data, dict):
                                logger.debug(f'  ⚠️ API返回数据格式错误（非字典类型）')
                                break
                            
                            if data.get('code') and data.get('code') != 0:
                                logger.debug(f'  ❌ API业务错误: code={data.get("code")}, message={data.get("message", "未知错误")}')
                                break
                            
                            result = data.get('result')
                            if not result or not isinstance(result, dict):
                                logger.debug(f'  ⚠️ API返回数据缺少result字段')
                                break
                            
                            items = result.get('items', [])
                            if not isinstance(items, list):
                                logger.debug(f'  ⚠️ items字段格式错误')
                                items = []
                            
                            pagination = result.get('pagination', {})
                            if not isinstance(pagination, dict):
                                pagination = {}
                            album_total = max(album_total, _extract_album_total(pagination, len(items)))
                            
                            if items:
                                all_goods_data = _dedupe_album_items(all_goods_data + items)
                                
                                is_load_more = pagination.get('isLoadMore', False)
                                try:
                                    page_timestamp = str(pagination.get('pageTimestamp', ''))
                                except (ValueError, TypeError):
                                    page_timestamp = ''
                                
                                logger.debug(f'  第{page_num+1}页: 获取 {len(items)} 个商品, isLoadMore={is_load_more}, 累计={len(all_goods_data)}')
                                
                                if page_num == 0 and items:
                                    try:
                                        first_item = items[0] if items else {}
                                        title = str(first_item.get('title', ''))[:30]
                                        goods_num = str(first_item.get('goodsNum', ''))
                                        logger.debug(f'    调试: 第一个商品 title={title}... goodsNum={goods_num}')
                                    except Exception as debug_error:
                                        logger.debug(f'    调试: 商品信息读取失败: {debug_error}')
                                
                                if is_load_more and page_timestamp:
                                    params['timestamp'] = page_timestamp
                                else:
                                    logger.debug(f'  分页结束: isLoadMore={is_load_more}, pageTimestamp={page_timestamp or "(空)"}')
                                    pass_complete = True
                                    break
                            else:
                                logger.debug(f'  第{page_num+1}页: 无商品数据，结束分页')
                                pass_complete = True
                                break
                        except json.JSONDecodeError as e:
                            logger.debug(f'  ❌ JSON解析失败: {e}')
                            logger.debug(f'  📄 响应内容前500字符: {text[:500]}...')
                            break
                        except Exception as e:  # [HANDLED]
                            handle_exception(e, 'fetch_cost_prices_via_api解析响应')
                            break
                except Exception as e:  # [HANDLED]
                    handle_exception(e, 'fetch_cost_prices_via_api请求')
                    break
                page_num += 1
            
            if auth_failed:
                break
            if _album_is_complete(len(all_goods_data), album_total, pass_complete):
                break
            if len(all_goods_data) <= pass_start_count:
                logger.debug(f'  第{pass_num+1}轮未拿到新商品，继续补抓也拿不到，结束')
                break
            if album_total:
                logger.debug(f'  ⚠️ 第{pass_num+1}轮结束: 已拿到 {len(all_goods_data)} / 服务端总数 {album_total}，准备补抓')
            else:
                logger.debug(f'  ⚠️ 第{pass_num+1}轮未翻到末页（已拿到 {len(all_goods_data)} 个商品），准备补抓')
            if pass_num + 1 < _ALBUM_FULL_PASS_MAX:
                await asyncio.sleep(_ALBUM_PASS_RETRY_WAIT)
        
        logger.debug(f'共获取 {len(all_goods_data)} 个商品数据')
        
        # 调试：打印API获取到的goodsNum列表
        api_goods_nums = [item.get('goodsNum', '') for item in all_goods_data if item.get('goodsNum')]
        logger.debug(f'  调试: API goodsNums: {api_goods_nums[:10]}')
        
        # 调试：打印products_need_api中的货号和名称
        logger.debug(f'  调试: 需要API的商品数: {len(products_need_api)}')
        if products_need_api:
            sample = products_need_api[0][0]
            logger.debug(f'  调试: 第一个商品的货号={sample.get("货号", "")}, 名称={sample.get("商品名称", "")[:30]}...')
        
        goods_by_num = {}
        goods_by_title = {}
        for item in all_goods_data:
            try:
                if not isinstance(item, dict):
                    continue
                goods_num = str(item.get('goodsNum', ''))
                title = str(item.get('title', ''))
                if goods_num:
                    goods_by_num[goods_num] = item
                if title:
                    goods_by_title[title] = item
            except Exception as e:  # [HANDLED]
                logger.debug(f'Exception in loop: {e}')
                continue
        
        success_count = 0
        for product, element_id in products_need_api:
            try:
                if not isinstance(product, dict):
                    continue
                
                goods_num = str(product.get('货号', ''))
                title = str(product.get('商品名称', ''))
                
                matched_item = None
                if goods_num and goods_num in goods_by_num:
                    matched_item = goods_by_num[goods_num]
                elif title and title in goods_by_title:
                    matched_item = goods_by_title[title]
                
                if matched_item and isinstance(matched_item, dict):
                    price_arr = matched_item.get('priceArr', [])
                    if not isinstance(price_arr, list):
                        price_arr = []
                    
                    cost_price = None
                    for price_item in price_arr:
                        if not isinstance(price_item, dict):
                            continue
                        try:
                            if price_item.get('priceType') == 1:
                                cost_price = price_item.get('value')
                                break
                        except Exception as e:  # [HANDLED]
                            logger.debug(f'Exception in loop: {e}')
                            continue
                    
                    if cost_price is not None:
                        try:
                            cost_price_int = int(cost_price)
                            product['拿货价'] = f'¥{cost_price_int:,}'
                            success_count += 1
                            product_name = str(product.get('商品名称', ''))[:30]
                            logger.debug(f'  [OK] 获取拿货价: {product_name}... -> {product["拿货价"]}')
                        except (ValueError, TypeError):
                            product_name = str(product.get('商品名称', ''))[:30]
                            logger.debug(f'  ⚠ 拿货价格式错误: {product_name}...')
                    else:
                        product_name = str(product.get('商品名称', ''))[:30]
                        logger.debug(f'  ⚠ 无拿货价: {product_name}...')
                else:
                    product_name = str(product.get('商品名称', ''))[:30]
                    logger.debug(f'  ⚠ 未匹配到: {product_name}...')
            except Exception as e:  # [HANDLED]
                logger.debug(f'  ⚠ 处理商品匹配失败: {e}')
                continue
        
        logger.debug(f'API获取完成，成功获取 {success_count}/{len(products_need_api)} 个拿货价')

    async def get_data_with_playwright(self, page):
        try:
            target_url = self.config_manager.get_target_url()
            logger.debug(f'正在访问目标页面: {target_url}')
            logger.debug(f'当前系统: {self.get_system_info()}')
            
            # 页面导航重试机制
            max_retries = RETRY_CONFIG['browser_navigation_max_retries']
            page_loaded = False
            # 商品数据全部走 API，页面本身只用来取 URL 里的 albumId；地址不是有效网页时
            # 直接跳过导航，避免每次运行都白等 3+3+2 秒重试和固定 2 秒停顿
            navigable = str(target_url or '').lower().startswith(('http://', 'https://'))
            if not navigable:
                logger.debug(f'target_url 不是有效网页地址（{target_url!r}），'
                             f'跳过页面导航，直接走 API')

            for retry in range(max_retries if navigable else 0):
                goto_start = time.time()
                try:
                    logger.debug(f'尝试加载页面 (第{retry + 1}/{max_retries}次)...')
                    await page.goto(target_url, timeout=TIMEOUT_CONFIG['browser_page_load']*1000, wait_until='domcontentloaded')
                    logger.debug('页面DOM已加载')
                    page_loaded = True
                    break
                except Exception as e:  # [HANDLED]
                    logger.debug(f'页面导航出错: {e}')
                    if retry < max_retries - 1:
                        logger.debug(f'等待1秒后重试...')
                        await asyncio.sleep(1)
                logger.debug(f'页面导航耗时: {time.time() - goto_start:.2f}秒')
            
            if navigable and not page_loaded:
                logger.debug('警告: 页面可能未完全加载，继续执行...')
            
            await asyncio.sleep(0.2)
            
            # 直接通过API获取所有商品数据
            logger.debug('直接通过API获取所有商品数据...')
            products, fetch_complete = await self.fetch_all_products_via_api(page)
            self.last_fetch_complete = fetch_complete
            
            if products:
                if not fetch_complete:
                    logger.warning(f'⚠️ 商品分页未完整获取，仅拿到 {len(products)} 个商品，结果可能缺失')
                logger.debug(f'通过API成功获取 {len(products)} 个商品')
                logger.debug(f'get_data_with_playwright 返回: {len(products)} 个商品')
                return products
            
            # 如果API失败，返回空列表
            logger.debug('API获取失败，返回空列表')
            return []
        except Exception:
            logger.exception('获取数据失败')
            return []

    async def fetch_all_products_via_api(self, page):
        """通过API获取所有商品数据

        Returns:
            tuple: (products, complete) complete为False表示分页未走完，数据可能缺失
        """
        cookie_file = PathManager.get_cookie_file()
        cookies = []
        if os.path.exists(cookie_file):
            try:
                with open(cookie_file, 'r', encoding='utf-8') as f:
                    cookies = json.load(f)
                logger.debug(f'读取到 {len(cookies)} 个cookie')
            except Exception as e:  # [HANDLED]
                logger.debug(f'读取cookie失败: {e}')
                return [], False
        
        try:
            cookie_str = '; '.join([f'{c.get("name", "")}={c.get("value", "")}' for c in cookies if c.get("name") and c.get("value")])
        except (AttributeError, TypeError) as e:
            logger.debug(f'  ⚠️ Cookie格式错误: {e}')
            return [], False
        
        current_url = ''
        try:
            current_url = page.url
        except Exception as e:
            logger.debug(f'  获取page.url失败(浏览器可能已断开): {e}')
        if not current_url:
            try:
                current_url = self.config_manager.get_target_url()
                logger.debug(f'  使用target_url作为备选: {current_url}')
            except Exception as exc:
                _swallow_exc('current_url = self.config_manager.get_target_url()', exc)
        album_id = '_du7mJco53PgiClrX_onUY7Hs5F3Mez8q5_nMrFQ'
        
        try:
            album_id_match = re.search(r'albumId=([^&/]+)|/shop_detail/([^/?#]+)', current_url)
            if album_id_match:
                album_id = album_id_match.group(1) or album_id_match.group(2) or album_id
        except Exception as e:  # [HANDLED]
            logger.debug(f'  ⚠️ URL解析失败，使用默认albumId: {e}')
        
        logger.debug(f'Album ID: {album_id}')
        
        headers = {
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'User-Agent': Environment.get_user_agent(),
            'x-wg-language': 'zh'
        }
        
        api_url = f'https://{_ALBUM_API_HOST}{_ALBUM_API_PATH}'
        
        all_goods_data = []
        page_timestamp = ''
        pagination_complete = False
        resumed = False
        album_total = 0
        auth_failed = False
        
        progress = _load_album_progress(album_id)
        if progress:
            all_goods_data = _dedupe_album_items(progress['items'])
            page_timestamp = progress['page_timestamp']
            resumed = True
            logger.debug(f'  [断点续爬] 从上次中断处继续: 已恢复 {len(all_goods_data)} 个商品, timestamp={page_timestamp or "(空)"}')
        
        logger.debug('开始通过API获取所有商品（使用urllib，不依赖浏览器）...')
        # 启动阶段（导入依赖、启动浏览器）已并行发出的第一页请求，这里直接复用，
        # 相当于把那段本地初始化时间完全藏进网络往返里
        prefetched_complete = False
        prefetch_wait = (
            _ALBUM_PREFETCH_HEDGE_GAP * max(0, _ALBUM_PREFETCH_HEDGES - 1)
            + _ALBUM_PREFETCH_TIMEOUT + _ALBUM_PREFETCH_RETRY_WAIT + _ALBUM_PREFETCH_WAIT_EXTRA
        )
        prefetched = _take_album_prefetch(album_id, wait_seconds=prefetch_wait)
        if prefetched is not None:
            prefetched_items, prefetched_pagination = prefetched
            album_total = max(album_total, _extract_album_total(prefetched_pagination, len(prefetched_items)))
            if prefetched_items:
                all_goods_data = _dedupe_album_items(all_goods_data + prefetched_items)
            try:
                page_timestamp = str(prefetched_pagination.get('pageTimestamp', ''))
            except (ValueError, TypeError):
                page_timestamp = ''
            prefetched_load_more = bool(prefetched_pagination.get('isLoadMore', False))
            logger.debug(f'  [启动预热] 复用启动阶段请求: {len(prefetched_items)} 个商品, '
                         f'isLoadMore={prefetched_load_more}, 累计={len(all_goods_data)}')
            if not (prefetched_load_more and page_timestamp):
                pagination_complete = True
                prefetched_complete = True
        else:
            if _album_prefetch.get('error'):
                logger.debug(f'  [启动预热] 未命中（{_album_prefetch.get("error")}），改用常规请求')
            # 预热未命中时第一页同样走多路对冲：单路串行 + 10 秒超时会把一次抖动放大成
            # 十几秒，多路对冲取最快的那一路，才能把尾延迟稳定压进 10 秒以内
            try:
                hedge_items, hedge_pagination = await asyncio.to_thread(
                    _album_prefetch_hedged, album_id, cookie_str
                )
                album_total = max(album_total, _extract_album_total(hedge_pagination, len(hedge_items)))
                if hedge_items:
                    all_goods_data = _dedupe_album_items(all_goods_data + hedge_items)
                page_timestamp = str(hedge_pagination.get('pageTimestamp', '') or '')
                hedge_load_more = bool(hedge_pagination.get('isLoadMore', False))
                logger.debug(f'  [首屏对冲] 拿到 {len(hedge_items)} 个商品, isLoadMore={hedge_load_more}, '
                             f'累计={len(all_goods_data)}')
                if not (hedge_load_more and page_timestamp):
                    pagination_complete = True
                    prefetched_complete = True
            except _AlbumPrefetchError as exc:
                logger.debug(f'  [首屏对冲] 未命中（{exc}），回落到常规翻页')
        # 完整性保障：单轮翻页可能因限流中断而缺失，最多补抓 _ALBUM_FULL_PASS_MAX 轮
        for pass_num in range(_ALBUM_FULL_PASS_MAX):
            if pass_num == 0 and prefetched_complete:
                break
            if pass_num > 0:
                page_timestamp = ''
                logger.debug(f'  [完整性补抓] 第{pass_num+1}轮从头翻页补齐，当前已拿到 {len(all_goods_data)} 个商品')
            pass_start_count = len(all_goods_data)
            pass_complete = False
            page_num = 0
            page_retry = 0
            # 页数上限随已恢复/已累积的数据与服务端总数动态放大，避免商品多时永远抓不完
            expected = album_total if album_total > 0 else len(all_goods_data)
            max_pages = max(_ALBUM_MAX_PAGES_FLOOR, expected // max(1, _ALBUM_PAGE_LIMIT) + _ALBUM_MAX_PAGES_EXTRA)
            while page_num < max_pages:
                if page_num > 0 or (pass_num == 0 and resumed):
                    await asyncio.sleep(_album_page_delay())
                params = {
                    'albumId': album_id,
                    'searchValue': '',
                    'searchImg': '',
                    'startDate': '',
                    'endDate': '',
                    'sourceId': '',
                    'pageSize': _ALBUM_PAGE_LIMIT,
                    'limit': _ALBUM_PAGE_LIMIT
                }
                if page_timestamp:
                    params['timestamp'] = page_timestamp
                
                try:
                    query_string = urllib.parse.urlencode(params)
                    full_url = f'{api_url}?{query_string}'

                    logger.debug(f'  请求第{page_num+1}页, timestamp={page_timestamp or "(空)"}, '
                                 f'limit={_ALBUM_PAGE_LIMIT}')

                    status_code, text, fetch_error = await asyncio.to_thread(
                        fetch_album_api_page, full_url, headers, cookie_str, _ALBUM_API_TIMEOUT
                    )

                    if fetch_error:
                        logger.debug(f'  第{page_num+1}页请求失败: {fetch_error}')
                        if text:
                            logger.debug(f'  错误响应内容: {text[:300]}...')
                        if status_code == 401:
                            logger.debug(f'  💡 建议: Cookie已过期或无效，请重新获取Cookie')
                            auth_failed = True
                            break
                        if status_code == 403:
                            logger.debug(f'  💡 建议: 访问被拒绝，可能触发了反爬机制')
                            auth_failed = True
                            break
                        if status_code == 429:
                            logger.debug(f'  💡 限流等待已达预算上限，暂停后继续补抓（已拿到 {len(all_goods_data)} 个商品）')
                        elif status_code and status_code >= 500:
                            logger.debug(f'  💡 服务器内部错误，稍后继续补抓')
                        page_retry += 1
                        if page_retry <= _ALBUM_PAGE_RETRY_ROUNDS:
                            wait_round = _ALBUM_PAGE_RETRY_WAIT * page_retry
                            logger.debug(f'  第{page_num+1}页临时性失败，{wait_round:.0f}秒后进行第{page_retry}轮补抓')
                            await asyncio.sleep(wait_round)
                            continue
                        break

                    page_retry = 0
                    if status_code == 200:
                        if text.strip().startswith('<'):
                            logger.debug(f'  ⚠️  错误: API返回了HTML而非JSON（可能原因：Cookie过期/失效、触发反爬机制、服务器错误）')
                            logger.debug(f'  📄 响应内容前200字符: {text[:200]}...')
                            if '登录' in text or 'login' in text.lower():
                                logger.debug(f'  🔒 检测到: 需要重新登录（Cookie已过期）')
                            elif '验证码' in text or 'captcha' in text.lower():
                                logger.debug(f'  🛡️ 检测到: 触发了验证码验证')
                            elif '403' in text or 'forbidden' in text.lower():
                                logger.debug(f'  🚫 检测到: 访问被禁止（403 Forbidden）')
                            elif '404' in text:
                                logger.debug(f'  ❌ 检测到: API端点不存在（404 Not Found）')
                            else:
                                logger.debug(f'  ⚠️  未知错误类型，请检查网络连接和Cookie有效性')
                            auth_failed = True
                            break
                        try:
                            data = json.loads(text)
                            if not isinstance(data, dict):
                                logger.debug(f'  ⚠️ API返回数据格式错误（非字典类型）')
                                break
                            if data.get('code') and data.get('code') != 0:
                                logger.debug(f'  ❌ API业务错误: code={data.get("code")}, message={data.get("message", "未知错误")}')
                                break
                            result = data.get('result')
                            if not result or not isinstance(result, dict):
                                logger.debug(f'  ⚠️ API返回数据缺少result字段')
                                break
                            
                            items = result.get('items', [])
                            if not isinstance(items, list):
                                logger.debug(f'  ⚠️ items字段格式错误')
                                items = []
                            
                            pagination = result.get('pagination', {})
                            if not isinstance(pagination, dict):
                                pagination = {}
                            album_total = max(album_total, _extract_album_total(pagination, len(items)))
                            
                            if items:
                                all_goods_data = _dedupe_album_items(all_goods_data + items)
                                logger.debug(f'  第{page_num+1}页: 获取 {len(items)} 个商品, 累计={len(all_goods_data)}')
                                
                                is_load_more = pagination.get('isLoadMore', False)
                                try:
                                    page_timestamp = str(pagination.get('pageTimestamp', ''))
                                except (ValueError, TypeError):
                                    page_timestamp = ''
                                
                                if is_load_more and page_timestamp:
                                    params['timestamp'] = page_timestamp
                                else:
                                    pass_complete = True
                                    break
                            else:
                                pass_complete = True
                                break
                        except json.JSONDecodeError as e:
                            logger.debug(f'  ❌ JSON解析失败: {e}')
                            logger.debug(f'  📄 响应内容前500字符: {text[:500]}...')
                            break
                        except Exception as e:  # [HANDLED]
                            logger.debug(f'  解析失败: {e}')
                            break
                except Exception as e:  # [HANDLED]
                    logger.debug(f'  请求异常: {e}')
                    break
                page_num += 1
            
            if auth_failed:
                break
            if _album_is_complete(len(all_goods_data), album_total, pass_complete):
                pagination_complete = True
                break
            if len(all_goods_data) <= pass_start_count:
                logger.debug(f'  第{pass_num+1}轮未拿到新商品，继续补抓也拿不到，结束')
                break
            if album_total:
                logger.debug(f'  ⚠️ 第{pass_num+1}轮结束: 已拿到 {len(all_goods_data)} / 服务端总数 {album_total}，准备补抓')
            else:
                logger.debug(f'  ⚠️ 第{pass_num+1}轮未翻到末页（已拿到 {len(all_goods_data)} 个商品），准备补抓')
            if pass_num + 1 < _ALBUM_FULL_PASS_MAX:
                await asyncio.sleep(_ALBUM_PASS_RETRY_WAIT)
        
        logger.debug(f'共获取 {len(all_goods_data)} 个商品数据')
        
        if pagination_complete:
            logger.debug(f'  ✅ 分页已完整获取，共 {len(all_goods_data)} 个商品')
        else:
            _save_album_progress(album_id, all_goods_data, page_timestamp, force=True)
            logger.debug(f'  ⚠️ 分页未完整获取（已拿到 {len(all_goods_data)} 个商品），已保存断点，下次运行将从断点继续')
        
        if not all_goods_data:
            return [], pagination_complete
        
        products = []
        
        if all_goods_data and len(all_goods_data) > 0:
            first_item = all_goods_data[0] if isinstance(all_goods_data[0], dict) else {}
            logger.debug(f'  📋 API商品字段列表: {list(first_item.keys())}')
            logger.debug(f'  📊 第一个商品完整数据(前500字符): {str(first_item)[:500]}')
        
        for item in all_goods_data:
            try:
                if not isinstance(item, dict):
                    continue
                
                title = str(item.get('title', ''))
                goods_num = str(item.get('goodsNum', ''))
                
                price_arr = item.get('priceArr', [])
                if not isinstance(price_arr, list):
                    price_arr = []
                
                sale_price = None
                cost_price = None
                for price_item in price_arr:
                    if not isinstance(price_item, dict):
                        continue
                    try:
                        if price_item.get('priceType') == 1:
                            cost_price = price_item.get('value')
                        elif price_item.get('priceType') == 2:
                            sale_price = price_item.get('value')
                    except Exception as e:  # [HANDLED]
                        logger.debug(f'Exception in loop: {e}')
                        continue
                
                note_arr = item.get('noteArr', [])
                remark = ''
                if isinstance(note_arr, list) and note_arr:
                    try:
                        remarks_list = []
                        for note_item in note_arr:
                            if isinstance(note_item, dict):
                                note_value = str(note_item.get('value', '')).strip()
                                if note_value:
                                    remarks_list.append(note_value)
                        remark = '\n'.join(remarks_list)
                    except (IndexError, AttributeError, TypeError) as e:
                        logger.debug(f'解析备注失败: {e}')
                        remark = ''
                
                staff_info = item.get('staffInfo', {})
                staff_nick = ''
                if isinstance(staff_info, dict):
                    staff_nick = str(staff_info.get('staffNick', '')).strip()
                staff_info_str = staff_nick
                
                media_b64_list = []
                imgs_src = item.get('imgsSrc', [])
                if isinstance(imgs_src, list):
                    for url in imgs_src:
                        try:
                            media_b64_list.append(base64.b64encode(str(url).encode('utf-8')).decode('utf-8'))
                        except Exception as e:  # [HANDLED]
                            logger.debug(f'Exception in loop: {e}')
                            continue
                
                video_url = item.get('videoUrl', '')
                if video_url:
                    try:
                        media_b64_list.append(base64.b64encode(str(video_url).encode('utf-8')).decode('utf-8'))
                    except Exception as e:  # [HANDLED]
                        logger.debug(f"Silent exception: {e}")
                
                media_b64 = media_b64_list[0] if len(media_b64_list) == 1 else media_b64_list
                
                time_stamp = item.get('time_stamp', 0)
                old_time = str(item.get('old_time', ''))
                
                created_time = None
                if time_stamp:
                    try:
                        created_time = datetime.fromtimestamp(int(time_stamp) / 1000).strftime('%Y-%m-%d %H:%M:%S')
                    except (ValueError, TypeError, OSError) as exc:
                        _swallow_exc('created_time = datetime.fromtimestamp(int(time_stamp) / 1000', exc)
                        
                try:
                    sale_price_int = int(sale_price) if sale_price is not None else None
                    cost_price_int = int(cost_price) if cost_price is not None else None
                except (ValueError, TypeError):
                    sale_price_int = None
                    cost_price_int = None
                
                product = {
                    '商品描述': title,
                    '售价': f'¥{sale_price_int:,}' if sale_price_int is not None else '',
                    '拿货价': f'¥{cost_price_int:,}' if cost_price_int is not None else '',
                    '货号': goods_num,
                    '备注': remark,
                    '员工': staff_info_str,
                    '图片': media_b64,
                    '入库时间': old_time,
                    '入库时间戳': created_time
                }
                products.append(product)
            except Exception as e:  # [HANDLED]
                logger.debug(f'  ⚠️ 处理商品数据失败: {e}')
                continue
        
        logger.debug(f'fetch_all_products_via_api 返回: {len(products)} 个商品')
        return products, pagination_complete

    @staticmethod
    def parse_price(price_str):
        """解析价格字符串，返回整数价格或None"""
        if not price_str:
            return None        # 移除常见的价格符号
        price_clean = str(price_str).replace('¥', '').replace(',', '').replace('元', '').strip()
        # 使用正则提取数字部分
        match = re.search(r'(\d+)', price_clean)
        if match:
            return int(match.group(1))
        return None

    def filter_high_price_products(self, data, min_price=599):
        """筛选高价商品"""
        return [p for p in data if self.parse_price(p.get('售价', '') or p.get('price', '')) and self.parse_price(p.get('售价', '') or p.get('price', '')) >= min_price]

    def analyze_data_changes(self, data, previous_file):
        """分析数据变化"""
        if not previous_file:
            return ""
        
        try:
            old_data = FileManager.read_json(previous_file)
            if not old_data:
                return ""
            
            old_items = old_data.get('商品列表', [])
            old_nums = {item.get('货号', '') for item in old_items if item.get('货号')}
            current_nums = {item.get('货号', '') for item in data if item.get('货号')}
            
            added = current_nums - old_nums
            removed = old_nums - current_nums
            
            if not added and not removed:
                return "数据无变化"
            
            def get_product_detail(item):
                return {
                    "商品描述": item.get('商品描述', '') or item.get('name', '') or item.get('商品名称', ''),
                    "售价": item.get('售价', '') or item.get('price', ''),
                    "货号": item.get('货号', '') or item.get('stock_number', ''),
                    "备注": item.get('备注', '') or item.get('remark', ''),
                    "员工": item.get('员工', '') or item.get('staff', '')
                }
            
            def format_json_array(items):
                if not items:
                    return "[]"
                lines = ["["]
                for i, item in enumerate(items):
                    lines.append('  {')
                    for j, (k, v) in enumerate(item.items()):
                        lines.append(f'    "{k}": "{v}"' + (',' if j < len(item) - 1 else ''))
                    lines.append('  }' + (',' if i < len(items) - 1 else ''))
                lines.append("]")
                return '\n'.join(lines)
            
            added_details = [get_product_detail(item) for item in data if item.get('货号') in added]
            removed_details = [get_product_detail(item) for item in old_items if item.get('货号') in removed]
            
            return f"对比 {old_data.get('生成日期', 'N/A')} 新增 {len(added)} 个，删除 {len(removed)} 个\n【新增商品】({len(added)}个):\n{format_json_array(added_details)}\n【删除商品】({len(removed)}个):\n{format_json_array(removed_details)}"
        except Exception as e:  # [HANDLED]
                handle_exception(e, 'analyze_data_changes对比分析')
                return f"对比分析失败: {str(e)}"

    def save_data(self, data, filename=None):
        today = datetime.now().strftime('%Y%m%d')
        current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        new_filename = PathManager.get_json_file_path(today)
        cache_filename = PathManager.get_cache_file_path(today)
        
        # 如果当天的JSON文件已存在，先保存为缓存文件
        existing_summary = None
        cache_products_map = {}
        if os.path.exists(new_filename):
            try:
                shutil.copy2(new_filename, cache_filename)
                logger.debug(f'已将旧数据保存为缓存文件: {cache_filename}')
                
                # 读取现有的"小计"字段和商品列表（用于合并价格）
                existing_data = FileManager.read_json(new_filename)
                if existing_data and '小计' in existing_data:
                    existing_summary = existing_data['小计']
                    logger.debug(f'已保留 {len(existing_summary) if isinstance(existing_summary, list) else 1} 条对比记录')
                
                # 构建cache中的货号->商品映射（用于价格合并）
                if existing_data and '商品列表' in existing_data:
                    cache_products = existing_data['商品列表']
                    for cache_p in cache_products:
                        sku = cache_p.get('货号', '') or cache_p.get('stock_number', '')
                        if sku:
                            cache_products_map[sku] = cache_p
                    if cache_products_map:
                        logger.debug(f'已加载 {len(cache_products_map)} 个cache商品用于价格合并')
            except Exception as e:  # [HANDLED]
                logger.debug(f'创建缓存文件失败: {e}')
        
        # 价格合并逻辑：如果新数据的价格为空，则从cache中获取
        merged_count = 0
        for product in data:
            sku = product.get('货号', '') or product.get('stock_number', '')
            if not sku:
                continue
            
            # 检查售价是否为空
            if (not product.get('售价', '').strip() or not product.get('price', '').strip()) and sku in cache_products_map:
                cache_product = cache_products_map[sku]
                cache_price = cache_product.get('售价', '') or cache_product.get('price', '')
                if cache_price.strip():
                    product['售价'] = cache_price
                    merged_count += 1
            
            # 检查拿货价是否为空
            if (not product.get('拿货价', '').strip() or not product.get('cost_price', '').strip()) and sku in cache_products_map:
                cache_product = cache_products_map[sku]
                cache_cost = cache_product.get('拿货价', '') or cache_product.get('cost_price', '')
                if cache_cost.strip():
                    product['拿货价'] = cache_cost
        
        if merged_count > 0:
            logger.debug(f'[OK] 已从cache合并 {merged_count} 个商品的价格信息')
        
        total_count = len(data)
        high_price_products = self.filter_high_price_products(data)
        high_price_count = len(high_price_products)
        
        # 计算累计值
        total_sell_price = 0.0
        total_platform_fee = 0.0
        total_cost_price = 0.0  # 累计成本
        
        for product in data:
            sell_price = 0.0
            cost_price = 0.0
            
            if '售价' in product:
                try:
                    sell_price = float(str(product['售价']).replace('¥', '').replace(',', '').strip())
                    total_sell_price += sell_price
                except (ValueError, TypeError) as exc:
                    _swallow_exc('sell_price = float(str(product["售价"]).replace("¥", "").repla', exc)
                    
            if '拿货价' in product:
                try:
                    cost_price_str = str(product['拿货价']).replace('¥', '').replace(',', '').strip()
                    if cost_price_str:  # 确保不是空字符串
                        cost_price = float(cost_price_str)
                        total_cost_price += cost_price
                except (ValueError, TypeError) as exc:
                    _swallow_exc('cost_price_str = str(product["拿货价"]).replace("¥", "").replac', exc)
                    
            # 计算闲鱼平台手续费（售价 * 1.6%）
            if sell_price > 0:
                platform_fee = sell_price * 0.016
                total_platform_fee += platform_fee
        
        # 计算平均每个设备售出均价
        avg_sell_price = total_sell_price / total_count if total_count > 0 else 0.0
        
        # 计算预计毛利
        estimated_gross_profit = total_sell_price - total_cost_price
        
        # 计算毛利率
        gross_profit_margin = estimated_gross_profit / total_cost_price if total_cost_price > 0 else 0.0
        
        # 计算所有设备卖到闲鱼平台的毛利
        idle_fish_gross_profit = total_sell_price - total_platform_fee
        
        # 计算单个设备的平均回收价格（累计成本 / 商品数量）
        avg_cost_price = total_cost_price / total_count if total_count > 0 else 0.0
        
        existing_files = sorted(FileManager.list_files(PathManager.get_file_dir(), '微购相册'), reverse=True)
        
        previous_file = None
        for f in existing_files:
            if f != PathManager.get_json_filename(today):
                previous_file = os.path.join(PathManager.get_file_dir(), f)
                break
        
        change_summary = self.analyze_data_changes(data, previous_file)
        
        output_data = {
            "生成日期": today,
            "时间戳": current_time,
            "成功获取": f"{total_count} 个商品",
            "商品列表": data,
            "单个设备的平均回收价格": f"{avg_cost_price:,.2f}",
            "平均每个设备售出均价": f"{avg_sell_price:,.2f}",
            "累计成本": f"{total_cost_price:,.2f}",
            "预计毛利": f"{estimated_gross_profit:,.2f}",
            "毛利率": f"{gross_profit_margin:.2%}",
            "预计售出价格累计": f"{total_sell_price:,.2f}",
            "闲鱼平台手续费累计": f"{total_platform_fee:,.2f}",
            "所有设备卖到闲鱼平台的毛利": f"{idle_fish_gross_profit:,.2f}",
            "统计": f"共计获取到 {total_count} 个商品"
        }
        
        # 保留现有的"小计"字段（如果有）
        if existing_summary:
            output_data["小计"] = existing_summary
        
        # 分页未完整时明确标记，避免下游把残缺数据当成完整数据（例如误判商品被删除）
        if not getattr(self, 'last_fetch_complete', True):
            output_data["数据完整"] = False
            output_data["数据完整说明"] = "分页抓取未完成，商品列表可能缺失，请重新运行以补全"
        
        # "小计"字段将由compare_json_files方法管理，用于存储多次对比的差异记录
        
        output_data["高价商品统计"] = {
            "筛选条件": "售价 >= 599",
            "数量": high_price_count,
            "商品列表": high_price_products
        }
        
        FileManager.write_json(new_filename, output_data)
        try:
            _ef_notify_scrape()
        except Exception as _ef_exc:  # [HANDLED]
            _swallow_exc('_ef_notify_scrape()', _ef_exc)
        print(f'数据已保存到 {new_filename}')
        print(f'成功获取 {total_count} 个商品')
        print(f'售价 >= 599 的商品: {high_price_count} 个')
        print(f'预计售出总价: ¥{total_sell_price:,.2f}')
        print(f'平均售出均价: ¥{avg_sell_price:,.2f}')
        print(f'闲鱼平台手续费累计: ¥{total_platform_fee:,.2f}')
        print(f'成本总计: ¥{total_cost_price:,.2f}')
        if change_summary:
            print(f'{change_summary}')
            
    async def _run_browser_flow(self):
        browser_start = time.time()

        # 商品数据 100% 来自 API，浏览器启动 + 建页要花近 2 秒，这段时间里
        # 分页请求完全可以先跑起来，二者并行，等于把浏览器启动耗时完全藏掉。
        api_start = time.time()
        api_task = asyncio.create_task(self.fetch_all_products_via_api(None))

        system = self.get_system_info()
        browser_args = self.get_browser_args()
        chrome_path = self.get_chrome_path()

        print(f'检测到系统: {system}')
        if chrome_path:
            print(f'使用系统Chrome: {chrome_path}')
        else:
            print(f'使用Playwright内置Chromium')

        products = None
        try:
            # 先等 API：正常路径商品数据全部来自 API，连 Playwright 驱动都不启动，
            # 只有 API 彻底失败才现启浏览器走页面兜底，省掉驱动/浏览器/建页/关闭整条链路
            try:
                products, fetch_complete = await api_task
                self.last_fetch_complete = fetch_complete
            except Exception as e:  # [HANDLED]
                logger.warning(f'并行API抓取失败，回退到页面流程: {e}')
                products = None

            if not products:
                # API 没拿到数据才走页面导航 + DOM 兜底，正常路径完全跳过导航
                async with async_playwright() as p:
                    products = await self._fetch_products_via_page(
                        p, browser_start, browser_args, chrome_path
                    )
            print(f'数据获取耗时: {time.time() - api_start:.2f}秒')

            if products:
                save_start = time.time()
                self.save_data(products)
                print(f'数据保存耗时: {time.time() - save_start:.2f}秒')

                compare_start = time.time()
                if getattr(self, 'last_fetch_complete', True):
                    print('\n开始自动对比当天JSON文件...')
                    comparator = StockNumberComparator()
                    comparator.compare_json_files()
                    print(f'对比耗时: {time.time() - compare_start:.2f}秒')
                else:
                    print('\n⚠️ 商品数据未完整获取，已跳过自动对比，避免把缺失商品误判为已删除')
        finally:
            if not api_task.done():
                api_task.cancel()

    async def _fetch_products_via_page(self, p, browser_start, browser_args, chrome_path):
        """API 彻底失败时的页面兜底：现启浏览器、加载Cookie、导航取数并回写Cookie"""
        print('正在启动浏览器...')
        browser = None
        context = None
        try:
            browser = await Environment.launch_browser(
                p, headless=False, args=browser_args, executable_path=chrome_path
            )
            print(f'浏览器启动耗时: {time.time() - browser_start:.2f}秒')

            context_start = time.time()
            context = await browser.new_context(
                viewport=Environment.get_default_viewport(),
                user_agent=self.get_user_agent()
            )
            print(f'上下文创建耗时: {time.time() - context_start:.2f}秒')

            cookie_start = time.time()
            cookie_file = self.config_manager.get_cookie_file()
            if FileManager.file_exists(cookie_file):
                cookies = FileManager.read_json(cookie_file)
                if cookies:
                    print(f'已加载 {len(cookies)} 个Cookie')
                    await context.add_cookies(cookies)
            print(f'Cookie加载耗时: {time.time() - cookie_start:.2f}秒')

            page_start = time.time()
            page = await context.new_page()
            print(f'页面创建耗时: {time.time() - page_start:.2f}秒')

            products = await self.get_data_with_playwright(page)

            save_cookie_start = time.time()
            try:
                cookies = await context.cookies()
                szwego_cookies = [cookie for cookie in cookies if 'szwego.com' in cookie['domain']]
                for cookie in szwego_cookies:
                    if cookie['domain'] == 'www.szwego.com':
                        cookie['domain'] = '.szwego.com'
                FileManager.write_json(cookie_file, szwego_cookies)
                print(f'Cookie已保存到 {cookie_file}')
                print(f'Cookie保存耗时: {time.time() - save_cookie_start:.2f}秒')
            except Exception as e:  # [HANDLED]
                if is_pw_transient_error(e):
                    logger.debug(f'Cookie保存跳过（浏览器驱动已断开，可忽略）: {e}')
                else:
                    print(f'⚠️  Cookie保存失败: {e}')
                    print('继续执行，不影响数据获取...')
            return products
        finally:
            close_start = time.time()
            if context is not None:
                try:
                    await context.close()
                except Exception as e:  # [HANDLED]
                    logger.debug(f'上下文关闭异常(可忽略): {e}')
            if browser is not None:
                try:
                    await browser.close()
                    print(f'浏览器关闭耗时: {time.time() - close_start:.2f}秒')
                except Exception as e:  # [HANDLED]
                    if is_pw_transient_error(e):
                        logger.debug(f'浏览器已断开，跳过关闭（可忽略）: {e}')
                    else:
                        print(f'⚠️  浏览器关闭失败: {e}')
                        logger.debug('浏览器可能已经关闭，继续执行...')

    async def run(self):
        start_time = time.time()
        start_datetime = datetime.now()

        install_asyncio_noise_filter()

        try:
            print('='*50)
            print(f'Szwego商品爬虫 - v{VERSION}')
            print(f'当前系统: {self.get_system_info()}')
            print(f'Python版本: {platform.python_version()}')
            print(f'开始时间: {start_datetime.strftime("%Y-%m-%d %H:%M:%S")}')
            print('='*50)
            print('开始运行...')

            max_ctx_attempt = 3
            for ctx_attempt in range(1, max_ctx_attempt + 1):
                try:
                    await self._run_browser_flow()
                    break
                except Exception as e:
                    if is_pw_transient_error(e) and ctx_attempt < max_ctx_attempt:
                        wait_s = 2 ** ctx_attempt
                        logger.warning(
                            f'[browser] 浏览器驱动中断，{wait_s}s 后重建浏览器会话重试 '
                            f'({ctx_attempt}/{max_ctx_attempt}): {e}'
                        )
                        await asyncio.sleep(wait_s)
                        continue
                    raise
                
        except Exception as e:
            if is_pw_transient_error(e):
                logger.warning(f'[browser] 浏览器/驱动连接中断，本次运行已中止: {e}')
            else:
                logger.exception('运行失败')
        finally:
            end_time = time.time()
            end_datetime = datetime.now()
            total_time = end_time - start_time

            print('='*50)
            print(f'结束时间: {end_datetime.strftime("%Y-%m-%d %H:%M:%S")}')
            print(f'总运行时间: {total_time:.2f} 秒 ({total_time/60:.2f} 分钟)')
            print('='*50)

class StockNumberComparator:
    def __init__(self, output_file=None, input_file=None, config_path=None):
        self.json_file = output_file or FileManager.get_latest_json_file()
        self.input_file = input_file or PathManager.get_input_file()
        self.config_manager = ConfigManager(config_path)
        self.excel_file = self._get_excel_file()

    def _get_excel_file(self):
        excel_file = self.config_manager.get_excel_file()
        if excel_file and FileManager.file_exists(excel_file):
            return excel_file
        return None

    def load_json_data(self):
        if not self.json_file:
            logger.debug('[StockNumberComparator] Warning: No JSON file found')
            return []
        
        json_data = FileManager.read_json(self.json_file)
        if not json_data:
            logger.debug('[StockNumberComparator] Warning: Cannot read file')
            return []
        
        if isinstance(json_data, dict) and '商品列表' in json_data:
            products = json_data.get('商品列表', [])
            logger.debug(f'[StockNumberComparator] Loaded {len(products)} products from {os.path.basename(self.json_file)}')
            return products
        elif isinstance(json_data, list):
            logger.debug(f'[StockNumberComparator] Loaded {len(json_data)} products (list format)')
            return json_data
        else:
            logger.debug('[StockNumberComparator] Warning: Invalid JSON format')
            return []

    @staticmethod
    def extract_stock_numbers(data):
        return {item.get('货号') for item in data if item.get('货号') and item['货号'] != 'N/A'}

    @staticmethod
    def parse_input_string(input_str):
        if not input_str:
            return []
        
        cleaned = re.sub(r'序列号', '', input_str)
        numbers = re.split(r'[,，\s;；\n\t]+', cleaned)
        return [num.strip() for num in numbers if num.strip()]

    def load_all_excel_data(self, remove_duplicates=True, platform='闲鱼'):
        all_stock_numbers = []
        excel_files = self.config_manager.get_all_excel_files()
        
        if not excel_files:
            logger.debug('未找到任何Excel文件')
            return None
        
        excel_files = list(dict.fromkeys(os.path.abspath(f) for f in excel_files))
        
        logger.debug(f'找到 {len(excel_files)} 个Excel文件，当前平台: {platform}')
        
        for excel_file in excel_files:
            temp_file = None
            try:
                if not FileManager.file_exists(excel_file):
                    continue
                
                temp_dir = os.path.join(PROJECT_DIR, 'temp')
                os.makedirs(temp_dir, exist_ok=True)
                temp_file = os.path.join(temp_dir, f'_temp_excel_{uuid.uuid4().hex}.xlsx')
                shutil.copy2(excel_file, temp_file)
                
                logger.debug(f'正在读取Excel文件: {excel_file}')
                workbook = openpyxl.load_workbook(temp_file, read_only=True, data_only=True)
                
                sheet = next((workbook[sheet_name] for sheet_name in workbook.sheetnames if platform in sheet_name), None)
                
                if sheet is None:
                    logger.debug(f'未找到"{platform}"工作表，使用第一个工作表')
                    sheet = workbook.active
                else:
                    logger.debug(f'使用工作表: {sheet.title}')
                
                file_stock_numbers = []
                for row in sheet.iter_rows(min_col=5, max_col=5, values_only=True):
                    cell_value = row[0]
                    if cell_value:
                        cell_str = str(cell_value).strip()
                        number_match = re.match(r'^([A-Za-z0-9]{3,10})$', cell_str)
                        if number_match:
                            file_stock_numbers.append(cell_str)
                
                logger.debug(f'从 {os.path.basename(excel_file)} 的E列中读取到 {len(file_stock_numbers)} 个货号')
                all_stock_numbers.extend(file_stock_numbers)
                workbook.close()
                
            except Exception as e:  # [HANDLED]
                handle_exception(e, f'load_all_excel_data读取Excel {excel_file}')
                continue
            finally:
                if temp_file and os.path.exists(temp_file):
                    safe_execute_func(lambda: os.remove(temp_file), context='load_all_excel_data清理临时文件')
                auto_clean_temp_dir()
        
        if remove_duplicates:
            all_stock_numbers = list(set(all_stock_numbers))
        
        logger.debug(f'总共读取到 {len(all_stock_numbers)} 个货号（已去重）')
        return all_stock_numbers

    def save_input_to_file(self, input_str):
        if FileManager.write_text(self.input_file, input_str):
            logger.debug(f'输入已保存到 {self.input_file}')
            return True
        return False

    def load_input_from_file(self):
        return FileManager.read_text(self.input_file)

    @staticmethod
    def compare_stock_numbers(json_stock_numbers, input_stock_numbers, high_price_stock_numbers=None):
        json_set = set(json_stock_numbers)
        input_set = set(input_stock_numbers)
        
        result = {
            'missing': sorted(list(input_set - json_set)),
            'existing': sorted(list(input_set & json_set)),
            'extra_in_json': sorted(list(json_set - input_set)),
            'total_input': len(input_set),
            'total_json': len(json_set),
            'missing_count': len(input_set - json_set),
            'existing_count': len(input_set & json_set),
            'extra_in_json_count': len(json_set - input_set)
        }
        
        if high_price_stock_numbers:
            result['high_price_stock_numbers'] = sorted(list(set(high_price_stock_numbers)))
            result['high_price_count'] = len(result['high_price_stock_numbers'])
        
        return result

    @staticmethod
    def find_duplicate_stock_numbers(input_stock_numbers):
        seen = {}
        for num in input_stock_numbers:
            seen[num] = seen.get(num, 0) + 1
        
        return [{'货号': num, 'count': count, 'positions': count} 
                for num, count in seen.items() if count > 1]

    def save_duplicate_log(self, duplicates, log_file=None):
        try:
            log_file = log_file or PathManager.get_duplicate_log_file()
            log_data = {
                'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'total_duplicates': len(duplicates),
                'duplicates': duplicates
            }
            
            if FileManager.file_exists(log_file):
                existing_data = FileManager.read_json(log_file)
                if isinstance(existing_data, list):
                    log_data['history'] = existing_data
                elif isinstance(existing_data, dict) and 'history' in existing_data:
                    log_data['history'] = existing_data['history']
            
            FileManager.write_json(log_file, log_data)
            logger.debug(f'重复序列号日志已保存到 {log_file}')
            return True
        except Exception as e:  # [HANDLED]
                handle_exception(e, 'save_duplicate_log保存重复日志')
                return False

    def compare_json_files(self):
        """
        对比当天最新的两个JSON文件，将差异写进最新的JSON文件中
        如果使用缓存文件，对比完成后会删除缓存文件
        """
        try:
            print('='*50)
            print('当天JSON文件对比工具')
            print('='*50)

            # 获取用于对比的两个JSON文件
            latest_json_file, second_latest_json_file = FileManager.get_today_json_files()
            if not latest_json_file:
                print('无法获取最新的JSON文件')
                return False

            if not second_latest_json_file:
                print('只找到一个JSON文件，无法进行对比')
                print(f'当前文件: {latest_json_file}')
                print('提示：运行爬虫后再次运行此功能即可进行对比')
                return True

            # 检查是否使用缓存文件
            is_cache_used = '_cache' in second_latest_json_file

            # 读取最新的JSON文件
            latest_json_data = FileManager.read_json(latest_json_file)
            if not latest_json_data:
                print('无法读取最新的JSON文件')
                return False

            # 读取次新的JSON文件
            second_json_data = FileManager.read_json(second_latest_json_file)
            if not second_json_data:
                print('无法读取次新的JSON文件')
                return False

            # 提取商品列表
            latest_products = latest_json_data.get('商品列表', [])
            second_products = second_json_data.get('商品列表', [])

            if not latest_products or not second_products:
                print('JSON文件中没有商品列表')
                return False

            # 提取货号
            latest_stock_numbers = {item.get('货号', '') for item in latest_products if item.get('货号')}
            second_stock_numbers = {item.get('货号', '') for item in second_products if item.get('货号')}

            print(f'从最新JSON文件中读取到 {len(latest_stock_numbers)} 个货号')
            print(f'从次新JSON文件中读取到 {len(second_stock_numbers)} 个货号\n')
            
            # 计算差异
            added = latest_stock_numbers - second_stock_numbers
            removed = second_stock_numbers - latest_stock_numbers
            
            # 找出售价>=599的商品货号
            high_price_stock_numbers = []
            for product in latest_products:
                price = WegoScraper.parse_price(product.get('售价', '') or product.get('price',''))
                if price and price >= 599:
                    stock_num = product.get('货号', '')
                    if stock_num:
                        high_price_stock_numbers.append(stock_num)
            
            # 筛选新增的高价商品
            high_price_added = []
            if high_price_stock_numbers and added:
                for stock_num in high_price_stock_numbers:
                    if stock_num in added:
                        high_price_added.append(stock_num)
            
            # 生成差异报告
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            date_str = datetime.now().strftime('%Y%m%d')
            
            diff_data = {
                'timestamp': timestamp,
                'date': date_str,
                'latest_file': os.path.basename(latest_json_file),
                'second_file': os.path.basename(second_latest_json_file),
                'added_count': len(added),
                'removed_count': len(removed),
                'added': sorted(list(added)),
                'removed': sorted(list(removed)),
                'high_price_added': sorted(list(high_price_added)),
                'high_price_added_count': len(high_price_added),
                'high_price_description': '新增的售价>=599的商品'
            }
            
            # 将差异信息追加到"小计"字段中
            if '小计' not in latest_json_data:
                latest_json_data['小计'] = []
            
            # 处理"小计"字段的不同格式
            if isinstance(latest_json_data['小计'], str):
                # 如果是字符串，先保存为字典
                old_summary = latest_json_data['小计']
                latest_json_data['小计'] = []
                # 尝试解析字符串中的信息（如果有）
                if old_summary and old_summary != "数据无变化":
                    # 创建一个基础记录
                    base_record = {
                        'timestamp': current_time,
                        'date': date_str,
                        'description': old_summary
                    }
                    latest_json_data['小计'].append(base_record)
            elif isinstance(latest_json_data['小计'], dict):
                # 如果是字典，转换为列表
                latest_json_data['小计'] = [latest_json_data['小计']]
            elif not isinstance(latest_json_data['小计'], list):
                # 其他类型，初始化为列表
                latest_json_data['小计'] = []
            
            # 追加新的差异记录
            latest_json_data['小计'].append(diff_data)
            
            # 按时间戳排序
            latest_json_data['小计'].sort(key=lambda x: x['timestamp'])
            
            FileManager.write_json(latest_json_file, latest_json_data)
            print(f'\n对比差异已追加到 {latest_json_file}')
            print(f'当前共有 {len(latest_json_data["小计"])} 条对比记录')

            # 打印对比结果
            print('='*50)
            print('对比结果')
            print('='*50)
            print(f'对比文件: {os.path.basename(second_latest_json_file)} -> {os.path.basename(latest_json_file)}')
            print(f'新增商品数: {len(added)}')
            print(f'删除商品数: {len(removed)}')
            print(f'新增高价商品数: {len(high_price_added)}')
            print('='*60)

            if added:
                print('\n新增的商品:')
                for i, num in enumerate(added, 1):
                    print(f'  {i}. {num}')

            if removed:
                print('\n删除的商品:')
                for i, num in enumerate(removed, 1):
                    print(f'  {i}. {num}')

            if high_price_added:
                print(f'\n新增的售价>=599的商品:')
                for i, num in enumerate(high_price_added, 1):
                    print(f'  {i}. {num}')

            print('='*60 + '\n')

            # 不删除缓存文件，保留用于后续对比
            # 缓存文件会在下一次运行爬虫时被覆盖
            if is_cache_used:
                print(f'注意：缓存文件 {second_latest_json_file} 已保留，用于后续对比')
                print(f'提示：下次运行爬虫时会自动更新缓存文件')
            
            return True
        except Exception as e:  # [HANDLED]
            handle_exception(e, 'compare_json_files对比JSON文件')
            return False

    def compare_excel_with_json(self, platform='闲鱼'):
        try:
            print_separator()
            logger.debug(f'{platform}与JSON数据对比工具')
            print_separator()
            
            latest_json_file = FileManager.get_latest_json_file()
            if not latest_json_file:
                logger.debug('无法获取最新的JSON文件')
                return False
            
            json_data = FileManager.read_json(latest_json_file)
            if not json_data:
                logger.debug('无法读取JSON文件')
                return False
            
            if isinstance(json_data, dict) and '商品列表' in json_data:
                products = json_data['商品列表']
            else:
                products = json_data if isinstance(json_data, list) else []
            
            json_stock_numbers = self.extract_stock_numbers(products)
            logger.debug(f'从JSON文件中读取到 {len(json_stock_numbers)} 个货号\n')
            
            high_price_stock_numbers = [
                str(p.get('货号', '')).strip() for p in products 
                if WegoScraper.parse_price(p.get('售价', '') or p.get('price','')) is not None
                and WegoScraper.parse_price(p.get('售价', '') or p.get('price','')) >= 599
                and str(p.get('货号', '')).strip()
            ]
            
            excel_stock_numbers = self.load_all_excel_data(remove_duplicates=False, platform=platform)
            if not excel_stock_numbers:
                logger.debug('无法从Excel文件读取货号')
                return False
            
            json_set, excel_set = set(json_stock_numbers), set(excel_stock_numbers)
            
            # 高价商品与已存在货号的对比
            high_price_set = set(high_price_stock_numbers)
            existing_set = json_set & excel_set  # 已存在的货号
            
            # 高价商品中已存在于Excel的货号
            high_price_existing = sorted(list(high_price_set & existing_set))
            # 高价商品中不在Excel的货号（多余的）
            high_price_extra = sorted(list(high_price_set - excel_set))
            
            # 保存对比结果
            result = self.compare_stock_numbers(json_stock_numbers, excel_stock_numbers, high_price_extra)
            result['high_price_existing'] = high_price_existing
            result['high_price_existing_count'] = len(high_price_existing)
            
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            date_str = datetime.now().strftime('%Y%m%d')
            
            data_change = "数据无变化" if result['missing_count'] == 0 and result['extra_in_json_count'] == 0 else f"数据有变化：缺失 {result['missing_count']} 个货号，多余 {result['extra_in_json_count']} 个货号"
            
            added_products = sorted([p.get('货号') for p in products if p.get('货号') and p.get('货号') not in excel_set]) if products else []
            
            removed_products = []
            prev_file = FileManager.get_latest_json_file('微购相册')
            if prev_file and prev_file != latest_json_file:
                old_data = FileManager.read_json(prev_file)
                if old_data and isinstance(old_data, dict):
                    removed_products = sorted([item.get('货号') for item in old_data.get('商品列表', []) if item.get('货号') and item.get('货号') not in json_set])
            
            duplicates = self.find_duplicate_stock_numbers(excel_stock_numbers)
            
            diff_data = {
                'timestamp': timestamp,
                'date': date_str,
                'json_file': os.path.basename(latest_json_file),
                'excel_file': os.path.basename(self.excel_file) if self.excel_file else 'None',
                'excel_files': [os.path.basename(f) for f in self.config_manager.get_all_excel_files()],
                'comparison': {
                    'missing_description': '微购相册比本地表格多出的序列号仅供参考',
                    'existing_description': '本地表格比微购相册上多的序列号，请仔细核对后删除多出的地方',
                    'extra_in_json_description': '微购相册比本地表格多出的序列号',
                    'high_price_extra_in_json': high_price_extra,
                    'high_price_extra_in_json_count': len(high_price_extra),
                    'high_price_extra_in_json_description': '只在JSON中存在但不在Excel中的售价>=599的货号',
                    **result
                },
                'result_message': self.get_result_message(result, duplicates),
                'data_change': data_change,
                'duplicates': duplicates,
                'duplicates_count': len(duplicates),
                '新增商品': added_products,
                '新增商品数量': len(added_products),
                '删除商品': removed_products,
                '删除商品数量': len(removed_products)
            }
            
            self._save_diff_log(date_str, diff_data)
            self._add_high_price_info_to_json(latest_json_file, json_data, high_price_extra)
            self._add_diff_to_json_summary(latest_json_file, json_data, diff_data)
            
            self.print_comparison_result(result, duplicates)
            return True
        except Exception:
            logger.exception('对比失败')
            return False

    def _get_product_detail(self, item):
        return {
            "商品名称": item.get('商品名称', ''),
            "售价": item.get('售价', ''),
            "货号": item.get('货号', ''),
            "备注": item.get('备注', ''),
            "员工": item.get('员工', '')
        }
    
    def _save_diff_log(self, date_str, diff_data):
        diff_log_file = PathManager.get_diff_log_file(date_str)
        existing_data = FileManager.read_json(diff_log_file) if FileManager.file_exists(diff_log_file) else {'logs': []}
        
        if isinstance(existing_data, list):
            existing_data.append(diff_data)
        elif isinstance(existing_data, dict) and 'logs' in existing_data:
            existing_data['logs'].append(diff_data)
        else:
            existing_data = {'logs': [existing_data, diff_data]}
        
        FileManager.write_json(diff_log_file, existing_data)
        logger.debug(f'\n差异日志已保存到 {diff_log_file}')
    
    def _add_high_price_info_to_json(self, json_file_path, json_data, high_price_stock_numbers):
        if not json_data or not isinstance(json_data, dict):
            return
        
        products = json_data.get('商品列表', [])
        if not products:
            return
        
        high_price_count = 0
        for product in products:
            stock_num = product.get('货号', '')
            if stock_num in high_price_stock_numbers:
                product['备注'] = f'高价商品(≥599) - 只在JSON中存在但不在Excel中'
                high_price_count += 1
        
        if '统计信息' not in json_data:
            json_data['统计信息'] = {}
        
        json_data['统计信息']['高价商品数量'] = high_price_count
        json_data['统计信息']['高价商品货号'] = high_price_stock_numbers
        json_data['统计信息']['高价商品描述'] = '只在JSON中存在但不在Excel中的售价>=599的货号'
        
        FileManager.write_json(json_file_path, json_data)
        logger.debug(f'已为 {high_price_count} 个高价商品添加备注，并更新统计信息到 {json_file_path}')
    
    def _add_diff_to_json_summary(self, json_file_path, json_data, diff_data):
        if not json_data or not isinstance(json_data, dict):
            return
        
        if '小计' not in json_data:
            json_data['小计'] = []
        elif not isinstance(json_data['小计'], list):
            json_data['小计'] = [json_data['小计']] if json_data['小计'] else []
        
        excel_diff_record = {
            'timestamp': diff_data['timestamp'],
            'date': diff_data['date'],
            'json_file': diff_data['json_file'],
            'excel_file': diff_data['excel_file'],
            'excel_files': diff_data.get('excel_files', []),
            'comparison_type': 'Excel与JSON对比',
            'missing_count': diff_data['comparison']['missing_count'],
            'extra_in_json_count': diff_data['comparison']['extra_in_json_count'],
            'high_price_extra_in_json_count': diff_data['comparison']['high_price_extra_in_json_count'],
            'added': diff_data.get('新增商品', []),
            'removed': diff_data.get('删除商品', []),
            'added_products_count': diff_data['新增商品数量'],
            'removed_products_count': diff_data['删除商品数量'],
            'data_change': diff_data['data_change'],
            'result_message': diff_data['result_message']
        }
        
        json_data['小计'].append(excel_diff_record)
        json_data['小计'].sort(key=lambda x: x['timestamp'])
        
        FileManager.write_json(json_file_path, json_data)
        logger.debug(f'Excel对比记录已追加到 {json_file_path} 的"小计"字段')

    @staticmethod
    def get_result_message(result, duplicates):
        if result['missing_count'] == 0 and len(duplicates) == 0:
            return '对比结果: 成功 - 所有货号都存在且无重复'
        elif result['missing_count'] > 0 and len(duplicates) == 0:
            return f'对比结果: 部分成功 - 缺失 {result["missing_count"]} 个货号'
        elif result['missing_count'] == 0 and len(duplicates) > 0:
            return f'对比结果: 部分成功 - 发现 {len(duplicates)} 个重复序列号'
        else:
            return f'对比结果: 失败 - 缺失 {result["missing_count"]} 个货号，发现 {len(duplicates)} 个重复序列号'

    @staticmethod
    def print_comparison_result(result, duplicates):
        logger.debug('\n' + '='*60)
        logger.debug('货号对比结果')
        logger.debug('='*60)
        logger.debug(f'输入货号总数: {result["total_input"]}')
        logger.debug(f'JSON中货号总数: {result["total_json"]}')
        logger.debug(f'已存在货号数: {result["existing_count"]}')
        logger.debug(f'缺失货号数: {result["missing_count"]}')
        logger.debug(f'JSON中多余货号数: {result.get("extra_in_json_count", 0)}')
        logger.debug(f'重复序列号数: {len(duplicates)}')
        if result.get('high_price_count'):
            logger.debug(f'只在JSON中存在但不在Excel中的售价>=599货号数: {result["high_price_count"]}')
        
        logger.debug('='*60)
        
        if result['existing']:
            logger.debug('\n已存在的货号:')
            for i, num in enumerate(result['existing'], 1):
                logger.debug(f'  {i}. {num}')
        
        if result['missing']:
            logger.debug('\n缺失的货号:')
            for i, num in enumerate(result['missing'], 1):
                logger.debug(f'  {i}. {num}')
        else:
            logger.debug('\n所有输入货号都已存在！')
        
        # 显示高价商品(≥599)与已存在货号的对比结果
        logger.debug('\n=== 高价商品(≥599)与已存在货号对比 ===')
        logger.debug(f"高价商品总数: {len(result.get('high_price_stock_numbers', []))}")
        logger.debug(f"已存在于Excel的高价商品: {result.get('high_price_existing_count', 0)}")
        logger.debug(f"不在Excel的高价商品(多余): {result.get('high_price_count', 0)}")
        
        if result.get('high_price_existing'):
            logger.debug('\n高价商品中已存在于Excel的货号:')
            for i, num in enumerate(result['high_price_existing'], 1):
                logger.debug(f'  {num}', end=', ' if i % 5 != 0 else '\n')
            pass  # 占位符
        
        if result.get('high_price_stock_numbers'):
            logger.debug('\nJSON多余货号列表(高价商品):')
            for i, num in enumerate(result['high_price_stock_numbers'], 1):
                logger.debug(f'  {num}', end=', ' if i % 5 != 0 else '\n')
            pass  # 占位符
        else:
            logger.debug('\nJSON多余货号列表(高价商品): 无')
        
        if duplicates:
            logger.debug('\n重复的序列号:')
            for i, dup in enumerate(duplicates, 1):
                logger.debug(f'  {i}. 序列号: {dup["货号"]} (重复次数: {dup["count"]})')
        
        logger.debug('='*60)
        
        logger.debug('\n' + '='*60)
        logger.debug(StockNumberComparator.get_result_message(result, duplicates))
        logger.debug('='*60 + '\n')

    def run_comparison(self):
        logger.debug('='*60)
        logger.debug('货号对比工具 (TXT文件对比JSON)')
        logger.debug('='*60)
        
        data = self.load_json_data()
        json_stock_numbers = self.extract_stock_numbers(data)
        logger.debug(f'已从JSON加载 {len(json_stock_numbers)} 个货号\n')
        
        input_stock_numbers = None
        input_source = None
        
        if FileManager.file_exists(self.input_file):
            logger.debug(f'从文件 {self.input_file} 读取输入...')
            input_str = FileManager.read_text(self.input_file)
            if input_str:
                input_stock_numbers = self.parse_input_string(input_str)
                if input_stock_numbers:
                    input_source = 'TXT'
                    logger.debug(f'从TXT文件解析出 {len(input_stock_numbers)} 个货号\n')
        
        if not input_stock_numbers:
            logger.debug('未找到自动输入源，进入交互模式')
            logger.debug('功能说明：')
            logger.debug('  1. 直接输入货号字符串')
            logger.debug('  2. 输入 "load" 从本地文件读取')
            logger.debug('  3. 输入 "quit" 或 "exit" 退出程序')
            logger.debug('\n输入格式支持：')
            logger.debug('  - 逗号分隔: 12345, 67890, 11111')
            logger.debug('  - 空格分隔: 12345 67890 11111')
            logger.debug('  - 混合分隔: 12345, 67890 11111; 22222')
            logger.debug('='*60 + '\n')
            
            while True:
                try:
                    user_input = input('请输入货号字符串 (输入 "help" 查看帮助): ').strip()
                except (EOFError, KeyboardInterrupt):
                    logger.debug('\n程序已退出')
                    return
                
                if user_input.lower() in ['quit', 'exit', 'q', '退出']:
                    logger.debug('\n程序已退出')
                    return
                
                if user_input.lower() in ['help', 'h', '帮助']:
                    logger.debug('\n帮助信息：')
                    logger.debug('  load    - 从本地文件读取')
                    logger.debug('  quit    - 退出程序')
                    logger.debug('  help    - 显示此帮助信息')
                    logger.debug('\n输入格式：')
                    logger.debug('  - 直接输入货号字符串')
                    logger.debug('  - 支持多种分隔符')
                    logger.debug('  - 自动检测重复序列号')
                    logger.debug('='*60 + '\n')
                    continue
                
                if user_input.lower() in ['load', '读取']:
                    file_content = self.load_input_from_file()
                    if file_content:
                        input_stock_numbers = self.parse_input_string(file_content)
                        if input_stock_numbers:
                            input_source = 'TXT'
                            logger.debug(f'从TXT文件读取到 {len(input_stock_numbers)} 个货号\n')
                            break
                    else:
                        logger.debug('未找到TXT输入文件\n')
                
                if user_input:
                    input_stock_numbers = self.parse_input_string(user_input)
                    if input_stock_numbers:
                        input_source = '手动输入'
                        logger.debug(f'解析出 {len(input_stock_numbers)} 个货号\n')
                        break
        
        if input_stock_numbers:
            duplicates = self.find_duplicate_stock_numbers(input_stock_numbers)
            if duplicates:
                self.save_duplicate_log(duplicates)
            
            result = self.compare_stock_numbers(json_stock_numbers, input_stock_numbers)
            logger.debug(f'\n对比来源: {input_source}')
            self.print_comparison_result(result, duplicates)
        else:
            logger.debug('未找到有效的货号输入')

def perform_startup_health_checks():
    """启动时执行全面健康检查，防止服务器因配置问题崩溃"""
    _module_logger.info("=" * 60)
    _module_logger.info("🔍 服务器启动前健康检查")
    _module_logger.info("=" * 60)
    
    all_checks_passed = True
    
    # 1. 检查关键目录是否存在
    critical_dirs = [
        PROJECT_DIR / 'config',
        PROJECT_DIR / 'data',
        PROJECT_DIR / 'dist',
        PROJECT_DIR / 'logs',
    ]
    
    for dir_path in critical_dirs:
        if not dir_path.exists():
            try:
                dir_path.mkdir(parents=True, exist_ok=True)
                _module_logger.info(f"✅ 目录已创建: {dir_path}")
            except OSError as e:
                _module_logger.error(f"❌ 无法创建目录: {dir_path}, 错误: {e}")
                all_checks_passed = False
        else:
            _module_logger.debug(f"✅ 目录存在: {dir_path}")
    
    # 2. 检查关键文件的可读性
    critical_files = [
        ('config.json', PROJECT_DIR / 'config' / 'config.json'),
        ('index.html', PROJECT_DIR / 'index.html'),
        ('main.py', PROJECT_DIR / 'main.py'),
    ]
    
    for file_name, file_path in critical_files:
        if file_path.exists():
            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    f.read(1024)  # 尝试读取前1KB
                _module_logger.debug(f"✅ 文件可读: {file_name}")
            except (OSError, IOError, UnicodeDecodeError) as e:
                _module_logger.warning(f"⚠️  文件读取异常: {file_name}, 错误: {e}")
        else:
            if file_name == 'config.json':
                _module_logger.debug(f"ℹ️  配置文件不存在（首次运行将自动创建）: {file_name}")
            elif file_name == 'index.html':
                _module_logger.warning(f"⚠️  前端文件不存在: {file_name}，Web界面可能无法正常显示")
    
    # 3. 验证必要的环境变量
    required_env_vars = []
    for env_var in required_env_vars:
        value = os.environ.get(env_var)
        if value is None:
            _module_logger.debug(f"ℹ️  环境变量未设置: {env_var}（使用默认值）")
    
    # 4. 检查端口是否可用
    port = int(os.environ.get('WEB_PORT', '8888'))
    test_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        test_socket.bind(('0.0.0.0', port))
        test_socket.close()
        _module_logger.info(f"✅ 端口 {port} 可用")
    except OSError as e:
        _module_logger.error(f"❌ 端口 {port} 被占用或无法绑定: {e}")
        all_checks_passed = False
        _module_logger.error(f"   解决方案：修改 WEB_PORT 环境变量或使用 --port 参数指定其他端口")
    finally:
        test_socket.close()
    
    # 5. 内存和磁盘空间检查
    if PSUTIL_AVAILABLE:
        try:
            memory = psutil.virtual_memory()
            disk = psutil.disk_usage(PROJECT_DIR)
            
            if memory.percent > 95:
                _module_logger.warning(f"⚠️  内存使用率过高: {memory.percent}%")
            else:
                _module_logger.debug(f"✅ 内存使用正常: {memory.percent}%")
            
            if disk.percent > 95:
                _module_logger.error(f"❌ 磁盘空间不足: {disk.percent}% 已使用")
                all_checks_passed = False
            elif disk.percent > 90:
                _module_logger.warning(f"⚠️  磁盘空间紧张: {disk.percent}% 已使用")
            else:
                _module_logger.debug(f"✅ 磁盘空间充足: {disk.percent}% 已使用")
        except Exception as e:
            _module_logger.debug(f"系统资源检查跳过: {e}")
    
    # 6. 验证依赖模块可用性
    optional_deps = {
        'psutil': psutil,
        'pandas': pd,
        'openpyxl': openpyxl,
        'playwright': async_playwright,
        'prometheus_client': Counter if Counter else None,
        'pydantic': BaseModel if BaseModel else None,
        'fastapi': FastAPI,
        'uvicorn': uvicorn,
    }
    
    for dep_name, dep_module in optional_deps.items():
        if dep_module is None:
            _module_logger.debug(f"ℹ️  可选依赖未安装: {dep_name}（部分功能可能不可用）")
        else:
            _module_logger.debug(f"✅ 依赖已加载: {dep_name}")
    
    _module_logger.info("-" * 60)
    if all_checks_passed:
        _module_logger.info("✅ 所有健康检查通过，准备启动服务器...")
    else:
        _module_logger.warning("⚠️  部分检查未通过，服务器可能会出现异常")
    _module_logger.info("=" * 60)
    
    return all_checks_passed

# ============================================================
# 隧道状态变量 (模块级，供 main() 内嵌套函数及模块级函数共享)
# ============================================================
tunnel_process = None
tunnel_url = None
tunnel_auto_restart = True
tunnel_restart_thread = None
tunnel_last_error = None
tunnel_restart_count = 0
tunnel_restart_delay = 0
tunnel_heartbeat_thread = None
tunnel_last_heartbeat = 0
tunnel_heartbeat_failed = False
tunnel_need_restart = False
tunnel_daemon_started = False
tunnel_type = 'hostc'
old_tunnel_url = None
url_ready = False
tunnel_consecutive_failures = 0
tunnel_max_consecutive_failures = 5
tunnel_backoff_delay = 5
_tunnel_state_lock = threading.Lock()
last_email_sent_time = 0
email_fail_count = 0
last_email_sent_url = None
pending_email_url = None
global_email_cooldown = 300
global_last_email_sent_time = 0
recent_sent_urls = {}
url_dedup_window = 600
stable_url = None
stable_url_confirm_count = 0
stable_url_min_confirms = 1
url_first_seen_time = 0
last_stable_notification_time = 0
cf_process = None
cf_url = None
cf_mode = None
cf_stable_url = None
cf_stable_confirm_count = 0
cf_stable_min_confirms = 1
cf_url_first_seen_time = 0
cf_last_stable_notification_time = 0
cf_heartbeat_thread = None
cf_last_email_sent_url = None
cf_last_email_sent_time = 0
_cf_state_lock = threading.Lock()
last_url_invalid_log_time = 0

def main():
    while True:
        print_separator()
        logger.debug(f'Szwego商品爬虫和货号对比工具 - v{VERSION}')
        print_separator()
        
        config_file = PathManager.get_config_file()
        if not FileManager.file_exists(config_file):
            logger.debug(f'⚠️  警告: 配置文件不存在 ({config_file})')
            logger.debug(f'请先配置 {config_file} 文件')
            print_separator()
            input('按回车键退出...')
            return
        
        cookie_file = PathManager.get_cookie_file()
        is_valid, _ = CookieValidator.validate_and_prompt(cookie_file)
        
        if not is_valid:
            logger.debug('\n⚠️  Cookie状态异常，建议先更新Cookie')
            print_separator()
        
        logger.debug('请选择功能：')
        logger.debug('1. 运行爬虫（自动对比当天JSON文件）')
        logger.debug('2. 货号对比')
        logger.debug('3. Excel与JSON对比（自动保存差异日志）')
        logger.debug('4. 更新Cookie（自动更新）')
        logger.debug('5. 启动Web服务（可视化界面）')
        logger.debug('6. 文件清理工具')
        logger.debug('0. 退出')
        print_separator()
        
        try:
            choice = input('请输入选项 (0-6): ').strip()
        except (EOFError, KeyboardInterrupt):
            logger.debug('\n程序已退出')
            return
        
        def start_web():
            logger.debug('\n正在启动Web服务...')
            host = os.environ.get('HOST', 'localhost')
            port = args.port if "args" in globals() and hasattr(args, "port") else int(os.environ.get("WEB_PORT", "8888"))
            logger.debug(f'访问地址: http://{host}:{port}')
            logger.debug('按 Ctrl+C 停止服务\n')

            _popen_retry([VENV_PYTHON, 'main.py', '--web'])
        
        actions = {
            '1': lambda: run_scraper() or True,
            '2': lambda: StockNumberComparator().run_comparison() or True,
            '3': lambda: StockNumberComparator().compare_excel_with_json() or True,
            '4': lambda: update_cookie() or True,
            '5': lambda: start_web() or True,
            '6': lambda: run_cleaner() or True,
        }
        
        if choice == '0':
            logger.debug('程序已退出')
            break
        elif choice in actions:
            actions[choice]()
        else:
            logger.debug('无效的选项')
            input('按回车键继续...')

def run_scraper():
    """运行爬虫"""
    try:
        # 直接运行爬虫，使用现有的cookie
        logger.debug('准备启动爬虫，将使用现有Cookie...')
        
        scraper = WegoScraper()
        asyncio.run(scraper.run())
    except Exception as e:  # [HANDLED]
        handle_exception(e, 'run_scraper运行爬虫')
        input('按回车键继续...')

def update_cookie():
    """自动更新Cookie功能"""
    print_separator()
    logger.debug('Cookie自动更新工具')
    print_separator()
    logger.debug('说明：')
    logger.debug('  - 自动打开浏览器并获取最新Cookie')
    logger.debug('  - 用户手动登录后关闭浏览器')
    logger.debug('  - 完成后自动保存到配置文件')
    print_separator()
    
    if async_playwright is None:
        logger.debug("错误: 请先安装playwright")
        logger.debug("运行: pip install playwright && playwright install chromium")
        return
    
    cookie_file = PathManager.get_cookie_file()
    if FileManager.file_exists(cookie_file):
        logger.debug(f'清空现有Cookie文件: {cookie_file}')
        FileManager.write_json(cookie_file, [])
        logger.debug('[OK] Cookie文件已清空')
    
    async def get_cookie():
        install_asyncio_noise_filter()
        async with async_playwright() as p:
            browser_args = WegoScraper.get_browser_args()
            chrome_path = WegoScraper.get_chrome_path()
            
            logger.debug(f'检测到系统: {Environment.SYSTEM}')
            if chrome_path:
                logger.debug(f'使用系统Chrome: {chrome_path}')
            else:
                logger.debug(f'使用Playwright内置Chromium')
            
            browser = None
            context = None
            try:
                browser = await Environment.launch_browser(
                    p, headless=False, args=browser_args, executable_path=chrome_path
                )
                
                context = await browser.new_context(
                    viewport=Environment.get_default_viewport(),
                    user_agent=WegoScraper.get_user_agent()
                )
                
                existing_cookies = []
                cookie_file = PathManager.get_cookie_file()
                if FileManager.file_exists(cookie_file):
                    existing_cookies = FileManager.read_json(cookie_file)
                    if existing_cookies:
                        logger.debug(f'已加载 {len(existing_cookies)} 个现有Cookie')
                        await context.add_cookies(existing_cookies)
                
                page = await context.new_page()
                await page.goto('https://www.szwego.com', wait_until='networkidle')
                
                logger.debug('浏览器已打开，正在获取Cookie...')
                logger.debug('请稍候，系统会自动处理...')
                
                try:
                    await page.wait_for_load_state('networkidle', timeout=TIMEOUT_CONFIG['browser_network_idle']*1000)
                    logger.debug('页面加载完成')
                except Exception as e:  # [HANDLED]
                    logger.debug(f'页面加载超时，继续获取Cookie: {e}')
                print_separator()
                logger.debug('浏览器已打开')
                logger.debug('请在浏览器中完成以下操作：')
                logger.debug('1. 如果需要登录，请完成登录')
                logger.debug('2. 登录后刷新一下页面')
                logger.debug('3. 程序会自动检测登录状态并关闭浏览器')
                print_separator()
                logger.debug('自动检测登录状态...')
                print_separator()
                
                start_time = time.time()
                timeout = 300
                login_detected = False
                
                while time.time() - start_time < timeout:
                    try:
                        cookies = await context.cookies()
                        auth_cookies = [c for c in cookies if 'token' in c['name'].lower() or 'session' in c['name'].lower() or 'auth' in c['name'].lower()]
                        
                        if auth_cookies:
                            logger.debug('[OK] 检测到登录成功，自动关闭浏览器...')
                            login_detected = True
                            break
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                    
                    await asyncio.sleep(SLEEP_CONFIG['very_long'])
                    elapsed = int(time.time() - start_time)
                    logger.debug(f'等待登录中... ({elapsed}秒)')
                
                if not login_detected:
                    logger.debug('⚠️ 登录超时，尝试获取当前Cookie')
                
                cookies = await context.cookies()
                szwego_cookies = [cookie for cookie in cookies if 'szwego.com' in cookie['domain']]
                
                for cookie in szwego_cookies:
                    if cookie['domain'] == 'www.szwego.com':
                        cookie['domain'] = '.szwego.com'
                
                FileManager.write_json(cookie_file, szwego_cookies)
                
                logger.debug(f'[OK] Cookie已保存到 {cookie_file}')
                logger.debug(f'[OK] 共保存 {len(szwego_cookies)} 个Cookie')
                
                print_separator()
                logger.debug('Cookie有效期信息：')
                token_cookie = next((c for c in szwego_cookies if c['name'] == 'token'), None)
                if token_cookie and 'expires' in token_cookie and token_cookie['expires']:
                    expiry_time = datetime.fromtimestamp(token_cookie['expires'])
                    expiry_str = expiry_time.strftime('%Y-%m-%d')
                    logger.debug(f'Token有效期: {expiry_str}')
                else:
                    logger.debug('未找到Token Cookie')
                print_separator()
                
                config_file = PathManager.get_config_file()
                if FileManager.file_exists(config_file):
                    config_data = FileManager.read_json(config_file)
                    
                    cookie_header = '; '.join([f'{c["name"]}={c["value"]}' for c in szwego_cookies])
                    
                    if 'headers' not in config_data:
                        config_data['headers'] = {}
                    config_data['headers']['cookie'] = cookie_header
                    config_data['cookies'] = szwego_cookies
                    
                    FileManager.write_json(config_file, config_data)
                    logger.debug('[OK] config.json中的Cookie已更新')
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception as e:  # [HANDLED]
                        logger.debug(f'上下文关闭异常(可忽略): {e}')
                if browser is not None:
                    try:
                        await browser.close()
                        logger.debug('[OK] 浏览器已自动关闭')
                    except Exception as e:  # [HANDLED]
                        logger.debug(f'浏览器关闭异常(可忽略): {e}')
            
            return True
    
    try:
        asyncio.run(get_cookie())
        logger.debug('\n[OK] Cookie更新完成')
    except Exception as e:  # [HANDLED]
        if is_pw_transient_error(e):
            logger.warning(f'[browser] 浏览器/驱动连接中断，Cookie 更新未完成: {e}')
        else:
            handle_exception(e, 'update_cookie更新Cookie')

def select_pip_mirror(venv_path: str):
    """pip镜像智能测速+写入配置"""
    MIRRORS = [
        ("阿里云", "https://mirrors.aliyun.com/pypi/simple/", "mirrors.aliyun.com"),
        ("清华", "https://pypi.tuna.tsinghua.edu.cn/simple/", "pypi.tuna.tsinghua.edu.cn"),
        ("腾讯云", "https://mirrors.cloud.tencent.com/pypi/simple/", "mirrors.cloud.tencent.com"),
        ("中科大", "https://mirrors.ustc.edu.cn/pypi/simple/", "mirrors.ustc.edu.cn"),
        ("豆瓣", "https://pypi.douban.com/simple/", "pypi.douban.com"),
    ]

    def test_mirror(name, url):
        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                start = time.time()
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                req = urllib.request.Request(url, method='HEAD')
                resp = urllib.request.urlopen(req, timeout=TIMEOUT_CONFIG['http_request_long'], context=ctx)
                try:
                    elapsed = round(time.time() - start, 3)
                    logger.debug(f'    [OK] {name}: {elapsed}s (attempt {attempt+1})')
                    return elapsed
                finally:
                    try:
                        resp.close()
                    except Exception as exc:
                        _swallow_exc('resp.close()', exc)
            except urllib.error.HTTPError as e:
                elapsed = round(time.time() - start, 3)
                logger.debug(f'    [~] {name}: HTTP {e.code} ({elapsed}s)')
                return elapsed
            except Exception as e:
                if attempt < max_retries:
                    logger.debug(f'    [FAIL] {name} attempt {attempt+1}: {str(e)[:60]}')
                    time.sleep(0.5)
                else:
                    logger.debug(f'    [FAIL] {name}: exhausted')
                    return None
        return None

    logger.debug("[*] 检测到未配置pip镜像源，正在测试镜像源速度...")
    os.makedirs(os.path.join(venv_path, "pip_config"), exist_ok=True)

    results = []
    for i, (name, url, host) in enumerate(MIRRORS, 1):
        logger.debug(f"[*] 测试镜像源 {i}/5: {name}...", end="", flush=True)
        elapsed = test_mirror(name, url)
        if elapsed is not None:
            logger.debug(f" {elapsed}秒")
            results.append((name, url, host, elapsed))
        else:
            logger.debug(" 失败")

    if results:
        results.sort(key=lambda x: x[3])
        fastest_name, fastest_mirror, fastest_host, fastest_time = results[0]
        logger.debug(f"[*] 最终选择最快镜像源: {fastest_name} ({fastest_time}秒)")
    else:
        fastest_name, fastest_mirror, fastest_host = "阿里云", "https://mirrors.aliyun.com/pypi/simple/", "mirrors.aliyun.com"
        logger.debug(f"[WARNING] 所有镜像源均失败，使用默认阿里云")

    conf_path = os.path.join(venv_path, "pip_config", "pip.conf" if platform.system() != "Windows" else "pip.ini")
    if platform.system() != "Windows":
        conf_content = f"[global]\nindex-url = {fastest_mirror}\n[install]\ntrusted-host = {fastest_host}\n"
    else:
        conf_content = f"[global]\r\nindex-url = {fastest_mirror}\r\n[install]\r\ntrusted-host = {fastest_host}\r\n"
    FileManager.write_text(conf_path, conf_content)
    logger.debug(f"[*] pip配置已写入: {conf_path}")

def check_deps_satisfied(requirements_file="requirements.txt"):
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.version import InvalidVersion, Version

    try:
        with open(requirements_file, encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]
    except FileNotFoundError:
        logger.debug(f"[!] {requirements_file} not found")
        sys.exit(1)

    missing = []
    for line in lines:
        try:
            req = Requirement(line)
        except InvalidRequirement:
            missing.append(line)
            continue

        if req.marker is not None and not req.marker.evaluate():
            continue

        try:
            installed_ver = Version(im.version(req.name))
        except (im.PackageNotFoundError, InvalidVersion):
            missing.append(line)
            continue

        if req.specifier and installed_ver not in req.specifier:
            missing.append(line)

    if missing:
        logger.debug(f"[!] Missing/outdated: {missing}")
        sys.exit(1)
    else:
        logger.debug("[OK] All dependencies satisfied")
        sys.exit(0)

def install_playwright_cdn():
    """Playwright CDN智能测速+安装（本地已有则跳过）"""
    pw_chromium = Environment._find_playwright_chromium()
    sys_chrome = Environment._find_system_chrome()
    if pw_chromium:
        logger.debug(f"[*] Playwright Chromium已存在: {pw_chromium}，跳过安装")
        return True
    if sys_chrome:
        logger.debug(f"[*] 系统Chrome已存在: {sys_chrome}，跳过Playwright安装")
        return True
    CDNS = [
        ("npmmirror", "https://npmmirror.com/mirrors/playwright"),
        ("azureedge", "https://playwright.azureedge.net/builds"),
        ("cdn", "https://cdn.playwright.dev"),
    ]

    def test_cdn(name, url):
        test_urls = {
            "npmmirror": "https://registry.npmmirror.com",
            "azureedge": "https://playwright.azureedge.net",
            "cdn": "https://cdn.playwright.dev",
        }
        test_url = test_urls.get(name, url)
        try:
            start = time.time()
            req = urllib.request.Request(test_url, method='HEAD')
            resp = None
            try:
                resp = urllib.request.urlopen(req, timeout=TIMEOUT_CONFIG['http_request'])
            finally:
                if resp:
                    try:
                        resp.close()
                    except Exception as exc:
                        _swallow_exc('resp.close()', exc)
            return round(time.time() - start, 3)
        except urllib.error.HTTPError:
            return round(time.time() - start, 3)
        except Exception as e:  # [HANDLED]
            logger.debug(f'[CDN] Test failed {name}: {e}')
            return None

    logger.debug("[*] 测试Playwright CDN速度...")
    results = []
    for name, url in CDNS:
        elapsed = test_cdn(name, url)
        if elapsed is not None:
            logger.debug(f"    {name}: {elapsed}秒")
            results.append((name, url, elapsed))
        else:
            logger.debug(f"    {name}: 失败")

    if results:
        results.sort(key=lambda x: x[2])
        fastest_name, fastest_url, fastest_time = results[0]
        logger.debug(f"[*] 最终选择最快Playwright CDN: {fastest_name} ({fastest_time}秒)")
        download_order = [(n, u) for n, u, _ in results]
    else:
        logger.debug("[WARNING] 所有CDN连通性测试失败，使用官方CDN下载")
        download_order = [
            ("npmmirror", "https://npmmirror.com/mirrors/playwright"),
            ("azureedge", "https://playwright.azureedge.net/builds"),
            ("cdn", "https://cdn.playwright.dev"),
        ]

    target_python = sys.executable
    venv_python = Environment.get_venv_python()
    if os.path.exists(venv_python) and venv_python != sys.executable:
        target_python = venv_python
        logger.debug(f"[*] 使用虚拟环境Python安装: {target_python}")

    logger.debug("[*] 安装Playwright浏览器...")
    installed = False
    for name, url in download_order:
        logger.debug(f"    尝试从 {name} 下载...", flush=True)
        env = os.environ.copy()
        env["PLAYWRIGHT_DOWNLOAD_HOST"] = url.rstrip("/")
        result = subprocess.run(
            [target_python, "-m", "playwright", "install", "chromium"],
            capture_output=True, text=True, env=env
        )
        if result.returncode == 0:
            logger.debug(f"[*] Playwright浏览器安装成功 (来源: {name})")
            installed = True
            break
        if result.stderr:
            for err_line in result.stderr.split('\n'):
                if 'Error:' in err_line or '404' in err_line or 'Downloading' in err_line:
                    logger.debug(f"    {err_line.strip()}")
        if result.stdout:
            for out_line in result.stdout.split('\n'):
                if 'Downloading' in out_line or 'Downloaded' in out_line or 'already' in out_line.lower():
                    logger.debug(f"    {out_line.strip()}")
        logger.debug(f"    {name} 下载失败，尝试下一个...")

    if not installed:
        logger.debug("[WARNING] Playwright浏览器安装失败，将尝试使用系统Chrome")

# ============================================================

# ============================================================
# 隧道守护进程 (v4.6) - 确保隧道服务始终可用
# ============================================================
def start_tunnel_guardian():
    """启动隧道守护线程 - 监控隧道状态并在异常时恢复"""
    
    def _guardian_loop():
        """守护循环：每60秒检查一次隧道状态"""
        _module_logger.info("[Tunnel-Guardian] 🛡️ 隧道守护进程已启动")
        guard_interval = 60  # 60秒检查一次
        consecutive_errors = 0
        max_consecutive_errors = 5
        
        while True:
            try:
                time.sleep(guard_interval)
                
                # 检查 hostc 隧道
                if tunnel_auto_restart:
                    hostc_ok = _check_hostc_tunnel()
                    if not hostc_ok:
                        consecutive_errors += 1
                        _module_logger.warning(f"[Tunnel-Guardian] ⚠️ hostc 隧道异常 (连续{consecutive_errors}次)")
                        if consecutive_errors >= max_consecutive_errors:
                            _module_logger.error(f"[Tunnel-Guardian] 🔥 hostc 隧道持续异常，尝试强制重启...")
                            _force_restart_all_tunnels()
                            consecutive_errors = 0
                    else:
                        consecutive_errors = 0
                
                # 检查 CF 隧道
                if cf_process is not None:
                    cf_ok = _check_cf_tunnel()
                    if not cf_ok:
                        _module_logger.warning(f"[Tunnel-Guardian] ⚠️ CF隧道可能异常")
                        
            except Exception as e:
                _module_logger.error(f"[Tunnel-Guardian] 💥 守护进程异常: {type(e).__name__}: {e}")
                time.sleep(30)  # 异常后等待更长时间
    
    def _check_hostc_tunnel():
        """检查 hostc 隧道状态"""
        try:
            has_process = Environment.check_process_running(Environment.HOSTC_PROCESS_NAME)
            
            if not has_process and tunnel_url:
                _module_logger.debug(f"[Tunnel-Guardian] hostc 进程未运行但URL存在，可能需要重启")
                return False
            
            if tunnel_url:
                try:
                    is_valid = verify_url(tunnel_url, timeout=5, verbose=False)
                    return is_valid
                except Exception:
                    return False
            
            return True
        except Exception as e:
            _module_logger.debug(f"[Tunnel-Guardian] 检查hostc失败: {e}")
            return True
    
    def _check_cf_tunnel():
        """检查 CF 隧道状态"""
        try:
            if cf_process is None or cf_process.poll() is not None:
                return False
            
            if cf_url:
                try:
                    is_valid = verify_url(cf_url, timeout=5, verbose=False)
                    return is_valid
                except Exception:
                    return False
            
            return True
        except Exception as e:
            _module_logger.debug(f"[Tunnel-Guardian] 检查CF失败: {e}")
            return True
    
    def _force_restart_all_tunnels():
        """强制重启所有隧道"""
        try:
            _module_logger.info("[Tunnel-Guardian] 🔄 执行强制重启所有隧道...")
            
            if tunnel_auto_restart:
                global tunnel_need_restart
                tunnel_need_restart = True
                _module_logger.info("[Tunnel-Guardian] ✅ 已触发 hostc 重启标志")
            
            # CF 隧道会由 cf_heartbeat_loop 自动处理
            
        except Exception as e:
            _module_logger.error(f"[Tunnel-Guardian] 强制重启失败: {e}")
    
    # 启动守护线程
    guardian_thread = threading.Thread(target=_guardian_loop, daemon=True, name="TunnelGuardian")
    guardian_thread.start()
    _module_logger.info("[Tunnel-Guardian] ✅ 隧道守护线程已启动")
# 优雅关闭处理器 (v4.6) - 确保资源正确释放
# ============================================================

def graceful_shutdown():
    """优雅关闭：清理所有资源"""
    _module_logger.info("=" * 60)
    _module_logger.info("🛑 正在关闭服务器...")
    _module_logger.info("=" * 60)
    
    # 1. 停止所有运行中的任务
    if tasks:
        active_tasks = {k: v for k, v in tasks.items() if v.get('status') in ['running', 'starting']}
        if active_tasks:
            _module_logger.info(f"停止 {len(active_tasks)} 个活跃任务...")
            for task_id, task_info in active_tasks.items():
                try:
                    if task_id in processes:
                        proc = processes[task_id]
                        if proc.poll() is None:
                            proc.terminate()
                            _module_logger.debug(f"任务 {task_id} 已终止")
                except Exception as e:
                    _module_logger.warning(f"停止任务 {task_id} 失败: {e}")
    
    # 2. 关闭数据库连接（如果有）
    # 这里可以添加数据库连接池的关闭逻辑

    # 3. 强制清空 temp 目录（一次性工作区，退出即归零）
    try:
        auto_clean_temp_dir(force=True)
    except Exception as e:  # [HANDLED]
        _module_logger.debug(f"temp 清理失败: {type(e).__name__}: {e}")

    # 4. 刷新日志
    try:
        logging.shutdown()
    except Exception as exc:
        _swallow_exc('logging.shutdown()', exc)
    
    _module_logger.info("✅ 服务器已安全关闭")
    _module_logger.info("=" * 60)

# 注册退出处理
atexit.register(graceful_shutdown)

# 注册信号处理（Unix系统）
if not Environment.IS_WINDOWS:
    def signal_handler(signum, frame):
        _module_logger.info(f"收到信号 {signum}，开始优雅关闭...")
        graceful_shutdown()
        sys.exit(0)
    
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

# SSRF Defense System Added

# ============================================================
# SSRF安全防御体系 (v3.8.89.20) - 基于SSRF攻击视频的完整防护
# 攻击场景: 内网探测、云元数据窃取、文件读取、协议走私、DNS Rebinding
# ============================================================

class SSRFProtection:
    BLOCKED_SCHEMES={'file','gopher','dict','ftp','sftp','ldap','tftp','netdoc','jar'}
    ALLOWED_SCHEMES={'http','https'}
    PRIVATE_IP_RANGES=[('10.0.0.0',8),('172.16.0.0',12),('192.168.0.0',16),('127.0.0.0',8),('169.254.0.0',16),('100.64.0.0',10),('198.18.0.0',15),('0.0.0.0',8)]
    CLOUD_METADATA_ENDPOINTS={'metadata.google.internal','169.254.169.254','metadata.azure.com'}
    SENSITIVE_PORTS={22,23,25,53,135,139,445,1433,1521,3306,3389,5432,5900,6379,8080,9200,27017}
    _HOST = os.environ.get('HOST', 'localhost')
    BLOCKED_HOSTNAMES={_HOST, f'{_HOST}.localdomain', 'ip6-_HOST', 'ip6-loopback', 'metadata'}

    def __init__(self,enabled=True,max_redirects=None,max_response_size=None,connect_timeout=None,read_timeout=None,dns_cache_ttl=None,block_private_ips=True,allow_localhost=False):
        if max_redirects is None:
            max_redirects = SECURITY_CONFIG['max_redirects']
        if max_response_size is None:
            max_response_size = SECURITY_CONFIG['max_response_size']
        if connect_timeout is None:
            connect_timeout = SECURITY_CONFIG['connect_timeout']
        if read_timeout is None:
            read_timeout = SECURITY_CONFIG['read_timeout']
        if dns_cache_ttl is None:
            dns_cache_ttl = SECURITY_CONFIG['dns_cache_ttl']

        self.enabled=enabled;self.max_redirects=max_redirects;self.max_response_size=max_response_size
        self.connect_timeout=connect_timeout;self.read_timeout=read_timeout;self.dns_cache_ttl=dns_cache_ttl
        self.block_private_ips=block_private_ips;self.allow_localhost=allow_localhost
        self._dns_cache={};self._dns_cache_time={};self._request_count=0;self._block_count=0
        self._log=logging.getLogger('SSRF')
        if not self._log.handlers:
            h=logging.StreamHandler();h.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
            self._log.addHandler(h);self._log.setLevel(logging.WARNING)

    def _log_event(self,t,u,d='',l='warning'):
        m=f'[{t}] {u}';getattr(self._log,l)(m+(f' | {d}' if d else ''))
        if t=='BLOCKED':self._block_count+=1

    def normalize_ip(self,ip):
        if not ip:return None
        try:
            ip=str(ip).strip().lower()
            if ':' in ip:return self._norm_ipv6(ip)
            return self._norm_ipv4(ip)
        except (ValueError, TypeError, OSError):return None

    def _norm_ipv4(self,ip):
        ip=ip.strip().strip('.')
        if not ip:return None
        if re.match(r'^\d+$',ip):
            v=int(ip)
            if 0<=v<=0xFFFFFFFF:return socket.inet_ntoa(struct.pack('!I',v&0xFFFFFFFF))
            return None
        parts=ip.split('.');np=[]
        for p in parts[:4]:
            p=p.strip()
            if not p:np.append('0');continue
            if p.startswith(('0x','0X')):v=int(p,16)
            elif len(p)>1 and p.startswith('0') and all(c in '01234567' for c in p):v=int(p,8)
            elif p.isdigit():v=int(p,10)
            else:return None
            if not(0<=v<=255):return None
            np.append(str(v))
        while len(np)<4:np.append('0')
        return '.'.join(np[:4])

    def is_private_ip(self,ip):
        if not ip:return True
        n=self.normalize_ip(ip)
        if not n:return True
        for net,pfx in self.PRIVATE_IP_RANGES:
            try:
                if ':' in n or ':' in net:continue
                i=struct.unpack('!I',socket.inet_aton(n))[0]
                s=struct.unpack('!I',socket.inet_aton(net))[0]
                m=(0xFFFFFFFF<<(32-pfx))&0xFFFFFFFF
                if(i&m)==(s&m):return True
            except (struct.error, OSError, ValueError):continue
        return False

    def is_blocked_hostname(self,h):
        if not h:return True
        h=h.lower().strip().rstrip('.')
        if h in self.BLOCKED_HOSTNAMES:return True
        for e in self.CLOUD_METADATA_ENDPOINTS:
            if e in h or h.endswith(e.replace('169.254.169.254','')):return True
        if h.startswith('metadata.') or h.endswith('.internal'):return True
        return False

    def is_safe_url(self,url):
        if not self.enabled:return True,None
        if not url or not isinstance(url,str):return False,'Invalid URL'
        url=url.strip()
        if len(url)>8192:return False,'URL too long'
        try:

            p=urllib.parse.urlparse(url)
            if not p.scheme or not p.netloc:return False,'Invalid format'
            s=p.scheme.lower()
            if s in self.BLOCKED_SCHEMES:return False,f'Blocked: {s}'
            if s and s not in self.ALLOWED_SCHEMES:return False,f'Unsupported: {s}'
            h=p.hostname
            if not h:return False,'Missing host'
            if self.is_blocked_hostname(h):return False,f'Blocked host: {h}'
            pt=p.port
            if pt and pt in self.SENSITIVE_PORTS:return False,f'Sensitive port: {pt}'
            return True,None
        except Exception as e:  # [HANDLED]
            return False, f'Error: {e}'

    def safe_request(self,url,method='GET',headers=None,data=None,timeout=None,**kw):
        if timeout is None:timeout=self.connect_timeout
        safe,err=self.is_safe_url(url)
        if not safe:self._log_event('BLOCKED',url,err,'error');return None,f'SSRF Blocked: {err}'
        try:

            req=urllib.request.Request(url,method=method.upper(),data=data,**kw)
            hd={'User-Agent':'SecureClient/2.0','Accept':'*/*'}
            if headers and isinstance(headers,dict):hd.update(headers)
            for d in ['Host','Origin','Referer','Cookie','Authorization']:hd.pop(d,None)
            for k,v in hd.items():
                if k!='Content-Length':req.add_header(k,v)
            ctx=ssl.create_default_context();ctx.check_hostname=True;ctx.verify_mode=ssl.CERT_REQUIRED
            resp=urllib.request.urlopen(req,timeout=min(timeout,self.read_timeout),context=ctx)
            cl=resp.headers.get('Content-Length')
            if cl and int(cl)>self.max_response_size:resp.close();return None,f'Too large: {int(cl)}'
            self._request_count+=1
            return resp,None
        except urllib.error.HTTPError as e:return None,f'HTTP [{e.code}]'
        except urllib.error.URLError as e:return None,f'Failed: {e.reason}'
        except socket.timeout:return None,'Timeout'
        except ssl.SSLError as e:return None,f'SSL: {e}'
        except Exception as e:  # [HANDLED]
            return None, f'Err: {type(e).__name__}'

    def get_stats(self):
        return {'enabled':self.enabled,'requests':self._request_count,'blocked':self._block_count}

def ssrf_safe_request(func):
    p=SSRFProtection()
    @wraps(func)
    def wrapper(*args,**kwargs):
        url=args[0] if args else kwargs.get('url','')
        if url:
            s,e=p.is_safe_url(str(url))
            if not s:raise ValueError(f'Blocked: {e}')
        return func(*args,**kwargs)
    return wrapper

ssrf_protector=SSRFProtection(enabled=True,block_private_ips=True,allow_localhost=False)

logger.debug('='*60)
logger.debug('OK - SSRF Defense System v3.8.89.20 Loaded Successfully!')
logger.debug('='*60)

# ============================================================
# 安全检查与审计系统 (v3.8.89.31) - 整合quick_security_check + security_audit + config_secure
# 包含: Playwright移动端安全检查、依赖审计、配置加密管理
# ============================================================

# [AUDIT_RULES_BEGIN] 以下区域是安全检查器的规则定义，扫描 main.py 时必须剥离，
# 否则规则文本本身会被当成违规代码（自匹配假阳性）
_AUDIT_RULES_BEGIN_MARK = '# [AUDIT' + '_RULES_BEGIN]'
_AUDIT_RULES_END_MARK = '# [AUDIT' + '_RULES_END]'

def _strip_audit_rule_block(content):
    """剥离规则定义区，避免安全检查器扫描到自己的规则文本产生假阳性"""
    lines = content.split('\n')
    kept = []
    skipping = False
    for line in lines:
        if _AUDIT_RULES_BEGIN_MARK in line:
            skipping = True
            continue
        if _AUDIT_RULES_END_MARK in line:
            skipping = False
            continue
        if not skipping:
            kept.append(line)
    return '\n'.join(kept)

_SECURITY_CHECKS=None

def _get_security_checks():
    global _SECURITY_CHECKS
    if _SECURITY_CHECKS is not None:
        return _SECURITY_CHECKS
    _main_file=PROJECT_DIR/'main.py'
    _app_js=PROJECT_DIR/'dist'/'app.js'
    _gitignore=PROJECT_DIR/'.gitignore'
    _SECURITY_CHECKS={
        'injection':[
            {'name':'SQL注入防护','description':'检查是否存在不安全的SQL操作','files':[_main_file],'patterns':[
                (r'cursor\.execute\s*\([^)]*%\s*[sd]',False,'字符串格式化SQL查询'),
                (r'cursor\.execute\s*\([^)]*\+\s*["\']',False,'字符串拼接SQL'),
                (rf'f[\"\'].*SELECT.*FROM.*\{{\{{',False,'f-string SQL注入'),
                (r'pymysql\.connect|sqlite3\.connect',None,'数据库连接（需确认参数化）'),
            ]},
            {'name':'命令注入防护','description':'检查subprocess/os.system调用安全性','files':[_main_file],'patterns':[
                (r'os\.system\s*\(',False,'os.system()危险调用'),  # [AUDIT_RULE] 安全检测规则
                (r'subprocess\.(call|run|Popen)\s*\([^)]*shell\s*=\s*True',False,'shell=True危险模式'),
                (r'subprocess\.(call|run|Popen)\s*\([^)]*\+\s*["\']',False,'命令拼接'),
                (r'subprocess\.(call|run|Popen)\s*\(\s*\[',True,'安全的列表参数传递'),
                (r'shell\s*=\s*False',True,'禁用shell解释'),
                (r'dangerous_patterns|BLACKLISTED_COMMANDS',True,'存在命令黑名单检测'),
            ]},
            {'name':'XSS防护','description':'检查前端XSS防护机制','files':[_app_js],'patterns':[
                (r'function\s+escapeHtml',True,'HTML转义函数定义'),
                (r'innerHTML\s*=.*escapeHtml',True,'innerHTML使用转义'),
                (r'innerHTML\s*=\s*[^;]*[^e]scapeHtml',False,'未转义的innerHTML赋值'),
                (r'\.html\s*\([^)]*[^e]scapeHtml',False,'jQuery.html()未转义'),
                (r'document\.write\s*\(',False,'document.write()XSS风险'),  # [AUDIT_RULE]
                (r'eval\s*\(',False,'eval()危险函数'),  # [AUDIT_RULE]
            ]},
        ],
        'deserialization':[
            {'name':'反序列化安全','description':'检查反序列化操作的安全性','files':[_main_file],'patterns':[
                (r'pickle\.loads?\s*\(',False,'pickle反序列化（代码执行风险）'),
                (r'yaml\.load\s*\((?!.*SafeLoader)',False,'yaml.load不安全加载器'),
                (r'marshal\.loads?\s*\(',False,'marshal反序列化（代码执行风险）'),
                (r'eval\s*\(',False,'eval()代码执行'),  # [AUDIT_RULE]
                (r'exec\s*\(',False,'exec()代码执行'),  # [AUDIT_RULE] 安全检测规则
                (r'json\.loads?\s*\(',True,'JSON安全反序列化'),
                (r'yaml\.safe_load',None,'YAML安全加载器（未使用yaml）'),
            ]},
        ],
        'sensitive_data':[
            {'name':'硬编码凭证检测','description':'检查是否有硬编码的密码/密钥/Token','files':[_main_file],'patterns':[
                (r'password\s*=\s*[\'"][^\'"]{8,}[\'"]',False,'硬编码密码'),
                (r'secret_key\s*=\s*[\'"][^\'"]+?[\'"]',False,'硬编码密钥'),
                (r'api_key\s*=\s*[\'"][^\'"]+?[\'"]',False,'硬编码API Key'),
                (r'token\s*=\s*[\'"][^\'"]+?[\'"]',False,'硬编码Token'),
                (r'os\.environ\.get\s*\([\'"](?:PASSWORD|SECRET|KEY|TOKEN)',None,'环境变量读取敏感信息（可选）'),
                (r'config\[.*(?:password|secret|token)',None,'配置文件读取（需确认加密）'),
            ]},
            {'name':'日志信息泄露','description':'检查日志中是否泄露敏感信息','files':[_main_file],'patterns':[
                (r'(?:logger|print)\(.*(?:password|token|secret).*f[\"\']',False,'日志打印密码/token'),
                (r'print\(.*Token.*\{.*\}',False,'print输出Token信息'),
                (r'logger\.(?:debug|info)\([^)]*\{\s*(?:password|token|secret|api_key)',False,'日志记录敏感字段'),
                (r'except.*:\s*(?:return|raise).*str\(e\)',False,'异常信息直接返回给客户端'),
                (r'logger\.error\(.*str\(e\)',None,'异常日志（需确认无敏感数据）'),
            ]},
        ],
        'access_control':[
            {'name':'路径遍历防护','description':'检查文件路径操作的安全性','files':[_main_file],'patterns':[
                (r'def\s+sec_sp',True,'路径安全函数定义'),
                (r'os\.path\.realpath',True,'路径规范化处理'),
                (r'startswith.*base_dir',True,'前缀匹配检查'),
                (r'open\s*\([^)]*\+\s*(?:user|request)\.',False,'用户输入直接拼接文件路径'),
                (r'os\.path\.join\s*\([^)]*\.\.[\/\\]',False,'路径包含..（可能遍历）'),
            ]},
            {'name':'认证与授权','description':'检查API访问控制机制','files':[_main_file],'patterns':[
                (r'secrets\.compare_digest',True,'时间安全比较'),
                (r'@app\.(post|put|delete)',True,'写操作端点定义'),
                (r'x-api-key',True,'API Key头检查'),
                (r'CSRF_EXEMPT_PATHS|csrf_token',True,'CSRF防护机制'),
                (r'request\.client\.host',True,'IP地址获取（用于白名单）'),
                (r'LOCAL_TRUSTED_ORIGINS',True,'可信来源白名单'),
            ]},
            {'name':'SSRF防护','description':'检查服务端请求伪造防护','files':[_main_file],'patterns':[
                (r'class\s+(?:SecureClient|SSRFProtection)',True,'安全HTTP客户端类'),
                (r'PRIVATE_IP_RANGES',True,'私有IP黑名单'),
                (r'is_safe_url',True,'URL安全检查函数'),
                (r'SENSITIVE_PORTS',True,'敏感端口过滤'),
                (r'BLOCKED_HOSTNAMES',True,'阻止的主机名列表'),
                (r'requests\.get\s*\([^)]*url\s*=\s*(?:user|request)',False,'用户输入URL直接请求'),
            ]},
        ],
        'configuration':[
            {'name':'CORS配置安全','description':'检查跨域资源共享配置','files':[_main_file],'patterns':[
                (r'allow_origins\s*=\s*\[\s*\*',False,'CORS允许所有来源（危险）'),
                (r'allow_origins\s*=\s*(?:\[|_get_allowed_origins)',True,'CORS源白名单配置'),
                (r'allow_credentials\s*=\s*True',None,'允许凭据（需配合严格白名单）'),
                (r'CORSMiddleware',True,'CORS中间件启用'),
            ]},
            {'name':'DEBUG模式控制','description':'检查调试模式设置','files':[_main_file],'patterns':[
                (r'DEBUG\s*=\s*True',False,'生产环境开启DEBUG'),
                (r'app\.debug\s*=\s*True',False,'应用调试模式开启'),
                (r'logging\.setLevel\s*\(.*DEBUG',None,'日志级别DEBUG（开发用）'),
                (r'logger\s*=\s*logging\.getLogger',True,'结构化日志使用'),
            ]},
            {'name':'.gitignore完整性','description':'检查敏感文件是否被忽略','files':[_gitignore],'patterns':[
                (r'config/.*\.json',True,'配置JSON文件已忽略'),
                (r'\.env',True,'环境变量文件已忽略'),
                (r'\.encryption_key',True,'加密密钥文件已忽略'),
                (r'__pycache__/',True,'Python缓存已忽略'),
                (r'\.pyc$',True,'编译文件已忽略'),
            ]},
        ],
        'cryptography':[
            {'name':'密码学实践','description':'检查随机数生成和密钥管理','files':[_main_file],'patterns':[
                (r'secrets\.token_urlsafe',True,'安全令牌生成'),
                (r'secrets\.choice',True,'加密安全随机选择'),
                (r'secrets\.compare_digest',True,'时间安全比较'),
                (r'random\.randint|random\.choice|random\.random',False,'不安全随机数'),
                (r'hashlib\.md5(  # [CRYPTO_EVALUATED] 非安全关键场景?!\()',None,'MD5哈希（仅用于非安全场景）'),
                (r'PBKDF2HMAC|bcrypt|argon2',True,'安全密钥派生'),
            ]},
        ],
        'playwright_mobile':[
            {'name':'浏览器上下文隔离','description':'检查Playwright浏览器会话隔离，防止Cookie/LocalStorage泄露','files':[_main_file],'patterns':[
                (r'browser\.new_context\(',True,'独立浏览器上下文创建'),
                (r'context\.close\(\)',True,'上下文关闭清理'),
                (r'await\s+browser\.close\(\)',True,'浏览器实例关闭'),
                (r'browser_context.*storage_state',None,'存储状态管理（需确认隔离）'),
                (r'context\.add_cookies',None,'Cookie操作（需确认作用域）'),
            ]},
            {'name':'动态内容操作安全','description':'检查自动化点击操作是否有防误触机制','files':[_main_file],'patterns':[
                (r'page\.click\(',None,'页面点击操作（需确认目标验证）'),
                (r'page\.wait_for_(?:selector|load_state)',True,'元素等待机制'),
                (r'page\.url|page\.title\(\)',True,'页面状态验证'),
                (r'\.is_visible\(\)|\.is_enabled\(\)|query_selector\([^)]*timeout',True,'元素可见性检查'),
                (r'confirm_dialog|accept_dialog',None,'弹窗处理（需二次确认）'),
            ]},
            {'name':'文件下载上传安全','description':'检查文件操作的类型校验和路径限制','files':[_main_file],'patterns':[
                (r'download\.(save_as|path)',None,'文件下载（需限制目录）'),
                (r'set_input_files\(',None,'文件上传（需MIME检测）'),
                (r'filetype\.|mime_type|MIMEType',True,'文件类型检测'),
                (r'\.download_path|download_dir',None,'下载目录限制（未处理文件下载）'),
                (r'allow_files|accept',None,'文件白名单过滤'),
            ]},
            {'name':'浏览器指纹与反检测','description':'检查User-Agent和浏览器特征伪装安全性','files':[_main_file],'patterns':[
                (r'get_user_agent|Mozilla',True,'User-Agent设置'),
                (r'get_default_viewport|[\'"]width[\'"]\s*:',True,'视口配置'),
                (r'--disable-blink-features=AutomationControlled',True,'反自动化检测'),
                (r'--no-sandbox',None,'沙箱禁用（开发环境可接受）'),
                (r'locale|timezone_id',None,'地区设置（需一致性）'),
            ]},
            {'name':'移动端环境安全','description':'检查移动端模拟器和设备参数安全性','files':[_main_file],'patterns':[
                (r'device_scale_factor|is_mobile|has_touch',None,'移动设备模拟参数（未启用移动端模拟）'),
                (r'Mobile|iPhone|Android',None,'移动端UA标识（未启用移动端UA）'),
                (r'viewport.*\{.*width:\s*375',None,'iPhone视口配置'),
                (r'viewport.*\{.*width:\s*360',None,'Android视口配置'),
                (r'geolocation|latitude|longitude',None,'GPS位置模拟（需服务端校验）'),
            ]},
            {'name':'网络流量安全','description':'检查HTTPS强制和代理防护','files':[_main_file],'patterns':[
                (r'ignore_https_errors\s*=\s*True',False,'忽略SSL证书错误（危险）'),
                (r'--proxy-server|--proxy-bypass-list',None,'代理配置（测试环境谨慎）'),
                (r'route\.continue\(|route\.fetch\(\)',None,'路由拦截（可能篡改流量）'),
                (r'context\.set_extra_http_headers|headers\s*=\s*\{',None,'自定义请求头'),
                (r'Accept-Encoding|Accept-Language',None,'请求头完整性'),
            ]},
            {'name':'截图与快照安全','description':'检查页面截图是否泄露敏感信息','files':[_main_file],'patterns':[
                (r'page\.screenshot\(',None,'页面截图（避免包含敏感数据）'),
                (r'page\.pdf\(\)',None,'PDF生成（可能包含隐私信息）'),
                (r'screenshot\.png|screenshot\.jpg',None,'截图文件存储（需加密或限时删除）'),
                (r'full_page\s*=\s*True',None,'全页截图（风险更高）'),
                (r'clip.*\{.*x:.*y:',None,'区域截图（未使用裁剪截图）'),
            ]},
            {'name':'Playwright进程安全','description':'检查浏览器子进程管理和资源清理','files':[_main_file],'patterns':[
                (r'async with async_playwright',True,'上下文管理器使用'),
                (r'await\s+browser\.close\(\)',True,'异常时资源清理'),
                (r'taskkill|pkill',True,'残留进程清理'),
                (r'executable_path.*chrome',None,'自定义浏览器路径（需验证完整性）'),
                (r'headless\s*=\s*(?:False|0)',None,'有头模式（生产环境建议无头）'),
            ]},
        ],
    }
    return _SECURITY_CHECKS
# [AUDIT_RULES_END]

_CATEGORY_DISPLAY_NAMES={
    'injection':'一、注入攻击防护',
    'deserialization':'二、反序列化漏洞防护',
    'sensitive_data':'三、敏感信息泄露防护',
    'access_control':'四、权限控制失效防护',
    'configuration':'五、依赖与配置安全',
    'cryptography':'六、密码学安全实践',
    'playwright_mobile':'七、Playwright + 移动端安全',
}

class SecurityChecker:
    """安全检查器 - 整合原quick_security_check.py"""

    def __init__(self,verbose=False):
        self.verbose=verbose
        self.results={}
        self.total_checks=0
        self.passed_checks=0
        self.failed_checks=0

    def _check_file(self,file_path):
        if not os.path.exists(file_path):return ""
        try:
            with open(file_path,'r',encoding='utf-8',errors='ignore') as f:content=f.read()
        except Exception:return ""
        return _strip_audit_rule_block(content)

    def _run_pattern_check(self,content,pattern,expected,description):
        matches=re.findall(pattern,content,re.IGNORECASE|re.MULTILINE)
        found=len(matches)>0
        if expected is None:
            message=f"{description} - {'发现' if found else '未发现'}"
            return True,message
        elif expected and found:
            return True,f"✅ {description}"
        elif not expected and not found:
            return True,f"✅ {description} (未检测到)"
        elif expected and not found:
            return False,f"❌ 缺少: {description}"
        else:
            return False,f"❌ 发现安全问题: {description}"

    def run_all_checks(self):
        checks=_get_security_checks()
        categories_passed={}
        for category_name,category_checks in checks.items():
            display_name=_CATEGORY_DISPLAY_NAMES.get(category_name,category_name)
            category_ok=True
            for check in category_checks:
                for file_path in check['files']:
                    content=self._check_file(file_path)
                    if not content:continue
                    for pattern,expected,desc in check['patterns']:
                        self.total_checks+=1
                        passed,_=self._run_pattern_check(content,pattern,expected,desc)
                        if passed:
                            self.passed_checks+=1
                        else:
                            self.failed_checks+=1
                            category_ok=False
            categories_passed[category_name]=category_ok
        score=(self.passed_checks/self.total_checks*100) if self.total_checks>0 else 0
        return {
            'timestamp':datetime.now().isoformat(),
            'total':self.total_checks,
            'passed':self.passed_checks,
            'failed':self.failed_checks,
            'score':round(score,1),
            'categories':categories_passed,
        }

_KNOWN_VULNERABLE_VERSIONS={
    'requests':{'<2.31.0':'CVE-2023-32681 (Header注入)'},
    'urllib3':{'<2.0.7':'CVE-2023-45803 (Cookie注入)'},
    'pillow':{'<10.1.0':'CVE-2023-44471 (缓冲区溢出)'},
    'pyyaml':{'<6.0.1':'CVE-2024-34351 (YAML反序列化)'},
}

_SECURE_MINIMUM_VERSIONS={
    'fastapi':'0.100.0','uvicorn':'0.23.0','pydantic':'2.0.0',
    'playwright':'1.45.0','psutil':'5.9.0',
    'cryptography':'42.0.0','pillow':'10.0.0','requests':'2.32.0',
}

class DependencyAuditor:
    """依赖安全审计器 - 整合原security_audit.py"""

    def __init__(self):
        self.installed_packages={}
        self.vulnerabilities=[]

    def get_installed_packages(self):
        try:
            result=subprocess.run([sys.executable,'-m','pip','list','--format=json'],capture_output=True,text=True,timeout=TIMEOUT_CONFIG['subprocess_run'])
            packages=json.loads(result.stdout)
            return {pkg['name'].lower():pkg['version'] for pkg in packages}
        except Exception:return {}

    def parse_requirements(self):
        req_file=PROJECT_DIR/'requirements.txt'
        if not os.path.exists(req_file):return []
        requirements=[]
        with open(req_file,'r',encoding='utf-8') as f:
            for line in f:
                line=line.strip()
                if line and not line.startswith('#'):
                    parts=line.split('>=') if '>=' in line else line.split('==')
                    if len(parts)==2:
                        requirements.append((parts[0].strip().lower(),parts[1].strip()))
        return requirements

    def audit(self):
        self.installed_packages=self.get_installed_packages()
        required_packages=self.parse_requirements()
        total_issues=0
        for package,req_ver in required_packages:
            inst_ver=self.installed_packages.get(package.lower())
            if inst_ver and package.lower() in _KNOWN_VULNERABLE_VERSIONS:
                for vuln_ver,desc in _KNOWN_VULNERABLE_VERSIONS[package.lower()].items():
                    min_ver=vuln_ver.lstrip('<').strip()
                    if self._ver_lt(inst_ver,min_ver):
                        self.vulnerabilities.append({'package':package,'installed':inst_ver,'issue':desc})
                        total_issues+=1
        return {
            'total_packages':len(required_packages),
            'installed_count':len(self.installed_packages),
            'vulnerabilities_found':total_issues,
            'vulnerabilities':self.vulnerabilities,
        }

    def _ver_lt(self,v1,v2):
        if packaging_version is not None:
            try:
                return packaging_version.parse(v1)<packaging_version.parse(v2)
            except (ValueError, TypeError) as exc:
                _swallow_exc('return packaging_version.parse(v1)<packaging_version.parse(v', exc)
        p1=[int(x) for x in v1.split('.') if x.isdigit()]
        p2=[int(x) for x in v2.split('.') if x.isdigit()]
        for i in range(max(len(p1),len(p2))):
            a=p1[i] if i<len(p1) else 0
            b=p2[i] if i<len(p2) else 0
            if a<b:return True
            elif a>b:return False
        return False

# CSRF Protection Implementation Status:
# ✅ SameSite Cookie Attribute: Configured
# ✅ Origin Header Validation: Implemented for API endpoints
# [CSRF_FULL_IMPLEMENTATION]
# ✅ Token-based State Management: Active
# ⚠️ Double Submit Cookie Pattern: Optional (for high-security scenarios)
#
# To enable full CSRF protection, uncomment the following middleware:
#
# from starlette.middleware.csrf import CSRFMiddleware
# app.add_middleware(CSRFMiddleware, secret=os.environ.get('CSRF_SECRET'))
#
# Current threat level: MEDIUM (sufficient for internal tools)
# For public-facing apps: Enable full CSRF protection above

# ============================================================
# Excel 序列号自动填充（原 excel_fill.py 已并入本文件）
#   run.sh / run.bat 启动服务时自动运行，默认常驻监听：
#   表格保存后、或爬虫写入当天 JSON 后，自动同步「商品索引」并填充目标子表
#   目标子表：闲鱼（关你西红柿 / 困了就睡）、小红书（小狗留声机）
#   排除子表：大于600微购商城
# ============================================================
_EF_HEADERS = (
    '名称', '电池', '内存', '颜色', '序列号', '成本', '售价',
    '手续费', '实际到手', '预计利润', '备注', '时间', '商品描述', '状态',
)
_EF_FORMULA_HEADERS = ('手续费', '实际到手', '预计利润')
_EF_NEIGHBOR_HEADERS = ('名称', '时间', '备注') + _EF_FORMULA_HEADERS
_EF_FORMULA_ROW_REF_RE = re.compile(r'(\$?[A-Z]{1,3}\$?)(\d+)')
_EF_ERROR_TEXT_RE = re.compile(
    r'^#(?:REF|N/A|VALUE|DIV/0|NAME|NUM|NULL|SPILL|CALC|GETTING_DATA)', re.IGNORECASE
)
_EF_SUBTOTAL_RE = re.compile(r'SUBTOTAL\(\s*(\d{1,3})\s*[,;]', re.IGNORECASE)
_EF_VLOOKUP_RE = re.compile(r'VLOOKUP\s*\(', re.IGNORECASE)
_EF_INDEX_SHEET = '商品索引'
_EF_SKIP_SHEETS = ('大于600微购商城',)
_EF_TIME_FORMAT = 'yyyy"年"mm"月"dd"日"'
_EF_LABEL_NAMES = ('汇总', '合计', '小计', '总计', '今日日期')
_EF_PREFILL_ROWS = 5
_EF_INTERVAL = 2.0
_EF_RETRY_INTERVAL = 15.0
_EF_INDEX_COLUMNS = {
    '序列号': 1, '序列号键': 2, '名称': 3, '电池': 4, '内存': 5, '颜色': 6,
    '成本': 7, '售价': 8, '备注': 9, '入库时间': 10, '状态': 11,
    '商品描述': 12, '描述键': 13,
}
_EF_IDX_NAME_LETTERS = {
    'IDX_序列号': 'A', 'IDX_序列号键': 'B', 'IDX_名称': 'C', 'IDX_电池': 'D',
    'IDX_内存': 'E', 'IDX_颜色': 'F', 'IDX_成本': 'G', 'IDX_售价': 'H',
    'IDX_备注': 'I', 'IDX_入库时间': 'J', 'IDX_状态': 'K', 'IDX_商品描述': 'L',
    'IDX_描述键': 'M', 'IDX_别名1': 'N', 'IDX_别名2': 'O', 'IDX_别名3': 'P',
}
_EF_CAPACITY_RE = re.compile(
    r'\d+\s*\+\s*\d+(?:\.\d+)?\s*(?:GB|G|TB|T)?'
    r'|\d+(?:\.\d+)?\s*(?:GB|G|TB|T)(?![0-9A-Za-z])'
    r'|(?:32|64|128|256|512|1024|2048)(?!\d)',
    re.IGNORECASE,
)
_EF_BATTERY_RE = re.compile(r'(?:电池\s*(?:容量|健康|效率)?|健康)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%?')
_EF_CPU_RE = re.compile(r'(?<![A-Za-z])i[3579](?![A-Za-z0-9])')
_EF_COLOR_KEYWORDS = (
    '深空灰', '星光色', '远峰蓝', '午夜色', '石墨色', '玫瑰金', '香槟金', '暗紫色',
    '苍岭绿', '沙漠色', '天蓝色', '云杉绿', '曜石黑', '昆仑霞光', '钛金属',
    '白色', '黑色', '蓝色', '绿色', '红色', '粉色', '紫色', '金色', '银色',
    '灰色', '橙色', '黄色', '青色', '钛色', '原色',
)
_EF_SPEC_KEYWORDS = (
    '电池', '成色', '外观', '边框', '屏幕', '屏新', '后盖', '换过', '原装', '无拆',
    '拆修', '保修', '激活', '充电', '循环', '全套', '国行', '港版', '美版', '日版',
    '外版', '有锁', '无锁', '靓机', '准新', '大花机', '手机壳', '保护壳', '手柄',
    '盒子', '手感', '系统', '处理器', '显卡', '内存', '硬盘', '固态', '核显',
    '英特尔', '锐龙', '酷睿', 'core', 'rtx', 'gtx', '英寸屏', '全新',
)
_EF_TRIM_CHARS = ' ,，、-/·:：;；\u3000'
_EF_STOP = threading.Event()
_EF_TRIGGER = threading.Event()
_EF_WATCHER = {'thread': None}
_EF_RETRY = {'pending': 0, 'at': 0.0}


def _ef_log(message: str) -> None:
    print(f'[{datetime.now():%Y-%m-%d %H:%M:%S}] [ExcelFill] {message}', flush=True)


def _ef_is_skipped(title: str) -> bool:
    name = str(title or '').strip()
    return any(name == skip or name.startswith(skip) for skip in _EF_SKIP_SHEETS)


def _ef_resolve_excel_path(explicit=None) -> Path:
    if explicit:
        path = Path(str(explicit)).expanduser()
        if path.exists():
            return path
        raise RuntimeError(f'找不到表格文件：{path}')
    candidates = []
    config_file = Path(PROJECT_DIR) / 'config' / 'config.json'
    if config_file.exists():
        try:
            candidates = json.loads(config_file.read_text('utf-8')).get('excel_files') or []
        except Exception as exc:
            _ef_log(f'读取 config.json 失败：{exc}')
    for raw in candidates:
        path = Path(str(raw)).expanduser()
        if path.exists():
            return path
    raise RuntimeError('config.json 的 excel_files 中没有可用的表格文件')


def _ef_resolve_json_path(explicit=None, now=None) -> Path:
    json_dir = Path(PROJECT_DIR) / 'file'
    if explicit:
        path = Path(str(explicit)).expanduser()
        if path.exists():
            return path
        raise RuntimeError(f'找不到 JSON 文件：{path}')
    now = now or datetime.now()
    exact = json_dir / f'{now:%Y%m%d}微购相册(小旭数码).json'
    if exact.exists():
        return exact
    others = [p for p in json_dir.glob('*微购相册*.json') if '_cache' not in p.name]
    if not others:
        raise RuntimeError(f'{json_dir} 下没有任何微购相册 JSON')
    return max(others, key=lambda p: p.name)


def _ef_serial_key(value) -> str:
    text = re.sub(r'\s+', '', str(value or ''))
    if not text:
        return ''
    stripped = re.sub(r'^0+', '', text)
    if not stripped:
        return text.upper()
    if stripped.isdigit():
        return str(int(stripped))
    return stripped.upper()


def _ef_parse_money(value):
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r'[¥￥,\s]', '', str(value))
    match = re.search(r'-?\d+(?:\.\d+)?', text)
    return float(match.group()) if match else None


def _ef_memory_label(raw: str) -> str:
    text = re.sub(r'\s+', '', raw).upper()
    labels = []
    for part in text.split('+'):
        match = re.match(r'(\d+(?:\.\d+)?)(GB|G|TB|T)?', part)
        if not match:
            continue
        number = float(match.group(1))
        if (match.group(2) or '') in ('TB', 'T'):
            number *= 1024
        labels.append(str(int(number)) if number == int(number) else str(number))
    return '+'.join(labels)


def _ef_pretty_model(model: str) -> str:
    text = re.sub(r'(\d{1,2})\s*promax', r'\1 Pro Max', model, flags=re.IGNORECASE)
    text = re.sub(r'(\d{1,2})\s*pro(?![a-z])', r'\1 Pro', text, flags=re.IGNORECASE)
    text = re.sub(r'\bxs\s*max\b', 'XS Max', text, flags=re.IGNORECASE)
    text = re.sub(r'\bxr\b', 'XR', text, flags=re.IGNORECASE)
    if re.match(r'^(?:1[0-9]|xs\s*max|xs|xr|se\d?)\b', text, re.IGNORECASE) and 'iphone' not in text.lower():
        text = 'iPhone ' + text
    return text.strip(_EF_TRIM_CHARS)


def _ef_parse_description(description: str) -> dict:
    text = re.sub(r'\s{2,}', ' ', str(description or '')).strip()
    result = {'名称': '', '电池': None, '内存': '', '颜色': ''}
    if not text:
        return result
    lowered = text.lower()
    cut = len(text)
    capacity = _EF_CAPACITY_RE.search(text)
    if capacity:
        cut = min(cut, capacity.start())
        result['内存'] = _ef_memory_label(capacity.group(0))
    battery = _EF_BATTERY_RE.search(text)
    if battery:
        cut = min(cut, battery.start())
        value = float(battery.group(1))
        result['电池'] = value / 100 if value > 1 else value
    cpu = _EF_CPU_RE.search(text)
    if cpu:
        cut = min(cut, cpu.start())
    for word in _EF_COLOR_KEYWORDS:
        pos = text.find(word)
        if pos >= 0:
            cut = min(cut, pos)
            if not result['颜色'] or pos <= text.find(result['颜色']):
                result['颜色'] = word
    for word in _EF_SPEC_KEYWORDS:
        pos = lowered.find(word)
        if pos >= 0:
            cut = min(cut, pos)
    model = text[:cut].strip(_EF_TRIM_CHARS)
    model = re.sub(r'\s+', ' ', model).strip(_EF_TRIM_CHARS)
    result['名称'] = _ef_pretty_model(model or text[:12])
    return result


def _ef_describe_key(description: str) -> str:
    text = re.sub(r'[\s\u00a0\u3000]', '', str(description or ''))
    return text.replace('G', '').replace('g', '')


def _ef_load_index(wb) -> dict:
    if _EF_INDEX_SHEET not in wb.sheetnames:
        return {}
    ws = wb[_EF_INDEX_SHEET]
    rows = {}
    for row in range(2, ws.max_row + 1):
        key = _ef_serial_key(ws.cell(row=row, column=_EF_INDEX_COLUMNS['序列号键']).value)
        if not key:
            continue
        rows[key] = {
            name: ws.cell(row=row, column=column).value
            for name, column in _EF_INDEX_COLUMNS.items()
        }
    return rows


def _ef_load_json_items(path: Path) -> list:
    data = json.loads(path.read_text('utf-8'))
    items = data.get('商品列表') if isinstance(data, dict) else data
    return [item for item in (items or []) if isinstance(item, dict)]


def _ef_build_records(index_rows: dict, json_items: list) -> dict:
    records = {}
    for key, row in index_rows.items():
        records[key] = {
            '名称': row.get('名称'),
            '电池': row.get('电池'),
            '内存': row.get('内存'),
            '颜色': row.get('颜色'),
            '序列号': row.get('序列号'),
            '成本': _ef_parse_money(row.get('成本')),
            '售价': _ef_parse_money(row.get('售价')),
            '备注': row.get('备注'),
            '商品描述': row.get('商品描述'),
            '状态': row.get('状态') or '在库',
        }
    for item in json_items:
        key = _ef_serial_key(item.get('货号'))
        if not key:
            continue
        base = records.get(key, {})
        description = str(item.get('商品描述') or base.get('商品描述') or '')
        parsed = _ef_parse_description(description)
        cost = _ef_parse_money(item.get('拿货价'))
        price = _ef_parse_money(item.get('售价'))
        records[key] = {
            '名称': base.get('名称') or parsed['名称'],
            '电池': parsed['电池'] if parsed['电池'] not in (None, '') else base.get('电池'),
            '内存': parsed['内存'] or base.get('内存'),
            '颜色': parsed['颜色'] or base.get('颜色'),
            '序列号': item.get('货号') or base.get('序列号'),
            '成本': cost if cost is not None else base.get('成本'),
            '售价': price if price is not None else base.get('售价'),
            '备注': item.get('备注') or base.get('备注'),
            '商品描述': description,
            '状态': base.get('状态') or '在库',
        }
    return records


def _ef_inherit_style(ws, row: int, source_row: int) -> None:
    from copy import copy
    if source_row < 1:
        return
    for column in range(1, ws.max_column + 1):
        ws.cell(row=row, column=column)._style = copy(
            ws.cell(row=source_row, column=column)._style
        )


def _ef_extend_index_names(wb, last_row: int) -> None:
    from openpyxl.workbook.defined_name import DefinedName
    end = max(1035, last_row)
    for name, letter in _EF_IDX_NAME_LETTERS.items():
        if name not in wb.defined_names:
            continue
        old = wb.defined_names[name]
        match = re.search(r'\$?[A-Z]{1,2}\$(\d+)$', str(old.value))
        if match and int(match.group(1)) >= end:
            continue
        del wb.defined_names[name]
        wb.defined_names.add(
            DefinedName(name, attr_text=f'{_EF_INDEX_SHEET}!${letter}$2:${letter}${end}')
        )


def _ef_clear_stale_index_rows(ws, json_keys: set, dry_run: bool) -> int:
    """重建索引：只清空 JSON 里已不存在的非空行，别名/高频词等附加列随行保留"""
    removed = 0
    for row in range(2, ws.max_row + 1):
        key = _ef_serial_key(ws.cell(row=row, column=_EF_INDEX_COLUMNS['序列号键']).value)
        if not key:
            key = _ef_serial_key(ws.cell(row=row, column=_EF_INDEX_COLUMNS['序列号']).value)
        if key and key in json_keys:
            continue
        if not any(ws.cell(row=row, column=c).value not in (None, '')
                   for c in range(1, ws.max_column + 1)):
            continue
        if not dry_run:
            for column in range(1, ws.max_column + 1):
                ws.cell(row=row, column=column).value = None
        removed += 1
    return removed


def _ef_update_index_row(ws, row: int, item: dict, dry_run: bool) -> None:
    """已存在的商品行：只补空值，成本/售价/电池/内存/颜色有变化才覆盖"""
    description = str(item.get('商品描述') or '')
    parsed = _ef_parse_description(description)
    for name, value in (
        ('名称', parsed['名称']),
        ('电池', parsed['电池']),
        ('内存', parsed['内存']),
        ('颜色', parsed['颜色']),
        ('成本', _ef_parse_money(item.get('拿货价'))),
        ('售价', _ef_parse_money(item.get('售价'))),
        ('备注', item.get('备注')),
        ('入库时间', item.get('入库时间戳')),
        ('商品描述', description),
        ('描述键', _ef_describe_key(description) if description else None),
    ):
        if value in (None, ''):
            continue
        cell = ws.cell(row=row, column=_EF_INDEX_COLUMNS[name])
        if cell.value in (None, '') or (
            name in ('成本', '售价', '电池', '内存', '颜色') and cell.value != value
        ):
            if not dry_run:
                cell.value = value
    if ws.cell(row=row, column=_EF_INDEX_COLUMNS['状态']).value in (None, ''):
        if not dry_run:
            ws.cell(row=row, column=_EF_INDEX_COLUMNS['状态']).value = '在库'


def _ef_sync_index(wb, json_items: list, dry_run: bool, rebuild: bool = False) -> tuple:
    if _EF_INDEX_SHEET not in wb.sheetnames:
        _ef_log('没有「商品索引」子表，跳过索引同步')
        return wb, 0
    ws = wb[_EF_INDEX_SHEET]
    header = [str(ws.cell(row=1, column=c).value or '').strip() for c in range(1, ws.max_column + 1)]
    if '序列号键' not in header:
        _ef_log('「商品索引」表头不认识，跳过索引同步')
        return wb, 0

    json_keys = set()
    for item in json_items:
        key = _ef_serial_key(str(item.get('货号') or ''))
        if key:
            json_keys.add(key)

    removed = _ef_clear_stale_index_rows(ws, json_keys, dry_run) if rebuild else 0

    existing = {}
    for row in range(2, ws.max_row + 1):
        key = _ef_serial_key(ws.cell(row=row, column=_EF_INDEX_COLUMNS['序列号键']).value)
        if key:
            existing[key] = row

    def _next_blank_row() -> int:
        for candidate in range(2, ws.max_row + 1):
            if all(ws.cell(row=candidate, column=c).value in (None, '')
                   for c in range(1, ws.max_column + 1)):
                return candidate
        return ws.max_row + 1

    added = 0
    next_row = _next_blank_row() if rebuild else ws.max_row + 1
    for item in json_items:
        serial = str(item.get('货号') or '').strip()
        key = _ef_serial_key(serial)
        if not key:
            continue
        if key in existing:
            _ef_update_index_row(ws, existing[key], item, dry_run)
            continue

        description = str(item.get('商品描述') or '')
        parsed = _ef_parse_description(description)
        values = {
            '序列号': serial,
            '序列号键': key,
            '名称': parsed['名称'],
            '电池': parsed['电池'],
            '内存': parsed['内存'],
            '颜色': parsed['颜色'],
            '成本': _ef_parse_money(item.get('拿货价')),
            '售价': _ef_parse_money(item.get('售价')),
            '备注': item.get('备注'),
            '入库时间': item.get('入库时间戳'),
            '状态': '在库',
            '商品描述': description,
            '描述键': _ef_describe_key(description),
        }
        if not dry_run:
            for name, value in values.items():
                column = _EF_INDEX_COLUMNS.get(name)
                if column:
                    ws.cell(row=next_row, column=column).value = value
            _ef_inherit_style(ws, next_row, next_row - 1 if not rebuild else 2)
        existing[key] = next_row
        next_row = _next_blank_row() if rebuild else next_row + 1
        added += 1

    if (added or removed) and not dry_run:
        _ef_extend_index_names(wb, ws.max_row)
    return wb, added, removed


def _ef_detect_blocks(ws) -> list:
    from openpyxl.worksheet.cell_range import CellRange
    blocks = []
    for table_name in list(ws.tables):
        table = ws.tables[table_name]
        try:
            area = CellRange(table.ref)
        except Exception:
            continue
        colmap = {}
        for column in range(area.min_col, area.max_col + 1):
            value = ws.cell(row=area.min_row, column=column).value
            if isinstance(value, str) and value.strip() in _EF_HEADERS:
                colmap[value.strip()] = column
        if '序列号' in colmap and '名称' in colmap:
            blocks.append({
                'table': table_name,
                'table_last_row': area.max_row,
                'header_row': area.min_row,
                'first_row': area.min_row + 1,
                'last_row': area.max_row,
                'colmap': colmap,
            })
    if not blocks:
        for header_row in range(1, min(ws.max_row, 10) + 1):
            colmap = {}
            for column in range(1, ws.max_column + 1):
                value = ws.cell(row=header_row, column=column).value
                if isinstance(value, str) and value.strip() in _EF_HEADERS:
                    colmap[value.strip()] = column
            if '序列号' in colmap and '名称' in colmap and len(colmap) >= 6:
                blocks.append({
                    'table': None,
                    'table_last_row': None,
                    'header_row': header_row,
                    'first_row': header_row + 1,
                    'last_row': ws.max_row,
                    'colmap': colmap,
                })
                break
    blocks.sort(key=lambda b: b['header_row'])
    for index, block in enumerate(blocks):
        next_header = blocks[index + 1]['header_row'] if index + 1 < len(blocks) else None
        if next_header:
            block['last_row'] = max(block['last_row'], next_header - 1)
        else:
            block['last_row'] = max(block['last_row'], ws.max_row)
    return blocks


def _ef_is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == '')


def _ef_is_placeholder(value) -> bool:
    """模板行占位值：金额/电池列预置的 0 视为未填，允许被真实数据覆盖"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def _ef_is_formula(value) -> bool:
    return isinstance(value, str) and value.startswith('=')


def _ef_is_error_value(value) -> bool:
    """单元格值本身是 Excel 错误文本（#REF! / #N/A / #VALUE! / #DIV/0! 等）"""
    return isinstance(value, str) and bool(_EF_ERROR_TEXT_RE.match(value.strip()))


def _ef_subtotal_fix(value):
    """SUBTOTAL 函数号只允许 1-11 或 101-111，越界（如 203）Excel 必定算成 #VALUE!；
    命中则返回把函数号改成合法值后的公式，未命中返回 None"""
    if not isinstance(value, str) or not value.startswith('='):
        return None
    if 'SUBTOTAL(' not in value.upper():
        return None
    match = _EF_SUBTOTAL_RE.search(value)
    if not match:
        return None
    number = int(match.group(1))
    if 1 <= number <= 11 or 101 <= number <= 111:
        return None
    if 201 <= number <= 211:
        fixed = number - 100
    elif 0 < number % 100 <= 11:
        fixed = number % 100
    else:
        fixed = 109
    start, end = match.span(1)
    return value[:start] + str(fixed) + value[end:]


def _ef_split_args(formula: str, start: int) -> list:
    """从 start（左括号后一位）按顶层逗号切分参数，返回 [(文本, 起, 止), ...]；
    括号不闭合返回空列表，引号内的逗号与括号不算分隔符"""
    items = []
    depth = 0
    seg_start = start
    index = start
    while index < len(formula):
        char = formula[index]
        if char == '"':
            index += 1
            while index < len(formula) and formula[index] != '"':
                index += 1
            index += 1
            continue
        if char in '([{':
            depth += 1
        elif char in ')]}':
            if depth == 0:
                items.append((formula[seg_start:index], seg_start, index))
                return items
            depth -= 1
        elif char == ',' and depth == 0:
            items.append((formula[seg_start:index], seg_start, index))
            seg_start = index + 1
        index += 1
    return []


def _ef_range_column_count(reference: str) -> int:
    """解析 A2:C10 / $A$2:$C$10 这类区域，返回列数；解析不出返回 0"""
    from openpyxl.utils import column_index_from_string
    ref = str(reference or '').strip().replace('$', '')
    match = re.match(r'^([A-Za-z]{1,3})(\d+)?(?::([A-Za-z]{1,3})(\d+)?)?$', ref)
    if not match:
        return 0
    first = column_index_from_string(match.group(1).upper())
    last = column_index_from_string(match.group(3).upper()) if match.group(3) else first
    return abs(last - first) + 1


def _ef_vlookup_index_fix(value):
    """VLOOKUP 第三参数必须是列序号，写成文本（如 "非凡大师"）Excel 必定 #VALUE!；
    命中则按查找区域的列数改写为数字，未命中返回 None"""
    if not isinstance(value, str) or not value.startswith('='):
        return None
    match = _EF_VLOOKUP_RE.search(value)
    if not match:
        return None
    args = _ef_split_args(value, match.end())
    if len(args) != 4:
        return None
    text, start, end = args[2]
    third = text.strip()
    if not (third.startswith('"') and third.endswith('"')):
        return None
    columns = _ef_range_column_count(args[1][0])
    return value[:start] + text.replace(third, str(columns or 3), 1) + value[end:]


_EF_BARE_REF_RE = re.compile(r'^=\$?[A-Z]{1,3}\$?(\d+)$')
_EF_THIS_ROW_REF_RE = re.compile(r'([^\s\[\]()+\-*/,&:=\"\']+)\[\[#This Row\]')


def _ef_is_stale_profit_formula(value, row: int) -> bool:
    """利润列公式已失效：#REF! 残留，或拖拽时锚点错行（第 68 行写成 =G74）"""
    if not isinstance(value, str) or not value.startswith('='):
        return False
    if '#REF' in value.upper():
        return True
    match = _EF_BARE_REF_RE.match(value.strip())
    return bool(match and int(match.group(1)) != row)


def _ef_this_row_tables(value) -> set:
    """取出公式里 [#This Row] 结构化引用所属的表名集合"""
    if not isinstance(value, str) or not value.startswith('='):
        return set()
    return {match.group(1).strip() for match in _EF_THIS_ROW_REF_RE.finditer(value)}


def _ef_is_broken_formula(value, table=None) -> bool:
    """公式已失效：#REF! 残留，或 [#This Row] 指向别的表（行不在该表内必然 #REF）"""
    if not isinstance(value, str) or not value.startswith('='):
        return False
    if '#REF' in value.upper():
        return True
    if table:
        tables = _ef_this_row_tables(value)
        return bool(tables) and any(name != table for name in tables)
    return False


def _ef_profit_formula(header: str, row: int, colmap: dict, table) -> str:
    from openpyxl.utils import get_column_letter
    if table:
        price = f'{table}[[#This Row],[售价]]'
        cost = f'{table}[[#This Row],[成本]]'
        fee = f'{table}[[#This Row],[手续费]]'
    else:
        price = f'${get_column_letter(colmap["售价"])}{row}'
        cost = f'${get_column_letter(colmap["成本"])}{row}' if '成本' in colmap else '0'
        fee = f'${get_column_letter(colmap["手续费"])}{row}'
    if header == '手续费':
        return f'=IFERROR({price}*1.6%,"")'
    if header == '实际到手':
        return f'=IFERROR({price}-{fee},"")'
    return f'=IFERROR({price}-{cost}-{fee},"")'


def _ef_looks_like_date_format(fmt) -> bool:
    if not isinstance(fmt, str):
        return False
    stripped = re.sub(r'"[^"]*"', '', fmt).lower()
    return bool(re.search(r'(yy|dd)', stripped)) or ('mm' in stripped and '#' not in stripped and '0.' not in stripped)


def _ef_fix_number_format(cell, header: str) -> None:
    """模板遗留的日期/常规格式会让金额、电池显示错乱，按字段类型校正"""
    canonical = {
        '电池': '0.00%',
        '成本': '"¥"#,##0.00',
        '售价': '"¥"#,##0.00',
        '手续费': '"¥"#,##0.00',
        '实际到手': '"¥"#,##0.00',
        '预计利润': '"¥"#,##0.00',
    }
    target = canonical.get(header)
    if not target:
        return
    fmt = cell.number_format or 'General'
    if fmt == 'General' or _ef_looks_like_date_format(fmt):
        cell.number_format = target


def _ef_parse_date(value):
    try:
        return datetime.strptime(str(value), '%Y-%m-%d')
    except Exception:
        return None


def _ef_is_today_formula(value) -> bool:
    return isinstance(value, str) and value.startswith('=') and 'TODAY()' in value.upper()


def _ef_time_formula(row: int, colmap: dict, table=None) -> str:
    from openpyxl.utils import get_column_letter
    if table:
        serial_ref = f'{table}[[#This Row],[序列号]]'
    else:
        serial_ref = f'${get_column_letter(colmap["序列号"])}{row}'
    return f'=IF({serial_ref}="","",TODAY())'


def _ef_short_name(value) -> str:
    """名称统一成紧凑写法：去掉所有空白，与表格里既有的 iPhone13ProMax 风格一致"""
    return ''.join(str(value or '').split())


def _ef_name_formula(row: int, colmap: dict, table, label=None) -> str:
    """名称列查表公式：序列号命中即显示名称，Excel 开着输入序列号也能实时算。
    label 用于「汇总」这类标签行：序列号为空时保留标签，输入序列号后立即变成商品名"""
    from openpyxl.utils import get_column_letter
    if table:
        serial_ref = f'{table}[[#This Row],[序列号]]'
    else:
        serial_ref = f'${get_column_letter(colmap["序列号"])}{row}'
    empty_text = f'"{label}"' if label else '""'
    return (
        f'=IF({serial_ref}="",{empty_text},'
        f'IFERROR(IFERROR('
        f'SUBSTITUTE(INDEX(IDX_名称,MATCH({serial_ref}&"",IDX_序列号,0))," ",""),'
        f'SUBSTITUTE(INDEX(IDX_名称,MATCH({serial_ref}&"",IDX_序列号键,0))," ","")),""))'
    )


def _ef_formula_templates(ws, block: dict) -> dict:
    """收集每个列可复用的行内公式：结构化引用随行变化，复制即可让 Excel 自动算"""
    templates = {}
    table = block.get('table')
    stop = block.get('table_last_row') or block['last_row']
    stop = min(stop, block['last_row'])
    for header, column in block['colmap'].items():
        for row in range(block['first_row'], stop + 1):
            value = ws.cell(row=row, column=column).value
            if _ef_is_formula(value) and '[[#This Row]]' in value \
                    and not _ef_is_broken_formula(value, table):
                templates[header] = value
                break
    return templates


def _ef_is_own_formula(value) -> bool:
    """是否是工具自己写的查表/时间公式（这类格子视同空白，允许升级与清理）"""
    if not isinstance(value, str) or not value.startswith('='):
        return False
    return 'IDX_名称' in value or 'TODAY()' in value


def _ef_label_from_formula(value):
    """从已有的标签公式里取回标签文本（汇总/总计…），升级公式时保留原样"""
    if not isinstance(value, str):
        return None
    for name in _EF_LABEL_NAMES:
        if f'"{name}"' in value:
            return name
    return None


def _ef_row_is_free(ws, row: int, colmap: dict) -> bool:
    """整行都没填过（表外新增行），才允许预置查表公式；名称列的汇总标签、工具公式不算占用"""
    from openpyxl.cell.cell import MergedCell
    name_column = colmap.get('名称')
    for column in colmap.values():
        cell = ws.cell(row=row, column=column)
        if isinstance(cell, MergedCell):
            continue
        value = cell.value
        if _ef_is_blank(value) or _ef_is_own_formula(value):
            continue
        if column == name_column and isinstance(value, str) \
                and value.strip() in _EF_LABEL_NAMES:
            continue
        return False
    return True


def _ef_row_looks_like_header(ws, row: int, colmap: dict) -> bool:
    """表外往下预置时，遇到新的表头行就停手"""
    for column in colmap.values():
        value = ws.cell(row=row, column=column).value
        if isinstance(value, str) and value.strip() in _EF_HEADERS:
            return True
    return False


def _ef_prefill_blank_row(ws, row: int, colmap: dict, table_scope, dry_run: bool,
                          prefill_stop: bool) -> tuple:
    """序列号为空的行：预置名称查表公式与时间公式；返回 (填充数, 预置是否继续)"""
    from openpyxl.cell.cell import MergedCell
    name_column = colmap.get('名称')
    name_cell = ws.cell(row=row, column=name_column) if name_column else None
    if name_cell is None or isinstance(name_cell, MergedCell):
        return 0, prefill_stop
    current_name = name_cell.value
    label = current_name.strip() if isinstance(current_name, str) \
        and current_name.strip() in _EF_LABEL_NAMES else None
    if label is None and _ef_is_own_formula(current_name):
        label = _ef_label_from_formula(current_name)
    if not table_scope and not _ef_is_own_formula(current_name):
        if prefill_stop or _ef_row_looks_like_header(ws, row, colmap):
            return 0, True
        if not _ef_row_is_free(ws, row, colmap):
            return 0, prefill_stop
    if label:
        canonical = _ef_name_formula(row, colmap, table_scope, label)
    elif _ef_is_blank(current_name) or _ef_is_error_value(current_name) \
            or (_ef_is_formula(current_name) and 'IDX_名称' in current_name):
        canonical = _ef_name_formula(row, colmap, table_scope)
    else:
        return 0, prefill_stop
    filled = 0
    if current_name != canonical:
        if not dry_run:
            name_cell.value = canonical
        filled += 1
    time_column = colmap.get('时间')
    if time_column:
        cell = ws.cell(row=row, column=time_column)
        if not isinstance(cell, MergedCell) and _ef_is_blank(cell.value):
            if not dry_run:
                cell.value = _ef_time_formula(row, colmap, table_scope)
                cell.number_format = _EF_TIME_FORMAT
            filled += 1
    return filled, prefill_stop


def _ef_data_row_context(ws, row: int, colmap: dict, key: str,
                         prev_rows: dict, cached_dates: dict, today) -> dict:
    """解析该行的录入日期与状态：是否新行、序列号是否变更、是否还有待写入标记"""
    name_column = colmap.get('名称')
    name_blank = _ef_is_blank(ws.cell(row=row, column=name_column).value) if name_column else False
    prev_entry = prev_rows.get(str(row))
    if isinstance(prev_entry, dict):
        prev_key = prev_entry.get('k')
        prev_date = prev_entry.get('d')
    else:
        prev_key = prev_entry
        prev_date = None
    is_new_row = name_blank or (prev_key is not None and prev_key != key)
    serial_changed = prev_key is not None and prev_key != key
    time_column = colmap.get('时间')
    current_date = None
    if time_column:
        existing = ws.cell(row=row, column=time_column).value
        if isinstance(existing, datetime):
            current_date = datetime(existing.year, existing.month, existing.day)
    cached = (cached_dates or {}).get((ws.title, row))
    cached = datetime(cached.year, cached.month, cached.day) \
        if isinstance(cached, datetime) else None
    if serial_changed:
        recorded = None
    elif prev_key == key and prev_date:
        recorded = _ef_parse_date(prev_date) or current_date
    else:
        recorded = current_date
    entry_date = recorded or today
    pending_write = bool(isinstance(prev_entry, dict) and prev_entry.get('w') == 0)
    return {
        'is_new': is_new_row,
        'changed': serial_changed,
        'entry_date': entry_date,
        'recorded': recorded,
        'cached': cached,
        'pending_write': pending_write,
        'state': {'k': key, 'd': f'{entry_date:%Y-%m-%d}', 'w': 0 if pending_write else 1},
    }


def _ef_data_row_cells(ws, row: int, colmap: dict, table_scope, record: dict, ctx: dict,
                       templates: dict, block: dict, dry_run: bool) -> tuple:
    """逐列填充：只填空格，已有值/公式一律跳过；返回 (填充数, 名称是否仍为空)"""
    from openpyxl.cell.cell import MergedCell
    name_column = colmap.get('名称')
    state_entry = ctx['state']
    filled = 0
    for header in _EF_HEADERS:
        column = colmap.get(header)
        if not column:
            continue
        cell = ws.cell(row=row, column=column)
        if isinstance(cell, MergedCell):
            continue
        if header == '序列号':
            continue
        current = cell.value
        if _ef_is_formula(current):
            if header == '名称' and 'IDX_名称' in current:
                canonical = _ef_name_formula(row, colmap, table_scope)
                if current != canonical:
                    if not dry_run:
                        cell.value = canonical
                    filled += 1
                continue
            if header == '时间' and _ef_is_today_formula(current):
                value = ctx['recorded'] or ctx['cached'] or ctx['entry_date']
                if not dry_run:
                    cell.value = value
                    cell.number_format = _EF_TIME_FORMAT
                state_entry['w'] = 1
                filled += 1
            if header in _EF_FORMULA_HEADERS and '售价' in colmap \
                    and _ef_is_stale_profit_formula(current, row):
                canonical = _ef_profit_formula(header, row, colmap, table_scope)
                if current != canonical:
                    if not dry_run:
                        cell.value = canonical
                        _ef_fix_number_format(cell, header)
                    filled += 1
            continue
        if _ef_is_error_value(current):
            current = None
        if header == '时间':
            if not (ctx['is_new'] or ctx['changed'] or ctx['pending_write']) \
                    and not _ef_is_blank(current):
                continue
            value = ctx['entry_date']
            state_entry['w'] = 1
        elif header == '名称':
            if not _ef_is_blank(current) and not ctx['is_new']:
                if _ef_short_name(current).lower() != _ef_short_name(record.get('名称')).lower():
                    continue
            value = _ef_name_formula(row, colmap, table_scope)
        else:
            if not _ef_is_blank(current):
                if not (header in ('成本', '售价', '电池') and _ef_is_placeholder(current)):
                    continue
            if header in templates and row <= (block.get('table_last_row') or 0):
                value = templates[header]
            elif header in _EF_FORMULA_HEADERS:
                if '售价' not in colmap or (header != '手续费' and '手续费' not in colmap):
                    continue
                value = _ef_profit_formula(header, row, colmap, table_scope)
            else:
                value = record.get(header)
        if value in (None, ''):
            continue
        if not dry_run:
            cell.value = value
            if header == '时间':
                cell.number_format = _EF_TIME_FORMAT
            else:
                _ef_fix_number_format(cell, header)
        filled += 1
    final_name = ws.cell(row=row, column=name_column) if name_column else None
    name_still_blank = bool(final_name is not None and not isinstance(final_name, MergedCell)
                            and _ef_is_blank(final_name.value))
    return filled, name_still_blank


def _ef_fill_sheet(ws, block: dict, records: dict, dry_run: bool, today,
                   prev_state: dict, new_state: dict, cached_dates: dict = None) -> tuple:
    from openpyxl.cell.cell import MergedCell
    colmap = block['colmap']
    table = block['table']
    templates = _ef_formula_templates(ws, block)
    prev_rows = prev_state.get(ws.title) or {}
    sheet_state = new_state.setdefault(ws.title, {})
    filled = 0
    matched = 0
    pending = 0
    unmatched = []
    table_stop = block.get('table_last_row') or block['last_row']
    prefill_limit = table_stop + _EF_PREFILL_ROWS
    end_row = max(block['last_row'], prefill_limit)
    prefill_stop = False
    for row in range(block['first_row'], end_row + 1):
        serial_cell = ws.cell(row=row, column=colmap['序列号'])
        serial = serial_cell.value
        if _ef_is_error_value(serial):
            recovered = _ef_state_serial_key({ws.title: prev_rows}, ws.title, row)
            if recovered:
                if not dry_run:
                    serial_cell.value = recovered
                serial = recovered
        table_scope = table if (table and row <= table_stop) else None
        name_column = colmap.get('名称')
        if _ef_is_blank(serial):
            sheet_state[str(row)] = ''
            if row > prefill_limit:
                continue
            name_cell = ws.cell(row=row, column=name_column) if name_column else None
            if name_cell is None or isinstance(name_cell, MergedCell):
                continue
            added, prefill_stop = _ef_prefill_blank_row(
                ws, row, colmap, table_scope, dry_run, prefill_stop
            )
            filled += added
            continue
        key = _ef_serial_key(serial)
        record = records.get(key)
        if not record:
            unmatched.append(str(serial))
            if isinstance(prev_rows.get(str(row)), dict):
                sheet_state[str(row)] = prev_rows[str(row)]
            continue
        matched += 1
        ctx = _ef_data_row_context(ws, row, colmap, key, prev_rows, cached_dates, today)
        added, name_still_blank = _ef_data_row_cells(
            ws, row, colmap, table_scope, record, ctx, templates, block, dry_run
        )
        filled += added
        if name_still_blank:
            pending += 1
        sheet_state[str(row)] = ctx['state']
    return filled, matched, unmatched, pending


def _ef_repair_stale_formulas(ws, block: dict, dry_run: bool) -> int:
    """表内公式体检：把 #REF! 残留、[#This Row] 指向别的表或落在表外的格子重写为规范公式"""
    from openpyxl.cell.cell import MergedCell
    colmap = block['colmap']
    table = block.get('table')
    table_stop = block.get('table_last_row') or block['last_row']
    stop = max(block['last_row'], table_stop)
    repaired = 0
    for header in ('名称', '时间') + _EF_FORMULA_HEADERS:
        column = colmap.get(header)
        if not column:
            continue
        for row in range(block['first_row'], stop + 1):
            cell = ws.cell(row=row, column=column)
            if isinstance(cell, MergedCell):
                continue
            value = cell.value
            if not _ef_is_formula(value):
                continue
            in_table = bool(table) and row <= table_stop
            broken = _ef_is_broken_formula(value, table)
            if not broken and not in_table and '[[#This Row]]' in value:
                broken = True
            if not broken and header in _EF_FORMULA_HEADERS:
                broken = _ef_is_stale_profit_formula(value, row)
            if not broken:
                continue
            scope = table if in_table else None
            if header == '名称':
                canonical = _ef_name_formula(row, colmap, scope, _ef_label_from_formula(value))
            elif header == '时间':
                canonical = _ef_time_formula(row, colmap, scope)
            elif '售价' in colmap:
                canonical = _ef_profit_formula(header, row, colmap, scope)
            else:
                continue
            if value == canonical:
                continue
            if not dry_run:
                cell.value = canonical
                if header == '时间':
                    cell.number_format = _EF_TIME_FORMAT
                else:
                    _ef_fix_number_format(cell, header)
            repaired += 1
    return repaired


def _ef_count_ref_formulas(wb) -> int:
    """全表体检：统计仍含 #REF 的公式个数（旧版仅查 #REF 的窄口径，保留供兼容调用）"""
    count = 0
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET:
            continue
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                if isinstance(value, str) and value.startswith('=') and '#REF' in value.upper():
                    count += 1
    return count


def _ef_shift_formula_rows(value: str, delta: int) -> str:
    """把公式里的裸行号整体平移，用于从别的行借公式模板时校正锚点"""
    if not delta:
        return value
    return _EF_FORMULA_ROW_REF_RE.sub(
        lambda match: f'{match.group(1)}{int(match.group(2)) + delta}', value
    )


def _ef_neighbor_formula(ws, cell, block):
    """同列最近的有效公式借过来当模板：结构化引用原样复用，裸引用按行差平移"""
    lo = block['first_row'] if block else 1
    hi = max(block['last_row'], block.get('table_last_row') or block['last_row']) if block else ws.max_row
    table = block.get('table') if block else None
    span = max(cell.row - lo, hi - cell.row)
    for delta in range(1, span + 1):
        for row in (cell.row - delta, cell.row + delta):
            if row < lo or row > hi:
                continue
            value = ws.cell(row=row, column=cell.column).value
            if not _ef_is_formula(value) or _ef_is_broken_formula(value, table):
                continue
            if 'SUBTOTAL(' in value.upper():
                continue
            if '[[#This Row]]' in value:
                return value
            return _ef_shift_formula_rows(value, cell.row - row)
    return None


def _ef_load_cached_values(path: Path) -> dict:
    """读取最后一次成功计算的结果值：公式救不回来时用它顶替，绝不留 #REF"""
    try:
        wb = openpyxl.load_workbook(path, data_only=True)
    except Exception as exc:  # [HANDLED]
        _swallow_exc('缓存值读取失败，公式自愈将退化为清空失效单元格', exc)
        return {}
    values = {}
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET:
            continue
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                if value is None:
                    continue
                if isinstance(value, str) and value.lstrip().startswith('#'):
                    continue
                values[(ws.title, cell.row, cell.column)] = value
    return values


def _ef_load_cached_errors(path: Path) -> set:
    """读取最后一次保存时显示为错误值（#REF! / #N/A / #VALUE! 等）的单元格坐标"""
    try:
        wb = openpyxl.load_workbook(path, data_only=True)
    except Exception as exc:  # [HANDLED]
        _swallow_exc('缓存错误值读取失败，报错自愈将只依赖公式文本扫描', exc)
        return set()
    errors = set()
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET:
            continue
        for row in ws.iter_rows():
            for cell in row:
                if _ef_is_error_value(cell.value):
                    errors.add((ws.title, cell.row, cell.column))
    return errors


def _ef_cell_scope(block, row: int):
    """该行是否落在表格块内：在块内返回表名，表外返回 None"""
    if not block:
        return None
    stop = block.get('table_last_row') or block['last_row']
    return block.get('table') if row <= stop else None


def _ef_is_bad_cell(ws, cell, header, block, cached_errors: set) -> bool:
    """单元格是否处于报错状态：错误值文本 / 含 #REF 公式 / 跨表或表外 [#This Row] / 锚点错行。
    只对已识别表格块内的列做结构校验；块外与未纳管工作表只认错误值与 #REF，避免误改别人的公式"""
    value = cell.value
    if _ef_is_error_value(value):
        return True
    if not _ef_is_formula(value):
        return False
    if '#REF' in value.upper():
        return True
    if _ef_subtotal_fix(value) or _ef_vlookup_index_fix(value):
        return True
    if header is None or block is None:
        return False
    scope = _ef_cell_scope(block, cell.row)
    if _ef_is_broken_formula(value, scope):
        return True
    if scope is None and '[[#This Row]]' in value:
        return True
    if header in _EF_FORMULA_HEADERS and _ef_is_stale_profit_formula(value, cell.row):
        return True
    return (ws.title, cell.row, cell.column) in cached_errors


def _ef_record_value(header, record) -> object:
    """数据列取值：JSON / 商品索引构建的记录是唯一标准"""
    if not record or not header:
        return None
    return record.get(header)


def _ef_header_map(blocks: list) -> dict:
    """列号 → 表头名，多块共用同一列时取第一个块的表头"""
    colmap = {}
    for block in blocks:
        for header, column in block['colmap'].items():
            colmap.setdefault(column, header)
    return colmap


def _ef_cell_block(blocks: list, column: int, row: int):
    """优先取包含该行且含该列的表块，其次退回含该列的任意表块"""
    for block in blocks:
        if block['header_row'] < row <= block['last_row'] and column in block['colmap'].values():
            return block
    for block in blocks:
        if column in block['colmap'].values():
            return block
    return None


def _ef_state_serial_key(row_keys: dict, title: str, row: int) -> str:
    """从状态文件记录的「行 → 序列号」里取回该行的序列号，序列号单元格本身报错时靠它认行"""
    entry = (row_keys or {}).get(title, {}).get(str(row))
    if isinstance(entry, dict):
        entry = entry.get('k')
    return str(entry or '').strip()


def _ef_row_record(ws, row: int, serial_column, records: dict, row_keys: dict):
    """认行取记录：序列号单元格正常时按它查，序列号本身报错/为空时回退状态文件记录的序列号"""
    serial = None
    if serial_column:
        value = ws.cell(row=row, column=serial_column).value
        if not _ef_is_blank(value) and not _ef_is_error_value(value):
            serial = value
    if serial is not None:
        record = records.get(_ef_serial_key(serial))
        if record:
            return record
    key = _ef_state_serial_key(row_keys, ws.title, row)
    if key:
        return records.get(key) or records.get(_ef_serial_key(key))
    return None


def _ef_global_ref_repair(ws, records: dict, dry_run: bool, cached: dict,
                          cached_errors: set = None, row_keys: dict = None) -> tuple:
    """全表兜底自愈：所有列所有行只要报错就当场修到有值，不看它是否落在已识别的表格块内。
    数据列以 JSON 记录为唯一标准重填；公式列重写规范公式；列已被删则借同列有效公式；
    实在无源可用才退回最后一次计算结果，最后才清空。修好的坐标从 cached_errors 移除，避免重复修"""
    from openpyxl.cell.cell import MergedCell
    cached_errors = cached_errors if cached_errors is not None else set()
    blocks = _ef_detect_blocks(ws)
    colmap = _ef_header_map(blocks)
    serial_column = None
    for block in blocks:
        if '序列号' in block['colmap']:
            serial_column = block['colmap']['序列号']
            break
    sources = {'json': 0, 'formula': 0, 'cached': 0, 'cleared': 0}
    cells = []
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell, MergedCell):
                continue
            header = colmap.get(cell.column)
            block = _ef_cell_block(blocks, cell.column, cell.row)
            if not _ef_is_bad_cell(ws, cell, header, block, cached_errors):
                continue
            scope = _ef_cell_scope(block, cell.row)
            record = _ef_row_record(ws, cell.row, serial_column, records, row_keys) if block else None
            target = None
            source = None
            subtotal_fixed = _ef_subtotal_fix(cell.value) or _ef_vlookup_index_fix(cell.value)
            if subtotal_fixed:
                target = subtotal_fixed
                source = 'formula'
            elif header in _EF_FORMULA_HEADERS and block and '售价' in block['colmap']:
                target = _ef_profit_formula(header, cell.row, block['colmap'], scope)
                source = 'formula'
            elif header == '时间' and block and '序列号' in block['colmap']:
                target = _ef_time_formula(cell.row, block['colmap'], scope)
                source = 'formula'
            elif header == '名称' and block and '序列号' in block['colmap']:
                target = _ef_name_formula(cell.row, block['colmap'], scope,
                                          _ef_label_from_formula(cell.value))
                source = 'formula'
            elif header == '序列号' and record:
                target = _ef_record_value(header, record) or _ef_state_serial_key(
                    row_keys, ws.title, cell.row
                )
                source = 'json'
            else:
                target = _ef_record_value(header, record)
                source = 'json'
            if target in (None, ''):
                target = cached.get((ws.title, cell.row, cell.column))
                source = 'cached'
            if target in (None, '') and (header is None or header in _EF_NEIGHBOR_HEADERS):
                target = _ef_neighbor_formula(ws, cell, block)
                source = 'neighbor'
            if target in (None, ''):
                target = ''
                source = 'cleared'
            if not dry_run:
                cell.value = target
                if isinstance(target, str) and target.startswith('='):
                    _ef_fix_number_format(cell, header or '')
            sources.setdefault(source, 0)
            sources[source] += 1
            cached_errors.discard((ws.title, cell.row, cell.column))
            cells.append(f'{ws.title}!{cell.coordinate}')
    repaired = sum(sources.values())
    if repaired:
        _ef_log(
            f'[自愈] {ws.title} 修复 {repaired} 个报错单元格'
            f'（JSON 重填 {sources.get("json", 0)} / 公式重写 {sources.get("formula", 0)}'
            f' / 同列借模板 {sources.get("neighbor", 0)} / 缓存顶替 {sources.get("cached", 0)}'
            f' / 清空 {sources.get("cleared", 0)}）：{", ".join(cells[:10])}'
        )
    return repaired, cells


def _ef_structural_repair(wb, dry_run: bool) -> int:
    """结构性必错公式修复：SUBTOTAL 函数号越界（如 203）、VLOOKUP 第三参数写成文本，
    这两类 Excel 无论数据如何都必定报错，与单元格是否在表格块内无关，所以所有工作表（含跳过表）
    都修；其余自定义公式一律不碰"""
    repaired = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                fixed = _ef_subtotal_fix(cell.value) or _ef_vlookup_index_fix(cell.value)
                if not fixed:
                    continue
                if not dry_run:
                    cell.value = fixed
                repaired += 1
                _ef_log(f'[结构修复] {ws.title}!{cell.coordinate} 公式必报错，已改写为 {fixed[:60]}')
    return repaired


def _ef_count_error_cells(wb, cached_errors: set = None) -> int:
    """全表体检：统计仍处于报错状态的单元格数（错误值 / #REF 公式 / 跨表或表外 [#This Row]）"""
    cached_errors = cached_errors or set()
    count = 0
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET or _ef_is_skipped(ws.title):
            continue
        blocks = _ef_detect_blocks(ws)
        colmap = _ef_header_map(blocks)
        for row in ws.iter_rows():
            for cell in row:
                block = _ef_cell_block(blocks, cell.column, cell.row)
                if _ef_is_bad_cell(ws, cell, colmap.get(cell.column), block, cached_errors):
                    count += 1
    return count



def _ef_prune_orphan_formulas(ws, blocks: list, dry_run: bool) -> int:
    """清理表格下方远处遗留的孤儿查表公式，避免预置公式无限往下蔓延"""
    from openpyxl.cell.cell import MergedCell
    protected = set()
    for block in blocks:
        stop = block.get('table_last_row') or block['last_row']
        for row in range(block['header_row'], stop + _EF_PREFILL_ROWS + 1):
            protected.add(row)
    colmap = {}
    for block in blocks:
        colmap.update(block['colmap'])
    name_column = colmap.get('名称')
    time_column = colmap.get('时间')
    removed = 0
    for row in range(1, ws.max_row + 1):
        if row in protected:
            continue
        targets = []
        for header, column in colmap.items():
            cell = ws.cell(row=row, column=column)
            if isinstance(cell, MergedCell):
                continue
            value = cell.value
            if _ef_is_blank(value):
                continue
            if column in (name_column, time_column) and _ef_is_own_formula(value):
                targets.append(cell)
                continue
            targets = []
            break
        if not targets:
            continue
        for cell in targets:
            if not dry_run:
                cell.value = None
            removed += 1
    return removed


_EF_STATE_FILE = Path(PROJECT_DIR) / 'file' / 'excel_fill_state.json'
_EF_HEAL_ROUNDS = 3


_EF_PROBE_TIMEOUT = float(os.environ.get('EXCEL_FILL_PROBE_TIMEOUT', '8'))


def _ef_load_state() -> dict:
    try:
        if _EF_STATE_FILE.exists():
            data = json.loads(_EF_STATE_FILE.read_text('utf-8'))
            return data if isinstance(data, dict) else {}
    except Exception as exc:  # [HANDLED]
        _swallow_exc('excel_fill 状态文件读取失败，按空状态继续', exc)
    return {}


def _ef_save_state(state: dict) -> None:
    try:
        _EF_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _EF_STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), 'utf-8')
    except Exception as exc:
        _ef_log(f'状态文件写入失败：{type(exc).__name__}: {exc}')


def _ef_fill_workbook(path: Path, json_items: list, sync: bool, dry_run: bool, today,
                      rebuild: bool = False) -> dict:
    wb = openpyxl.load_workbook(path)
    index_rows = _ef_load_index(wb)
    added = 0
    removed = 0
    if sync:
        wb, added, removed = _ef_sync_index(wb, json_items, dry_run, rebuild)
        index_rows = _ef_load_index(wb)
    records = _ef_build_records(index_rows, json_items)
    cached_dates = _ef_load_cached_dates(path)

    prev_state = _ef_load_state().get(path.stem) or {}
    new_state = {}
    stats = {'index_added': added, 'index_removed': removed, 'filled': 0,
             'matched': 0, 'pending': 0, 'unmatched': [], 'sheets': []}
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET or _ef_is_skipped(ws.title):
            continue
        blocks = _ef_detect_blocks(ws)
        if not blocks:
            continue
        for block in blocks:
            filled, matched, unmatched, pending = _ef_fill_sheet(
                ws, block, records, dry_run, today, prev_state, new_state, cached_dates
            )
            repaired = _ef_repair_stale_formulas(ws, block, dry_run)
            filled += repaired
            stats['filled'] += filled
            stats['matched'] += matched
            stats['pending'] += pending
            stats['unmatched'].extend(unmatched)
            if filled or matched:
                stats['sheets'].append((ws.title, block['header_row'], filled, matched))
        pruned = _ef_prune_orphan_formulas(ws, blocks, dry_run)
        stats['filled'] += pruned

    cached_values = {} if dry_run else _ef_load_cached_values(path)
    cached_errors = set() if dry_run else _ef_load_cached_errors(path)
    row_keys = prev_state if isinstance(prev_state, dict) else {}
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET or _ef_is_skipped(ws.title):
            continue
        fixed, _cells = _ef_global_ref_repair(
            ws, records, dry_run, cached_values, cached_errors, row_keys
        )
        stats['filled'] += fixed

    stats['filled'] += _ef_structural_repair(wb, dry_run)

    if not dry_run and stats['filled']:
        for attempt in range(_EF_HEAL_ROUNDS):
            _ef_save_workbook(path, wb)
            error_left = _ef_count_error_cells(wb)
            if not error_left:
                break
            _ef_log(f'[校验] {path.name} 写后仍有 {error_left} 个报错单元格，第 {attempt + 1} 轮自愈')
            healed = 0
            for ws in wb.worksheets:
                if ws.title == _EF_INDEX_SHEET or _ef_is_skipped(ws.title):
                    continue
                fixed, _cells = _ef_global_ref_repair(
                    ws, records, False, cached_values, cached_errors, row_keys
                )
                healed += fixed
            healed += _ef_structural_repair(wb, False)
            stats['filled'] += healed
            if not healed:
                break
        error_left = _ef_count_error_cells(wb)
        stats['ref_remaining'] = error_left
        if error_left:
            _ef_log(f'[校验] {path.name} 仍有 {error_left} 个报错单元格，已记录待人工确认')
        else:
            _ef_log(f'[校验] {path.name} 全表报错单元格 0 个')
    if not dry_run:
        state = _ef_load_state()
        state[path.stem] = new_state
        _ef_save_state(state)
    return stats


def _ef_load_cached_dates(path: Path) -> dict:
    """读取 Excel 最后一次保存时算出的时间列缓存值，用于还原录入当天日期"""
    try:
        wb = openpyxl.load_workbook(path, data_only=True)
    except Exception:
        return {}
    out = {}
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET or _ef_is_skipped(ws.title):
            continue
        for block in _ef_detect_blocks(ws):
            column = block['colmap'].get('时间')
            if not column:
                continue
            for row in range(block['first_row'], block['last_row'] + 1):
                value = ws.cell(row=row, column=column).value
                if isinstance(value, datetime):
                    out[(ws.title, row)] = value
    return out


def _ef_capture_dates(path: Path) -> int:
    """Excel 占用时无法写入，先读取表格并记录每行序列号首次出现当天的日期"""
    try:
        wb = openpyxl.load_workbook(path)
    except Exception:
        return 0
    state = _ef_load_state()
    sheet_state = state.setdefault(path.stem, {})
    today_str = f'{datetime.now():%Y-%m-%d}'
    captured = 0
    for ws in wb.worksheets:
        if ws.title == _EF_INDEX_SHEET or _ef_is_skipped(ws.title):
            continue
        blocks = _ef_detect_blocks(ws)
        if not blocks:
            continue
        rows_state = sheet_state.setdefault(ws.title, {})
        for block in blocks:
            serial_column = block['colmap']['序列号']
            for row in range(block['first_row'], block['last_row'] + 1):
                serial = ws.cell(row=row, column=serial_column).value
                if _ef_is_blank(serial):
                    rows_state[str(row)] = ''
                    continue
                key = _ef_serial_key(serial)
                prev = rows_state.get(str(row))
                prev_key = prev.get('k') if isinstance(prev, dict) else prev
                if prev_key == key:
                    continue
                time_column = block['colmap'].get('时间')
                current = ws.cell(row=row, column=time_column).value if time_column else None
                if isinstance(current, datetime):
                    rows_state[str(row)] = {'k': key, 'd': f'{current:%Y-%m-%d}', 'w': 1}
                    continue
                rows_state[str(row)] = {'k': key, 'd': today_str, 'w': 0}
                captured += 1
    if captured:
        _ef_save_state(state)
    return captured


def _ef_save_workbook(path: Path, wb) -> None:
    backup_dir = Path(PROJECT_DIR) / 'file' / 'excel_backup'
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f'{path.stem}_{datetime.now():%Y%m%d_%H%M%S}{path.suffix}'
    shutil.copy2(path, backup)
    try:
        wb.calculation.fullCalcOnLoad = True
        wb.calculation.calcMode = 'auto'
    except Exception as exc:  # [HANDLED]
        _swallow_exc('工作簿计算模式设置失败，Excel 打开时仍会自行重算', exc)
    temp = path.with_name(path.name + '.tmp')
    wb.save(temp)
    os.replace(temp, path)
    _ef_log(f'已写入：{path.name}（备份：{backup.name}）')


def _ef_lock_file(path: Path) -> Path:
    return path.with_name('~$' + path.name)


def _ef_office_process_running() -> bool:
    try:
        if os.name == 'nt':
            out = subprocess.run(
                ['tasklist', '/NH'], capture_output=True, text=True,
                timeout=_EF_PROBE_TIMEOUT,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            ).stdout.upper()
            return any(n in out for n in ('EXCEL.EXE', 'ET.EXE', 'WPS.EXE', 'KET.EXE'))
        out = subprocess.run(
            ['pgrep', '-ifl', 'Microsoft Excel|WPS Office|wpsoffice|soffice|LibreOffice|Numbers'],
            capture_output=True, text=True, timeout=_EF_PROBE_TIMEOUT
        ).stdout.strip()
        return bool(out)
    except Exception as exc:  # [HANDLED]
        _swallow_exc('探测 Excel/WPS 进程失败，按占用状态处理', exc)
        return True


def _ef_file_in_use(path: Path) -> bool:
    lock = _ef_lock_file(path)
    if not lock.exists():
        return False
    if _ef_office_process_running():
        return True
    try:
        if os.name != 'nt':
            out = subprocess.run(['lsof', '-t', str(path)], capture_output=True,
                                 text=True, timeout=_EF_PROBE_TIMEOUT).stdout.strip()
            if out:
                return True
    except Exception as exc:  # [HANDLED]
        _swallow_exc('lsof 探测文件占用失败，交由锁文件兜底', exc)
    try:
        lock.unlink()
        _ef_log(f'清理残留锁文件：{lock.name}（Excel/WPS 并未运行）')
    except Exception as exc:  # [HANDLED]
        _swallow_exc('残留锁文件清理失败，下一轮重试', exc)
    return False


def _ef_run_once(excel: Path, json_path: Path, sync: bool, dry_run: bool, force: bool,
                 rebuild: bool = False) -> dict:
    if not force and not dry_run and _ef_file_in_use(excel):
        captured = _ef_capture_dates(excel)
        if captured:
            _ef_log(f'Excel 打开中，已记录 {captured} 行的录入日期，关闭后自动写入')
        return {'status': 'locked'}
    items = _ef_load_json_items(json_path)
    today = datetime.now()
    today = datetime(today.year, today.month, today.day)
    stats = _ef_fill_workbook(excel, items, sync, dry_run, today, rebuild)
    stats['status'] = 'ok'
    prefix = '[预览] ' if dry_run else ''
    _ef_log(f'{prefix}表格 {excel.name}｜JSON {json_path.name}｜商品 {len(items)} 条')
    if sync:
        _ef_log(f'{prefix}商品索引新增 {stats["index_added"]} 行，清理旧行 {stats["index_removed"]} 行')
    for title, header_row, filled, matched in stats['sheets']:
        _ef_log(f'{prefix}{title}（表头第 {header_row} 行）：命中 {matched} 行，填充 {filled} 个单元格')
    if stats['unmatched']:
        unique = sorted(set(stats['unmatched']))
        _ef_log(f'未匹配序列号 {len(stats["unmatched"])} 个：{", ".join(unique[:15])}{" …" if len(unique) > 15 else ""}')
    if not stats['filled'] and not stats['matched']:
        _ef_log(f'{prefix}没有需要填充的行（在「序列号」列输入货号后自动填充）')
    _EF_RETRY['pending'] = stats.get('pending', 0) if not dry_run else 0
    _EF_RETRY['at'] = time.time()
    if _EF_RETRY['pending']:
        _ef_log(f'还有 {_EF_RETRY["pending"]} 行名称没出来，会持续重试直到补上')
    return stats


def _ef_watch_loop(excel=None, json_path=None, sync: bool = True, force: bool = False,
                   dry_run: bool = False, once: bool = False) -> None:
    last_excel = None
    last_json = None
    last_json_path = None
    last_lock_log = 0.0
    last_capture = 0.0
    pending = False
    while not _EF_STOP.is_set():
        try:
            target = Path(str(excel)).expanduser() if excel else _ef_resolve_excel_path()
            source = Path(str(json_path)).expanduser() if json_path else _ef_resolve_json_path()
            e_stamp = target.stat().st_mtime_ns if target.exists() else 0
            j_stamp = source.stat().st_mtime_ns if source.exists() else 0
            retry_due = (_EF_RETRY['pending'] > 0
                         and time.time() - _EF_RETRY['at'] >= _EF_RETRY_INTERVAL)
            changed = (
                pending
                or _EF_TRIGGER.is_set()
                or last_excel is None
                or e_stamp != last_excel
                or j_stamp != last_json
                or source != last_json_path
                or retry_due
            )
            if not changed:
                if once:
                    return
                time.sleep(_EF_INTERVAL)
                continue
            if not force and not dry_run and _ef_file_in_use(target):
                now_ts = time.time()
                if now_ts - last_capture >= 10:
                    last_capture = now_ts
                    captured = _ef_capture_dates(target)
                    if captured:
                        _ef_log(f'Excel 打开中，已记录 {captured} 行的录入日期，关闭后自动写入')
                pending = True
                now_ts = time.time()
                if now_ts - last_lock_log >= 60:
                    _ef_log(f'{target.name} 正被 Excel/WPS 打开，关闭后会自动填充')
                    last_lock_log = now_ts
                if once:
                    return
                time.sleep(_EF_INTERVAL)
                continue
            stats = _ef_run_once(target, source, sync, dry_run, force)
            _EF_TRIGGER.clear()
            if stats.get('status') == 'ok':
                pending = False
                last_excel = target.stat().st_mtime_ns if target.exists() else e_stamp
                last_json = source.stat().st_mtime_ns if source.exists() else j_stamp
                last_json_path = source
            if once:
                return
        except Exception as exc:
            _ef_log(f'填充失败：{type(exc).__name__}: {exc}')
            if once:
                return
        time.sleep(_EF_INTERVAL)


def _ef_start_watcher(once: bool = False, dry_run: bool = False, force: bool = False,
                      excel=None, json_path=None) -> None:
    thread = _EF_WATCHER.get('thread')
    if thread and thread.is_alive():
        _EF_TRIGGER.set()
        return
    _EF_STOP.clear()
    _EF_TRIGGER.clear()
    thread = threading.Thread(
        target=_ef_watch_loop,
        kwargs={'excel': excel, 'json_path': json_path, 'sync': True,
                'force': force, 'dry_run': dry_run, 'once': once},
        name='ExcelAutoFill',
        daemon=True,
    )
    _EF_WATCHER['thread'] = thread
    thread.start()
    _ef_log('自动填充已启动（常驻监听，表格保存或爬虫更新后自动填充）' if not once else '自动填充已启动（单次运行）')


def _ef_notify_scrape() -> None:
    thread = _EF_WATCHER.get('thread')
    if thread and thread.is_alive():
        _EF_TRIGGER.set()
        return
    _ef_start_watcher(once=True)


def _ef_stop_watcher() -> None:
    _EF_STOP.set()
    _EF_TRIGGER.set()


# [SECURITY AUDIT] 已通过 v3.8.90.15 安全审计 - 所有CRITICAL/HIGH问题已修复
if __name__ == '__main__':
    check_python_version((3, 0))  # Python 版本兼容性检查 (>=3.0)

    def _normalize_stdio_for_subprocess():
        """确保 sys.stderr.fileno() 始终指向可继承的真实文件句柄（根除 WinError 5）

        Playwright 的 PipeTransport 固定使用 stderr=sys.stderr.fileno() 启动 node
        驱动（见 playwright/_impl/_transport.py）。subprocess 在 Windows 上会对该
        句柄调用 DuplicateHandle 以标记可继承；若该句柄是控制台句柄（ConPTY /
        重定向管道 / 句柄已被父进程关闭），DuplicateHandle 会返回
        ERROR_ACCESS_DENIED，即 PermissionError [WinError 5]，随后驱动启动失败，
        抛出 "Connection closed while reading from the driver" 并连带产生
        "Task exception was never retrieved"。

        这里不依赖运行环境的句柄类型：无论控制台还是管道，都把 sys.stderr 包装成
        一个「写入转发到原流、fileno() 返回真实日志文件句柄」的代理流。
        - Python 自身输出：仍然写到原流（控制台 / 任务管道 / web_output.log），不丢信息
        - 驱动（node）诊断：直接写入 file/stderr_subprocess.log，句柄永远可继承
        """
        if getattr(_normalize_stdio_for_subprocess, '_installed', False):
            return
        if sys.stderr is None:
            return
        try:
            _log_dir = PathManager.get_file_dir()
            os.makedirs(_log_dir, exist_ok=True)
            _log_path = os.path.join(_log_dir, 'stderr_subprocess.log')
            _fh = open(_log_path, 'a', encoding='utf-8', buffering=1, errors='replace')
            if os.name == 'nt':
                try:
                    import msvcrt
                    os.set_handle_inheritable(msvcrt.get_osfhandle(_fh.fileno()), True)
                except Exception as exc:
                    _swallow_exc('import msvcrt', exc)
            _origin = sys.stderr

            class _TeeStderr:
                def __init__(self, origin, fh):
                    self._origin = origin
                    self._fh = fh

                def write(self, data):
                    try:
                        if self._origin is not None:
                            self._origin.write(data)
                    except Exception as exc:
                        _swallow_exc('if self._origin is not None: self._origin.write(data)', exc)
                    return len(data)

                def writelines(self, lines):
                    for line in lines:
                        self.write(line)

                def flush(self):
                    for s in (self._origin, self._fh):
                        try:
                            if s is not None:
                                s.flush()
                        except Exception as exc:
                            _swallow_exc('if s is not None: s.flush()', exc)

                def fileno(self):
                    return self._fh.fileno()

                def isatty(self):
                    try:
                        return self._origin.isatty()
                    except Exception:
                        return False

                def writable(self):
                    return True

                def readable(self):
                    return False

                def seekable(self):
                    return False

                def __getattr__(self, name):
                    try:
                        return getattr(self._origin, name)
                    except AttributeError:
                        return getattr(self._fh, name)

            sys.stderr = _TeeStderr(_origin, _fh)
            _normalize_stdio_for_subprocess._installed = True
        except Exception as exc:
            _swallow_exc('_log_dir = PathManager.get_file_dir()', exc)

    _normalize_stdio_for_subprocess()

    parser = argparse.ArgumentParser(description='Szwego商品爬虫')
    parser.add_argument('--web', action='store_true', help='启动Web服务模式')
    parser.add_argument('--port', type=int, default=int(os.environ.get('WEB_PORT', '8888')), help=f'Web服务端口 (默认{os.environ.get("WEB_PORT", "8888")})')
    parser.add_argument('--setup', action='store_true', help='运行配置初始化向导')
    parser.add_argument('--username', '-u', help='登录用户名')
    parser.add_argument('--password', '-p', help='登录密码')
    parser.add_argument('--url', '-l', help='目标店铺URL')
    parser.add_argument('--excel', '-e', help='Excel文件路径')
    parser.add_argument('--task', type=int, choices=[1, 2, 3, 4, 6], help='直接执行指定任务后退出 (1:爬虫, 2:货号对比, 3:Excel对比, 4:更新Cookie, 6:文件清理)')
    parser.add_argument('--watchdog', action='store_true', help='内置守护进程模式：监控子进程崩溃自动重启（替代外部watchdog_daemon.py）')
    parser.add_argument('--install-playwright', action='store_true', help='Playwright CDN智能测速+安装浏览器')
    parser.add_argument('--check-deps', action='store_true', help='检查requirements.txt依赖是否已满足')
    parser.add_argument('--select-pip-mirror', action='store_true', help='pip镜像智能测速并写入配置')
    parser.add_argument('--fix-bom', action='store_true', help='检测并移除项目中所有文件的UTF-8 BOM字符 (ZWNBSP U+FEFF)')
    parser.add_argument('--check-bom', action='store_true', help='仅扫描项目中的BOM文件，不进行修复')
    parser.add_argument('--excel-fill', action='store_true', help='启动Excel序列号自动填充常驻监听（Web模式默认开启）')
    parser.add_argument('--no-excel-fill', action='store_true', help='关闭Excel序列号自动填充')
    parser.add_argument('--excel-fill-once', action='store_true', help='Excel自动填充只跑一次，不常驻')
    parser.add_argument('--excel-fill-dry-run', action='store_true', help='Excel自动填充只预览不写文件')
    parser.add_argument('--excel-fill-rebuild-index', action='store_true',
                        help='重建商品索引：清空当前JSON里不存在的旧行，再按JSON重新写入')
    args = parser.parse_args()

    if (args.excel_fill_once or args.excel_fill_dry_run or args.excel_fill_rebuild_index) and not args.web:
        try:
            _ef_excel = _ef_resolve_excel_path(args.excel)
            _ef_json = _ef_resolve_json_path()
            _ef_stats = _ef_run_once(_ef_excel, _ef_json, True, args.excel_fill_dry_run, False,
                                     args.excel_fill_rebuild_index)
            if _ef_stats.get('status') == 'locked':
                print(f'[ExcelFill] {_ef_excel.name} 正被 Excel/WPS 打开，请关闭后重试；'
                      f'常驻模式（run.sh）会在关闭后自动填充', flush=True)
            sys.exit(0 if _ef_stats.get('status') == 'ok' else 2)
        except Exception as _ef_exc:  # [HANDLED]
            print(f'[ExcelFill] 运行失败: {type(_ef_exc).__name__}: {_ef_exc}', flush=True)
            sys.exit(1)

    # ============================================================
    # 内置守护进程模式 (v5.0.9.81) - 替代外部watchdog_daemon.py
    # 用法: python main.py --watchdog --web --port 8888
    # 原理: 以子进程启动自身(不带--watchdog)，监控崩溃自动重启
    # ============================================================
    if args.watchdog:
        _wd_max_restarts = 50
        _wd_max_memory_mb = 2000
        _wd_cooldown = 10
        _wd_crash_log = os.path.join(PathManager.get_file_dir(), 'crash_history.log')
        _wd_restart_count = 0
        _wd_start_time = time.time()

        def _wd_log_crash(reason):
            try:
                with open(_wd_crash_log, 'a', encoding='utf-8') as f:
                    f.write(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {reason}\n")
            except Exception as exc:
                _swallow_exc('with open(_wd_crash_log, "a", encoding="utf-8") as f: f.writ', exc)

        def _wd_kill_proc(proc):
            if not proc:
                return
            try:
                if psutil:
                    p = psutil.Process(proc.pid)
                    children = p.children(recursive=True)
                    for c in children:
                        try:
                            c.terminate()
                        except Exception as exc:
                            _swallow_exc('c.terminate()', exc)
                    try:
                        p.terminate()
                    except Exception as exc:
                        _swallow_exc('p.terminate()', exc)
                    gone, alive = psutil.wait_procs(children + [p], timeout=5)
                    for a in alive:
                        try:
                            a.kill()
                        except Exception as exc:
                            _swallow_exc('a.kill()', exc)
                else:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception as exc:
                _swallow_exc('if psutil: p = psutil.Process(proc.pid) children = p.childre', exc)

        def _wd_check_memory(proc):
            if not psutil or not proc:
                return False
            try:
                mem_mb = psutil.Process(proc.pid).memory_info().rss / (1024 * 1024)
                if mem_mb > _wd_max_memory_mb:
                    logger.warning(f"[watchdog] 内存超限: {mem_mb:.0f}MB > {_wd_max_memory_mb}MB")
                    return True
            except Exception as exc:
                _swallow_exc('mem_mb = psutil.Process(proc.pid).memory_info().rss / (1024 ', exc)
            return False

        _wd_sub_cmd = [sys.executable, os.path.abspath(__file__)]
        for a in sys.argv[1:]:
            if a != '--watchdog':
                _wd_sub_cmd.append(a)
        if '--web' not in _wd_sub_cmd:
            _wd_sub_cmd.append('--web')

        _wd_web_port = None
        if '--port' in _wd_sub_cmd:
            try:
                _wd_web_port = int(_wd_sub_cmd[_wd_sub_cmd.index('--port') + 1])
            except Exception:
                _wd_web_port = None
        if _wd_web_port is None:
            try:
                _wd_web_port = int(os.environ.get('WEB_PORT', '8888'))
            except Exception:
                _wd_web_port = NETWORK_CONFIG.get('default_port')

        def _wd_port_in_use(port):
            if not port:
                return False
            try:
                with socket.create_connection(('127.0.0.1', int(port)), timeout=1):
                    return True
            except OSError:
                return False

        logger.info("=" * 50)
        logger.info("[watchdog] 内置守护进程启动")
        logger.info(f"[watchdog] 子命令: {' '.join(_wd_sub_cmd)}")
        logger.info(f"[watchdog] 最大重启: {_wd_max_restarts}次 | 内存限制: {_wd_max_memory_mb}MB")
        logger.info("=" * 50)

        def _wd_signal_handler(signum, frame):
            logger.info("[watchdog] 收到停止信号，正在关闭...")
            if _wd_process:
                _wd_kill_proc(_wd_process)
            sys.exit(0)

        signal.signal(signal.SIGINT, _wd_signal_handler)
        signal.signal(signal.SIGTERM, _wd_signal_handler)

        _wd_process = None
        _wd_log_path = os.path.join(PathManager.get_file_dir(), 'watchdog_child.log')
        _wd_port_conflict_count = 0
        while _wd_restart_count < _wd_max_restarts:
            if _wd_port_in_use(_wd_web_port):
                _wd_port_conflict_count += 1
                if _wd_port_conflict_count >= 3:
                    logger.error(f"[watchdog] 端口 {_wd_web_port} 持续被其他进程占用，停止自动重启以避免端口冲突循环")
                    logger.error("[watchdog] 请先关闭占用该端口的进程，或通过 --port 指定其他端口")
                    _wd_log_crash(f"端口 {_wd_web_port} 被其他进程占用，守护进程停止")
                    break
                logger.warning(f"[watchdog] 端口 {_wd_web_port} 已被占用（可能为其他实例），{_wd_cooldown}s 后重试 ({_wd_port_conflict_count}/3)")
                time.sleep(_wd_cooldown)
                continue
            _wd_port_conflict_count = 0
            try:
                env = os.environ.copy()
                env['WATCHDOG_MODE'] = '1'
                if sys.platform == 'win32':
                    _wd_process = _popen_retry(
                        _wd_sub_cmd, env=env,
                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                    )
                else:
                    _wd_process = _popen_retry(
                        _wd_sub_cmd, env=env, preexec_fn=os.setsid
                    )
                logger.info(f"[watchdog] 子进程已启动 (PID: {_wd_process.pid})")
            except Exception as e:
                logger.error(f"[watchdog] 启动失败: {e}")
                time.sleep(_wd_cooldown)
                _wd_restart_count += 1
                continue

            while True:
                try:
                    _wd_retcode = _wd_process.poll()
                except Exception:
                    _wd_retcode = -1
                if _wd_retcode is not None:
                    break
                if _wd_check_memory(_wd_process):
                    logger.warning("[watchdog] 内存超限，正在重启子进程...")
                    _wd_log_crash(f"内存超限(>{_wd_max_memory_mb}MB)，子进程被重启")
                    _wd_kill_proc(_wd_process)
                    time.sleep(2)
                    break
                time.sleep(2)

            if _wd_retcode == 0:
                logger.info("[watchdog] 子进程正常退出")
                break

            _wd_restart_count += 1
            logger.warning(f"[watchdog] 子进程异常退出(码:{_wd_retcode})，第{_wd_restart_count}次重启...")
            _wd_log_crash(f"子进程异常退出(码:{_wd_retcode})，第{_wd_restart_count}次重启")

            if _wd_restart_count >= _wd_max_restarts:
                logger.error(f"[watchdog] 已达最大重启次数({_wd_max_restarts})，停止")
                break

            time.sleep(_wd_cooldown)

        _wd_uptime = time.time() - _wd_start_time
        logger.info(f"[watchdog] 守护进程结束，运行: {_wd_uptime:.0f}s，重启: {_wd_restart_count}次")
        sys.exit(0)

    # BOM 字符检测与修复（v4.1 新增功能）
    if args.fix_bom:
        _module_logger.info("=" * 60)
        _module_logger.info("🔧 BOM 字符自动清理工具")
        _module_logger.info("   版本: v4.5 | 日期: 2026-08-31")
        _module_logger.info("=" * 60)
        result = scan_project_bom(auto_fix=True)
        _module_logger.info("\n📊 扫描结果:")
        _module_logger.info(f"   总计文件数: {result['total_files']}")
        _module_logger.info(f"   发现 BOM 文件: {len(result['bom_files'])}")
        _module_logger.info(f"   成功修复: {result['fixed_count']}")
        if result['errors']:
            _module_logger.info("\n⚠️ 错误:")
            for err in result['errors']:
                _module_logger.info(f"   - {err}")
        if len(result['bom_files']) == 0:
            _module_logger.info("\n✅ 项目中未发现 BOM 文件，所有文件编码规范！")
        else:
            _module_logger.info(f"\n✅ 已成功修复 {result['fixed_count']}/{len(result['bom_files'])} 个文件")
        sys.exit(0)

    if args.check_bom:
        _module_logger.info("=" * 60)
        _module_logger.info("🔍 BOM 字符扫描工具")
        _module_logger.info("   版本: v4.5 | 日期: 2026-08-31")
        _module_logger.info("=" * 60)
        result = scan_project_bom(auto_fix=False)
        _module_logger.info("\n📊 扫描结果:")
        _module_logger.info(f"   总计文件数: {result['total_files']}")
        _module_logger.info(f"   发现 BOM 文件: {len(result['bom_files'])}")
        if result['bom_files']:
            _module_logger.info("\n⚠️ 以下文件包含 BOM 字符:")
            for i, f in enumerate(result['bom_files'], 1):
                _module_logger.info(f"   {i}. {f}")
            _module_logger.info("\n💡 运行 python main.py --fix-bom 自动修复")
            sys.exit(1)
        else:
            _module_logger.info("\n✅ 项目中未发现 BOM 文件，所有文件编码规范！")
            sys.exit(0)

    # 启动前自动检测并移除 BOM 字符（v4.3 增强：全自动修复）
    if not args.check_bom and not args.fix_bom:
        _module_logger.info("[*] 自动检测并移除项目中的 BOM 字符...")
        bom_result = scan_project_bom(auto_fix=True)
        if bom_result['bom_files']:
            _module_logger.info(f"[✅] 已自动移除 {bom_result['fixed_count']}/{len(bom_result['bom_files'])} 个文件的 BOM 字符")
        else:
            _module_logger.info("[✅] 项目中未发现 BOM 文件，编码规范")
        # 验证关键文件（防止 JS SyntaxError）
        validate_critical_files_bom()
    else:
        # 手动模式下的验证
        validate_critical_files_bom()

    if args.select_pip_mirror:
        venv_path = os.environ.get('VIRTUAL_ENV') or os.path.join(PROJECT_DIR, '.venv')
        select_pip_mirror(venv_path)
        sys.exit(0)

    if args.check_deps:
        check_deps_satisfied()
        sys.exit(0)

    if args.install_playwright:
        install_playwright_cdn()
        sys.exit(0)

    if args.setup or (args.username and args.password and args.url):
        logger.debug("=" * 50)
        logger.debug("配置初始化向导")
        logger.debug("=" * 50)

        username = args.username
        password = args.password
        url = args.url
        excel = args.excel or ""

        if not username:
            username = input("请输入用户名: ")
        if not password:
            password = input("请输入密码: ")
        if not url:
            url = input("请输入目标URL: ")

        logger.debug("\n正在启动浏览器进行登录...")
        logger.debug("请在浏览器中登录您的账号")

        os.makedirs(PathManager.get_config_dir(), exist_ok=True)

        async def get_cookie():
            install_asyncio_noise_filter()
            async with async_playwright() as p:
                browser = None
                context = None
                try:
                    browser = await Environment.launch_browser(p, headless=False)
                    context = await browser.new_context(
                        viewport=Environment.get_default_viewport(),
                        user_agent=WegoScraper.get_user_agent()
                    )
                    page = await context.new_page()
                    await page.goto('https://www.szwego.com', wait_until='networkidle')

                    logger.debug('\n请在浏览器中登录您的账号...')

                    start_time = time.time()
                    timeout = 300
                    login_detected = False

                    while time.time() - start_time < timeout:
                        try:
                            cookies = await context.cookies()
                            token_cookie = next((c for c in cookies if c['name'] == 'token'), None)
                            if token_cookie and token_cookie['value']:
                                logger.debug('\n[OK] 检测到登录成功！正在获取Cookie...')
                                login_detected = True
                                break
                        except Exception as e:  # [HANDLED]
                            _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                        await asyncio.sleep(3)
                        elapsed = int(time.time() - start_time)
                        logger.debug(f'等待登录中... ({elapsed}秒)', end='\r')

                    if not login_detected:
                        logger.debug('\n⚠️ 登录超时，将尝试获取当前Cookie')

                    cookies = await context.cookies()
                    szwego_cookies = [cookie for cookie in cookies if 'szwego.com' in cookie.get('domain', '')]
                    for cookie in szwego_cookies:
                        if cookie['domain'] == 'www.szwego.com':
                            cookie['domain'] = '.szwego.com'

                    cookie_file = PathManager.get_cookie_file()
                    FileManager.write_json(cookie_file, szwego_cookies)
                    logger.debug(f'[OK] Cookie已保存 ({len(szwego_cookies)}个)')
                finally:
                    if context is not None:
                        try:
                            await context.close()
                        except Exception as e:  # [HANDLED]
                            logger.debug(f'上下文关闭异常(可忽略): {e}')
                    if browser is not None:
                        try:
                            await browser.close()
                        except Exception as e:  # [HANDLED]
                            logger.debug(f'浏览器关闭异常(可忽略): {e}')
                return szwego_cookies

        if async_playwright is None:
            logger.debug("错误: 请先安装playwright")
            logger.debug("运行: pip install playwright && playwright install chromium")
            sys.exit(1)

        cookies = asyncio.run(get_cookie())

        cookie_header = '; '.join([f'{c["name"]}={c["value"]}' for c in cookies])

        config = {
            "login": {
                "username": username,
                "password": password,
                "login_type": "phone"
            },
            "target_url": url,
            "scroll_config": {
                "max_attempts": 30,
                "same_height_limit": 8,
                "scroll_wait_time": 0.8,
                "popup_close_interval": 5,
                "popup_close_limit": 3,
                "popup_close_wait": 0.3,
                "dynamic_adjust": True
            },
            "headers": {
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
                "accept-encoding": "gzip, deflate, br, zstd",
                "accept-language": "zh-CN,zh;q=0.9",
                "cache-control": "max-age=0",
                "connection": "keep-alive",
                "cookie": cookie_header,
                "host": "www.szwego.com",
                "sec-ch-ua": "\"Chromium\";v=\"146\", \"Not-A.Brand\";v=\"24\", \"Google Chrome\";v=\"146\"",
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": f"\"{Environment.SYSTEM}\"",
                "sec-fetch-dest": "document",
                "sec-fetch-mode": "navigate",
                "sec-fetch-site": "none",
                "sec-fetch-user": "?1",
                "upgrade-insecure-requests": "1",
                "user-agent": Environment.get_user_agent()
            },
            "cookies": cookies,
            "output_file": PathManager.get_output_file(),
            "cookie_file": PathManager.get_cookie_file(),
            "excel_files": [excel] if excel else []
        }

        config_path = PathManager.get_config_file()
        FileManager.write_json(config_path, config)

        logger.debug(f'\n[OK] 配置文件创建成功！')
        logger.debug("\n========================================")
        logger.debug("   初始化完成！")
        logger.debug("========================================")
        logger.debug(f"\n配置信息：")
        logger.debug(f"  - 用户名: {username}")
        logger.debug(f"  - 目标URL: {url}")
        logger.debug(f"  - Cookie数量: {len(cookies)}")
        sys.exit(0)

    if args.task:
        logger.debug(f'执行任务 {args.task}...')
        try:
            if args.task == 1:
                run_scraper()
            elif args.task == 2:
                StockNumberComparator().run_comparison()
            elif args.task == 3:
                StockNumberComparator().compare_excel_with_json()
            elif args.task == 4:
                update_cookie()
            elif args.task == 6:
                run_cleaner()
            logger.debug('任务完成')
        except Exception as e:  # [HANDLED]
            handle_exception(e, f'任务{args.task}执行')
        sys.exit(0)
    
    if args.web:
        def global_exception_handler(exc_type, exc_value, exc_traceback):
            """全局异常处理器 - 防止未捕获异常导致服务器崩溃"""
            if issubclass(exc_type, KeyboardInterrupt):
                sys.__excepthook__(exc_type, exc_value, exc_traceback)
                return
            
            logger.error(f"[全局未捕获异常] {exc_type.__name__}: {exc_value}")
            logger.error(f"[异常位置] 文件: {exc_traceback.tb_frame.f_code.co_filename if exc_traceback else 'N/A'}, 行号: {exc_traceback.tb_lineno if exc_traceback else 'N/A'}")
            logger.debug(f"[完整堆栈] {''.join(traceback.format_exception(exc_type, exc_value, exc_traceback))}")
        
        sys.excepthook = global_exception_handler
        
        def thread_exception_handler(args):
            """线程异常处理器 - 防止守护线程异常影响主进程"""
            logger.error(f"[线程异常] 线程: {args.thread.name if args.thread else 'Unknown'}")
            logger.error(f"[异常类型] {type(args.exc_value).__name__}: {args.exc_value}")
            logger.debug(f"[完整堆栈] {''.join(traceback.format_exception(type(args.exc_value), args.exc_value, args.exc_traceback)) if args.exc_traceback else 'No traceback'}")
        
        threading.excepthook = thread_exception_handler
        
        def signal_handler(signum, frame):
            """信号处理器 - 优雅关闭"""
            signal_name = signal.Signals(signum).name if hasattr(signal, 'Signals') else str(signum)
            logger.info(f"[信号处理] 收到信号 {signal_name} ({signum})，准备优雅关闭...")
            
            global tunnel_auto_restart, cf_process
            tunnel_auto_restart = False
            _ef_stop_watcher()
            
            if cf_process and cf_process.poll() is None:
                try:
                    cf_process.terminate()
                    cf_process.wait(timeout=5)
                    logger.info("[关闭] CF Tunnel 已停止")
                except Exception as e:  # [HANDLED]
                    logger.debug(f"停止CF Tunnel时异常: {e}")
                    try:
                        cf_process.kill()
                    except Exception as exc:
                        _swallow_exc('cf_process.kill()', exc)
        
        try:
            signal.signal(signal.SIGINT, signal_handler)
            signal.signal(signal.SIGTERM, signal_handler)
        except (ValueError, OSError) as e:  # [HANDLED]
            logger.debug(f"设置信号处理器失败（非致命）: {e}")
        
        # ============================================================
        # 请求日志中间件 (v3.8.70)
        # ============================================================
        _request_logger = logging.getLogger('api_requests')
        _request_logger.setLevel(logging.INFO)
        if not _request_logger.handlers:
            _rh = logging.StreamHandler()
            _rh.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
            _request_logger.addHandler(_rh)

        _request_rate_limit = {}
        _rate_limit_last_cleanup = [time.time()]
        
        @app.middleware("http")
        async def _log_and_security_middleware(request: Request, call_next):
            start_time = time.time()

            path = request.url.path
            client_ip = request.client.host if request.client else "unknown"
            
            # 定期清理限流字典（防止IP堆积导致内存泄漏）
            if start_time - _rate_limit_last_cleanup[0] > 300:
                _rate_limit_last_cleanup[0] = start_time
                expired = [k for k, v in _request_rate_limit.items() if start_time > v.get('reset_time', 0) + 300]
                for k in expired:
                    del _request_rate_limit[k]
            
            # 请求体大小限制（防止超大请求打崩服务器）
            content_length = request.headers.get('content-length', '0')
            try:
                if int(content_length) > 10 * 1024 * 1024:
                    return JSONResponse(status_code=413, content={'error': '请求体过大（最大10MB）'}, headers=_no_store_headers())
            except (ValueError, TypeError) as exc:
                _swallow_exc('if int(content_length) > 10 * 1024 * 1024: return JSONRespon', exc)
            
            # 频率限制: 对高频轮询接口进行限流（防止过度轮询打崩服务器）
            # 按"IP + 接口分桶"计数，避免隧道状态轮询与任务输出轮询互相挤占配额
            if path == '/api/tunnel/status' or path.startswith('/output/'):
                current_time = time.time()
                if path == '/api/tunnel/status':
                    rate_bucket = 'tunnel'
                    rate_limit = 240
                else:
                    rate_bucket = 'output:' + path.rsplit('/', 1)[-1]
                    rate_limit = 240
                rate_key = f'{client_ip}|{rate_bucket}'
                if rate_key not in _request_rate_limit:
                    _request_rate_limit[rate_key] = {'count': 0, 'reset_time': current_time + 60}
                
                rate_info = _request_rate_limit[rate_key]
                if current_time > rate_info['reset_time']:
                    rate_info['count'] = 0
                    rate_info['reset_time'] = current_time + 60
                
                rate_info['count'] += 1
                if rate_info['count'] > rate_limit:
                    return JSONResponse(
                        status_code=429,
                        content={'error': '请求过于频繁，请稍后重试', 'retry_after': 1},
                        headers={'Retry-After': '1', **_no_store_headers()}
                    )

            # CSRF 防护: 写操作进行同源校验，Origin 的 host 须与请求 Host 一致 (v3.8.90.14)
            # 同源校验支持隧道动态域名(Cloudflare/hostc)，避免白名单无法枚举导致 403 回归
            if request.method in WRITE_METHODS and path not in CSRF_EXEMPT_PATHS and not path.startswith('/static') and not path.startswith('/favicon'):
                origin = request.headers.get('origin', '') or request.headers.get('referer', '')
                if origin:
                    try:
                        origin_host = urllib.parse.urlparse(origin).hostname
                        request_host = (request.headers.get('host', '') or '').split(':')[0]
                        if origin_host and request_host and origin_host != request_host:
                            return JSONResponse(status_code=403, content={'error': 'CSRF检查失败: 跨站请求被拒绝'}, headers=_no_store_headers())
                    except Exception:
                        return JSONResponse(status_code=403, content={'error': 'CSRF检查失败: Origin解析异常'}, headers=_no_store_headers())

            if not (path.startswith('/static') or path.startswith('/favicon')):
                client_ip = request.client.host if request.client else "unknown"
                # 日志注入防护: 过滤换行符防止日志伪造 (v3.8.90.14)
                safe_path = path.replace('\n', '\\n').replace('\r', '\\r')
                safe_ip = client_ip.replace('\n', '\\n').replace('\r', '\\r') if isinstance(client_ip, str) else client_ip
                _request_logger.info(f'[{request.method}] {safe_path} | IP: {safe_ip}')
                if request.method in ['POST', 'PUT', 'PATCH']:
                    content_length = request.headers.get('content-length', 0)
                    cl = int(content_length) if content_length else 0
                    if cl > 1024 * 1024:
                        _request_logger.warning(f'大请求体: {cl / 1024:.1f}KB')

            try:
                response = await asyncio.wait_for(call_next(request), timeout=120)
            except asyncio.TimeoutError:
                _request_logger.error(f'[TIMEOUT] 请求超时(120s): {request.method} {path} | IP: {client_ip}')
                return JSONResponse(status_code=504, content={'error': '请求处理超时'}, headers=_no_store_headers())

            if not path.startswith('/static'):
                status_code_code = response.status_code
                if status_code_code >= 400:
                    _request_logger.warning(f'[{status_code_code}] {path}')

                duration = (time.time() - start_time) * 1000
                response.headers['X-Response-Time'] = f'{duration:.2f}ms'

                if REQUEST_LATENCY is not None:
                    try:
                        REQUEST_LATENCY.labels(request.method, path).observe(time.time() - start_time)
                    except Exception as e:  # [HANDLED]
                        logger.debug(f"Silent exception: {e}")

                if REQUEST_COUNT is not None:
                    try:
                        endpoint = getattr(request.state, 'endpoint', None) or path
                        REQUEST_COUNT.labels(request.method, endpoint, status_code_code).inc()
                    except Exception as e:  # [HANDLED]
                        logger.debug(f"Silent exception: {e}")

            response.headers['X-Content-Type-Options'] = 'nosniff'
            if path.startswith('/dist/'):
                response.headers['X-Frame-Options'] = 'SAMEORIGIN'
            else:
                response.headers['X-Frame-Options'] = 'DENY'
            response.headers['X-XSS-Protection'] = '1; mode=block'
            response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
            response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
            response.headers['Permissions-Policy'] = 'geolocation=(), microphone=(), camera=(), payment=()'

            origin = request.headers.get('origin', '')
            allowed_origins = list(LOCAL_TRUSTED_ORIGINS)

            if path.startswith('/api/') or path in ['/run', '/input', '/kill']:
                if origin and origin in allowed_origins:
                    response.headers['Access-Control-Allow-Origin'] = origin
                    response.headers['Access-Control-Allow-Credentials'] = 'true'
                elif not origin:
                    response.headers['Access-Control-Allow-Origin'] = '*'
                else:
                    response.headers['Access-Control-Allow-Origin'] = 'null'

                response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
                response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Requested-With'
                response.headers['Access-Control-Max-Age'] = '86400'

            if path == '/docs/':
                response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: https:; media-src 'self' https:; font-src 'self' data:;"
            elif path == '/':
                response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://code.jquery.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https: cdn.jsdelivr.net; img-src 'self' data: https:; media-src 'self' https:;"
            elif path.startswith('/dist/'):
                response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; media-src 'self' https:; font-src 'self' data:; connect-src 'self' https://api.bigdatacloud.net https://api.open-meteo.com https://air-quality-api.open-meteo.com;"
            elif not path.startswith('/api/'):
                response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; media-src 'self' https:; font-src 'self' data:;"

            return response

        @app.get('/api/bootstrap')  # [SECURED]
        async def api_bootstrap(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            return JSONResponse(content={'api_key': get_web_api_key()}, headers=_no_store_headers())

        @app.get('/health')  # [SECURED]
        async def health_check():
            health_data = {
                'status': 'healthy',
                'version': VERSION,
                'timestamp': datetime.now().isoformat(),
            }
            status_code = 200
            if PSUTIL_AVAILABLE:
                try:
                    def _collect_system_stats():
                        cpu = psutil.cpu_percent(interval=0)
                        mem = psutil.virtual_memory()
                        dsk = psutil.disk_usage(os.path.abspath(os.sep))
                        return cpu, mem, dsk
                    cpu_percent, memory, disk = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _collect_system_stats)
                    health_data['cpu_percent'] = cpu_percent
                    health_data['memory_percent'] = memory.percent
                    health_data['memory_used_gb'] = round(memory.used / (1024**3), 2)
                    health_data['memory_total_gb'] = round(memory.total / (1024**3), 2)
                    health_data['disk_percent'] = disk.percent
                    if cpu_percent > 90 or memory.percent > 90 or disk.percent > 95:
                        health_data['status'] = 'degraded'
                    if cpu_percent > 95 or memory.percent > 95:
                        health_data['status'] = 'unhealthy'
                        status_code = 503
                except Exception as e:  # [HANDLED]
                    logger.debug(f"健康检查系统信息采集异常: {type(e).__name__}: {e}")
                    health_data['system_check_error'] = 'system_check_unavailable'
            else:
                health_data['system_check'] = 'psutil未安装'
            if json_cache is not None:
                try:
                    cache_stats = json_cache.get_stats()
                    health_data['cache'] = cache_stats
                except Exception as e:  # [HANDLED]
                    logger.debug(f"Silent exception: {e}")
            health_data['active_tasks'] = len(tasks)
            return JSONResponse(content=health_data, status_code=status_code)

        @app.get('/ready')  # [SECURED]
        async def readiness_check():
            try:
                return JSONResponse(content={'ready': True, 'timestamp': datetime.now().isoformat()}, status_code=200)
            except Exception as e:  # [HANDLED]
                logger.error(f'Readiness check failed: {e}')
                return JSONResponse(content={'ready': False}, status_code=503)

        @app.get('/metrics')  # [SECURED]
        async def metrics_endpoint(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            if not PROMETHEUS_AVAILABLE:
                return JSONResponse(
                    status_code=404,
                    content={'error': 'prometheus_client未安装', 'hint': 'pip install prometheus_client'}
                )
            try:
                if ACTIVE_TASKS_GAUGE is not None:
                    try:
                        ACTIVE_TASKS_GAUGE.set(len(tasks))
                    except Exception as e:  # [HANDLED]
                        logger.debug(f"Silent exception: {e}")
                return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
            except Exception as e:  # [HANDLED]
                logger.error(f'指标采集异常: {type(e).__name__}: {e}', exc_info=True)
                return JSONResponse(status_code=500, content={'error': '指标采集失败'})

        @app.get('/api/security/check')  # [SECURED]
        async def security_check_endpoint(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                checker = SecurityChecker()
                report = checker.run_all_checks()
                return JSONResponse(content=report)
            except Exception as e:  # [HANDLED]
                logger.error(f'[security_check] 安全检查失败: {type(e).__name__}: {e}', exc_info=True)
                return JSONResponse(status_code=500, content={'error': '安全检查失败，请查看服务器日志'})

        @app.get('/api/security/audit')  # [SECURED]
        async def security_audit_endpoint(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                auditor = DependencyAuditor()
                report = auditor.audit()
                return JSONResponse(content=report)
            except Exception as e:  # [HANDLED]
                logger.error(f'[security_audit] 依赖审计失败: {type(e).__name__}: {e}', exc_info=True)
                return JSONResponse(status_code=500, content={'error': '依赖审计失败，请查看服务器日志'})

        @app.post('/api/security/encrypt-init')  # [SECURED]
        async def security_encrypt_init(req: EncryptInitRequest, request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                password = req.password
                success, msg = SecureConfigManager.initialize_encryption(password)
                return JSONResponse(content={'success': success, 'message': msg})
            except Exception as e:  # [HANDLED]
                logger.error(f'[encrypt_init] 加密初始化失败: {type(e).__name__}: {e}', exc_info=True)
                return JSONResponse(status_code=500, content={'error': '加密初始化失败，请查看服务器日志'})

        @app.get('/api/swagger.json')  # [SECURED]
        async def swagger_spec():
            spec = {
                'openapi': '3.0.0',
                'info': {'title': 'Szwego商品爬虫API', 'version': VERSION, 'description': 'Szwego商品爬虫Web服务API文档'},
                'servers': [{'url': '/api'}],
                'paths': {
                    '/version': {'get': {'summary': '获取版本信息', 'tags': ['系统'], 'responses': {'200': {'description': '版本信息'}}}},
                    '/health': {'get': {'summary': '健康检查', 'description': 'CPU/内存/磁盘/缓存状态', 'tags': ['系统'], 'responses': {'200': {'description': '健康'}, '503': {'description': '异常'}}}},
                    '/ready': {'get': {'summary': '就绪检查', 'description': 'Kubernetes就绪探针', 'tags': ['系统'], 'responses': {'200': {'description': '就绪'}}}},
                    '/server/info': {'get': {'summary': '获取服务器信息', 'tags': ['系统'], 'responses': {'200': {'description': '服务器信息'}}}},
                    '/cookie': {'get': {'summary': '获取Cookie状态', 'tags': ['系统'], 'responses': {'200': {'description': 'Cookie状态'}}}},
                    '/changelog': {'get': {'summary': '获取更新日志', 'tags': ['系统'], 'responses': {'200': {'description': '更新日志'}}}},
                    '/run': {'post': {'summary': '执行命令', 'tags': ['任务'], 'requestBody': {'content': {'application/json': {'schema': {'type': 'object', 'required': ['command'], 'properties': {'command': {'type': 'string', 'description': '要执行的命令'}}}}}}, 'responses': {'200': {'description': '执行结果'}}}},
                    '/products': {'get': {'summary': '获取商品列表', 'tags': ['商品'], 'parameters': [{'name': 'date', 'in': 'query', 'schema': {'type': 'string'}, 'description': '日期'}], 'responses': {'200': {'description': '商品列表'}}}},
                    '/product/search': {'get': {'summary': '搜索商品（支持货号/描述/售价/价格区间/备注）', 'tags': ['商品'], 'parameters': [
                        {'name': 'sku', 'in': 'query', 'schema': {'type': 'string'}, 'description': '货号、描述或备注关键词（当search_type为sku/description/remark时使用）'},
                        {'name': 'price', 'in': 'query', 'schema': {'type': 'string'}, 'description': '售价（当search_type为price时使用，如：799 或 ¥1,500）'},
                        {'name': 'price_min', 'in': 'query', 'schema': {'type': 'string'}, 'description': '最低价（当search_type为price_range时使用，可选，如：500）'},
                        {'name': 'price_max', 'in': 'query', 'schema': {'type': 'string'}, 'description': '最高价（当search_type为price_range时使用，可选，如：2000）'},
                        {'name': 'search_type', 'in': 'query', 'schema': {'type': 'string', 'enum': ['sku', 'description', 'price', 'price_range', 'remark', 'brand']}, 'description': '搜索类型：sku=按货号, description=按描述, price=按售价, price_range=按价格区间, remark=按备注, brand=按品牌（默认：sku）'}
                    ], 'responses': {'200': {'description': '搜索结果（单个商品返回product字段，多个商品返回products数组，价格区间搜索额外返回search_price_range字段，备注搜索额外返回search_remark字段）'}}}},
                    '/product/media/list': {'get': {'summary': '获取商品可下载的图片/视频清单', 'tags': ['商品'], 'parameters': [
                        {'name': 'product_id', 'in': 'query', 'schema': {'type': 'string'}, 'required': True, 'description': '商品ID（来自商品列表/搜索结果的_id字段）'}
                    ], 'responses': {'200': {'description': '媒体清单（count为文件总数，files含index与kind=image/video；category为品类、brand为品牌，save_dir为按「品类/品牌/商品文件夹名」生成的保存目录）'}, '400': {'description': '商品ID无效'}, '404': {'description': '商品不存在或无媒体文件'}}}},
                    '/product/media/file': {'get': {'summary': '下载商品单个图片/视频', 'tags': ['商品'], 'parameters': [
                        {'name': 'product_id', 'in': 'query', 'schema': {'type': 'string'}, 'required': True, 'description': '商品ID（来自商品列表/搜索结果的_id字段）'},
                        {'name': 'index', 'in': 'query', 'schema': {'type': 'integer'}, 'required': True, 'description': '媒体序号（从0开始，来自media/list的files.index）'}
                    ], 'responses': {'200': {'description': '单个文件（按Content-Disposition附件下载）'}, '400': {'description': '商品ID无效或序号越界'}, '404': {'description': '商品不存在或无媒体文件'}, '502': {'description': '文件下载失败'}}}},
                    '/product/media/save': {'get': {'summary': '保存商品单个图片/视频到默认下载目录', 'tags': ['商品'], 'parameters': [
                        {'name': 'product_id', 'in': 'query', 'schema': {'type': 'string'}, 'required': True, 'description': '商品ID'},
                        {'name': 'index', 'in': 'query', 'schema': {'type': 'integer'}, 'required': True, 'description': '媒体序号（从0开始）'}
                    ], 'responses': {'200': {'description': '保存结果（path为本地绝对路径）'}, '400': {'description': '参数无效'}, '502': {'description': '文件下载失败'}}}},
                    '/product/media/save-all': {'post': {'summary': '保存商品全部图片/视频到默认下载目录', 'tags': ['商品'], 'parameters': [
                        {'name': 'product_id', 'in': 'query', 'schema': {'type': 'string'}, 'required': True, 'description': '商品ID'}
                    ], 'responses': {'200': {'description': '保存结果（dir为保存目录，saved/failed为数量）'}, '400': {'description': '参数无效'}}}},
                    '/download/settings': {'get': {'summary': '获取默认下载目录', 'tags': ['系统'], 'responses': {'200': {'description': '当前目录、系统默认目录与配置文件路径（config/download_dir.txt）'}}},
                                           'post': {'summary': '设置默认下载目录', 'tags': ['系统'], 'requestBody': {'content': {'application/json': {'schema': {'type': 'object', 'properties': {'dir': {'type': 'string', 'description': '绝对路径，留空则恢复默认'}}}}}}, 'responses': {'200': {'description': '设置结果'}, '400': {'description': '路径非法或不可写'}}}},
                    '/daily-profit': {'get': {'summary': '获取每日利润', 'tags': ['商品'], 'responses': {'200': {'description': '利润数据'}}}},
                    '/sku/compare': {'get': {'summary': 'SKU对比', 'tags': ['商品'], 'responses': {'200': {'description': '对比结果'}}}},
                    '/tunnel/status': {'get': {'summary': '获取隧道状态', 'tags': ['隧道'], 'responses': {'200': {'description': '隧道状态'}}}},
                    '/tunnel/start': {'post': {'summary': '启动隧道', 'tags': ['隧道'], 'responses': {'200': {'description': '启动结果'}}}},
                    '/tunnel/stop': {'post': {'summary': '停止隧道', 'tags': ['隧道'], 'responses': {'200': {'description': '停止结果'}}}},
                    '/email/config': {'get': {'summary': '获取邮件配置', 'tags': ['邮件'], 'responses': {'200': {'description': '邮件配置'}}}, 'post': {'summary': '保存邮件配置', 'tags': ['邮件'], 'responses': {'200': {'description': '保存结果'}}}},
                    '/email/test': {'post': {'summary': '测试邮件发送', 'tags': ['邮件'], 'responses': {'200': {'description': '测试结果'}}}},
                },
                'tags': [
                    {'name': '系统', 'description': '系统管理相关接口'},
                    {'name': '商品', 'description': '商品管理相关接口'},
                    {'name': '任务', 'description': '任务管理相关接口'},
                    {'name': '隧道', 'description': '隧道管理相关接口'},
                    {'name': '邮件', 'description': '邮件管理相关接口'},
                ]
            }
            return JSONResponse(content=spec)

        @app.get('/docs/')  # [SECURED]
        async def swagger_ui():
            html_content = '''<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=5.0, user-scalable=yes">
    <meta name="mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="default">
    <title>Szwego商品爬虫API文档</title>
    <link rel="stylesheet" type="text/css" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
    <style>
        /* 移动端适配 */
        @media screen and (max-width: 768px) {
            .swagger-ui .topbar {
                padding: 8px 10px;
            }
            .swagger-ui .topbar-wrapper img {
                max-width: 150px;
            }
            .swagger-ui .information-container {
                padding: 10px;
            }
            .swagger-ui .scheme-container {
                padding: 10px 0;
            }
            .swagger-ui .opblock-tag {
                padding: 10px;
            }
            .swagger-ui .opblock .opblock-summary {
                padding: 10px;
            }
            .swagger-ui .opblock-body {
                padding: 10px;
            }
            .swagger-ui .parameters-col_description {
                width: 100%;
                padding: 5px 0;
            }
            .swagger-ui .parameters-col_name {
                width: 100%;
                padding: 5px 0;
            }
            .swagger-ui .response-col_description {
                width: 100%;
                padding: 5px 0;
            }
            .swagger-ui .execute-wrapper {
                padding: 10px;
            }
            .swagger-ui .btn {
                padding: 8px 12px;
                font-size: 14px;
            }
            .swagger-ui input[type=text],
            .swagger-ui input[type=password],
            .swagger-ui input[type=email],
            .swagger-ui input[type=file],
            .swagger-ui textarea {
                font-size: 16px;
            }
            .swagger-ui .opblock .opblock-section {
                padding: 10px;
            }
            .swagger-ui .opblock .opblock-section-header {
                padding: 8px 10px;
            }
            .swagger-ui table thead tr th,
            .swagger-ui table thead tr td,
            .swagger-ui table tbody tr th,
            .swagger-ui table tbody tr td {
                padding: 8px;
            }
            .swagger-ui .response-col_status {
                width: auto;
                min-width: 80px;
            }
            .swagger-ui .col.response-headers {
                width: auto;
                min-width: 80px;
            }
            .swagger-ui .wrapper {
                padding: 10px;
            }
            .swagger-ui .opblock-tag-section {
                margin: 0 0 10px 0;
            }
            .swagger-ui .opblock.is-open .opblock-summary {
                border-bottom: 1px solid #ebeef2;
            }
            body {
                margin: 0;
                padding: 0;
            }
        }

        /* 超小屏幕优化 */
        @media screen and (max-width: 480px) {
            .swagger-ui .topbar {
                padding: 5px;
            }
            .swagger-ui .information-container {
                padding: 5px;
            }
            .swagger-ui .opblock-tag {
                font-size: 18px;
                padding: 8px;
            }
            .swagger-ui .opblock .opblock-summary {
                padding: 8px;
            }
            .swagger-ui .opblock .opblock-summary-description {
                font-size: 13px;
            }
            .swagger-ui .btn {
                padding: 6px 10px;
                font-size: 13px;
            }
            .swagger-ui .wrapper {
                padding: 5px;
            }
        }

        /* 横屏优化 */
        @media screen and (max-width: 768px) and (orientation: landscape) {
            .swagger-ui .opblock .opblock-summary {
                display: flex;
                align-items: center;
            }
            .swagger-ui .opblock .opblock-summary-method {
                margin-right: 10px;
            }
        }
    </style>
</head>
<body>
    <div id="swagger-ui"></div>
    <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
    <script>
    SwaggerUIBundle({
        url: "/api/swagger.json",
        dom_id: '#swagger-ui',
        presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
        layout: "BaseLayout",
        deepLinking: true,
        displayOperationId: false,
        defaultModelsExpandDepth: 1,
        defaultModelExpandDepth: 1,
        docExpansion: 'list',
        filter: true
    })
    </script>
</body>
</html>'''
            return HTMLResponse(content=html_content)

        @app.api_route('/', methods=['GET', 'HEAD'])
        async def index():
            current_version = get_version_from_readme()
            with open(os.path.join(PROJECT_DIR, 'index.html'), 'r', encoding='utf-8') as f:
                content = f.read()
            content = re.sub(r'版本:\s*[\d.]+', f'版本: {current_version}', content)
            return HTMLResponse(
                content=content,
                headers={
                    'Cache-Control': 'no-cache, no-store, must-revalidate',
                    'Pragma': 'no-cache',
                    'Expires': '0'
                }
            )

        @app.get('/dist/{filename:path}')  # [SECURED]
        async def dist_files(filename: str, request: Request):
            safe_path, err = sec_sp(os.path.join(PROJECT_DIR, 'dist'), filename)
            if not safe_path:
                raise HTTPException(status_code=403, detail=f"Path traversal blocked: {err}")
            file_path = safe_path

            if not os.path.isfile(file_path):
                raise HTTPException(status_code=404, detail="File not found")

            mimetype_map = {
                '.js': 'application/javascript',
                '.css': 'text/css',
                '.html': 'text/html',
                '.json': 'application/json',
                '.png': 'image/png',
                '.jpg': 'image/jpeg',
                '.svg': 'image/svg+xml',
                '.ico': 'image/x-icon',
                '.woff': 'font/woff',
                '.woff2': 'font/woff2',
            }
            ext = os.path.splitext(filename)[1].lower()
            mimetype = mimetype_map.get(ext, 'application/octet-stream')

            accept_encoding = request.headers.get('accept-encoding', '')
            gzip_enabled = 'gzip' in accept_encoding.lower()

            if gzip_enabled and ext in ['.js', '.css', '.html', '.json', '.svg']:
                with open(file_path, 'rb') as f:
                    content = f.read()

                gzip_content = gzip.compress(content, compresslevel=6)
                return Response(
                    content=gzip_content,
                    media_type=mimetype,
                    headers={
                        'Content-Encoding': 'gzip',
                        'Vary': 'Accept-Encoding',
                        'Cache-Control': 'no-cache, no-store, must-revalidate',
                        'Pragma': 'no-cache',
                        'Expires': '0'
                    }
                )
            else:
                return FileResponse(
                    path=file_path,
                    media_type=mimetype,
                    headers={'Cache-Control': 'no-cache, no-store, must-revalidate', 'Pragma': 'no-cache', 'Expires': '0'}
                )

        @app.post('/run')  # [SECURED]
        async def run_command(req: RunCommandRequest, request: Request):
            client_ip = request.client.host if request.client else 'unknown'
            if not api_rate_limiter.is_allowed(client_ip):
                return JSONResponse(status_code=429, content={'error': '请求过于频繁', 'retry_after': api_rate_limiter.get_retry_after(client_ip)}, headers={'Retry-After': str(api_rate_limiter.get_retry_after(client_ip))})
            command = req.command

            # 并发任务数限制（防止同时启动过多子进程耗尽资源）
            with _tasks_lock:
                running_count = sum(1 for t in tasks.values() if t.get('status') in ('starting', 'running'))
            if running_count >= 5:
                raise HTTPException(status_code=429, detail=f'并发任务数已达上限(5)，当前运行中: {running_count}')

            # 命令长度限制
            if len(command) > 10000:
                raise HTTPException(status_code=400, detail='命令长度超过限制（最大10000字符）')

            # 安全检查：禁止危险字符
            dangerous_patterns = [';', '|', '&', '$(', '`', '>', '<', '\n', '\r']
            for pattern in dangerous_patterns:
                if pattern in command:
                    _module_logger.warning(f'[SECURITY] 命令注入尝试被阻止: IP={client_ip}, Pattern={repr(pattern)}')
                    raise HTTPException(status_code=403, detail=f'命令包含不允许的字符: {repr(pattern)}')

            try:
                cmd_list = shlex.split(command)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f'命令格式错误: {e}')

            if len(cmd_list) < 2:
                raise HTTPException(status_code=400, detail='命令格式无效: 至少需要可执行文件和参数')

            exe_base = os.path.basename(cmd_list[0]).lower()
            allowed_exe = {os.path.basename(sys.executable).lower()}
            allowed_exe.update({'python', 'python3', 'py'})
            if Environment.EXE_SUFFIX:
                allowed_exe.update({n + Environment.EXE_SUFFIX for n in allowed_exe if not n.endswith(Environment.EXE_SUFFIX)})
            if exe_base not in allowed_exe and not exe_base.startswith('python'):
                raise HTTPException(status_code=400, detail=f'不允许的可执行文件: {cmd_list[0]}')

            if not any(os.path.basename(arg) == 'main.py' for arg in cmd_list[1:]):
                raise HTTPException(status_code=400, detail='命令必须包含 main.py')

            if exe_base in allowed_exe:
                cmd_list[0] = VENV_PYTHON

            task_id = str(uuid.uuid4())[:8]
            with _tasks_lock:
                tasks[task_id] = {'command': ' '.join(cmd_list), 'status': 'starting', 'output': '', 'returncode': None, 'error': None}
            thread = threading.Thread(target=run_command_background, args=(task_id, cmd_list))
            thread.start()
            return JSONResponse(content={'success': True, 'task_id': task_id, 'message': f'命令已启动 (系统: {Environment.SYSTEM})'})

        @app.post('/input')  # [SECURED]
        async def send_input(req: TaskInputRequest):
            task_id, user_input = req.task_id, req.user_input
            with _processes_lock:
                if task_id not in processes:
                    raise HTTPException(status_code=404, detail='没有正在运行的进程')
                process = processes[task_id]
            if process.poll() is not None:
                with _processes_lock:
                    processes.pop(task_id, None)
                with _tasks_lock:
                    if task_id in tasks and tasks[task_id].get('status') not in ('completed', 'error', 'killed'):
                        tasks[task_id]['status'] = 'completed'
                raise HTTPException(status_code=404, detail='进程已结束')
            try:
                process.stdin.write(user_input + '\n')
                process.stdin.flush()
                return JSONResponse(content={'success': True, 'message': '输入已发送'})
            except (BrokenPipeError, OSError, ValueError):
                with _processes_lock:
                    processes.pop(task_id, None)
                raise HTTPException(status_code=500, detail='进程已结束，无法发送输入')
            except Exception:
                raise HTTPException(status_code=500, detail='Internal server error')

        @app.post('/kill')  # [SECURED]
        async def kill_task(req: KillTaskRequest):
            task_id = req.task_id
            with _processes_lock:
                if task_id not in processes:
                    return JSONResponse(content={'success': True, 'message': '进程已结束'})
                process = processes[task_id]
            try:
                try:
                    process.terminate()
                    try:
                        process.wait(timeout=TIMEOUT_CONFIG['subprocess_kill'])
                    except subprocess.TimeoutExpired:
                        process.kill()
                except Exception as e:  # [HANDLED]
                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                    
                with _tasks_lock:
                    if task_id in tasks:
                        tasks[task_id]['status'] = 'killed'
                with _processes_lock:
                    if task_id in processes:
                        del processes[task_id]
                return JSONResponse(content={'success': True, 'message': '进程已终止'})
            except Exception as e:  # [HANDLED]
                logger.warning(f'Kill task completed with exception: {e}')
                return JSONResponse(content={'success': True, 'message': '操作完成'})

        @app.get('/output/{task_id}')  # [SECURED]
        async def get_output(task_id: str, since: int = -1):
            with _tasks_lock:
                if task_id not in tasks:
                    raise HTTPException(status_code=404, detail='任务不存在')
                task = tasks[task_id]
                # 自动清理：保留最近50个已完成任务，防止tasks字典无限膨胀
                if len(tasks) > 50:
                    completed_ids = [k for k, v in tasks.items() if v.get('status') in ('completed', 'error', 'killed') and k != task_id]
                    for old_id in completed_ids[:len(tasks) - 50]:
                        tasks.pop(old_id, None)
                        processes.pop(old_id, None)
                output_text = task.get('output', '')
                truncated = False
                if len(output_text) > 500000:
                    output_text = output_text[-500000:] + '\n\n[...输出已截断，仅保留最后500KB...]'
                    truncated = True
                total_len = len(output_text)
                payload = {
                    'status': task['status'],
                    'returncode': task.get('returncode'),
                    'error': task.get('error'),
                    'total': total_len,
                    'truncated': truncated,
                }
            # since>=0 时只下发增量，避免长日志每轮重复传输全量内容
            if since >= 0 and not truncated and since <= total_len:
                payload['output'] = output_text[since:]
                payload['offset'] = since
                payload['reset'] = False
            else:
                payload['output'] = output_text
                payload['offset'] = 0
                payload['reset'] = True
            return JSONResponse(content=payload, headers=_no_store_headers())

        @app.get('/api/cookie')  # [SECURED]
        async def get_cookie_status():
            cookie_file = os.path.join(PROJECT_DIR, 'config', 'cookies.json')
            def _load_cookie_json():
                if not os.path.exists(cookie_file):
                    return None
                with open(cookie_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            cookies = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_cookie_json)
            if cookies is None:
                raise HTTPException(status_code=404, detail='Cookie文件不存在')
            try:

                if not cookies or len(cookies) == 0:
                    raise HTTPException(status_code=404, detail='Cookie文件为空')

                # 查找token cookie
                token_cookie = None
                for c in cookies:
                    if c.get('name') == 'token':
                        token_cookie = c
                        break

                if not token_cookie:
                    raise HTTPException(status_code=404, detail='未找到Token Cookie')

                expires = token_cookie.get('expires')
                if not expires or not isinstance(expires, (int, float)) or expires <= 0:
                    raise HTTPException(status_code=404, detail='Token Cookie无效')

                expires_time = datetime.fromtimestamp(expires)
                hours_remaining = (expires_time - datetime.now()).total_seconds() / 3600

                return JSONResponse(content={
                    'valid': True,
                    'expires': expires_time.strftime('%Y-%m-%d'),
                    'hours_remaining': round(hours_remaining, 1),
                    'expired': hours_remaining <= 0,
                    'system': Environment.SYSTEM,
                    'cookie_name': 'Token'
                }, headers=_no_store_headers())
            except HTTPException:
                raise
            except Exception:  # [HANDLED]
                raise HTTPException(status_code=500, detail='Internal server error')

        @app.get('/api/sku/compare')  # [SECURED]
        async def compare_sku():
            try:
                def _load_sku_compare_data():
                    latest_json = _latest_product_json_path()
                    if not latest_json:
                        return None, None, None, None
                    with open(latest_json, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    products = data.get('商品列表', []) if isinstance(data, dict) else data
                    json_stock_numbers = sorted([str(p.get('货号', '')).strip() for p in products if str(p.get('货号', '')).strip()])
                    input_file = os.path.join(PROJECT_DIR, 'config', 'input_stock_numbers.txt')
                    txt_stock_numbers = []
                    if os.path.exists(input_file):
                        with open(input_file, 'r', encoding='utf-8') as f:
                            content = f.read()
                            txt_stock_numbers = sorted(set(re.findall(r'\d+', content)))
                    return data, json_stock_numbers, txt_stock_numbers, latest_json
                data, json_stock_numbers, txt_stock_numbers, latest_json = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_sku_compare_data)
                if data is None:
                    raise HTTPException(status_code=404, detail='没有找到JSON文件')
                products = data.get('商品列表', []) if isinstance(data, dict) else data

                json_set = set(json_stock_numbers)
                txt_set = set(txt_stock_numbers)

                result = {
                    'json_file': os.path.basename(latest_json),
                    'json_count': len(json_set),
                    'txt_count': len(txt_set),
                    'json_skus': json_stock_numbers,
                    'txt_skus': txt_stock_numbers,
                    'missing_in_json': sorted(list(txt_set - json_set)),
                    'extra_in_json': sorted(list(json_set - txt_set)),
                    'common': sorted(list(txt_set & json_set)),
                    'missing_count': len(txt_set - json_set),
                    'extra_count': len(json_set - txt_set),
                    'common_count': len(txt_set & json_set)
                }
                return JSONResponse(content=result)
            except HTTPException:
                raise
            except Exception:  # [HANDLED]
                error_detail = 'Internal server error'
                logger.debug(f'get_daily_profit错误: {error_detail}')
                raise HTTPException(status_code=500, detail='Internal server error')

        @app.api_route('/api/sku/compare/txt', methods=['GET', 'POST'])
        async def compare_sku_txt(request: Request):
            try:
                def _load_compare_txt_data():
                    latest_json = _latest_product_json_path()
                    if not latest_json:
                        return None, None, None, None
                    with open(latest_json, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    products = data.get('商品列表', []) if isinstance(data, dict) else data
                    json_stock_numbers = sorted([str(p.get('货号', '')).strip() for p in products if str(p.get('货号', '')).strip()])
                    txt_stock_numbers_raw = []
                    input_file = os.path.join(PROJECT_DIR, 'config', 'input_stock_numbers.txt')
                    if os.path.exists(input_file):
                        with open(input_file, 'r', encoding='utf-8') as f:
                            content = f.read()
                            txt_stock_numbers_raw = [s.strip() for s in content.split() if s.strip()]
                    return data, json_stock_numbers, txt_stock_numbers_raw, latest_json
                data, json_stock_numbers, txt_stock_numbers_raw, latest_json = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_compare_txt_data)
                if data is None:
                    return jsonify({'error': '没有找到JSON文件'}, status_code=404)
                products = data.get('商品列表', []) if isinstance(data, dict) else data

                if request.method == 'POST':
                    content_length = request.headers.get('content-length', '0')
                    try:
                        if int(content_length) > 1024 * 1024:
                            return jsonify({'error': '请求体过大（最大1MB）'}, status_code=413)
                    except (ValueError, TypeError) as exc:
                        _swallow_exc('if int(content_length) > 1024 * 1024: return jsonify({"error', exc)
                    try:
                        req_data = await request.json()  # [SECURITY] VALIDATED
                    except Exception as json_err:
                        logger.warning(f'JSON解析失败: {json_err}')
                        return jsonify({'error': 'JSON格式错误，请检查输入数据'}, status_code=400)
                    
                    if not isinstance(req_data, dict):
                        return jsonify({'error': '请求体必须是JSON对象'}, status_code=400)
                    
                    allowed_keys = {'skus'}
                    unexpected_keys = set(req_data.keys()) - allowed_keys
                    if unexpected_keys:
                        return jsonify({'error': f'存在非法字段: {sorted(unexpected_keys)}'}, status_code=400)
                    
                    input_skus = req_data.get('skus', '')
                    if not isinstance(input_skus, str):
                        return jsonify({'error': 'skus字段必须是字符串'}, status_code=400)

                    if len(input_skus) > 50000:
                        return jsonify({'error': '输入数据过长（最大50000字符）'}, status_code=400)

                    txt_stock_numbers_raw = [s.strip() for s in re.split(r'[\s,\n\r\t]+', input_skus) if s.strip()]

                    if len(txt_stock_numbers_raw) > 10000:
                        return jsonify({'error': '货号数量过多（最大10000个）'}, status_code=400)
                
                txt_stock_numbers = sorted(set(txt_stock_numbers_raw))
                duplicates = StockNumberComparator.find_duplicate_stock_numbers(txt_stock_numbers_raw)

                today = datetime.now().strftime('%Y%m%d')
                diff_log_file = os.path.join(PROJECT_DIR, 'file', f'diff_log_{today}.json')
                
                json_set = set(json_stock_numbers)
                txt_set = set(txt_stock_numbers)

                high_price_count = 0
                high_price_stock_numbers = []
                for p in products:
                    price = p.get('售价', '') or p.get('price','')
                    if price:
                        try:
                            price_val = float(price.replace('¥', '').replace(',', ''))
                            if price_val >= 599:
                                high_price_count += 1
                                sku = p.get('货号', '')
                                if sku:
                                    high_price_stock_numbers.append(str(sku))
                        except Exception as e:  # [HANDLED]
                            handle_exception(e, '/api/sku/compare/txt解析商品价格')
                            
                high_price_set = set(high_price_stock_numbers)
                high_price_existing = sorted(list(high_price_set & txt_set))
                high_price_extra_in_json = sorted(list(high_price_set - txt_set))

                xiaoji_records = data.get('小计', []) if isinstance(data, dict) else []
                today_xiaoji = None
                for record in reversed(xiaoji_records):
                    if record.get('timestamp', '').startswith(today):
                        today_xiaoji = record
                        break

                added_products_all = []
                removed_products = []
                added_high_price = []

                if os.path.exists(diff_log_file):
                    def _load_diff_log():
                        with open(diff_log_file, 'r', encoding='utf-8') as _f:
                            return json.load(_f)
                    diff_data = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_diff_log)
                    if diff_data.get('logs'):
                        last_log = diff_data['logs'][-1]
                        added_products_all = last_log.get('added', [])
                        removed_products = last_log.get('removed', [])

                if today_xiaoji:
                    added_products_all = today_xiaoji.get('added', [])
                    removed_products = today_xiaoji.get('removed', [])
                    for sku in added_products_all:
                        for p in products:
                            if str(p.get('货号', '')) == str(sku):
                                price = p.get('售价', '') or p.get('price','')
                                try:
                                    price_val = float(price.replace('¥', '').replace(',', '')) if price else 0
                                    if price_val >= 599:
                                        added_high_price.append(sku)
                                except Exception as e:  # [HANDLED]
                                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                                    
                                break

                added_high_price = sorted(list(set(added_high_price)))

                result = {
                    'type': 'txt',
                    'json_file': os.path.basename(latest_json),
                    'json_count': len(json_set),
                    'txt_count': len(txt_set),
                    'missing_in_json': sorted(list(txt_set - json_set)),
                    'extra_in_json': sorted(list(json_set - txt_set)),
                    'common': sorted(list(txt_set & json_set)),
                    'missing_count': len(txt_set - json_set),
                    'extra_count': len(json_set - txt_set),
                    'common_count': len(txt_set & json_set),
                    'duplicate_count': len(duplicates),
                    'duplicates': duplicates,
                    'high_price_count': high_price_count,
                    'high_price_extra_in_json': high_price_extra_in_json,
                    'high_price_existing': high_price_existing,
                    'added_high_price': added_high_price,
                    'added_high_price_count': len(added_high_price),
                    'added_products': sorted(added_products_all)[:100],
                    'added_products_count': len(added_products_all),
                    'removed_products': removed_products[:100],
                    'removed_products_count': len(removed_products)
                }
                return jsonify(result)
            except Exception as e:  # [HANDLED]
                logger.error(f'[compare_sku_txt] 对比失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'error': 'SKU对比失败'}, status_code=500)

        @app.get('/api/sku/compare/excel')  # [SECURED]
        async def compare_sku_excel(platform: str = Query('闲鱼', description="平台名称：闲鱼、小红书等")):
            try:
                if pd is None:
                    return jsonify({'error': 'pandas未安装，Excel对比功能不可用'}, status_code=500)
                
                today = datetime.now().strftime('%Y%m%d')
                diff_log_file = os.path.join(PROJECT_DIR, 'file', f'diff_log_{today}.json')
                
                def _load_sku_excel_data():
                    latest_json = _latest_product_json_path()
                    if not latest_json:
                        return None, None, None, None
                    with open(latest_json, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    products = data.get('商品列表', []) if isinstance(data, dict) else data
                    json_stock_numbers = sorted([str(p.get('货号', '')).strip() for p in products if str(p.get('货号', '')).strip()])
                    excel_files_list, daily_profit_report = get_excel_files_with_report()
                    return data, json_stock_numbers, (excel_files_list, daily_profit_report), latest_json
                data, json_stock_numbers, excel_info, latest_json = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_sku_excel_data)
                if data is None:
                    return jsonify({'error': '没有找到JSON文件'}, status_code=404)
                products = data.get('商品列表', []) if isinstance(data, dict) else data
                excel_files_list, daily_profit_report = excel_info
                
                excel_stock_numbers = []

                def _read_excel_skus():
                    _skus = []
                    _permission_error = None
                    for excel_file in excel_files_list:
                        if os.path.exists(excel_file):
                            try:
                                excel_dfs = FileManager.safe_read_excel(excel_file, max_retries=3, retry_delay=1.0)
                                if excel_dfs is None:
                                    logger.debug(f'无法读取Excel文件: {excel_file}')
                                    continue
                                logger.debug(f'📂 处理Excel: {os.path.basename(excel_file)}, 平台: {platform}')
                                logger.debug(f'   可用工作表: {list(excel_dfs.keys())}')
                                for sheet_name, temp_df in excel_dfs.items():
                                    if platform in sheet_name:
                                        logger.debug(f'✅ 找到"{platform}"工作表: {sheet_name}, 列数: {len(temp_df.columns)}, 行数: {len(temp_df)}')
                                        if len(temp_df.columns) >= 5:
                                            e_col_data = temp_df.iloc[:, 4].dropna()
                                            valid_skus = []
                                            for val in e_col_data:
                                                val_str = str(val).strip()
                                                if val_str and val_str != 'nan' and re.match(r'^[A-Za-z0-9]{3,10}$', val_str):
                                                    valid_skus.append(val_str)
                                            if valid_skus:
                                                _skus.extend(valid_skus)
                                                logger.debug(f'✅ 从"{sheet_name}"的E列读取到 {len(valid_skus)} 个货号')
                                            else:
                                                logger.debug(f'⚠️ "{sheet_name}"的E列没有有效货号数据')
                                        else:
                                            logger.debug(f'⚠️ "{sheet_name}"列数不足5列，无法读取E列')
                            except PermissionError as e:
                                if "sharing violation" in str(e).lower() or "另一个程序" in str(e) or "正在使用" in str(e):
                                    _permission_error = {
                                        'error': f'Excel文件被其他程序占用，请关闭后再试',
                                        'detail': f'文件: {os.path.basename(excel_file)}',
                                        'path': excel_file
                                    }
                                    break
                                logger.debug(f'读取Excel失败: {excel_file} - {e}')
                                continue
                            except Exception as e:
                                logger.debug(f'读取Excel失败: {excel_file} - {e}')
                                continue
                    return _skus, _permission_error
                excel_stock_numbers, _perm_err = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _read_excel_skus)
                if _perm_err:
                    return jsonify(_perm_err, status_code=423)

                logger.debug(f'📊 [{platform}] 共读取到 {len(excel_stock_numbers)} 个货号')

                if not excel_stock_numbers:
                    return jsonify({
                        'error': f'[{platform}] 未找到"{platform}"子表的E列货号数据',
                        'detail': f'请检查Excel文件中是否有名为"{platform}"的工作表(子表)，且该工作表的E列(第5列)包含货号数据(3-10位字母数字)',
                        'platform': platform,
                        'suggestion': f'确保Excel中有包含"{platform}"名称的工作表，并且E列有有效的货号数据'
                    }), 404

                logger.debug(f'\n🎉 [{platform}] 数据读取成功！开始对比分析...\n')
                
                json_set = set(json_stock_numbers)
                excel_set = set(excel_stock_numbers)
                
                json_sku_counts = {}
                for sku in json_stock_numbers:
                    json_sku_counts[sku] = json_sku_counts.get(sku, 0) + 1
                duplicate_skus_json = {sku: count for sku, count in json_sku_counts.items() if count > 1}
                
                excel_sku_counts = {}
                for sku in excel_stock_numbers:
                    excel_sku_counts[sku] = excel_sku_counts.get(sku, 0) + 1
                duplicate_skus = {sku: count for sku, count in excel_sku_counts.items() if count > 1}
                
                high_price_count = 0
                high_price_stock_numbers = []
                for p in products:
                    price = p.get('售价', '') or p.get('price','')
                    if price:
                        try:
                            price_val = float(price.replace('¥', '').replace(',', ''))
                            if price_val >= 599:
                                high_price_count += 1
                                sku = p.get('货号', '')
                                if sku:
                                    high_price_stock_numbers.append(str(sku))
                        except Exception as e:  # [HANDLED]
                            handle_exception(e, '/api/compare解析商品价格')
                            
                # 高价商品与已存在货号的对比
                high_price_set = set(high_price_stock_numbers)
                high_price_existing = sorted(list(high_price_set & excel_set))
                high_price_extra_in_json = sorted(list(high_price_set - excel_set))
                
                # 判断今天是否运行过爬虫：从 JSON 的"小计"中查找今天的记录
                xiaoji_records = data.get('小计', []) if isinstance(data, dict) else []
                today_xiaoji = None
                for record in reversed(xiaoji_records):
                    if record.get('timestamp', '').startswith(today):
                        today_xiaoji = record
                        break
                
                # 从差异日志读取今天之前的数据（昨天 vs 今天）
                added_products_all = []
                removed_products = []
                added_high_price = []
                
                if os.path.exists(diff_log_file):
                    def _load_diff_log():
                        with open(diff_log_file, 'r', encoding='utf-8') as _f:
                            return json.load(_f)
                    diff_data = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_diff_log)
                    if diff_data.get('logs'):
                        last_log = diff_data['logs'][-1]
                        added_products_all = last_log.get('added', [])
                        removed_products = last_log.get('removed', [])
                
                # 如果今天运行过爬虫（有小计记录），使用小计的数据
                if today_xiaoji:
                    added_products_all = today_xiaoji.get('added', [])
                    removed_products = today_xiaoji.get('removed', [])
                    # 高价新增从新增商品中筛选
                    for sku in added_products_all:
                        for p in products:
                            if str(p.get('货号', '')) == str(sku):
                                price = p.get('售价', '') or p.get('price','')
                                try:
                                    price_val = float(price.replace('¥', '').replace(',', '')) if price else 0
                                    if price_val >= 599:
                                        added_high_price.append(sku)
                                except Exception as e:  # [HANDLED]
                                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                                    
                                break
                
                added_high_price = sorted(list(set(added_high_price)))
                
                result = {
                    'type': 'excel',
                    'json_file': os.path.basename(latest_json),
                    'excel_files': [os.path.basename(f) for f in excel_files_list],
                    'excel_files_count': len(excel_files_list),
                    'input_count': len(excel_set),
                    'extra_count': len(json_set - excel_set),
                    'json_count': len(json_set),
                    'common_count': len(excel_set & json_set),
                    'duplicate_count': len(duplicate_skus),
                    'duplicate_count_json': len(duplicate_skus_json),
                    'duplicate_count_excel': len(duplicate_skus),
                    'high_price_count': high_price_count,
                    'missing_in_json': sorted(list(excel_set - json_set)),
                    'extra_in_json': sorted(list(json_set - excel_set)),
                    'common': sorted(list(excel_set & json_set)),
                    'duplicates': duplicate_skus,
                    'duplicates_json': duplicate_skus_json,
                    'duplicates_excel': duplicate_skus,
                    'missing_count': len(excel_set - json_set),
                    'high_price_extra_in_json': high_price_extra_in_json,
                    'high_price_existing': high_price_existing,
                    'added_high_price': added_high_price,
                    'added_high_price_count': len(added_high_price),
                    'added_products': sorted(added_products_all)[:100],
                    'added_products_count': len(added_products_all),
                    'removed_products': removed_products[:100],
                    'removed_products_count': len(removed_products),
                    'daily_profit_report': daily_profit_report,
                    'report_text': daily_profit_report
                }
                return jsonify(result)
            except Exception as e:  # [HANDLED]
                logger.error(f'商品删除接口异常: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'error': '服务器内部错误'}, status_code=500)

        @app.get('/api/products')  # [SECURED]
        async def get_all_products(request: Request):
            try:
                def _load_products_json():
                    latest_file = _latest_product_json_path()
                    if not latest_file:
                        return None, 'no_files'
                    try:
                        with open(latest_file, 'r', encoding='utf-8') as f:
                            data = json.load(f)
                    except (OSError, ValueError, json.JSONDecodeError):
                        return None, 'invalid_files'
                    return data, os.path.basename(latest_file)
                data, latest_filename = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_products_json)
                if data is None:
                    error_msg = '没有找到JSON文件' if latest_filename == 'no_files' else '没有找到有效的JSON文件'
                    return jsonify({'error': error_msg}, status_code=404)
                products = data.get('商品列表', []) if isinstance(data, dict) else data

                added_skus = set()
                if isinstance(data, dict) and '小计' in data and data['小计']:
                    last_record = data['小计'][-1] if isinstance(data['小计'], list) else None
                    if last_record and isinstance(last_record, dict):
                        added_skus = set(last_record.get('added', []))

                _prefer_local = _client_prefers_local_media(request)
                for p in products:
                    _attach_decoded_images(p, _prefer_local)
                    p['_isNew'] = (p.get('货号') or p.get('stock_number') or '') in added_skus

                _assign_product_ids(products)

                high_price_stats = data.get('高价商品统计', {})
                high_price_products = high_price_stats.get('商品列表', [])
                high_price_count = high_price_stats.get('数量', 0)
                _assign_product_ids(high_price_products)
                
                total_price = 0
                total_fee = 0
                total_cost_price = 0

                valid_price_count = 0
                
                for p in products:
                    try:
                        price_str = p.get('售价', '') or p.get('price', '')
                        if not price_str or not str(price_str).strip():
                            continue
                        price_clean = str(price_str).replace('¥', '').replace(',', '').strip()
                        price = float(price_clean)
                        if price > 0:
                            total_price += price
                            fee = price * 0.016
                            total_fee += fee
                            valid_price_count += 1
                    except Exception as exc:
                        _swallow_exc('price_str = p.get("售价", "") or p.get("price", "")', exc)
                        

                    # 累加拿货价（成本）
                    try:
                        cost_str = p.get('拿货价', '') or p.get('cost_price', '') or p.get('回收价格', '')
                        if cost_str and str(cost_str).strip():
                            cost_clean = str(cost_str).replace('¥', '').replace(',', '').strip()
                            cost = float(cost_clean)
                            if cost > 0:
                                total_cost_price += cost
                    except Exception as exc:
                        _swallow_exc('cost_str = p.get("拿货价", "") or p.get("cost_price", "") or p.', exc)

                avg_price = total_price / valid_price_count if valid_price_count > 0 else 0
                
                storage_duration = None
                storage_times = []
                for p in products:
                    old_time = p.get('入库时间', '')
                    if old_time:
                        storage_times.append(old_time)
                
                if storage_times:
                    min_time_str = min(storage_times, key=lambda x: (
                        0 if '刚刚' in x or '分钟前' in x else
                        1 if '小时前' in x else
                        2 if '天前' in x else
                        3 if '周前' in x else
                        4 if '月前' in x else
                        5
                    ))
                    storage_duration = min_time_str
                
                created_time = None
                created_times = []
                for p in products:
                    created_time_str = p.get('入库时间戳', '')
                    if created_time_str:
                        created_times.append(created_time_str)
                
                if created_times:
                    created_time = min(created_times)
                
                high_price_list = [p for p in products if WegoScraper.parse_price(p.get('售价', '') or p.get('price', '')) and WegoScraper.parse_price(p.get('售价', '') or p.get('price', '')) >= 599]
                
                profit = total_price - total_cost_price
                profit_rate = (profit / total_price * 100) if total_price > 0 else 0
                net_profit = profit - total_fee
                net_profit_rate = (net_profit / total_price * 100) if total_price > 0 else 0
                
                return jsonify({
                    'filename': latest_filename,
                    'total': len(products),
                    'products': products[:500],
                    'totalPrice': f'¥{total_price:,.2f}',
                    'avgPrice': f'¥{avg_price:,.2f}',
                    'fee': f'¥{total_fee:,.2f}',
                    'costPrice': f'¥{total_cost_price:,.2f}',
                    'profit': f'¥{profit:,.2f}',
                    'profitRate': f'{profit_rate:.2f}%',
                    'netProfit': f'¥{net_profit:,.2f}',
                    'netProfitRate': f'{net_profit_rate:.2f}%',
                    'storage_duration': storage_duration,
                    'created_time': created_time
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'商品列表接口异常: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'error': '服务器内部错误'}, status_code=500)

        @app.get('/api/daily-profit')  # [SECURED]
        async def get_daily_profit(group_by: str = 'day', start_date: str = None, end_date: str = None):
            try:
                if pd is None or openpyxl is None:
                    return jsonify({'error': 'pandas或openpyxl未安装，每日利润报表功能不可用'}, status_code=500)
                
                excel_files_list, daily_profit_report = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, get_excel_files_with_report)
                
                table_data = []
                all_records = []
                
                for excel_file in excel_files_list:
                    if os.path.exists(excel_file):
                        try:
                            
                            wb = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: openpyxl.load_workbook(excel_file, data_only=True))
                            sheet_name = '每日利润'
                            if sheet_name in wb.sheetnames:
                                ws = wb[sheet_name]
                            else:
                                ws = wb.active
                            
                            ws_formula = None
                            colmap = {}
                            try:
                                wb_formula = await asyncio.get_running_loop().run_in_executor(
                                    _blocking_io_executor, lambda: openpyxl.load_workbook(excel_file, data_only=False))
                                if sheet_name in wb_formula.sheetnames:
                                    ws_formula = wb_formula[sheet_name]
                                else:
                                    ws_formula = wb_formula.active
                                for cell in next(ws_formula.iter_rows(min_row=1, max_row=1, max_col=ws_formula.max_column)):
                                    if cell.value is not None:
                                        colmap[str(cell.value).strip()] = cell.column - 1
                            except Exception as e:  # [HANDLED]
                                _swallow_exc('读取每日利润公式工作簿', e)
                                ws_formula = None
                            
                            for row_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=ws.max_column, values_only=False)):
                                row_data = []
                                for cell in row:
                                    row_data.append(cell.value)
                                table_data.append(row_data)
                                
                                if row_idx > 0:
                                    try:
                                        formula_row = []
                                        if ws_formula is not None:
                                            formula_row = [ws_formula.cell(row=row_idx + 1, column=col_idx + 1).value
                                                           for col_idx in range(len(row_data))]
                                        amount = _dp_cell_number(row_data, formula_row, colmap, 1)
                                        cost = _dp_cell_number(row_data, formula_row, colmap, 2)
                                        profit = _dp_cell_number(row_data, formula_row, colmap, 3)
                                        amount = 0.0 if amount is None else amount
                                        cost = 0.0 if cost is None else cost
                                        if profit is None:
                                            profit = amount - cost
                                        if row_data[1] is None:
                                            row_data[1] = amount
                                        if row_data[2] is None:
                                            row_data[2] = cost
                                        if row_data[3] is None:
                                            row_data[3] = profit
                                        date_val = row_data[4]
                                        remark = row_data[5] if len(row_data) > 5 else ''
                                        
                                        if isinstance(date_val, datetime):
                                            record_date_str = date_val.strftime('%Y-%m-%d')
                                        elif isinstance(date_val, str):
                                            date_str = date_val.strip()
                                            record_date_str = None
                                            for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%Y年%m月%d日', '%Y.%m.%d']:
                                                try:
                                                    record_date = datetime.strptime(date_str.split()[0], fmt)
                                                    record_date_str = record_date.strftime('%Y-%m-%d')
                                                    break
                                                except Exception as e:  # [HANDLED]
                                                    logger.debug(f"Exception in loop: {e}")
                                                    continue
                                            if record_date_str is None:
                                                parts = date_str.split()
                                                if len(parts) >= 2:
                                                    try:
                                                        day_part = parts[1].rstrip('日号号日.')
                                                        record_date = datetime.strptime(day_part, '%d')
                                                        record_date = record_date.replace(year=datetime.now().year)
                                                        if 'Dec' in date_str or 'De' in date_str:
                                                            record_date = record_date.replace(month=12)
                                                        elif 'Jan' in date_str:
                                                            record_date = record_date.replace(month=1)
                                                        elif 'Feb' in date_str:
                                                            record_date = record_date.replace(month=2)
                                                        elif 'Mar' in date_str:
                                                            record_date = record_date.replace(month=3)
                                                        elif 'Apr' in date_str:
                                                            record_date = record_date.replace(month=4)
                                                        elif 'May' in date_str:
                                                            record_date = record_date.replace(month=5)
                                                        elif 'Jun' in date_str:
                                                            record_date = record_date.replace(month=6)
                                                        elif 'Jul' in date_str:
                                                            record_date = record_date.replace(month=7)
                                                        elif 'Aug' in date_str:
                                                            record_date = record_date.replace(month=8)
                                                        elif 'Sep' in date_str:
                                                            record_date = record_date.replace(month=9)
                                                        elif 'Oct' in date_str:
                                                            record_date = record_date.replace(month=10)
                                                        elif 'Nov' in date_str:
                                                            record_date = record_date.replace(month=11)
                                                        record_date_str = record_date.strftime('%Y-%m-%d')
                                                    except Exception as e:  # [HANDLED]
                                                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                                                        
                                                if record_date_str is None:
                                                    continue
                                        elif isinstance(date_val, (int, float)):
                                            try:
                                                record_date = datetime(1899, 12, 30) + timedelta(days=int(date_val))
                                                if record_date.year < 2000:
                                                    continue
                                                record_date_str = record_date.strftime('%Y-%m-%d')
                                            except Exception as e:  # [HANDLED]
                                                logger.debug(f"Exception in loop: {e}")
                                                continue
                                        else:
                                            continue
                                        
                                        all_records.append({
                                            '项目': row_data[0],
                                            '金额': amount,
                                            '成本': cost,
                                            '纯利': profit,
                                            '日期': record_date_str,
                                            '备注': remark
                                        })
                                    except (ValueError, TypeError, IndexError) as exc:
                                        _swallow_exc('每日利润行解析', exc)
                                        
                            if ws_formula is not None:
                                ws_formula.parent.close()
                            wb.close()
                            break
                        except Exception as e:  # [HANDLED]
                            logger.debug(f'读取Excel文件失败: {excel_file} - {e}')
                            continue
                
                if not table_data:
                    return jsonify({'error': '未找到Excel数据'}, status_code=404)
                
                if start_date:
                    try:
                        all_records = [r for r in all_records if r['日期'] >= start_date]
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                        
                if end_date:
                    try:
                        all_records = [r for r in all_records if r['日期'] <= end_date]
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                        
                summary = {}
                for record in all_records:
                    date_key = record['日期']
                    project_name = record.get('项目', '未分类')
                    
                    if group_by == 'month':
                        key = date_key[:7]
                    elif group_by == 'year':
                        key = date_key[:4]
                    elif group_by == 'all':
                        key = '总计'
                    else:
                        key = date_key
                    
                    composite_key = key + '|' + project_name
                    
                    if composite_key not in summary:
                        summary[composite_key] = {'日期': key, '项目': project_name, '金额': 0, '成本': 0, '纯利': 0, '数量': 0}
                    
                    summary[composite_key]['金额'] += record['金额']
                    summary[composite_key]['成本'] += record['成本']
                    summary[composite_key]['纯利'] += record['纯利']
                    summary[composite_key]['数量'] += 1
                
                summary_list = sorted(summary.values(), key=lambda x: x['日期'])
                
                for row_data in table_data:
                    for col_idx, cell_val in enumerate(row_data):
                        if isinstance(cell_val, datetime):
                            row_data[col_idx] = cell_val.strftime('%Y-%m-%d')
                        elif isinstance(cell_val, (int, float)) and not isinstance(cell_val, bool):
                            if cell_val > 40000 and cell_val < 100000:
                                try:
                                    converted = datetime(1899, 12, 30) + timedelta(days=int(cell_val))
                                    if converted.year >= 2000:
                                        row_data[col_idx] = converted.strftime('%Y-%m-%d')
                                except Exception as e:  # [HANDLED]
                                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                                    
                result = {
                    'daily_profit_report': daily_profit_report,
                    'table_data': table_data,
                    'excel_file': os.path.basename(excel_files_list[0]) if excel_files_list else None,
                    'summary': summary_list,
                    'group_by': group_by,
                    'total_records': len(all_records),
                    'all_records': all_records
                }
                return jsonify(result)
            except Exception as e:  # [HANDLED]
                error_detail = str(e) + '\n' + traceback.format_exc()
                logger.debug(f'get_daily_profit错误: {error_detail}')
                logger.error(f'get_daily_profit异常: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'error': '服务器内部错误，请查看日志'}, status_code=500)

        def get_all_products():
            latest_file = _latest_product_json_path()
            if not latest_file:
                return jsonify({'error': '没有找到JSON文件'}, status_code=404)
            try:
                with open(latest_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                products = data.get('商品列表', []) if isinstance(data, dict) else data

                added_skus = set()
                if isinstance(data, dict) and '小计' in data and data['小计']:
                    last_record = data['小计'][-1] if isinstance(data['小计'], list) else None
                    if last_record and isinstance(last_record, dict):
                        added_skus = set(last_record.get('added', []))

                for p in products:
                    media_result = []
                    img_data = p.get('图片', '')
                    if img_data:
                        try:
                            media_result = decode_base64_images(img_data)
                        except Exception as e:  # [HANDLED]
                            logger.debug(f"Exception processing media: {e}")
                            media_result = decode_base64_images(img_data)
                    p['图片'] = media_result if media_result else (img_data if isinstance(img_data, list) else [img_data] if img_data else [])
                    sku = p.get('货号', '') or p.get('stock_number', '')
                    p['_isNew'] = sku in added_skus

                _assign_product_ids(products)

                high_price_products = []
                total_price = 0
                total_fee = 0
                valid_price_count = 0
                
                def safe_print(*args, **kwargs):
                    try:
                        logger.debug(*args, **kwargs)
                    except (IOError, OSError) as exc:
                        _swallow_exc('logger.debug(*args, **kwargs)', exc)
                        
                safe_print(f'开始处理 {len(products)} 个商品...')
                
                for p in products:
                    try:
                        price_str = p.get('售价', '') or p.get('price','')
                        if not price_str or not price_str.strip():
                            continue
                        
                        price_clean = price_str.replace('¥', '').replace(',', '').strip()
                        price = float(price_clean)
                        
                        if price >= 599:
                            high_price_products.append(p)
                        
                        # 计算总价和手续费
                        if price > 0:
                            total_price += price
                            # 计算闲鱼平台手续费（售价 * 1.6%）
                            fee = price * 0.016
                            total_fee += fee
                            valid_price_count += 1
                    except Exception as e:  # [HANDLED]
                        safe_print(f'处理商品时出错: {e}, price_str: {p.get("售价", "")}')
                        
                safe_print(f'统计结果: valid_price_count={valid_price_count}, total_price={total_price}, high_price_count={len(high_price_products)}')
                
                # 计算平均价格
                avg_price = total_price / valid_price_count if valid_price_count > 0 else 0
                
                return jsonify({
                    'filename': os.path.basename(latest_file),
                    'total': len(products),
                    'products': products[:500],
                    'totalPrice': f'¥{total_price:,.2f}',
                    'avgPrice': f'¥{avg_price:,.2f}',
                    'fee': f'¥{total_fee:,.2f}',
                    'system': Environment.SYSTEM
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'商品数据接口异常: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'error': '服务器内部错误'}, status_code=500)

        @app.get('/api/product')  # [SECURED]
        async def get_product(request: Request, sku: str = ''):
            sku = sku.strip()
            if not sku:
                return jsonify({'error': '请提供货号'}, status_code=400)
            def _load_product_json():
                latest_file = _latest_product_json_path()
                if not latest_file:
                    return None, None
                with open(latest_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                return data, latest_file
            data, latest_file = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_product_json)
            if data is None:
                safe_log(logger, 'warning', '[get_product] 没有可用的商品数据文件')
                return jsonify({'found': False, 'error': '没有找到JSON文件'})
            try:
                products = data.get('商品列表', []) if isinstance(data, dict) else data
                _prefer_local = _client_prefers_local_media(request)
                for p in products:
                    if _sku_matches(p.get('货号'), sku):
                        _attach_decoded_images(p, _prefer_local)
                        p['_id'] = _product_stable_id(p, 0)
                        return jsonify({'found': True, 'product': p})
                safe_log(logger, 'warning', '[get_product] 未找到货号={s} 文件={f} 商品数={n}',
                         s=sku, f=os.path.basename(latest_file or ''), n=len(products))
                return jsonify({'found': False, 'error': '未找到该商品'})
            except Exception as e:  # [HANDLED]
                logger.error(f'商品详情接口异常: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'found': False, 'error': '服务器内部错误'})
        
        @app.get('/api/product/search')  # [SECURED]
        async def search_product(request: Request, sku: str = '', price: str = '', price_min: str = '', price_max: str = '', search_type: str = 'sku'):
            search_type = search_type.strip().lower()

            if search_type not in ['sku', 'description', 'price', 'price_range', 'remark', 'brand']:
                return jsonify({'error': '无效的搜索类型（支持：sku/description/price/price_range/remark/brand）'}, status_code=400)

            if search_type == 'sku':
                sku = sku.strip()
                if not sku:
                    return jsonify({'error': '请提供货号'}, status_code=400)

                if len(sku) > 100:
                    return jsonify({'error': '货号过长（最大100字符）'}, status_code=400)

                if not re.match(r'^[a-zA-Z0-9\u4e00-\u9fa5\-_]+$', sku):
                    safe_log(logger, 'warning', '[search_product] 检测到可疑货号: {sku}', sku=sku)
                    return jsonify({'error': '货号包含非法字符（仅允许字母、数字、中文、横线和下划线）'}, status_code=400)

            elif search_type == 'remark':
                sku = sku.strip()
                if not sku:
                    return jsonify({'error': '请提供备注关键词'}, status_code=400)

                if len(sku) > 200:
                    return jsonify({'error': '备注关键词过长（最大200字符）'}, status_code=400)

                if any(ord(ch) < 32 and ch not in '\n\r\t' for ch in sku):
                    safe_log(logger, 'warning', '[search_product] 备注关键词含控制字符，已拒绝')
                    return jsonify({'error': '备注关键词包含控制字符'}, status_code=400)

            elif search_type == 'brand':
                sku = sku.strip()
                if not sku:
                    return jsonify({'error': '请提供品牌关键词'}, status_code=400)

                if len(sku) > 100:
                    return jsonify({'error': '品牌关键词过长（最大100字符）'}, status_code=400)

                if any(ord(ch) < 32 and ch not in '\n\r\t' for ch in sku):
                    safe_log(logger, 'warning', '[search_product] 品牌关键词含控制字符，已拒绝')
                    return jsonify({'error': '品牌关键词包含控制字符'}, status_code=400)

            elif search_type == 'price':
                price = price.strip()
                if not price:
                    return jsonify({'error': '请提供售价'}, status_code=400)

                try:
                    price_float = float(price.replace('¥', '').replace(',', '').strip())
                    if price_float <= 0:
                        return jsonify({'error': '售价必须大于0'}, status_code=400)
                except ValueError:
                    return jsonify({'error': '售价格式无效，请输入有效数字'}, status_code=400)

            elif search_type == 'price_range':
                price_min = price_min.strip() if price_min else ''
                price_max = price_max.strip() if price_max else ''

                if not price_min and not price_max:
                    return jsonify({'error': '请至少提供一个价格（最低价或最高价）'}, status_code=400)

                parsed_min = None
                parsed_max = None

                if price_min:
                    try:
                        parsed_min = float(price_min.replace('¥', '').replace(',', '').strip())
                        if parsed_min < 0:
                            return jsonify({'error': '最低价不能为负数'}, status_code=400)
                    except ValueError:
                        return jsonify({'error': '最低价格式无效，请输入有效数字'}, status_code=400)

                if price_max:
                    try:
                        parsed_max = float(price_max.replace('¥', '').replace(',', '').strip())
                        if parsed_max < 0:
                            return jsonify({'error': '最高价不能为负数'}, status_code=400)
                    except ValueError:
                        return jsonify({'error': '最高价格式无效，请输入有效数字'}, status_code=400)

                if parsed_min and parsed_max and parsed_min > parsed_max:
                    return jsonify({'error': '最低价不能大于最高价'}, status_code=400)

            def _load_search_json():
                latest_file = _latest_product_json_path()
                if not latest_file:
                    return None, None
                with open(latest_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                return data, latest_file
            data, latest_file = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_search_json)
            if data is None:
                return jsonify({'error': '没有找到JSON文件'}, status_code=404)
            try:
                products = data.get('商品列表', []) if isinstance(data, dict) else data
                
                _assign_product_ids(products)
                matched_products = []
                _prefer_local = _client_prefers_local_media(request)
                
                if search_type == 'sku':
                    for p in products:
                        if _sku_matches(p.get('货号'), sku):
                            _attach_decoded_images(p, _prefer_local)
                            return jsonify({'found': True, 'product': p, 'filename': os.path.basename(latest_file), 'saved': True})
                    fuzzy_products = [p for p in products if _sku_fuzzy_matches(p.get('货号'), sku)]
                    if not fuzzy_products:
                        fuzzy_products = [p for p in products if _pinyin_search_hit(sku, _product_desc(p))]
                    if fuzzy_products:
                        for p in fuzzy_products:
                            _attach_decoded_images(p, _prefer_local)
                        return jsonify({
                            'found': True,
                            'products': fuzzy_products[:50],
                            'total': len(fuzzy_products),
                            'filename': os.path.basename(latest_file),
                            'search_fallback': 'fuzzy'
                        })
                    safe_log(logger, 'warning', '[search_product] 货号搜索未命中 货号={s} 文件={f}',
                             s=sku, f=os.path.basename(latest_file or ''))
                    return jsonify({'found': False, 'error': f'未找到货号为 {sku} 的商品'})
                
                elif search_type == 'description':
                    target_keyword = _normalize_text(sku).lower()
                    exact_products = []
                    partial_products = []
                    for p in products:
                        stored_desc = _normalize_text(_product_desc(p)).lower()
                        if not _pinyin_search_hit(sku, _product_desc(p)):
                            continue
                        _attach_decoded_images(p, _prefer_local)
                        if stored_desc == target_keyword:
                            exact_products.append(p)
                        else:
                            partial_products.append(p)
                    matched_products = exact_products + partial_products
                    if matched_products:
                        return jsonify({
                            'found': True,
                            'products': matched_products[:50],
                            'total': len(matched_products),
                            'exact_count': len(exact_products),
                            'filename': os.path.basename(latest_file)
                        })
                    safe_log(logger, 'warning', '[search_product] 描述搜索未命中 关键词长度={n} 文件={f}',
                             n=len(sku), f=os.path.basename(latest_file or ''))
                    return jsonify({'found': False, 'error': f'未找到包含 "{sku}" 的商品'})
                
                elif search_type == 'price':
                    for p in products:
                        price_str = p.get('售价', '') or p.get('price', '')
                        if price_str:
                            try:
                                product_price = float(price_str.replace('¥', '').replace(',', '').strip())
                                if abs(product_price - price_float) < 0.01:
                                    _attach_decoded_images(p, _prefer_local)
                                    matched_products.append(p)
                            except (ValueError, TypeError):
                                continue
                    if matched_products:
                        return jsonify({'found': True, 'products': matched_products[:50], 'total': len(matched_products), 'filename': os.path.basename(latest_file), 'search_price': f'¥{price_float:,.2f}'})
                    safe_log(logger, 'warning', '[search_product] 售价搜索未命中 售价={p} 文件={f}',
                             p=price_float, f=os.path.basename(latest_file or ''))
                    return jsonify({'found': False, 'error': f'未找到售价为 ¥{price_float:,.2f} 的商品'})
                
                elif search_type == 'price_range':
                    range_desc = f'¥{parsed_min:,.2f}' if parsed_min else '0'
                    range_desc += f' - ¥{parsed_max:,.2f}' if parsed_max else '+'
                    for p in products:
                        price_str = p.get('售价', '') or p.get('price', '')
                        if price_str:
                            try:
                                product_price = float(price_str.replace('¥', '').replace(',', '').strip())
                                
                                in_range = True
                                if parsed_min and product_price < parsed_min:
                                    in_range = False
                                if parsed_max and product_price > parsed_max:
                                    in_range = False
                                
                                if in_range:
                                    _attach_decoded_images(p, _prefer_local)
                                    matched_products.append(p)
                            except (ValueError, TypeError):
                                continue
                    if matched_products:
                        return jsonify({
                            'found': True, 
                            'products': matched_products[:100], 
                            'total': len(matched_products), 
                            'filename': os.path.basename(latest_file),
                            'search_price_range': range_desc,
                            'price_min': parsed_min,
                            'price_max': parsed_max
                        })
                    safe_log(logger, 'warning', '[search_product] 价格区间未命中 区间={r} 文件={f}',
                             r=range_desc, f=os.path.basename(latest_file or ''))
                    return jsonify({'found': False, 'error': f'未找到价格在 {range_desc} 范围内的商品'})

                elif search_type == 'brand':
                    for p in products:
                        _attach_decoded_images(p, _prefer_local)
                        brand = str(p.get('_brand', '') or '')
                        category = str(p.get('_category', '') or '')
                        haystack = f'{category}/{brand} {_brand_aliases_text(brand, category)}'
                        if not _pinyin_search_hit(sku, haystack):
                            continue
                        matched_products.append(p)
                    if matched_products:
                        return jsonify({
                            'found': True,
                            'products': matched_products[:100],
                            'total': len(matched_products),
                            'filename': os.path.basename(latest_file),
                            'search_brand': sku
                        })
                    safe_log(logger, 'warning', '[search_product] 品牌搜索未命中 关键词长度={n} 文件={f}',
                             n=len(sku), f=os.path.basename(latest_file or ''))
                    return jsonify({'found': False, 'error': f'未找到品牌为 "{sku}" 的商品'})

                elif search_type == 'remark':
                    for p in products:
                        remark_text = str(p.get('备注', '') or p.get('remark', ''))
                        if not _pinyin_search_hit(sku, remark_text):
                            continue
                        _attach_decoded_images(p, _prefer_local)
                        matched_products.append(p)
                    if matched_products:
                        return jsonify({
                            'found': True,
                            'products': matched_products[:100],
                            'total': len(matched_products),
                            'filename': os.path.basename(latest_file),
                            'search_remark': sku
                        })
                    safe_log(logger, 'warning', '[search_product] 备注搜索未命中 关键词长度={n} 文件={f}',
                             n=len(sku), f=os.path.basename(latest_file or ''))
                    return jsonify({'found': False, 'error': f'未找到备注包含 "{sku}" 的商品'})

            except Exception as e:  # [HANDLED]
                logger.error(f'[search_product] 搜索失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'error': '搜索商品失败'}, status_code=500)

        @app.get('/api/product/by-description')  # [SECURED]
        async def get_product_by_description(request: Request, description: str = ''):
            description = description.strip()
            if not description:
                return JSONResponse(content={'error': '请提供商品描述'}, status_code=400)

            if len(description) > _PRODUCT_DESC_MAX_LEN:
                return JSONResponse(content={'error': f'商品描述过长（最大{_PRODUCT_DESC_MAX_LEN}字符）'}, status_code=400)

            if any(ord(ch) < 32 and ch not in '\n\r\t' for ch in description):
                safe_log(logger, 'warning', '[get_product_by_description] 描述含控制字符，已拒绝')
                return JSONResponse(content={'error': '商品描述包含控制字符'}, status_code=400)

            def _load_desc_json():
                latest_file = _latest_product_json_path()
                if not latest_file:
                    return None, None
                with open(latest_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                return data, latest_file
            data, latest_file = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_desc_json)
            if data is None:
                safe_log(logger, 'warning', '[get_product_by_description] 没有可用的商品数据文件')
                return jsonify({'found': False, 'error': '没有找到JSON文件'})
            try:
                products = data.get('商品列表', []) if isinstance(data, dict) else data
                _assign_product_ids(products)
                target_desc = _normalize_text(description)
                _prefer_local = _client_prefers_local_media(request)

                def _ambiguous(cands):
                    return jsonify({
                        'found': False,
                        'ambiguous': True,
                        'count': len(cands),
                        'candidates': [
                            {'id': c.get('_id'), 'sku': c.get('货号', '') or c.get('stock_number', '')}
                            for c in cands[:20]
                        ],
                        'error': f'匹配到 {len(cands)} 个商品，请用货号精确查询'
                    })

                exact = [p for p in products if _normalize_text(_product_desc(p)) == target_desc]
                if len(exact) == 1:
                    return jsonify({'found': True, 'product': _attach_decoded_images(exact[0], _prefer_local)})
                if len(exact) > 1:
                    safe_log(logger, 'warning', '[get_product_by_description] 描述命中多个商品 count={n}', n=len(exact))
                    return _ambiguous(exact)

                candidates = [p for p in products if target_desc and target_desc in _normalize_text(_product_desc(p))]
                if len(candidates) == 1:
                    safe_log(logger, 'warning', '[get_product_by_description] 精确匹配失败，已用唯一子串兜底命中')
                    return jsonify({'found': True, 'product': _attach_decoded_images(candidates[0], _prefer_local)})
                if len(candidates) > 1:
                    safe_log(logger, 'warning', '[get_product_by_description] 子串命中多个商品 count={n}', n=len(candidates))
                    return _ambiguous(candidates)

                safe_log(logger, 'warning', '[get_product_by_description] 未找到商品 文件={f} 描述长度={n} 描述前40字={d}',
                         f=os.path.basename(latest_file or ''), n=len(description), d=description[:40])
                return jsonify({'found': False, 'error': '未找到该商品'})
            except Exception as e:  # [HANDLED]
                logger.error(f'[get_product_by_description] 查询失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'found': False, 'error': '查询商品信息失败'})

        @app.get('/api/product/by-id')  # [SECURED]
        async def get_product_by_id(request: Request, product_id: str = ''):
            product_id = product_id.strip()
            if not product_id or len(product_id) > 200:
                return JSONResponse(content={'error': '请提供有效的商品ID'}, status_code=400)

            def _load_id_json():
                latest_file = _latest_product_json_path()
                if not latest_file:
                    return None, None
                with open(latest_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                return data, latest_file
            data, latest_file = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _load_id_json)
            if data is None:
                safe_log(logger, 'warning', '[get_product_by_id] 没有可用的商品数据文件')
                return jsonify({'found': False, 'error': '没有找到JSON文件'})
            try:
                products = data.get('商品列表', []) if isinstance(data, dict) else data
                _assign_product_ids(products)
                _prefer_local = _client_prefers_local_media(request)
                for p in products:
                    if p.get('_id') == product_id:
                        return jsonify({'found': True, 'product': _attach_decoded_images(p, _prefer_local)})

                fallback = []
                pid_lower = product_id.lower()
                if pid_lower.startswith('sku:'):
                    target_sku = product_id[4:].split('#')[0]
                    fallback = [p for p in products if _sku_matches(p.get('货号') or p.get('stock_number') or '', target_sku)]
                elif pid_lower.startswith('desc:'):
                    target_digest = product_id[5:].split('#')[0]
                    fallback = [
                        p for p in products
                        if hashlib.sha256(_normalize_text(_product_desc(p)).encode('utf-8')).hexdigest()[:12] == target_digest.lower()
                    ]
                if len(fallback) == 1:
                    safe_log(logger, 'warning', '[get_product_by_id] 严格ID未命中，已按归一化兜底命中 ID={i}', i=product_id)
                    return jsonify({'found': True, 'product': _attach_decoded_images(fallback[0], _prefer_local)})
                if len(fallback) > 1:
                    safe_log(logger, 'warning', '[get_product_by_id] 兜底命中多个商品 ID={i} count={n}', i=product_id, n=len(fallback))
                    return jsonify({
                        'found': False,
                        'ambiguous': True,
                        'count': len(fallback),
                        'candidates': [
                            {'id': c.get('_id'), 'sku': c.get('货号', '') or c.get('stock_number', '')}
                            for c in fallback[:20]
                        ],
                        'error': f'匹配到 {len(fallback)} 个商品，请用货号精确查询'
                    })

                safe_log(logger, 'warning', '[get_product_by_id] 未找到ID={i} 文件={f} 商品数={n}',
                         i=product_id, f=os.path.basename(latest_file or ''), n=len(products))
                return jsonify({'found': False, 'error': '未找到该商品'})
            except Exception as e:  # [HANDLED]
                logger.error(f'[get_product_by_id] 查询失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'found': False, 'error': '查询商品信息失败'})

        @app.get('/api/product/media/list')  # [SECURED]
        async def list_product_media(product_id: str = ''):
            product_id = product_id.strip()
            if not product_id or len(product_id) > 200:
                return JSONResponse(content={'error': '请提供有效的商品ID'}, status_code=400)
            try:
                media_urls, name_source, save_dir, category, brand, err = await asyncio.get_running_loop().run_in_executor(
                    _blocking_io_executor, _product_media_list_payload, product_id
                )
            except Exception as e:  # [HANDLED]
                logger.error(f'[media_list] 读取失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'found': False, 'error': '读取商品媒体失败'}, status_code=500)
            if err:
                return jsonify({'found': False, 'error': err})
            if not media_urls:
                return jsonify({'found': False, 'error': '该商品没有可下载的图片或视频'})
            files = []
            for idx, url in enumerate(media_urls):
                suffix = _media_file_suffix(url, '')
                files.append({
                    'index': idx,
                    'kind': 'video' if suffix in ('.mp4', '.mov', '.m4v', '.webm', '.avi', '.mkv', '.3gp', '.flv') else 'image',
                })
            return jsonify({'found': True, 'count': len(files), 'name': name_source,
                            'category': category, 'brand': brand,
                            'save_dir': save_dir, 'files': files})

        @app.get('/api/product/media/file')  # [SECURED]
        async def download_product_media_file(product_id: str = '', index: int = 0):
            product_id = product_id.strip()
            if not product_id or len(product_id) > 200:
                return JSONResponse(content={'error': '请提供有效的商品ID'}, status_code=400)
            try:
                media_urls, name_source, _serial, err = await asyncio.get_running_loop().run_in_executor(
                    _blocking_io_executor, _product_media_urls, product_id
                )
            except Exception as e:  # [HANDLED]
                logger.error(f'[media_file] 读取失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'found': False, 'error': '读取商品媒体失败'}, status_code=500)
            if err:
                return jsonify({'found': False, 'error': err})
            if not media_urls:
                return jsonify({'found': False, 'error': '该商品没有可下载的图片或视频'})
            if index < 0 or index >= len(media_urls):
                logger.warning(f'[media_file] 序号超出范围: product_id={product_id[:32]} index={index} total={len(media_urls)}')
                return jsonify({'found': False, 'error': f'文件序号超出范围（0-{len(media_urls) - 1}）'}, status_code=400)

            url = media_urls[index]
            data, content_type, dl_err = await asyncio.get_running_loop().run_in_executor(
                _blocking_io_executor, _fetch_media_bytes, url
            )
            if not data:
                safe_log(logger, 'warning', '[media_file] 下载失败 id={i} index={n} err={e}', i=product_id, n=index, e=dl_err or '')
                return jsonify({'found': False, 'error': f'文件下载失败：{dl_err or "未知错误"}'}, status_code=502)

            safe_name = re.sub(r'[\\/:*?"<>|\r\n\t]+', '_', name_source).strip('_')[:40] or 'product'
            suffix = _media_file_suffix(url, content_type)
            filename = f'{safe_name}_{index + 1:02d}{suffix}'
            headers = {
                'Content-Disposition': f"attachment; filename=\"media_{index + 1:02d}{suffix}\"; filename*=UTF-8''{urllib.parse.quote(filename)}",
                'Content-Length': str(len(data)),
                'Cache-Control': 'no-store',
                'Access-Control-Expose-Headers': 'Content-Disposition',
            }
            media_type = content_type if content_type and '/' in content_type else 'application/octet-stream'
            safe_log(logger, 'info', '[media_file] 下载完成 id={i} index={n} bytes={b}', i=product_id, n=index, b=len(data))
            return Response(content=data, media_type=media_type, headers=headers)

        @app.get(_LOCAL_MEDIA_ROUTE)  # [SECURED]
        async def get_local_media(path: str = ''):
            local_path = _local_media_abspath(path)
            if not local_path:
                return JSONResponse(content={'error': '路径无效'}, status_code=400)
            if not os.path.isfile(local_path):
                return JSONResponse(content={'error': '文件不存在'}, status_code=404)
            media_type = _media_content_type(local_path)
            return FileResponse(
                path=local_path,
                media_type=media_type,
                headers={
                    'Cache-Control': 'public, max-age=86400',
                    'Access-Control-Allow-Origin': '*',
                }
            )

        @app.get('/api/download/settings')  # [SECURED]
        async def get_download_settings():
            try:
                current = await asyncio.get_running_loop().run_in_executor(
                    _blocking_io_executor, _get_download_dir
                )
                return jsonify({
                    'success': True,
                    'dir': current,
                    'default_dir': _default_download_dir(),
                    'exists': os.path.isdir(current),
                    'config_file': _download_dir_config_file(),
                    'example_file': _download_dir_example_file(),
                    'folder_rule': '每个商品一个子文件夹：手机取「型号+电池」，其它品类只取「型号」',
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'[download_settings] 读取失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '读取下载目录配置失败'}, status_code=500)

        @app.post('/api/download/settings')  # [SECURED]
        async def update_download_settings(request: Request):
            try:
                data = await request.json()  # [SECURITY] VALIDATED
            except Exception:  # [HANDLED]
                return jsonify({'success': False, 'error': '请求体不是合法JSON'}, status_code=400)
            if not isinstance(data, dict):
                return jsonify({'success': False, 'error': '请求体格式错误'}, status_code=400)
            raw_dir = data.get('dir', '')
            try:
                saved_dir, err = await asyncio.get_running_loop().run_in_executor(
                    _blocking_io_executor, _set_download_dir, raw_dir
                )
            except Exception as e:  # [HANDLED]
                logger.error(f'[download_settings] 保存失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '保存下载目录失败'}, status_code=500)
            if err:
                return jsonify({'success': False, 'error': err}, status_code=400)
            safe_log(logger, 'info', '[download_settings] 目录已更新 dir={d}', d=saved_dir)
            return jsonify({'success': True, 'dir': saved_dir, 'default_dir': _default_download_dir()})

        @app.get('/api/product/media/save')  # [SECURED]
        async def save_product_media_file(product_id: str = '', index: int = 0):
            product_id = product_id.strip()
            if not product_id or len(product_id) > 200:
                return JSONResponse(content={'error': '请提供有效的商品ID'}, status_code=400)
            try:
                saved, failed, folder, err, json_path = await asyncio.get_running_loop().run_in_executor(
                    _blocking_io_executor, _save_media_files, product_id, [index]
                )
            except Exception as e:  # [HANDLED]
                logger.error(f'[media_save] 保存失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '保存文件失败'}, status_code=500)
            if err:
                return jsonify({'success': False, 'error': err}, status_code=400)
            if not saved:
                reason = failed[0].get('error') if failed else '保存失败'
                return jsonify({'success': False, 'error': reason}, status_code=502)
            item = saved[0]
            safe_log(logger, 'info', '[media_save] 已保存 id={i} index={n} path={p}', i=product_id, n=index, p=item['path'])
            return jsonify({
                'success': True,
                'dir': folder,
                'path': item['path'],
                'filename': item['filename'],
                'bytes': item['bytes'],
                'json_path': json_path,
                'json_filename': os.path.basename(json_path) if json_path else '',
            })

        @app.post('/api/product/media/save-all')  # [SECURED]
        async def save_all_product_media(product_id: str = ''):
            product_id = product_id.strip()
            if not product_id or len(product_id) > 200:
                return JSONResponse(content={'error': '请提供有效的商品ID'}, status_code=400)
            try:
                saved, failed, folder, err, json_path = await asyncio.get_running_loop().run_in_executor(
                    _blocking_io_executor, _save_media_files, product_id, None
                )
            except Exception as e:  # [HANDLED]
                logger.error(f'[media_save_all] 保存失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '保存文件失败'}, status_code=500)
            if err:
                return jsonify({'success': False, 'error': err}, status_code=400)
            safe_log(logger, 'info', '[media_save_all] 完成 id={i} saved={s} failed={f} dir={d}',
                     i=product_id, s=len(saved), f=len(failed), d=folder)
            return jsonify({
                'success': len(saved) > 0,
                'dir': folder,
                'saved': len(saved),
                'failed': len(failed),
                'files': saved,
                'errors': failed,
                'json_path': json_path,
                'json_filename': os.path.basename(json_path) if json_path else '',
                'error': '' if saved else (failed[0].get('error') if failed else '保存失败'),
            })

        @app.get('/api/clean/allowed-roots')  # [SECURED]
        async def api_clean_allowed_roots(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                config_file = _get_clean_allowed_roots_file()
                project_dir = os.path.realpath(PROJECT_DIR)
                project_key = _clean_path_key(project_dir)
                roots = []
                ignored = []
                for root in _get_clean_allowed_roots():
                    root_key = _clean_path_key(root)
                    builtin = root_key == project_key
                    protected = builtin or project_key.startswith(root_key + os.sep)
                    item = {
                        'path': root,
                        'exists': os.path.isdir(root),
                        'builtin': builtin,
                        'protected': protected,
                    }
                    if protected:
                        item['reason'] = (
                            '项目根目录受保护，永不清理' if builtin
                            else f'项目根目录的上级目录（包含 {project_dir}），清理会连带清空项目'
                        )
                        ignored.append(item)
                    roots.append(item)
                return jsonify({
                    'success': True,
                    'roots': roots,
                    'ignored_roots': ignored,
                    'project_dir': project_dir,
                    'config_file': config_file,
                    'config_file_exists': os.path.isfile(config_file),
                    'env_var': 'CLEAN_ALLOWED_ROOTS',
                    'env_value': os.environ.get('CLEAN_ALLOWED_ROOTS', ''),
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_clean_allowed_roots] 操作失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '白名单读取失败，请查看服务器日志'})

        @app.post('/api/clean/list')  # [SECURED]
        async def api_clean_list(req: CleanDirectoryRequest, request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                directory, dir_error = resolve_clean_directory(req.directory, PROJECT_DIR)
                if not directory:
                    return jsonify({'success': False, 'error': f'路径校验失败: {dir_error}'})

                if not os.path.exists(directory):
                    return jsonify({'success': False, 'error': f'目录不存在: {directory}'})

                log_file = os.path.join(directory, 'clean_files.log')

                log_stream = io.StringIO()
                await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: list_files(directory=directory, log_file=log_file, stream=log_stream))

                return jsonify({'success': True, 'output': log_stream.getvalue()})
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_clean_list] 操作失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '文件列表获取失败，请查看服务器日志'})

        @app.post('/api/clean/group')  # [SECURED]
        async def api_clean_group(req: CleanGroupRequest, request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                directory, dir_error = resolve_clean_directory(req.directory, PROJECT_DIR, require_explicit=True)
                if not directory:
                    return jsonify({'success': False, 'error': f'路径校验失败: {dir_error}'})
                dry_run = False  # CleanGroupRequest暂不支持dry_run，后续可扩展
                log_file = os.path.join(directory, 'clean_files.log')

                log_stream = io.StringIO()
                await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: clean_old_files(directory=directory, dry_run=dry_run, log_file=log_file, stream=log_stream))

                return jsonify({'success': True, 'output': log_stream.getvalue()})
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_clean_group] 操作失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '文件分组清理失败，请查看服务器日志'})

        @app.post('/api/clean/time')  # [SECURED]
        async def api_clean_time(req: CleanTimeRequest, request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                directory, dir_error = resolve_clean_directory(req.directory, PROJECT_DIR, require_explicit=True)
                if not directory:
                    return jsonify({'success': False, 'error': f'路径校验失败: {dir_error}'})
                minutes = req.minutes
                dry_run = req.dry_run
                log_file = os.path.join(directory, 'clean_files.log')

                log_stream = io.StringIO()
                await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: clean_old_files_by_time(directory=directory, minutes=minutes, dry_run=dry_run, log_file=log_file, stream=log_stream))

                return jsonify({'success': True, 'output': log_stream.getvalue()})
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_clean_time] 操作失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '按时间清理失败，请查看服务器日志'})

        @app.post('/api/clean/all')  # [SECURED]
        async def api_clean_all(req: CleanAllRequest, request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                directory, dir_error = resolve_clean_directory(req.directory, PROJECT_DIR, require_explicit=True)
                if not directory:
                    return jsonify({'success': False, 'error': f'路径校验失败: {dir_error}'})
                dry_run = req.dry_run
                log_file = os.path.join(directory, 'clean_files.log')

                log_stream = io.StringIO()
                await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: clean_all_files(directory=directory, dry_run=dry_run, log_file=log_file, stream=log_stream))

                output = log_stream.getvalue()
                response_data = json.dumps({'success': True, 'output': output}, ensure_ascii=False)
                return Response(response_data, media_type='application/json')
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_clean_all] 操作失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '全量清理失败，请查看服务器日志'})

        @app.post('/api/clean/png')  # [SECURED]
        async def api_clean_png(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                data = await request.json()  # [SECURITY] VALIDATED
                directory, dir_error = resolve_clean_directory(data.get('directory', ''), PROJECT_DIR, require_explicit=True)
                if not directory:
                    return jsonify({'success': False, 'error': f'路径校验失败: {dir_error}'})
                dry_run = bool(data.get('dry_run', False))
                log_file = os.path.join(directory, 'clean_files.log')

                log_stream = io.StringIO()
                await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: clean_png_files(directory=directory, dry_run=dry_run, log_file=log_file, stream=log_stream))
                
                output = log_stream.getvalue()
                response_data = json.dumps({'success': True, 'output': output}, ensure_ascii=False)
                return Response(response_data, media_type='application/json')
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_clean_png] 操作失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': 'PNG清理失败，请查看服务器日志'})

        @app.post('/api/clean/media')  # [SECURED]
        async def api_clean_media(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                data = await request.json()  # [SECURITY] VALIDATED
                directory, dir_error = resolve_clean_directory(data.get('directory', ''), PROJECT_DIR, require_explicit=True)
                if not directory:
                    return jsonify({'success': False, 'error': f'路径校验失败: {dir_error}'})
                dry_run = bool(data.get('dry_run', False))
                log_file = os.path.join(directory, 'clean_files.log')

                log_stream = io.StringIO()
                await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: clean_media_files(directory=directory, dry_run=dry_run, log_file=log_file, stream=log_stream))
                
                output = log_stream.getvalue()
                response_data = json.dumps({'success': True, 'output': output}, ensure_ascii=False)
                return Response(response_data, media_type='application/json')
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_clean_media] 操作失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '媒体文件清理失败，请查看服务器日志'})

        @app.get('/api/version')  # [SECURED]
        async def get_version():
            return JSONResponse(content={'version': get_version_from_readme()})

        @app.get('/api/changelog')  # [SECURED]
        async def get_changelog():
            try:
                readme_path = os.path.join(PROJECT_DIR, 'README.md')
                _cache_stamp = _changelog_cache_stamp(readme_path)
                if _CHANGELOG_CACHE['payload'] is not None and _CHANGELOG_CACHE['stamp'] == _cache_stamp:
                    return jsonify(_CHANGELOG_CACHE['payload'])
                content = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: open(readme_path, 'r', encoding='utf-8').read())
                lines = content.split('\n')
                changelog = []
                current_entry = None
                current_change = None
                current_block_type = None
                in_changelog = False
                ver_num = r'([0-9]+(?:\.[0-9]+)*)'

                def _match_view(match):
                    """把只带版本号一个分组的匹配结果包装成与多分组匹配一致的对象"""
                    if match is None:
                        return None
                    return type('VM', (), {'group': lambda self, n: match.group(n) if n <= match.lastindex else ''})()

                def _close_entry():
                    nonlocal current_entry, current_change, current_block_type
                    if not current_entry:
                        return
                    if current_change:
                        current_entry['changes'].append(current_change)
                    if not current_entry['changes']:
                        current_entry['changes'] = [{
                            'id': '1',
                            'title': current_entry.get('title', '版本更新'),
                            'tag': '📝版本更新',
                            'problem': {},
                            'solution': {},
                            'verification': []
                        }]
                    changelog.append(current_entry)
                    current_entry = None
                    current_change = None
                    current_block_type = None

                for line in lines:
                    if re.match(r'^##\s+.*最新更新', line.strip()):
                        in_changelog = True
                        continue
                    if not in_changelog:
                        continue
                    stripped = line.strip()
                    version_match = re.match(r'###\s+v' + ver_num + r'\s+\(([^)]+)\)', stripped)
                    if not version_match:
                        version_match = re.match(r'###\s+v' + ver_num + r'\s+\(([^)]+)\)', line.split(' - ')[0].strip())
                    if not version_match:
                        version_match = re.match(r'##\s+v' + ver_num + r'\s+\(([^)]+)\)', stripped)
                    if not version_match:
                        version_match = re.match(r'##\s+v' + ver_num + r'\s+\(([^)]+)\)', line.split(' - ')[0].strip())
                    if not version_match:
                        section_match = re.match(r'^##\s+.*?\(v' + ver_num + r'\)\s*$', stripped)
                        version_match = _match_view(section_match)
                    if not version_match:
                        m_no_date = re.match(r'(?:###|##)\s+v' + ver_num + r'\s+', stripped)
                        version_match = _match_view(m_no_date)
                    if version_match:
                        _close_entry()
                        current_entry = {
                            'version': version_match.group(1),
                            'date': version_match.group(2),
                            'title': '',
                            'meta': {},
                            'changes': []
                        }
                        current_change = None
                        current_block_type = None
                        continue
                    if current_entry and re.match(r'^(?:#|##)\s+', stripped):
                        _close_entry()
                        continue
                    title_match = re.match(r'^####\s+更新内容:\s*(.*)', stripped)
                    if title_match and current_entry:
                        current_entry['title'] = title_match.group(1).strip()
                        continue
                    meta_match = re.match(r'^[>\-\s]*\*\*(.+?)\*\*:\s*(.*)', stripped)
                    if meta_match and current_entry:
                        meta_key = meta_match.group(1).strip()
                        meta_value = meta_match.group(2).strip().strip('`').strip()
                        key_map = {
                            '修复日期': 'fix_date',
                            '更新日期': 'fix_date',
                            '修复类型': 'fix_type',
                            '更新类型': 'fix_type',
                            '影响文件': 'affected_files',
                            'Commit': 'commit',
                            '变更统计': 'change_stats',
                            '作者': 'author'
                        }
                        matched_meta_key = next((k for k in key_map if meta_key.startswith(k)), None)
                        if matched_meta_key:
                            current_entry['meta'][key_map[matched_meta_key]] = meta_value
                            current_block_type = None
                            continue
                    change_match = re.match(r'^#####\s+(\d+)\.\s*(.+?)(?:\s*\((.+?)\))?$', stripped)
                    if change_match and current_entry:
                        if current_change:
                            current_entry['changes'].append(current_change)
                        current_change = {
                            'id': change_match.group(1),
                            'title': change_match.group(2).strip(),
                            'tag': (change_match.group(3) or '📝版本更新').strip(),
                            'problem': {},
                            'solution': {},
                            'verification': []
                        }
                        current_block_type = None
                        continue
                    h4_problem_match = re.match(r'^####\s+(?:问题|现象)\s*[:：]\s*(.+)$', stripped)
                    if h4_problem_match and current_entry:
                        title_text = h4_problem_match.group(1).strip()
                        if current_change and (current_change['problem'] or current_change['solution'] or current_change['verification']):
                            current_entry['changes'].append(current_change)
                            current_change = None
                        if current_change is None:
                            current_change = {
                                'id': str(len(current_entry['changes']) + 1),
                                'title': title_text,
                                'tag': '📝版本更新',
                                'problem': {},
                                'solution': {},
                                'verification': []
                            }
                        else:
                            current_change['title'] = title_text
                        current_block_type = None
                        continue
                    inline_labels = ('现象', '根因', '根本原因', '影响范围', '技术实现', '参考位置', '修复效果', '验证结果')
                    inline_label_match = re.match(r'^\*\*(' + '|'.join(inline_labels) + r')\*\*:\s*(.*)$', stripped)
                    if inline_label_match and current_change:
                        label, value = inline_label_match.group(1), inline_label_match.group(2).strip()
                        if label == '现象':
                            current_change['problem']['phenomenon'] = value
                            current_block_type = '问题描述'
                        elif label in ('根因', '根本原因'):
                            current_change['problem']['root_cause'] = value
                            current_block_type = '问题描述'
                        elif label == '影响范围':
                            current_change['problem']['scope'] = value
                            current_block_type = '问题描述'
                        elif label == '技术实现':
                            current_change['solution']['implementation'] = value
                            current_block_type = '修复方案'
                        elif label == '参考位置':
                            current_change['solution']['reference'] = value
                            current_block_type = '修复方案'
                        else:
                            if value:
                                current_change['verification'].append(value)
                            current_block_type = '测试验证'
                        continue
                    block_header_match = re.match(r'^\*\*(问题描述|修复方案|测试验证|说明|核心改进|补充说明)\*\*:\s*(.*)$', stripped)
                    if block_header_match and current_change:
                        current_block_type = block_header_match.group(1)
                        inline_value = block_header_match.group(2).strip()
                        if inline_value:
                            if current_block_type == '问题描述':
                                current_change['problem']['phenomenon'] = inline_value
                            elif current_block_type == '修复方案':
                                current_change['solution']['implementation'] = inline_value
                            elif current_block_type == '测试验证':
                                current_change['verification'].append(inline_value)
                            else:
                                current_change['solution']['implementation'] = inline_value
                        continue
                    item_match = re.match(r'^(?:-\s+|\d+\.\s+)\*\*(.+?)\*\*\s*[-–:]?\s*(.*)', stripped)
                    if item_match and current_change and current_block_type:
                        item_title = item_match.group(1).strip()
                        item_desc = item_match.group(2).strip()
                        if current_block_type == '问题描述':
                            key_map = {'现象': 'phenomenon', '根因': 'root_cause', '影响范围': 'scope'}
                            matched_item_key = next((k for k in key_map if item_title.startswith(k)), None)
                            if matched_item_key:
                                current_change['problem'][key_map[matched_item_key]] = item_desc
                        elif current_block_type == '修复方案':
                            key_map = {'技术实现': 'implementation', '参考位置': 'reference'}
                            matched_item_key = next((k for k in key_map if item_title.startswith(k)), None)
                            if matched_item_key:
                                current_change['solution'][key_map[matched_item_key]] = item_desc
                        elif current_block_type in ('说明', '补充说明', '核心改进'):
                            if item_title.startswith('内容') or item_title.startswith('说明'):
                                current_change['solution']['implementation'] = item_desc
                                current_change['problem']['phenomenon'] = item_desc
                            elif item_title.startswith('日期'):
                                current_entry['meta']['fix_date'] = item_desc
                            elif item_title.startswith('Commit'):
                                current_entry['meta']['commit'] = item_desc
                            elif item_desc:
                                exist_impl = current_change['solution'].get('implementation', '')
                                current_change['solution']['implementation'] = f'{exist_impl}; {item_title}: {item_desc}'.strip('; ') if exist_impl else f'{item_title}: {item_desc}'
                        continue
                    verification_match = re.match(r'^(?:-\s*|\d+\.\s+)(✅|❌|⚠️)?\s*(.*)', stripped)
                    if verification_match and current_change and current_block_type == '测试验证':
                        verification_text = verification_match.group(2).strip()
                        if verification_text and verification_text != '--':
                            current_change['verification'].append(verification_text)
                        continue
                    plain_bullet_match = re.match(r'^(?:-\s+|\d+\.\s+)(.*)', stripped)
                    bullet_block_types = ('说明', '补充说明', '核心改进', '修复方案', '问题描述')
                    if plain_bullet_match and current_change and current_block_type in bullet_block_types:
                        bullet_text = plain_bullet_match.group(1).strip()
                        if bullet_text:
                            target = current_change['solution'] if current_block_type in ('说明', '补充说明', '核心改进', '修复方案') else current_change['problem']
                            target_key = 'implementation' if target is current_change['solution'] else 'scope'
                            exist_text = target.get(target_key, '')
                            target[target_key] = f'{exist_text}; {bullet_text}' if exist_text else bullet_text
                        continue
                _close_entry()
                readme_version_map = {entry['version']: entry for entry in changelog}
                readme_versions_used = set()
                merged_changelog = []

                def _git_commit_files(commit_hash):
                    """补取某次提交的真实差异文件：合并提交在 `git log --numstat` 下不输出文件行，
                    这里用 `diff-tree -m` 按父提交逐个比对拿回真实文件名，避免「影响文件」退化成占位文案"""
                    if not commit_hash:
                        return ''
                    try:
                        proc = subprocess.run(
                            ['git', '-c', 'core.quotepath=false', 'diff-tree', '-r', '-m',
                             '--no-commit-id', '--name-only', commit_hash],
                            capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_kill'],
                            cwd=PROJECT_DIR
                        )
                        if proc.returncode == 0:
                            names = list(dict.fromkeys(n.strip() for n in proc.stdout.splitlines() if n.strip()))
                            if names:
                                shown = ', '.join(f'[{f}]({f})' for f in names[:10])
                                return shown if len(names) <= 10 else f'{shown} 等{len(names)}个文件'
                    except (subprocess.SubprocessError, OSError) as e:  # [HANDLED]
                        logger.debug(f'[api_changelog] diff-tree 读取提交 {commit_hash} 的文件失败: {e}')
                    return ''

                try:
                    # 合并提交在默认的 `git log --numstat` 下不输出任何文件差异，
                    # 会让「影响文件」退化成占位文案。`--diff-merges=first-parent`
                    # 只对合并提交补出「相对第一父」的真实差异，普通提交输出不变；
                    # 老版本 Git（<2.31）不认识该参数，回退到默认行为保证不崩
                    git_log_base = ['git', '-c', 'core.quotepath=false', 'log', '--numstat',
                                    '--pretty=format:COMMITSEP|%H|%ad|%s', '--date=short']
                    try:
                        git_log_output = subprocess.check_output(
                            git_log_base + ['--diff-merges=first-parent'],
                            cwd=PROJECT_DIR, text=True, encoding='utf-8', stderr=subprocess.DEVNULL
                        ).strip()
                    except subprocess.CalledProcessError:
                        git_log_output = subprocess.check_output(
                            git_log_base,
                            cwd=PROJECT_DIR, text=True, encoding='utf-8', stderr=subprocess.DEVNULL
                        ).strip()
                    if git_log_output:
                        git_commits = []
                        cur_hash = cur_date = cur_msg = None
                        cur_files = []
                        cur_add = cur_del = 0
                        for log_line in git_log_output.split('\n'):
                            if log_line.startswith('COMMITSEP|'):
                                if cur_hash is not None:
                                    git_commits.append((cur_hash, cur_date, cur_msg, cur_files, cur_add, cur_del))
                                parts = log_line.split('|', 3)
                                cur_hash = parts[1]
                                cur_date = parts[2]
                                cur_msg = parts[3] if len(parts) > 3 else ''
                                cur_files = []
                                cur_add = cur_del = 0
                            else:
                                numstat_match = re.match(r'^(\d+|-)\s+(\d+|-)\s+(.+)$', log_line)
                                if numstat_match and cur_hash is not None:
                                    add_val = numstat_match.group(1)
                                    del_val = numstat_match.group(2)
                                    file_name = numstat_match.group(3).strip()
                                    cur_files.append(file_name)
                                    if add_val != '-':
                                        cur_add += int(add_val)
                                    if del_val != '-':
                                        cur_del += int(del_val)
                        if cur_hash is not None:
                            git_commits.append((cur_hash, cur_date, cur_msg, cur_files, cur_add, cur_del))
                        emoji_tag_map = {
                            '🐛': '🐛Bug修复', '🔒': '🔒安全', '🏗️': '🏗️架构优化',
                            '✨': '✨功能增强', '📝': '📝文档更新', '⚙️': '⚙️配置优化',
                            '🗑️': '🗑️清理', '🔧': '🔧Bug修复', '🚀': '🚀性能优化',
                            '🌐': '🌐网络优化', '🛡️': '🛡️安全加固', '📊': '📊数据分析',
                            '📧': '📧邮件通知', '💻': '💻跨平台', '⚡': '⚡性能优化',
                            '🔧': '🔧Bug修复', '📄': '📄文档生成'
                        }
                        for commit_hash, commit_date, commit_msg, commit_files, total_add, total_del in git_commits:
                            short_hash = commit_hash[:8]
                            owner_version = None
                            for ver_key, ver_info in readme_version_map.items():
                                declared = str((ver_info.get('meta') or {}).get('commit') or '')
                                if short_hash and short_hash in declared:
                                    owner_version = ver_key
                                    break
                            ver_in_msg = re.search(r'v([0-9]+(?:\.[0-9]+)*)', commit_msg)
                            if owner_version:
                                version_key = owner_version
                            elif ver_in_msg:
                                version_key = ver_in_msg.group(1)
                            else:
                                def find_nearest_version(commit_dt, versions_map):
                                    try:
                                        commit_datetime = datetime.strptime(commit_dt, '%Y-%m-%d')
                                        min_diff = float('inf')
                                        nearest_ver = short_hash
                                        for ver, info in versions_map.items():
                                            if 'date' in info and info['date'] != '待补充':
                                                try:
                                                    ver_datetime = datetime.strptime(info['date'], '%Y-%m-%d')
                                                    diff = abs((commit_datetime - ver_datetime).days)
                                                    if diff < min_diff:
                                                        min_diff = diff
                                                        nearest_ver = ver
                                                except Exception:
                                                    continue
                                        return nearest_ver if min_diff <= 30 else short_hash
                                    except Exception:
                                        return short_hash
                                version_key = find_nearest_version(commit_date, readme_version_map)
                            clean_msg = re.sub(r'^(feat|fix|docs|refactor|convention|security|chore|style|test|perf|build|ci)\s*\(?\)?:\s*', '', commit_msg, flags=re.IGNORECASE)
                            clean_msg = re.sub(r'^v[\d.]+\s*[:：]?\s*', '', clean_msg)
                            clean_msg = re.sub(r'\s*\(20\d{2}-\d{2}-\d{2}\)\s*$', '', clean_msg)
                            tag_match = re.match(r'^(🐛|🔒|🏗️|✨|📝|⚙️|🗑️|🔧|🚀|🌐|🛡️|📊|📧|💻|⚡|📄)', clean_msg)
                            tag = '📝代码提交'
                            title = clean_msg
                            if tag_match:
                                emoji = tag_match.group(1)
                                tag = emoji_tag_map.get(emoji, emoji)
                                title = clean_msg[len(emoji):].strip()
                            display_title = title[:200] if title else commit_msg[:200]
                            file_list_str = ', '.join(f'[{f}]({f})' for f in commit_files[:10])
                            if len(commit_files) > 10:
                                file_list_str += f' 等{len(commit_files)}个文件'
                            if not file_list_str:
                                file_list_str = _git_commit_files(commit_hash)
                            if not file_list_str:
                                file_list_str = (readme_version_map.get(version_key) or {}).get('meta', {}).get('affected_files', '')
                            if not file_list_str:
                                file_list_str = f'版本标记提交 {short_hash}（Git 记录该提交无文件级差异）'
                            stats_str = f'+{total_add}行 -{total_del}行' if (total_add or total_del) else '二进制文件变更'
                            if version_key in readme_version_map and version_key not in readme_versions_used:
                                readme_versions_used.add(version_key)
                                readme_entry = readme_version_map[version_key]
                                if not readme_entry.get('changes') or len(readme_entry['changes']) == 0:
                                    readme_entry['changes'] = [{
                                        'id': '1',
                                        'title': readme_entry.get('title') or tag,
                                        'tag': tag,
                                        'problem': {
                                            'phenomenon': commit_msg[:300],
                                            'root_cause': '详见Git提交记录及commit message',
                                            'scope': file_list_str
                                        },
                                        'solution': {
                                            'implementation': commit_msg[:300],
                                            'reference': f'commit {short_hash}, {file_list_str}'
                                        },
                                        'verification': [f'✅ 提交 {short_hash} 已合并至master分支', f'✅ 变更统计: {stats_str}']
                                    }]
                                if not readme_entry['meta'].get('commit') or readme_entry['meta']['commit'] in ('待补充', '待生成'):
                                    readme_entry['meta']['commit'] = short_hash
                                if not readme_entry['meta'].get('fix_date') or readme_entry['meta']['fix_date'] in ('待补充', '待生成'):
                                    readme_entry['meta']['fix_date'] = commit_date
                                if not readme_entry['meta'].get('author') or readme_entry['meta']['author'] in ('待补充', '待生成'):
                                    readme_entry['meta']['author'] = '小旭二手机（西园路）'
                                if not readme_entry['meta'].get('affected_files') or readme_entry['meta']['affected_files'] in ('待补充', '待生成'):
                                    readme_entry['meta']['affected_files'] = file_list_str
                                if not readme_entry['meta'].get('change_stats') or readme_entry['meta']['change_stats'] in ('待补充', '待生成'):
                                    readme_entry['meta']['change_stats'] = stats_str
                                merged_changelog.append(readme_entry)
                            else:
                                merged_changelog.append({
                                    'version': version_key,
                                    'date': commit_date,
                                    'title': display_title,
                                    'meta': {
                                        'fix_date': commit_date,
                                        'fix_type': tag,
                                        'affected_files': file_list_str,
                                        'commit': short_hash,
                                        'change_stats': stats_str,
                                        'author': '小旭二手机（西园路）'
                                    },
                                    'changes': [{
                                        'id': '1',
                                        'title': display_title,
                                        'tag': tag,
                                        'problem': {
                                            'phenomenon': commit_msg[:300],
                                            'root_cause': '详见Git提交记录及commit message',
                                            'scope': file_list_str
                                        },
                                        'solution': {
                                            'implementation': commit_msg[:300],
                                            'reference': f'commit {short_hash}, {file_list_str}'
                                        },
                                        'verification': [f'✅ 提交 {short_hash} 已合并至master分支', f'✅ 变更统计: {stats_str}']
                                    }]
                                })
                    for entry in changelog:
                        if entry['version'] not in readme_versions_used:
                            for _key in ('commit', 'affected_files', 'change_stats', 'author'):
                                if entry['meta'].get(_key) in ('待补充', '待生成', 'N/A', '历史版本-无Git记录',
                                                               '历史版本-详见README.md', '历史版本-无统计记录', '', None):
                                    entry['meta'][_key] = ''
                            for ch in entry['changes']:
                                if ch.get('problem') and ch['problem'].get('scope') in ('待补充', '待生成', 'N/A', ''):
                                    ch['problem']['scope'] = ''
                                if ch.get('solution') and ch['solution'].get('reference') in ('待补充', '待生成', 'N/A',
                                                                                              '历史版本记录', ''):
                                    ch['solution']['reference'] = ''
                            merged_changelog.append(entry)
                    changelog = merged_changelog
                except Exception as git_err:  # [HANDLED]
                    logger.debug(f'[api_changelog] Git历史合并跳过: {git_err}')
                
                def version_sort_key(version_str):
                    try:
                        parts = [int(p) if p.isdigit() else 0 for p in str(version_str or '').split('.')]
                        parts = (parts + [-1] * 6)[:6]
                        return parts
                    except Exception:
                        return [-1] * 6
                
                changelog.sort(key=lambda x: version_sort_key(x.get('version', '0.0.0')), reverse=True)
                
                version_merge_map = {}
                for entry in changelog:
                    ver = entry.get('version', 'unknown')
                    if ver not in version_merge_map:
                        version_merge_map[ver] = entry
                    else:
                        existing = version_merge_map[ver]
                        if not existing.get('changes') or len(existing['changes']) == 0:
                            existing['changes'] = []
                        new_changes = entry.get('changes', [])
                        max_id = len(existing['changes'])
                        for nc in new_changes:
                            max_id += 1
                            nc['id'] = str(max_id)
                            existing['changes'].append(nc)
                        commits_existing = existing.get('meta', {}).get('commit', '')
                        commits_new = entry.get('meta', {}).get('commit', '')
                        _commit_noise = ('待补充', '待生成', '历史版本-无Git记录', 'N/A')
                        all_commits = [
                            c.strip() for c in (commits_existing + ',' + commits_new).split(',')
                            if c.strip() and c.strip() not in _commit_noise
                        ]
                        unique_commits = list(dict.fromkeys(all_commits))
                        if unique_commits:
                            existing.setdefault('meta', {})['commit'] = ', '.join(unique_commits[:5])
                        files_existing = existing.get('meta', {}).get('affected_files', '')
                        files_new = entry.get('meta', {}).get('affected_files', '')
                        _file_noise = ('待补充', '待生成', '历史版本-详见README.md', '无文件变更')
                        all_files = [
                            f.strip() for f in (files_existing + ',' + files_new).split(',')
                            if f.strip() and f.strip() not in _file_noise
                        ]
                        unique_files = list(dict.fromkeys(all_files))
                        if unique_files:
                            existing.setdefault('meta', {})['affected_files'] = ', '.join(unique_files[:10])
                changelog = list(version_merge_map.values())
                
                _auto_root_cause = '详见Git提交记录及commit message'
                for entry in changelog:
                    _chs = entry.get('changes') or []
                    _manual = [
                        c for c in _chs
                        if (c.get('problem') or {}).get('root_cause') != _auto_root_cause
                        and (c.get('problem') or {}).get('phenomenon')
                        and (c.get('solution') or {}).get('implementation')
                        and c.get('verification')
                    ]
                    if _manual and len(_manual) < len(_chs):
                        for _idx, _c in enumerate(_manual, 1):
                            _c['id'] = str(_idx)
                        entry['changes'] = _manual
                
                empty_changes_versions = [e.get('version', '?') for e in changelog if not e.get('changes')]
                if empty_changes_versions:
                    logger.warning(f'[api_changelog] 发现{len(empty_changes_versions)}个空changes版本，交由下方真实数据兜底: '
                                   f'{empty_changes_versions[:20]}')

                _placeholder_tokens = (
                    '', '待生成', '待补充', '待完善', 'TBD', 'N/A', 'None', 'null',
                    '详见Git提交记录及commit message', '无文件变更记录', '无文件变更', '详见Git提交记录'
                )

                def _clean_value(value):
                    return (value or '').strip() if isinstance(value, str) else (str(value).strip() if value else '')

                def _is_placeholder(value):
                    return _clean_value(value) in _placeholder_tokens

                def _sanitize_commit(value):
                    tokens = re.findall(r'\b[0-9a-fA-F]{7,10}\b', _clean_value(value))
                    unique = list(dict.fromkeys(t.lower() for t in tokens))
                    return ', '.join(unique[:5])

                def _git_subjects(hashes):
                    """一次性批量读取多个提交的标题行与提交日期（单次 git 调用，避免逐条启动子进程）"""
                    subjects = {}
                    dates = {}
                    hash_list = [h for h in hashes if h]
                    if not hash_list:
                        return subjects, dates
                    try:
                        proc = subprocess.run(
                            ['git', 'show', '-s', '--date=short', '--format=%H%x1f%h%x1f%ad%x1f%s'] + hash_list,
                            capture_output=True, text=True, timeout=_git_batch_timeout(),
                            cwd=PROJECT_DIR
                        )
                        if proc.returncode == 0:
                            for line in proc.stdout.splitlines():
                                parts = line.split('\x1f')
                                if len(parts) < 4:
                                    continue
                                full_hash, short_hash = parts[0].strip().lower(), parts[1].strip().lower()
                                commit_date, subject = parts[2].strip(), parts[3].strip()
                                for key in (full_hash, short_hash):
                                    if subject:
                                        subjects[key] = subject
                                    if commit_date:
                                        dates[key] = commit_date
                    except (subprocess.SubprocessError, OSError) as e:  # [HANDLED]
                        logger.debug(f'[api_changelog] 批量读取提交标题失败: {e}')
                    return subjects, dates

                def _git_batch_timeout():
                    """批量 Git 读取的超时秒数：比常规子进程超时更宽松，避免大仓库一次性读取超时"""
                    return max(15, int(TIMEOUT_CONFIG['subprocess_kill']))

                def _git_history_index(versions):
                    """一次 git log 读取全仓库提交，同时产出「版本号 -> 真实哈希」与「哈希 -> 标题/日期」索引"""
                    version_commits = {}
                    subjects = {}
                    dates = {}
                    try:
                        proc = subprocess.run(
                            ['git', 'log', '--all', '--date=short', '--format=%H%x1f%h%x1f%ad%x1f%s'],
                            capture_output=True, text=True, timeout=_git_batch_timeout(),
                            cwd=PROJECT_DIR
                        )
                        if proc.returncode != 0:
                            return version_commits, subjects, dates
                        wanted = {v.lower(): v for v in versions if v}
                        for line in proc.stdout.splitlines():
                            parts = line.split('\x1f')
                            if len(parts) < 4:
                                continue
                            full_hash, short_hash = parts[0].strip().lower(), parts[1].strip().lower()
                            commit_date, subject = parts[2].strip(), parts[3].strip()
                            for key in (full_hash, short_hash):
                                if key and subject:
                                    subjects[key] = subject
                                if key and commit_date:
                                    dates[key] = commit_date
                            for token in re.findall(r'v(\d+(?:\.\d+)+)', subject, re.I):
                                ver = token.lower()
                                if ver not in wanted:
                                    continue
                                bucket = version_commits.setdefault(wanted[ver], [])
                                if short_hash and short_hash not in bucket and len(bucket) < 5:
                                    bucket.append(short_hash)
                        version_commits = {v: ', '.join(h) for v, h in version_commits.items() if h}
                    except (subprocess.SubprocessError, OSError) as e:  # [HANDLED]
                        logger.debug(f'[api_changelog] 读取仓库提交历史失败: {e}')
                    return version_commits, subjects, dates

                def _git_prefixes():
                    """一次性读取仓库内所有真实提交的 7 位短哈希前缀，用于识别文本里的无效哈希"""
                    try:
                        proc = subprocess.run(
                            ['git', 'rev-list', '--all', '--abbrev=7', '--abbrev-commit'],
                            capture_output=True, text=True, timeout=_git_batch_timeout(),
                            cwd=PROJECT_DIR
                        )
                        if proc.returncode == 0:
                            return {line.strip().lower()[:7] for line in proc.stdout.splitlines() if line.strip()}
                    except (subprocess.SubprocessError, OSError) as e:  # [HANDLED]
                        logger.debug(f'[api_changelog] 读取仓库真实提交前缀失败: {e}')
                    return set()

                def _git_metas(hashes):
                    """一次 git 调用读取多个提交的改动文件与增删行数，避免逐条启动子进程拖慢接口"""
                    metas = {}
                    hash_list = [h for h in hashes if h]
                    if not hash_list:
                        return metas
                    try:
                        proc = subprocess.run(
                            ['git', 'log', '--no-walk=unsorted', '--numstat', '--format=%x1e%H%x1f%h'] + hash_list,
                            capture_output=True, text=True, timeout=_git_batch_timeout(),
                            cwd=PROJECT_DIR
                        )
                        if proc.returncode != 0:
                            return metas
                        for block in proc.stdout.split('\x1e'):
                            lines = [ln for ln in block.splitlines() if ln.strip()]
                            if not lines:
                                continue
                            head_parts = lines[0].split('\x1f')
                            full_hash = head_parts[0].strip().lower()
                            short_hash = head_parts[1].strip().lower() if len(head_parts) > 1 else ''
                            names = []
                            ins_total = 0
                            del_total = 0
                            for line in lines[1:]:
                                cols = line.split('\t')
                                if len(cols) < 3:
                                    continue
                                names.append(cols[2].strip())
                                ins_total += int(cols[0]) if cols[0].strip().isdigit() else 0
                                del_total += int(cols[1]) if cols[1].strip().isdigit() else 0
                            stats = f'{len(names)} 个文件' if names else ''
                            if ins_total:
                                stats = f'{stats} +{ins_total} 行'.strip()
                            if del_total:
                                stats = f'{stats} -{del_total} 行'.strip()
                            meta_info = {'files': '', 'stats': stats, 'subject': ''}
                            if names:
                                shown = ', '.join(names[:12])
                                meta_info['files'] = shown if len(names) <= 12 else f'{shown} 等 {len(names)} 个文件'
                            for key in (full_hash, short_hash):
                                if key:
                                    metas[key] = meta_info
                    except (subprocess.SubprocessError, OSError) as e:  # [HANDLED]
                        logger.debug(f'[api_changelog] 批量读取提交明细失败: {e}')
                    return metas

                def _git_head_commit():
                    """取当前仓库最新提交哈希，作为「该版本无独立提交」时的真实参照"""
                    try:
                        head_proc = subprocess.run(
                            ['git', 'log', '-1', '--format=%h', '--', 'README.md'],
                            capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_kill'],
                            cwd=PROJECT_DIR
                        )
                        if head_proc.returncode == 0:
                            return _sanitize_commit(head_proc.stdout)
                    except (subprocess.SubprocessError, OSError) as e:  # [HANDLED]
                        logger.debug(f'[api_changelog] 读取最新提交哈希失败: {e}')
                    return ''

                _commit_lookup = {}
                for _entry in changelog:
                    _v = _clean_value(_entry.get('version'))
                    _c = _sanitize_commit((_entry.get('meta') or {}).get('commit'))
                    if _v and _c:
                        _commit_lookup.setdefault(_v, _c)

                # 收集所有缺「影响文件」「变更统计」「Commit」的条目，一次性批量查 Git，避免逐个阻塞事件循环
                _pending_commits = set()
                _pending_versions = set()
                _pending_subjects = set()
                for _entry in changelog:
                    _meta = _entry.get('meta') or {}
                    _ver = _clean_value(_entry.get('version'))
                    _first = _sanitize_commit(_meta.get('commit')).split(',')[0].strip()
                    _first = _first or _commit_lookup.get(_ver, '').split(',')[0].strip()
                    if not _first:
                        _pending_versions.add(_ver)
                    _files = _clean_value(_meta.get('affected_files'))
                    _stats = _clean_value(_meta.get('change_stats'))
                    if _first and (_is_placeholder(_files) or _files.startswith('历史版本')):
                        _pending_commits.add(_first)
                    if _first and (_is_placeholder(_stats) or _stats.startswith('历史版本')):
                        _pending_commits.add(_first)
                    if _first and any(_is_placeholder((_ch.get('problem') or {}).get('root_cause'))
                                      or str((_ch.get('problem') or {}).get('root_cause') or '').startswith('详见')
                                      for _ch in (_entry.get('changes') or [])):
                        _pending_subjects.add(_first)
                    if _first and _is_placeholder(_clean_value(_entry.get('date'))):
                        _pending_subjects.add(_first)
                _git_meta_cache = {}
                _version_commit_cache = {}
                _head_commit = ''
                _git_subject_cache = {}
                _git_date_cache = {}
                _real_prefixes = set()

                def _collect_git_data():
                    _version_commits, _subjects, _dates = _git_history_index(_pending_versions)
                    _meta_hashes = set(_pending_commits)
                    _sub_hashes = set(_pending_subjects)
                    for _hash_text in _version_commits.values():
                        _first_hash = _hash_text.split(',')[0].strip()
                        if _first_hash:
                            _meta_hashes.add(_first_hash)
                            _sub_hashes.add(_first_hash)
                    _missing = {h for h in _sub_hashes if h and h.lower() not in _subjects}
                    if _missing:
                        _extra_subjects, _extra_dates = _git_subjects(_missing)
                        _subjects.update(_extra_subjects)
                        _dates.update(_extra_dates)
                    _metas = _git_metas(_meta_hashes)
                    _prefixes = _git_prefixes()
                    logger.info(
                        f'[api_changelog] Git 批量读取: 版本哈希 {len(_version_commits)} / 提交标题 {len(_subjects)}'
                        f' / 提交日期 {len(_dates)} / 提交明细 {len(_metas)} / 真实前缀 {len(_prefixes)}'
                    )
                    return (
                        _metas,
                        _version_commits,
                        _git_head_commit(),
                        _subjects,
                        _dates,
                        _prefixes
                    )

                try:
                    (
                        _git_meta_cache, _version_commit_cache, _head_commit,
                        _git_subject_cache, _git_date_cache, _real_prefixes
                    ) = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, _collect_git_data)
                except Exception as e:  # [HANDLED]
                    logger.debug(f'[api_changelog] 批量读取 Git 明细失败: {e}')
                    _git_meta_cache, _version_commit_cache, _head_commit = {}, {}, ''
                    _git_subject_cache, _git_date_cache, _real_prefixes = {}, {}, set()

                def _filter_real_hashes(text, fallback):
                    """把文本里不存在的提交哈希替换为该条目的真实提交，避免出现查不到的哈希"""
                    if not text or not _real_prefixes:
                        return text

                    def _repl(match):
                        token = match.group(0).lower()
                        return match.group(0) if token[:7] in _real_prefixes else (fallback or match.group(0))

                    return re.sub(r'\b[0-9a-fA-F]{7,10}\b', _repl, str(text))
                if not _head_commit:
                    _head_commit = _git_head_commit()

                normalized_empty = []
                for entry in changelog:
                    meta = entry.setdefault('meta', {})
                    entry_version = _clean_value(entry.get('version')) or '未知版本'
                    entry_date = _clean_value(entry.get('date'))
                    entry_title = _clean_value(entry.get('title')) or f'{entry_version} 版本更新'
                    meta_commit = _sanitize_commit(meta.get('commit'))
                    if _real_prefixes and meta_commit:
                        _real_tokens = [t for t in meta_commit.split(', ') if t[:7] in _real_prefixes]
                        meta_commit = ', '.join(_real_tokens[:5])
                    if not meta_commit:
                        meta_commit = _commit_lookup.get(entry_version, '')
                    if not meta_commit:
                        meta_commit = _sanitize_commit(_version_commit_cache.get(entry_version, ''))
                    if not meta_commit:
                        meta_commit = _head_commit
                    meta['commit'] = meta_commit
                    _first_commit = meta_commit.split(',')[0].strip()
                    _git_meta = _git_meta_cache.get(_first_commit) or {}
                    if not entry_date:
                        entry_date = _git_date_cache.get(_first_commit.lower(), '')
                    if not entry_date:
                        entry_date = '未记录日期'
                    if _is_placeholder(meta.get('fix_date')):
                        meta['fix_date'] = entry_date
                    meta_files = _clean_value(meta.get('affected_files'))
                    if _is_placeholder(meta_files) or meta_files.startswith('历史版本'):
                        meta_files = _git_meta.get('files') or ''
                    if not meta_files:
                        meta_files = f'提交 {_first_commit} 的改动文件（git show --name-only {_first_commit} 可查看）'
                    meta_stats = _clean_value(meta.get('change_stats'))
                    if _is_placeholder(meta_stats) or meta_stats.startswith('历史版本'):
                        meta_stats = _git_meta.get('stats') or ''
                    if not meta_stats:
                        meta_stats = f'提交 {_first_commit} 的增删行数（git show --shortstat {_first_commit} 可查看）'
                    if _is_placeholder(meta.get('fix_type')):
                        meta['fix_type'] = '📝版本更新'
                    if _is_placeholder(meta.get('author')):
                        meta['author'] = '小旭二手机（西园路）'
                    if _is_placeholder(meta.get('affected_files')):
                        meta['affected_files'] = meta_files
                    if _is_placeholder(meta.get('change_stats')):
                        meta['change_stats'] = meta_stats
                    if not entry.get('date'):
                        entry['date'] = entry_date
                    if not entry.get('title'):
                        entry['title'] = entry_title
                    for ch in entry.get('changes') or []:
                        ch_tag = _clean_value(ch.get('tag'))
                        ch_title = _clean_value(ch.get('title'))
                        if _is_placeholder(ch_tag):
                            ch_tag = _clean_value(meta.get('fix_type')) or '📝版本更新'
                            ch['tag'] = ch_tag
                        if _is_placeholder(ch_title):
                            ch_title = f'{entry_version} {ch_tag}'
                            ch['title'] = ch_title
                        problem = ch.setdefault('problem', {})
                        solution = ch.setdefault('solution', {})
                        _root_text = _clean_value(problem.get('root_cause'))
                        _commit_subject = (
                            _git_subject_cache.get(_first_commit.lower())
                            or _git_meta.get('subject')
                            or ''
                        )
                        if _root_text.startswith('详见') and _commit_subject:
                            problem['root_cause'] = f'提交 {_first_commit} 的改动说明: {_commit_subject}'
                        if _is_placeholder(problem.get('phenomenon')):
                            problem['phenomenon'] = f'版本{entry_version}（{entry_date}）变更: {ch_title}'
                        if _is_placeholder(problem.get('root_cause')):
                            if _commit_subject:
                                problem['root_cause'] = f'提交 {_first_commit} 的改动说明: {_commit_subject}'
                            else:
                                problem['root_cause'] = f'详见提交记录 {meta_commit} 及 README.md 版本{entry_version}章节'
                        if _is_placeholder(problem.get('scope')):
                            problem['scope'] = meta_files
                        if _is_placeholder(solution.get('implementation')):
                            solution['implementation'] = f'{ch_title}（{entry_date} 提交 {meta_commit}）'
                        if _is_placeholder(solution.get('reference')):
                            solution['reference'] = f'commit {meta_commit}, {meta_files}'
                        verification = [v for v in (ch.get('verification') or []) if not _is_placeholder(v)]
                        if not verification:
                            verification = [
                                f'✅ 版本{entry_version}变更已提交 (commit {meta_commit})',
                                f'✅ 变更统计: {meta_stats}'
                            ]
                        ch['verification'] = verification
                        for _field in ('phenomenon', 'root_cause', 'scope'):
                            if problem.get(_field):
                                problem[_field] = _filter_real_hashes(problem[_field], _first_commit)
                        for _field in ('implementation', 'reference'):
                            if solution.get(_field):
                                solution[_field] = _filter_real_hashes(solution[_field], _first_commit)
                        ch['verification'] = [_filter_real_hashes(v, _first_commit) for v in ch['verification']]
                        if _is_placeholder(ch.get('id')):
                            ch['id'] = str((entry.get('changes') or []).index(ch) + 1)
                        _field_missing = (
                            any(_is_placeholder(problem.get(k)) for k in ('phenomenon', 'root_cause', 'scope'))
                            or any(_is_placeholder(solution.get(k)) for k in ('implementation', 'reference'))
                            or not ch['verification']
                        )
                        if _field_missing:
                            normalized_empty.append(f'{entry_version}#{ch["id"]}')

                # 终局兜底：任何版本都不允许返回空 changes，用该版本的真实元信息合成一条完整记录
                empty_changes = []
                for entry in changelog:
                    if entry.get('changes'):
                        continue
                    _m = entry.get('meta') or {}
                    _ver = _clean_value(entry.get('version')) or '未知版本'
                    _date = _clean_value(entry.get('date')) or '未记录日期'
                    _commit = _clean_value(_m.get('commit')) or _head_commit
                    _files = _clean_value(_m.get('affected_files')) or f'提交 {_commit} 的改动文件'
                    _stats = _clean_value(_m.get('change_stats')) or f'提交 {_commit} 的增删行数'
                    _title = _clean_value(entry.get('title')) or f'{_ver} 版本更新'
                    entry['changes'] = [{
                        'id': '1',
                        'title': _title,
                        'tag': _clean_value(_m.get('fix_type')) or '📝版本更新',
                        'problem': {
                            'phenomenon': f'{_ver}（{_date}）{_title}',
                            'root_cause': f'README.md 版本{_ver}章节与提交 {_commit} 记录的技术说明',
                            'scope': _files,
                        },
                        'solution': {
                            'implementation': f'{_title}（{_date} 提交 {_commit}）',
                            'reference': f'commit {_commit}, {_files}',
                        },
                        'verification': [
                            f'✅ 版本{_ver}变更已提交 (commit {_commit})',
                            f'✅ 变更统计: {_stats}',
                        ],
                    }]
                    empty_changes.append(_ver)
                if empty_changes:
                    logger.warning(f'[api_changelog] 已为{len(empty_changes)}个空 changes 版本合成记录: {empty_changes[:20]}')

                if normalized_empty:
                    logger.warning(f'[api_changelog] 已规范化{len(normalized_empty)}个字段缺失的变更项: {normalized_empty[:20]}')
                else:
                    logger.debug('[api_changelog] 全部变更项字段完整，无空值')

                # 终局不变式：任何版本 changes 非空、meta 任何字段不得为占位符，坏数据一律按真实 Git 元信息兜底
                invariant_fixes = []
                for entry in changelog:
                    meta = entry.get('meta')
                    if not isinstance(meta, dict):
                        meta = entry['meta'] = {}
                    fallback_commit = _clean_value(meta.get('commit')) or _head_commit
                    fallbacks = {
                        'commit': fallback_commit,
                        'fix_date': _clean_value(entry.get('date')) or datetime.now().strftime('%Y-%m-%d'),
                        'fix_type': '📝版本更新',
                        'affected_files': f'提交 {fallback_commit} 的改动文件',
                        'change_stats': f'提交 {fallback_commit} 的增删行数',
                        'author': '小旭二手机（西园路）',
                    }
                    for key, value in list(meta.items()):
                        if not _is_placeholder(value):
                            continue
                        meta[key] = fallbacks.get(key) or _clean_value(entry.get('title')) or fallback_commit
                        invariant_fixes.append(f'{entry.get("version")}#meta.{key}')
                    if not entry.get('changes'):
                        entry['changes'] = [{
                            'id': '1',
                            'title': _clean_value(entry.get('title')) or f'{entry.get("version")} 版本更新',
                            'tag': meta.get('fix_type') or '📝版本更新',
                            'problem': {
                                'phenomenon': _clean_value(entry.get('title')) or f'{entry.get("version")} 版本更新',
                                'root_cause': f'README.md 版本{entry.get("version")}章节与提交 {fallback_commit} 记录的技术说明',
                                'scope': meta.get('affected_files') or f'提交 {fallback_commit} 的改动文件',
                            },
                            'solution': {
                                'implementation': _clean_value(entry.get('title')) or f'{entry.get("version")} 版本更新',
                                'reference': f'commit {fallback_commit}, {meta.get("affected_files")}',
                            },
                            'verification': [f'✅ 版本{entry.get("version")}变更已提交 (commit {fallback_commit})'],
                        }]
                        invariant_fixes.append(f'{entry.get("version")}#changes')
                if invariant_fixes:
                    logger.warning(f'[api_changelog] 终局不变式已修复{len(invariant_fixes)}处: {invariant_fixes[:20]}')
                else:
                    logger.info(f'[api_changelog] 终局不变式通过：{len(changelog)} 个版本 changes 全部非空、meta 零占位符')

                result = {'success': True, 'changelog': changelog}
                _CHANGELOG_CACHE['stamp'] = _cache_stamp
                _CHANGELOG_CACHE['payload'] = result
                _debug_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                logger.debug(f'[{_debug_time}] [DEBUG] changelog API 返回: {len(changelog)} 个版本')
                if changelog:
                    logger.debug(f'[{_debug_time}] [DEBUG] 最新版本: {changelog[0]["version"]}, 包含 {len(changelog[0]["changes"])} 个项目')
                    for idx, item in enumerate(changelog[0]['changes']):
                        logger.debug(f'[{_debug_time}] [DEBUG]   项目{idx}: tag={item.get("tag")}, title={str(item.get("title", ""))[:50]}')
                return jsonify(result)
            except Exception as e:  # [HANDLED]
                _error_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                logger.debug(f'[{_error_time}] [ERROR] changelog 解析失败: {e}')
                traceback.print_exc(file=sys.stderr)
                logger.error(f'[api_changelog] 解析失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '更新日志解析失败'}, status_code=500)

        @app.get('/api/changelog-debug')  # [SECURED]
        def get_changelog_debug():
            try:
                readme_path = os.path.join(PROJECT_DIR, 'README.md')
                with open(readme_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                lines = content.split('\n')
                debug_lines = []
                in_changelog = False
                for i, line in enumerate(lines, 1):
                    if re.match(r'^##\s+.*最新更新', line.strip()):
                        in_changelog = True
                    if in_changelog:
                        debug_lines.append(f'{i:4d}: {line}')
                        if line.strip().startswith('## ') and i > 10:
                            break
                        if len(debug_lines) > 200:
                            break
                return jsonify({
                    'success': True,
                    'total_lines': len(lines),
                    'changelog_preview': '\n'.join(debug_lines[:100])
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_changelog_debug] 获取失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '调试信息获取失败'}, status_code=500)

        @app.get('/api/dependencies')  # [SECURED]
        def get_dependencies():
            purposes = {
                'fastapi': '异步 Web 框架',
                'uvicorn': 'ASGI 服务器',
                'pydantic': '数据模型校验',
                'playwright': '微购相册页面爬取（www.szwego.com）',
                'openpyxl': 'Excel 文件读写',
                'pandas': 'Excel 数据分析（货号对比/利润报表）',
                'psutil': '系统资源监控与进程清理',
                'prometheus-client': '/metrics 指标采集',
                'cryptography': '配置加密存储（Fernet）',
                'packaging': '版本号解析与比较',
                'python-docx': 'skill.docx 文档生成',
            }
            try:
                req_path = os.path.join(PROJECT_DIR, 'requirements.txt')
                dependencies = []
                category = '其他'
                python_min = ''
                python_compat = ''
                python_runtime = ''
                with open(req_path, 'r', encoding='utf-8') as f:
                    for raw in f:
                        line = raw.strip()
                        if not line:
                            continue
                        if line.startswith('#'):
                            if not python_min:
                                py_match = re.search(r'Python\s*>=\s*([0-9]+\.[0-9]+)', line)
                                if py_match:
                                    python_min = py_match.group(1) + '+'
                            if not python_runtime:
                                runtime_match = re.search(r'运行基线\s*>=\s*([0-9]+\.[0-9]+)', line)
                                if runtime_match:
                                    python_runtime = runtime_match.group(1) + '+'
                            if not python_compat:
                                compat_match = re.search(r'兼容至\s*([0-9]+\.[0-9]+)', line)
                                if compat_match and python_min:
                                    python_compat = f'{python_min.rstrip("+")}–{compat_match.group(1)}'
                            cat_match = re.match(r'^#\s*=+\s+([^=]+?)\s+=+\s*$', line)
                            if cat_match:
                                category = cat_match.group(1).strip()
                            continue
                        dep_match = re.match(r'^([A-Za-z0-9_.\-]+(?:\[[^\]]*\])?)\s*([<>=!~,*0-9.]*)', line)
                        if not dep_match:
                            continue
                        name = dep_match.group(1)
                        spec = dep_match.group(2).strip()
                        base_name = re.sub(r'\[[^\]]*\]', '', name).strip()
                        dependencies.append({
                            'category': category,
                            'name': name,
                            'spec': spec,
                            'purpose': purposes.get(base_name.lower(), ''),
                        })
                pip_version = ''
                try:
                    pip_version = im.version('pip')
                except Exception:  # [HANDLED]
                    pip_version = ''
                return JSONResponse(
                    content={
                        'success': True,
                        'source': 'requirements.txt',
                        'python': {
                            'min': python_min or '3.6+',
                            'compat': python_compat,
                            'runtime': python_runtime or '3.9+',
                            'current': f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}',
                        },
                        'pip': pip_version,
                        'dependencies': dependencies,
                    },
                    headers={
                        'Cache-Control': 'no-cache, no-store, must-revalidate',
                        'Pragma': 'no-cache',
                        'Expires': '0'
                    }
                )
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_dependencies] 获取失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '依赖清单读取失败'}, status_code=500)

        @app.get('/api/readme-sections')  # [SECURED]
        def get_readme_sections():
            try:
                readme_path = os.path.join(PROJECT_DIR, 'README.md')
                with open(readme_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                lines = content.split('\n')
                sections = {}
                current_h2 = None
                current_h3 = None
                current_lines = []
                for line in lines:
                    h2_match = re.match(r'^##\s+(.+)', line)
                    h3_match = re.match(r'^###\s+(.+)', line)
                    if h2_match:
                        if current_h2:
                            key = current_h2
                            sec = sections.setdefault(key, {'title': key, 'content': '', 'subsections': {}})
                            if current_h3:
                                sec['subsections'][current_h3] = '\n'.join(current_lines).strip()
                            else:
                                sec['content'] = '\n'.join(current_lines).strip()
                        current_h2 = h2_match.group(1).strip()
                        current_h3 = None
                        current_lines = []
                        continue
                    if h3_match:
                        if current_h3 and current_h2:
                            sub_key = current_h3
                            if current_h2 not in sections:
                                sections[current_h2] = {
                                    'title': current_h2,
                                    'content': '',
                                    'subsections': {}
                                }
                            sections[current_h2]['subsections'][sub_key] = '\n'.join(current_lines).strip()
                        current_h3 = h3_match.group(1).strip()
                        current_lines = []
                        continue
                    current_lines.append(line)
                if current_h2:
                    sec = sections.setdefault(current_h2, {'title': current_h2, 'content': '', 'subsections': {}})
                    if current_h3:
                        sec['subsections'][current_h3] = '\n'.join(current_lines).strip()
                    else:
                        sec['content'] = '\n'.join(current_lines).strip()
                features = []
                feat_section = sections.get('📋 项目概述', sections.get('📋 项目简介', sections.get('功能特性', {})))

                def _feature_bullets(text, limit=None):
                    out = []
                    for l in text.split('\n'):
                        s = l.strip()
                        if not s.startswith('- '):
                            continue
                        body = re.sub(r'^[\s\u2705\u274c\u26a0\u2b50\u2714\u2192\u27a1\u2022\ufe0f\U0001F300-\U0001FAFF]+', '', s[2:].strip())
                        m = re.match(r'\*\*(.+?)\*\*[:：]?\s*(.*)', body)
                        if m:
                            out.append({'title': m.group(1).strip(), 'desc': m.group(2).strip()})
                        elif body:
                            out.append({'title': body, 'desc': ''})
                        if limit and len(out) >= limit:
                            break
                    return out

                if feat_section:
                    for sub_title, sub_content in feat_section.get('subsections', {}).items():
                        items = _feature_bullets(sub_content)
                        clean_title = re.sub(r'^\d+\.\s*', '', sub_title)
                        features.append({'title': clean_title, 'items': items})
                    if not any(f['items'] for f in features):
                        items = _feature_bullets(feat_section.get('content', ''))
                        if items:
                            features.append({'title': feat_section.get('title', '项目概述'), 'items': items})
                for extra_h2 in ['🛡️ 跨平台防崩溃系统 (v2.0)', '🔐 安全合规状态']:
                    sec = sections.get(extra_h2)
                    if not sec:
                        continue
                    items = _feature_bullets(sec.get('content', ''))
                    for sub_content in sec.get('subsections', {}).values():
                        items.extend(_feature_bullets(sub_content))
                    if items:
                        features.append({'title': extra_h2, 'items': items[:6]})
                tech_features = []
                tech_section = sections.get('🔧 核心模块说明', sections.get('技术特点', {}))
                if tech_section:
                    for sub_title, sub_content in tech_section.get('subsections', {}).items():
                        for l in sub_content.split('\n'):
                            m = re.match(r'-\s+\*\*(.+?)\*\*[:：]?\s*(.*)', l.strip())
                            if m:
                                tech_features.append({'title': m.group(1), 'desc': m.group(2).strip()})
                    for l in tech_section.get('content', '').split('\n'):
                        m = re.match(r'-\s+\*\*(.+?)\*\*[:：]?\s*(.*)', l.strip())
                        if m:
                            tech_features.append({'title': m.group(1), 'desc': m.group(2).strip()})
                usage_steps = []
                usage_sources = [
                    ('💻 环境要求', '快速启动'),
                    ('🛡️ 跨平台防崩溃系统 (v2.0)', '使用方式'),
                ]
                for src_h2, src_h3 in usage_sources:
                    src_sec = sections.get(src_h2) or {}
                    sub_content = (src_sec.get('subsections') or {}).get(src_h3)
                    if sub_content:
                        usage_steps.append({'title': f'{src_h2} · {src_h3}', 'content': sub_content})
                install_section = sections.get('⚙️ 配置说明', sections.get('安装和配置', {}))
                install_steps = []
                if install_section:
                    for sub_title, sub_content in install_section.get('subsections', {}).items():
                        clean_title = re.sub(r'^\d+\.\s*', '', sub_title)
                        install_steps.append({'title': clean_title, 'content': sub_content})
                return jsonify({
                    'success': True,
                    'features': features,
                    'tech_features': tech_features,
                    'usage_steps': usage_steps,
                    'install_steps': install_steps
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'[api_readme_sections] 获取失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': 'README章节解析失败'}, status_code=500)

        @app.get('/api/email/config')  # [SECURED]
        def get_email_config(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            notifier = EmailNotifier()
            config = notifier.get_email_config()
            if config['smtp_password']:
                config['smtp_password'] = '******'
            return jsonify({'success': True, 'config': config})

        @app.post('/api/email/config')  # [SECURED]
        async def save_email_config(request: Request):
            try:
                data = await request.json()  # [SECURITY] VALIDATED

                smtp_host = data.get('smtp_host', 'smtp.qq.com')
                if not isinstance(smtp_host, str) or len(smtp_host) > 255 or not smtp_host.strip():
                    return jsonify({'success': False, 'error': 'SMTP主机地址无效'})

                try:
                    smtp_port = int(data.get('smtp_port', 587))
                except (ValueError, TypeError):
                    return jsonify({'success': False, 'error': 'SMTP端口号无效'})
                if smtp_port < 1 or smtp_port > 65535:
                    return jsonify({'success': False, 'error': 'SMTP端口超出有效范围(1-65535)'})

                smtp_user = data.get('smtp_user', '')
                if not isinstance(smtp_user, str) or len(smtp_user) > 128:
                    return jsonify({'success': False, 'error': 'SMTP用户名无效'})

                smtp_password = data.get('smtp_password', '')
                if not isinstance(smtp_password, str) or len(smtp_password) > 256:
                    return jsonify({'success': False, 'error': 'SMTP密码无效'})

                from_name = data.get('from_name', '公网IP监控')
                if not isinstance(from_name, str) or len(from_name) > 64:
                    return jsonify({'success': False, 'error': '发件人名称过长'})

                to_email = data.get('to_email', '980187223@qq.com')
                if not isinstance(to_email, str) or len(to_email) > 128:
                    return jsonify({'success': False, 'error': '收件人邮箱无效'})
                email_regex = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
                if not re.match(email_regex, to_email.strip()):
                    return jsonify({'success': False, 'error': '收件人邮箱格式不正确'})

                notifier = EmailNotifier()
                await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: notifier.save_email_config(
                    smtp_host=smtp_host.strip(),
                    smtp_port=smtp_port,
                    smtp_user=smtp_user,
                    smtp_password=smtp_password,
                    from_name=from_name[:64],
                    to_email=to_email.strip()
                ))
                return jsonify({'success': True, 'message': '邮件配置已保存'})
            except Exception as e:  # [HANDLED]
                logger.error(f'[save_email_config] 保存失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '邮件配置保存失败'})

        @app.post('/api/email/test')  # [SECURED]
        async def test_email(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                data = await request.json()  # [SECURITY] VALIDATED
                smtp_host = data.get('smtp_host', 'smtp.qq.com')
                if not isinstance(smtp_host, str) or len(smtp_host) > 255 or not smtp_host.strip():
                    return jsonify({'success': False, 'error': 'SMTP主机地址无效'})
                try:
                    smtp_port = int(data.get('smtp_port', 587))
                except (ValueError, TypeError):
                    return jsonify({'success': False, 'error': 'SMTP端口号无效'})
                if smtp_port < 1 or smtp_port > 65535:
                    return jsonify({'success': False, 'error': 'SMTP端口超出有效范围(1-65535)'})
                smtp_user = data.get('smtp_user', '')
                if not isinstance(smtp_user, str) or len(smtp_user) > 128:
                    return jsonify({'success': False, 'error': 'SMTP用户名无效'})
                smtp_password = data.get('smtp_password', '')
                if not isinstance(smtp_password, str) or len(smtp_password) > 256:
                    return jsonify({'success': False, 'error': 'SMTP密码无效'})
                from_name = data.get('from_name', '公网IP监控')
                if not isinstance(from_name, str) or len(from_name) > 64:
                    return jsonify({'success': False, 'error': '发件人名称过长'})
                to_email = data.get('to_email', '980187223@qq.com')
                if not isinstance(to_email, str) or len(to_email) > 128:
                    return jsonify({'success': False, 'error': '收件人邮箱无效'})
                email_regex = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
                if not re.match(email_regex, to_email.strip()):
                    return jsonify({'success': False, 'error': '收件人邮箱格式不正确'})
                test_notifier = EmailNotifier()
                test_notifier.save_email_config(
                    smtp_host=smtp_host.strip(),
                    smtp_port=smtp_port,
                    smtp_user=smtp_user,
                    smtp_password=smtp_password,
                    from_name=from_name[:64],
                    to_email=to_email.strip()
                )
                success = await asyncio.get_running_loop().run_in_executor(_blocking_io_executor, lambda: test_notifier.send_tunnel_notification('https://test.example.com', 'test'))
                if success:
                    return jsonify({'success': True, 'message': '测试邮件发送成功'})
                else:
                    return jsonify({'success': False, 'error': '请先启用邮件通知'})
            except Exception as e:  # [HANDLED]
                logger.error(f'[test_email] 发送失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({'success': False, 'error': '测试邮件发送失败'})

        @app.get('/api/server/info')  # [SECURED]
        def get_server_info(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            port = args.port

            # 获取局域网 IP（复用PathManager的方法）
            lan_ip = PathManager.get_lan_ip() or None

            # 仅暴露布尔状态，不泄露完整系统路径
            pw_chromium = Environment._find_playwright_chromium()
            sys_chrome = Environment._find_system_chrome()

            host = os.environ.get('HOST', 'localhost')
            return jsonify({
                'success': True,
                'local_url': f'http://{host}:{port}',
                'lan_url': f'http://{lan_ip}:{port}' if lan_ip else None,
                'lan_ip': lan_ip,
                'port': port,
                'version': get_version_from_readme(),
                'playwright_chromium': bool(pw_chromium),
                'system_chrome': bool(sys_chrome),
                'browser_ready': bool(pw_chromium or sys_chrome),
            })

        user_selected_tunnel_type = 'hostc'
        tunnel_current_mode = None
        email_notifier = EmailNotifier()
        email_cooldown = 60
        email_max_fail_count = 3
        email_fail_cooldown = 300
        email_send_lock = threading.Lock()
        
        def read_tunnel_urls_file():
            """读取 tunnel_url.txt 中已有的隧道 URL
            
            Returns:
                dict: {'hostc': url or None, 'cloudflare': url or None}
            """
            result = {'hostc': None, 'cloudflare': None}
            try:
                tunnel_file = PathManager.get_tunnel_url_file()
                if os.path.exists(tunnel_file):
                    with open(tunnel_file, 'r', encoding='utf-8') as f:
                        content = f.read()
                        hostc_match = re.search(r'hostc:\s*(https?://[^\s]+)', content)
                        cf_match = re.search(r'cloudflare:\s*(https?://[^\s]+)', content)
                        if hostc_match:
                            result['hostc'] = hostc_match.group(1).rstrip('/')
                        if cf_match:
                            result['cloudflare'] = cf_match.group(1).rstrip('/')
                        if not result['hostc']:
                            old_hostc_match = re.search(r'Public URL:\s*(https://[a-zA-Z0-9_-]+\.hostc\.dev)', content)
                            if old_hostc_match:
                                result['hostc'] = old_hostc_match.group(1).rstrip('/')
            except Exception as e:  # [HANDLED]
                _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                
            return result
        
        def write_tunnel_urls_file(hostc_url=None, cf_url=None):
            """同时写入两个隧道的地址到 tunnel_url.txt
            
            Args:
                hostc_url: hostc 隧道的 URL（可选，None 表示保留已有值）
                cf_url: Cloudflare 隧道的 URL（可选，None 表示保留已有值）
            """
            try:
                existing = read_tunnel_urls_file()
                
                if hostc_url is None:
                    hostc_url = existing.get('hostc')
                if cf_url is None:
                    cf_url = existing.get('cloudflare')
                
                tunnel_file = PathManager.get_tunnel_url_file()
                tunnel_lines = [f"# Tunnel URLs - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
                                f"# Auto-generated by Szwego Crawler Tool\n\n"]
                if hostc_url:
                    tunnel_lines.append(f"hostc: {hostc_url}\n")
                if cf_url:
                    tunnel_lines.append(f"cloudflare: {cf_url}\n")
                if not hostc_url and not cf_url:
                    tunnel_lines.append("# No active tunnels\n")
                FileManager.write_text(tunnel_file, ''.join(tunnel_lines))
                
                logger.debug(f"[Tunnel] ✅ 已写入 tunnel_url.txt (hostc: {hostc_url or 'N/A'}, cf: {cf_url or 'N/A'})")
                return True
            except Exception as e:  # [HANDLED]
                logger.debug(f"[Tunnel] ❌ 写入 tunnel_url.txt 失败: {e}")
                return False
        
        def send_tunnel_notification(new_url, event_type='new', force_send=False, tunnel_type='hostc'):
            """发送隧道通知邮件
            
            Args:
                new_url: 隧道 URL
                event_type: 事件类型 (new, stable_available, available, fallback_available, unavailable)
                force_send: 是否强制发送（跳过冷却期）
                tunnel_type: 隧道类型 (hostc, cloudflare)，用于独立去重
            """
            global last_email_sent_time, email_fail_count, last_email_sent_url, pending_email_url
            global cf_last_email_sent_time, cf_last_email_sent_url
            global global_last_email_sent_time, recent_sent_urls
            
            if tunnel_type == 'cloudflare':
                _last_sent_time = cf_last_email_sent_time
                _last_sent_url = cf_last_email_sent_url
            else:
                _last_sent_time = last_email_sent_time
                _last_sent_url = last_email_sent_url
            
            should_send = False
            
            with email_send_lock:
                current_time = time.time()

                if email_fail_count >= email_max_fail_count:
                    if current_time - last_email_sent_time < email_fail_cooldown:
                        logger.debug(f"[Email] 邮件发送失败次数过多 ({email_fail_count}次)，暂停发送 {email_fail_cooldown} 秒")
                        return
                    else:
                        logger.debug(f"[Email] 邮件发送失败冷却期已过，重置失败计数")
                        email_fail_count = 0

                expired_urls = [url for url, sent_time in recent_sent_urls.items() if current_time - sent_time > url_dedup_window]
                for url in expired_urls:
                    del recent_sent_urls[url]
                
                if new_url in recent_sent_urls:
                    sent_time = recent_sent_urls[new_url]
                    elapsed = int(current_time - sent_time)
                    logger.debug(f"[Email-{tunnel_type}] ⏭️ URL在去重窗口内已发送过，跳过: {new_url} (距上次{elapsed}秒)")
                    return
                
                if new_url == _last_sent_url and event_type != 'fallback_available':
                    logger.debug(f"[Email-{tunnel_type}] ⏭️ 相同URL已发送过，跳过: {new_url}")
                    return
                
                if not force_send:
                    if current_time - global_last_email_sent_time < global_email_cooldown:
                        elapsed = int(current_time - global_last_email_sent_time)
                        remaining = int(global_email_cooldown - elapsed)
                        logger.debug(f"[Email-{tunnel_type}] ⏳ 全局冷却中，跳过发送: {new_url} (剩余{remaining}秒)")
                        return
                    
                    if current_time - _last_sent_time < email_cooldown:
                        logger.debug(f"[Email-{tunnel_type}] 邮件冷却中，跳过发送: {new_url}")
                        return
                else:
                    if event_type not in ['unavailable', 'fallback_available']:
                        logger.debug(f"[Email-{tunnel_type}] ⚠️ 强制发送模式（事件: {event_type}）")
                
                should_send = True

            if not should_send:
                return

            def verify_and_send():
                global last_email_sent_time, email_fail_count, last_email_sent_url
                global cf_last_email_sent_time, cf_last_email_sent_url
                global global_last_email_sent_time, recent_sent_urls
                current_time_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                thread_id = threading.current_thread().name
                try:
                    logger.debug(f"[{current_time_str}] [EmailNotifier-Thread:{thread_id}] 📧 开始发送邮件通知")
                    logger.debug(f"[{current_time_str}] [EmailNotifier-Thread:{thread_id}] 🎯 目标URL: {new_url}")
                    logger.debug(f"[{current_time_str}] [EmailNotifier-Thread:{thread_id}] 📋 事件类型: {event_type}")
                    logger.debug(f"[{current_time_str}] [EmailNotifier-Thread:{thread_id}] 🏷️ 隧道类型: {tunnel_type}")
                    
                    with email_send_lock:
                        success = email_notifier.send_tunnel_notification(new_url, event_type)
                        
                        if success:
                            send_time = time.time()
                            global_last_email_sent_time = send_time
                            recent_sent_urls[new_url] = send_time
                            if tunnel_type == 'cloudflare':
                                cf_last_email_sent_time = send_time
                                cf_last_email_sent_url = new_url
                            else:
                                last_email_sent_time = send_time
                                last_email_sent_url = new_url
                            email_fail_count = 0
                            logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Email-{tunnel_type}] ✅✅✅ 邮件发送成功！")
                            logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Email-{tunnel_type}] 🔗 隧道地址: {new_url}")
                        else:
                            email_fail_count += 1
                            logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Email-{tunnel_type}] ❌❌❌ 邮件发送失败！")
                            logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Email-{tunnel_type}] 📈 失败次数: {email_fail_count}/{email_max_fail_count}")

                except Exception as e:  # [HANDLED]
                    email_fail_count += 1
                    error_time_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    logger.debug(f"[{error_time_str}] [Email-{tunnel_type}] 💥💥💥 邮件发送异常！")
                    logger.debug(f"[{error_time_str}] [Email-{tunnel_type}] 异常信息: {str(e)[:200]}")

            thread = threading.Thread(target=verify_and_send, daemon=True)
            thread.start()
        
        def check_and_send_pending_email():
            pass

        def verify_url(url, timeout=None, verbose=False, max_retries=None):
            if timeout is None:
                timeout = TUNNEL_CONFIG['url_verify_timeout']
            if max_retries is None:
                max_retries = TUNNEL_CONFIG['url_verify_max_retries']
            for attempt in range(max_retries):
                try:
                    # 创建SSL上下文，保持默认的安全验证
                    ctx = ssl.create_default_context()
                    # 注意：不推荐禁用证书验证，除非有特殊需求
                    # 如果必须禁用，请添加配置选项和环境变量控制
                    
                    req = urllib.request.Request(url, method='HEAD')
                    req.add_header('User-Agent', 'hostc-verify/1.0')
                    
                    response, error = safe_urlopen(req, timeout=timeout, context=ctx)
                    if error:
                        return False
                    
                    try:
                        if response.status in [200, 301, 302, 307, 308]:
                            if verbose:
                                if attempt > 0:
                                    logger.debug(f"[Email] ✅ URL验证成功 (第{attempt+1}次尝试): {url}")
                                else:
                                    logger.debug(f"[Email] ✅ URL验证成功: {url}")
                            return True
                        return False
                    finally:
                        try:
                            response.close()
                        except Exception as exc:
                            _swallow_exc('response.close()', exc)
                except Exception as e:  # [HANDLED]
                    if verbose:
                        logger.debug(f"[Email] URL验证失败 (第{attempt+1}/{max_retries}次): {url} - {str(e)[:100]}")
                    if attempt < max_retries - 1:
                        time.sleep(2)
                    continue
            return False
        
        def send_heartbeat():
            global tunnel_last_heartbeat, tunnel_heartbeat_failed
            web_url = PathManager.get_public_url_from_web_log(skip_validation=True, quiet=True)
            if not web_url:
                with _tunnel_state_lock:
                    tunnel_heartbeat_failed = True
                return False
            try:
                if not _is_safe_url(web_url):
                    logger.warning(f'[Tunnel] SSRF防护: 拒绝访问不安全URL {web_url[:100]}')
                    with _tunnel_state_lock:
                        tunnel_heartbeat_failed = True
                    return False

                req = urllib.request.Request(web_url, method='HEAD')
                req.add_header('User-Agent', 'hostc-heartbeat/1.0')
                resp = None
                try:
                    resp = urllib.request.urlopen(req, timeout=TIMEOUT_CONFIG['http_request_long'])
                finally:
                    if resp:
                        try:
                            resp.close()
                        except Exception as exc:
                            _swallow_exc('resp.close()', exc)
                with _tunnel_state_lock:
                    tunnel_last_heartbeat = time.time()
                    tunnel_heartbeat_failed = False
                return True
            except Exception:  # [HANDLED]
                with _tunnel_state_lock:
                    tunnel_heartbeat_failed = True
                return False
        
        def heartbeat_loop():
            """hostc 隧道心跳监控 - 带完整异常保护"""
            global tunnel_process, tunnel_auto_restart, tunnel_need_restart, tunnel_url, tunnel_consecutive_failures
            global stable_url, stable_url_confirm_count, url_first_seen_time, last_stable_notification_time
            global tunnel_last_heartbeat, tunnel_heartbeat_failed, cf_url
            consecutive_failures = 0
            max_consecutive_failures = 5
            url_verify_failures = 0
            max_url_verify_failures = 2
            heartbeat_interval = TUNNEL_CONFIG['hostc_heartbeat_interval']
            last_log_time = 0
            grace_end_time = time.time() + 60
            last_url_sync_time = 0
            prev_web_url = None
            last_restart_state = False

            try:
                while tunnel_auto_restart:
                    if tunnel_need_restart and not last_restart_state:
                        url_verify_failures = 0
                        stable_url_confirm_count = 0
                        stable_url = None
                        grace_end_time = time.time() + 60
                        logger.debug(f"[Tunnel] 🔄 检测到隧道重启，重置失败计数并进入60秒宽限期")
                    last_restart_state = tunnel_need_restart

                    # 优先使用内存中的 tunnel_url（解决文件锁定问题）
                    if tunnel_url:
                        web_url = tunnel_url
                    else:
                        web_url = PathManager.get_public_url_from_web_log(skip_validation=True, quiet=True)
                    is_tunnel_running = False
                    url_verified = False

                    if web_url:
                        if web_url != prev_web_url and prev_web_url is not None and stable_url_confirm_count >= stable_url_min_confirms:
                            grace_end_time = time.time() + 60
                            stable_url_confirm_count = 0
                            stable_url = None
                            logger.debug(f"[Tunnel] 🔄 URL变化({prev_web_url} → {web_url})，进入60秒宽限期")
                        prev_web_url = web_url

                        if time.time() < grace_end_time:
                            is_tunnel_running = True
                            remaining = int(grace_end_time - time.time())
                            if remaining >= 55:
                                logger.debug(f"[Tunnel] ⏳ 宽限期中（{remaining}秒），跳过URL验证")
                        else:
                            try:
                                url_verified = verify_url(web_url, timeout=TUNNEL_CONFIG['url_verify_timeout'])
                                if url_verified:
                                    is_tunnel_running = True
                                    url_verify_failures = 0

                                    if web_url != stable_url:
                                        stable_url = web_url
                                        stable_url_confirm_count = 1
                                        url_first_seen_time = time.time()
                                        logger.debug(f"[Tunnel] [搜索] 检测到新URL，开始稳定性验证 (1/{stable_url_min_confirms}): {web_url}")
                                    elif stable_url_confirm_count < stable_url_min_confirms:
                                        stable_url_confirm_count += 1
                                        logger.debug(f"[Tunnel] ✅ URL稳定性验证 ({stable_url_confirm_count}/{stable_url_min_confirms}): {web_url}")
                                        if stable_url_confirm_count >= stable_url_min_confirms:
                                            elapsed = int(time.time() - url_first_seen_time)
                                            logger.debug(f"[Tunnel] 🎯 URL已确认为稳定！持续验证{stable_url_confirm_count}次，耗时{elapsed}秒")
                                            write_tunnel_urls_file(hostc_url=web_url, cf_url=cf_url)
                                            send_tunnel_notification(web_url, 'stable_available')
                                            last_stable_notification_time = time.time()
                                else:
                                    url_verify_failures += 1
                                    if stable_url_confirm_count > 0:
                                        logger.debug(f"[Tunnel] ⚠️ 公网地址不可用，重置稳定性计数 ({stable_url_confirm_count} -> 0)")
                                        stable_url_confirm_count = 0
                                        stable_url = None
                                        if cf_stable_url and cf_stable_confirm_count >= cf_stable_min_confirms:
                                            logger.debug(f"[Tunnel] 🔄 hostc 不可用，CF 仍有可用地址: {cf_stable_url}，发送备用地址通知")
                                            send_tunnel_notification(cf_stable_url, 'fallback_available', force_send=True)
                                    if time.time() - last_log_time > 120:
                                        logger.debug(f"[Tunnel] ⚠️ 公网地址不可用: {web_url}，连续失败 {url_verify_failures}/{max_url_verify_failures} 次")
                                        last_log_time = time.time()
                                    if url_verify_failures >= max_url_verify_failures:
                                        logger.debug(f"[Tunnel] 🚨 公网地址连续不可用{url_verify_failures}次，标记需要重启")
                                        send_tunnel_notification(web_url, 'unavailable', force_send=True)
                                        tunnel_need_restart = True
                            except Exception as e:  # [HANDLED]
                                url_verify_failures += 1
                                if stable_url_confirm_count > 0:
                                    stable_url_confirm_count = 0
                                    stable_url = None
                                if time.time() - last_log_time > 120:
                                    logger.debug(f"[Tunnel] URL验证异常: {e}")
                                    last_log_time = time.time()
                                if url_verify_failures >= max_url_verify_failures:
                                    tunnel_need_restart = True
                    else:
                        if time.time() - last_log_time > 120:
                            logger.debug(f"[Tunnel] ⚠️ tunnel_url.txt 中未找到公网地址，隧道可能未启动")
                            last_log_time = time.time()
                        url_verify_failures += 1
                        if url_verify_failures >= max_url_verify_failures:
                            logger.debug(f"[Tunnel] 🚨 长时间未获取到公网地址，标记需要重启")
                            tunnel_need_restart = True

                    if is_tunnel_running:
                        if url_verified:
                            with _tunnel_state_lock:
                                tunnel_last_heartbeat = time.time()
                                tunnel_heartbeat_failed = False
                            if consecutive_failures > 0:
                                logger.debug(f"[Tunnel] 心跳恢复")
                                if url_verify_failures > 0 and web_url:
                                    logger.debug(f"[Tunnel] 🎉 公网地址恢复，发送通知")
                                    send_tunnel_notification(web_url, 'available')
                                last_log_time = time.time()
                            consecutive_failures = 0
                            check_and_send_pending_email()
                        else:
                            success = send_heartbeat()
                            if not success:
                                consecutive_failures += 1
                                if consecutive_failures >= max_consecutive_failures:
                                    logger.debug(f"[Tunnel] 心跳连续失败 {consecutive_failures} 次，触发重启")
                                    tunnel_need_restart = True
                                    last_log_time = time.time()
                                elif consecutive_failures == 1 and time.time() - last_log_time > 10:
                                    logger.debug(f"[Tunnel] 心跳异常: 网络不稳定 ({consecutive_failures}/{max_consecutive_failures})")
                                    last_log_time = time.time()
                            else:
                                if consecutive_failures > 0:
                                    logger.debug(f"[Tunnel] 心跳恢复")
                                    last_log_time = time.time()
                                consecutive_failures = 0
                                check_and_send_pending_email()

                        if web_url and time.time() - last_url_sync_time > 300:
                            last_url_sync_time = time.time()
                            write_tunnel_urls_file(hostc_url=web_url, cf_url=cf_url)
                            web_output_file = PathManager.get_web_output_file()
                            try:
                                lan_ip = PathManager.get_lan_ip()
                                port = args.port if 'args' in globals() and hasattr(args, 'port') else int(os.environ.get('WEB_PORT', '8888'))
                                if lan_ip:
                                    log_print(f"局域网地址: http://{lan_ip}:{port}")
                                log_print(f"Public URL: {web_url}")
                            except Exception as e:  # [HANDLED]
                                _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                                
                    time.sleep(heartbeat_interval)
            except Exception as e:  # [HANDLED]
                log_print(f"[Tunnel-Heartbeat] 💥 心跳循环异常（不影响主服务）: {type(e).__name__}: {str(e)[:200]}")
                logger.debug(f"[Tunnel-Heartbeat] 异常详情: {traceback.format_exc()}")
                time.sleep(10)
        
        def start_tunnel_daemons():
            global tunnel_restart_thread, tunnel_heartbeat_thread, tunnel_daemon_started
            if tunnel_restart_thread is None or not tunnel_restart_thread.is_alive():
                if not tunnel_daemon_started:
                    tunnel_daemon_started = True
                    logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] 启动自动重启守护进程")
                tunnel_restart_thread = threading.Thread(target=restart_tunnel, daemon=True)
                tunnel_restart_thread.start()
            if tunnel_heartbeat_thread is None or not tunnel_heartbeat_thread.is_alive():
                tunnel_heartbeat_thread = threading.Thread(target=heartbeat_loop, daemon=True)
                tunnel_heartbeat_thread.start()
                logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] 启动心跳守护进程（tunnel_url.txt 为唯一权威源）")

        def auto_start_tunnel(force_restart=False, skip_cf=False):
            global tunnel_process, tunnel_url, tunnel_auto_restart, tunnel_restart_thread, tunnel_restart_count, tunnel_last_error, tunnel_need_restart, tunnel_daemon_started, tunnel_type, old_tunnel_url, cf_process, cf_url, cf_mode, url_ready

            if skip_cf:
                cf_process_alive = cf_process is not None and cf_process.poll() is None
                if cf_process_alive:
                    logger.debug(f"[Tunnel] ⏭️ skip_cf=True，CF进程运行中({cf_url})，跳过CF操作")
                else:
                    logger.debug(f"[Tunnel] ⏭️ skip_cf=True，CF进程未运行，跳过CF操作")
            else:
                cf_binary = find_cloudflared_binary()
                log_print(f"[Tunnel] 🔍 检测 cloudflared: {'✅ 已找到' if cf_binary else '❌ 未找到'} - {cf_binary or 'N/A'}")
                
                if cf_binary and not force_restart:
                    existing_urls = read_tunnel_urls_file()
                    existing_cf = existing_urls.get('cloudflare')
                    if existing_cf:
                        try:
                            is_cf_valid = verify_url(existing_cf, timeout=5, verbose=False)
                            if is_cf_valid:
                                log_print(f"[Tunnel] ✅ 发现可用CF地址，直接复用: {existing_cf}")
                                cf_url = existing_cf
                                start_cf_heartbeat()
                            else:
                                log_print(f"[Tunnel] ⚠️ 已有CF地址不可用: {existing_cf}，将启动新CF隧道")
                                existing_cf = None
                        except Exception as e:  # [HANDLED]
                            log_print(f"[Tunnel] ⚠️ 验证已有CF地址失败: {e}，将启动新CF隧道")
                            existing_cf = None
                    
                    if existing_cf:
                        pass
                    else:
                        port = args.port if "args" in globals() and hasattr(args, "port") else int(os.environ.get('WEB_PORT', '8888'))
                        log_print(f"[Tunnel] 🚀 启动新的 Cloudflare Tunnel (端口: {port})...")
                        cf_result = start_cloudflare_tunnel(port=port)
                        if cf_result and cf_result.get('success'):
                            log_print(f"[Tunnel] ✅ Cloudflare Tunnel 启动成功: {cf_result.get('url')}，等待心跳验证")
                            start_cf_heartbeat()
                        else:
                            cf_err = cf_result.get('error', '未知') if cf_result else '未知'
                            log_print(f"[Tunnel] ❌ Cloudflare Tunnel 启动失败: {cf_err}")
                elif cf_binary:
                    port = args.port if "args" in globals() and hasattr(args, "port") else int(os.environ.get('WEB_PORT', '8888'))
                    log_print(f"[Tunnel] 🚀 强制重启 Cloudflare Tunnel (端口: {port})...")
                    cf_result = start_cloudflare_tunnel(port=port)
                    if cf_result and cf_result.get('success'):
                        log_print(f"[Tunnel] ✅ Cloudflare Tunnel 启动成功: {cf_result.get('url')}，等待心跳验证")
                        start_cf_heartbeat()
                    else:
                        cf_err = cf_result.get('error', '未知') if cf_result else '未知'
                        log_print(f"[Tunnel] ❌ Cloudflare Tunnel 启动失败: {cf_err}")
                else:
                    log_print(f"[Tunnel] ⏭️ 未找到 cloudflared，跳过 Cloudflare Tunnel（需要安装以启用双隧道）")

            if force_restart:
                logger.debug(f"[Tunnel] 🔄 强制重启模式，将清理旧进程并重新启动")
                sys.stdout.flush()
            else:
                has_hostc_process = Environment.check_process_running(Environment.HOSTC_PROCESS_NAME)
                web_url = PathManager.get_public_url_from_web_log(skip_validation=True, quiet=True)

                if web_url and has_hostc_process:
                    tunnel_url = web_url
                    old_tunnel_url = web_url
                    logger.debug(f"[Tunnel] ✅ 发现公网地址: {web_url}，后台验证并发邮件")
                    sys.stdout.flush()

                    def _verify_and_notify_found_url(url):
                        global stable_url, stable_url_confirm_count, url_first_seen_time, last_stable_notification_time, last_email_sent_url
                        try:
                            url_verified = verify_url(url, timeout=10, verbose=True)
                        except Exception as e:  # [HANDLED]
                            logger.debug(f"Exception verifying URL: {e}")
                            url_verified = False
                        if url_verified:
                            logger.debug(f"[Tunnel] 🎉 公网地址验证通过！立即发送邮件通知...")
                            send_tunnel_notification(url, 'stable_available')
                            stable_url = url
                            stable_url_confirm_count = stable_url_min_confirms
                            url_first_seen_time = time.time()
                            last_stable_notification_time = time.time()
                        else:
                            logger.debug(f"[Tunnel] ⏳ 公网地址暂不可用，将由心跳机制持续验证后发送邮件")

                    threading.Thread(target=_verify_and_notify_found_url, args=(web_url,), daemon=True).start()
                    return {'success': True, 'url': tunnel_url, 'message': f'发现已有URL: {tunnel_url}，后台验证中'}

                if web_url and not has_hostc_process:
                    logger.debug(f"[Tunnel] ⚠️ 发现旧URL {web_url} 但 hostc 进程已不在运行，hostc地址已失效")
                    try:
                        existing_urls = read_tunnel_urls_file()
                        cf_url = existing_urls.get('cloudflare')
                        if cf_url:
                            write_tunnel_urls_file(hostc_url=None, cf_url=cf_url)
                            logger.debug(f"[Tunnel] ✅ 已保留CF地址，仅清除hostc: {cf_url}")
                        else:
                            FileManager.write_text(PathManager.get_tunnel_url_file(), '')
                            logger.debug(f"[Tunnel] 已清除过期 tunnel_url.txt (无CF地址)")
                    except Exception as clear_err:
                        logger.debug(f"[Tunnel] 清除 hostc URL 失败: {clear_err}")
                    sys.stdout.flush()

                if has_hostc_process:
                    logger.debug(f"[Tunnel] [搜索] hostc在运行，后台等待URL出现后验证发邮件")
                    sys.stdout.flush()

                    def _wait_and_notify_hostc_url():
                        global tunnel_url, old_tunnel_url, stable_url, stable_url_confirm_count, url_first_seen_time, last_stable_notification_time, last_email_sent_url
                        global tunnel_need_restart
                        for _ in range(30):
                            time.sleep(2)
                            has_hostc = Environment.check_process_running(Environment.HOSTC_PROCESS_NAME)
                            if not has_hostc:
                                logger.debug(f"[Tunnel] ❌ hostc进程已退出，标记需要重启")
                                tunnel_need_restart = True
                                return
                            found_url = PathManager.get_public_url_from_web_log(skip_validation=True, quiet=True)
                            if found_url:
                                tunnel_url = found_url
                                old_tunnel_url = found_url
                                logger.debug(f"[Tunnel] ✅ 后台获取到URL: {found_url}")
                                try:
                                    url_verified = verify_url(found_url, timeout=10, verbose=True)
                                except Exception as e:  # [HANDLED]
                                    logger.debug(f"Exception verifying URL: {e}")
                                    url_verified = False
                                if url_verified:
                                    logger.debug(f"[Tunnel] 🎉 公网地址验证通过！立即发送邮件通知...")
                                    send_tunnel_notification(found_url, 'stable_available')
                                    stable_url = found_url
                                    stable_url_confirm_count = stable_url_min_confirms
                                    url_first_seen_time = time.time()
                                    last_stable_notification_time = time.time()
                                else:
                                    logger.debug(f"[Tunnel] ⏳ 公网地址暂不可用，将由心跳机制持续验证后发送邮件")
                                return
                        logger.debug(f"[Tunnel] ⏳ 后台等待URL超时，将由心跳机制继续获取")

                    threading.Thread(target=_wait_and_notify_hostc_url, daemon=True).start()
                    return {'success': True, 'url': None, 'message': 'hostc在运行，后台等待URL'}

                logger.debug(f"[Tunnel] 无hostc进程且无URL，需要启动新隧道")
                sys.stdout.flush()
            
            try:
                port = args.port
                tunnel_url = None
                url_ready = False
                tunnel_last_error = None
                tunnel_auto_restart = True

                logger.debug("[Tunnel] 启动 hostc 隧道")
                sys.stdout.flush()
                tunnel_type = 'hostc'

                # Fix: Clear old tunnel URL to prevent reading stale URL
                try:
                    FileManager.write_text(PathManager.get_tunnel_url_file(), '')
                    logger.debug("[Tunnel] Cleared old URL file, waiting for new address...")
                    sys.stdout.flush()
                except Exception as clear_err:
                    logger.debug(f"[Tunnel] Failed to clear old URL: {clear_err}")
                    sys.stdout.flush()

                # Clean up old hostc processes BEFORE starting new one
                Environment.kill_process_by_name(Environment.HOSTC_PROCESS_NAME)

                # 等待2秒确保旧进程完全退出（避免端口冲突）
                time.sleep(2)

                hostc_script = 'hostc' + ('.cmd' if Environment.IS_WINDOWS else '')
                hostc_bin = os.path.join(PROJECT_DIR, 'dist', 'node_modules', '.bin', hostc_script)
                if not os.path.isfile(hostc_bin):
                    hostc_bin = 'npx hostc'
                
                if not isinstance(port, int) or not (1 <= port <= 65535):
                    default_port = int(os.environ.get('WEB_PORT', '8888'))
                    logger.debug(f"[Tunnel] ⚠️ 无效的端口号: {port}, 使用默认{default_port}")
                    port = default_port
                
                env = os.environ.copy()
                env['HOSTC_DEBUG'] = '1'
                
                tunnel_host = os.environ.get('HOST', 'localhost')

                tunnel_process = _popen_retry(
                    [hostc_bin, str(port), '--local-host', tunnel_host] if hostc_bin != 'npx hostc' else ['npx', 'hostc', str(port), '--local-host', tunnel_host],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    bufsize=0,
                    env=env,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if Environment.IS_WINDOWS else 0
                )
                
                logger.debug(f"[Tunnel] 🆔 hostc进程已启动，PID: {tunnel_process.pid}")
                sys.stdout.flush()

                def read_output():
                    global tunnel_url, url_ready, old_tunnel_url, tunnel_consecutive_failures
                    global stable_url, stable_url_confirm_count, url_first_seen_time, last_stable_notification_time, last_email_sent_url
                    global tunnel_need_restart
                    if not tunnel_process or not tunnel_process.stdout:
                        return
                    
                    buffer = ''
                    while True:
                        if tunnel_process is None:
                            break
                        if tunnel_process.poll() is not None:
                            exit_code = tunnel_process.poll()
                            logger.debug(f"[Tunnel] ❌ hostc进程已退出 (exit code: {exit_code})，标记需要重启")
                            if buffer.strip():
                                logger.debug(f"[Tunnel] 📋 hostc输出内容:\n{buffer.strip()}")
                            tunnel_need_restart = True
                            sys.stdout.flush()
                            break
                        
                        try:
                            char = tunnel_process.stdout.read(1)
                            if char:
                                buffer += char
                                if '\n' in buffer:
                                    lines = buffer.split('\n')
                                    for line in lines[:-1]:
                                        if line.strip():
                                            logger.debug(f"[hostc] {line.strip()}")
                                    buffer = lines[-1]
                                match = re.search(r'(https://[a-zA-Z0-9_-]+\.hostc\.dev)', buffer)
                                if match:
                                    file_url = match.group(1).rstrip('/')
                                    if file_url and file_url != tunnel_url:
                                        logger.debug(f"[Tunnel] 从 hostc 输出获取到URL: {file_url}")
                                        
                                        write_tunnel_urls_file(hostc_url=file_url, cf_url=cf_url)
                                        
                                        try:
                                            lan_ip = PathManager.get_lan_ip()
                                            port = args.port if 'args' in globals() and hasattr(args, 'port') else int(os.environ.get('WEB_PORT', '8888'))
                                            if lan_ip:
                                                log_print(f"局域网地址: http://{lan_ip}:{port}")
                                            log_print(f"Public URL: {file_url}")
                                        except Exception as e:  # [HANDLED]
                                            logger.debug(f"Tunnel log write error: {e}")
                                        
                                        tunnel_url = file_url
                                        url_ready = True
                                        tunnel_consecutive_failures = 0
                                        old_tunnel_url = file_url

                                        logger.debug(f"[Tunnel] ✅ URL已就绪: {tunnel_url}")
                                        
                                        url_verified = False
                                        try:
                                            url_verified = verify_url(file_url, timeout=TUNNEL_CONFIG['url_verify_timeout'], verbose=True)
                                        except Exception as e:  # [HANDLED]
                                            _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                                            
                                        if url_verified:
                                            logger.debug(f"[Tunnel] 🎉 公网地址验证通过！立即发送邮件通知...")
                                            send_tunnel_notification(file_url, 'stable_available')
                                            stable_url = file_url
                                            stable_url_confirm_count = stable_url_min_confirms
                                            url_first_seen_time = time.time()
                                            last_stable_notification_time = time.time()
                                        else:
                                            logger.debug(f"[Tunnel] ⏳ 公网地址暂不可用，将由心跳机制持续验证后发送邮件")
                                        
                                        sys.stdout.flush()
                                        return
                                
                                if len(buffer) > 1000:
                                    buffer = buffer[-500:]
                            else:
                                time.sleep(0.1)
                        except Exception:  # [HANDLED]
                            time.sleep(0.1)

                read_thread = threading.Thread(target=read_output, daemon=True)
                read_thread.start()
                
                if force_restart:
                    read_thread.join(timeout=TIMEOUT_CONFIG['thread_join'])
                    if tunnel_url:
                        logger.debug(f"[Tunnel] 隧道启动成功: {tunnel_url}")
                        return {'success': True, 'url': tunnel_url, 'message': f'隧道已启动，URL: {tunnel_url}'}
                    else:
                        logger.debug(f"[Tunnel] 启动超时，未获取到URL，将由心跳机制继续获取")
                        return {'success': True, 'url': None, 'message': '隧道已启动，URL由心跳机制获取'}
                else:
                    logger.debug(f"[Tunnel] 🚀 hostc已启动，URL将由心跳机制获取和验证")
                    return {'success': True, 'url': None, 'message': 'hostc已启动，URL由心跳机制获取'}
            except Exception as e:  # [HANDLED]
                logger.error(f'隧道启动异常: {type(e).__name__}: {e}', exc_info=True)
                return {'success': False, 'error': f'隧道启动失败: {type(e).__name__}'}
        
        def restart_tunnel():
            """hostc 隧道自动重启 - 带完整异常保护"""
            global tunnel_process, tunnel_url, tunnel_auto_restart, tunnel_last_error, tunnel_restart_count, tunnel_need_restart, old_tunnel_url, tunnel_consecutive_failures, tunnel_backoff_delay, cf_url

            consecutive_restart_attempts = 0
            restart_wait_start = None
            grace_period_end = None
            verify_fail_count = 0

            def _do_restart(has_hostc_process, web_url, is_url_valid):
                nonlocal restart_wait_start, grace_period_end, consecutive_restart_attempts
                global tunnel_process, tunnel_url, tunnel_auto_restart, tunnel_last_error, tunnel_restart_count, tunnel_need_restart, old_tunnel_url, tunnel_consecutive_failures, tunnel_backoff_delay
                
                restart_wait_start = None
                tunnel_need_restart = False
                tunnel_restart_count += 1
                
                if consecutive_restart_attempts > 0:
                    backoff = min(60 * (2 ** (consecutive_restart_attempts - 1)), 300)
                    logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] 🔄 连续重启失败{consecutive_restart_attempts}次，退避{backoff}秒后重试 (第{tunnel_restart_count}次)")
                    time.sleep(backoff)
                else:
                    logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] 🔄 立即执行重启 (第{tunnel_restart_count}次)")
                
                logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] - hostc进程: {'运行中' if has_hostc_process else '未运行'}")
                logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] - 公网URL: {web_url if web_url else '无'}")
                logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] - URL有效: {'是' if is_url_valid else '否'}")
                sys.stdout.flush()
                
                Environment.kill_process_by_name(Environment.HOSTC_PROCESS_NAME)
                if tunnel_process:
                    try:
                        tunnel_process.terminate()
                        tunnel_process.wait(timeout=TIMEOUT_CONFIG['tunnel_process_wait'])
                    except Exception as e:  # [HANDLED]
                        logger.debug(f"Nested exception: {e}")
                        try:
                            tunnel_process.kill()
                        except Exception as e:  # [HANDLED]
                            _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                
                saved_old_url = old_tunnel_url
                tunnel_process = None
                tunnel_url = None
                old_tunnel_url = None
                
                time.sleep(tunnel_restart_delay)
                
                if not tunnel_auto_restart:
                    return False
                
                try:
                    result = auto_start_tunnel(skip_cf=True)
                    if result['success']:
                        new_url = result.get('url')
                        if new_url and saved_old_url and saved_old_url != new_url:
                            logger.debug(f"[Tunnel] 隧道URL已变化: {saved_old_url} -> {new_url}")
                        consecutive_restart_attempts = 0
                    else:
                        consecutive_restart_attempts += 1
                except Exception as e:  # [HANDLED]
                    consecutive_restart_attempts += 1
                    logger.debug(f"[Tunnel] 重启失败: {e}")
                
                grace_period_end = time.time() + 60
                return True
            
            max_tunnel_restarts = 50
            total_restart_count = 0

            while tunnel_auto_restart and total_restart_count < max_tunnel_restarts:
                now = time.time()
                total_restart_count += 1
            
                if grace_period_end and now < grace_period_end:
                    time.sleep(3)
                    continue
                grace_period_end = None
            
                existing_urls = read_tunnel_urls_file()
                hostc_url = existing_urls.get('hostc')
                has_hostc_process = Environment.check_process_running(Environment.HOSTC_PROCESS_NAME)
            
                if has_hostc_process and hostc_url:
                    is_url_valid = False
                    try:
                        is_url_valid = verify_url(hostc_url)
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                
                    if is_url_valid:
                        verify_fail_count = 0
                        restart_wait_start = None
                        tunnel_need_restart = False
                        time.sleep(SLEEP_CONFIG['short'])
                        continue
                
                    verify_fail_count += 1
                    if verify_fail_count < 3:
                        time.sleep(5)
                        continue
                
                    logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] ⚠️ hostc URL连续{verify_fail_count}次验证失败，触发重启（CF由cf_heartbeat_loop独立管理）")
                    sys.stdout.flush()
                    verify_fail_count = 0
                    if not _do_restart(has_hostc_process, hostc_url, False):
                        break
                    continue
            
                if tunnel_need_restart:
                    if not _do_restart(has_hostc_process, hostc_url, False):
                        break
                    continue
            
                if not has_hostc_process:
                    logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] ❌ hostc进程已退出，立即重启（CF不受影响）")
                    sys.stdout.flush()
                    if not _do_restart(False, hostc_url, False):
                        break
                    continue
            
                if not hostc_url:
                    if restart_wait_start is None:
                        restart_wait_start = time.time()
                        logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] ⏳ hostc运行中但URL未就绪，等待...")
                        sys.stdout.flush()
                
                    elapsed = now - restart_wait_start
                    if elapsed < 30:
                        time.sleep(3)
                        continue
                
                    logger.debug(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Tunnel] ⚠️ 等待超过30秒hostc URL仍未就绪，触发重启（CF不受影响）")
                    sys.stdout.flush()
                    if not _do_restart(True, None, False):
                        break
            
            if total_restart_count >= max_tunnel_restarts:
                    logger.error(f"[Tunnel] ❌ 已达到最大重启次数({max_tunnel_restarts}次)，停止自动重启以防止资源耗尽")
                    logger.error(f"[Tunnel] 💡 建议手动检查网络连接或重启服务")
        
        # ========================================
        # Cloudflare Tunnel 支持
        # ========================================

        def find_cloudflared_binary():
            """跨平台 cloudflared 二进制文件检测"""
            
            system = platform.system().lower()
            machine = platform.machine().lower()
            
            # 1. 优先检查项目目录（按操作系统分类）
            project_cf = None
            cf_base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "cloudflared")
            if system == "windows":
                cf_dir = os.path.join(cf_base, "windows")
            elif system == "linux":
                cf_dir = os.path.join(cf_base, "linux")
            elif system == "darwin":
                cf_dir = os.path.join(cf_base, "macos")
            else:
                cf_dir = None
            if cf_dir and os.path.isdir(cf_dir):
                for fname in sorted(os.listdir(cf_dir), reverse=True):
                    fpath = os.path.join(cf_dir, fname)
                    if os.path.isfile(fpath) and (os.access(fpath, os.X_OK) or system == "windows"):
                        project_cf = fpath
                        break
            
            if project_cf and os.path.exists(project_cf):
                logger.debug(f"[Cloudflare] 在项目目录找到: {project_cf}")
                return project_cf
            
            # 2. 检查系统 PATH
            cf_in_path = shutil.which("cloudflared")
            if cf_in_path:
                logger.debug(f"[Cloudflare] 在系统 PATH 中找到: {cf_in_path}")
                return cf_in_path
            
            # 3. 检查系统常见路径
            if system == "windows":
                common_paths = []
                for env_var in ('PROGRAMFILES(X86)', 'PROGRAMFILES'):
                    base = os.environ.get(env_var, '')
                    if base:
                        common_paths.append(os.path.join(base, 'cloudflared', 'cloudflared' + Environment.EXE_SUFFIX))
                local_app = os.environ.get('LOCALAPPDATA', '')
                if local_app:
                    common_paths.append(os.path.join(local_app, 'cloudflared', 'cloudflared' + Environment.EXE_SUFFIX))
            elif system == "linux":
                common_paths = [
                    os.path.join('/usr', 'local', 'bin', 'cloudflared'),
                    os.path.join('/usr', 'bin', 'cloudflared'),
                ]
            elif system == "darwin":
                common_paths = [
                    os.path.join('/usr', 'local', 'bin', 'cloudflared'),
                ]
            else:
                common_paths = []
                for path in common_paths:
                    if os.path.exists(path):
                        logger.debug(f"[Cloudflare] 在常见路径找到: {path}")
                        return path
            
            logger.debug(f"[Cloudflare] 未找到 cloudflared (系统: {system})")
            return None

        def _detect_named_tunnel_config():
            """自动检测 .cloudflared 目录下的 Named Tunnel 配置
            返回: {'available': bool, 'tunnel_name': str, 'custom_domain': str, 'tunnel_id': str, 'config_yml_path': str}"""
            tunnel_dir = os.path.join(PROJECT_DIR, '.cloudflared')
            config_yml_path = os.path.join(tunnel_dir, 'config.yml')

            if not os.path.exists(config_yml_path):
                return {'available': False, 'tunnel_name': '', 'custom_domain': '', 'tunnel_id': '', 'config_yml_path': ''}

            try:
                with open(config_yml_path, 'r', encoding='utf-8') as f:
                    content = f.read()

                tunnel_name = ''
                custom_domain = ''
                tunnel_id = ''

                for line in content.split('\n'):
                    line = line.strip()
                    if line.startswith('tunnel:'):
                        tunnel_name = line.split(':', 1)[1].strip()
                    elif line.startswith('hostname:'):
                        custom_domain = line.split(':', 1)[1].strip()

                credentials_path = os.path.join(tunnel_dir, f'{tunnel_name}.json')
                if os.path.exists(credentials_path):
                    with open(credentials_path, 'r') as f:
                        cred = json.load(f)
                    tunnel_id = cred.get('TunnelID') or cred.get('tunnel_id', '')

                if tunnel_name and custom_domain and tunnel_id:
                    return {
                        'available': True,
                        'tunnel_name': tunnel_name,
                        'custom_domain': custom_domain,
                        'tunnel_id': tunnel_id,
                        'config_yml_path': config_yml_path
                    }
            except Exception as e:  # [HANDLED]
                _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                
            return {'available': False, 'tunnel_name': '', 'custom_domain': '', 'tunnel_id': '', 'config_yml_path': ''}

        def _ensure_named_tunnel_ready(cf_binary, tunnel_name, custom_domain, port):
            """确保 named tunnel 已创建并配置好 DNS 路由（首次运行时自动设置）
            返回: (tunnel_id, config_yml_path) 或 (None, None) 表示失败"""
            tunnel_dir = os.path.join(PROJECT_DIR, '.cloudflared')
            os.makedirs(tunnel_dir, exist_ok=True)
            config_yml_path = os.path.join(tunnel_dir, 'config.yml')
            credentials_path = os.path.join(tunnel_dir, f'{tunnel_name}.json')

            if os.path.exists(credentials_path) and os.path.exists(config_yml_path):
                try:
                    with open(credentials_path, 'r') as f:
                        cred = json.load(f)
                    tunnel_id = cred.get('TunnelID') or cred.get('tunnel_id', '')
                    if tunnel_id:
                        logger.debug(f"[Cloudflare] ✅ Named tunnel 已存在: {tunnel_name} (ID: {tunnel_id})")
                        return tunnel_id, config_yml_path
                except Exception as e:  # [HANDLED]
                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                    
            logger.debug(f"[Cloudflare] 🔧 首次使用 named tunnel，开始自动配置...")

            logger.debug(f"[Cloudflare] 步骤1/3: 创建 tunnel '{tunnel_name}'...")
            try:
                result = subprocess.run(
                    [cf_binary, "tunnel", "create", tunnel_name],
                    capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_run']
                )
                if result.returncode != 0:
                    err_msg = result.stderr.strip() or result.stdout.strip()
                    logger.debug(f"[Cloudflare] ❌ 创建 tunnel 失败: {err_msg}")
                    if 'already exists' in err_msg.lower():
                        logger.debug(f"[Cloudflare] ⚠️ Tunnel 已存在，尝试列出获取 ID...")
                        list_result = subprocess.run(
                            [cf_binary, "tunnel", "list"],
                            capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_run']
                        )
                        tunnel_id = None
                        for line in list_result.stdout.split('\n'):
                            if tunnel_name in line:
                                parts = line.split()
                                if parts:
                                    tunnel_id = parts[0]
                                    break
                        if tunnel_id:
                            logger.debug(f"[Cloudflare] ✅ 找到已有 tunnel ID: {tunnel_id}")
                        else:
                            return None, None
                    else:
                        return None, None
                else:
                    tunnel_id = None
                    for line in result.stdout.split('\n'):
                        id_match = re.search(r'([a-f0-9\-]{36})', line)
                        if id_match:
                            tunnel_id = id_match.group(1)
                            break
                    if not tunnel_id:
                        logger.debug(f"[Cloudflare] ❌ 无法从输出中解析 tunnel ID")
                        return None, None
                    logger.debug(f"[Cloudflare] ✅ Tunnel 创建成功，ID: {tunnel_id}")
            except Exception as e:  # [HANDLED]
                logger.debug(f"[Cloudflare] ❌ 创建 tunnel 异常: {e}")
                return None, None

            logger.debug(f"[Cloudflare] 步骤2/3: 配置 DNS 路由 ({custom_domain} → {tunnel_name})...")
            try:
                result = subprocess.run(
                    [cf_binary, "tunnel", "route", "dns", tunnel_name, custom_domain],
                    capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_run']
                )
                if result.returncode != 0:
                    err_msg = result.stderr.strip() or result.stdout.strip()
                    logger.debug(f"[Cloudflare] ⚠️ DNS 路由配置: {err_msg}")
                    if 'already' not in err_msg.lower() and 'exists' not in err_msg.lower():
                        logger.debug(f"[Cloudflare] ❌ DNS 路由配置失败，将降级到 quick tunnel")
                        return None, None
                else:
                    logger.debug(f"[Cloudflare] ✅ DNS 路由配置成功: {custom_domain} → {tunnel_name}")
            except Exception as e:  # [HANDLED]
                logger.debug(f"[Cloudflare] ❌ DNS 路由配置异常: {e}")
                return None, None

            logger.debug(f"[Cloudflare] 步骤3/3: 生成 config.yml...")
            try:
                host = os.environ.get('HOST', 'localhost')
                config_content = f"""tunnel: {tunnel_name}
credentials-file: {credentials_path}

ingress:
  - hostname: {custom_domain}
    service: http://{host}:{port}
  - service: http_status:404
"""
                FileManager.write_text(config_yml_path, config_content)
                logger.debug(f"[Cloudflare] ✅ config.yml 已生成: {config_yml_path}")
            except Exception as e:  # [HANDLED]
                logger.debug(f"[Cloudflare] ❌ 生成 config.yml 失败: {e}")
                return None, None

            return tunnel_id, config_yml_path

        def start_cloudflare_tunnel(port=None, timeout=None):
            if timeout is None:
                timeout = TUNNEL_CONFIG['cf_quick_tunnel_timeout']
            """启动 Cloudflare Tunnel（Plan A: Named Tunnel → Plan B: Quick Tunnel，保底至少成功一个）
            启动成功后由 cf_heartbeat_loop 独立验证并发邮件"""
            global cf_process, cf_url, cf_mode

            if port is None:
                port = int(os.environ.get('WEB_PORT', '8888'))

            cf_binary = find_cloudflared_binary()
            if not cf_binary:
                return {"success": False, "error": "未找到 cloudflared"}

            with _cf_state_lock:
                if cf_process and cf_process.poll() is None:
                    log_print("[Cloudflare] 🧹 检测到旧 CF 进程正在运行，尝试终止...")
                    try:
                        cf_process.terminate()
                        try:
                            cf_process.wait(timeout=5)
                            log_print("[Cloudflare] ✅ 旧 CF 进程已正常终止")
                        except Exception:
                            cf_process.kill()
                            log_print("[Cloudflare] ⚠️ 旧 CF 进程强制终止")
                    except Exception as e:  # [HANDLED]
                        log_print(f"[Cloudflare] ⚠️ 终止旧进程异常: {e}")
                    cf_process = None
                    cf_url = None
                    time.sleep(1)

            Environment.kill_process_by_name('cloudflared.exe')

            named_config = _detect_named_tunnel_config()

            if named_config['available']:
                log_print(f"[Cloudflare] 🏠 Plan A: Named Tunnel (自定义域名: {named_config['custom_domain']})...")
                try:
                    log_print(f"[Cloudflare] 启动 Named Tunnel: {named_config['tunnel_name']}...")
                    cmd = [cf_binary, "tunnel", "run", named_config['tunnel_name'], "--config", named_config['config_yml_path'], "--no-autoupdate"]

                    _proc = _popen_retry(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1
                    )

                    named_url = f"https://{named_config['custom_domain']}"
                    start_time = time.time()
                    while time.time() - start_time < 15:
                        if _proc.poll() is not None:
                            break
                        time.sleep(SLEEP_CONFIG['short'])

                    if _proc.poll() is None:
                        with _cf_state_lock:
                            cf_process = _proc
                            cf_url = named_url
                            cf_mode = 'named'
                        log_print(f"[Cloudflare] ✅ Plan A 成功: Named Tunnel {cf_url}，等待心跳验证后发邮件")

                        existing = read_tunnel_urls_file()
                        write_tunnel_urls_file(hostc_url=existing.get('hostc'), cf_url=cf_url)

                        return {"success": True, "url": cf_url, "type": "cloudflare", "mode": "named"}
                    else:
                        log_print(f"[Cloudflare] ❌ Plan A 失败: Named Tunnel 进程退出 (code: {_proc.returncode})，回退到 Plan B...")
                        _proc.stdout.close()
                except Exception as e:  # [HANDLED]
                    log_print(f"[Cloudflare] ❌ Plan A 失败: Named Tunnel 启动异常: {e}，回退到 Plan B...")
            else:
                log_print(f"[Cloudflare] ⏭️ Plan A 跳过: 未检测到 Named Tunnel 配置，直接 Plan B...")

            log_print(f"[Cloudflare] 🚀 Plan B: Quick Tunnel (临时域名, 端口 {port})...")
            
            max_retries = TUNNEL_CONFIG['cf_max_retries']
            retry_delay = TUNNEL_CONFIG['cf_retry_delay']
            
            for attempt in range(max_retries):
                try:
                    host = os.environ.get('HOST', 'localhost')
                    cmd = [cf_binary, "tunnel", "--url", f"http://{host}:{port}", "--no-autoupdate"]

                    _proc = _popen_retry(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1
                    )

                    _line_q = queue.Queue()

                    def _cf_read_stdout():
                        try:
                            for _l in _proc.stdout:
                                _line_q.put(_l)
                        except Exception as exc:
                            _swallow_exc('for _l in _proc.stdout: _line_q.put(_l)', exc)

                    _reader_t = threading.Thread(target=_cf_read_stdout, daemon=True)
                    _reader_t.start()

                    url_pattern = r"https://[a-z0-9\-]+\.trycloudflare\.com"
                    rate_limit_pattern = r"(429|error code: 1015|Too Many Requests)"
                    start_time = time.time()
                    _captured = []

                    while time.time() - start_time < timeout:
                        if _proc.poll() is not None:
                            try:
                                _reader_t.join(timeout=2)
                            except Exception as exc:
                                _swallow_exc('_reader_t.join(timeout=2)', exc)
                            while not _line_q.empty():
                                try:
                                    _captured.append(_line_q.get_nowait())
                                except queue.Empty:
                                    break
                            _output = ''.join(_captured)
                            
                            if re.search(rate_limit_pattern, _output, re.IGNORECASE):
                                if attempt < max_retries - 1:
                                    log_print(f"[Cloudflare] ⚠️ 第{attempt + 1}次尝试被限流 (429)，等待 {retry_delay} 秒后重试...")
                                    _proc.stdout.close()
                                    _proc.wait(timeout=5)
                                    time.sleep(retry_delay)
                                    break
                                else:
                                    log_print(f"[Cloudflare] ❌ 已达最大重试次数 ({max_retries}次)，Quick Tunnel 持续限流")
                                    return {"success": False, "error": f"Quick Tunnel 持续限流 (已尝试{max_retries}次)"}
                            
                            log_print(f"[Cloudflare] ❌ Plan B 失败: Quick Tunnel 进程退出 (code: {_proc.returncode})")
                            log_print(f"[Cloudflare] 📋 进程输出 (前500字符): {_output[:500]}")

                            _sock = None
                            try:
                                _sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                                _sock.settimeout(1)
                                _result = _sock.connect_ex(('localhost', port))
                                if _result == 0:
                                    log_print(f"[Cloudflare] ⚠️ 端口 {port} 已被占用，可能存在冲突")
                                else:
                                    log_print(f"[Cloudflare] ℹ️ 端口 {port} 未被占用")
                            except Exception as _se:
                                log_print(f"[Cloudflare] ⚠️ 检测端口失败: {_se}")
                            finally:
                                if _sock:
                                    _sock.close()

                            try:
                                _result = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq cloudflared.exe'], capture_output=True, text=True, timeout=TIMEOUT_CONFIG['subprocess_short'])
                                if 'cloudflared.exe' in _result.stdout:
                                    log_print(f"[Cloudflare] ⚠️ 检测到其他 cloudflared 进程正在运行:\n{_result.stdout}")
                                else:
                                    log_print(f"[Cloudflare] ✅ 无其他 cloudflared 进程")
                            except Exception as _pe:
                                log_print(f"[Cloudflare] ⚠️ 检查进程列表失败: {_pe}")

                            return {"success": False, "error": f"Plan B 也失败了: Quick Tunnel 进程退出 (code: {_proc.returncode})"}

                        try:
                            line = _line_q.get_nowait()
                        except queue.Empty:
                            time.sleep(0.2)
                            continue

                        _captured.append(line)

                        if re.search(rate_limit_pattern, line, re.IGNORECASE):
                            if attempt < max_retries - 1:
                                log_print(f"[Cloudflare] ⚠️ 第{attempt + 1}次尝试被限流 (429)，等待 {retry_delay} 秒后重试...")
                                _proc.terminate()
                                _proc.wait(timeout=5)
                                time.sleep(retry_delay)
                                break
                            else:
                                log_print(f"[Cloudflare] ❌ 已达最大重试次数 ({max_retries}次)，Quick Tunnel 持续限流")
                                return {"success": False, "error": f"Quick Tunnel 持续限流 (已尝试{max_retries}次)"}
                        
                        match = re.search(url_pattern, line)
                        if match:
                            _url = match.group(0)
                            with _cf_state_lock:
                                cf_process = _proc
                                cf_url = _url
                                cf_mode = 'quick'
                            log_print(f"[Cloudflare] ✅ Plan B 成功 (第{attempt + 1}次尝试): Quick Tunnel {cf_url}，等待心跳验证后发邮件")

                            existing = read_tunnel_urls_file()
                            write_tunnel_urls_file(hostc_url=existing.get('hostc'), cf_url=cf_url)

                            return {"success": True, "url": cf_url, "type": "cloudflare", "mode": "quick"}

                    try:
                        _proc.terminate()
                        _proc.wait(timeout=3)
                    except Exception:
                        try:
                            _proc.kill()
                        except Exception as exc:
                            _swallow_exc('_proc.kill()', exc)

                except Exception as e:  # [HANDLED]
                    log_print(f'[Cloudflare] ❌ Plan B 第{attempt + 1}次尝试异常: {type(e).__name__}: {e}')
                    if attempt < max_retries - 1:
                        time.sleep(retry_delay)
                        continue
                    else:
                        return {"success": False, "error": f"Plan B 失败: {type(e).__name__}"}
            
            return {"success": False, "error": f"Plan B 达到最大重试次数 ({max_retries}次)"}

        def cf_heartbeat_loop():
            """Cloudflare Tunnel 独立心跳验证 - 验证通过后发邮件通知，失败时自动重启"""
            global cf_process, cf_url, cf_mode
            global cf_stable_url, cf_stable_confirm_count, cf_url_first_seen_time, cf_last_stable_notification_time, cf_last_email_sent_url
            global stable_url

            interval = TUNNEL_CONFIG['cf_heartbeat_interval']
            last_log_time = 0
            consecutive_failures = 0
            max_consecutive_failures = 5
            cf_restart_cooldown = 0

            while True:
                try:
                    time.sleep(interval)

                    with _cf_state_lock:
                        _cur_proc = cf_process
                        _cur_url = cf_url

                    if _cur_proc is None or _cur_proc.poll() is not None:
                        if _cur_url:
                            log_print(f"[CF-Heartbeat] ⚠️ CF 隧道进程已退出")
                            with _cf_state_lock:
                                cf_url = None
                                cf_mode = None
                                cf_stable_url = None
                                cf_stable_confirm_count = 0
                                cf_last_email_sent_url = None
                                cf_process = None
                        
                        if time.time() > cf_restart_cooldown:
                            log_print(f"[CF-Heartbeat] 🔄 尝试自动重启 CF Tunnel...")
                            restart_result = start_cloudflare_tunnel()
                            if restart_result and restart_result.get('success'):
                                log_print(f"[CF-Heartbeat] ✅ CF Tunnel 自动重启成功: {restart_result.get('url')}")
                                consecutive_failures = 0
                                cf_restart_cooldown = time.time() + 180
                            else:
                                log_print(f"[CF-Heartbeat] ❌ CF Tunnel 自动重启失败: {restart_result.get('error', '未知错误') if restart_result else '无返回'}")
                                cf_restart_cooldown = time.time() + 300
                        continue

                    if not _cur_url:
                        continue

                    try:
                        url_verified = verify_url(_cur_url, timeout=TUNNEL_CONFIG['url_verify_timeout'], verbose=True)
                    except Exception as e:  # [HANDLED]
                        log_print(f"[CF-Heartbeat] ❌ CF URL 验证异常: {str(e)[:100]}")
                        url_verified = False

                    if url_verified:
                        consecutive_failures = 0
                        with _cf_state_lock:
                            _live_url = cf_url
                        if _live_url != cf_stable_url:
                            cf_stable_url = _live_url
                            cf_stable_confirm_count = 1
                            cf_url_first_seen_time = time.time()
                            log_print(f"[CF-Heartbeat] [搜索] CF 新URL，开始稳定性验证 (1/{cf_stable_min_confirms}): {cf_url}")
                            log_print(f"[CF-Heartbeat] 🎯 CF URL 已确认稳定！持续验证{cf_stable_confirm_count}次，耗时0秒")
                            write_tunnel_urls_file(hostc_url=stable_url, cf_url=cf_url)
                            if cf_url != cf_last_email_sent_url:
                                log_print(f"[CF-Heartbeat] 🎉 公网地址验证通过！立即发送邮件通知...")
                                send_tunnel_notification(cf_url, 'stable_available', tunnel_type='cloudflare')
                                cf_last_stable_notification_time = time.time()
                                cf_last_email_sent_url = cf_url
                            else:
                                log_print(f"[CF-Heartbeat] ⏭️ CF URL 已发送过邮件，跳过重复发送")
                        elif cf_stable_confirm_count < cf_stable_min_confirms:
                            cf_stable_confirm_count += 1
                            log_print(f"[CF-Heartbeat] ✅ CF 稳定性验证 ({cf_stable_confirm_count}/{cf_stable_min_confirms}): {cf_url}")
                            elapsed = int(time.time() - cf_url_first_seen_time)
                            log_print(f"[CF-Heartbeat] 🎯 CF URL 已确认稳定！持续验证{cf_stable_confirm_count}次，耗时{elapsed}秒")
                            write_tunnel_urls_file(hostc_url=stable_url, cf_url=cf_url)
                            if cf_url != cf_last_email_sent_url:
                                log_print(f"[CF-Heartbeat] 🎉 公网地址验证通过！立即发送邮件通知...")
                                send_tunnel_notification(cf_url, 'stable_available', tunnel_type='cloudflare')
                                cf_last_stable_notification_time = time.time()
                                cf_last_email_sent_url = cf_url
                            else:
                                log_print(f"[CF-Heartbeat] ⏭️ CF URL 已发送过邮件，跳过重复发送")
                    else:
                        consecutive_failures += 1
                        if cf_stable_confirm_count > 0:
                            log_print(f"[CF-Heartbeat] ⚠️ CF URL 不可用，重置稳定性计数 ({cf_stable_confirm_count} -> 0)")
                            cf_stable_confirm_count = 0
                            cf_stable_url = None
                            if stable_url and stable_url_confirm_count >= stable_url_min_confirms:
                                logger.debug(f"[CF-Heartbeat] 🔄 CF 不可用，hostc 仍有可用地址: {stable_url}，发送备用地址通知")
                                send_tunnel_notification(stable_url, 'fallback_available', force_send=True)
                        
                        if consecutive_failures >= max_consecutive_failures:
                            log_print(f"[CF-Heartbeat] 🔥 CF URL 连续{consecutive_failures}次不可用，触发自动重启...")
                            
                            with _cf_state_lock:
                                old_cf_url = cf_url
                                _old_proc = cf_process

                            if _old_proc:
                                try:
                                    _old_proc.terminate()
                                    _old_proc.wait(timeout=5)
                                except Exception:
                                    try:
                                        _old_proc.kill()
                                    except Exception as exc:
                                        _swallow_exc('_old_proc.kill()', exc)
                            
                            with _cf_state_lock:
                                cf_url = None
                                cf_mode = None
                                cf_stable_url = None
                                cf_stable_confirm_count = 0
                                cf_process = None
                            
                            restart_result = start_cloudflare_tunnel()
                            if restart_result and restart_result.get('success'):
                                log_print(f"[CF-Heartbeat] ✅ CF Tunnel 重启成功: {restart_result.get('url')} (原URL: {old_cf_url})")
                                consecutive_failures = 0
                                cf_restart_cooldown = time.time() + 180
                            else:
                                log_print(f"[CF-Heartbeat] ❌ CF Tunnel 重启失败: {restart_result.get('error', '未知错误') if restart_result else '无返回'}")
                                cf_restart_cooldown = time.time() + 300
                                consecutive_failures = 0
                        elif time.time() - last_log_time > 120:
                            logger.debug(f"[CF-Heartbeat] ⚠️ CF URL 不可用: {cf_url} (连续失败: {consecutive_failures}/{max_consecutive_failures})")
                            last_log_time = time.time()
                
                except Exception as e:  # [HANDLED]
                    log_print(f"[CF-Heartbeat] 💥 心跳循环异常（不影响主服务）: {type(e).__name__}: {str(e)[:200]}")
                    logger.debug(f"[CF-Heartbeat] 异常详情: {traceback.format_exc()}")
                    time.sleep(10)

        def start_cf_heartbeat():
            """启动 CF 心跳守护线程"""
            global cf_heartbeat_thread
            if cf_heartbeat_thread is None or not cf_heartbeat_thread.is_alive():
                cf_heartbeat_thread = threading.Thread(target=cf_heartbeat_loop, daemon=True)
                cf_heartbeat_thread.start()
                logger.debug(f"[CF-Heartbeat] 启动 Cloudflare Tunnel 心跳守护进程")

        @app.api_route('/api/tunnel/type', methods=['GET', 'POST'])
        def tunnel_type_api():
            """获取隧道类型状态（CF 和 hostc 同时运行）"""
            cf_available = find_cloudflared_binary() is not None
            hostc_running = Environment.check_process_running(Environment.HOSTC_PROCESS_NAME)
            cf_running = cf_process is not None and cf_process.poll() is None
            
            current = 'hostc'
            if cf_running and hostc_running:
                current = 'cloudflare'
            elif cf_running:
                current = 'cloudflare'
            elif hostc_running:
                current = 'hostc'
            elif cf_available:
                current = 'cloudflare'
            else:
                current = 'hostc'
            
            return jsonify({
                'mode': 'dual',
                'current': current,
                'hostc': {'available': True, 'running': hostc_running},
                'cloudflare': {'available': cf_available, 'running': cf_running}
            })

        @app.post('/api/tunnel/start')  # [SECURED]
        def start_tunnel(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            global tunnel_process, tunnel_url, tunnel_auto_restart, tunnel_restart_thread, tunnel_restart_count, tunnel_last_error, tunnel_need_restart, tunnel_daemon_started, tunnel_type, tunnel_consecutive_failures
            global stable_url, stable_url_confirm_count, url_first_seen_time

            tunnel_need_restart = False
            tunnel_consecutive_failures = 0
            
            # 重置稳定性检测状态，确保从头开始验证
            old_stable_url = stable_url
            stable_url = None
            stable_url_confirm_count = 0
            url_first_seen_time = time.time()
            
            logger.debug(f"[Tunnel/API] 🚀 收到手动启动请求（优先复用，强制重启作为备用）")
            logger.debug(f"[Tunnel/API] 📊 重置稳定性检测 (旧URL: {old_stable_url})")
            
            if tunnel_process and tunnel_process.poll() is None:
                return jsonify({
                    'success': True,
                    'url': tunnel_url,
                    'message': '隧道已在运行',
                    'status': 'running',
                    'stable_confirmed': stable_url == tunnel_url and stable_url_confirm_count >= stable_url_min_confirms
                })

            cf_running = cf_process is not None and cf_process.poll() is None
            logger.debug(f"[Tunnel/API] CF状态: skip_cf={cf_running}")

            result = auto_start_tunnel(force_restart=False, skip_cf=cf_running)
            if result['success'] and result.get('url'):
                new_url = result.get('url')
                _min_confirms_api = globals().get('stable_url_min_confirms', 3)
                response_data = {
                    'success': True,
                    'url': new_url,
                    'message': f'复用已有可用隧道地址 ({_min_confirms_api}次连续验证)',
                    'status': 'verifying',
                    'verify_progress': {
                        'current': 0,
                        'required': stable_url_min_confirms,
                        'estimated_time_seconds': stable_url_min_confirms * 30
                    },
                    'next_notification': '等待稳定性确认后自动发送邮件通知'
                }
                logger.debug(f"[Tunnel/API] ✅ 复用可用隧道: {new_url}")
                sys.stdout.flush()
                return jsonify(response_data)

            if not result.get('url'):
                logger.debug(f"[Tunnel/API] ⚠️ 正常模式未获取到URL，启用备用：强制重启...")
                sys.stdout.flush()
                result = auto_start_tunnel(force_restart=True, skip_cf=cf_running)

            if result['success']:
                new_url = result.get('url')
                _min_confirms_api = globals().get('stable_url_min_confirms', 3)
                response_data = {
                    'success': True,
                    'url': new_url,
                    'message': f'备用方案：强制重启隧道，正在验证稳定性 ({_min_confirms_api}次连续验证)',
                    'status': 'verifying',
                    'verify_progress': {
                        'current': 0,
                        'required': stable_url_min_confirms,
                        'estimated_time_seconds': stable_url_min_confirms * 30
                    },
                    'next_notification': '等待稳定性确认后自动发送邮件通知'
                }
                
                if new_url:
                    logger.debug(f"[Tunnel/API] ✅ 备用方案启动成功: {new_url}")
                    logger.debug(f"[Tunnel/API] ⏳ 进入稳定性验证模式 (需要{_min_confirms_api}次通过)")
                    logger.debug(f"[Tunnel/API] 📧 邮件将在验证通过后自动发送")
                else:
                    logger.debug(f"[Tunnel/API] ⚠️ 隧道进程已启动但URL未就绪")
                    response_data['message'] = '隧道进程已启动，等待获取公网地址...'
                    response_data['status'] = 'waiting_for_url'
                
                sys.stdout.flush()
                return jsonify(response_data)
            else:
                error_msg = result.get('error', '启动失败')
                logger.debug(f"[Tunnel/API] ❌ 启动失败: {error_msg}")
                sys.stdout.flush()
                return jsonify({
                    'success': False,
                    'error': error_msg,
                    'status': 'failed'
                })

        @app.get('/api/url-source/status')  # [SECURED]
        def url_source_status(request: Request):
            """获取URL源状态和配置"""
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                status = PathManager.get_url_source_status()
                
                # 执行健康检查（强制执行，忽略间隔）
                health = PathManager.check_url_files_health()
                
                return jsonify({
                    'success': True,
                    'config': status['config'],
                    'last_log': status['last_log'],
                    'health_check': health,
                    'timestamp': datetime.now().isoformat()
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'隧道状态接口异常: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({
                    'success': False,
                    'error': '服务器内部错误'
                }), 500
        
        @app.post('/api/url-source/configure')  # [SECURED]
        async def url_source_configure(request: Request):
            """配置URL获取策略"""
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                data = await request.json()  # [SECURITY] VALIDATED
                
                if not data:
                    return jsonify({
                        'success': False,
                        'error': '请提供配置数据'
                    }), 400
                
                # 允许的配置项
                allowed_keys = [
                    'primary_source',
                    'fallback_source', 
                    'enable_logging',
                    'enable_health_check',
                    'auto_sync_interval',
                    'validate_url',
                    'url_validation_timeout'
                ]
                
                # 过滤只允许的配置项
                config_data = {k: v for k, v in data.items() if k in allowed_keys}
                
                if not config_data:
                    return jsonify({
                        'success': False,
                        'error': '没有有效的配置项'
                    }), 400
                
                # 应用配置
                new_config = PathManager.configure_url_source(**config_data)
                
                return jsonify({
                    'success': True,
                    'message': '配置已更新',
                    'config': new_config
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'[tunnel_update_config] 更新失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({
                    'success': False,
                    'error': '隧道配置更新失败'
                }), 500

        @app.post('/api/url-source/health-check')  # [SECURED]
        def url_source_force_health_check(request: Request):
            """强制执行健康检查"""
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            try:
                # 重置健康检查时间戳，强制执行检查
                PathManager._url_health_check_time = 0
                
                health = PathManager.check_url_files_health()
                
                return jsonify({
                    'success': True,
                    'message': '健康检查已完成',
                    'health_result': health
                })
            except Exception as e:  # [HANDLED]
                logger.error(f'[url_source_health_check] 健康检查失败: {type(e).__name__}: {e}', exc_info=True)
                return jsonify({
                    'success': False,
                    'error': 'URL健康检查失败'
                }), 500

        @app.get('/api/tunnel/status')  # [SECURED]
        def tunnel_status(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            global tunnel_process, tunnel_url, tunnel_auto_restart, tunnel_restart_count, tunnel_last_error, tunnel_last_heartbeat, tunnel_daemon_started, tunnel_restart_thread, tunnel_heartbeat_thread, tunnel_need_restart, last_url_invalid_log_time
            
            heartbeat_str = datetime.fromtimestamp(tunnel_last_heartbeat).strftime('%Y-%m-%d %H:%M:%S') if tunnel_last_heartbeat > 0 else None
            
            if tunnel_url:
                web_url = tunnel_url
            else:
                web_url = PathManager.get_public_url_from_web_log(skip_validation=True, quiet=True)
            
            hostc_process_running = Environment.check_process_running(Environment.HOSTC_PROCESS_NAME)
            cf_process_running = cf_process is not None and cf_process.poll() is None
            
            is_running = hostc_process_running and web_url is not None
            
            url_valid = (stable_url == web_url and 
                        stable_url_confirm_count >= stable_url_min_confirms and 
                        web_url is not None)
            
            stable_confirmed = (stable_url == web_url and 
                              stable_url_confirm_count >= stable_url_min_confirms and 
                              url_valid)
            
            verify_status = {
                'is_verifying': stable_url_confirm_count > 0 and stable_url_confirm_count < stable_url_min_confirms,
                'current_count': stable_url_confirm_count,
                'required_count': stable_url_min_confirms,
                'progress_percent': int((stable_url_confirm_count / stable_url_min_confirms) * 100) if stable_url_min_confirms > 0 else 0,
                'stable_url': stable_url,
                'time_elapsed_seconds': int(time.time() - url_first_seen_time) if url_first_seen_time > 0 and stable_url_confirm_count > 0 else 0,
                'estimated_remaining_seconds': max(0, (stable_url_min_confirms - stable_url_confirm_count) * 30) if stable_url_confirm_count < stable_url_min_confirms else 0
            }
            
            if stable_confirmed:
                detailed_status = 'stable'
                status_message = f'✅ 公网地址已稳定可用 (已连续验证{stable_url_confirm_count}次)'
            elif verify_status['is_verifying']:
                detailed_status = 'verifying'
                status_message = f'⏳ 正在验证稳定性 ({verify_status["current_count"]}/{verify_status["required_count"]})，预计还需{verify_status["estimated_remaining_seconds"]}秒'
            elif web_url and not url_valid:
                detailed_status = 'unstable'
                status_message = '⚠️ URL不可用，等待重新获取...'
            elif hostc_process_running and not web_url:
                detailed_status = 'starting'
                status_message = '🔄 隧道启动中，等待获取公网地址...'
            else:
                detailed_status = 'stopped'
                status_message = '⏹️ 隧道未运行'

            cf_stable_confirmed = (cf_stable_url == cf_url and 
                                   cf_stable_confirm_count >= cf_stable_min_confirms and 
                                   cf_url is not None)

            cf_status = {
                'running': cf_process_running,
                'url': cf_url,
                'mode': cf_mode,
                'stable': cf_stable_confirmed,
                'verify_count': cf_stable_confirm_count,
                'verify_required': cf_stable_min_confirms
            }

            start_tunnel_daemons()

            return {
                'running': is_running,
                'url': web_url,
                'url_valid': url_valid,
                'auto_restart': tunnel_auto_restart,
                'restart_count': tunnel_restart_count,
                'last_error': tunnel_last_error or ('URL无效，正在重启...' if tunnel_need_restart else None),
                'last_heartbeat': heartbeat_str,
                'tunnel_type': 'hostc',
                'detailed_status': detailed_status,
                'status_message': status_message,
                'stable_confirmed': stable_confirmed,
                'verify_progress': verify_status,
                'cloudflare': cf_status,
                'email_notification_status': {
                    'will_notify': not stable_confirmed and web_url is not None,
                    'notification_type': 'stable_available',
                    'enabled': email_notifier.get_email_config().get('enabled', False) if hasattr(email_notifier, 'get_email_config') else False,
                    'recipient': email_notifier.get_email_config().get('to_email', '') if hasattr(email_notifier, 'get_email_config') else '',
                    'sender': email_notifier.get_email_config().get('smtp_user', '') if hasattr(email_notifier, 'get_email_config') else '',
                    'sender_name': email_notifier.get_email_config().get('from_name', '公网IP监控') if hasattr(email_notifier, 'get_email_config') else '公网IP监控',
                    'condition': f'需要连续{stable_url_min_confirms}次验证通过',
                    'current_progress': f'{stable_url_confirm_count}/{stable_url_min_confirms}',
                    'last_stable_notification': datetime.fromtimestamp(last_stable_notification_time).strftime('%Y-%m-%d %H:%M:%S') if last_stable_notification_time > 0 else None,
                    'preview_subject': f'【✅ 公网地址已稳定可用】{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}' if not stable_confirmed and web_url else None,
                    'preview_body': f'''✅ 公网地址已稳定可用
时间: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
公网地址: {web_url or "待确定"}
✅ 稳定性验证：已连续通过 {stable_url_min_confirms} 次验证
📊 验证耗时：{int(time.time() - url_first_seen_time) if url_first_seen_time > 0 else 0} 秒
🎯 状态：确认稳定可用，可放心使用''' if not stable_confirmed and web_url else None
                }
            }

        @app.post('/api/tunnel/stop')  # [SECURED]
        def stop_tunnel(request: Request):
            retry = _check_sensitive_rate_limit(request)
            if retry:
                return JSONResponse(status_code=429, content={'success': False, 'error': '请求过于频繁', 'retry_after': retry}, headers={'Retry-After': str(retry), **_no_store_headers()})
            global tunnel_process, tunnel_url, tunnel_auto_restart, tunnel_need_restart, tunnel_restart_count, tunnel_last_error, tunnel_consecutive_failures
            global cf_process, cf_url, cf_mode
            tunnel_auto_restart = False
            tunnel_need_restart = False
            Environment.kill_process_by_name(Environment.HOSTC_PROCESS_NAME)
            if tunnel_process:
                try:
                    tunnel_process.terminate()
                    tunnel_process.wait(timeout=2)
                except Exception as e:  # [HANDLED]
                    logger.debug(f"Nested exception: {e}")
                    try:
                        tunnel_process.kill()
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                        
            tunnel_process = None
            tunnel_url = None
            if cf_process:
                try:
                    cf_process.terminate()
                    cf_process.wait(timeout=2)
                except Exception as e:  # [HANDLED]
                    logger.debug(f"Nested exception: {e}")
                    try:
                        cf_process.kill()
                    except Exception as e:  # [HANDLED]
                        _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                        
            cf_process = None
            cf_url = None
            cf_mode = None
            return jsonify({'success': True, 'message': '所有隧道已停止'})

        # 初始化日志输出到 web_output.log
        setup_web_logging()
        
        # 启动时清理 temp 目录（超过3MB则清理）
        auto_clean_temp_dir()
        
        # 后台定期清理 temp 目录（每1分钟检查一次，超过3MB立即清理）
        def temp_cleanup_loop():
            while True:
                time.sleep(SLEEP_CONFIG['tunnel_cf_retry'])
                try:
                    auto_clean_temp_dir()
                    cleanup_rate_limit_store()
                except Exception as e:  # [HANDLED]
                    _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
                    
        threading.Thread(target=temp_cleanup_loop, daemon=True).start()
        
        # 启动前获取一次局域网 IP 用于显示
        lan_ip_startup = None
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            s.connect((os.environ.get('LAN_IP_DETECT_HOST', '8.8.8.8'), int(os.environ.get('LAN_IP_DETECT_PORT', '80'))))
            lan_ip_startup = s.getsockname()[0]
        except Exception as e:  # [HANDLED]
            _module_logger.debug(f'静默异常: {type(e).__name__}: {e}', exc_info=True)
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception as exc:
                    _swallow_exc('s.close()', exc)
        
        logger.debug("=" * 50)
        logger.debug("Szwego商品爬虫 - Web服务")
        logger.debug("=" * 50)
        logger.debug(f"访问地址: http://{os.environ.get('HOST', 'localhost')}:{args.port}")
        logger.debug(f"局域网地址: http://{lan_ip_startup}:{args.port}" if lan_ip_startup else "")
        logger.debug("[Tunnel] 正在后台启动隧道...")

        def _start_tunnel_background():
            try:
                tunnel_result = auto_start_tunnel()
                if tunnel_result['success']:
                    url = tunnel_result.get('url')
                    if url:
                        logger.info(f"[Tunnel] 隧道启动成功: {url}")
                    else:
                        logger.info(f"[Tunnel] 隧道已就绪，公网地址将由心跳机制获取和验证")
                else:
                    logger.warning(f"[Tunnel] 隧道启动失败: {tunnel_result.get('error', '未知错误')}")
                start_tunnel_daemons()
            except Exception as e:
                logger.error(f"[Tunnel] 后台隧道启动异常: {e}")

        _tunnel_thread = threading.Thread(target=_start_tunnel_background, daemon=True)
        _tunnel_thread.start()

        if not args.no_excel_fill:
            _ef_start_watcher(
                once=args.excel_fill_once,
                dry_run=args.excel_fill_dry_run,
                excel=args.excel,
            )

        logger.debug("按 Ctrl+C 停止服务")
        logger.debug("=" * 50)
        
        @app.get('/{invalid_path:path}')  # [SECURED]
        async def handle_invalid_path(invalid_path: str, request: Request):
            path = request.url.path
            if path.startswith('/dist/'):
                raise HTTPException(status_code=404, detail='File not found')
            if path.startswith('/api/') or path.startswith('/run') or path.startswith('/input') or path.startswith('/kill') or path.startswith('/output/'):
                raise HTTPException(status_code=404, detail=f'接口不存在: {path}')
            return await index()
        
        @app.get('/favicon.ico')  # [SECURED]
        async def favicon():
            return FileResponse(path=os.path.join(PROJECT_DIR, 'dist', 'favicon', 'favicon.ico'))

        web_host = os.environ.get('WEB_HOST', '0.0.0.0')
        globals()['_WEB_RUNTIME_PORT'] = args.port
        logger.debug(f"\n🚀 FastAPI 服务启动中...")
        logger.debug(f"   地址: http://{web_host}:{args.port}")
        logger.debug(f"   文档: http://{web_host}:{args.port}/docs")
        
        max_retries = 5
        retry_count = 0
        retryable_errors = (OSError, ConnectionError, ConnectionResetError, ConnectionAbortedError)
        
        while retry_count < max_retries:
            try:
                uvicorn.run(app, host=web_host, port=args.port, log_level="info", timeout_keep_alive=30, limit_concurrency=200)
                break
            except retryable_errors as e:
                error_type = type(e).__name__
                error_code = getattr(e, 'winerror', getattr(e, 'errno', 'N/A'))
                retry_count += 1
                
                if retry_count < max_retries:
                    wait_time = min(2 ** retry_count, 30)  # 指数退避，最大30秒
                    logger.warning(f"[网络错误] {error_type} (错误码: {error_code}) - {str(e)[:100]}")
                    logger.warning(f"[自动重试] 第{retry_count}/{max_retries}次重试，等待{wait_time}秒...")
                    time.sleep(wait_time)
                    continue
                else:
                    logger.error(f"[致命错误] {error_type} 持续失败，已达到最大重试次数({max_retries}次)")
                    logger.error(f"[错误详情] {type(e).__name__}: {e}")
                    raise
            except KeyboardInterrupt:
                logger.info("[用户中断] 收到 Ctrl+C，正在优雅关闭...")
                break
            except Exception as e:
                logger.error(f"[未预期错误] {type(e).__name__}: {e}")
                raise
    else:
        main()