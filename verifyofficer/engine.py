# -*- coding: utf-8 -*-
"""验收执行引擎：用本机 Chrome 跑每一条验收点，留下步骤记录与截图证据。

支持两类页面：
- 普通网页：直接读 DOM 文本、按坐标点击。
- Flutter Web（CanvasKit 画在画布上，DOM 里没有文字）：自动开启 Flutter 语义树，
  从语义节点里读文字、找按钮，再按坐标点击。口语 App 就是这一类。
"""
from __future__ import annotations

import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Browser, Error as PlaywrightError, Page

from .config import BrowserConfig, Check


class StepFailure(Exception):
    def __init__(self, message: str, expected: str | None = None,
                 actual: str | None = None, hint: str | None = None):
        super().__init__(message)
        self.message = message
        self.expected = expected
        self.actual = actual
        self.hint = hint


@dataclass
class StepRecord:
    index: int
    action: str
    desc: str
    status: str = "passed"
    detail: str = ""
    duration_ms: int = 0
    shot: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index, "action": self.action, "desc": self.desc,
            "status": self.status, "detail": self.detail,
            "duration_ms": self.duration_ms, "shot": self.shot,
        }


@dataclass
class Shot:
    name: str
    label: str
    path: str  # 相对 run_dir
    step_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "label": self.label, "path": self.path,
                "step_index": self.step_index}


@dataclass
class CheckResult:
    id: str
    title: str
    status: str = "passed"
    duration_ms: int = 0
    steps: list[StepRecord] = field(default_factory=list)
    failure: dict[str, Any] | None = None
    console_errors: list[str] = field(default_factory=list)
    network_errors: list[str] = field(default_factory=list)
    shots: list[Shot] = field(default_factory=list)
    final_shot: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "title": self.title, "status": self.status,
            "duration_ms": self.duration_ms,
            "steps": [s.to_dict() for s in self.steps],
            "failure": self.failure,
            "console_errors": self.console_errors,
            "network_errors": self.network_errors,
            "shots": [s.to_dict() for s in self.shots],
            "final_shot": self.final_shot,
        }


# ---------------------------------------------------------------------------
# 文本匹配：忽略多余空白、标点前的空格、"第 1 / 18 句" 与 "第1/18句" 的差异
# ---------------------------------------------------------------------------
_PUNCT_BEFORE = r"[,\.\?\!;:\)\]\}，。？！；：、）】]"
_INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|\s]+')


