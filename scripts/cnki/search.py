"""cnki.search - 知网搜索（含双引擎高级/专业检索）、前置筛选、AJAX 同步翻页与结果解析"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    CNKI_ADV_SEARCH_URL,
    CNKI_SEARCH_URL,
    CNKI_SIDEBAR_CORES,
    HAS_SELENIUM,
    REQUEST_INTERVAL,
    _log,
)
from .driver import (
    _create_driver,
    _detect_browser,
    _detect_cnki_login_wall,
    _handle_captcha,
    _hide_browser,
    _load_cookies,
    _navigate_within_cnki,
    _prepare_cnki_session,
    _release_driver,
    _safe_get,
    _save_cookies,
    check_cnki_access,
)
from .query import (
    CnkiCondition,
    CnkiQueryError,
    _pro_value,
    build_legacy_conditions,
    canonical_match,
    compile_conditions_to_expression,
    has_same_field_operators,
    normalize_value,
    parse_condition,
    validate_conditions,
    validate_professional_expression,
    validate_value_syntax,
)
from .selectors import CNKI_SELECTORS, save_adv_dom_diagnosis

if HAS_SELENIUM:
    from selenium.common.exceptions import (
        ElementClickInterceptedException,
        NoSuchElementException,
        StaleElementReferenceException,
        TimeoutException,
    )
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait


# ── 字段映射与专业检索式编译器 ──────────────────────────────────────────

_ADV_FIELD_MAP: Dict[str, str] = {
    "主题": "SU",
    "篇关摘": "TKA",
    "篇名": "TI",
    "题名": "TI",
    "关键词": "KY",
    "摘要": "AB",
    "全文": "FT",
    "作者": "AU",
    "第一作者": "FI",
    "第一责任人": "FI",
    "通讯作者": "RP",
    "机构": "AF",
    "单位": "AF",
    "作者单位": "AF",
    "来源": "LY",
    "期刊": "LY",
    "文献来源": "LY",
    "期刊名称": "LY",
    "基金": "FU",
    "基金资助": "FU",
    "小标题": "CO",
    "参考文献": "RF",
    "分类号": "CLC",
    "DOI": "DOI",
}

_VALID_FIELD_CODES = {
    "SU", "TKA", "TI", "KY", "AB", "FT",
    "AU", "FI", "RP", "AF", "LY", "JN", "FU", "CO", "RF", "CLC", "DOI",
}

# 新版 KNS8S #gradetxt 下拉菜单文本候选（用于多行表单兜底）
_CODE_TO_LABELS: Dict[str, Tuple[str, ...]] = {
    "SU": ("主题",),
    "TKA": ("篇关摘",),
    "TI": ("篇名", "题名"),
    "KY": ("关键词",),
    "AB": ("摘要",),
    "FT": ("全文",),
    "AU": ("作者",),
    "FI": ("第一作者", "第一责任人"),
    "RP": ("通讯作者",),
    "AF": ("作者单位", "机构", "单位"),
    "LY": ("文献来源", "期刊名称", "来源"),
    "JN": ("文献来源", "期刊名称", "来源"),
    "FU": ("基金", "基金资助"),
    "CO": ("小标题",),
    "RF": ("参考文献",),
    "CLC": ("分类号",),
    "DOI": ("DOI",),
}


def resolve_cnki_field_code(field: Optional[str]) -> str:
    """将中文检索字段名或代码统一解析为 KNS8S 标准字段代码。"""
    if not field:
        return "SU"
    cleaned = field.strip()
    if cleaned in _ADV_FIELD_MAP:
        return _ADV_FIELD_MAP[cleaned]
    upper = cleaned.upper()
    if upper in _VALID_FIELD_CODES:
        return upper
    raise ValueError(
        f"不支持的知网检索字段 '{field}'；可选: 主题/篇关摘/篇名/关键词/摘要/全文/作者/第一作者/机构/来源/基金/DOI"
    )


def _clean_cnki_value(val: str, *, strip_book_marks: bool = False) -> Tuple[str, bool]:
    """清理检索词中的危险单引号与书名号，返回 (cleaned_value, had_book_marks)。"""
    raw = (val or "").strip()
    had_book = raw.startswith("《") and raw.endswith("》") and len(raw) > 2
    if strip_book_marks:
        raw = raw.strip("《》〈〉").strip()
    # 剔除英文单引号，防止破坏 KNS8S 专业检索字符串字面量
    cleaned = raw.replace("'", " ").replace("\r", " ").replace("\n", " ").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned, had_book


def _normalize_raw_expression(expr: str) -> str:
    """规范化用户/Agent 传入的专业检索式（如将兼容写法 `AF%='...'` 转为知网 KNS8S 标准 `AF % '...'`）。"""
    s = (expr or "").strip()
    # KNS8S 专业检索模糊算符为 `%`（如 `AF % '清华大学'`），兼容转换误写的 `%=`
    s = re.sub(r"\b([A-Za-z]{2,4})\s*%=\s*'", r"\1 % '", s)
    return s


def _validate_raw_expression(expr: str) -> Optional[str]:
    """校验用户/Agent 传入的专业检索式基本语法合法性；合法返回 None，非法返回错误说明。"""
    s = (expr or "").strip()
    if not s:
        return "专业检索表达式为空"
    depth = 0
    in_quote = False
    for ch in s:
        if ch == "'":
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return "检索式括号不匹配（右括号多余）"
    if in_quote:
        return "检索式单引号未闭合（知网专业检索值须使用成对英文单引号，如 SU='乡村振兴'）"
    if depth != 0:
        return "检索式括号未闭合"
    if re.search(r"\bYE\b", s, re.IGNORECASE):
        return "知网 KNS8S 专业检索不支持 YE 年份字段，请改用 --year-from / --year-to 参数设置出版年度"
    if re.search(r"\b(?:AND|OR|NOT)\s*\(\s*'", s, re.IGNORECASE):
        return (
            "AND/OR 后缺少字段代码（例如应写为 `TKA=('词1' + '词2') AND TKA=('词3' + '词4')` "
            "或同字段内写为 `TKA=('词1' + '词2') * ('词3' + '词4')`）"
        )
    return None


def build_cnki_expression(
    keyword: Optional[str] = None,
    *,
    field: Optional[str] = None,
    author: Optional[str] = None,
    first_author: Optional[str] = None,
    affiliation: Optional[str] = None,
    journal: Optional[str] = None,
    fund: Optional[str] = None,
    expr: Optional[str] = None,
    fuzzy: bool = False,
) -> str:
    """编译标准知网 KNS8S 专业检索表达式（精确用 `=`，模糊用 `%`）。"""
    clauses: List[str] = []

    if expr and expr.strip():
        norm_expr = _normalize_raw_expression(expr)
        err = _validate_raw_expression(norm_expr)
        if err:
            raise ValueError(err)
        clauses.append(norm_expr)

    if keyword and keyword.strip():
        code = resolve_cnki_field_code(field)
        raw_kw = normalize_value(keyword)
        if has_same_field_operators(raw_kw):
            validate_value_syntax(raw_kw)
            op = "%=" if code == "SU" else ("%" if (code in ("AF", "FU") or fuzzy) else "=")
            clauses.append(f"{code} {op} {_pro_value(raw_kw)}")
        else:
            val, _ = _clean_cnki_value(keyword)
            if val:
                # 中文多关键词以空格分隔时（如 "新质生产力 高质量发展"），在主题/篇关摘/关键词/摘要/全文中拆分为 AND 组合，避免专业检索按字面带空格短语 0 命中
                has_cjk_kw = any("\u4e00" <= ch <= "\u9fff" for ch in val)
                terms = (
                    [t for t in re.split(r"[\s\u3000]+", val) if t]
                    if (has_cjk_kw and code in ("SU", "TKA", "KY", "AB", "FT") and re.search(r"[\s\u3000]", val))
                    else [val]
                )
                for term in terms:
                    if code in ("AU", "FI", "RP", "DOI"):
                        clauses.append(f"{code}='{term}'")
                    elif code in ("AF", "FU") or fuzzy:
                        clauses.append(f"{code} % '{term}'")
                    else:
                        clauses.append(f"{code}='{term}'")

    if author and author.strip():
        val, _ = _clean_cnki_value(author)
        if val:
            clauses.append(f"AU='{val}'")

    if first_author and first_author.strip():
        val, _ = _clean_cnki_value(first_author)
        if val:
            clauses.append(f"FI='{val}'")

    if affiliation and affiliation.strip():
        val, _ = _clean_cnki_value(affiliation)
        if val:
            # 单位字段含院系后缀（如“清华大学公共管理学院”），使用 `%` 模糊包含防止漏检
            clauses.append(f"AF % '{val}'")

    if journal and journal.strip():
        val, had_book = _clean_cnki_value(journal, strip_book_marks=True)
        if val:
            if had_book and not fuzzy:
                clauses.append(f"LY='{val}'")
            else:
                clauses.append(f"LY % '{val}'")

    if fund and fund.strip():
        val, _ = _clean_cnki_value(fund)
        if val:
            clauses.append(f"FU % '{val}'")

    if not clauses:
        return ""
    if len(clauses) == 1:
        return clauses[0]
    wrapped = [f"({c})" if (" AND " in c.upper() or " OR " in c.upper() or "+" in c) else c for c in clauses]
    return " AND ".join(wrapped)


def _build_structured_conditions(
    keyword: Optional[str] = None,
    *,
    field: Optional[str] = None,
    author: Optional[str] = None,
    first_author: Optional[str] = None,
    affiliation: Optional[str] = None,
    journal: Optional[str] = None,
    fund: Optional[str] = None,
    fuzzy: bool = False,
) -> List[Tuple[str, str, bool]]:
    """生成用于多行高级检索表单兜底的 (field_code, cleaned_value, is_fuzzy) 列表。"""
    conds: List[Tuple[str, str, bool]] = []
    if keyword and keyword.strip():
        code = resolve_cnki_field_code(field)
        raw_kw = normalize_value(keyword)
        if has_same_field_operators(raw_kw):
            is_f = True if code in ("AF", "FU") else (False if code in ("AU", "FI", "RP", "DOI") else bool(fuzzy))
            conds.append((code, raw_kw, is_f))
        else:
            val, _ = _clean_cnki_value(keyword)
            if val:
                is_f = True if code in ("AF", "FU") else (False if code in ("AU", "FI", "RP", "DOI") else bool(fuzzy))
                has_cjk_kw = any("\u4e00" <= ch <= "\u9fff" for ch in val)
                terms = (
                    [t for t in re.split(r"[\s\u3000]+", val) if t]
                    if (has_cjk_kw and code in ("SU", "TKA", "KY", "AB", "FT") and re.search(r"[\s\u3000]", val))
                    else [val]
                )
                for term in terms:
                    conds.append((code, term, is_f))
    if author and author.strip():
        val, _ = _clean_cnki_value(author)
        if val:
            conds.append(("AU", val, False))
    if first_author and first_author.strip():
        val, _ = _clean_cnki_value(first_author)
        if val:
            conds.append(("FI", val, False))
    if affiliation and affiliation.strip():
        val, _ = _clean_cnki_value(affiliation)
        if val:
            conds.append(("AF", val, True))
    if journal and journal.strip():
        val, had_book = _clean_cnki_value(journal, strip_book_marks=True)
        if val:
            conds.append(("LY", val, not had_book or bool(fuzzy)))
    if fund and fund.strip():
        val, _ = _clean_cnki_value(fund)
        if val:
            conds.append(("FU", val, True))
    return conds


# ── 日期与客户端年份过滤 ────────────────────────────────────────────────

def _year_from_date(date_str: str) -> Optional[int]:
    try:
        return int(str(date_str)[:4])
    except (ValueError, IndexError, TypeError):
        return None


def _filter_by_year(results: list, year_from: Optional[int], year_to: Optional[int]) -> list:
    """客户端精确年份过滤兜底。"""
    if not results or (year_from is None and year_to is None):
        return results
    filtered = []
    for r in results:
        y = r.get("year") or (_year_from_date(r["date"]) if r.get("date") else None)
        if y is None:
            filtered.append(r)
            continue
        if year_from is not None and int(y) < year_from:
            continue
        if year_to is not None and int(y) > year_to:
            continue
        filtered.append(r)
    return filtered


# ── AJAX 表格状态快照与刷新同步 ─────────────────────────────────────────

def _capture_results_signature(driver) -> Tuple[Any, str]:
    """捕获当前结果表元素与状态指纹（页码标记 + 首行链接/标题），用于检测 AJAX 实际完成刷新。"""
    table_el = None
    try:
        driver.implicitly_wait(0)
        tables = driver.find_elements(By.CSS_SELECTOR, "table.result-table-list, .result-table-list, #gridTable")
        if tables:
            table_el = tables[0]
    except Exception:
        pass
    finally:
        try:
            driver.implicitly_wait(3)
        except Exception:
            pass

    sig = ""
    try:
        sig = driver.execute_script(r"""
            var mark = document.querySelector('.countPageMark, .pagerTitleCell');
            var firstLink = document.querySelector('table.result-table-list tbody tr td.name a, .result-table-list tbody tr .fz14');
            var total = document.querySelector('.pagerTitleCell em, span.pagerTitleCell');
            var mTxt = mark ? mark.textContent.trim() : '';
            var fTxt = firstLink ? ((firstLink.getAttribute('href') || '') + '|' + firstLink.textContent.trim()) : '';
            var tTxt = total ? total.textContent.trim() : '';
            return mTxt + '::' + tTxt + '::' + fTxt;
        """) or ""
    except Exception:
        pass
    return table_el, sig


def _wait_for_results_refresh(driver, prev_snapshot: Optional[Tuple[Any, str]] = None, timeout: float = 15.0) -> bool:
    """等待知网结果表完成首次加载或 AJAX 局部重绘。

    相比单纯 `presence_of_element_located`（在旧表尚未卸载时会 0.01s 假通过），
    本函数在提供 `prev_snapshot` 时会等待旧表变为 stale、或表格指纹变化、或出现无结果提示。
    """
    deadline = time.time() + timeout
    old_table, old_sig = prev_snapshot if prev_snapshot else (None, "")

    if old_table is not None or old_sig:
        changed = False
        while time.time() < deadline:
            try:
                if old_table is not None:
                    try:
                        _ = old_table.is_enabled()
                    except StaleElementReferenceException:
                        changed = True
                        break
                state = driver.execute_script(r"""
                    var loading = document.querySelector('.loading, .search-loading, .layui-layer-loading');
                    if (loading && loading.offsetParent !== null) return 'loading';
                    var empty = document.querySelector('.no-result, .empty-box, p.no-content');
                    if (empty && empty.offsetParent !== null) return 'empty';
                    var bodyTxt = (document.body && document.body.innerText) || '';
                    if (bodyTxt.indexOf('抱歉，暂无数据') >= 0 || bodyTxt.indexOf('未检索到相关记录') >= 0) return 'empty';
                    var mark = document.querySelector('.countPageMark, .pagerTitleCell');
                    var firstLink = document.querySelector('table.result-table-list tbody tr td.name a, .result-table-list tbody tr .fz14');
                    var total = document.querySelector('.pagerTitleCell em, span.pagerTitleCell');
                    var sig = (mark ? mark.textContent.trim() : '') + '::' +
                              (total ? total.textContent.trim() : '') + '::' +
                              (firstLink ? ((firstLink.getAttribute('href') || '') + '|' + firstLink.textContent.trim()) : '');
                    return 'sig:' + sig;
                """) or ""
                if state == "empty":
                    return True
                if state.startswith("sig:") and state[4:] and state[4:] != old_sig:
                    changed = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not changed:
            _log("[cnki] 等待表格 AJAX 变化超时，继续解析当前可见结果")

    # 确保最终表格或无结果节点稳定就绪
    remaining = max(1.0, deadline - time.time())
    end_wait = time.time() + remaining
    while time.time() < end_wait:
        try:
            ready = driver.execute_script(r"""
                var loading = document.querySelector('.loading, .search-loading, .layui-layer-loading');
                if (loading && loading.offsetParent !== null) return false;
                if (document.querySelector('table.result-table-list tbody tr, .result-table-list tbody tr, #gridTable tbody tr')) return true;
                var empty = document.querySelector('.no-result, .empty-box, p.no-content');
                if (empty && empty.offsetParent !== null) return true;
                var bodyTxt = (document.body && document.body.innerText) || '';
                return (bodyTxt.indexOf('抱歉，暂无数据') >= 0 || bodyTxt.indexOf('未检索到相关记录') >= 0);
            """)
            if ready:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


# ── AdvSearch 前置筛选（文献类型 / 来源类别 / 发表时间范围） ─────────────

_DOCTYPE_TAB_MAP = {
    "journal": ("学术期刊", "期刊"),
    "master": ("硕士",),
    "doctor": ("博士",),
    "thesis": ("学位论文", "博硕士", "学位"),
    "conference": ("会议",),
    "newspaper": ("报纸",),
}


def _preselect_adv_doctype(driver, doc_type: Optional[str], core: Optional[str]) -> bool:
    """在高级检索页提交前预选顶部文献库（返回是否已精确锁定目标类型，无需搜后再切）。"""
    effective_type = doc_type
    if not effective_type and core:
        effective_type = "journal"
    if not effective_type:
        return True

    # AdvSearch 顶栏只有「学位论文」大类，硕士/博士若无页内细分复选框则需搜后补切一次
    top_targets = (
        ("学位论文", "博硕士", "学位")
        if effective_type in ("master", "doctor", "thesis")
        else _DOCTYPE_TAB_MAP.get(effective_type, ())
    )
    if not top_targets:
        return False

    js = r"""
    var targets = arguments[0];
    var subType = arguments[1];
    var navItems = document.querySelectorAll(
        '.doctype-menus li, .doctype-menus a, .header-nav li, .classify-menu li, ul[class*="doctype"] li'
    );
    var clickedTop = false;
    for (var i = 0; i < navItems.length; i++) {
        var el = navItems[i];
        var txt = (el.textContent || '').trim();
        for (var k = 0; k < targets.length; k++) {
            if (txt === targets[k] || txt.indexOf(targets[k]) >= 0) {
                var clickTarget = el.querySelector('a') || el;
                clickTarget.click();
                clickedTop = true;
                break;
            }
        }
        if (clickedTop) break;
    }
    return JSON.stringify({clickedTop: clickedTop, subType: subType});
    """
    try:
        raw = driver.execute_script(js, list(top_targets), effective_type)
        info = json.loads(raw) if raw else {}
        if info.get("clickedTop"):
            time.sleep(0.6)
            if effective_type in ("master", "doctor"):
                # 尝试在学位论文高级检索页内仅勾选博士或硕士子库
                want_label = "硕士" if effective_type == "master" else "博士"
                other_label = "博士" if effective_type == "master" else "硕士"
                sub_ok = driver.execute_script(r"""
                    var want = arguments[0], other = arguments[1];
                    var labels = document.querySelectorAll('label');
                    var hit = false;
                    for (var i = 0; i < labels.length; i++) {
                        var t = (labels[i].textContent || '').trim();
                        var cb = labels[i].querySelector('input[type="checkbox"]') ||
                                 (labels[i].htmlFor ? document.getElementById(labels[i].htmlFor) : null);
                        if (!cb || cb.offsetParent === null) continue;
                        if (t.indexOf(want) >= 0) {
                            if (!cb.checked) cb.click();
                            hit = true;
                        } else if (t.indexOf(other) >= 0) {
                            if (cb.checked) cb.click();
                        }
                    }
                    return hit;
                """, want_label, other_label)
                return bool(sub_ok)
            return bool(doc_type is None or effective_type in ("journal", "thesis", "conference", "newspaper"))
    except Exception as e:
        _log(f"[cnki-adv] 预选文献类型失败: {e}")
    return False


_ADV_CORE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "北大核心": ("HX", "北大核心", "中文核心期刊"),
    "CSSCI": ("CSI", "CSSCI", "中文社会科学引文索引"),
    "CSCD": ("CSD", "CSCD", "中国科学引文数据库"),
    "EI": ("EI", "EI来源期刊"),
    "SCI": ("SI", "SCI", "SCI来源期刊"),
    "WJCI": ("P12", "WJCI"),
    "AMI": ("P13", "AMI"),
}


def _preselect_adv_cores(driver, core: Optional[str]) -> bool:
    """在高级/专业检索页提交前直接勾选 `.extend-tit-labels` 来源类别复选框。

    注意：必须在切换完 `majorSearch`/`gradeSearch` Tab **之后**调用，因为切换检索模式 Tab
    会将来源类别重置回默认的 `全部期刊 (name="all")`。点击具体 checkbox input（而非外层 label）
    会自动取消 `全部期刊` 勾选。
    """
    if not core:
        return False
    core_names = _parse_core_input(core)
    if not core_names:
        return False

    alias_map = {name: list(_ADV_CORE_ALIASES.get(name, (name,))) for name in core_names}
    js = r"""
    var requested = arguments[0];
    var aliasMap = arguments[1];
    var matched = [];
    var cbs = document.querySelectorAll('.extend-tit-labels input[type="checkbox"], input[type="checkbox"]');
    for (var r = 0; r < requested.length; r++) {
        var targetName = requested[r];
        var aliases = aliasMap[targetName] || [targetName];
        var foundThis = false;
        for (var i = 0; i < cbs.length; i++) {
            var cb = cbs[i];
            if (cb.name === 'all') continue;
            var parentLabel = cb.closest('label') || (cb.id ? document.querySelector('label[for="' + cb.id + '"]') : null);
            var labelTxt = parentLabel ? (parentLabel.textContent || '').trim() : '';
            var keyAttr = (cb.getAttribute('key') || '').trim();
            var valAttr = (cb.getAttribute('value') || '').trim();
            if (cb.offsetParent === null && (!parentLabel || parentLabel.offsetParent === null)) continue;

            for (var a = 0; a < aliases.length; a++) {
                var al = aliases[a];
                if (keyAttr.toUpperCase() === al.toUpperCase() ||
                    valAttr.toUpperCase() === al.toUpperCase() ||
                    labelTxt === al || labelTxt.indexOf(al) >= 0) {
                    if (!cb.checked) {
                        cb.click();
                    }
                    foundThis = true;
                    break;
                }
            }
            if (foundThis) break;
        }
        if (foundThis) matched.push(targetName);
    }
    var checkedKeys = [];
    document.querySelectorAll('.extend-tit-labels input:checked').forEach(function(el) {
        checkedKeys.push((el.name || el.getAttribute('key') || '') + '=' + (el.value || ''));
    });
    return JSON.stringify({matched: matched, totalRequested: requested.length, checkedKeys: checkedKeys});
    """
    try:
        raw = driver.execute_script(js, core_names, alias_map)
        info = json.loads(raw) if raw else {}
        matched = info.get("matched", [])
        if len(matched) == len(core_names):
            _log(f"[cnki-adv] 已在高级检索表单前置勾选来源类别: {matched} ({info.get('checkedKeys')})")
            return True
        if matched:
            _log(f"[cnki-adv] 部分来源类别已前置勾选 {matched}，其余将在结果页侧边栏补筛")
    except Exception as e:
        _log(f"[cnki-adv] 前置勾选来源类别失败: {e}")
    return False


def _preset_adv_date_range(driver, year_from: Optional[int], year_to: Optional[int]) -> bool:
    """在高级/专业检索页提交前直接设置年份/日期范围。

    兼容两种 KNS8S 真实 DOM 形态：
    1. 学术期刊/子库形态 (`.tit-startend-yearbox`): 4 位年份框 `input[placeholder="起始年"]` / `input[placeholder="结束年"]`
    2. 总库形态 (`.tit-date-box`): 日历框 `#datebox0` (`YYYY-01-01`) / `#datebox1` (`YYYY-12-31`)
    注意：同样须在切换完 `majorSearch`/`gradeSearch` Tab 之后调用。
    """
    if year_from is None and year_to is None:
        return False

    current_year = time.localtime().tm_year
    y_start = str(year_from or 1915)
    y_end = str(year_to or current_year)
    start_date = f"{y_start}-01-01"
    end_date = f"{y_end}-12-31"

    js = r"""
    var yStart = arguments[0], yEnd = arguments[1], startDate = arguments[2], endDate = arguments[3];

    // 形态 1: 学术期刊等子库的 4 位「出版年度」框 (.tit-startend-yearbox)
    var yBoxStart = document.querySelector('.tit-startend-yearbox .sort.start input[type="text"], input[placeholder="起始年"]');
    var yBoxEnd = document.querySelector('.tit-startend-yearbox .sort.end input[type="text"], input[placeholder="结束年"]');
    if (yBoxStart && yBoxEnd && yBoxStart.offsetParent !== null) {
        yBoxStart.removeAttribute('readonly');
        yBoxEnd.removeAttribute('readonly');
        yBoxStart.value = yStart;
        yBoxEnd.value = yEnd;
        ['input', 'keyup', 'change', 'blur'].forEach(function(ev) {
            yBoxStart.dispatchEvent(new Event(ev, {bubbles: true}));
            yBoxEnd.dispatchEvent(new Event(ev, {bubbles: true}));
        });
        return JSON.stringify({ok: true, mode: 'yearbox', start: yBoxStart.value, end: yBoxEnd.value});
    }

    // 形态 2: 总库的「发表时间」日历框 (#datebox0 / #datebox1)
    var sInput = document.querySelector('#datebox0, .tit-date-box input.publishdate:first-of-type');
    var eInput = document.querySelector('#datebox1, .tit-date-box input.publishdate:last-of-type');
    if (sInput && eInput && sInput !== eInput && sInput.offsetParent !== null) {
        sInput.removeAttribute('readonly');
        eInput.removeAttribute('readonly');
        sInput.value = startDate;
        eInput.value = endDate;
        ['input', 'change', 'blur'].forEach(function(ev) {
            sInput.dispatchEvent(new Event(ev, {bubbles: true}));
            eInput.dispatchEvent(new Event(ev, {bubbles: true}));
        });
        return JSON.stringify({ok: true, mode: 'datebox', start: sInput.value, end: eInput.value});
    }

    return JSON.stringify({ok: false});
    """
    try:
        raw = driver.execute_script(js, y_start, y_end, start_date, end_date)
        info = json.loads(raw) if raw else {}
        if info.get("ok"):
            _log(f"[cnki-adv] 已前置设置时间范围: {info.get('start')} ~ {info.get('end')} ({info.get('mode')})")
            return True
    except Exception as e:
        _log(f"[cnki-adv] 前置设置时间范围失败: {e}")
    return False


# ── 双引擎高级检索提交（引擎 1: 专业检索 majorSearch；引擎 2: 新版 #gradetxt 表单） ─

def _click_adv_submit_button(driver) -> bool:
    btn_selectors = [
        (By.CSS_SELECTOR, "input.btn-search, button.btn-search"),
        (By.CSS_SELECTOR, ".search-buttons .btn-search, .search-btn"),
        (By.XPATH, "//input[@type='button' and contains(@value,'检索')]"),
        (By.XPATH, "//button[contains(text(),'检索')]"),
    ]
    try:
        driver.implicitly_wait(0)
    except Exception:
        pass
    try:
        for by, selector in btn_selectors:
            try:
                btns = driver.find_elements(by, selector)
                for btn in btns:
                    if btn.is_displayed() and btn.is_enabled():
                        try:
                            driver.execute_script("arguments[0].click();", btn)
                        except Exception:
                            btn.click()
                        return True
            except Exception:
                continue
    finally:
        try:
            driver.implicitly_wait(3)
        except Exception:
            pass
    return False


def _detect_cnki_expr_error(driver) -> Optional[str]:
    """检测提交专业检索式后页面是否弹出语法错误提示。"""
    try:
        msg = driver.execute_script(r"""
            var selectors = [
                '.layui-layer-content', '.error-tips', '.tip-info',
                '.major-tips-error', '.search-tips-error'
            ];
            var markers = ['语法', '表达式', '检索式', '不合法', '输入有误', '格式错误', '括号', '引号'];
            for (var s = 0; s < selectors.length; s++) {
                var nodes = document.querySelectorAll(selectors[s]);
                for (var i = 0; i < nodes.length; i++) {
                    if (nodes[i].offsetParent === null) continue;
                    var t = (nodes[i].textContent || '').trim();
                    for (var m = 0; m < markers.length; m++) {
                        if (t.indexOf(markers[m]) >= 0) return t.slice(0, 160);
                    }
                }
            }
            return '';
        """) or ""
        return msg or None
    except Exception:
        return None


def _set_cross_language(driver, enabled: bool) -> Optional[bool]:
    """设置检索控制区的「中英文扩展」复选框；返回实际生效布尔值，页面无该控件时返回 None。"""
    script = r"""
    var want = Boolean(arguments[0]);
    var box = document.querySelector('input[type="checkbox"][data-id="EN"]')
           || document.querySelector('input[type="checkbox"][name="onlyChecked"][value="1"]');
    if (!box) {
        var labels = document.querySelectorAll('label');
        for (var i = 0; i < labels.length; i++) {
            var el = labels[i];
            if ((el.textContent || '').trim() !== '中英文扩展') continue;
            box = el.querySelector('input[type="checkbox"]');
            if (box) break;
        }
    }
    if (!box) return JSON.stringify({found: false});
    var before = box.checked;
    if (before !== want) box.click();
    return JSON.stringify({found: true, before: before, after: box.checked});
    """
    try:
        raw = driver.execute_script(script, bool(enabled))
        info = json.loads(raw) if raw else {}
        if not info.get("found"):
            _log("[cnki] 当前页面未找到中英文扩展控件（仅高级/专业检索页提供），保持知网默认")
            return None
        _log(f"[cnki] 中英文扩展: {info.get('before')} -> {info.get('after')}")
        return bool(info.get("after"))
    except Exception as e:
        _log(f"[cnki] 设置中英文扩展异常: {e}")
        return None


def _normalize_expr_for_compare(expr: str) -> str:
    """对知网专业检索式做语义等价规整，避免知网页面自动补引号/调空格或 JN↔LY 规范化导致假阳性误报。"""
    s = (expr or "").replace("\u3000", " ").strip()
    if not s:
        return ""
    # 剥离不含空格或布尔符的简单词项外层引号（如 '知识管理' -> 知识管理）
    s = re.sub(r"['\"]([^'\"\s()*+\-%=]+)['\"]", r"\1", s)
    # 统一运算符与括号周边空格（先处理 %= 防止被拆分）
    s = re.sub(r"\s*(%=|=|%)\s*", r" \1 ", s)
    s = re.sub(r"\s*\(\s*", "(", s)
    s = re.sub(r"\s*\)\s*", ")", s)
    s = re.sub(r"\s+", " ", s).strip()
    # 统一逻辑词与字段代码大写，并将期刊代码 JN 统一归一为 LY
    s = re.sub(
        r"\b(and|or|not|su|tka|ti|ky|ab|ft|au|fi|rp|af|ly|jn|fu|co|rf|clc|doi)\b",
        lambda m: "LY" if m.group(1).upper() == "JN" else m.group(1).upper(),
        s,
        flags=re.I,
    )
    return s


def _verify_professional_expression(driver, expected: str) -> Dict[str, Any]:
    """在结果页回读专业检索框中的实际表达式并与请求比对；页面不含可回读框时返回 verified=None。"""
    read_js = r"""
    var ta = document.querySelector('textarea.textarea-major, textarea.majorSearch, .major-search textarea, #gradetxt textarea');
    if (!ta) return '';
    return (ta.value || '').trim();
    """
    try:
        raw = driver.execute_script(read_js)
        actual = str(raw).strip() if isinstance(raw, str) else ""
        if not actual:
            return {"verified": None, "actual": None}
        matched = _normalize_expr_for_compare(actual) == _normalize_expr_for_compare(expected)
        return {"verified": matched, "actual": actual}
    except Exception:
        return {"verified": None, "actual": None}


def _read_total_hits(driver) -> Optional[int]:
    """从结果页分页统计栏读取总命中篇数；无法解析时返回 None。"""
    hits_js = r"""
    var el = document.querySelector('.pagerTitleCell, .countPageMark, span.pagerTitleCell, .pagerTitleCell em');
    if (el && (el.textContent || '').match(/\d/)) {
        var parentTxt = (el.parentElement ? el.parentElement.textContent : el.textContent) || '';
        if (parentTxt.indexOf('条结果') >= 0 || parentTxt.indexOf('找到') >= 0) {
            return parentTxt;
        }
    }
    var cells = document.querySelectorAll('.pagerTitleCell, .search-result-info, .result-con-l');
    for (var i = 0; i < cells.length; i++) {
        var t = (cells[i].textContent || '').trim();
        if (t.indexOf('条结果') >= 0 || t.indexOf('找到') >= 0) return t;
    }
    return '';
    """
    try:
        raw = driver.execute_script(hits_js)
        text = str(raw).strip() if isinstance(raw, str) else ""
        if not text:
            return None
        m = re.search(r"([\d,]+)\s*条结果", text) or re.search(r"找到\s*([\d,]+)", text)
        if not m:
            return None
        return int(m.group(1).replace(",", ""))
    except Exception:
        return None


def _submit_major_search(
    driver,
    expression: str,
    *,
    core: Optional[str] = None,
    year_from: Optional[int] = None,
    year_to: Optional[int] = None,
    cross_language: Optional[bool] = None,
) -> Dict[str, Any]:
    """引擎 1：切换至 KNS8S「专业检索 (majorSearch)」，再勾选来源类别/出版年度并提交检索式。"""
    if not expression:
        return {"ok": False, "reason": "empty_expression"}

    fill_only_js = r"""
    var expr = arguments[0];
    var ta = document.querySelector('textarea.textarea-major, .major-search textarea, #gradetxt textarea');
    if (!ta || ta.offsetParent === null) {
        var allTas = document.querySelectorAll('textarea');
        for (var j = 0; j < allTas.length; j++) {
            if (allTas[j].offsetParent !== null) {
                ta = allTas[j];
                break;
            }
        }
    }
    if (!ta) {
        return JSON.stringify({status: 'no_textarea'});
    }

    ta.focus();
    ta.value = '';
    ta.value = expr;
    ta.dispatchEvent(new Event('input', {bubbles: true}));
    ta.dispatchEvent(new Event('change', {bubbles: true}));
    ta.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true}));
    return JSON.stringify({status: 'filled', valueLen: ta.value.length});
    """
    try:
        # 1. 先切换到「专业检索」Tab（注意：切换 Tab 会重置下方的来源类别与年度控件，因此筛选必须在切换后设置！）
        switched = driver.execute_script(r"""
            var t = document.querySelector('li[name="majorSearch"], [data-id="majorSearch"]');
            if (t && t.offsetParent !== null) {
                if (!t.classList.contains('active') && !t.classList.contains('cur')) t.click();
                return true;
            }
            var nodes = document.querySelectorAll('.search-classify-menu li, .search-tab li, li, span');
            for (var i = 0; i < nodes.length; i++) {
                if ((nodes[i].textContent || '').trim() === '专业检索' && nodes[i].offsetParent !== null) {
                    nodes[i].click();
                    return true;
                }
            }
            return false;
        """)
        time.sleep(0.4)

        # 2. 在专业检索面板内设置来源类别复选框、出版年度与中英文扩展开关
        core_ok = _preselect_adv_cores(driver, core) if core else False
        year_ok = _preset_adv_date_range(driver, year_from, year_to) if (year_from is not None or year_to is not None) else False
        cross_lang_actual = _set_cross_language(driver, cross_language) if cross_language is not None else None

        # 3. 填入专业检索表达式
        raw = driver.execute_script(fill_only_js, expression)
        info = json.loads(raw) if raw else {}
        _log(f"[cnki-major] 专业检索式填充: expr={expression} -> {info}")
        if info.get("status") != "filled":
            return {"ok": False, "reason": info.get("status", "fill_failed"), "switched": switched}

        time.sleep(0.3)
        if not _click_adv_submit_button(driver):
            return {"ok": False, "reason": "no_submit_button"}

        time.sleep(0.8)
        syntax_err = _detect_cnki_expr_error(driver)
        if syntax_err:
            _log(f"[cnki-major] 知网返回检索式语法提示: {syntax_err}")
            return {"ok": False, "syntax_error": True, "reason": syntax_err}

        return {
            "ok": True,
            "engine": "majorSearch",
            "expression": expression,
            "core_preselected": core_ok,
            "year_preset": year_ok,
            "cross_language_applied": cross_lang_actual,
        }
    except Exception as e:
        _log(f"[cnki-major] 专业检索执行异常: {e}")
        return {"ok": False, "reason": str(e)}


def _submit_grade_search(
    driver,
    conditions: List[Tuple[str, str, bool]],
    *,
    core: Optional[str] = None,
    year_from: Optional[int] = None,
    year_to: Optional[int] = None,
    cross_language: Optional[bool] = None,
) -> Dict[str, Any]:
    """引擎 2（兜底）：新版 KNS8S `#gradetxt dd` 多条件表单提交。"""
    if not conditions:
        return {"ok": False, "reason": "no_conditions"}

    try:
        # 1. 确保切回「高级检索 (gradeSearch)」Tab
        driver.execute_script(r"""
            var t = document.querySelector('li[name="gradeSearch"], [data-id="gradeSearch"]');
            if (t && t.offsetParent !== null) {
                if (!t.classList.contains('active') && !t.classList.contains('cur')) t.click();
                return;
            }
            var nodes = document.querySelectorAll('.search-classify-menu li, .search-tab li, li, span');
            for (var i = 0; i < nodes.length; i++) {
                if ((nodes[i].textContent || '').trim() === '高级检索' && nodes[i].offsetParent !== null) {
                    nodes[i].click();
                    break;
                }
            }
        """)
        time.sleep(0.4)

        # 2. 切回 gradeSearch 后重新设置来源类别、出版年度与中英文扩展开关
        core_ok = _preselect_adv_cores(driver, core) if core else False
        year_ok = _preset_adv_date_range(driver, year_from, year_to) if (year_from is not None or year_to is not None) else False
        cross_lang_actual = _set_cross_language(driver, cross_language) if cross_language is not None else None

        # 3. 逐次点击 "+" 添加足够的条件行
        for idx in range(len(conditions)):
            row_count = driver.execute_script(r"""
                var rows = document.querySelectorAll('#gradetxt dd, .grade-search-content dd, .sort-item');
                var visible = 0;
                for (var i = 0; i < rows.length; i++) {
                    if (rows[i].querySelector('input[type="text"]')) visible++;
                }
                return visible;
            """) or 0
            if row_count > idx:
                continue
            added = driver.execute_script(r"""
                var addBtns = document.querySelectorAll(
                    '#gradetxt a.add-group, #gradetxt .add-group, #gradetxt [class*="add"], .btn-add, a[title*="添加"]'
                );
                for (var i = 0; i < addBtns.length; i++) {
                    if (addBtns[i].offsetParent !== null) {
                        addBtns[i].click();
                        return true;
                    }
                }
                return false;
            """)
            if added:
                time.sleep(0.25)

        payload = [
            {
                "code": code,
                "labels": list(_CODE_TO_LABELS.get(code, (code,))),
                "value": val,
                "fuzzy": bool(is_fuzzy),
            }
            for code, val, is_fuzzy in conditions
        ]

        fill_js = r"""
        var items = arguments[0];
        var rawRows = document.querySelectorAll('#gradetxt dd, .grade-search-content dd, .sort-item');
        var rows = [];
        for (var r = 0; r < rawRows.length; r++) {
            if (rawRows[r].querySelector('input[type="text"]')) rows.push(rawRows[r]);
        }
        if (rows.length < items.length) {
            return JSON.stringify({status: 'insufficient_rows', have: rows.length, need: items.length});
        }

        var report = [];
        for (var i = 0; i < items.length; i++) {
            var item = items[i];
            var row = rows[i];
            var fieldSwitched = false;

            // 1A. 新版 KNS8S 第 2 行起首个 .reopt 是 AND/OR 逻辑符，必须定位含 li[data-val] 字段代码的那个 .reopt！
            var reopts = row.querySelectorAll('.sort.reopt, .reopt');
            var fieldReopt = null;
            for (var rp = 0; rp < reopts.length; rp++) {
                if (reopts[rp].querySelector('li[data-val="SU"], li[data-val="TI"], li[data-val="AU"]')) {
                    fieldReopt = reopts[rp];
                    break;
                }
            }
            if (!fieldReopt && reopts.length > 0) {
                fieldReopt = reopts.length >= 2 ? reopts[1] : reopts[0];
            }
            if (fieldReopt) {
                var trigger = fieldReopt.querySelector('.sort-default');
                if (trigger) { try { trigger.click(); } catch (e) {} }
                var lis = fieldReopt.querySelectorAll('.sort-list li, ul li');
                for (var j = 0; j < lis.length; j++) {
                    var dv = (lis[j].getAttribute('data-val') || '').trim().toUpperCase();
                    var lt = (lis[j].textContent || '').trim();
                    var labelHit = false;
                    for (var lb = 0; lb < item.labels.length; lb++) {
                        if (lt === item.labels[lb]) { labelHit = true; break; }
                    }
                    if (dv === item.code || labelHit) {
                        lis[j].click();
                        fieldSwitched = true;
                        break;
                    }
                }
            }

            // 1B. 旧版镜像原生 <select> 兜底
            if (!fieldSwitched) {
                var sel = row.querySelector('select');
                if (sel) {
                    var opts = sel.querySelectorAll('option');
                    for (var o = 0; o < opts.length; o++) {
                        var ov = (opts[o].value || '').trim().toUpperCase();
                        var ot = (opts[o].textContent || '').trim();
                        if (ov === item.code || item.labels.indexOf(ot) >= 0) {
                            sel.value = opts[o].value;
                            sel.dispatchEvent(new Event('change', {bubbles: true}));
                            fieldSwitched = true;
                            break;
                        }
                    }
                }
            }

            // 2. 精确 / 模糊下拉（定位含「精确」「模糊」的下拉）
            var wantMode = item.fuzzy ? '模糊' : '精确';
            var allSortLists = row.querySelectorAll('.sort-special, .reopt');
            for (var sp = 0; sp < allSortLists.length; sp++) {
                var modeLis = allSortLists[sp].querySelectorAll('li');
                for (var m = 0; m < modeLis.length; m++) {
                    if (!modeLis[m].getAttribute('data-val') && (modeLis[m].textContent || '').trim() === wantMode) {
                        try { modeLis[m].click(); } catch (e) {}
                        break;
                    }
                }
            }

            // 3. 填入检索词
            var inp = row.querySelector('input[data-tipid], input[type="text"][maxlength], input[type="text"]');
            if (!inp || !fieldSwitched) {
                report.push({code: item.code, fieldSwitched: fieldSwitched, hasInput: !!inp, status: 'failed'});
                return JSON.stringify({status: 'field_or_input_failed', report: report});
            }
            inp.focus();
            inp.value = '';
            inp.value = item.value;
            inp.dispatchEvent(new Event('input', {bubbles: true}));
            inp.dispatchEvent(new Event('change', {bubbles: true}));
            report.push({code: item.code, status: 'filled'});
        }
        return JSON.stringify({status: 'ready', filled: report.length, report: report});
        """
        raw = driver.execute_script(fill_js, payload)
        info = json.loads(raw) if raw else {}
        _log(f"[cnki-grade] 多行高级检索表单填充结果: {info}")
        if info.get("status") != "ready":
            return {"ok": False, "reason": info.get("status", "grade_fill_failed"), "detail": info}

        time.sleep(0.3)
        if _click_adv_submit_button(driver):
            return {
                "ok": True,
                "engine": "gradeSearch",
                "core_preselected": core_ok,
                "year_preset": year_ok,
                "cross_language_applied": cross_lang_actual,
            }

        inputs = driver.find_elements(By.CSS_SELECTOR, "#gradetxt input[type='text'], input[type='text']")
        if inputs:
            inputs[-1].send_keys(Keys.RETURN)
            return {
                "ok": True,
                "engine": "gradeSearch",
                "core_preselected": core_ok,
                "year_preset": year_ok,
                "cross_language_applied": cross_lang_actual,
            }

        return {"ok": False, "reason": "no_submit_button"}
    except Exception as e:
        _log(f"[cnki-grade] 多行高级检索异常: {e}")
        return {"ok": False, "reason": str(e)}


def _advanced_search(
    driver,
    conditions: List[Tuple[str, str, bool]],
    *,
    expression: str = "",
    require_expr_only: bool = False,
    core: Optional[str] = None,
    year_from: Optional[int] = None,
    year_to: Optional[int] = None,
    cross_language: Optional[bool] = None,
) -> Dict[str, Any]:
    """统一执行知网高级检索：优先专业检索式 `majorSearch`，失败时自动回退 `#gradetxt` 多条件表单。"""
    if expression:
        major_res = _submit_major_search(
            driver,
            expression,
            core=core,
            year_from=year_from,
            year_to=year_to,
            cross_language=cross_language,
        )
        if major_res.get("ok"):
            return major_res
        if major_res.get("syntax_error") and require_expr_only:
            return major_res
        _log(f"[cnki-adv] 专业检索未成功 ({major_res.get('reason')})，尝试 #gradetxt 多行表单兜底...")

    if require_expr_only or not conditions:
        return {
            "ok": False,
            "syntax_error": False,
            "reason": "自定义检索式提交失败且无结构化字段可回退表单",
        }

    norm_conds: List[Tuple[str, str, bool]] = []
    for item in conditions:
        if len(item) == 2:
            f_name, f_val = item[0], item[1]
            norm_conds.append((resolve_cnki_field_code(f_name), f_val, False))
        else:
            norm_conds.append(item)
    return _submit_grade_search(
        driver,
        norm_conds,
        core=core,
        year_from=year_from,
        year_to=year_to,
        cross_language=cross_language,
    )


# ── 主搜索入口 (`search_cnki` / `batch_search_cnki`) ────────────────────

_CNKI_TITLE_BADGE_SUFFIX_RE = re.compile(
    r"(?:\s*(?:网络首发|增强出版|优先出版|在线发表|OA|撤回|撤稿|勘误|\[[A-Z/]+\]))+\s*$",
    re.IGNORECASE,
)


def _clean_scraped_cnki_title(raw_title: str) -> str:
    """剔除知网列表/详情页 DOM 中混入标题末尾的『网络首发』『增强出版』等徽标噪词与零宽字符。"""
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]+", "", str(raw_title or "")).strip()
    s = re.sub(r"\s+", " ", s)
    s = _CNKI_TITLE_BADGE_SUFFIX_RE.sub("", s).strip()
    return s


def _title_similarity(t1: str, t2: str) -> float:
    """计算两篇中英文论文题名的相似度（融合二元字符组 Dice 与字集覆盖度，专门识别预印本改名/回译偏差）。"""
    s1 = re.sub(r"\W+", "", _clean_scraped_cnki_title(t1).lower())
    s2 = re.sub(r"\W+", "", _clean_scraped_cnki_title(t2).lower())
    if not s1 or not s2:
        return 0.0
    if s1 == s2:
        return 1.0
    shorter, longer = (s1, s2) if len(s1) <= len(s2) else (s2, s1)
    if len(shorter) >= 6 and shorter in longer:
        return max(0.82, (2.0 * len(shorter)) / (len(s1) + len(s2)))
    if len(s1) < 2 or len(s2) < 2:
        return 1.0 if s1 == s2 else 0.0
    bi1 = {s1[i:i + 2] for i in range(len(s1) - 1)}
    bi2 = {s2[i:i + 2] for i in range(len(s2) - 1)}
    dice = (2.0 * len(bi1 & bi2)) / (len(bi1) + len(bi2))
    set1, set2 = set(s1), set(s2)
    uni_cov = len(set1 & set2) / max(1, min(len(set1), len(set2)))
    return round(0.7 * dice + 0.3 * uni_cov, 4)


def _extract_first_author_clean(author: str) -> str:
    if not author:
        return ""
    first = re.split(r"[;；,，、\s]+", author.strip())[0].strip()
    first = re.sub(r"(?:等|et\s*al\.?)$", "", first, flags=re.IGNORECASE).strip()
    first = re.sub(r"\d+$", "", first).strip()
    return first


def reconcile_cnki_paper(
    title: str,
    author: str = "",
    journal: str = "",
    year: Optional[int] = None,
    *,
    _driver=None,
) -> Dict[str, Any]:
    """二级知网真伪与改名核验（专治『作者是对的，但题名被改名/回译偏差导致知网搜不到』）：
    1. 第一级：按清洗后的精确篇名 `TI='...'` 检索；
    2. 第二级：若精确篇名 0 命中且已知作者，自动回退按 `AU='<第一作者>'`（叠加题名核心词锚点或全量作者成果）
       在知网检索该作者真实发表列表，计算题名相似度，精准找回真实发表题名与最新链接。
    """
    clean_title, _ = _clean_cnki_value(_clean_scraped_cnki_title(title))
    first_au, _ = _clean_cnki_value(_extract_first_author_clean(author))
    clean_j, _ = _clean_cnki_value(journal, strip_book_marks=True)

    if not clean_title and not first_au:
        return {"matched": False, "reason": "empty_title_and_author"}

    owns_driver = _driver is None
    driver = _driver
    try:
        if owns_driver:
            browser = _detect_browser()
            driver = _create_driver(browser=browser)
            _prepare_cnki_session(driver)

        def _run_expr_once(expr_str: str, use_50: bool = False) -> List[Dict[str, Any]]:
            _navigate_within_cnki(driver, CNKI_ADV_SEARCH_URL, base_delay=0.8)
            nonlocal_drv = _handle_captcha(driver)
            sub = _submit_major_search(nonlocal_drv, expr_str)
            if not sub.get("ok"):
                return []
            _wait_for_results_refresh(nonlocal_drv, prev_snapshot=None, timeout=12.0)
            if use_50:
                _set_per_page(nonlocal_drv, 50)
            return _parse_search_results(nonlocal_drv, cite_enrich=0)

        norm_want = re.sub(r"\W+", "", clean_title).lower()

        # 第一级：精确或模糊篇名直查
        if clean_title:
            rows = _run_expr_once(f"TI='{clean_title}'")
            if not rows and ("—" in clean_title or ":" in clean_title or "：" in clean_title):
                main_title = re.split(r"[—:：]+", clean_title)[0].strip()
                if len(main_title) >= 5:
                    rows = _run_expr_once(f"TI % '{main_title}'")
            for row in rows:
                sim = _title_similarity(clean_title, row.get("title", ""))
                if sim >= 0.85:
                    return {
                        "matched": True,
                        "method": "exact_title",
                        "title_changed": re.sub(r"\W+", "", row.get("title", "")).lower() != norm_want,
                        "similarity": sim,
                        "original_title": title,
                        "paper": row,
                    }

        # 第二级：作者锚定 + 题名相似度纠偏（解决工作论文正式发表改名、英文回译词差、大模型记忆微偏）
        if first_au:
            def _pick_best(rows: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], float]:
                b_row = None
                b_sc = 0.0
                for r_cand in rows:
                    if not r_cand.get("title"):
                        continue
                    sim_v = _title_similarity(clean_title, r_cand["title"]) if clean_title else 0.5
                    bon = 0.0
                    if year and r_cand.get("year"):
                        try:
                            if abs(int(r_cand["year"]) - int(year)) <= 2:
                                bon += 0.05
                        except (TypeError, ValueError):
                            pass
                    if clean_j and r_cand.get("journal") and (clean_j in r_cand["journal"] or r_cand["journal"] in clean_j):
                        bon += 0.05
                    tot = min(1.0, sim_v + bon)
                    if tot > b_sc:
                        b_sc = tot
                        b_row = r_cand
                return b_row, b_sc

            candidate_rows: List[Dict[str, Any]] = []
            cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", clean_title)
            anchor_term = cjk_chunks[0][:4] if cjk_chunks else ""

            if anchor_term and len(anchor_term) >= 2:
                candidate_rows.extend(_run_expr_once(f"AU='{first_au}' AND TKA % '{anchor_term}'", use_50=False))
            best_row, best_score = _pick_best(candidate_rows)

            if best_score < 0.42 and clean_j:
                candidate_rows.extend(_run_expr_once(f"AU='{first_au}' AND LY % '{clean_j}'", use_50=False))
                best_row, best_score = _pick_best(candidate_rows)
            if best_score < 0.42 and not clean_j:
                candidate_rows.extend(_run_expr_once(f"AU='{first_au}'", use_50=True))
                best_row, best_score = _pick_best(candidate_rows)

            if best_row and best_score >= 0.42:
                got_norm = re.sub(r"\W+", "", best_row.get("title", "")).lower()
                return {
                    "matched": True,
                    "method": "author_reconciled",
                    "title_changed": got_norm != norm_want,
                    "similarity": round(best_score, 3),
                    "original_title": title,
                    "paper": best_row,
                }

        return {
            "matched": False,
            "reason": "not_found_on_cnki",
            "original_title": title,
            "searched_author": first_au,
        }
    except Exception as e:
        return {"matched": False, "reason": str(e), "original_title": title}
    finally:
        if driver is not None and owns_driver:
            _release_driver(driver)


def refresh_cnki_url(
    driver,
    title: str,
    author: str = "",
    journal: str = "",
) -> Optional[str]:
    """当历史会话中的知网加密详情链接 (`kcms2?v=...`) 过期返回 404 或题名存在轻微偏差时，自动重定位最新 URL。"""
    rec = reconcile_cnki_paper(title=title, author=author, journal=journal, _driver=driver)
    if rec.get("matched") and isinstance(rec.get("paper"), dict):
        u = rec["paper"].get("url", "")
        if u:
            _log(f"[cnki] 已重定位详情链接 ({rec.get('method')}): {rec['paper'].get('title', '')[:30]} -> {u[:80]}")
            return u
    return None


def search_cnki(
    keyword: str = "",
    core: str = None,
    year_from: int = None,
    year_to: int = None,
    author: str = None,
    journal: str = None,
    doc_type: str = None,
    field: str = None,
    sort: str = "relevance",
    pages: int = 1,
    cite_enrich: int = 0,
    affiliation: str = None,
    first_author: str = None,
    fund: str = None,
    expr: str = None,
    fuzzy: bool = False,
    conditions: Optional[List[str]] = None,
    professional: Optional[str] = None,
    match: Optional[str] = None,
    cross_language: Optional[bool] = None,
    meta: Optional[Dict[str, Any]] = None,
    per_page: Optional[int] = None,
    bulk_abstract: bool = True,
    _keep_driver: bool = False,
):
    """知网文献搜索（支持专业检索式、结构化多条件模型、中英文扩展控制、结果页回读校验与批量题录摘要导出）。"""
    _log(
        f"[cnki] 开始搜索: keyword={keyword}, expr={expr}, professional={professional}, "
        f"conditions={conditions}, field={field}, match={match}, cross_language={cross_language}, "
        f"author={author}, first_author={first_author}, affiliation={affiliation}, journal={journal}, "
        f"fund={fund}, core={core}, year={year_from}-{year_to}, doc_type={doc_type}, "
        f"fuzzy={fuzzy}, per_page={per_page}, bulk_abstract={bulk_abstract}"
    )

    retrieval: Dict[str, Any] = {
        "mode": "simple",
        "requested": {},
        "applied": {},
        "verified": None,
        "expression": None,
        "total_hits": None,
    }
    parsed_conditions: List[CnkiCondition] = []
    structured_conds: List[Tuple[str, str, bool]] = []
    expression = ""
    effective_fuzzy = bool(fuzzy)

    try:
        if conditions and (professional or (expr and expr.strip())):
            raise CnkiQueryError(
                "CNKI_INVALID_EXPRESSION",
                "--condition 与 --professional / --expr 互斥，请只使用其中一种检索模式",
            )
        if professional and expr and expr.strip():
            raise CnkiQueryError(
                "CNKI_INVALID_EXPRESSION",
                "--professional 与 --expr 不能同时指定",
            )
        if conditions and any([keyword and keyword.strip(), author, first_author, affiliation, journal, fund, match]):
            raise CnkiQueryError(
                "CNKI_INVALID_EXPRESSION",
                "使用 --condition 时请将所有条件统一写入 --condition，勿混用位置关键词或 --author/--journal/--match",
            )
        if match is not None:
            norm_match = canonical_match(match)
            if norm_match:
                validate_conditions([CnkiCondition(field=field or "主题", value=keyword or "占位", match=norm_match)])
                effective_fuzzy = norm_match == "模糊"

        if professional is not None:
            retrieval["mode"] = "professional"
            expression = validate_professional_expression(professional)
            retrieval["requested"] = {"professional": expression}
        elif conditions:
            retrieval["mode"] = "advanced"
            parsed_conditions = validate_conditions([parse_condition(c) for c in conditions])
            expression = compile_conditions_to_expression(parsed_conditions)
            retrieval["requested"] = {"conditions": [c.to_dict() for c in parsed_conditions]}
            if all(c.logic == "并且" for c in parsed_conditions[1:]):
                structured_conds = [
                    (resolve_cnki_field_code(c.field), c.value, c.match != "精确")
                    for c in parsed_conditions
                ]
        else:
            expression = build_cnki_expression(
                keyword=keyword,
                field=field,
                author=author,
                first_author=first_author,
                affiliation=affiliation,
                journal=journal,
                fund=fund,
                expr=expr,
                fuzzy=effective_fuzzy,
            )
            structured_conds = _build_structured_conditions(
                keyword=keyword,
                field=field,
                author=author,
                first_author=first_author,
                affiliation=affiliation,
                journal=journal,
                fund=fund,
                fuzzy=effective_fuzzy,
            )
            if expr and expr.strip():
                retrieval["mode"] = "professional"
                retrieval["requested"] = {"expr": expression}
            elif any([author, first_author, affiliation, journal, fund, match, effective_fuzzy]) or (
                field and resolve_cnki_field_code(field) != "SU"
            ):
                retrieval["mode"] = "advanced"
                retrieval["requested"] = {
                    "keyword": keyword,
                    "field": field or "主题",
                    "match": canonical_match(match) if match else ("模糊" if effective_fuzzy else None),
                }
            else:
                retrieval["requested"] = {"keyword": keyword, "field": field or "主题"}

        if cross_language is not None:
            retrieval["requested"]["cross_language"] = bool(cross_language)
        if expression:
            retrieval["expression"] = expression
    except CnkiQueryError as qe:
        err_obj: Dict[str, Any] = {"status": "error", "code": qe.code, "message": qe.message}
        if qe.condition:
            err_obj["condition"] = qe.condition
        if meta is not None:
            meta["retrieval"] = retrieval
        return [err_obj]
    except ValueError as ve:
        if meta is not None:
            meta["retrieval"] = retrieval
        return [{"status": "error", "code": "CNKI_EXPR_SYNTAX_ERROR", "message": str(ve)}]

    if not expression:
        if meta is not None:
            meta["retrieval"] = retrieval
        return [{"status": "error", "code": "NO_KEYWORDS", "message": "未提供搜索关键词、--condition 高级条件或 --expr/--professional 检索式"}]

    accessible, msg = check_cnki_access()
    _log(f"[cnki] 网络检测: accessible={accessible}, msg={msg}")
    if not accessible:
        if msg.startswith("SANDBOX_BLOCKED"):
            _log("[cnki] 沙盒限制导致预检失败，浏览器可能仍可访问，继续尝试...")
        else:
            if meta is not None:
                meta["retrieval"] = retrieval
            return [{"status": "error", "code": "CNKI_UNREACHABLE", "message": msg}]

    # 严格的语义限定条件（若失败绝不允许静默退回普通关键词搜索）
    has_strict_adv = bool(
        (expr and expr.strip())
        or professional
        or conditions
        or match
        or author
        or first_author
        or affiliation
        or journal
        or fund
        or effective_fuzzy
        or (field and resolve_cnki_field_code(field) != "SU")
    )
    # 若带核心期刊、起止年份或中英文扩展控制，也优先走 AdvSearch（普通检索页不提供中英文扩展复选框）
    prefer_adv_page = has_strict_adv or bool(
        core or year_from is not None or year_to is not None or cross_language is not None
    )

    driver = None
    should_quit = True
    try:
        browser = _detect_browser()
        _log(f"[cnki] 浏览器: {browser}，正在准备会话...")
        driver = _create_driver(browser=browser)

        _prepare_cnki_session(driver)

        doctype_done = False
        core_filter_ok = False
        year_preset_ok = False
        used_adv = False

        if prefer_adv_page:
            _navigate_within_cnki(driver, CNKI_ADV_SEARCH_URL, base_delay=0.9)
            driver = _handle_captcha(driver)

            doctype_done = _preselect_adv_doctype(driver, doc_type, core)

            adv_res = _advanced_search(
                driver,
                structured_conds,
                expression=expression,
                require_expr_only=bool(
                    ((expr and expr.strip()) or professional or conditions) and not structured_conds
                ),
                core=core,
                year_from=year_from,
                year_to=year_to,
                cross_language=cross_language,
            )
            if adv_res.get("ok"):
                used_adv = True
                core_filter_ok = bool(adv_res.get("core_preselected"))
                year_preset_ok = bool(adv_res.get("year_preset"))
                retrieval["applied"]["engine"] = adv_res.get("engine")
                retrieval["applied"]["expression"] = expression
                if parsed_conditions:
                    retrieval["applied"]["conditions"] = [c.to_dict() for c in parsed_conditions]
                if cross_language is not None:
                    actual_cl = adv_res.get("cross_language_applied")
                    retrieval["applied"]["cross_language"] = actual_cl
                    if actual_cl is None:
                        retrieval.setdefault("notes", []).append(
                            "当前页面未暴露中英文扩展复选框，已保持知网默认状态"
                        )
                    elif actual_cl != bool(cross_language):
                        retrieval.setdefault("notes", []).append(
                            f"中英文扩展未能切换到 {bool(cross_language)}，当前实际为 {actual_cl}"
                        )
                _log(f"[cnki] 高级检索提交成功 (engine={adv_res.get('engine')}, expr={expression})")
            elif has_strict_adv:
                err_code = "CNKI_EXPR_SYNTAX_ERROR" if adv_res.get("syntax_error") else "CNKI_ADV_SEARCH_FAILED"
                diag_file = None
                if err_code == "CNKI_ADV_SEARCH_FAILED":
                    diag_file = save_adv_dom_diagnosis(driver, reason=str(adv_res.get("reason", "")))
                err_payload: Dict[str, Any] = {
                    "status": "error",
                    "code": err_code,
                    "message": f"知网高级检索提交失败（已拒绝静默丢弃筛选条件）: {adv_res.get('reason')}",
                    "expression": expression,
                }
                if diag_file:
                    err_payload["dom_diagnosis_file"] = diag_file
                return [err_payload]
            else:
                _log("[cnki] AdvSearch 普通主题提交未成功，安全回退普通搜索页 + 侧边栏筛选")

        if not used_adv:
            _navigate_within_cnki(driver, CNKI_SEARCH_URL)
            driver = _handle_captcha(driver)
            if cross_language is not None:
                actual_cl = _set_cross_language(driver, cross_language)
                retrieval["applied"]["cross_language"] = actual_cl
                if actual_cl is None:
                    retrieval.setdefault("notes", []).append(
                        "普通检索页不提供中英文扩展控件，本次请求未生效；如需控制请搭配高级检索条件"
                    )
            _input_search_keyword(driver, keyword)
            doctype_done = False
            core_filter_ok = False
            year_preset_ok = False

        time.sleep(max(1, REQUEST_INTERVAL - 1))
        driver = _handle_captcha(driver)
        _wait_for_results_refresh(driver, prev_snapshot=None, timeout=15.0)

        if used_adv and retrieval["applied"].get("engine") == "majorSearch" and expression:
            ver = _verify_professional_expression(driver, expression)
            retrieval["verified"] = ver["verified"]
            if ver.get("actual"):
                retrieval["applied"]["expression_readback"] = ver["actual"]
            if ver["verified"] is False:
                return [{
                    "status": "error",
                    "code": "CNKI_RETRIEVAL_MISMATCH",
                    "message": f"结果页回读检索式与请求不一致: 请求 {expression!r}，实际 {ver.get('actual')!r}",
                    "expression": expression,
                    "actual_expression": ver.get("actual"),
                }]

        retrieval["total_hits"] = _read_total_hits(driver)

        # 若知网已明确返回 0 条记录，立即短路返回，避免在无结果空页面上反复等待侧边栏与结果表超时（节省 60s+）
        is_empty_page = False
        try:
            is_empty_page = bool(driver.execute_script(r"""
                var rows = document.querySelectorAll('table.result-table-list tbody tr, .result-table-list tbody tr, #gridTable tbody tr');
                if (rows && rows.length > 0) return false;
                var empty = document.querySelector('.no-result, .empty-box, p.no-content');
                if (empty && empty.offsetParent !== null) return true;
                var txt = (document.body && document.body.innerText) || '';
                return txt.indexOf('抱歉，暂无数据') >= 0 || txt.indexOf('未检索到相关记录') >= 0;
            """))
        except Exception:
            is_empty_page = False

        if is_empty_page:
            if retrieval["total_hits"] is None:
                retrieval["total_hits"] = 0
            _log("[cnki] 知网返回 0 条记录，快速结束检索")
            if _keep_driver:
                should_quit = False
                return [], driver
            return []

        if doc_type and not doctype_done:
            if _switch_to_doc_type(driver, doc_type):
                driver = _handle_captcha(driver)
            else:
                _log(f"[cnki] 文献类型筛选 '{doc_type}' 未生效")

        if core and not core_filter_ok:
            core_filter_ok = _set_core_filter(driver, core)
            if not core_filter_ok and not doc_type:
                _log("[cnki] 侧边栏筛选失败，尝试切换到学术期刊数据库...")
                if _switch_to_journal_db(driver):
                    driver = _handle_captcha(driver)
                    core_filter_ok = _set_core_filter(driver, core)
            _log(f"[cnki] 核心期刊筛选: {'成功' if core_filter_ok else '未生效（结果可能包含非核心文献）'}")

        if (year_from is not None or year_to is not None) and not year_preset_ok:
            _set_year_filter(driver, year_from, year_to)

        if sort and sort not in ("relevance", "quality"):
            _set_sort(driver, sort)

        if per_page and per_page in (10, 20, 50) and per_page != 20:
            _set_per_page(driver, per_page)

        _log(f"[cnki] 筛选后页面: url={driver.current_url[:90]} title={driver.title}")

        cite_remaining = max(cite_enrich or 0, 0)
        all_results: List[Dict[str, Any]] = []
        for page_num in range(pages):
            _log(f"[cnki] 解析第 {page_num + 1}/{pages} 页...")
            if page_num > 0:
                if not _go_next_page(driver):
                    _log(f"[cnki] 已无下一页，停止在第 {page_num} 页")
                    break
                driver = _handle_captcha(driver)

            page_results = _parse_search_results(driver, cite_enrich=cite_remaining)
            merged_cnt = 0
            if bulk_abstract and page_results:
                exported = _bulk_export_from_results_page(driver, max_items=len(page_results))
                if exported:
                    merged_cnt = _merge_bulk_export_into_results(page_results, exported)
                    _log(f"[cnki] 批量导出已补全 {merged_cnt}/{len(page_results)} 条摘要与卷期页码")
            if merged_cnt == 0 and page_num == 0 and cite_enrich == 0 and page_results:
                _enrich_missing_pages_inline(driver, page_results, max_rows=8)
            cite_remaining = max(0, cite_remaining - len(page_results))
            _log(f"[cnki] 第 {page_num + 1} 页获取 {len(page_results)} 条结果")
            all_results.extend(page_results)
            if not page_results:
                break

        effective_dtype = doc_type or ("journal" if core else None)
        if effective_dtype and all_results:
            for r in all_results:
                if r.get("title") and not r.get("doc_type"):
                    r["doc_type"] = "thesis" if effective_dtype == "thesis" else effective_dtype

        if core and core_filter_ok and all_results:
            core_labels = _parse_core_input(core)
            for r in all_results:
                if r.get("title"):
                    r["is_core"] = True
                    r["core_type"] = ",".join(core_labels)

        all_results = _filter_by_year(all_results, year_from, year_to)

        if _keep_driver:
            should_quit = False
            return all_results, driver
        return all_results

    except Exception as e:
        return [{"status": "error", "code": "CNKI_SEARCH_FAILED", "message": str(e)}]
    finally:
        if meta is not None:
            meta["retrieval"] = retrieval
        if driver is not None:
            if should_quit:
                _release_driver(driver)
            else:
                _save_cookies(driver)


def _dedupe_results(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按标题全局去重，保留字段更完整的条目。"""
    seen: Dict[str, Dict[str, Any]] = {}
    no_title: List[Dict[str, Any]] = []
    for r in results:
        key = r.get("title", "").lower().strip()
        if not key:
            no_title.append(r)
            continue
        if key in seen:
            old = seen[key]
            if sum(1 for v in r.values() if v) > sum(1 for v in old.values() if v):
                seen[key] = r
        else:
            seen[key] = r
    return list(seen.values()) + no_title


