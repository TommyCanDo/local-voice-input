"""文本后处理：AI 词库纠错（中英别名 + 中文拼音同音热词）与智能排版（中英空格 + 短句标点）。"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from pypinyin import Style, lazy_pinyin

from .config import ROOT_DIR
from .runtime import get_logger

log = get_logger("hotwords")
HOTWORDS_PATH = ROOT_DIR / "hotwords.json"

_ASCII_WORD_CHAR = re.compile(r"[A-Za-z0-9_]")
_SPACE_COLLAPSE = re.compile(r"\s+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

# 中英排版留白规则：中文与英文单词 / 英数混合词（如 Qwen3、GPT-4o、35B、16GB）之间自动加空格，
# 同时不拆散纯中文数字表达（如 早上9点、2026年）。
_CJK_BEFORE_LATIN = re.compile(r"([\u4e00-\u9fff])([A-Za-z])")
_LATIN_BEFORE_CJK = re.compile(r"([A-Za-z])([\u4e00-\u9fff])")
_ALNUM_TAIL_BEFORE_CJK = re.compile(r"([A-Za-z][A-Za-z0-9_.\-]*[0-9])([\u4e00-\u9fff])")
_CJK_BEFORE_NUM_UNIT = re.compile(r"([\u4e00-\u9fff])([0-9]+[A-Za-z])")

# 短句末尾标点清理相关
_INNER_SENTENCE_BREAK = re.compile(r"[。！？!?；;\n]")
_TRAILING_SOFT_PUNC = re.compile(r"(?<!\.)[。，,.]+$")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]+")


def _phrase_to_regex(phrase: str) -> str:
    """将单个词条转成带安全边界的子正则（不误伤英文单词内部子串，兼容紧贴中文）。"""
    parts = [re.escape(seg) for seg in phrase.strip().split()]
    body = r"\s+".join(parts)
    starts_ascii = bool(_ASCII_WORD_CHAR.match(phrase[0]))
    ends_ascii = bool(_ASCII_WORD_CHAR.match(phrase[-1]))
    prefix = r"(?<![A-Za-z0-9_])" if starts_ascii else ""
    suffix = r"(?![A-Za-z0-9_])" if ends_ascii else ""
    return f"{prefix}{body}{suffix}"


def _norm_key(text: str) -> str:
    return _SPACE_COLLAPSE.sub(" ", text.strip()).lower()


def _to_pinyin_tuple(han_text: str) -> tuple[str, ...]:
    return tuple(lazy_pinyin(han_text, style=Style.NORMAL, errors="default"))


def add_cjk_latin_spaces(text: str) -> str:
    """在中文与英文 / 英数专有名词之间自动插入空格。"""
    if not text:
        return text
    out = _CJK_BEFORE_LATIN.sub(r"\1 \2", text)
    out = _LATIN_BEFORE_CJK.sub(r"\1 \2", out)
    out = _ALNUM_TAIL_BEFORE_CJK.sub(r"\1 \2", out)
    out = _CJK_BEFORE_NUM_UNIT.sub(r"\1 \2", out)
    return out


def _effective_length(body: str) -> float:
    """估算中英混排等效词长：每个汉字算 1，每个连续英文/数字词算 1.5。"""
    han_count = sum(len(m.group(0)) for m in _CJK_RUN_RE.finditer(body))
    latin_tokens = len(_LATIN_TOKEN_RE.findall(body))
    return han_count + latin_tokens * 1.5


def strip_short_trailing_punc(text: str, max_units: float = 12.0) -> str:
    """简短单句自动去掉末尾多余句号/逗号；保留问号、感叹号、省略号、多句和长句。"""
    s = text.strip()
    if not s:
        return s
    # 省略号（... / ……）保留
    if s.endswith("...") or s.endswith("……"):
        return s
    # 只处理末尾为句号/逗号的情况（问号/感叹号直接保留）
    if s[-1] not in "。，,.":
        return s
    body = _TRAILING_SOFT_PUNC.sub("", s)
    if not body:
        return s
    # 包含多个句子时不删末尾句号
    if _INNER_SENTENCE_BREAK.search(body):
        return s
    if _CJK_RUN_RE.search(body):
        return body if _effective_length(body) <= max_units else s
    words = body.split()
    return body if len(words) <= 3 else s


def format_text(text: str) -> str:
    """执行智能排版：中英自动空格 + 短句末尾句号清理。"""
    if not text:
        return text
    text = add_cjk_latin_spaces(text)
    text = strip_short_trailing_punc(text)
    return text


class HotwordsProcessor:
    """支持英文术语/别名精准替换 + 中文拼音同音自动纠错（均支持热加载）。"""

    def __init__(self, path: Path = HOTWORDS_PATH) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._mtime: float = -1.0
        self._combined_re: re.Pattern[str] | None = None
        self._lookup: dict[str, str] = {}
        self._zh_by_len: dict[int, dict[tuple[str, ...], str]] = {}
        self._zh_lengths: list[int] = []
        self._zh_excludes: set[str] = set()
        self._reload_if_needed()

    def _reload_if_needed(self) -> None:
        if not self._path.exists():
            self._combined_re = None
            self._lookup = {}
            self._zh_by_len = {}
            self._zh_lengths = []
            self._zh_excludes = set()
            self._mtime = -1.0
            return
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            return
        if mtime == self._mtime:
            return

        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("解析 %s 失败: %s", self._path.name, exc)
            return

        # 1. 中英精确词表与误识别别名
        mapping: dict[str, str] = {}
        for term in data.get("terms", []):
            if isinstance(term, str) and term.strip():
                t = term.strip()
                mapping[_norm_key(t)] = t

        aliases = data.get("aliases", {})
        if isinstance(aliases, dict):
            for canonical, variants in aliases.items():
                if not isinstance(canonical, str) or not canonical.strip():
                    continue
                target = canonical.strip()
                mapping.setdefault(_norm_key(target), target)
                if isinstance(variants, list):
                    for v in variants:
                        if isinstance(v, str) and v.strip():
                            mapping[_norm_key(v)] = target

        if mapping:
            ordered_keys = sorted(mapping.keys(), key=len, reverse=True)
            branches = [_phrase_to_regex(k) for k in ordered_keys]
            self._combined_re = re.compile("|".join(branches), re.IGNORECASE)
            self._lookup = mapping
        else:
            self._combined_re = None
            self._lookup = {}

        # 2. 中文拼音同音热词索引（按词长分桶，长词优先 O(1) 查找）
        zh_by_len: dict[int, dict[tuple[str, ...], str]] = {}
        for item in data.get("zh_terms", []):
            if not isinstance(item, str):
                continue
            word = item.strip()
            if len(word) < 2 or not _CJK_RUN_RE.fullmatch(word):
                continue
            py = _to_pinyin_tuple(word)
            if len(py) == len(word):
                zh_by_len.setdefault(len(word), {})[py] = word

        excludes = {
            w.strip()
            for w in data.get("zh_excludes", [])
            if isinstance(w, str) and w.strip()
        }

        self._zh_by_len = zh_by_len
        self._zh_lengths = sorted(zh_by_len.keys(), reverse=True)
        self._zh_excludes = excludes
        self._mtime = mtime

    @staticmethod
    def _apply_zh_pinyin(
        text: str,
        zh_by_len: dict[int, dict[tuple[str, ...], str]],
        zh_lengths: list[int],
        excludes: set[str],
    ) -> str:
        if not zh_lengths:
            return text

        def _replace_cjk_run(match: re.Match[str]) -> str:
            run = match.group(0)
            n = len(run)
            if n < zh_lengths[-1]:
                return run
            pys = _to_pinyin_tuple(run)
            if len(pys) != n:
                return run

            out: list[str] = []
            i = 0
            while i < n:
                matched = False
                for length in zh_lengths:
                    if i + length > n:
                        continue
                    orig = run[i : i + length]
                    if orig in excludes:
                        continue
                    target = zh_by_len[length].get(pys[i : i + length])
                    if target is not None:
                        out.append(target)
                        i += length
                        matched = True
                        break
                if not matched:
                    out.append(run[i])
                    i += 1
            return "".join(out)

        return _CJK_RUN_RE.sub(_replace_cjk_run, text)

    def apply(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            self._reload_if_needed()
            pattern = self._combined_re
            lookup = self._lookup
            zh_by_len = self._zh_by_len
            zh_lengths = self._zh_lengths
            excludes = self._zh_excludes

        out = self._apply_zh_pinyin(text, zh_by_len, zh_lengths, excludes)
        if pattern is not None:
            out = pattern.sub(lambda m: lookup.get(_norm_key(m.group(0)), m.group(0)), out)
        return out