def _sanitize_filename_part(s: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", (s or "").strip()).strip("._")
    return cleaned or "shot"


def normalize_text(s: str) -> str:
    s = (s or "").replace("\u00a0", " ").replace("\u3000", " ")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s+(" + _PUNCT_BEFORE + r")", r"\1", s)
    s = re.sub(r"([\(\[\{（【])\s+", r"\1", s)
    return s


def squash_text(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def text_matches(page_text: str, expected: str) -> bool:
    a, b = normalize_text(page_text), normalize_text(expected)
    if not b:
        return True
    if b in a:
        return True
    return squash_text(b) in squash_text(a)


def excerpt(s: str, n: int = 220) -> str:
    t = normalize_text(s)
    return t if len(t) <= n else t[:n] + "…"


def describe_step(step: dict[str, Any], base_url: str) -> str:
    a = step.get("action")
    if a == "goto":
        return f"打开页面 {step.get('url') or base_url}"
    if a == "click":
        role = f"（{step['role']}）" if step.get("role") else ""
        nth = f"第 {step['nth']} 个" if step.get("nth") else ""
        return f"点击{nth}「{step['text']}」{role}"
    if a == "click_at":
        return f"点击坐标 ({step['x']}, {step['y']})"
    if a == "fill":
        nth = f"第 {step['nth']} 个" if step.get("nth") else ""
        val = str(step.get("value", ""))
        return f"在{nth}「{step['text']}」中输入「{val}」"
    if a == "press":
        return f"按键 {step['key']}"
    if a == "expect_text":
        return f"页面出现「{step['text']}」"
    if a == "expect_absent":
        return f"页面不出现「{step['text']}」"
    if a == "expect_url":
        eq = step.get("equals")
        ct = step.get("contains")
        if eq and ct:
            return f"页面 URL 等于「{eq}」且包含「{ct}」"
        if eq:
            return f"页面 URL 等于「{eq}」"
        return f"页面 URL 包含「{ct}」"
    if a == "upload":
        fname = Path(str(step.get("file") or "")).name or str(step.get("file") or "")
        nth = f"第 {step['nth']} 个 " if step.get("nth") else ""
        sel = step.get("selector") or 'input[type="file"]'
        return f"上传文件「{fname}」到 {nth}{sel}"
    if a == "wait":
        return f"等待 {step['ms']} 毫秒"
    if a == "screenshot":
        return f"截图「{step.get('name') or '步骤截图'}」"
    return str(a)


# ---------------------------------------------------------------------------
# 页面脚本
# ---------------------------------------------------------------------------
JS_DETECT_FLUTTER = "() => !!document.querySelector('flutter-view, flt-glass-pane, flt-semantics-placeholder')"
# Flutter 语义树里：普通文字在 innerText，卡片/进度条等把整段文字放在 aria-label
# （innerText 里拿不到），所以两处都要读。
JS_FLUTTER_TEXT = """() => {
  const h = document.querySelector('flt-semantics-host');
  if (!h) return '';
  const parts = [h.innerText || h.textContent || ''];
  for (const el of h.querySelectorAll('[aria-label]')) {
    const a = el.getAttribute('aria-label');
    if (a && a.trim()) parts.push(a.trim());
  }
  return parts.join('\\n');
}"""
JS_ENABLE_SEMANTICS = """() => {
  const el = document.querySelector('flt-semantics-placeholder');
  if (el) { el.click(); return true; }
  return false;
}"""
JS_FLUTTER_CANDIDATES = """([q, role]) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const qn = norm(q);
  const raw = [];
  for (const el of document.querySelectorAll('flt-semantics')) {
    const role2 = el.getAttribute('role') || '';
    if (role && role2 !== role) continue;
    const text = norm(el.getAttribute('aria-label') || el.textContent || '');
    if (!text || !text.includes(qn)) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    raw.push({
      el, text: text.slice(0, 100), role: role2, tap: el.hasAttribute('flt-tappable'),
      x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height,
      vw: window.innerWidth, vh: window.innerHeight
    });
  }
  const keptTap = new Set();
  for (let i = 0; i < raw.length; i++) {
    if (!raw[i].tap) continue;
    const hasInnerTap = raw.some((other, j) => j !== i && other.tap && raw[i].el.contains(other.el));
    if (!hasInnerTap) keptTap.add(i);
  }
  return raw.map((item, idx) => {
    let leaf = false;
    if (item.tap) {
      leaf = keptTap.has(idx);
    } else {
      const hasInner = raw.some((other, j) => j !== idx && item.el.contains(other.el));
      const inKeptTap = Array.from(keptTap).some(k => raw[k].el.contains(item.el));
      leaf = !hasInner && !inKeptTap;
    }
    return {
      idx, leaf, text: item.text, role: item.role, tap: item.tap,
      x: item.x, y: item.y, w: item.w, h: item.h, vw: item.vw, vh: item.vh
    };
  });
}"""
JS_HTML_CANDIDATES = """([q, role]) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const qn = norm(q);
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD', 'META', 'LINK', 'TITLE']);
  const raw = [];
  for (const el of document.querySelectorAll('body *')) {
    if (skip.has(el.tagName)) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
    const role2 = el.getAttribute('role') || '';
    const tag = el.tagName.toLowerCase();
    if (role && role2 !== role && tag !== role) continue;
    let text = el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('placeholder') || '';
    text = norm(text);
    if (!text || text.length > 400 || !text.includes(qn)) continue;
    const inter = ['button', 'a', 'input', 'select', 'textarea', 'label', 'summary'].includes(tag) || !!role2;
    raw.push({
      el, text: text.slice(0, 100), role: role2, tap: inter, tag,
      x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height,
      vw: window.innerWidth, vh: window.innerHeight
    });
  }
  const keptInter = new Set();
  for (let i = 0; i < raw.length; i++) {
    if (!raw[i].tap) continue;
    const hasInnerInter = raw.some((other, j) => j !== i && other.tap && raw[i].el.contains(other.el));
    if (!hasInnerInter) keptInter.add(i);
  }
  return raw.map((item, idx) => {
    let leaf = false;
    if (item.tap) {
      leaf = keptInter.has(idx);
    } else {
      const hasInner = raw.some((other, j) => j !== idx && item.el.contains(other.el));
      const inKeptInter = Array.from(keptInter).some(k => raw[k].el.contains(item.el));
      leaf = !hasInner && !inKeptInter;
    }
    return {
      idx, leaf, text: item.text, role: item.role, tap: item.tap, tag: item.tag,
      x: item.x, y: item.y, w: item.w, h: item.h, vw: item.vw, vh: item.vh
    };
  });
}"""
JS_HTML_SCROLL_CANDIDATE = """([q, role, targetIdx]) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const qn = norm(q);
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD', 'META', 'LINK', 'TITLE']);
  let idx = 0;
  for (const el of document.querySelectorAll('body *')) {
    if (skip.has(el.tagName)) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
    const role2 = el.getAttribute('role') || '';
    const tag = el.tagName.toLowerCase();
    if (role && role2 !== role && tag !== role) continue;
    let text = el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('placeholder') || '';
    text = norm(text);
    if (!text || text.length > 400 || !text.includes(qn)) continue;
    if (idx === targetIdx) {
      el.scrollIntoView({block: 'center'});
      return true;
    }
    idx++;
  }
  return false;
}"""
JS_HTML_FILL_CANDIDATES = """([q]) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const qn = norm(q);
  const badTypes = new Set(['hidden', 'submit', 'button', 'reset', 'checkbox', 'radio', 'file', 'image']);
  const selector = 'input, textarea, [contenteditable="true"], [role="textbox"], [role="searchbox"], [role="combobox"]';
  const out = [];
  let idx = 0;
  for (const el of document.querySelectorAll(selector)) {
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && badTypes.has((el.getAttribute('type') || 'text').toLowerCase())) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
    const labels = [];
    const aria = el.getAttribute('aria-label');
    if (aria) labels.push(aria);
    const ph = el.getAttribute('placeholder') || el.getAttribute('data-placeholder');
    if (ph) labels.push(ph);
    if (el.labels) {
      for (const lb of el.labels) labels.push(lb.innerText || lb.textContent || '');
    }
    const wrapLabel = el.closest('label');
    if (wrapLabel) labels.push(wrapLabel.innerText || wrapLabel.textContent || '');
    const lbBy = el.getAttribute('aria-labelledby');
    if (lbBy) {
      const refText = lbBy.split(/\\s+/).map(id => {
        const ref = document.getElementById(id);
        return ref ? (ref.innerText || ref.textContent || '') : '';
      }).join(' ');
      if (refText.trim()) labels.push(refText);
    }
    const title = el.getAttribute('title');
    if (title) labels.push(title);
    const curVal = (tag === 'input' || tag === 'textarea') ? (el.value || '') : (el.innerText || '');
    if (curVal) labels.push(curVal);
    let matchedText = '';
    for (const rawTxt of labels) {
      const t = norm(rawTxt);
      if (!t || t.length > 400 || !t.includes(qn)) continue;
      if (t === qn) { matchedText = t; break; }
      if (!matchedText || t.length < matchedText.length) matchedText = t;
    }
    if (!matchedText) continue;
    const isNative = tag === 'input' || tag === 'textarea';
    out.push({
      idx, leaf: true, text: matchedText.slice(0, 100), role: el.getAttribute('role') || '',
      tap: isNative, tag,
      x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height,
      vw: window.innerWidth, vh: window.innerHeight
    });
    idx++;
  }
  return out;
}"""
JS_HTML_SCROLL_FILL = """([q, targetIdx]) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const qn = norm(q);
  const badTypes = new Set(['hidden', 'submit', 'button', 'reset', 'checkbox', 'radio', 'file', 'image']);
  const selector = 'input, textarea, [contenteditable="true"], [role="textbox"], [role="searchbox"], [role="combobox"]';
  let idx = 0;
  for (const el of document.querySelectorAll(selector)) {
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && badTypes.has((el.getAttribute('type') || 'text').toLowerCase())) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
    const labels = [];
    const aria = el.getAttribute('aria-label');
    if (aria) labels.push(aria);
    const ph = el.getAttribute('placeholder') || el.getAttribute('data-placeholder');
    if (ph) labels.push(ph);
    if (el.labels) {
      for (const lb of el.labels) labels.push(lb.innerText || lb.textContent || '');
    }
    const wrapLabel = el.closest('label');
    if (wrapLabel) labels.push(wrapLabel.innerText || wrapLabel.textContent || '');
    const lbBy = el.getAttribute('aria-labelledby');
    if (lbBy) {
      const refText = lbBy.split(/\\s+/).map(id => {
        const ref = document.getElementById(id);
        return ref ? (ref.innerText || ref.textContent || '') : '';
      }).join(' ');
      if (refText.trim()) labels.push(refText);
    }
    const title = el.getAttribute('title');
    if (title) labels.push(title);
    const curVal = (tag === 'input' || tag === 'textarea') ? (el.value || '') : (el.innerText || '');
    if (curVal) labels.push(curVal);
    let matched = false;
    for (const rawTxt of labels) {
      const t = norm(rawTxt);
      if (t && t.length <= 400 && t.includes(qn)) { matched = true; break; }
    }
    if (!matched) continue;
    if (idx === targetIdx) {
      el.scrollIntoView({block: 'center'});
      return true;
    }
    idx++;
  }
  return false;
}"""
JS_FLUTTER_FILL_CANDIDATES = """([q]) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const qn = norm(q);
  const raw = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('flt-semantics, flt-semantics-host input, flt-semantics-host textarea, flutter-view input, flutter-view textarea')) {
    if (seen.has(el)) continue;
    seen.add(el);
    const tag = el.tagName.toLowerCase();
    const role2 = el.getAttribute('role') || '';
    const text = norm(el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.value || el.textContent || '');
    if (!text || !text.includes(qn)) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const isBox = role2 === 'textbox' || role2 === 'searchbox' || tag === 'input' || tag === 'textarea';
    raw.push({
      el, text: text.slice(0, 100), role: role2, tap: isBox, tag,
      tappable: isBox || el.hasAttribute('flt-tappable'),
      x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height,
      vw: window.innerWidth, vh: window.innerHeight
    });
  }
  const keptBox = new Set();
  for (let i = 0; i < raw.length; i++) {
    if (!raw[i].tap) continue;
    const hasInnerBox = raw.some((other, j) => j !== i && other.tap && raw[i].el.contains(other.el));
    if (!hasInnerBox) keptBox.add(i);
  }
  return raw.map((item, idx) => {
    let leaf = false;
    if (item.tap) {
      leaf = keptBox.has(idx);
    } else {
      const hasInner = raw.some((other, j) => j !== idx && item.el.contains(other.el));
      const inKeptBox = Array.from(keptBox).some(k => raw[k].el.contains(item.el));
      leaf = !hasInner && !inKeptBox;
    }
    return {
      idx, leaf, text: item.text, role: item.role, tap: item.tap, tag: item.tag,
      x: item.x, y: item.y, w: item.w, h: item.h, vw: item.vw, vh: item.vh
    };
  });
}"""

# 公共可交互元素探测脚本（inspect 命令与失败现场快照共用）
JS_INSPECT_FLUTTER = """() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const interactiveRoles = new Set([
    'button', 'tab', 'link', 'progressbar', 'textbox', 'searchbox',
    'checkbox', 'radio', 'switch', 'menuitem', 'option', 'combobox', 'slider'
  ]);
  const raw = [];
  const seen = new Set();
  const nodes = document.querySelectorAll(
    'flt-semantics, flt-semantics-host input, flt-semantics-host textarea, flutter-view input, flutter-view textarea'
  );
  for (const el of nodes) {
    if (seen.has(el)) continue;
    seen.add(el);
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const aria = norm(el.getAttribute('aria-label') || '');
    const placeholder = norm(el.getAttribute('placeholder') || '');
    const rawVal = (tag === 'input' || tag === 'textarea') ? norm(el.value || '') : '';
    const textContent = norm(el.textContent || '');
    const text = norm(aria || placeholder || rawVal || textContent);
    if (!text) continue;
    const editable = role === 'textbox' || role === 'searchbox' || tag === 'input' || tag === 'textarea';
    const tappable = el.hasAttribute('flt-tappable') || editable || interactiveRoles.has(role);
    if (!tappable) continue;
    const cx = r.x + r.width / 2;
    const cy = r.y + r.height / 2;
    raw.push({
      el,
      text: text.slice(0, 120),
      role,
      tag,
      tappable: true,
      editable,
      placeholder: placeholder.slice(0, 80),
      aria_label: aria.slice(0, 120),
      in_viewport: cx >= 0 && cx <= window.innerWidth && cy >= 0 && cy <= window.innerHeight,
      x: Math.round(cx),
      y: Math.round(cy),
    });
  }
  const kept = [];
  for (let i = 0; i < raw.length; i++) {
    const item = raw[i];
    const wrapsChild = raw.some((other, j) => j !== i && item.el.contains(other.el));
    if (wrapsChild && !item.editable) continue;
    kept.push({
      text: item.text,
      role: item.role,
      tag: item.tag,
      tappable: item.tappable,
      editable: item.editable,
      placeholder: item.placeholder,
      aria_label: item.aria_label,
      in_viewport: item.in_viewport,
      x: item.x,
      y: item.y,
    });
  }
  return kept;
}"""

JS_INSPECT_HTML = """() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const badTypes = new Set(['hidden', 'image']);
  const editSkipTypes = new Set(['hidden', 'submit', 'button', 'reset', 'checkbox', 'radio', 'file', 'image']);
  const selector = 'button, a, input, textarea, select, summary, [role], [contenteditable="true"], [onclick], [tabindex]';
  const raw = [];
  for (const el of document.querySelectorAll(selector)) {
    const tag = el.tagName.toLowerCase();
    const inputType = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    if (tag === 'input' && badTypes.has(inputType)) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;

    const role = el.getAttribute('role') || '';
    const editable = (
      (tag === 'input' && !editSkipTypes.has(inputType)) ||
      tag === 'textarea' ||
      el.getAttribute('contenteditable') === 'true' ||
      role === 'textbox' || role === 'searchbox' || role === 'combobox'
    );
    const aria = norm(el.getAttribute('aria-label') || '');
    const placeholder = norm(el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || '');
    let labelText = '';
    if (el.labels && el.labels.length) {
      labelText = norm(Array.from(el.labels).map(lb => lb.innerText || lb.textContent || '').join(' '));
    } else {
      const wrapLabel = el.closest('label');
      if (wrapLabel) labelText = norm(wrapLabel.innerText || wrapLabel.textContent || '');
    }
    const inner = norm(el.innerText || '');
    const val = (tag === 'input' || tag === 'textarea') ? norm(el.value || '') : '';
    const title = norm(el.getAttribute('title') || '');
    const text = editable
      ? norm(aria || placeholder || labelText || title || val || el.getAttribute('name') || '')
      : norm(aria || inner || val || placeholder || title);
    if (!text || text.length > 300) continue;

    const cx = r.x + r.width / 2;
    const cy = r.y + r.height / 2;
    raw.push({
      el,
      text: text.slice(0, 120),
      role,
      tag,
      tappable: true,
      editable,
      placeholder: placeholder.slice(0, 80),
      aria_label: aria.slice(0, 120),
      in_viewport: cx >= 0 && cx <= window.innerWidth && cy >= 0 && cy <= window.innerHeight,
      x: Math.round(cx),
      y: Math.round(cy),
    });
  }
  const kept = [];
  for (let i = 0; i < raw.length; i++) {
    const item = raw[i];
    const wrapsChild = raw.some((other, j) => j !== i && item.el.contains(other.el));
    if (wrapsChild) continue;
    kept.push({
      text: item.text,
      role: item.role,
      tag: item.tag,
      tappable: item.tappable,
      editable: item.editable,
      placeholder: item.placeholder,
      aria_label: item.aria_label,
      in_viewport: item.in_viewport,
      x: item.x,
      y: item.y,
    });
  }
  return kept;
}"""


def annotate_nth(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按页面阅读顺序排序，并为同名元素标注 nth（从 1 开始）与 same_text_count。"""
    ordered = sorted(elements, key=lambda e: (round(e.get("y", 0) / 8), round(e.get("x", 0))))
    totals = Counter(normalize_text(e.get("text", "")) for e in ordered)
    seen_counts: Counter[str] = Counter()
    result: list[dict[str, Any]] = []
    for e in ordered:
        key = normalize_text(e.get("text", ""))
        seen_counts[key] += 1
        item = dict(e)
        item["nth"] = seen_counts[key]
        item["same_text_count"] = totals[key]
        result.append(item)
    return result


def collect_interactive_elements(
    page: Page,
    mode: str | None,
    *,
    limit: int | None = None,
    prioritize_viewport: bool = False,
) -> list[dict[str, Any]]:
    """提取当前页面可交互元素（inspect 与失败现场快照共用）。"""
    js = JS_INSPECT_FLUTTER if mode == "flutter" else JS_INSPECT_HTML
    try:
        raw = page.evaluate(js) or []
    except Exception:
        return []
    elements = annotate_nth(raw)
    if prioritize_viewport:
        elements = [e for e in elements if e.get("in_viewport")] + [
            e for e in elements if not e.get("in_viewport")
        ]
    if limit is not None and limit >= 0:
        elements = elements[:limit]
    return elements


def _in_viewport(cand: dict) -> bool:
    vw, vh = cand.get("vw", 0), cand.get("vh", 0)
    return 0 <= cand["x"] <= vw and 0 <= cand["y"] <= vh


def _select_candidate(cands: list[dict], q: str, nth: int | None = None) -> tuple[dict | None, int]:
    """返回 (选中的候选, 候选总数)。未传 nth 时保持 v0.1 最优匹配规则；传 nth 时按阅读顺序取第 nth 个。"""
    valid = [c for c in cands if c.get("w", 0) > 0 and c.get("h", 0) > 0]
    if not valid:
        return None, 0

    qn = normalize_text(q)
    if nth is None:
        best = None
        best_score = None
        for c in valid:
            exact = 0 if normalize_text(c.get("text", "")) == qn else 1
            inter = 0 if c.get("tap") else 1
            score = (exact, inter, c["w"] * c["h"])
            if best_score is None or score < best_score:
                best, best_score = c, score
        return best, len(valid)

    pool = [c for c in valid if c.get("leaf", True)] or valid
    pool.sort(key=lambda c: (round(c["y"] / 8), round(c["x"])))
    exact_pool = [c for c in pool if normalize_text(c.get("text", "")) == qn]
    if len(exact_pool) >= nth:
        return exact_pool[nth - 1], len(exact_pool)
    if len(pool) >= nth:
        return pool[nth - 1], len(pool)
    return None, len(pool)


class CheckSession:
    """跑一条验收点：独立浏览器上下文（干净的本机数据），逐步执行并留证。"""

    def __init__(self, browser: Browser, cfg: BrowserConfig, base_url: str,
                 run_dir: Path, debug_log: bool = False,
                 project_dir: Path | None = None):
        self.browser = browser
        self.cfg = cfg
        self.base_url = base_url
        self.run_dir = run_dir
        self.project_dir = project_dir
        self.mode: str | None = None  # 'flutter' | 'html'
        self.debug_log = debug_log

    # ---- 证据：截图 ----
    def _snap(self, page: Page, result: CheckResult, label: str, step_index: int | None) -> str:
        safe_id = _sanitize_filename_part(result.id)
        safe_label = _sanitize_filename_part(label)
        name = f"{len(result.shots) + 1:02d}-{safe_id}-{safe_label}.jpg"
        rel = f"shots/{name}"
        path = self.run_dir / rel
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(path), type="jpeg", quality=72)
        except Exception:
            return ""
        result.shots.append(Shot(name=name, label=label, path=rel, step_index=step_index))
        return rel

    # ---- 打开页面并进入可验收状态 ----
    def _prepare(self, page: Page, url: str) -> str:
        try:
            page.goto(url, wait_until="load", timeout=45000)
        except PlaywrightError as e:
            raise StepFailure(f"打不开页面 {url}：{str(e).splitlines()[0]}") from e

        is_flutter = False
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                is_flutter = bool(page.evaluate(JS_DETECT_FLUTTER))
            except PlaywrightError:
                is_flutter = False
            if is_flutter:
                break
            try:
                plain_ready = page.evaluate(
                    "() => document.readyState === 'complete' && (document.body.innerText || '').trim().length > 0"
                )
            except PlaywrightError:
                plain_ready = False
            if plain_ready:
                break
            time.sleep(0.2)

        if not is_flutter:
            self.mode = "html"
            return "html"

        self.mode = "flutter"
        # 反复尝试点击 Flutter 的「开启无障碍语义树」占位按钮，直到语义树里有内容（同时检查 innerText 与 aria-label）
        deadline = time.time() + max(3.0, self.cfg.flutter_ready_timeout)
        last_err = ""
        first_text = ""
        while time.time() < deadline:
            try:
                sem_text = (page.evaluate(JS_FLUTTER_TEXT) or "").strip()
                if sem_text:
                    first_text = sem_text
                    break
                page.evaluate(JS_ENABLE_SEMANTICS)
            except PlaywrightError as e:
                last_err = str(e).splitlines()[0]
            time.sleep(0.25)

        if first_text:
            # 语义树刚出现时可能只有导航壳（纯 aria-label）而主内容仍在首屏异步加载；
            # 短暂等待两次采样稳定（上限约 1 秒），避免过早点击导致首屏竞态。
            prev = first_text
            for _ in range(4):
                if time.time() >= deadline:
                    break
                time.sleep(0.25)
                try:
                    cur = (page.evaluate(JS_FLUTTER_TEXT) or "").strip()
                except PlaywrightError:
                    break
                if cur and cur == prev:
                    break
                if cur:
                    prev = cur
            return "flutter"

        raise StepFailure(
            "页面是 Flutter Web，但等了 "
            f"{self.cfg.flutter_ready_timeout:.0f} 秒语义树仍没有内容：应用可能还没渲染出来，"
            "或构建产物不是完整的 Flutter Web",
            hint="可调大 browser.flutter_ready_timeout；用浏览器手动打开同一地址确认首屏能出来",
            actual=(last_err or None),
        )

    # ---- 读页面文字 ----
    def _page_text(self, page: Page) -> str:
        try:
            if self.mode == "flutter":
                t = page.evaluate(JS_FLUTTER_TEXT)
            else:
                t = page.evaluate("() => document.body ? (document.body.innerText || '') : ''")
        except PlaywrightError:
            t = ""
        return t or ""

    # ---- 自动滚动到可见区域 ----
    def _ensure_visible(
        self,
        page: Page,
        cand: dict,
        text: str,
        nth: int | None,
        js_find: str,
        js_find_args: list[Any],
        html_scroll_js: str | None = None,
        html_scroll_args_fn=None,
    ) -> tuple[dict, bool]:
        if _in_viewport(cand):
            return cand, False

        if self.mode != "flutter":
            if html_scroll_js and html_scroll_args_fn:
                target_idx = cand.get("idx")
                page.evaluate(html_scroll_js, html_scroll_args_fn(cand))
                page.wait_for_timeout(150)
                cands = page.evaluate(js_find, js_find_args)
                cand2 = next((c for c in cands if c.get("idx") == target_idx), None)
                if cand2 is None:
                    cand2, _ = _select_candidate(cands, text, nth)
                if cand2 and _in_viewport(cand2):
                    return cand2, True
                if cand2:
                    cand = cand2
            vw, vh = cand.get("vw", 0), cand.get("vh", 0)
            raise StepFailure(
                f"找到匹配的元素「{cand.get('text', '')[:30]}」，尝试滚动后仍在视口外"
                f"（中心 {cand['x']:.0f},{cand['y']:.0f}，视口 {vw}×{vh}）",
                expected=text,
                actual=excerpt(self._page_text(page)),
            )

        # Flutter Web：分步鼠标滚轮滚动后再重新定位
        vw = cand.get("vw", self.cfg.width) or self.cfg.width
        vh = cand.get("vh", self.cfg.height) or self.cfg.height
        page.mouse.move(vw / 2, vh / 2)
        for _ in range(10):
            dx, dy = 0, 0
            if cand["y"] > vh:
                dy = min(max(240, int(vh * 0.45)), int(cand["y"] - vh / 2))
            elif cand["y"] < 0:
                dy = -min(max(240, int(vh * 0.45)), int(vh / 2 - cand["y"]))
            if cand["x"] > vw:
                dx = min(max(200, int(vw * 0.45)), int(cand["x"] - vw / 2))
            elif cand["x"] < 0:
                dx = -min(max(200, int(vw * 0.45)), int(vw / 2 - cand["x"]))
            prev_pos = (round(cand["x"]), round(cand["y"]))
            page.mouse.wheel(dx, dy)
            page.wait_for_timeout(200)
            cands = page.evaluate(js_find, js_find_args)
            cand2, _ = _select_candidate(cands, text, nth)
            if not cand2:
                break
            cand = cand2
            if _in_viewport(cand):
                return cand, True
            if (round(cand["x"]), round(cand["y"])) == prev_pos:
                break

        raise StepFailure(
            f"找到匹配的元素「{cand.get('text', '')[:30]}」，在 Flutter Web 中分步滚轮滚动后仍不在视口内"
            f"（中心 {cand['x']:.0f},{cand['y']:.0f}，视口 {vw}×{vh}）",
            expected=text,
            actual=excerpt(self._page_text(page)),
        )

    # ---- 点击 ----
    def _click(self, page: Page, text: str, role: str | None, nth: int | None = None) -> dict:
        js = JS_FLUTTER_CANDIDATES if self.mode == "flutter" else JS_HTML_CANDIDATES
        js_args = [text, role]
        deadline = time.time() + self.cfg.action_timeout
        last_count = 0
        while True:
            cands = page.evaluate(js, js_args)
            cand, count = _select_candidate(cands, text, nth)
            last_count = count
            if cand:
                cand, scrolled = self._ensure_visible(
                    page,
                    cand,
                    text,
                    nth,
                    js,
                    js_args,
                    html_scroll_js=JS_HTML_SCROLL_CANDIDATE,
                    html_scroll_args_fn=lambda c: [text, role, c["idx"]],
                )
                page.mouse.click(cand["x"], cand["y"])
                page.wait_for_timeout(self.cfg.step_delay_ms)
                role_txt = cand.get("role") or ("button" if self.mode == "flutter" else cand.get("tag", ""))
                scroll_tip = "（已自动滚动）" if scrolled else ""
                return {"detail": f"命中 {role_txt or '元素'}，点击 ({cand['x']:.0f},{cand['y']:.0f}){scroll_tip}"}
            if time.time() > deadline:
                role_txt = f"（role={role}）" if role else ""
                if nth is not None and last_count > 0:
                    raise StepFailure(
                        f"页面里只找到 {last_count} 个匹配的「{text}」{role_txt}，不足以点击第 {nth} 个"
                        f"（等了 {self.cfg.action_timeout:.0f} 秒）",
                        expected=f"至少 {nth} 个「{text}」",
                        actual=excerpt(self._page_text(page)),
                    )
                raise StepFailure(
                    f"在页面里找不到可点击的「{text}」{role_txt}（等了 {self.cfg.action_timeout:.0f} 秒）",
                    expected=text,
                    actual=excerpt(self._page_text(page)),
                )
            time.sleep(0.15)

    # ---- 填充输入 ----
    def _fill(self, page: Page, text: str, value: str, clear: bool = True, nth: int | None = None) -> dict:
        js = JS_FLUTTER_FILL_CANDIDATES if self.mode == "flutter" else JS_HTML_FILL_CANDIDATES
        js_args = [text]
        deadline = time.time() + self.cfg.action_timeout
        last_count = 0
        while True:
            cands = page.evaluate(js, js_args)
            cand, count = _select_candidate(cands, text, nth)
            last_count = count
            if cand:
                cand, scrolled = self._ensure_visible(
                    page,
                    cand,
                    text,
                    nth,
                    js,
                    js_args,
                    html_scroll_js=JS_HTML_SCROLL_FILL,
                    html_scroll_args_fn=lambda c: [text, c["idx"]],
                )
                page.mouse.click(cand["x"], cand["y"])
                page.wait_for_timeout(150 if self.mode == "flutter" else 80)
                if clear:
                    select_all = "Meta+a" if sys.platform == "darwin" else "Control+a"
                    page.keyboard.press(select_all)
                    page.keyboard.press("Backspace")
                else:
                    page.keyboard.press("End")
                if value:
                    page.keyboard.type(value)
                page.wait_for_timeout(self.cfg.step_delay_ms)
                scroll_tip = "（已自动滚动）" if scrolled else ""
                mode_tip = "清空后输入" if clear else "追加输入"
                return {"detail": f"命中输入框 ({cand['x']:.0f},{cand['y']:.0f})，{mode_tip} {len(value)} 字{scroll_tip}"}
            if time.time() > deadline:
                if nth is not None and last_count > 0:
                    raise StepFailure(
                        f"页面里只找到 {last_count} 个匹配的输入框「{text}」，不足以定位第 {nth} 个"
                        f"（等了 {self.cfg.action_timeout:.0f} 秒）",
                        expected=f"至少 {nth} 个输入框「{text}」",
                        actual=excerpt(self._page_text(page)),
                    )
                raise StepFailure(
                    f"在页面里找不到输入框「{text}」（等了 {self.cfg.action_timeout:.0f} 秒）",
                    expected=text,
                    actual=excerpt(self._page_text(page)),
                )
            time.sleep(0.15)

    # ---- 断言文字出现 ----
    def _expect_text(self, page: Page, expected: str, timeout: float) -> None:
        deadline = time.time() + max(0.2, timeout)
        last = ""
        while True:
            last = self._page_text(page)
            if text_matches(last, expected):
                return
            if time.time() > deadline:
                raise StepFailure(
                    f"页面上没找到「{expected}」（等了 {timeout:.0f} 秒）",
                    expected=expected, actual=excerpt(last),
                )
            time.sleep(0.15)

    # ---- 断言文字持续不出现 ----
    def _expect_absent(self, page: Page, expected: str, timeout: float, for_ms: float = 1500.0) -> int:
        window_s = min(max(0.0, for_ms / 1000.0), max(0.0, timeout))
        deadline = time.time() + window_s
        while True:
            last = self._page_text(page)
            if text_matches(last, expected):
                raise StepFailure(
                    f"页面上不应该出现「{expected}」，但它出现了",
                    expected=f"不出现：{expected}", actual=excerpt(last),
                )
            remaining = deadline - time.time()
            if remaining <= 0:
                return int(round(window_s * 1000))
            time.sleep(min(0.1, remaining))

    # ---- 断言当前 URL ----
    def _expect_url(
        self,
        page: Page,
        contains: str | None,
        equals: str | None,
        timeout: float,
    ) -> str:
        deadline = time.time() + max(0.0, timeout)
        cur = ""
        while True:
            cur = page.url or ""
            ok_contains = (contains in cur) if contains else True
            ok_equals = (cur == equals) if equals else True
            if ok_contains and ok_equals:
                return cur
            if time.time() >= deadline:
                exp_parts: list[str] = []
                if equals:
                    exp_parts.append(f"等于 {equals}")
                if contains:
                    exp_parts.append(f"包含 {contains}")
                exp_desc = " 且 ".join(exp_parts)
                raise StepFailure(
                    f"页面 URL 不符合期望（等了 {timeout:.1f} 秒）：期望{exp_desc}，当前为 {cur}",
                    expected=exp_desc,
                    actual=cur,
                )
            time.sleep(0.1)

    # ---- 上传文件 ----
    def _upload(
        self,
        page: Page,
        file_str: str,
        selector: str = 'input[type="file"]',
        nth: int | None = None,
        timeout: float | None = None,
    ) -> dict:
        fp = Path(file_str).expanduser()
        if not fp.is_absolute() and self.project_dir is not None:
            fp = (self.project_dir / fp).resolve()
        else:
            fp = fp.resolve()
        if not fp.is_file():
            raise StepFailure(f"找不到要上传的文件：{fp}", expected=str(fp))

        idx_zero = (nth or 1) - 1
        wait_s = self.cfg.action_timeout if timeout is None else max(0.2, timeout)
        deadline = time.time() + wait_s
        locator = page.locator(selector)
        last_count = 0
        while True:
            try:
                last_count = locator.count()
            except PlaywrightError:
                last_count = 0
            if last_count > idx_zero:
                break
            if time.time() >= deadline:
                raise StepFailure(
                    f"页面上找不到第 {idx_zero + 1} 个文件上传控件（selector={selector}，当前找到 {last_count} 个）",
                    expected=selector,
                    actual=excerpt(self._page_text(page)),
                )
            time.sleep(0.15)

        locator.nth(idx_zero).set_input_files(str(fp), timeout=int(max(1.0, wait_s) * 1000))
        page.wait_for_timeout(self.cfg.step_delay_ms)
        return {"detail": f"已上传 {fp.name}"}

    def _collect_failure_elements(self, page: Page, limit: int = 25) -> list[dict[str, Any]]:
        elems = collect_interactive_elements(
            page, self.mode, limit=limit, prioritize_viewport=True
        )
        return [
            {
                "text": e.get("text", ""),
                "role": e.get("role", ""),
                "tag": e.get("tag", ""),
                "editable": bool(e.get("editable", False)),
                "in_viewport": bool(e.get("in_viewport", False)),
                "nth": int(e.get("nth", 1)),
                "same_text_count": int(e.get("same_text_count", 1)),
            }
            for e in elems
        ]

    # ---- 跑一条验收点 ----
    def run(
        self,
        check: Check,
        storage_state: str | Path | None = None,
        save_storage_state: str | Path | None = None,
    ) -> CheckResult:
        cfg = self.cfg
        result = CheckResult(id=check.id, title=check.title)
        t_check = time.time()
        ctx_kwargs: dict[str, Any] = {
            "viewport": {"width": cfg.width, "height": cfg.height},
            "locale": cfg.locale,
            "device_scale_factor": 1,
            "ignore_https_errors": True,
        }
        if storage_state is not None:
            ctx_kwargs["storage_state"] = str(storage_state)
        ctx = self.browser.new_context(**ctx_kwargs)
        page = ctx.new_page()
        page.set_default_timeout(10000)
        closing = False

        def on_console(msg):
            if closing:
                return
            try:
                if msg.type == "error":
                    t = (msg.text or "").strip()
                    if t and t not in result.console_errors and len(result.console_errors) < 20:
                        result.console_errors.append(t[:300])
            except Exception:
                pass

        def on_pageerror(err):
            if closing:
                return
            t = ("pageerror: " + str(err)).strip()
            if t not in result.console_errors and len(result.console_errors) < 20:
                result.console_errors.append(t[:300])

        def on_response(resp):
            if closing:
                return
            try:
                status = resp.status
                if status >= 400:
                    entry = f"{resp.request.method} {status} {resp.url}"[:300]
                    if entry not in result.network_errors and len(result.network_errors) < 30:
                        result.network_errors.append(entry)
            except Exception:
                pass

        def on_requestfailed(req):
            if closing:
                return
            try:
                failure = req.failure
                if isinstance(failure, dict):
                    reason = failure.get("errorText") or "failed"
                else:
                    reason = str(failure) if failure else "failed"
                entry = f"{req.method} FAILED ({reason}) {req.url}"[:300]
                if entry not in result.network_errors and len(result.network_errors) < 30:
                    result.network_errors.append(entry)
            except Exception:
                pass

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        page.on("requestfailed", on_requestfailed)

        try:
            for idx, step in enumerate(check.steps, start=1):
                action = step.get("action")
                desc = describe_step(step, self.base_url)
                rec = StepRecord(index=idx, action=action, desc=desc)
                t0 = time.time()
                try:
                    if action == "goto":
                        target = step.get("url") or self.base_url
                        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", target):
                            target = urljoin(self.base_url, target)
                        self.mode = self._prepare(page, target)
                        rec.detail = (
                            "Flutter 模式，已开启语义树" if self.mode == "flutter" else "普通网页模式"
                        )
                    elif action == "click":
                        info = self._click(
                            page,
                            str(step["text"]),
                            step.get("role"),
                            nth=step.get("nth"),
                        )
                        rec.detail = info["detail"]
                    elif action == "click_at":
                        page.mouse.click(float(step["x"]), float(step["y"]))
                        page.wait_for_timeout(cfg.step_delay_ms)
                        rec.detail = f"已点击 ({step['x']}, {step['y']})"
                    elif action == "fill":
                        clear = True if step.get("clear") is None else bool(step["clear"])
                        info = self._fill(
                            page,
                            str(step["text"]),
                            str(step["value"]),
                            clear=clear,
                            nth=step.get("nth"),
                        )
                        rec.detail = info["detail"]
                    elif action == "press":
                        key = str(step["key"])
                        page.keyboard.press(key)
                        page.wait_for_timeout(cfg.step_delay_ms)
                        rec.detail = f"已按下 {key}"
                    elif action == "expect_text":
                        timeout = (
                            float(step["timeout"])
                            if step.get("timeout") is not None
                            else cfg.action_timeout
                        )
                        self._expect_text(page, str(step["text"]), timeout)
                        rec.detail = "已出现"
                    elif action == "expect_absent":
                        timeout = (
                            float(step["timeout"])
                            if step.get("timeout") is not None
                            else cfg.action_timeout
                        )
                        for_ms = float(step["for_ms"]) if step.get("for_ms") is not None else 1500.0
                        checked_ms = self._expect_absent(page, str(step["text"]), timeout, for_ms)
                        rec.detail = f"持续 {checked_ms}ms 确认未出现"
                    elif action == "expect_url":
                        timeout = (
                            float(step["timeout"])
                            if step.get("timeout") is not None
                            else cfg.action_timeout
                        )
                        matched_url = self._expect_url(
                            page,
                            str(step["contains"]) if step.get("contains") is not None else None,
                            str(step["equals"]) if step.get("equals") is not None else None,
                            timeout,
                        )
                        rec.detail = f"已匹配：{matched_url}"
                    elif action == "upload":
                        timeout = (
                            float(step["timeout"])
                            if step.get("timeout") is not None
                            else None
                        )
                        info = self._upload(
                            page,
                            str(step["file"]),
                            selector=str(step.get("selector") or 'input[type="file"]'),
                            nth=step.get("nth"),
                            timeout=timeout,
                        )
                        rec.detail = info["detail"]
                    elif action == "wait":
                        ms = int(step.get("ms") or 0)
                        page.wait_for_timeout(ms)
                        rec.detail = f"已等待 {ms} 毫秒"
                    elif action == "screenshot":
                        label = str(step.get("name") or "步骤截图")
                        rec.shot = self._snap(page, result, label, idx)
                        rec.detail = "已截图" if rec.shot else "截图失败"
                    else:  # 配置阶段已拦，兜底
                        raise StepFailure(f"不支持的 action：{action}")
                    rec.status = "passed"
                    rec.duration_ms = int((time.time() - t0) * 1000)
                    result.steps.append(rec)
                except StepFailure as sf:
                    rec.status = "failed"
                    rec.detail = sf.message
                    rec.duration_ms = int((time.time() - t0) * 1000)
                    rec.shot = self._snap(page, result, f"失败-step{idx}", idx)
                    result.steps.append(rec)
                    result.status = "failed"
                    result.failure = {
                        "step_index": idx, "action": action, "desc": desc,
                        "message": sf.message, "expected": sf.expected,
                        "actual": sf.actual, "hint": sf.hint,
                        "shot": rec.shot,
                        "interactive_elements": self._collect_failure_elements(page, limit=25),
                    }
                    break
                except PlaywrightError as pe:
                    msg = f"浏览器执行出错：{str(pe).splitlines()[0] if str(pe) else type(pe).__name__}"
                    rec.status = "failed"
                    rec.detail = msg
                    rec.duration_ms = int((time.time() - t0) * 1000)
                    rec.shot = self._snap(page, result, f"失败-step{idx}", idx)
                    result.steps.append(rec)
                    result.status = "failed"
                    result.failure = {
                        "step_index": idx, "action": action, "desc": desc,
                        "message": msg, "expected": None,
                        "actual": excerpt(self._page_text(page)),
                        "hint": None, "shot": rec.shot,
                        "interactive_elements": self._collect_failure_elements(page, limit=25),
                    }
                    break

            if result.status == "passed":
                if save_storage_state is not None:
                    out_state = Path(save_storage_state)
                    out_state.parent.mkdir(parents=True, exist_ok=True)
                    ctx.storage_state(path=str(out_state))
                shot = self._snap(page, result, "通过", None)
                result.final_shot = shot
        finally:
            closing = True
            try:
                ctx.close()
            except Exception:
                pass
            result.duration_ms = int((time.time() - t_check) * 1000)
        return result