def batch_search_cnki(
    keywords: List[str],
    core: str = None,
    author: str = None,
    journal: str = None,
    doc_type: str = None,
    field: str = None,
    year_from: int = None,
    year_to: int = None,
    sort: str = "relevance",
    pages: int = 1,
    affiliation: str = None,
    first_author: str = None,
    fund: str = None,
    fuzzy: bool = False,
    match: Optional[str] = None,
    cross_language: Optional[bool] = None,
    bulk_abstract: bool = True,
) -> Dict[str, Any]:
    """批量知网搜索：一次启动浏览器，循环执行每组关键词（完整保留每轮文献类型、高级字段与核心筛选）。"""
    if not keywords:
        return {"status": "error", "code": "NO_KEYWORDS", "message": "未提供关键词"}

    effective_fuzzy = bool(fuzzy)
    try:
        if field:
            resolve_cnki_field_code(field)
        if match is not None:
            norm_match = canonical_match(match)
            if norm_match:
                validate_conditions([CnkiCondition(field=field or "主题", value=keywords[0] or "占位", match=norm_match)])
                effective_fuzzy = norm_match == "模糊"
    except CnkiQueryError as qe:
        return {"status": "error", "code": qe.code, "message": qe.message}
    except ValueError as ve:
        return {"status": "error", "code": "CNKI_EXPR_SYNTAX_ERROR", "message": str(ve)}

    _log(f"[cnki-batch] 开始批量搜索: {len(keywords)} 组关键词")
    accessible, msg = check_cnki_access()
    if not accessible:
        if msg.startswith("SANDBOX_BLOCKED"):
            _log("[cnki-batch] 沙盒限制导致预检失败，浏览器可能仍可访问，继续尝试...")
        else:
            return {"status": "error", "code": "CNKI_UNREACHABLE", "message": msg}

    has_strict_adv = bool(
        author or first_author or affiliation or journal or fund or match or effective_fuzzy
        or (field and resolve_cnki_field_code(field) != "SU")
    )
    use_adv_page = has_strict_adv or bool(
        core or year_from is not None or year_to is not None or cross_language is not None
    )
    entry_url = CNKI_ADV_SEARCH_URL if use_adv_page else CNKI_SEARCH_URL

    driver = None
    all_results = []
    errors = []
    core_filter_results: Dict[str, bool] = {}

    try:
        browser = _detect_browser()
        driver = _create_driver(browser=browser)

        _prepare_cnki_session(driver)

        for idx, keyword in enumerate(keywords):
            _log(f"\n[cnki-batch] === 搜索 {idx + 1}/{len(keywords)}: {keyword} ===")
            try:
                _navigate_within_cnki(driver, entry_url)
                driver = _handle_captcha(driver)
                if idx == 0:
                    _save_cookies(driver)

                doctype_done = False
                kw_core_ok = False
                year_preset_ok = False
                submitted = False

                if use_adv_page:
                    doctype_done = _preselect_adv_doctype(driver, doc_type, core)
                    expr_str = build_cnki_expression(
                        keyword=keyword,
                        field=field,
                        author=author,
                        first_author=first_author,
                        affiliation=affiliation,
                        journal=journal,
                        fund=fund,
                        fuzzy=effective_fuzzy,
                    )
                    conds = _build_structured_conditions(
                        keyword=keyword,
                        field=field,
                        author=author,
                        first_author=first_author,
                        affiliation=affiliation,
                        journal=journal,
                        fund=fund,
                        fuzzy=effective_fuzzy,
                    )
                    adv_res = _advanced_search(
                        driver,
                        conds,
                        expression=expr_str,
                        core=core,
                        year_from=year_from,
                        year_to=year_to,
                        cross_language=cross_language,
                    )
                    if adv_res.get("ok"):
                        submitted = True
                        kw_core_ok = bool(adv_res.get("core_preselected"))
                        year_preset_ok = bool(adv_res.get("year_preset"))
                    elif has_strict_adv:
                        errors.append({
                            "keyword": keyword,
                            "code": "CNKI_ADV_SEARCH_FAILED",
                            "error": f"高级检索条件提交失败: {adv_res.get('reason')}",
                        })
                        continue

                if not submitted:
                    if driver.current_url != CNKI_SEARCH_URL:
                        _navigate_within_cnki(driver, CNKI_SEARCH_URL)
                        driver = _handle_captcha(driver)
                    _input_search_keyword(driver, keyword)
                    doctype_done = False
                    kw_core_ok = False
                    year_preset_ok = False

                time.sleep(max(1, REQUEST_INTERVAL - 1))
                driver = _handle_captcha(driver)
                _wait_for_results_refresh(driver, prev_snapshot=None, timeout=15.0)

                # 每轮关键词均保持 doc_type，修复原先仅 idx==0 生效的缺陷
                if doc_type and not doctype_done:
                    if _switch_to_doc_type(driver, doc_type):
                        driver = _handle_captcha(driver)

                if core:
                    if not kw_core_ok:
                        kw_core_ok = _set_core_filter(driver, core)
                        if not kw_core_ok and not doc_type:
                            if _switch_to_journal_db(driver):
                                driver = _handle_captcha(driver)
                                kw_core_ok = _set_core_filter(driver, core)
                    core_filter_results[keyword] = kw_core_ok

                if (year_from is not None or year_to is not None) and not year_preset_ok:
                    _set_year_filter(driver, year_from, year_to)

                if sort and sort not in ("relevance", "quality"):
                    _set_sort(driver, sort)

                kw_results = []
                for page_num in range(pages):
                    if page_num > 0:
                        if not _go_next_page(driver):
                            break
                        driver = _handle_captcha(driver)
                    page_results = _parse_search_results(driver)
                    merged_cnt = 0
                    if bulk_abstract and page_results:
                        exported = _bulk_export_from_results_page(driver, max_items=len(page_results))
                        if exported:
                            merged_cnt = _merge_bulk_export_into_results(page_results, exported)
                            _log(f"[cnki-batch] 批量导出已补全 {merged_cnt}/{len(page_results)} 条摘要与卷期页码")
                    if merged_cnt == 0 and page_num == 0 and page_results:
                        _enrich_missing_pages_inline(driver, page_results, max_rows=6)
                    _log(f"[cnki-batch] {keyword} 第 {page_num + 1} 页: {len(page_results)} 条")
                    kw_results.extend(page_results)
                    if not page_results:
                        break

                if core and kw_core_ok and kw_results:
                    core_labels = _parse_core_input(core)
                    for r in kw_results:
                        if r.get("title"):
                            r["is_core"] = True
                            r["core_type"] = ",".join(core_labels)

                all_results.extend(kw_results)
                _log(f"[cnki-batch] {keyword}: 获取 {len(kw_results)} 条")

            except Exception as e:
                err_msg = f"搜索 '{keyword}' 失败: {e}"
                _log(f"[cnki-batch] {err_msg}")
                errors.append({"keyword": keyword, "code": "CNKI_SEARCH_FAILED", "error": str(e)})
                continue

        deduped = _dedupe_results(all_results)
        deduped = _filter_by_year(deduped, year_from, year_to)

        status = "error" if (errors and not deduped) else ("partial" if errors else "success")
        result: Dict[str, Any] = {
            "status": status,
            "count": len(deduped),
            "results": deduped,
        }
        if status == "error" and errors:
            result["code"] = errors[0].get("code", "CNKI_BATCH_FAILED")
            result["message"] = errors[0].get("error", "批量搜索失败")
        if errors:
            result["errors"] = errors
        if core and core_filter_results:
            failed_kws = [kw for kw, ok in core_filter_results.items() if not ok]
            if failed_kws:
                result["filter_warning"] = (
                    f"侧边栏筛选 '{core}' 未生效（结果可能包含非核心文献）: {', '.join(failed_kws)}"
                )
        return result

    except Exception as e:
        return {"status": "error", "code": "CNKI_BATCH_FAILED", "message": str(e)}
    finally:
        if driver is not None:
            _release_driver(driver)


# ── 普通搜索框与结果页交互（带 AJAX 同步等待） ─────────────────────────

def _input_search_keyword(driver, keyword: str) -> None:
    selectors = [
        (By.CSS_SELECTOR, "#txt_search"),
        (By.CSS_SELECTOR, "input.search-input"),
        (By.ID, "txt_SearchText"),
        (By.CSS_SELECTOR, "input[name='txt_1_value1']"),
    ]
    search_input = None
    for by, selector in selectors:
        try:
            search_input = WebDriverWait(driver, 5).until(
                EC.presence_of_element_located((by, selector))
            )
            break
        except TimeoutException:
            continue

    if not search_input:
        raise RuntimeError("无法找到知网搜索输入框")

    search_input.clear()
    search_input.send_keys(keyword)
    time.sleep(0.3)

    for sel in ("input.search-btn", ".search-btn", "input.btnSearch", "button.search-btn"):
        try:
            btn = driver.find_element(By.CSS_SELECTOR, sel)
            driver.execute_script("arguments[0].click();", btn)
            return
        except (NoSuchElementException, ElementClickInterceptedException):
            continue

    search_input.send_keys(Keys.RETURN)


def _set_year_filter(driver, year_from: int = None, year_to: int = None) -> None:
    """结果页侧边栏「年度」筛选（逐项勾选并等待 AJAX 刷新，避免单次循环连点丢失）。"""
    if year_from is None and year_to is None:
        return

    current_year = time.localtime().tm_year
    y_from = year_from or 1900
    y_to = year_to or current_year

    try:
        try:
            WebDriverWait(driver, 6).until(EC.presence_of_element_located((By.CSS_SELECTOR, "dt.tit")))
        except TimeoutException:
            _log("[cnki] 侧边栏未加载，将依赖客户端过滤")
            return

        expand_result = driver.execute_script(r"""
            var dts = document.querySelectorAll('dt.tit');
            for (var i = 0; i < dts.length; i++) {
                if ((dts[i].textContent || '').indexOf('年度') >= 0) {
                    var dl = dts[i].closest('dl');
                    if (dl && dl.classList.contains('off')) {
                        dts[i].click();
                        return 'expanded';
                    }
                    return 'already_open';
                }
            }
            return 'not_found';
        """)
        if expand_result == "not_found":
            return
        if expand_result == "expanded":
            time.sleep(1.0)

        # 读取侧边栏列出的年份；若跨度过大或部分年份不在侧边栏 Top 10 中，避免误排除未列出年份
        avail_years = driver.execute_script(r"""
            var dts = document.querySelectorAll('dt.tit');
            for (var i = 0; i < dts.length; i++) {
                if ((dts[i].textContent || '').indexOf('年度') >= 0) {
                    var dl = dts[i].closest('dl');
                    if (!dl) return [];
                    var items = dl.querySelectorAll('dd li');
                    var ys = [];
                    for (var j = 0; j < items.length; j++) {
                        var a = items[j].querySelector('a');
                        var txt = a ? a.textContent.trim() : items[j].textContent.trim();
                        var n = parseInt(txt, 10);
                        if (!isNaN(n)) ys.push(n);
                    }
                    return ys;
                }
            }
            return [];
        """) or []

        target_years = [y for y in avail_years if y_from <= int(y) <= y_to]
        # 仅当目标年份数量合理（<=4）且请求的是单年或近几年连续区间时在侧边栏逐个勾选，否则交由客户端过滤防止漏掉非 Top10 年份
        if not target_years or len(target_years) > 4:
            _log(f"[cnki] 侧边栏年份 {target_years} 交由客户端精确过滤 ({y_from}-{y_to})")
            return

        for yr in target_years:
            snap = _capture_results_signature(driver)
            clicked = driver.execute_script(r"""
                var targetYr = arguments[0];
                var dts = document.querySelectorAll('dt.tit');
                for (var i = 0; i < dts.length; i++) {
                    if ((dts[i].textContent || '').indexOf('年度') >= 0) {
                        var dl = dts[i].closest('dl');
                        if (!dl) return false;
                        var items = dl.querySelectorAll('dd li');
                        for (var j = 0; j < items.length; j++) {
                            var cb = items[j].querySelector('input[type=checkbox]');
                            var a = items[j].querySelector('a');
                            var txt = a ? a.textContent.trim() : items[j].textContent.trim();
                            if (parseInt(txt, 10) === targetYr && cb && !cb.checked) {
                                cb.click();
                                return true;
                            }
                        }
                    }
                }
                return false;
            """, int(yr))
            if clicked:
                _wait_for_results_refresh(driver, prev_snapshot=snap, timeout=12.0)
    except Exception as e:
        _log(f"[cnki] 年份筛选异常: {e}，将依赖客户端过滤")


def _switch_to_doc_type(driver, doc_type: str) -> bool:
    """点击知网搜索结果页顶部的文献类型标签，并等待表格 AJAX 刷新完成。"""
    keywords = _DOCTYPE_TAB_MAP.get(doc_type)
    if not keywords:
        _log(f"[cnki] 未知文献类型: {doc_type}")
        return False

    snap = _capture_results_signature(driver)
    switch_js = r"""
    var keywords = arguments[0];
    var tabs = document.querySelectorAll('.doctype-menus a[name="classify"], .doctype-menus a, .doctype-menus li a');
    var available = [];
    for (var i = 0; i < tabs.length; i++) {
        var t = (tabs[i].textContent || '').trim();
        available.push(t);
        for (var k = 0; k < keywords.length; k++) {
            if (t.indexOf(keywords[k]) >= 0) {
                if (tabs[i].classList.contains('cur') || (tabs[i].parentElement && tabs[i].parentElement.classList.contains('cur'))) {
                    return JSON.stringify({status: 'already_active', text: t});
                }
                tabs[i].click();
                return JSON.stringify({status: 'clicked', text: t, classid: tabs[i].getAttribute('classid')});
            }
        }
    }
    return JSON.stringify({status: 'not_found', available: available});
    """
    try:
        raw = driver.execute_script(switch_js, list(keywords))
        info = json.loads(raw) if raw else {}
        _log(f"[cnki] 切换文献类型 '{doc_type}': {json.dumps(info, ensure_ascii=False)}")
        if info.get("status") == "already_active":
            return True
        if info.get("status") == "clicked":
            _wait_for_results_refresh(driver, prev_snapshot=snap, timeout=15.0)
            return True
    except Exception as e:
        _log(f"[cnki] 切换文献类型失败: {e}")
    return False


def _switch_to_journal_db(driver) -> bool:
    return _switch_to_doc_type(driver, "journal")


def _parse_core_input(core: str) -> list[str]:
    items = [s.strip() for s in core.split(",") if s.strip()]
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _set_core_filter(driver, core: str) -> bool:
    """结果页侧边栏 `dl[groupid="LYBSM"]` 来源类别筛选（每次勾选后同步等待表格实际刷新）。"""
    core_names = _parse_core_input(core)
    if not core_names:
        return False

    unknown = [n for n in core_names if n not in CNKI_SIDEBAR_CORES]
    if unknown:
        _log(f"[cnki] 提示: 以下来源类别不在常见列表中: {unknown}（仍尝试匹配）")

    click_one_js = r"""
    var coreName = arguments[0];
    var lybsm = document.querySelector('dl[groupid="LYBSM"]');
    if (lybsm) {
        if (lybsm.classList.contains('off')) {
            var dt = lybsm.querySelector('dt');
            if (dt) dt.click();
        }
        var links = lybsm.querySelectorAll('a');
        for (var i = 0; i < links.length; i++) {
            var title = (links[i].getAttribute('title') || '').trim();
            var text = (links[i].textContent || '').trim();
            if (title === coreName || text === coreName || text.indexOf(coreName) >= 0) {
                var cb = links[i].querySelector('input[type="checkbox"]');
                if (cb && cb.checked) {
                    return JSON.stringify({status:'already_checked', text: text});
                }
                links[i].scrollIntoView({block: 'center'});
                links[i].click();
                return JSON.stringify({status:'clicked', text: text});
            }
        }
        var avail = [];
        for (var j = 0; j < links.length; j++) {
            avail.push((links[j].getAttribute('title') || links[j].textContent || '').trim());
        }
        return JSON.stringify({status:'type_not_found', available: avail});
    }
    return JSON.stringify({status:'no_lybsm'});
    """

    matched_any = False
    for name in core_names:
        for attempt in range(4):
            if attempt > 0:
                time.sleep(1.5 + attempt * 2)
            try:
                snap = _capture_results_signature(driver)
                raw = driver.execute_script(click_one_js, name)
                info = json.loads(raw) if raw else {}
                status = info.get("status", "error")

                if status == "clicked":
                    _log(f"[cnki] 已勾选侧边栏来源: {name}")
                    _wait_for_results_refresh(driver, prev_snapshot=snap, timeout=15.0)
                    matched_any = True
                    break
                if status == "already_checked":
                    matched_any = True
                    break
                if status == "no_lybsm":
                    break
                if status == "type_not_found":
                    if info.get("available"):
                        break
                    continue
            except Exception as e:
                _log(f"[cnki] 核心筛选脚本执行失败: {e}")
                break

    return matched_any


def _set_sort(driver, sort: str) -> None:
    """切换排序方式并等待结果表 AJAX 实际刷新完成。"""
    sort_id_map = {
        "date": "PT",
        "citations": "CF",
        "downloads": "DFR",
        "relevance": "FFD",
        "comprehensive": "ZH",
    }
    sort_text_map = {
        "date": "发表时间",
        "citations": "被引",
        "downloads": "下载",
        "relevance": "相关度",
        "comprehensive": "综合",
    }
    sort_id = sort_id_map.get(sort)
    sort_text = sort_text_map.get(sort)
    if not sort_id:
        return

    snap = _capture_results_signature(driver)
    try:
        li = driver.find_element(By.CSS_SELECTOR, f"#orderList li#{sort_id}")
        if "cur" in (li.get_attribute("class") or ""):
            return
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", li)
        try:
            li.click()
        except ElementClickInterceptedException:
            driver.execute_script("arguments[0].click();", li)
        _log(f"[cnki] 已切换排序: {sort_text} (#{sort_id})")
        _wait_for_results_refresh(driver, prev_snapshot=snap, timeout=15.0)
        return
    except NoSuchElementException:
        pass

    try:
        li = driver.find_element(By.XPATH, f"//ul[@id='orderList']/li[contains(text(),'{sort_text}')]")
        driver.execute_script("arguments[0].click();", li)
        _wait_for_results_refresh(driver, prev_snapshot=snap, timeout=15.0)
    except NoSuchElementException:
        _log(f"[cnki] 未找到排序选项: {sort_text}")


def _set_per_page(driver, per_page: int = 50) -> bool:
    """将知网列表页单页展示条数切换为 10/20/50（默认 20，切 50 后单页吞吐提升 2.5 倍）。"""
    target = str(per_page)
    try:
        current = driver.execute_script(r"""
            var cur = document.querySelector('#perPageDiv .sort-default span, #perPageDiv .sort-default');
            return cur ? cur.textContent.trim() : '';
        """) or ""
        if current == target:
            return True

        snap = _capture_results_signature(driver)
        clicked = driver.execute_script(r"""
            var target = arguments[0];
            var box = document.querySelector('#perPageDiv');
            if (!box) return false;
            var trigger = box.querySelector('.sort-default');
            if (trigger) { try { trigger.click(); } catch (e) {} }
            var items = box.querySelectorAll('ul.sort-list li, li');
            for (var i = 0; i < items.length; i++) {
                var dv = (items[i].getAttribute('data-val') || '').trim();
                var txt = (items[i].textContent || '').trim();
                if (dv === target || txt === target) {
                    var a = items[i].querySelector('a') || items[i];
                    a.click();
                    return true;
                }
            }
            return false;
        """, target)
        if clicked:
            _log(f"[cnki] 已切换单页显示条数: {target}")
            _wait_for_results_refresh(driver, prev_snapshot=snap, timeout=15.0)
            return True
    except Exception as e:
        _log(f"[cnki] 切换单页条数失败: {e}")
    return False


def _bulk_export_from_results_page(driver, max_items: int = 50) -> List[Dict[str, Any]]:
    """尝试勾选当前页结果并通过同页隐藏 iframe 拦截知网 `Refworks` 导出，一次性静默拿齐摘要、关键词与卷期页码。

    关键设计：
    - 将知网 `window.open` / `<form target="_blank">` 重定向到同源隐藏 `<iframe name="__sk_export_frame">`，
      全程 **零新建标签页、零 `switch_to.window`（避免触发 Chrome Target.activateTarget 抢占前台焦点）**；
    - 未登录个人账号发生跨域跳转 `login.cnki.net` 时，iframe 跨域异常在 <0.5s 内即被捕获并记忆跳过。
    """
    if getattr(driver, "_cnki_export_unavailable", False):
        return []
    from .download import _parse_refworks_export

    main_handle = driver.current_window_handle
    before_handles = set(driver.window_handles)
    new_handle = None
    switched_window = False
    try:
        checked = driver.execute_script(r"""
            var limit = arguments[0];
            var cbs = document.querySelectorAll('table.result-table-list input.cbItem, td.seq input[type="checkbox"]');
            var cnt = 0;
            for (var i = 0; i < cbs.length && cnt < limit; i++) {
                if (!cbs[i].checked) cbs[i].click();
                cnt++;
            }
            if (cnt === 0) return 0;

            var exp = document.querySelector('a[exporttype="Refworks"], li[exporttype="Refworks"] a, a[exporttype*="Refworks" i]');
            if (!exp) {
                var allExp = document.querySelectorAll('.BatchOper a, .export-list a, ul.export a, a');
                for (var j = 0; j < allExp.length; j++) {
                    if ((allExp[j].textContent || '').trim() === 'Refworks') {
                        exp = allExp[j];
                        break;
                    }
                }
            }
            if (!exp) return 0;

            var oldWrap = document.getElementById('__sk_export_wrap');
            if (oldWrap) oldWrap.remove();
            var wrap = document.createElement('div');
            wrap.id = '__sk_export_wrap';
            wrap.style.cssText = 'position:fixed;left:-9999px;top:-9999px;width:800px;height:600px;opacity:0;pointer-events:none;';
            // 必须由 HTML 解析器创建带 name 属性的 iframe，Chromium 才会将其注册为合法的 form.target 浏览上下文名称！
            wrap.innerHTML = '<iframe id="__sk_export_frame" name="__sk_export_frame" src="about:blank" style="width:800px;height:600px;border:0;"></iframe>';
            document.body.appendChild(wrap);
            var ifr = document.getElementById('__sk_export_frame');
            try { ifr.contentWindow.name = '__sk_export_frame'; } catch (e) {}

            if (!window.__sk_orig_open) window.__sk_orig_open = window.open;
            if (!window.__sk_orig_submit) window.__sk_orig_submit = HTMLFormElement.prototype.submit;
            var origOpen = window.__sk_orig_open;
            var origSubmit = window.__sk_orig_submit;
            window.open = function(url) {
                if (url && url !== 'about:blank') {
                    ifr.src = url;
                }
                return ifr.contentWindow;
            };
            HTMLFormElement.prototype.submit = function() {
                try {
                    HTMLFormElement.prototype.setAttribute.call(this, 'target', '__sk_export_frame');
                    if (!this.isConnected) document.body.appendChild(this);
                } catch (e) {}
                return origSubmit.apply(this, arguments);
            };
            var origTarget = exp.getAttribute('target');
            if (origTarget === '_blank') exp.setAttribute('target', '__sk_export_frame');
            try {
                exp.click();
            } finally {
                if (origTarget === '_blank') exp.setAttribute('target', '_blank');
                setTimeout(function() {
                    if (window.__sk_orig_open) window.open = window.__sk_orig_open;
                    if (window.__sk_orig_submit) HTMLFormElement.prototype.submit = window.__sk_orig_submit;
                }, 800);
            }
            return cnt;
        """, int(max_items))
        if not checked:
            return []

        raw_export = ""
        poll_end = time.time() + 6.5
        while time.time() < poll_end:
            diff = set(driver.window_handles) - before_handles
            if diff and not new_handle:
                new_handle = diff.pop()
                break

            frame_state = driver.execute_script(r"""
                var ifr = document.getElementById('__sk_export_frame');
                if (!ifr) return 'NO_FRAME';
                try {
                    var href = (ifr.contentWindow.location.href || '').toLowerCase();
                    if (!href || href === 'about:blank') return 'LOADING';
                    if (href.indexOf('login.cnki.net') >= 0 || href.indexOf('passport.cnki.net') >= 0 || href.indexOf('fsso.cnki.net') >= 0) {
                        return '__AUTH_WALL__';
                    }
                    var doc = ifr.contentDocument;
                    if (!doc) return 'LOADING';
                    var title = doc.title || '';
                    if (title.indexOf('登录') >= 0) return '__AUTH_WALL__';
                    var sels = ['#litotxt', '.literature-list', '#result', 'pre', 'textarea'];
                    for (var i = 0; i < sels.length; i++) {
                        var el = doc.querySelector(sels[i]);
                        if (el) {
                            var t = (el.value || el.innerText || el.textContent || '').trim();
                            if (t.indexOf('T1 ') >= 0 || t.indexOf('RT ') >= 0) return 'DATA:' + t;
                        }
                    }
                    var bodyTxt = (doc.body && doc.body.innerText) || '';
                    if (bodyTxt.indexOf('T1 ') >= 0) return 'DATA:' + bodyTxt;
                    return 'LOADING';
                } catch (err) {
                    // 同源 kns.cnki.net 跳到跨域 login.cnki.net / passport.cnki.net 会立即抛出 SecurityError
                    return '__AUTH_WALL__';
                }
            """) or ""
            if frame_state == "__AUTH_WALL__":
                driver._cnki_export_unavailable = True
                _log("[cnki-export] 批量题录导出需知网个人账号登录，已静默记忆并切换行内引用补全")
                return []
            if frame_state.startswith("DATA:"):
                raw_export = frame_state[5:]
                break
            time.sleep(0.3)

        # 极端情况兜底：若知网未走拦截器而弹出了独立标签页
        if not raw_export and new_handle:
            switched_window = True
            driver.switch_to.window(new_handle)
            _hide_browser(driver)
            sub_end = time.time() + 4.5
            while time.time() < sub_end:
                cur_url = (driver.current_url or "").lower()
                cur_title = driver.title or ""
                if (
                    "login.cnki.net" in cur_url
                    or "passport.cnki.net" in cur_url
                    or "fsso.cnki.net" in cur_url
                    or "登录" in cur_title
                    or _detect_cnki_login_wall(driver)
                ):
                    driver._cnki_export_unavailable = True
                    _log("[cnki-export] 批量题录导出需知网个人账号登录，已自动记忆并切换行内引用补全")
                    return []
                raw_export = driver.execute_script(r"""
                    var sels = ['#litotxt', '.literature-list', '#result', 'pre', 'textarea'];
                    for (var i = 0; i < sels.length; i++) {
                        var el = document.querySelector(sels[i]);
                        if (el) {
                            var t = (el.value || el.innerText || el.textContent || '').trim();
                            if (t.indexOf('T1 ') >= 0 || t.indexOf('RT ') >= 0) return t;
                        }
                    }
                    var bodyTxt = (document.body && document.body.innerText) || '';
                    if (bodyTxt.indexOf('T1 ') >= 0) return bodyTxt;
                    return '';
                """) or ""
                if raw_export:
                    break
                time.sleep(0.35)

        if not raw_export:
            return []
        return _parse_refworks_export(raw_export)
    except Exception as e:
        _log(f"[cnki-export] 批量题录导出异常: {e}")
        return []
    finally:
        if new_handle:
            try:
                if new_handle in driver.window_handles:
                    driver.switch_to.window(new_handle)
                    driver.close()
                    switched_window = True
            except Exception:
                pass
        if switched_window:
            try:
                driver.switch_to.window(main_handle)
                _hide_browser(driver)
            except Exception:
                pass
        try:
            driver.execute_script(r"""
                if (window.__sk_orig_open) window.open = window.__sk_orig_open;
                if (window.__sk_orig_submit) HTMLFormElement.prototype.submit = window.__sk_orig_submit;
                var oldWrap = document.getElementById('__sk_export_wrap');
                if (oldWrap) oldWrap.remove();
                var clearBtn = document.querySelector('a.clearAll, #clearChecked, .BatchOper a[href*="clear"]');
                if (clearBtn) { clearBtn.click(); return; }
                document.querySelectorAll('table.result-table-list input.cbItem:checked').forEach(function(cb){ cb.click(); });
            """)
        except Exception:
            pass


def _merge_bulk_export_into_results(page_results: List[Dict[str, Any]], exported: List[Dict[str, Any]]) -> int:
    """按归一化题名将 Refworks 导出字段合并回搜索结果行。"""
    def _norm(s: str) -> str:
        return re.sub(r"\W+", "", (s or "")).lower()

    exp_map = {_norm(item.get("title", "")): item for item in exported if item.get("title")}
    merged = 0
    for r in page_results:
        item = exp_map.get(_norm(r.get("title", "")))
        if not item:
            continue
        hit = False
        for k in ("abstract", "keywords", "volume", "issue", "pages", "doi", "institutions"):
            if item.get(k) and not r.get(k):
                r[k] = item[k]
                hit = True
        if hit:
            merged += 1
    return merged


def _go_next_page(driver) -> bool:
    """翻到下一页并等待新页结果加载完成；若已是末页或无下一页按钮则返回 False。"""
    snap = _capture_results_signature(driver)
    try:
        btns = driver.find_elements(By.CSS_SELECTOR, "a#PageNext, #PageNext, a.next")
        target_btn = None
        for b in btns:
            cls = (b.get_attribute("class") or "").lower()
            if "disabled" in cls or "off" in cls:
                continue
            if b.is_displayed():
                target_btn = b
                break
        if target_btn is None:
            return False

        try:
            target_btn.click()
        except ElementClickInterceptedException:
            driver.execute_script("arguments[0].click();", target_btn)

        _wait_for_results_refresh(driver, prev_snapshot=snap, timeout=15.0)
        return True
    except Exception as e:
        _log(f"[cnki] 翻页失败: {e}")
        return False


def _extract_pages_from_gbt7714(ref: str) -> str:
    ref = ref.strip()
    if not ref:
        return ""
    patterns = (
        r"[,，]\s*(\d+(?:[-–—]\d+)?(?:\+\d+)?)\s*\[(?:19|20)\d{2}",
        r"\)\s*[:：]\s*(\d+(?:[-–—]\d+)?(?:\+\d+)?)",
        r"(?:19|20)\d{2}[^.。]*[:：]\s*(\d+(?:[-–—]\d+)?(?:\+\d+)?)",
        r"[,，]\s*(\d+[-–—]\d+(?:\+\d+)?)(?=\.|。|$)",
    )
    for pattern in patterns:
        matches = re.findall(pattern, ref)
        if matches:
            return matches[-1].replace("–", "-").replace("—", "-")
    return ""


# ── 结果解析 ────────────────────────────────────────────────────────────

def _parse_search_results(driver, cite_enrich: int = 0) -> list[dict]:
    """单次 JS 批量提取整页 20~50 条结果（避免逐行 find_elements 触发 3s 隐式等待导致每页耗时 60s+）。"""
    results: list[dict] = []
    try:
        driver.implicitly_wait(0)
    except Exception:
        pass
    try:
        raw_rows = driver.execute_script(r"""
            var selectors = [
                'table.result-table-list tbody tr',
                '.result-table-list tbody tr',
                '#gridTable tbody tr'
            ];
            var trs = [];
            for (var s = 0; s < selectors.length; s++) {
                var found = document.querySelectorAll(selectors[s]);
                if (found && found.length > 0) { trs = found; break; }
            }
            var out = [];
            for (var i = 0; i < trs.length; i++) {
                var tr = trs[i];
                var a = tr.querySelector('td.name a, .fz14');
                if (!a) continue;
                var aClone = a.cloneNode(true);
                aClone.querySelectorAll('.marktip, .online-mark, span[class*="icon"], i, sup').forEach(function(n){ n.remove(); });
                var title = (aClone.textContent || '').trim();
                var url = a.href || a.getAttribute('href') || '';
                var auEl = tr.querySelector('td.author, .author');
                var srcEl = tr.querySelector('td.source, .source');
                var dtEl = tr.querySelector('td.date, .date');
                var dataEl = tr.querySelector('td.data, .data');
                var qtEl = tr.querySelector('td.quote, .quote, td.count');
                var dlEl = tr.querySelector('td.download, .download');

                var onlineFirst = false;
                tr.querySelectorAll('td.name .marktip, td.name span').forEach(function(m){
                    if ((m.textContent || '').indexOf('网络首发') >= 0) onlineFirst = true;
                });

                var cores = [];
                tr.querySelectorAll('span[class*="icon"], em[class*="icon"], i[class*="icon"], .badge, .tag').forEach(function(b){
                    var cls = (b.getAttribute('class') || '').toLowerCase();
                    var txt = (b.textContent || '').trim();
                    if (cls.indexOf('cssci') >= 0 || txt === 'CSSCI' || txt.indexOf('南大核心') >= 0) cores.push('CSSCI');
                    else if (cls.indexOf('pku') >= 0 || txt.indexOf('北大核心') >= 0 || txt === '核心') cores.push('北大核心');
                    else if (cls.indexOf('cscd') >= 0 || txt === 'CSCD') cores.push('CSCD');
                    else if (cls.indexOf('sci') >= 0 || txt === 'SCI') cores.push('SCI');
                    else if (cls.indexOf('ei') >= 0 || txt === 'EI') cores.push('EI');
                    else if (txt.indexOf('科技核心') >= 0 || txt.indexOf('统计源') >= 0) cores.push('科技核心');
                });

                out.push({
                    rowIndex: i,
                    title: title,
                    url: url,
                    authors: auEl ? (auEl.innerText || auEl.textContent || '').trim() : '',
                    journal: srcEl ? (srcEl.innerText || srcEl.textContent || '').trim() : '',
                    date: dtEl ? (dtEl.innerText || dtEl.textContent || '').trim() : '',
                    data_txt: dataEl ? (dataEl.innerText || dataEl.textContent || '').trim() : '',
                    cite_txt: qtEl ? (qtEl.innerText || qtEl.textContent || '').trim() : '',
                    dl_txt: dlEl ? (dlEl.innerText || dlEl.textContent || '').trim() : '',
                    online_first: onlineFirst,
                    cores: cores
                });
            }
            return out;
        """)

        if isinstance(raw_rows, list) and raw_rows:
            dom_rows = None
            if cite_enrich > 0:
                for selector in CNKI_SELECTORS["results"]["rows"]:
                    dom_rows = driver.find_elements(By.CSS_SELECTOR, selector)
                    if dom_rows:
                        break

            for idx, item in enumerate(raw_rows):
                clean_t = _clean_scraped_cnki_title(item.get("title") or "")
                if not clean_t:
                    continue
                date_str = item.get("date") or ""
                data_txt = item.get("data_txt") or ""
                cite_digits = re.sub(r"[^\d]", "", item.get("cite_txt") or "")
                dl_digits = re.sub(r"[^\d]", "", item.get("dl_txt") or "")
                cores = sorted(set(item.get("cores") or []))
                entry: Dict[str, Any] = {
                    "title": clean_t,
                    "authors": item.get("authors") or "",
                    "journal": item.get("journal") or "",
                    "date": date_str,
                    "cited_by": int(cite_digits) if cite_digits else 0,
                    "downloads": int(dl_digits) if dl_digits else 0,
                    "url": item.get("url") or "",
                    "is_core": bool(cores),
                    "core_type": ";".join(cores),
                    "source": "CNKI",
                }
                ym = re.search(r"(?:19|20)\d{2}", date_str)
                if ym:
                    entry["year"] = int(ym.group(0))
                # 注意：知网曾网络首发但现已正式排期见刊的论文，td.date 仍保留 HH:MM 时间戳，但 td.data 已变为「期刊」且无网络首发角标！
                # 仅当存在明确「网络首发」标记，或无 td.data 字段且含时间戳时才标为 is_online_first，避免已见刊论文被跳过补全页码。
                if item.get("online_first") or "网络首发" in date_str or "网络首发" in data_txt or (
                    not data_txt and re.search(r"\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}", date_str)
                ):
                    entry["is_online_first"] = True
                for cn_label, dtype in _ROW_DATA_DOCTYPE_MAP.items():
                    if cn_label in data_txt:
                        entry["doc_type"] = dtype
                        break

                if idx < cite_enrich and dom_rows and item.get("rowIndex", idx) < len(dom_rows):
                    try:
                        _enrich_row_from_quote_popup(driver, dom_rows[item.get("rowIndex", idx)], entry)
                    except Exception as e:
                        _log(f"[cnki] 引用补全跳过: {e}")
                results.append(entry)
            return results

        # 回退路径（兼容单元测试 mock driver）
        rows = []
        for selector in CNKI_SELECTORS["results"]["rows"]:
            rows = driver.find_elements(By.CSS_SELECTOR, selector)
            if rows:
                break
        for idx, row in enumerate(rows):
            try:
                result = _parse_single_row(row)
                if result and result.get("title"):
                    if idx < cite_enrich:
                        try:
                            _enrich_row_from_quote_popup(driver, row, result)
                        except Exception as e:
                            _log(f"[cnki] 引用补全跳过: {e}")
                    results.append(result)
            except Exception as e:
                _log(f"[cnki] 单行解析失败: {e}")
                continue
        return results
    finally:
        try:
            driver.implicitly_wait(3)
        except Exception:
            pass


def _enrich_missing_pages_inline(driver, page_results: List[Dict[str, Any]], max_rows: int = 8) -> int:
    """当未登录个人账号无法批量导出 Refworks 时，直接在结果列表页通过行内引用弹窗秒补前 N 篇期刊页码（零详情页跳转）。"""
    if not HAS_SELENIUM:
        return 0
    try:
        driver.implicitly_wait(0)
        dom_rows = []
        for selector in CNKI_SELECTORS["results"]["rows"]:
            dom_rows = driver.find_elements(By.CSS_SELECTOR, selector)
            if dom_rows:
                break
        if not dom_rows:
            return 0
        enriched = 0
        for idx, entry in enumerate(page_results):
            if enriched >= max_rows or idx >= len(dom_rows):
                break
            if entry.get("pages") or entry.get("is_online_first"):
                continue
            if entry.get("doc_type") in ("thesis", "master", "doctor"):
                continue
            _enrich_row_from_quote_popup(driver, dom_rows[idx], entry)
            if entry.get("pages"):
                enriched += 1
        if enriched:
            _log(f"[cnki] 已通过列表页引用弹窗原地补齐 {enriched} 篇期刊页码")
        return enriched
    except Exception:
        return 0
    finally:
        try:
            driver.implicitly_wait(3)
        except Exception:
            pass


def _enrich_row_from_quote_popup(driver, row, result: Dict[str, Any]) -> None:
    try:
        quote_btn = row.find_element(By.CSS_SELECTOR, "a.icon-quote")
    except NoSuchElementException:
        return

    try:
        driver.execute_script("arguments[0].click();", quote_btn)
        WebDriverWait(driver, 8).until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, ".quote-pop"))
        )
        gbt_text = driver.execute_script(r"""
            var rows = document.querySelectorAll('.quote-pop tr');
            for (var i = 0; i < rows.length; i++) {
                var left = rows[i].querySelector('.quote-l');
                var right = rows[i].querySelector('.quote-r');
                if (left && right && left.textContent.indexOf('GB/T') >= 0) {
                    return right.textContent.trim();
                }
            }
            var first = document.querySelector('.quote-pop .quote-r');
            return first ? first.textContent.trim() : '';
        """) or ""
        if gbt_text:
            result["gbt7714_raw"] = gbt_text
            pages = _extract_pages_from_gbt7714(gbt_text)
            if pages and not result.get("pages"):
                result["pages"] = pages
    except Exception as e:
        _log(f"[cnki] 引用弹窗解析失败: {e}")
    finally:
        try:
            close_btn = driver.find_element(By.CSS_SELECTOR, ".quote-pop .layui-layer-close")
            driver.execute_script("arguments[0].click();", close_btn)
            time.sleep(0.2)
        except Exception:
            try:
                driver.execute_script("document.querySelectorAll('.quote-pop').forEach(function(e){e.remove();});")
            except Exception:
                pass


_ROW_DATA_DOCTYPE_MAP = {
    "期刊": "journal",
    "网络首发": "journal",
    "硕士": "master",
    "博士": "doctor",
    "会议": "conference",
    "中国会议": "conference",
    "国际会议": "conference",
    "报纸": "newspaper",
    "图书": "book",
    "专著": "book",
    "标准": "standard",
    "专利": "patent",
    "成果": "report",
}


def _parse_single_row(row) -> dict:
    result = {
        "title": "",
        "authors": "",
        "journal": "",
        "date": "",
        "cited_by": 0,
        "downloads": 0,
        "url": "",
        "is_core": False,
        "core_type": "",
        "source": "CNKI",
    }

    try:
        title_el = row.find_element(By.CSS_SELECTOR, "td.name a, .fz14")
        raw_t = ""
        try:
            # 克隆节点剥离内部 marktip/icon（如『网络首发』『增强出版』角标），保证题名纯净可复搜
            raw_t = title_el.parent.execute_script(r"""
                var a = arguments[0].cloneNode(true);
                a.querySelectorAll('.marktip, .online-mark, span[class*="icon"], i, sup').forEach(function(n){ n.remove(); });
                return (a.textContent || '').trim();
            """, title_el) or ""
        except Exception:
            raw_t = ""
        result["title"] = _clean_scraped_cnki_title(raw_t or title_el.text)
        result["url"] = title_el.get_attribute("href") or ""
    except NoSuchElementException:
        return result

    try:
        author_el = row.find_element(By.CSS_SELECTOR, "td.author, .author")
        result["authors"] = author_el.text.strip()
    except NoSuchElementException:
        pass

    try:
        source_el = row.find_element(By.CSS_SELECTOR, "td.source, .source")
        result["journal"] = source_el.text.strip()
    except NoSuchElementException:
        pass

    try:
        date_el = row.find_element(By.CSS_SELECTOR, "td.date, .date")
        result["date"] = date_el.text.strip()
        year_m = re.search(r"(?:19|20)\d{2}", result["date"])
        if year_m:
            result["year"] = int(year_m.group(0))
        if re.search(r"\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}", result["date"]) or "网络首发" in result["date"]:
            result["is_online_first"] = True
    except NoSuchElementException:
        pass

    try:
        data_el = row.find_element(By.CSS_SELECTOR, "td.data, .data")
        data_txt = (data_el.text or "").strip()
        if "网络首发" in data_txt:
            result["is_online_first"] = True
        for cn_label, dtype in _ROW_DATA_DOCTYPE_MAP.items():
            if cn_label in data_txt:
                result["doc_type"] = dtype
                break
    except NoSuchElementException:
        pass

    try:
        cite_el = row.find_element(By.CSS_SELECTOR, "td.quote, .quote, td.count")
        cite_digits = re.sub(r"[^\d]", "", cite_el.text or "")
        if cite_digits:
            result["cited_by"] = int(cite_digits)
    except (NoSuchElementException, ValueError):
        pass

    try:
        dl_el = row.find_element(By.CSS_SELECTOR, "td.download, .download")
        dl_digits = re.sub(r"[^\d]", "", dl_el.text or "")
        if dl_digits:
            result["downloads"] = int(dl_digits)
    except (NoSuchElementException, ValueError):
        pass

    try:
        mark_els = row.find_elements(By.CSS_SELECTOR, "td.name .marktip, td.name span")
        for m_el in mark_els:
            if "网络首发" in (m_el.text or ""):
                result["is_online_first"] = True
                break
    except Exception:
        pass

    try:
        badge_els = row.find_elements(
            By.CSS_SELECTOR,
            "span[class*='icon'], em[class*='icon'], i[class*='icon'], .badge, .tag",
        )
        detected_cores = set()
        for badge in badge_els:
            cls = (badge.get_attribute("class") or "").lower()
            txt = (badge.text or "").strip()
            if "cssci" in cls or txt == "CSSCI" or "南大核心" in txt:
                detected_cores.add("CSSCI")
            elif "pku" in cls or "北大核心" in cls or txt in ("北大核心", "核心"):
                detected_cores.add("北大核心")
            elif "cscd" in cls or txt == "CSCD":
                detected_cores.add("CSCD")
            elif "sci" in cls or txt == "SCI":
                detected_cores.add("SCI")
            elif "ei" in cls or txt == "EI":
                detected_cores.add("EI")
            elif "科技核心" in cls or "统计源" in cls or txt in ("科技核心", "统计源"):
                detected_cores.add("科技核心")
        if detected_cores:
            result["is_core"] = True
            result["core_type"] = ";".join(sorted(detected_cores))
    except Exception:
        pass

    return result
